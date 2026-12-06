---
title: Offline protected publisher contract
type: feature
ticket: ''
created: '2026-12-06'
status: built
baseline_revision: '2a7c80630e4fe2a13b322fd4c1d9410adf64fa9a'
route: full
route_source: auto
risk: high
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context: ['Github/split-publication/README.md', 'Tools/ci/README.md', '.github/workflows/ci-cd-standards.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** EXT-BUILDS-1 needs fixed publisher action roles. The existing split helper can write a local start marker without evidence of upload and can lose publisher-result evidence on failure.

**Approach:** Reuse the pinned Builds helper to prove the AD-15/17/19 publication boundary with offline fakes. Success is an exact ordered trace whose denial paths cannot reach a product writer, plus a verified handoff and a reproducible manifest seal.

## Boundaries & Constraints

**Always:** Start from the OD-3 implementation base above. Keep the candidate archive as data and treat authenticated run coordinates, raw bytes, and prior-base policy as independent inputs. Use only a local candidate revision. Report the full revision, ancestry, digests and exact test outcomes.

**Never:** Change the accepted execution pin, FrontComposer, existing workflows or release gates, tickets, post-release verifier or recovery. Do not push, dispatch, obtain live NuGet credentials, or publish externally.

## I/O & Edge-Case Matrix

| ID | Scenario | Input / State | Expected Output / Behavior | Error Handling |
| --- | --- | --- | --- | --- |
| AD-19 | Valid publication | Exact archive and CI copy, verified policy/approval and attestation, gate `true` | Verify bytes, seal and verify v4, authorize, exchange, recheck collisions, acknowledge run-bound marker, then write | Preserve terminal publisher evidence |
| AD-19 | Denial or replay | Gate denies, byte mismatch, rejected authorization, or repeated run | No credential exchange and zero product writes | Fail closed |
| AD-15/19 | Collision or marker failure | Post-exchange collision, marker upload error or invalid acknowledgment | Zero product writes | Preserve terminal unpublished result when the evidence sink is available |
| AD-15 | Failure after start | Marker acknowledged, product writer fails | Terminal result records started and unpublished, retains completed evidence | Propagate original failure |
| AD-15 | Handoff | Authenticated raw CI JSON, or verified absence | v3 plus unchanged CI copy, or sole deferred sentinel | Reject malformed or mismatched CI without falling back to deferral |
| AD-17 | Golden fixture | Deterministic same-repository v4 manifest | Independently checked literal seal and golden bytes | Treat drift as regression |

</frozen-after-approval>

## Code Map

- `Github/split-publication/split_publication.py`, `archive_scan.py`, `descriptor.py` — reuse bounded raw ZIP and exact inner-package validation. Do not authorize from a materialized directory, caller verdict booleans, or a second read of mutable inputs.
- `Github/split-publication/publication.py` — reuse exact prepublication policy, approval and anti-squatting checks; preserve collision checks and write transport. The fixed publisher must distinguish local marker creation from acknowledged upload.
- `Github/split-publication/manifest.py`, `attestation.py`, `cryptographic_attestation.py` — reuse v4 sealing, pinned verifier, authorized fallback and strict byte bindings. Compute AD-17 helper identity over the fixed publisher directory and record reachable shared helper digests separately.
- `Github/split-publication/handoff.py` — reuse marker/result and v3/sentinel shapes. Bind the CI projection to independently authenticated raw bytes at the fixed emitter boundary without changing legacy caller contracts.

## Tasks & Acceptance

**Execution:**

- [x] `Github/verify-publication-candidate/action.yml`, `Github/publish-domain-release/action.yml`, `Github/emit-release-handoff/action.yml` — add fixed roles, no general command selection. Use the existing split helper tree as pinned executable implementation.
- [x] `Github/split-publication/` — orchestrate from a verified byte snapshot, require collision and upload receipt before any product write, and emit the closed terminal record across failure paths. Bind handoff evidence to exact Release and CI coordinates.
- [x] `Github/split-publication/tests/` — add offline fake tests and the v4 golden fixture. Exercise the positive trace as well as replay, denial, collision, marker error, failure after start, and handoff exclusivity.

**Acceptance Criteria:**

- When the fixed publisher runs, only its authorized byte snapshot can reach the writer, and only after acknowledgment of the marker for that same Release attempt.
- When the fixed handoff role emits v3, the companion CI bytes equal the authenticated input without normalization.
- When the candidate revision is recorded, it descends directly from the nominated base and can be verified without changing any FrontComposer authority.

## Implementation Notes

- The exact base passed 43 tests. The initial implementation passed 12 focused tests and 55 total on Python 3.12.13. Focused behaviors use the exact bytes, strict schema helpers and injected network boundaries. The hosted publisher adapter fails closed without exchange or marker acknowledgment wiring. No workflow activates the role.
- After quick-review fixes, the final implementation revision is `6fadd43e76b028bb60b039b74263d51dd55eb503`. Its parent is the exact nominated base. The final focused and full split-publication checks passed with 14 and 57 tests respectively. Commitlint accepted the exact local commit message. No workflow, ticket, execution pin, or release gate changed.

## Plan Change Log

## Review Triage Log

- Quick pass found five defects to fix in this slice. Four observations concern later platform or product qualification. The missing digest record is a reporting item.

| Verdict | Route | Evidence |
| --- | --- | --- |
| high | patch | The wire publisher commit is the candidate, while the prior-base authority may name the earlier identical publisher blob. Compare the three semantic fields after validating the exact policy row. |
| high | patch | AD-9 uses the helper version string digest, not the AD-17 helper content digest, in fallback fingerprints. |
| low | deferred by scope | Attempt 2 is rejected before exchange, known same-attempt replays deny, and further races depend on the create-only marker port. The asked-for invariant is zero additional product writes, not an atomic pre-exchange credential lease. Hosted replay and concurrency are not qualified here. |
| high | patch | Without an authenticated CI head, a real artifact listing for an unrelated CI run can produce a false deferred sentinel. |
| medium | patch + follow-on | Require the candidate coordinate after builder success. Independent verification of product versions and publisher archive artifact metadata belongs to the separate post-release delivery, not the offline CI-copy proof. |
| high | patch | Require an independently acquired, run-bound artifact listing before the fixed emitter prepares its upload. |
| high | patch | A valid draft ID must reach terminal evidence even if the create response omitted its upload URL. |
| medium | deferred by scope | The offline writer trace verifies the input bytes and exact outgoing asset buffers. It does not qualify hosted asset readback or replace the post-release verifier. |
| medium | deferred by scope | The existing package byte comparison is reused, and the synthetic signed ZIP does not claim cryptographic validation of a hosted NuGet repository signature. |
| false | reporting | The task requests helper digests at the resulting SHA. The immutable Git blob digest report is generated after the local commit, without self-reference in the patch. |

## Design Notes

Keep the legacy dispatcher and governed workflows compatible. Make only the fixed publisher path use the strict ordering and expose network/credential/artifact boundaries to fakes. A successful local proof is not AD-16 policy admission or G-8 approval.

## Verification

- `run-with-temp env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s Github/split-publication/tests -p test_protected_publisher.py -v` — focused offline tests.
- `run-with-temp env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s Github/split-publication/tests -v` — existing and added tests together.
- `git diff --check` and repository-pinned commitlint on the exact candidate message before a local commit. Verify the commit parent and Builds anchor via Git, and hash action/helper blobs at the resulting SHA.
