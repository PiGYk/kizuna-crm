"""«Чат Kizuna» для Чорномура (apps/tg/chornomur_api.py) і спільні з CRM правила листування (lystuvannia.py).

База — тестова, кожен тест у транзакції з відкатом. Telegram — заглушка: до мережі не йде нічого, а несподіваний запит
валить тест."""
import hashlib
import json
import shutil
import tempfile
import threading
import time
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client as Http, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image
from PIL.JpegImagePlugin import JpegImageFile

from apps.clients.models import Client, Patient
from apps.clients.tests.test_uzd_foto import jpeg_bez_vtrat
from apps.clinic.models import Organization
from apps.tg import chornomur_api as api, lystuvannia, urls_chornomur, views
from apps.tg.models import MitkaVidpravky, TelegramChat, TelegramMessage as M

KLIUCH = 'kliuch-dlia-testiv'
TOKEN = '111:token-kliniky'
BAZA = '/api/chornomur/chat/'
ADRESA = '192.0.2.10'
User = get_user_model()


def jpeg(w=640, h=480):
    buf = BytesIO()
    Image.new('RGB', (w, h), (200, 120, 40)).save(buf, 'JPEG')
    return buf.getvalue()


class Telegram:
    """Заглушка requests.post: пам'ятає запити; vidpovid — що відповісти (виняток — кинути)."""

    def __init__(self):
        self.zapyty, self.vidpovid, self.zatrymka, self.nomer = [], None, 0, 5000

    def __call__(self, url, json=None, data=None, files=None, timeout=None):
        self.zapyty.append({'url': url, 'metod': url.rsplit('/', 1)[-1], **(json or data or {}), 'fail': files})
        time.sleep(self.zatrymka)
        if isinstance(self.vidpovid, Exception):
            raise self.vidpovid
        self.nomer += 1
        return mock.Mock(json=lambda: self.vidpovid or {'ok': True, 'result': {'message_id': self.nomer}})


class Osnova:
    def setUp(self):
        self.media = tempfile.mkdtemp(prefix='kz-chat-')
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        nalashtuvannia = override_settings(
            CHORNOMUR_CHAT_KEY_SHA256=hashlib.sha256(KLIUCH.encode()).hexdigest(), CHORNOMUR_CHAT_ADRESY=[ADRESA], MEDIA_ROOT=self.media,
            CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'chornomur-api'}},
            STORAGES={'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                      'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
        nalashtuvannia.enable()
        self.addCleanup(nalashtuvannia.disable)
        cache.clear()

        self.tg = Telegram()
        for metod, zaglushka in (('post', self.tg), ('get', mock.Mock(side_effect=AssertionError('мережа')))):
            p = mock.patch.object(requests, metod, zaglushka)
            p.start()
            self.addCleanup(p.stop)

        self.org = Organization.objects.create(pk=api.KLINIKA, name='Своя', slug='svoia', telegram_bot_token=TOKEN)
        self.chuzha = Organization.objects.create(pk=77, name='Чужа', slug='chuzha', telegram_bot_token='222:chuzhyi')
        self.katia = User.objects.create(pk=api.AVTOR, username='avtorka', first_name='Авторка', role='admin', organization=self.org)
        self.kliient = Client._base_manager.create(organization=self.org, first_name='Імʼя', last_name='Прізвище', phone='+380500000001')
        Patient._base_manager.create(client=self.kliient, name='Барсик')
        Patient._base_manager.create(client=self.kliient, name='Архівний', is_archived=True)
        self.chat = self.novyi_chat(501, client=self.kliient)
        self.chuzhyi_chat = self.novyi_chat(601, organization=self.chuzha, tg_first_name='Чужинець')
        self.http = Http(HTTP_HOST='crm.kizuna.com.ua', HTTP_X_REAL_IP=ADRESA, HTTP_AUTHORIZATION=f'Bearer {KLIUCH}')

    def novyi_chat(self, tg_user_id, khvylyn_tomu=0, **polia):
        polia = {'organization': self.org, 'tg_first_name': 'Тест', 'last_message_at': timezone.now() - timedelta(minutes=khvylyn_tomu),
                 **polia}
        return TelegramChat._base_manager.create(tg_user_id=tg_user_id, **polia)

    def lyst(self, chat=None, direction='in', text='Вітаю', **polia):
        return M.objects.create(chat=chat or self.chat, direction=direction, text=text, **polia)

    def get(self, shliakh, **parametry):
        r = self.http.get(BAZA + shliakh, parametry)
        return r.status_code, json.loads(r.content)

    def post(self, shliakh, **polia):
        r = self.http.post(BAZA + shliakh, polia)
        return r.status_code, json.loads(r.content)

    def shlu(self, znak='mitka-1', chat=None, **polia):
        return self.post(f'chaty/{(chat or self.chat).pk}/nadislaty/', znak=znak, **{'tekst': 'Чекаємо о десятій', **polia})


class DostupTest(Osnova, TestCase):
    def usi_adresy(self):
        for p in urls_chornomur.urlpatterns:
            yield BAZA + str(p.pattern).replace('<int:pk>', str(self.chat.pk))

    def test_kozhna_adresa_bez_kliucha_vidmovliaie(self):
        adresy = list(self.usi_adresy())
        self.assertEqual(len(adresy), 9)
        for zaholovok in ('', 'Bearer', 'Bearer ne-toi', f'Basic {KLIUCH}', KLIUCH):
            for adresa in adresy:
                cache.clear()
                for metod in ('get', 'post'):
                    r = getattr(self.http, metod)(adresa, HTTP_AUTHORIZATION=zaholovok)
                    self.assertEqual(r.status_code, 401, (adresa, metod, zaholovok))
                    self.assertFalse(json.loads(r.content)['ok'])

    def test_kozhna_adresa_z_chuzhoi_adresy_vidmovliaie(self):
        for adresa in self.usi_adresy():
            for ip in ('198.51.100.7', '192.0.2.11', '127.0.0.1', ''):
                r = self.http.get(adresa, HTTP_X_REAL_IP=ip, HTTP_X_FORWARDED_FOR=ADRESA)
                self.assertEqual(r.status_code, 403, (adresa, ip))

    def test_nezadanyi_kliuch_vymykaie(self):
        with override_settings(CHORNOMUR_CHAT_KEY_SHA256=''):
            for zaholovok in ('', 'Bearer', 'Bearer ', f'Bearer {KLIUCH}'):
                self.assertEqual(self.http.get(BAZA + 'chaty/', HTTP_AUTHORIZATION=zaholovok).status_code, 503)

    def test_vkhid_u_crm_kliucha_ne_zaminiaie(self):
        self.http.force_login(self.katia, backend='django.contrib.auth.backends.ModelBackend')
        self.assertEqual(self.http.get(BAZA + 'chaty/', HTTP_AUTHORIZATION='').status_code, 401)

    def test_ne_toi_metod(self):
        self.assertEqual(self.get(f'chaty/{self.chat.pk}/nadislaty/')[0], 405)
        self.assertEqual(self.post('zminy/')[0], 405)

    def test_perebir_kliucha_i_chastota(self):
        kody = [self.http.get(BAZA + 'chaty/', HTTP_AUTHORIZATION='Bearer x').status_code for _ in range(22)]
        self.assertEqual((kody[0], kody[-1]), (401, 429))
        self.assertEqual(self.get('chaty/')[0], 200, 'чужі невдачі свого ключа не закривають')
        with mock.patch.dict(api.MEZHI, {'chytaty': ((2, 60),), 'nadislaty': ((1, 60),)}):
            cache.clear()
            self.assertEqual([self.get('chaty/')[0] for _ in range(3)], [200, 200, 429])
            self.assertEqual(self.http.get(BAZA + 'chaty/')['Retry-After'], '60')
            self.assertEqual([self.shlu(f'mitka-{i}')[0] for i in range(3)], [200, 429, 429])
        self.assertEqual(len(self.tg.zapyty), 1)

    def test_zakryto_v_crm(self):
        avtorka, klinika = User.objects.filter(pk=self.katia.pk), Organization.objects.filter(pk=self.org.pk)
        for shcho, zminyty in (('її вимкнено', lambda: avtorka.update(is_active=False)),
                               ('вона вже не з цієї клініки', lambda: avtorka.update(is_active=True, organization=self.chuzha)),
                               ('її ролі чати закрито', lambda: avtorka.update(organization=self.org, role='doctor')),
                               ('клініку вимкнено', lambda: (avtorka.update(role='admin'), klinika.update(is_active=False)))):
            zminyty()
            self.assertEqual((self.get('chaty/')[0], self.shlu()[0]), (403, 403), shcho)
        klinika.update(is_active=True)
        self.assertEqual((self.get('chaty/')[0], self.tg.zapyty), (200, []))


class ChytanniaTest(Osnova, TestCase):
    def test_spysok(self):
        self.lyst(text='Перше')
        self.lyst(text='Друге\nз нового рядка ' + 'а' * 200)
        spivrobitnyk = self.novyi_chat(502, 5, is_staff=True, tg_first_name='Своя', tg_username='svoia')
        self.lyst(spivrobitnyk, 'out', '', media_type='photo', sent_by=self.katia)
        self.lyst(self.chuzhyi_chat, text='чуже')
        kod, d = self.get('chaty/')
        self.assertEqual((kod, d['ok'], [c['id'] for c in d['chaty']]), (200, True, [f'kz:{self.chat.pk}', f'kz:{spivrobitnyk.pk}']))
        persh, druh = d['chaty']
        self.assertEqual((persh['nazva'], persh['tvaryny'], persh['tg_imia'], persh['novi'], persh['moie'], persh['kliient']),
                         ('Прізвище Імʼя', ['Барсик'], 'Тест', 2, False, True))
        self.assertTrue(persh['tekst'].startswith('Друге з нового рядка') and len(persh['tekst']) == 100, persh['tekst'])
        self.assertEqual((druh['nazva'], druh['media'], druh['moie'], druh['stan'], druh['avtor'], druh['spivrobitnyk']),
                         ('Своя', 'photo', True, 1, 'Авторка', True))
        self.assertNotIn('novi', druh)
        self.assertEqual((d['vsogo'], d['novi'], d['novykh'], d['dali']), ({'kz': 2}, {'kz': 1}, {'kz': 2}, None))

    def test_storinky_bez_povtoriv_i_dir(self):
        chas = timezone.now() - timedelta(hours=1)
        for i in range(5):  # однаковий час: межа сторінки посеред них
            self.novyi_chat(700 + i, last_message_at=chas)
        self.novyi_chat(710, last_message_at=None)
        zibrano, do = [], ''
        for _ in range(9):
            d = self.get('chaty/', skilky=2, do=do)[1]
            zibrano += [c['id'] for c in d['chaty']]
            do = d['dali']
            if not do:
                break
        self.assertEqual((len(zibrano), len(set(zibrano))), (7, 7))
        self.assertEqual(self.get('chaty/', do='2026-01-01')[0], 400)

    def test_poshuk(self):
        self.lyst(text='Скільки коштує вакцинація?')
        self.lyst(self.chuzhyi_chat, text='вакцинація')
        for q, skilky in (('барс', 1), ('прізв', 1), ('0000001', 1), ('вакцин', 1), ('чужин', 0), ('нема такого', 0)):
            self.assertEqual(len(self.post('chaty/', q=q)[1]['chaty']), skilky, q)
            self.assertEqual(self.get('chaty/', q=q)[1]['chaty'], self.post('chaty/', q=q)[1]['chaty'])
        for i in range(3):
            self.lyst(self.novyi_chat(900 + i, i), text='вакцина')
        persha = self.post('chaty/', q='вакцин', skilky=3)[1]
        druha = self.post('chaty/', q='вакцин', skilky=3, do=persha['dali'])[1]
        self.assertEqual((persha['vsogo'], len({c['id'] for c in persha['chaty'] + druha['chaty']}), druha['dali']), ({'kz': 4}, 4, None))

    def test_chat(self):
        kliienta = self.lyst(text='Питання', tg_message_id=11)
        bot = self.lyst(direction='out', text='<b>Ваш запис</b> на <a href="https://k.ua">10:00</a> &amp; далі: 1 < 2')
        nasha = self.lyst(direction='out', text='<b>так</b>', tg_message_id=12, sent_by=self.katia, reply_to=kliienta,
                          reply_quote={'ours': False, 'text': 'Питання'})
        mistse = self.lyst(text='50.1,30.2', media_type='location', tg_message_id=13)
        holos = self.lyst(text='', media_type='voice', media_filename='voice-12s.ogg', tg_message_id=14)
        kod, d = self.get(f'chaty/{self.chat.pk}/')
        self.assertEqual((kod, d['id'], d['novi'], 'obrizano' in d), (200, f'kz:{self.chat.pk}', 3, False))
        p = d['povidomlennia']
        self.assertEqual([m['id'] for m in p], [str(x.pk) for x in (kliienta, bot, nasha, mistse, holos)])
        self.assertEqual((p[0]['khto'], p[0]['nove'], p[0]['mozhna']), ('Прізвище Імʼя', True, ['vidpovisty']))
        self.assertEqual((p[1]['tekst'], p[1]['mozhna'], 'avtor' in p[1]), ('Ваш запис на 10:00 & далі: 1 < 2', ['vydalyty'], False))
        self.assertEqual((p[2]['tekst'], p[2]['avtor'], p[2]['tsytata'], p[2]['vidpovid_na'], p[2]['mozhna']),
                         ('<b>так</b>', 'Авторка', {'khto': 'Прізвище Імʼя', 'tekst': 'Питання'}, str(kliienta.pk),
                          ['vidpovisty', 'redahuvaty', 'vydalyty']))
        self.assertEqual((p[3]['media'], p[3]['tekst']), ('location', 'https://www.google.com/maps?q=50.1,30.2'))
        self.assertEqual((p[4]['media'], p[4]['sekund'], p[4]['bez_faila']), ('voice', 12, True))
        self.assertEqual(self.chat.unread_count, 3, 'читання чату прочитаним не позначає')

    def test_starishi(self):
        lysty = [self.lyst(text=str(i)) for i in range(45)]
        d = self.get(f'chaty/{self.chat.pk}/')[1]
        self.assertEqual((len(d['povidomlennia']), d['obrizano'], d['povidomlennia'][-1]['tekst']), (40, True, '44'))
        d = self.get(f'chaty/{self.chat.pk}/', do=lysty[5].pk)[1]
        self.assertEqual(([m['tekst'] for m in d['povidomlennia']], 'obrizano' in d), (['0', '1', '2', '3', '4'], False))
        self.assertEqual(self.get(f'chaty/{self.chat.pk}/', do='x')[0], 400)

    def test_chuzha_klinika_ne_isnuie(self):
        chuzhe = self.lyst(self.chuzhyi_chat, 'out', tg_message_id=9, media_type='document', media_file='org_77/tg_media/x.pdf')
        for kod, _ in (self.get(f'chaty/{self.chuzhyi_chat.pk}/'), self.get(f'fail/{chuzhe.pk}/'), self.shlu(chat=self.chuzhyi_chat),
                       self.post(f'chaty/{self.chuzhyi_chat.pk}/prochytano/'), self.post(f'chaty/{self.chuzhyi_chat.pk}/neprochytane/'),
                       self.post(f'povidomlennia/{chuzhe.pk}/redahuvaty/', tekst='x'),
                       self.post(f'povidomlennia/{chuzhe.pk}/vydalyty/'), self.get(f'chaty/{"9" * 25}/')):
            self.assertEqual(kod, 404)
        self.assertEqual((self.tg.zapyty, M.objects.filter(pk=chuzhe.pk).count(), MitkaVidpravky.objects.count()), ([], 1, 0))


class FailyTest(Osnova, TestCase):
    def fail(self, imia, vmist, **polia):
        m = self.lyst(text='', **polia)
        m.media_file.save(imia, SimpleUploadedFile(imia, vmist))
        return m

    def test_foto_z_miniatiuroiu(self):
        m = self.fail('foto.jpg', jpeg(), media_type='photo')
        p = self.get(f'chaty/{self.chat.pk}/')[1]['povidomlennia'][0]
        self.assertEqual((p['media'], p['rozmir'], p['mini']['w'], p['mini']['h']), ('photo', len(jpeg()), 32, 24))
        self.assertTrue(p['mini']['j'].startswith('/9j/'))
        r = self.http.get(f'{BAZA}fail/{m.pk}/')
        self.assertEqual((r.status_code, r['X-Accel-Redirect']), (200, f'/x-media/{m.media_file.name}'))

    def test_miniatiura_ne_viryt_failu(self):
        png, jpg = BytesIO(), BytesIO()
        Image.new('1', (6000, 6000)).save(png, 'PNG')
        Image.new('L', (6000, 3000)).save(jpg, 'JPEG', progressive=True)
        for vmist in (b'<svg onload=alert(1)>', png.getvalue(), jpg.getvalue(), jpeg_bez_vtrat(3000, 1100)[:9000]):
            self.fail('foto.jpg', vmist, media_type='photo')
        p = self.get(f'chaty/{self.chat.pk}/')[1]['povidomlennia']
        self.assertEqual([('mini' in m, m['media']) for m in p], [(False, 'photo')] * 4)

    def test_kartynku_dokumentom_ne_rozbyraiemo(self):
        """Документ-«картинку» клієнт шле боту як є — це сирий файл сторонньої людини (Ревізор 29.12)."""
        self.fail('a.jpg', jpeg(), media_type='image', media_filename='a.jpg')
        with mock.patch.object(api.Image, 'open') as vidkryto:
            p = self.get(f'chaty/{self.chat.pk}/')[1]['povidomlennia'][0]
        self.assertEqual((p['media'], p['fail'], 'mini' in p, vidkryto.call_count), ('photo', 'a.jpg', False, 0))

    def test_kadr_rozpakovuiemo_do_zmenshennia(self):
        """draft() на ще не розпакованому JPEG — та сама CVE-2026-112403; thumbnail() кличе його сам."""
        stan, spravzhnii = [], JpegImageFile.draft
        self.fail('a.jpg', jpeg_bez_vtrat(3000, 1100), media_type='photo')
        with mock.patch.object(JpegImageFile, 'draft', lambda img, *a: (stan.append(bool(img.tile)), spravzhnii(img, *a))[1]):
            p = self.get(f'chaty/{self.chat.pk}/')[1]['povidomlennia'][0]
        self.assertEqual((p['mini']['w'], any(stan)), (32, False))

    def test_dokument_viddaiemo_vkladenniam(self):
        m = self.fail('kartka.html', b'<script>', media_type='document', media_filename='Картка.html')
        self.assertEqual(self.get(f'chaty/{self.chat.pk}/')[1]['povidomlennia'][0]['fail'], 'Картка.html')
        r = self.http.get(f'{BAZA}fail/{m.pk}/')
        self.assertTrue(r['Content-Disposition'].startswith('attachment'))
        self.assertEqual(r['Content-Type'], 'application/octet-stream')

    def test_faila_nema(self):
        znyk = self.fail('znyk.pdf', b'%PDF', media_type='pdf')
        Path(znyk.media_file.path).unlink()
        self.assertEqual(self.get(f'fail/{znyk.pk}/')[0], 404)
        self.assertEqual(self.get(f'fail/{self.lyst().pk}/')[0], 404)
        self.assertTrue(self.get(f'chaty/{self.chat.pk}/')[1]['povidomlennia'][0]['bez_faila'])


class VidpravkaTest(Osnova, TestCase):
    def test_tekst(self):
        kod, d = self.shlu(tekst='  темп <39 & норма ')
        m = M.objects.get()
        self.assertEqual((kod, d['ok'], d['msg_id'], 'povtor' in d), (200, True, str(m.pk), False))
        self.assertEqual((m.chat, m.direction, m.text, m.sent_by, m.is_read, m.tg_message_id),
                         (self.chat, 'out', 'темп <39 & норма', self.katia, True, 5001))
        z, = self.tg.zapyty
        self.assertEqual((z['metod'], z['chat_id'], z['text'], TOKEN in z['url']), ('sendMessage', 501, 'темп &lt;39 &amp; норма', True))
        self.assertEqual((d['povidomlennia']['avtor'], d['povidomlennia']['moie']), ('Авторка', True))
        self.assertLess(timezone.now() - TelegramChat._base_manager.get(pk=self.chat.pk).last_message_at, timedelta(seconds=5))

    def test_te_same_shcho_y_storinka_crm(self):
        kliienta = self.lyst(tg_message_id=11)
        self.http.force_login(self.katia, backend='django.contrib.auth.backends.ModelBackend')
        for polia, fail in (({'t': 'Текст <1'}, None), ({'t': 'Підпис'}, ('f.jpg', jpeg(), 'image/jpeg')),
                            ({'t': ''}, ('v.mp4', b'mp4', 'video/mp4')), ({'t': 'Ось'}, ('d.docx', b'doc', 'application/msword'))):
            self.tg.zapyty.clear()
            media = lambda: SimpleUploadedFile(fail[0], fail[1], content_type=fail[2])
            r = self.http.post(f'/tg/{self.chat.pk}/send/', {'text': polia['t'], 'reply_to': kliienta.pk, **({'media': media()} if fail else {})})
            self.assertEqual(r.status_code, 200)
            kod, d = self.shlu(f'mitka-{fail and fail[0][0]}00', tekst=polia['t'], vidpovid=kliienta.pk, **({'fail': media()} if fail else {}))
            self.assertEqual((kod, d['povidomlennia']['tsytata']), (200, {'khto': 'Прізвище Імʼя', 'tekst': 'Вітаю'}))
            storinka, apka = ({k: v for k, v in z.items() if k != 'fail'} for z in self.tg.zapyty)
            self.assertEqual(storinka, apka)
            storinka, apka = M.objects.order_by('-pk')[:2]
            for pole in ('text', 'media_type', 'media_filename', 'reply_to_id', 'reply_quote', 'sent_by_id', 'is_read', 'direction'):
                self.assertEqual(getattr(storinka, pole), getattr(apka, pole), pole)
            self.assertEqual(bool(apka.media_file), bool(fail))

    def test_chuzhe_povidomlennia_ne_tsytuiemo(self):
        chuzhe = self.lyst(self.chuzhyi_chat, tg_message_id=11)
        self.assertEqual(self.shlu(vidpovid=chuzhe.pk)[0], 200)
        self.assertNotIn('reply_parameters', self.tg.zapyty[0])

    def test_kryvyi_zapyt_do_telegram_ne_ide(self):
        velykyi = SimpleUploadedFile('f.jpg', b'x' * 2048, content_type='image/jpeg')
        with mock.patch.object(views, 'MAX_PHOTO_BYTES', 1024):
            self.assertEqual(self.shlu(fail=velykyi)[0], 422)
        for polia in ({'tekst': '  '}, {'znak': ''}, {'znak': 'a b c d e f'}, {'znak': 'x' * 65}, {'vidpovid': '1 OR 1=1'}):
            self.assertEqual(self.shlu(**polia)[0], 400, polia)
        self.assertEqual((self.tg.zapyty, MitkaVidpravky.objects.count()), ([], 0))

    def test_povtor_ne_shle_vdruhe(self):
        _, persha = self.shlu(fail=SimpleUploadedFile('a.jpg', jpeg(), content_type='image/jpeg'))
        kod, druha = self.shlu(fail=SimpleUploadedFile('a.jpg', jpeg(), content_type='image/jpeg'))
        self.assertEqual((kod, druha['povtor'], druha['msg_id']), (200, True, persha['msg_id']))
        self.assertEqual(druha['povidomlennia'], persha['povidomlennia'])
        self.assertEqual((len(self.tg.zapyty), M.objects.count()), (1, 1))
        M.objects.all().delete()
        kod, tretia = self.shlu(fail=SimpleUploadedFile('a.jpg', jpeg(), content_type='image/jpeg'))
        self.assertEqual((kod, tretia['povtor'], tretia['povidomlennia'], len(self.tg.zapyty)), (200, True, None, 1))

    def test_ta_sama_mitka_z_inshym(self):
        inshyi = self.novyi_chat(503)
        self.shlu()
        for polia in ({'tekst': 'Інше'}, {'chat': inshyi}, {'fail': SimpleUploadedFile('a.pdf', b'%PDF')}):
            kod, d = self.shlu(**polia)
            self.assertEqual((kod, d['ok'], 'ide' in d), (409, False, False))
        self.assertEqual(len(self.tg.zapyty), 1)

    def test_vidmova_telegram(self):
        self.tg.vidpovid = {'ok': False, 'error_code': 403, 'description': 'Forbidden: bot was blocked by the user'}
        kod, d = self.shlu()
        self.assertEqual((kod, d['pomylka'], 'nevidomo' in d), (422, 'Telegram: клієнт заблокував бота — написати йому не вийде', False))
        self.assertEqual((M.objects.count(), MitkaVidpravky.objects.count()), (0, 0))
        self.tg.vidpovid = None
        self.assertEqual(self.shlu()[0], 200, 'точно не пішло — та сама мітка шле знову')
        self.assertEqual(M.objects.count(), 1)

    def test_nevidomo_chy_dijshlo(self):
        zryv = requests.ReadTimeout(f'HTTPSConnectionPool: /bot{TOKEN}/sendMessage')
        for i, (vidpovid, polia) in enumerate((
                (zryv, {}), (zryv, {'fail': SimpleUploadedFile('a.pdf', b'%PDF')}), ({'ok': False, 'error_code': 502, 'description': 'Bad Gateway'}, {}),
                (requests.exceptions.JSONDecodeError('x', '<html>', 0), {}))):
            self.tg.vidpovid = vidpovid
            self.tg.zapyty.clear()
            with self.assertLogs('apps.tg', 'WARNING') as zhurnal:
                kod, d = self.shlu(f'mitka-n{i}', **polia)
            self.assertEqual((kod, d['nevidomo']), (502, True), vidpovid)
            self.assertNotIn(TOKEN, ''.join(zhurnal.output), 'токен бота в журналі')
            self.tg.vidpovid = None
            if polia:
                polia['fail'].seek(0)
            kod, d = self.shlu(f'mitka-n{i}', **polia)
            self.assertEqual((kod, d['nevidomo'], len(self.tg.zapyty)), (502, True, 1), 'повтор не шле вдруге')
        self.assertEqual(M.objects.count(), 0)

    def test_crm_spitknulas_pislia_telegram(self):
        with mock.patch.object(M, 'save', side_effect=RuntimeError('база лягла')), self.assertLogs('apps.tg', 'ERROR'):
            kod, d = self.shlu()
        self.assertEqual((kod, d['nevidomo']), (502, True))
        self.assertEqual((self.shlu()[0], len(self.tg.zapyty)), (502, 1))

    def test_vidpravka_shche_ide(self):
        self.shlu()
        MitkaVidpravky.objects.update(stan='ide', msg_pk=None)
        kod, d = self.shlu()
        self.assertEqual((kod, d['ide']), (409, True))
        MitkaVidpravky.objects.update(created_at=timezone.now() - timedelta(seconds=api.MITKA_IDE + 1))
        kod, d = self.shlu()
        self.assertEqual((kod, d['nevidomo'], len(self.tg.zapyty)), (502, True, 1))

    def test_stari_mitky_prybyraiemo(self):
        self.shlu('mitka-stara')
        MitkaVidpravky.objects.update(created_at=timezone.now() - timedelta(days=api.MITKY_ZHYVUT + 1))
        self.shlu('mitka-nova')
        self.assertEqual([m.znak for m in MitkaVidpravky.objects.all()], ['mitka-nova'])


class DiiTest(Osnova, TestCase):
    def test_prochytano(self):
        lysty = [self.lyst() for _ in range(3)]
        self.assertEqual(self.post(f'chaty/{self.chat.pk}/prochytano/', do=lysty[1].pk), (200, {'ok': True, 'novi': 1}))
        self.assertEqual(self.post(f'chaty/{self.chat.pk}/prochytano/'), (200, {'ok': True, 'novi': 0}))
        self.lyst(direction='out', is_read=True)
        self.assertEqual(self.post(f'chaty/{self.chat.pk}/neprochytane/'), (200, {'ok': True, 'novi': 1}))
        self.assertFalse(M.objects.get(pk=lysty[2].pk).is_read)
        self.assertEqual(self.tg.zapyty, [])

    def test_pravka(self):
        svoie = self.lyst(direction='out', text='Було', tg_message_id=21)
        foto = self.lyst(direction='out', text='', tg_message_id=22, media_type='photo')
        kod, d = self.post(f'povidomlennia/{svoie.pk}/redahuvaty/', tekst='Стало <1')
        self.assertEqual((kod, d['povidomlennia']['tekst'], M.objects.get(pk=svoie.pk).text), (200, 'Стало <1', 'Стало <1'))
        self.assertEqual(self.post(f'povidomlennia/{foto.pk}/redahuvaty/', tekst='Підпис')[0], 200)
        self.assertEqual([(z['metod'], z['message_id'], z.get('text') or z.get('caption')) for z in self.tg.zapyty],
                         [('editMessageText', 21, 'Стало &lt;1'), ('editMessageCaption', 22, 'Підпис')])

    def test_pravka_lyshe_svoho(self):
        self.tg.zapyty.clear()
        for lyst, tekst in ((self.lyst(tg_message_id=31), 'x'), (self.lyst(direction='out'), 'x'), (self.lyst(direction='out', tg_message_id=32), ' ')):
            self.assertEqual(self.post(f'povidomlennia/{lyst.pk}/redahuvaty/', tekst=tekst)[0], 422)
        self.assertEqual(self.post(f'povidomlennia/{self.lyst(tg_message_id=33).pk}/vydalyty/')[0], 422)
        self.assertEqual(self.tg.zapyty, [])

    def test_vydalennia(self):
        svoie, stare = self.lyst(direction='out', tg_message_id=41), self.lyst(direction='out', tg_message_id=42)
        self.assertEqual(self.post(f'povidomlennia/{svoie.pk}/vydalyty/'), (200, {'ok': True}))
        self.assertEqual((self.tg.zapyty[0]['metod'], self.tg.zapyty[0]['message_id']), ('deleteMessage', 41))
        self.tg.vidpovid = {'ok': False, 'error_code': 400, 'description': "Bad Request: message can't be deleted for everyone"}
        kod, d = self.post(f'povidomlennia/{stare.pk}/vydalyty/')
        self.assertEqual((kod, d['lyshe_crm'], M.objects.filter(pk=stare.pk).exists()), (409, True, True))
        self.tg.zapyty.clear()
        self.assertEqual(self.post(f'povidomlennia/{stare.pk}/vydalyty/', lyshe_crm=1), (200, {'ok': True}))
        self.assertEqual((self.tg.zapyty, M.objects.count()), ([], 0))

    def test_zryv_na_vydalenni_nichoho_ne_styraie(self):
        svoie = self.lyst(direction='out', tg_message_id=43)
        self.tg.vidpovid = requests.ConnectionError('/bot' + TOKEN)
        kod, d = self.post(f'povidomlennia/{svoie.pk}/vydalyty/')
        self.assertEqual((kod, d['pomylka'], 'lyshe_crm' in d, M.objects.count()), (502, lystuvannia.NE_VIDPOVIV, False, 1))


class StorinkyCrmTest(Osnova, TestCase):
    """Сторінки CRM після переходу на спільні правила поводяться, як раніше."""

    def setUp(self):
        super().setUp()
        self.http = Http(HTTP_HOST='crm.kizuna.com.ua')
        self.http.force_login(self.katia, backend='django.contrib.auth.backends.ModelBackend')

    def tryvoha(self, r):
        return json.loads(r['HX-Trigger'])['tg-send-failed']['message']

    def test_vidmovy_vydno_liudyni(self):
        send = f'/tg/{self.chat.pk}/send/'
        r = self.http.post(send, {'text': ' '})
        self.assertEqual((r.status_code, self.tryvoha(r)), (400, 'Порожнє повідомлення'))
        self.tg.vidpovid = {'ok': False, 'description': 'Bad Request: щось нове'}
        r = self.http.post(send, {'text': 'x'})
        self.assertEqual((r.status_code, self.tryvoha(r)), (422, 'Telegram: Bad Request: щось нове'))
        self.tg.vidpovid = requests.ReadTimeout('/bot' + TOKEN)  # до 29.12 — голий 500 без жодного слова на екрані
        r = self.http.post(send, {'text': 'x'})
        self.assertEqual((r.status_code, self.tryvoha(r)), (502, lystuvannia.NEVIDOMO))
        self.assertEqual(M.objects.count(), 0)

    def test_pravka_y_vydalennia(self):
        svoie = self.lyst(direction='out', text='Було', tg_message_id=51)
        self.assertContains(self.http.post(f'/tg/messages/{svoie.pk}/edit/', {'text': 'Стало'}), 'Стало')
        self.tg.vidpovid = {'ok': False, 'error_code': 400, 'description': 'Bad Request: message is not modified'}
        self.assertEqual(self.http.post(f'/tg/messages/{svoie.pk}/edit/', {'text': 'Стало'}).status_code, 200)
        self.tg.vidpovid = {'ok': False, 'error_code': 400, 'description': "Bad Request: message can't be deleted"}
        r = self.http.post(f'/tg/messages/{svoie.pk}/delete/')
        self.assertEqual((r.status_code, self.tryvoha(r)), (409, 'Telegram не дає видалити (повідомлення старше за 48 годин). Прибрати лише з CRM?'))
        self.assertEqual(self.http.post(f'/tg/messages/{svoie.pk}/delete/', {'crm_only': '1'}).status_code, 200)
        self.assertEqual(M.objects.count(), 0)

    def test_vidkryttia_prochytuie_i_poshuk(self):
        self.lyst(text='Скільки коштує вакцинація?')
        self.assertContains(self.http.get('/tg/chats/', {'q': 'вакцинац'}), 'Частину чатів знайдено за текстом')
        self.assertNotContains(self.http.get('/tg/chats/', {'q': 'барсик'}), 'Частину чатів знайдено за текстом')
        self.http.get(f'/tg/{self.chat.pk}/messages/')
        self.assertEqual(self.chat.unread_count, 1)
        self.http.get(f'/tg/{self.chat.pk}/messages/', {'seen': '1'})
        self.assertEqual(self.chat.unread_count, 0)
        self.http.post(f'/tg/{self.chat.pk}/unread/')
        self.assertEqual(self.chat.unread_count, 1)


class ZminyTest(Osnova, TransactionTestCase):
    """Без обгортки-транзакції: курсор рахує завершені транзакції."""

    def zminy(self, vid):
        kod, d = self.get('zminy/', vid=vid)
        self.assertEqual(kod, 200)
        return d

    def tysha(self, vid=None):
        """Курсор, після якого змін уже нема. Поки на тому ж сервері бази триває чужа довша транзакція, та сама зміна
        приходить іще раз — це нормально; чекаємо, доки вона скінчиться."""
        vid = vid or self.zminy('')['vid']
        for _ in range(300):
            d = self.zminy(vid)
            if not d['zmineni']:
                return d['vid']
            vid = d['vid']
            time.sleep(0.05)
        self.fail('курсор не наздоганяє')

    def test_shcho_zminylos(self):
        self.lyst(self.novyi_chat(504), text='не чіпаємо')
        m = self.lyst(tg_message_id=61)
        svoie = self.lyst(direction='out', tg_message_id=62)
        d = self.zminy('')
        self.assertEqual((d['usi'], d['zmineni'], d['novykh']), (True, [], {'kz': 2}))
        for shcho, diia in (
                ('нове', lambda: self.lyst(tg_message_id=63)),
                ('прочитано', lambda: self.post(f'chaty/{self.chat.pk}/prochytano/')),
                ('непрочитане', lambda: self.post(f'chaty/{self.chat.pk}/neprochytane/')),
                ('клієнт виправив', lambda: M.objects.filter(pk=m.pk).update(text='інше')),
                ('ми надіслали', lambda: self.shlu()),
                ('ми видалили', lambda: self.post(f'povidomlennia/{svoie.pk}/vydalyty/')),
                ('прикріпили іншого клієнта', lambda: TelegramChat._base_manager.filter(pk=self.chat.pk).update(client=None)),
                ('повернули', lambda: TelegramChat._base_manager.filter(pk=self.chat.pk).update(client=self.kliient)),
                ('перейменували', lambda: Client._base_manager.filter(pk=self.kliient.pk).update(last_name='Нове')),
                ('нова тварина', lambda: Patient._base_manager.create(client=self.kliient, name='Мурчик'))):
            vid = self.tysha()
            diia()
            d = self.zminy(vid)
            self.assertEqual((d['usi'], d['zmineni'], [c['id'] for c in d['chaty']]), (False, [f'kz:{self.chat.pk}'], [f'kz:{self.chat.pk}']), shcho)
            self.tysha(d['vid'])
        self.assertEqual((d['chaty'][0]['nazva'], d['chaty'][0]['tvaryny'], 'novykh' in d), ('Нове Імʼя', ['Барсик', 'Мурчик'], True))

    def test_chuzha_klinika_ne_shumyt(self):
        vid = self.tysha()
        self.lyst(self.chuzhyi_chat)
        d = self.zminy(vid)
        self.assertEqual((d['usi'], d['zmineni']), (False, []))

    def test_nezavershena_tranzaktsiia_ne_hubytsia(self):
        """Довша транзакція почалась раніше, а завершилась після опитування — її зміну побачить наступне."""
        pochala, zavershui = threading.Event(), threading.Event()

        def dovha():
            from django.db import transaction
            try:
                with transaction.atomic():
                    self.lyst(text='довга')
                    pochala.set()
                    zavershui.wait(10)
            finally:
                connection.close()
        potik = threading.Thread(target=dovha)
        vid = self.tysha()
        potik.start()
        pochala.wait(10)
        inshyi = self.novyi_chat(505)  # новіша транзакція, вже завершена
        d = self.zminy(vid)
        self.assertEqual(d['zmineni'], [f'kz:{inshyi.pk}'])
        zavershui.set()
        potik.join()
        self.assertIn(f'kz:{self.chat.pk}', self.zminy(d['vid'])['zmineni'])

    def test_kryvyi_chy_chuzhyi_kursor(self):
        for vid in ('abc', '-1', '9' * 18, "1' OR 1=1"):
            self.assertTrue(self.zminy(vid)['usi'], vid)

    def test_bahato_zmin(self):
        vid = self.tysha()
        with mock.patch.object(api, 'CHATIV', 2):
            for i in range(3):
                self.novyi_chat(800 + i)
            d = self.zminy(vid)
        self.assertEqual((d['usi'], len(d['zmineni']), len(d['chaty'])), (True, 3, 2))


class HonkaTest(Osnova, TransactionTestCase):
    def test_dvi_odnakovi_vidpravky_odnochasno(self):
        """Апка повторила запит, поки перший ще йшов: клієнт отримує одне повідомлення."""
        self.tg.zatrymka = 0.5
        rezultaty, start = [], threading.Barrier(4)

        def poslaty():
            try:
                start.wait(10)
                rezultaty.append(self.shlu())
            finally:
                connection.close()
        potoky = [threading.Thread(target=poslaty) for _ in range(4)]
        [p.start() for p in potoky]
        [p.join() for p in potoky]
        self.assertEqual(sorted(kod for kod, _ in rezultaty), [200, 409, 409, 409])
        self.assertTrue(all(d.get('ide') for kod, d in rezultaty if kod == 409))
        self.assertEqual((len(self.tg.zapyty), M.objects.count()), (1, 1))
        self.assertTrue(self.shlu()[1]['povtor'])
