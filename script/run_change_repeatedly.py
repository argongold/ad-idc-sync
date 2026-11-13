"""Run the NEW_USER change repeatedly to collect many latency samples.

Usage (Windows cmd, after setting the management-account keys from the portal):
    python run_change_repeatedly.py [--runs 60] [--interval-minutes 6] [--jitter-minutes 2]
                                    [--base-name test1_user1] [--max-hours 7]

What it does
    * takes the management-account keys from the environment (AWS_ACCESS_KEY_ID,
      AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN), or asks you to paste them;
    * assumes MEMBER_ROLE_ARN itself and renews that role session before it runs low;
    * calls run_change.run() in-process once per iteration, spaced start-to-start by
      the interval plus a random jitter (so runs sample the sync cycle at varied phases);
    * when the management keys expire it pauses and asks you to paste fresh ones
      (the portal's "Access keys" lines) into this same window, then carries on;
    * writes one CSV row per run and stops after too many consecutive failures.

Keys are never written to disk or printed.
"""

import argparse
import csv
import ctypes
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_change as rc  # noqa: E402

# --------------------------------------------------------------------------- #
# Configuration (edit before running)
# --------------------------------------------------------------------------- #
MEMBER_ROLE_ARN = "arn:aws:iam::ACCOUNT-ID:role/OrganizationAccountAccessRole"
ROLE_SESSION_NAME = "ad-idc-sync-repeat"

ASSUME_DURATION_SECONDS = 3600  # AWS limit for a chained role session
RENEW_WHEN_REMAINING_SECONDS = 15 * 60  # a run takes a few minutes; keep a wide margin
KEY_NAMES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
EXPIRED_CODES = {
    "ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId",
    "UnrecognizedClientException", "RequestExpired", "InvalidToken",
}
CSV_COLUMNS = [
    "index", "planned_start", "actual_start", "late_seconds", "outcome", "run_id",
    "sam_account_name", "idc_username", "t_ad", "duration_seconds", "error",
]
ISO = "%Y-%m-%dT%H:%M:%SZ"


class CredentialsExpired(Exception):
    """The management-account keys were rejected as expired or invalid."""


# --------------------------------------------------------------------------- #
# Credentials
# --------------------------------------------------------------------------- #
_KEY_LINE = re.compile(
    r"^\s*(?:set\s+|export\s+|\$env:)?(" + "|".join(KEY_NAMES) + r")\s*=\s*\"?(.*?)\"?\s*$",
    re.IGNORECASE,
)


def parse_key_line(line):
    """Return (NAME, value) for a pasted credential line in any of the portal's formats, else None."""
    match = _KEY_LINE.match(line.strip())
    if not match or not match.group(2):
        return None
    return match.group(1).upper(), match.group(2)


def collect_keys(read_line, say=print):
    """Read pasted lines until all three keys are present. 'q' (or EOF) aborts the whole run."""
    keys = {}
    while len(keys) < len(KEY_NAMES):
        try:
            line = read_line()
        except EOFError:
            raise KeyboardInterrupt from None
        if line.strip().lower() == "q":
            raise KeyboardInterrupt
        parsed = parse_key_line(line)
        if parsed:
            keys[parsed[0]] = parsed[1]
            missing = [k for k in KEY_NAMES if k not in keys]
            if missing:
                say(f"  got {parsed[0]}; still waiting for: {', '.join(missing)}")
    return keys


def keys_from_env(environ=os.environ):
    keys = {k: environ.get(k) for k in KEY_NAMES}
    return keys if all(keys.values()) else None


def is_expired_error(err):
    return isinstance(err, ClientError) and err.response.get("Error", {}).get("Code") in EXPIRED_CODES


class CredentialManager:
    """Holds the management keys and keeps a fresh member-account role session."""

    def __init__(self, role_arn, region, session_factory=boto3.Session, now=None):
        self.role_arn = role_arn
        self.region = region
        self._session_factory = session_factory
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._mgmt = None
        self._member = None  # (boto3 session, expiry)

    def set_management_keys(self, keys):
        self._mgmt = dict(keys)
        self._member = None

    def _mgmt_session(self):
        return self._session_factory(
            aws_access_key_id=self._mgmt["AWS_ACCESS_KEY_ID"],
            aws_secret_access_key=self._mgmt["AWS_SECRET_ACCESS_KEY"],
            aws_session_token=self._mgmt["AWS_SESSION_TOKEN"],
            region_name=self.region,
        )

    def member_session(self):
        """A session for the member-account role, renewed when it has little time left."""
        if self._mgmt is None:
            raise CredentialsExpired("no management keys set")
        if self._member is not None:
            remaining = (self._member[1] - self._now()).total_seconds()
            if remaining > RENEW_WHEN_REMAINING_SECONDS:
                return self._member[0]
        try:
            resp = self._mgmt_session().client("sts").assume_role(
                RoleArn=self.role_arn,
                RoleSessionName=ROLE_SESSION_NAME,
                DurationSeconds=ASSUME_DURATION_SECONDS,
            )
        except ClientError as err:
            if is_expired_error(err):
                raise CredentialsExpired(str(err)) from err
            raise
        creds = resp["Credentials"]
        session = self._session_factory(
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
            region_name=self.region,
        )
        self._member = (session, creds["Expiration"])
        return session


def bell():
    sys.stdout.write("\a")
    sys.stdout.flush()


def prompt_for_keys(reason, read_line=input, say=print):
    bell()
    say("")
    say(f"*** {reason}")
    say("Press the portal's 'Access keys' button for the management account, copy the")
    say("three Windows lines (set AWS_ACCESS_KEY_ID=... etc.) and paste them here.")
    say("Enter 'q' to stop the run.")
    return collect_keys(read_line, say)


# --------------------------------------------------------------------------- #
# Scheduling and logging
# --------------------------------------------------------------------------- #
@dataclass
class Settings:
    runs: int = 60
    interval_minutes: float = 6.0
    jitter_minutes: float = 2.0
    base_name: str = "test1_user1"
    first_name: str = "Test"
    max_hours: float = 0.0  # 0 = no limit
    max_consecutive_failures: int = 3
    log_path: str = ""


def next_interval_seconds(settings, rng):
    """Interval with jitter, never below one minute."""
    jitter = rng.uniform(-settings.jitter_minutes, settings.jitter_minutes)
    return max(60.0, (settings.interval_minutes + jitter) * 60.0)


def build_input(settings, index):
    return {
        "change_type": "NEW_USER",
        "sam_account_name": settings.base_name,
        "first_name": settings.first_name,
        "last_name": f"Run{index:03d}",
    }


def utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(ISO)


def describe_run(ctx, run_id):
    """sam_account_name / idc_username / t_ad from the run record, if it exists."""
    if not run_id:
        return {}
    try:
        item = ctx.table.get_item(Key={"run_id": run_id}, ConsistentRead=True).get("Item") or {}
    except Exception:  # logging detail only; never fail a run because of it
        return {}
    target = item.get("target") or {}
    return {
        "sam_account_name": target.get("sam_account_name", ""),
        "idc_username": target.get("idc_username", ""),
        "t_ad": item.get("t_ad", ""),
    }


def run_loop(settings, get_context, refresh_keys, writer, clock=time.time, sleep=time.sleep, rng=random):
    """The repeat loop. Returns a summary dict. `get_context` may raise CredentialsExpired."""
    started = clock()
    deadline = started + settings.max_hours * 3600 if settings.max_hours else None
    summary = {"ok": 0, "failed": 0, "completed": 0}
    consecutive_failures = 0
    next_start = started

    for index in range(1, settings.runs + 1):
        if deadline and next_start > deadline:
            print(f"Stopping: the next start would be past the {settings.max_hours} h limit.")
            break

        while clock() < next_start:  # wait in short slices so Ctrl+C stays responsive
            sleep(min(1.0, next_start - clock()))

        planned = next_start
        ctx, context_error = None, None
        while True:  # renew credentials; pause for fresh keys if the management keys expired
            try:
                ctx = get_context()
                break
            except CredentialsExpired as err:
                print(f"credentials rejected: {err}")
                refresh_keys("The management-account keys have expired.")
            except Exception as err:  # noqa: BLE001 - e.g. AccessDenied on assume-role
                context_error = f"could not get credentials: {type(err).__name__}: {err}"[:500]
                break

        actual = clock()
        row = {
            "index": index, "planned_start": utc(planned), "actual_start": utc(actual),
            "late_seconds": max(0, int(actual - planned)),
        }
        print(f"[{index}/{settings.runs}] starting at {row['actual_start']} (late {row['late_seconds']} s)")

        run_id = None
        try:
            if context_error:
                raise rc.RunError(context_error)
            run_id = rc.run(ctx, build_input(settings, index))
            row.update(outcome="OK")
            summary["ok"] += 1
            consecutive_failures = 0
        except rc.RunError as err:
            run_id = err.run_id
            row.update(outcome="FAILED", error=str(err)[:500])
            summary["failed"] += 1
            consecutive_failures += 1
            print(f"  run failed: {err}", file=sys.stderr)
        except Exception as err:  # noqa: BLE001 - keep the loop alive, record, and count it
            row.update(outcome="FAILED", error=f"{type(err).__name__}: {err}"[:500])
            summary["failed"] += 1
            consecutive_failures += 1
            print(f"  unexpected error: {type(err).__name__}: {err}", file=sys.stderr)

        finished = clock()
        row.update(run_id=run_id or "", duration_seconds=int(finished - actual),
                   **(describe_run(ctx, run_id) if ctx else {}))
        writer(row)
        summary["completed"] += 1

        if consecutive_failures >= settings.max_consecutive_failures:
            print(f"Stopping: {consecutive_failures} consecutive failures.", file=sys.stderr)
            summary["stopped_early"] = True
            break

        # Start-to-start spacing measured from this run's actual start. If the run (or a key
        # refresh) overran the interval, the next run starts immediately and is reported late;
        # because spacing restarts from the actual start, there is never a burst of catch-up runs.
        next_start = actual + next_interval_seconds(settings, rng)

    return summary


# --------------------------------------------------------------------------- #
# Windows: keep the machine awake while running
# --------------------------------------------------------------------------- #
def keep_awake(enable):
    if sys.platform != "win32":
        return
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    ctypes.windll.kernel32.SetThreadExecutionState(
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED if enable else ES_CONTINUOUS
    )


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def parse_args(argv):
    p = argparse.ArgumentParser(description="Run NEW_USER changes repeatedly.")
    p.add_argument("--runs", type=int, default=60)
    p.add_argument("--interval-minutes", type=float, default=6.0, help="start-to-start spacing")
    p.add_argument("--jitter-minutes", type=float, default=2.0, help="random +/- added to each interval")
    p.add_argument("--base-name", default="test1_user1", help="sam_account_name base (the script adds _NNNNNN)")
    p.add_argument("--first-name", default="Test")
    p.add_argument("--max-hours", type=float, default=0.0, help="do not start runs after this many hours (0 = no limit)")
    p.add_argument("--max-consecutive-failures", type=int, default=3)
    p.add_argument("--log", default="", help="CSV path (default repeat_runs_<UTC time>.csv)")
    args = p.parse_args(argv)
    if args.runs < 1:
        p.error("--runs must be at least 1")
    if args.interval_minutes < 1 or args.jitter_minutes < 0 or args.jitter_minutes >= args.interval_minutes:
        p.error("need --interval-minutes >= 1 and 0 <= --jitter-minutes < --interval-minutes")
    return Settings(
        runs=args.runs, interval_minutes=args.interval_minutes, jitter_minutes=args.jitter_minutes,
        base_name=args.base_name, first_name=args.first_name, max_hours=args.max_hours,
        max_consecutive_failures=args.max_consecutive_failures,
        log_path=args.log or f"repeat_runs_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.csv",
    )


def check_helper_configuration():
    rc.check_configuration()
    if "ACCOUNT-ID" in MEMBER_ROLE_ARN:
        raise rc.RunError("set MEMBER_ROLE_ARN at the top of run_change_repeatedly.py (still a placeholder)")


def main(argv):
    try:
        settings = parse_args(argv)
        check_helper_configuration()
        rc.NewUserHandler().validate(build_input(settings, 1))  # fail fast on a bad base name
    except rc.RunError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1

    manager = CredentialManager(MEMBER_ROLE_ARN, rc.REGION)

    def refresh(reason):
        manager.set_management_keys(prompt_for_keys(reason))
        print("keys received; continuing.")

    try:
        keys = keys_from_env()
        if keys:
            manager.set_management_keys(keys)
        else:
            refresh("No management-account keys found in the environment.")

        def get_context():
            return rc.make_context(manager.member_session())

        # Prove both layers work before the schedule starts.
        while True:
            try:
                ident = manager.member_session().client("sts").get_caller_identity()
                print(f"Using {ident['Arn']}")
                break
            except CredentialsExpired as err:
                print(f"credentials rejected: {err}")
                refresh("The management-account keys were rejected.")
            except ClientError as err:
                print(f"error: could not use the member role: {err}", file=sys.stderr)
                return 1

        total = settings.runs * settings.interval_minutes / 60
        print(f"{settings.runs} runs, about every {settings.interval_minutes:g} min "
              f"(+/- {settings.jitter_minutes:g}); roughly {total:.1f} h. CSV: {settings.log_path}")
        print("Keep this window open. The poller schedule must stay ENABLED until every run is OBSERVED or TIMEOUT.")

        keep_awake(True)
        with open(settings.log_path, "w", newline="", encoding="utf-8") as fh:
            csv_writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
            csv_writer.writeheader()

            def write_row(row):
                csv_writer.writerow({c: row.get(c, "") for c in CSV_COLUMNS})
                fh.flush()

            summary = run_loop(settings, get_context, refresh, write_row)
        print(f"Finished: {summary}")
        return 1 if summary.get("stopped_early") else 0
    except KeyboardInterrupt:
        print("\nStopped by user. A run that was in progress may be left PENDING/ARMED in the table.")
        return 130
    finally:
        keep_awake(False)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
