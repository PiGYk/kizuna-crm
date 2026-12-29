"""«Чат Kizuna» в апці Чорномур: листування клініки з клієнтами (Олег 29.12.2026: «щоб Катя могла, не виходячи з Чорномура,
відписувати клієнтам через бота, як у CRM»).

Входу в CRM тут нема. Пускаємо лише з адрес CHORNOMUR_CHAT_ADRESY і лише з ключем (у CRM — тільки його SHA-256), клініка й
автор відповідей задані кодом, із запиту їх не обрати. Правила листування — спільні зі сторінками CRM (lystuvannia.py).
Текстів та імен клієнтів у журнал не пишемо.

Адреси — /api/chornomur/chat/…, відповідь — JSON {"ok": true, …} або {"ok": false, "pomylka": "…"}; імена полів — як у
«Вхідних» Чорномура, id чату — "kz:<номер>":
  GET  chaty/?do=&skilky=                  список чатів; далі — do=<dali з відповіді>
  POST chaty/                              те саме з пошуком q: рядок адреси осідає в журналах, а в ньому ім'я чи телефон
  GET  chaty/<чат>/?do=<повідомлення>      останні повідомлення або старіші за do; прочитаним НЕ позначає
  GET  fail/<повідомлення>/                файл повідомлення
  GET  zminy/?vid=<курсор>                 які чати змінились відтоді, як узято курсор
  POST chaty/<чат>/nadislaty/              tekst, vidpovid, fail, znak
  POST chaty/<чат>/prochytano/             do — лише до цього повідомлення (необов'язково)
  POST chaty/<чат>/neprochytane/
  POST povidomlennia/<номер>/redahuvaty/   tekst
  POST povidomlennia/<номер>/vydalyty/     lyshe_crm=1 — прибрати лише з CRM
"""
import base64
import functools
import hashlib
import hmac
import html
import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone as utc_zona

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import SuspiciousOperation
from django.db import connection
from django.db.models import Count, Max, Prefetch, Q
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from PIL import Image, ImageOps

from apps.accounts.models import User
from apps.accounts.views import _client_ip, _over_limit
from apps.clients.models import Patient
from apps.clinic.media_serve import vidpovid_failom
from apps.clinic.models import Organization
from apps.clinic.tenant import org_context

from . import lystuvannia
from .lystuvannia import Vidmova
from .models import MitkaVidpravky, TelegramChat, TelegramMessage

logger = logging.getLogger(__name__)

KLINIKA = 1  # Kizuna
AVTOR = 2    # Катя: відповіді з апки підписані нею

# Частота: назва → (запитів, за скільки секунд). Людина стільки не робить; межа — від збою, що почав би слати всім поспіль.
MEZHI = {
    'chytaty': ((300, 60),),
    'dii': ((60, 60),),
    'nadislaty': ((30, 60), (300, 3600)),
}

CHATIV = 50            # рядків списку за раз (skilky — до 100)
POVIDOMLEN = 40        # повідомлень чату за раз (skilky — до 100)
URYVOK = 100           # знаків тексту в рядку списку
MITKA_IDE = 300        # с: відправка довша за найдовше очікування Telegram (відео — 120 с) — її процес не дожив до кінця
MITKY_ZHYVUT = 60      # діб
MINI_PX = 32           # мініатюра — розмита заглушка, поки фото їде
MINI_PIKSELIV = 16_000_000  # фото розпаковуємо цілком, до ~50 МБ пам'яті; більші — без заглушки

VYDY_MEDIA = {'image': 'photo', 'pdf': 'document'}  # решта — як у CRM: photo video voice document sticker contact location
BEZ_FAILA = {'', 'sticker', 'contact', 'location'}
# автовідповіді бота лежать у CRM з розміткою Telegram
ROZMITKA = re.compile(r'</?(?:b|strong|i|em|u|s|code|pre|a|blockquote)(?:\s[^<>]*)?>', re.I)

EPOKHA = datetime(1970, 1, 1, tzinfo=utc_zona.utc)
MIKROSEKUNDA = timedelta(microseconds=1)


# ── Вхід ─────────────────────────────────────────────────────────────────────

def _json(dani, status=200):
    return JsonResponse(dani, status=status, json_dumps_params={'ensure_ascii': False}, headers={'Cache-Control': 'no-store'})


def _pomylka(v):
    dani = {'ok': False, 'pomylka': v.tekst}
    if v.nevidomo:
        dani['nevidomo'] = True
    if v.lyshe_crm:
        dani['lyshe_crm'] = True
    vidpovid = _json(dani, v.status)
    if v.status == 429:
        vidpovid['Retry-After'] = '60'
    return vidpovid


def _kliuch_virnyi(request):
    skhema, _, kliuch = request.headers.get('Authorization', '').partition(' ')
    vidbytok = hashlib.sha256(kliuch.strip().encode()).hexdigest()
    return skhema.lower() == 'bearer' and hmac.compare_digest(vidbytok, settings.CHORNOMUR_CHAT_KEY_SHA256)


def _perevirty_vkhid(request, metod, mezha):
    """Адреса, ключ, частота, клініка й автор — або Vidmova. Ставить request.organization і request.avtor."""
    adresa = _client_ip(request)
    if adresa not in settings.CHORNOMUR_CHAT_ADRESY:
        logger.warning('chornomur: відмова, адреса %s', adresa)
        raise Vidmova('Доступ закрито', status=403)
    if not settings.CHORNOMUR_CHAT_KEY_SHA256:
        raise Vidmova('Чат для Чорномура в CRM вимкнено', status=503)
    if not _kliuch_virnyi(request):
        if _over_limit('chm_api:kliuch', 20, 60):
            raise Vidmova('Забагато спроб — зачекай хвилину', status=429)
        logger.warning('chornomur: відмова, ключ не той')
        raise Vidmova('Ключ не підходить', status=401)
    if request.method not in metod.split():
        raise Vidmova(f'Тут лише {metod}', status=405)
    for skilky, sekund in MEZHI[mezha]:
        if _over_limit(f'chm_api:{mezha}:{sekund}', skilky, sekund):
            raise Vidmova('Забагато запитів — зачекай хвилину', status=429)

    klinika = Organization.objects.filter(pk=KLINIKA, is_active=True).first()
    avtor = User.objects.filter(pk=AVTOR, organization_id=KLINIKA, is_active=True).first()
    if not (klinika and avtor and klinika.can_use_telegram and klinika.can_see_menu(avtor.role, 'telegram')):
        raise Vidmova('У CRM закрито доступ до чатів', status=403)
    request.organization, request.avtor = klinika, avtor


def dostup(metod, mezha):
    """Єдиний вхід кожної адреси: перевірки, клініка в контексті (OrgManager без неї не віддає нічого), помилки — JSON."""
    def obhortka(view):
        @csrf_exempt  # браузера тут нема: замість куки з CSRF — ключ у заголовку
        @functools.wraps(view)
        def vkhid(request, *args, **kwargs):
            try:
                _perevirty_vkhid(request, metod, mezha)
                with org_context(request.organization):
                    return view(request, *args, **kwargs)
            except Vidmova as v:
                return _pomylka(v)
            except (MultiPartParserError, SuspiciousOperation):
                return _pomylka(Vidmova('Кривий запит', status=400))
            except Exception:
                logger.exception('chornomur: %s', view.__name__)
                return _pomylka(Vidmova('Збій у CRM — спробуй ще раз', status=500))
        return vkhid
    return obhortka


def _nomer(znachennia, nazva):
    """Номер із запиту: порожньо — None, не число — відмова."""
    znachennia = (znachennia or '').strip()
    if not znachennia:
        return None
    if not re.fullmatch(r'[0-9]{1,18}', znachennia):
        raise Vidmova(f'{nazva}: потрібен номер', status=400)
    return int(znachennia)


def _skilky(parametry, zvychaino):
    return min(max(_nomer(parametry.get('skilky'), 'skilky') or zvychaino, 1), 100)


def _rozmova(request, pk):
    chat = _chaty(request.organization).filter(pk=pk).first()
    if chat is None:
        raise Vidmova('Такого чату нема', status=404)
    return chat


def _povidomlennia_kliniky(request, pk):
    msg = (TelegramMessage.objects.select_related('chat__client', 'chat__organization', 'sent_by')
           .filter(pk=pk, chat__organization=request.organization).first())
    if msg is None:
        raise Vidmova('Такого повідомлення нема', status=404)
    return msg


# ── Що віддаємо ──────────────────────────────────────────────────────────────

def _sek(chas):
    return int(chas.timestamp()) if chas else None


def _chaty(klinika):
    """Чати клініки, найсвіжіші першими, як у списку CRM; з клієнтом і кличками його тварин."""
    return (
        TelegramChat.objects.filter(organization=klinika)
        .select_related('client', 'organization')
        .prefetch_related(Prefetch('client__patients', Patient.objects.filter(is_archived=False).order_by('name')))
        .annotate(koly=Coalesce('last_message_at', 'created_at'))
        .order_by('-koly', '-pk')
    )


def _shapka(chat):
    imia = f'{chat.tg_first_name} {chat.tg_last_name}'.strip()
    return {
        'id': f'kz:{chat.pk}', 'merezha': 'kz', 'nazva': chat.display_name.strip(),
        'tvaryny': [p.name for p in chat.client.patients.all()] if chat.client else [],
        'tg_imia': imia or (f'@{chat.tg_username}' if chat.tg_username else ''),
        'hrupa': False, 'kliient': bool(chat.client_id),
        **({'spivrobitnyk': True} if chat.is_staff else {}),
    }


def _avtor(msg):
    """Хто з клініки написав; порожньо — бот."""
    return (msg.sent_by.get_full_name() or msg.sent_by.username) if msg.sent_by else ''


def _tekst(msg):
    tekst = msg.text or ''
    if msg.media_type == 'location' and tekst:
        return f'https://www.google.com/maps?q={tekst}'
    if msg.direction == TelegramMessage.Direction.OUT and not msg.sent_by_id and not msg.tg_message_id:
        tekst = html.unescape(ROZMITKA.sub('', tekst))
    return tekst.strip()


def _riadky(chaty):
    """Рядки списку: останнє повідомлення й скільки непрочитаних — двома запитами на всю сторінку."""
    chaty = list(chaty)
    svoi = TelegramMessage.objects.filter(chat__in=[c.pk for c in chaty]).order_by()
    novi = dict(svoi.filter(direction=TelegramMessage.Direction.IN, is_read=False)
                .values_list('chat_id').annotate(n=Count('pk')))
    ostanni = {m.chat_id: m for m in TelegramMessage.objects.select_related('sent_by').filter(
        pk__in=svoi.values('chat_id').annotate(m=Max('pk')).values('m'))}
    riadky = []
    for chat in chaty:
        msg = ostanni.get(chat.pk)
        riadok = {**_shapka(chat), 'ostannie': _sek(chat.koly), 'moie': False, 'khto': '', 'tekst': '', 'media': None,
                  'vydaleno': False}
        if msg:
            tekst = ' '.join(_tekst(msg).split())
            riadok['tekst'] = tekst if len(tekst) <= URYVOK else tekst[:URYVOK - 1] + '…'
            riadok['media'] = VYDY_MEDIA.get(msg.media_type, msg.media_type) or None
            if msg.direction == TelegramMessage.Direction.OUT:
                riadok.update(moie=True, stan=1)
                if msg.sent_by:
                    riadok['avtor'] = _avtor(msg)
        if novi.get(chat.pk):
            riadok['novi'] = novi[chat.pk]
        riadky.append(riadok)
    return riadky


def _lichylnyky(klinika):
    """Угорі списку: скільки чатів із новим і скільки нових повідомлень."""
    n = TelegramMessage.objects.filter(
        chat__organization=klinika, direction=TelegramMessage.Direction.IN, is_read=False,
    ).order_by().aggregate(novi=Count('chat', distinct=True), novykh=Count('pk'))
    return {'novi': {'kz': n['novi']}, 'novykh': {'kz': n['novykh']}}


def _mini(msg):
    """Мініатюра фото {'j': JPEG base64, 'w', 'h'} або None. Лише для фото, які перезібрав сам Telegram або надіслала клініка:
    «картинка» документом (media_type image) — сирий файл сторонньої людини, його тут не розбираємо."""
    if msg.media_type != 'photo':
        return None
    kliuch = f'chm_mini:{msg.pk}'
    gotove = cache.get(kliuch)
    if gotove is None:
        gotove = {}
        try:
            with Image.open(msg.media_file.path, formats=('JPEG', 'PNG', 'WEBP')) as img:
                if img.width * img.height <= MINI_PIKSELIV:
                    # Спершу весь кадр. Зменшення ще під час розпакування (draft, його кличе й thumbnail) у Pillow до 13.0.0
                    # на підробленому JPEG псує пам'ять процесу: CVE-2026-112403, Ревізор 29.12.2026.
                    img.load()
                    mala = ImageOps.exif_transpose(img)
                    mala.thumbnail((MINI_PX, MINI_PX))
                    buf = io.BytesIO()
                    mala.convert('RGB').save(buf, 'JPEG', quality=50)
                    gotove = {'j': base64.b64encode(buf.getvalue()).decode(), 'w': mala.width, 'h': mala.height}
        except Exception as exc:  # не фото чи биті дані — чат покаже фото без заглушки
            logger.info('chornomur: мініатюри нема, повідомлення %s: %s', msg.pk, type(exc).__name__)
        cache.set(kliuch, gotove, 30 * 86400)
    return gotove or None


def _povidomlennia(msg, nazva):
    """Повідомлення у формі «Вхідних»; nazva — як звати чат: ним підписані вхідні й цитати клієнта."""
    moie = msg.direction == TelegramMessage.Direction.OUT
    p = {
        'id': str(msg.pk), 'chas': _sek(msg.created_at), 'moie': moie, 'khto': '' if moie else nazva, 'tekst': _tekst(msg),
        'media': VYDY_MEDIA.get(msg.media_type, msg.media_type) or None, 'fail': None,
        'vidpovid_na': str(msg.reply_to_id) if msg.reply_to_id else None, 'redahovano': False, 'vydaleno': False,
    }
    if moie:
        p['stan'] = 1  # про прочитання Telegram боту не каже
        if msg.sent_by:
            p['avtor'] = _avtor(msg)
    elif not msg.is_read:
        p['nove'] = True

    if msg.media_type not in BEZ_FAILA:
        try:
            p['rozmir'] = msg.media_file.size
            p['fail'] = msg.media_filename or os.path.basename(msg.media_file.name)
        except (OSError, ValueError):  # Telegram файла не віддав або його нема на диску
            p['bez_faila'] = True
        else:
            mini = _mini(msg)
            if mini:
                p['mini'] = mini
    sekund = re.fullmatch(r'voice-([0-9]+)s\.ogg', msg.media_filename) if msg.media_type == 'voice' else None
    if sekund:
        p['sekund'] = int(sekund[1])

    if msg.reply_info:
        p['tsytata'] = {'khto': 'Клініка' if msg.reply_info['ours'] else nazva, 'tekst': msg.reply_info['text']}
    # ті самі умови, що й кнопки біля бульбашки в CRM
    p['mozhna'] = [diia for diia, tak in (
        ('vidpovisty', msg.can_reply),
        ('redahuvaty', moie and msg.tg_message_id and msg.media_type != 'sticker'),
        ('vydalyty', moie),
    ) if tak]
    return p


# ── Читання ──────────────────────────────────────────────────────────────────

@dostup('GET POST', 'chytaty')
def chaty(request):
    parametry = request.POST if request.method == 'POST' else request.GET
    q = parametry.get('q', '').strip()[:100]
    skilky = _skilky(parametry, CHATIV)
    vid = _znimok_bazy()[0]
    usi = _chaty(request.organization)
    if q:
        usi = usi.filter(pk__in=lystuvannia.znaity_chaty(request.organization, q)[0])
    vsogo = usi.count()
    do = parametry.get('do', '').strip()
    if do:
        kursor = re.fullmatch(r'([0-9]{1,17})\.([0-9]{1,18})', do)
        if not kursor:
            raise Vidmova('do: потрібне значення dali з попередньої сторінки', status=400)
        koly = EPOKHA + int(kursor[1]) * MIKROSEKUNDA
        usi = usi.filter(Q(koly__lt=koly) | Q(koly=koly, pk__lt=int(kursor[2])))
    storinka = list(usi[:skilky + 1])
    shche, storinka = len(storinka) > skilky, storinka[:skilky]
    dali = f'{(storinka[-1].koly - EPOKHA) // MIKROSEKUNDA}.{storinka[-1].pk}' if shche else None
    return _json({'ok': True, 'chaty': _riadky(storinka), 'vsogo': {'kz': vsogo}, **_lichylnyky(request.organization),
                  'dali': dali, 'vid': str(vid)})


@dostup('GET', 'chytaty')
def chat(request, pk):
    do = _nomer(request.GET.get('do'), 'do')
    skilky = _skilky(request.GET, POVIDOMLEN)
    vid = _znimok_bazy()[0]
    rozmova = _rozmova(request, pk)
    lysty = rozmova.messages.select_related('sent_by').order_by('-pk')
    if do:
        lysty = lysty.filter(pk__lt=do)
    lysty = list(lysty[:skilky + 1])
    shapka = _shapka(rozmova)
    return _json({
        'ok': True, **shapka, 'novi': rozmova.unread_count,
        'povidomlennia': [_povidomlennia(m, shapka['nazva']) for m in reversed(lysty[:skilky])],
        **({'obrizano': True} if len(lysty) > skilky else {}), **({'do': str(do)} if do else {}), 'vid': str(vid),
    })


@dostup('GET', 'chytaty')
def fail(request, pk):
    msg = _povidomlennia_kliniky(request, pk)
    if not msg.media_file or not os.path.isfile(msg.media_file.path):
        raise Vidmova('Файла нема', status=404)
    return vidpovid_failom(msg.media_file.name)


# Що змінилось після курсора. Курсор — номер найстарішої транзакції бази, не завершеної на мить знімка: усе з меншим номером
# уже було видно. xmin рядка — номер транзакції, що його востаннє написала, тож однаково видно нове повідомлення, правку,
# «прочитано» й перейменованого клієнта, хто б їх не зробив, — без тригерів і нових колонок. Стерте повідомлення сліду не
# лишає: lystuvannia.vydalyty мітить зміненим сам чат. Поки в базі триває довга транзакція, курсор стоїть, і та сама зміна
# приходить іще раз — краще двічі, ніж загубити. Повний погляд — кілька мс на 25 тис. повідомлень. (xmin рядка 32-бітний, а
# номер знімка — ні: розійдуться після 4 млрд транзакцій, тут їх менш як мільйон.)
ZMINY = """
    SELECT c.id FROM tg_telegramchat c WHERE c.organization_id = %(klinika)s AND (
        c.xmin::text::bigint >= %(vid)s
        OR c.id IN (SELECT m.chat_id FROM tg_telegrammessage m WHERE m.xmin::text::bigint >= %(vid)s)
        OR c.client_id IN (SELECT k.id FROM clients_client k WHERE k.xmin::text::bigint >= %(vid)s)
        OR c.client_id IN (SELECT p.client_id FROM clients_patient p WHERE p.xmin::text::bigint >= %(vid)s)
    )
"""


def _znimok_bazy():
    """(найстаріша незавершена транзакція, наступна) — перше і є курсором для zminy."""
    with connection.cursor() as c:
        c.execute('SELECT pg_snapshot_xmin(s)::text::bigint, pg_snapshot_xmax(s)::text::bigint FROM pg_current_snapshot() s')
        return c.fetchone()


@dostup('GET', 'chytaty')
def zminy(request):
    vid = request.GET.get('vid', '').strip()
    nezavershena, nastupna = _znimok_bazy()
    if not re.fullmatch(r'[0-9]{1,18}', vid) or int(vid) > nastupna:
        # перший раз — або базу відновили з копії, і лічильник транзакцій почався наново
        return _json({'ok': True, 'vid': str(nezavershena), 'usi': True, 'zmineni': [], 'chaty': [],
                      **_lichylnyky(request.organization)})
    zmineni = set()
    if not int(vid) == nezavershena == nastupna:  # інакше в базі відтоді ніхто нічого не писав
        with connection.cursor() as c:
            c.execute(ZMINY, {'klinika': request.organization.pk, 'vid': int(vid)})
            zmineni = {r[0] for r in c.fetchall()}
    if not zmineni:
        return _json({'ok': True, 'vid': str(nezavershena), 'usi': False, 'zmineni': []})
    svizhi = list(_chaty(request.organization).filter(pk__in=zmineni)[:CHATIV])
    return _json({'ok': True, 'vid': str(nezavershena), 'usi': len(zmineni) > CHATIV,
                  'zmineni': [f'kz:{pk}' for pk in sorted(zmineni)], 'chaty': _riadky(svizhi),
                  **_lichylnyky(request.organization)})


# ── Дії ──────────────────────────────────────────────────────────────────────

def _vidbytok(chat, tekst, vidpovid, media):
    """SHA-256 того, що просять надіслати: чат, відповідь на що, текст, файл."""
    h = hashlib.sha256(f'{chat.pk}\n{vidpovid or ""}\n{media.size if media else ""}\n{tekst}\n'.encode())
    if media:
        for shmatok in media.chunks():
            h.update(shmatok)
        media.seek(0)
    return h.hexdigest()


def _povtor(mitka, vidbytok, nazva):
    """Мітка вже була. Вдруге не шлемо ніколи — кажемо, чим скінчилось перше."""
    if mitka.vidbytok != vidbytok:
        raise Vidmova('Ця мітка вже була в іншого повідомлення', status=409)
    if mitka.stan == MitkaVidpravky.Stan.OK:
        msg = TelegramMessage.objects.select_related('sent_by').filter(pk=mitka.msg_pk, chat_id=mitka.chat_pk).first()
        return _json({'ok': True, 'povtor': True, 'msg_id': str(mitka.msg_pk), 'chas': _sek(msg and msg.created_at),
                      'povidomlennia': _povidomlennia(msg, nazva) if msg else None})  # None — встигли видалити
    if mitka.stan == MitkaVidpravky.Stan.IDE and timezone.now() - mitka.created_at < timedelta(seconds=MITKA_IDE):
        return _json({'ok': False, 'ide': True, 'pomylka': 'Ще надсилається — зачекай'}, status=409)
    raise Vidmova(lystuvannia.NEVIDOMO, status=502, nevidomo=True)


@dostup('POST', 'nadislaty')
def nadislaty(request, pk):
    rozmova = _rozmova(request, pk)
    nazva = rozmova.display_name.strip()
    znak = request.POST.get('znak', '').strip()
    if not re.fullmatch(r'[0-9A-Za-z_-]{6,64}', znak):
        raise Vidmova('Нема мітки відправки (znak)', status=400)
    tekst, media = request.POST.get('tekst', '').strip(), request.FILES.get('fail')
    vidpovid = _nomer(request.POST.get('vidpovid'), 'vidpovid')
    lystuvannia.perevirty(tekst, media)

    # Мітку займаємо ДО відправки. Унікальність тримає база, тож із двох однакових запитів одночасно шле лише один.
    vidbytok = _vidbytok(rozmova, tekst, vidpovid, media)
    mitka, nova = MitkaVidpravky.objects.get_or_create(znak=znak, defaults={'vidbytok': vidbytok, 'chat_pk': rozmova.pk})
    if not nova:
        return _povtor(mitka, vidbytok, nazva)
    MitkaVidpravky.objects.filter(created_at__lt=timezone.now() - timedelta(days=MITKY_ZHYVUT)).delete()

    svoia = MitkaVidpravky.objects.filter(pk=mitka.pk)
    try:
        msg = lystuvannia.nadislaty(rozmova, request.avtor, tekst, media, vidpovid)
    except Vidmova as v:
        if v.nevidomo:
            svoia.update(stan=MitkaVidpravky.Stan.NEVIDOMO)
        else:
            svoia.delete()  # точно не пішло: ту саму мітку можна слати ще раз
        raise
    except Exception:  # Telegram міг уже взяти, а CRM спіткнулась на записі
        svoia.update(stan=MitkaVidpravky.Stan.NEVIDOMO)
        logger.exception('chornomur: збій відправки, чат %s', rozmova.pk)
        raise Vidmova(lystuvannia.NEVIDOMO, status=502, nevidomo=True)
    svoia.update(stan=MitkaVidpravky.Stan.OK, msg_pk=msg.pk)
    logger.info('chornomur: надіслано, чат %s, повідомлення %s', rozmova.pk, msg.pk)
    return _json({'ok': True, 'msg_id': str(msg.pk), 'chas': _sek(msg.created_at), 'povidomlennia': _povidomlennia(msg, nazva)})


@dostup('POST', 'dii')
def prochytano(request, pk):
    rozmova = _rozmova(request, pk)
    lystuvannia.prochytano(rozmova, do=_nomer(request.POST.get('do'), 'do'))
    return _json({'ok': True, 'novi': rozmova.unread_count})


@dostup('POST', 'dii')
def neprochytane(request, pk):
    rozmova = _rozmova(request, pk)
    lystuvannia.neprochytane(rozmova)
    return _json({'ok': True, 'novi': rozmova.unread_count})


@dostup('POST', 'dii')
def redahuvaty(request, pk):
    msg = lystuvannia.redahuvaty(_povidomlennia_kliniky(request, pk), request.POST.get('tekst'))
    logger.info('chornomur: змінено, чат %s, повідомлення %s', msg.chat_id, msg.pk)
    return _json({'ok': True, 'povidomlennia': _povidomlennia(msg, msg.chat.display_name.strip())})


@dostup('POST', 'dii')
def vydalyty(request, pk):
    msg = _povidomlennia_kliniky(request, pk)
    lystuvannia.vydalyty(msg, lyshe_crm=request.POST.get('lyshe_crm') == '1')
    logger.info('chornomur: видалено, чат %s, повідомлення %s', msg.chat_id, pk)
    return _json({'ok': True})
