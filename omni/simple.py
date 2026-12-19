"""今日人品与 LLM 精确计算工具。"""

from __future__ import annotations

import ast
import hashlib
import math
import operator
import random
from datetime import datetime
from fractions import Fraction

from .common import BEIJING

FORTUNE_DESCRIPTIONS = (
    (1, 10, "今天是不太顺利的一天，建议多加小心！"),
    (11, 30, "今天的运势一般，适合做一些小事情！"),
    (31, 60, "今天的运势不错，可以尝试一些新的事物！"),
    (61, 80, "今天的运势很好，适合做一些大事情！"),
    (81, 100, "今天的运势非常好，万事如意！"),
)


def jrrp(user_id: str, user_name: str, now: datetime | None = None) -> str:
    """同一用户同一天（北京时间）结果固定，范围 1-100。"""
    now = now or datetime.now(BEIJING)
    seed = hashlib.sha256(f"{now:%Y-%m-%d}:{user_id}".encode()).hexdigest()
    rp = random.Random(seed).randint(1, 100)
    desc = next((d for low, high, d in FORTUNE_DESCRIPTIONS if low <= rp <= high), "今天的运势未知，请自行判断！")
    return f"{user_name}，你今天的人品是{rp}，{desc}"


PREFIX = "按照你的人设回答用户结果是:"
_FUNCS = {
    "sqrt": math.sqrt, "abs": abs, "round": round, "log": math.log, "log10": math.log10,
    "exp": math.exp, "sin": math.sin, "cos": math.cos, "tan": math.tan, "floor": math.floor,
    "ceil": math.ceil, "min": min, "max": max, "pow": pow,
}
_CONSTS = {"pi": math.pi, "e": math.e}
_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_CMPOPS = {
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.Eq: operator.eq, ast.NotEq: operator.ne,
}


MAX_DIGITS = 4000
MAX_FRACTION_BITS = 15000


def _pow_digits(base, exponent) -> float:
    """估算乘方结果的位数，防止 (9**1000)**1000 或接近 1 的大分数卡死主线程。"""
    try:
        exp = abs(float(exponent))
        if not math.isfinite(exp):
            return float("inf")
        if exp == 0:
            return 1.0
        base_f = abs(Fraction(base))
        if base_f in (0, 1):
            return 0.0
        bits = max(base_f.numerator.bit_length(), base_f.denominator.bit_length())
        return bits * math.log10(2) * exp
    except (TypeError, ValueError, OverflowError):
        return float("inf")


def _check_value(val):
    if isinstance(val, complex):
        raise ValueError("不支持复数运算")
    if isinstance(val, Fraction):
        if max(val.numerator.bit_length(), val.denominator.bit_length()) > MAX_FRACTION_BITS:
            raise ValueError("结果太大")
    return val


def _safe_pow(left, right):
    if isinstance(right, complex) or isinstance(left, complex):
        raise ValueError("不支持复数运算")
    whole = isinstance(left, int) or (isinstance(left, Fraction) and left.denominator == 1)
    if abs(right) > (1000 if whole else 10**9):
        raise ValueError("指数太大")
    if _pow_digits(left, right) > MAX_DIGITS:
        if isinstance(left, Fraction) and left.denominator == 1:
            raise ValueError("结果太大")
        # 1.0001**1000 这类小数的精确分数很长但结果不大，改用浮点数计算
        try:
            result = _check_value(operator.pow(float(left), float(right)))
        except OverflowError:
            raise ValueError("结果太大") from None
        if result == 0 and left != 0:
            raise ValueError("结果太接近 0")
        return result
    if isinstance(right, Fraction) and right.denominator != 1:
        left, right = float(left), float(right)
    return _check_value(operator.pow(left, right))


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        if isinstance(node.value, float) and not math.isfinite(node.value):
            raise ValueError("数值不是有限数")
        return _check_value(Fraction(str(node.value)) if isinstance(node.value, float) else Fraction(node.value))
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _eval(node.operand)
        return value if isinstance(node.op, ast.UAdd) else -value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow):
            return _safe_pow(left, right)
        return _check_value(_BINOPS[type(node.op)](left, right))
    if isinstance(node, ast.Compare) and all(type(op) in _CMPOPS for op in node.ops):
        left = _eval(node.left)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval(comp)
            if not _CMPOPS[type(op)](left, right):
                return False
            left = right
        return True
    if (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in _FUNCS and not node.keywords
    ):
        args = [_eval(a) for a in node.args]
        fn = node.func.id
        if fn in ("abs", "min", "max"):
            return _check_value(_FUNCS[fn](*args))
        if fn == "pow":
            if len(args) != 2:
                raise ValueError("pow 需要 2 个参数")
            return _safe_pow(args[0], args[1])
        if fn == "round":
            if not (1 <= len(args) <= 2):
                raise ValueError("round 需要 1 或 2 个参数")
            ndigits = int(args[1]) if len(args) > 1 else 0
            if abs(ndigits) > 100:
                raise ValueError("round 小数位数超出范围")
            if isinstance(args[0], Fraction):
                # 按四舍五入处理，Python 的 round 是“四舍六入五成双”
                scaled = abs(args[0]) * Fraction(10) ** ndigits + Fraction(1, 2)
                value = Fraction(scaled.numerator // scaled.denominator) / Fraction(10) ** ndigits
                return _check_value(-value if args[0] < 0 else value)
            return _check_value(Fraction(str(round(float(args[0]), ndigits))))
        return _check_value(_FUNCS[fn](*[float(a) for a in args]))
    raise ValueError("只支持数字、+ - * / // % **、括号、比较和常用数学函数")


def _exact_decimal(value: Fraction) -> str:
    """能写成有限小数（最多 15 位）时返回精确结果，否则返回空。"""
    places = next((n for n in range(1, 16) if 10**n % value.denominator == 0), 0)
    if not places or abs(value) >= 10**30:
        return ""
    whole, part = divmod(abs(value.numerator) * (10**places // value.denominator), 10**places)
    return f"{'-' if value < 0 else ''}{whole}.{part:0{places}d}"


def _fmt(value) -> str:
    if isinstance(value, bool):
        return "成立" if value else "不成立"
    if isinstance(value, complex):
        raise ValueError("不支持复数结果")
    if isinstance(value, Fraction):
        if value.denominator == 1:
            digits = str(abs(value.numerator))
            if len(digits) <= 30:
                return str(value.numerator)
            sign = "-" if value < 0 else ""
            return f"{sign}{digits[0]}.{digits[1:10].rstrip('0') or '0'}e+{len(digits) - 1}"
        if exact := _exact_decimal(value):
            return exact
        try:
            value = float(value)
        except OverflowError:
            raise ValueError("结果太大") from None
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("结果不是有限数")
        # 大数也要留几位小数，固定 10 位有效数字会把金额抹成整数
        size = abs(value)
        digits = min(15, int(math.log10(size)) + 5) if 1e6 <= size < 1e15 else 10
        return f"{value:.{digits}g}"
    return str(value)


def calculate(expression: str) -> str:
    """安全地计算算式；整数和小数的加减乘除按精确分数计算，避免浮点误差。"""
    expr = (expression or "").strip().replace("×", "*").replace("÷", "/").replace("^", "**")
    expr = expr.replace("（", "(").replace("）", ")").replace("，", ",")
    if not expr:
        return f"{PREFIX}没有给出算式。"
    if len(expr) > 300:
        return f"{PREFIX}算式太长，无法计算。"
    try:
        result = _eval(ast.parse(expr, mode="eval"))
        return f"{PREFIX}{_fmt(result)}。"
    except ZeroDivisionError:
        return f"{PREFIX}除数不能为 0，这道题没有结果。"
    except (ValueError, TypeError, SyntaxError, OverflowError, RecursionError) as exc:
        return f"{PREFIX}无法计算「{expression}」：{exc}"
