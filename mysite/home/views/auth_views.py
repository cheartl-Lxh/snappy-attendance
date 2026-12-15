import json

from captcha.helpers import captcha_image_url
from captcha.models import CaptchaStore
from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views import View

from ..models import Professor
from .common import _is_admin, _user_role


def captcha():
    """生成验证码（返回 hashkey 和图片 URL）。"""
    hashkey = CaptchaStore.generate_key()
    image_url = captcha_image_url(hashkey)
    return {'hashkey': hashkey, 'image_url': image_url}


def refresh_captcha(request):
    """刷新验证码接口（返回 JSON）。"""
    return HttpResponse(json.dumps(captcha()), content_type='application/json')


def jarge_captcha(captchaStr, captchaHashkey):
    """验证验证码并一次性消费，防止同一验证码在过期前被重复重放。"""
    if captchaStr and captchaHashkey:
        deleted, _ = CaptchaStore.objects.filter(
            hashkey=captchaHashkey,
            response=captchaStr.strip().lower(),
            expiration__gt=timezone.now(),
        ).delete()
        return deleted > 0
    return False


def login(request):
    """登录页面（生成验证码）。"""
    return render(request, 'home/login.html', {'captcha': captcha()})


def logout(request):
    auth_logout(request)
    return redirect('/login/')


@login_required
def auth_register(request):
    """单机构内部模式：禁止公开自助注册，仅管理员可创建账号。"""
    if not _is_admin(request.user):
        return HttpResponseForbidden("仅管理员可创建账号，请联系管理员开通。")

    if request.method == 'POST':
        username = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        password2 = request.POST.get('password2') or ''
        email = (request.POST.get('email') or '').strip()
        display_name = (request.POST.get('display_name') or username).strip()
        role_type = request.POST.get('role_type', 'professor')

        if not username or not password:
            return render(request, 'home/auth_register.html', {'message': {'msg': '用户名和密码不能为空！'}})
        if password != password2:
            return render(request, 'home/auth_register.html', {'message': {'msg': '两次密码不一致，请重新输入！'}})
        if User.objects.filter(username=username).exists():
            return render(request, 'home/auth_register.html', {'message': {'msg': '用户名已经存在，请重新输入！'}})

        with transaction.atomic():
            user = User.objects.create_user(
                username=username,
                is_active=True,
                password=password,
                email=email,
                is_superuser=(role_type == 'admin'),
                is_staff=(role_type == 'admin'),
            )
            if role_type == 'professor' and len(display_name) >= 2:
                Professor.objects.get_or_create(user=user, defaults={'name': display_name})

        messages.success(request, f"已创建账号 {username}")
        return redirect('user_management')

    return render(request, 'home/auth_register.html')


def userauth(request):
    """登录认证（校验验证码 + 用户名密码）。"""
    if request.method != 'POST':
        return redirect('login')

    username = (request.POST.get('username') or '').strip()
    password = request.POST.get('password') or ''
    captcha_str = request.POST.get('captcha')
    hashkey = request.POST.get('hashkey')

    if not jarge_captcha(captcha_str, hashkey):
        return render(
            request,
            'home/login.html',
            {'message': {'msg': '验证码错误或已过期，请重新输入'}, 'username': username, 'captcha': captcha()},
        )

    user = authenticate(username=username, password=password)
    if user:
        auth_login(request, user)
        return redirect('home')

    existing = User.objects.filter(username=username).first()
    if existing and not existing.is_active and existing.check_password(password):
        err_msg = '该账号已被管理员停用，请联系管理员重新启用'
    else:
        err_msg = '用户名或密码错误'
    return render(
        request,
        'home/login.html',
        {'message': {'msg': err_msg}, 'username': username, 'captcha': captcha()},
    )


class ChangePasswordView(LoginRequiredMixin, View):
    """已登录用户（教师/管理员）自助修改本人密码。"""
    template_name = 'home/change_password.html'

    def _style_form(self, form):
        for field in form.fields.values():
            field.widget.attrs.setdefault('class', 'form-control')
        return form

    def get(self, request):
        form = self._style_form(PasswordChangeForm(request.user))
        return render(request, self.template_name, {
            'form': form,
            'role': _user_role(request.user),
        })

    def post(self, request):
        form = self._style_form(PasswordChangeForm(request.user, request.POST))
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "密码已更新！后续请使用新密码登录。")
            return redirect('home')
        return render(request, self.template_name, {
            'form': form,
            'role': _user_role(request.user),
        })
