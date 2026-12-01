# Test Harness Design

> Companion to the main [README](../README.md) (§5 Methodology, §6 Testing Strategy), [`t0-design-options.md`](t0-design-options.md) and [`t1-polling-design-options.md`](t1-polling-design-options.md).
> **Status:** design agreed 2026-11-10. AWS-side stack in `product.template.yaml` / `src/`; run script in `script/run_change.py` (NEW_USER implemented, other change types to follow).

## 1. Summary

The harness measures, per run, how long a single AD change takes to appear in the IAM Identity Center (IDC) identity store.

- A **standalone Python/boto3 script** (run from a workstation with short-lived assumed-role credentials) makes the AD change via the `ds-data` API and records the AD-side commit time (**T0**).
- A **Service Catalog product** deploys every AWS-side resource: the DynamoDB run table, a scheduled **poller Lambda** that detects **T1** by polling the identity store, an **EventBridge-triggered recorder Lambda** that captures a push-based T1 for corroboration, and their IAM roles.
- **DynamoDB is the shared record.** The script, the poller and the recorder each write their own fields to one item per run.

Why this split: assumed-role credentials last about an hour, but an observation can take 3+ hours. Polling therefore runs in AWS (no credentials to expire, no dependency on a laptop staying awake), and the script only needs credentials for the few minutes it takes to arm a run and make the change.

```
 workstation (short-lived creds)                      AWS (Service Catalog product, eu-west-1)
┌──────────────────────────────┐   1 PutItem        ┌──────────────────────────────────────────┐
│ standalone script            │ ─────────────────▶ │ DynamoDB run table  (run_id = PK)        │
│  - create run record         │   2 wait ARMED     │   ▲ ▲ ▲                                  │
│  - wait for ARMED            │ ◀───── GetItem ─── │   │ │ └─ recorder Lambda (T1_event)    │
│  - ds-data change  ─────────────▶ AWS Managed AD  │   │ └─── poller Lambda (baseline, T1_poll)│
│  - read T0, write to record  │                    │   │        ▲ every 1 min (EventBridge    │
└──────────────────────────────┘                    │   │        │ Scheduler / rate rule)      │
                                                    │   └ aws.identitystore events (default bus)│
                                                    └──────────────────────────────────────────┘
```

## 2. Components

| Component | Where it runs | Responsibility |
|-----------|---------------|----------------|
| **Run script** (standalone, Python/boto3) | Workstation, assumed role | Create the run record; wait for the poller to arm it; make the `ds-data` change; read the AD-side timestamp (T0) and write it to the record; exit. |
| **Poller Lambda** | AWS, invoked every 1 minute | Arm `PENDING` runs (capture + validate baseline); for `ARMED` runs, check the identity store and record T1 (or timeout). |
| **Recorder Lambda** | AWS, triggered by EventBridge rule on `aws.identitystore` | Write `t1_event` and the request ID to the matching run record (corroboration only). Idempotent. |
| **DynamoDB table** | AWS | One item per run; single source of truth for raw timestamps and derived values. |
| **Analysis** (later) | Anywhere | Query runs per scenario, compute min / median / p95 / max, time-into-cycle, event-vs-poll gap, fill in deferred T0 values (see §6). |

Everything in AWS is delivered by **one Service Catalog product** (see §9). The script is **not** part of that product.

## 3. Run lifecycle

States: `PENDING` → `ARMED` → one of `OBSERVED` | `TIMEOUT` | `INVALID_BASELINE` | `ABORTED`.

1. **Create.** The script writes the run record with `status = PENDING` (conditional put on `attribute_not_exists(run_id)`).
2. **Arm.** On its next 1-minute tick the poller finds the `PENDING` run, captures the **baseline** from the identity store, validates it against the scenario's precondition, and in one `UpdateItem` (conditional on `status = PENDING`) stores the baseline and sets `status = ARMED`. If the precondition fails the status becomes `INVALID_BASELINE` and the script must not change AD.
3. **Wait for arming.** The script loops on `GetItem` (`ConsistentRead=True`, every 5–10 s, bounded at ~3 minutes) until `status == ARMED`. If the loop times out, or the status is `INVALID_BASELINE`, the script stops **without changing AD**.
4. **Change.** The script reads the target's `WhenChanged` (`t_ad_before`), performs the `ds-data` operation for the scenario, then reads `WhenChanged` again and accepts it as T0 only if it is later than `t_ad_before` (brief retry if the read is stale). It writes `t_ad` / `t_ad_source` to the record. If the `ds-data` call fails, or T0 cannot be established, it sets `status = ABORTED` with an `error` message so the run is not mistaken for a timeout. The script then exits.
5. **Observe.** Each tick the poller checks the scenario's predicate against the baseline. On first match it records `t1_poll` (conditional on `status = ARMED`) and computes derived fields. If `now > deadline` it records `TIMEOUT`.
6. **Corroborate.** Independently, the recorder Lambda writes `t1_event` when IDC emits the matching `aws.identitystore` event.

**Why a baseline.** It is the pre-change state of the object in the identity store, captured by the poller when arming. It (a) validates the starting state — a "remove" or "delete" run must start with the object present, otherwise a failed lookup would read as an instant, bogus T1 — and (b) lets the poller report T1 only when the state differs from the baseline in the expected way, so leftovers from earlier runs cannot be mistaken for this run's change.

## 4. DynamoDB run record

### 4.1 Keys and indexes

- **Table key:** partition key `run_id` only (no sort key — each run has exactly one scenario, so a composite key adds nothing and forces every caller to carry the scenario).
- **GSI `by-scenario`:** partition key `scenario`, sort key `created_at`. One `Query` returns all runs of a scenario in time order, which is what the §7 results table needs.
- **Active-run lookup:** a filtered `Scan` for `PENDING`/`ARMED` each tick is adequate at this scale (tens to a few hundred items). A sparse GSI keyed on an `active` attribute (removed on completion) is an optional refinement.
- **Event matching:** the recorder finds its run by target object ID (e.g. `idc_user_id`) among active runs, since an EventBridge event carries object IDs and a request ID but no run ID.

### 4.2 `run_id` format

`<scenario-slug>-<UTC yyyymmddThhmmssZ>-<4 random hex chars>`, e.g. `attr-change-20261110T101500Z-a3f9`. The random suffix replaces a manual counter and keeps IDs unique even across machines; the conditional put guarantees it.

### 4.3 Fields

| Field | Written by | Notes |
|-------|-----------|-------|
| `run_id`, `scenario`, `created_at`, `deadline` | script | `deadline` ≈ `created_at` + 4 hr (past the ~3 hr new-identity window) |
| `directory_id`, `identity_store_id` | script | |
| `target` | script | AD name (`sam_account_name`), IDC object IDs (`idc_user_id` / `idc_group_id`) |
| `change` | script | Attribute name + unique **sentinel** value, or group/membership details |
| `status` | script (`PENDING`, `ABORTED`), poller (`ARMED`, `OBSERVED`, `TIMEOUT`, `INVALID_BASELINE`) | |
| `baseline` | poller | Shape depends on scenario (§7); includes `captured_at` |
| `t_ad_before` | script | `WhenChanged` read immediately before the change; T0 is accepted only if later than this |
| `client_token` | script | Unique idempotency token sent with the timed `ds-data` call; lets CloudTrail events be matched to the run (see §6.3) |
| `t_ad`, `t_ad_epoch`, `t_ad_source` | script (or analysis for deletions) | **This is T0.** Server-side AD time, parsed from `YYYYMMDDHHMMSS.0Z` (UTC, 1 s resolution); source recorded |
| `error` | script, poller | Reason text when status is `ABORTED` or `INVALID_BASELINE` |
| `local_t0_sanity` | script | Workstation clock at call time. **Cross-check only**, never used in results |
| `last_negative_poll_epoch` | poller | Updated each tick that did **not** see the change |
| `t1_poll`, `t1_poll_epoch`, `t1_poll_value_seen`, `poll_count` | poller | First tick that saw the change |
| `t1_lower_bound_epoch` | poller | `last_negative_poll_epoch` at the moment of observation |
| `idc_share_sec` | poller | `t1_poll_epoch − t_ad_epoch` (upper bound); omitted if `t_ad_epoch` absent |
| `idc_share_lower_sec` | poller | `t1_lower_bound_epoch − t_ad_epoch` |
| `t1_event`, `t1_event_request_id`, `idc_share_event_sec` | recorder | `t1_event` is the event's change-time field, **not** Lambda receive time |

Rules: each component writes only its own fields, so writers never overwrite each other; arithmetic is done in code (DynamoDB expressions cannot do date math); raw timestamps are the source of truth and **derived fields are conveniences** the analysis can recompute.

### 4.4 Example (scenario 1, attribute change)

Armed, before the AD change:

```json
{
  "run_id": "attr-change-20261110T101500Z-a3f9",
  "scenario": "1_attribute_change",
  "status": "ARMED",
  "directory_id": "d-1234567890",
  "identity_store_id": "d-1234567890",
  "target": {
    "type": "USER",
    "sam_account_name": "idc-test-user01",
    "idc_user_id": "94482488-3041-7026-1234-abcdef012345"
  },
  "change": { "attribute": "title", "new_value_sentinel": "t0-20261110T101500Z-a3f9" },
  "baseline": { "captured_at": "2026-11-10T10:16:03Z", "object_exists": true, "title": "QA Engineer" },
  "created_at": "2026-11-10T10:15:00Z",
  "deadline": "2026-11-10T14:15:00Z"
}
```

After observation (fields added; values are illustrative, not measurements):

```json
{
  "status": "OBSERVED",
  "t_ad_before": "2026-11-10T09:02:11Z",
  "t_ad": "2026-11-10T10:18:42Z", "t_ad_epoch": 1794305922,
  "t_ad_source": "ds-data describe-user OtherAttributes.WhenChanged",
  "local_t0_sanity": "2026-11-10T10:18:41.8Z",
  "last_negative_poll_epoch": 1794308587,
  "t1_poll": "2026-11-10T11:04:07Z", "t1_poll_epoch": 1794308647,
  "t1_poll_value_seen": "t0-20261110T101500Z-a3f9",
  "t1_lower_bound_epoch": 1794308587,
  "poll_count": 46,
  "idc_share_sec": 2725, "idc_share_lower_sec": 2665,
  "t1_event": "2026-11-10T11:03:31Z",
  "t1_event_request_id": "a1b2c3d4-0000-1111-2222-333344445555",
  "idc_share_event_sec": 2689
}
```

## 5. Time semantics

- **T0** is the AD-side server timestamp of the change (`WhenChanged`, with per-scenario exceptions in §7). The workstation clock is **not** used for results; `local_t0_sanity` exists only to flag gross discrepancies.
- **T1** is the first time the change is visible in the identity store via `identitystore` APIs (`t1_poll`). `t1_event` is a second, push-based observation.
- **Latency** = `T1 − T0`. Because T0 is the AD-side time, this *is* the IDC share; there is no separate T_ad.
- **Measurement error.** With 1-minute polling the true T1 lies in (`t1_lower_bound`, `t1_poll`], so the error is at most ~60 s — under 3% of the shortest documented window (30 min). Both bounds are stored so results do not overstate precision.
- **Polling interval: 1 minute** (accepted for this investigation).

## 6. Components in detail

### 6.1 Poller Lambda (scheduled, stateless)

Triggered every minute by EventBridge Scheduler (or an equivalent rate rule). Each invocation scans active runs and, per run: arms (`PENDING`), evaluates the predicate (`ARMED`), or times out. All writes are conditional on the expected prior status so duplicate or overlapping ticks are harmless. The schedule can be disabled between experiments to avoid idle invocations. Optional two-consecutive-read confirmation before locking T1 is deferred (it would add one tick of latency).

Sub-minute polling, if ever needed, would call for a Step Functions loop instead; not required now.

### 6.2 Recorder Lambda (event-driven)

Receives events from a rule on the default bus with source `aws.identitystore` **and** the documented `detail-type` values (`User|Group Created/Updated/Deleted`, `GroupMembership Created/Deleted`; exact capitalisation and spacing). The `detail-type` filter is required because CloudTrail also delivers Identity Store API calls to EventBridge under the same source. Delivery is at-least-once, unordered and not time-guaranteed (per AWS), so the Lambda is idempotent, uses the event's top-level `time` (whole seconds) as the change time, takes the request ID from `detail["request-id"]`, and writes only the `t1_event*` fields. Events carry no attribute values and no username, so the poller (not the recorder) remains the authority on *what* changed.

Matching a run: exact `detail-type` per scenario (1 `User Updated`; 2 `GroupMembership Created`; 3 `GroupMembership Deleted`; 4 `User Created`; 5 `User Deleted`/`Group Deleted`) plus the target IDs in `detail` (`user.id`, `member.user.id`, `group.id`). Scenario 4 has no IDs up front, so the recorder calls `identitystore:DescribeUser` on `detail.user.id` and compares `UserName` with the run's `idc_username`. Events older than the run's `created_at` and events for another identity store are ignored. **Observed 2026-11-12 (scenario 4):** no event arrived when an AD-synced new user appeared in IDC (rule verified: correct pattern, enabled, created before the change, control event delivered). Treat `t1_event` as best-effort and expect it empty for AD-synced changes; `t1_poll` is the only T1 source. Details in [`t1-polling-design-options.md`](t1-polling-design-options.md).

Source: [IAM Identity Center event notifications](https://docs.aws.amazon.com/singlesignon/latest/userguide/event-notifications.html), [Set up event notifications](https://docs.aws.amazon.com/singlesignon/latest/userguide/setup-event-notifications.html). See [`t1-polling-design-options.md`](t1-polling-design-options.md).

### 6.3 Deferred T0 (deletions)

A deleted object has no `WhenChanged`. For scenario 5, T0 is the CloudTrail `eventTime` of the `ds-data` `DeleteUser`/`DeleteGroup` call, which can take minutes to become available. The script therefore leaves `t_ad` empty for that scenario and the analysis step (or an optional finalize step) fills it in; the poller skips the derived fields while `t_ad_epoch` is absent.

**Verified (2026-11-10):** the event is retrievable with `aws cloudtrail lookup-events --lookup-attributes AttributeKey=EventName,AttributeValue=DeleteUser` and shows `eventSource = ds.amazonaws.com` (not a separate `ds-data` source), `eventName = DeleteUser`, and an ISO 8601 UTC `eventTime` with 1-second resolution. Because `ds.amazonaws.com` is shared with the Directory Service control-plane API, the lookup filters on event name and matches the run by `requestParameters.sAMAccountName`.

**Implemented in `script/finalize_deletion_t0.py`** (see §14). **Matching events to runs (the client-token match is not yet verified against a real event; the script falls back to sAMAccountName plus call time):** the script sends a unique `--client-token` (1–128 characters, e.g. `<run_id>-change`) with the timed `ds-data` call and stores it in the run record as `client_token`. CloudTrail's example log entries show `clientToken` inside `requestParameters`, so the analysis can match the event to the run exactly rather than by username and time window. Note that a client token is idempotent for 8 hours: reusing a token with changed parameters returns `ConflictException`, so tokens must be unique per call.

The CloudTrail time is the service-side time of the API call, not the AD commit, so it carries a small additional offset compared with `WhenChanged`; this is negligible against 30-minute-plus windows but is recorded via `t_ad_source`.

## 7. Scenarios: baseline, change, T0 source, T1 predicate

| # | Scenario | Baseline (poller) | `ds-data` operation | T0 source | T1 predicate (poller) |
|---|----------|-------------------|---------------------|-----------|------------------------|
| 1 | Attribute change | user exists; current attribute value | `update-user` (e.g. `title` via OtherAttributes) | user `WhenChanged` | attribute equals new sentinel |
| 2 | Group add | user exists; **not** a member | `add-group-member` | group `WhenChanged` ¹ | membership present |
| 3 | Group remove | user exists; **is** a member | `remove-group-member` | group `WhenChanged` ¹ | membership absent |
| 4 | New user into scope | user does **not** exist in identity store | setup: `create-user`; timed change: `add-group-member` into the **existing in-scope sync group** ² | **sync group's** `WhenChanged` after the add | user resolvable by username |
| 5 | Deletion | user exists | `delete-user` / `delete-group` | CloudTrail `eventTime` (deferred) | object not found |

¹ **Confirmed** against the real directory for both add and remove: the group's `WhenChanged` advances after `add-group-member` and after `remove-group-member`.

² **Scenario 4 definition (decided 2026-11-10):** a new AD user placed into an AD group that is **already in the IDC sync scope**. The user is created through `ds-data` as a setup step *before* the run record is written; creating a user outside the sync scope has no effect on IDC, so it is not the timed event. The timed change is the `add-group-member` into the in-scope sync group, which is when the user becomes eligible for sync — hence T0 is read from that group's `WhenChanged` (read before and after, as for scenarios 2 and 3). Each run needs a unique username. The existing in-scope sync group was confirmed (2026-11-10) to accept `ds-data` member additions, so it sits in an OU the script can write to. Which sync path a new member of an in-scope group follows (the ~3 hr creation cadence or the hourly update cycle) is not stated in the AWS docs for this case and is something the measurement will reveal.

Attribute scenarios must use an attribute in IDC's *Attributes for access control* subset, or it will never sync (README §4).

**Directory Service Data constraint:** `ds-data` writes apply only to objects in your OU, and membership changes only to groups in your OU or the AWS Delegated Groups OU. Test users and groups must therefore be created through `ds-data` (or placed in the writable OU); changing membership of a group elsewhere fails with `AccessDeniedException ... Reason DIRECTORY_AUTH`. Details in [`t0-design-options.md`](t0-design-options.md).

## 8. Credentials and permissions

- **Script:** short-lived assumed-role credentials, needed for only the arm-wait plus the change (a few minutes), so the one-hour limit no longer constrains observation time. Permissions: `ds-data` read **and write** actions on the test directory (`DescribeUser`, `DescribeGroup`, `CreateUser`, `UpdateUser`, `DeleteUser`, `CreateGroup`, `DeleteGroup`, `AddGroupMember`, `RemoveGroupMember` — read access alone is not enough), DynamoDB `PutItem`/`GetItem`/`UpdateItem` on the run table.
- **Poller Lambda role:** DynamoDB read/update on the run table; read-only `identitystore` actions on the identity store; CloudWatch Logs.
- **Recorder Lambda role:** DynamoDB scan/update on the run table; `identitystore:DescribeUser` (scenario 4 username lookup); CloudWatch Logs.
- Least privilege throughout; role and policy definitions ship in the Service Catalog product. Tokens and credentials are never written to the run record or logs.
- Region: **eu-west-1** (where IDC is enabled, so the identity-store events arrive on that Region's default bus).

## 9. Service Catalog product

One product provisions all AWS-side resources:

- DynamoDB table with the `by-scenario` GSI (on-demand capacity)
- Poller Lambda + 1-minute schedule
- Recorder Lambda + EventBridge rule (`source = aws.identitystore`, default bus)
- IAM roles/policies and CloudWatch log groups

Proposed parameters: IDC identity store ID, directory ID, poll interval (default 1 minute), run timeout (default 4 hours), table name. The product's template format and the project layout are decided when the project structure is created. Configurable AD-sync error logging (CloudWatch/S3/Firehose) is enabled in the IDC console as passive evidence and is not assumed to be part of the product.

## 10. Open items

- Check whether scenarios 1, 2, 3 and 5 produce `aws.identitystore` events for AD-synced changes (scenario 4 produced none). If none do, consider removing the recorder, its rule, role and tests.
- Pre-provision test users and groups **through `ds-data`** (so they sit in the writable OU) and add them to the IDC sync scope as each scenario's baseline requires.
- Analysis step: location, output format (CSV/report), and how deferred T0 values and time-into-cycle (README §5.1 step 1) are computed.
- Optional: sparse GSI for active runs; two-consecutive-read confirmation; Step Functions polling if sub-minute resolution is ever needed.

## 11. Run script input (`script/run_change.py`)

Invoked as `python run_change.py INPUT.json` (credentials from the shell environment, region `eu-west-1`). `DOMAIN`, `DIRECTORY_ID`, `IDENTITY_STORE_ID`, `SYNC_GROUP` and `TABLE_NAME` are constants at the top of the script. The JSON field `change_type` selects the handler; unknown fields are rejected. Every `sam_account_name` must start with `test` (safety check).

| `change_type` | Status | Fields |
|---------------|--------|--------|
| `NEW_USER` (scenario 4) | implemented | `sam_account_name` (base, max 15 chars), `first_name`, `last_name`; optional `add_suffix` (default `true`) |
| `DELETION` (scenario 5, users only) | implemented | `sam_account_name`: an existing test user that has already synced into IDC; used exactly as given |
| `GROUP_ADD`, `GROUP_REMOVE`, `ATTRIBUTE_CHANGE` | planned | exact existing `sam_account_name` plus scenario-specific fields; no suffix |

```json
{"change_type": "NEW_USER", "sam_account_name": "test1_user1", "first_name": "Test", "last_name": "User"}
```

`NEW_USER` appends `_<4 random digits>` to the base by default (`test1_user1_4839`; 20-char `sAMAccountName` limit, so the base is at most 15 characters). With `"add_suffix": false` the name is used exactly as given and validated as a whole (starts with `test`, letters/digits/underscore, at most 20 characters); the repeat helper uses this because it builds the complete names itself. `NEW_USER` creates the user through `ds-data` **without a password or email** (the user is created disabled; verified 2026-11-11 that this does not prevent sync), then performs the timed `add-group-member` into `SYNC_GROUP` after the run is `ARMED`. The IDC username stored in the run record is `<sam_account_name>@<DOMAIN>`, matching the identity store's `UserName`. The script never deletes users; test users stay until removed via a `DELETION` run or manually.

`DELETION` input is `{"change_type": "DELETION", "sam_account_name": "test7_u7_1234"}`. Before anything is changed the script checks that the user exists in AD (`ds-data describe-user`) and in the IDC identity store (`identitystore get-user-id` on `<sam_account_name>@<DOMAIN>`, which supplies `target.idc_user_id` for the poller); a missing user stops the run with no record and no change. After the run is `ARMED` it calls `ds-data delete-user` with the run's client token. A deleted object has no `WhenChanged`, so the script writes no `t_ad`; it records `local_t0_sanity` and a `t_ad_source` of "pending: CloudTrail" and leaves T0 to `finalize_deletion_t0.py` (§14). The `test` prefix rule applies, so only test users can be deleted.

## 12. Repeated runs (`script/run_change_repeatedly.py`)

Collects many `NEW_USER` samples in one session: `python run_change_repeatedly.py --runs 60 --interval-minutes 6 --jitter-minutes 2`. It imports `run_change` and calls `run()` in-process for each iteration.

- **Spacing:** start-to-start interval plus a random jitter (default 6 min ± 2). A fixed spacing would sample the sync cycle at a few repeating phases; the jitter spreads the samples. A run or key refresh that overruns the interval makes the next run start immediately and is reported as `late_seconds`; the spacing restarts from the actual start, so there are no catch-up bursts.
- **Credentials:** takes the management-account keys from the environment (or a paste), assumes `MEMBER_ROLE_ARN` itself and renews that session when under 15 minutes remain (the chained-role limit is 1 hour per session). When the management keys expire it pauses, rings the console bell and asks for the portal's pasted `set AWS_...` lines in the same window; keys are kept in memory only. Unattended running is limited by the management keys' lifetime (about 1 hour with the current permission set), so expect to paste fresh keys roughly hourly unless that session duration is raised.
- **Names:** `--name-template` (default `test{n}_u{n}`) and `--start-number` (default 1). Run *i* uses `n = start + i - 1` and a random 4-digit suffix, e.g. `test5_u5_4821` with first name `test5` and last name `u5_4821` (the first underscore splits them); the helper passes these to `run_change` with `add_suffix: false`. Names are checked for the first and last run before anything starts, and the next unused number is printed at the end.
- **Safety:** same `test` prefix rule as the single-run script; stops after 3 consecutive failures (`--max-consecutive-failures`), on Ctrl+C, or when the next start would pass `--max-hours`. On Windows it asks the OS not to sleep while it runs.
- **Output:** `repeat_runs_<UTC time>.csv` with one row per run (planned/actual start, lateness, outcome, `run_id`, final usernames, `t_ad`, duration, error). The usernames can be reused as scenario 5 targets. Latency itself is read from the DynamoDB run records, not from this CSV.
- **Deletion mode** (`--change-type DELETION`): the users come from DynamoDB, not from names the helper invents. The pool is every `4_new_user` run that is `OBSERVED` (so the user exists in IDC) and whose user has no `5_deletion` run yet (even a failed attempt counts, so nothing is deleted twice), oldest first. The run count is limited to the pool size, each user is deleted once, and the schedule and credential handling are the same as for creations. Do not run creations and deletions in the same session: both change the same sync group and would blur each other. When it finishes it reminds you to run `finalize_deletion_t0.py`.
- The poller schedule must stay `ENABLED` until every run is `OBSERVED` or `TIMEOUT` (runs started late in the session may need up to the 4-hour deadline).

## 13. Analysis (`script/analyze_runs.py`)

Reads the run records and produces the README §7 numbers and graphs. `python analyze_runs.py` fetches the scenario's runs from DynamoDB (via the `by-scenario` index, using the AWS credentials in the shell, region eu-west-1) into `results/<p>_runs.json` and then reports; `--report-only` reports from that saved file without AWS access; `--fetch-only` only fetches. `<p>` is the scenario name without its number (`new_user` for `4_new_user`). `--scenario` takes the stored value, `--since`/`--until` (UTC, inclusive) filter on `created_at`, `--cycle-minutes` (default 60) sets the cycle for the phase graph, `--no-graphs` skips matplotlib.

- **Latency** is `t1_poll_epoch - t_ad_epoch`, recomputed from the raw timestamps (derived fields in the record are conveniences). The headline value is this upper bound; the lower bound (`t1_lower_bound_epoch`, clamped at 0) and the midpoint are kept in the CSV. Only `OBSERVED` runs with both timestamps and a non-negative latency count; other runs are listed in the status counts.
- **Outputs** in `results/` (gitignored): `<p>_runs.csv` (one row per run), `<p>_summary.md` (status counts and the §7 table row: runs, min, median, p95, max in minutes, plus how many runs fell within the documented 2 hr / 3 hr windows; p95 is flagged as indicative below 20 runs), and graphs `<p>_latency_over_time.png`, `<p>_latency_vs_cycle_phase.png`, `<p>_timeline.png`, `<p>_distribution.png`, `<p>_observed_minute_of_hour.png`. A periodic sync shows as a sawtooth over time, a diagonal against cycle position, run bars ending in batches on the timeline, and clusters in the minute-of-hour histogram.
- Graphs need matplotlib (`script/requirements-analysis.txt`). Fetch after the last run is `OBSERVED` or `TIMEOUT`; runs still `ARMED` are counted but excluded from the statistics.
- Not yet implemented: overlaying real sync times from CloudTrail (README §5.1 step 1).

## 14. Deletion T0 finalizer (`script/finalize_deletion_t0.py`)

`python finalize_deletion_t0.py [--dry-run]` finds `5_deletion` runs where the delete call was made (`local_t0_sanity` set, status not `ABORTED`, `INVALID_BASELINE` or `PENDING`) but `t_ad_epoch` is still missing, looks up `DeleteUser` events from `ds.amazonaws.com` in CloudTrail (one lookup covering all pending runs, from 10 minutes before the earliest run was created), and writes `t_ad`, `t_ad_epoch` and `t_ad_source` into the record. If the run already has a first positive poll it also writes `idc_share_sec` and `idc_share_lower_sec`; the analysis recomputes them anyway.

- **Matching:** by the run's `client_token` (`requestParameters.clientToken`); if the event has no token, by `sAMAccountName` within 5 minutes of the recorded call time, and only if exactly one event fits. An event more than 5 minutes away from the recorded call time is reported as suspect and not used.
- **Safe to repeat:** only runs without `t_ad_epoch` are touched, and the write is conditional on it still being absent. Runs whose event is not visible yet are listed as pending; CloudTrail can take 15 minutes or more, so run it again later.
- **Run it** after a deletion session, at least 15-20 minutes after the last deletion, then fetch and report with `analyze_runs.py --scenario 5_deletion`. The analysis summary reminds you when deletion runs are still missing T0.
- Uses the standard AWS credentials in the shell (region eu-west-1) and needs `cloudtrail:LookupEvents`.
- T0 is the service-side time of the API call (one-second resolution), not the AD commit time, so it carries a small offset compared with `WhenChanged`; it is negligible against latencies of minutes. `t_ad_source` records the source.

## References

- Directory Service Data attributes (`WhenChanged` listed as ReadOnly for User and Group): https://docs.aws.amazon.com/directoryservice/latest/admin-guide/ad_data_attributes.html
- Directory Service Data (OU scope, replication and consistency): https://docs.aws.amazon.com/directoryservice/latest/admin-guide/ms_ad_getting_started_directory_service_data.html
- Directory Service Data condition keys: https://docs.aws.amazon.com/directoryservice/latest/admin-guide/iam_dsdata-condition-keys.html
- IAM Identity Center event notifications: https://docs.aws.amazon.com/singlesignon/latest/userguide/event-notifications.html
- How configurable AD sync works: https://docs.aws.amazon.com/singlesignon/latest/userguide/how-it-works-configurable-ADsync.html
