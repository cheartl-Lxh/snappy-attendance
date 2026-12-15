from django.contrib import admin
from django.utils.html import format_html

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


def _badge(text, variant='slate'):
    return format_html('<span class="sa-admin-badge sa-admin-badge--{}">{}</span>', variant, text)


class AttendanceRateRuleInline(admin.TabularInline):
    model = AttendanceRateRule
    extra = 1
    fields = ['min_students', 'max_students', 'price_per_student', 'effective_from', 'effective_to']


class CourseTimeSlotInline(admin.TabularInline):
    model = CourseTimeSlot
    extra = 1
    ordering = ['order', 'start_time']


class CourseEnrollmentInline(admin.TabularInline):
    model = CourseEnrollment
    extra = 1
    autocomplete_fields = ['student']


@admin.register(Course)
class CourseAdmin(admin.ModelAdmin):
    list_display = ['course_name', 'active_regular_badge', 'get_rate_rules', 'get_time_slots', 'session_count_display']
    search_fields = ['course_name', 'description']
    list_per_page = 25
    inlines = [AttendanceRateRuleInline, CourseTimeSlotInline, CourseEnrollmentInline]

    def active_regular_badge(self, obj):
        return _badge(f"{obj.active_regular_enrollment_count()} 人在读", 'indigo')
    active_regular_badge.short_description = "正式报名人数"

    def get_rate_rules(self, obj):
        rules = obj.rate_rules.all()
        if not rules:
            return _badge("未配置", 'amber')
        return " | ".join([f"{r.min_students}-{r.max_students}人: ¥{r.price_per_student}" for r in rules])
    get_rate_rules.short_description = "单价档位"

    def get_time_slots(self, obj):
        slots = obj.time_slots.all().order_by('start_time')
        if not slots:
            return "-"
        return ", ".join([f"{s.start_time.strftime('%H:%M')}-{s.end_time.strftime('%H:%M')}" for s in slots])
    get_time_slots.short_description = "参考时段"

    def session_count_display(self, obj):
        return f"{obj.sessions.count()} 节"
    session_count_display.short_description = "累计课次"


@admin.register(AttendanceRateRule)
class AttendanceRateRuleAdmin(admin.ModelAdmin):
    list_display = ['course', 'tier_range_badge', 'price_display', 'effective_from', 'effective_to']
    list_filter = ['course', 'effective_from']
    search_fields = ['course__course_name']
    list_select_related = ['course']
    list_per_page = 25

    def tier_range_badge(self, obj):
        return _badge(f"{obj.min_students} - {obj.max_students} 人", 'indigo')
    tier_range_badge.short_description = "人数区间"

    def price_display(self, obj):
        return _badge(f"¥{obj.price_per_student:.2f}/人/节", 'sage')
    price_display.short_description = "单人单价"


@admin.register(SessionFee)
class SessionFeeAdmin(admin.ModelAdmin):
    list_display = ['session', 'enrolled_badge', 'attendance_badge', 'rate_display', 'total_fee_badge', 'calculation_time']
    list_filter = ['session__course', 'calculation_time']
    search_fields = ['session__course__course_name', 'notes']
    list_select_related = ['session__course']
    readonly_fields = ['calculation_time']
    list_per_page = 25

    def enrolled_badge(self, obj):
        return _badge(f"{obj.enrolled_count} 人", 'indigo')
    enrolled_badge.short_description = "定档人数"

    def attendance_badge(self, obj):
        return _badge(f"{obj.attendance_count} 人", 'slate')
    attendance_badge.short_description = "计费签到"

    def rate_display(self, obj):
        return f"¥{obj.applicable_rate:.2f}"
    rate_display.short_description = "单价"

    def total_fee_badge(self, obj):
        return _badge(f"¥{obj.calculated_fee:.2f}", 'sage' if obj.calculated_fee > 0 else 'slate')
    total_fee_badge.short_description = "本节总费用"


from .utils.fee_calculation import calculate_session_fee


@admin.action(description="重新计算选中课次费用")
def recalculate_selected_sessions(modeladmin, request, queryset):
    for session in queryset:
        calculate_session_fee(session, force_recompute_tier=True)


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ['course', 'session_number_badge', 'date', 'time_range_display', 'tier_student_count', 'fee_summary_badge']
    list_filter = ['course', 'date']
    search_fields = ['course__course_name', 'notes']
    date_hierarchy = 'date'
    ordering = ['-date', '-session_number']
    list_select_related = ['course', 'fee_calculation']
    actions = [recalculate_selected_sessions]
    list_per_page = 25

    def session_number_badge(self, obj):
        return _badge(f"第 {obj.session_number} 次", 'indigo')
    session_number_badge.short_description = "课次"

    def time_range_display(self, obj):
        if obj.start_time and obj.end_time:
            return f"{obj.start_time.strftime('%H:%M')} - {obj.end_time.strftime('%H:%M')}"
        return "-"
    time_range_display.short_description = "上课时段"

    def fee_summary_badge(self, obj):
        fee = getattr(obj, 'fee_calculation', None)
        if not fee:
            return _badge("未计算", 'amber')
        return _badge(f"¥{fee.calculated_fee:.2f} ({fee.attendance_count}人)", 'sage')
    fee_summary_badge.short_description = "费用快照"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        try:
            professor = Professor.objects.get(user=request.user)
            return qs.filter(course__professors=professor)
        except Professor.DoesNotExist:
            return qs.none()


@admin.register(Attendance)
class AttendanceAdmin(admin.ModelAdmin):
    list_display = ['student', 'session', 'date', 'status_badge', 'trial_badge', 'source_badge', 'fee_display']
    list_filter = ['status', 'is_trial', 'source', 'date', 'session__course']
    search_fields = ['student__name', 'student__student_no', 'session__course__course_name']
    date_hierarchy = 'date'
    ordering = ['-timestamp']
    list_select_related = ['student', 'session__course']
    list_per_page = 25

    def status_badge(self, obj):
        mapping = {
            'present': ('已签到', 'sage'),
            'late': ('迟到', 'amber'),
            'leave': ('请假', 'indigo'),
            'absent': ('缺席', 'rose'),
        }
        label, variant = mapping.get(obj.status, (obj.status, 'slate'))
        return _badge(label, variant)
    status_badge.short_description = "考勤状态"

    def trial_badge(self, obj):
        return _badge("试听免费", 'indigo') if obj.is_trial else "-"
    trial_badge.short_description = "试听"

    def source_badge(self, obj):
        return _badge(obj.get_source_display(), 'amber' if obj.source == 'makeup' else 'slate')
    source_badge.short_description = "来源"

    def fee_display(self, obj):
        val = obj.calculated_fee or 0
        return format_html('<span style="font-variant-numeric:tabular-nums;font-weight:600;">¥{}</span>', f"{val:.2f}")
    fee_display.short_description = "应交费用"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        try:
            professor = Professor.objects.get(user=request.user)
            return qs.filter(session__course__professors=professor)
        except Professor.DoesNotExist:
            return qs.none()


@admin.register(Student)
class StudentAdmin(admin.ModelAdmin):
    list_display = ['student_no', 'name', 'phone', 'status_badge', 'courses_count']
    list_filter = ['status']
    search_fields = ['name', 'student_no', 'phone']
    list_per_page = 25
    fieldsets = (
        ('基础档案', {'fields': ('student_no', 'name', 'phone', 'status')}),
        ('关联登录账号（可选）', {'fields': ('user',), 'classes': ('collapse',)}),
    )

    def status_badge(self, obj):
        mapping = {'active': ('在读', 'sage'), 'paused': ('停课', 'amber'), 'quit': ('退班', 'slate')}
        label, variant = mapping.get(obj.status, (obj.status, 'slate'))
        return _badge(label, variant)
    status_badge.short_description = "学生状态"

    def courses_count(self, obj):
        return f"{obj.enrollments.filter(status='active').count()} 门"
    courses_count.short_description = "在读课程"


@admin.register(CourseEnrollment)
class CourseEnrollmentAdmin(admin.ModelAdmin):
    list_display = ['student', 'course', 'type_badge', 'status_badge', 'joined_date', 'left_date']
    list_filter = ['course', 'enrollment_type', 'status']
    search_fields = ['student__name', 'student__student_no', 'course__course_name']
    list_select_related = ['student', 'course']
    autocomplete_fields = ['student']
    list_per_page = 25

    def type_badge(self, obj):
        return _badge("试听", 'indigo') if obj.enrollment_type == 'trial' else _badge("正式报名", 'sage')
    type_badge.short_description = "报名类型"

    def status_badge(self, obj):
        return _badge("在读", 'sage') if obj.status == 'active' else _badge("已退班", 'slate')
    status_badge.short_description = "在班状态"


@admin.register(Professor)
class ProfessorAdmin(admin.ModelAdmin):
    list_display = ['name', 'user', 'course_list_badge']
    search_fields = ['name', 'user__username']
    filter_horizontal = ['courses']
    list_select_related = ['user']
    list_per_page = 25

    def course_list_badge(self, obj):
        names = [c.course_name for c in obj.courses.all()]
        return ", ".join(names) if names else _badge("未分配课程", 'amber')
    course_list_badge.short_description = "授课课程"


@admin.register(CourseTimeSlot)
class CourseTimeSlotAdmin(admin.ModelAdmin):
    list_display = ['course', 'slot_name', 'start_time', 'end_time', 'order']
    list_filter = ['course']
    list_select_related = ['course']
    ordering = ['course', 'order', 'start_time']
    list_per_page = 25
