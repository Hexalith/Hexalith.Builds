# Story 7.1 durable qualification preflight

Builds completed the v2 suite-selection diagnostic and documented the owner
declaration contract. Both a fresh and an attached invocation point a filter
refusal to the `filter` field and direct the caller to the manifest's `tests`
and `--profile`. A missing suite, ambiguous name, and unavailable source
binding each have their own message under `HXC002`.

## Revisions and authority

| Scope | Exact inputs |
| --- | --- |
| Builds implementation | `dd4b4864bc44cdde05e9273b1654eeaef56befde` with the local diagnostic and test diff identified in the verification log. SDK `11.0.100`. |
| Projects consumer observed | `806e4d5cb8517dcafb1c513196de2650b50bccaa`, Builds gitlink `26bd3c59a8e1c23bbfaafbfb2d23224534686552`. |
| Published tool pair observed | `Hexalith.Builds.Module.Cli` and `Hexalith.Builds.Evidence.Cli` `6.11.3` from `e66d782a769ac98afca6ee347171de2df1137198`. Its catalog selects EventStore `5.7.1`, FrontComposer `6.3.0`, and Dapr `1.19.2`. |
| Approved P0 preparation | Tools `4.33.2-p0.20261020.1` from `e40ed9c7110d56a2f38c9291627728aea2f205cb`, EventStore `3.126.0` from `fcf78d6cafb6c0c9f52dc350a9a09aff54ded288`, FrontComposer `4.7.0` from `cf5fe8da100bd5224a0d7f597fc92e1ebb98a5f4`, Dapr `1.18.2`, Aspire `13.6.1`, SDK `10.0.402`. |

The [P0 approval](../approved-tuple-20261020/approval.json) selects the October
preparation target. Its matching [G-6 result](../approved-tuple-20261020/g6-result-review.json)
is accepted. The [P1R measurement](../approved-tuple-20261020/p1r-execution-attempt2-measurement.json)
records 4,805 of 4,808 checks passing. The three failures were in post-upgrade
restore for append 13, replay 13, and durable head 13. The
[continuation record](../approved-tuple-20261020/continuation-state.json) marks
P1R unusable. Its corrected verifier is
`51422dff60f7f1db06f5356efea2548c45c370d7` with Projects qualification inputs
at `a107d736c5991b2753655d5afd2a90198fd6dbe0`. The
[4.35.0 addendum](../../../_bmad-output/implementation-artifacts/6-1-p0-published-4-35-0-tuple-addendum-20261020.md)
still records a pending selection.

## Approved Story 7.1 Dapr runtime

The user selected and approved Dapr runtime `1.19.2` for the Story 7.1
candidate. The Builds catalog, released Module CLI `6.11.3`, and Projects
Builds gitlink already select `1.19.2` with Dapr CLI `1.19.1`. The isolated
probe verified all four release archive hashes, wrote state through Dapr,
restarted Redis and the sidecar, read sequence `1` back from Redis, and
verified deletion. Its sidecar exited, the owned container count was zero,
and the disposable workspace was absent after exit. This proof covers the
Dapr and Redis boundary. Governed Story 7.1 still requires the full dependency
tuple and the native suite.
[Approval, exact revisions, and probe evidence](dapr-1.19.2-selection.json)

## Observed results

| Check | Result |
| --- | --- |
| Original Projects local-tool invocation | Exit 1 from .NET because the manifest has no `hexalith-module` entry. |
| Published CLI with temporary tool enrollment | Exit 1 from the runner, `HXC002`, for the missing suite. The documented `Story=7.1` filter independently returns exit 1 and `HXC002`. [Commands and diagnostics](pinned-cli-probe.txt) |
| Temporary `durable-story-7-1` source declaration | A deliberate package-mode request returns the mode-mismatch diagnostic, exit 1 and no run ID. The diagnostic establishes that the name and entry resolved before the mode check. |
| Clean remote tool restore | Both `6.11.3` packages restored from NuGet.org and reported the same source revision. [Exact commands and archive SHA-256 values](pinned-restore-and-declaration.txt) |
| Revised Builds CLI | 35 tests passed without skips across suite selection, attached refusals, and source binding. The CLI returned both revised diagnostics on the Projects snapshot. Its isolated `list` returned zero owned environments. [Build, commands and cleanup](current-runner-verification.txt) · [Selection report](current-selection.xml) · [Attached refusals](current-attached-refusals.xml) · [Source binding](current-source-binding.xml) |
| Frozen P0 source contract | 15 tests passed without skips using SDK `10.0.402`, .NET and ASP.NET Core `10.0.13`, and the catalog's EventStore `3.126.0`. The build emitted 14 NuGet audit warning occurrences for the frozen dependencies. [Commands and build results](approved-source-verification.txt) · [Native report](approved-source-exact.xml) |
| Live persisted state on the approved P0 tuple | **Blocked before startup.** Zero fresh durable writes, restart/readback checks, or native persisted cases were executed. |

Projects already has four passing isolated SDK-writer cases with zero reported
leaked containers or networks. That evidence is scoped to the
`isolated-sdk-writer-entry` acceptance. The Builds Stage 5.8 historical
package runs on EventStore `3.108.1` each passed 12 persisted assertions and
two native tests, with zero reported residue. Both baselines and their
receipt digests are in [verification.json](verification.json).
Every recorded `run-with-temp` directory was absent after exit. The evidence
index records the original native report hashes and the retained hashes after
removing the xUnit host and user fields.

## Delivery and adoption

1. The EventStore owner needs to supply the completed, usable 6.1-P1R
   qualification and support-boundary disposition for the selected runtime.
   The EventStore and Builds owners and Solution and Test Architects need to
   accept the exact result for Projects to consume. On the October target,
   the missing result is for corrected EventStore `3.126.0`. The Story 7.1
   tuple needs a usable P1R on the selected published runtime with Dapr
   `1.19.2`.
2. The Builds Owner, Platform Owner and Test Architect need to select the
   remaining exact Story 7.1 dependency coordinates and accept matching G-6.
   Builds must
   qualify its public runner against the real two-module persisted fixture,
   publish and remotely verify the lockstep tool archives, exercise exact
   cleanup and rollback, and produce the three-role
   `evidence/g4/6.1-p0-acceptance.json` record.
3. The Projects owner must enroll the accepted exact package pair in
   `.config/dotnet-tools.json` and add a unique `tests` entry in the owner v2
   manifest. Use a Story 7.1 native entry that consumes
   `HEXALITH_TEST_ENVIRONMENT_PATH` and produces a real TRX. The current
   two-replica fixture owns its own topology and is compiled only in source
   mode. The governed entry needs the Platform-owned executable and dependency
   bindings described in Projects' `module/README.md`, including Folders,
   authenticated workload bindings, and the named state components.
4. After enrollment and acceptance, run the declared suite through the
   [Builds command contract](../../../README.md#declared-suites-and-v1-environment-handoff).
   Select its exact name and mode. Capture native persisted assertions and the
   runner's owned-resource cleanup result for the same invocation.

## Review triage

| Review finding | Disposition |
| --- | --- |
| Blind review, batch evidence could mask a filter refusal | Patched. Filtered v2 requests skip suite binding and a batch writes no legacy evidence. |
| Blind review, direct references can resolve before a filter refusal | Deferred to the existing direct-reference contract. Its recorded gitlink must be resolved before the runner trusts the schema bytes. |
| Blind review, missing or unreadable source could report a lifecycle failure | Patched. Missing manifest and entry controls verify the source-binding refusal. |
| Blind review, repeated profiles lack an argument position in the diagnostic | Low impact. The established diagnostic identifies the profile field and gives a remedy without including caller input. |
| Blind review, attached tests accepted the previous filter diagnostic | Patched with attached field and guidance assertions. |
| Blind review, evidence links referenced files omitted from the review snapshot | Resolved in the workspace bundle. The referenced artifacts are digest-indexed in `verification.json`. |
| Edge review, batch evidence could mask a filter refusal | Patched and covered by the compatible batch filter control. |
| Edge review, filtered v2 root tests could configure startup before refusal | Patched. A filtered v2 root request skips timeout configuration and suite binding. |
| Edge review, source can disappear after validation | Patched with manifest drift, missing manifest, and missing entry controls. |
| Edge review, timeout numbers can use decimal or exponent notation | Existing manifest/numeric validation boundary. A dedicated schema and CLI control would be needed to qualify a change there. |
| Verification review, attached filter assertions omitted the empty case and remedy | Patched with both nonempty and explicitly empty filter cases. |
| Verification review, attached missing and ambiguous reasons were untested | Patched through the public attached command with admission and launch refusal assertions. |
| Verification review, stale binding verification discarded its reason | Patched. The controls assert the specific source-binding diagnostic. |
