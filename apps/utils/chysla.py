"""Числа для показу людині."""
from decimal import Decimal


def bez_nuliv(value):
    """До трьох знаків, без зайвих нулів, з комою: 4.500 → «4,5», 12.000 → «12», 0.042 → «0,042».

    Не floatformat:"-3": той прибирає нулі лише в цілих, а «4,500 кг» читається як чотири з половиною тисячі.
    """
    if value is None:
        return ''
    return f'{Decimal(value):.3f}'.rstrip('0').rstrip('.').replace('.', ',')
