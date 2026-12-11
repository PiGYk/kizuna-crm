import hashlib
import secrets

from django.conf import settings
from django.db import models


def _generate_token() -> str:
    """32-char URL-safe token."""
    return secrets.token_urlsafe(24)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class CardDAVToken(models.Model):
    """Токен для CardDAV-доступу. Один на user (1:1).

    Окремий від основного пароля, бо телефон зберігає у plain (Basic Auth).
    У БД лежить лише sha256-хеш токена (токен 192 біти випадковості — солі не треба);
    сам токен показується один раз у момент створення.
    """
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='carddav_token',
    )
    token_hash = models.CharField(max_length=64, db_index=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    sync_token = models.PositiveBigIntegerField(default=1)  # +1 при кожній зміні клієнтів

    class Meta:
        verbose_name = 'CardDAV токен'
        verbose_name_plural = 'CardDAV токени'

    def __str__(self):
        return f'{self.user} · {self.token_hash[:8]}…'

    def matches(self, token: str) -> bool:
        import hmac
        return bool(self.token_hash) and hmac.compare_digest(self.token_hash, hash_token(token))

    def regenerate(self) -> str:
        """Новий токен: повертає відкритий текст ЄДИНИЙ раз, у БД — тільки хеш."""
        token = _generate_token()
        self.token_hash = hash_token(token)
        self.save(update_fields=['token_hash'])
        return token

    @classmethod
    def get_or_create_for(cls, user):
        obj, _ = cls.objects.get_or_create(user=user)
        return obj
