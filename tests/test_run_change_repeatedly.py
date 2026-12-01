"""Unit tests for script/run_change_repeatedly.py (fakes only, no AWS access)."""

import csv
import importlib.util
import os
import random
from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(__file__))
spec = importlib.util.spec_from_file_location(
    "run_change_repeatedly", os.path.join(ROOT, "script", "run_change_repeatedly.py")
)
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)
rc = rr.rc  # the run_change module the helper actually uses


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


# ---------------------------- pasted credential parsing ---------------------------- #
TOKEN = "IQoJb3JpZ2luX2VjEJr//////////wEaCWV1LXdlc3QtMSJHMEUCIQDabc+/xyz=="


@pytest.mark.parametrize(
    "line,expected",
    [
        ("set AWS_ACCESS_KEY_ID=ASIAEXAMPLE", ("AWS_ACCESS_KEY_ID", "ASIAEXAMPLE")),
        ("SET aws_secret_access_key=abc/def+ghi", ("AWS_SECRET_ACCESS_KEY", "abc/def+ghi")),
        (f"set AWS_SESSION_TOKEN={TOKEN}", ("AWS_SESSION_TOKEN", TOKEN)),  # '=' padding kept
        ('$Env:AWS_ACCESS_KEY_ID="ASIAEXAMPLE"', ("AWS_ACCESS_KEY_ID", "ASIAEXAMPLE")),
        ("export AWS_SECRET_ACCESS_KEY=abc", ("AWS_SECRET_ACCESS_KEY", "abc")),
        ("aws_access_key_id = ASIAEXAMPLE", ("AWS_ACCESS_KEY_ID", "ASIAEXAMPLE")),
        ("[123456789012_Admin]", None),
        ("", None),
        ("set AWS_ACCESS_KEY_ID=", None),
        ("rem some comment", None),
    ],
)
def test_parse_key_line(line, expected):
    assert rr.parse_key_line(line) == expected


def test_collect_keys_from_a_paste_with_noise():
    lines = iter([
        "", "[profile]", "set AWS_ACCESS_KEY_ID=A", "set AWS_SECRET_ACCESS_KEY=S", "junk", f"set AWS_SESSION_TOKEN={TOKEN}",
    ])
    keys = rr.collect_keys(lambda: next(lines), say=lambda *_: None)
    assert keys == {"AWS_ACCESS_KEY_ID": "A", "AWS_SECRET_ACCESS_KEY": "S", "AWS_SESSION_TOKEN": TOKEN}


def test_collect_keys_quit_and_eof_abort():
    with pytest.raises(KeyboardInterrupt):
        rr.collect_keys(lambda: "q", say=lambda *_: None)

    def eof():
        raise EOFError

    with pytest.raises(KeyboardInterrupt):
        rr.collect_keys(eof, say=lambda *_: None)


def test_keys_from_env():
    full = {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b", "AWS_SESSION_TOKEN": "c"}
    assert rr.keys_from_env(full) == full
    assert rr.keys_from_env({**full, "AWS_SESSION_TOKEN": ""}) is None
    assert rr.keys_from_env({}) is None


# ---------------------------- credential manager ---------------------------- #
class FakeSts:
    def __init__(self, owner):
        self.owner = owner

    def assume_role(self, **kw):
        self.owner.assume_calls.append(kw)
        if self.owner.error:
            raise self.owner.error
        return {"Credentials": {
            "AccessKeyId": f"AK{len(self.owner.assume_calls)}", "SecretAccessKey": "s",
            "SessionToken": "t", "Expiration": self.owner.expiry(),
        }}


class FakeSession:
    def __init__(self, owner, **kw):
        self.owner, self.kw = owner, kw

    def client(self, name):
        assert name == "sts"
        return FakeSts(self.owner)


class Env:
    def __init__(self):
        self.now = datetime(2026, 11, 12, 18, 0, tzinfo=timezone.utc)
        self.assume_calls = []
        self.error = None
        self.lifetime = timedelta(hours=1)

    def expiry(self):
        return self.now + self.lifetime

    def factory(self, **kw):
        return FakeSession(self, **kw)


KEYS = {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b", "AWS_SESSION_TOKEN": "c"}


def manager(env):
    m = rr.CredentialManager("arn:aws:iam::1:role/R", "eu-west-1", session_factory=env.factory, now=lambda: env.now)
    m.set_management_keys(KEYS)
    return m


def test_member_session_is_cached_then_renewed_when_low():
    env = Env()
    m = manager(env)
    first = m.member_session()
    assert m.member_session() is first and len(env.assume_calls) == 1
    assert env.assume_calls[0]["DurationSeconds"] == 3600 and env.assume_calls[0]["RoleArn"].endswith("role/R")
    env.now += timedelta(minutes=50)  # 10 min left < 15 min margin
    assert m.member_session() is not first and len(env.assume_calls) == 2


def test_expired_management_keys_raise_credentials_expired():
    env = Env()
    env.error = client_error("ExpiredToken")
    with pytest.raises(rr.CredentialsExpired):
        manager(env).member_session()


def test_other_assume_role_errors_propagate():
    env = Env()
    env.error = client_error("AccessDenied")
    with pytest.raises(ClientError):
        manager(env).member_session()


def test_new_keys_reset_the_member_session():
    env = Env()
    m = manager(env)
    m.member_session()
    m.set_management_keys(KEYS)
    m.member_session()
    assert len(env.assume_calls) == 2


def test_no_keys_means_expired():
    m = rr.CredentialManager("arn", "eu-west-1")
    with pytest.raises(rr.CredentialsExpired):
        m.member_session()


# ---------------------------- scheduling ---------------------------- #
def test_interval_jitter_bounds_and_floor():
    s = rr.Settings(interval_minutes=6, jitter_minutes=2)
    rng = random.Random(1)
    values = [rr.next_interval_seconds(s, rng) for _ in range(500)]
    assert min(values) >= 4 * 60 and max(values) <= 8 * 60
    assert len({round(v) for v in values}) > 50  # actually varied
    assert rr.next_interval_seconds(rr.Settings(interval_minutes=1, jitter_minutes=0.99), random.Random(2)) >= 60


def test_build_input_makes_complete_names_that_run_change_will_not_alter():
    s = rr.Settings(start_number=5)
    data = rr.build_input(s, 1, randbelow=lambda n: 482)
    assert data == {
        "change_type": "NEW_USER", "sam_account_name": "test5_u5_0482",
        "first_name": "test5", "last_name": "u5_0482", "add_suffix": False,
    }
    nxt = rr.build_input(s, 2, randbelow=lambda n: 9)
    assert nxt["sam_account_name"] == "test6_u6_0009" and nxt["first_name"] == "test6"
    assert rc.NewUserHandler().validate(data)["sam_account_name"] == "test5_u5_0482"


def test_names_fit_the_ad_limit_for_large_numbers():
    s = rr.Settings(start_number=990)
    for index in (1, 100):
        data = rr.build_input(s, index)
        assert len(data["sam_account_name"]) <= 20
        rc.NewUserHandler().validate(data)


def test_number_for_counts_from_start_number():
    s = rr.Settings(start_number=5)
    assert [rr.number_for(s, i) for i in (1, 2, 3)] == [5, 6, 7]


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def loop(settings, monkeypatch, outcomes, clock=None, get_context=None, refresh=None, run_seconds=120, seed=3):
    """Drive run_loop with a fake clock; `outcomes` is a list of run_id strings or exceptions."""
    clock = clock or Clock()
    rows, starts = [], []
    outcomes = list(outcomes)

    def fake_run(ctx, data):
        starts.append(clock())
        clock.t += run_seconds
        out = outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(rc, "run", fake_run)
    ctx = type("C", (), {"table": type("T", (), {"get_item": lambda self, **kw: {"Item": {
        "target": {"sam_account_name": "test1_u1_0001", "idc_username": "test1_u1_0001@d"},
        "t_ad": "2026-11-12T14:03:44Z"}}})()})()
    summary = rr.run_loop(
        settings, get_context or (lambda: ctx), refresh or (lambda reason: None), rows.append,
        clock=clock, sleep=clock.sleep, rng=random.Random(seed),
    )
    return summary, rows, starts


def test_all_runs_complete_with_start_to_start_spacing(monkeypatch):
    s = rr.Settings(runs=5, interval_minutes=6, jitter_minutes=2)
    summary, rows, starts = loop(s, monkeypatch, [f"id{i}" for i in range(5)])
    assert summary == {"ok": 5, "failed": 0, "completed": 5}
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert all(4 * 60 - 1 <= g <= 8 * 60 + 1 for g in gaps)  # 120 s of run time is inside the interval
    assert len({round(g) for g in gaps}) > 1  # jittered, not fixed
    assert [r["run_id"] for r in rows] == [f"id{i}" for i in range(5)]
    assert rows[0]["sam_account_name"] == "test1_u1_0001" and rows[0]["outcome"] == "OK"
    assert rows[0]["duration_seconds"] == 120


def test_run_longer_than_interval_starts_next_immediately(monkeypatch):
    s = rr.Settings(runs=3, interval_minutes=2, jitter_minutes=0)
    summary, rows, starts = loop(s, monkeypatch, ["a", "b", "c"], run_seconds=300)
    assert [b - a for a, b in zip(starts, starts[1:])] == [300, 300]
    assert rows[1]["late_seconds"] == 180


def test_failures_are_logged_with_run_id_and_do_not_stop_the_loop(monkeypatch):
    err = rc.RunError("add-group-member failed")
    err.run_id = "new-user-x"
    s = rr.Settings(runs=3, interval_minutes=2, jitter_minutes=0)
    summary, rows, _ = loop(s, monkeypatch, ["a", err, "c"])
    assert summary == {"ok": 2, "failed": 1, "completed": 3}
    assert rows[1]["outcome"] == "FAILED" and rows[1]["run_id"] == "new-user-x"
    assert "add-group-member failed" in rows[1]["error"]


def test_stops_after_consecutive_failures(monkeypatch):
    s = rr.Settings(runs=10, interval_minutes=2, jitter_minutes=0, max_consecutive_failures=3)
    boom = rc.RunError("nope")
    summary, rows, _ = loop(s, monkeypatch, [boom, boom, boom, "never"])
    assert summary["stopped_early"] and summary["completed"] == 3 and len(rows) == 3


def test_a_success_resets_the_failure_count(monkeypatch):
    s = rr.Settings(runs=6, interval_minutes=2, jitter_minutes=0, max_consecutive_failures=3)
    boom = rc.RunError("nope")
    summary, _, _ = loop(s, monkeypatch, [boom, boom, "ok", boom, boom, "ok"])
    assert summary == {"ok": 2, "failed": 4, "completed": 6}


def test_unexpected_exception_is_recorded_and_counted(monkeypatch):
    s = rr.Settings(runs=2, interval_minutes=2, jitter_minutes=0)
    summary, rows, _ = loop(s, monkeypatch, [ValueError("surprise"), "ok"])
    assert summary["failed"] == 1 and "ValueError: surprise" in rows[0]["error"]


def test_expired_keys_pause_for_new_keys_then_continue(monkeypatch):
    s = rr.Settings(runs=2, interval_minutes=2, jitter_minutes=0)
    state = {"expired": True, "prompts": []}
    sentinel = object()

    def get_context():
        if state["expired"]:
            raise rr.CredentialsExpired("ExpiredToken")
        return type("C", (), {"table": type("T", (), {"get_item": lambda self, **kw: {"Item": {}}})()})()

    def refresh(reason):
        state["prompts"].append(reason)
        state["expired"] = False

    summary, rows, _ = loop(s, monkeypatch, ["a", "b"], get_context=get_context, refresh=refresh)
    assert summary == {"ok": 2, "failed": 0, "completed": 2}
    assert len(state["prompts"]) == 1  # asked once, not on every run


def test_credential_failure_other_than_expiry_counts_as_failed_run(monkeypatch):
    s = rr.Settings(runs=1, interval_minutes=2, jitter_minutes=0)

    def get_context():
        raise client_error("AccessDenied")

    summary, rows, starts = loop(s, monkeypatch, [], get_context=get_context)
    assert summary["failed"] == 1 and starts == [] and "could not get credentials" in rows[0]["error"]


def test_max_hours_limits_new_runs(monkeypatch):
    s = rr.Settings(runs=100, interval_minutes=10, jitter_minutes=0, max_hours=1)
    summary, rows, starts = loop(s, monkeypatch, [f"r{i}" for i in range(100)])
    assert 5 <= summary["completed"] <= 7  # about one hour of 10-minute runs


# ---------------------------- argument handling and main ---------------------------- #
def test_parse_args_defaults_and_validation(capsys):
    s = rr.parse_args([])
    assert (s.runs, s.interval_minutes, s.jitter_minutes) == (60, 6.0, 2.0)
    assert (s.name_template, s.start_number) == ("test{n}_u{n}", 1)
    assert s.log_path.startswith("repeat_runs_") and s.log_path.endswith(".csv")
    with pytest.raises(SystemExit):
        rr.parse_args(["--interval-minutes", "2", "--jitter-minutes", "2"])
    with pytest.raises(SystemExit):
        rr.parse_args(["--runs", "0"])


def test_main_refuses_placeholder_role_arn(monkeypatch, capsys):
    monkeypatch.setattr(rc, "DOMAIN", "corp.example.com")
    monkeypatch.setattr(rc, "DIRECTORY_ID", "d-1")
    monkeypatch.setattr(rc, "IDENTITY_STORE_ID", "d-2")
    monkeypatch.setattr(rc, "SYNC_GROUP", "g")
    assert rr.main([]) == 1
    assert "MEMBER_ROLE_ARN" in capsys.readouterr().err


def test_loop_passes_each_run_its_own_complete_names(monkeypatch):
    s = rr.Settings(runs=3, interval_minutes=2, jitter_minutes=0, start_number=5)
    seen = []

    def fake_run(ctx, data):
        seen.append(data)
        return f"id{len(seen)}"

    monkeypatch.setattr(rc, "run", fake_run)
    clock = Clock()
    rows = []
    ctx = type("C", (), {"table": type("T", (), {"get_item": lambda self, **kw: {}})()})()
    rr.run_loop(s, lambda: ctx, lambda r: None, rows.append, clock=clock, sleep=clock.sleep, rng=random.Random(1))
    assert [d["first_name"] for d in seen] == ["test5", "test6", "test7"]
    assert all(d["add_suffix"] is False for d in seen)
    assert all(d["sam_account_name"] == f"{d['first_name']}_u{d['first_name'][4:]}_{d['last_name'].split('_')[1]}" for d in seen)
    assert [r["sam_account_name"] for r in rows] == [d["sam_account_name"] for d in seen]  # logged even without a record


def test_failed_run_still_logs_the_attempted_name(monkeypatch):
    s = rr.Settings(runs=1, interval_minutes=2, jitter_minutes=0)
    summary, rows, _ = loop(s, monkeypatch, [rc.RunError("create-user failed")])
    assert rows[0]["outcome"] == "FAILED" and rows[0]["sam_account_name"]


@pytest.mark.parametrize("args,msg", [
    (["--name-template", "test_u"], "{n}"),
    (["--name-template", "testu{n}"], "underscore"),
    (["--name-template", "test{x}_u"], "placeholder"),
    (["--start-number", "-1"], "0 or more"),
])
def test_parse_args_rejects_bad_templates(args, msg, capsys):
    with pytest.raises(SystemExit):
        rr.parse_args(args)
    assert msg in capsys.readouterr().err


def test_main_rejects_bad_base_name(monkeypatch, capsys):
    monkeypatch.setattr(rc, "DOMAIN", "corp.example.com")
    monkeypatch.setattr(rc, "DIRECTORY_ID", "d-1")
    monkeypatch.setattr(rc, "IDENTITY_STORE_ID", "d-2")
    monkeypatch.setattr(rc, "SYNC_GROUP", "g")
    monkeypatch.setattr(rr, "MEMBER_ROLE_ARN", "arn:aws:iam::123456789012:role/R")
    assert rr.main(["--name-template", "alice{n}_u{n}"]) == 1
    assert "must start with 'test'" in capsys.readouterr().err


# ---------------------------- DELETION mode ---------------------------- #
class PoolTable:
    """Fake run table answering by-scenario queries."""

    def __init__(self, items):
        self.items = items

    def query(self, IndexName, KeyConditionExpression, **kw):
        from boto3.dynamodb.conditions import ConditionExpressionBuilder

        _, _, values = ConditionExpressionBuilder().build_expression(KeyConditionExpression, is_key_condition=True)
        scenario = next(v for v in values.values() if v.endswith(("_new_user", "_deletion")))
        return {"Items": [i for i in self.items if i["scenario"] == scenario]}


def run_item(scenario, sam, status="OBSERVED", created="2026-11-13T09:00:00Z"):
    return {"run_id": f"{scenario}-{sam}", "scenario": scenario, "status": status, "created_at": created,
            "target": {"sam_account_name": sam}}


def test_pool_has_only_observed_users_without_a_deletion_run_oldest_first():
    table = PoolTable([
        run_item("4_new_user", "test3_u3_0003", created="2026-11-13T09:30:00Z"),
        run_item("4_new_user", "test1_u1_0001", created="2026-11-13T09:00:00Z"),
        run_item("4_new_user", "test2_u2_0002", created="2026-11-13T09:15:00Z"),
        run_item("4_new_user", "test4_u4_0004", status="ARMED"),  # not in IDC yet
        run_item("4_new_user", "test5_u5_0005", status="TIMEOUT"),
        run_item("4_new_user", "test6_u6_0006", created="2026-11-13T10:00:00Z"),
        run_item("5_deletion", "TEST2_U2_0002", status="OBSERVED"),  # already deleted (case-insensitive)
        run_item("5_deletion", "test6_u6_0006", status="ABORTED"),  # even a failed attempt excludes the user
    ])
    assert rr.fetch_deletion_pool(table) == ["test1_u1_0001", "test3_u3_0003"]


def test_empty_pool_is_a_clear_error():
    assert rr.fetch_deletion_pool(PoolTable([])) == []
    with pytest.raises(rc.RunError, match="no users to delete"):
        rr.plan_deletions(rr.Settings(change_type="DELETION"), [])


def test_plan_limits_runs_to_the_pool_and_builds_deletion_inputs():
    settings = rr.Settings(change_type="DELETION", runs=60)
    make_input = rr.plan_deletions(settings, ["test1_u1_0001", "test2_u2_0002", "test3_u3_0003"])
    assert settings.runs == 3
    assert make_input(1) == {"change_type": "DELETION", "sam_account_name": "test1_u1_0001"}
    assert make_input(3)["sam_account_name"] == "test3_u3_0003"
    few = rr.Settings(change_type="DELETION", runs=2)
    rr.plan_deletions(few, ["test1_u1_0001", "test2_u2_0002", "test3_u3_0003"])
    assert few.runs == 2


def test_plan_refuses_a_non_test_name_before_anything_runs():
    with pytest.raises(rc.RunError, match="must start with 'test'"):
        rr.plan_deletions(rr.Settings(change_type="DELETION"), ["test1_u1_0001", "alice"])


def test_loop_deletes_the_pool_in_order_and_logs_the_names(monkeypatch):
    s = rr.Settings(change_type="DELETION", runs=3, interval_minutes=2, jitter_minutes=0)
    pool = ["test1_u1_0001", "test2_u2_0002", "test3_u3_0003"]
    make_input = rr.plan_deletions(s, pool)
    seen = []

    def fake_run(ctx, data):
        seen.append(data)
        return f"deletion-{len(seen)}"

    monkeypatch.setattr(rc, "run", fake_run)
    clock = Clock()
    rows = []
    ctx = type("C", (), {"table": type("T", (), {"get_item": lambda self, **kw: {}})()})()
    summary = rr.run_loop(s, lambda: ctx, lambda r: None, rows.append, clock=clock, sleep=clock.sleep,
                          rng=random.Random(1), make_input=make_input)
    assert summary == {"ok": 3, "failed": 0, "completed": 3}
    assert [d["sam_account_name"] for d in seen] == pool and all(d["change_type"] == "DELETION" for d in seen)
    assert [r["sam_account_name"] for r in rows] == pool


def test_parse_args_change_type():
    assert rr.parse_args([]).change_type == "NEW_USER"
    assert rr.parse_args(["--change-type", "DELETION"]).change_type == "DELETION"
    with pytest.raises(SystemExit):
        rr.parse_args(["--change-type", "GROUP_ADD"])
