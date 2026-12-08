"""Focused unit tests for Module 15 Phase 2 benchmark statistics, consistency, and threshold evaluation."""

import pytest

from tests.load.benchmark_lounge import (
    check_queue_order_consistency,
    compute_sync_drift_ms,
    evaluate_thresholds,
    format_markdown_summary,
    percentile,
    summarize_latencies,
)


def test_percentile_and_summary_deterministic() -> None:
    vals = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]
    assert percentile(vals, 50) == 50.0
    assert percentile(vals, 95) == 100.0
    assert percentile(vals, 90) == 90.0

    summary = summarize_latencies(vals)
    assert summary == {
        "count": 10,
        "minMs": 10.0,
        "p50Ms": 50.0,
        "p95Ms": 100.0,
        "maxMs": 100.0,
        "meanMs": 55.0,
    }

    with pytest.raises(ValueError):
        percentile([], 95)
    with pytest.raises(ValueError):
        percentile([1.0], 0)
    with pytest.raises(ValueError):
        percentile([1.0], 101)


def test_compute_sync_drift_ms() -> None:
    assert compute_sync_drift_ms([]) == 0.0
    assert compute_sync_drift_ms([1000.0]) == 0.0
    assert compute_sync_drift_ms([1005.5, 1000.0, 1012.25]) == 12.25


def test_check_queue_order_consistency_passes_and_detects_disagreement() -> None:
    consistent = check_queue_order_consistency(
        {"u_1": ["t_1", "t_2"], "u_2": ["t_1", "t_2"]},
        expected_order=["t_1", "t_2"],
    )
    assert consistent["consistent"] is True
    assert consistent["disagreements"] == 0
    assert consistent["uniqueOrders"] == 1

    diverged = check_queue_order_consistency(
        {"u_1": ["t_1", "t_2"], "u_2": ["t_2", "t_1"]},
        expected_order=["t_1", "t_2"],
    )
    assert diverged["consistent"] is False
    assert diverged["disagreements"] == 1
    assert diverged["uniqueOrders"] == 2

    empty = check_queue_order_consistency({})
    assert empty["consistent"] is False
    assert empty["disagreements"] == 1


def test_evaluate_thresholds_strictly_enforces_all_prd_limits() -> None:
    passing_metrics = {
        "nonAiRest": {"count": 100, "p50Ms": 20.0, "p95Ms": 85.0, "maxMs": 120.0},
        "queueSyncDrift": {"count": 20, "p50Ms": 5.0, "p95Ms": 18.0, "maxMs": 42.0},
        "wsFanout": {"count": 40, "p50Ms": 30.0, "p95Ms": 140.0, "maxMs": 220.0},
        "midSessionJoin": {"count": 50, "p50Ms": 40.0, "p95Ms": 180.0, "maxMs": 300.0},
        "aiSegue": {"count": 20, "p50Ms": 45.0, "p95Ms": 120.0, "maxMs": 200.0},
        "queueConsistency": {"clientCount": 50, "disagreements": 0},
        "droppedConnections": 0,
    }
    ev_pass = evaluate_thresholds(passing_metrics)
    assert ev_pass["allPassed"] is True
    assert ev_pass["failedChecks"] == []

    # Boundary violations must NEVER pass (>= threshold fails)
    failing_metrics = {
        **passing_metrics,
        "nonAiRest": {"count": 100, "p50Ms": 100.0, "p95Ms": 200.0, "maxMs": 250.0},
        "queueSyncDrift": {"count": 20, "p50Ms": 20.0, "p95Ms": 95.0, "maxMs": 100.0},
        "droppedConnections": 1,
    }
    ev_fail = evaluate_thresholds(failing_metrics)
    assert ev_fail["allPassed"] is False
    assert set(ev_fail["failedChecks"]) == {
        "nonAiRestP95",
        "queueSyncDriftMax",
        "connectionStability",
    }

    md = format_markdown_summary(
        {"config": {"clients": 50}, "metrics": passing_metrics, "evaluation": ev_pass}
    )
    assert "| Non-AI REST Latency | REQ-074 |" in md
    assert "| PASS |" in md
