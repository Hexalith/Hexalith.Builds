---
title: 'EXT-BUILDS-1 — Preserve original incident evidence in a new immutable prerelease'
type: feature
ticket: ''
created: '2026-12-06'
status: built
baseline_revision: 'efb3d9fab584525ff4c156a4a93891ae78723bea'
route: full
route_source: auto
risk: high
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context:
  - AGENTS.md
  - Github/split-publication/README.md
  - .github/workflows/ci-cd-standards.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** A failed release can leave external effects or lose its handoff. The read-only verifier can report that, but Builds has no restricted writer to preserve the original evidence durably.

**Approach:** Implement the candidate-free Builds incident-preservation action and a separate GET-only read-back helper for FrontComposer AD-12/15/18. Success means a recorded crash can yield one newly preserved, byte-verified evidence prerelease in offline tests, with no product or historical writes.

## Boundaries & Constraints

**Always:** Require a literal action pin and exactly one `incident_recovery` authorization with `reusable: null` in the authenticated recovery head's first-parent policy. Check live main, Release Owner dispatch, protected production approval, and original attempt identity before any write. Resolve the candidate from authenticated original evidence, falling back only to the authenticated Release API head when the applicable handoff evidence is absent or quarantined. Keep prior attempts intact.

**Never:** Execute candidate code, obtain OIDC or NuGet mutation credentials, accept an arbitrary destination or disposition, replace/delete prior artifacts, fabricate a ledger row, or write outside the exact reserved run key. No live dispatch or publication, push, FrontComposer changes, or permission to retry. Security clearance of exact original bytes for the destination and repository immutability qualification remain owner-controlled activation prerequisites. Do not equate production approval with Security clearance or accept a caller clearance boolean.

## I/O & Edge-Case Matrix

| Trace | Case | Expected observable result |
| --- | --- | --- |
| AD-12/18 | Wrong workflow or pin, stale main, unauthorized actor, ambiguous review, unapproved clearance or scope | Refuse before any write. |
| AD-15 | Authenticated start, no visible external bytes, required archive missing | Preserve eligible Priority 1 evidence without conflating zero visible bytes with verified absence. |
| AD-15 | No qualifying trigger, full compliance verified, or candidate identities disagree | Refuse preservation. A missing archive alone does not qualify. |
| AD-15 | Malformed original, verified absence, expired source or API failure | Preserve original quarantined bytes or accurately supported absence. Never invent or redact an original slot. |
| AD-15 | Existing reserved key, incomplete inventory, upload/finalize failure, or retry | Refuse reuse or preserve the partial state. A later run uses a new key and records all earlier attempts. |
| AD-15 | Independent read-back | Require the exact tag and candidate, all assets and bytes, and non-draft immutable prerelease metadata. Any drift remains incomplete. |

</frozen-after-approval>

## Code Map

- `Github/split-publication/post_release.py` and `post_release_reads.py` — reuse exact object, run, marker, approval and evidence checks. Extract shared acquisition below the fixed verifier's own stage gate. Do not invoke that action with forged recovery context or drop mismatching raw ZIP bytes.
- `Github/split-publication/{archive_scan,handoff,manifest,canonical}.py` — reuse bounded validation and exact identity checks.
- `Github/split-publication/publication.py` — reuse HTTP transport only, never the product writer. The reserved tag constrains all writer destinations.
- FrontComposer GOV-1 AD-15 and Story 17.8 define the payload and stage. CiCd/FrontComposer own caller delivery, admitted policy and the canonical ledger. No live Security-receipt wire contract is defined here.

## Tasks & Acceptance

- [x] `Github/preserve-release-incident/action.yml` and `Github/split-publication/incident_recovery_action.py` — authenticate fixed GitHub runner context, closed Release coordinates and optional paired verification coordinates. Check live main before policy resolution and before first write. Hold writes without trusted clearance bound to the exact asset digests and destination audience. Exercise that seam with fakes. A hosted adapter remains an activation decision, not a dispatch input.
- [x] `Github/split-publication/incident_recovery.py` — bind original evidence and optional exact ledger artifact. Establish Priority 1 only when full compliance fails, without cloning the total classifier. Support crash recovery with no ledger, including a qualifying original Release rerun. Emit the closed AD-15 incident document with all 12 slots: raw candidate, handoff, marker and publisher ZIPs; exact descriptor, CI, manifest, authorization, optional ledger and three inventory JSONs. Bind sizes and hashes, authenticated absence evidence, and case-insensitive unique names.
- [x] `Github/split-publication/incident_recovery_store.py` — inventory prior runs, drafts and orphan refs with bounded complete reads. Compute `release-evidence/incident/<release-id>-<attempt>/<recovery-id>-<attempt>`. Create one draft prerelease with `make_latest: "false"`, attach and check exact bytes, and finalize only that ID. A 403/404/422, stale tag, or crash never switches target, replaces evidence, retries a write, or broadens access. Expose a distinct GET-only read-back that does not trust writer results.
- [x] `Github/split-publication/tests/test_incident_recovery.py` — execute the matrix against recorded inputs, a strict writer, and a separately scoped read-back transport. Include stale approval, extra or altered asset, mutable/draft read-back, and subsequent-run inventory regressions.
- [x] `Github/split-publication/README.md` — document the exact interface, activation limits, pinned lineage and candidate action/helper digests. Leave repository immutability configuration, Security clearance evidence and hosted workflow instructions with their owners.

## Implementation Notes

- Local implementation commit: `41a120c28b9d2963ea5ce193488d24a6df847217`. Commitlint 21.3.0 passed; public API check on that exact revision accepted 3011 entries with no removals.
- Review corrections passed 20 focused recovery tests and 109 split-publication regression tests. Pinned actionlint and the authenticated read-only zizmor audit passed with zero new findings. Real writes remain disabled until an approved hosted Security-clearance adapter, caller admission and repository qualification exist. No FrontComposer changes, dispatch or push.

- Added the restricted recovery role and separate read-back. The first independent rerun passed 12 focused and 101 regression tests. Pinned actionlint and authenticated read-only zizmor passed with no new findings. No hosted Security clearance adapter is supplied.

## Plan Change Log

## Review Triage Log

| Finding | Verdict | Route | Evidence |
| --- | --- | --- | --- |
| Non-skipped failure outcomes | high | patch | The shared parser drops additional completed provider conclusions and eligibility fails to recognize those authenticated non-skipped publishers in recovery. |
| Authenticated publisher identity | high | patch | Recovery can admit a marker as the sole trigger before an explicit original reusable-closure mismatch is applied. |
| Embedded CI-copy authentication | high | patch | The raw handoff can be marked present without its CI copy's claimed digest binding or after an independently observed mismatch. |
| Custody on malformed archives | high | patch | A successful ledger download can be labeled API-unavailable after parsing fails and its raw envelope is discarded. |
| Selected verifier and ledger binding | high | patch | A same-repo verifier coordinate does not establish relation to the original Release if its bound ledger is absent, and unchecked nested ledger fields can mark malformed bytes present. |
| Draft retargeting between writes | high | patch | The reserved key is validated before an upload loop but not before the next write after externally observable drift. |
| Verifier documentation hashes | medium | patch | A previous table described its own containing commit as the verifier revision, but shared helpers change here. Relabel those earlier digests as historical and retain current exact hashes separately. |

## Design Notes

Use fixed-method and fixed-host write ports. The repository immutability setting requires admin-read outside runtime scope, so check the finalized release itself and fail closed. No verifier credential gains mutation rights. The retained original bytes may require restricted custody outside this action.

## Verification

- Focused: `run-with-temp env PYTHONDONTWRITEBYTECODE=1 uv run --no-cache --python 3.12 --with PyYAML==6.0.3 python -m unittest discover -s Github/split-publication/tests -p 'test_incident_recovery*.py'`.
- Regression: same command without `-p`. The unmodified base passed 89 tests.
- Run the pinned actionlint/zizmor audit and public API check. Report simulated read-back separately from live immutable verification.
