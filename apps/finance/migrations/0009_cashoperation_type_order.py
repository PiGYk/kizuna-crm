from django.db import migrations, models


class Migration(migrations.Migration):
    """Порядок і назви типів — як у новому виборі операції: вилучення → переказ → внесення (Олег 12.12.2026).
    Лише варіанти вибору: у базі нічого не змінюється."""

    dependencies = [
        ('finance', '0008_cashoperation_card_withdrawal'),
    ]

    operations = [
        migrations.AlterField(
            model_name='cashoperation',
            name='type',
            field=models.CharField(choices=[
                ('withdrawal', 'Вилучення з каси'),
                ('card_withdrawal', 'Вилучення з картки'),
                ('cash_to_card', 'Переказ з каси на картку'),
                ('card_to_cash', 'Переказ з картки в касу'),
                ('deposit', 'Внесення в касу'),
            ], max_length=15, verbose_name='Тип'),
        ),
    ]
