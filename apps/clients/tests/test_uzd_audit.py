"""УЗД у журналі змін (#976, Ревізор 04.12): протокол і знімки лишають слід створення/правки/видалення."""
from django.test import TestCase

from apps.clients.audit import AUDITED_MODELS, AuditLog
from apps.clients.models import UltrasoundImage, UltrasoundReport


class UzdAuditTest(TestCase):
    def test_models_registered(self):
        self.assertIn(UltrasoundReport, AUDITED_MODELS)
        self.assertIn(UltrasoundImage, AUDITED_MODELS)

    def test_image_org_resolved_via_report(self):
        from apps.clients.audit import _get_org
        org = object()
        rep = type('R', (), {'organization_id': None, 'patient': type('P', (), {
            'client': type('C', (), {'organization': org})()})()})()
        img = type('I', (), {'report_id': 1, 'report': rep})()
        self.assertIs(_get_org(img), org)
