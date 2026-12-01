"""Unit tests for script/analyze_runs.py (fakes and synthetic data; no AWS access)."""

import csv
import importlib.util
import json
import os
import random
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(__file__))
spec = importlib.util.spec_from_file_location("analyze_runs", os.path.join(ROOT, "script", "analyze_runs.py"))
ar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ar)

T0 = 1_794_492_224  # 2026-11-12T14:03:44Z


def item(i=0, latency=720, width=60, status="OBSERVED", t0=None, **extra):
    t0 = T0 + i * 360 if t0 is None else t0
    base = {
        "run_id": f"new-user-{i:03d}", "scenario": "4_new_user", "status": status,
        "created_at": ar.iso(t0 - 100), "target": {
            "sam_account_name": f"test{i}_u{i}_0001", "idc_username": f"test{i}_u{i}_0001@corp"},
        "poll_count": Decimal(12),
    }
    if status == "OBSERVED":
        base.update(t_ad_epoch=Decimal(t0), t1_poll_epoch=Decimal(t0 + latency),
                    t1_lower_bound_epoch=Decimal(t0 + latency - width))
    base.update(extra)
    return base


# ---------------------------- helpers ---------------------------- #
def test_file_prefix_drops_the_scenario_number():
    assert ar.file_prefix("4_new_user") == "new_user"
    assert ar.file_prefix("3_group_remove") == "group_remove"


@pytest.mark.parametrize("q,expected", [(0, 1), (50, 3), (100, 5), (25, 2), (95, 4.8)])
def test_percentile_matches_linear_interpolation(q, expected):
    assert ar.percentile([1, 2, 3, 4, 5], q) == pytest.approx(expected)


def test_percentile_edge_cases():
    assert ar.percentile([7], 95) == 7
    assert ar.percentile([10, 20], 50) == 15
    with pytest.raises(ValueError):
        ar.percentile([], 50)


def test_number_handles_decimal_and_blanks():
    assert ar.number(Decimal("5")) == 5 and isinstance(ar.number(Decimal("5")), int)
    assert ar.number(Decimal("5.5")) == 5.5
    assert ar.number(None) is None and ar.number("") is None and ar.number(3) == 3


# ---------------------------- derived values ---------------------------- #
def test_observed_run_has_bounds_and_midpoint():
    run = ar.to_run(item(latency=718, width=61))
    assert run.usable
    assert (run.upper_s, run.lower_s, run.width_s) == (718, 657, 61)
    assert run.mid_s == pytest.approx(687.5)


def test_first_sample_from_the_real_run_is_reproduced():
    # T0 14:03:44Z, last negative poll 14:14:41Z, first positive poll 14:15:42Z
    run = ar.to_run({"run_id": "r", "status": "OBSERVED", "t_ad_epoch": 1794492224,
                     "t1_poll_epoch": 1794492942, "t1_lower_bound_epoch": 1794492881})
    assert (run.upper_s, run.lower_s) == (718, 657)


def test_lower_bound_before_t0_is_clamped_to_zero():
    run = ar.to_run(item(latency=30, width=90))
    assert run.lower_s == 0 and run.upper_s == 30


def test_missing_lower_bound_uses_upper_for_midpoint():
    it = item()
    del it["t1_lower_bound_epoch"]
    run = ar.to_run(it)
    assert run.usable and run.lower_s is None and run.width_s is None and run.mid_s == run.upper_s


def test_inconsistent_lower_bound_is_dropped_but_run_kept():
    it = item(latency=100)
    it["t1_lower_bound_epoch"] = Decimal(T0 + 500)  # after T1
    run = ar.to_run(it)
    assert run.usable and run.lower_s is None


@pytest.mark.parametrize("status", ["ARMED", "TIMEOUT", "ABORTED", "INVALID_BASELINE", "PENDING"])
def test_non_observed_runs_are_excluded(status):
    run = ar.to_run(item(status=status))
    assert not run.usable and status in run.excluded


def test_observed_without_t0_or_with_negative_latency_is_excluded():
    no_t0 = item()
    del no_t0["t_ad_epoch"]
    assert "no T0" in ar.to_run(no_t0).excluded
    assert "earlier than T0" in ar.to_run(item(latency=-5)).excluded


# ---------------------------- statistics and summary ---------------------------- #
def test_latency_stats_use_the_upper_bound():
    runs = ar.build_runs([item(i, latency=60 * (i + 1)) for i in range(5)])  # 1..5 min
    s = ar.latency_stats(runs)
    assert (s["n"], s["min"], s["median"], s["max"]) == (5, 60, 180, 300)
    assert s["p95"] == pytest.approx(288)
    assert s["within_2h"] == 5 and s["within_3h"] == 5


def test_stats_none_when_nothing_usable():
    assert ar.latency_stats(ar.build_runs([item(status="ARMED")])) is None
    assert ar.latency_stats([]) is None


def test_summary_table_row_and_status_counts():
    items = [item(i, latency=600 + 60 * i) for i in range(3)] + [item(10, status="ARMED"), item(11, status="TIMEOUT")]
    text = ar.render_summary("4_new_user", ar.build_runs(items), "2026-11-13T18:00:00Z")
    assert "1 ARMED, 3 OBSERVED, 1 TIMEOUT" in text
    assert "(5 total, 3 with usable latency)" in text
    assert "| 4. New user in scope | 3 | 10.0 | 11.0 | 11.9 | 12.0 |" in text
    assert "only 3 runs" in text  # small-sample note
    assert "t1_event recorded for 0 of 3 runs" in text


def test_summary_without_data_says_so():
    text = ar.render_summary("4_new_user", [], "2026-11-13T18:00:00Z")
    assert "| 4. New user in scope | 0 | - | - | - | - | no data |" in text


def test_summary_notes_window_and_event_count():
    runs = ar.build_runs([item(0, t1_event="2026-11-12T14:10:00Z")])
    text = ar.render_summary("4_new_user", runs, "x", since="2026-11-13T09:00:00Z", until=None)
    assert "created 2026-11-13T09:00:00Z to now" in text and "recorded for 1 of 1" in text


# ---------------------------- csv ---------------------------- #
def test_csv_has_one_row_per_run_with_derived_columns(tmp_path):
    runs = ar.build_runs([item(0, latency=718, width=61), item(1, status="ARMED")])
    path = tmp_path / "r.csv"
    ar.write_csv(str(path), runs, 60)
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    assert len(rows) == 2
    done = next(r for r in rows if r["status"] == "OBSERVED")
    assert done["latency_upper_sec"] == "718" and done["latency_lower_sec"] == "657"
    assert done["t0_minute_of_hour"] == "3.7" and done["t1_event_recorded"] == "no"
    assert done["t_ad"] == "2026-11-12T14:03:44Z" and done["t1_poll"] == "2026-11-12T14:15:42Z"
    waiting = next(r for r in rows if r["status"] == "ARMED")
    assert waiting["latency_upper_sec"] == "" and "ARMED" in waiting["excluded"]


# ---------------------------- fetch ---------------------------- #
class FakeTable:
    def __init__(self, pages, error=None):
        self.pages, self.error, self.calls = list(pages), error, []

    def query(self, **kw):
        self.calls.append(dict(kw))
        if self.error:
            raise self.error
        return self.pages.pop(0)


def test_fetch_follows_pagination_and_uses_the_scenario_index():
    table = FakeTable([
        {"Items": [item(0)], "LastEvaluatedKey": {"run_id": "x"}},
        {"Items": [item(1)]},
    ])
    items = ar.fetch_items(table, "4_new_user")
    assert len(items) == 2
    assert table.calls[0]["IndexName"] == "by-scenario"
    assert "ExclusiveStartKey" not in table.calls[0] and table.calls[1]["ExclusiveStartKey"] == {"run_id": "x"}


@pytest.mark.parametrize("since,until,op", [
    (None, None, None), ("2026-11-13T09:00:00Z", None, ">="), (None, "2026-11-13T17:00:00Z", "<="),
    ("2026-11-13T09:00:00Z", "2026-11-13T17:00:00Z", "BETWEEN"),
])
def test_key_condition_range(since, until, op):
    from boto3.dynamodb.conditions import ConditionExpressionBuilder

    cond = ar.key_condition("4_new_user", since, until)
    expr, names, values = ConditionExpressionBuilder().build_expression(cond, is_key_condition=True)
    assert "scenario" in names.values() and "4_new_user" in values.values()
    if op is None:
        assert "created_at" not in names.values()
    else:
        assert "created_at" in names.values() and op in expr
        assert {since, until} - {None} <= set(values.values())


def test_fetch_to_file_roundtrip_preserves_decimals(tmp_path):
    path = str(tmp_path / "res" / "new_user_runs.json")
    table = FakeTable([{"Items": [item(0)]}])
    assert ar.fetch_to_file(path, "t", "4_new_user", None, None, table=table) == 1
    saved = json.load(open(path))
    assert saved["scenario"] == "4_new_user" and saved["items"][0]["t_ad_epoch"] == T0
    assert ar.to_run(ar.load_items(path)[0]).upper_s == 720


def test_fetch_errors_become_clear_messages(tmp_path):
    err = ClientError({"Error": {"Code": "ExpiredToken", "Message": "expired"}}, "Query")
    with pytest.raises(ar.AnalysisError, match="credentials"):
        ar.fetch_to_file(str(tmp_path / "x.json"), "t", "4_new_user", None, None, table=FakeTable([], error=err))


def test_load_items_errors(tmp_path):
    with pytest.raises(ar.AnalysisError, match="not found"):
        ar.load_items(str(tmp_path / "missing.json"))
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    with pytest.raises(ar.AnalysisError, match="not a file written"):
        ar.load_items(str(bad))


def test_in_window_is_inclusive():
    it = {"created_at": "2026-11-13T10:00:00Z"}
    assert ar.in_window(it, "2026-11-13T10:00:00Z", "2026-11-13T10:00:00Z")
    assert not ar.in_window(it, "2026-11-13T10:00:01Z", None)
    assert not ar.in_window(it, None, "2026-11-13T09:59:59Z")


# ---------------------------- arguments and end to end ---------------------------- #
def test_parse_args_defaults_and_mutual_exclusion(capsys):
    a = ar.parse_args([])
    assert (a.scenario, a.results_dir, a.table, a.cycle_minutes) == ("4_new_user", "results", "ad-idc-sync-runs", 60)
    assert not a.report_only and not a.fetch_only and not a.no_graphs
    with pytest.raises(SystemExit):
        ar.parse_args(["--report-only", "--fetch-only"])
    with pytest.raises(SystemExit):
        ar.parse_args(["--scenario", "new_user"])  # the stored value is required
    with pytest.raises(SystemExit):
        ar.parse_args(["--since", "yesterday"])
    with pytest.raises(SystemExit):
        ar.parse_args(["--since", "2026-11-13T10:00:00Z", "--until", "2026-11-13T09:00:00Z"])


def save_fixture(tmp_path, items):
    path = tmp_path / "new_user_runs.json"
    path.write_text(json.dumps({"fetched_at": "x", "table": "t", "scenario": "4_new_user", "items": items},
                               default=ar._json_default))
    return tmp_path


def test_report_only_end_to_end_without_graphs(tmp_path, capsys):
    save_fixture(tmp_path, [item(i, latency=600 + 30 * i) for i in range(4)] + [item(9, status="ARMED")])
    assert ar.main(["--report-only", "--results-dir", str(tmp_path), "--no-graphs"]) == 0
    out = capsys.readouterr().out
    assert "| 4. New user in scope | 4 |" in out
    assert (tmp_path / "new_user_runs.csv").exists() and (tmp_path / "new_user_summary.md").exists()
    assert not list(tmp_path.glob("*.png"))


def test_report_only_filters_by_created_time(tmp_path, capsys):
    items = [item(i, t0=T0 + i * 3600) for i in range(4)]
    save_fixture(tmp_path, items)
    since = ar.iso(T0 + 3600 - 100)
    assert ar.main(["--report-only", "--results-dir", str(tmp_path), "--no-graphs", "--since", since]) == 0
    assert "| 4. New user in scope | 3 |" in capsys.readouterr().out


def test_report_only_missing_file_is_a_clean_error(tmp_path, capsys):
    assert ar.main(["--report-only", "--results-dir", str(tmp_path)]) == 1
    assert "not found" in capsys.readouterr().err


def test_fetch_only_writes_json_and_stops(tmp_path, capsys):
    args = ar.parse_args(["--fetch-only", "--results-dir", str(tmp_path)])
    assert ar.run(args, table=FakeTable([{"Items": [item(0)]}])) == 0
    assert (tmp_path / "new_user_runs.json").exists() and not (tmp_path / "new_user_runs.csv").exists()


# ---------------------------- graphs ---------------------------- #
def synthetic_runs(n=40, cycle=3600, seed=4):
    """Runs whose latency follows a sawtooth: they wait for the next cycle boundary plus processing."""
    rng = random.Random(seed)
    items = []
    for i in range(n):
        t0 = T0 + i * 360 + rng.randint(0, 120)
        wait = cycle - (t0 % cycle)
        latency = min(wait + 300, 4 * 3600) + rng.randint(0, 20)
        items.append(item(i, latency=latency, t0=t0))
    return items


def test_graphs_are_written_for_usable_runs(tmp_path):
    pytest.importorskip("matplotlib")
    runs = ar.build_runs(synthetic_runs() + [item(99, status="ARMED")])
    files = ar.draw_graphs(runs, "4_new_user", str(tmp_path), 60)
    names = sorted(os.path.basename(f) for f in files)
    assert names == [
        "new_user_distribution.png", "new_user_latency_over_time.png", "new_user_latency_vs_cycle_phase.png",
        "new_user_observed_minute_of_hour.png", "new_user_timeline.png",
    ]
    assert all(os.path.getsize(f) > 5000 for f in files)


def test_graphs_handle_a_single_run_and_missing_lower_bound(tmp_path):
    pytest.importorskip("matplotlib")
    it = item(0)
    del it["t1_lower_bound_epoch"]
    files = ar.draw_graphs(ar.build_runs([it]), "4_new_user", str(tmp_path), 60)
    assert len(files) == 5


def test_no_graphs_when_nothing_is_usable(tmp_path):
    assert ar.draw_graphs(ar.build_runs([item(0, status="ARMED")]), "4_new_user", str(tmp_path), 60) == []


def test_main_draws_graphs_end_to_end(tmp_path, capsys):
    pytest.importorskip("matplotlib")
    save_fixture(tmp_path, synthetic_runs(30))
    assert ar.main(["--report-only", "--results-dir", str(tmp_path)]) == 0
    assert "Graphs: " in capsys.readouterr().out
    assert len(list(tmp_path.glob("new_user_*.png"))) == 5


def test_new_identity_line_only_when_data_reaches_it(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    import matplotlib.axes

    calls = []
    real = matplotlib.axes.Axes.axhline
    monkeypatch.setattr(matplotlib.axes.Axes, "axhline",
                        lambda self, *a, **k: calls.append((a, k)) or real(self, *a, **k))
    ar.draw_graphs(ar.build_runs([item(0, latency=3000)]), "4_new_user", str(tmp_path), 60)
    assert calls == []  # 50 min: the 180-min line would only squeeze the plot
    ar.draw_graphs(ar.build_runs([item(0, latency=3 * 3600 + 600)]), "4_new_user", str(tmp_path), 60)
    assert len(calls) == 1


def test_deletion_summary_points_to_the_finalizer_when_t0_is_missing():
    no_t0 = item(0, scenario="5_deletion")
    del no_t0["t_ad_epoch"]
    text = ar.render_summary("5_deletion", ar.build_runs([no_t0, item(1)]), "x")
    assert "finalize_deletion_t0.py" in text and "1 x no T0" in text
    # not shown for other scenarios, or when every deletion run has its T0
    assert "finalize_deletion_t0.py" not in ar.render_summary("4_new_user", ar.build_runs([no_t0]), "x")
    assert "finalize_deletion_t0.py" not in ar.render_summary("5_deletion", ar.build_runs([item(1)]), "x")
