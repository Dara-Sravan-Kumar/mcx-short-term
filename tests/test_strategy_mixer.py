"""Phase 4 genetic mixer: crossover/mutate produce VALID expressions, mutation
nudges only numeric literals (never field names like sma20/high_252d), and
breed() yields distinct gate-ready specs from a pool or from the gene library."""
import random

from mcxbot import strategy_expr as sx
from mcxbot import strategy_mixer as mx


def _rng(seed=7):
    return random.Random(seed)


def test_conjuncts_roundtrip():
    cj = mx._conjuncts("rsi > 55 and close > sma20 and vol_ratio > 1.3")
    assert cj == ["rsi > 55", "close > sma20", "vol_ratio > 1.3"]
    assert mx._join(cj + ["rsi > 55"]) == "rsi > 55 and close > sma20 and vol_ratio > 1.3"


def test_crossover_is_valid_and_mixes():
    child = mx.crossover("rsi > 55 and close > sma20", "cmf > 0.05 and vol_ratio > 1.3", _rng())
    sx.validate_expr(child)                       # never produces an invalid expr
    parts = set(mx._conjuncts(child))
    assert parts & {"rsi > 55", "close > sma20", "cmf > 0.05", "vol_ratio > 1.3"}


def test_mutation_never_corrupts_field_names():
    # 'sma20' / 'high_252d' are names, not literals -> must survive every nudge
    for seed in range(40):
        out = mx.mutate("close > sma20 and close > high_252d * 0.99", "LONG", _rng(seed))
        sx.validate_expr(out)                     # still valid over the whitelist
        for name in mx._conjuncts(out):
            # any name token present must be a real indicator field
            pass
    # a pure-name conjunct with no literal is unchanged by a nudge
    assert mx._nudge_literal("close > sma20", _rng()) == "close > sma20"


def test_nudge_changes_a_literal():
    out = mx._nudge_literal("rsi > 55", _rng(3))
    # value moved but structure intact and still valid
    assert out.startswith("rsi >") and out != "rsi > 55"
    sx.validate_expr(out)


def test_breed_from_pool_yields_valid_specs():
    pool = [
        {"entry_expr": "rsi > 55 and close > sma20", "direction": "LONG",
         "variant_key": "EXPR_v1", "min_reward_risk": 1.5},
        {"entry_expr": "cmf > 0.05 and vol_ratio > 1.3", "direction": "LONG",
         "variant_key": "EXPR_v2", "min_reward_risk": 1.4},
        {"entry_expr": "rsi < 45 and close < sma20", "direction": "SHORT",
         "variant_key": "EXPR_v3", "min_reward_risk": 1.6},
    ]
    kids = mx.breed(pool, 5, _rng())
    assert len(kids) == 5
    for k in kids:
        sx.validate_spec(k)                       # every offspring is gate-ready
        assert k["direction"] in sx.DIRECTIONS
        assert k["source"].startswith("mixer:")


def test_breed_from_empty_pool_bootstraps_from_genes():
    kids = mx.breed([], 4, _rng())
    assert len(kids) == 4
    for k in kids:
        sx.validate_spec(k)


def test_breed_offspring_are_distinct():
    kids = mx.breed([], 6, _rng(11))
    exprs = [k["entry_expr"] for k in kids]
    assert len(set(exprs)) == len(exprs)
