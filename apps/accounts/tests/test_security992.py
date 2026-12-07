"""Ревізор 05.12 (№992): підтвердження email лише POST-ом, ліміт листів скидання, валідатори паролів, org=None."""
from django.contrib.auth.password_validation import validate_password
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.accounts.models import EmailVerification, User
from apps.clinic.models import Organization

HOST = "crm.kizuna.com.ua"


class Security992Test(TestCase):
    def setUp(self):
        cache.clear()
        self.org = Organization.objects.create(name="Т", slug="zz-sec992")
        self.u = User.objects.create(username="zz_sec992", email="zz.sec992@example.com",
                                     organization=self.org, is_active=False)
        self.u.set_password("Gh7-kLm29-xQv")
        self.u.save()

    def test_verify_get_does_not_login(self):
        v = EmailVerification.create_for(self.u)
        r = self.client.get(f"/verify/{v.token}/", HTTP_HOST=HOST)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.u.refresh_from_db()
        self.assertFalse(self.u.is_active)

    def test_verify_post_logs_in(self):
        v = EmailVerification.create_for(self.u)
        r = self.client.post(f"/verify/{v.token}/", HTTP_HOST=HOST)
        self.assertEqual(r.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)
        self.u.refresh_from_db()
        self.assertTrue(self.u.is_active)

    def test_reset_email_limit(self):
        self.u.is_active = True
        self.u.save()
        for _ in range(5):
            r = self.client.post("/password-reset/", {"email": self.u.email}, HTTP_HOST=HOST)
            self.assertEqual(r.status_code, 302)
        self.assertEqual(len(mail.outbox), 3)

    def test_validators(self):
        for bad in ("12345678901", "password1234"):
            with self.assertRaises(ValidationError):
                validate_password(bad)
        validate_password("Gh7-kLm29-xQv")
