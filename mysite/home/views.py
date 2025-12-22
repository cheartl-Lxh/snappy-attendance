import requests
import json  # 补充JSON模块导入
import time
from datetime import datetime, timedelta
import platform

from django.views import View
from django.http import HttpResponse, JsonResponse  # 补充HttpResponse导入
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout  # 补充认证相关导入
from django.contrib.auth.models import User  # 补充User模型导入
from django.utils import timezone
from django.contrib import messages
from django.db.models import Max, Q, Count, Sum
from django.conf import settings
from django.shortcuts import get_object_or_404, render, redirect
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.views.decorators.http import require_http_methods
import pandas as pd
from io import BytesIO
from decimal import Decimal

# 验证码相关导入
from captcha.models import CaptchaStore
from captcha.helpers import captcha_image_url

# 导入业务模型
from .models import Student, Professor, Course, Session, Attendance
try:
    from .models import AttendanceRateRule, SessionFee, CourseTimeSlot
    HAS_NEW_MODELS = True
except ImportError:
    HAS_NEW_MODELS = False

# 检查Excel导出工具
try:
    from .utils.excel_export import export_full_report
    HAS_EXCEL_EXPORT = True
except ImportError:
    HAS_EXCEL_EXPORT = False

# ===================== 验证码核心功能 =====================
def captcha():
    """生成验证码（返回hashkey和图片URL）"""
    hashkey = CaptchaStore.generate_key()   # 验证码答案
    image_url = captcha_image_url(hashkey)  # 验证码图片地址
    captcha_data = {'hashkey': hashkey, 'image_url': image_url}
    return captcha_data

def refresh_captcha(request):
    """刷新验证码接口（返回JSON）"""
    return HttpResponse(json.dumps(captcha()), content_type='application/json')

def jarge_captcha(captchaStr, captchaHashkey):
    """验证验证码是否正确"""
    if captchaStr and captchaHashkey:
        try:
            get_captcha = CaptchaStore.objects.get(hashkey=captchaHashkey)
            if get_captcha.response == captchaStr.lower():
                return True
        except CaptchaStore.DoesNotExist:
            return False
    return False

# ===================== 登录/注册功能 =====================
def login(request):
    """登录页面（生成验证码）"""
    captcha_data = captcha()  # 简化验证码生成逻辑
    return render(request, 'home/login.html', {'captcha': captcha_data})
def logout(request):
    auth_logout(request)
    return redirect('/login/')

def auth_register(request):
    """用户注册功能"""
    if request.method == 'POST':
        username = request.POST.get('username')  # 修复空格错误
        password = request.POST.get('password')
        password2 = request.POST.get('password2')
        email = request.POST.get('email')

        # 校验密码一致性
        if password != password2:
            message = {'msg': '两次密码不一致，请重新输入!'}
            return render(request, 'home/auth_register.html', {'message': message})
        
        # 校验用户名是否存在
        if User.objects.filter(username=username).exists():
            message = {'msg': '用户名已经存在，请重新输入!'}
            return render(request, 'home/auth_register.html', {'message': message})
        
        # 创建新用户
        user = User.objects.create_user(
            username=username,
            is_active=True,  # 改为激活状态（无需邮件验证）
            password=password,
            email=email
        )
        user.save()
        messages.success(request, "注册成功！请登录")
        return redirect('login')
    
    # GET请求返回注册页面
    return render(request, 'home/auth_register.html')

def userauth(request):
    """登录认证（校验验证码+用户名密码）"""
    if request.method != 'POST':
        return redirect('login')
    
    username = request.POST.get('username')
    password = request.POST.get('password')
    captcha_str = request.POST.get('captcha')
    hashkey = request.POST.get('hashkey')

    # 1. 校验验证码
    if not jarge_captcha(captcha_str, hashkey):
        message = {'msg': '验证码错误!!!'}
        captcha_data = captcha()  # 重新生成验证码
        return render(request, 'home/login.html', {'message': message, 'captcha': captcha_data})
    
    # 2. 校验用户名密码
    user = authenticate(username=username, password=password)
    if user:
        auth_login(request, user)  # 修复auth.login为auth_login（避免命名冲突）
        return redirect('home')
    else:
        message = {'msg': '用户名或密码错误!!!'}
        captcha_data = captcha()  # 重新生成验证码
        return render(request, 'home/login.html', {'message': message, 'captcha': captcha_data})

# ===================== 健康检查接口 =====================
def health_check(request):
    """简单的健康检查端点"""
    return JsonResponse({
        'status': 'healthy',
        'timestamp': time.time(),
        'message': '服务器运行正常'
    })

# ===================== 首页视图 =====================
class HomeView(View):
    template_name = "home/main.html"
    
    def get(self, request):
        context = {}
        role = "user"
        
        if request.user.is_authenticated:
            if request.user.is_superuser:
                role = "admin"
            elif Professor.objects.filter(user=request.user).exists():
                role = "professor"
        
        context["role"] = role
        return render(request, self.template_name, context)

# ===================== 管理员仪表盘 =====================
class AdminDashboardView(LoginRequiredMixin, View):
    template_name = 'home/admin_dashboard.html'
    
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            messages.error(request, "仅管理员可访问此页面！")
            return redirect('home')
        return super().dispatch(request, *args, **kwargs)
    
    def get(self, request):
        # 支持按教师和时间范围筛选课程/会话
        context = {}
        professor_id = request.GET.get('professor_id')
        start_date = request.GET.get('start_date')
        end_date = request.GET.get('end_date')

        # Course 与 Professor 为多对多，related_name='professors'
        courses_qs = Course.objects.all().prefetch_related('professors')
        sessions_qs = Session.objects.all().select_related('course')

        if professor_id:
            try:
                prof = Professor.objects.get(id=professor_id)
                courses_qs = courses_qs.filter(id__in=prof.courses.values_list('id', flat=True))
                sessions_qs = sessions_qs.filter(course__in=courses_qs)
            except Professor.DoesNotExist:
                pass

        if start_date and end_date:
            sessions_qs = sessions_qs.filter(date__range=[start_date, end_date])

        context['total_courses'] = courses_qs.count()
        context['total_professors'] = Professor.objects.count()
        context['total_sessions'] = sessions_qs.count()
        context['total_attendance_records'] = Attendance.objects.filter(session__in=sessions_qs).count()
        
        # 按课程统计出勤（在筛选后的课程范围内）
        course_attendance = []
        for course in courses_qs:
            total_students = Student.objects.filter(courses=course).count()
            attended_students = Attendance.objects.filter(
                session__course=course,
                status__in=['已签到', 'present', 'late']
            ).count()
            course_attendance.append({
                'id': course.id,
                'name': course.course_name,
                'total': total_students,
                'attended': attended_students,
                'rate': (attended_students / total_students * 100) if total_students > 0 else 0
            })
        context['course_attendance'] = course_attendance

        # 供模板使用的筛选数据
        context['professors'] = Professor.objects.all()
        context['selected_professor'] = int(professor_id) if professor_id else None
        context['start_date'] = start_date
        context['end_date'] = end_date
        context['filtered_sessions'] = sessions_qs.order_by('-date')[:200]
        
        return render(request, self.template_name, context)

# ===================== 教师仪表盘 =====================
class ProfessorDashboardView(LoginRequiredMixin, View):
    template_name = 'home/professor_dashboard.html'
    
    def get(self, request):
        context = {}
        if request.user.is_authenticated:
            professor = get_object_or_404(Professor, user=request.user)
            classes = professor.courses.all()
            context["classes"] = classes
            context["professor"] = professor
            
            # 处理课程选择
            course_id = request.GET.get('course_id')
                        
            # 如果未指定课程，默认选择教师的第一门课程（便于显示签到记录）
            if course_id:
                try:
                    selected_course = get_object_or_404(Course, id=course_id)
                    # 验证教师是否有权限访问这个课程
                    if selected_course in classes:
                        context["selected_course"] = selected_course
                        # 获取该课程的所有学生
                        students = Student.objects.filter(courses=selected_course)
                        context["students"] = students
                        # 支持按学生筛选（允许通过 student_id 或 student_query 文本匹配学生名）
                        student_id = request.GET.get('student_id')
                        student_query = request.GET.get('student_query')
                        # 如果没有传 student_id，但提供了 student_query，则尝试通过姓名或id解析
                        if not student_id and student_query:
                            sel = None
                            # 尝试按精确 id
                            try:
                                sid = int(student_query)
                                sel = Student.objects.filter(id=sid).first()
                            except Exception:
                                sel = None
                            if not sel:
                                # 按姓名精确匹配，再按包含匹配
                                sel = Student.objects.filter(courses=selected_course, name__iexact=student_query).first()
                            if not sel:
                                sel = Student.objects.filter(courses=selected_course, name__icontains=student_query).first()
                            if sel:
                                student_id = str(sel.id)
                                # 保证 student_query 在模板中回显
                                context['student_query'] = student_query
                        else:
                            context['student_query'] = student_query
                        start_date = request.GET.get('start_date')
                        end_date = request.GET.get('end_date')
                        context['selected_student_id'] = int(student_id) if student_id else None
                        context['start_date'] = start_date
                        context['end_date'] = end_date
                        if student_id:
                            try:
                                sel_student = Student.objects.get(id=student_id)
                                # 查找该学生在本课程相关会话，支持按日期范围筛选
                                sessions = Session.objects.filter(course=selected_course).order_by('-date', '-session_number')
                                if start_date and end_date:
                                    sessions = sessions.filter(date__range=[start_date, end_date])
                                student_details = []
                                total_share = 0.0
                                for s in sessions:
                                    fee_obj = getattr(s, 'fee_calculation', None)
                                    session_fee = float(fee_obj.calculated_fee) if fee_obj else float(s.calculate_fee() or 0)
                                    attendance_count = fee_obj.attendance_count if fee_obj else s.attendance_records.filter(status__in=['present','late']).count()
                                    attended = s.attendance_records.filter(student=sel_student, status__in=['present','late']).exists()
                                    share = 0.0
                                    if attended and attendance_count and attendance_count>0:
                                        share = session_fee / attendance_count
                                    student_details.append({
                                        'session': s,
                                        'date': s.date,
                                        'session_fee': session_fee,
                                        'attendance_count': attendance_count,
                                        'attended': attended,
                                        'share': round(share,2),
                                    })
                                    total_share += share

                                context['selected_student'] = sel_student
                                context['student_details'] = student_details
                                context['student_total_share'] = round(total_share,2)
                            except Student.DoesNotExist:
                                context['selected_student'] = None
                                context['student_details'] = []
                                context['student_total_share'] = 0.0
                        # 获取该课程的所有签到记录
                        attendance_records = Attendance.objects.filter(
                            student__courses=selected_course
                        ).select_related('student').order_by('-timestamp')
                        context["attendance_records"] = attendance_records
                        
                        # 获取该课程的所有会话（用于补录）
                        sessions = Session.objects.filter(course=selected_course).order_by('-date', '-session_number')
                        context["sessions"] = sessions
                        # 为补录下拉准备单独列表（最多200条）
                        context['sessions_for_select'] = sessions[:200]
                        # 分页主会话列表（供模板 sessions_page 使用）
                        try:
                            page = int(request.GET.get('page', 1))
                        except (ValueError, TypeError):
                            page = 1
                        paginator = Paginator(sessions, 3)
                        try:
                            context['sessions_page'] = paginator.page(page)
                        except (EmptyPage, PageNotAnInteger):
                            context['sessions_page'] = paginator.page(1)
                except Course.DoesNotExist:
                    pass
            else:
                # 显示总表 - 所有课程的所有会话
                all_sessions = []
                for course in classes:
                    sessions = Session.objects.filter(course=course).order_by('-date')
                    for session in sessions:
                        # 计算该会话的出勤统计
                        total_students = Student.objects.filter(courses=course).count()
                        attended_count = Attendance.objects.filter(
                                session=session,
                                status__in=['present', 'late']
                            ).count()
                        absent_count = total_students - attended_count
                        
                        # 计算费用
                        fee = session.calculate_fee()
                        
                        # 计算出勤率
                        attendance_rate = (attended_count / total_students * 100) if total_students > 0 else 0
                        
                        all_sessions.append({
                            'course': course,
                            'session': session,
                            'total_students': total_students,
                            'attended_count': attended_count,
                            'absent_count': absent_count,
                            'attendance_rate': attendance_rate,
                            'fee': fee
                        })
                
                # 按日期排序
                all_sessions.sort(key=lambda x: x['session'].date, reverse=True)
                context["all_sessions"] = all_sessions
                # 计算所有会话的总费用并传递到模板
                try:
                    total_fee = sum([float(x.get('fee') or 0) for x in all_sessions])
                except Exception:
                    total_fee = 0.0
                context['all_sessions_total_fee'] = round(total_fee, 2)
        
                # 对所选课程的会话做分页（如果是通过course_id访问）
                if context.get('sessions') is not None:
                    sessions_qs = context['sessions']
                    try:
                        page = int(request.GET.get('page', 1))
                    except (ValueError, TypeError):
                        page = 1
                    paginator = Paginator(sessions_qs, 3)
                    try:
                        context['sessions_page'] = paginator.page(page)
                    except (EmptyPage, PageNotAnInteger):
                        context['sessions_page'] = paginator.page(1)

                # 为补录下拉准备单独列表（最多200条）
                if context.get('sessions') is not None:
                    context['sessions_for_select'] = context['sessions'][:200]

                # 学生明细分页（如存在）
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

        return render(request, self.template_name, context)
    
    def post(self, request):
        action = request.POST.get('action')
        course_id = request.POST.get('course_id')
        
        if action == 'bulk_record_attendance':
            return self._bulk_record_attendance(request)
        elif action == 'makeup_record_attendance':
            return self._makeup_record_attendance(request)
        elif action == 'add_student':
            return self._add_student(request)
        elif action == 'delete_attendance':
            return self._delete_attendance(request)
        
        messages.error(request, "未知的操作")
        return redirect('professor_dashboard')
    
    def _bulk_record_attendance(self, request):
        """批量记录学生签到 - 每次录入创建新的会话"""
        course_id = request.POST.get('course_id')
        student_names_text = request.POST.get('student_names')
        attendance_time_str = request.POST.get('attendance_time')
        status = request.POST.get('status')
        
        try:
            course = get_object_or_404(Course, id=course_id)
            # 验证教师权限
            professor = get_object_or_404(Professor, user=request.user)
            if course not in professor.courses.all():
                messages.error(request, "无权限访问此课程")
                return redirect('professor_dashboard')
            
            # 解析学生名字字符串
            import re
            # 使用正则表达式分割，支持中文逗号、英文逗号、空格、换行
            student_names = re.split(r'[，, \n\r]+', student_names_text.strip())
            # 过滤掉空字符串
            student_names = [name.strip() for name in student_names if name.strip()]
            
            if not student_names:
                messages.warning(request, "请输入至少一个学生姓名")
                return redirect(f"{request.path}?course_id={course_id}")
            
            # 解析时间
            from datetime import datetime
            attendance_time = datetime.fromisoformat(attendance_time_str.replace('T', ' '))
            
            # 创建新的会话（每次录入都相当于一次课）
            session = Session.objects.create_new_session(course, attendance_time.date())
            # 如果传入会话开始/结束时间，保存到会话（表单字段: session_start_time, session_end_time）
            start_time_str = request.POST.get('session_start_time')
            end_time_str = request.POST.get('session_end_time')
            try:
                if start_time_str:
                    from datetime import datetime
                    session.start_time = datetime.strptime(start_time_str, '%H:%M').time()
                if end_time_str:
                    from datetime import datetime
                    session.end_time = datetime.strptime(end_time_str, '%H:%M').time()
                session.save()
            except Exception:
                pass
            
            # 处理每个学生
            success_count = 0
            created_students = []
            
            for student_name in student_names:
                if not student_name:
                    continue
                
                # 查找或创建学生
                student, created = Student.objects.get_or_create(
                    name=student_name,
                    defaults={'user': None}
                )
                
                if created:
                    created_students.append(student_name)
                
                # 如果是新学生或学生不在课程中，添加到课程
                if course not in student.courses.all():
                    student.courses.add(course)
                
                # 创建签到记录
                attendance = Attendance.objects.create(
                    student=student,
                    date=attendance_time.date(),
                    timestamp=attendance_time,
                    session=session,
                    status=status
                )
                
                success_count += 1
            # 计算本次会话的费用并回填每个学生的分摊费用
            try:
                if hasattr(session, 'calculate_fee'):
                    session.calculate_fee()
                fee_obj = getattr(session, 'fee_calculation', None)
                session_fee = Decimal(str(fee_obj.calculated_fee)) if fee_obj and fee_obj.calculated_fee is not None else Decimal('0')
                attend_qs = session.attendance_records.filter(status__in=['present', 'late'])
                attendance_count = attend_qs.count()
                if attendance_count > 0 and session_fee > 0:
                    per_share = (session_fee / Decimal(attendance_count)).quantize(Decimal('0.01'))
                else:
                    per_share = Decimal('0.00')

                for att in attend_qs:
                    att.calculated_fee = per_share
                    att.save()
            except Exception:
                pass
            # 生成消息
            message_parts = [f"成功创建新课次并记录 {success_count} 个学生的签到"]
            if created_students:
                message_parts.append(f"新增学生: {', '.join(created_students)}")
            messages.success(request, "；".join(message_parts))
            
        except Exception as e:
            messages.error(request, f"批量记录签到失败: {str(e)}")
        
        return redirect(f"{request.path}?course_id={course_id}")
    
    def _makeup_record_attendance(self, request):
        """补录学生签到 - 为已存在的会话添加遗漏的学生"""
        session_id = request.POST.get('session_id')
        student_names_text = request.POST.get('makeup_student_names')
        attendance_time_str = request.POST.get('makeup_attendance_time')
        status = request.POST.get('makeup_status')
        
        try:
            session = get_object_or_404(Session, id=session_id)
            course = session.course
            
            # 验证教师权限
            professor = get_object_or_404(Professor, user=request.user)
            if course not in professor.courses.all():
                messages.error(request, "无权限访问此课程")
                return redirect('professor_dashboard')
            
            # 解析学生名字字符串
            import re
            student_names = re.split(r'[，, \n\r]+', student_names_text.strip())
            student_names = [name.strip() for name in student_names if name.strip()]
            
            if not student_names:
                messages.warning(request, "请输入至少一个学生姓名")
                return redirect(f"{request.path}?course_id={course.id}")
            
            # 解析时间
            from datetime import datetime
            attendance_time = datetime.fromisoformat(attendance_time_str.replace('T', ' '))
            
            # 处理每个学生
            success_count = 0
            created_students = []
            
            for student_name in student_names:
                if not student_name:
                    continue
                
                # 查找或创建学生
                student, created = Student.objects.get_or_create(
                    name=student_name,
                    defaults={'user': None}
                )
                
                if created:
                    created_students.append(student_name)
                
                # 如果是新学生或学生不在课程中，添加到课程
                if course not in student.courses.all():
                    student.courses.add(course)
                
                # 检查是否已经存在该学生的签到记录
                existing_attendance = Attendance.objects.filter(
                    student=student,
                    session=session
                ).first()
                
                if existing_attendance:
                    # 更新现有记录
                    existing_attendance.timestamp = attendance_time
                    existing_attendance.status = status
                    existing_attendance.save()
                else:
                    # 创建新的签到记录
                    Attendance.objects.create(
                        student=student,
                        date=session.date,
                        timestamp=attendance_time,
                        session=session,
                        status=status
                    )
                
                success_count += 1
            # 如果补录时有会话时间字段，尝试更新会话时间
            start_time_str = request.POST.get('session_start_time') or request.POST.get('makeup_start_time')
            end_time_str = request.POST.get('session_end_time') or request.POST.get('makeup_end_time')
            try:
                if start_time_str:
                    from datetime import datetime
                    session.start_time = datetime.strptime(start_time_str, '%H:%M').time()
                if end_time_str:
                    from datetime import datetime
                    session.end_time = datetime.strptime(end_time_str, '%H:%M').time()
                session.save()
            except Exception:
                pass
            # 补录后重新计算会话费用并回填学生分摊
            try:
                if hasattr(session, 'calculate_fee'):
                    session.calculate_fee()
                fee_obj = getattr(session, 'fee_calculation', None)
                session_fee = Decimal(str(fee_obj.calculated_fee)) if fee_obj and fee_obj.calculated_fee is not None else Decimal('0')
                attend_qs = session.attendance_records.filter(status__in=['present', 'late'])
                attendance_count = attend_qs.count()
                if attendance_count > 0 and session_fee > 0:
                    per_share = (session_fee / Decimal(attendance_count)).quantize(Decimal('0.01'))
                else:
                    per_share = Decimal('0.00')

                for att in attend_qs:
                    att.calculated_fee = per_share
                    att.save()
            except Exception:
                pass
            
            # 生成消息
            message_parts = [f"成功补录 {success_count} 个学生的签到"]
            if created_students:
                message_parts.append(f"新增学生: {', '.join(created_students)}")
            messages.success(request, "；".join(message_parts))
            
        except Exception as e:
            messages.error(request, f"补录签到失败: {str(e)}")
        
        return redirect(f"{request.path}?course_id={course.id}")
    
    def _add_student(self, request):
        """添加新学生到课程"""
        course_id = request.POST.get('course_id')
        student_name = request.POST.get('student_name')
        
        try:
            course = get_object_or_404(Course, id=course_id)
            # 验证教师权限
            professor = get_object_or_404(Professor, user=request.user)
            if course not in professor.courses.all():
                messages.error(request, "无权限访问此课程")
                return redirect('professor_dashboard')
            
            # 创建学生
            student, created = Student.objects.get_or_create(
                name=student_name,
                defaults={'user': None}
            )
            
            # 添加到课程
            if course not in student.courses.all():
                student.courses.add(course)
                messages.success(request, f"已添加学生 {student_name} 到课程")
            else:
                messages.info(request, f"学生 {student_name} 已在课程中")
            
        except Exception as e:
            messages.error(request, f"添加学生失败: {str(e)}")
        
        return redirect(f"{request.path}?course_id={course_id}")
    
    def _delete_attendance(self, request):
        """删除签到记录"""
        record_id = request.POST.get('record_id')
        course_id = request.POST.get('course_id')
        
        try:
            attendance = get_object_or_404(Attendance, id=record_id)
            # 验证教师权限（通过课程权限）
            professor = get_object_or_404(Professor, user=request.user)
            if attendance.student.courses.filter(professor=professor).exists():
                student_name = attendance.student.name
                attendance.delete()
                messages.success(request, f"已删除 {student_name} 的签到记录")
            else:
                messages.error(request, "无权限删除此记录")
            
        except Exception as e:
            messages.error(request, f"删除记录失败: {str(e)}")
        
        return redirect(f"{request.path}?course_id={course_id}")

# ===================== 考勤码展示视图 =====================
# class DisplayCodesView(View):
#     template_name = 'home/attendance.html'

#     def get(self, request):
#         context = {}
#         selected_class_id = request.session.get('selected_class_id')
#         selected_class = get_object_or_404(Course, id=selected_class_id)
#         students = Student.objects.filter(courses=selected_class)
        
#         context["selected_class"] = selected_class
#         context["students"] = students
#         context["current_session"] = request.session["session_number"]

#         return render(request, self.template_name, context)

# ===================== 考勤管理视图 =====================
class AttendanceManagementView(LoginRequiredMixin, View):  
    template_name = "home/attendance_management.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.error(request, "请先登录！")
            return redirect('login')
        if not (request.user.is_superuser or Professor.objects.filter(user=request.user).exists()):
            messages.error(request, "无权限访问考勤管理页面！")
            return redirect('home')
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        context = {}
        class_id = request.session.get('selected_class_id')
        session_number = request.session.get('session_number') 

        selected_class = get_object_or_404(Course, id=class_id)
        session = get_object_or_404(Session, course=selected_class, session_number=session_number)

        # 非管理员权限校验
        if not request.user.is_superuser:
            professor = get_object_or_404(Professor, user=request.user)
            if selected_class not in professor.courses.all():
                messages.error(request, "仅可管理自己授课的课程！")
                return redirect('professor_dashboard')

        students_data = []
        for student in Student.objects.filter(courses=selected_class):
            attendance_record = Attendance.objects.filter(student=student, session=session).first()
            status = attendance_record.status if attendance_record else 'absent'
            students_data.append({
                'id': student.id,
                'name': student.name,
                'status': status,
            })

        context['selected_class'] = selected_class
        context['current_session'] = session
        context['attendance_records'] = students_data
        
        return render(request, self.template_name, context)

    def post(self, request):
        context = {}
        class_id = request.session.get('selected_class_id')
        session_number = request.session.get('session_number')
        
        course = get_object_or_404(Course, id=class_id) 
        session = get_object_or_404(Session, course=course, session_number=session_number)

        # 非管理员权限校验
        if not request.user.is_superuser:
            professor = get_object_or_404(Professor, user=request.user)
            if course not in professor.courses.all():
                messages.error(request, "仅可管理自己授课的课程！")
                return redirect('professor_dashboard')

        action = request.POST.get('action')

        if action == 'add_student':
            # 添加新学生
            new_student_name = request.POST.get('new_student_name', '').strip()
            if new_student_name:
                # 检查学生是否已存在
                student, created = Student.objects.get_or_create(
                    name=new_student_name,
                    defaults={'user': None}  # 学生没有关联用户
                )
                # 如果是新创建的学生或学生还没有选这门课，添加到课程
                if created or course not in student.courses.all():
                    student.courses.add(course)
                    messages.success(request, f"学生 '{new_student_name}' 已添加成功！")
                else:
                    messages.info(request, f"学生 '{new_student_name}' 已存在于本课程中。")
            else:
                messages.error(request, "请输入有效的学生姓名。")
            
            # 重新加载页面
            return self.get(request)

        elif action == 'save_attendance':
            # 保存考勤记录
            for student in Student.objects.filter(courses=course):
                status = request.POST.get(f'status_{student.id}', 'absent')
                Attendance.objects.update_or_create(
                        student=student,
                        session=session,
                        defaults={'status': status}
                    )

            request.session['signin_time'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            context["class"] = course.course_name
            context["is_professor"] = True

            messages.success(request, "考勤记录已保存！")
            return render(request, "home/confirmation.html", context)

        # 默认返回当前页面
        return self.get(request)

# ===================== 确认页面视图 =====================
class ConfirmationView(LoginRequiredMixin, View):
    template_name = "home/confirmation.html"
    
    def get(self, request):
        context = {}
        class_id = request.session.get('selected_class_id')
        course = get_object_or_404(Course, id=class_id)
        
        context["class"] = course.course_name
        context["is_professor"] = False
        
        return render(request, self.template_name, context)

# ===================== 教师考勤记录视图 =====================
class ProfessorAttendanceView(LoginRequiredMixin, View):
    template_name = 'home/professor_attendance.html'

    def get(self, request):
        context = {}
        professor = get_object_or_404(Professor, user=request.user)
        sessions = Session.objects.filter(course__in=professor.courses.all()).order_by('-date')
        
        context['courses'] = professor.courses.all()
        context['sessions'] = sessions
        
        return render(request, self.template_name, context)

    def post(self, request):
        context = {}
        selected_course_id = request.POST.get('selected_course')
        selected_session_number = request.POST.get('selected_session')
        
        course = get_object_or_404(Course, id=selected_course_id)
        session = get_object_or_404(Session, course=course, session_number=selected_session_number)
        professor = get_object_or_404(Professor, user=request.user)
        
        sessions = Session.objects.filter(course__in=professor.courses.all()).order_by('-date')
        
        context['attendance_records'] = Attendance.objects.filter(session=session)
        context['selected_course'] = course
        context['selected_session'] = session
        context['sessions'] = sessions
        context['courses'] = professor.courses.all()

        return render(request, self.template_name, context)

# ===================== Azure函数调用 =====================
def get_azure_function_headers(function_type='generate'):
    """获取Azure Functions请求头"""
    headers = {
        'Content-Type': 'application/json',
        'User-Agent': 'SNAPPY-ATTENDANCE-Django'
    }
    
    if function_type == 'generate' and hasattr(settings, 'GENERATE_CODE_KEY'):
        headers['x-functions-key'] = settings.GENERATE_CODE_KEY
    elif function_type == 'delete' and hasattr(settings, 'DELETE_CODES_KEY'):
        headers['x-functions-key'] = settings.DELETE_CODES_KEY
    elif function_type == 'validate' and hasattr(settings, 'VALIDATE_CODE_KEY'):
        headers['x-functions-key'] = settings.VALIDATE_CODE_KEY
    
    return headers

def call_azure_function_with_retry(url, params=None, data=None, method='GET', max_retries=2):
    """带重试机制的Azure Functions调用"""
    for attempt in range(max_retries):
        try:
            headers = get_azure_function_headers()
            
            if method.upper() == 'GET':
                response = requests.get(url, params=params, headers=headers, timeout=10)
            elif method.upper() == 'POST':
                response = requests.post(url, json=data, headers=headers, timeout=10)
            else:
                return {'success': False, 'error': f'不支持的 HTTP 方法: {method}'}
            
            if response.status_code == 200:
                try:
                    return response.json()
                except:
                    return {'success': True, 'response': response.text}
            elif response.status_code == 404:
                return {'success': False, 'error': 'Azure Function 端点不存在'}
            else:
                return {
                    'success': False, 
                    'error': f'HTTP {response.status_code}: {response.text[:100]}'
                }
                
        except requests.exceptions.ConnectionError:
            if attempt < max_retries - 1:
                time.sleep(1 * (attempt + 1))
                continue
            return {'success': False, 'error': '无法连接到 Azure Functions'}
        except requests.exceptions.Timeout:
            return {'success': False, 'error': '请求超时'}
        except Exception as e:
            return {'success': False, 'error': str(e)}
    
    return {'success': False, 'error': '重试次数用尽'}

# def call_azure_function(request):
#     """调用Azure Function生成考勤码（模拟实现）"""
#     try:
#         course_id = request.GET.get('course_id', 'unknown')
        
#         # 生成6位数字验证码
#         code = f"{random.randint(100000, 999999)}"
#         expires_at = datetime.now() + timedelta(minutes=15)
        
#         response_data = {
#             'success': True,
#             'code': code,
#             'code_id': f"code_{int(time.time())}_{code}",
#             'expires_at': expires_at.strftime('%Y-%m-%d %H:%M:%S'),
#             'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
#             'course_id': course_id,
#             'mock': True,
#             'source': 'mock_fallback'
#         }
        
#         return JsonResponse(response_data)
        
#     except Exception as e:
#         return JsonResponse({
#             'success': False,
#             'error': str(e),
#             'code': None
#         }, status=500)

# def call_delete_function(request):
#     """调用Azure Function删除考勤码（模拟实现）"""
#     try:
#         code_id = request.GET.get('code_id', '')
        
#         response_data = {
#             'success': True,
#             'message': f'考勤码 {code_id} 已删除',
#             'deleted_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
#             'code_id': code_id,
#             'mock': True
#         }
        
#         return JsonResponse(response_data)
        
#     except Exception as e:
#         return JsonResponse({
#             'success': False,
#             'error': str(e),
#             'message': '删除失败'
#         }, status=500)

# def debug_api(request):
#     """API调试端点"""
#     return JsonResponse({
#         'status': 'ok',
#         'message': 'API 服务器正在运行',
#         'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
#         'endpoints': {
#             'generate_code': '/api/azure-function/',
#             'delete_code': '/api/delete-code/',
#             'debug': '/api/debug/'
#         }
#     })

# ===================== 费率规则管理 =====================
class RateRulesView(LoginRequiredMixin, View):
    template_name = 'home/rate_rules.html'
    
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.error(request, "请先登录！")
            return redirect('login')
        # 仅允许管理员访问费率规则管理页；非管理员返回导出/费率页面并提示联系管理员
        if not request.user.is_superuser:
            messages.error(request, "仅管理员可以访问费率规则管理。如需更改费率，请联系管理员。")
            return redirect('fee_calculation')
        return super().dispatch(request, *args, **kwargs)
    
    def get(self, request):
        if not HAS_NEW_MODELS:
            messages.error(request, "费率规则模型尚未定义，请先运行数据库迁移")
            return redirect('home')
            
        context = {}
        courses = Course.objects.prefetch_related('rate_rules', 'time_slots').all()
        
        # 此页面仅限管理员管理，所以可以直接展示所有课程
        # 如果未来需要给教授只读查看权限，可改为按关系筛选
            
        context['courses'] = courses
        context['is_professor'] = Professor.objects.filter(user=request.user).exists()
        context['is_admin'] = request.user.is_superuser
        
        return render(request, self.template_name, context)
    
    def post(self, request):
        action = request.POST.get('action')
        
        if action == 'add_time_slot':
            return self._add_time_slot(request)
        
        # 原有的费率规则添加逻辑
        if not request.user.is_superuser:
            messages.error(request, "仅管理员可添加费率规则！")
            return redirect('rate_rules')
            
        if not HAS_NEW_MODELS:
            messages.error(request, "费率规则模型尚未定义，请先运行数据库迁移")
            return redirect('home')
            
        course_id = request.POST.get('course_id')
        min_students = request.POST.get('min_students')
        max_students = request.POST.get('max_students')
        rate_per_hour = request.POST.get('rate_per_hour')
        
        if not all([course_id, min_students, max_students, rate_per_hour]):
            messages.error(request, "请填写所有字段")
        elif int(min_students) <= 0 or int(max_students) <= 0:
            messages.error(request, "人数必须大于0")
        elif int(min_students) > int(max_students):
            messages.error(request, "最低人数不能大于最高人数")
        else:
            try:
                AttendanceRateRule.objects.create(
                    course_id=course_id,
                    min_students=min_students,
                    max_students=max_students,
                    rate_per_hour=rate_per_hour
                )
                messages.success(request, "费率规则添加成功！")
            except Exception as e:
                messages.error(request, f"添加费率规则失败: {str(e)}")
        
        return redirect('rate_rules')
    
    def _add_time_slot(self, request):
        """添加课程时间段"""
        if not request.user.is_superuser:
            messages.error(request, "仅管理员可添加时间段！")
            return redirect('rate_rules')
            
        course_id = request.POST.get('course_id')
        start_time_str = request.POST.get('start_time')
        end_time_str = request.POST.get('end_time')
        slot_name = request.POST.get('slot_name', '').strip()
        
        if not all([course_id, start_time_str, end_time_str]):
            messages.error(request, "请填写所有必填字段")
            return redirect('rate_rules')
        
        try:
            from datetime import datetime
            start_time = datetime.strptime(start_time_str, '%H:%M').time()
            end_time = datetime.strptime(end_time_str, '%H:%M').time()
            
            if start_time >= end_time:
                messages.error(request, "开始时间必须早于结束时间")
                return redirect('rate_rules')
            
            course = Course.objects.get(id=course_id)
            
            # 检查时间段是否重叠
            existing_slots = course.time_slots.all()
            for slot in existing_slots:
                if (start_time < slot.end_time and end_time > slot.start_time):
                    messages.error(request, f"时间段与现有时间段 {slot.start_time}-{slot.end_time} 重叠")
                    return redirect('rate_rules')
            
            # 确定排序顺序
            max_order = existing_slots.aggregate(max_order=models.Max('order'))['max_order'] or 0
            order = max_order + 1
            
            CourseTimeSlot.objects.create(
                course=course,
                start_time=start_time,
                end_time=end_time,
                slot_name=slot_name if slot_name else None,
                order=order
            )
            
            messages.success(request, f"时间段添加成功！{start_time_str}-{end_time_str}")
            
        except Course.DoesNotExist:
            messages.error(request, "课程不存在")
        except Exception as e:
            messages.error(request, f"添加时间段失败: {str(e)}")
        
        return redirect('rate_rules')

# ===================== 课时费计算 =====================
class FeeCalculationView(LoginRequiredMixin, View):
    template_name = 'home/fee_calculation.html'
    
    def get(self, request):
        context = {}
        is_professor = Professor.objects.filter(user=request.user).exists()
        context['is_professor'] = is_professor
        
        if is_professor:
            professor = Professor.objects.get(user=request.user)
            courses = professor.courses.all()
            sessions = Session.objects.filter(course__in=courses).order_by('-date')
        else:
            courses = Course.objects.all()
            sessions = Session.objects.all().order_by('-date')
        
        context['courses'] = courses
        context['sessions'] = sessions
        context['has_excel_export'] = HAS_EXCEL_EXPORT
        context['has_new_models'] = HAS_NEW_MODELS
        
        return render(request, self.template_name, context)
    
    def post(self, request):
        course_id = request.POST.get('course_id')
        session_id = request.POST.get('session_id')
        calculate_all = request.POST.get('calculate_all', False)
        
        if not HAS_NEW_MODELS:
            messages.error(request, "费用计算功能尚未启用，请先运行数据库迁移")
            return redirect('fee_calculation')
            
        try:
            if session_id:
                session = Session.objects.get(id=session_id)
                if hasattr(session, 'calculate_fee'):
                    fee = session.calculate_fee()
                    messages.success(request, f"第{session.session_number}次课课时费计算完成: ¥{fee:.2f}")
                else:
                    messages.error(request, "系统错误：Session模型缺少calculate_fee方法")
            
            elif course_id:
                course = Course.objects.get(id=course_id)
                sessions = Session.objects.filter(course=course).order_by('-date')
                
                total_fee = 0
                calculated_sessions = 0
                
                for session in sessions:
                    if hasattr(session, 'calculate_fee'):
                        fee = session.calculate_fee()
                        total_fee += fee
                        calculated_sessions += 1
                
                if calculated_sessions > 0:
                    messages.success(request, 
                        f"课程 '{course.course_name}' 的 {calculated_sessions} 次课总课时费: ¥{total_fee:.2f}")
                else:
                    messages.warning(request, f"课程 '{course.course_name}' 没有可计算的课次")
            
            elif calculate_all:
                courses = Course.objects.all()
                total_all_fee = 0
                total_sessions = 0
                
                for course in courses:
                    sessions = Session.objects.filter(course=course).order_by('-date')
                    for session in sessions:
                        if hasattr(session, 'calculate_fee'):
                            fee = session.calculate_fee()
                            total_all_fee += fee
                            total_sessions += 1
                
                if total_sessions > 0:
                    messages.success(request, 
                        f"所有课程的 {total_sessions} 次课总课时费: ¥{total_all_fee:.2f}")
                else:
                    messages.warning(request, "没有找到可计算的课次")
            else:
                messages.warning(request, "请选择课程或课次")
                
        except Exception as e:
            messages.error(request, f"计算课时费时出错: {str(e)}")
        
        return self.get(request)

# ===================== Excel导出 =====================
class ExportExcelView(LoginRequiredMixin, View):
    def get(self, request):
        course_id = request.GET.get('course_id')
        start_date = request.GET.get('start_date')
        end_date = request.GET.get('end_date')
        session_ids = request.GET.getlist('session_ids')

        try:
            # 动态导入统一导出工具，避免模块加载时的 ImportError 导致全局标志问题
            from .utils.excel_export import export_full_report
        except Exception as e:
            messages.error(request, f"Excel 导出功能不可用：{str(e)}")
            return redirect('fee_calculation')

        try:
            if session_ids:
                from .models import Session
                qs = Session.objects.filter(id__in=session_ids)
                return export_full_report(queryset=qs, include_per_session=True, user_is_admin=request.user.is_superuser)

            return export_full_report(course_id=course_id, start_date=start_date, end_date=end_date, user_is_admin=request.user.is_superuser)
        except Exception as e:
            messages.error(request, f"导出Excel时出错: {str(e)}")
            return redirect('fee_calculation')


class ExportSelectedSessionsView(LoginRequiredMixin, View):
    """导出管理员在仪表盘选择的会话列表为Excel"""
    def post(self, request):
        session_ids = request.POST.getlist('session_ids')
        if not session_ids:
            messages.error(request, "请选择要导出的会话")
            return redirect('admin_dashboard')

        try:
            from .utils.excel_export import export_full_report
            from .models import Session
            qs = Session.objects.filter(id__in=session_ids)
            return export_full_report(queryset=qs, include_per_session=True, user_is_admin=request.user.is_superuser)
        except Exception as e:
            messages.error(request, f"导出选中会话失败: {str(e)}")
            return redirect('admin_dashboard')


class ExportAttendanceDetailView(LoginRequiredMixin, View):
    """导出单个会话的详细签到表（GET, session_id）"""
    def get(self, request, session_id):
        try:
            from .utils.excel_export import export_full_report
            from .models import Session
            qs = Session.objects.filter(id=session_id)
            return export_full_report(queryset=qs, include_per_session=True, user_is_admin=request.user.is_superuser)
        except Exception as e:
            messages.error(request, f"导出该会话签到表失败: {str(e)}")
            return redirect('fee_calculation')


class ProfessorExportSelectedSessionsView(LoginRequiredMixin, View):
    """教授页面：导出所选会话（POST, session_ids[]）。
    与管理员导出类似，但在出错时重定向回教师仪表盘。
    """
    def post(self, request):
        session_ids = request.POST.getlist('session_ids')
        if not session_ids:
            messages.error(request, "请选择要导出的会话")
            return redirect('professor_dashboard')

        try:
            from .utils.excel_export import export_full_report
            from .models import Session
            qs = Session.objects.filter(id__in=session_ids)
            return export_full_report(queryset=qs, include_per_session=True, user_is_admin=request.user.is_superuser)
        except Exception as e:
            messages.error(request, f"导出选中会话失败: {str(e)}")
            return redirect('professor_dashboard')


class StudentFeeSummaryView(LoginRequiredMixin, View):
    template_name = 'home/student_fee_summary.html'
    def get(self, request):
        # 显示表单选择课程、学生、日期范围
        professor = Professor.objects.filter(user=request.user).first()
        courses = professor.courses.all() if professor else Course.objects.all()
        students = Student.objects.filter(courses__in=courses).distinct()
        # 保留 GET 参数中的已选课程（用于在模板中默认选中）
        selected_course_id = request.GET.get('course_id') or ''

        # 会话按日期降序显示（最新在前）
        sessions = Session.objects.filter(course__in=courses).order_by('-date')

        context = {
            'courses': courses,
            'students': students,
            'sessions': sessions,
            'course_id': selected_course_id,
        }
        return render(request, self.template_name, context)

    def post(self, request):
        course_id = request.POST.get('course_id')
        student_id = request.POST.get('student_id')
        start_date = request.POST.get('start_date')
        end_date = request.POST.get('end_date')

        try:
            student = Student.objects.get(id=student_id)
        except Student.DoesNotExist:
            messages.error(request, '学生不存在')
            return redirect('student_fee_summary')

        # 计算明细并展示在页面
        sessions = Session.objects.filter(attendance_records__student=student).order_by('-date').distinct()
        if course_id:
            sessions = sessions.filter(course_id=course_id)
        if start_date and end_date:
            sessions = sessions.filter(date__range=[start_date, end_date])

        detailed = []
        total_share = 0
        for s in sessions.select_related('course'):
            fee_obj = getattr(s, 'fee_calculation', None)
            session_fee = float(fee_obj.calculated_fee) if fee_obj else float(s.calculate_fee() or 0)
            attendance_count = fee_obj.attendance_count if fee_obj else s.attendance_records.filter(status__in=['present','late']).count()
            attended = s.attendance_records.filter(student=student, status__in=['present','late']).exists()
            share = 0.0
            if attended and attendance_count and attendance_count>0:
                share = session_fee / attendance_count
            detailed.append({
                'session': s,
                'course': s.course,
                'date': s.date,
                'session_fee': session_fee,
                'attendance_count': attendance_count,
                'attended': attended,
                'share': round(share,2),
            })
            total_share += share

        context = {
            'detailed': detailed,
            'student': student,
            'course_id': course_id,
            'start_date': start_date,
            'end_date': end_date,
            'total_share': round(total_share,2),
        }
        return render(request, self.template_name, context)


class ExportStudentFeesView(LoginRequiredMixin, View):
    def post(self, request):
        student_id = request.POST.get('student_id')
        course_id = request.POST.get('course_id')
        start_date = request.POST.get('start_date')
        end_date = request.POST.get('end_date')

        if not student_id:
            messages.error(request, '请选择学生')
            return redirect('student_fee_summary')

        try:
            from .utils.excel_export import export_full_report
            # 使用统一导出接口，要求包含学生分摊明细
            return export_full_report(course_id=course_id, start_date=start_date, end_date=end_date,
                                      student_id=student_id, include_student_share=True,
                                      user_is_admin=request.user.is_superuser)
        except Exception as e:
            messages.error(request, f'导出学生费用失败: {str(e)}')
            return redirect('student_fee_summary')

class ExportAttendanceDetailView(LoginRequiredMixin, View):
    def get(self, request, session_id):
        if not HAS_EXCEL_EXPORT:
            messages.error(request, "Excel导出功能尚未配置完成")
            return redirect('fee_calculation')
        
        try:
            from .utils.excel_export import export_full_report
            from .models import Session
            qs = Session.objects.filter(id=session_id)
            return export_full_report(queryset=qs, include_per_session=True, user_is_admin=request.user.is_superuser)
        except Exception as e:
            messages.error(request, f"导出详细签到表时出错: {str(e)}")
            return redirect('fee_calculation')

# ===================== 系统状态 =====================
class SystemStatusView(LoginRequiredMixin, View):
    template_name = 'home/system_status.html'
    
    def get(self, request):
        import django  # 补充Django版本导入
        status_info = {
            '系统版本': 'Snappy Attendance v1.0',
            'Python版本': f'Python {platform.python_version()}',
            'Django版本': f'Django {django.get_version()}',
        }
        
        # 检查模型状态
        model_status = {}
        try:
            from .models import AttendanceRateRule
            model_status['AttendanceRateRule'] = '✓ 已定义'
        except ImportError:
            model_status['AttendanceRateRule'] = '✗ 未定义'
            
        try:
            from .models import SessionFee
            model_status['SessionFee'] = '✓ 已定义'
        except ImportError:
            model_status['SessionFee'] = '✗ 未定义'
        
        # 检查Excel导出功能
        try:
            from .utils.excel_export import export_full_report
            model_status['Excel导出功能'] = '✓ 已配置'
        except ImportError:
            model_status['Excel导出功能'] = '✗ 未配置'
        
        # 检查Session模型的calculate_fee方法
        try:
            session = Session.objects.first()
            if session and hasattr(session, 'calculate_fee'):
                model_status['calculate_fee方法'] = '✓ 已定义'
            else:
                model_status['calculate_fee方法'] = '✗ 未定义'
        except:
            model_status['calculate_fee方法'] = '✗ 检查失败'
        
        context = {
            'status_info': status_info,
            'model_status': model_status,
            'is_professor': Professor.objects.filter(user=request.user).exists(),
        }
        
        return render(request, self.template_name, context)

# ===================== 工具函数 =====================
def check_migration_status():
    """检查数据库迁移状态"""
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    
    try:
        executor = MigrationExecutor(connection)
        targets = executor.loader.graph.leaf_nodes()
        plan = executor.migration_plan(targets)
        return len(plan) == 0
    except:
        return False

def add_calculate_fee_to_session():
    """动态为Session模型添加calculate_fee方法"""
    def calculate_fee(self):
        try:
            from .models import AttendanceRateRule, SessionFee
            
            # 统计实际出勤人数
            present_count = self.attendance_records.filter(
                Q(status='present') | Q(status='late')
            ).count()
            
            # 获取适用费率
            rate_rules = self.course.rate_rules.all().order_by('min_students')
            applicable_rate = None
            for rule in rate_rules:
                if rule.min_students <= present_count <= rule.max_students:
                    applicable_rate = rule.rate_per_hour
                    break
            
            # 默认费率
            if not applicable_rate:
                applicable_rate = rate_rules.last().rate_per_hour if rate_rules.exists() else 100
            
            # 计算课时费（默认2小时/课）
            hours_per_session = 2
            calculated_fee = float(applicable_rate) * hours_per_session * present_count
            
            # 保存结果
            SessionFee.objects.update_or_create(
                session=self,
                defaults={
                    'attendance_count': present_count,
                    'applicable_rate': applicable_rate,
                    'calculated_fee': calculated_fee,
                    'notes': f"人数: {present_count}, 费率: ¥{applicable_rate}/小时, 时长: {hours_per_session}小时"
                }
            )
            
            return calculated_fee
            
        except Exception as e:
            print(f"计算课时费时出错: {str(e)}")
            return 0
    
    if not hasattr(Session, 'calculate_fee'):
        Session.calculate_fee = calculate_fee

# 加载时绑定方法
add_calculate_fee_to_session()


@require_http_methods(["GET"])
def student_search(request):
    """AJAX: 返回与查询匹配的学生（JSON）
    参数: q (查询字符串), course_id (可选, 限定课程)
    返回: {'results': [{'id':..,'name':..}, ... ]}
    """
    q = request.GET.get('q', '').strip()
    course_id = request.GET.get('course_id')
    results = []
    if not q:
        return JsonResponse({'results': results})

    students_qs = Student.objects.all()
    if course_id:
        students_qs = students_qs.filter(courses__id=course_id)

    matches = students_qs.filter(name__icontains=q).order_by('name')[:15]
    for s in matches:
        results.append({'id': s.id, 'name': s.name})

    return JsonResponse({'results': results})