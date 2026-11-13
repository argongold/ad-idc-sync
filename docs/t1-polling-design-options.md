# T1 — Detecting the Change in the IDC Identity Store

> Companion to the main [README](../README.md) (§5 Methodology, §6.2 Test harness design), [`t0-design-options.md`](t0-design-options.md) and [`harness-design.md`](harness-design.md).
> **Decision:** a **scheduled poller Lambda** polls the `identitystore` API every **1 minute** and records the authoritative **T1**. An **EventBridge (`aws.identitystore`) → recorder Lambda** captures a push-based T1 in parallel as corroboration. AD-sync error logging is enabled as passive evidence.

**T1** is the moment the change is **first visible in the IAM Identity Center identity store**. Latency = `T1 − T0`, where T0 is the AD-side server timestamp (see the T0 doc), so this is the IDC share of the end-to-end time.

Findings about AWS behaviour were verified against the live AWS IAM Identity Center User Guide on 2026-11-09 (see [References](#references)).

---

## 1. Why polling runs in AWS, not in the script

Assumed-role credentials last about an hour, but an observation can take 3+ hours (new identities sync "every three hours or so"). A local polling loop would lose its credentials, and would also depend on a workstation staying awake for hours. Polling therefore runs in a **Lambda invoked every minute**; the script only needs credentials for the few minutes it takes to arm a run and change AD. A single Lambda cannot loop for 3+ hours (15-minute maximum), so the schedule — not a long-running loop — provides the continuity.

---

## 2. Detection source — where T1 is observed

### Option 1A — `identitystore` API polling — **primary**

The poller Lambda checks the identity store each tick; T1 = first tick where the change is visible.

| Scenario | Read call | T1 predicate |
|----------|-----------|--------------|
| Attribute change | `DescribeUser` (id via `GetUserId`) | returned attribute equals the new sentinel value |
| Group add | `ListGroupMemberships` / `IsMemberInGroups` | membership present |
| Group remove | `ListGroupMemberships` / `IsMemberInGroups` | membership absent |
| New user into scope | `GetUserId` by username | first successful resolution |
| Deletion | `GetUserId` / `DescribeUser` | returns not-found |

- **Pros:** authoritative (it is the store under test); matches the T1 definition; independent of laptop and credential lifetime.
- **Cons:** resolution bounded by the poll interval (§4); each scenario needs the right read call and comparison.

### Option 1B — EventBridge `aws.identitystore` events (push) — **parallel corroboration**

**Documented as supported (but see the observation below for AD-synced changes).** IAM Identity Center Identity Store emits events to the **default event bus** in the account and Region where the instance is enabled (org instance → management account). An EventBridge rule matching event source `aws.identitystore` **and the documented `detail-type` values** (e.g. `GroupMembership Created`) targets the **recorder Lambda**; `detail-type` is required because CloudTrail also delivers Identity Store API calls to EventBridge with the same source.

- **Event types (`detail-type`):** `User Created/Updated/Deleted`, `Group Created/Updated/Deleted`, `GroupMembership Created/Deleted`, plus `IdentityStore Created/Updated/Deleted`. Documented to cover all five README §6.1 scenarios; not observed for AD-synced changes (see below).
- **Event contents:** identity store ID; IDC instance ARNs; the changed object's ID/ARN (membership events include both user and group); the **request ID**; and **the time of the change** plus the Region.
- The recorder stores the event's **change-time field** as `t1_event` (not Lambda receive time).

**Observed (2026-11-12, scenario 4 only): no event was emitted for an AD-synced change.** A rule on the default bus in eu-west-1 (same account as the IDC instance, status Enabled, created *before* the change) with the full documented `detail-type` pattern and a CloudWatch Logs target received nothing when a new AD user added to the in-scope sync group synced into IDC; the rule's `TriggeredRules` and `Invocations` metrics had no data. A control event (`put-events`, source `test.harness`, separate rule, same log group) was delivered, so the bus, permissions and target work. The docs describe events for changes to users, groups and memberships in the identity store but do not say whether changes made by the configurable AD sync produce them, and the EventBridge reference lists delivery as best effort. Consequence: **expect `t1_event` to be empty for AD-synced changes; the poller's `t1_poll` is the only T1 source.** Scenarios 1, 2, 3 and 5 are untested and may behave differently, so the recorder stays in the stack for now.

**Documented limitations — why this corroborates rather than replaces polling:**
- **At-least-once, possibly out of order** → the recorder must be idempotent.
- **Delivery time is not guaranteed** → AWS recommends comparing against the Identity Store API in addition to processing events.
- **No attributes in the payload; `Updated` events do not say what changed** → the poller (via `DescribeUser` etc.) remains the authority on *what* changed.
- **Forward-looking only** → the rule must exist before a run; no backfill. The recorder is part of the same Service Catalog product, so it is in place before any run.
- **Not 1:1 with CloudTrail** → an event records a change to the store; CloudTrail records an API call.
- **Matching:** events carry object IDs and a request ID but no run ID, so the recorder matches by target object ID among active runs.

### Option 1C — `sso-admin` / downstream access — **separate metric**

Assignment success or console/app access is T1 **plus** assignment latency — a different measurement. Tracked separately, not as T1.

---

## 3. Arming and the baseline

Polling starts **before** the AD change. When a run is created as `PENDING`, the poller's next tick captures a **baseline** — the pre-change state of the object in the identity store — validates it against the scenario's precondition, and sets the run to `ARMED` in a single conditional update. The script waits for `ARMED` before touching AD.

The baseline (a) validates the starting state (a "remove" or "delete" run must begin with the object present, or a missing object would read as an instant T1), and (b) ensures T1 is reported only when the state differs from the baseline in the expected way, so leftovers from earlier runs cannot be mistaken for the current change. Full lifecycle in [`harness-design.md`](harness-design.md) §3.

---

## 4. Polling cadence and measurement error

- **Interval: 1 minute** (EventBridge Scheduler or rate rule → poller Lambda). Accepted for this investigation.
- The true T1 lies between the last tick that did **not** see the change and the first tick that did. The poller stores both: `t1_lower_bound_epoch` and `t1_poll_epoch`. Error is at most ~60 s, under 3% of the shortest documented window (30 min).
- Derived values, computed by the poller in the same update that records T1: `idc_share_sec = t1_poll_epoch − t_ad_epoch` (upper bound) and `idc_share_lower_sec = t1_lower_bound_epoch − t_ad_epoch`. If `t_ad_epoch` is not yet present (e.g. deletions, whose T0 comes from CloudTrail) the derived fields are skipped and filled in by the analysis. Raw timestamps remain the source of truth.
- Sub-minute resolution, if ever needed, would require a different mechanism (e.g. a Step Functions loop); not required now.

---

## 5. Match predicate and correctness

- **Unique sentinel per run** (e.g. `title = t0-20261110T101500Z-a3f9`) so a prior run's state is never mistaken for the current one.
- **Attribute scope guard:** only attributes in *Attributes for access control* sync (README §4). A non-scoped attribute never appears — verify the chosen attribute is in scope first.
- **Eventual consistency:** optionally require the value stable across two consecutive ticks before locking T1 (adds one tick of latency); deferred.
- **ID resolution:** the store assigns its own `UserId` / `GroupId`; resolve from the AD-sourced username. For new-user runs, "not yet resolvable" means keep polling, not error.
- **Idempotent, conditional writes:** every poller/recorder update is conditional on the expected prior state, so duplicate ticks or duplicate events are harmless.
- **Pagination/throttling:** handle `NextToken` and back off on throttling.

---

## 6. Termination and results

- **Timeout:** each run has a `deadline` (default 4 hr, past the ~3 hr new-identity window). Past it the poller records `TIMEOUT` rather than leaving the run open.
- **End states:** `OBSERVED`, `TIMEOUT`, `INVALID_BASELINE` (starting state wrong), `ABORTED` (the AD change failed). All are retained and visible in the analysis.
- **Results** live in the DynamoDB run record (schema in [`harness-design.md`](harness-design.md) §4), queryable per scenario through the `by-scenario` index; they feed the README §7 min / median / p95 / max table.

---

## 7. Passive evidence — configurable AD sync error logs

**Confirmed supported.** Enable per-sync-profile error logging (IDC console → Settings → Identity source → Actions → Manage logs) to CloudWatch Logs, S3, or Firehose. Fields include `sync_profile_name`, `error_code`, `error_message`, `sync_source` (directory ARN + domain), `sync_target` (identity store ARN), `source_entity_id` (SID), `source_entity_type`, and `eventTimestamp`.

Not a latency signal, but it explains a change that never appears (an apparent infinite T1) — e.g. `ConflictError` (non-unique username) or `InvalidDirectoryCredentials` (expired AD password). Enable during the experiment; logging is billed as vended logs.

---

## 8. Sync cadence is NOT configurable

**Confirmed against current docs.** "Configurable AD sync" refers to *what* syncs, not *how often*:

- **Configurable:** sync scope, attribute mappings (the access-control subset), pause/resume, and error-log destinations.
- **Fixed:** updates "**every hour ... by default**" with "**30 minutes to 2 hours**" propagation; creation / newly scoped identities "**every three hours or so**." No documented setting changes these intervals.

The dominant latency term (README §2.1) is therefore a fixed service behaviour to be *measured*, not tuned.

---

## Chosen design (summary)

1. **Primary T1:** scheduled poller Lambda, 1-minute interval, unique sentinel per run, scenario-specific predicates, baseline captured and validated before the AD change, bounds recorded (`t1_lower_bound`, `t1_poll`), 4 hr deadline.
2. **Parallel:** EventBridge `aws.identitystore` → idempotent recorder Lambda writing `t1_event` and the request ID to the same run record; reconciled against the poll-based T1.
3. **Passive:** configurable AD sync error logging enabled.
4. **Separate metric:** downstream assignment/login latency via `sso-admin`, not conflated with T1.

---

## References

Verified 2026-11-09 against the AWS IAM Identity Center User Guide:

- How configurable AD sync works: https://docs.aws.amazon.com/singlesignon/latest/userguide/how-it-works-configurable-ADsync.html
- IAM Identity Center event notifications (EventBridge `aws.identitystore`): https://docs.aws.amazon.com/singlesignon/latest/userguide/event-notifications.html
- EventBridge event message structure: https://docs.aws.amazon.com/singlesignon/latest/userguide/eventbridge-event-message-structure.html
- Connect application components with Amazon EventBridge: https://docs.aws.amazon.com/singlesignon/latest/userguide/eventbridge-integration.html
- Logging configurable AD sync errors: https://docs.aws.amazon.com/singlesignon/latest/userguide/logging-ad-sync-errors.html
