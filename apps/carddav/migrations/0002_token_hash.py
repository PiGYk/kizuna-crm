import hashlib

from django.db import migrations, models


def hash_existing(apps, schema_editor):
    T = apps.get_model('carddav', 'CardDAVToken')
    # токен — лише адміну (869): токени не-адмінів (жоден не використовувався) прибираємо
    T.objects.exclude(user__role='admin').delete()
    for t in T.objects.all():
        t.token_hash = hashlib.sha256(t.token.encode()).hexdigest()
        t.save(update_fields=['token_hash'])


class Migration(migrations.Migration):

    dependencies = [('carddav', '0001_initial')]

    operations = [
        migrations.AddField('carddavtoken', 'token_hash',
                            models.CharField(db_index=True, default='', max_length=64)),
        migrations.RunPython(hash_existing, migrations.RunPython.noop),
        migrations.RemoveField('carddavtoken', 'token'),
    ]
