from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from ..models import Attendance, Course, Professor, Session, Student
from ..utils.fee_calculation import BILLABLE_STATUSES, calculate_session_fee
from .common import (
    HAS_EXCEL_EXPORT,
    HAS_NEW_MODELS,
    _allowed_courses_for,
    _get_professor,
    _is_admin,
    _user_can_access_course,
    _user_role,
    export_full_report,
    export_monthly_bills_excel,
)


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
    """导出管理员选中的会话列表为 Excel。"""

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
    """导出单个会话的详细签到表。"""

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
            attendance_count = (
                fee_obj.attendance_count
                if fee_obj
                else sum(1 for r in s.attendance_records.all() if r.status in BILLABLE_STATUSES and not r.is_trial)
            )
            rec = next((r for r in s.attendance_records.all() if r.student_id == student.id), None)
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
