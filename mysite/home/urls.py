from django.contrib import admin
from django.urls import path, include
from . import views

urlpatterns = [
    path('admin/', admin.site.urls),
    path('accounts/', include('django.contrib.auth.urls')),

    # 首页与健康检查
    path('', views.HomeView.as_view(), name='home'),
    path('api/health/', views.health_check, name='health_check'),

    # 管理员专属路由
    path('admin-dashboard/', views.AdminDashboardView.as_view(), name='admin_dashboard'),
    path('system-status/', views.SystemStatusView.as_view(), name='system_status'),
    path('users/', views.UserManagementView.as_view(), name='user_management'),

    # 教师工作台与考勤管理
    path('professor/', views.ProfessorDashboardView.as_view(), name='professor_dashboard'),
    path('professor/attendance-preview/', views.attendance_preview, name='attendance_preview'),
    path('professor/attendance-management/', views.AttendanceManagementView.as_view(), name='attendance_management'),
    path('professor/attendance/', views.ProfessorAttendanceView.as_view(), name='professor_attendance'),
    path('professor/student-search/', views.student_search, name='student_search'),
    path('confirmation/', views.ConfirmationView.as_view(), name='confirmation'),

    # 费率、计费、月结与导出
    path('rate-rules/', views.RateRulesView.as_view(), name='rate_rules'),
    path('fee-calculation/', views.FeeCalculationView.as_view(), name='fee_calculation'),
    path('monthly-bills/', views.MonthlyBillView.as_view(), name='monthly_bills'),
    path('export-excel/', views.ExportExcelView.as_view(), name='export_excel'),
    path('export-selected-sessions/', views.ExportSelectedSessionsView.as_view(), name='export_selected_sessions'),
    path('professor/export-selected-sessions/', views.ProfessorExportSelectedSessionsView.as_view(), name='professor_export_selected_sessions'),
    path('student-fee-summary/', views.StudentFeeSummaryView.as_view(), name='student_fee_summary'),
    path('export-student-fees/', views.ExportStudentFeesView.as_view(), name='export_student_fees'),
    path('export-attendance/<int:session_id>/', views.ExportAttendanceDetailView.as_view(), name='export_attendance_detail'),

    # 登录 / 账号管理（禁止公开自助注册，仅管理员可创建账号）
    path('login/', views.login, name='login'),
    path('logout/', views.logout, name='logout'),
    path('register/', views.auth_register, name='register'),
    path('userauth/', views.userauth, name='userauth'),
    path('captcha/', include('captcha.urls')),
    path('refresh_captcha/', views.refresh_captcha, name='refresh_captcha'),
]
