from django.contrib import admin
from django.urls import path, include
from . import views
# 仅导入已在views.py中实现的视图（注释未实现的，避免导入错误）
from .views import *

# URL patterns for the app
urlpatterns = [
    # Django 自带管理员后台（重命名避免冲突）
    path('admin/', admin.site.urls),  
    
    # 认证相关（Django原生登录/注销，无需额外代码）
    path('accounts/', include('django.contrib.auth.urls')),
    
    # 首页
    path('', views.HomeView.as_view(), name='home'),
    
    # ========== 管理员专属路由（暂注释，待实现AdminDashboardView后取消） ==========
    path('admin-dashboard/', AdminDashboardView.as_view(), name='admin_dashboard'),
    path('system-status/', SystemStatusView.as_view(), name='system_status'),       
    
    # ========== 教师专属路由（核心功能，已实现） ==========
    path('professor/', ProfessorDashboardView.as_view(), name='professor_dashboard'),  # 教师仪表盘
    # path('professor/display-codes/', DisplayCodesView.as_view(), name='display_codes'),  # 考勤码展示
    path('professor/attendance-management/', AttendanceManagementView.as_view(), name='attendance_management'),  # 考勤管理
    path('professor/attendance/', ProfessorAttendanceView.as_view(), name='professor_attendance'),  # 教师考勤记录
    
    # ========== 通用确认页（教师） ==========
    path('confirmation/', ConfirmationView.as_view(), name='confirmation'),
    
    # # ========== API 接口（核心功能，已实现） ==========
    # path('api/azure-function/', call_azure_function, name='azure_function'),       # 生成考勤码
    # path('api/delete-code/', call_delete_function, name='delete_code'),             # 删除考勤码
    # path('api/health/', views.health_check, name='health_check'),                   # 健康检查
    # path('api/debug/', views.debug_api, name='debug_api'),                         # 调试接口（可选）
    
    # ========== 费率/课时费/导出（核心功能，已实现） ==========
    path('rate-rules/', views.RateRulesView.as_view(), name='rate_rules'),                 # 费率规则管理
    path('fee-calculation/', views.FeeCalculationView.as_view(), name='fee_calculation'), # 课时费计算
    path('export-excel/', views.ExportExcelView.as_view(), name='export_excel'),           # 导出Excel报表
    path('export-selected-sessions/', views.ExportSelectedSessionsView.as_view(), name='export_selected_sessions'),
    path('professor/export-selected-sessions/', views.ProfessorExportSelectedSessionsView.as_view(), name='professor_export_selected_sessions'),
    path('student-fee-summary/', views.StudentFeeSummaryView.as_view(), name='student_fee_summary'),
    path('export-student-fees/', views.ExportStudentFeesView.as_view(), name='export_student_fees'),
    # 导出详细签到表（单个会话）
    path('export-attendance/<int:session_id>/', views.ExportAttendanceDetailView.as_view(), name='export_attendance_detail'),
    
    # ========== 登录/注册（核心功能，已实现） ==========
    path('login/', views.login, name='login'),
    path('logout/', views.logout, name='logout'),
    path('professor/student-search/', views.student_search, name='student_search'),
    path('register/', views.auth_register, name='register'),
    path('userauth/', views.userauth, name='userauth'),
    path('captcha/', include('captcha.urls')),       # 图片验证码 路由
    path('refresh_captcha/', refresh_captcha),        # 刷新验证码 路由
]