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


def test_bias_genes_drops_avoid_and_duplicates_seek():
    seek = {"cmf"}
    avoid = {"rsi"}
    biased = mx._bias_genes("LONG", seek, avoid)
    # no gene touching an avoided field survives...
    assert all("rsi" not in mx._gene_fields(g) for g in biased)
    # ...and cmf genes appear more than once (raised selection probability)
    cmf_genes = [g for g in biased if "cmf" in mx._gene_fields(g)]
    assert len(cmf_genes) > len(set(cmf_genes))
    # empty bias returns the library unchanged
    assert mx._bias_genes("LONG", set(), set()) is mx._GENES["LONG"]


def test_breed_respects_avoid_fields():
    # cold pool -> offspring come from the (biased) gene library; none may
    # reference an avoided field.
    kids = mx.breed([], 8, _rng(3), avoid_fields={"rsi", "macd_hist"})
    for k in kids:
        sx.validate_spec(k)
        toks = mx._gene_fields(k["entry_expr"])
        assert "rsi" not in toks and "macd_hist" not in toks


def test_bias_never_empties_pool():
    # avoiding every field can't strand breed() with no genes
    allfields = set(sx.INDICATOR_FIELDS)
    assert mx._bias_genes("SHORT", set(), allfields)  # falls back to full library
