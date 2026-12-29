from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.http import HttpResponse
from django.utils import timezone
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect
from django.views.decorators.csrf import ensure_csrf_cookie

from apps.clinic.media_serve import serve_media
from apps.clinic.demo_views import demo_start, contact_submit
from apps.clinic.views import (
    superadmin_dashboard,
    superadmin_toggle_active,
    superadmin_extend_trial,
    superadmin_remove_trial,
    subscribe_checkout,
    subscribe_success,
    subscribe_callback,
)
from apps.clinic.wayforpay import WAYFORPAY_URL, _sign, MERCHANT_DOMAIN
from apps.dashboard_builder.views import dashboard_view
from apps.carddav import setup_views as carddav_setup_views
from apps.carddav.views import well_known as carddav_well_known
import time as _time


@login_required
def subscribe_test_payment(request):
    """Тестова оплата 1 UAH для перевірки WayForPay інтеграції. ТІЛЬКИ суперюзер:
    order_ref тут має вигляд kizuna-test-*, який callback розпарсити не може, тож
    у клієнта гроші б списались, а підписка не подовжилась."""
    from django.conf import settings
    from django.http import Http404
    if not request.user.is_superuser:
        raise Http404('Not found')
    order_ref = f'kizuna-test-{request.user.pk}-{int(_time.time())}'
    order_date = int(_time.time())
    amount = '1'
    currency = 'UAH'
    product_name = 'Kizuna CRM — Тестовий платіж'
    sig_parts = ';'.join([
        settings.WAYFORPAY_MERCHANT, MERCHANT_DOMAIN, order_ref,
        str(order_date), amount, currency, product_name, '1', amount,
    ])
    fields = {
        'merchantAccount': settings.WAYFORPAY_MERCHANT,
        'merchantDomainName': MERCHANT_DOMAIN,
        'merchantSignature': _sign(sig_parts),
        'orderReference': order_ref,
        'orderDate': str(order_date),
        'amount': amount,
        'currency': currency,
        'productName[]': product_name,
        'productCount[]': '1',
        'productPrice[]': amount,
        'returnUrl': request.build_absolute_uri('/subscribe/success/'),
        'serviceUrl': request.build_absolute_uri('/subscribe/callback/'),
        'language': 'UA',
    }
    return render(request, 'clinic/subscribe_checkout.html', {
        'fields': fields,
        'wayforpay_url': WAYFORPAY_URL,
        'plan': {'label': 'Тестовий платіж', 'price': 1},
        'is_test': True,
    })


def _is_landing_host(request):
    """product.* — маркетинговий хост лендінгу; crm.* — робоча CRM."""
    return request.get_host().split(':')[0].lower().startswith('product.')


def robots_txt(request):
    # Індексується лише лендінг. Робочу CRM з пошуку прибираємо повністю,
    # інакше та сама сторінка дублюється на двох доменах (2026-08-18).
    if not _is_landing_host(request):
        return HttpResponse(
            'User-agent: *\nDisallow: /\n',
            content_type='text/plain; charset=utf-8',
        )
    content = """User-agent: *
Allow: /
Disallow: /dashboard/
Disallow: /admin/
Disallow: /superadmin/
Disallow: /subscribe/callback/
Disallow: /clinic/
Disallow: /clients/
Disallow: /inventory/
Disallow: /services/
Disallow: /appointments/
Disallow: /billing/
Disallow: /analytics/
Disallow: /finance/
Disallow: /tg/

Sitemap: https://product.kizuna.com.ua/sitemap.xml
"""
    return HttpResponse(content, content_type='text/plain; charset=utf-8')


def sitemap_xml(request):
    """Карта сайту маркетингового домену: лендінг, правові сторінки і вся Довідка.
    Реєстрація/вхід живуть на crm.* — у карту product не потрапляють."""
    now = timezone.now().strftime('%Y-%m-%d')
    base = 'https://product.kizuna.com.ua'
    items = [
        (f'{base}/', 'weekly', '1.0'),
        (f'{base}/help/', 'weekly', '0.8'),
        (f'{base}/terms/', 'monthly', '0.4'),
        (f'{base}/offer/', 'monthly', '0.4'),
    ]
    try:
        from apps.help import content as help_content
        for cat in help_content.build_tree():
            for art in cat['articles']:
                items.append((f"{base}/help/{cat['slug']}/{art['slug']}/", 'monthly', '0.6'))
    except Exception:
        pass

    body = ''.join(
        f"  <url>\n    <loc>{loc}</loc>\n    <lastmod>{now}</lastmod>\n"
        f"    <changefreq>{freq}</changefreq>\n    <priority>{prio}</priority>\n  </url>\n"
        for loc, freq, prio in items
    )
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + body +
        '</urlset>\n'
    )
    return HttpResponse(content, content_type='application/xml')


def trial_expired(request):
    return render(request, 'trial_expired.html', status=402)


def legal_offer(request):
    return render(request, 'legal/offer.html')


def legal_terms(request):
    return render(request, 'legal/terms.html')


@ensure_csrf_cookie
def landing(request):
    # Розділення хостів (2026-08-18): product.kizuna.com.ua — маркетинговий лендінг,
    # crm.kizuna.com.ua — робочий вхід у CRM (лендінг звідти прибрано).
    host = request.get_host().split(':')[0].lower()
    is_landing_host = host.startswith('product.')

    if request.user.is_authenticated:
        org = getattr(request.user, 'organization', None)
        # Прострочений тріал — показуємо лендінг з тарифами (будь-який хост)
        if org is not None and org.is_trial_expired:
            return render(request, 'landing.html')
        # На маркетинговому хості авторизований теж бачить лендінг; на CRM — у кабінет
        if is_landing_host:
            return render(request, 'landing.html')
        return redirect('dashboard')
    # Незалогінений: лендінг лише на product; на crm — робочий вхід
    if is_landing_host:
        return render(request, 'landing.html')
    return redirect('/login/')


superadmin_urls = ([
    path('', superadmin_dashboard, name='dashboard'),
    path('<int:pk>/toggle/', superadmin_toggle_active, name='toggle_active'),
    path('<int:pk>/extend/', superadmin_extend_trial, name='extend_trial'),
    path('<int:pk>/remove-trial/', superadmin_remove_trial, name='remove_trial'),
], 'superadmin')

urlpatterns = [
    path('admin/', admin.site.urls),
    path('superadmin/', include(superadmin_urls)),
    path('trial-expired/', trial_expired, name='trial_expired'),
    path('subscribe/callback/', subscribe_callback, name='subscribe_callback'),
    path('subscribe/success/', subscribe_success, name='subscribe_success'),
    path('subscribe/test/', subscribe_test_payment, name='subscribe_test'),
    path('subscribe/<str:plan_key>/', subscribe_checkout, name='subscribe_checkout'),
    path('offer/', legal_offer, name='legal_offer'),
    path('terms/', legal_terms, name='legal_terms'),
    path('', landing, name='landing'),
    path('help/', include('apps.help.urls')),
    path('demo/start/', demo_start, name='demo_start'),
    path('contact/submit/', contact_submit, name='contact_submit'),
    # Back-compat: name='dashboard' використовується у багатьох шаблонах
    # ({% url 'dashboard' %}). Залишаємо короткий alias на головну view нового
    # dashboard_builder, а під /dashboards/ — повний include з усіма під-URL.
    path('dashboard/', dashboard_view, name='dashboard'),
    path('dashboards/', include('apps.dashboard_builder.urls')),
    path('', include('apps.accounts.urls')),
    path('clients/', include('apps.clients.urls')),
    path('inventory/', include('apps.inventory.urls')),
    path('services/', include('apps.services.urls')),
    path('appointments/', include('apps.appointments.urls')),
    path('billing/', include('apps.billing.urls')),
    path('tg/', include('apps.tg.urls')),
    path('analytics/', include('apps.analytics.urls')),
    path('finance/', include('apps.finance.urls')),
    path('clinic/', include('apps.clinic.urls')),
    # CardDAV (синхронізація контактів з телефоном)
    path('carddav/', include('apps.carddav.urls')),
    path('carddav-setup/', carddav_setup_views.setup_page, name='carddav_setup'),
    path('carddav-setup/regenerate/', carddav_setup_views.regenerate_token, name='carddav_setup_regenerate'),
    path('.well-known/carddav', carddav_well_known),
    path('api/public/', include('apps.appointments.urls_public')),
    path('api/public/', include('apps.services.urls_public')),
    path('api/chornomur/chat/', include('apps.tg.urls_chornomur')),
    path('media/<path:path>', serve_media, name='serve_media'),
    path('health/', lambda r: HttpResponse('ok')),
    path('robots.txt', robots_txt),
    path('sitemap.xml', sitemap_xml),
    path('manifest.json', lambda r: HttpResponse(
        '{"name":"Kizuna CRM","short_name":"Kizuna CRM","icons":[{"src":"/static/img/favicon-192.png","sizes":"192x192","type":"image/png"},{"src":"/static/img/favicon-512.png","sizes":"512x512","type":"image/png"}],"start_url":"/","display":"standalone","background_color":"#12100F","theme_color":"#DEAA01"}',
        content_type='application/json'
    )),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
