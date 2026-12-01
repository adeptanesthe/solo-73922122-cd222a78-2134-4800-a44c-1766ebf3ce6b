"""精确分数工具：份额、净值、比例全部基于 Fraction，不引入浮点误差。"""
from __future__ import annotations

from fractions import Fraction


def frac_to_text(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def text_to_frac(text: str) -> Fraction:
    return Fraction(text)


def frac_decimal(value: Fraction, digits: int = 6) -> str:
    """仅供页面展示的有限小数。"""
    sign = "-" if value < 0 else ""
    value = abs(value)
    scale = 10**digits
    q, r = divmod(value.numerator * scale, value.denominator)
    whole, part = divmod(q, scale)
    if r:
        part += 1  # 展示层四舍五入
        if part >= scale:
            whole += 1
            part -= scale
    return f"{sign}{whole}.{part:0{digits}d}"
