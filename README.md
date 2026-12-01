# AWS Managed AD → IAM Identity Center Sync Time Investigation

> **Status:** In progress
> **Last updated:** 2026-12-01
> **Owner:** _(add name)_

## 1. Objective

Investigate and quantify the synchronization latency between **AWS Directory Service (AWS Managed Microsoft AD)** and **AWS IAM Identity Center (IDC)** — i.e. how long it takes for a change made in Active Directory (new user, attribute change, group membership change, deletion) to appear in the IAM Identity Center identity store.

The goal is to:
- Measure observed latency per change type.
- Compare observed latency against AWS-documented behavior.
- Identify anomalies worth raising with AWS Support.

## 2. Environment

| Item | Value |
|------|-------|
| Directory type | AWS Managed Microsoft AD |
| Directory region | eu-west-1 |
| IAM Identity Center region | eu-west-1 (same region) |
| Sync method | Configurable AD sync (current method for AD-connected IDC) |
| On-prem AD trust | **None** — trust relationships empty (verified in Directory Service console → Networking & security → Trust relationships) |
| Identity source | User and group objects live **directly** in AWS Managed Microsoft AD |
| Test execution | Standalone Python/boto3 script run from a workstation with short-lived assumed-role credentials; all AWS-side harness resources (DynamoDB, Lambdas, EventBridge, IAM) deployed as one Service Catalog product in eu-west-1 — see [`docs/harness-design.md`](docs/harness-design.md) |

### 2.1 Simplified sync path

Because both services are managed and co-located in eu-west-1, and there is no on-prem trust, the sync path reduces to:

```
AD change committed
   → DC replication (internal to AWS Managed AD, 2 DCs across AZs — minor, not tunable)
   → IAM Identity Center configurable AD sync cycle (periodic — dominant latency term)
   → IAM Identity Center identity store
   → downstream effect (permission set assignment / console login / app access)
```

The **IAM Identity Center periodic sync cycle is the dominant latency term.** DC replication is internal to AWS Managed AD and cannot be tuned.

### 2.2 Architecture diagram (AD → IDC sync and test harness)

The diagram below (version 2.0) shows the sync path from §2.1, highlighting that the **configurable AD sync runs inside the AWS managed control plane** (service-to-service, outside the customer VPC) and that the periodic sync cycle is the dominant latency term. It also shows the test harness that measures T0 to T1: the run script on the operator's laptop, the DynamoDB run table, the poller Lambda, and the best-effort EventBridge recorder path. Everything runs in one AWS account in eu-west-1.

Source file: [`docs/ad-idc-sync-architecture-v2.0.drawio`](docs/ad-idc-sync-architecture-v2.0.drawio) (open with [draw.io / diagrams.net](https://app.diagrams.net)). The original sync-path-only version is kept as `docs/ad-idc-sync-architecture.drawio` / `.png`.

![AD to IAM Identity Center sync architecture v2.0: a run script changes AWS Managed AD through ds-data; the configurable AD sync writes the change to the IDC identity store; a poller Lambda detects it and records T1 in a DynamoDB run table, with a best-effort EventBridge recorder path.](docs/ad-idc-sync-architecture-v2.0.png)

**Flow:** (1) the run script creates a run record in DynamoDB and the poller arms it by capturing a baseline → (2) the script changes AD through the `ds-data` API (**T0**, the sync group's `WhenChanged`) → (3) IDC configurable AD sync reads from AD service-to-service on its periodic cycle (~1 hr default) → (4) change written to the IDC identity store at **T1** (documented: 30 min–2 hr for updates, ~3 hr for new identities; see the test harness results in §7) → (5) the poller reads the identity store every minute and records the first positive poll as T1 → (6) an EventBridge `aws.identitystore` rule feeds a recorder Lambda (best effort; no events seen for AD-synced changes) → (7) access becomes usable (permission set assignment / console login / app access), which the harness does not measure. Total latency = **T1 − T0**. DC replication and customer VPC/SG/DNS are **not** on this path.

### 2.3 Networking scope (harness prerequisite, not a latency factor)

VPC, subnet, security group, and DNS settings **do not affect the sync latency being measured.** The IAM Identity Center sync reads from AWS Managed AD service-to-service inside the AWS managed control plane — it does not traverse this account's VPC, security groups, or route tables. Network configuration therefore cannot change *how long* a change takes to propagate and is **out of scope for the latency results**.

Networking only matters for the **test harness side** — i.e. whether the test box can make and observe changes:

- **Making the AD change (T0) over LDAP/LDAPS or the PowerShell AD module** — traffic goes to the domain controllers' private IPs in the directory's VPC, so this path requires:
  - The test box in a subnet routed to the directory's subnets.
  - Security groups allowing **LDAP 389 / LDAPS 636** (plus Kerberos/DNS if domain-joined) to the DC ENIs.
  - **DNS** resolving the AD domain name to the DC IPs (point the resolver at the directory's DNS IPs, or use a Route 53 Resolver endpoint / DHCP option set). This is the most common gotcha.
- **Making the AD change via the `ds-data` API (AWS CLI)** — just an AWS API call; needs IAM permissions and reachability to the AWS endpoint, **no VPC/DNS/SG setup**. Choosing this path (see §6.4) sidesteps the networking prerequisites entirely.
- **Observing the IDC side (T1)** — pure AWS API calls (`identitystore`, `sso-admin`, CloudTrail); only IAM creds and egress to AWS endpoints (or interface VPC endpoints) are needed. No VPC/SG/DNS dependency.

**Bottom line:** confirm DNS-to-DC resolution and LDAP(S) SG rules once *if* the harness changes AD over LDAP; otherwise networking is irrelevant to the measurement.

## 3. Documented Sync Timing (AWS Baseline)

Source: *How configurable AD sync works* — AWS IAM Identity Center User Guide.
Reference: https://docs.aws.amazon.com/singlesignon/latest/userguide/how-it-works-configurable-ADsync.html

| Operation | Documented timing | Notes |
|-----------|-------------------|-------|
| Initial creation / newly added to sync scope | **Every ~3 hours**; may take longer for large directories | New users/groups picked up at the next scheduled sync. Access can only be assigned **after** the identity has synced into the identity store. |
| Ongoing update — default sync cycle | **Every 1 hour** (default) | Periodic read from source AD. |
| Ongoing update — actual propagation | **30 minutes to 2 hours** | Depends on the size of the Active Directory. |
| Attribute update | **May take one sync cycle** | Only attributes listed in **Attributes for access control** are synced. |
| Group membership change (add/remove) | Per sync cycle | In-scope objects and their memberships are created/updated to map to source AD. |
| Deletion (from source AD) | Next sync cycle | Objects deleted in source AD are deleted from the identity store. |
| Removed from sync scope | Stops being updated | Objects no longer updated after removal from scope. |
| Not synced for 28+ days | **User disabled** | Auto-disabled during next sync cycle unless still in another in-scope group. Pausing sync > 28 days disables all users. |

**Baseline expectation to measure against:**
- Updates (attribute / membership): **~30 min – 2 hr**
- Newly scoped identities: **~3 hr**
- Default cycle cadence: **hourly**

## 4. Key Behavioral Facts

- **Nested groups** (groups that are members of other groups) are also written to the identity store.
- **Assignment constraint:** you can only assign access to a user/group **after** it has synced into the identity store.
- **Attribute scope:** only the subset in *Attributes for access control* is synchronized.
- **Sync can be paused/restarted** at any time; pausing > 28 days disables all users.

## 5. Investigation Methodology

Because the sync cycle is **periodic (~hourly)**, a single measurement is unreliable — observed latency depends entirely on where in the cycle the change landed. Latency must therefore be expressed as:

```
total latency = (time from change until next cycle starts)  +  (cycle processing time)
```

### 5.1 Steps

1. **Establish cycle boundaries.** Determine when sync cycles actually run by observing CloudTrail activity from IAM Identity Center directory / identity-store sources in eu-west-1. Map the cadence and offset so each latency measurement can be expressed as *time-into-cycle* + *cycle-processing-time*.
2. **Measure each change type across many cycles** (15–20 runs, varied times of day). Report **min / median / p95 / max** against the documented windows.
3. **Use an AD-side T0.** Take T0 from the AD server's own timestamp for the change (`WhenChanged` via `ds-data`), not the workstation clock, and compare it with when the change appears in the identity store (`identitystore` APIs). `T1 − T0` is then the Identity Center share.
4. **Report** per-change-type latency table, comparison to documented behavior, and escalate anomalies to AWS Support with timestamps, directory ID, and IDC instance ARN.

## 6. Testing Strategy

### 6.1 Change types to test (scenarios)

| # | Scenario | Change | Expected (docs) |
|---|----------|--------|-----------------|
| 1 | Attribute change | Update an attribute (e.g. `title` / `displayName`) on an in-scope user | 30 min – 2 hr (one sync cycle) |
| 2 | Group membership add | Add an existing in-scope user to an existing in-scope group | 30 min – 2 hr |
| 3 | Group membership remove | Remove that user from the group | 30 min – 2 hr |
| 4 | New user into sync scope | Create a new user and add it to the existing in-scope sync group | ~3 hr for newly synced identities per docs; the path for a new member of an in-scope group may instead be the hourly cycle — to be measured |
| 5 | Deletion | Delete a user/group from source AD | Next sync cycle |

### 6.2 Test harness design

Full design in [`docs/harness-design.md`](docs/harness-design.md). In short:

- A **standalone Python/boto3 script** (workstation, short-lived assumed-role credentials) creates a run record, waits for the poller to arm it, makes the change via the `ds-data` API, records the AD-side timestamp (**T0**), and exits.
- A **Service Catalog product** deploys everything AWS-side: a **DynamoDB** run table, a **poller Lambda** (invoked every 1 minute) that captures the pre-change **baseline** and then detects **T1** by polling `identitystore`, an **EventBridge → recorder Lambda** that captures a push-based T1 for corroboration, and the IAM roles.
- Polling runs in AWS because assumed-role credentials last about an hour while an observation can take 3+ hours.

**Run lifecycle:** `PENDING` (script creates record) → `ARMED` (poller captured and validated the baseline) → script changes AD → `OBSERVED` (poller recorded T1) — or `TIMEOUT` / `INVALID_BASELINE` / `ABORTED`. The script never changes AD until the run is `ARMED`.

**Measurement points:**
- **T0** — the change committed in AD, taken from the **AD server-side timestamp** (`WhenChanged` via `ds-data`; CloudTrail `eventTime` for deletions). The workstation clock is logged as a sanity check only. See [`docs/t0-design-options.md`](docs/t0-design-options.md).
- **T1** — the change first visible in the IDC identity store (`identitystore` API), recorded by the poller (`t1_poll`), with the previous negative poll stored as a lower bound (`t1_lower_bound`). `t1_event` is the EventBridge-based corroborating value.
- **Latency** = T1 − T0, which is the Identity Center share. With 1-minute polling the error is at most ~60 s. See [`docs/t1-polling-design-options.md`](docs/t1-polling-design-options.md).

**Polling side APIs (read):**
- `identitystore list-group-memberships` / `is-member-in-groups`
- `identitystore get-user-id` / `describe-user`
- `sso-admin` for assignment-related checks (separate downstream metric, not T1)

**Results store:** one DynamoDB item per run (partition key `run_id`; GSI `by-scenario` on `scenario` + `created_at`), holding the raw timestamps, the baseline, and derived fields. Raw timestamps are the source of truth.

**Passive evidence:**
- **EventBridge** `aws.identitystore` events (User/Group/GroupMembership Created/Updated/Deleted) on the default event bus — push notification of identity-store changes, carrying the change time and request ID. Delivery is at-least-once and not time-guaranteed, so it corroborates rather than replaces polling. **Observed 2026-11-12 (scenario 4): no event was emitted when an AD-synced new user appeared in IDC**, so `t1_event` is expected to be empty for AD-synced changes and the poller is the only T1 source (details in [`docs/t1-polling-design-options.md`](docs/t1-polling-design-options.md)).
- **CloudTrail** events from `sso-directory.amazonaws.com`, `identitystore.amazonaws.com`, `ds.amazonaws.com` (also the event source for `ds-data` API calls, e.g. `DeleteUser`) — show when IDC actually updated its store and when sync cycles ran; also the T0 source for deletions.
- **Configurable AD sync error logs** (CloudWatch/S3/Firehose) — explain a change that never appears (e.g. username conflict, expired AD credentials).
- **Console** sync status / last-sync indicators (Directory Service and IDC).

### 6.3 Factors to vary

- In-scope vs. out-of-scope objects.
- Group size; nested vs. flat groups.
- Change producing a **new assignment** vs. change to an **existing** one.
- Triggered refresh (login, re-assignment) vs. waiting for the periodic cycle.
- Time of day (to sample different points in the cycle).

### 6.4 Design decisions (resolved)

T0 trigger/capture options are analysed in [`docs/t0-design-options.md`](docs/t0-design-options.md); T1 detection in [`docs/t1-polling-design-options.md`](docs/t1-polling-design-options.md); the overall harness (components, run lifecycle, DynamoDB record, Service Catalog product) in [`docs/harness-design.md`](docs/harness-design.md).

- **AD change:** **`ds-data` API, script-driven (Option A)** — standalone Python/boto3 script on a Linux workstation; `ds-data` is a plain AWS API call needing no domain join. (Windows/PowerShell only if the Option B LDAP variant is exercised.)
- **T0:** the **AD server-side timestamp** (`WhenChanged`; CloudTrail `eventTime` for deletions). The workstation clock is a sanity check only.
- **T1:** a **scheduled poller Lambda** (every 1 minute) polling `identitystore`, armed with a validated baseline *before* the AD change; EventBridge `aws.identitystore` → recorder Lambda as parallel corroboration.
- **Why polling is in AWS:** assumed-role credentials last about an hour; observations can take 3+ hours.
- **Deployment:** AWS-side resources as **one Service Catalog product**; the script is separate and not part of it.
- **Polling interval:** **1 minute** (error ≤ ~60 s, under 3% of the shortest documented window).
- **Run record:** DynamoDB, partition key `run_id` (scenario + UTC time + random suffix), GSI `by-scenario`.

## 7. Results

_To be populated as experiments run._

| Scenario | Runs | Min | Median | p95 | Max | vs. documented |
|----------|------|-----|--------|-----|-----|----------------|
| 1. Attribute change | | | | | | |
| 2. Group add | | | | | | |
| 3. Group remove | | | | | | |
| 4. New user in scope | | | | | | |
| 5. Deletion | | | | | | |

## 8. References

- IAM Identity Center — How configurable AD sync works: https://docs.aws.amazon.com/singlesignon/latest/userguide/how-it-works-configurable-ADsync.html
- IAM Identity Center configurable AD sync (overview): https://docs.aws.amazon.com/singlesignon/latest/userguide/provision-users-from-ad-configurable-ADsync.html
- Manage Sync page: https://docs.aws.amazon.com/singlesignon/latest/userguide/manage-sync-configurable-ADsync.html
- Add users and groups to your sync scope: https://docs.aws.amazon.com/singlesignon/latest/userguide/manage-sync-add-users-groups-configurable-ADsync.html
- Automate your sync configuration: https://docs.aws.amazon.com/singlesignon/latest/userguide/automate-sync-configuration-configurable-ADsync.html

## 9. Change Log

| Date | Change |
|------|--------|
| 2026-11-09 | Initial document: objective, environment, documented timing table, methodology, testing strategy. |
| 2026-11-09 | Added §2.2 Networking scope — clarifies VPC/subnet/SG/DNS are a harness prerequisite, not a latency factor, and out of scope for results. |
| 2026-11-09 | Added §2.2 Architecture diagram (`docs/ad-idc-sync-architecture.drawio` + ASCII overview); networking scope renumbered to §2.3. |
| 2026-11-09 | Embedded rendered diagram PNG (`docs/ad-idc-sync-architecture.png`) in §2.2, replacing the ASCII overview; updated `.drawio` source. |
| 2026-11-09 | Resolved §6.4 open decisions to Option A (`ds-data`, script-driven, Linux, Python/boto3); added `docs/t0-design-options.md`. |
| 2026-11-09 | Added `docs/t1-polling-design-options.md` (T1 detection: polling + EventBridge `aws.identitystore`); confirmed sync cadence is not configurable; linked from §6.2. |
| 2026-11-10 | Harness design finalised: standalone script + Service Catalog product; scheduled poller Lambda (1 min) with baseline/arming handshake; T0 = AD server-side timestamp; DynamoDB run record. Added `docs/harness-design.md`; rewrote `docs/t0-design-options.md`, `docs/t1-polling-design-options.md`, README §2, §5.1, §6.2, §6.4. |
| 2026-11-10 | Verified against the real directory: `WhenChanged` format (`YYYYMMDDHHMMSS.0Z`, UTC, 1 s) and that `add-group-member` and `remove-group-member` both advance the group's `WhenChanged`. Documented `ds-data` OU constraint (`DIRECTORY_AUTH`), read-before/after T0 check, and write-permission requirements. |
| 2026-11-10 | Scenario 4 defined as: create a new user and add it to the existing in-scope sync group; T0 = that group's `WhenChanged` after the add. |
| 2026-11-10 | Verified deletion T0 source: `ds-data` calls appear in CloudTrail with `eventSource = ds.amazonaws.com` (corrected from `ds-data.amazonaws.com`); proposed `client_token` for matching events to runs. |
| 2026-11-11 | Added the AWS-side harness stack (`product.template.yaml`, `src/poller`, `src/recorder`). |
| 2026-11-11 | Manual test: a **disabled** user with **no email**, and an enabled user, both added to the in-scope sync group, both synced into IDC (~45-60 min, coarse). IDC `UserName` is exactly `<sam_account_name>@<domain>`. Run script therefore creates users without a password or email. |
| 2026-11-11 | Added `script/run_change.py` (NEW_USER first; JSON input selected by `change_type`) and documented its input in `docs/harness-design.md` §11. |
| 2026-11-11 | Recorder aligned with the documented `aws.identitystore` event shape: rule filters on `detail-type` (CloudTrail shares the source), request ID from `detail["request-id"]`, exact `detail-type` matching, scenario 4 matched via `describe-user` username lookup. |
| 2026-11-12 | EventBridge test: with a correct, enabled `aws.identitystore` rule on the default bus (eu-west-1, same account as IDC, created before the change) and a CloudWatch Logs target, **no event** was received when a new AD user added to the sync group synced into IDC; a control `put-events` event was delivered. `t1_event` therefore expected to be empty for AD-synced changes; poller is the only T1 source. Scenarios 1, 2, 3, 5 untested. |
| 2026-11-12 | First end-to-end NEW_USER run: T0 14:03:44Z, last negative poll 14:14:41Z, first positive poll 14:15:42Z, so the IDC share was between 657 s and 718 s (single sample). Added `script/run_change_repeatedly.py` for repeated NEW_USER runs with jittered spacing, in-process role renewal and a CSV log (`docs/harness-design.md` §12). |
| 2026-11-13 | NEW_USER names: random suffix is now 4 digits (base max 15 chars); `run_change` accepts `add_suffix: false` to use a complete name as given. `run_change_repeatedly` builds `test{n}_u{n}_NNNN` names (`--name-template`, `--start-number`; first name `test{n}`, last name `u{n}_NNNN`). |
| 2026-11-13 | Added `script/analyze_runs.py`: fetches run records, computes min/median/p95/max per scenario for §7 and draws five graphs (latency over time, latency vs cycle position, run timeline, distribution, observed minute of hour); documented in `docs/harness-design.md` §13. |
| 2026-11-17 | Architecture diagram v2.0 (`docs/ad-idc-sync-architecture-v2.0.drawio` / `.png`): adds the test harness (run script, DynamoDB run table, poller, EventBridge recorder), labels the 30 min–2 hr / ~3 hr figures as documented values, drops the unused LDAP label, and notes that downstream access is not measured. README §2.2 now embeds v2.0; the original files are kept. |
| 2026-12-01 | Added the DELETION scenario (users only): `run_change` accepts `change_type: DELETION` for a synced test user; `run_change_repeatedly --change-type DELETION` deletes the oldest not-yet-deleted OBSERVED `new_user` users from DynamoDB; T0 comes from the CloudTrail `DeleteUser` event via `script/finalize_deletion_t0.py` (`docs/harness-design.md` §11, §12, §14). |
