"""Phase 4 — genetic mixer.

Treats the fleet's EXPR strategies as a gene pool ranked by historical fitness
and breeds offspring specs by CROSSOVER (combine winning conditions from two
parents) and MUTATE (nudge a threshold literal, add or drop a condition). A
built-in gene library bootstraps the pool before the web discoverer has produced
any EXPR variants, and keeps genetic diversity flowing.

The mixer only PROPOSES candidate specs — offspring must clear the Phase 2
backtest gate (strategy_gate.passes_gate) before they ever enter the fleet.
Pure/stateless (no DB, no gate) so it is fully deterministic under a seeded RNG.
"""
from __future__ import annotations

import ast
import random
import re

from mcxbot import strategy_expr

_FIELD_RE = re.compile(r"[a-z_][a-z0-9_]*")


def _gene_fields(gene: str) -> set[str]:
    """Indicator field names referenced by a gene expression."""
    return {t for t in _FIELD_RE.findall(gene) if t in strategy_expr.INDICATOR_FIELDS}


def _bias_genes(direction: str, seek_fields: set, avoid_fields: set) -> list[str]:
    """Post-mortem-biased gene library for a direction: drop genes touching a
    field the book is LOSING on (avoid_fields), and duplicate genes touching a
    field the winners share (seek_fields) so they're picked more often. Never
    returns empty — if bias would erase the pool, fall back to the full library."""
    if not seek_fields and not avoid_fields:
        return _GENES[direction]
    biased: list[str] = []
    for g in _GENES[direction]:
        fields = _gene_fields(g)
        if fields & avoid_fields:
            continue
        biased.append(g)
        if fields & seek_fields:
            biased.append(g)   # second copy raises its selection probability
    return biased or list(_GENES[direction])

# Condition genes over the existing indicator vocabulary, per direction. These
# are the same ideas the hardcoded channels encode, expressed as data.
LONG_GENES = [
    "rsi > 55", "rsi < 68", "close > sma20", "close > sma50", "sma20 > sma50",
    "cmf > 0.05", "cmf > cmf_prev", "vol_ratio > 1.3", "mom_20d > 2",
    "mom_5d > 0", "macd_hist > 0", "macd_hist > macd_hist_prev",
    "macd_bullish_cross_recent", "close > high_252d * 0.99",
    "close > anchored_vwap", "close > volume_poc", "closes_above_sma20 >= 2",
]
SHORT_GENES = [
    "rsi < 45", "rsi > 32", "close < sma20", "close < sma50", "sma20 < sma50",
    "cmf < -0.05", "cmf < cmf_prev", "vol_ratio > 1.3", "mom_20d < -2",
    "mom_5d < 0", "macd_hist < 0", "macd_hist < macd_hist_prev",
    "macd_bearish_cross_recent", "close < low_252d * 1.01",
    "close < anchored_vwap_high", "close < volume_poc", "closes_below_sma20 >= 2",
]
_GENES = {"LONG": LONG_GENES, "SHORT": SHORT_GENES}

MAX_CONJUNCTS = 5


def _conjuncts(expr: str) -> list[str]:
    """Top-level AND conjuncts of an expression (OR-groups kept intact)."""
    body = ast.parse(expr, mode="eval").body
    if isinstance(body, ast.BoolOp) and isinstance(body.op, ast.And):
        return [ast.unparse(v) for v in body.values]
    return [ast.unparse(body)]


def _join(conjuncts: list[str]) -> str:
    seen: list[str] = []
    for c in conjuncts:
        if c not in seen:
            seen.append(c)
    return " and ".join(seen)


class _NudgeConstant(ast.NodeTransformer):
    """Scale exactly one numeric literal (never a name like sma20/high_252d)."""

    def __init__(self, rng: random.Random, target: int):
        self.rng, self.target, self.i = rng, target, 0

    def visit_Constant(self, node):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            if self.i == self.target:
                node.value = round(node.value * self.rng.uniform(0.85, 1.15), 3)
            self.i += 1
        return node


def _count_constants(expr: str) -> int:
    return sum(
        1 for n in ast.walk(ast.parse(expr, mode="eval"))
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float))
        and not isinstance(n.value, bool)
    )


def _nudge_literal(expr: str, rng: random.Random) -> str:
    n = _count_constants(expr)
    if n == 0:
        return expr
    tree = ast.parse(expr, mode="eval")
    _NudgeConstant(rng, rng.randrange(n)).visit(tree)
    return ast.unparse(tree.body)


def crossover(a_expr: str, b_expr: str, rng: random.Random) -> str:
    pool = _conjuncts(a_expr) + _conjuncts(b_expr)
    rng.shuffle(pool)
    uniq: list[str] = []
    for c in pool:
        if c not in uniq:
            uniq.append(c)
    k = min(len(uniq), max(2, rng.randint(2, MAX_CONJUNCTS)))
    return _join(uniq[:k])


def mutate(expr: str, direction: str, rng: random.Random,
           genes: list[str] | None = None) -> str:
    conjuncts = _conjuncts(expr)
    genes = genes if genes is not None else _GENES[direction]
    op = rng.choice(["nudge", "add", "drop"])
    if op == "add":
        gene = rng.choice(genes)
        if gene not in conjuncts and len(conjuncts) < MAX_CONJUNCTS:
            conjuncts.append(gene)
    elif op == "drop" and len(conjuncts) > 1:
        conjuncts.pop(rng.randrange(len(conjuncts)))
    else:
        return _join([_nudge_literal(c, rng) if c == rng.choice(conjuncts) else c
                      for c in conjuncts])
    return _join(conjuncts)


def _random_from_genes(direction: str, rng: random.Random,
                       genes: list[str] | None = None) -> str:
    genes = list(genes if genes is not None else _GENES[direction])
    rng.shuffle(genes)
    return _join(genes[: rng.randint(2, 3)])


def _spec(expr: str, direction: str, origin: str, parents: list[str],
          min_rr: float) -> dict | None:
    """Validate and wrap an expression into a spec; None if it won't validate."""
    try:
        strategy_expr.validate_expr(expr)
    except strategy_expr.ExprError:
        return None
    if not expr.strip():
        return None
    return {
        "entry_expr": expr,
        "direction": direction,
        "min_reward_risk": round(min_rr, 2),
        "source": f"mixer:{origin}",
        "rationale": f"bred via {origin} from {', '.join(parents) or 'gene pool'}",
        "parents": parents,
    }


def breed(pool: list[dict], n: int, rng: random.Random | None = None,
          default_rr: float = 1.5, seek_fields: set | None = None,
          avoid_fields: set | None = None) -> list[dict]:
    """Produce up to n distinct offspring specs.

    pool: list of parent dicts {entry_expr, direction, variant_key?, min_reward_risk?}
    ranked best-first (caller sorts by fitness). Falls back to gene-library
    generation when the pool is too small, so it works from day one.

    seek_fields / avoid_fields (from the post-mortem) bias the gene library used
    for mutation + cold generation toward what the book has been winning on and
    away from what it has been losing on. Crossover of parent conditions is left
    untouched — proven parents already encode their own fields.
    """
    rng = rng or random.Random()
    seek_fields, avoid_fields = seek_fields or set(), avoid_fields or set()
    genes_by_dir = {d: _bias_genes(d, seek_fields, avoid_fields)
                    for d in strategy_expr.DIRECTIONS}
    out: list[dict] = []
    seen: set[str] = set()
    attempts = 0
    while len(out) < n and attempts < n * 12:
        attempts += 1
        # bias parent selection toward the top of the ranked pool
        same_dir = pool
        roll = rng.random()
        if len(same_dir) >= 2 and roll < 0.6:
            a = same_dir[rng.randrange(max(1, len(same_dir) // 2))]
            candidates = [p for p in same_dir if p["direction"] == a["direction"]]
            b = candidates[rng.randrange(len(candidates))]
            expr = crossover(a["entry_expr"], b["entry_expr"], rng)
            if rng.random() < 0.5:
                expr = mutate(expr, a["direction"], rng, genes_by_dir[a["direction"]])
            direction, parents = a["direction"], [
                p.get("variant_key", "?") for p in (a, b)]
            min_rr = (a.get("min_reward_risk", default_rr)
                      + b.get("min_reward_risk", default_rr)) / 2
        elif same_dir and roll < 0.85:
            a = same_dir[rng.randrange(len(same_dir))]
            expr = mutate(a["entry_expr"], a["direction"], rng, genes_by_dir[a["direction"]])
            direction, parents = a["direction"], [a.get("variant_key", "?")]
            min_rr = a.get("min_reward_risk", default_rr)
        else:
            direction = rng.choice(strategy_expr.DIRECTIONS)
            expr = _random_from_genes(direction, rng, genes_by_dir[direction])
            parents, min_rr = [], default_rr

        spec = _spec(expr, direction, "crossover" if parents[:1] else "genesis",
                     parents, min_rr)
        if spec is None or spec["entry_expr"] in seen:
            continue
        seen.add(spec["entry_expr"])
        out.append(spec)
    return out
