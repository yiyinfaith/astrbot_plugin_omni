"""数学表达式安全检查。

sympify 内部会 eval 字符串，表达式又来自 LLM（可被用户诱导），必须先检查再交给 sympy：
只允许数字、白名单里的变量和函数、算术与比较运算；纯数字的乘方限制大小，避免 9**9**9 卡死机器人。
"""

from __future__ import annotations

import ast
import math
import operator

import sympy
from sympy import SympifyError
from sympy import sympify as _sympify

MAX_LENGTH = 500
MAX_NUMERIC_EXPONENT = 1000
MAX_LITERAL_INT = 10**18
MAX_POW_DIGITS = 1500
FREE_VARS = {"x", "y", "z", "t", "theta", "phi"}
NAMES = FREE_VARS | {"pi", "E", "e", "True", "False"}
FUNCTIONS = {
    "sin", "cos", "tan", "asin", "acos", "atan", "sinh", "cosh", "tanh",
    "exp", "log", "ln", "sqrt", "abs", "Abs", "Max", "Min", "Heaviside", "sign",
    "Piecewise", "floor", "ceiling",
}
_BIN_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.BitAnd, ast.BitOr)
_CMP_OPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)
_OPERATORS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.Mod: operator.mod, ast.BitAnd: operator.and_, ast.BitOr: operator.or_,
}
_RELATIONS = {
    ast.Lt: sympy.Lt, ast.LtE: sympy.Le, ast.Gt: sympy.Gt, ast.GtE: sympy.Ge, ast.Eq: sympy.Eq, ast.NotEq: sympy.Ne,
}
_CONSTANTS = {"pi": sympy.pi, "E": sympy.E, "e": sympy.E, "True": sympy.true, "False": sympy.false}
_FUNCTION_ALIASES = {"abs": "Abs", "ln": "log"}


class UnsafeExpression(SympifyError):
    """归入 SympifyError，绘图函数会把它当作“表达式解析错误”提示给用户。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


def _magnitude(value) -> float:
    """估算纯数字表达式的数量级（以 10 为底的对数），0 返回负无穷，非有限值按 0 处理。"""
    number = sympy.Abs(value.evalf(15)).evalf(15)
    if number.is_zero:
        return float("-inf")
    if not number.is_finite:
        return 0.0
    return float(sympy.log(number, 10).evalf(15))


def _limit_exponent(exponent) -> None:
    """限制指数里的常数部分；变量部分不会触发大数计算，不限制。"""
    constant = exponent if exponent.is_number else exponent.as_coeff_Add()[0]
    if _magnitude(constant) > math.log10(MAX_NUMERIC_EXPONENT) + 1e-9:
        raise UnsafeExpression(f"指数不能超过 {MAX_NUMERIC_EXPONENT}")


def _guarded_pow(base, exponent):
    _limit_exponent(exponent)
    if base.is_number and exponent.is_number:
        digits = _magnitude(base) * abs(complex(exponent.evalf(15)))
        if math.isfinite(digits) and abs(digits) > MAX_POW_DIGITS:
            raise UnsafeExpression("乘方结果过大")
    result = base**exponent
    # (2**(x+1000))**1000 会被合并成 2**(1000*x+1000000)，合并后的指数也要检查
    if isinstance(result, (sympy.Pow, sympy.exp)):
        _limit_exponent(result.as_base_exp()[1])
    return result


def _guarded_eval(node: ast.AST):
    """由内向外逐步求值，每一步乘方先估算大小再计算，保证整个表达式交给 sympify 时不会卡死。"""
    if isinstance(node, ast.Constant):
        return sympy.sympify(node.value)
    if isinstance(node, ast.Name):
        if node.id in _CONSTANTS:
            return _CONSTANTS[node.id]
        return sympy.Symbol(node.id)
    if isinstance(node, ast.BinOp):
        left, right = _guarded_eval(node.left), _guarded_eval(node.right)
        if isinstance(node.op, ast.Pow):
            return _guarded_pow(left, right)
        return _OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp):
        value = _guarded_eval(node.operand)
        if isinstance(node.op, ast.USub):
            return -value
        return value if isinstance(node.op, ast.UAdd) else sympy.Not(value)
    if isinstance(node, ast.Compare):
        items = [_guarded_eval(item) for item in (node.left, *node.comparators)]
        return sympy.And(*(
            _RELATIONS[type(op)](items[i], items[i + 1]) for i, op in enumerate(node.ops)
        ))
    if isinstance(node, ast.BoolOp):
        values = [_guarded_eval(item) for item in node.values]
        return sympy.And(*values) if isinstance(node.op, ast.And) else sympy.Or(*values)
    if isinstance(node, ast.Tuple):
        return tuple(_guarded_eval(item) for item in node.elts)
    if isinstance(node, ast.Call):
        args = [_guarded_eval(item) for item in node.args]
        if node.func.id in ("exp", "sinh", "cosh") and args:
            _limit_exponent(args[0])
        return getattr(sympy, _FUNCTION_ALIASES.get(node.func.id, node.func.id))(*args)
    raise UnsafeExpression("表达式里含有不支持的语法")


def _check(node: ast.AST) -> None:
    if isinstance(node, ast.Expression):
        _check(node.body)
    elif isinstance(node, ast.Constant):
        if not isinstance(node.value, (int, float, bool)):
            raise UnsafeExpression("表达式里不能有字符串")
        if isinstance(node.value, int) and not isinstance(node.value, bool):
            if abs(node.value) > MAX_LITERAL_INT:
                raise UnsafeExpression("数字常量过大")
        elif isinstance(node.value, float) and not math.isfinite(node.value):
            raise UnsafeExpression("表达式包含非有限数值")
    elif isinstance(node, ast.Name):
        if node.id not in NAMES and node.id not in FUNCTIONS:
            raise UnsafeExpression(f"不支持的名称「{node.id}」")
    elif isinstance(node, ast.BinOp):
        if not isinstance(node.op, _BIN_OPS):
            raise UnsafeExpression("不支持的运算符")
        _check(node.left)
        _check(node.right)
    elif isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.USub, ast.UAdd, ast.Invert, ast.Not)):
            raise UnsafeExpression("不支持的运算符")
        _check(node.operand)
    elif isinstance(node, ast.Compare):
        if not all(isinstance(op, _CMP_OPS) for op in node.ops):
            raise UnsafeExpression("不支持的比较运算")
        _check(node.left)
        for item in node.comparators:
            _check(item)
    elif isinstance(node, ast.BoolOp):
        for item in node.values:
            _check(item)
    elif isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.keywords:
            raise UnsafeExpression("不支持的函数调用")
        if node.func.id not in FUNCTIONS:
            raise UnsafeExpression(f"不支持的函数「{node.func.id}」")
        for arg in node.args:
            _check(arg)
    elif isinstance(node, ast.Tuple):
        for item in node.elts:
            _check(item)
    else:
        raise UnsafeExpression("表达式里含有不支持的语法")


def check_expression(expression: str) -> None:
    """不安全或不支持时抛出 UnsafeExpression。"""
    if not isinstance(expression, str):
        raise UnsafeExpression("表达式必须是文本")
    if len(expression) > MAX_LENGTH:
        raise UnsafeExpression(f"表达式过长（最多 {MAX_LENGTH} 个字符）")
    try:
        tree = ast.parse(expression.replace("^", "**").strip(), mode="eval")
    except SyntaxError as exc:
        raise UnsafeExpression("表达式语法错误") from exc
    _check(tree)
    try:
        _guarded_eval(tree.body)
    except UnsafeExpression:
        raise
    except Exception as exc:
        raise UnsafeExpression(f"表达式无法计算（{exc}）") from exc


def safe_sympify(expression, *args, **kwargs):
    """先做安全检查再交给 sympy.sympify；非字符串（已是 sympy 对象或数字）直接放行。"""
    if isinstance(expression, str):
        check_expression(expression)
    return _sympify(expression, *args, **kwargs)
