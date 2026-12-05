"""Budget core: pricing, ledger, fail-closed behaviour. No ADK needed."""

import math
import threading

import pytest

from agent_interlock import verify
from agent_interlock.budget import Budget, Price, PriceTable, UnpricedModel, Usage

FLASH = Price(input=0.30, output=2.50, cached_input=0.03)
TABLE = PriceTable({"gemini-2.5-flash": FLASH, "gemini-2.5": Price(1.0, 10.0)})


@pytest.mark.parametrize("bad", [-1, math.nan, math.inf, True, "1"])
def test_price_rejects_bad_numbers(bad):
    with pytest.raises((ValueError, TypeError)):
        Price(input=bad, output=1.0)


def test_usage_validation():
    with pytest.raises(ValueError):
        Usage(input_tokens=-1)
    with pytest.raises(ValueError):
        Usage(input_tokens=10, cached_tokens=11)


def test_lookup_exact_then_longest_prefix_then_default():
    assert TABLE.price("gemini-2.5-flash") is FLASH
    assert TABLE.price("gemini-2.5-flash-001") is FLASH  # longest prefix wins
    assert TABLE.price("gemini-2.5-pro").input == 1.0
    with pytest.raises(UnpricedModel):
        TABLE.price("claude-opus-5-5")
    with pytest.raises(UnpricedModel):
        TABLE.price(None)
    fallback = Price(5.0, 25.0)
    assert PriceTable({}, default=fallback).price("anything") is fallback
    with pytest.raises(ValueError):
        PriceTable({})


def test_cost_bills_cached_tokens_at_cached_rate():
    u = Usage(input_tokens=1_000_000, cached_tokens=400_000, output_tokens=100_000)
    # 600k fresh * 0.30 + 400k cached * 0.03 + 100k out * 2.50  (per 1M)
    assert TABLE.cost("gemini-2.5-flash", u) == pytest.approx(0.18 + 0.012 + 0.25)
    no_cache_rate = Usage(input_tokens=1_000_000, cached_tokens=1_000_000)
    assert TABLE.cost("gemini-2.5-pro", no_cache_rate) == pytest.approx(1.0)


def test_ceiling_refuses_next_call_and_records_overshoot():
    b = Budget(0.01, TABLE)
    assert b.refuse("s1", "gemini-2.5-flash") is None
    big = Usage(input_tokens=10_000, output_tokens=10_000)  # 0.003 + 0.025 EUR
    total = b.charge("s1", "gemini-2.5-flash", big, agent="planner")
    assert total == pytest.approx(0.028)
    reason = b.refuse("s1", "gemini-2.5-flash", agent="planner")
    assert reason and "budget spent" in reason
    rec = b.audit.records[-1]
    assert rec["kind"] == "budget_exceeded" and rec["scope"] == "s1"
    assert rec["spent_eur"] == pytest.approx(0.028) and rec["max_eur"] == 0.01
    assert b.refuse("s2", "gemini-2.5-flash") is None  # scopes are independent
    assert verify(b.audit.records) == (True, None)


def test_unpriced_model_is_refused_before_and_trips_after():
    b = Budget(1.0, TABLE)
    assert "no price" in b.refuse("s", "claude-opus-5-5")
    b.charge("s", "claude-opus-5-5", Usage(10, 0, 10))  # e.g. model swapped mid-run
    assert b.spent("s") == 0.0
    assert "no price" in b.refuse("s", "gemini-2.5-flash")  # latched for the scope
    kinds = [r["kind"] for r in b.audit.records]
    assert kinds.count("budget_tripped") == 1


def test_trip_latches_until_named_reset():
    b = Budget(1.0, TABLE)
    b.trip("s", "model response without usage metadata")
    b.trip("s", "again")  # logged once, first reason kept
    assert b.refuse("s", "gemini-2.5-flash") == "model response without usage metadata"
    b.reset("s", operator="lead")
    assert b.refuse("s", "gemini-2.5-flash") is None
    assert b.audit.records[-1] == {
        **b.audit.records[-1],
        "kind": "budget_reset",
        "operator": "lead",
    }


def test_parallel_charges_do_not_lose_updates():
    b = Budget(1e9, TABLE)
    u = Usage(input_tokens=1_000, output_tokens=1_000)
    one = TABLE.cost("gemini-2.5-flash", u)

    def worker():
        for _ in range(200):
            b.charge("s", "gemini-2.5-flash", u)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert b.spent("s") == pytest.approx(one * 1600)


def test_scope_table_is_bounded_lru():
    b = Budget(1.0, TABLE, max_scopes=2)
    u = Usage(1000, 0, 1000)
    for s in ("a", "b", "a", "c"):  # "b" is least recently used when "c" arrives
        b.charge(s, "gemini-2.5-flash", u)
    assert b.spent("b") == 0.0 and b.spent("a") > 0 and b.spent("c") > 0


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf])
def test_budget_needs_a_positive_ceiling(bad):
    with pytest.raises(ValueError):
        Budget(bad, TABLE)
