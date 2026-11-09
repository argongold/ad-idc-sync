# AWS Managed AD → IAM Identity Center Sync Time Investigation

> **Status:** In progress
> **Last updated:** 2026-11-09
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
| Test execution | Sandboxed on a separate system; test scripts to be ported there |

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

### 2.2 Architecture diagram (AD → IDC sync)

The diagram below visualizes the sync path from §2.1, highlighting that the **configurable AD sync runs inside the AWS managed control plane** (service-to-service, outside the customer VPC) and that the periodic sync cycle is the dominant latency term.

Source file: [`docs/ad-idc-sync-architecture.drawio`](docs/ad-idc-sync-architecture.drawio) (open with [draw.io / diagrams.net](https://app.diagrams.net)).

![AD to IAM Identity Center sync architecture: a change committed in AWS Managed AD is read by the configurable AD sync inside the AWS managed control plane and written to the IDC identity store, enabling downstream access.](docs/ad-idc-sync-architecture.png)

**Flow:** (1) change committed in AD at **T0** → (2) IDC configurable AD sync reads from AD service-to-service on its periodic cycle (~1 hr default) → (3) change written to the IDC identity store at **T1** (propagation 30 min–2 hr; new identities ~3 hr) → (4) access becomes usable (permission set assignment / console login / app access). Total latency = **T1 − T0**. DC replication and customer VPC/SG/DNS are **not** on this path.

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
3. **Separate the sub-layers:** timestamp when the change is visible on the AWS Managed AD side (`ds-data` / LDAP) vs. when it appears in the identity store (`identitystore` APIs). The gap is the Identity Center share.
4. **Report** per-change-type latency table, comparison to documented behavior, and escalate anomalies to AWS Support with timestamps, directory ID, and IDC instance ARN.

## 6. Testing Strategy

### 6.1 Change types to test (scenarios)

| # | Scenario | Change | Expected (docs) |
|---|----------|--------|-----------------|
| 1 | Attribute change | Update an attribute (e.g. `title` / `displayName`) on an in-scope user | 30 min – 2 hr (one sync cycle) |
| 2 | Group membership add | Add an existing in-scope user to an existing in-scope group | 30 min – 2 hr |
| 3 | Group membership remove | Remove that user from the group | 30 min – 2 hr |
| 4 | New user into sync scope | Add a new user to the sync scope | ~3 hr |
| 5 | Deletion | Delete a user/group from source AD | Next sync cycle |

### 6.2 Test harness design

A self-contained harness to be ported to the sandboxed system that:

1. Makes a timestamped change in AD (or records T0 when the change is made manually).
2. Polls the IAM Identity Center identity store until the change appears, recording T1.
3. Logs latency and time-into-cycle to CSV across many runs.

**Measurement points:**
- **T0** — change committed in AD. Capture in UTC (`Get-Date -AsUTC` on Windows, or UTC timestamp at `ldapmodify` time).
- **T_ad** — change visible on the AWS Managed AD side (LDAP / `ds-data`).
- **T1** — change first visible in the IDC identity store (`identitystore` API).
- **Latency (total)** = T1 − T0. **IDC share** = T1 − T_ad.

**Polling side APIs (read):**
- `identitystore list-group-memberships`
- `identitystore get-user-id` / `describe-user`
- `sso-admin` for assignment-related checks

T1 detection options (polling vs. push), the match predicate, and the confirmed EventBridge `aws.identitystore` event path are analysed in [`docs/t1-polling-design-options.md`](docs/t1-polling-design-options.md). **Decision: active `identitystore` polling is the authoritative T1, with EventBridge → Lambda as parallel corroboration.**

**Passive evidence:**
- **EventBridge** `aws.identitystore` events (User/Group/GroupMembership Created/Updated/Deleted) on the default event bus — push notification of identity-store changes, carrying the change time and request ID. Delivery is at-least-once and not time-guaranteed, so it corroborates rather than replaces polling.
- **CloudTrail** events from `sso-directory.amazonaws.com`, `identitystore.amazonaws.com`, `ds.amazonaws.com` — show when IDC actually updated its store and when sync cycles ran.
- **Configurable AD sync error logs** (CloudWatch/S3/Firehose) — explain a change that never appears (e.g. username conflict, expired AD credentials).
- **Console** sync status / last-sync indicators (Directory Service and IDC).

### 6.3 Factors to vary

- In-scope vs. out-of-scope objects.
- Group size; nested vs. flat groups.
- Change producing a **new assignment** vs. change to an **existing** one.
- Triggered refresh (login, re-assignment) vs. waiting for the periodic cycle.
- Time of day (to sample different points in the cycle).

### 6.4 Open decisions (resolved)

T0 trigger/capture options are analysed in [`docs/t0-design-options.md`](docs/t0-design-options.md). **Decision: Option A — `ds-data` API, script-driven.**

- **Test box OS:** **Linux** — `ds-data` is a plain AWS API call needing no domain join. (Windows/PowerShell only if the Option B LDAP variant is exercised.)
- **Script makes the change vs. poll-only:** **Script makes the change** — cleaner, server-sourced T0 and repeatable runs.
- **Language:** **Python / boto3** — cross-platform, clean CSV, shared tooling with the `identitystore` polling side.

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
