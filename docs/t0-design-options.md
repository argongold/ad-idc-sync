# T0 — Triggering and Recording the AD Change

> Companion to the main [README](../README.md) (§5 Methodology, §6.2 Test harness design, §6.4 Decisions) and to [`harness-design.md`](harness-design.md).
> **Decision:** the change is made by the standalone script via the **`ds-data` API (Option A)**. **T0 is the AD-side server timestamp** of the change (`WhenChanged`), not the workstation clock.

**T0** is the moment the change is **committed and durable in AWS Managed AD** — not when the harness *decided* to make it. Because latency is `T1 − T0`, any noise in T0 propagates into every result. The design therefore couples "issue the write" with "read back the server-side commit time".

Two sub-questions drive the design:

1. **How is the change made?** (this also constrains how cleanly T0 can be captured)
2. **How is the T0 value sourced?** (workstation clock vs. AD server timestamp vs. CloudTrail)

---

## 1. How the change is made

### Option A — Script makes the change via the `ds-data` API (AWS CLI / boto3) — **chosen**

No VPC/DNS/SG setup (README §2.3), scriptable end-to-end, and the same boto3 tooling as the rest of the harness.

- **Operations available** (confirmed from the AWS CLI): `create-user`, `update-user`, `delete-user`, `disable-user`, `create-group`, `update-group`, `delete-group`, `add-group-member`, `remove-group-member`, plus `describe-*`/`list-*`/`search-*` reads. These cover README scenarios 1–5 directly; scenario 4 (new user placed into the existing in-scope sync group) is detailed in [`harness-design.md`](harness-design.md) §7.
- **Pros:** no networking prerequisites; clean, repeatable runs; server-side T0 available through `describe-user` / `describe-group` (see §2).
- **Cons:** newer API surface — each change type used must be confirmed against the real directory; attribute updates are limited to attributes `ds-data` treats as creatable/mutable.

### Option B — LDAP / LDAPS (kept as an optional higher-fidelity variant)

- `ldapmodify` (Linux) or `Set-ADUser` / `Add-ADGroupMember` (Windows) against the DC private IPs; read back `whenChanged` / `modifyTimestamp`.
- **Pros:** exposes every AD attribute; closest to a real admin workflow.
- **Cons:** needs the README §2.3 networking prerequisites (subnet routing, LDAP 389 / LDAPS 636 SG rules, DNS-to-DC). Used only if a test needs an attribute `ds-data` cannot express.

### Option C — Manual change, script records T0 (rejected)

Sloppiest T0 and does not scale to 15–20 runs at varied times of day (README §5.1 step 2).

---

## 2. How the T0 value is sourced

| Source | Used as | Notes |
|--------|---------|-------|
| **AD server-side `WhenChanged`** via `ds-data describe-user` / `describe-group` with `--other-attributes` | **T0 (primary)** | The commit authority — immune to workstation clock skew. Documented in the Directory Service Data attributes page as a **ReadOnly** attribute for User and Group objects. **Verified against the real directory (2026-11-10):** see below. |
| **CloudTrail `eventTime`** of the `ds-data` write call | **T0 for deletions**; otherwise corroboration | Server-side and audit-grade, but takes minutes to become available, so it is filled in after the run. **Verified (2026-11-10):** a `ds-data delete-user` appears in CloudTrail Event history (`lookup-events`) as `eventName = DeleteUser`, **`eventSource = ds.amazonaws.com`** (the same source as the Directory Service control-plane API, so filter on event name plus `requestParameters.sAMAccountName`), with `eventTime` in UTC at 1-second resolution. It records when the service handled the API call, not the AD commit itself, so it can differ from a `WhenChanged`-style T0 by a small amount. |
| **Workstation clock** at call time | **Sanity cross-check only** (`local_t0_sanity`) | Never used in results. A large gap versus T0 flags a problem (clock skew, wrong object). |

Because T0 is the AD-side time, `T1 − T0` **is** the IDC share of latency; there is no separate "T_ad" measurement.

### Verified behaviour of `WhenChanged` (2026-11-10, real directory)

- Both `describe-user` and `describe-group` return `WhenChanged` under `OtherAttributes`, typed as a string (`{"S": "..."}`).
- **Format:** AD generalized time, `YYYYMMDDHHMMSS.0Z` — 14 digits, UTC (`Z`), fractional part always `.0`, so **1-second resolution**. Parse with `strptime(value, "%Y%m%d%H%M%S.0Z")`; store as ISO 8601 plus epoch seconds.
- **Group membership add and remove:** after `add-group-member` **and** after `remove-group-member`, the **group's** `WhenChanged` moved forward (verified with a throwaway group and user created through `ds-data`; after removal the user was no longer listed as a member).

### Read before and after

The script reads `WhenChanged` for the target object **immediately before** the change (`t_ad_before`) and again **after** it. The post-change value is accepted as T0 only if it differs from (is later than) the pre-change value; a brief retry covers the case where the read lands before the write is visible. `ds-data` aims to use the same domain controller across requests, but AD replication is eventually consistent, so the guard is cheap insurance against a stale read.

### Directory Service Data constraints that shape the scenarios

- **Writes** (`create-*`, `update-*`, `delete-*`) apply only to objects in **your OU** of the AWS Managed Microsoft AD.
- **Group membership changes** are supported only for groups in your OU **or the AWS Delegated Groups OU**.
- **Reads** work on all users, groups and memberships.
- Attempting to change membership of a group outside those OUs fails with `AccessDeniedException ... Reason DIRECTORY_AUTH` — this is the *directory* refusing the service account, **not** an IAM problem, and changing IAM policy does not fix it. All test users and groups must therefore be created through `ds-data` (or otherwise placed in the writable OU).
- IAM: read and write are separate actions. The script's role needs the write actions (`ds-data:CreateUser`, `UpdateUser`, `DeleteUser`, `CreateGroup`, `DeleteGroup`, `AddGroupMember`, `RemoveGroupMember`) as well as `DescribeUser` / `DescribeGroup`; `ds-data` condition keys can further restrict by `SAMAccountName` / `MemberName`.
- `ds-data` is available only in the directory's **primary Region**.

### Per-scenario T0 source

| # | Scenario | T0 source |
|---|----------|-----------|
| 1 | Attribute change | `WhenChanged` of the **user**, read after the update |
| 2 | Group membership add | `WhenChanged` of the **group** ¹ |
| 3 | Group membership remove | `WhenChanged` of the **group** ¹ |
| 4 | New user into sync scope | `WhenChanged` of the **in-scope sync group** after the user is added to it (the user is created beforehand as a setup step; creation alone does not put it in scope) |
| 5 | Deletion | CloudTrail `eventTime` of `DeleteUser` / `DeleteGroup` (object no longer exists, so no `WhenChanged`); recorded after the run |

¹ **Confirmed** against the real directory for both add and remove: the group's `WhenChanged` advances after `add-group-member` and after `remove-group-member`.

`WhenChanged` has 1-second resolution, which is negligible against the 30-minute-plus windows being measured.

---

## 3. Decision

- **Default:** Option A — Python/boto3 script makes the change via `ds-data`.
- **T0:** AD-side `WhenChanged` (CloudTrail `eventTime` for deletions); workstation clock logged for sanity only.
- **Sequencing:** the script changes AD only after the poller has armed the run and captured the baseline (see [`harness-design.md`](harness-design.md) §3), so T1 observation is already in place when the change lands.
- **Optional variant:** Option B (LDAP + `whenChanged`) for attributes `ds-data` cannot express.

### Resolution of README §6.4 decisions

| Decision | Resolution |
|----------|------------|
| Test box OS | **Linux** — `ds-data` is an AWS API call; no domain join needed. Windows only if Option B is exercised. |
| Script makes the change vs. poll-only | **Script makes the change** — server-sourced T0 and repeatable runs. |
| Language | **Python / boto3**, packaged as a **standalone script**. |
| Credentials | Short-lived assumed-role credentials; needed for only a few minutes per run because polling runs in AWS. |

## References

- Directory Service Data attributes: https://docs.aws.amazon.com/directoryservice/latest/admin-guide/ad_data_attributes.html
- Directory Service Data API (`aws ds-data` operations): AWS CLI reference for `ds-data`
