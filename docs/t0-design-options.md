# T0 — Triggering and Recording the AD Change

> Companion to the main [README](../README.md) (§5 Methodology, §6.2 Test harness design, §6.4 Open decisions).
> **Decision:** Option A (`ds-data` API, script-driven) is the chosen default — see [§6.4 resolution](#chosen-option-a-ds-data-script-driven).

**T0** is the moment the change is **committed and durable in AWS Managed AD** — not when the harness *decided* to make the change. Because total latency is measured as `T1 − T0`, any noise in T0 propagates directly into every latency figure. The goal is therefore to couple "issue the write" and "read back the server-side commit time" as tightly as possible.

Two sub-questions drive the design:

1. **How is the change made?** (this also constrains how cleanly T0 can be captured)
2. **How is the T0 value sourced?** (local clock vs. AD server timestamp vs. CloudTrail)

---

## 1. How the change is made

### Option A — Script makes the change via the `ds-data` API (AWS CLI / boto3)

Cleanest for a sandboxed box and aligns with README §2.3: the `ds-data` path needs **no VPC/DNS/SG setup**.

- **Trigger:** `aws ds-data create-user` / `update-user` / `add-group-member` / `remove-group-member` / `delete-user`. Covers scenarios 1–3 and 5 directly; scenario 4 ("new user into sync scope") may additionally require a sync-scope/config change.
- **T0 capture:** record UTC immediately around the API call; for higher fidelity, corroborate with the **CloudTrail event time** for that `ds-data` write (eventSource `ds-data.amazonaws.com`).
- **Pros:** no networking prerequisites; scriptable end-to-end; clean T0; same tooling (boto3) as the polling side.
- **Cons:** newer API surface — confirm it exposes every change type needed (especially attribute updates beyond the access-control attribute set).

### Option B — Script makes the change over LDAP / LDAPS

- **Trigger:** `ldapmodify` (Linux) or `Set-ADUser` / `Add-ADGroupMember` (Windows PowerShell AD module) against the DC private IPs.
- **T0 capture:**
  - *Local:* UTC timestamp when `ldapmodify` returns success.
  - *Server-side (better):* read back `whenChanged` / `modifyTimestamp` (and `uSNChanged`) right after the write — the DC's own commit time, immune to client-clock skew.
- **Pros:** direct; exposes every AD attribute; closest to a real admin workflow.
- **Cons:** requires the README §2.3 networking prerequisites (subnet routing, LDAP 389 / LDAPS 636 SG rules, DNS-to-DC). More setup on the sandbox box.

### Option C — Manual change, script records T0

- **Trigger:** a human makes the change in the console / ADUC; the harness runs poll-only.
- **T0 capture:** operator-recorded UTC, or — more reliably — the harness derives T0 from the object's `whenChanged` or the CloudTrail `ds-data` / `ds` event.
- **Pros:** zero write-side integration; good for a quick first run.
- **Cons:** sloppiest T0 unless backed out from `whenChanged` / CloudTrail; does not scale to the 15–20 runs across varied times of day (README §5.1 step 2).

---

## 2. How the T0 value is sourced

Regardless of trigger method, T0 can come from:

1. **Local wall clock** at the write call — simplest, but subject to NTP skew; acceptable if the box is NTP-synced.
2. **AD server-side timestamp** — `whenChanged` / `modifyTimestamp` via LDAP, or the `ds-data` describe response. Most accurate because it is the commit authority. This is also **T_ad** in README §6.2, so sourcing T0 and T_ad from the same place keeps the "IDC share" math (`T1 − T_ad`) consistent.
3. **CloudTrail event time** for the write API — authoritative and audit-grade, but subject to delivery lag; use as corroboration, not the live T0 the poller keys off.

---

## Chosen option: A (`ds-data`, script-driven)

For the sandboxed box and repeatable runs (README §5.1 step 2):

- **Default:** Option A — Python/boto3 harness makes the change via `ds-data`.
- **Record T0 two ways per run:** local UTC at call time **and** the server-side timestamp (from the `ds-data` response or a follow-up `whenChanged` read) captured as **T_ad**. This yields a clean, networking-free harness, a defensible T0, and the T_ad needed to separate the IDC share (`T1 − T_ad`).
- **Higher-fidelity variant:** keep Option B (LDAP + `whenChanged`) for the subset of attribute tests where `ds-data` cannot express the change.

### Resolution of README §6.4 open decisions

| Open decision | Resolution |
|---------------|------------|
| Test box OS (Windows PowerShell vs. Linux `ldapmodify`) | **Linux**, since `ds-data` is just an AWS API call and needs no domain join. Windows only if the Option B LDAP variant is exercised. |
| Script makes the change vs. poll-only | **Script makes the change** — cleaner, server-sourced T0 and repeatable runs. |
| Language | **Python / boto3** — cross-platform, clean CSV, shared tooling with the `identitystore` polling side. |
