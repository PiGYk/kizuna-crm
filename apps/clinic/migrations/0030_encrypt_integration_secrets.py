import apps.utils.secretbox
from django.db import migrations

FIELDS = ('telegram_bot_token', 'checkbox_license_key', 'checkbox_pin', 'webhook_secret')


def encrypt_existing(apps, schema_editor):
    Org = apps.get_model('clinic', 'Organization')
    for org in Org.objects.all():
        vals = {f: getattr(org, f) for f in FIELDS if getattr(org, f)}
        if vals:
            Org.objects.filter(pk=org.pk).update(**vals)  # get_prep_value шифрує


class Migration(migrations.Migration):

    dependencies = [('clinic', '0029_quiet_hours')]

    operations = [
        migrations.AlterField('organization', 'telegram_bot_token', apps.utils.secretbox.EncryptedCharField(blank=True, default='', help_text='Отримати у @BotFather. Наприклад: 123456:ABC-DEF...', max_length=600, verbose_name='Telegram Bot Token')),
        migrations.AlterField('organization', 'checkbox_license_key', apps.utils.secretbox.EncryptedCharField(blank=True, default='', max_length=600, verbose_name='Checkbox License Key')),
        migrations.AlterField('organization', 'checkbox_pin', apps.utils.secretbox.EncryptedCharField(blank=True, default='', max_length=600, verbose_name='Checkbox PIN')),
        migrations.AlterField('organization', 'webhook_secret', apps.utils.secretbox.EncryptedCharField(blank=True, default='', help_text='Автоматично генерується при реєстрації webhook. Не змінювати вручну.', max_length=800, verbose_name='Telegram Webhook Secret')),
        migrations.RunPython(encrypt_existing, migrations.RunPython.noop),
    ]
