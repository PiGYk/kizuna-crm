from unittest import mock
from django.test import TestCase
from apps.clinic.models import Organization
from apps.clients.models import Client
from apps.clinic.tenant import org_context
from apps.tg import views
from apps.tg.models import TelegramChat


class OnboardingNoAutoMerge(TestCase):
    def test_same_phone_does_not_link_foreign_client(self):
        org = Organization.objects.create(name='T973')
        victim = Client.objects.create(organization=org, first_name='A', last_name='B', phone='+380501112233')
        chat = TelegramChat.objects.create(organization=org, tg_user_id=111)
        chat.onboarding_state = {'step': 'ask_pet_species', 'data': {
            'phone': '+380501112233', 'first_name': 'X', 'last_name': 'Y', 'pet_name': 'Rex'}}
        chat.save()
        with org_context(org), mock.patch('apps.tg.broadcast_tasks.notify_staff_new_message_task') as t:
            views._onboarding_finish(chat, 'dog')
            self.assertEqual(Client.objects.filter(phone='+380501112233').count(), 2)
        chat.refresh_from_db()
        self.assertNotEqual(chat.client_id, victim.pk)
        self.assertEqual(victim.patient_set.count() if hasattr(victim,'patient_set') else 0, 0)
        self.assertIn('id %s' % victim.pk, t.delay.call_args[0][1])
