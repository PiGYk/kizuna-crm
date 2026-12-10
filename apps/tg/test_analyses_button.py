"""Кнопка «🔬 Аналізи» в боті клініки: бланки з CRM ідуть PDF-ками разом із фото (Катя 10.12.2026)."""
from datetime import date, datetime
from types import SimpleNamespace as NS
from unittest import mock

from django.test import SimpleTestCase

from apps.tg import views


class _QS(list):
    def order_by(self, *fields):
        return self


def _lab(pk, d, title='Біохімія крові'):
    return NS(pk=pk, date=d, created_at=datetime(d.year, d.month, d.day, 12), display_title=title)


def _photo(pk, d, title='Аналіз сечі'):
    return NS(pk=pk, date=d, created_at=datetime(d.year, d.month, d.day, 9), title=title, notes='',
              image=NS(name=f'org_1/analyses/{pk}.jpg'))


def _patient(labs=(), photos=()):
    return NS(name='Шелдон', lab_results=_QS(labs), analyses=_QS(photos))


class AnalysesButtonTest(SimpleTestCase):
    def setUp(self):
        self.chat = NS(tg_user_id=111, organization=NS(pk=1))

    def _press(self, patient, lab_ok=True, photo_ok=True):
        with mock.patch.object(views, '_send_lab_to_chat', return_value=lab_ok) as lab_send, \
             mock.patch.object(views, '_send_tg_photo', return_value={'ok': photo_ok}) as photo_send, \
             mock.patch.object(views, '_send_tg') as notice:
            text, _ = views._cmd_analyses_for_pet(self.chat, patient)
        return text, lab_send, photo_send, notice

    def test_blanks_without_photos_are_sent(self):
        """Шелдон 10.12: біохімія й ЗАК внесені формою, фото нема — раніше бот казав «поки немає»."""
        p = _patient(labs=[_lab(204, date(2026, 12, 10)), _lab(205, date(2026, 12, 10), 'Загальний аналіз крові')])
        text, lab_send, photo_send, notice = self._press(p)
        self.assertEqual([c.args[2].pk for c in lab_send.call_args_list], [204, 205])
        photo_send.assert_not_called()
        notice.assert_not_called()
        self.assertIn('Надіслано 2', text)

    def test_nothing_at_all(self):
        text, lab_send, photo_send, _ = self._press(_patient())
        self.assertIn('поки немає', text)
        lab_send.assert_not_called()
        photo_send.assert_not_called()

    def test_five_newest_oldest_first(self):
        labs = [_lab(i, date(2026, 12, i)) for i in (1, 3, 5, 7)]
        photos = [_photo(i, date(2026, 12, i)) for i in (2, 4, 6)]
        text, lab_send, photo_send, _ = self._press(_patient(labs, photos))
        days = sorted([c.args[2].date.day for c in lab_send.call_args_list]
                      + [int(c.args[1].rsplit('/', 1)[1].split('.')[0]) for c in photo_send.call_args_list])
        self.assertEqual(days, [3, 4, 5, 6, 7])
        self.assertIn('Надіслано 5', text)

    def test_all_failed_says_so(self):
        text, _, _, notice = self._press(_patient(labs=[_lab(1, date(2026, 12, 10))]), lab_ok=False)
        self.assertTrue(text.startswith('⚠️'))
        notice.assert_called_once()

    def test_photo_caption_escaped(self):
        _, _, photo_send, _ = self._press(_patient(photos=[_photo(1, date(2026, 12, 10), 'Глюкоза <5 & кетони')]))
        self.assertIn('&lt;5 &amp;', photo_send.call_args.args[2])


class SendLabToChatTest(SimpleTestCase):
    def setUp(self):
        self.chat = NS(tg_user_id=111, organization=NS(pk=1))
        self.patient = NS(name='Шелдон')

    def test_sent_and_logged_in_crm_chat(self):
        lab = _lab(204, date(2026, 12, 10), 'Біохімія <крові>')
        with mock.patch('apps.clients.views_lab.lab_pdf_bytes', return_value=b'%PDF') as pdf, \
             mock.patch.object(views, '_send_tg_document',
                               return_value={'ok': True, 'result': {'message_id': 7}}) as doc, \
             mock.patch.object(views, 'TelegramMessage') as tm:
            self.assertTrue(views._send_lab_to_chat(self.chat, self.patient, lab))
        self.assertIs(pdf.call_args.args[0], lab)
        self.assertEqual(doc.call_args.args[2], 'analiz-Шелдон-10122026.pdf')
        self.assertIn('&lt;крові&gt;', doc.call_args.args[3])
        kw = tm.objects.create.call_args.kwargs
        self.assertEqual(kw['text'], '[PDF] Біохімія <крові> · Шелдон · 10.12.2026')
        self.assertEqual(kw['tg_message_id'], 7)

    def test_telegram_error_not_logged(self):
        with mock.patch('apps.clients.views_lab.lab_pdf_bytes', return_value=b'%PDF'), \
             mock.patch.object(views, '_send_tg_document', return_value={'ok': False, 'description': 'blocked'}), \
             mock.patch.object(views, 'TelegramMessage') as tm:
            self.assertFalse(views._send_lab_to_chat(self.chat, self.patient, _lab(1, date(2026, 12, 10))))
        tm.objects.create.assert_not_called()

    def test_pdf_failure_is_false_not_crash(self):
        with mock.patch('apps.clients.views_lab.lab_pdf_bytes', side_effect=RuntimeError('weasy')), \
             mock.patch.object(views, '_send_tg_document') as doc:
            self.assertFalse(views._send_lab_to_chat(self.chat, self.patient, _lab(1, date(2026, 12, 10))))
        doc.assert_not_called()
