# Split publication

Owner-controlled commands for the opt-in `split-publication-v1` mode of
`.github/workflows/domain-release.yml`.

`build-publication-candidate` is secretless and read-only. It may restore,
build, test, pack, and plan a release. It does not publish, mint an attestation,
or seal `hexalith.release-evidence.v4`.

`publish-publication-candidate` runs under the caller-selected protected
environment and executes only this action plus the literal-commit actions in
the reusable closure. It authenticates the raw archive before extraction.
Candidate bytes are data: the publisher does not check out the caller, run a
candidate command, or load a package hook.

The publication gate is deny-only. The publisher sets
`publication-started.json` immediately before the first NuGet or GitHub Release
mutation and not before.

FrontComposer still owns its policy file, caller workflow, post-release
ledger, incident-recovery workflow, and semantic catalog engine. This action
does not copy those sources.

## FrontComposer attestation verification

The FrontComposer-owned `release-publish.yml` can call this action at the
owner-accepted full Builds commit with `command: verify-attestation` before
`NuGet/login`. The command takes these inputs.

| Input | Source |
| --- | --- |
| `archive` | Raw publication-candidate archive for the Release attempt |
| `expected-sha256` | Authenticated Actions upload digest of the raw archive |
| `bundle` | `actions/attest` bundle path in the workspace or `RUNNER_TEMP` |
| `metadata` | Protected publisher's publication state containing `workflow_provenance` |
| `builds-execution-sha` | Full Builds commit accepted in the active Release action closure |

The command compares the upload digest, validates the archive inventory, then
verifies a single Sigstore v0.3 in-toto DSSE signature offline. The shipped
trust snapshot is for GitHub's public-repository attestations. The verifier
requires a trusted time, certificate chain, certificate transparency and Rekor
evidence. It supplies the verified Fulcio identity to the existing statement
validator, which binds the signer, source, Release attempt and all eight package
name/digest pairs. GitHub runner context supplies the expected Release candidate,
branch, repository IDs, run and attempt. A `refs/heads/main` signer alias requires
the separate candidate signer digest in the certificate. Builds executes at its
own pinned commit.

Use the GitHub-hosted Node 24 runtime and Python 3.11 or newer. This command
needs no credential input. Success reports the SHA-256 of the verified raw
bundle and exits zero. The FrontComposer branch of `release-authenticated`
rechecks the bundle when sealing the manifest. Builds-reusable callers retain
their existing attestation handling.

### Verifier package

`sigstore-verifier/dist.cjs` bundles `@sigstore/verify` 4.1.4 and its locked
runtime dependencies from [sigstore-js](https://github.com/sigstore/sigstore-js).
The bundled code is copyright The Sigstore Authors and is distributed under
the included Apache 2.0 license. `trusted-root.json` is the Sigstore Public
Good Instance TUF target `trusted_root.json`, retrieved with the Sigstore TUF
client and pinned at SHA-256
`6494e21ea73fa7ee769f85f57d5a3e6a08725eae1e38c755fc3517c9e6bc0b66`.
The action loads both files from the same pinned Builds revision and makes
no verification-time network requests. A verifier or trust snapshot change
requires a new reviewed Builds action revision.

Rebuild and compare the shipped verifier from the Builds repository root.

```bash
run-with-temp bash -euc '
  verifier="$PWD/Github/split-publication/sigstore-verifier"
  cp "$verifier"/package.json "$verifier"/package-lock.json "$verifier"/verify.cjs "$TMPDIR"
  cd "$TMPDIR"
  npm_config_cache="$TMPDIR/npm-cache" npm ci --ignore-scripts
  npm run build
  cmp dist.cjs "$verifier/dist.cjs"
'
run-with-temp env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s Github/split-publication/tests
```

## Fixed offline qualification roles

The opt-in action directories are `Github/verify-publication-candidate`,
`Github/publish-domain-release`, and `Github/emit-release-handoff`. Each
runs one isolated entry point from its own pinned Builds tree. No action
input can select a command, callback, or executable. These roles are not
wired into an existing workflow.

- The verifier uses the bounded raw ZIP scanner and the original inner
  package bytes. It binds the archive to independent Release, CI, quality,
  and prior-base policy coordinates. Its only outputs are diagnostics for
  the verified snapshot, including the package subject checksum file.
- The protected publisher verifies approvals, the authorized workflow
  closure and live graph, then verifies a pinned offline Sigstore bundle or
  the prior-base policy's approved unsupported-capability fallback. Only a
  freshly sealed and verified v4 manifest can proceed to credential exchange.
  After exchange, fresh destination probes must succeed. The marker adapter
  must create the run-bound artifact without overwrite and return a receipt
  with the exact marker digest and run coordinates before a writer can run.
  Terminal evidence carries the closed result plus available manifest and
  attestation bytes. The start marker is a separate artifact.
- The handoff emitter verifies the raw CI digest and run coordinate
  independently of the v3 projection and copies the original CI bytes
  unchanged. A deferred sentinel is the sole output only when an authenticated
  listing verifies the artifact's absence for the selected CI attempt and
  candidate head. Before uploading either output, the emitter rejects an
  existing target, duplicate, or unexpected Release artifact. Malformed or
  mismatched CI bytes fail without emitting a sentinel.

The protected caller must acquire the inputs independently of the candidate.
The runner supplies the exact FrontComposer Release identity. The
`candidate-coordinates` JSON has `archive_sha256`, `ci_sha256`, `ci_run`,
`quality_run`, and `policy_projection` fields. The object store contains
local Git repositories keyed by `github.com/owner/repository`; the action
reads policy bytes from the nominated CI base and fingerprint inputs from
the candidate's exact Git objects, never from an extracted directory. The
publisher expects an authenticated `release_run` in its approval evidence.
Both publisher and emitter take a `release-artifacts` JSON with the
authenticated `release_run` and complete `artifacts` list. The handoff
input projection does not supply its own CI authority. The separate `ci-coordinates` JSON has
`ci_run`, `ci_sha256`, and `ci_absence` fields. Use a raw digest and null
absence for a verified CI copy. For verified absence, use a null digest and
pass the independently acquired `run`, `head_sha`, and `artifact_names` under
`ci_absence`.

Run the protected publisher on a GitHub-hosted Linux runner in the
caller-selected protected production job. Grant that job `actions: read`
for authenticated marker readback, `contents: write` for draft visibility
and publication, and `id-token: write` for NuGet Trusted Publishing. The
NuGet account is authorized by the prior-base policy, not by a mutable
variable. Keep the candidate as data and acquire the archive digest, raw CI
handoff, Git objects, approval responses and complete artifact inventory
through caller-controlled steps. The action refreshes the artifact listing
before requesting OIDC so stale caller data cannot authorize a replay.

The pinned NuGet login runs only after exact-byte verification, sealing and
authorization. It passes the temporary key through the runner's protected
step-output mechanism. The publisher keeps the key out of its state, logs,
and evidence and sends it only with the NuGet package push. After login it
checks tags, releases (including drafts), and NuGet package destinations.
A concurrent external push may not be visible to the probe until NuGet
indexes it. A push conflict still fails publication. The action uploads
`publication-started.json` as a separate, create-only artifact. The writer
requires the exact upload's authenticated metadata, run and candidate
binding, ZIP digest and marker bytes. Artifact storage redirects are
credential-free. Terminal evidence is uploaded separately even when a step
fails, if the runner and artifact service are still available.

The offline proof runs the real composite mappings and shell entry points
with fake login, artifact upload, metadata and archive readback, and product
transport. It exercises the successful path and verifies that unacknowledged
starts never write. It does not establish AD-16 policy admission, G-8 approval,
or hosted platform qualification. The AD-17 helper identity is the
canonical filename-to-SHA-256 mapping for the fixed publisher action
directory. The shared runtime and pinned Sigstore verifier are distinct blobs
in the same Builds revision.

The composite proof uses the same PyYAML dependency as the Builds CI test
runner. With that dependency available, run the focused or full suite.

```bash
run-with-temp env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s Github/split-publication/tests -p 'test*publisher*.py' -v
run-with-temp env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s Github/split-publication/tests -v
```

## Read-only post-release verification

`Hexalith/Hexalith.Builds/Github/verify-published-release@<full-builds-commit>`
is the fixed FrontComposer role for `release-evidence.yml`. It is not wired
into an existing workflow. The calling job on GitHub-hosted `ubuntu-24.04`
grants only `actions: read` and `contents: read`. Provision the exact .NET SDK
`11.0.100` and the platform Python and Node runtimes before the job. The
action does not install a runtime, checkout a repository, execute a Git blob,
request OIDC, or upload evidence. It takes no token, executable, source URL,
working directory, or role input. It uses the job's scoped GitHub token for
GitHub REST GETs only. A permitted redirect follows once without credentials.
The NuGet read and the isolated SDK process do not receive the GitHub token.

Supply the closed `release-coordinates` JSON object with `run_id`,
`run_attempt`, and `head_sha`. The current run coordinate and literal Builds
pin come from GitHub runner context, not that input. For a `workflow_run`
event, the Release coordinate must match the completed upstream event. A
`push` replay accepts only a committed `.github/release-evidence-recovery.json`
selector for that same Release and a push changing only the selector. The
verifier authorizes its own action through the unique `post_release` row
with no reusable at its authenticated head's first parent, or at the push's
`event.before`. The independently acquired CI handoff names the historical
policy for the original CI and Release. The historical workflow and action
blobs are read at their own pins and are not compared to the verifier's pin.
Attempt-scoped GitHub metadata binds the actual reusable workflow path and
resolved commit. CI and Quality must have completed by the original Release
source-selection job's completion. The AD-13 evaluator definition digest
and the prior-base policy closure digest are reported separately.

The only output is `facts`, a bounded JSON object. A nonzero step status
means at least one required evidence check failed. The output is still
written for use in a caller's `if: always()` step.

| Fact group | What it establishes |
| --- | --- |
| `verification`, `release`, `historical_policy`, `ci`, `quality` | Exact verified coordinates, attempt jobs and both policy/closure identities when established. |
| `artifacts`, `handoff`, `marker`, `publisher`, `publisher_auxiliary`, `publication_started` | Original ZIP identities, the literal gate or null, a three-state start observation, and closed publisher claims. Missing or corrupt auxiliary payloads do not erase an authenticated result member. A publisher claim is not proof of external publication. |
| `actors`, `environment_protection`, `production_reviews`, `approval`, `manifest`, `provenance` | Actor identities, sampled protection and observed reviewers even on a skip, historical-policy approval checks, reconstructed v4 seal, and authenticated Sigstore or fallback provenance. Reviews are attributed only while the run-ID endpoint still identifies its first attempt. Fallback replays the authenticated original observation time and independently reads the review. A new HTTP Date is not the historical Date. |
| `github_release`, `github_draft`, `github_tag`, `assets`, `packages`, `visible_external_effects`, `external_effects` | Visible Release and tag facts, draft visibility, raw asset digests, original package-member comparisons, and the NuGet repository signer. |
| `problems` | Fixed diagnostic codes without raw provider errors, archive data, credentials, or signed redirect URLs. |

A verified absence is an observation from a complete, authenticated listing
or an eligible destination's 404, never an expired archive, incomplete page,
unavailable API, or missing destination coordinates. If the handoff or
candidate archive is lost, the marker and terminal evidence are still
independently read when available. External probes use the authenticated
marker version when present and the exact Release-head package inventory
when no historical policy is available. A read-only Release listing cannot
rule out a draft. If publication may have run, zero visible Release, tag
and package bytes leave draft and overall effect state inconclusive.
A deferred sentinel is retained but cannot verify without independently
bounded external probes and review evidence. Zero visible bytes never
erase the start marker or prove nothing was ever written.

FrontComposer owns the caller and least-privilege job, admission of exact
closure blobs, classification and Priority 1 precedence, the existing
append-only ledger, incident preservation, and any owner approvals. This
action produces no disposition, ledger row, durable recovery record,
publication permission, or retry decision.

### Implementation evidence

The isolated worktree starts at candidate implementation base
`aff101d6f16d60db1af2a7a770ed0a219d995dc7`, a verified descendant of the
AD-16 lineage anchor `a8a50859fa2f27f511a9470dfe1e3ae54d0ebc1a`. The
SHA-256 values below identify the historical verifier files at commit
`efb3d9fab584525ff4c156a4a93891ae78723bea`. They are not an admitted
verifier pin, FrontComposer authorization, or acceptance of EXT-BUILDS-1.

| Action or helper blob | SHA-256 |
| --- | --- |
| `Github/verify-published-release/action.yml` | `97ea263d3b575b012e1a698f33c863cc4c9039b3a5b6ebf9fd5cebbfbf256eb0` |
| `Github/split-publication/post_release_action.py` | `839af9a7056e6c892e80da050d639200c1fd99c1ecfe0f3f1d967ff35963dfa5` |
| `Github/split-publication/post_release.py` | `8c71175377bc88d5ef99405e03841ae2c8f466a3d98ad87bfe45f91660037054` |
| `Github/split-publication/post_release_reads.py` | `16ec46cdd6caf55cb5dded7d794a86bf48aafe7f424293589f3307710cdf6619` |
| `Github/split-publication/repository_signature.py` | `5c43b892576020454d7ec5e7d5e7f3d165af46ab52ac8f73bb726cd7562c8348` |
| `Github/lib/package_archive.py` | `a7ca8e496a50536b023cf6acb389a819811444b52544e475ae3daef0436c8cb3` |
| `Github/split-publication/sigstore-verifier/dist.cjs` | `19bda559a5f3e5f09241949872dc3fb5ff4ea0381c6e7ff67d55796c58596ed7` |
| `Github/split-publication/sigstore-verifier/trusted-root.json` | `6494e21ea73fa7ee769f85f57d5a3e6a08725eae1e38c755fc3517c9e6bc0b66` |
| `NuGet.ci.Config` | `d90424cf33f8e77a224df872c88d0448e3b0a845f432fc268ba8596bba787a0f` |

The positive SDK test replays the original NuGet.org-signed
[`IsExternalInit` 1.0.3 package](https://www.nuget.org/packages/IsExternalInit/1.0.3)
at SHA-256 `51fc86ae3fa101fb2f4bf47bb65ba04d3a03fff6b1f45cb409a99e8a7467d405`.
The MIT notice accompanies the retained, byte-identical fixture. The
payload is parsed and signature-checked only, never restored or compiled.
A separate SDK negative keeps the signature member but alters a signed
member. The fake GitHub/NuGet transport tests verify read behavior, not
hosted qualification.

```bash
run-with-temp env PYTHONDONTWRITEBYTECODE=1 uv run --no-cache --python 3.12 --with PyYAML==6.0.3 python -m unittest discover -s Github/split-publication/tests -p 'test_post_release*.py'
run-with-temp env PYTHONDONTWRITEBYTECODE=1 uv run --no-cache --python 3.12 --with PyYAML==6.0.3 python -m unittest discover -s Github/split-publication/tests
run-with-temp bash -eu -c 'python3 Tools/ci/lint_workflows.py --cache "$TMPDIR/pinned"'
```

The pinned workflow check requires a read-only GitHub credential for its
online composite audits. An offline composite scan is supplemental and
does not satisfy that check.

## Incident preservation and independent read-back

`Hexalith/Hexalith.Builds/Github/preserve-release-incident@<full-builds-commit>`
implements the candidate-free FrontComposer AD-12/15/18 recovery role. The
caller is `.github/workflows/release-incident-preservation.yml` on current
`main`, dispatched by a policy-authorized Release Owner and protected by the
`production` environment. The caller must be separately admitted, with the
exact action pin, in the recovery head's first-parent policy as one matching
`incident_recovery` row with `reusable: null`. This is independent of the
original Release's historical policy. A recovery job runs on GitHub-hosted
`ubuntu-24.04`. Production approval is rechecked immediately before every write. Recovery
reruns are refused because GitHub's review history is run-ID-scoped. A new
owner dispatch has a different reservation. An original Release rerun can
still qualify as an incident.

| Composite input | Value |
| --- | --- |
| `release-coordinates` | Required closed JSON `{ "run_id": 40, "run_attempt": 1 }` bound to `release_run_id` and `release_run_attempt` in the authenticated dispatch. |
| `verification-coordinates` | Optional closed JSON with the same two positive-integer members, bound to the paired `verification_run_id` and `verification_run_attempt` dispatch fields. Omit both when recovering directly from a crash. |

No input supplies a candidate, destination, credentials, disposition,
clearance, or write strategy. The hosted entry point is **write-disabled**.
It does not call the preparer, clearance reader or writer and reports
`{"status":"incomplete"}` with a nonzero exit. The signed receipt adapter
and mutation guard are exercised offline. A valid AD-18 production review
and live Security clearance are separate requirements. If any prospective
byte cannot be reviewed or disclosed to the full GitHub Release audience,
including quarantined originals and bytes embedded in inventory JSON, hold
the entire packet in owner-controlled restricted custody.

The recovery evaluator observes the original completed attempt and uses only
AD-15 Priority 1 to decide eligibility. It does not classify the other
outcomes, make a ledger row, or authorize a retry. The mandatory
`incident-evidence.json` binds 12 slots. The four original run ZIPs remain
ZIPs, even if authentication fails. Exact JSON members include the original
CI handoff and any selected machine observation. An optional `push` replay's
ledger is preserved as quarantined when run metadata cannot prove its
authenticated `event.before`. A selected verifier run is not an authenticated
relationship without its exact ledger and successful run-bound producer
proof. If a delivered CI or ledger ZIP cannot be read, the GitHub inventory
captures its byte identity and the exact ZIP as bounded base64, or holds
preservation if custody exceeds the bound. An expired archive or an
unavailable API is not verified absence. Qualification distinguishes zero visible external bytes
from verified absence of external effects.

Offline, `incident_recovery_action.prepare` checks production authority
and inventories earlier recovery runs, drafts and orphan refs before
clearance. It collects the originals once and returns the immutable
`PreparedIncident` including the observation time, `scope.document()` and
the exact asset buffers. It publishes nothing for review. The offline
`preserve` function takes that same in-process packet, verifies the live
receipt, and reserves only
`release-evidence/incident/<release-id>-<attempt>/<recovery-id>-<attempt>`,
creates one draft prerelease with `make_latest: "false"`, and compares all
uploaded bytes before finalizing that draft's ID. At every mutation it
verifies the original receipt and live revocations, then rechecks the
production approval, target, live main, and repository identity and
visibility before the final Security ref and UTC clock checks. The target
checks cover vacancy before reservation or draft creation and the draft
and exact tag before uploads and finalization. Finalization also rechecks
the complete asset set after verifying the exact uploaded bytes. At upload
it checks the exact request name, size and SHA-256 of the current buffer.
Separate GitHub GET and mutation requests are not atomic and cannot recall
an in-flight write. A denial, conflict or failed write stops the operation,
keeps the already-written prefix, and never retries or cleans up. A later
dispatch needs a new receipt and accounts for earlier attempts, including
those with no visible release or ref. Unreadable, changing, or over-limit
inventories stop preservation.
There are no product writes, NuGet mutation credentials, OIDC requests, or
candidate execution.

### Security receipt v1

From the admitted recovery head's exact AD-12 first parent, read
`eng/dependency-graph-policy.json` for both the recovery authorization and
its `incident_clearance` trust member. That closed member has
`schema: "hexalith.incident-clearance-trust.v1"` and `keys`. Each key has `issuer`, `key_id`, and `public_key` (standard,
padded Base64 of the raw 32-byte Ed25519 public key). Key names are lowercase
ASCII identifiers of up to 64 characters. Keys are sorted by ordinal
`(issuer, key_id)` and cannot share identifiers or public key material.
Neither the recovery head nor the receipt branch can introduce a trusted key.

The adapter resolves `refs/heads/security/incident-clearance` using an
authenticated no-cache GET and reads the two regular Git blobs below at
that exact commit. It confirms the ref still names that commit before
accepting the result. A missing or unreadable document denies the write.

| Git path | Exact contents |
| --- | --- |
| `clearances/v1/<release-id>-<attempt>/<recovery-id>-<attempt>.json` | `signed` and `signature`. The latter is standard, padded Base64 of the 64-byte Ed25519 signature over the canonical UTF-8 bytes of `signed`. |
| `clearances/v1/revoked-keys.json` | `schema: "hexalith.incident-clearance-revocations.v1"` and `revoked_keys`. The list contains closed `{issuer, key_id}` entries sorted by ordinal pair without duplicates, or `[]` when no keys are revoked. |

`signed` has exactly `schema` (`"hexalith.incident-clearance-receipt.v1"`),
`issuer`, `key_id`, `decision` (`"approve"`), `issued_at`, `expires_at`,
`scope`, and `scope_sha256` (lowercase hexadecimal SHA-256 over canonical
`scope`). The time bounds are `prepared_at <= issued_at <= now < expires_at`
and a signed lifetime of at most 30 minutes. Times are UTC with second
precision as `YYYY-MM-DDTHH:MM:SSZ`. The closed `scope` contains:

| Field | Exact bound value |
| --- | --- |
| `github_host`, `repository_slug`, `repository_id`, `owner_id` | `github.com`, the canonical GitHub repository slug, and the numeric repository and owner IDs. |
| `audience` | `class: "github-release"` and exact live `visibility` (`public`, `private` or `internal`). The class covers the full Release audience. |
| `release_run`, `recovery_run` | Each has the normalized `repository`, fixed `workflow_path`, `run_id` and `run_attempt`. |
| `recovery_head`, `recovery_closure_sha256` | The authenticated recovery head and the digest from the selected first-parent authorization row. |
| `candidate`, `tag`, `prepared_at` | The original preserved candidate, exact reserved tag, and the original observation timestamp also written into `incident-evidence.json`. |
| `assets` | Every `{name, size, sha256}` in ordinal name order, including `incident-evidence.json`. Names must be unique ignoring case. `size` is the byte count and `sha256` is lowercase hexadecimal. |

The two live documents use AD-5 canonical JSON (UTF-8, sorted object keys,
ASCII escapes, no insignificant whitespace, no duplicate members and no
trailing newline). The writer pins the first validated raw receipt's
SHA-256. A Security ref advance between boundaries can only continue
if the exact same receipt remains valid and unrevoked. A new valid
signature, changed expiry or different receipt at the same path cannot
replace it within a running operation.

Security review delivery and terminal revocation enforcement remain open,
as do prior-base policy schema support and admission, Security ref protection, and hosted
immutability and draft-visibility qualifications. In particular, this
offline guard does not prevent an authorized ref rollback from erasing a
revocation before the run observes it, and does not retract evidence after
finalization. None of this implementation activates hosted preservation.

### Independent read-back

`preserve` requires a separate read-only `Reads` with its own read-scoped
GitHub transport. After finalization it calls
`incident_recovery_store.read_back(reads, expected)` with the original
immutable `Incident` from preparation. The GET-only helper resolves the
release by the expected tag without a writer-provided release ID. It requires the tag ref
to point to the candidate, the release to be a non-draft immutable
prerelease, and every asset name, metadata field used for byte identity,
and raw byte to match. It independently validates the closed incident
manifest and rejects missing or extra assets. A successful finalize
response does not establish completion. If read-back fails, preservation
does not return success and leaves any existing state untouched. The in-memory GitHub replay exercises the
helper with a distinct read-only port. It is not live immutability
qualification or permission to retry.

### Recovery implementation evidence

The original recovery implementation base was
`efb3d9fab584525ff4c156a4a93891ae78723bea`, a verified descendant of the AD-16
lineage anchor `a8a50859fa2f27f511a9470dfe1e3ae54d0ebc1a`. The table
records the historical scope-only implementation at
`41a120c28b9d2963ea5ce193488d24a6df847217`, not the live-receipt adapter
described above. Neither the base nor these hashes are an admitted action
pin or approval to activate the hosted writer.

| Candidate action or helper blob | SHA-256 |
| --- | --- |
| `Github/preserve-release-incident/action.yml` | `c1956db2ceb85c0709f3436457727facc3d5cbfa5d1a9111d515c2729e7efeec` |
| `Github/split-publication/incident_recovery_action.py` | `c4383dc812fc43440877739356a6889cd15cd92ac83492884544c2e5693b7099` |
| `Github/split-publication/incident_recovery.py` | `72c6855b790f3d13611877007759abb78c8d3496b095989e752ac6b09209e2d9` |
| `Github/split-publication/incident_recovery_store.py` | `f4f3c29a5fff1b553ade46fe5029af7675d59a39867ab3723f49819e5e3c94a1` |
| `Github/split-publication/post_release.py` | `57244e4d71a5986ea08f8bd09d7c76721852e9d7b8bdb970364003efd591439c` |
| `Github/split-publication/post_release_reads.py` | `ab4ecb001dca1f0b1d48c20499d64b67a2ca214bfd06b6a270def264290b427d` |

```bash
run-with-temp env PYTHONDONTWRITEBYTECODE=1 uv run --no-cache --python 3.12 --with PyYAML==6.0.3 python -m unittest discover -s Github/split-publication/tests -p 'test_incident_recovery*.py'
run-with-temp env PYTHONDONTWRITEBYTECODE=1 uv run --no-cache --python 3.12 --with PyYAML==6.0.3 python -m unittest discover -s Github/split-publication/tests
```
