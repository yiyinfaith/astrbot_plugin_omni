"""数学表达式安全检查。

sympify 内部会 eval 字符串，表达式又来自 LLM（可被用户诱导），必须先检查再交给 sympy：
只允许数字、白名单里的变量和函数、算术与比较运算；纯数字的乘方限制大小，避免 9**9**9 卡死机器人。
"""

from __future__ import annotations

import ast
import math
import operator

from sympy import Integer, Number, Pow, SympifyError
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
_ARITH = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


class UnsafeExpression(SympifyError):
    """归入 SympifyError，绘图函数会把它当作“表达式解析错误”提示给用户。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


def _has_free_var(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Name) and n.id in FREE_VARS for n in ast.walk(node))


def _has_pow(node: ast.AST) -> bool:
    return any(isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow) for n in ast.walk(node))


def _has_const_pow(node: ast.AST) -> bool:
    """检查子树里是否存在底数或指数不含自由变量的乘方（容易在化简阶段触发大数求值）。"""
    for n in ast.walk(node):
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow):
            if not _has_free_var(n.left) or not _has_free_var(n.right):
                return True
    return False


def _const_eval(node: ast.AST) -> float | None:
    """尝试估算不含自由变量的纯常数表达式的浮点大小，无法估算返回 None。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        val = float(node.value)
        if not math.isfinite(val):
            raise UnsafeExpression("表达式包含非有限数值")
        return val
    if isinstance(node, ast.Name):
        if node.id == "pi":
            return math.pi
        if node.id in ("E", "e"):
            return math.e
        return None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        val = _const_eval(node.operand)
        if val is None:
            return None
        return -val if isinstance(node.op, ast.USub) else val
    if isinstance(node, ast.BinOp) and type(node.op) in _ARITH:
        left = _const_eval(node.left)
        right = _const_eval(node.right)
        if left is None or right is None:
            return None
        try:
            val = _ARITH[type(node.op)](left, right)
        except (ZeroDivisionError, OverflowError):
            raise UnsafeExpression("指数或数值运算溢出")
        if not math.isfinite(val):
            raise UnsafeExpression("指数或数值运算结果非法")
        return val
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        args = [_const_eval(a) for a in node.args]
        if any(a is None for a in args):
            return None
        fn = node.func.id
        if fn in ("abs", "Abs") and len(args) == 1:
            return abs(args[0])
        if fn == "Max" and args:
            return max(args)
        if fn == "Min" and args:
            return min(args)
        if fn == "floor" and len(args) == 1:
            return float(math.floor(args[0]))
        if fn == "ceiling" and len(args) == 1:
            return float(math.ceil(args[0]))
    return None


def _check_exponent_subtree(node: ast.AST) -> None:
    """检查乘方指数子树：禁止嵌套常量乘方及超大字面量常数（防 2**(10**8 + 0*x) 等绕过）。"""
    if _has_const_pow(node):
        raise UnsafeExpression("不支持连续乘方")
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, (int, float)) and not isinstance(sub.value, bool):
            val = float(sub.value)
            if not math.isfinite(val) or abs(val) > MAX_NUMERIC_EXPONENT:
                raise UnsafeExpression(f"指数不能超过 {MAX_NUMERIC_EXPONENT}")
    if not _has_free_var(node):
        val = _const_eval(node)
        if val is not None and (not math.isfinite(val) or abs(val) > MAX_NUMERIC_EXPONENT):
            raise UnsafeExpression(f"指数不能超过 {MAX_NUMERIC_EXPONENT}")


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
        if isinstance(node.op, ast.Pow):
            _check_exponent_subtree(node.right)
            if not _has_free_var(node.left):
                if _has_pow(node.left):
                    raise UnsafeExpression("不支持连续乘方")
                base_val = _const_eval(node.left)
                exp_val = _const_eval(node.right)
                if base_val is not None and exp_val is not None:
                    if abs(base_val) > 1 and abs(exp_val) * math.log10(abs(base_val)) > MAX_POW_DIGITS:
                        raise UnsafeExpression("乘方结果过大")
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
        if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS or node.keywords:
            raise UnsafeExpression("不支持的函数调用")
        for arg in node.args:
            _check(arg)
    elif isinstance(node, ast.Tuple):
        for item in node.elts:
            _check(item)
    else:
        raise UnsafeExpression("表达式里含有不支持的语法")


def _check_sympy_tree(expr) -> None:
    """在未求值的 SymPy 表达式树上做二次安全审查。"""
    for num in expr.atoms(Integer):
        if abs(int(num)) > MAX_LITERAL_INT:
            raise UnsafeExpression("数字常量过大")
    for p in expr.atoms(Pow):
        base, exp = p.as_base_exp()
        if isinstance(exp, Number):
            try:
                exp_f = float(exp)
            except (TypeError, ValueError, OverflowError):
                raise UnsafeExpression("指数过大")
            if not math.isfinite(exp_f) or abs(exp_f) > MAX_NUMERIC_EXPONENT:
                raise UnsafeExpression(f"指数不能超过 {MAX_NUMERIC_EXPONENT}")
            if isinstance(base, Number):
                try:
                    base_f = abs(float(base))
                except (TypeError, ValueError, OverflowError):
                    raise UnsafeExpression("底数过大")
                if base_f > 1 and abs(exp_f) * math.log10(base_f) > MAX_POW_DIGITS:
                    raise UnsafeExpression("乘方结果过大")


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


def safe_sympify(expression, *args, **kwargs):
    """先做安全检查与未求值树审查再交给 sympy.sympify；非字符串（已是 sympy 对象或数字）直接放行。"""
    if isinstance(expression, str):
        check_expression(expression)
        raw_kwargs = dict(kwargs)
        want_eval = raw_kwargs.pop("evaluate", True)
        unevaluated = _sympify(expression, *args, evaluate=False, **raw_kwargs)
        _check_sympy_tree(unevaluated)
        if not want_eval:
            return unevaluated
        return _sympify(expression, *args, **kwargs)
    return _sympify(expression, *args, **kwargs)
