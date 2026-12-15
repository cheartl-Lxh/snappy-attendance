import json
import platform
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

from captcha.helpers import captcha_image_url
from captcha.models import CaptchaStore
from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View
from django.views.decorators.http import require_http_methods

from .models import (
    Attendance,
    AttendanceRateRule,
    Course,
    CourseEnrollment,
    CourseTimeSlot,
    Professor,
    Session,
    SessionFee,
    Student,
)
from .utils.fee_calculation import BILLABLE_STATUSES, calculate_session_fee, select_price_per_student

HAS_NEW_MODELS = True
try:
    from .utils.excel_export import export_full_report, export_monthly_bills_excel
    HAS_EXCEL_EXPORT = True
except ImportError:
    HAS_EXCEL_EXPORT = False


# ===================== 权限与解析辅助函数 =====================
def _is_admin(user):
    return bool(user and user.is_authenticated and user.is_superuser)


def _get_professor(user):
    if not user or not user.is_authenticated:
        return None
    return Professor.objects.filter(user=user).first()


def _user_role(user):
    if _is_admin(user):
        return "admin"
    if _get_professor(user):
        return "professor"
    return "user"


def _allowed_courses_for(user):
    if _is_admin(user):
        return Course.objects.all()
    prof = _get_professor(user)
    if prof:
        return prof.courses.all()
    return Course.objects.none()


def _user_can_access_course(user, course):
    if _is_admin(user):
        return True
    prof = _get_professor(user)
    return bool(prof and prof.courses.filter(id=course.id).exists())


def _parse_aware_datetime(dt_str):
    """将表单提交的 datetime-local 字符串转为带当前时区的 datetime。"""
    parsed = datetime.fromisoformat(dt_str.replace('T', ' '))
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def parse_student_names(raw_text):
    """解析粘贴的学生姓名列表，支持空格、换行、逗号、英文逗号、顿号、分号分隔，保持顺序去重。"""
    if not raw_text:
        return []
    tokens = re.split(r'[，,、;；\s\n\r\t]+', raw_text.strip())
    seen = set()
    names = []
    for token in tokens:
        name = token.strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _resolve_or_create_student_and_enroll(course, name, resolved_id='', is_trial=False):
    """根据预览确认结果或唯一姓名匹配/创建学生，并确保其在课程中的报名状态。"""
    student = None
    created = False

    if resolved_id == 'new':
        student = Student.objects.create(name=name)
        created = True
    elif resolved_id and str(resolved_id).isdigit():
        student = get_object_or_404(Student, id=int(resolved_id))
    else:
        matches = list(Student.objects.filter(name=name).order_by('id'))
        if len(matches) > 1:
            # 优先匹配本课程已报名的同名学生
            enrolled_matches = [
                m for m in matches
                if CourseEnrollment.objects.filter(student=m, course=course).exists()
            ]
            if len(enrolled_matches) == 1:
                student = enrolled_matches[0]
            else:
                raise ValueError(f"存在重名学生「{name}」，请先点击「预览名单」确认具体学生")
        elif len(matches) == 1:
            student = matches[0]
        else:
            student = Student.objects.create(name=name)
            created = True

    enrollment, enr_created = CourseEnrollment.objects.get_or_create(
        student=student,
        course=course,
        defaults={
            'enrollment_type': 'trial' if is_trial else 'regular',
            'status': 'active',
        },
    )
    if not enr_created and enrollment.status != 'active':
        enrollment.status = 'active'
        enrollment.left_date = None
        if not is_trial and enrollment.enrollment_type == 'trial':
            enrollment.enrollment_type = 'regular'
        enrollment.save()

    effective_trial = is_trial or (enrollment.enrollment_type == 'trial')
    return student, created, effective_trial


# ===================== 验证码核心功能 =====================
def captcha():
    """生成验证码（返回hashkey和图片URL）"""
    hashkey = CaptchaStore.generate_key()
    image_url = captcha_image_url(hashkey)
    return {'hashkey': hashkey, 'image_url': image_url}


def refresh_captcha(request):
    """刷新验证码接口（返回JSON）"""
    return HttpResponse(json.dumps(captcha()), content_type='application/json')


def jarge_captcha(captchaStr, captchaHashkey):
    """验证验证码并一次性消费，防止同一验证码在过期前被重复重放。"""
    if captchaStr and captchaHashkey:
        deleted, _ = CaptchaStore.objects.filter(
            hashkey=captchaHashkey,
            response=captchaStr.strip().lower(),
            expiration__gt=timezone.now(),
        ).delete()
        return deleted > 0
    return False


# ===================== 登录 / 登出 / 账号管理 =====================
def login(request):
    """登录页面（生成验证码）"""
    return render(request, 'home/login.html', {'captcha': captcha()})


def logout(request):
    auth_logout(request)
    return redirect('/login/')


@login_required
def auth_register(request):
    """单机构内部模式：禁止公开自助注册，仅管理员可创建账号。"""
    if not _is_admin(request.user):
        return HttpResponseForbidden("仅管理员可创建账号，请联系管理员开通。")

    if request.method == 'POST':
        username = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        password2 = request.POST.get('password2') or ''
        email = (request.POST.get('email') or '').strip()
        display_name = (request.POST.get('display_name') or username).strip()
        role_type = request.POST.get('role_type', 'professor')

        if not username or not password:
            return render(request, 'home/auth_register.html', {'message': {'msg': '用户名和密码不能为空！'}})
        if password != password2:
            return render(request, 'home/auth_register.html', {'message': {'msg': '两次密码不一致，请重新输入！'}})
        if User.objects.filter(username=username).exists():
            return render(request, 'home/auth_register.html', {'message': {'msg': '用户名已经存在，请重新输入！'}})

        with transaction.atomic():
            user = User.objects.create_user(
                username=username,
                is_active=True,
                password=password,
                email=email,
                is_superuser=(role_type == 'admin'),
                is_staff=(role_type == 'admin'),
            )
            if role_type == 'professor' and len(display_name) >= 2:
                Professor.objects.get_or_create(user=user, defaults={'name': display_name})

        messages.success(request, f"已创建账号 {username}")
        return redirect('user_management')

    return render(request, 'home/auth_register.html')


def userauth(request):
    """登录认证（校验验证码+用户名密码）"""
    if request.method != 'POST':
        return redirect('login')

    username = (request.POST.get('username') or '').strip()
    password = request.POST.get('password') or ''
    captcha_str = request.POST.get('captcha')
    hashkey = request.POST.get('hashkey')

    if not jarge_captcha(captcha_str, hashkey):
        return render(
            request,
            'home/login.html',
            {'message': {'msg': '验证码错误或已过期，请重新输入'}, 'username': username, 'captcha': captcha()},
        )

    user = authenticate(username=username, password=password)
    if user:
        auth_login(request, user)
        return redirect('home')

    existing = User.objects.filter(username=username).first()
    if existing and not existing.is_active and existing.check_password(password):
        err_msg = '该账号已被管理员停用，请联系管理员重新启用'
    else:
        err_msg = '用户名或密码错误'
    return render(
        request,
        'home/login.html',
        {'message': {'msg': err_msg}, 'username': username, 'captcha': captcha()},
    )


class UserManagementView(LoginRequiredMixin, View):
    """管理员专用：账号创建、教师课程分配、启用/禁用管理。"""
    template_name = 'home/user_management.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not _is_admin(request.user):
            return HttpResponseForbidden("仅管理员可访问账号与权限管理")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        professors = Professor.objects.select_related('user').prefetch_related('courses').all().order_by('id')
        courses = Course.objects.all().order_by('course_name')
        users = User.objects.all().order_by('id')
        return render(request, self.template_name, {
            'professors': professors,
            'courses': courses,
            'users': users,
            'role': 'admin',
        })

    def post(self, request):
        action = request.POST.get('action')
        if action == 'create_account':
            username = (request.POST.get('username') or '').strip()
            password = request.POST.get('password') or ''
            teacher_name = (request.POST.get('teacher_name') or username).strip()
            email = (request.POST.get('email') or '').strip()
            role_type = request.POST.get('role_type', 'professor')
            course_ids = request.POST.getlist('course_ids')

            if not username or not password:
                messages.error(request, "用户名和密码不能为空")
                return redirect('user_management')
            if len(teacher_name) < 2:
                messages.error(request, "姓名至少需要2个字符")
                return redirect('user_management')
            if User.objects.filter(username=username).exists():
                messages.error(request, f"用户名 {username} 已存在")
                return redirect('user_management')

            with transaction.atomic():
                user = User.objects.create_user(
                    username=username,
                    password=password,
                    email=email,
                    is_active=True,
                    is_superuser=(role_type == 'admin'),
                    is_staff=(role_type == 'admin'),
                )
                if role_type == 'professor':
                    prof = Professor.objects.create(user=user, name=teacher_name)
                    if course_ids:
                        prof.courses.set(Course.objects.filter(id__in=course_ids))
            messages.success(request, f"已创建账号：{username}")

        elif action == 'update_professor_courses':
            prof_id = request.POST.get('professor_id')
            course_ids = request.POST.getlist('course_ids')
            prof = get_object_or_404(Professor, id=prof_id)
            prof.courses.set(Course.objects.filter(id__in=course_ids))
            messages.success(request, f"已更新教师 {prof.name} 的授课权限")

        elif action == 'toggle_user_active':
            user_id = request.POST.get('user_id')
            target = get_object_or_404(User, id=user_id)
            if target.id == request.user.id:
                messages.error(request, "不能停用当前登录的管理员账号")
            else:
                target.is_active = not target.is_active
                target.save(update_fields=['is_active'])
                messages.success(request, f"账号 {target.username} 状态已更新为：{'启用' if target.is_active else '停用'}")

        elif action == 'create_course':
            course_name = (request.POST.get('course_name') or '').strip()
            description = (request.POST.get('description') or '').strip()
            if len(course_name) < 2:
                messages.error(request, "课程名称至少2个字符")
            elif Course.objects.filter(course_name__iexact=course_name).exists():
                messages.warning(request, f"课程「{course_name}」已存在，请勿重复创建")
            else:
                Course.objects.create(course_name=course_name, description=description)
                messages.success(request, f"已创建课程：{course_name}")

        return redirect('user_management')


# ===================== 健康检查接口 =====================
def health_check(request):
    """健康检查端点（用于 Docker / 云端探针）"""
    return JsonResponse({
        'status': 'healthy',
        'timestamp': time.time(),
        'message': '服务器运行正常',
    })


# ===================== 首页视图 =====================
class HomeView(View):
    template_name = "home/main.html"

    def get(self, request):
        return render(request, self.template_name, {"role": _user_role(request.user)})


# ===================== 管理员仪表盘 =====================
class AdminDashboardView(LoginRequiredMixin, View):
    template_name = 'home/admin_dashboard.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not _is_admin(request.user):
            return HttpResponseForbidden("仅管理员可访问此页面！")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        context = {'role': 'admin'}
        professor_id = request.GET.get('professor_id')
        start_date = request.GET.get('start_date')
        end_date = request.GET.get('end_date')

        courses_qs = Course.objects.all().prefetch_related('professors', 'rate_rules')
        sessions_qs = Session.objects.all().select_related('course', 'fee_calculation')

        if professor_id:
            try:
                prof = Professor.objects.get(id=professor_id)
                courses_qs = courses_qs.filter(id__in=prof.courses.values_list('id', flat=True))
                sessions_qs = sessions_qs.filter(course__in=courses_qs)
            except Professor.DoesNotExist:
                pass

        if start_date and end_date:
            sessions_qs = sessions_qs.filter(date__range=[start_date, end_date])

        courses_list = list(courses_qs.order_by('course_name'))
        all_filtered_sessions = list(
            sessions_qs.select_related('course', 'fee_calculation')
            .prefetch_related('attendance_records')
            .order_by('-date', '-session_number')
        )

        context['total_courses'] = len(courses_list)
        context['total_professors'] = Professor.objects.count()
        context['total_sessions'] = len(all_filtered_sessions)
        context['total_attendance_records'] = sum(len(s.attendance_records.all()) for s in all_filtered_sessions)

        active_enroll_map = dict(
            CourseEnrollment.objects.filter(
                course__in=courses_list,
                enrollment_type='regular',
                status='active',
                student__status='active',
            )
            .values('course_id')
            .annotate(cnt=Count('id'))
            .values_list('course_id', 'cnt')
        )

        sessions_by_course = {}
        for sess in all_filtered_sessions:
            sessions_by_course.setdefault(sess.course_id, []).append(sess)

        course_attendance = []
        chart_data = {
            'course_names': [],
            'attendance_rates': [],
            'total_students': [],
            'attended_students': [],
            'fee_data': [],
        }

        for course in courses_list:
            course_sessions = sessions_by_course.get(course.id, [])
            attended_students = 0
            denom = 0
            total_fee = Decimal('0.00')
            for sess in course_sessions:
                recs = list(sess.attendance_records.all())
                non_trial = [r for r in recs if not r.is_trial]
                attended_students += sum(1 for r in non_trial if r.status in BILLABLE_STATUSES)
                fee_obj = getattr(sess, 'fee_calculation', None)
                denom += fee_obj.enrolled_count if fee_obj else len(non_trial)
                if fee_obj and fee_obj.calculated_fee is not None:
                    total_fee += fee_obj.calculated_fee

            total_students = active_enroll_map.get(course.id, 0)
            attendance_rate = (attended_students / denom * 100) if denom > 0 else 0

            course_attendance.append({
                'id': course.id,
                'name': course.course_name,
                'total': total_students,
                'attended': attended_students,
                'rate': attendance_rate,
            })

            chart_data['course_names'].append(course.course_name)
            chart_data['attendance_rates'].append(round(attendance_rate, 2))
            chart_data['total_students'].append(total_students)
            chart_data['attended_students'].append(attended_students)
            chart_data['fee_data'].append(round(float(total_fee), 2))

        context['course_attendance'] = course_attendance
        context['chart_data'] = chart_data
        context['professors'] = Professor.objects.all()
        context['selected_professor'] = int(professor_id) if professor_id and professor_id.isdigit() else None
        context['start_date'] = start_date
        context['end_date'] = end_date
        context['filtered_sessions'] = all_filtered_sessions[:200]

        return render(request, self.template_name, context)


# ===================== 教师仪表盘 =====================
class ProfessorDashboardView(LoginRequiredMixin, View):
    template_name = 'home/professor_dashboard.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("当前账号未绑定教师或管理员权限，请联系管理员分配。")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        professor = _get_professor(request.user)
        classes = _allowed_courses_for(request.user).prefetch_related('rate_rules', 'time_slots')
        context = {
            'classes': classes,
            'professor': professor,
            'role': _user_role(request.user),
            'is_admin_user': _is_admin(request.user),
            'today_str': date.today().isoformat(),
            'default_attendance_str': f"{date.today().isoformat()}T08:30",
        }

        course_id = request.GET.get('course_id')
        if course_id:
            if not str(course_id).isdigit():
                return HttpResponseForbidden("无效的课程参数")
            selected_course = get_object_or_404(
                Course.objects.prefetch_related('students', 'sessions', 'rate_rules', 'time_slots'),
                id=int(course_id),
            )
            if not _user_can_access_course(request.user, selected_course):
                return HttpResponseForbidden("无权访问此课程")
            self._handle_course_selection(request, context, selected_course)
        else:
            self._handle_no_course_selected(context, classes)

        self._handle_pagination(request, context)
        return render(request, self.template_name, context)

    def _handle_course_selection(self, request, context, selected_course):
        context['selected_course'] = selected_course
        enrollments = (
            CourseEnrollment.objects.filter(course=selected_course)
            .select_related('student')
            .order_by('status', 'enrollment_type', 'student__name')
        )
        context['enrollments'] = enrollments
        context['students'] = Student.objects.filter(courses=selected_course).distinct()
        context['course_rate_rules'] = selected_course.rate_rules.order_by('min_students', '-effective_from')

        self._handle_student_filtering(request, context, selected_course)

        attendance_records = (
            Attendance.objects.filter(session__course=selected_course)
            .select_related('student', 'session__course')
            .order_by('-timestamp')
        )
        context['attendance_records'] = attendance_records

        sessions = (
            Session.objects.filter(course=selected_course)
            .select_related('course', 'fee_calculation')
            .prefetch_related('attendance_records__student')
            .order_by('-date', '-session_number')
        )
        context['sessions'] = sessions
        context['sessions_for_select'] = sessions[:200]

    def _handle_student_filtering(self, request, context, selected_course):
        student_id = request.GET.get('student_id')
        student_query = request.GET.get('student_query')
        start_date = request.GET.get('start_date')
        end_date = request.GET.get('end_date')

        context['student_query'] = student_query

        if not student_id and student_query:
            sel = None
            try:
                sid = int(student_query)
                sel = Student.objects.filter(courses=selected_course, id=sid).first()
            except (ValueError, TypeError):
                sel = None
            if not sel:
                sel = Student.objects.filter(courses=selected_course, name__iexact=student_query).first()
            if not sel:
                sel = Student.objects.filter(courses=selected_course, name__icontains=student_query).first()
            if sel:
                student_id = str(sel.id)

        selected_student_id = int(student_id) if student_id and str(student_id).strip().isdigit() else None
        context['selected_student_id'] = selected_student_id
        context['start_date'] = start_date
        context['end_date'] = end_date

        if selected_student_id:
            self._handle_student_details(context, selected_course, selected_student_id, start_date, end_date)

    def _handle_student_details(self, context, selected_course, student_id, start_date, end_date):
        try:
            sel_student = Student.objects.get(id=student_id)
        except Student.DoesNotExist:
            context['selected_student'] = None
            context['student_details'] = []
            context['student_total_share'] = 0.0
            return

        sessions = (
            Session.objects.filter(course=selected_course)
            .select_related('course', 'fee_calculation')
            .prefetch_related('attendance_records')
            .order_by('-date', '-session_number')
        )
        if start_date and end_date:
            sessions = sessions.filter(date__range=[start_date, end_date])

        student_details = []
        total_share = Decimal('0.00')
        for s in sessions:
            fee_obj = getattr(s, 'fee_calculation', None)
            session_fee = float(fee_obj.calculated_fee) if fee_obj else 0.0
            attendance_count = fee_obj.attendance_count if fee_obj else s.attendance_records.filter(status__in=BILLABLE_STATUSES, is_trial=False).count()
            rec = s.attendance_records.filter(student=sel_student).first()
            attended = bool(rec and rec.status in BILLABLE_STATUSES)
            share = Decimal('0.00')
            if rec and rec.calculated_fee is not None:
                share = rec.calculated_fee
            elif attended and not (rec and rec.is_trial) and fee_obj:
                share = fee_obj.applicable_rate

            student_details.append({
                'session': s,
                'date': s.date,
                'session_fee': session_fee,
                'attendance_count': attendance_count,
                'attended': attended,
                'is_trial': bool(rec and rec.is_trial),
                'status_label': rec.get_status_display() if rec else '未签到',
                'share': float(share),
            })
            total_share += share

        context['selected_student'] = sel_student
        context['student_details'] = student_details
        context['student_total_share'] = round(float(total_share), 2)

    def _handle_no_course_selected(self, context, classes):
        all_sessions = []
        total_fee = Decimal('0.00')
        sessions_qs = (
            Session.objects.filter(course__in=classes)
            .select_related('course', 'fee_calculation')
            .prefetch_related('attendance_records')
            .order_by('-date', '-session_number')
        )
        for session in sessions_qs:
            records = list(session.attendance_records.all())
            non_trial_count = sum(1 for r in records if not r.is_trial)
            attended_count = sum(
                1 for r in records
                if r.status in BILLABLE_STATUSES and not r.is_trial
            )
            fee_obj = getattr(session, 'fee_calculation', None)
            total_students = (fee_obj.enrolled_count if fee_obj and fee_obj.enrolled_count else None) or session.tier_student_count or non_trial_count
            absent_count = max(total_students - attended_count, 0)
            fee = fee_obj.calculated_fee if fee_obj else Decimal('0.00')
            attendance_rate = (attended_count / total_students * 100) if total_students > 0 else 0
            total_fee += fee
            all_sessions.append({
                'course': session.course,
                'session': session,
                'total_students': total_students,
                'attended_count': attended_count,
                'absent_count': absent_count,
                'attendance_rate': attendance_rate,
                'fee': float(fee),
            })

        context['all_sessions'] = all_sessions[:200]
        context['all_sessions_total_fee'] = round(float(total_fee), 2)

    def _handle_pagination(self, request, context):
        if context.get('sessions') is not None:
            sessions_qs = context['sessions']
            try:
                page = int(request.GET.get('page', 1))
            except (ValueError, TypeError):
                page = 1
            paginator = Paginator(sessions_qs, 5)
            try:
                context['sessions_page'] = paginator.page(page)
            except (EmptyPage, PageNotAnInteger):
                context['sessions_page'] = paginator.page(1)
            context['sessions_for_select'] = sessions_qs[:200]

        if context.get('student_details'):
            try:
                sd_page = int(request.GET.get('sd_page', 1))
            except (ValueError, TypeError):
                sd_page = 1
            sd_paginator = Paginator(context['student_details'], 20)
            try:
                context['student_details_page'] = sd_paginator.page(sd_page)
            except (EmptyPage, PageNotAnInteger):
                context['student_details_page'] = sd_paginator.page(1)

    def post(self, request):
        action = request.POST.get('action')
        if action == 'bulk_record_attendance':
            return self._bulk_record_attendance(request)
        elif action == 'makeup_record_attendance':
            return self._makeup_record_attendance(request)
        elif action == 'update_attendance_status':
            return self._update_attendance_status(request)
        elif action == 'update_session_tier':
            return self._update_session_tier(request)
        elif action == 'delete_session':
            return self._delete_session(request)
        elif action == 'add_student':
            return self._add_student(request)
        elif action == 'toggle_enrollment_status':
            return self._toggle_enrollment_status(request)
        elif action == 'convert_trial_to_regular':
            return self._convert_trial_to_regular(request)
        elif action == 'delete_attendance':
            return self._delete_attendance(request)

        messages.error(request, "未知的操作")
        return redirect('professor_dashboard')

    def _bulk_record_attendance(self, request):
        """批量记录一节课签到（一节课独立定档、支持原班定档人数、预览确认、同名消歧、试听）。"""
        course_id = request.POST.get('course_id')
        student_names_text = request.POST.get('student_names')
        attendance_time_str = request.POST.get('attendance_time')
        status = request.POST.get('status', 'present')
        if status not in ('present', 'late', 'absent', 'leave'):
            status = 'present'

        course = get_object_or_404(Course, id=course_id)
        if not _user_can_access_course(request.user, course):
            return HttpResponseForbidden("无权限访问此课程")

        try:
            student_names = parse_student_names(student_names_text)
            if not student_names:
                messages.warning(request, "请输入至少一个学生姓名")
                return redirect(f"{request.path}?course_id={course_id}")

            attendance_time = _parse_aware_datetime(attendance_time_str) if attendance_time_str else timezone.now()
            local_att_time = timezone.localtime(attendance_time)

            start_time_val = None
            end_time_val = None
            start_time_str = (request.POST.get('session_start_time') or '').strip()
            end_time_str = (request.POST.get('session_end_time') or '').strip()
            try:
                start_time_val = datetime.strptime(start_time_str, '%H:%M').time() if start_time_str else local_att_time.time().replace(second=0, microsecond=0)
                if end_time_str:
                    end_time_val = datetime.strptime(end_time_str, '%H:%M').time()
                else:
                    end_time_val = (datetime.combine(local_att_time.date(), start_time_val) + timedelta(hours=2)).time()
            except (ValueError, TypeError):
                pass

            tier_count_raw = (request.POST.get('tier_student_count') or '').strip()
            tier_count_val = None
            if tier_count_raw:
                tier_count_val = int(tier_count_raw)
                if tier_count_val <= 0:
                    raise ValueError("原班定档人数必须大于 0")

            preview_used = request.POST.get('preview_confirmed') == '1'

            with transaction.atomic():
                session = Session.objects.create_new_session(
                    course,
                    local_att_time.date(),
                    start_time=start_time_val,
                    end_time=end_time_val,
                    tier_student_count=tier_count_val,
                )

                success_count = 0
                created_students = []

                for idx, student_name in enumerate(student_names):
                    if preview_used and request.POST.get(f'include_{idx}') != '1':
                        continue
                    resolved_id = request.POST.get(f'resolved_id_{idx}', '') if preview_used else ''
                    is_trial = (request.POST.get(f'is_trial_{idx}') == '1') if preview_used else False

                    student, created, effective_trial = _resolve_or_create_student_and_enroll(
                        course, student_name, resolved_id=resolved_id, is_trial=is_trial
                    )
                    if created:
                        created_students.append(f"{student.name}({student.student_no})")

                    Attendance.objects.update_or_create(
                        student=student,
                        session=session,
                        defaults={
                            'date': local_att_time.date(),
                            'timestamp': attendance_time,
                            'status': status,
                            'is_trial': effective_trial,
                            'source': 'manual',
                        },
                    )
                    success_count += 1

                if success_count == 0:
                    raise ValueError("未勾选任何有效学生，已取消创建课次")

                fee_total = calculate_session_fee(session)
                sf = getattr(session, 'fee_calculation', None)
                unit_price_disp = sf.applicable_rate if sf else Decimal('0.00')
                tier_disp = sf.enrolled_count if sf else success_count

            message_parts = [
                f"成功创建第 {session.session_number} 次课（定档 {tier_disp} 人，单价 ¥{unit_price_disp}/人，记录 {success_count} 人，本节总费用 ¥{fee_total:.2f}）"
            ]
            if created_students:
                message_parts.append(f"新建学生档案: {', '.join(created_students)}")
            messages.success(request, "；".join(message_parts))

        except Exception as e:
            messages.error(request, f"批量记录签到失败: {str(e)}")

        return redirect(f"{request.path}?course_id={course_id}")

    def _makeup_record_attendance(self, request):
        """补录学生签到 - 追加到已有课次并重算该节（保持该节已定单价不变）。"""
        session_id = request.POST.get('session_id')
        student_names_text = request.POST.get('makeup_student_names')
        attendance_time_str = request.POST.get('makeup_attendance_time')
        status = request.POST.get('makeup_status', 'present')
        is_trial = request.POST.get('makeup_is_trial') == '1'

        session = get_object_or_404(Session, id=session_id)
        course = session.course
        if not _user_can_access_course(request.user, course):
            return HttpResponseForbidden("无权限访问此课程")

        try:
            student_names = parse_student_names(student_names_text)
            if not student_names:
                messages.warning(request, "请输入至少一个学生姓名")
                return redirect(f"{request.path}?course_id={course.id}")

            attendance_time = _parse_aware_datetime(attendance_time_str) if attendance_time_str else timezone.now()

            start_time_str = request.POST.get('session_start_time') or request.POST.get('makeup_start_time')
            end_time_str = request.POST.get('session_end_time') or request.POST.get('makeup_end_time')
            try:
                if start_time_str:
                    session.start_time = datetime.strptime(start_time_str, '%H:%M').time()
                if end_time_str:
                    session.end_time = datetime.strptime(end_time_str, '%H:%M').time()
                if start_time_str or end_time_str:
                    session.save(update_fields=['start_time', 'end_time'])
            except (ValueError, TypeError):
                pass

            with transaction.atomic():
                success_count = 0
                created_students = []
                for student_name in student_names:
                    student, created, effective_trial = _resolve_or_create_student_and_enroll(
                        course, student_name, is_trial=is_trial
                    )
                    if created:
                        created_students.append(f"{student.name}({student.student_no})")

                    Attendance.objects.update_or_create(
                        student=student,
                        session=session,
                        defaults={
                            'date': session.date,
                            'timestamp': attendance_time,
                            'status': status,
                            'is_trial': effective_trial,
                            'source': 'makeup',
                        },
                    )
                    success_count += 1

                fee_total = calculate_session_fee(session)

            message_parts = [f"成功补录 {success_count} 个学生（本节总费用更新为 ¥{fee_total:.2f}）"]
            if created_students:
                message_parts.append(f"新建学生: {', '.join(created_students)}")
            messages.success(request, "；".join(message_parts))

        except Exception as e:
            messages.error(request, f"补录签到失败: {str(e)}")

        return redirect(f"{request.path}?course_id={course.id}")

    def _add_student(self, request):
        """添加学生到课程（支持正式/试听、手机号区分同名，仅影响后续新课次）。"""
        course_id = request.POST.get('course_id')
        student_name = (request.POST.get('student_name') or '').strip()
        phone = (request.POST.get('phone') or '').strip()
        enrollment_type = request.POST.get('enrollment_type', 'regular')
        if enrollment_type not in ('regular', 'trial'):
            enrollment_type = 'regular'

        course = get_object_or_404(Course, id=course_id)
        if not _user_can_access_course(request.user, course):
            return HttpResponseForbidden("无权限访问此课程")

        try:
            if len(student_name) < 2:
                raise ValueError("学生姓名至少2个字符")

            student = None
            if phone:
                student = Student.objects.filter(name=student_name, phone=phone).first()
            if not student and not phone:
                matches = Student.objects.filter(name=student_name)
                if matches.count() == 1:
                    student = matches.first()
            if not student:
                student = Student.objects.create(name=student_name, phone=phone)

            enrollment, created = CourseEnrollment.objects.get_or_create(
                student=student,
                course=course,
                defaults={'enrollment_type': enrollment_type, 'status': 'active'},
            )
            if not created:
                enrollment.status = 'active'
                enrollment.left_date = None
                enrollment.enrollment_type = enrollment_type
                enrollment.save()
                messages.info(request, f"已更新学生 {student.name}({student.student_no}) 在本课的报名状态，将从下一节课起生效")
            else:
                messages.success(request, f"已添加学生 {student.name}({student.student_no}) 到课程，将从下一节课起生效")
        except Exception as e:
            messages.error(request, f"添加学生失败: {str(e)}")

        return redirect(f"{request.path}?course_id={course_id}")

    def _toggle_enrollment_status(self, request):
        """退班 / 恢复在读（从下一节课起按新报名人数调档，已上过的课次不追溯）。"""
        enrollment_id = request.POST.get('enrollment_id')
        course_id = request.POST.get('course_id')
        enrollment = get_object_or_404(CourseEnrollment, id=enrollment_id)
        if not _user_can_access_course(request.user, enrollment.course):
            return HttpResponseForbidden("无权限操作此课程")

        if enrollment.status == 'active':
            enrollment.status = 'withdrawn'
            enrollment.left_date = date.today()
            messages.success(request, f"学生 {enrollment.student.name} 已设为退班，将从下一节课起调档")
        else:
            enrollment.status = 'active'
            enrollment.left_date = None
            messages.success(request, f"学生 {enrollment.student.name} 已恢复在读，将从下一节课起计入报名人数")
        enrollment.save()
        return redirect(f"{request.path}?course_id={course_id or enrollment.course_id}")

    def _convert_trial_to_regular(self, request):
        """试听转为正式报名（从下一节课起计费与计入档位）。"""
        enrollment_id = request.POST.get('enrollment_id')
        course_id = request.POST.get('course_id')
        enrollment = get_object_or_404(CourseEnrollment, id=enrollment_id)
        if not _user_can_access_course(request.user, enrollment.course):
            return HttpResponseForbidden("无权限操作此课程")

        enrollment.enrollment_type = 'regular'
        enrollment.status = 'active'
        enrollment.save()
        messages.success(request, f"已将 {enrollment.student.name} 转为正式报名，从下一节课起按正式生计费")
        return redirect(f"{request.path}?course_id={course_id or enrollment.course_id}")

    def _update_attendance_status(self, request):
        """行内切换学生考勤状态（已签到/迟到/请假/缺席），保持原定档单价重算。"""
        record_id = request.POST.get('record_id')
        new_status = request.POST.get('status', 'present')
        course_id = request.POST.get('course_id')
        if new_status not in ('present', 'late', 'leave', 'absent'):
            messages.error(request, "无效的考勤状态")
            return redirect(f"{request.path}?course_id={course_id}")

        attendance = get_object_or_404(Attendance, id=record_id)
        if not attendance.session or not _user_can_access_course(request.user, attendance.session.course):
            return HttpResponseForbidden("无权限修改此记录")

        attendance.status = new_status
        attendance.save(update_fields=['status'])
        calculate_session_fee(attendance.session)
        messages.success(request, f"已将 {attendance.student.name} 状态更新为「{attendance.get_status_display()}」并重算本节费用")
        return redirect(f"{request.path}?course_id={course_id or attendance.session.course_id}")

    def _update_session_tier(self, request):
        """调整课次原班定档人数（请假过多时锁定原档位）并重算费用。"""
        session_id = request.POST.get('session_id')
        course_id = request.POST.get('course_id')
        tier_raw = (request.POST.get('tier_student_count') or '').strip()
        session = get_object_or_404(Session, id=session_id)
        if not _user_can_access_course(request.user, session.course):
            return HttpResponseForbidden("无权限操作此课次")

        try:
            if tier_raw:
                val = int(tier_raw)
                if val <= 0:
                    raise ValueError("定档人数必须大于 0")
                session.tier_student_count = val
            else:
                session.tier_student_count = None
            session.save(update_fields=['tier_student_count'])
            fee = calculate_session_fee(session, force_recompute_tier=True)
            messages.success(request, f"第 {session.session_number} 次课已重算（总额 ¥{fee:.2f}）")
        except Exception as e:
            messages.error(request, f"更新定档人数失败: {str(e)}")
        return redirect(f"{request.path}?course_id={course_id or session.course_id}")

    def _delete_session(self, request):
        """删除整节误录课次。"""
        session_id = request.POST.get('session_id')
        course_id = request.POST.get('course_id')
        session = get_object_or_404(Session, id=session_id)
        if not _user_can_access_course(request.user, session.course):
            return HttpResponseForbidden("无权限删除此课次")
        num = session.session_number
        cid = session.course_id
        session.delete()
        messages.success(request, f"已删除第 {num} 次课及其签到记录")
        return redirect(f"{request.path}?course_id={course_id or cid}")

    def _delete_attendance(self, request):
        """删除签到记录并重算该节费用。"""
        record_id = request.POST.get('record_id')
        course_id = request.POST.get('course_id')
        attendance = get_object_or_404(Attendance, id=record_id)
        if not attendance.session or not _user_can_access_course(request.user, attendance.session.course):
            return HttpResponseForbidden("无权限删除此记录")

        session = attendance.session
        student_name = attendance.student.name
        attendance.delete()
        calculate_session_fee(session)
        messages.success(request, f"已删除 {student_name} 的签到记录并重算本节费用")
        return redirect(f"{request.path}?course_id={course_id or session.course_id}")


@login_required
@require_http_methods(["POST"])
def attendance_preview(request):
    """AJAX：解析粘贴的名单，检测重名、未入班及新学生，并预估本节定档单价。"""
    course_id = request.POST.get('course_id')
    names_text = request.POST.get('student_names', '')
    tier_raw = (request.POST.get('tier_student_count') or '').strip()
    att_time_raw = (request.POST.get('attendance_time') or '').strip()

    if not course_id or not str(course_id).isdigit():
        return JsonResponse({'error': '请先选择课程'}, status=400)

    course = get_object_or_404(Course, id=int(course_id))
    if not _user_can_access_course(request.user, course):
        return JsonResponse({'error': '无权限访问此课程'}, status=403)

    session_date = date.today()
    if att_time_raw:
        try:
            session_date = _parse_aware_datetime(att_time_raw).date()
        except Exception:
            pass

    names = parse_student_names(names_text)
    matched_students = list(
        Student.objects.filter(name__in=names)
        .prefetch_related('enrollments__course')
        .order_by('id')
    )
    students_by_name = {}
    for st in matched_students:
        students_by_name.setdefault(st.name, []).append(st)

    items = []
    non_trial_count = 0
    for idx, name in enumerate(names):
        matches = students_by_name.get(name, [])
        candidates = []
        enrolled_match = None
        for m in matches:
            enrs = list(m.enrollments.all())
            enr = next((e for e in enrs if e.course_id == course.id), None)
            course_names = [e.course.course_name for e in enrs[:5]]
            cand = {
                'id': m.id,
                'student_no': m.student_no or '',
                'phone': m.phone or '',
                'in_course': enr is not None,
                'enrollment_type': enr.enrollment_type if enr else 'regular',
                'courses': course_names,
            }
            candidates.append(cand)
            if enr is not None and enrolled_match is None:
                enrolled_match = cand

        if len(matches) == 0:
            match_state = 'new'
            default_resolved = 'new'
            default_trial = False
        elif len(matches) == 1:
            match_state = 'in_course' if enrolled_match else 'other_course'
            default_resolved = str(matches[0].id)
            default_trial = bool(enrolled_match and enrolled_match['enrollment_type'] == 'trial')
        else:
            match_state = 'ambiguous'
            default_resolved = str(enrolled_match['id']) if enrolled_match else str(matches[0].id)
            default_trial = bool(enrolled_match and enrolled_match['enrollment_type'] == 'trial')

        if not default_trial:
            non_trial_count += 1

        items.append({
            'index': idx,
            'name': name,
            'match_state': match_state,
            'candidates': candidates,
            'default_resolved': default_resolved,
            'default_trial': default_trial,
        })

    manual_tier = int(tier_raw) if tier_raw.isdigit() and int(tier_raw) > 0 else 0
    projected_tier = max(manual_tier, non_trial_count)
    unit_price = select_price_per_student(list(course.rate_rules.all()), projected_tier, session_date=session_date)
    return JsonResponse({
        'items': items,
        'count': len(items),
        'enrolled_count': projected_tier,
        'current_unit_price': float(unit_price),
    })


# ===================== 考勤管理视图 =====================
class AttendanceManagementView(LoginRequiredMixin, View):
    template_name = "home/attendance_management.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权限访问考勤管理页面！")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        class_id = request.session.get('selected_class_id')
        session_number = request.session.get('session_number')
        selected_class = get_object_or_404(Course, id=class_id)
        session = get_object_or_404(Session, course=selected_class, session_number=session_number)

        if not _user_can_access_course(request.user, selected_class):
            return HttpResponseForbidden("仅可管理自己授课的课程！")

        students_data = []
        for student in Student.objects.filter(courses=selected_class):
            attendance_record = Attendance.objects.filter(student=student, session=session).first()
            status = attendance_record.status if attendance_record else 'absent'
            students_data.append({
                'id': student.id,
                'name': student.name,
                'status': status,
            })

        return render(request, self.template_name, {
            'selected_class': selected_class,
            'current_session': session,
            'attendance_records': students_data,
            'role': _user_role(request.user),
        })

    def post(self, request):
        class_id = request.session.get('selected_class_id')
        session_number = request.session.get('session_number')
        course = get_object_or_404(Course, id=class_id)
        session = get_object_or_404(Session, course=course, session_number=session_number)

        if not _user_can_access_course(request.user, course):
            return HttpResponseForbidden("仅可管理自己授课的课程！")

        action = request.POST.get('action')
        if action == 'add_student':
            new_student_name = (request.POST.get('new_student_name') or '').strip()
            if new_student_name:
                student, created, _ = _resolve_or_create_student_and_enroll(course, new_student_name)
                messages.success(request, f"学生 '{student.name}' 已添加成功！")
            else:
                messages.error(request, "请输入有效的学生姓名。")
            return self.get(request)

        elif action == 'save_attendance':
            for student in Student.objects.filter(courses=course):
                status = request.POST.get(f'status_{student.id}', 'absent')
                enr = CourseEnrollment.objects.filter(student=student, course=course).first()
                is_trial = bool(enr and enr.enrollment_type == 'trial')
                Attendance.objects.update_or_create(
                    student=student,
                    session=session,
                    defaults={
                        'date': session.date,
                        'status': status,
                        'is_trial': is_trial,
                    },
                )
            calculate_session_fee(session)
            messages.success(request, "考勤记录已保存并重新计费！")
            return redirect(f"/professor/?course_id={course.id}")

        return self.get(request)


# ===================== 确认页面与旧路由兼容 =====================
class ConfirmationView(LoginRequiredMixin, View):
    template_name = "home/confirmation.html"

    def get(self, request):
        class_id = request.session.get('selected_class_id')
        course = get_object_or_404(Course, id=class_id)
        if not _user_can_access_course(request.user, course):
            return HttpResponseForbidden("无权访问")
        return render(request, self.template_name, {"class": course.course_name, "is_professor": False})


class ProfessorAttendanceView(LoginRequiredMixin, View):
    template_name = 'home/professor_attendance.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权访问")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        return redirect('professor_dashboard')

    def post(self, request):
        return redirect('professor_dashboard')


# ===================== 费率规则管理（支持增删改 + 生效日期） =====================
class RateRulesView(LoginRequiredMixin, View):
    template_name = 'home/rate_rules.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not _is_admin(request.user):
            return HttpResponseForbidden("仅管理员可以访问费率规则管理。")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        courses = Course.objects.prefetch_related('rate_rules', 'time_slots').all().order_by('course_name')
        return render(request, self.template_name, {
            'courses': courses,
            'is_professor': _get_professor(request.user) is not None,
            'is_admin': True,
            'role': 'admin',
            'default_effective_from': '2000-01-01',
        })

    def post(self, request):
        action = request.POST.get('action', 'add_rule')

        if action == 'add_time_slot':
            return self._add_time_slot(request)
        if action == 'delete_time_slot':
            slot = get_object_or_404(CourseTimeSlot, id=request.POST.get('slot_id'))
            slot.delete()
            messages.success(request, "时间段已删除")
            return redirect('rate_rules')
        if action == 'edit_rule':
            return self._edit_rule(request)
        if action == 'delete_rule':
            rule = get_object_or_404(AttendanceRateRule, id=request.POST.get('rule_id'))
            rule.delete()
            messages.success(request, "单价规则已删除")
            return redirect('rate_rules')

        course_id = request.POST.get('course_id')
        min_students = request.POST.get('min_students')
        max_students = request.POST.get('max_students')
        price_str = request.POST.get('price_per_student') or request.POST.get('rate_per_hour')
        eff_from_str = request.POST.get('effective_from') or '2000-01-01'
        eff_to_str = request.POST.get('effective_to') or ''

        if not all([course_id, min_students, max_students, price_str]):
            messages.error(request, "请填写所有必填字段")
        else:
            try:
                min_s = int(min_students)
                max_s = int(max_students)
                price = Decimal(str(price_str))
                eff_from = date.fromisoformat(eff_from_str)
                eff_to = date.fromisoformat(eff_to_str) if eff_to_str else None
                if min_s <= 0 or max_s <= 0:
                    messages.error(request, "人数必须大于0")
                elif min_s > max_s:
                    messages.error(request, "最低人数不能大于最高人数")
                elif price < 0:
                    messages.error(request, "单价不能为负数")
                elif eff_to and eff_to < eff_from:
                    messages.error(request, "失效日期不能早于生效日期")
                else:
                    rule = AttendanceRateRule.objects.create(
                        course_id=int(course_id),
                        min_students=min_s,
                        max_students=max_s,
                        price_per_student=price,
                        effective_from=eff_from,
                        effective_to=eff_to,
                    )
                    # 自动补算该课程下此前单价为 0 的历史课次
                    unpriced = Session.objects.filter(course_id=rule.course_id).filter(
                        Q(fee_calculation__isnull=True) | Q(fee_calculation__applicable_rate=Decimal('0.00'))
                    )
                    recalc_cnt = 0
                    for s in unpriced:
                        calculate_session_fee(s, force_recompute_tier=True)
                        recalc_cnt += 1
                    extra_msg = f"，并自动补算了 {recalc_cnt} 节未计价课次" if recalc_cnt else ""
                    messages.success(request, f"单价规则添加成功{extra_msg}！")
            except Exception as e:
                messages.error(request, f"添加单价规则失败: {str(e)}")

        return redirect('rate_rules')

    def _edit_rule(self, request):
        rule = get_object_or_404(AttendanceRateRule, id=request.POST.get('rule_id'))
        try:
            min_s = int(request.POST.get('min_students'))
            max_s = int(request.POST.get('max_students'))
            price = Decimal(str(request.POST.get('price_per_student') or request.POST.get('rate_per_hour')))
            eff_from_str = request.POST.get('effective_from')
            eff_to_str = request.POST.get('effective_to') or ''
            eff_from = date.fromisoformat(eff_from_str) if eff_from_str else rule.effective_from
            eff_to = date.fromisoformat(eff_to_str) if eff_to_str else None

            if min_s <= 0 or max_s < min_s or price < 0:
                raise ValueError("人数或单价范围无效")
            if eff_to and eff_to < eff_from:
                raise ValueError("失效日期不能早于生效日期")

            rule.min_students = min_s
            rule.max_students = max_s
            rule.price_per_student = price
            rule.effective_from = eff_from
            rule.effective_to = eff_to
            rule.save()
            messages.success(request, "单价规则已更新（仅对之后新计算或匹配的课次生效）")
        except Exception as e:
            messages.error(request, f"编辑规则失败: {str(e)}")
        return redirect('rate_rules')

    def _add_time_slot(self, request):
        course_id = request.POST.get('course_id')
        start_time_str = request.POST.get('start_time')
        end_time_str = request.POST.get('end_time')
        slot_name = (request.POST.get('slot_name') or '').strip()

        if not all([course_id, start_time_str, end_time_str]):
            messages.error(request, "请填写所有必填字段")
            return redirect('rate_rules')

        try:
            start_time = datetime.strptime(start_time_str, '%H:%M').time()
            end_time = datetime.strptime(end_time_str, '%H:%M').time()
            if start_time >= end_time:
                messages.error(request, "开始时间必须早于结束时间")
                return redirect('rate_rules')

            course = get_object_or_404(Course, id=course_id)
            existing_slots = course.time_slots.all()
            for slot in existing_slots:
                if start_time < slot.end_time and end_time > slot.start_time:
                    messages.error(request, f"时间段与现有时间段 {slot.start_time}-{slot.end_time} 重叠")
                    return redirect('rate_rules')

            max_order = existing_slots.aggregate(max_order=Max('order'))['max_order'] or 0
            CourseTimeSlot.objects.create(
                course=course,
                start_time=start_time,
                end_time=end_time,
                slot_name=slot_name or None,
                order=max_order + 1,
            )
            messages.success(request, f"时间段添加成功！{start_time_str}-{end_time_str}")
        except Exception as e:
            messages.error(request, f"添加时间段失败: {str(e)}")

        return redirect('rate_rules')


# ===================== 课时费计算 =====================
class FeeCalculationView(LoginRequiredMixin, View):
    template_name = 'home/fee_calculation.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权限访问课时费计算")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        courses = _allowed_courses_for(request.user).prefetch_related('rate_rules')
        sessions = (
            Session.objects.filter(course__in=courses)
            .select_related('course', 'fee_calculation')
            .order_by('-date', '-session_number')
        )
        return render(request, self.template_name, {
            'is_professor': _get_professor(request.user) is not None,
            'role': _user_role(request.user),
            'courses': courses,
            'sessions': sessions,
            'has_excel_export': HAS_EXCEL_EXPORT,
            'has_new_models': HAS_NEW_MODELS,
        })

    def post(self, request):
        course_id = request.POST.get('course_id')
        session_id = request.POST.get('session_id')
        calculate_all = request.POST.get('calculate_all', False)
        force_tier = request.POST.get('force_recompute_tier') == '1'

        try:
            if session_id:
                session = get_object_or_404(Session, id=session_id)
                if not _user_can_access_course(request.user, session.course):
                    return HttpResponseForbidden("无权限操作该课次")
                fee = calculate_session_fee(session, force_recompute_tier=force_tier)
                messages.success(request, f"第{session.session_number}次课费用重算完成: ¥{fee:.2f}")

            elif course_id:
                course = get_object_or_404(Course, id=course_id)
                if not _user_can_access_course(request.user, course):
                    return HttpResponseForbidden("无权限操作该课程")
                sessions = Session.objects.filter(course=course).order_by('-date')
                total_fee = sum(calculate_session_fee(s, force_recompute_tier=force_tier) for s in sessions)
                if sessions.exists():
                    messages.success(request, f"课程 '{course.course_name}' 的 {sessions.count()} 次课总费用: ¥{total_fee:.2f}")
                else:
                    messages.warning(request, f"课程 '{course.course_name}' 没有可计算的课次")

            elif calculate_all:
                courses = _allowed_courses_for(request.user)
                total_all_fee = 0.0
                total_sessions = 0
                for course in courses:
                    for s in Session.objects.filter(course=course):
                        total_all_fee += calculate_session_fee(s, force_recompute_tier=force_tier)
                        total_sessions += 1
                if total_sessions > 0:
                    messages.success(request, f"所辖 {total_sessions} 次课总费用: ¥{total_all_fee:.2f}")
                else:
                    messages.warning(request, "没有找到可计算的课次")
            else:
                messages.warning(request, "请选择课程或课次")

        except Exception as e:
            messages.error(request, f"计算费用时出错: {str(e)}")

        return self.get(request)


# ===================== 月度账单与对账 =====================
class MonthlyBillView(LoginRequiredMixin, View):
    """按月汇总每位学生的上课次数与应交学费，并支持一键导出月结 Excel。"""
    template_name = 'home/monthly_bills.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权限访问月度账单")
        return super().dispatch(request, *args, **kwargs)

    def _build_monthly_data(self, request, month_str, course_id, student_query):
        allowed_courses = _allowed_courses_for(request.user)
        if course_id:
            if not str(course_id).isdigit():
                raise PermissionError("无效的课程参数")
            course = get_object_or_404(Course, id=int(course_id))
            if not _user_can_access_course(request.user, course):
                raise PermissionError("无权限访问该课程")
            target_courses = Course.objects.filter(id=course.id)
        else:
            target_courses = allowed_courses

        year, month = map(int, month_str.split('-'))
        records_qs = (
            Attendance.objects.filter(
                session__course__in=target_courses,
                session__date__year=year,
                session__date__month=month,
            )
            .select_related('student', 'session__course', 'session__fee_calculation')
            .order_by('student__name', 'session__date', 'session__session_number')
        )
        if student_query:
            records_qs = records_qs.filter(
                Q(student__name__icontains=student_query) | Q(student__student_no__icontains=student_query)
            )

        student_map = {}
        grand_total = Decimal('0.00')
        total_billable_checkins = 0

        for rec in records_qs:
            sid = rec.student_id
            if sid not in student_map:
                student_map[sid] = {
                    'student': rec.student,
                    'courses': set(),
                    'billable_count': 0,
                    'trial_count': 0,
                    'non_billable_count': 0,
                    'total_amount': Decimal('0.00'),
                    'items': [],
                }
            entry = student_map[sid]
            entry['courses'].add(rec.session.course.course_name)

            fee_obj = getattr(rec.session, 'fee_calculation', None)
            enrolled_cnt = fee_obj.enrolled_count if fee_obj else 0
            unit_price = rec.unit_price if rec.unit_price is not None else (fee_obj.applicable_rate if fee_obj else Decimal('0.00'))

            if rec.status in BILLABLE_STATUSES:
                if rec.is_trial:
                    entry['trial_count'] += 1
                    amount = Decimal('0.00')
                else:
                    entry['billable_count'] += 1
                    total_billable_checkins += 1
                    amount = rec.calculated_fee if rec.calculated_fee is not None else unit_price
            else:
                entry['non_billable_count'] += 1
                amount = Decimal('0.00')

            entry['total_amount'] += amount
            grand_total += amount
            entry['items'].append({
                'date': rec.session.date,
                'course_name': rec.session.course.course_name,
                'session_number': rec.session.session_number,
                'enrolled_count': enrolled_cnt,
                'unit_price': float(unit_price or 0),
                'status_label': rec.get_status_display(),
                'is_trial': rec.is_trial,
                'amount': float(amount or 0),
            })

        summaries = []
        for sid, entry in student_map.items():
            entry['courses_display'] = '、'.join(sorted(entry['courses']))
            entry['total_amount_float'] = float(entry['total_amount'])
            summaries.append(entry)
        summaries.sort(key=lambda x: (-x['total_amount_float'], x['student'].name))

        return allowed_courses, summaries, float(grand_total), total_billable_checkins

    def get(self, request):
        month_str = request.GET.get('month') or date.today().strftime('%Y-%m')
        course_id = request.GET.get('course_id') or ''
        student_query = (request.GET.get('student_query') or '').strip()

        try:
            allowed_courses, summaries, grand_total, total_billable = self._build_monthly_data(
                request, month_str, course_id, student_query
            )
        except PermissionError as exc:
            return HttpResponseForbidden(str(exc))
        except ValueError:
            month_str = date.today().strftime('%Y-%m')
            allowed_courses, summaries, grand_total, total_billable = self._build_monthly_data(
                request, month_str, course_id, student_query
            )

        available_months = [
            d.strftime('%Y-%m')
            for d in Session.objects.filter(course__in=allowed_courses).dates('date', 'month', order='DESC')
        ]

        return render(request, self.template_name, {
            'role': _user_role(request.user),
            'is_admin_user': _is_admin(request.user),
            'courses': allowed_courses.order_by('course_name'),
            'month': month_str,
            'available_months': available_months,
            'selected_course_id': course_id,
            'student_query': student_query,
            'summaries': summaries,
            'grand_total': round(grand_total, 2),
            'total_billable': total_billable,
        })

    def post(self, request):
        month_str = request.POST.get('month') or date.today().strftime('%Y-%m')
        course_id = request.POST.get('course_id') or ''
        student_query = (request.POST.get('student_query') or '').strip()
        try:
            _, summaries, grand_total, _ = self._build_monthly_data(
                request, month_str, course_id, student_query
            )
        except PermissionError as exc:
            return HttpResponseForbidden(str(exc))

        return export_monthly_bills_excel(month_str, summaries, grand_total)


# ===================== Excel导出 =====================
class ExportExcelView(LoginRequiredMixin, View):
    template_name = 'home/export_excel.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权限导出报表")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        courses = _allowed_courses_for(request.user)
        professors = Professor.objects.all() if _is_admin(request.user) else Professor.objects.filter(user=request.user)
        return render(request, self.template_name, {
            'courses': courses,
            'professors': professors,
            'role': _user_role(request.user),
            'is_admin_user': _is_admin(request.user),
            'selected_course_id': request.GET.get('course_id', ''),
        })

    def post(self, request):
        course_id = request.POST.get('course_id')
        professor_id = request.POST.get('professor_id')
        start_date = request.POST.get('start_date')
        end_date = request.POST.get('end_date')
        include_per_session = request.POST.get('include_per_session') == 'on'

        allowed_courses = _allowed_courses_for(request.user)
        qs = Session.objects.filter(course__in=allowed_courses).order_by('-date', '-session_number')

        if course_id:
            if not str(course_id).isdigit():
                return HttpResponseForbidden("无效课程参数")
            course = get_object_or_404(Course, id=int(course_id))
            if not _user_can_access_course(request.user, course):
                return HttpResponseForbidden("无权限导出该课程")
            qs = qs.filter(course=course)

        if professor_id:
            if not str(professor_id).isdigit():
                return HttpResponseForbidden("无效教师参数")
            prof = get_object_or_404(Professor, id=int(professor_id))
            if not _is_admin(request.user) and prof.user_id != request.user.id:
                return HttpResponseForbidden("无权限导出其他教师的课程")
            qs = qs.filter(course__in=prof.courses.all())

        if start_date and end_date:
            qs = qs.filter(date__range=[start_date, end_date])

        try:
            return export_full_report(
                queryset=qs,
                include_per_session=include_per_session,
                user_is_admin=_is_admin(request.user),
            )
        except Exception as e:
            messages.error(request, f"导出Excel时出错: {str(e)}")
            return redirect('export_excel')


class ExportSelectedSessionsView(LoginRequiredMixin, View):
    """导出管理员选中的会话列表为Excel"""

    def post(self, request):
        if not _is_admin(request.user):
            return HttpResponseForbidden("仅管理员可执行此导出")
        session_ids = request.POST.getlist('session_ids')
        if not session_ids:
            messages.error(request, "请选择要导出的会话")
            return redirect('admin_dashboard')

        try:
            qs = Session.objects.filter(id__in=session_ids)
            return export_full_report(queryset=qs, include_per_session=True, user_is_admin=True)
        except Exception as e:
            messages.error(request, f"导出选中会话失败: {str(e)}")
            return redirect('admin_dashboard')


class ProfessorExportSelectedSessionsView(LoginRequiredMixin, View):
    """教师导出所选会话（严格校验课程归属）。"""

    def post(self, request):
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权导出")
        session_ids = request.POST.getlist('session_ids')
        if not session_ids:
            messages.error(request, "请选择要导出的会话")
            return redirect('professor_dashboard')

        allowed_courses = _allowed_courses_for(request.user)
        qs = Session.objects.filter(id__in=session_ids)
        if qs.exclude(course__in=allowed_courses).exists():
            return HttpResponseForbidden("包含无权访问的课次")

        try:
            return export_full_report(queryset=qs, include_per_session=True, user_is_admin=_is_admin(request.user))
        except Exception as e:
            messages.error(request, f"导出选中会话失败: {str(e)}")
            return redirect('professor_dashboard')


class ExportAttendanceDetailView(LoginRequiredMixin, View):
    """导出单个会话的详细签到表"""

    def get(self, request, session_id):
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权导出")
        session = get_object_or_404(Session, id=session_id)
        if not _user_can_access_course(request.user, session.course):
            return HttpResponseForbidden("无权限导出该课次")
        try:
            qs = Session.objects.filter(id=session_id)
            return export_full_report(queryset=qs, include_per_session=True, user_is_admin=_is_admin(request.user))
        except Exception as e:
            messages.error(request, f"导出详细签到表时出错: {str(e)}")
            return redirect('fee_calculation')


class StudentFeeSummaryView(LoginRequiredMixin, View):
    template_name = 'home/student_fee_summary.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权查看学生费用汇总")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        courses = _allowed_courses_for(request.user).prefetch_related('professors', 'students')
        students = Student.objects.filter(courses__in=courses).distinct().prefetch_related('courses')
        selected_course_id = request.GET.get('course_id') or ''
        sessions = (
            Session.objects.filter(course__in=courses)
            .select_related('course', 'fee_calculation')
            .prefetch_related('attendance_records')
            .order_by('-date')
        )
        return render(request, self.template_name, {
            'courses': courses,
            'students': students,
            'sessions': sessions,
            'course_id': selected_course_id,
            'role': _user_role(request.user),
            'is_admin_user': _is_admin(request.user),
        })

    def post(self, request):
        course_id = request.POST.get('course_id')
        student_id = request.POST.get('student_id')
        student_query = (request.POST.get('student_query') or '').strip()
        start_date = request.POST.get('start_date')
        end_date = request.POST.get('end_date')

        allowed_courses = _allowed_courses_for(request.user)
        if (not student_id or not str(student_id).strip().isdigit()) and student_query:
            matched = Student.objects.filter(courses__in=allowed_courses).filter(
                Q(name__iexact=student_query) | Q(student_no__iexact=student_query) | Q(name__icontains=student_query)
            ).distinct().first()
            if matched:
                student_id = str(matched.id)

        if not student_id or not str(student_id).strip().isdigit():
            messages.error(request, '请选择学生或输入学生姓名搜索')
            return redirect('student_fee_summary')

        student = get_object_or_404(Student, id=int(student_id))
        if not _is_admin(request.user) and not student.courses.filter(id__in=allowed_courses).exists():
            return HttpResponseForbidden("无权查看非所授课程的学生费用")

        sessions = (
            Session.objects.filter(attendance_records__student=student, course__in=allowed_courses)
            .select_related('course', 'fee_calculation')
            .prefetch_related('attendance_records')
            .order_by('-date', '-session_number')
            .distinct()
        )
        if course_id:
            if not str(course_id).isdigit():
                return HttpResponseForbidden("无效课程")
            course = get_object_or_404(Course, id=int(course_id))
            if not _user_can_access_course(request.user, course):
                return HttpResponseForbidden("无权访问该课程")
            sessions = sessions.filter(course=course)
        if start_date and end_date:
            sessions = sessions.filter(date__range=[start_date, end_date])

        detailed = []
        total_share = Decimal('0.00')
        for s in sessions:
            fee_obj = getattr(s, 'fee_calculation', None)
            session_fee = float(fee_obj.calculated_fee) if fee_obj else 0.0
            attendance_count = fee_obj.attendance_count if fee_obj else s.attendance_records.filter(status__in=BILLABLE_STATUSES, is_trial=False).count()
            rec = s.attendance_records.filter(student=student).first()
            attended = bool(rec and rec.status in BILLABLE_STATUSES)

            share = Decimal('0.00')
            if rec and rec.calculated_fee is not None:
                share = rec.calculated_fee
            elif attended and not (rec and rec.is_trial) and fee_obj:
                share = fee_obj.applicable_rate

            detailed.append({
                'session': s,
                'course': s.course,
                'date': s.date,
                'session_fee': session_fee,
                'attendance_count': attendance_count,
                'attended': attended,
                'share': float(share),
            })
            total_share += share

        students = Student.objects.filter(courses__in=allowed_courses).distinct()
        return render(request, self.template_name, {
            'detailed': detailed,
            'searched': True,
            'student': student,
            'course_id': course_id,
            'start_date': start_date,
            'end_date': end_date,
            'total_share': round(float(total_share), 2),
            'courses': allowed_courses,
            'students': students,
            'role': _user_role(request.user),
            'is_admin_user': _is_admin(request.user),
        })


class ExportStudentFeesView(LoginRequiredMixin, View):
    def post(self, request):
        if not (_is_admin(request.user) or _get_professor(request.user)):
            return HttpResponseForbidden("无权导出")
        student_id = request.POST.get('student_id')
        course_id = request.POST.get('course_id')
        start_date = request.POST.get('start_date')
        end_date = request.POST.get('end_date')

        if not student_id or not str(student_id).strip().isdigit():
            messages.error(request, '请选择学生')
            return redirect('student_fee_summary')

        student = get_object_or_404(Student, id=int(student_id))
        allowed_courses = _allowed_courses_for(request.user)
        if not _is_admin(request.user) and not student.courses.filter(id__in=allowed_courses).exists():
            return HttpResponseForbidden("无权导出该学生费用")

        qs = Session.objects.filter(attendance_records__student=student, course__in=allowed_courses).distinct().order_by('-date')
        if course_id and str(course_id).isdigit():
            course = get_object_or_404(Course, id=int(course_id))
            if not _user_can_access_course(request.user, course):
                return HttpResponseForbidden("无权访问该课程")
            qs = qs.filter(course=course)
        if start_date and end_date:
            qs = qs.filter(date__range=[start_date, end_date])

        try:
            return export_full_report(
                queryset=qs,
                student_id=student.id,
                include_student_share=True,
                user_is_admin=_is_admin(request.user),
            )
        except Exception as e:
            messages.error(request, f'导出学生费用失败: {str(e)}')
            return redirect('student_fee_summary')


# ===================== 系统状态 =====================
class SystemStatusView(LoginRequiredMixin, View):
    template_name = 'home/system_status.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not _is_admin(request.user):
            return HttpResponseForbidden("仅管理员可查看系统状态")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        import django
        from django.conf import settings as django_settings
        status_info = {
            '系统版本': 'Snappy Attendance v2.1',
            '运行模式': getattr(django_settings, 'APP_MODE', 'local'),
            'Python版本': f'Python {platform.python_version()}',
            'Django版本': f'Django {django.get_version()}',
            '数据库引擎': django_settings.DATABASES['default']['ENGINE'].split('.')[-1],
        }
        model_status = {
            'AttendanceRateRule': '✓ 已定义',
            'CourseEnrollment': '✓ 已定义',
            'SessionFee': '✓ 已定义',
            'Excel导出功能': '✓ 已配置' if HAS_EXCEL_EXPORT else '✗ 未配置',
            'calculate_fee方法': '✓ 已定义' if hasattr(Session, 'calculate_fee') else '✗ 未定义',
        }
        return render(request, self.template_name, {
            'status_info': status_info,
            'model_status': model_status,
            'is_professor': _get_professor(request.user) is not None,
            'role': 'admin',
        })


@login_required
@require_http_methods(["GET"])
def student_search(request):
    """AJAX: 返回与查询匹配的所辖课程学生（JSON）"""
    if not (_is_admin(request.user) or _get_professor(request.user)):
        return JsonResponse({'error': '无权限'}, status=403)

    q = request.GET.get('q', '').strip()
    course_id = request.GET.get('course_id')
    if not q:
        return JsonResponse({'results': []})

    allowed_courses = _allowed_courses_for(request.user)
    students_qs = Student.objects.filter(courses__in=allowed_courses).distinct()

    if course_id and str(course_id).isdigit():
        course = get_object_or_404(Course, id=int(course_id))
        if not _user_can_access_course(request.user, course):
            return JsonResponse({'error': '无权访问该课程'}, status=403)
        students_qs = students_qs.filter(courses=course)

    matches = students_qs.filter(Q(name__icontains=q) | Q(student_no__icontains=q)).order_by('name')[:15]
    return JsonResponse({
        'results': [{'id': s.id, 'name': s.name, 'student_no': s.student_no or ''} for s in matches]
    })
