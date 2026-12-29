"""Дії з листуванням у Telegram — одні на всіх, хто пише клієнтам від імені клініки: сторінки CRM (views.py) і «Чат Kizuna»
в апці Чорномур (chornomur_api.py). Що можна, межі файлів і як читати відмову Telegram — лише тут, щоб правила двох місць
не розійшлися (Олег 29.12.2026).

Самі запити до Telegram (_send_tg та сусіди) — у views.py: ними користуються ще бот, розсилки й нагадування. Тому views
беремо всередині функцій: він сам імпортує цей модуль."""
import logging
import re

import requests
from django.core.files.base import ContentFile
from django.db.models import F, Max, Q
from django.utils import timezone

from .models import TelegramChat, TelegramMessage

logger = logging.getLogger(__name__)

NEVIDOMO = 'Telegram не відповів — могло й дійти. Перевірте чат, перш ніж слати ще раз'
NE_VIDPOVIV = 'Telegram не відповів — спробуйте ще раз'  # правка й видалення: повторити їх безпечно

# Часті відмови Telegram — людською мовою; решту показуємо, як відповів сам Telegram.
_VIDMOVY = (
    ('bot was blocked', 'клієнт заблокував бота — написати йому не вийде'),
    ('user is deactivated', 'акаунт клієнта в Telegram видалено'),
    ('chat not found', 'Telegram не знаходить цього чату'),
    ('caption is too long', 'задовгий підпис до файла — межа Telegram 1024 знаки'),
    ('message is too long', 'задовге повідомлення — межа Telegram 4096 знаків'),
    ('too many requests', 'забагато повідомлень поспіль — зачекайте хвилину'),
    ('message to edit not found', 'цього повідомлення в Telegram уже нема'),
    ('message to delete not found', 'цього повідомлення в Telegram уже нема'),
    ("message can't be edited", 'це повідомлення вже не можна змінити'),
    ("message can't be deleted", 'повідомлення старше за 48 годин'),
)


class Vidmova(Exception):
    """Дія не вийшла. tekst — людині; status — код відповіді; nevidomo — Telegram не відповів, могло й дійти;
    lyshe_crm — у Telegram видалити не можна, але можна прибрати з CRM."""

    def __init__(self, tekst, status=422, nevidomo=False, lyshe_crm=False):
        super().__init__(tekst)
        self.tekst, self.status, self.nevidomo, self.lyshe_crm = tekst, status, nevidomo, lyshe_crm


def _telegram(zapyt, *args, **kwargs):
    """Запит до Telegram. Зрив зв'язку — відповідь без опису, а не виняток: чи дійшло, ми не знаємо. Текст винятку в журнал
    не пишемо — у ньому адреса запиту, а в ній токен бота."""
    try:
        return zapyt(*args, **kwargs)
    except (requests.RequestException, ValueError) as exc:  # ValueError — відповідь не JSON
        logger.warning('%s: %s', getattr(zapyt, '__name__', 'telegram'), type(exc).__name__)
        return {'ok': False}


def _vidmova(result, koly_nevidomo=NE_VIDPOVIV):
    """Відповідь Telegram {'ok': False, …} → Vidmova. Справжня відмова має опис чи код; без них (зрив) і з кодом 5xx
    запит міг і спрацювати."""
    kod, opys = result.get('error_code') or 0, str(result.get('description') or '')
    if kod >= 500 or not (kod or opys):
        return Vidmova(koly_nevidomo, status=502, nevidomo=True)
    nyzhnii = opys.lower()
    liudske = next((ukr for shmatok, ukr in _VIDMOVY if shmatok in nyzhnii), None)
    return Vidmova(f'Telegram: {liudske or opys[:200] or "невідома помилка"}')


def perevirty(tekst, media):
    """Чи є що слати і чи вміститься файл у межі Telegram. Не так — Vidmova; до Telegram ще нічого не пішло."""
    from . import views as v
    if not tekst and not media:
        raise Vidmova('Порожнє повідомлення', status=400)
    if media:
        cap = v.MAX_PHOTO_BYTES if (media.content_type or '').startswith('image/') else v.MAX_FILE_BYTES
        if media.size > cap:
            raise Vidmova('Файл завеликий: {:.1f} МБ, ліміт Telegram — {} МБ.'.format(media.size / 1048576, cap // 1048576))


def nadislaty(chat, avtor, tekst, media=None, vidpovid_pk=None):
    """Текст або файл із підписом — клієнту в Telegram і рядком у листування CRM. Повертає TelegramMessage або кидає
    Vidmova: тоді в CRM нічого не записано."""
    from . import views as v
    tekst = (tekst or '').strip()
    perevirty(tekst, media)

    msg = TelegramMessage(
        chat=chat,
        direction=TelegramMessage.Direction.OUT,
        is_read=True,
        sent_by=avtor,
        text=tekst,
    )

    # Відповідь на обране повідомлення — лише з цього ж чату і лише на підтверджене Telegram.
    # Оригінал устигли видалити — повідомлення йде звичайним, як і в самому Telegram.
    reply_tg_id = None
    vidpovid_pk = str(vidpovid_pk or '').strip()
    if re.fullmatch(r'[0-9]{1,18}', vidpovid_pk):
        target = chat.messages.filter(pk=int(vidpovid_pk), tg_message_id__isnull=False).first()
        if target:
            reply_tg_id = target.tg_message_id
            msg.reply_to = target
            msg.reply_quote = {
                'ours': target.direction == TelegramMessage.Direction.OUT,
                'text': target.quote_text,
            }

    file_bytes = None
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
            result = _telegram(
                v._send_tg_photo_upload, chat.tg_user_id, file_bytes, filename, caption=tekst, org=chat.organization,
                reply_to_message_id=reply_tg_id,
            )
            msg.media_type = 'photo'
        elif is_video:
            result = _telegram(
                v._send_tg_video_upload, chat.tg_user_id, file_bytes, filename, caption=tekst, org=chat.organization,
                reply_to_message_id=reply_tg_id,
            )
            msg.media_type = 'video'
            msg.media_filename = filename
        else:
            result = _telegram(
                v._send_tg_document_upload, chat.tg_user_id, file_bytes, filename, content_type=content_type,
                caption=tekst, org=chat.organization, reply_to_message_id=reply_tg_id,
            )
            msg.media_type = 'document'
            msg.media_filename = filename
    else:
        # _esc: без екранування текст із '<' («температура <39») Telegram відхиляє.
        result = _telegram(v._send_tg, chat.tg_user_id, v._esc(tekst), org=chat.organization, reply_to_message_id=reply_tg_id)

    # Telegram відмовив (клієнт заблокував бота, чат недоступний тощо) — не зберігаємо як OUT.
    if not result.get('ok'):
        logger.warning('nadislaty: Telegram відмовив, чат %s: %s', chat.pk, result)
        raise _vidmova(result, NEVIDOMO)

    msg.tg_message_id = result.get('result', {}).get('message_id')
    if media:
        msg.media_file.save(filename, ContentFile(file_bytes), save=False)
    msg.save()
    chat.last_message_at = timezone.now()
    chat.save(update_fields=['last_message_at'])
    return msg


def redahuvaty(msg, tekst):
    """Змінити текст (або підпис файла) нашого повідомлення в Telegram і в CRM — лише підтвердженого Telegram."""
    from . import views as v
    if msg.direction != TelegramMessage.Direction.OUT:
        raise Vidmova('Редагувати можна лише наші повідомлення')
    if not msg.tg_message_id:
        raise Vidmova('Повідомлення не підтверджене Telegram — нема що редагувати')
    tekst = (tekst or '').strip()
    if not tekst:
        raise Vidmova('Порожній текст. Щоб прибрати повідомлення — видаліть його')

    result = _telegram(
        v._edit_tg_caption if msg.media_type else v._edit_tg,
        msg.chat.tg_user_id, msg.tg_message_id, v._esc(tekst), org=msg.chat.organization,
    )
    # той самий текст — Telegram відмовляє 'message is not modified', це не помилка
    if not result.get('ok') and 'not modified' not in str(result.get('description') or '').lower():
        logger.warning('redahuvaty: Telegram відмовив, повідомлення %s: %s', msg.pk, result)
        raise _vidmova(result)

    msg.text = tekst
    msg.save(update_fields=['text'])
    return msg


def vydalyty(msg, lyshe_crm=False):
    """Видалити наше повідомлення з Telegram і з CRM. Telegram не дає (старіше 48 год, уже стерте) — Vidmova з lyshe_crm:
    людина вирішує, чи прибрати його лише з CRM."""
    from . import views as v
    if msg.direction != TelegramMessage.Direction.OUT:
        raise Vidmova('Видаляти можна лише наші повідомлення')

    if msg.tg_message_id and not lyshe_crm:
        result = _telegram(v._delete_tg, msg.chat.tg_user_id, msg.tg_message_id, org=msg.chat.organization)
        if not result.get('ok'):
            logger.warning('vydalyty: Telegram відмовив, повідомлення %s: %s', msg.pk, result)
            vidmova = _vidmova(result)
            if vidmova.nevidomo:
                raise vidmova
            prychyna = vidmova.tekst.removeprefix('Telegram: ')[:120]
            raise Vidmova(f'Telegram не дає видалити ({prychyna}). Прибрати лише з CRM?', status=409, lyshe_crm=True)

    chat_pk = msg.chat_id
    msg.delete()
    # Рядка вже нема — чат мітимо зміненим самі (порожня правка дає рядку нову версію), інакше «Чат Kizuna» в Чорномурі
    # не дізнається, що тут щось стерли (chornomur_api.zminy).
    TelegramChat._base_manager.filter(pk=chat_pk).update(last_message_at=F('last_message_at'))


def prochytano(chat, do=None):
    """Позначити вхідні прочитаними; do — лише до цього повідомлення включно (новіші людина ще не бачила)."""
    vkhidni = chat.messages.filter(direction=TelegramMessage.Direction.IN, is_read=False)
    if do:
        vkhidni = vkhidni.filter(pk__lte=do)
    return vkhidni.update(is_read=True)


def neprochytane(chat):
    """«Позначити непрочитаним», як у Telegram: останнє повідомлення клієнта знову непрочитане."""
    ostannie = chat.messages.filter(direction=TelegramMessage.Direction.IN).order_by('-id').values_list('pk', flat=True).first()
    if ostannie:
        chat.messages.filter(pk=ostannie).update(is_read=False)


def znaity_chaty(org, q):
    """Пошук чатів: ім'я в Telegram, клієнт, телефон, кличка, а від трьох літер — і текст листування.
    Повертає (номери чатів, чи є серед них знайдені лише за текстом)."""
    za_imenem = set(
        TelegramChat.objects.filter(organization=org).filter(
            Q(tg_first_name__icontains=q) |
            Q(tg_last_name__icontains=q) |
            Q(tg_username__icontains=q) |
            Q(client__first_name__icontains=q) |
            Q(client__last_name__icontains=q) |
            Q(client__phone__icontains=q) |
            Q(client__patients__name__icontains=q)
        ).values_list('pk', flat=True).distinct()
    )
    # Текст листування — окремим запитом, щоб зайвий JOIN не задвоював лічильник непрочитаних. Збігів багато — беремо
    # чати з найсвіжішими.
    za_tekstom = set()
    if len(q) >= 3:
        za_tekstom = set(
            TelegramMessage.objects.filter(chat__organization=org, text__icontains=q)
            .values('chat_id').annotate(ostannie=Max('pk')).order_by('-ostannie').values_list('chat_id', flat=True)[:200]
        )
    return za_imenem | za_tekstom, bool(za_tekstom - za_imenem)
