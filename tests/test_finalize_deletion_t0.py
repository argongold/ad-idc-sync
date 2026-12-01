"""Unit tests for script/finalize_deletion_t0.py (fakes only, no AWS access)."""

import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(__file__))
spec = importlib.util.spec_from_file_location("finalize_deletion_t0", os.path.join(ROOT, "script", "finalize_deletion_t0.py"))
fin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fin)

CALL = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc)  # when the run script called DeleteUser (local clock)
EVENT_TIME = CALL + timedelta(seconds=3)  # what CloudTrail reports
NOW = CALL + timedelta(minutes=30)


def run(i=1, token=None, status="OBSERVED", with_call_time=True, **extra):
    item = {
        "run_id": f"deletion-{i:03d}", "scenario": "5_deletion", "status": status,
        "created_at": (CALL - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "client_token": token or f"deletion-{i:03d}-change",
        "target": {"type": "USER", "sam_account_name": f"test{i}_u{i}_0001", "idc_user_id": f"u{i}"},
        "t1_poll_epoch": int((CALL + timedelta(minutes=20)).timestamp()),
        "t1_lower_bound_epoch": int((CALL + timedelta(minutes=19)).timestamp()),
    }
    if with_call_time:
        item["local_t0_sanity"] = CALL.strftime("%Y-%m-%dT%H:%M:%S.123Z")
    item.update(extra)
    return item


def ct_event(token=None, sam="test1_u1_0001", when=EVENT_TIME, source="ds.amazonaws.com", name="DeleteUser"):
    params = {"sAMAccountName": sam, "directoryId": "d-1"}
    if token:
        params["clientToken"] = token
    detail = {"eventSource": source, "eventName": name, "eventTime": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
              "eventID": f"id-{sam}", "requestParameters": params}
    return {"EventId": f"id-{sam}", "EventTime": when, "CloudTrailEvent": json.dumps(detail)}


class FakeCloudTrail:
    def __init__(self, pages):
        self.pages, self.calls = list(pages), []

    def lookup_events(self, **kw):
        self.calls.append(dict(kw))
        return self.pages.pop(0)


class FakeTable:
    def __init__(self, items, reject_updates=False):
        self.items = {i["run_id"]: dict(i) for i in items}
        self.updates = []
        self.reject_updates = reject_updates

    def query(self, **kw):
        assert kw["IndexName"] == "by-scenario"
        return {"Items": [dict(i) for i in self.items.values()]}

    def update_item(self, Key, UpdateExpression, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        assert ConditionExpression == "attribute_not_exists(t_ad_epoch)"
        item = self.items[Key["run_id"]]
        if self.reject_updates or "t_ad_epoch" in item:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}}, "UpdateItem")
        for placeholder, name in ExpressionAttributeNames.items():
            item[name] = ExpressionAttributeValues[":" + name]
        self.updates.append(dict(item))


def sleeper():
    calls = []
    return calls, calls.append


# ---------------------------- which runs are eligible ---------------------------- #
def test_eligible_runs_need_a_performed_deletion_without_t0():
    items = [
        run(1),
        run(2, t_ad_epoch=123),  # already finalized
        run(3, status="ABORTED"), run(4, status="INVALID_BASELINE"), run(5, status="PENDING"),
        run(6, with_call_time=False),  # the delete call was never recorded
        run(7, status="ARMED"), run(8, status="TIMEOUT"),
    ]
    assert [i["run_id"] for i in fin.eligible_runs(items)] == ["deletion-001", "deletion-007", "deletion-008"]


# ---------------------------- reading CloudTrail ---------------------------- #
def test_lookup_paginates_filters_foreign_events_and_pauses_between_pages():
    ct = FakeCloudTrail([
        {"Events": [ct_event("t1"), ct_event("x", source="sso-directory.amazonaws.com")], "NextToken": "n1"},
        {"Events": [ct_event("t2", sam="b"), {"EventTime": CALL, "CloudTrailEvent": "not json"}]},
    ])
    pauses, sleep = sleeper()
    events = fin.lookup_delete_events(ct, CALL - timedelta(hours=1), NOW, sleep=sleep)
    assert [e["client_token"] for e in events] == ["t1", "t2"]
    assert ct.calls[0]["LookupAttributes"] == [{"AttributeKey": "EventName", "AttributeValue": "DeleteUser"}]
    assert ct.calls[1]["NextToken"] == "n1" and pauses == [fin.PAGE_PAUSE_SECONDS]
    assert events[0]["time"] == EVENT_TIME


# ---------------------------- matching ---------------------------- #
def parsed(*cts):
    return fin.lookup_delete_events(FakeCloudTrail([{"Events": list(cts)}]), CALL, NOW)


def test_match_by_client_token():
    event, method, problem = fin.match_event(run(1), parsed(ct_event("deletion-001-change"), ct_event("other", sam="zz")))
    assert method == "clientToken" and problem is None and event["time"] == EVENT_TIME


def test_match_falls_back_to_username_and_call_time_when_the_event_has_no_token():
    event, method, problem = fin.match_event(run(1), parsed(ct_event(None, sam="TEST1_U1_0001")))
    assert method == "sAMAccountName and call time" and problem is None  # case-insensitive


def test_username_fallback_ignores_events_far_from_the_call_time():
    far = ct_event(None, when=CALL + timedelta(hours=2))
    assert fin.match_event(run(1), parsed(far)) == (None, None, None)


def test_ambiguous_username_matches_are_not_used():
    two = parsed(ct_event(None, when=CALL + timedelta(seconds=2)), ct_event(None, when=CALL + timedelta(seconds=40)))
    event, method, problem = fin.match_event(run(1), two)
    assert event is None and "2 DeleteUser events" in problem


def test_token_match_far_from_the_recorded_call_time_is_suspect():
    event, method, problem = fin.match_event(run(1), parsed(ct_event("deletion-001-change", when=CALL + timedelta(minutes=20))))
    assert event is None and "differs from the recorded call time" in problem


def test_no_events_means_pending_not_a_problem():
    assert fin.match_event(run(1), []) == (None, None, None)


# ---------------------------- fields to write ---------------------------- #
def event_obj():
    return {"time": EVENT_TIME}


def test_t0_update_writes_t0_and_the_derived_latency():
    fields = fin.t0_update(run(1), event_obj(), "clientToken")
    t0 = int(EVENT_TIME.timestamp())
    assert fields["t_ad"] == "2026-12-01T15:00:03Z" and fields["t_ad_epoch"] == t0
    assert fields["t_ad_source"] == "CloudTrail DeleteUser eventTime (matched by clientToken)"
    assert fields["idc_share_sec"] == 20 * 60 - 3 and fields["idc_share_lower_sec"] == 19 * 60 - 3


def test_t0_update_skips_derived_values_when_t1_is_not_known_or_earlier_than_t0():
    no_t1 = run(1)
    del no_t1["t1_poll_epoch"]
    assert "idc_share_sec" not in fin.t0_update(no_t1, event_obj(), "clientToken")
    early = run(1, t1_poll_epoch=int(CALL.timestamp()))  # T1 before the CloudTrail time: leave it to the analysis
    f = fin.t0_update(early, event_obj(), "clientToken")
    assert "idc_share_sec" not in f and "t_ad_epoch" in f


# ---------------------------- the whole pass ---------------------------- #
def test_finalize_fills_in_matched_runs_and_reports_pending_and_problems():
    items = [run(1), run(2), run(3, with_call_time=True)]
    table = FakeTable(items)
    ct = FakeCloudTrail([{"Events": [
        ct_event("deletion-001-change", sam="test1_u1_0001"),
        ct_event("deletion-003-change", sam="test3_u3_0001", when=CALL + timedelta(hours=1)),  # wrong time
    ]}])
    report = fin.finalize(table, ct, NOW)
    assert [u[0] for u in report["updated"]] == ["deletion-001"]
    assert report["pending"] == ["deletion-002"]
    assert report["problems"][0][0] == "deletion-003"
    assert table.items["deletion-001"]["t_ad_epoch"] == int(EVENT_TIME.timestamp())
    assert "t_ad_epoch" not in table.items["deletion-002"] and "t_ad_epoch" not in table.items["deletion-003"]
    # the CloudTrail search starts before the earliest eligible run was created
    assert ct.calls[0]["StartTime"] < CALL - timedelta(minutes=fin.LOOKBACK_MINUTES)


def test_running_again_is_idempotent():
    table = FakeTable([run(1)])
    fin.finalize(table, FakeCloudTrail([{"Events": [ct_event("deletion-001-change")]}]), NOW)
    ct2 = FakeCloudTrail([])
    again = fin.finalize(table, ct2, NOW)
    assert again["eligible"] == 0 and again["updated"] == [] and ct2.calls == []  # no CloudTrail call needed


def test_dry_run_changes_nothing():
    table = FakeTable([run(1)])
    report = fin.finalize(table, FakeCloudTrail([{"Events": [ct_event("deletion-001-change")]}]), NOW, dry_run=True)
    assert [u[0] for u in report["updated"]] == ["deletion-001"] and table.updates == []


def test_a_lost_race_is_not_counted_as_updated():
    table = FakeTable([run(1)], reject_updates=True)
    report = fin.finalize(table, FakeCloudTrail([{"Events": [ct_event("deletion-001-change")]}]), NOW)
    assert report["updated"] == []


def test_nothing_to_do_makes_no_cloudtrail_call():
    ct = FakeCloudTrail([])
    assert fin.finalize(FakeTable([run(1, t_ad_epoch=1)]), ct, NOW)["eligible"] == 0 and ct.calls == []


# ---------------------------- command line ---------------------------- #
def test_main_prints_a_report_and_returns_zero(capsys):
    table = FakeTable([run(1), run(2)])
    ct = FakeCloudTrail([{"Events": [ct_event("deletion-001-change")]}])
    assert fin.main([], table=table, cloudtrail=ct) == 0
    out = capsys.readouterr().out
    assert "Updated deletion-001" in out and "pending: deletion-002" in out and "15 minutes or more" in out


def test_main_returns_one_when_a_match_is_suspect(capsys):
    table = FakeTable([run(1)])
    ct = FakeCloudTrail([{"Events": [ct_event("deletion-001-change", when=CALL + timedelta(hours=1))]}])
    assert fin.main([], table=table, cloudtrail=ct) == 1
    assert "SKIPPED deletion-001" in capsys.readouterr().out


def test_main_turns_aws_errors_into_a_clear_message(capsys):
    class Broken:
        def query(self, **kw):
            raise ClientError({"Error": {"Code": "ExpiredToken", "Message": "expired"}}, "Query")

    assert fin.main([], table=Broken(), cloudtrail=FakeCloudTrail([])) == 1
    assert "credentials" in capsys.readouterr().err
