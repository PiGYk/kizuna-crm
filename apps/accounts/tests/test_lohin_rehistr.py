"""Логін: унікальний без огляду на регістр і без '@' (Ревізор 05.12, №991)."""
from django.test import TestCase

from apps.accounts.forms import UserCreateForm, UserUpdateForm, perevirka_lohinu
from apps.accounts.models import User


class LohinTest(TestCase):
    def setUp(self):
        self.old = User.objects.create(username='zz_old@example.com', email='zz_old@example.com')
        self.u = User.objects.create(username='zz_Victim', email='v@example.com')

    def form(self, username, cls=UserCreateForm, **kw):
        data = {'username': username, 'password1': 'Kh9-zz-pass-lohin', 'password2': 'Kh9-zz-pass-lohin',
                'email': 'n@example.com', 'role': 'doctor', 'salary_type': 'percent', 'salary_fixed': 0,
                'salary_percent': 0, 'salary_per_shift': 0, 'salary_hourly': 0, 'takes_visits': 'on',
                'is_active': 'on'}
        return cls(data, **kw)

    def test_dvijnyk_za_rehistrom_vidkhylenyi(self):
        f = self.form('ZZ_victim')
        self.assertFalse(f.is_valid())
        self.assertIn('username', f.errors)

    def test_pochta_v_lohini_vidkhylena(self):
        f = self.form('someone@example.com')
        self.assertFalse(f.is_valid())
        self.assertIn('username', f.errors)

    def test_zvychainyi_lohin_prokhodyt(self):
        self.assertTrue(self.form('zz_fresh').is_valid())

    def test_redahuvannia_svoho_lohinu_ne_blokuietsia(self):
        f = self.form('zz_Victim', UserUpdateForm, instance=self.u)
        self.assertNotIn('username', f.errors)

    def test_staryi_lohin_z_pochtoiu_lyshaietsia_lyshe_tochnym(self):
        self.assertEqual(perevirka_lohinu('zz_old@example.com', self.old), 'zz_old@example.com')
        f = self.form('zz_other@example.com', UserUpdateForm, instance=self.old)
        self.assertIn('username', f.errors)
