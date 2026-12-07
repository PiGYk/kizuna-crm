"""Блокування входу (django-axes, 05.12.2026): сторінка, фіксоване вікно, зняття новим паролем — і без обходів.

Регресія для двох дірок, знайдених Ревізором 05.12: успішний вхід у свій акаунт стирав спроби по чужих
логінах з тієї ж адреси (необмежений перебір), а «двійник» логіна в іншому регістрі знімав би блок жертви.
"""
from unittest import mock

from axes.models import AccessAttempt
from django.contrib.auth.tokens import default_token_generator
from django.db.models import Sum
from django.test import TestCase
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from apps.accounts.models import User
from apps.clinic.models import Organization

HOST = 'crm.kizuna.com.ua'
PW, NEW_PW = 'Blok-test-pass-7', 'Novyi-pass-0512-x9'


class LockoutTest(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Тест А', slug='zz-lock-a')
        self.org2 = Organization.objects.create(name='Тест Б', slug='zz-lock-b')
        self.u = self.mk('zz_lock', 'zz.lock@example.com', self.org)

    def mk(self, username, email, org, role='doctor'):
        u = User.objects.create(username=username, email=email, organization=org, role=role, is_active=True)
        u.set_password(PW)
        u.save()
        return u

    def vkhid(self, ip, name, pw):
        return self.client.post('/login/', {'username': name, 'password': pw}, HTTP_HOST=HOST, HTTP_X_FORWARDED_FOR=ip)

    def spr(self, **kw):
        return AccessAttempt.objects.filter(**kw).aggregate(s=Sum('failures_since_start'))['s'] or 0

    def skynuty_lystom(self, user, pw):
        user.refresh_from_db()  # токен залежить від last_login
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        r = self.client.get(f'/reset/{uid}/{default_token_generator.make_token(user)}/', HTTP_HOST=HOST)
        return self.client.post(r['Location'], {'new_password1': pw, 'new_password2': pw}, HTTP_HOST=HOST)

    def test_storinka_fiksovane_vikno_i_novyi_parol(self):
        ip = '203.0.113.1'
        for _ in range(4):
            self.vkhid(ip, 'zz_nema', 'x')
        for _ in range(5):
            self.assertEqual(self.vkhid(ip, 'zz_lock', 'x').status_code, 200)
        r = self.vkhid(ip, 'zz_lock', 'x')
        self.assertEqual(r.status_code, 429)
        html = r.content.decode()
        self.assertIn('Вхід тимчасово закрито', html)
        self.assertIn('Скинути пароль', html)
        self.assertNotIn('Account locked', html)
        do = AccessAttempt.objects.get(username='zz_lock')
        self.assertEqual(self.vkhid(ip, 'zz_lock', PW).status_code, 429)
        pislia = AccessAttempt.objects.get(username='zz_lock')
        self.assertEqual((pislia.failures_since_start, pislia.attempt_time), (do.failures_since_start, do.attempt_time))
        self.assertEqual(self.skynuty_lystom(self.u, NEW_PW).status_code, 302)
        self.assertEqual(self.spr(username='zz_lock'), 0)
        self.assertEqual(self.spr(username='zz_nema'), 4)  # чужі логіни з адреси лишаються
        self.assertEqual(self.vkhid(ip, 'zz_lock', NEW_PW).status_code, 302)

    def test_vkhid_u_svii_akaunt_ne_styraie_chuzhykh_sprob(self):
        ip = '203.0.113.2'
        self.mk('zz_att', 'zz.att@example.com', self.org2)
        for _ in range(9):
            self.assertEqual(self.vkhid(ip, 'zz_lock', 'guess').status_code, 200)
        self.assertEqual(self.vkhid(ip, 'zz_att', PW).status_code, 302)
        self.client.logout()
        self.assertEqual(self.spr(username='zz_lock', ip_address=ip), 9)
        self.assertEqual(self.vkhid(ip, 'zz_lock', 'guess').status_code, 429)

    def test_dvijnyk_za_rehistrom_nemozhlyvyi_v_bazi(self):
        # Раніше «ZZ_LOCK» поруч із «zz_lock» знімав блок жертви; тепер двійник не створюється (№991).
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.mk('ZZ_LOCK', 'zz.twin@example.com', self.org2, role='admin')

    def test_lichylnyk_bez_ohliadu_na_rehistr(self):
        # Стенд Ревізора: 12 здогадок з 12 адрес, кожна з іншим регістром логіна — раніше без блоку.
        for i, name in enumerate(['zz_lock', 'ZZ_lock', 'zz_LOCK', 'Zz_Lock', 'ZZ_LOCK'] * 2):
            self.vkhid(f'203.0.113.{100 + i}', name, 'guess')
        self.assertEqual(self.vkhid('203.0.113.200', 'Zz_LoCk', PW).status_code, 429)
        self.assertEqual(self.vkhid('203.0.113.201', 'zz_lock', PW).status_code, 429)

    def test_kolega_za_zamknenoiu_adresoiu_bez_skydannia(self):
        ip = '203.0.113.5'
        for _ in range(10):
            self.vkhid(ip, 'zz_smittia', 'x')
        with self.assertLogs('apps.accounts.lockout', 'WARNING'):
            html = self.vkhid(ip, 'zz_lock', PW).content.decode()
        self.assertIn('Вхід відкриється', html)
        self.assertNotIn('Скинути пароль', html)
        self.assertIn('іншими логінами', html)

    def test_zbii_prybyrannia_ne_lamaie_vkhodu(self):
        with mock.patch('apps.accounts.lockout._imena_akaunta', side_effect=RuntimeError('boom')):
            self.assertEqual(self.vkhid('203.0.113.6', 'zz_lock', PW).status_code, 302)
