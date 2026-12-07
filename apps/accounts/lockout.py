"""Блокування входу (django-axes): людською мовою, з виходом через новий пароль і без обходів.

Навіщо (05.12.2026, ANVAR): після 10 невдалих спроб axes віддавав голий англійський рядок
«Account locked: too many login attempts…» — без часу й без виходу. Роман скинув пароль
через лист, а вхід лишився закритим: скидання пароля блокування не знімало, і кожна нова
спроба відкладала його ще на 20 хвилин. Він вирішив, що акаунт заблокували ми.

Ревізор 05.12 (стенд на axes 8.3.1) додав дві дірки того ж русла, закриті тут же:
- успішний вхід у БУДЬ-ЯКИЙ акаунт стирав усі невдалі спроби своєї адреси, зокрема по чужих
  логінах: свій акаунт → 9 здогадок чужого пароля → вхід у свій → ще 9… без обмежень (AxesHandler);
- зняття блокування за рядком без огляду на регістр чіпало б «двійника»: «Victim» у своїй
  клініці поруч із «victim», скинувши пароль СОБІ, обнуляв би лічильник жертви (_imena_akaunta).
"""
import logging
from datetime import timedelta

from axes.handlers.database import AxesDatabaseHandler
from axes.helpers import get_client_username, get_cool_off, get_failure_limit
from axes.models import AccessAttempt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth import views as auth_views
from django.db.models import Max, Q, Sum
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone

logger = logging.getLogger(__name__)


def nyzhnii_rehistr(request, credentials):
    """AXES_USERNAME_CALLABLE: лічильник блокувань за логіном без огляду на регістр.

    Без цього «Victim», «victim» і «VICTIM» мали окремі лічильники — 12 здогадок з 12 адрес
    не блокувались (Ревізор 05.12, №991). Вмикати ЛИШЕ разом з унікальністю Lower(username).
    """
    credentials = credentials or {}
    imia = credentials.get(get_user_model().USERNAME_FIELD) or credentials.get('username')
    if imia is None and request is not None:
        imia = getattr(request, 'POST', {}).get('username')
    return imia.strip().lower() if isinstance(imia, str) and imia.strip() else None


def _imena_akaunta(user):
    """Як могли набрати логін цього акаунта. Точний логін — завжди; інший регістр і email — лише
    коли такий рядок не веде ні на кого іншого (логін унікальний з урахуванням регістру, email — ні)."""
    User = get_user_model()
    imena = Q(username=user.get_username())
    for s in {user.get_username(), user.email}:
        if s and not User._base_manager.exclude(pk=user.pk).filter(
                Q(username__iexact=s) | Q(email__iexact=s)).exists():
            imena |= Q(username__iexact=s)
    return imena


def zniaty_blokuvannia(user):
    """Новий пароль (лист на пошту акаунта або адмін клініки) — знімаємо блокування цього акаунта.

    Лише записи його логіна (_imena_akaunta). Спроби з інших логінів з тієї ж адреси лишаються:
    інакше будь-хто, скинувши пароль СОБІ, обнуляв би лічильник адреси і перебирав чужі паролі далі.
    """
    try:
        _, za_modeliamy = AccessAttempt.objects.filter(_imena_akaunta(user)).delete()
    except Exception:
        # Пароль уже змінено — збій тут не має перетворитись для людини на 500.
        logger.exception('axes: не вдалося зняти блокування входу user id=%s', user.pk)
        return 0
    znyato = za_modeliamy.get(AccessAttempt._meta.label, 0)
    if znyato:
        logger.info('axes: блокування входу user id=%s знято новим паролем (%s записів)', user.pk, znyato)
    return znyato


class AxesHandler(AxesDatabaseHandler):
    """AXES_HANDLER: успішний вхід чистить лише власні невдалі спроби — цей акаунт з цієї адреси.

    Стандартний reset_user_attempts при AXES_LOCKOUT_PARAMETERS = ['ip_address', 'username'] стирає
    всі рядки адреси (і чужих логінів) та всі рядки логіна з усіх адрес.
    """

    def reset_user_attempts(self, request, credentials=None):
        username = get_client_username(request, credentials)
        if not username:
            return 0
        try:
            user = get_user_model()._base_manager.filter(username__iexact=username).first()
            imena = _imena_akaunta(user) if user else Q(username__iexact=username)
            count, _ = AccessAttempt.objects.filter(imena, ip_address=request.axes_ip_address).delete()
        except Exception:
            # Збій прибирання не має зупиняти входи: недоприбрані рядки лише суворіші (Ревізор 05.12).
            logger.exception('axes: не вдалося прибрати спроби після входу %r', username[:64])
            return 0
        return count


def vidpovid_blokuvannia(request, original_response=None, credentials=None):
    """AXES_LOCKOUT_CALLABLE: сторінка «Вхід тимчасово закрито» з часом, коли відкриється."""
    status = settings.AXES_HTTP_RESPONSE_CODE
    if request.META.get('HTTP_X_REQUESTED_WITH') == 'XMLHttpRequest':
        return JsonResponse({'detail': 'locked'}, status=status)
    cool_off = get_cool_off(request) or timedelta(minutes=20)
    username = get_client_username(request, credentials)
    ip = getattr(request, 'axes_ip_address', None)
    # Спроби під блоком axes не пише в журнал (фіксоване вікно) — слід лишаємо тут (Ревізор 05.12).
    logger.warning('axes: вхід закрито ip=%s логін=%r', ip, (username or '')[:64])
    zhyvi = AccessAttempt.objects.filter(attempt_time__gte=timezone.now() - cool_off)
    tsi = Q(ip_address=ip) | Q(username__iexact=username) if username else Q(ip_address=ip)
    # Вікно фіксоване (AXES_RESET_COOL_OFF_ON_FAILURE_DURING_LOCKOUT = False): спроби під блоком не
    # записуються, тож блок спадає через cool_off від останньої врахованої невдачі. Хвилину — вгору:
    # «о 20:57» при кінці о 20:57:12 привело б людину на 12 секунд раніше.
    ostannia = zhyvi.filter(tsi).aggregate(m=Max('attempt_time'))['m'] or timezone.now()
    koly = timezone.localtime(ostannia + cool_off)
    if koly.second or koly.microsecond:
        koly = koly.replace(second=0, microsecond=0) + timedelta(minutes=1)
    # Порада «скиньте пароль» — лише коли новий пароль справді відкриє вхід: zniaty_blokuvannia
    # знімає рядки цього логіна, а спроби інших логінів з тієї ж адреси лишаються.
    chuzhi = zhyvi.filter(ip_address=ip)
    if username:
        chuzhi = chuzhi.exclude(username__iexact=username)
    chuzhi = chuzhi.aggregate(s=Sum('failures_since_start'))['s'] or 0
    return render(request, 'accounts/lockout.html', {
        'koly': koly,
        'skydannia_dopomozhe': chuzhi < get_failure_limit(request, credentials),
    }, status=status)


class PasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    """Новий пароль із листа одразу відкриває вхід (zniaty_blokuvannia)."""

    def form_valid(self, form):
        response = super().form_valid(form)
        zniaty_blokuvannia(form.user)
        return response
