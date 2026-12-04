from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.template.loader import render_to_string
from django.http import HttpResponse


def _dozvoleni_teky():
    return [Path(t).resolve() for t in (Path(settings.BASE_DIR) / 'static', settings.STATIC_ROOT) if t]


def bezpechnyi_fetcher(url, *args, **kwargs):
    """Що WeasyPrint може підвантажити в PDF: лише data: і файли зі статики (шрифти). Решта — відмова.

    Ревізор 04.12: текст прийому йшов у PDF сирим HTML, і <link rel=attachment href=file:///proc/self/environ>
    вкладав оточення сервера (ключі, пароль бази) у PDF, а <img src=http://…> ходив у внутрішню мережу.
    Шаблон уже чистить текст (|rich), а цей замок — для всіх PDF разом, щоб наступний |safe не відкрив те саме.
    WeasyPrint помилку завантаження лише пише в лог і малює PDF далі без цього ресурсу.
    """
    from weasyprint import default_url_fetcher
    if url.startswith('data:'):
        return default_url_fetcher(url, *args, **kwargs)
    if url.startswith('file:'):
        shliakh = Path(unquote(urlsplit(url).path)).resolve()
        if any(shliakh.is_relative_to(t) for t in _dozvoleni_teky()):
            return default_url_fetcher(url, *args, **kwargs)
    raise ValueError(f'PDF: адресу не пускаємо — {url[:80]}')


def render_pdf(template_name, context, filename='document.pdf', request=None):
    """Генерує PDF з Django шаблону через WeasyPrint."""
    try:
        from weasyprint import HTML
    except ImportError:
        return HttpResponse('WeasyPrint не встановлено', status=500)

    if request:
        context['request'] = request

    html_string = render_to_string(template_name, context)
    base_url = request.build_absolute_uri('/') if request else None
    pdf = HTML(string=html_string, base_url=base_url, url_fetcher=bezpechnyi_fetcher).write_pdf()
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'filename="{filename}"'
    return response
