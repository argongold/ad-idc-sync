# T1 — Detecting the Change in the IDC Identity Store

> Companion to the main [README](../README.md) (§5 Methodology, §6.2 Test harness design) and to [`t0-design-options.md`](t0-design-options.md).
> **Decision:** active `identitystore` polling is the **authoritative T1**; EventBridge (`aws.identitystore`) → Lambda is a **parallel, push-based corroboration**; AD-sync error logging is enabled as **passive evidence**.

**T1** is the moment the change is **first visible in the IAM Identity Center identity store**. Total latency = `T1 − T0`; the IDC share = `T1 − T_ad`. Because the sync cycle is periodic, T1 precision matters: the measurement error is bounded by how we detect it.

The findings below were verified against the live AWS IAM Identity Center User Guide on 2026-11-09 (see [References](#references)).

---

## 1. Detection source — where T1 is observed

### Option 1A — `identitystore` APIs (active polling) — **primary**

Poll the identity store directly; T1 = first poll where the change is visible.

| Scenario | Read call | T1 predicate |
|----------|-----------|--------------|
| Attribute change | `DescribeUser` (resolve id via `GetUserId`) | returned attribute equals the new sentinel value |
| Group add | `ListGroupMemberships` / `IsMemberInGroups` | membership present |
| Group remove | `ListGroupMemberships` / `IsMemberInGroups` | membership absent |
| New user into scope | `GetUserId` by username | first successful resolution |
| Deletion | `GetUserId` / `DescribeUser` | returns not-found |

- **Pros:** authoritative (it is the store under test); matches the §6.2 definition of T1; same boto3 tooling as the T0 write side.
- **Cons:** resolution bounded by poll cadence; each scenario needs the right read call + comparison.

### Option 1B — EventBridge `aws.identitystore` events (push) — **parallel corroboration**

**Confirmed supported.** IAM Identity Center Identity Store emits events to the **default event bus** in the account+Region where the instance is enabled (org instance → management account). Create an EventBridge rule matching event source `aws.identitystore`, target a Lambda, and record the event.

- **Event types (`detail-type`):** `User Created`, `User Updated`, `User Deleted`, `Group Created`, `Group Updated`, `Group Deleted`, `GroupMembership Created`, `GroupMembership Deleted`, plus `IdentityStore Created/Updated/Deleted`. Covers all five README §6.1 scenarios.
- **Event contents:** identity store ID; IDC instance ARNs; the changed object's ID/ARN (membership events include both user and group IDs/ARNs); the **request ID**; and **the time of the change** and the Region where the event was sent.
- **Use the event's change-time field as the event-based T1** (not the Lambda receive time).

**Documented limitations (why this is corroboration, not the sole source):**
- **At-least-once, possibly out of order** — "You might receive an event more than once, and events might not arrive in the order in which the changes happened." Make the Lambda idempotent.
- **Delivery time is not guaranteed** — AWS explicitly recommends periodically comparing against the Identity Store API "in addition to processing events."
- **Events don't say what changed** — no attributes in the payload; `Updated` events don't describe the change. Must call `DescribeUser` / `DescribeGroup` / `DescribeGroupMembership` to confirm it is *our* sentinel value.
- **Forward-looking only** — delivery starts after the rule exists; no backfill. Set the rule up before a run.
- **Not 1:1 with CloudTrail** — an event records a *change to the store*; CloudTrail records an *API call*.

### Option 1C — `sso-admin` / downstream access — **separate metric**

Assignment success or console/app access. This is T1 **plus** assignment latency — a different measurement (the README §6.1 scenario-4 "access only after sync" constraint). Track separately, not as T1.

---

## 2. Polling cadence (for Option 1A)

- **Fixed short interval (30–60 s):** simple; bounds T1 error to the interval. Over a 2–3 hr wait this is well within API limits. **Chosen default.**
- **Adaptive/backoff:** coarse early, tighten near the expected window. Revisit only if API volume becomes a concern.

Record the actual poll timestamp so T1 error is explicit.

---

## 3. Match predicate & correctness

- **Unique sentinel per run** (e.g. `title = t0-20261109T165700Z`) so a prior run's state is never mistaken for the current one. Single most important choice for clean matching.
- **Attribute scope guard:** only attributes in *Attributes for access control* sync (README §4). A non-scoped attribute will never appear — don't poll forever on it.
- **Eventual consistency:** optionally require the value stable across two consecutive polls before locking T1 (trades a little latency for robustness).
- **ID resolution:** the store assigns its own `UserId`/`GroupId`; resolve from the AD-sourced username. For new-user runs, treat "not yet resolvable" as keep-polling, not an error.
- **Clock discipline:** stamp every poll in UTC from the same NTP-synced box used for T0.
- **Pagination/throttling:** handle `NextToken` and exponential backoff so a retry does not skew the poll timestamp.

---

## 4. Termination & logging

- **Timeout:** cap each run (e.g. 4 hr, comfortably past the ~3 hr new-identity window); log a "not observed" result rather than hanging.
- **CSV per run (README §6.2):** scenario, run-id, sentinel, T0, T_ad, T1 (poll), T1 (event), poll interval, time-into-cycle, `T1−T0`, `T1−T_ad`, outcome (observed / timeout). Feeds the §7 min/median/p95/max table.

---

## 5. Passive evidence — configurable AD sync error logs

**Confirmed supported.** Enable per-sync-profile error logging (IDC console → Settings → Identity source → Actions → Manage logs) to CloudWatch Logs, S3, or Firehose. Fields include `sync_profile_name`, `error_code`, `error_message`, `sync_source` (directory ARN + domain), `sync_target` (identity store ARN), `source_entity_id` (SID), `source_entity_type`, and `eventTimestamp`.

Not a latency signal, but explains a change that never appears (apparent infinite T1) — e.g. `ConflictError` (non-unique username) or `InvalidDirectoryCredentials` (expired AD password). Worth enabling during the experiment. (Note: logging is billed as vended logs.)

---

## 6. Sync cadence is NOT configurable

**Confirmed against current docs.** "Configurable AD sync" refers to *what* syncs, not *how often*:

- **Configurable:** sync scope (which users/groups), attribute mappings (the access-control subset), pause/resume, and error-log destinations.
- **Fixed (not tunable):** the cycle cadence — updates "**every hour ... by default**" with "**30 minutes to 2 hours**" propagation; creation / newly scoped identities "**every three hours or so**." There is no documented setting to change these intervals.

Implication: the dominant latency term (README §2.1) is a fixed service behavior to be *measured*, not tuned. This validates the measurement-first methodology.

---

## Chosen design (summary)

1. **Primary T1:** active `identitystore` polling at a fixed 30–60 s cadence, unique sentinel per run, scenario-specific predicates, optional two-consecutive-read confirmation, 4 hr timeout.
2. **Parallel:** EventBridge `aws.identitystore` → idempotent Lambda recording event change-time + request-id to a results store; reconcile against the poll-based T1 (AWS recommends this belt-and-suspenders approach).
3. **Passive:** enable configurable AD sync error logging.
4. **Separate metric:** downstream assignment/login latency via `sso-admin`, not conflated with T1.

---

## References

Verified 2026-11-09 against the AWS IAM Identity Center User Guide:

- How configurable AD sync works: https://docs.aws.amazon.com/singlesignon/latest/userguide/how-it-works-configurable-ADsync.html
- IAM Identity Center event notifications (EventBridge `aws.identitystore`): https://docs.aws.amazon.com/singlesignon/latest/userguide/event-notifications.html
- EventBridge event message structure: https://docs.aws.amazon.com/singlesignon/latest/userguide/eventbridge-event-message-structure.html
- Connect application components with Amazon EventBridge: https://docs.aws.amazon.com/singlesignon/latest/userguide/eventbridge-integration.html
- Logging configurable AD sync errors: https://docs.aws.amazon.com/singlesignon/latest/userguide/logging-ad-sync-errors.html
