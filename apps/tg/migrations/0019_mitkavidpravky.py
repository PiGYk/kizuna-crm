# «Чат Kizuna» в апці Чорномур (Олег 29.12.2026): мітки відправок, щоб повтор не йшов клієнту вдруге.
# Лише нова таблиця — старий код, що ще крутиться до перезапуску, її не бачить і не падає.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tg', '0018_telegrammessage_reply'),
    ]

    operations = [
        migrations.CreateModel(
            name='MitkaVidpravky',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('znak', models.CharField(max_length=64, unique=True)),
                ('vidbytok', models.CharField(max_length=64)),
                ('stan', models.CharField(
                    choices=[('ide', 'Надсилається'), ('ok', 'Надіслано'), ('nevidomo', 'Невідомо, чи дійшло')],
                    default='ide', max_length=10,
                )),
                ('chat_pk', models.BigIntegerField()),
                ('msg_pk', models.BigIntegerField(null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
            ],
            options={
                'verbose_name': 'Мітка відправки з Чорномура',
                'verbose_name_plural': 'Мітки відправок із Чорномура',
            },
        ),
    ]
