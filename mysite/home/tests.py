from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
import openpyxl

from .models import (
    Attendance,
    AttendanceRateRule,
    Course,
    CourseEnrollment,
    Professor,
    Session,
    SessionFee,
    Student,
)
from .utils.fee_calculation import (
    calculate_session_fee,
    compute_session_billing,
    select_price_per_student,
)
from .views import parse_student_names


class PureBillingEngineTest(TestCase):
    def setUp(self):
        self.course = Course.objects.create(course_name="高二化学", description="化学小班")
        self.r1 = AttendanceRateRule.objects.create(
            course=self.course,
            min_students=1,
            max_students=1,
            price_per_student=Decimal('200.00'),
            effective_from=date(2026, 1, 1),
        )
        self.r2 = AttendanceRateRule.objects.create(
            course=self.course,
            min_students=2,
            max_students=4,
            price_per_student=Decimal('120.00'),
            effective_from=date(2026, 1, 1),
        )
        self.r3 = AttendanceRateRule.objects.create(
            course=self.course,
            min_students=5,
            max_students=50,
            price_per_student=Decimal('80.00'),
            effective_from=date(2026, 1, 1),
        )

    def test_tier_selection_and_zero_cases(self):
        rules = list(self.course.rate_rules.all())
        self.assertEqual(select_price_per_student(rules, 0, date(2026, 9, 1)), Decimal('0.00'))
        self.assertEqual(select_price_per_student(rules, 1, date(2026, 9, 1)), Decimal('200.00'))
        self.assertEqual(select_price_per_student(rules, 3, date(2026, 9, 1)), Decimal('120.00'))
        self.assertEqual(select_price_per_student(rules, 5, date(2026, 9, 1)), Decimal('80.00'))
        self.assertEqual(select_price_per_student(rules, 80, date(2026, 9, 1)), Decimal('80.00'))

        self.assertEqual(compute_session_billing(5, 0, Decimal('80.00')), Decimal('0.00'))
        self.assertEqual(compute_session_billing(5, 4, Decimal('80.00')), Decimal('320.00'))

    def test_effective_date_price_change(self):
        AttendanceRateRule.objects.create(
            course=self.course,
            min_students=5,
            max_students=50,
            price_per_student=Decimal('90.00'),
            effective_from=date(2026, 10, 1),
        )
        rules = list(self.course.rate_rules.all())
        self.assertEqual(select_price_per_student(rules, 5, date(2026, 9, 15)), Decimal('80.00'))
        self.assertEqual(select_price_per_student(rules, 5, date(2026, 10, 1)), Decimal('90.00'))


class FixedEnrollmentSessionBillingTest(TestCase):
    def setUp(self):
        self.course = Course.objects.create(course_name="初三数学")
        AttendanceRateRule.objects.create(
            course=self.course, min_students=2, max_students=4, price_per_student=Decimal('120.00')
        )
        AttendanceRateRule.objects.create(
            course=self.course, min_students=5, max_students=30, price_per_student=Decimal('80.00')
        )
        self.students = []
        for idx in range(5):
            st = Student.objects.create(name=f"学生{idx + 1}")
            CourseEnrollment.objects.create(student=st, course=self.course, enrollment_type='regular')
            self.students.append(st)

    def test_fixed_tier_with_leave_trial_makeup_and_withdraw(self):
        # 5 人正式报名 -> 80 元/人/节；4 人到课、1 人请假、1 人试听
        trial_student = Student.objects.create(name="试听生")
        CourseEnrollment.objects.create(student=trial_student, course=self.course, enrollment_type='trial')
        self.assertEqual(self.course.active_regular_enrollment_count(), 5)

        session1 = Session.objects.create_new_session(self.course, date(2026, 9, 5))
        for st in self.students[:4]:
            Attendance.objects.create(student=st, session=session1, date=session1.date, status='present')
        Attendance.objects.create(student=self.students[4], session=session1, date=session1.date, status='leave')
        Attendance.objects.create(student=trial_student, session=session1, date=session1.date, status='present', is_trial=True)

        total = calculate_session_fee(session1)
        self.assertEqual(total, 320.0)

        sf = SessionFee.objects.get(session=session1)
        self.assertEqual(sf.enrolled_count, 5)
        self.assertEqual(sf.attendance_count, 4)
        self.assertEqual(sf.applicable_rate, Decimal('80.00'))
        self.assertEqual(Attendance.objects.get(student=self.students[4], session=session1).calculated_fee, Decimal('0.00'))
        self.assertEqual(Attendance.objects.get(student=trial_student, session=session1).calculated_fee, Decimal('0.00'))

        # 补录第 5 位正式生（改成已签到）：沿用 80 元单价，总计 400
        att5 = Attendance.objects.get(student=self.students[4], session=session1)
        att5.status = 'present'
        att5.source = 'makeup'
        att5.save()
        self.assertEqual(calculate_session_fee(session1), 400.0)

        # 退班 2 人 -> 剩 3 人（120 元档），仅从下一节课生效，session1 不追溯
        CourseEnrollment.objects.filter(student__in=self.students[3:], course=self.course).update(
            status='withdrawn', left_date=date(2026, 9, 6)
        )
        session2 = Session.objects.create_new_session(self.course, date(2026, 9, 12))
        for st in self.students[:3]:
            Attendance.objects.create(student=st, session=session2, date=session2.date, status='present')
        self.assertEqual(calculate_session_fee(session2), 360.0)
        self.assertEqual(SessionFee.objects.get(session=session1).applicable_rate, Decimal('80.00'))

    def test_no_attendance_gives_zero(self):
        session = Session.objects.create_new_session(self.course, date(2026, 9, 5))
        self.assertEqual(calculate_session_fee(session), 0.0)
        sf = SessionFee.objects.get(session=session)
        self.assertEqual(sf.calculated_fee, Decimal('0.00'))


class NameParsingAndWorkflowTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.prof_user = User.objects.create_user(username="teacher1", password="pw1")
        self.professor = Professor.objects.create(user=self.prof_user, name="黄老师")
        self.course = Course.objects.create(course_name="化学强化班")
        self.professor.courses.add(self.course)
        AttendanceRateRule.objects.create(
            course=self.course, min_students=1, max_students=30, price_per_student=Decimal('100.00')
        )

    def test_parse_student_names_delimiters_and_two_char_names(self):
        raw = "詹美琪\n余亮辰\n黎想，卓唯、韦育愿,吴奇阳 饶筱薇\n黎想"
        names = parse_student_names(raw)
        self.assertEqual(names, ["詹美琪", "余亮辰", "黎想", "卓唯", "韦育愿", "吴奇阳", "饶筱薇"])
        st = Student.objects.create(name="黎想")
        self.assertTrue(st.student_no.startswith("S"))

    def test_preview_and_bulk_record_with_duplicate_disambiguation(self):
        s1 = Student.objects.create(name="张伟", phone="13800001111")
        s2 = Student.objects.create(name="张伟", phone="13900002222")
        self.client.force_login(self.prof_user)

        resp = self.client.post(
            reverse('attendance_preview'),
            {'course_id': self.course.id, 'student_names': '张伟、黎想'},
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload['count'], 2)
        self.assertEqual(payload['items'][0]['match_state'], 'ambiguous')
        self.assertEqual(payload['items'][1]['match_state'], 'new')

        # 未预览直接提交同名冲突 -> 提示错误且不误记
        resp_fail = self.client.post(
            reverse('professor_dashboard'),
            {
                'action': 'bulk_record_attendance',
                'course_id': self.course.id,
                'student_names': '张伟',
                'attendance_time': '2026-09-05T09:00',
                'status': 'present',
            },
        )
        self.assertEqual(resp_fail.status_code, 302)
        self.assertEqual(Session.objects.filter(course=self.course).count(), 0)

        # 确认选择 s2，黎想为试听 -> 仅 s2 计费 100 元
        resp_ok = self.client.post(
            reverse('professor_dashboard'),
            {
                'action': 'bulk_record_attendance',
                'course_id': self.course.id,
                'student_names': '张伟、黎想',
                'attendance_time': '2026-09-05T09:00',
                'status': 'present',
                'preview_confirmed': '1',
                'include_0': '1',
                'resolved_id_0': str(s2.id),
                'include_1': '1',
                'resolved_id_1': 'new',
                'is_trial_1': '1',
            },
        )
        self.assertEqual(resp_ok.status_code, 302)
        session = Session.objects.get(course=self.course)
        self.assertEqual(session.fee_calculation.calculated_fee, Decimal('100.00'))
        self.assertFalse(Attendance.objects.filter(student=s1, session=session).exists())
        self.assertTrue(Attendance.objects.filter(student=s2, session=session).exists())

        # 删除唯一计费考勤记录 -> 费用重算为 0
        att = Attendance.objects.get(student=s2, session=session)
        self.client.post(
            reverse('professor_dashboard'),
            {'action': 'delete_attendance', 'record_id': att.id, 'course_id': self.course.id},
        )
        session.refresh_from_db()
        self.assertEqual(session.fee_calculation.calculated_fee, Decimal('0.00'))


class PermissionAndExportTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(username="admin", password="pw", email="a@b.com")
        self.prof_a_user = User.objects.create_user(username="prof_a", password="pw")
        self.prof_b_user = User.objects.create_user(username="prof_b", password="pw")
        self.plain_user = User.objects.create_user(username="plain", password="pw")

        self.prof_a = Professor.objects.create(user=self.prof_a_user, name="A老师")
        self.prof_b = Professor.objects.create(user=self.prof_b_user, name="B老师")
        self.course_a = Course.objects.create(course_name="A课程")
        self.course_b = Course.objects.create(course_name="B课程")
        self.prof_a.courses.add(self.course_a)
        self.prof_b.courses.add(self.course_b)

        AttendanceRateRule.objects.create(
            course=self.course_b, min_students=1, max_students=20, price_per_student=Decimal('95.00')
        )
        self.student_b = Student.objects.create(name="乙班学生")
        CourseEnrollment.objects.create(student=self.student_b, course=self.course_b)
        self.session_b = Session.objects.create_new_session(self.course_b, date(2026, 9, 10))
        Attendance.objects.create(
            student=self.student_b,
            session=self.session_b,
            date=self.session_b.date,
            timestamp=timezone.now(),
            status='present',
        )
        calculate_session_fee(self.session_b)

    def test_view_rendering_and_health_check(self):
        self.assertEqual(self.client.get(reverse('home')).status_code, 200)
        self.assertEqual(self.client.get(reverse('login')).status_code, 200)
        self.assertEqual(self.client.get(reverse('health_check')).status_code, 200)

        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('admin_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('user_management')).status_code, 200)
        self.assertEqual(self.client.get(reverse('rate_rules')).status_code, 200)
        self.assertEqual(self.client.get(reverse('register')).status_code, 200)
        # 验证后台数据表与主题加载正常
        for admin_path in (
            '/admin/',
            '/admin/home/course/',
            '/admin/home/student/',
            '/admin/home/courseenrollment/',
            '/admin/home/session/',
            '/admin/home/attendance/',
            '/admin/home/attendanceraterule/',
            '/admin/home/sessionfee/',
            '/admin/home/professor/',
        ):
            self.assertEqual(self.client.get(admin_path).status_code, 200, f"Failed {admin_path}")

    def test_permission_isolation_returns_403(self):
        # 未登录跳登录页
        resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(resp.status_code, 302)
        self.assertRedirects(resp, f"{reverse('login')}?next={reverse('admin_dashboard')}")

        # 未分配角色用户访问业务页面 -> 403
        self.client.force_login(self.plain_user)
        self.assertEqual(self.client.get(reverse('professor_dashboard')).status_code, 403)
        self.assertEqual(self.client.get(reverse('monthly_bills')).status_code, 403)
        self.assertEqual(self.client.get(reverse('register')).status_code, 403)

        # 教师 A 访问管理员页面或越权访问教师 B 课程 -> 403
        self.client.force_login(self.prof_a_user)
        self.assertEqual(self.client.get(reverse('admin_dashboard')).status_code, 403)
        self.assertEqual(self.client.get(reverse('rate_rules')).status_code, 403)
        self.assertEqual(self.client.get(f"{reverse('professor_dashboard')}?course_id={self.course_b.id}").status_code, 403)
        self.assertEqual(self.client.get(reverse('export_attendance_detail', args=[self.session_b.id])).status_code, 403)

    def test_monthly_bills_and_excel_export(self):
        self.client.force_login(self.prof_b_user)
        resp = self.client.get(f"{reverse('monthly_bills')}?month=2026-09")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "乙班学生")
        self.assertContains(resp, "95.00")

        excel_resp = self.client.post(reverse('monthly_bills'), {'month': '2026-09'})
        self.assertEqual(excel_resp.status_code, 200)
        wb = openpyxl.load_workbook(BytesIO(excel_resp.content))
        self.assertIn('月度学生账单汇总', wb.sheetnames)
        ws = wb['月度学生账单汇总']
        self.assertEqual(ws.cell(row=2, column=3).value, '乙班学生')
        self.assertEqual(ws.cell(row=2, column=9).value, 95.0)

        # 验证教师访问自己课程的工作台、课时费计算与综合导出
        self.assertEqual(self.client.get(f"{reverse('professor_dashboard')}?course_id={self.course_b.id}").status_code, 200)
        self.assertEqual(self.client.post(reverse('fee_calculation'), {'course_id': self.course_b.id}).status_code, 200)
        full_excel = self.client.get(reverse('export_attendance_detail', args=[self.session_b.id]))
        self.assertEqual(full_excel.status_code, 200)
        wb_full = openpyxl.load_workbook(BytesIO(full_excel.content))
        self.assertIn('课时费汇总', wb_full.sheetnames)

    def test_admin_user_and_rate_rule_crud(self):
        self.client.force_login(self.admin)
        # 创建新教师并分配课程
        resp = self.client.post(
            reverse('user_management'),
            {
                'action': 'create_account',
                'username': 'teacher_new',
                'teacher_name': '陈老师',
                'password': 'secret_pw',
                'role_type': 'professor',
                'course_ids': [str(self.course_a.id)],
            },
        )
        self.assertEqual(resp.status_code, 302)
        new_prof = Professor.objects.get(user__username='teacher_new')
        self.assertIn(self.course_a, new_prof.courses.all())

        # 新增、编辑、删除单价规则
        self.client.post(
            reverse('rate_rules'),
            {
                'action': 'add_rule',
                'course_id': self.course_a.id,
                'min_students': '1',
                'max_students': '5',
                'price_per_student': '150.00',
                'effective_from': '2026-09-01',
            },
        )
        rule = AttendanceRateRule.objects.get(course=self.course_a)
        self.assertEqual(rule.price_per_student, Decimal('150.00'))

        self.client.post(
            reverse('rate_rules'),
            {
                'action': 'edit_rule',
                'rule_id': rule.id,
                'min_students': '1',
                'max_students': '6',
                'price_per_student': '160.00',
                'effective_from': '2026-09-01',
            },
        )
        rule.refresh_from_db()
        self.assertEqual(rule.price_per_student, Decimal('160.00'))

        self.client.post(reverse('rate_rules'), {'action': 'delete_rule', 'rule_id': rule.id})
        self.assertFalse(AttendanceRateRule.objects.filter(id=rule.id).exists())
