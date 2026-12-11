"""Шифрування секретів у БД (токен бота, ключ і PIN Checkbox, вебхук) — лише stdlib.

У образі CRM немає `cryptography`, тож схема проста й перевірена: потік ключа
HMAC-SHA256(ключ_шифру, nonce‖лічильник) (HMAC як PRF у режимі CTR) + підпис
encrypt-then-MAC (HMAC-SHA256 від версії‖nonce‖шифртекст). Ключі виводяться з
SECRET_KEY окремими мітками: дамп БД без `.env` секретів не розкриває.
Формат значення: `enc1:` + base64url(nonce16 ‖ шифртекст ‖ mac32).
Зміна SECRET_KEY зробить значення нечитними (decrypt поверне '') — перевводити в налаштуваннях.
"""
import base64
import hashlib
import hmac
import os

from django.db import models

PREFIX = 'enc1:'


def _key(label: bytes) -> bytes:
    from django.conf import settings
    return hmac.new(settings.SECRET_KEY.encode(), b'kizuna-secretbox-v1|' + label, hashlib.sha256).digest()


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out, i = b'', 0
    while len(out) < n:
        out += hmac.new(key, nonce + i.to_bytes(8, 'big'), hashlib.sha256).digest()
        i += 1
    return out[:n]


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt(plain: str) -> str:
    if not plain or is_encrypted(plain):
        return plain
    data = plain.encode()
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(data, _stream(_key(b'enc'), nonce, len(data))))
    mac = hmac.new(_key(b'mac'), b'1' + nonce + ct, hashlib.sha256).digest()
    return PREFIX + base64.urlsafe_b64encode(nonce + ct + mac).decode()


def decrypt(value: str) -> str:
    """Не-зашифроване (старе відкрите значення) повертає як є; зіпсоване/чуже — ''."""
    if not is_encrypted(value):
        return value
    try:
        raw = base64.urlsafe_b64decode(value[len(PREFIX):].encode())
        if len(raw) < 48:
            return ''
        nonce, ct, mac = raw[:16], raw[16:-32], raw[-32:]
        want = hmac.new(_key(b'mac'), b'1' + nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, want):
            return ''
        return bytes(a ^ b for a, b in zip(ct, _stream(_key(b'enc'), nonce, len(ct)))).decode()
    except Exception:
        return ''


class EncryptedCharField(models.CharField):
    """CharField: у БД зашифрований, у коді звичайний рядок. '' лишається ''."""

    def from_db_value(self, value, expression, connection):
        return decrypt(value) if value else value

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return encrypt(value) if value else value
