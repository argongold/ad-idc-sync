"""Turn the DynamoDB run records into latency statistics and graphs.

Usage:
    python analyze_runs.py                          # fetch from DynamoDB, then report
    python analyze_runs.py --report-only            # report from the saved JSON (no AWS needed)
    python analyze_runs.py --fetch-only             # only fetch and save the JSON
    python analyze_runs.py --since 2026-11-13T09:00:00Z --until 2026-11-13T17:00:00Z

Fetching uses the standard AWS credentials from the environment (AWS_ACCESS_KEY_ID,
AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN), region eu-west-1.

Outputs (in --results-dir, default results/; <p> is the scenario name without its number,
e.g. new_user for 4_new_user):
    <p>_runs.json      raw items as fetched
    <p>_runs.csv       one row per run with the derived values
    <p>_summary.md     status counts and the README section 7 table row
    <p>_*.png          graphs (needs matplotlib)

Latency is T1 - T0 where T0 is the AD-side time and T1 the first positive poll. The true T1 lies
between the last negative poll and the first positive poll, so each run has a lower and an upper
bound (at most about one polling interval apart). The headline number is the upper bound
(idc_share_sec); the lower bound and midpoint are kept alongside. See docs/harness-design.md.
"""

import argparse
import csv
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

REGION = "eu-west-1"
TABLE_NAME = "ad-idc-sync-runs"
INDEX_NAME = "by-scenario"
ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

SCENARIO_LABELS = {
    "1_attribute_change": "1. Attribute change",
    "2_group_add": "2. Group add",
    "3_group_remove": "3. Group remove",
    "4_new_user": "4. New user in scope",
    "5_deletion": "5. Deletion",
}
DOCUMENTED = {
    "1_attribute_change": "30 min - 2 hr",
    "2_group_add": "30 min - 2 hr",
    "3_group_remove": "30 min - 2 hr",
    "4_new_user": "~3 hr (new identities); hourly cycle",
    "5_deletion": "next sync cycle",
}
DOC_WINDOW_MINUTES = (30, 120)  # documented update propagation window
DOC_NEW_IDENTITY_MINUTES = 180
SMALL_SAMPLE = 20


class AnalysisError(Exception):
    """Expected failure; message is shown to the user."""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def file_prefix(scenario):
    """4_new_user -> new_user"""
    return scenario.split("_", 1)[1]


def parse_utc(value):
    try:
        return datetime.strptime(value, ISO_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"expected UTC time like 2026-11-13T09:00:00Z, got {value!r}") from err


def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(ISO_FORMAT)


def number(value):
    """DynamoDB numbers arrive as Decimal; JSON gives int/float. Returns int/float or None."""
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def percentile(sorted_values, q):
    """q-th percentile (0-100) with linear interpolation between ranks (same as numpy's default)."""
    if not sorted_values:
        raise ValueError("no values")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * q / 100.0
    low = int(pos)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (pos - low)


def minutes(seconds):
    return seconds / 60.0


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def key_condition(scenario, since, until):
    from boto3.dynamodb.conditions import Key

    cond = Key("scenario").eq(scenario)
    if since and until:
        return cond & Key("created_at").between(since, until)
    if since:
        return cond & Key("created_at").gte(since)
    if until:
        return cond & Key("created_at").lte(until)
    return cond


def fetch_items(table, scenario, since=None, until=None):
    """All run items of one scenario via the by-scenario index, following pagination."""
    kwargs = {"IndexName": INDEX_NAME, "KeyConditionExpression": key_condition(scenario, since, until)}
    items = []
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def fetch_to_file(path, table_name, scenario, since, until, table=None):
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        if table is None:
            import boto3

            table = boto3.resource("dynamodb", region_name=REGION).Table(table_name)
        items = fetch_items(table, scenario, since, until)
    except (BotoCoreError, ClientError) as err:
        raise AnalysisError(
            f"could not read table {table_name} ({err}). Check that the AWS credentials are set "
            "in this shell and have not expired."
        ) from err
    payload = {
        "fetched_at": datetime.now(timezone.utc).strftime(ISO_FORMAT),
        "table": table_name,
        "scenario": scenario,
        "items": items,
    }
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, default=_json_default)
    return len(items)


def load_items(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)["items"]
    except FileNotFoundError as err:
        raise AnalysisError(f"{path} not found; run once without --report-only to fetch it") from err
    except (json.JSONDecodeError, KeyError) as err:
        raise AnalysisError(f"{path} is not a file written by this script: {err}") from err


def in_window(item, since, until):
    created = item.get("created_at", "")
    if since and created < since:
        return False
    if until and created > until:
        return False
    return True


# --------------------------------------------------------------------------- #
# Derived values
# --------------------------------------------------------------------------- #
@dataclass
class Run:
    run_id: str
    status: str
    created_at: str
    sam_account_name: str
    idc_username: str
    t_ad_epoch: int
    t1_poll_epoch: int
    lower_epoch: int
    poll_count: int
    has_event: bool
    error: str
    excluded: str = ""  # why this run has no usable latency; empty if it does

    @property
    def usable(self):
        return not self.excluded

    @property
    def upper_s(self):
        return self.t1_poll_epoch - self.t_ad_epoch

    @property
    def lower_s(self):
        # A last negative poll from before the change was made says nothing; clamp at zero.
        return None if self.lower_epoch is None else max(0, self.lower_epoch - self.t_ad_epoch)

    @property
    def mid_s(self):
        return self.upper_s if self.lower_s is None else (self.upper_s + self.lower_s) / 2.0

    @property
    def width_s(self):
        return None if self.lower_s is None else self.upper_s - self.lower_s


def to_run(item):
    """Build a Run from a raw item. Raw timestamps are the source of truth; derived fields are recomputed."""
    target = item.get("target") or {}
    run = Run(
        run_id=item.get("run_id", ""),
        status=item.get("status", ""),
        created_at=item.get("created_at", ""),
        sam_account_name=target.get("sam_account_name", ""),
        idc_username=target.get("idc_username", ""),
        t_ad_epoch=number(item.get("t_ad_epoch")),
        t1_poll_epoch=number(item.get("t1_poll_epoch")),
        lower_epoch=number(item.get("t1_lower_bound_epoch")),
        poll_count=number(item.get("poll_count")) or 0,
        has_event=bool(item.get("t1_event")),
        error=item.get("error", "") or "",
    )
    if run.status != "OBSERVED":
        run.excluded = f"status {run.status or 'unknown'}"
    elif run.t_ad_epoch is None:
        run.excluded = "no T0 (t_ad_epoch missing)"
    elif run.t1_poll_epoch is None:
        run.excluded = "no T1 (t1_poll_epoch missing)"
    elif run.t1_poll_epoch < run.t_ad_epoch:
        run.excluded = "T1 earlier than T0"
    elif run.lower_epoch is not None and run.lower_epoch > run.t1_poll_epoch:
        run.lower_epoch = None  # inconsistent bound; keep the run, drop the bound
    return run


def build_runs(items):
    runs = [to_run(i) for i in items]
    runs.sort(key=lambda r: (r.t_ad_epoch or 0, r.created_at))
    return runs


# --------------------------------------------------------------------------- #
# Statistics and summary
# --------------------------------------------------------------------------- #
def latency_stats(runs):
    values = sorted(r.upper_s for r in runs if r.usable)
    if not values:
        return None
    return {
        "n": len(values),
        "min": values[0],
        "median": percentile(values, 50),
        "p95": percentile(values, 95),
        "max": values[-1],
        "within_2h": sum(v <= DOC_WINDOW_MINUTES[1] * 60 for v in values),
        "within_3h": sum(v <= DOC_NEW_IDENTITY_MINUTES * 60 for v in values),
    }


def render_summary(scenario, runs, generated_at, since=None, until=None, cycle_minutes=60):
    label = SCENARIO_LABELS[scenario]
    statuses = Counter(r.status or "unknown" for r in runs)
    usable = [r for r in runs if r.usable]
    stats = latency_stats(runs)
    lines = [f"## {label} ({scenario})", ""]
    window = f" (created {since or 'start'} to {until or 'now'})" if since or until else ""
    lines.append(f"Generated {generated_at}{window}. Latency = T1 - T0 in minutes; headline value is the upper bound "
                 "(first positive poll).")
    lines.append("")
    lines.append("Runs: " + (", ".join(f"{n} {s}" for s, n in sorted(statuses.items())) or "none")
                 + f" ({len(runs)} total, {len(usable)} with usable latency).")
    skipped = Counter(r.excluded for r in runs if r.excluded and not r.excluded.startswith("status"))
    if skipped:
        lines.append("Excluded despite OBSERVED: " + ", ".join(f"{n} x {why}" for why, n in skipped.items()) + ".")
    if scenario == "5_deletion" and skipped.get("no T0 (t_ad_epoch missing)"):
        lines.append("Deletion T0 comes from CloudTrail: run script\\finalize_deletion_t0.py (events can take 15 minutes "
                     "or more to appear), fetch again, then report.")
    lines.append("")
    lines.append("| Scenario | Runs | Min | Median | p95 | Max | vs. documented |")
    lines.append("|----------|------|-----|--------|-----|-----|----------------|")
    if stats is None:
        lines.append(f"| {label} | 0 | - | - | - | - | no data |")
    else:
        n = stats["n"]
        vs = (f"documented {DOCUMENTED[scenario]}; {stats['within_2h']}/{n} within 2 hr, "
              f"{stats['within_3h']}/{n} within 3 hr")
        lines.append(
            f"| {label} | {n} | {minutes(stats['min']):.1f} | {minutes(stats['median']):.1f} | "
            f"{minutes(stats['p95']):.1f} | {minutes(stats['max']):.1f} | {vs} |"
        )
    if stats is not None:
        if stats["n"] < SMALL_SAMPLE:
            lines.append("")
            lines.append(f"Note: only {stats['n']} runs, so p95 rests on very few points and is indicative only.")
        widths = sorted(r.width_s for r in usable if r.width_s is not None)
        lines.append("")
        if widths:
            lines.append(f"Measurement bound width (last negative to first positive poll): median "
                         f"{percentile(widths, 50):.0f} s, max {widths[-1]:.0f} s.")
        events = sum(r.has_event for r in usable)
        lines.append(f"EventBridge t1_event recorded for {events} of {len(usable)} runs.")
        lines.append(f"Cycle length assumed in the phase graph: {cycle_minutes} min.")
    lines.append("")
    return "\n".join(lines)


CSV_COLUMNS = [
    "run_id", "status", "created_at", "sam_account_name", "idc_username", "t_ad", "t1_poll",
    "latency_upper_sec", "latency_lower_sec", "latency_mid_sec", "bound_width_sec",
    "t0_minute_of_hour", "t1_minute_of_hour", "t0_cycle_phase_min", "poll_count", "t1_event_recorded",
    "excluded", "error",
]


def write_csv(path, runs, cycle_minutes):
    cycle_s = cycle_minutes * 60
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for r in runs:
            row = {
                "run_id": r.run_id, "status": r.status, "created_at": r.created_at,
                "sam_account_name": r.sam_account_name, "idc_username": r.idc_username,
                "t_ad": iso(r.t_ad_epoch) if r.t_ad_epoch is not None else "",
                "t1_poll": iso(r.t1_poll_epoch) if r.t1_poll_epoch is not None else "",
                "poll_count": r.poll_count, "t1_event_recorded": "yes" if r.has_event else "no",
                "excluded": r.excluded, "error": r.error,
            }
            if r.usable:
                row.update(
                    latency_upper_sec=r.upper_s,
                    latency_lower_sec="" if r.lower_s is None else r.lower_s,
                    latency_mid_sec=f"{r.mid_s:.1f}",
                    bound_width_sec="" if r.width_s is None else r.width_s,
                    t0_minute_of_hour=f"{(r.t_ad_epoch % 3600) / 60:.1f}",
                    t1_minute_of_hour=f"{(r.t1_poll_epoch % 3600) / 60:.1f}",
                    t0_cycle_phase_min=f"{(r.t_ad_epoch % cycle_s) / 60:.1f}",
                )
            writer.writerow(row)


# --------------------------------------------------------------------------- #
# Graphs
# --------------------------------------------------------------------------- #
def _pyplot():
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError as err:
        raise AnalysisError(
            "matplotlib is required for graphs: python -m pip install -r script/requirements-analysis.txt "
            "(or use --no-graphs)"
        ) from err
    return plt, mdates


def _dt(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _shade_documented(ax, show_new_identity):
    ax.axhspan(*DOC_WINDOW_MINUTES, color="tab:green", alpha=0.10, label="documented update window (30-120 min)")
    if show_new_identity:
        ax.axhline(DOC_NEW_IDENTITY_MINUTES, color="tab:red", ls="--", lw=1,
                   label="documented new identities (~180 min)")


def draw_graphs(runs, scenario, out_dir, cycle_minutes):
    """Write the PNG graphs. Returns the list of files written."""
    usable = [r for r in runs if r.usable]
    if not usable:
        return []
    plt, mdates = _pyplot()
    prefix = file_prefix(scenario)
    label = SCENARIO_LABELS[scenario]
    n = len(usable)
    written = []

    def save(fig, name):
        path = os.path.join(out_dir, f"{prefix}_{name}.png")
        fig.tight_layout()
        fig.savefig(path, dpi=150)
        plt.close(fig)
        written.append(path)

    # Keep the 120-min documented band visible, but only stretch to the 180-min line if the data gets there.
    top = max(DOC_WINDOW_MINUTES[1] * 1.08, minutes(max(r.upper_s for r in usable)) * 1.15)
    show_180 = top > DOC_NEW_IDENTITY_MINUTES
    mid = [minutes(r.mid_s) for r in usable]
    err_low = [minutes(r.mid_s - (r.lower_s if r.lower_s is not None else r.upper_s)) for r in usable]
    err_high = [minutes(r.upper_s - r.mid_s) for r in usable]

    # 1. latency over time
    fig, ax = plt.subplots(figsize=(10, 5))
    ax.errorbar([_dt(r.t_ad_epoch) for r in usable], mid, yerr=[err_low, err_high], fmt="o", ms=4, capsize=2)
    _shade_documented(ax, show_180)
    ax.set_xlabel("T0 (UTC)")
    ax.set_ylabel("latency T1 - T0 (min)")
    ax.set_title(f"{label}: latency over time (n={n}; bars = lower/upper bound)")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.legend(loc="upper right", fontsize=8)
    ax.set_ylim(0, top)
    save(fig, "latency_over_time")

    # 2. latency against position in the cycle
    fig, ax = plt.subplots(figsize=(8, 5))
    phase = [(r.t_ad_epoch % (cycle_minutes * 60)) / 60 for r in usable]
    ax.errorbar(phase, mid, yerr=[err_low, err_high], fmt="o", ms=4, capsize=2)
    ax.set_xlim(0, cycle_minutes)
    ax.set_ylim(bottom=0)
    ax.set_xlabel(f"T0 position in a {cycle_minutes}-min cycle (minutes after the UTC hour boundary)")
    ax.set_ylabel("latency T1 - T0 (min)")
    ax.set_title(f"{label}: latency vs position in the cycle (n={n})")
    save(fig, "latency_vs_cycle_phase")

    # 3. timeline of runs
    fig, ax = plt.subplots(figsize=(10, max(4, min(0.18 * n + 1.5, 14))))
    for i, r in enumerate(usable):
        ax.hlines(i, _dt(r.t_ad_epoch), _dt(r.t1_poll_epoch), color="tab:blue", lw=2)
        ax.plot(_dt(r.t1_poll_epoch), i, "o", color="tab:red", ms=3)
    ax.set_xlabel("time (UTC): blue bar = T0 to T1, red dot = first positive poll")
    ax.set_ylabel("run (ordered by T0)")
    ax.set_title(f"{label}: run timeline (n={n})")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.invert_yaxis()
    save(fig, "timeline")

    # 4. distribution
    fig, (ax_h, ax_c) = plt.subplots(1, 2, figsize=(11, 4.5))
    values = sorted(minutes(r.upper_s) for r in usable)
    ax_h.hist(values, bins=min(20, max(5, n // 2)), color="tab:blue", alpha=0.8)
    ax_h.axvspan(*DOC_WINDOW_MINUTES, color="tab:green", alpha=0.10)
    if show_180:
        ax_h.axvline(DOC_NEW_IDENTITY_MINUTES, color="tab:red", ls="--", lw=1)
    ax_h.set_xlim(0, top)
    ax_h.set_xlabel("latency (min)")
    ax_h.set_ylabel("runs")
    ax_h.set_title("histogram")
    ax_c.step(values, [(i + 1) / n for i in range(n)], where="post")
    ax_c.axvspan(*DOC_WINDOW_MINUTES, color="tab:green", alpha=0.10, label="documented 30-120 min")
    if show_180:
        ax_c.axvline(DOC_NEW_IDENTITY_MINUTES, color="tab:red", ls="--", lw=1, label="documented ~180 min")
    ax_c.set_xlim(0, top)
    ax_c.set_xlabel("latency (min)")
    ax_c.set_ylabel("fraction of runs <= latency")
    ax_c.set_title("cumulative")
    ax_c.set_ylim(0, 1.02)
    ax_c.legend(loc="lower right", fontsize=8)
    fig.suptitle(f"{label}: latency distribution (n={n})")
    save(fig, "distribution")

    # 5. when runs were observed within the hour
    fig, ax = plt.subplots(figsize=(8, 4.5))
    ax.hist([(r.t1_poll_epoch % 3600) / 60 for r in usable], bins=range(0, 61), color="tab:purple", alpha=0.85)
    ax.set_xlim(0, 60)
    ax.set_xlabel("minute of the hour (UTC) of the first positive poll")
    ax.set_ylabel("runs")
    ax.set_title(f"{label}: when runs were observed (n={n}); peaks suggest sync completions")
    save(fig, "observed_minute_of_hour")
    return written


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def parse_args(argv):
    p = argparse.ArgumentParser(description="Fetch run records and report latency statistics and graphs.")
    p.add_argument("--scenario", default="4_new_user", choices=sorted(SCENARIO_LABELS),
                   help="stored scenario value (default 4_new_user)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--report-only", action="store_true", help="skip AWS; report from the saved JSON")
    mode.add_argument("--fetch-only", action="store_true", help="only fetch and save the JSON")
    p.add_argument("--results-dir", default="results")
    p.add_argument("--table", default=TABLE_NAME)
    p.add_argument("--cycle-minutes", type=int, default=60, help="cycle length for the phase graph")
    p.add_argument("--since", type=parse_utc, help="only runs created at or after this UTC time")
    p.add_argument("--until", type=parse_utc, help="only runs created at or before this UTC time")
    p.add_argument("--no-graphs", action="store_true")
    args = p.parse_args(argv)
    if args.cycle_minutes < 1:
        p.error("--cycle-minutes must be at least 1")
    if args.since and args.until and args.since > args.until:
        p.error("--since must not be after --until")
    return args


def run(args, table=None):
    prefix = file_prefix(args.scenario)
    out = args.results_dir
    json_path = os.path.join(out, f"{prefix}_runs.json")
    since = args.since.strftime(ISO_FORMAT) if args.since else None
    until = args.until.strftime(ISO_FORMAT) if args.until else None

    if not args.report_only:
        count = fetch_to_file(json_path, args.table, args.scenario, since, until, table=table)
        print(f"Fetched {count} run(s) from {args.table} into {json_path}")
        if args.fetch_only:
            return 0

    items = [i for i in load_items(json_path) if in_window(i, since, until)]
    runs = build_runs(items)
    os.makedirs(out, exist_ok=True)

    csv_path = os.path.join(out, f"{prefix}_runs.csv")
    write_csv(csv_path, runs, args.cycle_minutes)
    summary = render_summary(args.scenario, runs, datetime.now(timezone.utc).strftime(ISO_FORMAT),
                             since, until, args.cycle_minutes)
    summary_path = os.path.join(out, f"{prefix}_summary.md")
    with open(summary_path, "w", encoding="utf-8") as fh:
        fh.write(summary)
    print(summary)
    print(f"Wrote {csv_path} and {summary_path}")

    if args.no_graphs:
        return 0
    graphs = draw_graphs(runs, args.scenario, out, args.cycle_minutes)
    if graphs:
        print("Graphs: " + ", ".join(os.path.basename(g) for g in graphs))
    else:
        print("No runs with usable latency yet, so no graphs were drawn.")
    return 0


def main(argv):
    try:
        return run(parse_args(argv))
    except AnalysisError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
