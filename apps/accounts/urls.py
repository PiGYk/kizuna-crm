from django.urls import path, reverse_lazy
from django.contrib.auth import views as auth_views
from . import lockout
from . import views
from . import views_payroll

app_name = 'accounts'

urlpatterns = [
    path('login/', auth_views.LoginView.as_view(template_name='accounts/login.html'), name='login'),
    path('logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('register/', views.register, name='register'),
    # resend — ПЕРЕД <token>: інакше «resend» ловився як токен і кнопка
    # повторного листа ніколи не працювала (знайдено 31.10.2026).
    path('verify/resend/', views.resend_verification, name='resend_verification'),
    path('verify/<str:token>/', views.verify_email, name='verify_email'),

    # Password reset (Django built-in flow)
    path(
        'password-reset/',
        views.RateLimitedPasswordResetView.as_view(
            template_name='accounts/password_reset_form.html',
            email_template_name='accounts/password_reset_email.html',
            subject_template_name='accounts/password_reset_subject.txt',
            # ⚠️ ОБОВ'ЯЗКОВО з префіксом 'accounts:' — маршрути в namespace
            # (app_name='accounts'), а Django за замовчуванням шукає голе
            # 'password_reset_done' і падає NoReverseMatch -> 500 ПІСЛЯ того,
            # як лист уже надіслано. Людина бачить «збій» і не шукає лист.
            success_url=reverse_lazy('accounts:password_reset_done'),
        ),
        name='password_reset',
    ),
    path(
        'password-reset/done/',
        auth_views.PasswordResetDoneView.as_view(
            template_name='accounts/password_reset_done.html',
        ),
        name='password_reset_done',
    ),
    path(
        'reset/<uidb64>/<token>/',
        # Свій клас: новий пароль із листа ще й знімає блокування входу (05.12.2026).
        lockout.PasswordResetConfirmView.as_view(
            template_name='accounts/password_reset_confirm.html',
            success_url=reverse_lazy('accounts:password_reset_complete'),
        ),
        name='password_reset_confirm',
    ),
    path(
        'reset/done/',
        auth_views.PasswordResetCompleteView.as_view(
            template_name='accounts/password_reset_complete.html',
        ),
        name='password_reset_complete',
    ),
    path('users/', views.UserListView.as_view(), name='users'),
    path('users/create/', views.UserCreateView.as_view(), name='user_create'),
    path('users/<int:pk>/edit/', views.UserUpdateView.as_view(), name='user_edit'),
    path('users/<int:pk>/password/', views.user_set_password, name='user_password'),
    path('users/<int:pk>/dismiss/', views.user_dismiss, name='user_dismiss'),
    path('users/<int:pk>/restore/', views.user_restore, name='user_restore'),
    path('users/<int:pk>/delete/', views.user_delete, name='user_delete'),

    # Shifts & Payroll
    path('shifts/', views_payroll.shift_list, name='shifts'),
    path('shifts/toggle/', views_payroll.shift_toggle, name='shift_toggle'),
    path('shifts/day/', views_payroll.shift_day_save, name='shift_day_save'),
    path('shifts/<int:pk>/delete/', views_payroll.shift_delete, name='shift_delete'),
    path('payroll/', views_payroll.payroll_list, name='payroll_list'),
    path('payroll/calculate/', views_payroll.payroll_calculate, name='payroll_calculate'),
    path('payroll/<int:pk>/', views_payroll.payroll_detail, name='payroll_detail'),
    path('payroll/<int:pk>/approve/', views_payroll.payroll_approve, name='payroll_approve'),
    path('payroll/<int:pk>/pay/', views_payroll.payroll_pay, name='payroll_pay'),
    path('payroll/<int:pk>/recalculate/', views_payroll.payroll_recalculate, name='payroll_recalculate'),
    path('payroll/<int:pk>/delete/', views_payroll.payroll_delete, name='payroll_delete'),
]
