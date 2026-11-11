"""Recorder Lambda: writes the push-based T1 (t1_event) from IAM Identity Center events.

Triggered by an EventBridge rule on the default bus (source `aws.identitystore`, with the
documented `detail-type` values). Corroboration only: the poller remains the authority on
what changed. Delivery is at-least-once and unordered, so this is idempotent (the first
t1_event written for a run wins). See docs/harness-design.md (§4.3, §6.2).

Event shape (AWS docs, "EventBridge event message structure"):
    detail-type            "User Created", "GroupMembership Deleted", ...
    time                   top-level, whole seconds, UTC
    detail.request-id      request that made the change
    detail.identity-store.id
    detail.user.id | detail.group.id | detail.member.user.id | detail.membership.id
Events carry no attributes and no username.
"""

import logging
import os
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# detail-type values that count as T1 corroboration per scenario (exact, case-sensitive).
EXPECTED_DETAIL_TYPES = {
    "1_attribute_change": {"User Updated"},
    "2_group_add": {"GroupMembership Created"},
    "3_group_remove": {"GroupMembership Deleted"},
    "4_new_user": {"User Created"},
    "5_deletion": {"User Deleted", "Group Deleted"},
}


def _parse_time(raw):
    return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp())


def _event_epoch(event):
    """The event's change time (top-level `time`), not the Lambda receive time."""
    raw = event.get("time")
    return _parse_time(raw) if raw else None


def _request_id(event):
    return (event.get("detail") or {}).get("request-id") or event.get("id")


def _event_ids(event):
    """IDs carried by the event: user (direct or as group member) and group."""
    detail = event.get("detail") or {}
    user_id = (detail.get("user") or {}).get("id") or ((detail.get("member") or {}).get("user") or {}).get("id")
    group_id = (detail.get("group") or {}).get("id")
    return user_id, group_id


def _username_of(idstore, store_id, user_id, cache):
    """UserName for a user ID (cached per event). None if the user cannot be read."""
    if user_id not in cache:
        try:
            cache[user_id] = idstore.describe_user(IdentityStoreId=store_id, UserId=user_id).get("UserName")
        except ClientError as err:
            logger.warning("describe_user(%s) failed: %s", user_id, err)
            cache[user_id] = None
    return cache[user_id]


def event_matches_run(event, run, idstore, store_id, cache):
    """True if the event is the expected kind for this run's scenario and concerns its target."""
    if event.get("detail-type") not in EXPECTED_DETAIL_TYPES.get(run["scenario"], set()):
        return False

    user_id, group_id = _event_ids(event)
    target = run.get("target") or {}
    scenario = run["scenario"]

    if scenario in ("1_attribute_change",):
        return user_id is not None and user_id == target.get("idc_user_id")
    if scenario in ("2_group_add", "3_group_remove"):
        return user_id == target.get("idc_user_id") and group_id == target.get("idc_group_id")
    if scenario == "4_new_user":
        # The user did not exist when the run started, so identify it by username.
        if not user_id or not target.get("idc_username"):
            return False
        return _username_of(idstore, store_id, user_id, cache) == target["idc_username"]
    if scenario == "5_deletion":
        if target.get("type") == "GROUP":
            return group_id is not None and group_id == target.get("idc_group_id")
        return user_id is not None and user_id == target.get("idc_user_id")
    return False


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


def process_event(table, event, idstore, store_id):
    logger.info("received event: %s", event)
    event_epoch = _event_epoch(event)
    if event_epoch is None:
        logger.warning("event has no top-level time; ignoring")
        return []

    event_store = ((event.get("detail") or {}).get("identity-store") or {}).get("id")
    if event_store and event_store != store_id:
        logger.info("event is for identity store %s, not %s; ignoring", event_store, store_id)
        return []

    cache = {}
    written = []
    for run in _candidate_runs(table):
        # Ignore events from before the run existed (leftovers from earlier activity).
        created = run.get("created_at")
        if created and event_epoch < _parse_time(created):
            continue
        if event_matches_run(event, run, idstore, store_id, cache) and record_event(
            table, run, event_epoch, _request_id(event)
        ):
            written.append(run["run_id"])
            logger.info("run %s: t1_event recorded", run["run_id"])
    return written


def lambda_handler(event, context):
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    idstore = boto3.client("identitystore")
    return {"recorded": process_event(table, event, idstore, os.environ["IDENTITY_STORE_ID"])}
