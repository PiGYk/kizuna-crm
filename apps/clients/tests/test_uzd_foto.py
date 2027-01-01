"""Знімки УЗД: що лишається від файлу людини після uzd_foto.pryvesty (Олег 04.12.2026)."""
import base64
import contextlib
import gc
import io
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import Image

from apps.clients.uzd_foto import (MAX_NA_PROTOKOL, MAX_STORONA, FotoPomylka, dodaty, pryvesty, vydalyty,
                                   znimky_dlia_pdf)
from apps.utils.pdf import bezpechnyi_fetcher


def _fail(img, fmt='JPEG', name='foto.jpg', **save_kw):
    buf = io.BytesIO()
    img.save(buf, fmt, **save_kw)
    return SimpleUploadedFile(name, buf.getvalue())


def jpeg_bez_vtrat(w, h):
    """Справжній JPEG без втрат (SOF3), суцільно сірий: libjpeg розпаковує його лише в повний розмір, скільки не проси менше."""
    def shmatok(mitka, vmist):
        return bytes([0xFF, mitka]) + (len(vmist) + 2).to_bytes(2, 'big') + vmist
    dovzhyny = bytes([0, 0, 0, 0, 17] + [0] * 11)  # 17 кодів Гаффмана, усі по 5 бітів
    kadr = b'\x08' + h.to_bytes(2, 'big') + w.to_bytes(2, 'big') + b'\x01\x01\x11\x00'
    # перший піксель — різниця -63 від 128 (код 6, далі шість нулів), решта пікселів — різниця 0 (п'ять нулів)
    return (b'\xff\xd8' + shmatok(0xC4, b'\x00' + dovzhyny + bytes(range(17))) + shmatok(0xC3, kadr)
            + shmatok(0xDA, b'\x01\x01\x00\x01\x00\x00') + b'\x30' + bytes(w * h * 5 // 8 + 1) + b'\xff\xd9')


def _vidkryty(content_file):
    return Image.open(io.BytesIO(content_file.read()))


class PryvestyTest(SimpleTestCase):
    def test_big_photo_shrinks_to_jpeg_with_random_name(self):
        out = pryvesty(_fail(Image.new('RGB', (4000, 3000), 'gray'), name='../../evil.jpg'))
        img = _vidkryty(out)
        self.assertEqual(img.format, 'JPEG')
        self.assertEqual(max(img.size), MAX_STORONA)
        self.assertRegex(out.name, r'^[0-9a-f]{32}\.jpg$')

    def test_exif_dropped_and_rotation_applied(self):
        exif = Image.Exif()
        exif[0x0112] = 6            # Orientation: телефон тримали боком
        exif[0x010F] = 'TestPhone'  # Make — разом з GPS і рештою має зникнути
        img = _vidkryty(pryvesty(_fail(Image.new('RGB', (400, 200), 'white'), exif=exif)))
        self.assertEqual(img.size, (200, 400))
        self.assertEqual(len(img.getexif()), 0)

    def test_png_with_alpha_becomes_rgb_jpeg(self):
        img = _vidkryty(pryvesty(_fail(Image.new('RGBA', (300, 300), (255, 0, 0, 128)), 'PNG', 'a.png')))
        self.assertEqual((img.format, img.mode), ('JPEG', 'RGB'))

    def test_not_an_image_rejected(self):
        with self.assertRaises(FotoPomylka):
            pryvesty(SimpleUploadedFile('foto.jpg', b'%PDF-1.4 not an image'))

    def test_oversized_file_rejected_before_opening(self):
        f = SimpleUploadedFile('foto.jpg', b'x')
        f.size = 26 * 1024 * 1024
        with self.assertRaises(FotoPomylka):
            pryvesty(f)


class ZakhystTest(SimpleTestCase):
    """Що знайшов Ревізор 04.12 у самих знімках."""

    def test_pixel_bomb_png_rejected_before_decoding(self):
        # 7000×6000 = 42 Мпікс: однотонний PNG важить кілобайти, а розпакований у RGB — 126 МБ пам'яті
        with self.assertRaises(FotoPomylka):
            pryvesty(_fail(Image.new('1', (7000, 6000)), 'PNG', 'bomba.png'))

    def test_jpeg_has_pixel_limits_too(self):
        """Прогресивний JPEG тримає в пам'яті весь кадр — межа, як у PNG; для звичайного вона вища: фото з телефона — до 108 Мпкс."""
        kadr = Image.new('RGB', (200, 100), 'gray')
        with mock.patch('apps.clients.uzd_foto.MAX_PIKSELIV', 10_000):
            with self.assertRaisesMessage(FotoPomylka, 'завелике зображення'):
                pryvesty(_fail(kadr, progressive=True))
            self.assertEqual(_vidkryty(pryvesty(_fail(kadr))).size, (200, 100))
        with mock.patch('apps.clients.uzd_foto.MAX_PIKSELIV_JPEG', 10_000):
            with self.assertRaisesMessage(FotoPomylka, 'завелике зображення'):
                pryvesty(_fail(kadr))

    def test_lossless_jpeg_does_not_break_memory(self):
        """CVE-2026-112403: Pillow до 13.0.0 на такому файлі псує пам'ять, і процес падає разом із цим тестом."""
        fail = SimpleUploadedFile('foto.jpg', jpeg_bez_vtrat(MAX_STORONA * 2, MAX_STORONA * 2))
        self.assertEqual(Image.open(fail).size, (MAX_STORONA * 2, MAX_STORONA * 2))
        try:
            pryvesty(fail)
        except FotoPomylka:
            pass
        gc.collect()

    def test_other_pillow_parsers_not_used(self):
        with self.assertRaises(FotoPomylka):
            pryvesty(_fail(Image.new('RGB', (32, 32)), 'ICO', 'a.ico'))

    def test_mpo_from_phone_still_opens_via_jpeg(self):
        buf = io.BytesIO()
        Image.new('RGB', (64, 48), 'red').save(buf, 'MPO', save_all=True, append_images=[Image.new('RGB', (64, 48), 'blue')])
        self.assertEqual(_vidkryty(pryvesty(SimpleUploadedFile('3d.jpg', buf.getvalue()))).format, 'JPEG')

    def test_weird_ids_do_not_crash(self):
        self.assertEqual(vydalyty(None, ['²', '9' * 5000, '-1', '1.5', '']), 0)

    def test_report_cap(self):
        report = NS(images=NS(count=lambda: MAX_NA_PROTOKOL - 1))
        faily = [_fail(Image.new('RGB', (10, 10))) for _ in range(3)]
        with mock.patch('apps.clients.models.UltrasoundImage.objects') as objs:
            dodano, pomylky = dodaty(report, faily)
        self.assertEqual((dodano, objs.create.call_count), (1, 1))
        self.assertIn(f'до {MAX_NA_PROTOKOL}', pomylky[0])

    def test_pdf_gets_images_inline(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'a.jpg'
            Image.new('RGB', (10, 10)).save(f, 'JPEG')
            report = NS(images=NS(all=lambda: [NS(image=NS(path=str(f))), NS(image=NS(path=str(Path(d) / 'nema.jpg')))]))
            uri = znimky_dlia_pdf(report)
        self.assertEqual(len(uri), 1)
        self.assertTrue(uri[0].startswith('data:image/jpeg;base64,'))


class PdfZamokTest(SimpleTestCase):
    """apps/utils/pdf.bezpechnyi_fetcher: PDF не читає ні диск поза статикою, ні мережу."""

    def test_data_allowed(self):
        with contextlib.closing(bezpechnyi_fetcher('data:text/plain;base64,aGk=')) as vidpovid:
            self.assertEqual(vidpovid.read(), b'hi')

    def test_files_outside_static_and_network_refused(self):
        static = (Path(settings.BASE_DIR) / 'static').as_uri()
        for url in ('file:///etc/hostname', 'file:///proc/self/environ', static + '/../config/settings/base.py',
                    'http://127.0.0.1:9/x', 'https://example.com/a.png', 'ftp://example.com/a',
                    static.replace('file://', 'file://example.com') + '/fonts/x.woff2'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                bezpechnyi_fetcher(url)

    def test_static_font_allowed(self):
        font = next(iter(sorted((Path(settings.BASE_DIR) / 'static' / 'fonts').rglob('*.woff2'))), None)
        if font is None:
            self.skipTest('шрифтів у static/fonts нема')
        with contextlib.closing(bezpechnyi_fetcher(font.as_uri())) as vidpovid:
            self.assertEqual(vidpovid.read(), font.read_bytes())

    def test_attachment_from_text_not_embedded(self):
        from weasyprint import HTML
        pdf = HTML(string='<link rel="attachment" href="file:///etc/hostname"><p>x</p>',
                   url_fetcher=bezpechnyi_fetcher).write_pdf()
        self.assertNotIn(b'/EmbeddedFile', pdf)

    def test_data_image_reaches_pdf(self):
        # Зламаний замок WeasyPrint мовчки пропускає: PDF є, а логотипа й знімків УЗД нема.
        from weasyprint import HTML
        b = io.BytesIO()
        Image.new('RGB', (8, 8), 'red').save(b, 'PNG')
        uri = 'data:image/png;base64,' + base64.b64encode(b.getvalue()).decode()
        pdf = HTML(string=f'<img src="{uri}">', url_fetcher=bezpechnyi_fetcher).write_pdf(uncompressed_pdf=True)
        self.assertIn(b'/Subtype /Image', pdf)

    def test_refused_resource_does_not_break_pdf(self):
        from weasyprint import HTML
        pdf = HTML(string='<img src="file:///etc/hostname"><img src="http://127.0.0.1:9/x"><p>x</p>',
                   url_fetcher=bezpechnyi_fetcher).write_pdf()
        self.assertTrue(pdf.startswith(b'%PDF'))
