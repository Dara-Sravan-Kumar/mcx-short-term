"""Phase 1 — strategy-as-data + a safe expression evaluator.

A discovered/mixed strategy is DATA (a dict spec), never code. Its ``entry_expr``
is a boolean expression over ONLY the indicator vocabulary the bot already
computes per instrument per day (the ``Snapshot`` dataclass fields, auto-derived
below into ``INDICATOR_FIELDS``).

Expressions are evaluated by a HAND-WRITTEN AST interpreter — NO ``eval``/``exec``,
no builtins, no attribute / subscript / lambda / comprehension access; only
whitelisted names, numeric & boolean literals, boolean ops, comparisons,
arithmetic, an ``x if c else y`` conditional, and calls limited to ``abs/min/max``.
Everything is validated up front (``validate_expr``); at scan time runtime errors
are swallowed so a bad strategy simply never fires and never crashes a scan.

Direction is EXPLICIT (LONG or SHORT), evaluated as written — we deliberately do
NOT auto-mirror price-level expressions (mirroring ``close > high_252d`` into a
correct short needs the inequality to flip, which value-substitution can't do).
Generators emit a correct per-direction expression instead. Numeric thresholds
are inlined as literals in the expression, which is what the mutator perturbs.
"""
from __future__ import annotations

import ast
import dataclasses

from mcxbot.indicators import Snapshot

# --- indicator whitelist, auto-derived from the Snapshot dataclass ------------
# Non-numeric identity fields are excluded: expressions may not reference them.
_NON_INDICATOR = {"commodity", "date"}
INDICATOR_FIELDS: tuple[str, ...] = tuple(
    f.name for f in dataclasses.fields(Snapshot) if f.name not in _NON_INDICATOR
)
_WHITELIST = frozenset(INDICATOR_FIELDS)

ALLOWED_FUNCS = {"abs": abs, "min": min, "max": max}
DIRECTIONS = ("LONG", "SHORT")

# AST node types the interpreter accepts. Anything else is rejected up front.
_ALLOWED_NODES = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not,
    ast.USub, ast.UAdd, ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div,
    ast.Mod, ast.Compare, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq,
    ast.Name, ast.Load, ast.Call, ast.Constant, ast.IfExp,
)


class ExprError(ValueError):
    """Raised by validate_expr for unsafe or unknown expressions."""


def validate_expr(expr: str, whitelist=_WHITELIST) -> ast.Expression:
    """Parse + statically validate an expression. Raise ExprError on anything
    unsafe, unknown, or not on the whitelist. Returns the parsed AST on success."""
    if not isinstance(expr, str) or not expr.strip():
        raise ExprError("empty expression")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ExprError(f"syntax error: {exc}") from None
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise ExprError(f"disallowed syntax: {type(node).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_FUNCS:
                raise ExprError("only abs/min/max calls are allowed")
            if node.keywords:
                raise ExprError("keyword arguments are not allowed")
        elif isinstance(node, ast.Name):
            if node.id not in whitelist and node.id not in ALLOWED_FUNCS:
                raise ExprError(f"unknown name: {node.id!r}")
        elif isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float, bool)):
                raise ExprError(f"disallowed constant: {node.value!r}")
    return tree


def _ev(node, env: dict):
    if isinstance(node, ast.Expression):
        return _ev(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise ExprError(f"unknown name: {node.id!r}")
    if isinstance(node, ast.BoolOp):
        vals = (_ev(v, env) for v in node.values)
        return all(vals) if isinstance(node.op, ast.And) else any(vals)
    if isinstance(node, ast.UnaryOp):
        v = _ev(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not v
        return -v if isinstance(node.op, ast.USub) else +v
    if isinstance(node, ast.BinOp):
        left, right, op = _ev(node.left, env), _ev(node.right, env), node.op
        if isinstance(op, ast.Add):
            return left + right
        if isinstance(op, ast.Sub):
            return left - right
        if isinstance(op, ast.Mult):
            return left * right
        if isinstance(op, ast.Div):
            return left / right
        return left % right
    if isinstance(node, ast.Compare):
        left = _ev(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            right = _ev(comparator, env)
            if not _compare(op, left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call):
        return ALLOWED_FUNCS[node.func.id](*[_ev(a, env) for a in node.args])
    if isinstance(node, ast.IfExp):
        return _ev(node.body, env) if _ev(node.test, env) else _ev(node.orelse, env)
    raise ExprError(f"cannot evaluate {type(node).__name__}")


def _compare(op, left, right) -> bool:
    if isinstance(op, ast.Lt):
        return left < right
    if isinstance(op, ast.LtE):
        return left <= right
    if isinstance(op, ast.Gt):
        return left > right
    if isinstance(op, ast.GtE):
        return left >= right
    if isinstance(op, ast.Eq):
        return left == right
    return left != right


def snapshot_env(snap: Snapshot) -> dict:
    """Field->value map for the interpreter (None-valued fields stay None; any
    expression that touches them raises and is swallowed to False)."""
    return {name: getattr(snap, name) for name in INDICATOR_FIELDS}


def eval_expr(tree, snap: Snapshot) -> bool:
    """Evaluate a validated AST (or raw expression string) against a snapshot.
    ALL runtime errors (None comparisons, div-by-zero, ...) are swallowed to
    False so a malformed strategy never fires and never crashes a scan."""
    try:
        if isinstance(tree, str):
            tree = validate_expr(tree)
        return bool(_ev(tree, snapshot_env(snap)))
    except Exception:
        return False


# --- spec validation ----------------------------------------------------------
REQUIRED_SPEC_KEYS = ("entry_expr", "direction")


def validate_spec(spec: dict) -> None:
    """Validate a strategy-as-data spec. Raises ExprError on any problem."""
    if not isinstance(spec, dict):
        raise ExprError("spec must be a dict")
    for key in REQUIRED_SPEC_KEYS:
        if key not in spec:
            raise ExprError(f"spec missing required key: {key!r}")
    if spec["direction"] not in DIRECTIONS:
        raise ExprError(f"direction must be one of {DIRECTIONS}")
    validate_expr(spec["entry_expr"])   # raises if unsafe/unknown


def is_expressible(expr: str) -> tuple[bool, str]:
    """(ok, reason) — cheap check used by the discoverer to decide register vs
    flag 'needs indicator X'. reason is '' on success."""
    try:
        validate_expr(expr)
        return True, ""
    except ExprError as exc:
        return False, str(exc)
