from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.template.loader import render_to_string
from django.http import HttpResponse


def _dozvoleni_teky():
    return [Path(t).resolve() for t in (Path(settings.BASE_DIR) / 'static', settings.STATIC_ROOT) if t]


@lru_cache(maxsize=None)
def _zamok():
    """Замок PDF: WeasyPrint підвантажує лише data: і файли зі статики (шрифти). Решта — відмова.

    Ревізор 04.12: текст прийому йшов у PDF сирим HTML, і <link rel=attachment href=file:///proc/self/environ>
    вкладав оточення сервера (ключі, пароль бази) у PDF, а <img src=http://…> ходив у внутрішню мережу.
    Шаблон уже чистить текст (|rich), а цей замок — для всіх PDF разом, щоб наступний |safe не відкрив те саме.
    WeasyPrint помилку завантаження лише пише в лог і малює PDF далі без цього ресурсу.

    Саме нащадок URLFetcher, а не функція: з WeasyPrint 70 функції default_url_fetcher нема, а на відмові
    бібліотека читає у fetcher службове поле — зі звичайною функцією PDF падав би замість пропустити ресурс.
    Імпорт тут, а не вгорі: weasyprint під час імпорту вмикає Pillow LOAD_TRUNCATED_IMAGES на весь процес.
    """
    from weasyprint.urls import URLFetcher

    class Zamok(URLFetcher):
        def fetch(self, url, headers=None):
            if url.startswith('data:'):
                return super().fetch(url, headers)
            if url.startswith('file:'):
                chastyny = urlsplit(url)
                # file://чужий-хост/… urllib віддає в FTP — адреса з хостом не проходить.
                shliakh = Path(unquote(chastyny.path)).resolve()
                if not chastyny.netloc and any(shliakh.is_relative_to(t) for t in _dozvoleni_teky()):
                    return super().fetch(url, headers)
            raise ValueError(f'PDF: адресу не пускаємо — {url[:80]}')

    return Zamok(allowed_protocols=('data', 'file'), allow_redirects=False)


class _Linyvyi:
    """url_fetcher=bezpechnyi_fetcher: усе, що питає WeasyPrint, — від справжнього замка."""

    def __call__(self, url):
        return _zamok()(url)

    def __getattr__(self, imia):
        return getattr(_zamok(), imia)


bezpechnyi_fetcher = _Linyvyi()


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
