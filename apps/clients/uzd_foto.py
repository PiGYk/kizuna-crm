"""Знімки до протоколу УЗД (Олег 04.12.2026): перевірка, приведення до JPEG, збереження, видалення.

Файл від людини як є не зберігаємо: відкриваємо Pillow (не картинка — відмова), повертаємо за EXIF,
зменшуємо до 1600 px по довшій стороні й пишемо новим JPEG. Так зникає EXIF з місцем зйомки,
а PDF власнику не важить десятки мегабайт.
"""
import base64
import io
import uuid
from pathlib import Path

from django.core.files.base import ContentFile
from PIL import Image, ImageOps

MAX_STORONA = 1600            # px по довшій стороні — досить і для екрана, і для А4
MAX_BAIT = 25 * 1024 * 1024   # більше nginx однаково не пропустить (client_max_body_size 20M)
MAX_ZA_RAZ = 20               # знімків за одне збереження
MAX_NA_PROTOKOL = 30          # знімків на протокол: PDF збирається одразу в запиті, а Telegram бере документ до 50 МБ
# Не-JPEG Pillow розпаковує цілком: PNG 13000×13000 на 0,5 МБ з'їдав 1,3 ГБ пам'яті (Ревізор 04.12). Прогресивний JPEG теж
# тримає в пам'яті весь кадр: 13000×13000 на 2 МБ — 1 ГБ (Ревізор 29.12). Звичайний JPEG draft() декодує одразу зменшеним, але
# його можна скласти так, що й він потребує всього кадру, — тому межа є і тут: найбільші фото з телефонів мають 108 Мпкс.
MAX_PIKSELIV = 40_000_000
MAX_PIKSELIV_JPEG = 110_000_000
VIDKRYVATY = ('JPEG', 'PNG', 'WEBP', 'BMP', 'GIF', 'TIFF')  # інші розбірники Pillow файл навіть не бачать; MPO — через JPEG
FORMATY = {'JPEG', 'MPO', 'PNG', 'WEBP', 'BMP', 'GIF', 'TIFF'}


class FotoPomylka(ValueError):
    """Файл не прийнято — текст іде людині."""


def pryvesty(fail):
    """Відкрити, перевірити й переписати знімок у JPEG. Повертає ContentFile з випадковою назвою."""
    if (getattr(fail, 'size', 0) or 0) > MAX_BAIT:
        raise FotoPomylka('завеликий файл (понад 25 МБ)')
    try:
        img = Image.open(fail, formats=VIDKRYVATY)
        if img.format not in FORMATY:
            raise FotoPomylka('це не фото (потрібен JPG, PNG, WEBP або BMP)')
        tsilkom = img.format not in ('JPEG', 'MPO') or img.info.get('progressive')
        if img.width * img.height > (MAX_PIKSELIV if tsilkom else MAX_PIKSELIV_JPEG):
            raise FotoPomylka('завелике зображення')
        img.draft('RGB', (MAX_STORONA, MAX_STORONA))  # JPEG декодується одразу зменшеним
        img = ImageOps.exif_transpose(img)
        img.thumbnail((MAX_STORONA, MAX_STORONA))
        if img.mode not in ('RGB', 'L'):
            img = img.convert('RGB')
        buf = io.BytesIO()
        img.save(buf, 'JPEG', quality=85, optimize=True)
    except FotoPomylka:
        raise
    except Image.DecompressionBombError:
        raise FotoPomylka('завелике зображення')
    except Exception:
        raise FotoPomylka('не відкривається як фото (потрібен JPG, PNG, WEBP або BMP)')
    return ContentFile(buf.getvalue(), name=f'{uuid.uuid4().hex}.jpg')


def dodaty(report, faily, user=None):
    """Додати знімки до протоколу. Повертає (скільки додано, [що не прийнято — для людини])."""
    from .models import UltrasoundImage
    faily = list(faily)
    pomylky = []
    vzhe = report.images.count()
    mistse = max(0, MAX_NA_PROTOKOL - vzhe)
    if len(faily) > mistse and mistse < MAX_ZA_RAZ:
        pomylky.append(f'у протоколі до {MAX_NA_PROTOKOL} знімків, уже {vzhe} — не додано {len(faily) - mistse}')
        faily = faily[:mistse]
    elif len(faily) > MAX_ZA_RAZ:
        pomylky.append(f'за раз — до {MAX_ZA_RAZ} фото, решту ({len(faily) - MAX_ZA_RAZ}) не додано')
        faily = faily[:MAX_ZA_RAZ]
    dodano = 0
    for f in faily:
        try:
            vmist = pryvesty(f)
        except FotoPomylka as e:
            pomylky.append(f'«{str(getattr(f, "name", "") or "файл")[:60]}»: {e}')
            continue
        UltrasoundImage.objects.create(report=report, image=vmist, uploaded_by=user)
        dodano += 1
    return dodano, pomylky


def vydalyty(report, ids):
    """Прибрати знімки протоколу разом з файлами. Чужі й криві id мовчки пропускаються."""
    # isascii: '²'.isdigit() теж True, а int('²') — 500; довжина — int() з тисяч цифр теж падає
    chysti = [int(s) for s in map(str, ids) if s.isascii() and s.isdigit() and len(s) <= 18]
    if not chysti:
        return 0
    n = 0
    for foto in report.images.filter(pk__in=chysti):
        foto.image.delete(save=False)
        foto.delete()
        n += 1
    return n


def znimky_dlia_pdf(report):
    """Знімки для WeasyPrint — уже всередині HTML (data:): /media/ без входу віддає 302, а file:// і мережу
    PDF-рушій більше не читає (apps/utils/pdf.py, Ревізор 04.12)."""
    uri = []
    for foto in report.images.all():
        shliakh = Path(foto.image.path) if foto.image else None
        if shliakh and shliakh.is_file():
            uri.append('data:image/jpeg;base64,' + base64.b64encode(shliakh.read_bytes()).decode('ascii'))
    return uri
