"""Адреси «Чату Kizuna» для ядра Чорномура — /api/chornomur/chat/… Доступ перевіряє chornomur_api.dostup, а не вхід у CRM."""
from django.urls import path

from . import chornomur_api as api

urlpatterns = [
    path('chaty/', api.chaty),
    path('chaty/<int:pk>/', api.chat),
    path('chaty/<int:pk>/nadislaty/', api.nadislaty),
    path('chaty/<int:pk>/prochytano/', api.prochytano),
    path('chaty/<int:pk>/neprochytane/', api.neprochytane),
    path('povidomlennia/<int:pk>/redahuvaty/', api.redahuvaty),
    path('povidomlennia/<int:pk>/vydalyty/', api.vydalyty),
    path('fail/<int:pk>/', api.fail),
    path('zminy/', api.zminy),
]
