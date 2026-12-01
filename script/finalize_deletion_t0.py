"""Fill in T0 for deletion runs from the CloudTrail DeleteUser event.

A deleted AD object has no WhenChanged, so for scenario 5 the run script leaves t_ad empty. T0 is the
eventTime of the ds-data DeleteUser call, which CloudTrail shows a few minutes (sometimes 15 or more) later.
This script finds deletion runs without t_ad, looks up their events, and writes t_ad, t_ad_epoch and
t_ad_source. It is safe to run repeatedly: only runs that still lack t_ad are touched, and runs whose event
is not visible yet are left alone and reported as pending.

Usage:
    python finalize_deletion_t0.py              # fill in what CloudTrail already shows
    python finalize_deletion_t0.py --dry-run    # show what would be written, change nothing

Uses the standard AWS credentials from the environment, region eu-west-1.
Matching: by the run's client_token (sent with the DeleteUser call); if the event does not carry the token,
by sAMAccountName within a few minutes of the call time recorded by the run script. Events that disagree
with the recorded call time by more than 5 minutes are reported as suspect and not used.
See docs/harness-design.md (section 6.3).
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze_runs as ar  # noqa: E402  (reuses fetch_items and the time helpers)

REGION = "eu-west-1"
TABLE_NAME = "ad-idc-sync-runs"
SCENARIO = "5_deletion"
EVENT_SOURCE = "ds.amazonaws.com"
EVENT_NAME = "DeleteUser"
LOOKBACK_MINUTES = 10  # search from this long before the earliest run was created
MAX_SKEW_SECONDS = 300  # event time vs the call time recorded by the run script
PAGE_PAUSE_SECONDS = 0.6  # CloudTrail LookupEvents allows about 2 requests per second
SKIP_STATUSES = {"ABORTED", "INVALID_BASELINE", "PENDING"}  # the deletion was not (reliably) performed


class FinalizeError(Exception):
    """Expected failure; message is shown to the user."""


def parse_iso(value):
    return datetime.strptime(value, ar.ISO_FORMAT).replace(tzinfo=timezone.utc)


def parse_local_sanity(value):
    """local_t0_sanity looks like 2026-11-17T15:00:00.123Z."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def eligible_runs(items):
    """Deletion runs where the call was made (local_t0_sanity set) but T0 is still missing."""
    out = []
    for item in items:
        if item.get("t_ad_epoch") not in (None, ""):
            continue
        if item.get("status") in SKIP_STATUSES or not item.get("local_t0_sanity"):
            continue
        out.append(item)
    return out


def lookup_delete_events(cloudtrail, start, end, sleep=time.sleep):
    """DeleteUser events from ds.amazonaws.com between start and end, parsed to simple dicts."""
    events = []
    kwargs = {
        "LookupAttributes": [{"AttributeKey": "EventName", "AttributeValue": EVENT_NAME}],
        "StartTime": start,
        "EndTime": end,
        "MaxResults": 50,
    }
    while True:
        resp = cloudtrail.lookup_events(**kwargs)
        for raw in resp.get("Events", []):
            try:
                detail = json.loads(raw["CloudTrailEvent"])
            except (KeyError, json.JSONDecodeError):
                continue
            if detail.get("eventSource") != EVENT_SOURCE or detail.get("eventName") != EVENT_NAME:
                continue
            params = detail.get("requestParameters") or {}
            when = detail.get("eventTime")
            events.append({
                "time": parse_iso(when) if when else raw["EventTime"].astimezone(timezone.utc),
                "client_token": params.get("clientToken"),
                "sam": params.get("sAMAccountName") or params.get("samAccountName"),
                "event_id": detail.get("eventID") or raw.get("EventId"),
            })
        token = resp.get("NextToken")
        if not token:
            return events
        kwargs["NextToken"] = token
        sleep(PAGE_PAUSE_SECONDS)


def match_event(run, events):
    """Return (event, method, problem). `event` is None unless exactly one trustworthy match exists."""
    local = parse_local_sanity(run["local_t0_sanity"])
    token = run.get("client_token")

    by_token = sorted((e for e in events if token and e["client_token"] == token), key=lambda e: e["time"])
    if by_token:
        event, method = by_token[0], "clientToken"
    else:
        sam = ((run.get("target") or {}).get("sam_account_name") or "").lower()
        near = [e for e in events
                if sam and (e["sam"] or "").lower() == sam
                and abs((e["time"] - local).total_seconds()) <= MAX_SKEW_SECONDS]
        if not near:
            return None, None, None  # nothing visible yet
        if len(near) > 1:
            return None, None, f"{len(near)} DeleteUser events for {sam} near the call time"
        event, method = near[0], "sAMAccountName and call time"

    skew = abs((event["time"] - local).total_seconds())
    if skew > MAX_SKEW_SECONDS:
        return None, None, f"event time differs from the recorded call time by {skew:.0f} s"
    return event, method, None


def t0_update(run, event, method):
    """Fields to write for a matched run (including the derived values the poller could not compute)."""
    t0 = int(event["time"].timestamp())
    fields = {
        "t_ad": ar.iso(t0),
        "t_ad_epoch": t0,
        "t_ad_source": f"CloudTrail {EVENT_NAME} eventTime (matched by {method})",
    }
    t1 = ar.number(run.get("t1_poll_epoch"))
    if t1 is not None and t1 >= t0:
        fields["idc_share_sec"] = t1 - t0
        lower = ar.number(run.get("t1_lower_bound_epoch"))
        if lower is not None:
            fields["idc_share_lower_sec"] = max(0, lower - t0)
    return fields


def write_fields(table, run_id, fields):
    from botocore.exceptions import ClientError

    names = {f"#{k}": k for k in fields}
    values = {f":{k}": v for k, v in fields.items()}
    try:
        table.update_item(
            Key={"run_id": run_id},
            UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
            ConditionExpression="attribute_not_exists(t_ad_epoch)",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
        return True
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False  # someone else already filled it in
        raise


def finalize(table, cloudtrail, now, dry_run=False, sleep=time.sleep):
    items = ar.fetch_items(table, SCENARIO)
    todo = eligible_runs(items)
    report = {"total": len(items), "eligible": len(todo), "updated": [], "pending": [], "problems": []}
    if not todo:
        return report

    start = min(parse_iso(r["created_at"]) for r in todo) - timedelta(minutes=LOOKBACK_MINUTES)
    events = lookup_delete_events(cloudtrail, start, now, sleep=sleep)

    for run in sorted(todo, key=lambda r: r.get("created_at", "")):
        event, method, problem = match_event(run, events)
        run_id = run["run_id"]
        if problem:
            report["problems"].append((run_id, problem))
        elif event is None:
            report["pending"].append(run_id)
        else:
            fields = t0_update(run, event, method)
            if dry_run or write_fields(table, run_id, fields):
                report["updated"].append((run_id, fields["t_ad"], method))
    return report


def print_report(report, dry_run):
    verb = "Would update" if dry_run else "Updated"
    print(f"{report['total']} deletion run(s) in the table, {report['eligible']} still without T0.")
    for run_id, t0, method in report["updated"]:
        print(f"  {verb} {run_id}: T0 {t0} (matched by {method})")
    if report["pending"]:
        print(f"{len(report['pending'])} run(s) have no CloudTrail event yet (it can take 15 minutes or more); "
              "run this again later:")
        for run_id in report["pending"]:
            print(f"  pending: {run_id}")
    for run_id, problem in report["problems"]:
        print(f"  SKIPPED {run_id}: {problem}")


def parse_args(argv):
    p = argparse.ArgumentParser(description="Fill in T0 for deletion runs from CloudTrail.")
    p.add_argument("--table", default=TABLE_NAME)
    p.add_argument("--dry-run", action="store_true", help="show what would be written, change nothing")
    return p.parse_args(argv)


def main(argv, table=None, cloudtrail=None):
    from botocore.exceptions import BotoCoreError, ClientError

    args = parse_args(argv)
    try:
        if table is None or cloudtrail is None:
            import boto3

            table = table or boto3.resource("dynamodb", region_name=REGION).Table(args.table)
            cloudtrail = cloudtrail or boto3.client("cloudtrail", region_name=REGION)
        report = finalize(table, cloudtrail, datetime.now(timezone.utc), dry_run=args.dry_run)
    except (BotoCoreError, ClientError) as err:
        print(f"error: AWS call failed ({err}). Check that the credentials are set in this shell and have not "
              "expired.", file=sys.stderr)
        return 1
    print_report(report, args.dry_run)
    return 1 if report["problems"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
