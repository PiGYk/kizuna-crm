from django import forms
from .models import ExpenseCategory, Supplier, Expense, CashOperation, FinanceSettings


_tw = 'w-full rounded-lg border-gray-300 bg-white px-3 py-2 text-sm focus:ring-brand-gold focus:border-brand-gold'
_tw_select = _tw


class ExpenseCategoryForm(forms.ModelForm):
    class Meta:
        model = ExpenseCategory
        fields = ('name', 'icon')
        widgets = {
            'name': forms.TextInput(attrs={'class': _tw, 'placeholder': 'Назва категорії'}),
            'icon': forms.TextInput(attrs={'class': 'w-20 rounded-lg border-gray-300 bg-white px-3 py-2 text-sm text-center', 'placeholder': '📦'}),
        }


class SupplierForm(forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ('name', 'contact_person', 'phone', 'email', 'notes')
        widgets = {
            'name': forms.TextInput(attrs={'class': _tw, 'placeholder': 'Назва компанії'}),
            'contact_person': forms.TextInput(attrs={'class': _tw, 'placeholder': "Ім'я контактної особи"}),
            'phone': forms.TextInput(attrs={'class': _tw, 'placeholder': '+380...'}),
            'email': forms.EmailInput(attrs={'class': _tw, 'placeholder': 'email@example.com'}),
            'notes': forms.Textarea(attrs={'class': _tw, 'rows': 3}),
        }


class ExpenseForm(forms.ModelForm):
    class Meta:
        model = Expense
        fields = ('category', 'supplier', 'amount', 'date', 'payment_method',
                  'description', 'receipt_photo')
        widgets = {
            'category': forms.Select(attrs={'class': _tw_select}),
            'supplier': forms.Select(attrs={'class': _tw_select}),
            'amount': forms.NumberInput(attrs={'class': _tw, 'step': '0.01', 'min': '0.01'}),
            'date': forms.DateInput(format='%Y-%m-%d', attrs={'class': _tw, 'type': 'date'}),
            'payment_method': forms.Select(attrs={'class': _tw_select}),
            'description': forms.TextInput(attrs={'class': _tw}),
            'receipt_photo': forms.ClearableFileInput(attrs={'class': _tw}),
        }

    def __init__(self, *args, org=None, **kwargs):
        super().__init__(*args, **kwargs)
        if org is not None:
            self.fields['category'].queryset = ExpenseCategory.objects.filter(organization=org).order_by('name')
            self.fields['supplier'].queryset = Supplier.objects.filter(organization=org).order_by('name')
        else:
            self.fields['category'].queryset = ExpenseCategory.objects.none()
            self.fields['supplier'].queryset = Supplier.objects.none()


class CashOperationForm(forms.ModelForm):
    class Meta:
        model = CashOperation
        fields = ('type', 'amount', 'date', 'description')
        widgets = {
            'type': forms.Select(attrs={'class': _tw_select}),
            'amount': forms.NumberInput(attrs={'class': _tw, 'step': '0.01', 'min': '0.01'}),
            'date': forms.DateInput(format='%Y-%m-%d', attrs={'class': _tw, 'type': 'date'}),
            'description': forms.TextInput(attrs={'class': _tw, 'placeholder': 'Коментар (необов\'язково)'}),
        }
        error_messages = {'type': {'required': 'Вибери тип операції.'}}


class ConsumablesForm(forms.ModelForm):
    """Розхідники у звітах прибутку: % від виручки послуг без складу (ANVAR 02.11). Окремо від початкових
    залишків — щоб форма залишків, яка цього поля не має, не падала на «обовʼязкове поле»."""

    class Meta:
        model = FinanceSettings
        fields = ('consumables_percent',)
        widgets = {
            'consumables_percent': forms.NumberInput(attrs={'class': _tw, 'step': '0.5', 'min': '0', 'max': '50', 'inputmode': 'decimal'}),
        }

    def clean_consumables_percent(self):
        value = self.cleaned_data.get('consumables_percent')
        if value is None or value < 0 or value > 50:
            raise forms.ValidationError('Від 0 до 50 %.')
        return value


class FinanceSettingsForm(forms.ModelForm):
    class Meta:
        model = FinanceSettings
        fields = ('initial_cash', 'initial_card')
        widgets = {
            'initial_cash': forms.NumberInput(attrs={'class': _tw, 'step': '0.01', 'min': '0'}),
            'initial_card': forms.NumberInput(attrs={'class': _tw, 'step': '0.01', 'min': '0'}),
        }
