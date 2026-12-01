"""Unit tests for script/run_change.py (fakes only, no AWS access)."""

import importlib.util
import json
import os
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(__file__))
spec = importlib.util.spec_from_file_location("run_change", os.path.join(ROOT, "script", "run_change.py"))
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)

# Constants are placeholders in the committed file; give them test values.
rc.DOMAIN = "corp.example.com"
rc.DIRECTORY_ID = "d-test"
rc.IDENTITY_STORE_ID = "d-store"
rc.SYNC_GROUP = "sync-group"

NOW = datetime(2026, 11, 11, 15, 0, 0, tzinfo=timezone.utc)


def client_error(code="Boom"):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


class FakeDsData:
    def __init__(self, when_changed=("20261111145900.0Z", "20261111150005.0Z"), fail_add=False, fail_create=False,
                 existing_users=("test7_u7_1234",), fail_delete=False):
        self.when_changed = list(when_changed)
        self.fail_add = fail_add
        self.fail_create = fail_create
        self.existing_users = set(existing_users)
        self.fail_delete = fail_delete
        self.calls = []

    def describe_user(self, **kw):
        if kw["SAMAccountName"] not in self.existing_users:
            raise client_error("ResourceNotFoundException")
        return {"SAMAccountName": kw["SAMAccountName"]}

    def delete_user(self, **kw):
        if self.fail_delete:
            raise client_error("AccessDeniedException")
        self.calls.append(("delete_user", kw))
        return {}

    def create_user(self, **kw):
        if self.fail_create:
            raise client_error()
        self.calls.append(("create_user", kw))
        return {}

    def add_group_member(self, **kw):
        if self.fail_add:
            raise client_error("AccessDeniedException")
        self.calls.append(("add_group_member", kw))
        return {}

    def describe_group(self, **kw):
        value = self.when_changed[0] if len(self.when_changed) == 1 else self.when_changed.pop(0)
        return {"OtherAttributes": {"WhenChanged": {"S": value}}}


class FakeIdStore:
    def __init__(self, users=None):
        self.users = users or {"test7_u7_1234@corp.example.com": "idc-user-7"}
        self.calls = []

    def get_user_id(self, IdentityStoreId, AlternateIdentifier):
        name = AlternateIdentifier["UniqueAttribute"]["AttributeValue"]
        self.calls.append((IdentityStoreId, name))
        if name not in self.users:
            raise client_error("ResourceNotFoundException")
        return {"UserId": self.users[name]}


class FakeTable:
    def __init__(self, statuses=("ARMED",)):
        self.items = {}
        self.statuses = list(statuses)  # statuses returned by successive get_item calls
        self.updates = []

    def put_item(self, Item, **kw):
        self.items[Item["run_id"]] = dict(Item)

    def get_item(self, Key, **kw):
        item = dict(self.items[Key["run_id"]])
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        item["status"] = status
        if status == "INVALID_BASELINE":
            item["error"] = "user already exists in identity store"
        return {"Item": item}

    def update_item(self, Key, ExpressionAttributeValues, **kw):
        self.updates.append(ExpressionAttributeValues)
        item = self.items[Key["run_id"]]
        if ":aborted" in ExpressionAttributeValues:
            item["status"] = "ABORTED"
            item["error"] = ExpressionAttributeValues[":err"]
        else:
            for k, v in ExpressionAttributeValues.items():
                item[k[1:]] = v


def ctx(ds=None, table=None, idstore=None):
    return rc.Context(ds_data=ds or FakeDsData(), table=table or FakeTable(), identitystore=idstore or FakeIdStore(),
                      sleep=lambda s: None, now=lambda: NOW)


VALID = {"change_type": "NEW_USER", "sam_account_name": "test1_user1", "first_name": "Test", "last_name": "User"}


# ---------------------------- input validation ---------------------------- #
def test_valid_input_passes():
    assert rc.NewUserHandler().validate(VALID)["sam_account_name"] == "test1_user1"


@pytest.mark.parametrize(
    "patch,msg",
    [
        ({"sam_account_name": "alice"}, "must start with 'test'"),
        ({"sam_account_name": "test_user_toolongx"}, "at most 15"),
        ({"sam_account_name": "test user"}, "letters, digits"),
        ({"first_name": ""}, "first_name"),
        ({"extra": "x"}, "unknown field"),
    ],
)
def test_invalid_input_rejected(patch, msg):
    with pytest.raises(rc.RunError, match=msg):
        rc.NewUserHandler().validate({**VALID, **patch})


def test_missing_field_rejected():
    data = {k: v for k, v in VALID.items() if k != "last_name"}
    with pytest.raises(rc.RunError, match="last_name"):
        rc.NewUserHandler().validate(data)


def test_unsupported_change_type():
    with pytest.raises(rc.RunError, match="unsupported change_type"):
        rc.select_handler({"change_type": "NOPE"})


def test_sam_account_name_suffix_format_and_length():
    for _ in range(50):
        sam = rc.NewUserHandler.make_sam_account_name("test1_user1")
        assert len(sam) == len("test1_user1") + 5
        assert sam[:12] == "test1_user1_" and sam[12:].isdigit() and len(sam[12:]) == 4
    assert len(rc.NewUserHandler.make_sam_account_name("x" * 15)) == 20


def test_load_input_accepts_bom(tmp_path):
    p = tmp_path / "in.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps(VALID).encode())
    assert rc.load_input(str(p))["change_type"] == "NEW_USER"


def test_parse_when_changed():
    assert rc.parse_when_changed("20261110101842.0Z") == datetime(2026, 11, 10, 10, 18, 42, tzinfo=timezone.utc)


# ---------------------------- full flow ---------------------------- #
def test_new_user_happy_path():
    ds, table = FakeDsData(), FakeTable()
    run_id = rc.run(ctx(ds, table), VALID)

    rec = table.items[run_id]
    sam = rec["target"]["sam_account_name"]
    assert rec["scenario"] == "4_new_user"
    assert rec["target"]["idc_username"] == f"{sam}@corp.example.com"
    assert rec["client_token"] == f"{run_id}-change"
    assert rec["deadline"] == "2026-11-11T19:00:00Z"
    assert rec["t_ad_before"] == "2026-11-11T14:59:00Z"
    assert rec["t_ad"] == "2026-11-11T15:00:05Z"
    assert rec["t_ad_epoch"] == int(datetime(2026, 11, 11, 15, 0, 5, tzinfo=timezone.utc).timestamp())
    assert rec["status"] == "PENDING"  # the script never sets ARMED/OBSERVED itself

    names = [c[0] for c in ds.calls]
    assert names == ["create_user", "add_group_member"]
    assert ds.calls[1][1]["GroupName"] == "sync-group" and ds.calls[1][1]["MemberName"] == sam


def test_script_does_not_change_ad_when_baseline_rejected():
    ds, table = FakeDsData(), FakeTable(statuses=["PENDING", "INVALID_BASELINE"])
    with pytest.raises(rc.BaselineRejected):
        rc.run(ctx(ds, table), VALID)
    assert [c[0] for c in ds.calls] == ["create_user"]  # no add_group_member
    assert all(":aborted" not in u for u in table.updates)  # poller's status left alone


def test_script_does_not_change_ad_when_arming_times_out():
    ds, table = FakeDsData(), FakeTable(statuses=["PENDING"])
    with pytest.raises(rc.RunError, match="not ARMED"):
        rc.run(ctx(ds, table), VALID)
    assert [c[0] for c in ds.calls] == ["create_user"]
    (run_id,) = table.items
    assert table.items[run_id]["status"] == "ABORTED"


def test_add_member_failure_marks_aborted():
    ds, table = FakeDsData(fail_add=True), FakeTable()
    with pytest.raises(rc.RunError, match="add-group-member failed") as exc:
        rc.run(ctx(ds, table), VALID)
    (run_id,) = table.items
    assert table.items[run_id]["status"] == "ABORTED"
    assert exc.value.run_id == run_id  # lets callers (the repeat helper) log the failed run


def test_make_context_uses_the_given_session():
    class Session:
        def client(self, name, region_name=None):
            return ("client", name, region_name)

        def resource(self, name, region_name=None):
            return type("R", (), {"Table": lambda self, t: ("table", t)})()

    c = rc.make_context(Session())
    assert c.ds_data == ("client", "ds-data", "eu-west-1") and c.table == ("table", rc.TABLE_NAME)
    assert c.identitystore == ("client", "identitystore", "eu-west-1")


def test_t0_not_established_marks_aborted():
    ds = FakeDsData(when_changed=("20261111145900.0Z",))  # never advances
    table = FakeTable()
    with pytest.raises(rc.RunError, match="T0 could not be established"):
        rc.run(ctx(ds, table), VALID)
    (run_id,) = table.items
    assert table.items[run_id]["status"] == "ABORTED"


def test_create_user_failure_writes_no_record():
    ds, table = FakeDsData(fail_create=True), FakeTable()
    with pytest.raises(rc.RunError, match="create-user failed"):
        rc.run(ctx(ds, table), VALID)
    assert table.items == {}


def test_main_rejects_placeholder_constants(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "DOMAIN", "DOMAIN")
    p = tmp_path / "in.json"
    p.write_text(json.dumps(VALID))
    assert rc.main(["run_change.py", str(p)]) == 1
    assert rc.main(["run_change.py"]) == 2


# ---------------------------- add_suffix=false (names supplied by the caller) ---------------------------- #
EXACT = {"change_type": "NEW_USER", "sam_account_name": "test5_u5_4821", "first_name": "test5",
         "last_name": "u5_4821", "add_suffix": False}


def test_add_suffix_defaults_to_true_and_must_be_boolean():
    assert rc.NewUserHandler().validate(VALID)["add_suffix"] is True
    with pytest.raises(rc.RunError, match="add_suffix"):
        rc.NewUserHandler().validate({**VALID, "add_suffix": "no"})


def test_exact_name_is_validated_as_a_whole():
    assert rc.NewUserHandler().validate(EXACT)["sam_account_name"] == "test5_u5_4821"
    with pytest.raises(rc.RunError, match="at most 20"):
        rc.NewUserHandler().validate({**EXACT, "sam_account_name": "test5_u5_4821_" + "x" * 8})
    with pytest.raises(rc.RunError, match="must start with 'test'"):
        rc.NewUserHandler().validate({**EXACT, "sam_account_name": "alice_u5_4821"})
    with pytest.raises(rc.RunError, match="letters, digits"):
        rc.NewUserHandler().validate({**EXACT, "sam_account_name": "test5-u5-4821"})
    long_but_complete = {**EXACT, "sam_account_name": "test_" + "a" * 15}  # exactly 20 chars; nothing is appended
    assert rc.NewUserHandler().validate(long_but_complete)["sam_account_name"] == "test_" + "a" * 15


def test_exact_name_is_used_unchanged_end_to_end():
    ds, table = FakeDsData(), FakeTable()
    run_id = rc.run(ctx(ds, table), EXACT)
    create = ds.calls[0][1]
    assert create["SAMAccountName"] == "test5_u5_4821"  # no suffix appended
    assert create["GivenName"] == "test5" and create["Surname"] == "u5_4821"
    rec = table.items[run_id]
    assert rec["target"]["sam_account_name"] == "test5_u5_4821"
    assert rec["target"]["idc_username"] == "test5_u5_4821@corp.example.com"
    assert ds.calls[1][1]["MemberName"] == "test5_u5_4821"


def test_suffix_is_still_added_by_default():
    ds, table = FakeDsData(), FakeTable()
    rc.run(ctx(ds, table), VALID)
    sam = ds.calls[0][1]["SAMAccountName"]
    assert sam.startswith("test1_user1_") and len(sam) == len("test1_user1_") + 4


# ---------------------------- DELETION ---------------------------- #
DELETE = {"change_type": "DELETION", "sam_account_name": "test7_u7_1234"}


def test_deletion_input_is_validated():
    h = rc.DeletionHandler()
    assert h.validate(DELETE)["sam_account_name"] == "test7_u7_1234"
    with pytest.raises(rc.RunError, match="must start with 'test'"):
        h.validate({**DELETE, "sam_account_name": "alice"})  # safety: never delete a non-test user
    with pytest.raises(rc.RunError, match="letters, digits"):
        h.validate({**DELETE, "sam_account_name": "test7-u7"})
    with pytest.raises(rc.RunError, match="at most 20"):
        h.validate({**DELETE, "sam_account_name": "test_" + "a" * 16})
    with pytest.raises(rc.RunError, match="unknown field"):
        h.validate({**DELETE, "first_name": "x"})
    with pytest.raises(rc.RunError, match="sam_account_name"):
        h.validate({"change_type": "DELETION"})
    assert rc.select_handler(DELETE).scenario == "5_deletion"


def test_deletion_end_to_end_records_target_and_leaves_t0_for_cloudtrail():
    ds, table, idstore = FakeDsData(), FakeTable(), FakeIdStore()
    run_id = rc.run(ctx(ds, table, idstore), DELETE)
    rec = table.items[run_id]
    assert rec["scenario"] == "5_deletion" and run_id.startswith("deletion-")
    assert rec["target"] == {"type": "USER", "sam_account_name": "test7_u7_1234",
                             "idc_user_id": "idc-user-7", "idc_username": "test7_u7_1234@corp.example.com"}
    assert rec["client_token"] == f"{run_id}-change"
    assert ds.calls == [("delete_user", {"DirectoryId": "d-test", "SAMAccountName": "test7_u7_1234",
                                         "ClientToken": f"{run_id}-change"})]
    assert idstore.calls == [("d-store", "test7_u7_1234@corp.example.com")]
    # T0 is deferred: no t_ad yet, but the source and the local sanity time are recorded
    assert "t_ad" not in rec and "t_ad_epoch" not in rec
    assert rec["t_ad_source"].startswith("pending: CloudTrail") and rec["local_t0_sanity"] == "2026-11-11T15:00:00.000Z"
    assert rec["status"] == "PENDING"  # the script never sets ARMED/OBSERVED itself


def test_deletion_refuses_users_missing_from_ad_or_idc_and_changes_nothing():
    ds, table = FakeDsData(existing_users=()), FakeTable()
    with pytest.raises(rc.RunError, match="does not exist in AD") as exc:
        rc.run(ctx(ds, table), DELETE)
    assert ds.calls == [] and table.items == {} and exc.value.run_id  # no record, nothing deleted

    ds, table = FakeDsData(), FakeTable()
    with pytest.raises(rc.RunError, match="not in the IDC identity store yet"):
        rc.run(ctx(ds, table, FakeIdStore(users={"someone@corp.example.com": "x"})), DELETE)
    assert ds.calls == [] and table.items == {}


def test_deletion_does_not_delete_when_baseline_rejected_or_arming_fails():
    ds, table = FakeDsData(), FakeTable(statuses=["PENDING", "INVALID_BASELINE"])
    with pytest.raises(rc.BaselineRejected):
        rc.run(ctx(ds, table), DELETE)
    assert ds.calls == []
    ds, table = FakeDsData(), FakeTable(statuses=["PENDING"])
    with pytest.raises(rc.RunError, match="not ARMED"):
        rc.run(ctx(ds, table), DELETE)
    assert ds.calls == []


def test_deletion_failure_marks_the_run_aborted():
    ds, table = FakeDsData(fail_delete=True), FakeTable()
    with pytest.raises(rc.RunError, match="delete-user failed"):
        rc.run(ctx(ds, table), DELETE)
    (run_id,) = table.items
    assert table.items[run_id]["status"] == "ABORTED"


def test_deletion_without_identitystore_client_is_a_clear_error():
    bare = rc.Context(ds_data=FakeDsData(), table=FakeTable(), sleep=lambda s: None, now=lambda: NOW)
    with pytest.raises(rc.RunError, match="identitystore client"):
        rc.run(bare, DELETE)


def test_new_user_run_still_warns_about_cleanup_only_when_it_created_something(capsys):
    class FailingPut(FakeTable):
        def put_item(self, Item, **kw):
            raise client_error("ProvisionedThroughputExceededException")

    with pytest.raises(rc.RunError):
        rc.run(ctx(table=FailingPut()), VALID)
    assert "may need manual cleanup" in capsys.readouterr().err
    with pytest.raises(rc.RunError):
        rc.run(ctx(table=FailingPut()), DELETE)
    assert "may need manual cleanup" not in capsys.readouterr().err
