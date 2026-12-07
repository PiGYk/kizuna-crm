# -*- coding: utf-8 -*-
"""Вхід у демо з лендінгу без логіна/пароля.

Людина лишає номер у попапі -> валідуємо -> пишемо DemoLead ->
автоматично логінимо в демо-клініку (org slug='demo') -> кидаємо в кабінет.
"""
import re

from django.contrib.auth import get_user_model, login as auth_login
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.http import JsonResponse, HttpResponseNotAllowed
from django.views.decorators.http import require_POST
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

# Приймаємо тільки український мобільний: +380XXXXXXXXX або 0XXXXXXXXX
_PHONE_RE = re.compile(r'^(\+380\d{9}|0\d{9})$')


def _client_ip(request):
    # Остання адреса XFF дописана нашим nginx; перша — підконтрольна клієнту.
    from config.client_ip import client_ip_from_proxy
    return client_ip_from_proxy(request) or '0.0.0.0'


@require_POST
def demo_start(request):
    ip = _client_ip(request)

    # Захист від сміття: не більше 5 заявок з IP за годину.
    rl_key = f'demo-rl:{ip}'
    count = cache.get(rl_key, 0)
    if count >= 5:
        return JsonResponse(
            {'ok': False, 'error': 'Забагато спроб. Спробуйте трохи згодом.'},
            status=429,
        )

    phone = (request.POST.get('phone') or '').strip()
    phone = phone.replace(' ', '').replace('-', '').replace('(', '').replace(')', '')
    if not _PHONE_RE.match(phone):
        return JsonResponse(
            {'ok': False, 'error': 'Вкажіть номер у форматі +380XXXXXXXXX або 0XXXXXXXXX'},
            status=400,
        )

    cache.set(rl_key, count + 1, timeout=3600)

    from apps.clinic.models import DemoLead, DemoTenant
    lead = DemoLead.objects.create(
        phone=phone,
        ip=ip,
        user_agent=request.META.get('HTTP_USER_AGENT', '')[:2000],
        utm_source=request.GET.get('utm_source', '')[:120],
        utm_medium=request.GET.get('utm_medium', '')[:120],
        utm_campaign=request.GET.get('utm_campaign', '')[:120],
        referer=request.META.get('HTTP_REFERER', '')[:500],
    )

    User = get_user_model()

    # Своя клініка на кожного гостя: беремо готову з пулу (генерувати на місці
    # не можна — це ~8 с очікування). Вибір атомарний, щоб двом гостям не
    # дісталась одна й та сама клініка.
    username = None
    with transaction.atomic():
        slot = (
            DemoTenant.objects
            .select_for_update(skip_locked=True)
            .filter(taken_at__isnull=True)
            .order_by('created_at')
            .first()
        )
        if slot is not None:
            slot.taken_at = timezone.now()
            slot.lead = lead
            slot.save(update_fields=['taken_at', 'lead'])
            username = slot.username

    demo = None
    if username:
        demo = User.objects.filter(username=username, is_active=True).first()
    if demo is None:
        # запасний варіант: спільна демо-клініка, щоб гість не лишився ні з чим
        demo = User.objects.filter(
            username='demo', organization__slug='demo', is_active=True).first()
    if demo is None:
        return JsonResponse(
            {'ok': False, 'error': 'Демо тимчасово недоступне, спробуйте пізніше.'},
            status=503,
        )

    auth_login(request, demo, backend='django.contrib.auth.backends.ModelBackend')
    return JsonResponse({'ok': True, 'redirect': '/dashboard/'})


@require_POST
def contact_submit(request):
    """Форма «зв'яжіться зі мною» з лендінгу: ім'я + телефон + пошта обов'язкові.
    Пишемо ContactLead(notified=false) — далі сторож ядра забере й повідомить Олега."""
    ip = _client_ip(request)

    rl_key = f"contact-rl:{ip}"
    count = cache.get(rl_key, 0)
    if count >= 5:
        return JsonResponse(
            {"ok": False, "error": "Забагато заявок. Спробуйте трохи згодом."},
            status=429,
        )

    name = (request.POST.get("name") or "").strip()[:120]
    phone = (request.POST.get("phone") or "").strip()
    phone = phone.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    email = (request.POST.get("email") or "").strip()[:254]
    message = (request.POST.get("message") or "").strip()[:2000]

    if len(name) < 2:
        return JsonResponse(
            {"ok": False, "error": "Вкажіть, як до вас звертатись."}, status=400)
    if not _PHONE_RE.match(phone):
        return JsonResponse(
            {"ok": False, "error": "Телефон у форматі +380XXXXXXXXX або 0XXXXXXXXX"},
            status=400)
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse(
            {"ok": False, "error": "Перевірте адресу електронної пошти."}, status=400)

    cache.set(rl_key, count + 1, timeout=3600)

    from apps.clinic.models import ContactLead
    ContactLead.objects.create(
        name=name,
        phone=phone,
        email=email,
        message=message,
        ip=ip,
        user_agent=request.META.get("HTTP_USER_AGENT", "")[:2000],
        utm_source=request.GET.get("utm_source", "")[:120],
        utm_medium=request.GET.get("utm_medium", "")[:120],
        utm_campaign=request.GET.get("utm_campaign", "")[:120],
        referer=request.META.get("HTTP_REFERER", "")[:500],
    )
    return JsonResponse({"ok": True})
