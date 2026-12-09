"""End-to-end: every stress scenario, several seeds, all safety invariants must hold."""
import pytest

from pmbot.sim.runner import run_scenario
from pmbot.sim.synthetic import SCENARIOS

SEEDS = [1, 7, 42]


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", list(SCENARIOS))
def test_invariants_hold(name, seed):
    r = run_scenario(name, seed)
    failed = [f"{i.name}: {i.detail}" for i in r.invariants if not i.passed]
    assert not failed, failed


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_same_seed_same_result(name):
    assert run_scenario(name, 42).fingerprint == run_scenario(name, 42).fingerprint


def test_different_seed_different_path():
    assert run_scenario("calm", 1).fingerprint != run_scenario("calm", 2).fingerprint


def test_crash_trips_daily_loss_kill_switch():
    r = run_scenario("crash", 42)
    assert r.kill_switch and r.kill_switch.startswith("daily_loss")


def test_spread_and_liquidity_guards_fire():
    assert run_scenario("spread_blowout", 42).rejections_by_reason.get("spread_too_wide", 0) > 0
    assert run_scenario("liquidity_drain", 42).rejections_by_reason.get("spread_too_wide", 0) \
        + run_scenario("liquidity_drain", 42).rejections_by_reason.get("insufficient_liquidity", 0) > 0


def test_stale_feed_is_detected():
    assert run_scenario("stale_feed", 42).stale_skips > 0


def test_api_failures_are_retried_without_duplicates():
    r = run_scenario("api_failures", 42)
    assert r.exchange_retries > 0
    assert all(i.passed for i in r.invariants)
