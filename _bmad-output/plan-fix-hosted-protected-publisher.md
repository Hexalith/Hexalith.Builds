---
title: Wire hosted protected publisher
type: bugfix
ticket: ''
created: '2026-12-06'
status: built
baseline_revision: '6fadd43e76b028bb60b039b74263d51dd55eb503'
route: full
route_source: auto
risk: high
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context: ['Github/split-publication/README.md', 'Github/publish/action.yml', 'Tools/ci/README.md', '.github/workflows/ci-cd-standards.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The hosted `publish-domain-release` action stops at deliberate stubs for NuGet credential exchange and start-marker acknowledgment. The offline proof does not cover the wiring to either hosted action.

**Approach:** Bind the already verified publisher contract to pinned platform actions. An offline test executing the actual composite with fake external steps must prove it can reach the writer through the ordered, run-bound gates and that refusal paths make no product writes.

## Boundaries & Constraints

**Always:** Verify exact candidate and CI bytes, seal, and authorize before requesting OIDC. After exchange, probe fresh destinations and authenticate acknowledgment of the exact create-only run-bound marker before writing. Retain terminal evidence on failures. Use only the temporary key emitted by the pinned login and keep it out of disk state, evidence, trace output, and unrelated requests.

**Never:** Edit FrontComposer or existing workflow files, change repository release gates or an accepted execution pin, dispatch, obtain live publication credentials, publish externally, or push. Independent post-release verification and recovery stay out of scope.

## I/O & Edge-Case Matrix

| ID | Scenario | Input / State | Expected Output / Behavior | Error Handling |
| --- | --- | --- | --- | --- |
| AD-19 | Valid hosted path | Verified snapshot and permitted account, temporary key, clean fresh probes, exact marker receipt | Writes only sealed bytes and produces terminal evidence | Qualify with fakes only |
| AD-19 | Gate or replay | Invalid inputs, denied policy, or repeated run | No login and zero product writes | Terminal unpublished evidence when on-runner |
| AD-15/19 | Missing start acknowledgment | Login fails, collision occurs, upload fails, or artifact ID, digest, member or run binding disagrees | Zero product writes | Terminal unpublished evidence |
| AD-15 | Failure after start | Marker confirmed, then product write fails | Terminal result preserves started state, retained evidence, and any known draft ID | Do not swallow product failure |
| AD-17 | Publisher digest changes | New fixed action bytes | Regenerate the literal v4 golden from the same deterministic test scenario and independently verify its seal | Treat drift as regression |

</frozen-after-approval>

## Code Map

- `Github/publish-domain-release/action.yml` — replace the stub path with fixed prepare, NuGet/login, collision/marker preparation, create-only upload, acknowledged publish, and terminal steps. Reuse the repository’s pinned NuGet/login and upload-artifact revisions. Gate each step on its predecessor outputs and success. Keep existing action surface compatible.
- `Github/split-publication/{protected_publisher,protected_action,publication}.py` — extract common authorized preparation and read-only collision probing from existing functions so the hosted and fake paths share them. Stage only verified bytes and closed metadata in a fresh private runner directory, bind them to trusted step outputs and the current run, and verify on reload. Use the existing exact-byte writer. Encode the fixed hosted NuGet request in the service’s required multipart form without changing the package bytes or altering legacy caller behavior.
- `Github/split-publication/handoff.py`, `archive_scan.py`, and `publication.download_archive` — reuse marker/result wire schemas and bounded artifact verification. Check authenticated GitHub artifact ID, expected name, run and candidate, archive digest, and exact sole marker bytes before mutation. No untrusted artifact redirect may receive the token.

## Tasks & Acceptance

**Execution:**

- [x] `Github/publish-domain-release/action.yml` and the split helper — implement the fixed, fail-closed hosted sequence with evidence retained across step failures.
- [x] `Github/split-publication/tests/` — exercise the actual composed step order with fake login, upload, readback and product transport. Keep the existing in-process proof and pin the new v4 golden.
- [x] `Github/split-publication/README.md` — replace the stub caveat with the fixed caller permissions, trusted-input boundary, and what the offline proof covers.

**Acceptance Criteria:**

- When the pinned login runs, the verified preparation for this run authorized its selected NuGet user. Its credential never appears in persistent handoff data.
- When the writer is entered, fresh post-exchange probes and the readback of the exact upload have both passed for the same attempt, and the writer uses only authorized bytes.
- When an intermediate step fails, the composite remains failed and retains the appropriate terminal evidence separately from the marker.

## Implementation Notes

- The prior revision passed 57 tests. The hosted wiring passed 20 focused tests and 63 split-publication tests using Python 3.12.13 and the repository-pinned PyYAML 6.0.3. The pin is needed by the shared composite runner for the new integration tests. Both commands were run in offline disposable environments.
- After the quick-review patch, the final tests passed with 20 focused tests in 19.150 seconds and 63 split-publication tests in 20.245 seconds. The validated local commit is `aff101d6f16d60db1af2a7a770ed0a219d995dc7`, with parent `6fadd43e76b028bb60b039b74263d51dd55eb503`. The artifact and helper digest record was derived from committed blobs. No existing workflow or accepted pin changed, and no credentials, dispatch, publication, or push were used.

## Plan Change Log

## Review Triage Log

- Quick review found one hosted push wire-protocol omission and two platform semantics to describe accurately.

| Verdict | Route | Evidence |
| --- | --- | --- |
| high | patch | NuGet.org requires the third-party protocol header in addition to the documented multipart body. Assert the exact value in the hosted transport fake. |
| false | scope | A fresh probe that observes an existing version denies before writing. It cannot prove the absence of an unindexed push from a concurrent external writer; the matrix verifies observed probe collisions and treats a later 409 as a write failure, not success. |
| medium | patch documentation | The approved pinned login masks the key and uses the runner-owned step-output file. The publisher does not copy it to persistent or uploaded state and only the write phase receives the raw step output. Distinguish those two kinds of state. |

## Design Notes

The composite makes the same decisions as the in-process fake seam and owns the cross-step state. A marker filename or successful action status alone cannot acknowledge it. The prior-base account binding remains authoritative and does not come from a mutable variable. Native adapter implementation and offline proof do not amount to hosted release acceptance.

For fresh hosted collision checks, the GitHub [release-by-tag endpoint](https://docs.github.com/en/rest/releases/releases#get-a-release-by-tag-name) covers published Releases. Include draft visibility using the authenticated [release list](https://docs.github.com/en/rest/releases/releases#list-releases). The [NuGet push contract](https://learn.microsoft.com/en-us/nuget/api/package-publish-resource#multipart-form-data) requires the unchanged package as the first multipart item. The pinned [NuGet login](https://raw.githubusercontent.com/NuGet/login/8d196754b4036150537f80ac539e15c2f1028841/action.yml) and [artifact upload](https://raw.githubusercontent.com/actions/upload-artifact/cf430e030ddbb5b0abf93d22962f4752f3646cd9/action.yml) declare their key and receipt outputs.

## Verification

- `run-with-temp env PYTHONDONTWRITEBYTECODE=1 python3.12 -m unittest discover -s Github/split-publication/tests -p 'test*publisher*.py' -v`
- `run-with-temp env PYTHONDONTWRITEBYTECODE=1 python3.12 -m unittest discover -s Github/split-publication/tests -v`
- `git diff --check`, parse composite manifests, and validate the exact commit message with the pinned commitlint before recording the local SHA.
