from django.db import models
from django.conf import settings
from django.core.validators import MinLengthValidator
from django.utils import timezone
from datetime import datetime, date, time

# SessionManager：用于创建新课程会话的自定义管理器
class SessionManager(models.Manager):
    def create_new_session(self, course, date):
        """
        创建新课程会话
        :param course: 关联的课程对象
        :param date: 会话日期
        :return: 新建的Session对象
        """
        # 计算下一个会话编号
        last_session = Session.objects.filter(course=course).order_by('session_number').last()
        next_session_number = last_session.session_number + 1 if last_session else 1

        # 创建新的会话记录
        session = self.create(course=course, date=date, session_number=next_session_number)
        return session

# Course：课程信息模型
class Course(models.Model):
    course_name = models.CharField(max_length=255, validators=[MinLengthValidator(2, "课程名称长度必须大于2个字符")],verbose_name="课程名称")
    # semester = models.CharField(max_length=255, verbose_name="学期")
    description = models.TextField(blank=True, null=True, verbose_name="课程描述")

    def __str__(self):
        return self.course_name
    class Meta:
        verbose_name = "课程"
        verbose_name_plural = "课程列表"

# CourseTimeSlot：课程时间段模型
class CourseTimeSlot(models.Model):
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='time_slots', verbose_name="关联课程")
    start_time = models.TimeField(verbose_name="开始时间")
    end_time = models.TimeField(verbose_name="结束时间")
    slot_name = models.CharField(max_length=100, blank=True, null=True, verbose_name="时间段名称", help_text="如：第一节课、第二节课等")
    order = models.PositiveIntegerField(default=1, verbose_name="排序")

    class Meta:
        verbose_name = "课程时间段"
        verbose_name_plural = "课程时间段"
        ordering = ['order', 'start_time']
        unique_together = ['course', 'order']

    def __str__(self):
        name = self.slot_name or f"{self.start_time.strftime('%H:%M')}-{self.end_time.strftime('%H:%M')}"
        return f"{self.course.course_name} - {name}"


# Professor：教师信息模型
class Professor(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name="关联用户")
    name = models.CharField(max_length=255, validators=[MinLengthValidator(2, "姓名长度必须大于2个字符")], verbose_name="教师姓名")
    courses = models.ManyToManyField(Course, related_name='professors', verbose_name="授课课程")

    def __str__(self):
        return self.name
    class Meta:
        verbose_name = "教师"
        verbose_name_plural = "教师列表"

# Student：学生信息模型
class Student(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, verbose_name="关联用户")
    name = models.CharField(max_length=255, validators=[MinLengthValidator(2, "姓名长度必须大于2个字符")], verbose_name="学生姓名")
    courses = models.ManyToManyField(Course, related_name='students', verbose_name="所选课程")

    def __str__(self):
        return self.name
    class Meta:
        verbose_name = "学生"
        verbose_name_plural = "学生列表"

# Session：单节课程会话模型
# 通过SessionManager管理器创建
class Session(models.Model):
    course = models.ForeignKey(Course, on_delete=models.CASCADE, verbose_name="关联课程")
    session_number = models.IntegerField(default=1, verbose_name="会话编号")
    date = models.DateField(default=date.today, verbose_name="会话日期")
    # 可选：记录本次会话的开始/结束时间（用于按指定时间段计费）
    start_time = models.TimeField(null=True, blank=True, verbose_name="会话开始时间")
    end_time = models.TimeField(null=True, blank=True, verbose_name="会话结束时间")
    
    objects = SessionManager()  # 绑定自定义管理器

    def __str__(self):
        string_parts = [f"会话: {self.date} - {self.course.course_name}"]

        # 遍历关联的考勤记录
        for record in self.attendance_records.all():
            string_parts.append(f"{record.student.name} - {record.date} - {record.status}")

        return '\n'.join(string_parts)
    class Meta:
        ordering = ['-date']

# Attendance：考勤记录模型
# 记录特定学生在特定日期的考勤状态
class Attendance(models.Model):
    student = models.ForeignKey(Student, on_delete=models.CASCADE, verbose_name="关联学生")
    date = models.DateField(default=date.today, verbose_name="考勤日期")
    timestamp = models.DateTimeField(default=timezone.now, verbose_name="签到时间戳")
    session = models.ForeignKey(Session, on_delete=models.CASCADE, null=True, related_name='attendance_records', verbose_name="关联会话")
    status = models.CharField(
        max_length=10, 
        choices=[('present', '已签到'), ('late', '迟到'), ('absent', '缺席')], 
        default='absent',
        verbose_name="考勤状态"
    )
    # 单个学生在该次会话的费用分摊（可为空，方便回填）
    calculated_fee = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name="学生分摊费用")

    def __str__(self):
        return f"{self.student.name} - {self.timestamp} - {self.status}"

class AttendanceRateRule(models.Model):
    """人数-费率浮动规则配置"""
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='rate_rules', verbose_name="关联课程")
    min_students = models.IntegerField(verbose_name="最低人数")
    max_students = models.IntegerField(verbose_name="最高人数")
    rate_per_hour = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        verbose_name="课时费率（元/小时）"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    
    class Meta:
        verbose_name = "人数-费率规则"
        verbose_name_plural = "人数-费率规则"
        ordering = ['min_students']
        constraints = [
            models.CheckConstraint(
                check=models.Q(max_students__gte=models.F('min_students')),
                name='max_gte_min'  # 约束名称：最高人数≥最低人数
            )
        ]
    
    def __str__(self):
        return f"{self.course.course_name}: {self.min_students}-{self.max_students}人 -> ¥{self.rate_per_hour}/课时"

class SessionFee(models.Model):
    """课时费计算结果存储"""
    session = models.OneToOneField(
        Session, 
        on_delete=models.CASCADE,
        related_name='fee_calculation',
        verbose_name="关联会话"
    )
    attendance_count = models.IntegerField(verbose_name="实际出勤人数")
    applicable_rate = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        verbose_name="适用费率"
    )
    calculated_fee = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        verbose_name="计算课时费"
    )
    calculation_time = models.DateTimeField(auto_now=True, verbose_name="计算时间")
    notes = models.TextField(blank=True, verbose_name="计算说明")
    
    def __str__(self):
        return f"{self.session} - 课时费: ¥{self.calculated_fee}"

# 为Session模型添加计算课时费的方法
def calculate_session_fee(self):
    """计算单次课程的课时费 - 按时间段统计签到人数并计算费用"""
    from django.db.models import Count, Q
    from decimal import Decimal
    from datetime import datetime as dt  # 统一导入并使用别名
    
    # 如果会话指定了 start_time/end_time，则优先按该时间段计算
    if getattr(self, 'start_time', None) and getattr(self, 'end_time', None):
        # 按会话指定时间段计算
        start_dt = dt.combine(self.date, self.start_time)
        end_dt = dt.combine(self.date, self.end_time)
        hours_in_slot = (end_dt - start_dt).total_seconds() / 3600

        present_count = self.attendance_records.filter(
            Q(status='present') | Q(status='late')
        ).count()

        # 选择适用费率
        rate_rules = self.course.rate_rules.all().order_by('min_students')
        applicable_rate = None
        for rule in rate_rules:
            if rule.min_students <= present_count <= rule.max_students:
                applicable_rate = rule.rate_per_hour
                break

        if not applicable_rate:
            if rate_rules.exists():
                applicable_rate = rate_rules.last().rate_per_hour
            else:
                applicable_rate = Decimal('180')

        calculated_fee = Decimal(present_count) * Decimal(applicable_rate) * Decimal(hours_in_slot)

        SessionFee.objects.update_or_create(
            session=self,
            defaults={
                'attendance_count': present_count,
                'applicable_rate': applicable_rate,
                'calculated_fee': calculated_fee,
                'notes': f"会话时间: {self.start_time}-{self.end_time}, 人数: {present_count}, 费率: ¥{applicable_rate}/小时, 时长: {hours_in_slot}小时"
            }
        )

        return float(calculated_fee)

    # 获取该课程的时间段配置
    time_slots = self.course.time_slots.all().order_by('start_time')
    if not time_slots.exists():
        # 如果没有配置时间段，使用原有逻辑（按总人数计算）
        present_count = self.attendance_records.filter(
            Q(status='present') | Q(status='late')
        ).count()
        
        rate_rules = self.course.rate_rules.all().order_by('min_students')
        applicable_rate = None
        for rule in rate_rules:
            if rule.min_students <= present_count <= rule.max_students:
                applicable_rate = rule.rate_per_hour
                break
        
        if not applicable_rate:
            if rate_rules.exists():
                applicable_rate = rate_rules.last().rate_per_hour
            else:
                applicable_rate = 180
        
        hours_per_session = 1
        calculated_fee = Decimal(present_count) * Decimal(applicable_rate) * Decimal(hours_per_session)
        
        SessionFee.objects.update_or_create(
            session=self,
            defaults={
                'attendance_count': present_count,
                'applicable_rate': applicable_rate,
                'calculated_fee': calculated_fee,
                'notes': f"总人数: {present_count}, 费率: ¥{applicable_rate}/小时, 时长: {hours_per_session}小时"
            }
        )
        
        return float(calculated_fee)
    
    # 按时间段计算费用的逻辑
    total_fee = 0
    fee_details = []
    
    for slot in time_slots:
        # 计算该时间段内的签到人数
        # 注意：timestamp是UTC时间，我们需要将其转换为本地时间进行比较
        slot_attendances = []
        for attendance in self.attendance_records.filter(
            Q(status='present') | Q(status='late')
        ):
            # 将UTC时间转换为本地时间（假设是东八区）
            local_time = attendance.timestamp.astimezone(timezone.get_current_timezone()).time()
            if slot.start_time <= local_time < slot.end_time:
                slot_attendances.append(attendance)
        
        present_count = len(slot_attendances)
        
        if present_count == 0:
            continue  # 该时间段无人签到，跳过
        
        # 获取适用的费率规则
        rate_rules = self.course.rate_rules.all().order_by('min_students')
        applicable_rate = None
        for rule in rate_rules:
            if rule.min_students <= present_count <= rule.max_students:
                applicable_rate = rule.rate_per_hour
                break
        
        if not applicable_rate:
            if rate_rules.exists():
                applicable_rate = rate_rules.last().rate_per_hour
            else:
                applicable_rate = 180
        
        # 计算该时间段的小时数
        start_dt = dt.combine(self.date, slot.start_time)  # 使用dt别名
        end_dt = dt.combine(self.date, slot.end_time)
        hours_in_slot = (end_dt - start_dt).total_seconds() / 3600
        
        # 计算该时间段的费用
        from decimal import Decimal
        slot_fee = present_count * Decimal(applicable_rate) * Decimal(hours_in_slot)
        total_fee += slot_fee
        
        fee_details.append(
            f"{slot.slot_name or slot.start_time.strftime('%H:%M')}-{slot.end_time.strftime('%H:%M')}: "
            f"{present_count}人 × ¥{applicable_rate}/小时 × {hours_in_slot}小时 = ¥{slot_fee:.2f}"
        )
    
    # 如果没有时间段费用（所有时间段都无人签到），使用原有逻辑
    if total_fee == 0:
        present_count = self.attendance_records.filter(
            Q(status='present') | Q(status='late')
        ).count()
        
        if present_count > 0:
            rate_rules = self.course.rate_rules.all().order_by('min_students')
            applicable_rate = None
            for rule in rate_rules:
                if rule.min_students <= present_count <= rule.max_students:
                    applicable_rate = rule.rate_per_hour
                    break
            
            if not applicable_rate:
                if rate_rules.exists():
                    applicable_rate = rate_rules.last().rate_per_hour
                else:
                    applicable_rate = 180
            
            hours_per_session = 1
            total_fee = present_count * applicable_rate * hours_per_session
            fee_details = [f"总人数: {present_count}, 费率: ¥{applicable_rate}/小时, 时长: {hours_per_session}小时"]
    
    # 保存计算结果
    notes = "; ".join(fee_details) if fee_details else "无签到记录"
    SessionFee.objects.update_or_create(
        session=self,
        defaults={
            'attendance_count': self.attendance_records.filter(Q(status='present') | Q(status='late')).count(),
            'applicable_rate': 0,  # 按时间段计算时，此字段无意义
            'calculated_fee': total_fee,
            'notes': notes
        }
    )
    
    return total_fee

# 将课时费计算方法绑定到Session模型
Session.calculate_fee = calculate_session_fee