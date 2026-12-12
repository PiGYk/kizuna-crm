from django.db import migrations, models


class Migration(migrations.Migration):
    """Вилучення з картки — одразу з рахунку, без двох записів «картка → готівка» + «вилучення» (Олег 12.12.2026).
    Лише новий варіант вибору: у базі нічого не змінюється."""

    dependencies = [
        ('finance', '0007_financesettings_consumables_percent'),
    ]

    operations = [
        migrations.AlterField(
            model_name='cashoperation',
            name='type',
            field=models.CharField(choices=[
                ('deposit', 'Внесення в касу'),
                ('withdrawal', 'Вилучення з каси'),
                ('card_withdrawal', 'Вилучення з картки'),
                ('card_to_cash', 'Картка → Готівка'),
                ('cash_to_card', 'Готівка → Картка'),
            ], max_length=15, verbose_name='Тип'),
        ),
    ]
