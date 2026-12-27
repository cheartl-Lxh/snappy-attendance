import os
import platform
import sqlite3
import tempfile
from datetime import date, datetime
from decimal import Decimal

import django
from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from ..models import AttendanceRateRule, Course, CourseEnrollment, CourseTimeSlot, Professor, Session
from ..utils.fee_calculation import BILLABLE_STATUSES, calculate_session_fee
from .common import HAS_EXCEL_EXPORT, _get_professor, _is_admin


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

        elif action == 'reset_password':
            user_id = request.POST.get('user_id')
            new_password = request.POST.get('new_password') or ''
            target = get_object_or_404(User, id=user_id)
            if len(new_password) < 6:
                messages.error(request, "重置密码至少需要 6 个字符")
            else:
                target.set_password(new_password)
                target.save(update_fields=['password'])
                messages.success(request, f"已重置账号「{target.username}」的登录密码")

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
        sessions_qs = Session.objects.all()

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


class RateRulesView(LoginRequiredMixin, View):
    """管理员专用：单价档位规则与参考时段配置（支持增删改 + 生效日期）。"""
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


class SystemStatusView(LoginRequiredMixin, View):
    template_name = 'home/system_status.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not _is_admin(request.user):
            return HttpResponseForbidden("仅管理员可查看系统状态")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        db_engine = django_settings.DATABASES['default']['ENGINE'].split('.')[-1]
        status_info = {
            '系统版本': 'Snappy Attendance v2.2',
            '运行模式': getattr(django_settings, 'APP_MODE', 'local'),
            'Python版本': f'Python {platform.python_version()}',
            'Django版本': f'Django {django.get_version()}',
            '数据库引擎': db_engine,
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
            'is_sqlite': db_engine == 'sqlite3',
            'is_professor': _get_professor(request.user) is not None,
            'role': 'admin',
        })


class DatabaseBackupView(LoginRequiredMixin, View):
    """管理员专用：使用 SQLite 在线备份 API 导出一致性数据库快照。"""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not _is_admin(request.user):
            return HttpResponseForbidden("仅管理员可导出数据库备份")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        db_cfg = django_settings.DATABASES['default']
        if not db_cfg['ENGINE'].endswith('sqlite3'):
            messages.warning(request, "当前为外置云端数据库，请通过数据库控制台或 pg_dump/mysqldump 备份")
            return redirect('system_status')

        db_path = str(db_cfg['NAME'])
        if db_path == ':memory:' or not os.path.exists(db_path):
            messages.error(request, "未找到可导出的 SQLite 数据库文件")
            return redirect('system_status')

        fd, tmp_path = tempfile.mkstemp(suffix='.sqlite3')
        os.close(fd)
        src_conn = None
        dst_conn = None
        try:
            src_conn = sqlite3.connect(db_path)
            dst_conn = sqlite3.connect(tmp_path)
            src_conn.backup(dst_conn)
            dst_conn.close()
            dst_conn = None
            src_conn.close()
            src_conn = None
            with open(tmp_path, 'rb') as f:
                data = f.read()
        finally:
            if dst_conn is not None:
                dst_conn.close()
            if src_conn is not None:
                src_conn.close()
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

        filename = f"snappy_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sqlite3"
        resp = HttpResponse(data, content_type='application/octet-stream')
        resp['Content-Disposition'] = f'attachment; filename="{filename}"'
        return resp
