from datetime import date, datetime, timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View
from django.views.decorators.http import require_http_methods

from ..models import Attendance, Course, CourseEnrollment, Session, Student
from ..utils.fee_calculation import BILLABLE_STATUSES, calculate_session_fee, select_price_per_student
from .common import (
    _allowed_courses_for,
    _get_professor,
    _is_admin,
    _parse_aware_datetime,
    _resolve_or_create_student_and_enroll,
    _user_can_access_course,
    _user_role,
    parse_student_names,
)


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
            attendance_count = (
                fee_obj.attendance_count
                if fee_obj
                else sum(1 for r in s.attendance_records.all() if r.status in BILLABLE_STATUSES and not r.is_trial)
            )
            rec = next((r for r in s.attendance_records.all() if r.student_id == sel_student.id), None)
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

    def post(self, request):
        action = request.POST.get('action')
        handlers = {
            'bulk_record_attendance': self._bulk_record_attendance,
            'makeup_record_attendance': self._makeup_record_attendance,
            'update_attendance_status': self._update_attendance_status,
            'update_session_tier': self._update_session_tier,
            'update_session_info': self._update_session_info,
            'delete_session': self._delete_session,
            'add_student': self._add_student,
            'toggle_enrollment_status': self._toggle_enrollment_status,
            'convert_trial_to_regular': self._convert_trial_to_regular,
            'delete_attendance': self._delete_attendance,
        }
        handler = handlers.get(action)
        if handler:
            return handler(request)

        messages.error(request, "未知的操作")
        return redirect('professor_dashboard')

    def _record_students_to_session(
        self, request, course, session, student_names, preview_used,
        status, att_date, att_time, source, default_trial=False,
    ):
        """解析/创建学生档案并批量写入该课次考勤记录（录入与补录共用）。"""
        success_count = 0
        created_students = []
        for idx, student_name in enumerate(student_names):
            if preview_used and request.POST.get(f'include_{idx}') != '1':
                continue
            resolved_id = request.POST.get(f'resolved_id_{idx}', '') if preview_used else ''
            is_trial = (request.POST.get(f'is_trial_{idx}') == '1') if preview_used else default_trial

            student, created, effective_trial = _resolve_or_create_student_and_enroll(
                course, student_name, resolved_id=resolved_id, is_trial=is_trial
            )
            if created:
                created_students.append(f"{student.name}({student.student_no})")

            Attendance.objects.update_or_create(
                student=student,
                session=session,
                defaults={
                    'date': att_date,
                    'timestamp': att_time,
                    'status': status,
                    'is_trial': effective_trial,
                    'source': source,
                },
            )
            success_count += 1
        return success_count, created_students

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
                start_time_val = (
                    datetime.strptime(start_time_str, '%H:%M').time()
                    if start_time_str
                    else local_att_time.time().replace(second=0, microsecond=0)
                )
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

                success_count, created_students = self._record_students_to_session(
                    request, course, session, student_names, preview_used,
                    status, local_att_time.date(), attendance_time, 'manual',
                )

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
        """补录学生签到 - 追加到已有课次并重算该节（保持该节已定单价不变，支持预览消歧）。"""
        session_id = request.POST.get('session_id')
        student_names_text = request.POST.get('makeup_student_names')
        attendance_time_str = request.POST.get('makeup_attendance_time')
        status = request.POST.get('makeup_status', 'present')
        if status not in ('present', 'late', 'absent', 'leave'):
            status = 'present'
        is_trial = request.POST.get('makeup_is_trial') == '1'
        preview_used = request.POST.get('makeup_preview_confirmed') == '1'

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
                success_count, created_students = self._record_students_to_session(
                    request, course, session, student_names, preview_used,
                    status, session.date, attendance_time, 'makeup', default_trial=is_trial,
                )
                if success_count == 0:
                    raise ValueError("未勾选任何有效学生，未执行补录")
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

    def _update_session_info(self, request):
        """修改已有课次的上课日期或开始/结束时间，并同步考勤日期与费用。"""
        session_id = request.POST.get('session_id')
        course_id = request.POST.get('course_id')
        session = get_object_or_404(Session, id=session_id)
        if not _user_can_access_course(request.user, session.course):
            return HttpResponseForbidden("无权限修改此课次")

        try:
            date_raw = (request.POST.get('session_date') or '').strip()
            start_raw = (request.POST.get('start_time') or '').strip()
            end_raw = (request.POST.get('end_time') or '').strip()
            if not date_raw:
                raise ValueError("请选择上课日期")

            new_date = date.fromisoformat(date_raw)
            new_start = datetime.strptime(start_raw, '%H:%M').time() if start_raw else None
            new_end = datetime.strptime(end_raw, '%H:%M').time() if end_raw else None
            if new_start and new_end and new_end <= new_start:
                raise ValueError("结束时间必须晚于开始时间")

            with transaction.atomic():
                date_changed = (session.date != new_date)
                session.date = new_date
                session.start_time = new_start
                session.end_time = new_end
                session.save(update_fields=['date', 'start_time', 'end_time'])
                if date_changed:
                    Attendance.objects.filter(session=session).update(date=new_date)
                calculate_session_fee(session, force_recompute_tier=date_changed)
            messages.success(request, f"已更新第 {session.session_number} 次课的日期与时段")
        except Exception as e:
            messages.error(request, f"修改课次日期/时间失败: {str(e)}")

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


@login_required
@require_http_methods(["GET"])
def student_search(request):
    """AJAX：返回与查询匹配的所辖课程学生（JSON）。"""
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
