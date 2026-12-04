"""Додати знімки до протоколу УЗД з терміналу — так Скіф чіпляє фото, які йому скинули в Telegram (04.12.2026).

    ssh … 'docker exec -i kizuna-crm-web-1 python manage.py uzd_foto <id протоколу> --pacient <кличка>' < foto.jpg
    docker exec kizuna-crm-web-1 python manage.py uzd_foto <id протоколу> /app/media/…/a.jpg /app/media/…/b.jpg
"""
import os
import sys

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import BaseCommand, CommandError

from apps.clinic.tenant import org_context
from apps.clients import uzd_foto
from apps.clients.models import UltrasoundReport


class Command(BaseCommand):
    help = 'Додати знімки до протоколу УЗД: файли аргументами або один знімок через stdin'

    def add_arguments(self, parser):
        parser.add_argument('report_id', type=int)
        parser.add_argument('faily', nargs='*', help='шляхи до фото всередині контейнера')
        parser.add_argument('--pacient', help='кличка — запобіжник від чужого номера протоколу: не збіглась — нічого не пишемо')

    def handle(self, *args, report_id, faily, pacient=None, **opts):
        report = (UltrasoundReport._base_manager
                  .select_related('patient__client__organization')
                  .filter(pk=report_id).first())
        if report is None:
            raise CommandError(f'Протоколу УЗД {report_id} нема')
        org = report.patient.client.organization
        kudy = f'протокол {report.pk}: {report.patient.name}, {report.date:%d.%m.%Y}, клініка «{org.name}»'
        if pacient and pacient.strip().casefold() not in report.patient.name.casefold():
            raise CommandError(f'Кличка не збіглась ({pacient}) — {kudy}. Нічого не додано')
        self.stderr.write(f'Куди: {kudy}')
        # +1 байт: файл більший за стелю uzd_foto сам відкине, а в пам'ять цілим не читаємо
        if faily:
            vkhid = []
            for shliakh in faily:
                with open(shliakh, 'rb') as fh:
                    vkhid.append(SimpleUploadedFile(os.path.basename(shliakh), fh.read(uzd_foto.MAX_BAIT + 1)))
        else:
            dani = sys.stdin.buffer.read(uzd_foto.MAX_BAIT + 1)
            if not dani:
                raise CommandError('Нема фото: шлях аргументом або файл через stdin')
            vkhid = [SimpleUploadedFile('stdin.jpg', dani)]
        with org_context(org):
            dodano, pomylky = uzd_foto.dodaty(report, vkhid)
            vsogo = report.images.count()
        for p in pomylky:
            self.stderr.write(f'Не додано: {p}')
        self.stdout.write(f'Протокол {report.pk} ({report.patient.name}, {report.date:%d.%m.%Y}): '
                          f'додано {dodano}, усього знімків {vsogo}')
        if pomylky and not dodano:
            raise CommandError('жодного фото не додано')
