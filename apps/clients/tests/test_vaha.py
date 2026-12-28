"""Вага до грама (№1116, 28.12.2026): хвилястий папуга 42 г мусить лягти в картку як 0,042 кг і так само читатися всюди."""
import re
from datetime import date
from decimal import Decimal

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase

from apps.accounts.models import User
from apps.clients.forms import WEIGHT_ASK_KG, WeightForm
from apps.clients.models import Client, Patient, WeightRecord
from apps.clinic.models import Organization
from apps.utils.chysla import bez_nuliv

HOST = 'crm.kizuna.com.ua'


class BezNulivTest(SimpleTestCase):
    def test_do_hrama_i_bez_zaivykh_nuliv(self):
        for x, text in (('0.042', '0,042'), ('0.240', '0,24'), ('4.500', '4,5'), ('4.10', '4,1'), ('12.000', '12'),
                        ('10', '10'), ('930.000', '930'), ('1200', '1200'), ('0', '0')):
            self.assertEqual(bez_nuliv(Decimal(x)), text)
        self.assertEqual([bez_nuliv(x) for x in (None, '0.042', 0.1 + 0.2, 7)], ['', '0,042', '0,3', '7'])


class WeightFormTest(SimpleTestCase):
    def form(self, kg):
        return WeightForm({'date': '2026-12-15', 'weight': kg, 'notes': ''})

    def test_hram_prokhodyt_chastka_hrama_ni(self):
        f = self.form('0.042')
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual(f.cleaned_data['weight'], Decimal('0.042'))
        for ne_vaha in ('0.0425', '0', '-1'):
            self.assertIn('weight', self.form(ne_vaha).errors, ne_vaha)

    def test_krok_polia_odyn_hram(self):
        pole = str(WeightForm()['weight'])
        self.assertIn('step="0.001"', pole)
        self.assertIn('min="0.001"', pole)


class WeightAskTest(SimpleTestCase):
    """Грами в полі кілограмів (28.12.2026, морська свинка «930 кг»): незвичну для виду вагу спершу перепитуємо."""

    def pytaie(self, species, kg, confirmed=''):
        f = WeightForm({'date': '2026-12-15', 'weight': kg, 'notes': '', 'confirmed': confirmed}, species=species)
        return 'weight' in f.errors

    def test_mezha_ye_dlia_kozhnoho_vydu(self):
        self.assertEqual(set(WEIGHT_ASK_KG), set(Patient.Species.values))

    def test_hramy_pytaie_spravzhniu_vahu_ni(self):
        for species, hramy, kilohramy in (
                ('guinea_pig', ('930', '85'), ('0.93', '1', '1.6')), ('bird', ('42', '12'), ('0.042', '1.2', '4')),
                ('hamster', ('35', '120'), ('0.035', '0.2')), ('rat', ('240', '25'), ('0.24', '0.9')),
                ('chinchilla', ('550',), ('0.55', '1.2')), ('hedgehog', ('400',), ('0.4', '1.4')),
                ('rabbit', ('1800', '60'), ('1.8', '9')), ('turtle', ('8',), ('0.008', '3')),
                ('cat', ('350', '4200'), ('0.35', '4.2', '12')), ('dog', ('500', '4200'), ('0.5', '47', '90'))):
            for kg in hramy:
                self.assertTrue(self.pytaie(species, kg), f'{species} {kg}')
            for kg in kilohramy:
                self.assertFalse(self.pytaie(species, kg), f'{species} {kg}')

    def test_pidtverdzhennia_lyshe_dlia_toho_samoho_chysla(self):
        self.assertFalse(self.pytaie('bird', '42', confirmed='42'))
        self.assertFalse(self.pytaie('bird', '42.500', confirmed='42.5'))
        self.assertTrue(self.pytaie('bird', '420', confirmed='42'))
        self.assertTrue(self.pytaie('bird', '42', confirmed='так'))

    def test_storinka_bere_mezhu_z_servera(self):
        self.assertIn('data-ask-kg="2"', str(WeightForm(species='guinea_pig')['weight']))
        self.assertIn('data-ask-kg="0.5"', str(WeightForm(species='hamster')['weight']))


class WeightCardTest(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Вага', slug='zz-vaha')
        self.user = User.objects.create(username='zz_vaha', email='zz.vaha@example.com', organization=self.org, role='admin')
        owner = Client.objects.create(organization=self.org, first_name='Т', last_name='Вага', phone='+380000000000')
        self.patient = Patient.objects.create(client=owner, name='Кеша', species='bird')
        self.client.force_login(self.user, backend='django.contrib.auth.backends.ModelBackend')

    def zapysaty(self, kg, den='2026-12-15', **shche):
        return self.client.post(f'/clients/patients/{self.patient.pk}/weights/add/',
                                {'date': den, 'weight': kg, 'notes': '', **shche}, HTTP_HOST=HOST, follow=True).content.decode()

    def vahy(self):
        return list(WeightRecord._base_manager.filter(patient=self.patient).order_by('date'))

    def test_papuha_42_h(self):
        html = self.zapysaty('0.042')
        self.assertEqual([w.weight for w in self.vahy()], [Decimal('0.042')])
        self.assertIn('Вагу 0,042 кг записано', html)
        self.assertRegex(html, r"openSection\('weight'\)[^>]*>0,042 кг<")
        self.assertIn('>0,042</span>', html)

    def test_nevirna_vaha_ne_znykaie_movchky(self):
        html = self.zapysaty('0.0425')
        self.assertEqual(self.vahy(), [])
        self.assertIn('Вагу не записано', html)

    def test_hramy_bez_vidpovidi_ne_zapysuiutsia(self):
        html = self.zapysaty('42')
        self.assertEqual(self.vahy(), [])
        self.assertIn('Вагу не записано: точно 42 кг? Впишіть її ще раз.', html)
        self.assertRegex(html, r'<dialog id="weight-ask"')
        self.assertRegex(html, r'<input type="number" name="weight"[^>]*data-ask-kg="5"')
        self.assertRegex(html, r'<input type="hidden" name="confirmed"')
        self.assertIn('Вагу 42 кг записано', self.zapysaty('42', confirmed='42'))
        self.assertEqual([w.weight for w in self.vahy()], [Decimal('42')])

    def test_hrafik_otrymuie_chysla(self):
        # кома в JS-масиві розрізала кожну вагу на дві: [3,50,4,10] замість двох точок
        self.zapysaty('0.042', '2026-12-01')
        html = self.zapysaty('4.5', '2026-12-15')
        data = re.search(r'const data\s*=\s*\[(.*?)\];', html).group(1)
        self.assertEqual([Decimal(x) for x in data.split(',')], [Decimal('0.042'), Decimal('4.5')])

    def test_medkartka_blank_i_zhurnal(self):
        self.zapysaty('0.042', '2026-12-01')
        self.zapysaty('4.5', '2026-12-15')
        weights = self.vahy()
        pdf = render_to_string('clients/medical_card_pdf.html', {
            'patient': self.patient, 'client': self.patient.client, 'weights': weights, 'clinic': self.org})
        self.assertIn('<td>0,042</td>', pdf)
        self.assertIn('<td>4,5</td>', pdf)
        blank = render_to_string('clients/consents/_animal.html', {'patient': self.patient, 'weight': weights[0]})
        self.assertIn('0,042 (01.12.2026)', blank)
        self.assertEqual(str(WeightRecord(patient=self.patient, weight=Decimal('0.042'), date=date(2026, 12, 15))),
                         'Кеша — 0,042 кг (15.12.2026)')
