from django.contrib import admin
from django.contrib.admin.apps import AdminConfig

class Adminsite(admin.AdminSite):
    site_header = '学生签到计费管理系统'
    site_title = '学生签到计费管理系统'
    index_title = '欢迎来到学生签到计费管理系统'

class Adminconfg(AdminConfig):
    default_site = 'home.adminsite.Adminsite'
