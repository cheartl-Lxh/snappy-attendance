from django.db import models, transaction
from django.conf import settings
from django.core.validators import MinLengthValidator
from django.utils import timezone
from datetime import date
from decimal import Decimal


class SessionManager(models.Manager):
    def create_new_session(self, course, session_date, start_time=None, end_time=None, notes='', tier_student_count=None):
        """创建新课程会话，在事务内原子递增同一课程的课次编号。"""
        with transaction.atomic():
            Course.objects.select_for_update().filter(pk=course.pk).exists()
            max_num = self.filter(course=course).aggregate(m=models.Max('session_number'))['m'] or 0
            return self.create(
                course=course,
                date=session_date,
                session_number=max_num + 1,
                start_time=start_time,
                end_time=end_time,
                notes=notes,
                tier_student_count=tier_student_count,
            )


class Course(models.Model):
    course_name = models.CharField(
        max_length=255,
        validators=[MinLengthValidator(2, "课程名称至少2个字符")],
        verbose_name="课程名称",
    )
    description = models.TextField(blank=True, null=True, verbose_name="课程描述")

    def __str__(self):
        return self.course_name

    def active_regular_enrollment_count(self):
        """当前有效正式报名人数（不含试听与已退班学生）。"""
        return self.enrollments.filter(
            enrollment_type='regular',
            status='active',
            student__status='active',
        ).count()

    class Meta:
        verbose_name = "课程"
        verbose_name_plural = "课程列表"


class CourseTimeSlot(models.Model):
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name='time_slots',
        verbose_name="关联课程",
    )
    start_time = models.TimeField(verbose_name="开始时间")
    end_time = models.TimeField(verbose_name="结束时间")
    slot_name = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        verbose_name="时间段名称",
        help_text="如：第一节课、第二节课等",
    )
    order = models.PositiveIntegerField(default=1, verbose_name="排序")

    class Meta:
        verbose_name = "课程时间段"
        verbose_name_plural = "课程时间段"
        ordering = ['order', 'start_time']
        unique_together = ['course', 'order']

    def __str__(self):
        name = self.slot_name or f"{self.start_time.strftime('%H:%M')}-{self.end_time.strftime('%H:%M')}"
        return f"{self.course.course_name} - {name}"


class Professor(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name="关联用户")
    name = models.CharField(
        max_length=255,
        validators=[MinLengthValidator(2, "姓名至少2个字符")],
        verbose_name="教师姓名",
    )
    courses = models.ManyToManyField(Course, related_name='professors', blank=True, verbose_name="授课课程")

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "教师"
        verbose_name_plural = "教师列表"


class Student(models.Model):
    STATUS_CHOICES = [
        ('active', '在读'),
        ('paused', '停课'),
        ('quit', '退班'),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        verbose_name="关联用户",
    )
    student_no = models.CharField(
        max_length=32,
        unique=True,
        null=True,
        blank=True,
        verbose_name="学号",
    )
    name = models.CharField(
        max_length=255,
        validators=[MinLengthValidator(2, "姓名至少2个字符")],
        verbose_name="学生姓名",
    )
    phone = models.CharField(max_length=30, blank=True, default='', verbose_name="联系电话")
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default='active',
        verbose_name="学生状态",
    )
    courses = models.ManyToManyField(
        Course,
        through='CourseEnrollment',
        related_name='students',
        verbose_name="所选课程",
    )

    def save(self, *args, **kwargs):
        if self.student_no == '':
            self.student_no = None
        super().save(*args, **kwargs)
        if not self.student_no:
            self.student_no = f"S{self.pk:05d}"
            Student.objects.filter(pk=self.pk).update(student_no=self.student_no)

    def __str__(self):
        return f"{self.name} ({self.student_no})" if self.student_no else self.name

    class Meta:
        verbose_name = "学生"
        verbose_name_plural = "学生列表"


class CourseEnrollment(models.Model):
    ENROLLMENT_TYPE_CHOICES = [
        ('regular', '正式报名'),
        ('trial', '试听'),
    ]
    STATUS_CHOICES = [
        ('active', '在读'),
        ('withdrawn', '已退班'),
    ]

    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name='enrollments',
        verbose_name="学生",
    )
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name='enrollments',
        verbose_name="课程",
    )
    enrollment_type = models.CharField(
        max_length=16,
        choices=ENROLLMENT_TYPE_CHOICES,
        default='regular',
        verbose_name="报名类型",
    )
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default='active',
        verbose_name="在班状态",
    )
    joined_date = models.DateField(default=date.today, verbose_name="入班日期")
    left_date = models.DateField(null=True, blank=True, verbose_name="退班日期")

    class Meta:
        verbose_name = "课程报名"
        verbose_name_plural = "课程报名"
        unique_together = [('student', 'course')]

    def __str__(self):
        return f"{self.student.name} -> {self.course.course_name} ({self.get_enrollment_type_display()})"


class Session(models.Model):
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='sessions', verbose_name="关联课程")
    session_number = models.IntegerField(default=1, verbose_name="会话编号")
    date = models.DateField(default=date.today, verbose_name="会话日期")
    start_time = models.TimeField(null=True, blank=True, verbose_name="会话开始时间")
    end_time = models.TimeField(null=True, blank=True, verbose_name="会话结束时间")
    tier_student_count = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name="原班定档人数(可选)",
        help_text="请假人数较多时可指定本节课原班人数，留空则按本节非试听人数定档",
    )
    notes = models.TextField(blank=True, default='', verbose_name="备注")

    objects = SessionManager()

    def __str__(self):
        return f"{self.date} - {self.course.course_name} - 第{self.session_number}次课"

    class Meta:
        ordering = ['-date', '-session_number']
        verbose_name = "课次"
        verbose_name_plural = "课次列表"
        constraints = [
            models.UniqueConstraint(
                fields=['course', 'session_number'],
                name='uniq_course_session_number',
            )
        ]


class Attendance(models.Model):
    STATUS_CHOICES = [
        ('present', '已签到'),
        ('late', '迟到'),
        ('absent', '缺席'),
        ('leave', '请假'),
    ]
    SOURCE_CHOICES = [
        ('manual', '手工录入'),
        ('makeup', '补录'),
    ]

    student = models.ForeignKey(Student, on_delete=models.CASCADE, verbose_name="关联学生")
    date = models.DateField(default=date.today, verbose_name="考勤日期")
    timestamp = models.DateTimeField(default=timezone.now, verbose_name="签到时间戳")
    session = models.ForeignKey(
        Session,
        on_delete=models.CASCADE,
        null=True,
        related_name='attendance_records',
        verbose_name="关联会话",
    )
    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default='absent',
        verbose_name="考勤状态",
    )
    is_trial = models.BooleanField(default=False, verbose_name="是否试听")
    source = models.CharField(
        max_length=16,
        choices=SOURCE_CHOICES,
        default='manual',
        verbose_name="记录来源",
    )
    unit_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="适用单价(元/人/节)",
    )
    calculated_fee = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="学生应交费用(元)",
    )

    class Meta:
        verbose_name = "考勤记录"
        verbose_name_plural = "考勤记录"
        constraints = [
            models.UniqueConstraint(
                fields=['student', 'session'],
                condition=models.Q(session__isnull=False),
                name='uniq_student_session_attendance',
            )
        ]

    def __str__(self):
        return f"{self.student.name} - {self.date} - {self.status}"


class AttendanceRateRule(models.Model):
    """班级人数档位-单价规则（元/人/节）"""
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='rate_rules', verbose_name="关联课程")
    min_students = models.IntegerField(verbose_name="最低人数")
    max_students = models.IntegerField(verbose_name="最高人数")
    price_per_student = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="单人单价（元/人/节）",
    )
    # 兼容旧代码/测试的字段镜像，save() 时自动与 price_per_student 对齐
    rate_per_hour = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="兼容单价字段",
    )
    effective_from = models.DateField(default=date(2000, 1, 1), verbose_name="生效日期")
    effective_to = models.DateField(null=True, blank=True, verbose_name="失效日期")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    def save(self, *args, **kwargs):
        if (self.price_per_student is None or self.price_per_student == Decimal('0.00')) and self.rate_per_hour is not None:
            self.price_per_student = self.rate_per_hour
        if self.rate_per_hour is None or self.rate_per_hour != self.price_per_student:
            self.rate_per_hour = self.price_per_student
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = "人数-单价规则"
        verbose_name_plural = "人数-单价规则"
        ordering = ['min_students', '-effective_from']
        constraints = [
            models.CheckConstraint(
                check=models.Q(max_students__gte=models.F('min_students')),
                name='max_gte_min',
            )
        ]

    def __str__(self):
        return f"{self.course.course_name}: {self.min_students}-{self.max_students}人 -> ¥{self.price_per_student}/人/节"


class SessionFee(models.Model):
    """单次课计费快照（定档人数 + 单价 + 当节总费用）"""
    session = models.OneToOneField(
        Session,
        on_delete=models.CASCADE,
        related_name='fee_calculation',
        verbose_name="关联会话",
    )
    enrolled_count = models.IntegerField(default=0, verbose_name="定档报名人数")
    attendance_count = models.IntegerField(default=0, verbose_name="计费签到人数")
    applicable_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="单人单价(元/人/节)",
    )
    calculated_fee = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="本节总费用(元)",
    )
    calculation_time = models.DateTimeField(auto_now=True, verbose_name="计算时间")
    notes = models.TextField(blank=True, verbose_name="计算说明")

    class Meta:
        verbose_name = "课次计费"
        verbose_name_plural = "课次计费"

    def __str__(self):
        return f"{self.session} - ¥{self.calculated_fee}"


from .utils.fee_calculation import calculate_session_fee

Session.calculate_fee = calculate_session_fee
