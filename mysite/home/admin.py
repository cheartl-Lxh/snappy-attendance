from django.contrib import admin
from .models import (
    Professor,
    Student,
    Course,
    CourseEnrollment,
    Session,
    Attendance,
    AttendanceRateRule,
    SessionFee,
    CourseTimeSlot,
)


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
    list_display = ['course_name', 'active_regular_count', 'get_rate_rules', 'get_time_slots']
    search_fields = ['course_name']
    inlines = [AttendanceRateRuleInline, CourseTimeSlotInline, CourseEnrollmentInline]

    def active_regular_count(self, obj):
        return obj.active_regular_enrollment_count()
    active_regular_count.short_description = "正式报名人数"

    def get_rate_rules(self, obj):
        rules = obj.rate_rules.all()
        return ", ".join([f"{r.min_students}-{r.max_students}人: ¥{r.price_per_student}/人/节" for r in rules])
    get_rate_rules.short_description = "单价规则"

    def get_time_slots(self, obj):
        slots = obj.time_slots.all().order_by('start_time')
        return ", ".join([f"{s.start_time.strftime('%H:%M')}-{s.end_time.strftime('%H:%M')}" for s in slots])
    get_time_slots.short_description = "时间段"


@admin.register(AttendanceRateRule)
class AttendanceRateRuleAdmin(admin.ModelAdmin):
    list_display = ['course', 'min_students', 'max_students', 'price_per_student', 'effective_from', 'effective_to']
    list_filter = ['course', 'effective_from']
    search_fields = ['course__course_name']


@admin.register(SessionFee)
class SessionFeeAdmin(admin.ModelAdmin):
    list_display = ['session', 'enrolled_count', 'attendance_count', 'applicable_rate', 'calculated_fee', 'calculation_time']
    list_filter = ['session__course']
    readonly_fields = ['calculation_time']


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ['course', 'session_number', 'date', 'start_time', 'end_time']
    list_filter = ['course', 'date']
    search_fields = ['course__course_name']
    ordering = ['-date', '-session_number']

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
    list_display = ['student', 'session', 'date', 'status', 'is_trial', 'unit_price', 'calculated_fee']
    list_filter = ['status', 'is_trial', 'date', 'session__course']
    search_fields = ['student__name', 'student__student_no', 'session__course__course_name']
    ordering = ['-timestamp']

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
    list_display = ['student_no', 'name', 'phone', 'status']
    list_filter = ['status']
    search_fields = ['name', 'student_no', 'phone']


@admin.register(CourseEnrollment)
class CourseEnrollmentAdmin(admin.ModelAdmin):
    list_display = ['student', 'course', 'enrollment_type', 'status', 'joined_date', 'left_date']
    list_filter = ['course', 'enrollment_type', 'status']
    search_fields = ['student__name', 'student__student_no', 'course__course_name']


@admin.register(Professor)
class ProfessorAdmin(admin.ModelAdmin):
    list_display = ['name', 'user']
    search_fields = ['name', 'user__username']
    filter_horizontal = ['courses']
