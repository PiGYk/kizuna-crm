"""«Вийти» (28.12.2026): Django 5 приймає вихід лише POST, а в меню лишалось посилання — людина бачила порожню сторінку 405."""
import re
from pathlib import Path

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase

from apps.accounts.models import User
from apps.clinic.models import Organization

HOST = 'crm.kizuna.com.ua'


class VykhidTest(TestCase):
    def test_knopka_v_menu_vyvodyt_z_akauntu(self):
        org = Organization.objects.create(name='Вихід', slug='zz-vykhid')
        user = User.objects.create(username='zz_vykhid', email='zz.vykhid@example.com', organization=org, role='admin')
        c = Client(enforce_csrf_checks=True, HTTP_HOST=HOST)
        c.force_login(user, backend='django.contrib.auth.backends.ModelBackend')
        html = c.get('/clients/').content.decode()
        forma = re.search(r'<form method="post" action="/logout/">.*?</form>', html, re.S).group(0)
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', forma).group(1)
        r = c.post('/logout/', {'csrfmiddlewaretoken': token})
        self.assertRedirects(r, '/login/', fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', c.session)


class VykhidShablonyTest(SimpleTestCase):
    def test_posylan_na_vykhid_nema(self):
        for f in Path(settings.BASE_DIR, 'templates').rglob('*.html'):
            self.assertIsNone(re.search(r'<a\b[^>]*logout', f.read_text()), f'{f.name}: вихід посиланням = 405')
