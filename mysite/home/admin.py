from django.contrib import admin
from .models import Professor, Student, Course, Session, Attendance, AttendanceRateRule, SessionFee, CourseTimeSlot

# --- 内联配置 ---
# 这个内联类允许在 Course 的编辑页面直接管理 AttendanceRateRule
class AttendanceRateRuleInline(admin.TabularInline):
    model = AttendanceRateRule
    extra = 1  # 默认显示的额外空表单数量
    min_num = 1 # 至少需要一个规则

# 这个内联类允许在 Course 的编辑页面直接管理 CourseTimeSlot
class CourseTimeSlotInline(admin.TabularInline):
    model = CourseTimeSlot
    extra = 1  # 默认显示的额外空表单数量
    ordering = ['order', 'start_time']

# --- 模型管理类 ---

@admin.register(Course)
class CourseAdmin(admin.ModelAdmin):
    list_display = ['course_name', 'get_rate_rules', 'get_time_slots']
    inlines = [AttendanceRateRuleInline, CourseTimeSlotInline]
    
    def get_rate_rules(self, obj):
        # 从关联对象中获取所有规则并格式化输出
        rules = obj.rate_rules.all()
        return ", ".join([f"{r.min_students}-{r.max_students}人: ¥{r.rate_per_hour}" for r in rules])
    get_rate_rules.short_description = "费率规则" # 设置表头显示文字
    
    def get_time_slots(self, obj):
        # 从关联对象中获取所有时间段并格式化输出
        slots = obj.time_slots.all().order_by('start_time')
        return ", ".join([f"{s.start_time.strftime('%H:%M')}-{s.end_time.strftime('%H:%M')}" for s in slots])
    get_time_slots.short_description = "时间段" # 设置表头显示文字

@admin.register(AttendanceRateRule)
class AttendanceRateRuleAdmin(admin.ModelAdmin):
    list_display = ['course', 'min_students', 'max_students', 'rate_per_hour']
    list_filter = ['course'] # 按课程筛选
    search_fields = ['course__course_name'] # 按课程名称搜索

@admin.register(SessionFee)
class SessionFeeAdmin(admin.ModelAdmin):
    list_display = ['session', 'attendance_count', 'applicable_rate', 'calculated_fee', 'calculation_time']
    list_filter = ['session__course'] # 按会话所属的课程筛选
    readonly_fields = ['calculation_time'] # 计算时间设为只读

@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ['course', 'session_number', 'date']
    list_filter = ['course', 'date']
    search_fields = ['course__course_name']
    ordering = ['-date', 'session_number']
    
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
    list_display = ['student', 'session', 'date', 'timestamp', 'status']
    list_filter = ['status', 'date', 'session__course']
    search_fields = ['student__name', 'session__course__course_name']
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

# --- 简单注册 ---
# 对于没有复杂配置需求的模型，可以直接注册
admin.site.register(Student)
admin.site.register(Professor)

