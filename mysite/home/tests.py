from datetime import date, time as dtime, timedelta
from decimal import Decimal
from io import BytesIO
import os
import sqlite3
import tempfile

from captcha.models import CaptchaStore
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import NoReverseMatch, reverse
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
from .utils.excel_export import _safe_cell_value
from .utils.fee_calculation import (
    calculate_session_fee,
    compute_session_billing,
    select_price_per_student,
)
from .views import jarge_captcha, parse_student_names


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

    def test_historical_session_before_rule_effective_from_falls_back(self):
        c2 = Course.objects.create(course_name="物理")
        AttendanceRateRule.objects.create(
            course=c2, min_students=2, max_students=4, price_per_student=Decimal('180.00'), effective_from=date(2026, 12, 15)
        )
        AttendanceRateRule.objects.create(
            course=c2, min_students=13, max_students=30, price_per_student=Decimal('120.00'), effective_from=date(2026, 12, 15)
        )
        rules = list(c2.rate_rules.all())
        self.assertEqual(select_price_per_student(rules, 4, date(2026, 9, 5)), Decimal('180.00'))
        self.assertEqual(select_price_per_student(rules, 18, date(2026, 9, 5)), Decimal('120.00'))


class PerSessionTierBillingTest(TestCase):
    def setUp(self):
        self.course = Course.objects.create(course_name="化学")
        AttendanceRateRule.objects.create(
            course=self.course, min_students=2, max_students=4, price_per_student=Decimal('180.00')
        )
        AttendanceRateRule.objects.create(
            course=self.course, min_students=5, max_students=12, price_per_student=Decimal('140.00')
        )
        self.students = []
        for idx in range(12):
            st = Student.objects.create(name=f"学生{idx + 1}")
            CourseEnrollment.objects.create(student=st, course=self.course, enrollment_type='regular')
            self.students.append(st)

    def test_per_session_independent_tiers_and_leave_protection(self):
        # 第1节课：3人小班（2-4人档）-> 180 元/人/节
        session1 = Session.objects.create_new_session(self.course, date(2026, 9, 5))
        for st in self.students[:3]:
            Attendance.objects.create(student=st, session=session1, date=session1.date, status='present')
        self.assertEqual(calculate_session_fee(session1), 540.0)
        self.assertEqual(SessionFee.objects.get(session=session1).applicable_rate, Decimal('180.00'))

        # 第2节课：10人大班（5-12人档）-> 140 元/人/节（7人到课 + 2人请假 + 1人缺席，1人试听）
        trial_student = Student.objects.create(name="试听生")
        session2 = Session.objects.create_new_session(self.course, date(2026, 9, 5))
        for st in self.students[3:10]:
            Attendance.objects.create(student=st, session=session2, date=session2.date, status='present')
        for st in self.students[10:12]:
            Attendance.objects.create(student=st, session=session2, date=session2.date, status='leave')
        Attendance.objects.create(student=self.students[0], session=session2, date=session2.date, status='absent')
        Attendance.objects.create(student=trial_student, session=session2, date=session2.date, status='present', is_trial=True)

        # 第2节非试听共 10 人 -> 140元/人；仅 7 人签到计费 -> 980元
        self.assertEqual(calculate_session_fee(session2), 980.0)
        sf2 = SessionFee.objects.get(session=session2)
        self.assertEqual(sf2.enrolled_count, 10)
        self.assertEqual(sf2.attendance_count, 7)
        self.assertEqual(sf2.applicable_rate, Decimal('140.00'))
        self.assertEqual(Attendance.objects.get(student=trial_student, session=session2).calculated_fee, Decimal('0.00'))

        # 补录第2节：1名请假生补签到，沿用140元单价 -> 8 * 140 = 1120
        att_leave = Attendance.objects.get(student=self.students[10], session=session2)
        att_leave.status = 'present'
        att_leave.source = 'makeup'
        att_leave.save()
        self.assertEqual(calculate_session_fee(session2), 1120.0)

        # 第3节课：原班10人，请假过多只来3人，通过 tier_student_count=10 锁定原档位 140 元
        session3 = Session.objects.create_new_session(self.course, date(2026, 9, 12), tier_student_count=10)
        for st in self.students[:3]:
            Attendance.objects.create(student=st, session=session3, date=session3.date, status='present')
        self.assertEqual(calculate_session_fee(session3), 420.0)
        sf3 = SessionFee.objects.get(session=session3)
        self.assertEqual(sf3.enrolled_count, 10)
        self.assertEqual(sf3.applicable_rate, Decimal('140.00'))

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

    def test_teacher_overview_scoping_and_ui_enhancements(self):
        # 教师只见“我的课程总览”和所辖课程，不见其他教师课程
        self.client.force_login(self.prof_a_user)
        prof_dash = self.client.get(reverse('professor_dashboard'))
        self.assertEqual(prof_dash.status_code, 200)
        self.assertContains(prof_dash, '我的课程总览')
        self.assertNotContains(prof_dash, '全部课程总览')
        self.assertNotContains(prof_dash, 'B课程')
        self.assertContains(prof_dash, 'saConfirmModal')

        # 导出页教师不展示“选择教师”下拉框与他班课程
        prof_export = self.client.get(reverse('export_excel'))
        self.assertEqual(prof_export.status_code, 200)
        self.assertNotContains(prof_export, '选择教师')
        self.assertNotContains(prof_export, 'B课程')

        # 管理员看到“全部课程总览”和全部课程及导出页“选择教师”
        self.client.force_login(self.admin)
        admin_dash = self.client.get(reverse('professor_dashboard'))
        self.assertContains(admin_dash, '全部课程总览')
        self.assertContains(admin_dash, 'B课程')
        admin_export = self.client.get(reverse('export_excel'))
        self.assertContains(admin_export, '选择教师')

        # 教师查看有课次的工作台：课次名单默认折叠 + 危险操作使用二次确认属性 + 空查询提示
        self.client.force_login(self.prof_b_user)
        course_dash = self.client.get(f"{reverse('professor_dashboard')}?course_id={self.course_b.id}")
        self.assertContains(course_dash, 'sa-session-students')
        self.assertContains(course_dash, '展开全部名单')
        self.assertContains(course_dash, 'data-confirm=')

        # 月度账单空月自动展示已有考勤月份跳转提示
        empty_bill = self.client.get(f"{reverse('monthly_bills')}?month=2026-12")
        self.assertEqual(empty_bill.status_code, 200)
        self.assertContains(empty_bill, '已有考勤月份')
        self.assertContains(empty_bill, '2026-09')

        # 学生费用明细无匹配记录时显示空状态
        empty_summary = self.client.post(
            reverse('student_fee_summary'),
            {
                'student_id': self.student_b.id,
                'course_id': self.course_b.id,
                'start_date': '2020-01-01',
                'end_date': '2020-01-31',
            },
        )
        self.assertEqual(empty_summary.status_code, 200)
        self.assertContains(empty_summary, '暂无符合条件的费用明细')

    def test_security_concurrency_and_filter_consistency(self):
        # 1. 验证码一次性消费，禁止重放
        hashkey = CaptchaStore.generate_key()
        cap = CaptchaStore.objects.get(hashkey=hashkey)
        self.assertTrue(jarge_captcha(cap.response, hashkey))
        self.assertFalse(jarge_captcha(cap.response, hashkey))

        # 2. 停用账号登录提示清晰
        disabled_user = User.objects.create_user(username="disabled_prof", password="pw", is_active=False)
        h2 = CaptchaStore.generate_key()
        cap2 = CaptchaStore.objects.get(hashkey=h2)
        login_resp = self.client.post(
            reverse('userauth'),
            {'username': disabled_user.username, 'password': 'pw', 'captcha': cap2.response, 'hashkey': h2},
        )
        self.assertContains(login_resp, '已被管理员停用')

        # 3. Excel 公式注入转义，负数/正常数字不受影响
        self.assertEqual(_safe_cell_value('=cmd|"/c calc"!A0'), '\'=cmd|"/c calc"!A0')
        self.assertEqual(_safe_cell_value('+1+1'), "'+1+1")
        self.assertEqual(_safe_cell_value(-95.0), -95.0)
        self.assertEqual(_safe_cell_value('张三'), '张三')

        # 4. 同课程课次编号唯一约束
        with self.assertRaises(IntegrityError), transaction.atomic():
            Session.objects.create(course=self.course_b, date=date(2026, 9, 11), session_number=self.session_b.session_number)

        # 5. 禁止重复创建同名课程
        self.client.force_login(self.admin)
        self.client.post(reverse('user_management'), {'action': 'create_course', 'course_name': 'A课程'})
        self.assertEqual(Course.objects.filter(course_name='A课程').count(), 1)

        # 6. AdminDashboard 图表严格遵循日期筛选口径（2026-09 有 ¥95.00，2025-01 应为 ¥0.00）
        dash_filtered = self.client.get(f"{reverse('admin_dashboard')}?start_date=2025-01-01&end_date=2025-01-31")
        self.assertEqual(dash_filtered.status_code, 200)
        chart_data = dash_filtered.context['chart_data']
        self.assertEqual(sum(chart_data['fee_data']), 0.0)

    def test_self_service_password_change_and_removed_legacy_routes(self):
        # 未登录跳转登录页
        anon_resp = self.client.get(reverse('change_password'))
        self.assertEqual(anon_resp.status_code, 302)

        # 教师可进入改密页，旧密码错误时不修改
        self.client.force_login(self.prof_a_user)
        get_resp = self.client.get(reverse('change_password'))
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, '修改登录密码')
        self.assertContains(get_resp, '改密')

        bad_resp = self.client.post(
            reverse('change_password'),
            {
                'old_password': 'wrong_password',
                'new_password1': 'NewStrongPass#2026',
                'new_password2': 'NewStrongPass#2026',
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.prof_a_user.refresh_from_db()
        self.assertTrue(self.prof_a_user.check_password('pw'))

        # 输入正确旧密码可改密，且保持登录态不掉线
        ok_resp = self.client.post(
            reverse('change_password'),
            {
                'old_password': 'pw',
                'new_password1': 'NewStrongPass#2026',
                'new_password2': 'NewStrongPass#2026',
            },
        )
        self.assertRedirects(ok_resp, reverse('home'))
        self.prof_a_user.refresh_from_db()
        self.assertTrue(self.prof_a_user.check_password('NewStrongPass#2026'))
        # 验证会话未掉线
        self.assertEqual(self.client.get(reverse('professor_dashboard')).status_code, 200)

        # 旧版死路由已彻底清理
        for legacy_name in ('attendance_management', 'professor_attendance', 'confirmation'):
            with self.assertRaises(NoReverseMatch):
                reverse(legacy_name)

    def test_admin_password_reset_session_reschedule_makeup_preview_and_db_backup(self):
        # 1. 管理员前台重置教师密码
        self.client.force_login(self.admin)
        self.client.post(
            reverse('user_management'),
            {'action': 'reset_password', 'user_id': self.prof_b_user.id, 'new_password': 'ResetPass#99'},
        )
        self.prof_b_user.refresh_from_db()
        self.assertTrue(self.prof_b_user.check_password('ResetPass#99'))

        # 2. 课次改期/改时段（教师仅可改自己课程，越权返回 403）
        self.client.force_login(self.prof_a_user)
        forbidden = self.client.post(
            reverse('professor_dashboard'),
            {
                'action': 'update_session_info',
                'session_id': self.session_b.id,
                'course_id': self.course_b.id,
                'session_date': '2026-09-12',
            },
        )
        self.assertEqual(forbidden.status_code, 403)

        self.client.force_login(self.prof_b_user)
        resched = self.client.post(
            reverse('professor_dashboard'),
            {
                'action': 'update_session_info',
                'session_id': self.session_b.id,
                'course_id': self.course_b.id,
                'session_date': '2026-09-12',
                'start_time': '14:30',
                'end_time': '16:30',
            },
        )
        self.assertEqual(resched.status_code, 302)
        self.session_b.refresh_from_db()
        self.assertEqual(self.session_b.date, date(2026, 9, 12))
        self.assertEqual(self.session_b.start_time, dtime(14, 30))
        self.assertEqual(self.session_b.end_time, dtime(16, 30))
        self.assertEqual(Attendance.objects.get(session=self.session_b, student=self.student_b).date, date(2026, 9, 12))

        # 3. 补录支持同名消歧预览提交
        dup1 = Student.objects.create(name="重名补录")
        dup2 = Student.objects.create(name="重名补录")
        mk_resp = self.client.post(
            reverse('professor_dashboard'),
            {
                'action': 'makeup_record_attendance',
                'session_id': self.session_b.id,
                'makeup_student_names': '重名补录',
                'makeup_attendance_time': '2026-09-12T14:30',
                'makeup_status': 'present',
                'makeup_preview_confirmed': '1',
                'include_0': '1',
                'resolved_id_0': str(dup2.id),
            },
        )
        self.assertEqual(mk_resp.status_code, 302)
        self.assertTrue(Attendance.objects.filter(session=self.session_b, student=dup2).exists())
        self.assertFalse(Attendance.objects.filter(session=self.session_b, student=dup1).exists())

        # 4. 数据库在线备份接口：非管理员返回 403；管理员可下载合法 SQLite 文件
        self.assertEqual(self.client.get(reverse('download_db_backup')).status_code, 403)
        self.client.force_login(self.admin)
        fd, tmp_db = tempfile.mkstemp(suffix='.sqlite3')
        os.close(fd)
        try:
            conn = sqlite3.connect(tmp_db)
            try:
                conn.execute('CREATE TABLE t_ping (id INTEGER PRIMARY KEY)')
                conn.execute('INSERT INTO t_ping (id) VALUES (1)')
                conn.commit()
            finally:
                conn.close()
            with override_settings(DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': tmp_db}}):
                backup_resp = self.client.get(reverse('download_db_backup'))
            self.assertEqual(backup_resp.status_code, 200)
            self.assertTrue(backup_resp.content.startswith(b'SQLite format 3\x00'))
        finally:
            if os.path.exists(tmp_db):
                os.remove(tmp_db)
