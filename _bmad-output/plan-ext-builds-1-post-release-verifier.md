---
title: 'EXT-BUILDS-1 — Verify original release evidence without write authority'
type: feature
ticket: ''
created: '2026-12-06'
status: built
baseline_revision: 'aff101d6f16d60db1af2a7a770ed0a219d995dc7'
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
  - NuGet.ci.Config
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The hosted publisher supplies the original release artifacts. Builds has no read-only action to verify them independently of candidate code, later branch contents, or the publisher's conclusions.

**Approach:** Implement a fixed-role Builds verifier for FrontComposer AD-12/15/16/17/18/19. Success means independently authenticated reads produce typed facts suitable for Stories 17.6 and 17.8, without granting write capability or introducing a new durable record.

## Boundaries & Constraints

**Always:** Authenticate the verifier's own prior-base authorization separately from the historical Release policy. Inspect original raw archives before extraction. Keep present, verified absent, and inconclusive distinct. Retain independently authenticated publisher facts when other evidence fails.

**Never:** Execute candidate code, resolve executable helpers from a checkout or mutable ref, bootstrap an executable verifier, request OIDC or write credentials, mutate GitHub/NuGet, ship an alternate ledger/classifier, or change FrontComposer. Incident-recovery action and its 12-slot writer are the next ticket, not part of this one.

## I/O & Edge-Case Matrix

| Trace | Case | Expected observable result |
| --- | --- | --- |
| AD-12/16 | Verifier on a later approved commit, Release on a different historical pin | Use exactly one authorized post_release row with no reusable. Resolve verifier policy at authenticated head first parent or event.before for replay. Preserve separate historical policy identity. |
| AD-15/17/19 | Matching Release, CI, Quality, manifest, authorized provenance, immutable assets, and signed NuGet bytes | Emit independently verified run, artifact, provenance, asset, package and signer facts. |
| AD-15 | Authenticated start marker, no external bytes, required archive missing | Emit start, observed absence and missing artifact together. The FrontComposer classifier can preserve Priority 1 instead of misclassifying as missing-artifact. |
| AD-15 | Replay, mismatched CI copy, deferred-sentinel mixture, stale closure, duplicate evidence, altered bytes, signer failure, or unavailable API | Fail verification with bounded typed facts. Never use a later SHA, silently replace an input, or report verified absence on transport failure. |
| AD-18 | Every outcome | The external transport records only authenticated reads. Local outputs carry no token, raw provider error, publication permission, or durable ledger decision. |

</frozen-after-approval>

## Code Map

- `Github/split-publication/{protected_publisher,handoff,manifest,cryptographic_attestation,archive_scan}.py` — reuse candidate, CI copy, marker, v3/deferred, manifest, provenance and archive validators. Use original authenticated Release context, not the verifier's GitHub SHA.
- `Github/split-publication/{publication,graph}.py` — reuse bounded downloads and committed object inspection only. Keep the read transport separate from publisher mutation methods.
- `Github/lib/package_archive.py` and `NuGet.ci.Config` — reuse bounded child-process controls and the committed NuGet.org trust configuration. The existing generic verifier and rooted ZIP member checks alone do not prove repository signer identity.
- FrontComposer GOV-1 architecture and 17.8 draft define the integration contract. FrontComposer's existing release_disposition is legacy. Do not copy it or claim the new action already produces its final ledger row.

## Tasks & Acceptance

- [x] `Github/verify-published-release/action.yml` and `Github/split-publication/post_release_action.py` — add a fixed role with closed Release and verification coordinates, environment-marshalled inputs, pinned in-action helpers and sanitized outputs. No write operation or mutable checkout.
- [x] `Github/split-publication/post_release.py` — authenticate both policy identities, exact runs and original artifact bytes. Inspect independently available marker, publisher evidence and external byte facts even when primary evidence is missing. Bind assets to exact names, hashes, candidate and immutable Release state.
- [x] `Github/split-publication/repository_signature.py` — use pinned, pre-provisioned SDK 11.0.100 with a bounded credential-free child process, explicit committed trust config and allowed fingerprints. Require successful crypto, exact expected package identity, repository role and canonical NuGet.org source. Compare every normalized non-signature member separately.
- [x] `Github/split-publication/tests/test_post_release_verifier.py` — test the matrix using recorded reads and a transport that rejects any non-GET attempt. Add a real signature-negative test and replay exact retained public NuGet-signed bytes for the known-positive SDK check. Parser fakes do not count as cryptographic proof.
- [x] `Github/split-publication/README.md` — document the read-only interface and which facts the future FrontComposer caller owns. Record the candidate SHA, lineage, action/helper blob hashes and verification commands. Do not claim EXT-BUILDS-1 accepted.

## Implementation Notes

- Local implementation commit: `efb3d9fab584525ff4c156a4a93891ae78723bea`. Commitlint 21.3.0 passed and the public API check on that exact revision found no removals.
- Final review corrections passed 26 focused tests and 89 split-publication regression tests. Pinned actionlint and the authenticated read-only zizmor audit passed with zero new findings. No hosted dispatch, publication, workflow caller edit, or pin change.

- Implemented the fixed GET-only action, original evidence authentication, and genuine repository-signature verification. The initial focused and regression runs passed 17 and 80 tests. The pinned workflow lint reached the online composite audit and stopped because no audit token was available. No hosted qualification was run.

## Plan Change Log

## Review Triage Log

| Finding | Verdict | Route | Evidence |
| --- | --- | --- | --- |
| Draft visibility | high | patch | The same repo's publisher documents that tag lookup and a read-only list miss drafts. Neither proves absence after a possible product write. |
| Successful planned publisher without marker | high | patch | A missing start step skips the existing check and absence can then pass despite an enabled non-null plan and successful publisher. |
| Closure and called run workflow | high | patch | Policy-based byte authentication is the AD-12 trust root, but historical called references are not compared to the exact runtime pin and the fixture has placeholder YAML. Bind original API reusable identity, and make the positive fixture represent the reviewed caller and actions. |
| CI and Quality timing | high | patch | Success at verification time does not establish that the exact named attempt already succeeded during the original Release source-selection job. |
| Terminal auxiliary member erases result | high | patch | Valid run-bound result is parsed before the manifest/provenance member checks but discarded together with a malformed auxiliary. |
| Archive and network exceptions | high | patch | Corrupt compressed members and partial transport responses can escape per-fact containment. |
| New owner list as fallback | high | patch | Historical policy reload can fail after CI authentication; the newer verifier-policy owner list is not eligible. |
| Run-level approvals after rerun | high | patch | The endpoint is not attempt-scoped; matching attempt 1 by the attempt endpoint is insufficient if the run was rerun. |
| Ledger-input projection | high | patch | Gate literal, exact evaluator definition digest and independent actor/environment facts are absent or collapsed. Emit facts only, not a ledger classification. |
| Deferred success without external observation | high | patch | Neither off-main early return nor missing destination version establishes external absence. Keep the sentinel but make observation inconclusive and prevent zero-problem success. |

## Design Notes

Use local typed facts, not a new ledger schema. Keep user-owned untracked plans in the primary Builds checkout untouched. Implement in the isolated worktree based on the verified SHA above. No existing workflow changes.

## Verification

- Focused: `run-with-temp env PYTHONDONTWRITEBYTECODE=1 uv run --no-cache --python 3.12 --with PyYAML==6.0.3 python -m unittest discover -s Github/split-publication/tests -p 'test_post_release*.py'`.
- Regression: same command without `-p`. The unmodified base passed 63 tests.
- Run the repository's pinned workflow/composite checks for the new action and report any unavailable verification separately from passing offline tests.
