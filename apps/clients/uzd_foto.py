"""Знімки до протоколу УЗД (Олег 04.12.2026): перевірка, приведення до JPEG, збереження, видалення.

Файл від людини як є не зберігаємо: відкриваємо Pillow (не картинка — відмова), повертаємо за EXIF,
зменшуємо до 1600 px по довшій стороні й пишемо новим JPEG. Так зникає EXIF з місцем зйомки,
а PDF власнику не важить десятки мегабайт.
"""
import io
import uuid
from pathlib import Path

from django.core.files.base import ContentFile
from PIL import Image, ImageOps

MAX_STORONA = 1600            # px по довшій стороні — досить і для екрана, і для А4
MAX_BAIT = 25 * 1024 * 1024   # більше nginx однаково не пропустить (client_max_body_size 20M)
MAX_ZA_RAZ = 20               # знімків за одне збереження
FORMATY = {'JPEG', 'MPO', 'PNG', 'WEBP', 'BMP', 'GIF', 'TIFF'}


class FotoPomylka(ValueError):
    """Файл не прийнято — текст іде людині."""


def pryvesty(fail):
    """Відкрити, перевірити й переписати знімок у JPEG. Повертає ContentFile з випадковою назвою."""
    if (getattr(fail, 'size', 0) or 0) > MAX_BAIT:
        raise FotoPomylka('завеликий файл (понад 25 МБ)')
    try:
        img = Image.open(fail)
        if img.format not in FORMATY:
            raise FotoPomylka('це не фото (потрібен JPG, PNG, WEBP або BMP)')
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
    if len(faily) > MAX_ZA_RAZ:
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
    chysti = [int(i) for i in ids if str(i).isdigit()]
    if not chysti:
        return 0
    n = 0
    for foto in report.images.filter(pk__in=chysti):
        foto.image.delete(save=False)
        foto.delete()
        n += 1
    return n


def znimky_dlia_pdf(report):
    """Знімки для WeasyPrint — шляхами file://, бо /media/ без входу віддає 302."""
    uri = []
    for foto in report.images.all():
        if foto.image and Path(foto.image.path).is_file():
            uri.append(Path(foto.image.path).as_uri())
    return uri
