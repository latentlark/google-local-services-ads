"""Regression guards for the failure paths (the public 30-day failure could not be inspected from the owner token,
so every path that can end a run FAILED is pinned here)."""
from pathlib import Path

from src import failsafe
from src import main as M

SRC = (Path(__file__).resolve().parents[1] / 'src' / 'main.py').read_text()


def test_main_has_outer_guard_and_inner_safety_net():
    assert 'async with Actor, failsafe.guard(' in SRC
    assert 'except Exception as e:  # noqa: BLE001 - safety net' in SRC


def test_memory_stop_thresholds_sane():
    assert 0.6 <= M.MEM_STOP_LOOKUPS < M.MEM_STOP_SEARCHES < 0.95


def test_mem_high(monkeypatch):
    monkeypatch.setattr(failsafe, 'mem_fraction', lambda: 0.9)
    assert M.mem_high(0.88) and M.mem_high(0.80)
    monkeypatch.setattr(failsafe, 'mem_fraction', lambda: 0.5)
    assert not M.mem_high(0.80)
    monkeypatch.setattr(failsafe, 'mem_fraction', lambda: None)
    assert not M.mem_high(0.80)


def test_mem_fraction_reads_proc(monkeypatch):
    monkeypatch.setenv('ACTOR_MEMORY_MBYTES', '256')
    f = failsafe.mem_fraction()
    assert f is not None and 0 < f < 5


def test_redact_hides_secrets():
    s = failsafe.redact('http://groups-RESIDENTIAL:apify_proxy_abc123@proxy.apify.com:8000 token=XYZ apify_api_Q1w2')
    assert 'abc123' not in s and 'XYZ' not in s and 'Q1w2' not in s
