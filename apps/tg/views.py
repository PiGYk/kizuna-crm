from apps.utils.pdf import bezpechnyi_fetcher
import functools
import hmac
import html
import io
import json
import logging
import uuid
import requests

logger = logging.getLogger(__name__)
from django.conf import settings
from django.core.files.base import ContentFile
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from django.db import transaction

from .models import TelegramChat, TelegramMessage, QuickReplyPrompt
from .utils import is_mobile


def _require_telegram_plan(view_fn):
    """Декоратор: блокує доступ якщо план не включає Telegram."""
    @functools.wraps(view_fn)
    def wrapper(request, *args, **kwargs):
        if request.user.is_superuser:
            return view_fn(request, *args, **kwargs)
        org = getattr(request, 'organization', None)
        if org and not org.can_use_telegram:
            return render(request, 'plan_upgrade_required.html', {
                'feature': 'Telegram-бот',
                'required_plan': 'Клініка або Мережа',
            }, status=403)
        return view_fn(request, *args, **kwargs)
    return wrapper


MENU_BUTTONS = ['🐾 Мої тварини', '📋 Паспорт', '📅 Мої записи', '🔬 Аналізи', '💊 Назначення', '📄 Рахунки', '📅 Записатись', '🎫 Знижка', '📞 Контакти']

# Пагінація чату
MESSAGES_PAGE = 50      # скільки повідомлень у першому рендері
HISTORY_PAGE = 30       # порція історії при скролі вгору
INCREMENTAL_MAX = 100   # запобіжник: скільки нових віддаємо за один poll
CHATS_PAGE = 30         # чатів у списку за раз (було: усі 464 кожні 10с)

# Ліміти Telegram Bot API на upload
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024


def _get_token(org=None):
    """Повертає Telegram bot token: з організації (per-tenant) або з settings (fallback)."""
    if org and org.telegram_bot_token:
        return org.telegram_bot_token
    return settings.TELEGRAM_BOT_TOKEN


def _get_base_url():
    """Базова URL для WeasyPrint (CSS/зображення у PDF).
    Береться з SITE_URL → https://{MAIN_DOMAIN} → 'http://localhost'.
    """
    site_url = getattr(settings, 'SITE_URL', '').rstrip('/')
    if site_url:
        return site_url
    main_domain = getattr(settings, 'MAIN_DOMAIN', '')
    if main_domain:
        return f'https://{main_domain}'
    return 'http://localhost'


def _esc(text):
    """Екранує текст користувача для parse_mode='HTML'.

    Без цього повідомлення з '<' («темп <39», «1<2») Telegram відхиляє з
    "can't parse entities" — воно просто не доходить до клієнта.
    """
    return html.escape(str(text or ''), quote=False)


def route_hint(org) -> str:
    """Хвіст «як нас знайти» до підтвердження запису.

    Запит Каті 29.09.2026: разом із записом людина має одразу отримати відео
    з дорогою — клініку важко знайти з першого разу. Джерело — поле клініки
    `route_video_url`, а не константа: CRM багатотенантна. Поле порожнє —
    повертаємо порожній рядок, тобто нічого не змінюється.
    """
    url = (getattr(org, 'route_video_url', '') or '').strip() if org else ''
    if not url:
        return ''
    address = (getattr(org, 'address', '') or '').strip()
    parts = ['\n\n📍 <b>Як нас знайти</b>']
    if address:
        parts.append(_esc(address))
    parts.append(f'Коротке відео з дорогою: {_esc(url)}')
    return '\n'.join(parts)


def _reply_parameters(reply_to_message_id):
    """Bot API reply_parameters: відповідь цитатою на повідомлення в цьому ж чаті.
    allow_sending_without_reply — якщо клієнт оригінал уже стер, повідомлення однаково піде, просто без цитати."""
    return {'message_id': int(reply_to_message_id), 'allow_sending_without_reply': True}


def _send_tg(chat_id, text, reply_markup=None, org=None, reply_to_message_id=None):
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'}
    if reply_markup:
        payload['reply_markup'] = reply_markup
    if reply_to_message_id:
        payload['reply_parameters'] = _reply_parameters(reply_to_message_id)
    resp = requests.post(url, json=payload, timeout=10)
    return resp.json()


def _edit_tg(chat_id, message_id, text, org=None):
    """Редагує текст раніше надісланого нами повідомлення (Bot API editMessageText)."""
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/editMessageText"
    payload = {'chat_id': chat_id, 'message_id': message_id, 'text': text, 'parse_mode': 'HTML'}
    resp = requests.post(url, json=payload, timeout=10)
    return resp.json()


def _edit_tg_caption(chat_id, message_id, caption, org=None):
    """Редагує підпис медіа-повідомлення (editMessageCaption)."""
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/editMessageCaption"
    payload = {'chat_id': chat_id, 'message_id': message_id, 'caption': caption, 'parse_mode': 'HTML'}
    resp = requests.post(url, json=payload, timeout=10)
    return resp.json()


def _delete_tg(chat_id, message_id, org=None):
    """Видаляє раніше надіслане нами повідомлення (deleteMessage). Telegram блокує
    видалення старших за 48 год — тоді result.ok == False."""
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/deleteMessage"
    payload = {'chat_id': chat_id, 'message_id': message_id}
    resp = requests.post(url, json=payload, timeout=10)
    return resp.json()


def _fetch_avatar_file_id(tg_user_id, org=None):
    """Повертає file_id аватарки юзера або '' якщо немає."""
    token = _get_token(org)
    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{token}/getUserProfilePhotos",
            params={'user_id': tg_user_id, 'limit': 1},
            timeout=10,
        ).json()
        photos = resp.get('result', {}).get('photos', [])
        if photos:
            return photos[0][0]['file_id']  # найменший розмір (~160px), достатньо для аватарки
    except Exception:
        pass
    return ''


def _download_tg_file(file_id, org=None):
    """Завантажує файл з Telegram і повертає (ContentFile, filename) або (None, None)."""
    token = _get_token(org)
    try:
        info = requests.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={'file_id': file_id},
            timeout=10,
        ).json()
        if not info.get('ok'):
            return None, None
        file_path = info['result']['file_path']
        ext = file_path.rsplit('.', 1)[-1] if '.' in file_path else 'jpg'
        declared = (info['result'].get('file_size') or 0)
        if declared > MAX_FILE_BYTES:
            return None, None
        # Потоково, з жорстким лімітом байтів: заявлений file_size не довіряємо.
        with requests.get(
            f"https://api.telegram.org/file/bot{token}/{file_path}",
            timeout=30,
            stream=True,
        ) as resp:
            if not resp.ok:
                return None, None
            buf = bytearray()
            for chunk in resp.iter_content(65536):
                buf.extend(chunk)
                if len(buf) > MAX_FILE_BYTES:
                    return None, None
        return ContentFile(bytes(buf)), f'{uuid.uuid4().hex}.{ext}'
    except Exception:
        return None, None


def _send_tg_photo(chat_id, photo_path, caption='', org=None):
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        with open(photo_path, 'rb') as f:
            resp = requests.post(
                url,
                data={'chat_id': chat_id, 'caption': caption, 'parse_mode': 'HTML'},
                files={'photo': f},
                timeout=30,
            )
        return resp.json()
    except Exception:
        return {'ok': False}


def _inline_keyboard(rows):
    """rows — список [(text, callback_data), ...]"""
    return {
        'inline_keyboard': [[{'text': t, 'callback_data': d}] for t, d in rows]
    }


def _main_menu_keyboard():
    return {
        'keyboard': [MENU_BUTTONS[:2], MENU_BUTTONS[2:4], MENU_BUTTONS[4:6], MENU_BUTTONS[6:8], MENU_BUTTONS[8:]],
        'resize_keyboard': True,
        'persistent': True,
    }


def _remove_keyboard():
    return {'remove_keyboard': True}


def _request_contact_keyboard(button_text='📱 Поділитися номером'):
    """ReplyKeyboard з єдиною кнопкою request_contact — TG сам віддасть номер користувача."""
    return {
        'keyboard': [[{'text': button_text, 'request_contact': True}]],
        'resize_keyboard': True,
        'one_time_keyboard': True,
    }


def _send_tg_document(chat_id, pdf_bytes, filename, caption='', org=None):
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    resp = requests.post(
        url,
        data={'chat_id': chat_id, 'caption': caption, 'parse_mode': 'HTML'},
        files={'document': (filename, io.BytesIO(pdf_bytes), 'application/pdf')},
        timeout=30,
    )
    return resp.json()


def _upload_data(chat_id, caption, reply_to_message_id, **extra):
    """Поля multipart-запиту відправки файлу; reply_parameters тут — JSON-рядком, як вимагає Bot API."""
    data = {'chat_id': chat_id, 'caption': caption, **extra}
    if reply_to_message_id:
        data['reply_parameters'] = json.dumps(_reply_parameters(reply_to_message_id))
    return data


def _send_tg_photo_upload(chat_id, file_bytes, filename, caption='', org=None, reply_to_message_id=None):
    """Відправити фото з bytes (завантажений файл від користувача)."""
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        resp = requests.post(
            url,
            data=_upload_data(chat_id, caption, reply_to_message_id),
            files={'photo': (filename, io.BytesIO(file_bytes))},
            timeout=30,
        )
        return resp.json()
    except Exception:
        return {'ok': False}


def _send_tg_document_upload(chat_id, file_bytes, filename, content_type='application/octet-stream', caption='', org=None,
                             reply_to_message_id=None):
    """Відправити файл-документ з bytes."""
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    try:
        resp = requests.post(
            url,
            data=_upload_data(chat_id, caption, reply_to_message_id),
            files={'document': (filename, io.BytesIO(file_bytes), content_type)},
            timeout=60,
        )
        return resp.json()
    except Exception:
        return {'ok': False}


def _send_tg_video_upload(chat_id, file_bytes, filename, caption='', org=None, reply_to_message_id=None):
    """Відправити відео з bytes (програється inline в Telegram)."""
    token = _get_token(org)
    url = f"https://api.telegram.org/bot{token}/sendVideo"
    try:
        resp = requests.post(
            url,
            data=_upload_data(chat_id, caption, reply_to_message_id, supports_streaming=True),
            files={'video': (filename, io.BytesIO(file_bytes))},
            timeout=120,
        )
        return resp.json()
    except Exception:
        return {'ok': False}


def _generate_pdf(html_string, base_url):
    from weasyprint import HTML
    return HTML(string=html_string, base_url=base_url, url_fetcher=bezpechnyi_fetcher).write_pdf()


# ── Webhook від Telegram ─────────────────────────────────────────────────────

@csrf_exempt
def webhook(request, org_slug):
    if request.method != 'POST':
        return HttpResponse('ok')

    from apps.clinic.models import Organization
    from apps.clinic.tenant import set_current_org, clear_current_org
    try:
        org = Organization.objects.get(slug=org_slug, is_active=True)
    except Organization.DoesNotExist:
        return HttpResponse('unknown org', status=404)

    # Перевірка підпису Telegram (X-Telegram-Bot-Api-Secret-Token).
    # Без секрету — відмова: адресу видно з публічного коду, і без підпису будь-хто підкидав би
    # підроблені оновлення. Секрет створює set_webhook разом із реєстрацією вебхука в Telegram.
    if not org.webhook_secret:
        logger.warning('webhook: org %s has no webhook_secret — rejected, register webhook in settings', org_slug)
        return HttpResponse('forbidden', status=403)
    incoming = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    if not hmac.compare_digest(incoming.encode(), org.webhook_secret.encode()):
        return HttpResponse('forbidden', status=403)

    try:
        data = json.loads(request.body)
    except Exception:
        return HttpResponse('bad json', status=400)

    # Виставляємо thread-local org щоб OrgManager (fail-closed) працював у всіх
    # subsequent ORM запитах усередині webhook'а. Public endpoint без middleware-auth,
    # тому request.organization тут не виставляється автоматично.
    set_current_org(org)
    request.organization = org
    try:
        return _webhook_process(request, org, data)
    finally:
        clear_current_org()


def _webhook_process(request, org, data):
    """Розпаковано з webhook() щоб обернути set/clear_current_org через try/finally."""

    # ── Обробка натискання inline кнопок (вибір тварини) ────────────────────
    callback = data.get('callback_query')
    if callback:
        _handle_callback(callback, org=org)
        return HttpResponse('ok')

    message = data.get('message') or data.get('edited_message')
    if not message:
        return HttpResponse('ok')

    from_user = message.get('from', {})
    tg_user_id = from_user.get('id')
    text = message.get('text', '').strip()
    photo = message.get('photo')        # список PhotoSize, останній — найбільший
    document = message.get('document')  # файл (зображення, PDF, інше)
    voice = message.get('voice')        # голосове повідомлення (.ogg)
    video = message.get('video')        # відео
    animation = message.get('animation')  # GIF / mp4 без звуку
    video_note = message.get('video_note')  # круглі відео
    audio = message.get('audio')        # музика з метаданими
    sticker = message.get('sticker')    # стікер
    contact = message.get('contact')    # контакт
    location = message.get('location')  # геолокація {latitude, longitude}
    caption = message.get('caption', '').strip()
    bot_replied = False  # бот уже відповів на це повідомлення — нічна автовідповідь не потрібна

    has_media = bool(
        photo or document or voice or video or animation
        or video_note or audio or sticker or contact or location
    )
    if not tg_user_id or (not text and not has_media):
        return HttpResponse('ok')

    # Атомарний get_or_create + update щоб уникнути LOST UPDATE при паралельних webhook'ах.
    with transaction.atomic():
        chat, created = TelegramChat.objects.get_or_create(
            tg_user_id=tg_user_id,
            organization=org,
            defaults={
                'tg_username': from_user.get('username', ''),
                'tg_first_name': from_user.get('first_name', ''),
                'tg_last_name': from_user.get('last_name', ''),
            }
        )
        # оновити ім'я якщо змінилось — лише ці поля, без перезапису client/is_staff/etc.
        chat.tg_username = from_user.get('username', '')
        chat.tg_first_name = from_user.get('first_name', '')
        chat.tg_last_name = from_user.get('last_name', '')
        chat.last_message_at = timezone.now()
        update_fields = ['tg_username', 'tg_first_name', 'tg_last_name', 'last_message_at']
        if not chat.avatar_file_id:
            chat.avatar_file_id = _fetch_avatar_file_id(tg_user_id, org=org)
            update_fields.append('avatar_file_id')
        chat.save(update_fields=update_fields)

    # Staff reply на ForceReply-промпт → пересилаємо текст клієнту і виходимо.
    reply_to = message.get('reply_to_message') or {}
    if chat.is_staff and reply_to.get('message_id'):
        if _handle_staff_quickreply_message(chat, text, reply_to.get('message_id')):
            return HttpResponse('ok')

    incoming_msg_id = message.get('message_id')
    is_edited = bool(data.get('edited_message'))

    # Dedup для edited_message — оновити text замість дубля.
    if is_edited and incoming_msg_id:
        existing = TelegramMessage.objects.filter(
            chat=chat, tg_message_id=incoming_msg_id,
        ).first()
        if existing:
            existing.text = text or caption or existing.text
            existing.save(update_fields=['text'])
            return HttpResponse('ok')

    # Dedup для звичайних повідомлень — TG retry'ить webhook при timeout/5xx.
    # UniqueConstraint(chat, tg_message_id) тепер на DB рівні — це додатковий
    # короткий шлях для swift повернення 200 без зайвої роботи.
    if incoming_msg_id and not is_edited:
        if TelegramMessage.objects.filter(
            chat=chat, tg_message_id=incoming_msg_id,
        ).exists():
            return HttpResponse('ok')

    if photo:
        file_id = photo[-1]['file_id']
        content_file, filename = _download_tg_file(file_id, org=chat.organization)
        msg = TelegramMessage(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=caption,
            media_type='photo',
            tg_message_id=incoming_msg_id,
        )
        if content_file:
            msg.media_file.save(filename, content_file, save=False)
        msg.save()

    elif document:
        file_id = document['file_id']
        orig_name = document.get('file_name', '')
        mime = document.get('mime_type', '')
        if mime.startswith('image/'):
            mtype = 'image'
        elif mime == 'application/pdf':
            mtype = 'pdf'
        else:
            mtype = 'document'
        content_file, filename = _download_tg_file(file_id, org=chat.organization)
        msg = TelegramMessage(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=caption,
            media_type=mtype,
            media_filename=orig_name,
            tg_message_id=incoming_msg_id,
        )
        if content_file:
            # Зберігаємо під UUID-іменем — orig_name user-controlled і не довіряємо йому.
            # Оригінальне ім'я вже збережено в media_filename для відображення.
            ext = orig_name.rsplit('.', 1)[-1].lower() if orig_name and '.' in orig_name else filename.rsplit('.', 1)[-1]
            save_as = f'{uuid.uuid4().hex}.{ext}' if ext else uuid.uuid4().hex
            msg.media_file.save(save_as, content_file, save=False)
        msg.save()

    elif video:
        file_id = video['file_id']
        orig_name = video.get('file_name', '')
        duration = video.get('duration', 0)
        content_file, filename = _download_tg_file(file_id, org=chat.organization)
        msg = TelegramMessage(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=caption,
            media_type='video',
            media_filename=orig_name or filename,
            tg_message_id=incoming_msg_id,
        )
        if content_file:
            ext = (orig_name or filename).rsplit('.', 1)[-1].lower() if '.' in (orig_name or filename) else 'mp4'
            save_as = f'{uuid.uuid4().hex}.{ext}'
            msg.media_file.save(save_as, content_file, save=False)
        msg.save()

    elif animation:
        # GIF / mp4 без звуку — handle як video.
        file_id = animation['file_id']
        orig_name = animation.get('file_name', '')
        content_file, filename = _download_tg_file(file_id, org=chat.organization)
        msg = TelegramMessage(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=caption,
            media_type='video',
            media_filename=orig_name or filename or 'animation.mp4',
            tg_message_id=incoming_msg_id,
        )
        if content_file:
            ext = (orig_name or filename).rsplit('.', 1)[-1].lower() if '.' in (orig_name or filename) else 'mp4'
            save_as = f'{uuid.uuid4().hex}.{ext}'
            msg.media_file.save(save_as, content_file, save=False)
        msg.save()

    elif video_note:
        # Круглі відео — handle як video.
        file_id = video_note['file_id']
        content_file, filename = _download_tg_file(file_id, org=chat.organization)
        msg = TelegramMessage(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text='',
            media_type='video',
            media_filename=filename or 'video_note.mp4',
            tg_message_id=incoming_msg_id,
        )
        if content_file:
            ext = filename.rsplit('.', 1)[-1].lower() if filename and '.' in filename else 'mp4'
            save_as = f'{uuid.uuid4().hex}.{ext}'
            msg.media_file.save(save_as, content_file, save=False)
        msg.save()

    elif audio:
        # Музика — handle як document з audio.mp3 fallback.
        file_id = audio['file_id']
        orig_name = audio.get('file_name') or audio.get('title') or 'audio.mp3'
        content_file, filename = _download_tg_file(file_id, org=chat.organization)
        msg = TelegramMessage(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=caption,
            media_type='document',
            media_filename=orig_name,
            tg_message_id=incoming_msg_id,
        )
        if content_file:
            ext = (orig_name or filename).rsplit('.', 1)[-1].lower() if '.' in (orig_name or filename) else 'mp3'
            save_as = f'{uuid.uuid4().hex}.{ext}'
            msg.media_file.save(save_as, content_file, save=False)
        msg.save()

    elif sticker:
        # Стікер — emoji preview або '[анім стікер]'. Файл не зберігаємо (.webp/.tgs/.webm).
        if sticker.get('is_animated') or sticker.get('is_video'):
            sticker_text = '[анім стікер]'
        else:
            sticker_text = sticker.get('emoji') or '🎯'
        TelegramMessage.objects.create(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=sticker_text,
            media_type='sticker',
            tg_message_id=incoming_msg_id,
        )

    elif contact:
        # Контакт — phone first_name last_name.
        phone = contact.get('phone_number', '')
        first = contact.get('first_name', '')
        last = contact.get('last_name', '')
        contact_text = f'{phone} {first} {last}'.strip()
        TelegramMessage.objects.create(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=contact_text,
            media_type='contact',
            tg_message_id=incoming_msg_id,
        )
        # Якщо чат у онбордингу на кроці ask_contact — підхоплюємо номер і ведемо далі.
        # Лише СВІЙ контакт (contact.user_id == from.id): чужу візитку не приймаємо —
        # інакше номер чужого клієнта прив'язував би чат до його картки (Ревізор 04.12, №973).
        if (chat.onboarding_state or {}).get('step') == 'ask_contact':
            if contact.get('user_id') != tg_user_id:
                reply_text, reply_markup = (
                    'Це не ваш номер. Натисніть кнопку «📱 Поділитися номером» нижче — '
                    'вона надішле саме ваш номер.',
                    _request_contact_keyboard(),
                )
            else:
                reply_text, reply_markup = _onboarding_handle_contact(chat, contact)
            _send_tg(tg_user_id, reply_text, reply_markup, org=chat.organization)
            TelegramMessage.objects.create(
                chat=chat,
                direction=TelegramMessage.Direction.OUT,
                text=reply_text,
                is_read=True,
            )

    elif voice:
        file_id = voice['file_id']
        duration = voice.get('duration', 0)
        content_file, filename = _download_tg_file(file_id, org=chat.organization)
        msg = TelegramMessage(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text='',  # тривалість тримаємо у filename, щоб не показувати у preview як текст
            media_type='voice',
            media_filename=f'voice-{duration}s.ogg',
            tg_message_id=incoming_msg_id,
        )
        if content_file:
            msg.media_file.save(filename, content_file, save=False)
        msg.save()

    elif location:
        lat = location.get('latitude')
        lon = location.get('longitude')
        # XSS guard: text йде у Google Maps URL. Зберігаємо тільки якщо це pure float pair.
        try:
            safe_text = f'{float(lat)},{float(lon)}'
        except (TypeError, ValueError):
            safe_text = ''
        TelegramMessage.objects.create(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=safe_text,
            media_type='location',
            tg_message_id=incoming_msg_id,
        )

    elif text:
        TelegramMessage.objects.create(
            chat=chat,
            direction=TelegramMessage.Direction.IN,
            text=text,
            tg_message_id=incoming_msg_id,
        )
        reply = _handle_command(chat, text, from_user)
        if reply:
            reply_text, reply_markup = reply
            bot_replied = True
            _send_tg(tg_user_id, reply_text, reply_markup, org=chat.organization)
            TelegramMessage.objects.create(
                chat=chat,
                direction=TelegramMessage.Direction.OUT,
                text=reply_text,
                is_read=True,
            )

    else:
        # poll / dice / venue / game / etc — silent log і відповідаємо ok щоб TG не retry-ав.
        logger.warning(
            'webhook: unhandled message types in org=%s chat=%s message_keys=%s',
            org.slug, chat.pk, sorted(message.keys()),
        )

    # Клієнт відповів у Telegram на конкретне повідомлення — у CRM над ним буде цитата.
    if reply_to.get('message_id') and incoming_msg_id:
        try:
            _link_incoming_reply(chat, incoming_msg_id, reply_to, message.get('quote'))
        except Exception as exc:
            logger.warning('webhook: reply link failed chat=%s msg=%s: %s', chat.pk, incoming_msg_id, exc)

    # Нотифікація staff про нове повідомлення — від верифікованих і неверифікованих.
    # Ігноруємо натискання меню-кнопок і команди (/start тощо) — це UI-шум, не повідомлення.
    if not chat.is_staff:
        is_menu_press = text in MENU_BUTTONS or text.startswith('/')
        if has_media or not is_menu_press:
            # неробочий час (Олег 19.11.2026): клієнту — «опрацюємо у робочий час» одразу, персоналу — зранку
            if not bot_replied:
                try:
                    from . import quiet
                    quiet.maybe_autoreply(chat)
                except Exception as exc:
                    logger.warning('quiet autoreply failed chat=%s: %s', chat.pk, exc)
            try:
                from .broadcast_tasks import notify_staff_new_message_task
                notify_staff_new_message_task.delay(chat.pk, text or caption or '[медіа]')
            except Exception as exc:
                # Якщо Celery недоступний — пишемо у лог і не блокуємо webhook.
                logger.warning('notify_staff_new_message dispatch failed: %s', exc)

    return HttpResponse('ok')


_TG_MEDIA_QUOTE_KEYS = (
    ('photo', 'photo'), ('video', 'video'), ('animation', 'video'), ('video_note', 'video'), ('voice', 'voice'),
    ('audio', 'document'), ('document', 'document'), ('sticker', 'sticker'), ('contact', 'contact'),
    ('location', 'location'),
)


def _link_incoming_reply(chat, tg_message_id, reply_to_message, quote=None):
    """Повідомлення клієнта, що є відповіддю: звʼязати з оригіналом у цьому ж чаті й зберегти знімок цитати.

    Оригінал шукаємо за tg_message_id. Автовідповідей бота в CRM без tg_message_id нема — тоді цитату
    беремо з самого Telegram (reply_to_message). quote — клієнт процитував лише шматок: показуємо його."""
    from apps.tg.models import MEDIA_QUOTE_LABELS, QUOTE_MAX
    target = TelegramMessage.objects.filter(
        chat=chat, tg_message_id=reply_to_message.get('message_id'),
    ).first()
    part = ' '.join(((quote or {}).get('text') or '').split())[:QUOTE_MAX]
    if target:
        ours = target.direction == TelegramMessage.Direction.OUT
        text = part or target.quote_text
    else:
        ours = bool((reply_to_message.get('from') or {}).get('is_bot'))
        text = part or ' '.join((reply_to_message.get('text') or reply_to_message.get('caption') or '').split())[:QUOTE_MAX]
        if not text:
            kind = next((mt for key, mt in _TG_MEDIA_QUOTE_KEYS if reply_to_message.get(key)), '')
            text = MEDIA_QUOTE_LABELS.get(kind, '…')
    TelegramMessage.objects.filter(
        chat=chat, tg_message_id=tg_message_id, direction=TelegramMessage.Direction.IN,
    ).update(reply_to=target, reply_quote={'ours': ours, 'text': text})


def _notify_staff_new_message(chat, preview_text):
    """Надсилає staff-чатам з receive_messages=True сповіщення про нове повідомлення."""
    try:
        staff_chats = TelegramChat.objects.filter(
            organization=chat.organization,
            is_staff=True,
            receive_messages=True,
        ).exclude(tg_user_id=chat.tg_user_id)

        if not staff_chats.exists():
            return

        if chat.client:
            client_name = str(chat.client)
        else:
            client_name = f'{chat.display_name} (неверифікований)'
        preview = (preview_text or '')[:150]
        text = (
            f'💬 <b>Нове повідомлення</b>\n\n'
            f'Від: <b>{_esc(client_name)}</b>\n'
            f'{_esc(preview)}'
        )
        reply_markup = {
            'inline_keyboard': [[
                {'text': '✍️ Швидка відповідь', 'callback_data': f'quickreply:{chat.pk}'}
            ]]
        }
        for sc in staff_chats:
            _send_tg(sc.tg_user_id, text, reply_markup=reply_markup, org=chat.organization)
    except Exception:
        pass  # не крешити webhook через нотифікацію


def _handle_quickreply_start(staff_tg_user_id, target_chat_pk, org):
    """Staff натиснув '✍️ Швидка відповідь'. Шлемо йому ForceReply-промпт
    і запамʼятовуємо mapping prompt_message_id → target_chat."""
    try:
        staff_chat = TelegramChat.objects.get(
            tg_user_id=staff_tg_user_id,
            organization=org,
            is_staff=True,
        )
    except TelegramChat.DoesNotExist:
        return

    try:
        target = TelegramChat.objects.get(pk=target_chat_pk, organization=org)
    except TelegramChat.DoesNotExist:
        _send_tg(staff_tg_user_id, '⚠️ Чат клієнта не знайдено.', org=org)
        return

    target_name = str(target.client) if target.client else target.display_name
    prompt_text = (
        f'✍️ <b>Відповідь для {target_name}</b>\n\n'
        f'Напишіть повідомлення — воно буде надіслано клієнту від імені клініки.\n'
        f'<i>Щоб скасувати — просто не відповідайте на це повідомлення.</i>'
    )
    force_reply = {
        'force_reply': True,
        'input_field_placeholder': f'Відповідь для {target_name[:40]}',
    }
    resp = _send_tg(staff_tg_user_id, prompt_text, reply_markup=force_reply, org=org)
    prompt_message_id = resp.get('result', {}).get('message_id') if resp.get('ok') else None
    if not prompt_message_id:
        return

    QuickReplyPrompt.objects.create(
        staff_chat=staff_chat,
        target_chat=target,
        prompt_message_id=prompt_message_id,
    )


def _handle_staff_quickreply_message(staff_chat, text, reply_to_message_id):
    """Staff відповів на ForceReply-промпт. Знаходимо mapping, пересилаємо текст
    клієнту, зберігаємо як OUT, консумимо prompt. Повертає True якщо обробили."""
    from datetime import timedelta
    ttl_cutoff = timezone.now() - timedelta(hours=1)
    try:
        prompt = QuickReplyPrompt.objects.select_related('target_chat').get(
            staff_chat=staff_chat,
            prompt_message_id=reply_to_message_id,
            used_at__isnull=True,
            created_at__gte=ttl_cutoff,
        )
    except QuickReplyPrompt.DoesNotExist:
        return False

    target = prompt.target_chat
    if not text:
        _send_tg(staff_chat.tg_user_id, '⚠️ Швидка відповідь підтримує лише текст.', org=target.organization)
        prompt.used_at = timezone.now()
        prompt.save(update_fields=['used_at'])
        return True

    resp = _send_tg(target.tg_user_id, _esc(text), org=target.organization)
    if resp.get('ok'):
        TelegramMessage.objects.create(
            chat=target,
            direction=TelegramMessage.Direction.OUT,
            text=text,
            is_read=True,
        )
        target.last_message_at = timezone.now()
        target.save(update_fields=['last_message_at'])
        _send_tg(
            staff_chat.tg_user_id,
            f'✅ Надіслано клієнту <b>{_esc(target.client if target.client else target.display_name)}</b>.',
            org=target.organization,
        )
    else:
        err = resp.get('description', 'невідома помилка')
        _send_tg(
            staff_chat.tg_user_id,
            f'⚠️ Не вдалось надіслати: {_esc(err)}',
            org=target.organization,
        )

    prompt.used_at = timezone.now()
    prompt.save(update_fields=['used_at'])
    return True


def _handle_command(chat, text, from_user):
    """Повертає (text, reply_markup) або None якщо відповідати не треба."""
    is_verified = chat.client is not None

    # Онбординг має пріоритет: поки чат у активному стейті — інші команди ігноруємо,
    # окрім /start (щоб юзер міг вибратися).
    if (chat.onboarding_state or {}).get('step') and text != '/start':
        onb = _onboarding_handle_text(chat, text)
        if onb is not None:
            return onb

    # /start
    if text == '/start':
        name = from_user.get('first_name', '').strip()
        greeting = f'Привіт{", " + name if name else ""}! 👋\n\n'
        if is_verified:
            msg = (
                greeting
                + f'Раді бачити вас у {chat.organization.name if chat.organization else "нашій клініці"}! 🐾\n\n'
                + 'Оберіть потрібний розділ у меню нижче.'
            )
            return msg, _main_menu_keyboard()
        else:
            msg = (
                greeting
                + f'Це {chat.organization.name if chat.organization else "ветеринарна клініка"}.\n\n'
                + 'Розкажіть, будь ласка, з чим прийдете — вкажіть кличку і вид улюбленця. '
                + 'Підберу зручний час і запишу вас. 🐾'
            )
            return msg, _remove_keyboard()

    # Меню доступне лише верифікованим. Незнайомця далі веде автодіалог: сам
    # пропонує запис, проводить анкету і показує вільний час — щоб звернення
    # не висіло без відповіді, поки хтось із персоналу його помітить.
    if not is_verified:
        from . import autodialog
        if autodialog.should_engage(chat, text):
            return autodialog.handle_message(chat, text)
        return None

    if text == '🐾 Мої тварини':
        return _cmd_my_pets(chat)

    if text == '📋 Паспорт':
        return _pet_picker(chat, 'passport')

    if text == '🎫 Знижка':
        return _cmd_my_discount(chat)

    if text == '📅 Мої записи':
        return _cmd_my_appointments(chat)

    if text == '📞 Контакти':
        org = chat.organization
        parts = [org.name if org else 'Клініка']
        if org and org.address:
            parts.append(f'📍 {org.address}')
        if org and org.phone:
            parts.append(f'📞 {org.phone}')
        if org and org.work_hours:
            parts.append(f'🕐 {org.work_hours}')
        parts.append('🚨 У термінових випадках телефонуйте у будь-який час — ми відповімо.')
        return '\n'.join(parts), _main_menu_keyboard()

    if text == '🔬 Аналізи':
        return _pet_picker(chat, 'analyses')

    if text == '💊 Назначення':
        return _pet_picker(chat, 'treatment')

    if text == '📄 Рахунки':
        return _cmd_invoices_list(chat)

    if text == '📅 Записатись':
        return _cmd_book_appointment(chat)

    return None


def _pet_picker(chat, action):
    """Якщо одна тварина — одразу відповідь. Якщо кілька — inline вибір."""
    patients = list(chat.client.patients.filter(is_archived=False))
    if not patients:
        return 'У вас поки немає зареєстрованих тварин 🐾', _main_menu_keyboard()
    if len(patients) == 1:
        return _pet_action(chat, patients[0], action)
    labels = {'analyses': 'аналізи', 'treatment': 'назначення', 'passport': 'паспорт'}
    label = labels.get(action, action)
    markup = _inline_keyboard([
        (p.name, f'{action}:{p.pk}') for p in patients
    ])
    return f'Для якої тварини показати {label}?', markup


def _pet_action(chat, patient, action):
    if action == 'analyses':
        return _cmd_analyses_for_pet(chat, patient)
    if action == 'treatment':
        return _cmd_treatment_for_pet(chat, patient)
    if action == 'passport':
        return _cmd_passport_for_pet(chat, patient)
    return 'Невідома дія', _main_menu_keyboard()


def _cmd_analyses_for_pet(chat, patient):
    """П'ять найсвіжіших аналізів: бланки з CRM (біохімія, ЗАК, сеча… — той самий PDF, що «Відправити в Telegram») і фото
    аналізів; старіші йдуть першими, щоб найсвіжіший лишився внизу чату. До 10.12 кнопка бачила лише фото, і власниця
    Шелдона, якій уже надіслали біохімію й ЗАК, отримала «Аналізів поки немає» (Катя 10.12: «щоб протоколи відправлялись»)."""
    labs = [('lab', lab.date, lab.created_at, lab) for lab in patient.lab_results.order_by('-date', '-pk')[:5]]
    photos = [('photo', a.date, a.created_at, a) for a in patient.analyses.order_by('-date', '-pk')[:5]]
    items = sorted(labs + photos, key=lambda it: (it[1], it[2]))[-5:]
    if not items:
        return f'Аналізів для {patient.name} поки немає 🔬', _main_menu_keyboard()
    tg_id, org = chat.tg_user_id, chat.organization
    sent = 0
    for kind, _date, _created, item in items:
        if kind == 'lab':
            name, ok = item.display_title, _send_lab_to_chat(chat, patient, item)
        else:
            caption = f'🔬 {html.escape(item.title)}\n📅 {item.date:%d.%m.%Y}'
            if item.notes:
                caption += f'\n📝 {html.escape(item.notes)}'
            name = item.title
            ok = _send_tg_photo(tg_id, str(settings.MEDIA_ROOT / item.image.name), caption, org=org).get('ok')
        if ok:
            sent += 1
        else:
            _send_tg(tg_id, f'⚠️ Не вдалось надіслати: {html.escape(name)}', org=org)
    if not sent:
        return f'⚠️ Не вдалось надіслати аналізи для {patient.name}. Напишіть нам — надішлемо вручну.', _main_menu_keyboard()
    return f'Надіслано {sent} аналіз(и) для {patient.name}', _main_menu_keyboard()


def _send_lab_to_chat(chat, patient, lab):
    """Бланк аналізу PDF-кою в чат клієнта; у чаті CRM лягає «[PDF] …», як при ручній відправці (send_lab_pdf)."""
    from apps.clients.views_lab import lab_pdf_bytes
    caption = f'{lab.display_title} · {patient.name} · {lab.date:%d.%m.%Y}'
    try:
        pdf_bytes = lab_pdf_bytes(lab, chat.organization, _get_base_url())
        result = _send_tg_document(chat.tg_user_id, pdf_bytes, f'analiz-{patient.name}-{lab.date:%d%m%Y}.pdf',
                                   html.escape(f'🔬 {caption}'), org=chat.organization)
    except Exception:
        logger.exception('Бланк аналізу %s ботом не пішов', lab.pk)
        return False
    if not result.get('ok'):
        logger.warning('Бланк аналізу %s ботом не пішов: %s', lab.pk, result.get('description'))
        return False
    TelegramMessage.objects.create(
        chat=chat, direction=TelegramMessage.Direction.OUT, text=f'[PDF] {caption}',
        tg_message_id=result.get('result', {}).get('message_id'), is_read=True,
    )
    return True


def _cmd_treatment_for_pet(chat, patient):
    visits = list(patient.visits.exclude(treatment='').order_by('-date')[:5])
    if not visits:
        return (
            f'Записів про лікування для {patient.name} поки немає 💊',
            _main_menu_keyboard(),
        )
    if len(visits) == 1:
        return _send_visit_pdf(chat, patient, visits[0])

    markup = _inline_keyboard([
        (
            f'📅 {v.date:%d.%m.%Y}' + (f' · {v.diagnosis[:30]}…' if len(v.diagnosis) > 30 else (f' · {v.diagnosis}' if v.diagnosis else '')),
            f'visit:{v.pk}',
        )
        for v in visits
    ])
    return f'Оберіть прийом для {patient.name}:', markup


def _send_visit_pdf(chat, patient, visit):
    try:
        from django.template.loader import render_to_string
        html = render_to_string('clients/visit_pdf.html', {
            'visit': visit, 'patient': patient, 'clinic': chat.organization,
        })
        pdf_bytes = _generate_pdf(html, _get_base_url())
        filename = f'treatment-{patient.name}-{visit.date:%d%m%Y}.pdf'
        caption = f'💊 Назначення · {patient.name} · {visit.date:%d.%m.%Y}'
        result = _send_tg_document(chat.tg_user_id, pdf_bytes, filename, caption, org=chat.organization)
        if result.get('ok'):
            return f'Протокол прийому {visit.date:%d.%m.%Y} для {patient.name} надіслано 💊', _main_menu_keyboard()
        return f'⚠️ Помилка надсилання PDF: {result.get("description", "")}', _main_menu_keyboard()
    except Exception as e:
        return f'⚠️ Не вдалось згенерувати PDF: {e}', _main_menu_keyboard()


def _cmd_invoices_list(chat):
    """Показує список рахунків клієнта як inline кнопки."""
    from apps.billing.models import Invoice
    invoices = (
        Invoice.objects
        .filter(client=chat.client)
        .exclude(status='cancelled')
        .order_by('-created_at')[:10]
    )
    if not invoices:
        return 'Рахунків поки немає 📄', _main_menu_keyboard()

    text = '📄 <b>Ваші рахунки:</b>\n\nОберіть рахунок для завантаження PDF:'
    buttons = []
    for inv in invoices:
        label = f'#{inv.pk} · {inv.total} ₴ · {inv.created_at:%d.%m.%Y}'
        if inv.status == 'paid':
            label = '✅ ' + label
        buttons.append([{'text': label, 'callback_data': f'invoice_pdf:{inv.pk}'}])

    keyboard = {'inline_keyboard': buttons}
    return text, keyboard


def _cmd_send_invoice_pdf(chat, invoice_id):
    """Надсилає PDF конкретного рахунку."""
    from apps.billing.models import Invoice
    try:
        invoice = Invoice.objects.prefetch_related('lines').get(pk=invoice_id, client=chat.client)
    except Invoice.DoesNotExist:
        _send_tg(chat.tg_user_id, 'Рахунок не знайдено.', _main_menu_keyboard(), org=chat.organization)
        return
    try:
        from django.template.loader import render_to_string
        lines = invoice.lines.select_related('service', 'product').all()
        html = render_to_string('billing/pdf.html', {
            'invoice': invoice, 'lines': lines, 'clinic': chat.organization,
        })
        pdf_bytes = _generate_pdf(html, _get_base_url())
        filename = f'invoice-{invoice.pk}.pdf'
        caption = f'📄 Рахунок #{invoice.pk} · {invoice.total} ₴ · {invoice.created_at:%d.%m.%Y}'
        _send_tg_document(chat.tg_user_id, pdf_bytes, filename, caption, org=chat.organization)
    except Exception as e:
        _send_tg(chat.tg_user_id, f'⚠️ Помилка: {e}', _main_menu_keyboard(), org=chat.organization)


def _cmd_my_pets(chat):
    patients = chat.client.patients.filter(is_archived=False)
    if not patients.exists():
        return 'У вас поки немає зареєстрованих тварин 🐾', _main_menu_keyboard()

    lines = ['🐾 <b>Ваші тварини:</b>\n']
    for p in patients:
        line = f'• <b>{p.name}</b> ({p.get_species_display()})'
        if p.breed:
            line += f', <i>{p.breed}</i>'
        lines.append(line)
    return '\n'.join(lines), _main_menu_keyboard()


def _cmd_my_appointments(chat):
    from django.utils import timezone
    from apps.appointments.models import Appointment

    upcoming = (
        Appointment.objects
        .filter(
            client=chat.client,
            starts_at__gte=timezone.now(),
            status__in=[Appointment.Status.SCHEDULED, Appointment.Status.CONFIRMED],
        )
        .select_related('patient')
        .order_by('starts_at')[:5]
    )

    if not upcoming.exists():
        return 'Найближчих записів немає 📅\n\nЩоб записатись — напишіть нам!', _main_menu_keyboard()

    import zoneinfo
    kyiv_tz = zoneinfo.ZoneInfo('Europe/Kyiv')
    lines = ['📅 <b>Ваші найближчі записи:</b>\n']
    for a in upcoming:
        status_icon = '✅' if a.status == Appointment.Status.CONFIRMED else '🕐'
        pet = a.patient.name if a.patient else '—'
        local_time = a.starts_at.astimezone(kyiv_tz)
        lines.append(f'{status_icon} <b>{local_time:%d.%m.%Y}</b> о <b>{local_time:%H:%M}</b> — {pet}')
    return '\n'.join(lines), _main_menu_keyboard()


# ── Запис на прийом (booking flow) ───────────────────────────────────────────

def _cmd_book_appointment(chat):
    """Крок 1: одразу вибір дати.

    Лікаря клієнт НЕ обирає. На зміні в клініці завжди один лікар, а вибір
    лікаря дозволяв двом клієнтам зайняти один і той самий час у різних
    «лікарів» (жива накладка 22.08 на 10:00). Зайнятість тепер рахується по
    КЛІНІЦІ — так само, як у публічній формі запису на сайті.
    """
    return _cmd_book_choose_date(chat)


def _cmd_book_choose_date(chat, doctor_id=None):
    """Крок 2: наступні 7 робочих днів.

    doctor_id приймається, але ігнорується — щоб старі кнопки «Оберіть лікаря»,
    які вже висять у клієнтів у чатах, не падали.
    """
    from datetime import date, timedelta
    today = date.today()
    org = chat.organization
    work_days = org.work_days if org and org.work_days else [0, 1, 2, 3, 4]  # як дефолт моделі

    rows = []
    candidate = today
    while len(rows) < 7:
        candidate += timedelta(days=1)
        if candidate.weekday() not in work_days:
            continue
        weekdays = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Нд']
        label = f"{weekdays[candidate.weekday()]} {candidate.strftime('%d.%m')}"
        # «-» на місці лікаря: формат кнопки лишається 4-частинним, тому
        # парсер split(':', 3) не ріже час навпіл, а старі кнопки з номером
        # лікаря так само розбираються.
        rows.append((label, f"book_date:-:{candidate.isoformat()}"))
    markup = _inline_keyboard(rows)
    return 'Оберіть дату запису:', markup


def _cmd_book_choose_time(chat, date_str, doctor_id=None):
    """Крок 3: вільний час на обрану дату.

    Зайнятість рахується ПО КЛІНІЦІ, а не по лікарю: використовуємо ту саму
    функцію, що й публічна форма на сайті (`_free_slots`), тож бот і сайт
    ніколи не розходяться у тому, який час вільний. Один час = один запис.
    """
    from datetime import date as date_type
    from apps.appointments.public_api import _free_slots

    try:
        chosen_date = date_type.fromisoformat(date_str)
    except ValueError:
        return 'Невірна дата.', _main_menu_keyboard()

    free = _free_slots(chat.organization, chosen_date)
    back = _inline_keyboard([('← Назад', 'book_doctor:-')])

    if free is None:  # вихідний день клініки
        return 'Цього дня клініка не працює. Оберіть інший день.', back
    if not free:
        return (
            f'На {chosen_date.strftime("%d.%m")} немає вільних слотів. Оберіть інший день.',
            back,
        )

    available = [(t, f"book_time:-:{date_str}:{t}") for t in free]
    return f'Оберіть час на {chosen_date.strftime("%d.%m")}:', _inline_keyboard(available[:12])


def _cmd_book_confirm(chat, date_str, time_str, doctor_id=None):
    """Крок 4: підтвердження. Конкретного лікаря не називаємо — прийматиме той,
    хто на зміні."""
    from datetime import date as date_type

    try:
        chosen_date = date_type.fromisoformat(date_str)
    except ValueError:
        return 'Невірна дата.', _main_menu_keyboard()

    text = (
        f'📋 <b>Підтвердження запису</b>\n\n'
        f'📅 Дата: <b>{chosen_date.strftime("%d.%m.%Y")}</b>\n'
        f'🕐 Час: <b>{time_str}</b>\n\n'
        f'Підтверджуєте запис?'
    )
    markup = _inline_keyboard([
        ('Так, записуюсь', f'book_confirm:-:{date_str}:{time_str}'),
        ('Скасувати', 'book_cancel'),
    ])
    return text, markup


def _cmd_book_create(chat, date_str, time_str, doctor_id=None):
    """Крок 5: створення запису.

    Лікар не приходить від клієнта — ставимо лікаря клініки за замовчуванням
    (адміністратор за потреби перепризначає в CRM). Зайнятість перевіряємо по
    клініці тією ж функцією, що й сайт.
    """
    from django.utils import timezone
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if not chat.client:
        return 'Для запису потрібно бути зареєстрованим клієнтом. Зверніться до адміністратора.', _main_menu_keyboard()

    org = chat.organization
    doctor = org.get_default_doctor() if org else None

    try:
        kyiv_tz = ZoneInfo('Europe/Kyiv')
        naive_dt = datetime.fromisoformat(f'{date_str}T{time_str}:00')
        starts_at = timezone.make_aware(naive_dt, kyiv_tz)
    except Exception:
        return 'Помилка дати/часу.', _main_menu_keyboard()

    slot_min = org.slot_duration if org and org.slot_duration else 30

    # Перевірка зайнятості — ПО КЛІНІЦІ, тією ж функцією, що й на сайті: захист
    # від гонки (двоє тиснуть один слот) і від підробленого callback_data.
    from apps.appointments.models import Appointment
    from apps.appointments.public_api import _slot_is_free

    if not _slot_is_free(org, starts_at, slot_min):
        return f'На {time_str} вже є запис. Оберіть інший час.', _main_menu_keyboard()

    Appointment.objects.create(
        client=chat.client,
        doctor=doctor,
        starts_at=starts_at,
        duration=slot_min,
        status='scheduled',
        organization=org,
        notes='Записано через Telegram-бот',
        source=Appointment.Source.TELEGRAM,
    )

    text = (
        f'✅ <b>Запис створено!</b>\n\n'
        f'📅 {starts_at.strftime("%d.%m.%Y")} о <b>{starts_at.strftime("%H:%M")}</b>\n\n'
        f'Чекаємо вас! 🐾'
        + route_hint(org)
    )
    return text, _main_menu_keyboard()


# ── Онбординг незареєстрованих клієнтів (CRM-кнопка → анкета в TG) ────────────
#
# Стейт-машина зберігається у TelegramChat.onboarding_state як {"step": "...", "data": {...}}.
# Кроки:
#   ask_contact     — чекаємо message.contact (request_contact)
#   ask_first_name  — чекаємо текст: імʼя
#   ask_last_name   — чекаємо текст: прізвище
#   ask_pet_name    — чекаємо текст: кличка
#   ask_pet_species — чекаємо callback onb_species:<code>
# По завершенню — створюємо Client+Patient, прівʼязуємо chat.client, заходимо в booking flow.

ONBOARDING_STEPS = ('ask_contact', 'ask_first_name', 'ask_last_name', 'ask_pet_name', 'ask_pet_species')


def _onboarding_send_invite(chat):
    """Відправляє в TG-чат запрошення зареєструватися (з callback-кнопкою)."""
    org_name = chat.organization.name if chat.organization else 'нашій клініці'
    text = (
        f'👋 Вітаємо у <b>{org_name}</b>!\n\n'
        'Щоб записатися на прийом, нам потрібні базові дані про вас і вашого улюбленця. '
        'Це займе хвилину — натисніть кнопку нижче, щоб почати.'
    )
    markup = _inline_keyboard([
        ('📝 Розпочати реєстрацію', f'onb_start:{chat.pk}'),
        ('Не зараз', 'onb_cancel'),
    ])
    return _send_tg(chat.tg_user_id, text, markup, org=chat.organization)


def _onboarding_begin(chat):
    """Крок 1: попросити контакт через request_contact."""
    chat.onboarding_state = {'step': 'ask_contact', 'data': {}}
    chat.save(update_fields=['onboarding_state'])
    text = (
        '📱 <b>Крок 1 з 4</b>\n\n'
        'Натисніть кнопку нижче, щоб поділитися номером телефону. '
        'Так нам простіше з вами звʼязатися щодо запису.'
    )
    return text, _request_contact_keyboard()


def _onboarding_set_step(chat, step, data_update=None):
    state = chat.onboarding_state or {}
    data = dict(state.get('data') or {})
    if data_update:
        data.update(data_update)
    chat.onboarding_state = {'step': step, 'data': data}
    chat.save(update_fields=['onboarding_state'])


def _onboarding_clear(chat):
    chat.onboarding_state = {}
    chat.save(update_fields=['onboarding_state'])


def _onboarding_handle_contact(chat, contact):
    """Викликається з _webhook_process коли прийшов message.contact і чат на кроці ask_contact."""
    phone = (contact.get('phone_number') or '').strip()
    if not phone:
        return 'Не вдалось прочитати номер. Спробуйте ще раз.', _request_contact_keyboard()
    # TG іноді віддає phone без '+', нормалізуємо.
    if not phone.startswith('+'):
        phone = '+' + phone.lstrip('+')
    tg_first = (contact.get('first_name') or chat.tg_first_name or '').strip()
    tg_last = (contact.get('last_name') or chat.tg_last_name or '').strip()
    _onboarding_set_step(chat, 'ask_first_name', {
        'phone': phone[:20],
        'tg_first_name': tg_first,
        'tg_last_name': tg_last,
    })
    text = (
        '✅ Номер отримано.\n\n'
        '👤 <b>Крок 2 з 4</b>\n\n'
        'Введіть, будь ласка, ваше <b>імʼя</b>:'
    )
    return text, _remove_keyboard()


def _onboarding_handle_text(chat, text):
    """Обробляє вільний текст під час онбордингу. Повертає (reply, markup) або None якщо крок не текстовий."""
    state = chat.onboarding_state or {}
    step = state.get('step')
    text = (text or '').strip()

    if step == 'ask_contact':
        # Юзер ігнорує кнопку — нагадуємо.
        return (
            'Будь ласка, натисніть кнопку «📱 Поділитися номером» нижче, '
            'щоб надіслати номер телефону.',
            _request_contact_keyboard(),
        )

    if step == 'ask_first_name':
        if not text or len(text) > 100:
            return 'Введіть, будь ласка, ваше імʼя (до 100 символів):', _remove_keyboard()
        _onboarding_set_step(chat, 'ask_last_name', {'first_name': text})
        return (
            '👤 <b>Крок 3 з 4</b>\n\n'
            'Введіть ваше <b>прізвище</b>:',
            _remove_keyboard(),
        )

    if step == 'ask_last_name':
        if not text or len(text) > 100:
            return 'Введіть, будь ласка, ваше прізвище (до 100 символів):', _remove_keyboard()
        _onboarding_set_step(chat, 'ask_pet_name', {'last_name': text})
        return (
            '🐾 <b>Крок 4 з 4</b>\n\n'
            'Як звати вашого улюбленця? (кличка тварини)',
            _remove_keyboard(),
        )

    if step == 'ask_pet_name':
        if not text or len(text) > 100:
            return 'Введіть, будь ласка, кличку (до 100 символів):', _remove_keyboard()
        _onboarding_set_step(chat, 'ask_pet_species', {'pet_name': text})
        from apps.clients.models import Patient
        species_choices = [
            (Patient.Species.DOG, '🐕 Собака'),
            (Patient.Species.CAT, '🐈 Кіт'),
            (Patient.Species.RABBIT, '🐇 Кролик'),
            (Patient.Species.BIRD, '🦜 Птах'),
            (Patient.Species.HAMSTER, '🐹 Хомʼяк'),
            (Patient.Species.FERRET, '🦝 Тхір'),
            (Patient.Species.TURTLE, '🐢 Черепаха'),
            (Patient.Species.OTHER, '🐾 Інше'),
        ]
        markup = _inline_keyboard([(label, f'onb_species:{code}') for code, label in species_choices])
        return f'Який вид тварини у <b>{_esc(text)}</b>?', markup

    if step == 'ask_pet_species':
        return (
            'Оберіть вид тварини на кнопках вище, будь ласка.',
            None,
        )

    return None  # не в онбордингу — нехай далі обробить _handle_command


def _onboarding_finish(chat, species_code):
    """Створює Client+Patient, лінкує до chat. Без автозапису — час/лікаря призначає адмін."""
    from apps.clients.models import Client, Patient

    state = chat.onboarding_state or {}
    data = state.get('data') or {}

    valid_codes = {c for c, _ in Patient.Species.choices}
    if species_code not in valid_codes:
        return 'Невідомий вид тварини. Спробуйте ще раз.', None

    phone = (data.get('phone') or '').strip()
    first_name = (data.get('first_name') or '').strip()
    last_name = (data.get('last_name') or '').strip()
    pet_name = (data.get('pet_name') or '').strip()

    if not (phone and first_name and last_name and pet_name):
        _onboarding_clear(chat)
        return (
            '⚠️ Дані онбордингу втрачено. Зверніться до адміністратора або почніть спочатку.',
            _remove_keyboard(),
        )

    with transaction.atomic():
        # НЕ зливаємо з наявним клієнтом за номером: прив'язка чату відкриває історію й PDF
        # чужої картки. Завжди нова картка; збіг номера — заявка персоналу на link_client (№973).
        dup = Client.objects.filter(
            organization=chat.organization, phone=phone,
        ).order_by('pk').first()
        client = Client.objects.create(
            organization=chat.organization,
            first_name=first_name,
            last_name=last_name,
            phone=phone,
        )
        patient = Patient.objects.create(
            client=client,
            name=pet_name,
            species=species_code,
        )
        chat.client = client
        chat.onboarding_state = {}
        chat.last_message_at = timezone.now()  # щоб чат сплив угору у списку CRM
        chat.save(update_fields=['client', 'onboarding_state', 'last_message_at'])

    # Сповіщення staff — щоб адмін одразу побачив нову реєстрацію і записав вручну.
    try:
        from .broadcast_tasks import notify_staff_new_message_task
        notify_staff_new_message_task.delay(
            chat.pk,
            f'🆕 Нова реєстрація: {last_name} {first_name} ({phone}), 🐾 {pet_name}'
            + (
                f'\n⚠️ Номер уже є в картці «{dup}» (id {dup.pk}) — автоматично НЕ злито. '
                f'Якщо це та сама людина, перепривʼяжіть чат вручну (кнопка привʼязки клієнта).'
                if dup else ''
            ),
        )
    except Exception as exc:
        logger.warning('onboarding notify_staff dispatch failed: %s', exc)

    welcome = (
        '🎉 <b>Дякуємо за реєстрацію!</b>\n\n'
        f'Зареєстровано: <b>{last_name} {first_name}</b>\n'
        f'🐾 Улюбленець: <b>{pet_name}</b> ({patient.get_species_display()})\n\n'
        'Адміністратор отримав ваші дані і скоро звʼяжеться щодо запису на прийом. '
        'Ви також можете написати нам тут у чаті — ми на звʼязку. 🐾'
    )
    return welcome, _main_menu_keyboard()


def _cmd_passport_for_pet(chat, patient):
    """Повний паспорт тварини одним повідомленням."""
    from datetime import date
    from apps.clients.models import Vaccine

    lines = [f'📋 <b>Паспорт: {patient.name}</b>\n']

    # Основна інфо
    species = patient.get_species_display()
    breed = f', <i>{patient.breed}</i>' if patient.breed else ''
    lines.append(f'🐾 Вид: {species}{breed}')

    age = patient.age_display()
    if age and age != '—':
        lines.append(f'📅 Вік: {age}')

    sex = getattr(patient, 'get_sex_display', None)
    if sex:
        sex_str = sex()
        if patient.is_neutered:
            sex_str += ' (кастр.)'
        lines.append(f'⚧ Стать: {sex_str}')

    if patient.microchip:
        lines.append(f'🔖 Чіп: <code>{patient.microchip}</code>')

    if getattr(patient, 'color', None):
        lines.append(f'🎨 Масть: {patient.color}')

    lines.append('')

    # Вакцини
    vaccines = Vaccine.objects.filter(patient=patient).order_by('-date')[:5]
    if vaccines:
        lines.append('💉 <b>Вакцинації:</b>')
        today = date.today()
        for v in vaccines:
            status = ''
            if v.valid_until:
                if v.valid_until < today:
                    status = ' ⚠️ <i>прострочено</i>'
                elif (v.valid_until - today).days <= 30:
                    status = f' ⏰ діє до {v.valid_until:%d.%m.%Y}'
                else:
                    status = f' ✅ до {v.valid_until:%d.%m.%Y}'
            lines.append(f'  • {v.name} ({v.date:%d.%m.%Y}){status}')
    else:
        lines.append('💉 Вакцинацій не знайдено')

    lines.append('')

    # Алергії / нотатки
    if getattr(patient, 'allergies', None):
        lines.append(f'⚠️ <b>Алергії:</b> {patient.allergies}')

    if patient.notes:
        lines.append(f'📝 <b>Нотатки:</b> {patient.notes[:200]}')

    text = '\n'.join(lines)
    return text, _main_menu_keyboard()


def _cmd_my_discount(chat):
    """Показати знижку клієнта."""
    if not chat.client:
        return 'Для перегляду знижки потрібна верифікація. Зверніться до адміністратора.', _main_menu_keyboard()

    client = chat.client
    discount = float(getattr(client, 'discount_percent', 0) or 0)

    if discount > 0:
        text = (
            f'🎫 <b>Ваша персональна знижка</b>\n\n'
            f'👤 {client.full_name()}\n'
            f'💰 Знижка: <b>{discount:.0f}%</b>\n\n'
            f'<i>Знижка застосовується автоматично при оформленні рахунку.</i>\n'
            f'Дякуємо що обираєте нашу клініку! 🐾'
        )
    else:
        text = (
            f'🎫 <b>Програма лояльності</b>\n\n'
            f'👤 {client.full_name()}\n'
            f'На даний момент персональної знижки немає.\n\n'
            f'<i>Зверніться до адміністратора клініки для отримання знижкової картки.</i> 🐾'
        )
    return text, _main_menu_keyboard()


# ── Обробка inline callback (вибір тварини для аналізів/назначень) ───────────

def _handle_health_check_callback(callback_query, chat, org, token):
    """Обробляє відповідь на опитування здоров'я."""
    from apps.clients.models_health import HealthCheck
    from django.utils import timezone as tz

    data = callback_query['data']
    try:
        hc_id = int(data.split('_')[-1])
        hc = HealthCheck.objects.get(pk=hc_id, organization=org)
    except (ValueError, HealthCheck.DoesNotExist):
        return

    if hc.status != HealthCheck.Status.PENDING:
        return  # вже відповіли

    is_ok = data.startswith('hc_ok_')
    hc.status = HealthCheck.Status.OK if is_ok else HealthCheck.Status.CONCERN
    hc.responded_at = tz.now()
    hc.save(update_fields=['status', 'responded_at'])

    if is_ok:
        reply = f'Дякуємо! Раді що {_esc(hc.patient.name)} почувається добре \U0001f43e'
    else:
        # Телефон — ТІЛЬКИ власний номер організації. Без fallback: інакше клієнти
        # клініки, яка не заповнила поле, отримували б чужий номер.
        reply = f'Дякуємо за відповідь. Наш лікар зв\'яжеться з вами щодо {_esc(hc.patient.name)}.'
        org_phone = (getattr(org, 'phone', '') or '').strip()
        if org_phone:
            reply += f'\n\nАбо зателефонуйте: {org_phone}'
        # Надіслати нотифікацію staff
        from apps.tg.models import TelegramChat as TC
        staff_chats = TC.objects.filter(organization=org, receive_leads=True)
        for sc in staff_chats:
            _send_tg(sc.tg_user_id, (
                f'\u26a0\ufe0f <b>Клієнт має питання!</b>\n\n'
                f'Пацієнт: <b>{_esc(hc.patient.name)}</b>\n'
                f'Власник: {_esc(hc.patient.client)}\n'
                f'Тип: {_esc(hc.get_trigger_display())}\n'
                f'Питання: {_esc(hc.question[:200])}'
            ), org=org)

    # Відповідь на callback
    requests.post(
        f'https://api.telegram.org/bot{token}/answerCallbackQuery',
        json={'callback_query_id': callback_query['id'], 'text': 'Відповідь записана'},
        timeout=5,
    )
    # Редагувати повідомлення (прибрати кнопки)
    msg = callback_query.get('message', {})
    requests.post(
        f'https://api.telegram.org/bot{token}/editMessageText',
        json={
            'chat_id': chat.tg_user_id,
            'message_id': msg.get('message_id'),
            'text': reply,
            'parse_mode': 'HTML',
        },
        timeout=5,
    )


def _handle_callback(callback, org=None):
    """Обробляє натискання inline кнопки вибору тварини."""
    from apps.clients.models import Patient

    tg_user_id = callback.get('from', {}).get('id')
    cb_data = callback.get('data', '')

    # -- Health Check callbacks (hc_ok_*, hc_concern_*) --
    if cb_data.startswith('hc_ok_') or cb_data.startswith('hc_concern_'):
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
        except TelegramChat.DoesNotExist:
            return
        token = _get_token(org)
        _handle_health_check_callback(callback, chat, org, token)
        return

    # Відповісти Telegram щоб прибрати годинник (answerCallbackQuery)
    callback_id = callback.get('id')
    if callback_id:
        token = _get_token(org)
        requests.post(
            f"https://api.telegram.org/bot{token}/answerCallbackQuery",
            json={'callback_query_id': callback_id},
            timeout=5,
        )

    parts = cb_data.split(':', 3)
    action = parts[0]

    # ── Швидка відповідь staff клієнту ─
    if action == 'quickreply' and len(parts) > 1:
        _handle_quickreply_start(tg_user_id, int(parts[1]), org=org)
        return

    # ── Invoice PDF ─
    if action == 'invoice_pdf' and len(parts) > 1:
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
            if chat.client:
                _cmd_send_invoice_pdf(chat, int(parts[1]))
        except (TelegramChat.DoesNotExist, ValueError):
            pass
        return

    # ── Автодіалог з незареєстрованими (пропозиція запису) ────────────────
    if action in ('ad_book', 'ad_wait'):
        from . import autodialog
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
        except TelegramChat.DoesNotExist:
            return
        result = autodialog.handle_callback(chat, action)
        if result:
            reply_text, markup = result
            _send_tg(tg_user_id, reply_text, markup, org=org)
            TelegramMessage.objects.create(
                chat=chat, direction=TelegramMessage.Direction.OUT,
                text=reply_text, is_read=True,
            )
        return

    # ── Онбординг (запуск з інвайту, фінал-вибір виду тварини, скасування) ─
    if action == 'onb_start':
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
        except TelegramChat.DoesNotExist:
            return
        if chat.client:
            _send_tg(tg_user_id, 'Ви вже зареєстровані 👌', _main_menu_keyboard(), org=org)
            return
        reply_text, markup = _onboarding_begin(chat)
        _send_tg(tg_user_id, reply_text, markup, org=org)
        TelegramMessage.objects.create(
            chat=chat, direction=TelegramMessage.Direction.OUT,
            text=reply_text, is_read=True,
        )
        return

    if action == 'onb_cancel':
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
            _onboarding_clear(chat)
        except TelegramChat.DoesNotExist:
            pass
        _send_tg(
            tg_user_id,
            'Гаразд, реєстрацію відкладено. Натисніть кнопку «Розпочати реєстрацію» коли будете готові.',
            org=org,
        )
        return

    if action == 'onb_species' and len(parts) > 1:
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
        except TelegramChat.DoesNotExist:
            return
        if (chat.onboarding_state or {}).get('step') != 'ask_pet_species':
            return
        reply_text, markup = _onboarding_finish(chat, parts[1])
        _send_tg(tg_user_id, reply_text, markup, org=org)
        TelegramMessage.objects.create(
            chat=chat, direction=TelegramMessage.Direction.OUT,
            text=reply_text, is_read=True,
        )
        # Прийшов з автодіалогу («так, записати») — не кидаємо на «адміністратор
        # звʼяжеться», а одразу ведемо у вибір лікаря й часу. Це і є «бот сам
        # записує»: людина не виходить з розмови, поки не отримає час.
        from . import autodialog
        if autodialog.get_stage(chat) == autodialog.STAGE_BOOKING:
            chat.refresh_from_db()
            book_text, book_markup = _cmd_book_appointment(chat)
            _send_tg(tg_user_id, book_text, book_markup, org=org)
            TelegramMessage.objects.create(
                chat=chat, direction=TelegramMessage.Direction.OUT,
                text=book_text, is_read=True,
            )
        return

    # ── Booking flow (окремий блок, не потребує chat.client для першого кроку) ─
    if action == 'book_cancel':
        _send_tg(tg_user_id, 'Запис скасовано.', _main_menu_keyboard(), org=org)
        return

    if action == 'book_doctor':
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
        except TelegramChat.DoesNotExist:
            return
        # parts[1] — «-» (нові кнопки) або номер лікаря (старі): ігноруємо.
        reply_text, markup = _cmd_book_choose_date(chat)
        _send_tg(tg_user_id, reply_text, markup, org=org)
        return

    if action == 'book_date':
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
        except TelegramChat.DoesNotExist:
            return
        reply_text, markup = _cmd_book_choose_time(chat, parts[2])
        _send_tg(tg_user_id, reply_text, markup, org=org)
        return

    if action == 'book_time':
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
        except TelegramChat.DoesNotExist:
            return
        reply_text, markup = _cmd_book_confirm(chat, parts[2], parts[3])
        _send_tg(tg_user_id, reply_text, markup, org=org)
        return

    if action == 'book_confirm':
        try:
            chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
        except TelegramChat.DoesNotExist:
            return
        reply_text, markup = _cmd_book_create(chat, parts[2], parts[3])
        _send_tg(tg_user_id, reply_text, markup, org=org)
        return

    # ── Старі callback-дії ─────────────────────────────────────────────────────
    if ':' not in cb_data:
        return

    action, id_s = cb_data.split(':', 1)

    try:
        chat = TelegramChat.objects.get(tg_user_id=tg_user_id, organization=org)
    except TelegramChat.DoesNotExist:
        return

    # ── Вибір конкретного прийому ──────────────────────────────────────────
    if action == 'visit':
        from apps.clients.models import Visit
        try:
            visit = Visit.objects.select_related('patient__client').get(pk=int(id_s))
        except (Visit.DoesNotExist, ValueError):
            return
        if not chat.client or visit.patient.client_id != chat.client_id:
            return
        reply_text, markup = _send_visit_pdf(chat, visit.patient, visit)
        _send_tg(tg_user_id, reply_text, markup, org=chat.organization)
        TelegramMessage.objects.create(
            chat=chat, direction=TelegramMessage.Direction.OUT,
            text=reply_text, is_read=True,
        )
        return

    if action not in ('analyses', 'treatment', 'passport'):
        return

    try:
        patient = Patient.objects.select_related('client').get(pk=int(id_s))
    except (Patient.DoesNotExist, ValueError):
        return

    # перевірити що клієнт справді власник тварини
    if not chat.client or patient.client_id != chat.client_id:
        return

    reply_text, markup = _pet_action(chat, patient, action)
    _send_tg(tg_user_id, reply_text, markup, org=chat.organization)
    TelegramMessage.objects.create(
        chat=chat,
        direction=TelegramMessage.Direction.OUT,
        text=reply_text,
        is_read=True,
    )


# ── Пошук чатів для вибору отримувачів заявок ────────────────────────────────

@login_required
def search_lead_chats(request):
    """GET ?q=... → JSON список чатів організації (для вибору отримувачів заявок)."""
    from django.db.models import Q
    q = request.GET.get('q', '').strip()
    org = request.organization
    qs = TelegramChat.objects.filter(organization=org)
    if len(q) >= 1:
        qs = qs.filter(
            Q(tg_username__icontains=q)
            | Q(tg_first_name__icontains=q)
            | Q(tg_last_name__icontains=q)
            | Q(client__first_name__icontains=q)
            | Q(client__last_name__icontains=q)
        )
    qs = qs.select_related('client').order_by('-last_message_at')[:20]
    return JsonResponse([
        {
            'id': c.pk,
            'name': c.display_name,
            'username': c.tg_username,
            'is_client': bool(c.client),
            'receive_leads': c.receive_leads,
        }
        for c in qs
    ], safe=False)


# ── Пошук клієнтів (JSON API для автокомпліту) ───────────────────────────────

@login_required
@_require_telegram_plan
def search_clients(request):
    q = request.GET.get('q', '').strip()
    if len(q) < 2:
        return JsonResponse([], safe=False)
    from apps.clients.models import Client
    from django.db.models import Q
    clients = (
        Client.objects
        .filter(Q(last_name__icontains=q) | Q(first_name__icontains=q) | Q(phone__icontains=q))
        .order_by('last_name', 'first_name')[:15]
    )
    return JsonResponse([
        {'id': c.pk, 'name': f'{c.last_name} {c.first_name}', 'phone': c.phone}
        for c in clients
    ], safe=False)


# ── Список чатів ─────────────────────────────────────────────────────────────

@login_required
@_require_telegram_plan
def chat_list(request):
    from django.db.models import Count, Q, Subquery, OuterRef
    last_msg = TelegramMessage.objects.filter(chat=OuterRef('pk')).order_by('-id')
    chats = TelegramChat.objects.filter(
        organization=request.organization,
    ).select_related('client').annotate(
        unread_count_ann=Count(
            'messages',
            filter=Q(messages__direction='in', messages__is_read=False),
        ),
        last_msg_text=Subquery(last_msg.values('text')[:1]),
        last_msg_direction=Subquery(last_msg.values('direction')[:1]),
    ).order_by('-last_message_at')
    template = 'tg/chat_list_mobile.html' if is_mobile(request) else 'tg/chat_list.html'
    return render(request, template, {'chats': chats})


# ── Відкрити чат ─────────────────────────────────────────────────────────────

@login_required
@_require_telegram_plan
def chat_detail(request, pk):
    # Prefetch для quick-send dropdown (раніше 17 queries → ~6).
    qs = (
        TelegramChat.objects
        .select_related('client', 'organization')
        .prefetch_related(
            'client__patients',
            'client__patients__visits',
            'client__patients__ultrasounds',
            'client__patients__analyses',
        )
    )
    chat = get_object_or_404(qs, pk=pk, organization=request.organization)
    # позначаємо прочитаними
    chat.messages.filter(direction='in', is_read=False).update(is_read=True)

    # Меню «надіслати документ» — лише рахунки, які ця людина може відкрити. Інакше лікар з «лише свої рахунки» бачить
    # чужі чеки клієнта, а їхні кнопки ведуть на 404 (Ревізор, №923, 27.11.2026).
    from apps.billing.views import dostupni_rakhunky
    rakhunky_chatu = list(dostupni_rakhunky(request).filter(client=chat.client)[:5]) if chat.client_id else []

    template = 'tg/chat_detail_mobile.html' if is_mobile(request) else 'tg/chat_detail.html'
    return render(request, template, {
        'chat': chat,
        'rakhunky_chatu': rakhunky_chatu,
    })


@login_required
@require_POST
def chat_toggle_staff(request, pk):
    """Toggle is_staff / receive_leads / receive_messages на чаті (тільки admin)."""
    if request.user.role != 'admin':
        from django.http import HttpResponseForbidden
        return HttpResponseForbidden()
    chat = get_object_or_404(TelegramChat, pk=pk, organization=request.organization)
    field = request.POST.get('field')
    if field in ('is_staff', 'receive_leads', 'receive_messages'):
        current = getattr(chat, field)
        setattr(chat, field, not current)
        chat.save(update_fields=[field])
    return redirect('tg:detail', pk=pk)


@login_required
@_require_telegram_plan
@require_POST
def mark_unread(request, pk):
    """«Позначити як непрочитане», як у Telegram (прохання персоналу 07.12.2026): останнє повідомлення клієнта знову
    непрочитане → чат виділено в списку й лічильниках, доки його не відкриють знову. Одразу до списку: відкритий чат
    сам позначає прочитаним (chat_detail і опитування з seen=1)."""
    chat = get_object_or_404(TelegramChat, pk=pk, organization=request.organization)
    ostannie = chat.messages.filter(direction='in').order_by('-id').values_list('pk', flat=True).first()
    if ostannie:
        chat.messages.filter(pk=ostannie).update(is_read=False)
    from django.urls import reverse
    return redirect(reverse('tg:list') + ('?m=1' if is_mobile(request) else ''))


# ── HTMX: повідомлення чату ──────────────────────────────────────────────────

def _day_label(dt):
    """«Сьогодні» / «Вчора» / «12 травня» / «12 травня 2025» — для роздільника дат."""
    from django.utils import formats
    local = timezone.localtime(dt)
    today = timezone.localdate()
    delta = (today - local.date()).days
    if delta == 0:
        return 'Сьогодні'
    if delta == 1:
        return 'Вчора'
    # 'E' — місяць у родовому відмінку («4 липня», а не «4 Липень»)
    fmt = 'j E' if local.year == today.year else 'j E Y'
    return formats.date_format(local, fmt)


def _mark_day_dividers(msgs, prev_dt=None):
    """Проставляє msg.day_label там, де починається новий день.

    Рахуємо в Python, а не через {% ifchanged %}, бо при інкрементальному
    довантаженні шаблон не бачить попередніх повідомлень.
    """
    prev_date = timezone.localtime(prev_dt).date() if prev_dt else None
    for m in msgs:
        cur = timezone.localtime(m.created_at).date()
        m.day_label = _day_label(m.created_at) if cur != prev_date else ''
        prev_date = cur
    return msgs


def _items_template(mobile):
    return 'tg/partials/message_items_mobile.html' if mobile else 'tg/partials/message_items.html'


@login_required
@_require_telegram_plan
def chat_messages(request, pk):
    """Три режими:

    * ?after_id=N  — тільки нові (polling, hx-swap=beforeend). 204 якщо нових нема.
    * ?before_id=N — порція історії вгору (hx-swap=outerHTML на sentinel).
    * без параметрів — перший рендер: обгортка + останні MESSAGES_PAGE.
    """
    chat = get_object_or_404(
        TelegramChat, pk=pk, organization=request.organization
    )
    mobile = is_mobile(request)

    # Прочитаним позначаємо, тільки якщо вкладка реально перед очима (seen=1).
    # Раніше це робив кожен poll — непрочитані «танули» від просто відкритої вкладки.
    if request.GET.get('seen') == '1':
        chat.messages.filter(direction='in', is_read=False).update(is_read=True)

    # ── інкремент: тільки нові повідомлення ──
    if 'after_id' in request.GET:
        try:
            after_id = int(request.GET['after_id'] or 0)
        except (TypeError, ValueError):
            after_id = 0
        if not after_id:
            return HttpResponse(status=204)
        new_msgs = list(
            chat.messages.filter(id__gt=after_id).order_by('id')[:INCREMENTAL_MAX]
        )
        if not new_msgs:
            return HttpResponse(status=204)  # htmx на 204 нічого не свапає
        prev = chat.messages.filter(id__lte=after_id).order_by('-id').first()
        _mark_day_dividers(new_msgs, prev.created_at if prev else None)
        response = render(request, _items_template(mobile), {'chat': chat, 'messages': new_msgs})
        # Клієнт вирішує: скролити вниз чи показати кнопку «нові повідомлення».
        response['HX-Trigger'] = json.dumps({
            'tg-new-messages': {
                'count': len(new_msgs),
                'incoming': sum(1 for m in new_msgs if m.direction == 'in'),
            }
        })
        return response

    # ── історія вгору ──
    if 'before_id' in request.GET:
        try:
            before_id = int(request.GET['before_id'] or 0)
        except (TypeError, ValueError):
            before_id = 0
        older = list(
            chat.messages.filter(id__lt=before_id).order_by('-id')[:HISTORY_PAGE]
        )[::-1] if before_id else []
        if not older:
            return render(request, 'tg/partials/history_top.html', {
                'chat': chat, 'exhausted': True, 'has_more': False,
            })
        prev = chat.messages.filter(id__lt=older[0].id).order_by('-id').first()
        _mark_day_dividers(older, prev.created_at if prev else None)
        return render(request, 'tg/partials/history_chunk.html', {
            'chat': chat,
            'messages': older,
            'oldest_id': older[0].id,
            'has_more': chat.messages.filter(id__lt=older[0].id).exists(),
            'items_template': _items_template(mobile),
            'mq': '&m=1' if mobile else '',
        })

    # ── перший рендер ──
    recent = list(chat.messages.order_by('-id')[:MESSAGES_PAGE])[::-1]
    _mark_day_dividers(recent)
    oldest_id = recent[0].id if recent else 0
    template = 'tg/partials/messages_mobile.html' if mobile else 'tg/partials/messages.html'
    return render(request, template, {
        'chat': chat,
        'messages': recent,
        'oldest_id': oldest_id,
        'has_more': bool(oldest_id) and chat.messages.filter(id__lt=oldest_id).exists(),
        'items_template': _items_template(mobile),
        'mq': '&m=1' if mobile else '',
    })


# ── HTMX: список чатів (для оновлення лічильників) ───────────────────────────

@login_required
@_require_telegram_plan
def chat_list_partial(request):
    """Список чатів: сторінками по CHATS_PAGE + 204, коли нічого не змінилось.

    Раніше кожні 10с віддавались УСІ чати (464 → 470 КБ HTML на опит).
    Тепер клієнт присилає ?sig=<підпис попередньої відповіді>; якщо підпис той
    самий — 204 No Content і htmx нічого не свапає (кілька сотень байт замість 470 КБ).
    """
    from django.db.models import Q, Count, Max, Subquery, OuterRef
    org = request.organization
    q = request.GET.get('q', '').strip()
    try:
        limit = min(max(int(request.GET.get('limit') or CHATS_PAGE), CHATS_PAGE), 1000)
    except (TypeError, ValueError):
        limit = CHATS_PAGE

    last_msg = TelegramMessage.objects.filter(chat=OuterRef('pk')).order_by('-id')
    chats = TelegramChat.objects.filter(organization=org).select_related('client')

    found_in_text = False
    if q:
        base = (
            Q(tg_first_name__icontains=q) |
            Q(tg_last_name__icontains=q) |
            Q(tg_username__icontains=q) |
            Q(client__first_name__icontains=q) |
            Q(client__last_name__icontains=q) |
            Q(client__phone__icontains=q) |
            Q(client__patients__name__icontains=q)
        )
        # Пошук ще й по ТЕКСТУ листування (окремим запитом, щоб зайвий JOIN
        # не задвоював Count непрочитаних).
        text_hits = []
        if len(q) >= 3:
            text_hits = list(
                TelegramMessage.objects
                .filter(chat__organization=org, text__icontains=q)
                .values_list('chat_id', flat=True).distinct()[:200]
            )
        name_hits = set(
            TelegramChat.objects.filter(organization=org).filter(base)
            .values_list('pk', flat=True).distinct()
        )
        found_in_text = bool(set(text_hits) - name_hits)
        chats = chats.filter(pk__in=name_hits | set(text_hits))

    chats = chats.annotate(
        unread_count_ann=Count(
            'messages',
            filter=Q(messages__direction='in', messages__is_read=False),
        ),
        last_msg_text=Subquery(last_msg.values('text')[:1]),
        last_msg_direction=Subquery(last_msg.values('direction')[:1]),
    ).order_by('-last_message_at')

    total = chats.count()
    page = list(chats[:limit])

    # Підпис стану: найбільший id повідомлення + скільки непрочитаних + що на екрані.
    state = TelegramMessage.objects.filter(chat__organization=org).aggregate(
        max_id=Max('id'),
        unread=Count('id', filter=Q(direction='in', is_read=False)),
    )
    sig = '{}-{}-{}-{}-{}'.format(
        state['max_id'] or 0, state['unread'] or 0, total, limit, q,
    )
    if request.GET.get('sig') == sig:
        return HttpResponse(status=204)

    template = 'tg/partials/chat_list_mobile.html' if is_mobile(request) else 'tg/partials/chat_list.html'
    return render(request, template, {
        'chats': page,
        'sig': sig,
        'limit': limit,
        'total': total,
        'has_more': total > limit,
        'remaining': max(total - limit, 0),
        'next_limit': limit + CHATS_PAGE * 3,
        'q': q,
        'found_in_text': found_in_text,
    })


# ── Відправити повідомлення ───────────────────────────────────────────────────

@login_required
@_require_telegram_plan
@require_POST
def send_message(request, pk):
    """Відправка з CRM у Telegram.

    Успіх → рендер ЛИШЕ нової бульбашки (hx-swap=beforeend), а не всіх 50.
    Помилка → 422 + HX-Trigger: htmx не свапає, JS не чистить форму,
    текст лишається в полі (раніше this.reset() з'їдав його разом з помилкою).
    """
    chat = get_object_or_404(
        TelegramChat, pk=pk, organization=request.organization
    )
    mobile = is_mobile(request)
    text = request.POST.get('text', '').strip()
    media = request.FILES.get('media')

    def _fail(message, status=422):
        response = HttpResponse(status=status)
        response['HX-Trigger'] = json.dumps({'tg-send-failed': {'message': message}})
        return response

    if not text and not media:
        return _fail('Порожнє повідомлення', status=400)

    if media:
        is_photo_like = (media.content_type or '').startswith('image/')
        cap = MAX_PHOTO_BYTES if is_photo_like else MAX_FILE_BYTES
        if media.size > cap:
            return _fail(
                'Файл завеликий: {:.1f} МБ, ліміт Telegram — {} МБ.'.format(
                    media.size / 1048576, cap // 1048576,
                )
            )

    msg = TelegramMessage(
        chat=chat,
        direction=TelegramMessage.Direction.OUT,
        is_read=True,
        sent_by=request.user,
        text=text,
    )

    # Відповідь на обране повідомлення — лише з цього ж чату і лише на підтверджене Telegram.
    # Оригінал устигли видалити — повідомлення йде звичайним, як і в самому Telegram.
    reply_tg_id = None
    reply_pk = (request.POST.get('reply_to') or '').strip()
    if reply_pk.isdigit():
        target = chat.messages.filter(pk=int(reply_pk), tg_message_id__isnull=False).first()
        if target:
            reply_tg_id = target.tg_message_id
            msg.reply_to = target
            msg.reply_quote = {
                'ours': target.direction == TelegramMessage.Direction.OUT,
                'text': target.quote_text,
            }

    if media:
        file_bytes = media.read()
        filename = media.name
        content_type = media.content_type or ''
        is_image = content_type.startswith('image/') or filename.lower().endswith(
            ('.jpg', '.jpeg', '.png', '.gif', '.webp')
        )
        is_video = content_type.startswith('video/') or filename.lower().endswith(
            ('.mp4', '.mov', '.avi', '.mkv', '.webm', '.3gp', '.m4v')
        )

        if is_image:
            result = _send_tg_photo_upload(
                chat.tg_user_id, file_bytes, filename, caption=text, org=chat.organization,
                reply_to_message_id=reply_tg_id,
            )
            msg.media_type = 'photo'
        elif is_video:
            result = _send_tg_video_upload(
                chat.tg_user_id, file_bytes, filename, caption=text, org=chat.organization,
                reply_to_message_id=reply_tg_id,
            )
            msg.media_type = 'video'
            msg.media_filename = filename
        else:
            result = _send_tg_document_upload(
                chat.tg_user_id, file_bytes, filename, content_type=content_type,
                caption=text, org=chat.organization, reply_to_message_id=reply_tg_id,
            )
            msg.media_type = 'document'
            msg.media_filename = filename

        msg.tg_message_id = result.get('result', {}).get('message_id')
        msg.media_file.save(filename, ContentFile(file_bytes), save=False)
    else:
        # _esc: без екранування текст із '<' («температура <39») Telegram відхиляє.
        result = _send_tg(chat.tg_user_id, _esc(text), org=chat.organization, reply_to_message_id=reply_tg_id)
        msg.tg_message_id = result.get('result', {}).get('message_id')

    # TG помилка (юзер заблокував бота, чат недоступний тощо) — не зберігаємо як OUT.
    if not result.get('ok'):
        err = (result.get('description') or 'невідома помилка Telegram')[:200]
        logger.warning('send_message: TG error for chat %s: %s', chat.pk, result)
        return _fail(f'Telegram: {err}')

    msg.save()
    chat.last_message_at = timezone.now()
    chat.save(update_fields=['last_message_at'])

    prev = chat.messages.filter(id__lt=msg.id).order_by('-id').first()
    _mark_day_dividers([msg], prev.created_at if prev else None)
    return render(request, _items_template(mobile), {'chat': chat, 'messages': [msg]})


def _tg_msg_fail(message, status=422):
    response = HttpResponse(status=status)
    response['HX-Trigger'] = json.dumps({'tg-send-failed': {'message': message}})
    return response


@login_required
@_require_telegram_plan
@require_POST
def edit_message(request, pk):
    """Редагування нашого повідомлення: правимо текст (або підпис медіа) в Telegram
    і в CRM. Тільки OUT, тільки з підтвердженим tg_message_id."""
    msg = get_object_or_404(
        TelegramMessage, pk=pk, chat__organization=request.organization
    )
    mobile = is_mobile(request)
    if msg.direction != TelegramMessage.Direction.OUT:
        return _tg_msg_fail('Редагувати можна лише наші повідомлення')
    if not msg.tg_message_id:
        return _tg_msg_fail('Повідомлення не підтверджене Telegram — нема що редагувати')
    new_text = request.POST.get('text', '').strip()
    if not new_text:
        return _tg_msg_fail('Порожній текст. Щоб прибрати повідомлення — видаліть його')

    if msg.media_type:
        result = _edit_tg_caption(
            msg.chat.tg_user_id, msg.tg_message_id, _esc(new_text), org=msg.chat.organization
        )
    else:
        result = _edit_tg(
            msg.chat.tg_user_id, msg.tg_message_id, _esc(new_text), org=msg.chat.organization
        )

    if not result.get('ok'):
        err = (result.get('description') or 'невідома помилка Telegram')
        # той самий текст — Telegram відмовляє 'message is not modified', це не помилка
        if 'not modified' not in err.lower():
            logger.warning('edit_message: TG error msg %s: %s', msg.pk, result)
            return _tg_msg_fail(f'Telegram: {err[:200]}')

    msg.text = new_text
    msg.save(update_fields=['text'])
    return render(request, _items_template(mobile), {'chat': msg.chat, 'messages': [msg]})


@login_required
@_require_telegram_plan
@require_POST
def delete_message(request, pk):
    """Видалення нашого повідомлення з Telegram і CRM. Якщо Telegram відмовляє
    (старіше 48 год / вже видалене) — за прапорцем ?crm_only=1 прибираємо лише з CRM."""
    msg = get_object_or_404(
        TelegramMessage, pk=pk, chat__organization=request.organization
    )
    if msg.direction != TelegramMessage.Direction.OUT:
        return _tg_msg_fail('Видаляти можна лише наші повідомлення')

    crm_only = request.POST.get('crm_only') == '1'
    if msg.tg_message_id and not crm_only:
        result = _delete_tg(msg.chat.tg_user_id, msg.tg_message_id, org=msg.chat.organization)
        if not result.get('ok'):
            err = (result.get('description') or 'невідома помилка Telegram')
            logger.warning('delete_message: TG error msg %s: %s', msg.pk, result)
            # 409 → фронт запропонує «прибрати лише з CRM»
            return _tg_msg_fail(
                f'Telegram не дає видалити ({err[:120]}). Прибрати лише з CRM?', status=409
            )

    msg.delete()
    return HttpResponse('')  # порожньо → htmx прибирає бульбашку


# ── Прив'язати до клієнта ─────────────────────────────────────────────────────

@login_required
@_require_telegram_plan
@require_POST
def link_client(request, pk):
    """Привʼязати/перепривʼязати/відвʼязати клієнта від Telegram-чату.

    POST: client_id=<id> — привʼязати або перепривʼязати на іншого клієнта.
    POST: action=unlink — відвʼязати (client=None), бот переходить у неверифікований режим.
    """
    chat = get_object_or_404(TelegramChat, pk=pk, organization=request.organization)
    action = request.POST.get('action')
    client_id = request.POST.get('client_id')
    previous_client = chat.client

    if action == 'unlink':
        if chat.client:
            chat.client = None
            chat.save(update_fields=['client'])
            _send_tg(
                chat.tg_user_id,
                'ℹ️ Адміністратор відвʼязав ваш акаунт. Ви більше не верифіковані.',
                _remove_keyboard(),
                org=chat.organization,
            )
            messages.success(request, f'Чат відвʼязано від клієнта «{previous_client}».')
    elif client_id:
        from apps.clients.models import Client
        client = get_object_or_404(Client, pk=client_id, organization=request.organization)
        chat.client = client
        chat.save(update_fields=['client'])
        if previous_client and previous_client.pk != client.pk:
            messages.success(request, f'Чат перепривʼязано: «{previous_client}» → «{client}».')
            _send_tg(
                chat.tg_user_id,
                f'ℹ️ Ваш акаунт перевʼязано адміністратором на іншого клієнта: <b>{_esc(client)}</b>.',
                _main_menu_keyboard(),
                org=chat.organization,
            )
        else:
            _send_tg(
                chat.tg_user_id,
                '✅ Вас верифіковано! Оберіть потрібний розділ у меню нижче.',
                _main_menu_keyboard(),
                org=chat.organization,
            )

    return redirect('tg:detail', pk=chat.pk)


# ── Запросити незареєстрованого юзера на реєстрацію через бота ────────────────

@login_required
@_require_telegram_plan
@require_POST
def invite_register(request, pk):
    """Шле в TG-чат запрошення-кнопку "Розпочати реєстрацію".

    Працює тільки для чатів без привʼязаного клієнта (інакше дублюватиме клієнтів).
    Після натискання кнопки в TG юзер проходить онбординг (контакт → імʼя → прізвище →
    кличка → вид) і автоматично переходить у booking flow.
    """
    chat = get_object_or_404(TelegramChat, pk=pk, organization=request.organization)
    if chat.client:
        messages.warning(request, 'Цей чат вже привʼязаний до клієнта.')
        return redirect('tg:detail', pk=chat.pk)

    result = _onboarding_send_invite(chat)
    if not result.get('ok'):
        err = (result.get('description') or 'невідома помилка')[:200]
        messages.error(request, f'Не вдалось відправити запрошення: {err}')
        logger.warning('invite_register: TG error for chat %s: %s', chat.pk, result)
    else:
        TelegramMessage.objects.create(
            chat=chat,
            direction=TelegramMessage.Direction.OUT,
            text='[Запрошення на реєстрацію]',
            is_read=True,
            sent_by=request.user,
            tg_message_id=result.get('result', {}).get('message_id'),
        )
        chat.last_message_at = timezone.now()
        chat.save(update_fields=['last_message_at'])
        messages.success(request, 'Запрошення відправлено в Telegram.')
    return redirect('tg:detail', pk=chat.pk)


# ── Відправити PDF рахунку в Telegram ────────────────────────────────────────

@login_required
@_require_telegram_plan
@require_POST
def send_invoice_pdf(request, invoice_pk):
    from django.template.loader import render_to_string
    from apps.billing.models import Invoice

    from apps.billing.views import dostupni_rakhunky
    invoice = get_object_or_404(dostupni_rakhunky(request), pk=invoice_pk)

    tg_chats = list(invoice.client.tg_chats.all())
    if not tg_chats:
        messages.error(request, f'Клієнт {invoice.client} не прив\'язаний до Telegram.')
        return redirect('billing:detail', pk=invoice_pk)

    try:
        lines = invoice.lines.select_related('service', 'product').all()
        html_string = render_to_string('billing/pdf.html', {
            'invoice': invoice,
            'lines': lines,
            'clinic': request.organization,
            'request': request,
        })
        pdf_bytes = _generate_pdf(html_string, request.build_absolute_uri('/'))
    except Exception as e:
        messages.error(request, f'Помилка генерації PDF: {e}')
        return redirect('billing:detail', pk=invoice_pk)

    filename = f'invoice-{invoice.pk}.pdf'
    caption = f'Рахунок #{invoice.pk} · {invoice.total} ₴'
    sent = 0
    for tg_chat in tg_chats:
        result = _send_tg_document(tg_chat.tg_user_id, pdf_bytes, filename, caption, org=tg_chat.organization)
        if result.get('ok'):
            TelegramMessage.objects.create(
                chat=tg_chat,
                direction=TelegramMessage.Direction.OUT,
                text=f'[PDF] {caption}',
                tg_message_id=result.get('result', {}).get('message_id'),
                sent_by=request.user,
                is_read=True,
            )
            tg_chat.last_message_at = timezone.now()
            tg_chat.save(update_fields=['last_message_at'])
            sent += 1

    if sent:
        messages.success(request, f'PDF рахунку #{invoice.pk} відправлено в Telegram ({sent} чат(ів)).')
    else:
        messages.error(request, 'Telegram помилка: не вдалось відправити жодному чату.')

    return redirect('billing:detail', pk=invoice_pk)


# ── Відправити PDF протоколу прийому в Telegram ───────────────────────────────

@login_required
@_require_telegram_plan
@require_POST
def send_visit_pdf(request, visit_pk):
    from django.template.loader import render_to_string
    from apps.clients.models import Visit

    visit = get_object_or_404(
        Visit.objects.select_related('patient__client'),
        pk=visit_pk,
        patient__client__organization=request.organization,
    )
    patient = visit.patient

    tg_chats = list(patient.client.tg_chats.all())
    if not tg_chats:
        messages.error(request, f'Клієнт {patient.client} не прив\'язаний до Telegram.')
        return redirect('clients:patient_detail', pk=patient.pk)

    try:
        html_string = render_to_string('clients/visit_pdf.html', {
            'visit': visit,
            'patient': patient,
            'clinic': request.organization,
            'request': request,
        })
        pdf_bytes = _generate_pdf(html_string, request.build_absolute_uri('/'))
    except Exception as e:
        messages.error(request, f'Помилка генерації PDF: {e}')
        return redirect('clients:patient_detail', pk=patient.pk)

    filename = f'visit-{patient.name}-{visit.date:%d%m%Y}.pdf'
    caption = f'Протокол прийому · {patient.name} · {visit.date:%d.%m.%Y}'
    sent = 0
    for tg_chat in tg_chats:
        result = _send_tg_document(tg_chat.tg_user_id, pdf_bytes, filename, caption, org=tg_chat.organization)
        if result.get('ok'):
            TelegramMessage.objects.create(
                chat=tg_chat,
                direction=TelegramMessage.Direction.OUT,
                text=f'[PDF] {caption}',
                tg_message_id=result.get('result', {}).get('message_id'),
                sent_by=request.user,
                is_read=True,
            )
            tg_chat.last_message_at = timezone.now()
            tg_chat.save(update_fields=['last_message_at'])
            sent += 1

    if sent:
        messages.success(request, f'PDF протоколу відправлено в Telegram ({sent} чат(ів)).')
    else:
        messages.error(request, 'Telegram помилка: не вдалось відправити жодному чату.')

    return redirect('clients:patient_detail', pk=patient.pk)


# ── Відправити PDF УЗД в Telegram ──────────────────────────────────────────

@login_required
@_require_telegram_plan
@require_POST
def send_ultrasound_pdf(request, report_pk):
    from django.template.loader import render_to_string
    from apps.clients.models import UltrasoundReport

    report = get_object_or_404(
        UltrasoundReport.objects.select_related('patient__client', 'doctor'),
        pk=report_pk,
        patient__client__organization=request.organization,
    )
    patient = report.patient

    tg_chats = list(patient.client.tg_chats.all())
    if not tg_chats:
        messages.error(request, f'Клієнт {patient.client} не прив\'язаний до Telegram.')
        return redirect('clients:patient_detail', pk=patient.pk)

    try:
        from apps.clients.uzd_foto import znimky_dlia_pdf
        html_string = render_to_string('clients/ultrasound_pdf.html', {
            'report': report,
            'patient': patient,
            'client': patient.client,
            'clinic': request.organization,
            'request': request,
            'znimky': znimky_dlia_pdf(report),
        })
        pdf_bytes = _generate_pdf(html_string, request.build_absolute_uri('/'))
    except Exception as e:
        messages.error(request, f'Помилка генерації PDF: {e}')
        return redirect('clients:patient_detail', pk=patient.pk)

    filename = f'uzd-{patient.name}-{report.date:%d%m%Y}.pdf'
    caption = f'Протокол УЗД · {patient.name} · {report.date:%d.%m.%Y}'
    sent = 0
    for tg_chat in tg_chats:
        result = _send_tg_document(tg_chat.tg_user_id, pdf_bytes, filename, caption, org=tg_chat.organization)
        if result.get('ok'):
            TelegramMessage.objects.create(
                chat=tg_chat,
                direction=TelegramMessage.Direction.OUT,
                text=f'[PDF] {caption}',
                tg_message_id=result.get('result', {}).get('message_id'),
                sent_by=request.user,
                is_read=True,
            )
            tg_chat.last_message_at = timezone.now()
            tg_chat.save(update_fields=['last_message_at'])
            sent += 1

    if sent:
        messages.success(request, f'PDF протоколу УЗД відправлено в Telegram ({sent} чат(ів)).')
    else:
        messages.error(request, 'Не вдалось відправити — Telegram помилка.')

    return redirect('clients:patient_detail', pk=patient.pk)


# ── Відправити PDF бланку аналізу в Telegram ────────────────────────────────

@login_required
@_require_telegram_plan
@require_POST
def send_lab_pdf(request, lab_pk):
    """Бланк аналізу (біохімія, ЗАК, сеча…) — той самий PDF, що «Друк» (Катя 20.11: «є тільки PDF, переслати
    в телеграм нема»). Повертає туди, звідки натиснули (`next`: бланк, чат), інакше — у картку пацієнта."""
    from django.urls import reverse
    from django.utils.http import url_has_allowed_host_and_scheme
    from apps.clients.models import LabResult
    from apps.clients.views_lab import render_lab_pdf

    lab = get_object_or_404(
        LabResult.objects.select_related('patient__client'),
        pk=lab_pk,
        patient__client__organization=request.organization,
    )
    patient = lab.patient
    back = request.POST.get('next', '')
    if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        back = reverse('clients:patient_detail', args=[patient.pk])

    tg_chats = list(patient.client.tg_chats.all())
    if not tg_chats:
        messages.error(request, f'Клієнт {patient.client} не прив\'язаний до Telegram.')
        return redirect(back)

    try:
        pdf_bytes = render_lab_pdf(request, lab)
    except Exception as e:
        messages.error(request, f'Помилка генерації PDF: {e}')
        return redirect(back)

    filename = f'analiz-{patient.name}-{lab.date:%d%m%Y}.pdf'
    caption = f'{lab.display_title} · {patient.name} · {lab.date:%d.%m.%Y}'
    sent, errors = 0, []
    for tg_chat in tg_chats:
        try:   # підпис іде з parse_mode=HTML — «<5» чи «&» у назві не мають ламати відправку
            result = _send_tg_document(tg_chat.tg_user_id, pdf_bytes, filename, html.escape(f'🔬 {caption}'),
                                       org=tg_chat.organization)
        except Exception as e:
            result = {'ok': False, 'description': str(e)}
        if result.get('ok'):
            TelegramMessage.objects.create(
                chat=tg_chat,
                direction=TelegramMessage.Direction.OUT,
                text=f'[PDF] {caption}',
                tg_message_id=result.get('result', {}).get('message_id'),
                sent_by=request.user,
                is_read=True,
            )
            tg_chat.last_message_at = timezone.now()
            tg_chat.save(update_fields=['last_message_at'])
            sent += 1
        elif result.get('description'):
            errors.append(result['description'])

    if sent:
        messages.success(request, f'«{lab.display_title}» відправлено в Telegram ({sent} чат(ів)).')
    else:
        messages.error(request, 'Telegram помилка: не вдалось відправити жодному чату.'
                       + (f' Відповідь Telegram: {errors[0]}' if errors else ''))
    return redirect(back)


# ── Відправити фото аналізу в Telegram ──────────────────────────────────────

@login_required
@_require_telegram_plan
@require_POST
def send_analysis_photo(request, analysis_pk):
    from apps.clients.models import PatientAnalysis

    analysis = get_object_or_404(
        PatientAnalysis.objects.select_related('patient__client'),
        pk=analysis_pk,
        patient__client__organization=request.organization,
    )
    patient = analysis.patient

    tg_chats = list(patient.client.tg_chats.all())
    if not tg_chats:
        messages.error(request, f'Клієнт {patient.client} не прив\'язаний до Telegram.')
        return redirect('clients:patient_detail', pk=patient.pk)

    photo_path = str(settings.MEDIA_ROOT / analysis.image.name)
    caption = f'🔬 {analysis.title}\n📅 {analysis.date:%d.%m.%Y}'
    if analysis.notes:
        caption += f'\n📝 {analysis.notes}'

    filename = analysis.image.name.split('/')[-1]
    ext = filename.lower().rsplit('.', 1)[-1] if '.' in filename else ''
    is_video = ext in ('mp4', 'mov', 'avi', 'mkv', 'webm', '3gp', 'm4v')

    if not analysis.is_image:
        # Файл/документ/відео — читаємо байти один раз наперед, sendPhoto їх не приймає.
        with analysis.image.open('rb') as f:
            file_bytes = f.read()

    sent = 0
    for tg_chat in tg_chats:
        if analysis.is_image:
            result = _send_tg_photo(tg_chat.tg_user_id, photo_path, caption, org=tg_chat.organization)
            media_type = 'photo'
        elif is_video:
            result = _send_tg_video_upload(tg_chat.tg_user_id, file_bytes, filename, caption=caption, org=tg_chat.organization)
            media_type = 'video'
        else:
            result = _send_tg_document_upload(tg_chat.tg_user_id, file_bytes, filename, caption=caption, org=tg_chat.organization)
            media_type = 'document'

        if result.get('ok'):
            msg = TelegramMessage(
                chat=tg_chat,
                direction=TelegramMessage.Direction.OUT,
                text=caption,
                media_type=media_type,
                tg_message_id=result.get('result', {}).get('message_id'),
                sent_by=request.user,
                is_read=True,
            )
            if analysis.is_image:
                with analysis.image.open('rb') as f:
                    saved_bytes = f.read()
            else:
                saved_bytes = file_bytes
            msg.media_file.save(filename, ContentFile(saved_bytes), save=False)
            msg.save()
            tg_chat.last_message_at = timezone.now()
            tg_chat.save(update_fields=['last_message_at'])
            sent += 1

    if sent:
        messages.success(request, f'Аналіз «{analysis.title}» відправлено в Telegram ({sent} чат(ів)).')
    else:
        messages.error(request, 'Telegram помилка: не вдалось відправити жодному чату.')

    return redirect('clients:patient_detail', pk=patient.pk)


# ── Реєстрація webhook у Telegram ────────────────────────────────────────────

@login_required
@_require_telegram_plan
@require_POST
def set_webhook(request):
    """Реєструє webhook поточної організації в Telegram API."""
    from django.urls import reverse
    back = reverse('clinic:settings') + '#telegram'
    if not request.user.is_admin():
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied
    org = request.organization
    if not org or not org.telegram_bot_token:
        messages.error(request, 'Спочатку збережіть Telegram Bot Token у налаштуваннях.')
        return redirect(back)

    base_url = _get_base_url() or request.build_absolute_uri('/').rstrip('/')
    webhook_url = f'{base_url}/tg/webhook/{org.slug}/'

    # Генеруємо secret_token для верифікації підпису Telegram
    import secrets as _secrets
    secret_token = _secrets.token_hex(32)

    token = org.telegram_bot_token
    try:
        resp = requests.post(
            f'https://api.telegram.org/bot{token}/setWebhook',
            json={'url': webhook_url, 'secret_token': secret_token},
            timeout=10,
        )
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning('set_webhook org=%s: %s', org.pk, type(exc).__name__)
        messages.error(request, 'Telegram не відповів. Спробуйте ще раз за хвилину.')
        return redirect(back)
    if data.get('ok'):
        org.webhook_secret = secret_token
        org.save(update_fields=['webhook_secret'])
        messages.success(request, f'Webhook зареєстровано: {webhook_url}')
    elif data.get('error_code') in (401, 404):
        messages.error(request, 'Telegram не впізнав токен. Перевірте, що скопіювали його з @BotFather повністю.')
    else:
        messages.error(request, f'Помилка Telegram: {data.get("description", "невідома")}')

    return redirect(back)


# ──────────────────────────────────────────────
# Broadcast (розсилка)
# ──────────────────────────────────────────────

def _can_broadcast(request):
    """Розсилки — адміністратор або роль із галочкою «Розсилки» в «Доступі до меню»
    (до 01.11.2026 галочка нічого не робила: розсилки відкривались лише адміну)."""
    org = request.organization
    return request.user.is_admin() or (org is not None and org.can_see_menu(request.user.role, 'broadcast'))


@login_required
def broadcast_list(request):
    from django.http import HttpResponseForbidden
    if not _can_broadcast(request):
        return HttpResponseForbidden('Немає доступу до розсилок')
    from .models import Broadcast, TelegramChat
    org = request.organization
    broadcasts = Broadcast.objects.filter(organization=org).select_related('created_by')
    chat_count = TelegramChat.objects.filter(organization=org).count()
    return render(request, 'tg/broadcast_list.html', {
        'broadcasts': broadcasts,
        'chat_count': chat_count,
    })


@login_required
def broadcast_create(request):
    from django.http import HttpResponseForbidden
    if not _can_broadcast(request):
        return HttpResponseForbidden('Немає доступу до розсилок')
    from .models import Broadcast, TelegramChat
    org = request.organization
    chat_count = TelegramChat.objects.filter(organization=org).count()

    if request.method == 'POST':
        text = request.POST.get('text', '').strip()
        try:
            cooldown_days = max(0, int(request.POST.get('cooldown_days', 0)))
        except (ValueError, TypeError):
            cooldown_days = 0

        if not text:
            messages.error(request, 'Текст не може бути порожнім')
            return render(request, 'tg/broadcast_form.html', {
                'text': text, 'cooldown_days': cooldown_days, 'chat_count': chat_count,
            })

        broadcast = Broadcast.objects.create(
            text=text,
            cooldown_days=cooldown_days,
            organization=org,
            created_by=request.user,
            status=Broadcast.Status.DRAFT,
        )

        if request.POST.get('action') == 'send':
            from .broadcast_tasks import send_broadcast
            send_broadcast.delay(broadcast.pk)
            messages.success(request, f'Розсилку запущено — {chat_count} отримувачів')
            return redirect('tg:broadcast_detail', pk=broadcast.pk)

        messages.success(request, 'Чернетку збережено')
        return redirect('tg:broadcast_detail', pk=broadcast.pk)

    return render(request, 'tg/broadcast_form.html', {'chat_count': chat_count, 'cooldown_days': 0})


@login_required
def broadcast_detail(request, pk):
    from django.http import HttpResponseForbidden
    if not _can_broadcast(request):
        return HttpResponseForbidden('Немає доступу до розсилок')
    from .models import Broadcast, BroadcastRecipient
    broadcast = get_object_or_404(Broadcast, pk=pk, organization=request.organization)
    skipped = broadcast.recipients.filter(status=BroadcastRecipient.Status.SKIPPED).count()
    return render(request, 'tg/broadcast_detail.html', {
        'broadcast': broadcast,
        'skipped': skipped,
    })


@login_required
def broadcast_send(request, pk):
    """Відправити вже збережену чернетку."""
    from django.http import HttpResponseForbidden
    if not _can_broadcast(request):
        return HttpResponseForbidden('Немає доступу до розсилок')
    from .models import Broadcast, TelegramChat
    if request.method != 'POST':
        return redirect('tg:broadcast_detail', pk=pk)
    chat_count = TelegramChat.objects.filter(organization=request.organization).count()
    # Атомарний перехід draft→sending щоб уникнути паралельних .delay() через double-click.
    with transaction.atomic():
        broadcast = get_object_or_404(
            Broadcast.objects.select_for_update(),
            pk=pk, organization=request.organization,
        )
        if broadcast.status != Broadcast.Status.DRAFT:
            messages.warning(request, 'Розсилка вже відправляється або завершена')
            return redirect('tg:broadcast_detail', pk=pk)
        broadcast.status = Broadcast.Status.SENDING
        broadcast.save(update_fields=['status'])
    from .broadcast_tasks import send_broadcast
    send_broadcast.delay(broadcast.pk)
    messages.success(request, f'Розсилку запущено — {chat_count} отримувачів')
    return redirect('tg:broadcast_detail', pk=pk)


def _bez_avatarky():
    """Аватарки нема — 204 з кешем браузера на 10 хв. <img> так само падає в onerror → літера."""
    return HttpResponse(status=204, headers={'Cache-Control': 'private, max-age=600'})


@login_required
def chat_avatar(request, pk):
    """Проксі аватарки з Telegram — щоб не світити токен бота у браузері.

    Нема або Telegram не віддав — 204, не 404 (17.12.2026): стрічка чатів просить аватарки на кожному
    оновленні, і 404 застарілих file_id з однієї адреси склались у бан fail2ban `nginx-4xx-flood`
    (25 за 2 хв) — клініку на годину відрізало від CRM. Невдача теж кешується: інакше кожне оновлення
    знову йшло в Telegram (до 25 с на запит)."""
    from django.core.cache import cache

    chat = get_object_or_404(TelegramChat, pk=pk, organization=request.organization)
    if not chat.avatar_file_id:
        return _bez_avatarky()

    cache_key = f'tg_avatar_{chat.pk}_{chat.avatar_file_id}'
    cached = cache.get(cache_key)
    if cached:
        return HttpResponse(
            cached['data'],
            content_type=cached['content_type'],
            headers={'Cache-Control': 'public, max-age=86400'},
        )
    miss_key = f'tg_avatar_miss_{chat.pk}_{chat.avatar_file_id}'
    if cache.get(miss_key):
        return _bez_avatarky()

    token = _get_token(chat.organization)
    try:
        info = requests.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={'file_id': chat.avatar_file_id},
            timeout=10,
        ).json()
        if not info.get('ok'):
            if info.get('error_code') == 400:
                # «wrong file_id»: фото змінили чи прибрали. Стираємо — стрічка перестане його просити,
                # а наступне повідомлення клієнта підтягне свіже (_fetch_avatar_file_id у вебхуку).
                TelegramChat._base_manager.filter(
                    pk=chat.pk, avatar_file_id=chat.avatar_file_id).update(avatar_file_id='')
            cache.set(miss_key, 1, timeout=600)
            return _bez_avatarky()
        file_path = info['result']['file_path']
        resp = requests.get(
            f"https://api.telegram.org/file/bot{token}/{file_path}",
            timeout=15,
            stream=True,
        )
        if not resp.ok:
            cache.set(miss_key, 1, timeout=600)
            return _bez_avatarky()
        data = resp.content
        content_type = resp.headers.get('Content-Type', 'image/jpeg')
        cache.set(cache_key, {
            'data': data,
            'content_type': content_type,
        }, timeout=3600)
        return HttpResponse(
            data,
            content_type=content_type,
            headers={'Cache-Control': 'public, max-age=86400'},
        )
    except Exception:
        cache.set(miss_key, 1, timeout=600)
        return _bez_avatarky()
