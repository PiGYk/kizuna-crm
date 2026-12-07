from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.utils.text import slugify
from .models import User


def perevirka_lohinu(username, instance=None):
    """Логін: унікальний без огляду на регістр і без '@' (інакше «логін = чужа пошта» перехоплює вхід
    за поштою — backends.LoginOrEmailBackend бере точний логін першим). Ревізор 05.12, №991.
    Наявний логін з '@' (4 старі акаунти на пошті) лишається, поки його не змінюють."""
    username = (username or '').strip()
    if '@' in username and not (instance is not None and instance.pk and instance.username == username):
        raise forms.ValidationError('Логін не може містити «@» — для входу за поштою вводьте пошту в це ж поле.')
    taken = User.objects.filter(username__iexact=username)
    if instance is not None and instance.pk:
        taken = taken.exclude(pk=instance.pk)
    if taken.exists():
        raise forms.ValidationError('Цей логін вже зайнятий.')
    return username

_input_cls = (
    'w-full px-4 min-h-[44px] border border-gray-300 rounded-lg text-sm '
    'focus:outline-none focus:ring-2 focus:ring-brand-gold focus:border-transparent bg-white'
)

# Зарезервовані slug — нікому не віддавати під реєстрацію.
RESERVED_SLUGS = frozenset([
    'www', 'admin', 'api', 'superadmin', 'static', 'media', 'mail',
    'crm', 'app', 'support', 'help', 'docs', 'blog', 'about',
    'login', 'register', 'dashboard', 'settings',
])


class ClinicRegistrationForm(forms.Form):
    clinic_name = forms.CharField(
        label='Назва клініки',
        max_length=200,
        widget=forms.TextInput(attrs={'class': _input_cls, 'placeholder': 'Ветеринарна клініка «Барсик»'}),
    )
    first_name = forms.CharField(
        label='Ваше ім\'я',
        max_length=150,
        widget=forms.TextInput(attrs={'class': _input_cls}),
    )
    last_name = forms.CharField(
        label='Прізвище',
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={'class': _input_cls}),
    )
    email = forms.EmailField(
        label='Email',
        widget=forms.EmailInput(attrs={'class': _input_cls}),
    )
    username = forms.CharField(
        label='Логін',
        max_length=150,
        widget=forms.TextInput(attrs={'class': _input_cls, 'autocomplete': 'off'}),
    )
    password1 = forms.CharField(
        label='Пароль',
        widget=forms.PasswordInput(attrs={'class': _input_cls}),
    )
    password2 = forms.CharField(
        label='Повторити пароль',
        widget=forms.PasswordInput(attrs={'class': _input_cls}),
    )

    def clean_username(self):
        return perevirka_lohinu(self.cleaned_data['username'])

    def clean(self):
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError
        cd = super().clean()
        p1 = cd.get('password1')
        p2 = cd.get('password2')
        if p1 and p2 and p1 != p2:
            self.add_error('password2', 'Паролі не збігаються.')
        if p1:
            try:
                validate_password(p1)
            except DjangoValidationError as e:
                self.add_error('password1', e)
        return cd

    def _unique_slug(self, base):
        from apps.clinic.models import Organization
        import re
        slug = slugify(base, allow_unicode=False) or 'clinic'
        slug = re.sub(r'[^a-z0-9-]', '', slug)[:40] or 'clinic'
        # Якщо випав зарезервований slug — додаємо суфікс щоб не конфліктувати з системними роутами.
        if slug in RESERVED_SLUGS:
            slug = f'{slug}-clinic'
        candidate, n = slug, 1
        while Organization.objects.filter(slug=candidate).exists() or candidate in RESERVED_SLUGS:
            candidate = f'{slug}-{n}'
            n += 1
        return candidate

    def save(self):
        from apps.clinic.models import Organization
        from django.utils import timezone
        from datetime import timedelta
        cd = self.cleaned_data
        org = Organization.objects.create(
            name=cd['clinic_name'],
            slug=self._unique_slug(cd['clinic_name']),
            # 30 днів: у найближчого конкурента (ENOTE) пробний період — місяць,
            # і на цьому нас порівнюють. 14 днів читались як «менше дають».
            trial_expires_at=timezone.now() + timedelta(days=30),
        )
        user = User(
            username=cd['username'],
            first_name=cd['first_name'],
            last_name=cd.get('last_name', ''),
            email=cd['email'],
            role=User.Role.ADMIN,
            organization=org,
            is_active=False,  # активується після підтвердження email
        )
        user.set_password(cd['password1'])
        user.save()
        # Нова клініка отримує готові шаблони протоколу прийому: порожній
        # список ніхто не наповнює — за вісім місяців роботи не зʼявилось
        # жодного запису.
        try:
            from apps.clients.visit_template_seed import seed_visit_templates
            seed_visit_templates(org)
        except Exception:  # шаблони не критичні — реєстрацію не валимо
            import logging
            logging.getLogger(__name__).exception('seed_visit_templates failed')
        return user


class UserCreateForm(UserCreationForm):
    class Meta:
        model = User
        fields = ('username', 'first_name', 'last_name', 'email', 'role', 'takes_visits', 'shift_doctor', 'is_active',
                  'salary_type', 'salary_fixed', 'salary_percent', 'salary_per_shift', 'salary_hourly')

    def clean_username(self):
        return perevirka_lohinu(self.cleaned_data['username'], self.instance)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'h-4 w-4 accent-brand-gold cursor-pointer'
                continue
            field.widget.attrs['class'] = (
                'w-full px-4 min-h-[44px] border border-gray-300 rounded-lg text-sm '
                'focus:outline-none focus:ring-2 focus:ring-brand-gold focus:border-transparent'
            )


class UserUpdateForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ('username', 'first_name', 'last_name', 'email', 'role', 'takes_visits', 'shift_doctor', 'is_active',
                  'salary_type', 'salary_fixed', 'salary_percent', 'salary_per_shift', 'salary_hourly')

    def clean_username(self):
        return perevirka_lohinu(self.cleaned_data['username'], self.instance)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'h-4 w-4 accent-brand-gold cursor-pointer'
                continue
            field.widget.attrs['class'] = (
                'w-full px-4 py-2.5 border border-gray-300 rounded-lg text-sm '
                'focus:outline-none focus:ring-2 focus:ring-brand-gold focus:border-transparent'
            )


class PasswordChangeForm(forms.Form):
    password1 = forms.CharField(
        label='Новий пароль',
        widget=forms.PasswordInput(attrs={
            'class': 'w-full px-4 py-2.5 border border-gray-300 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-brand-gold'
        })
    )
    password2 = forms.CharField(
        label='Повторити пароль',
        widget=forms.PasswordInput(attrs={
            'class': 'w-full px-4 py-2.5 border border-gray-300 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-brand-gold'
        })
    )

    def clean(self):
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError
        cd = super().clean()
        p1 = cd.get('password1')
        p2 = cd.get('password2')
        if p1 and p2 and p1 != p2:
            raise forms.ValidationError('Паролі не збігаються')
        if p1:
            try:
                validate_password(p1)
            except DjangoValidationError as e:
                self.add_error('password1', e)
        return cd
