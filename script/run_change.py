"""Run one AD change for the AD -> IAM Identity Center sync latency investigation.

Usage:
    python run_change.py INPUT.json

The JSON file selects the scenario through "change_type" (currently: NEW_USER).
Credentials come from the environment (assumed-role variables already set in the shell);
the region is fixed to eu-west-1. See docs/harness-design.md (§3, §4, §7).

Flow for every change type:
    1. validate input (and the safety prefix check on sam_account_name)
    2. handler.setup()    - untimed preparation (NEW_USER: create the AD user)
    3. write the run record (PENDING) and wait for the poller to ARM it
    4. handler.execute()  - the timed AD change; T0 = AD server-side WhenChanged
    5. write T0 to the run record and exit (the poller records T1)

To add a scenario: subclass ChangeHandler and register it in HANDLERS.
"""

import json
import re
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

import boto3
from botocore.exceptions import ClientError

# --------------------------------------------------------------------------- #
# Configuration (edit before running)
# --------------------------------------------------------------------------- #
REGION = "eu-west-1"
DOMAIN = "DOMAIN"  # IDC usernames are <sam_account_name>@<DOMAIN>; copy the case exactly as in IDC
DIRECTORY_ID = "AD-DIRECTORY-ID"
IDENTITY_STORE_ID = "IDENTITY-STORE-ID"
SYNC_GROUP = "SYNC-GROUP"  # sAMAccountName of the AD group that is in the IDC sync scope
TABLE_NAME = "ad-idc-sync-runs"

PLACEHOLDERS = {"DOMAIN", "AD-DIRECTORY-ID", "IDENTITY-STORE-ID", "SYNC-GROUP"}

# --------------------------------------------------------------------------- #
# Constants from the design
# --------------------------------------------------------------------------- #
TEST_PREFIX = "test"  # safety: only objects whose sam_account_name starts with this are touched
SAM_MAX_LEN = 20  # AD limit for sAMAccountName
SUFFIX_DIGITS = 4
BASE_MAX_LEN = SAM_MAX_LEN - 1 - SUFFIX_DIGITS  # "_" + 4 digits -> 15
RUN_DEADLINE_HOURS = 4  # past the ~3 hr documented window for newly synced identities
ARM_POLL_SECONDS = 5
ARM_TIMEOUT_SECONDS = 180
T0_READ_ATTEMPTS = 6
T0_READ_INTERVAL_SECONDS = 2

ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SAM_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")


class RunError(Exception):
    """Expected failure; message is shown to the user."""

    run_id = None  # set by run() once the run has an ID


class BaselineRejected(RunError):
    """The poller marked the run INVALID_BASELINE; AD must not be changed."""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
@dataclass
class Context:
    """AWS clients and clock, injectable for tests."""

    ds_data: object
    table: object
    identitystore: object = None  # needed by DELETION (looks up the IDC user ID)
    sleep: Callable = time.sleep
    now: Callable = lambda: datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime(ISO_FORMAT)


def parse_when_changed(value):
    """AD WhenChanged, e.g. '20261110101842.0Z' (UTC, 1 s resolution) -> aware datetime."""
    return datetime.strptime(value.split(".")[0], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def read_group_when_changed(ctx, group_name):
    resp = ctx.ds_data.describe_group(
        DirectoryId=DIRECTORY_ID, SAMAccountName=group_name, OtherAttributes=["WhenChanged"]
    )
    attr = (resp.get("OtherAttributes") or {}).get("WhenChanged")
    if not attr or "S" not in attr:
        raise RunError(f"ds-data did not return WhenChanged for group {group_name}")
    return parse_when_changed(attr["S"])


def new_run_id(slug, now):
    return f"{slug}-{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"


def is_not_found(err):
    return err.response.get("Error", {}).get("Code") == "ResourceNotFoundException"


def find_idc_user_id(ctx, username):
    """IDC user ID for a userName (<sam_account_name>@<DOMAIN>), or None if it is not in the identity store."""
    if ctx.identitystore is None:
        raise RunError("no identitystore client in the context (use make_context())")
    try:
        resp = ctx.identitystore.get_user_id(
            IdentityStoreId=IDENTITY_STORE_ID,
            AlternateIdentifier={"UniqueAttribute": {"AttributePath": "userName", "AttributeValue": username}},
        )
    except ClientError as err:
        if is_not_found(err):
            return None
        raise RunError(f"identitystore get-user-id failed for {username}: {err}") from err
    return resp["UserId"]


def check_test_name(sam_account_name):
    if not sam_account_name.lower().startswith(TEST_PREFIX):
        raise RunError(
            f"sam_account_name '{sam_account_name}' must start with '{TEST_PREFIX}' "
            "(safety check: only test objects may be changed)"
        )


# --------------------------------------------------------------------------- #
# Change handlers
# --------------------------------------------------------------------------- #
class ChangeHandler:
    """One subclass per change_type."""

    change_type = ""
    scenario = ""  # value stored in the run record / by-scenario index
    slug = ""  # prefix of run_id
    required = ()
    optional = ()
    setup_changes_ad = False  # True if setup() leaves AD objects behind that need cleanup if the run fails

    def validate(self, params):
        """Return a cleaned copy of params, or raise RunError."""
        allowed = {"change_type", *self.required, *self.optional}
        unknown = set(params) - allowed
        if unknown:
            raise RunError(f"unknown field(s) for {self.change_type}: {sorted(unknown)}")
        for key in self.required:
            value = params.get(key)
            if not isinstance(value, str) or not value.strip():
                raise RunError(f"'{key}' is required for {self.change_type} and must be a non-empty string")
        return {k: v.strip() for k, v in params.items() if isinstance(v, str)}

    def setup(self, ctx, params, run_id):
        """Untimed preparation. Returns the resolved parameters used by the later steps."""
        raise NotImplementedError

    def record_fields(self, resolved):
        """The scenario-specific run record fields: target and change."""
        raise NotImplementedError

    def execute(self, ctx, resolved, client_token):
        """The timed AD change. Returns the T0 fields for the run record."""
        raise NotImplementedError


class NewUserHandler(ChangeHandler):
    """Scenario 4: create a new AD user (setup), then add it to the in-scope sync group (timed)."""

    change_type = "NEW_USER"
    scenario = "4_new_user"
    slug = "new-user"
    required = ("sam_account_name", "first_name", "last_name")
    optional = ("add_suffix",)
    setup_changes_ad = True

    def validate(self, params):
        p = super().validate(params)
        add_suffix = params.get("add_suffix", True)
        if not isinstance(add_suffix, bool):
            raise RunError("'add_suffix' must be true or false")
        p["add_suffix"] = add_suffix

        name = p["sam_account_name"]
        check_test_name(name)
        if not SAM_PATTERN.match(name):
            raise RunError("sam_account_name may only contain letters, digits and underscore")
        if add_suffix:
            if len(name) > BASE_MAX_LEN:
                raise RunError(
                    f"sam_account_name base '{name}' is {len(name)} characters; at most {BASE_MAX_LEN} "
                    f"allowed (a '_' + {SUFFIX_DIGITS}-digit suffix is appended, AD limit is {SAM_MAX_LEN})"
                )
        elif len(name) > SAM_MAX_LEN:
            raise RunError(
                f"sam_account_name '{name}' is {len(name)} characters; AD allows at most {SAM_MAX_LEN} "
                "(add_suffix is false, so the name is used exactly as given)"
            )
        return p

    @staticmethod
    def make_sam_account_name(base, randbelow=secrets.randbelow):
        return f"{base}_{randbelow(10 ** SUFFIX_DIGITS):0{SUFFIX_DIGITS}d}"

    def setup(self, ctx, params, run_id):
        # add_suffix=false: the caller (e.g. the repeat helper) supplies the complete final name.
        if params.get("add_suffix", True):
            sam = self.make_sam_account_name(params["sam_account_name"])
        else:
            sam = params["sam_account_name"]
        try:
            ctx.ds_data.create_user(
                DirectoryId=DIRECTORY_ID,
                SAMAccountName=sam,
                GivenName=params["first_name"],
                Surname=params["last_name"],
                ClientToken=f"{run_id}-setup",
            )
        except ClientError as err:
            raise RunError(f"ds-data create-user failed for {sam}: {err}") from err
        print(f"Created AD user {sam} (disabled, no password; this does not prevent sync)")
        return {**params, "final_sam_account_name": sam}

    def record_fields(self, resolved):
        sam = resolved["final_sam_account_name"]
        return {
            "target": {
                "type": "USER",
                "sam_account_name": sam,
                "idc_username": f"{sam}@{DOMAIN}",
            },
            "change": {
                "operation": "add-group-member",
                "group": SYNC_GROUP,
                "member": sam,
                "first_name": resolved["first_name"],
                "last_name": resolved["last_name"],
            },
        }

    def execute(self, ctx, resolved, client_token):
        sam = resolved["final_sam_account_name"]
        before = read_group_when_changed(ctx, SYNC_GROUP)
        local_call_time = ctx.now()
        try:
            ctx.ds_data.add_group_member(
                DirectoryId=DIRECTORY_ID,
                GroupName=SYNC_GROUP,
                MemberName=sam,
                ClientToken=client_token,
            )
        except ClientError as err:
            raise RunError(f"ds-data add-group-member failed: {err}") from err

        # T0 is accepted only if the group's WhenChanged moved past the pre-change read.
        for attempt in range(T0_READ_ATTEMPTS):
            after = read_group_when_changed(ctx, SYNC_GROUP)
            if after > before:
                return {
                    "t_ad_before": iso(before),
                    "t_ad": iso(after),
                    "t_ad_epoch": int(after.timestamp()),
                    "t_ad_source": f"ds-data describe-group {SYNC_GROUP} OtherAttributes.WhenChanged",
                    "local_t0_sanity": local_call_time.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                }
            if attempt < T0_READ_ATTEMPTS - 1:
                ctx.sleep(T0_READ_INTERVAL_SECONDS)
        raise RunError(
            f"{SYNC_GROUP} WhenChanged did not advance after add-group-member "
            f"(still {iso(before)}); T0 could not be established"
        )


class DeletionHandler(ChangeHandler):
    """Scenario 5: delete an existing, already synced test user from AD.

    AD keeps no WhenChanged for a deleted object, so T0 is the CloudTrail eventTime of the DeleteUser
    call. It appears minutes later, so this handler leaves t_ad empty; finalize_deletion_t0.py fills it
    in afterwards, matching the event by the run's client_token.
    """

    change_type = "DELETION"
    scenario = "5_deletion"
    slug = "deletion"
    required = ("sam_account_name",)

    def validate(self, params):
        p = super().validate(params)
        name = p["sam_account_name"]
        check_test_name(name)
        if not SAM_PATTERN.match(name):
            raise RunError("sam_account_name may only contain letters, digits and underscore")
        if len(name) > SAM_MAX_LEN:
            raise RunError(f"sam_account_name '{name}' is {len(name)} characters; AD allows at most {SAM_MAX_LEN}")
        return p

    def setup(self, ctx, params, run_id):
        sam = params["sam_account_name"]
        try:
            ctx.ds_data.describe_user(DirectoryId=DIRECTORY_ID, SAMAccountName=sam)
        except ClientError as err:
            if is_not_found(err):
                raise RunError(f"user {sam} does not exist in AD") from err
            raise RunError(f"ds-data describe-user failed for {sam}: {err}") from err
        user_id = find_idc_user_id(ctx, f"{sam}@{DOMAIN}")
        if user_id is None:
            raise RunError(
                f"user {sam}@{DOMAIN} is not in the IDC identity store yet; only users that have synced can be "
                "deleted for this measurement"
            )
        return {**params, "idc_user_id": user_id}

    def record_fields(self, resolved):
        sam = resolved["sam_account_name"]
        return {
            "target": {
                "type": "USER",
                "sam_account_name": sam,
                "idc_user_id": resolved["idc_user_id"],
                "idc_username": f"{sam}@{DOMAIN}",
            },
            "change": {"operation": "delete-user", "member": sam},
        }

    def execute(self, ctx, resolved, client_token):
        sam = resolved["sam_account_name"]
        local_call_time = ctx.now()
        try:
            ctx.ds_data.delete_user(DirectoryId=DIRECTORY_ID, SAMAccountName=sam, ClientToken=client_token)
        except ClientError as err:
            raise RunError(f"ds-data delete-user failed for {sam}: {err}") from err
        print(f"Deleted AD user {sam}")
        # No t_ad here: it comes from CloudTrail later (finalize_deletion_t0.py).
        return {
            "t_ad_source": "pending: CloudTrail DeleteUser eventTime (run finalize_deletion_t0.py)",
            "local_t0_sanity": local_call_time.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        }


HANDLERS = {h.change_type: h for h in (NewUserHandler(), DeletionHandler())}


# --------------------------------------------------------------------------- #
# Run record
# --------------------------------------------------------------------------- #
def build_record(handler, resolved, run_id, client_token, created):
    return {
        "run_id": run_id,
        "scenario": handler.scenario,
        "status": "PENDING",
        "created_at": iso(created),
        "deadline": iso(created + timedelta(hours=RUN_DEADLINE_HOURS)),
        "directory_id": DIRECTORY_ID,
        "identity_store_id": IDENTITY_STORE_ID,
        "client_token": client_token,
        **handler.record_fields(resolved),
    }


def put_record(ctx, record):
    try:
        ctx.table.put_item(Item=record, ConditionExpression="attribute_not_exists(run_id)")
    except ClientError as err:
        raise RunError(f"could not create run record {record['run_id']}: {err}") from err


def mark_aborted(ctx, run_id, message):
    """Best effort: flag the run so it is not mistaken for a timeout."""
    try:
        ctx.table.update_item(
            Key={"run_id": run_id},
            UpdateExpression="SET #s = :aborted, #e = :err",
            ConditionExpression="#s IN (:pending, :armed)",
            ExpressionAttributeNames={"#s": "status", "#e": "error"},
            ExpressionAttributeValues={
                ":aborted": "ABORTED",
                ":err": message[:1000],
                ":pending": "PENDING",
                ":armed": "ARMED",
            },
        )
    except ClientError as err:
        print(f"warning: could not mark run {run_id} ABORTED: {err}", file=sys.stderr)


def wait_for_armed(ctx, run_id):
    """Block until the poller arms the run. AD is never changed unless this returns."""
    waited = 0
    while True:
        item = ctx.table.get_item(Key={"run_id": run_id}, ConsistentRead=True).get("Item", {})
        status = item.get("status")
        if status == "ARMED":
            return
        if status == "INVALID_BASELINE":
            raise BaselineRejected(f"baseline rejected by the poller: {item.get('error', 'unknown reason')}")
        if status not in ("PENDING", None):
            raise RunError(f"unexpected run status while waiting to arm: {status}")
        if waited >= ARM_TIMEOUT_SECONDS:
            raise RunError(
                f"run was not ARMED within {ARM_TIMEOUT_SECONDS}s "
                "(is the poller deployed and its schedule ENABLED?)"
            )
        ctx.sleep(ARM_POLL_SECONDS)
        waited += ARM_POLL_SECONDS


def write_t0(ctx, run_id, t0_fields):
    names = {f"#{k}": k for k in t0_fields}
    values = {f":{k}": v for k, v in t0_fields.items()}
    expr = "SET " + ", ".join(f"#{k} = :{k}" for k in t0_fields)
    ctx.table.update_item(
        Key={"run_id": run_id},
        UpdateExpression=expr,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def load_input(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:  # utf-8-sig tolerates a Windows BOM
            data = json.load(fh)
    except OSError as err:
        raise RunError(f"cannot read input file: {err}") from err
    except json.JSONDecodeError as err:
        raise RunError(f"input file is not valid JSON: {err}") from err
    if not isinstance(data, dict):
        raise RunError("input JSON must be an object")
    return data


def select_handler(data):
    change_type = data.get("change_type")
    handler = HANDLERS.get(change_type)
    if handler is None:
        raise RunError(f"unsupported change_type {change_type!r}; supported: {sorted(HANDLERS)}")
    return handler


def run(ctx, data):
    """Perform one run. On failure the RunError carries `run_id` (None if it failed before one existed)."""
    handler = select_handler(data)
    params = handler.validate(data)

    now = ctx.now()
    run_id = new_run_id(handler.slug, now)
    try:
        return _run(ctx, handler, params, run_id, now)
    except RunError as err:
        err.run_id = run_id
        raise


def _run(ctx, handler, params, run_id, now):
    client_token = f"{run_id}-change"

    resolved = handler.setup(ctx, params, run_id)
    record = build_record(handler, resolved, run_id, client_token, now)
    try:
        put_record(ctx, record)
    except RunError:
        if handler.setup_changes_ad:
            print(f"warning: setup already happened but the run record failed; "
                  f"AD object(s) may need manual cleanup: {record['target']}", file=sys.stderr)
        raise
    print(f"Run {run_id} created (PENDING); waiting for the poller to arm it...")

    try:
        wait_for_armed(ctx, run_id)
    except BaselineRejected:
        raise  # the poller already set INVALID_BASELINE; leave that status untouched
    except RunError as err:
        mark_aborted(ctx, run_id, str(err))
        raise
    print("Run ARMED; making the timed AD change...")

    try:
        t0 = handler.execute(ctx, resolved, client_token)
        write_t0(ctx, run_id, t0)
    except (RunError, ClientError) as err:
        mark_aborted(ctx, run_id, str(err))
        raise RunError(str(err)) from err

    if "t_ad" in t0:
        print(f"Done. T0 (AD WhenChanged) = {t0['t_ad']}")
    else:
        print("Done. T0 is not known yet: it is taken from CloudTrail later (finalize_deletion_t0.py).")
    print(f"  run_id            : {run_id}")
    print(f"  target            : {record['target']}")
    print("The poller will record T1 when the change appears in IAM Identity Center.")
    return run_id


def check_configuration():
    values = {"DOMAIN": DOMAIN, "AD-DIRECTORY-ID": DIRECTORY_ID,
              "IDENTITY-STORE-ID": IDENTITY_STORE_ID, "SYNC-GROUP": SYNC_GROUP}
    missing = [name for name, value in values.items() if value in PLACEHOLDERS]
    if missing:
        raise RunError(f"set the constants at the top of the script first (still placeholders: {missing})")


def make_context(session=None):
    """AWS clients for one or more runs. `session` defaults to the standard credential chain."""
    session = session or boto3.Session(region_name=REGION)
    return Context(
        ds_data=session.client("ds-data", region_name=REGION),
        table=session.resource("dynamodb", region_name=REGION).Table(TABLE_NAME),
        identitystore=session.client("identitystore", region_name=REGION),
    )


def main(argv):
    if len(argv) != 2:
        print(f"usage: python {argv[0]} INPUT.json", file=sys.stderr)
        return 2
    try:
        check_configuration()
        data = load_input(argv[1])
        run(make_context(), data)
        return 0
    except RunError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
