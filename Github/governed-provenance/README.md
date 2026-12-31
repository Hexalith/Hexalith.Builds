# Governed Workflow Provenance GitHub Action

## Overview

This composite action proves what a governed Hexalith CI or Release run actually
executed. It validates the running job against the approved Hexalith.Builds
reusable-workflow identity, walks the bounded static `uses:` closure of that
workflow inside an immutable Builds checkout, hashes every Builds-owned source,
and records every third-party action as a pinned 40-hex coordinate.

It is used by the BUILD-REL-1 / GOV-1 governed paths in `domain-ci.yml`,
`domain-ci-v2.yml` and `domain-release.yml`. The action reads no secret, contacts no network service,
and never decides whether a release may publish. Callers own their evidence
logic; this action only supplies provenance.

## Functionality

1. **Identity validation.** `job.workflow_repository`, `job.workflow_sha`,
   `job.workflow_ref`, and (when the runner provides it) `job.workflow_file_path`
   must all resolve to the declared governed workflow at `builds-execution-sha`.
2. **Closure collection.** Starting from that workflow, every `uses:` edge is
   followed through composite actions. Builds-owned sources are read from the
   approved checkout and hashed, together with every helper file in the
   composite's subtree, including nested directories. A nested Python package,
   shell library, or JavaScript entrypoint executes exactly like a top-level
   helper, so it is hashed and it counts toward the source ceiling. Only
   never-tracked build output (`__pycache__`, `node_modules`, `.git`, `.pyc`) is
   excluded.
   V2 also explicitly binds `Github/run-module-integration/run_module_integration.py`,
   which its `run:` steps execute directly. Missing source refuses evaluation;
   changed source invalidates the authorized digest. The legacy helper mapping is
   unchanged, and legacy and v2 workflow identities/digests are not interchangeable.
3. **Projection.** The result is serialized canonically and reduced to a single
   `closure_digest`, so any change to any byte in the closure changes the digest
   a consumer previously accepted.

There is exactly one serialization of the emitted document: compact, sorted,
ASCII-escaped JSON with no trailing newline. The file at `provenance-path`, the
`provenance-json` output, and the bytes covered by `provenance-sha256` are all
that same byte string, so a consumer can hash the artifact it received and
compare it directly with the emitted digest.

The collector fails closed rather than guessing. It rejects tags, branches,
expressions, `docker://` references, Docker actions, sources outside the
approved checkout, cycles, and anything that exceeds the AD-13 depth, source
count, or byte ceilings.

It implements a deliberately closed YAML subset instead of importing a YAML
package: GitHub-hosted runners carry no guaranteed YAML dependency, and an
ambiguous parse must fail rather than silently drop a `uses:` edge.

## Usage Example

```yaml
      - name: Checkout approved Builds actions
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: Hexalith/Hexalith.Builds
          ref: ${{ inputs.builds-execution-sha }}
          path: .hexalith/builds-execution
          persist-credentials: false

      - name: Evaluate governed workflow provenance
        id: governed-provenance
        uses: ./.hexalith/builds-execution/Github/governed-provenance
        with:
          stage: ci
          builds-execution-sha: ${{ inputs.builds-execution-sha }}
          workflow-path: .github/workflows/domain-ci.yml
          candidate: ${{ inputs.candidate-commit }}
          # The four dependency-policy coordinates are all-or-nothing. The governed
          # domain workflows always pass all four, so this example does too; passing
          # a subset is rejected rather than treated as an unpolicied run.
          dependency-policy-repository: ${{ inputs.dependency-policy-repository }}
          dependency-policy-path: ${{ inputs.dependency-policy-path }}
          dependency-policy-commit: ${{ inputs.dependency-policy-commit }}
          dependency-policy-sha256: ${{ inputs.dependency-policy-sha256 }}
          # When supplied, the evaluated closure digest must equal this value exactly.
          expected-evaluator-digest: ${{ inputs.expected-ci-evaluator-digest }}
          output: .hexalith/ci/governed/ci-workflow-provenance.json
```

Only `dependency-policy-*` and `expected-evaluator-digest` are optional at the
action boundary. `domain-ci.yml` and `domain-release.yml` require all of them
from a governed caller, so a governed module always passes the full set.

## Inputs

| Input | Required | Default | Description |
|-------|----------|---------|-------------|
| `stage` | Yes | - | Governed stage the provenance is produced for: `ci` or `release`. |
| `builds-root` | No | `.hexalith/builds-execution` | Path of the approved Hexalith.Builds checkout that defines this job. |
| `builds-execution-sha` | Yes | - | Exact approved Hexalith.Builds commit resolved for the reusable workflow. |
| `workflow-path` | Yes | - | Repository-relative path of the governed reusable workflow. |
| `candidate` | Yes | - | Exact candidate commit every governed phase consumes. |
| `dependency-policy-repository` | No | `''` | Normalized `github.com/owner/repository` identity owning the active dependency policy. |
| `dependency-policy-path` | No | `''` | Repository-relative path of the active dependency policy. |
| `dependency-policy-commit` | No | `''` | Exact 40-hex commit of the active dependency policy. |
| `dependency-policy-sha256` | No | `''` | Exact 64-hex SHA-256 of the active dependency-policy bytes. |
| `expected-evaluator-digest` | No | `''` | Caller-declared evaluator-authorization digest. When set, the evaluated closure digest must equal it exactly. |
| `output` | No | `.hexalith/release/governed/workflow-provenance.json` | Path the provenance document is written to. |

The four dependency-policy coordinates are all-or-nothing: declare all of them
or none. A partial coordinate is rejected so an incomplete claim cannot look
complete.

`expected-evaluator-digest` is enforced, not merely recorded. If the closure the
action evaluates is not byte-identical to the closure the caller authorized, the
action fails closed instead of emitting a provenance document that pairs an
authorized digest with an unauthorized closure.

## Outputs

| Output | Description |
|--------|-------------|
| `provenance-path` / `provenance-sha256` | The emitted document and the SHA-256 of its exact bytes. |
| `provenance-json` | The complete document as compact canonical JSON, byte-identical to the file at `provenance-path`. |
| `candidate` | Exact candidate commit recorded in the provenance. |
| `closure-digest` | Canonical digest of the whole evaluated closure. |
| `reusable-repository` / `reusable-workflow-path` / `reusable-commit` / `reusable-blob-sha256` | Identity and blob hash of the reusable workflow that executed. |
| `actions-json` | Canonical JSON array of the Builds-owned composite sources. |
| `external-actions-json` | Canonical JSON array of the pinned external action coordinates. |

## Emitted Document

The document uses the `hexalith.builds-governed-provenance.v1` schema and
contains the stage, generation timestamp, candidate commit, caller run identity,
the closure (reusable workflow, local composite actions, composite helper files,
external action coordinates, and the closure digest), the dependency-policy
projection, and the expected evaluator digest.

Everything except `generated_at_utc` is deterministic: the same closure always
produces the same canonical bytes and the same digest.

## Prerequisites

- The job must have checked out the approved Hexalith.Builds commit at
  `builds-root` before this action runs.
- Every `uses:` reference reachable from the governed workflow must be a literal
  lowercase 40-hex commit or a local `./.hexalith/builds-execution/...` path.
  See `ci-cd-standards.md`, "Governed closure exception".
- Python 3 must be available on the runner. `ubuntu-latest` provides it.

## Tests

`Github/governed-provenance/tests/test_governed_provenance.py`, run by
`Tools/test-governed-provenance.ps1` and by this repository's own CI. The suite
evaluates both shipped governed workflows end to end, so a reference that stops
being resolvable fails the pull request rather than a release.

## Standalone publication workflows

`workflow-mode: standalone` opts into a caller-owned publishing workflow while
preserving the default reusable-workflow identity rules. GitHub's actual
`github.workflow_ref` and `github.workflow_sha` must identify the caller and
exact candidate. The collector verifies the source workflow and every local
Builds action/helper against their immutable Git blobs, applies the same bounded
closure rules, and records both repository revisions. Mutable or unverifiable
closure edges fail before artifact preparation. Existing reusable outputs and
identity refusal remain unchanged.

`source_workflow_gates.py` accepts repeated caller-owned `--workflow` filenames.
It queries every exact-main-source push run without filtering for success,
selects the latest run number and attempt across all pages, rereads that run,
and requires its exact workflow/source identity and completed success. Missing,
failed, skipped, pending, malformed or changing attempts refuse admission and
retain JSON observations. Conditional jobs inside a successful workflow do not
become additional required gates.

The CLI evidence destination must resolve inside its current workspace. Recovery
state and provenance file arguments must resolve inside the selected source
workspace. Absolute paths inside that boundary are supported; traversal and
symlink escapes are refused before accessing the destination.

`execution_identity.py` binds recovery to the unique literal
`HEXALITH_BUILDS_EXECUTION_SHA` approved by the source `release.yml`. Capture and
verification compare the actual Builds checkout, helper Git blobs, source
workflow bytes and reproducible standalone closure; retained provenance changes
invalidate prepared state. Source-pinned build props need not move to the
execution checkout.


Candidate policy issuance uses `candidate_policy.py` from the exact OIDC-bound
Builds reusable workflow source. It selects PR committed merge results or the
independently authorized release dispatch revision through authenticated GitHub
API reads, then requests an OIDC audience bound to the immutable payload digest.
It writes a private envelope for transport, not an unsigned authority snapshot.
Retries preserve the original workflow decision and use new producing run/attempt
identities; reopened/retargeted requests cannot reuse an older workflow run. The
runtime verifies the signature and rechecks all current state independently.
Same-commit nested reusable workflows and the candidate issuance helper are
included in the governed source closure. Consumer-checkout actions remain refused.
These fixtures and helper changes enroll no live issuer or publication authority.

## Candidate enrollment

On 2026-12-27 the owner retained HXP301 and the two candidate workflows
as supported APIs under the CiCd AD-20 and Story 27-1 exception. Preserve
their helper closure in governed_provenance.py. Ordinary CI stays separate.

The Builds workflow commit owns candidate-enrollment.json. It starts empty.
Each exact repository key maps to ModuleId, ReviewerId (numeric GitHub user),
ReleaseActorId (existing dispatch authority), PullRequests (boolean),
IsolatedProjects (nonempty repository-relative project paths), ToolVersion
(exact released CLI), Artifacts (the complete independent runner inventory)
and Suite (approved package profile, configuration, source and binary pins).
The immutable release resolves the workflow commit externally. CiCd must
independently approve that SHA and render candidate-caller.yml.in byte for byte.
Never accept a revision, trust file, inventory or reviewer from the module.

Require the candidate-policy environment in the calling repository with only
the enrolled required reviewer, self-review allowed, administrator bypass off
and selected deployment branches. Initially permit main only. For each waiting
issuer use Approve and deploy with the exact comment
`candidate-policy RUN_ID/ATTEMPT` using decimal Actions IDs. Review the
new issuer again on retry. A prior approval cannot identify the new job.
Require deployment status linked to that job. Missing API visibility or
protection metadata blocks the gate. Never add write access to compensate.
PR enrollment also requires a blocking merge-time check of the same decision.
This repository supplies no live enrollment, merge or publication authority.

### Provisioning the Memories worker

After Platform acceptance and separate publication approval, deliver
`memories.policy.json`, `buildsAdoption.zip`, `integrationQualification.zip`
and `platformAcceptance.zip` together under `Tools/tool-qualification/` in one
reviewed commit on protected Builds `main`. Preserve the exact issuer ZIPs.
Review all four files for public release using the Platform guide at
`eng/tool-qualification/README.md`. Never include private material or fixtures.

The controller reads all four files at one commit through the Contents API.
It checks the candidate SHA, workflow SHA, tool version, archive hashes,
signatures, issuer runs, artifact metadata and active Platform publications.
It compares the files again after staging, before launch and before validation.
Verify the job can read the public files and metadata in both repositories
before activation. Missing or changed inputs, redirects and denied reads
stop the job. There is no fallback to Actions ZIP downloads.

The worker setup installs only `policy.json` and the three ZIPs in a new
root-owned `/etc/hexalith/tool-qualification`. It checks read access without
worker write access. Separately, a fresh NuGet restore uses the Builds
`NuGet.ci.Config` and exact package downloads. The 14 released archive
SHA-512s and both catalog-versioned Linux x64 Aspire tools must verify before
the cache is copied to the worker. Candidate packages stay in the private
attempt feed. Neither the trust directory nor the cache enters diagnostics.

Run `run-with-temp pwsh -NoProfile -File Tools/test-governed-provenance.ps1`
from Builds for the offline cases.

### Execution and evidence

The dedicated integration job requires a disposable Linux host with a
separate unprivileged user, a working rootless Docker installation and no
access from that user to the host engine. Provisioning fails closed if any
prerequisite is missing. The worker consumes read and OIDC capabilities once
through an anonymous pipe before starting candidate processes. The controller
validates from a separate tool installation. Before launch it generates a
fresh 32-byte key. The runner receives it on the existing single-read pipe.
The tested processes receive no key. The worker transports the sealed first
observation to the controller, which verifies HMAC-SHA256 and the exact job
context before creating its private protected-candidate directory. Keep that
directory outside the checkout, evidence uploads and worker account. Never
upload the key. After cleanup the controller authenticates the original again,
compares candidate-producer.json and supplies only original member and aggregate
identities to the gate. The validator verifies the envelope through its own
pipe and controller-only file. Unavailable proof denies the decision.

CandidateSuiteEnrollment defines the Suite fields. Use bare lowercase SHA-256
for tracked inputs, runtimeconfig and deps files. Use sha256-prefixed DLL
identities in EntryIdentities for the test executable and external process
entries, base64 SHA-512 for ReleasedArchives and immutable Linux/amd64 image
pins by resource. Measure these inputs independently for the reviewed revision.
The candidate-observations-v1.json test vector contains synthetic values and
cannot authorize a run. Keep candidate-enrollment.json empty until approval.

The controller keeps classified v1 documents, producer evidence and a redacted
cleanup report. Leftover
counts and the first execution outcome survive the independent cleanup retry.
A missing independent producer, tool or suite proof still denies acceptance.

Before PR opt-in, the merge authority must call CandidateGateClient.RecheckMergeAsync
with the archived issuance and previously validated binding at the actual
decision. Require the exact successful attempt, current merge commit and
ordered base/head pair. A changed pair or epoch requires a new run.
