"""Бланки лабораторних аналізів: заповнити, змінити, надрукувати, видалити (ANVAR 01.11.2026)."""
from apps.utils.pdf import bezpechnyi_fetcher
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.views.decorators.http import require_POST

from .forms import LabResultForm
from .lab_panels import (COLLECTION, DESCRIPTIVE, EXTRA, PANELS, annotate, extra_from_post, learn_norms, merge_rows,
                         rows_from_post, template_from_post, template_rows)
from .models import LabResult, Patient


def _lab_or_404(request, pk):
    return get_object_or_404(LabResult, pk=pk, patient__client__organization=request.organization)


_MATERIAL_HINT = {
    'biochemistry': 'напр. сироватка крові', 'hematology': 'напр. кров з ЕДТА',
    'cytology': 'напр. мазок-відбиток, пунктат', 'histology': 'напр. біоптат шкіри', 'other': 'напр. кал',
}


def _extra_initial(request, lab):
    """Поля шапки для форми: з повторного показу (POST), зі збереженого бланку, або підстановки нового:
    прилад — як в останньому такому бланку клініки, виконавець — хто заповнює."""
    if lab.panel not in EXTRA:
        return {}
    if request.method == 'POST':
        return {k: request.POST.get(f'x_{k}', '') for k, _ in EXTRA[lab.panel]}
    if lab.pk:
        return dict(lab.extra or {})
    last = (LabResult.objects.filter(patient__client__organization=request.organization, panel=lab.panel)
            .exclude(extra={}).order_by('-pk').values_list('extra', flat=True).first()) or {}
    return {'device': last.get('device', ''),
            'performer': request.user.get_full_name() or request.user.get_username()}


def _render_form(request, lab, form, rows):
    org = request.organization
    species = lab.patient.species
    form.fields['material'].widget.attrs['placeholder'] = _MATERIAL_HINT.get(lab.panel, '')
    if lab.panel == 'other':
        form.fields['title'].widget.attrs['placeholder'] = 'напр. Копрограма'
    return render(request, 'clients/lab_form.html', {
        'lab': lab, 'patient': lab.patient, 'form': form, 'rows': annotate(rows),
        'has_extra': lab.panel in EXTRA, 'x': _extra_initial(request, lab), 'collection_choices': COLLECTION,
        'descriptive': lab.panel in DESCRIPTIVE,
        'has_norms': species in ('dog', 'cat') or bool((org.lab_norms or {}).get(species)),
        'own_template': bool((org.lab_templates or {}).get(lab.panel, {}).get(species)),
        'typical_only': request.GET.get('typovyi') == '1',
        'doctors': get_user_model().practitioners(org, keep=lab.doctor_id).order_by('last_name', 'first_name'),
        'doctor_value': request.POST.get('doctor', str(lab.doctor_id or '')),
        'has_tg': bool(lab.pk) and lab.patient.client.tg_chats.exists(),
    })


def _save(request, lab, form):
    lab = form.save(commit=False)
    lab.rows = rows_from_post(request.POST)
    if lab.panel in EXTRA:
        lab.extra = extra_from_post(lab.panel, request.POST)
        if lab.panel == 'urinalysis':   # матеріал — зі способу забору: у списках і друці «сеча, цистоцентез»
            lab.material = ', '.join(filter(None, ['сеча', lab.extra.get('collection', '')]))
    doctor_id = request.POST.get('doctor') or None
    lab.doctor = (get_object_or_404(get_user_model(), pk=doctor_id, organization=request.organization)
                  if doctor_id else None)
    if not lab.pk:
        lab.created_by = request.user
    lab.save()
    org = request.organization
    learned = learn_norms(lab.rows, lab.patient.species, org.lab_norms, org.lab_templates)
    if learned is not None:
        org.lab_norms = learned
        org.save(update_fields=['lab_norms'])
    if request.POST.get('remember_template') and lab.patient.species:
        # Галочка «запам'ятати як бланк клініки»: наступні бланки цієї панелі для виду — з цим переліком
        templates = {p: dict(v) for p, v in (org.lab_templates or {}).items()}
        templates.setdefault(lab.panel, {})[lab.patient.species] = template_from_post(request.POST)
        org.lab_templates = templates
        org.save(update_fields=['lab_templates'])
    return lab


@login_required
def lab_create(request, patient_pk):
    patient = get_object_or_404(Patient, pk=patient_pk, client__organization=request.organization)
    panel = request.POST.get('panel') or request.GET.get('panel') or 'biochemistry'
    if panel not in PANELS:
        raise Http404
    org = request.organization
    me = request.user if request.user.takes_visits and request.user.role in ('admin', 'doctor') else None
    lab = LabResult(patient=patient, panel=panel, doctor=org.default_doctor or me)
    if request.method == 'POST':
        form = LabResultForm(request.POST, instance=lab)
        if form.is_valid():
            lab = _save(request, lab, form)
            messages.success(request, f'«{lab.display_title}» збережено')
            return redirect('clients:lab_edit', pk=lab.pk)
        rows = rows_from_post(request.POST, keep_empty=True)
    else:
        form = LabResultForm(instance=lab)
        own = None if request.GET.get('typovyi') == '1' else org.lab_templates   # «відкрити типовий бланк»
        rows = template_rows(panel, patient.species, org.lab_norms, own)
    return _render_form(request, lab, form, rows)


@login_required
def lab_edit(request, pk):
    lab = _lab_or_404(request, pk)
    if request.method == 'POST':
        form = LabResultForm(request.POST, instance=lab)
        if form.is_valid():
            lab = _save(request, lab, form)
            messages.success(request, 'Збережено')
            return redirect('clients:lab_edit', pk=lab.pk)
        rows = rows_from_post(request.POST, keep_empty=True)
    else:
        form = LabResultForm(instance=lab)
        org = request.organization
        rows = merge_rows(lab.panel, lab.patient.species, lab.rows, org.lab_norms, org.lab_templates)
    return _render_form(request, lab, form, rows)


def _extra_for_print(lab):
    x = dict(lab.extra or {})
    if x.get('collected_at'):
        from datetime import datetime
        try:
            x['collected_at'] = datetime.fromisoformat(x['collected_at']).strftime('%d.%m.%Y %H:%M')
        except ValueError:
            pass
    return x


def render_lab_pdf(request, lab):
    """PDF бланку — один для «Друк» і для відправки в Telegram (apps/tg/views.py: send_lab_pdf)."""
    return lab_pdf_bytes(lab, request.organization, request.build_absolute_uri('/'))


def lab_pdf_bytes(lab, clinic, base_url):
    """Той самий PDF без запиту людини — для кнопки «🔬 Аналізи» в боті клініки (apps/tg/views.py)."""
    from pathlib import Path
    from django.conf import settings
    from weasyprint import HTML
    html = render_to_string('clients/lab_pdf.html', {
        'lab': lab, 'patient': lab.patient, 'clinic': clinic, 'rows': lab.rows_with_flags(),
        'x': _extra_for_print(lab),
        'descriptive': lab.panel in DESCRIPTIVE,
        'font_dir': (Path(settings.BASE_DIR) / 'static' / 'fonts' / 'fixel').as_uri(),
    })
    return HTML(string=html, base_url=base_url, url_fetcher=bezpechnyi_fetcher).write_pdf()


@login_required
def lab_pdf(request, pk):
    lab = _lab_or_404(request, pk)
    try:
        pdf = render_lab_pdf(request, lab)
    except ImportError:
        return HttpResponse('WeasyPrint не встановлено', status=500)
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'filename="analiz-{lab.pk}-{lab.date:%d%m%Y}.pdf"'
    return response


@login_required
@require_POST
def lab_delete(request, pk):
    lab = _lab_or_404(request, pk)
    patient_pk, title = lab.patient_id, lab.display_title
    lab.delete()
    messages.success(request, f'«{title}» видалено')
    return redirect('clients:patient_detail', pk=patient_pk)
