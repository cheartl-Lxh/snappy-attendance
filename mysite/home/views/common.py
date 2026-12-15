import re
import time
from datetime import datetime

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views import View

from ..models import Course, CourseEnrollment, Professor, Student

HAS_NEW_MODELS = True
try:
    from ..utils.excel_export import export_full_report, export_monthly_bills_excel
    HAS_EXCEL_EXPORT = True
except ImportError:
    export_full_report = None
    export_monthly_bills_excel = None
    HAS_EXCEL_EXPORT = False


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


def health_check(request):
    """健康检查端点（用于 Docker / 云端探针）"""
    return JsonResponse({
        'status': 'healthy',
        'timestamp': time.time(),
        'message': '服务器运行正常',
    })


class HomeView(View):
    template_name = "home/main.html"

    def get(self, request):
        return render(request, self.template_name, {"role": _user_role(request.user)})
