---
title: 'EXT-BUILDS-1 — Verify Security clearance before every incident-preservation write'
type: feature
ticket: ''
created: '2026-12-06'
status: built
baseline_revision: 'b834fa6293634dd59a98cfebb8a605809b0f31ac'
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
  - _bmad-output/plan-ext-builds-1-incident-preservation.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

The EXT-BUILDS-1 baseline verifies a scope-only offline response once and deliberately disables the hosted action. Add the Builds receipt adapter and mutation guard so an offline AD-15 recovery succeeds only with an exact Security signature and a separate valid AD-18 production review, and all invalid-clearance fixtures prove zero unauthorized writes.

## Boundaries & Constraints

**Always:** Security reviews a frozen, exact-byte packet for the full GitHub Release audience, including any quarantined originals. An unreviewable or non-disclosable byte holds the whole operation in restricted custody. Use the recovery's AD-12 first-parent authorization for issuer roots and closure identity. Preserve original AD-15 eligibility, independent read-back and append-only recovery behavior.

**Never:** Treat production review, caller input, replay artifacts or a historical branch tip as Security clearance. Do not upload a packet to solicit approval, execute candidate code, add secrets or OIDC, or mutate non-incident state. Keep the hosted entry point write-disabled. Do not change FrontComposer, CiCd, pins, gates or GitHub settings. No dispatch, commit or push.

## I/O & Edge-Case Matrix

| Trace | When | Then |
| --- | --- | --- |
| AD-12/18 | Either approval is absent, signature is invalid, or the issuer is not trusted by the prior base | Send no mutations. |
| AD-12/15 | A receipt differs in either run/attempt, repository/owner, audience, candidate, closure, tag or exact asset set | Send no mutations. Include omissions, name aliases, same-size byte changes and the generated incident document. |
| AD-15 | Clearance is missing, malformed, expired, revoked or replaced just before reserve, draft, an upload or finalize | Send no request at that boundary or later. Preserve exactly the already written prefix. Do not retry or clean up. |
| AD-15 | Both gates pass and stay valid | Send only the expected reserved ref, draft, uploads and finalize. Require independent immutable byte read-back. |
| AD-15/18 | The run crashes or recovery is re-run | Reject a recovery rerun. A fresh dispatch needs its own receipt and must inventory former partial state. |

</frozen-after-approval>

## Code Map

- `incident_recovery_action.py` in `Github/split-publication/` authenticates the recovery policy and production review. Retain the selected closure digest in the authorized context. Collect once and retain the generated observation time and immutable byte buffers. Reuse its live destination check.
- `post_release_reads.py` already provides no-cache authenticated GETs and exact-commit regular-blob reads. Reuse these for the fixed `refs/heads/security/incident-clearance`, per-attempt `clearances/v1/<release-key>/<recovery-key>.json` and required `clearances/v1/revoked-keys.json`. Read both from one resolved tip and confirm the ref still names it. Missing status data is a denial.
- `incident_recovery_store.py` has one mutation chokepoint, `Store._send`. Require the guard for every transport call while keeping the existing pre-reservation inventory and live-main checks and the reserved ref/draft checks. Do not change independent `read_back`.
- `cryptographic_attestation.py` shows how to call a bundled Node verifier with a narrow environment and timeout. Use the platform Ed25519 primitive, with no package installation or downloaded code.

## Tasks & Acceptance

- [x] `Github/split-publication/incident_clearance.py` and its bundled signature helper — validate the closed trust member of the authenticated AD-12 policy, and the closed canonical receipt and revocation documents. Verify the signed issuer/key, decision, time window and canonical scope digest. Bind GitHub host, slug, repository/owner IDs, Release audience class, original/recovery workflow paths and attempt pairs, recovery head/closure, candidate, reserved tag and ordinal asset name/size/SHA-256 list. Reject duplicate or case-colliding names. Require preparation ≤ issue ≤ current time < expiry and a lifetime of at most 30 minutes.
- [x] `Github/split-publication/incident_recovery{,_action,_store}.py` — use one frozen incident and receipt identity. Recheck live authority, clock and audience at every mutation and hash the exact current upload buffer. Reject any receipt swap. Keep the hosted entry point disconnected from the writer.
- [x] `Github/split-publication/tests/test_incident_recovery*.py` — cover the matrix with real fixture signatures, fake time, fixture-only GitHub reads and a recording writer. Vary each denial at every write boundary and assert the exact attempted request prefix.
- [x] `Github/split-publication/README.md` — document the receipt format and the still-open Security review delivery, terminal revocation enforcement and CiCd prior-base admission. Note that separate GitHub GET and mutation requests cannot recall an in-flight write.

## Implementation Notes

- The signer roster is defined by the closed `incident_clearance` member of the authenticated `eng/dependency-graph-policy.json` at the recovery first parent, not by a neighboring file. The signed scope and receipt identity remain exact-canonical. No live trust keys, revocation ref or workflow activation were configured.
- The mutation fixtures cover denied authority at each boundary, late audience and target drift, changed draft inventories, bad independent read-back and the immutable successful path. The current attempt keeps the same frozen packet and receipt identity throughout. Recovery reruns and old receipt replay remain rejected.

## Plan Change Log

## Review Triage Log

| Finding | Verdict | Route | Evidence and resolution |
| --- | --- | --- | --- |
| Audience and owner controls could change during receipt reads | High | Patch | Recheck the live AD-18 approval, main and repository audience inside the last clearance confirmation, after signature verification. Fixture changes audience during receipt acquisition. |
| Draft retargeting or unsigned asset added during clearance | High | Patch | Recheck the reserved target late and compare the entire final uploaded inventory again after byte verification. The late-insertion and retargeting fixtures stop before the affected write. |
| Finalize acknowledgment could return without independent proof | High | Patch | Require a distinct GET-only reader and prove the prepared expectation before returning. Bad independent metadata or bytes fail the operation even after a successful writer response. |
| Raw whitespace in signer roster | False | Clarified | The roster is a closed member of the authenticated prior-base policy, not a separately signed file. The policy's committed bytes and duplicate-free parse establish identity. The trust keys retain canonical IDs, order and Base64. Byte-canonical encoding applies to the two live documents and signature material. |
| Verifier environment omitted SystemRoot | Low | Patch | Preserve SystemRoot when present while excluding credentials and Node preload options. Verified by subprocess-environment fixture. |

## Verification

- `run-with-temp env PYTHONDONTWRITEBYTECODE=1 uv run --no-cache --python 3.12 --with PyYAML==6.0.3 python -m unittest discover -s Github/split-publication/tests -p 'test_incident_recovery*.py'`
- Repeat without `-p` for the split-publication regression suite. Run `git diff --check` and verify the hosted entry point remains disabled.

Final local checks at this implementation base: 32 focused recovery tests and 121 split-publication regression tests passed. `git diff --check` and `node --check Github/split-publication/incident_clearance_verify.cjs` passed. No live verification or activation was performed.
