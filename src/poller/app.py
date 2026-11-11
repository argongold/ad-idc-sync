"""Poller Lambda: arms PENDING runs and detects T1 for ARMED runs.

Invoked on a schedule (default every minute). Stateless: all state lives in the
DynamoDB run item. Every write is conditional on the expected prior status, so
duplicate or overlapping ticks are harmless. See docs/harness-design.md (§3, §6.1, §7).
"""

import logging
import os
import time
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

SCENARIO_ATTRIBUTE = "1_attribute_change"
SCENARIO_GROUP_ADD = "2_group_add"
SCENARIO_GROUP_REMOVE = "3_group_remove"
SCENARIO_NEW_USER = "4_new_user"
SCENARIO_DELETION = "5_deletion"

# ds-data / AD attribute name (case-insensitive) -> identitystore DescribeUser field
ATTRIBUTE_FIELDS = {
    "title": "Title",
    "displayname": "DisplayName",
    "nickname": "NickName",
    "usertype": "UserType",
    "profileurl": "ProfileUrl",
    "preferredlanguage": "PreferredLanguage",
    "locale": "Locale",
    "timezone": "Timezone",
}


def _now_epoch():
    return int(time.time())


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(ISO_FORMAT)


def _parse_iso(value):
    return int(datetime.strptime(value, ISO_FORMAT).replace(tzinfo=timezone.utc).timestamp())


def _is_not_found(error):
    return error.response.get("Error", {}).get("Code") == "ResourceNotFoundException"


# --------------------------------------------------------------------------- #
# Identity store observation
# --------------------------------------------------------------------------- #
def _describe_user(idstore, store_id, user_id):
    """Return the DescribeUser response, or None if the user does not exist."""
    try:
        return idstore.describe_user(IdentityStoreId=store_id, UserId=user_id)
    except ClientError as err:
        if _is_not_found(err):
            return None
        raise


def _describe_group(idstore, store_id, group_id):
    try:
        return idstore.describe_group(IdentityStoreId=store_id, GroupId=group_id)
    except ClientError as err:
        if _is_not_found(err):
            return None
        raise


def observe(idstore, store_id, run):
    """Read the current identity store state relevant to the run's scenario."""
    scenario = run["scenario"]
    target = run["target"]

    if scenario == SCENARIO_ATTRIBUTE:
        user = _describe_user(idstore, store_id, target["idc_user_id"])
        if user is None:
            return {"object_exists": False}
        field = ATTRIBUTE_FIELDS[run["change"]["attribute"].lower()]
        return {"object_exists": True, "value": user.get(field)}

    if scenario in (SCENARIO_GROUP_ADD, SCENARIO_GROUP_REMOVE):
        if _describe_user(idstore, store_id, target["idc_user_id"]) is None:
            return {"object_exists": False, "member": False}
        try:
            resp = idstore.is_member_in_groups(
                IdentityStoreId=store_id,
                MemberId={"UserId": target["idc_user_id"]},
                GroupIds=[target["idc_group_id"]],
            )
        except ClientError as err:
            if _is_not_found(err):
                return {"object_exists": True, "member": False}
            raise
        member = any(r.get("MembershipExists") for r in resp.get("Results", []))
        return {"object_exists": True, "member": member}

    if scenario == SCENARIO_NEW_USER:
        try:
            resp = idstore.get_user_id(
                IdentityStoreId=store_id,
                AlternateIdentifier={
                    "UniqueAttribute": {
                        "AttributePath": "userName",
                        "AttributeValue": target["idc_username"],
                    }
                },
            )
        except ClientError as err:
            if _is_not_found(err):
                return {"object_exists": False}
            raise
        return {"object_exists": True, "idc_user_id": resp["UserId"]}

    if scenario == SCENARIO_DELETION:
        if target["type"] == "GROUP":
            exists = _describe_group(idstore, store_id, target["idc_group_id"]) is not None
        else:
            exists = _describe_user(idstore, store_id, target["idc_user_id"]) is not None
        return {"object_exists": exists}

    raise ValueError(f"unknown scenario: {scenario}")


def validate_baseline(run, state):
    """Return an error string if the starting state is unusable, else None."""
    scenario = run["scenario"]

    if scenario == SCENARIO_ATTRIBUTE:
        if not state["object_exists"]:
            return "user not found in identity store"
        if state.get("value") == run["change"]["new_value_sentinel"]:
            return "attribute already equals the sentinel value"
    elif scenario == SCENARIO_GROUP_ADD:
        if not state["object_exists"]:
            return "user not found in identity store"
        if state["member"]:
            return "user is already a member of the group"
    elif scenario == SCENARIO_GROUP_REMOVE:
        if not state["object_exists"]:
            return "user not found in identity store"
        if not state["member"]:
            return "user is not a member of the group"
    elif scenario == SCENARIO_NEW_USER:
        if state["object_exists"]:
            return "user already exists in identity store"
    elif scenario == SCENARIO_DELETION:
        if not state["object_exists"]:
            return "object not found in identity store"
    return None


def matches(run, state):
    """Return (changed, value_seen) for the scenario's T1 predicate."""
    scenario = run["scenario"]

    if scenario == SCENARIO_ATTRIBUTE:
        sentinel = run["change"]["new_value_sentinel"]
        return state["object_exists"] and state.get("value") == sentinel, state.get("value")
    if scenario == SCENARIO_GROUP_ADD:
        return state["member"], "member" if state["member"] else "not_member"
    if scenario == SCENARIO_GROUP_REMOVE:
        # Require the user to still resolve, so a deleted user is not read as "removed".
        removed = state["object_exists"] and not state["member"]
        return removed, "not_member" if removed else "member"
    if scenario == SCENARIO_NEW_USER:
        return state["object_exists"], state.get("idc_user_id")
    if scenario == SCENARIO_DELETION:
        return not state["object_exists"], "not_found" if not state["object_exists"] else "exists"
    raise ValueError(f"unknown scenario: {scenario}")


# --------------------------------------------------------------------------- #
# Run processing
# --------------------------------------------------------------------------- #
def _conditional_update(table, run_id, expected_status, expression, names, values):
    """UpdateItem guarded by the expected prior status. Returns False if the guard failed."""
    names = {"#s": "status", **names}
    values = {":expected": expected_status, **values}
    try:
        table.update_item(
            Key={"run_id": run_id},
            UpdateExpression=expression,
            ConditionExpression="#s = :expected",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
        return True
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.info("run %s: status no longer %s, skipping", run_id, expected_status)
            return False
        raise


def arm_run(table, idstore, store_id, run, now):
    state = observe(idstore, store_id, run)
    baseline = {**state, "captured_at": _iso(now)}
    error = validate_baseline(run, state)

    if error:
        logger.warning("run %s: INVALID_BASELINE: %s", run["run_id"], error)
        _conditional_update(
            table, run["run_id"], "PENDING",
            "SET #s = :new, baseline = :b, #e = :err",
            {"#e": "error"},
            {":new": "INVALID_BASELINE", ":b": baseline, ":err": error},
        )
        return "INVALID_BASELINE"

    _conditional_update(
        table, run["run_id"], "PENDING",
        "SET #s = :new, baseline = :b",
        {},
        {":new": "ARMED", ":b": baseline},
    )
    logger.info("run %s: ARMED", run["run_id"])
    return "ARMED"


def observe_run(table, idstore, store_id, run, now):
    run_id = run["run_id"]

    if now > _parse_iso(run["deadline"]):
        _conditional_update(
            table, run_id, "ARMED",
            "SET #s = :new, #e = :err",
            {"#e": "error"},
            {":new": "TIMEOUT", ":err": "deadline passed without observing the change"},
        )
        logger.warning("run %s: TIMEOUT", run_id)
        return "TIMEOUT"

    state = observe(idstore, store_id, run)
    changed, value_seen = matches(run, state)

    if not changed:
        _conditional_update(
            table, run_id, "ARMED",
            "SET last_negative_poll_epoch = :now ADD poll_count :one",
            {},
            {":now": now, ":one": 1},
        )
        return "ARMED"

    sets = ["#s = :new", "t1_poll = :iso", "t1_poll_epoch = :now", "t1_poll_value_seen = :seen"]
    values = {":new": "OBSERVED", ":iso": _iso(now), ":now": now, ":seen": str(value_seen)}

    lower = run.get("last_negative_poll_epoch")
    if lower is not None:
        lower = int(lower)
        sets.append("t1_lower_bound_epoch = :lower")
        values[":lower"] = lower

    # T0 may be absent (deferred for deletions); derived fields are then left for analysis.
    t_ad = run.get("t_ad_epoch")
    if t_ad is not None:
        t_ad = int(t_ad)
        sets.append("idc_share_sec = :share")
        values[":share"] = now - t_ad
        if lower is not None:
            sets.append("idc_share_lower_sec = :share_lower")
            values[":share_lower"] = lower - t_ad

    _conditional_update(
        table, run_id, "ARMED",
        "SET " + ", ".join(sets) + " ADD poll_count :one",
        {},
        {**values, ":one": 1},
    )
    logger.info("run %s: OBSERVED at %s", run_id, _iso(now))
    return "OBSERVED"


def _active_runs(table):
    flt = Attr("status").is_in(["PENDING", "ARMED"])
    resp = table.scan(FilterExpression=flt)
    items = resp.get("Items", [])
    while "LastEvaluatedKey" in resp:
        resp = table.scan(FilterExpression=flt, ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return items


def lambda_handler(event, context):
    store_id = os.environ["IDENTITY_STORE_ID"]
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    idstore = boto3.client("identitystore")

    results = {}
    for run in _active_runs(table):
        now = _now_epoch()
        try:
            if run["status"] == "PENDING":
                outcome = arm_run(table, idstore, store_id, run, now)
            else:
                outcome = observe_run(table, idstore, store_id, run, now)
        except Exception:  # one bad run must not block the others; a failed read is not a negative poll
            logger.exception("run %s: error while processing", run.get("run_id"))
            outcome = "ERROR"
        results[run.get("run_id")] = outcome

    logger.info("tick complete: %s", results)
    return results
