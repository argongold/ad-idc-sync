"""Recorder Lambda: writes the push-based T1 (t1_event) from IAM Identity Center events.

Triggered by an EventBridge rule on source `aws.identitystore`. Corroboration only: the
poller remains the authority on what changed. Delivery is at-least-once and unordered,
so this is idempotent (the first t1_event written for a run wins).
See docs/harness-design.md (§4.3, §6.2).

NOTE: the exact shape of `aws.identitystore` events has not been verified against a real
event yet. Matching is therefore deliberately defensive (see _event_text / EXPECTED_EVENTS);
check the first real event in the logs and tighten if needed.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Normalised (lower case, letters only) tokens that identify the event kind per scenario.
# Both API-style ("UpdateUser") and notification-style ("User Updated") names are accepted.
EXPECTED_EVENTS = {
    "1_attribute_change": ("updateuser", "userupdated"),
    "2_group_add": ("creategroupmembership", "groupmembershipcreated"),
    "3_group_remove": ("deletegroupmembership", "groupmembershipdeleted"),
    "4_new_user": ("createuser", "usercreated"),
    "5_deletion": ("deleteuser", "userdeleted", "deletegroup", "groupdeleted"),
}


def _event_text(event):
    """Whole event as one string, so object IDs are found wherever the event puts them."""
    return json.dumps(event, default=str)


def _normalise(text):
    return re.sub(r"[^a-z]", "", text.lower())


def _event_epoch(event):
    """The event's change time (preferring detail.eventTime), not the Lambda receive time."""
    raw = (event.get("detail") or {}).get("eventTime") or event.get("time")
    if not raw:
        return None
    return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp())


def _request_id(event):
    detail = event.get("detail") or {}
    return detail.get("requestID") or detail.get("requestId") or event.get("id")


def _run_identifiers(run):
    target = run.get("target") or {}
    ids = [target.get("idc_user_id"), target.get("idc_group_id"), target.get("idc_username")]
    return [i for i in ids if i]


def event_matches_run(event, text, run):
    """True if the event concerns this run's target and is the expected kind of event."""
    if not any(i in text for i in _run_identifiers(run)):
        return False
    tokens = EXPECTED_EVENTS.get(run["scenario"], ())
    haystack = _normalise(f"{event.get('detail-type', '')} {text}")
    return any(t in haystack for t in tokens)


def record_event(table, run, event_epoch, request_id):
    """Write t1_event* fields once per run. Returns True if written."""
    sets = ["t1_event = :iso", "t1_event_epoch = :epoch", "t1_event_request_id = :rid"]
    values = {
        ":iso": datetime.fromtimestamp(event_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ":epoch": event_epoch,
        ":rid": request_id or "unknown",
    }
    t_ad = run.get("t_ad_epoch")
    if t_ad is not None:
        sets.append("idc_share_event_sec = :share")
        values[":share"] = event_epoch - int(t_ad)
    try:
        table.update_item(
            Key={"run_id": run["run_id"]},
            UpdateExpression="SET " + ", ".join(sets),
            ConditionExpression="attribute_not_exists(t1_event)",
            ExpressionAttributeValues=values,
        )
        return True
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def _candidate_runs(table):
    flt = Attr("status").is_in(["ARMED", "OBSERVED"]) & Attr("t1_event").not_exists()
    resp = table.scan(FilterExpression=flt)
    items = resp.get("Items", [])
    while "LastEvaluatedKey" in resp:
        resp = table.scan(FilterExpression=flt, ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return items


def process_event(table, event):
    logger.info("received event: %s", _event_text(event))  # kept to verify the real event shape
    event_epoch = _event_epoch(event)
    if event_epoch is None:
        logger.warning("event has no usable timestamp; ignoring")
        return []

    text = _event_text(event)
    written = []
    for run in _candidate_runs(table):
        # Ignore events from before the run existed (leftovers from earlier activity).
        created = run.get("created_at")
        if created and event_epoch < int(
            datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
        ):
            continue
        if event_matches_run(event, text, run) and record_event(
            table, run, event_epoch, _request_id(event)
        ):
            written.append(run["run_id"])
            logger.info("run %s: t1_event recorded", run["run_id"])
    return written


def lambda_handler(event, context):
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return {"recorded": process_event(table, event)}
