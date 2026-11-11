"""Unit tests for the poller and recorder Lambdas (no AWS access; fakes only)."""

import os
import sys

import pytest
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(__file__))
sys.path.insert(0, os.path.join(ROOT, "src", "poller"))
sys.path.insert(0, os.path.join(ROOT, "src", "recorder"))

import importlib.util


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


poller = _load("poller_app", "src/poller/app.py")
recorder = _load("recorder_app", "src/recorder/app.py")


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


class FakeIdStore:
    def __init__(self, users=None, members=None, user_ids=None, groups=None):
        self.users = users or {}  # user_id -> DescribeUser dict
        self.members = members or set()  # (user_id, group_id)
        self.user_ids = user_ids or {}  # username -> user_id
        self.groups = groups or set()

    def describe_user(self, IdentityStoreId, UserId):
        if UserId not in self.users:
            raise client_error("ResourceNotFoundException")
        return self.users[UserId]

    def describe_group(self, IdentityStoreId, GroupId):
        if GroupId not in self.groups:
            raise client_error("ResourceNotFoundException")
        return {"GroupId": GroupId}

    def is_member_in_groups(self, IdentityStoreId, MemberId, GroupIds):
        uid = MemberId["UserId"]
        return {
            "Results": [
                {"GroupId": g, "MembershipExists": (uid, g) in self.members} for g in GroupIds
            ]
        }

    def get_user_id(self, IdentityStoreId, AlternateIdentifier):
        name = AlternateIdentifier["UniqueAttribute"]["AttributeValue"]
        if name not in self.user_ids:
            raise client_error("ResourceNotFoundException")
        return {"UserId": self.user_ids[name]}


class FakeTable:
    """Applies the conditional-status guard and records update calls."""

    def __init__(self, items):
        self.items = {i["run_id"]: dict(i) for i in items}
        self.updates = []

    def scan(self, **kw):
        # Mirrors the recorder's filter: ARMED/OBSERVED runs without t1_event.
        items = [
            i for i in self.items.values()
            if i["status"] in ("ARMED", "OBSERVED") and "t1_event" not in i
        ]
        return {"Items": items}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, **kw):
        item = self.items[Key["run_id"]]
        cond = kw.get("ConditionExpression")
        if cond == "#s = :expected" and item["status"] != ExpressionAttributeValues[":expected"]:
            raise client_error("ConditionalCheckFailedException")
        if cond == "attribute_not_exists(t1_event)" and "t1_event" in item:
            raise client_error("ConditionalCheckFailedException")
        self.updates.append((UpdateExpression, ExpressionAttributeValues))
        if ":new" in ExpressionAttributeValues:
            item["status"] = ExpressionAttributeValues[":new"]
        if ":iso" in ExpressionAttributeValues and "t1_event" in UpdateExpression:
            item["t1_event"] = ExpressionAttributeValues[":iso"]


NOW = 1_794_308_647
DEADLINE = "2099-01-01T00:00:00Z"


def run(scenario, status="PENDING", **extra):
    base = {
        "run_id": "r1",
        "scenario": scenario,
        "status": status,
        "deadline": DEADLINE,
        "created_at": "2026-11-10T10:15:00Z",
        "target": {
            "type": "USER",
            "idc_user_id": "u1",
            "idc_group_id": "g1",
            "idc_username": "newuser",
        },
        "change": {"attribute": "title", "new_value_sentinel": "S"},
    }
    base.update(extra)
    return base


# ---------------------------- observe / validate / match ---------------------------- #
def test_attribute_baseline_ok_and_match():
    r = run(poller.SCENARIO_ATTRIBUTE)
    state = poller.observe(FakeIdStore(users={"u1": {"Title": "QA"}}), "s", r)
    assert poller.validate_baseline(r, state) is None
    assert poller.matches(r, state)[0] is False
    state = poller.observe(FakeIdStore(users={"u1": {"Title": "S"}}), "s", r)
    assert poller.matches(r, state) == (True, "S")


def test_attribute_baseline_rejects_sentinel_already_present():
    r = run(poller.SCENARIO_ATTRIBUTE)
    state = poller.observe(FakeIdStore(users={"u1": {"Title": "S"}}), "s", r)
    assert "sentinel" in poller.validate_baseline(r, state)


def test_group_add_flow():
    r = run(poller.SCENARIO_GROUP_ADD)
    before = poller.observe(FakeIdStore(users={"u1": {}}), "s", r)
    assert poller.validate_baseline(r, before) is None
    assert poller.matches(r, before)[0] is False
    after = poller.observe(FakeIdStore(users={"u1": {}}, members={("u1", "g1")}), "s", r)
    assert poller.matches(r, after)[0] is True
    assert poller.validate_baseline(r, after) is not None  # already a member


def test_group_remove_flow_and_deleted_user_is_not_a_removal():
    r = run(poller.SCENARIO_GROUP_REMOVE)
    member = poller.observe(FakeIdStore(users={"u1": {}}, members={("u1", "g1")}), "s", r)
    assert poller.validate_baseline(r, member) is None
    removed = poller.observe(FakeIdStore(users={"u1": {}}), "s", r)
    assert poller.matches(r, removed)[0] is True
    gone = poller.observe(FakeIdStore(), "s", r)
    assert poller.matches(r, gone)[0] is False


def test_new_user_flow():
    r = run(poller.SCENARIO_NEW_USER)
    before = poller.observe(FakeIdStore(), "s", r)
    assert poller.validate_baseline(r, before) is None
    after = poller.observe(FakeIdStore(user_ids={"newuser": "u9"}), "s", r)
    assert poller.matches(r, after) == (True, "u9")


@pytest.mark.parametrize("target_type", ["USER", "GROUP"])
def test_deletion_flow(target_type):
    r = run(poller.SCENARIO_DELETION)
    r["target"]["type"] = target_type
    present = FakeIdStore(users={"u1": {}}, groups={"g1"})
    before = poller.observe(present, "s", r)
    assert poller.validate_baseline(r, before) is None
    after = poller.observe(FakeIdStore(), "s", r)
    assert poller.matches(r, after)[0] is True


def test_unexpected_api_error_propagates():
    class Boom(FakeIdStore):
        def describe_user(self, **kw):
            raise client_error("AccessDeniedException")

    with pytest.raises(ClientError):
        poller.observe(Boom(), "s", run(poller.SCENARIO_ATTRIBUTE))


# ---------------------------- arm / observe lifecycle ---------------------------- #
def test_arm_run_sets_armed():
    r = run(poller.SCENARIO_GROUP_ADD)
    table = FakeTable([r])
    assert poller.arm_run(table, FakeIdStore(users={"u1": {}}), "s", r, NOW) == "ARMED"
    assert table.items["r1"]["status"] == "ARMED"


def test_arm_run_invalid_baseline():
    r = run(poller.SCENARIO_GROUP_REMOVE)
    table = FakeTable([r])
    assert poller.arm_run(table, FakeIdStore(users={"u1": {}}), "s", r, NOW) == "INVALID_BASELINE"
    assert table.items["r1"]["status"] == "INVALID_BASELINE"


def test_observe_run_negative_poll_keeps_armed():
    r = run(poller.SCENARIO_GROUP_ADD, status="ARMED")
    table = FakeTable([r])
    assert poller.observe_run(table, FakeIdStore(users={"u1": {}}), "s", r, NOW) == "ARMED"
    assert ":now" in table.updates[0][1] and "last_negative_poll_epoch" in table.updates[0][0]


def test_observe_run_records_t1_and_derived_fields():
    r = run(
        poller.SCENARIO_GROUP_ADD,
        status="ARMED",
        t_ad_epoch=NOW - 3000,
        last_negative_poll_epoch=NOW - 60,
    )
    table = FakeTable([r])
    store = FakeIdStore(users={"u1": {}}, members={("u1", "g1")})
    assert poller.observe_run(table, store, "s", r, NOW) == "OBSERVED"
    _, values = table.updates[0]
    assert values[":share"] == 3000
    assert values[":share_lower"] == 2940
    assert values[":lower"] == NOW - 60


def test_observe_run_without_t0_skips_derived_fields():
    r = run(poller.SCENARIO_DELETION, status="ARMED")
    table = FakeTable([r])
    assert poller.observe_run(table, FakeIdStore(), "s", r, NOW) == "OBSERVED"
    assert ":share" not in table.updates[0][1]


def test_observe_run_timeout():
    r = run(poller.SCENARIO_GROUP_ADD, status="ARMED", deadline="2000-01-01T00:00:00Z")
    table = FakeTable([r])
    assert poller.observe_run(table, FakeIdStore(users={"u1": {}}), "s", r, NOW) == "TIMEOUT"
    assert table.items["r1"]["status"] == "TIMEOUT"


def test_conditional_guard_prevents_overwrite():
    r = run(poller.SCENARIO_GROUP_ADD, status="ARMED")
    table = FakeTable([{**r, "status": "ABORTED"}])
    poller.observe_run(table, FakeIdStore(users={"u1": {}}, members={("u1", "g1")}), "s", r, NOW)
    assert table.items["r1"]["status"] == "ABORTED"


# ---------------------------- recorder ---------------------------- #
STORE = "d-1234567890"


def event(detail_type, *, user=None, group=None, member_user=None, when="2026-11-10T11:03:31Z", store=STORE):
    """Event shaped like the AWS docs examples (EventBridge event message structure)."""
    detail = {
        "identity-store": {"id": store, "tenants": {"identity-center": ["arn:aws:sso:::instance/ssoins-1"]}},
        "event-version": "0.1",
        "request-id": "req-1",
    }
    if user:
        detail["user"] = {"id": user}
    if group:
        detail["group"] = {"id": group}
    if member_user:
        detail["member"] = {"user": {"id": member_user}}
        detail["membership"] = {"id": "m1"}
    return {
        "version": "0", "id": "evt-1", "detail-type": detail_type, "source": "aws.identitystore",
        "account": "111122223333", "time": when, "region": "eu-west-1", "resources": [], "detail": detail,
    }


def process(table, ev, idstore=None):
    return recorder.process_event(table, ev, idstore or FakeIdStore(), STORE)


def test_recorder_group_add_records_t1_event_once_with_request_id():
    r = run("2_group_add", status="ARMED", t_ad_epoch=1_794_305_922)
    table = FakeTable([r])
    ev = event("GroupMembership Created", group="g1", member_user="u1")
    assert process(table, ev) == ["r1"]
    assert table.items["r1"]["t1_event"] == "2026-11-10T11:03:31Z"
    assert table.updates[0][1][":rid"] == "req-1"  # detail["request-id"], not the event id
    assert process(table, ev) == []  # idempotent


def test_recorder_group_remove_and_attribute_and_deletion_matching():
    table = FakeTable([run("3_group_remove", status="ARMED")])
    assert process(table, event("GroupMembership Deleted", group="g1", member_user="u1")) == ["r1"]

    table = FakeTable([run("1_attribute_change", status="ARMED")])
    assert process(table, event("User Updated", user="u1")) == ["r1"]

    table = FakeTable([run("5_deletion", status="ARMED")])
    assert process(table, event("User Deleted", user="u1")) == ["r1"]

    r = run("5_deletion", status="ARMED")
    r["target"]["type"] = "GROUP"
    table = FakeTable([r])
    assert process(table, event("Group Deleted", group="g1")) == ["r1"]


def test_recorder_ignores_wrong_detail_type_target_group_and_stale_events():
    table = FakeTable([run("2_group_add", status="ARMED")])
    assert process(table, event("User Updated", user="u1")) == []  # wrong kind
    assert process(table, event("GroupMembership Created", group="g1", member_user="other")) == []
    assert process(table, event("GroupMembership Created", group="other", member_user="u1")) == []
    stale = event("GroupMembership Created", group="g1", member_user="u1", when="2020-01-01T00:00:00Z")
    assert process(table, stale) == []
    assert "t1_event" not in table.items["r1"]


def test_recorder_ignores_other_identity_store():
    table = FakeTable([run("1_attribute_change", status="ARMED")])
    assert process(table, event("User Updated", user="u1", store="d-other")) == []


def test_recorder_detail_type_must_match_exactly():
    table = FakeTable([run("2_group_add", status="ARMED")])
    ev = event("Group Membership Created", group="g1", member_user="u1")
    assert process(table, ev) == []


def test_recorder_new_user_matched_by_username_lookup():
    r = run("4_new_user", status="ARMED")
    table = FakeTable([r])
    store = FakeIdStore(users={"u9": {"UserName": "newuser"}})
    assert process(table, event("User Created", user="u9"), store) == ["r1"]


def test_recorder_new_user_ignores_other_users_and_lookup_errors():
    table = FakeTable([run("4_new_user", status="ARMED")])
    other = FakeIdStore(users={"u9": {"UserName": "someone-else"}})
    assert process(table, event("User Created", user="u9"), other) == []
    assert process(table, event("User Created", user="missing"), FakeIdStore()) == []  # not found


def test_recorder_event_without_time_is_ignored():
    table = FakeTable([run("1_attribute_change", status="ARMED")])
    ev = event("User Updated", user="u1")
    del ev["time"]
    assert process(table, ev) == []
