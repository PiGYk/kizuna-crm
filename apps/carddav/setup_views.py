"""UI-сторінка для генерації CardDAV токена (лише адмін).

URL: /carddav-setup/
Токен показується один раз — після генерації; у БД лежить тільки хеш.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .models import CardDAVToken


def _admin_only(request):
    if not request.user.is_admin():
        raise PermissionDenied


@login_required
def setup_page(request):
    _admin_only(request)
    cdt = CardDAVToken.objects.filter(user=request.user).first()
    base = request.build_absolute_uri('/').rstrip('/')
    carddav_url = f'{base}/carddav/{request.user.username}/'
    # одноразовий показ: токен лежить у сесії лише до першого відкриття сторінки
    new_token = request.session.pop('carddav_new_token', None)
    return render(request, 'carddav/setup.html', {
        'cdt': cdt,
        'has_token': bool(cdt and cdt.token_hash),
        'new_token': new_token,
        'carddav_url': carddav_url,
        'username': request.user.username,
        'host': request.get_host(),
    })


@login_required
@require_POST
def regenerate_token(request):
    _admin_only(request)
    cdt = CardDAVToken.get_or_create_for(request.user)
    request.session['carddav_new_token'] = cdt.regenerate()
    messages.success(request, 'Новий токен згенеровано. Старий більше не працює.')
    return redirect('carddav_setup')
