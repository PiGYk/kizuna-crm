"""Знімки УЗД: що лишається від файлу людини після uzd_foto.pryvesty (Олег 04.12.2026)."""
import io

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import Image

from apps.clients.uzd_foto import MAX_STORONA, FotoPomylka, pryvesty


def _fail(img, fmt='JPEG', name='foto.jpg', **save_kw):
    buf = io.BytesIO()
    img.save(buf, fmt, **save_kw)
    return SimpleUploadedFile(name, buf.getvalue())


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
