---
title: 'Preserve NuGet auditing in shared validation'
type: bugfix
ticket: ''
created: '2026-12-24'
status: built
baseline_revision: '7077a301e6156e21f0f5fdf74d9cc3c6e8a2ac73'
route: oneshot
route_source: pinned
risk: high
review: none
review_source: pinned
lenses_ran: []
review_loop_iteration: 0
context: [Tools/ci/README.md, .github/workflows/ci-cd-standards.md]
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

The mandatory checker disables NuGet auditing for modules without native build reuse. Apply the existing full audit policy to shared build, evaluation and test commands on all supported runners. Retain every other gate. Prepare and validate locally only, preserving the approved EventStore commit and every managed pin.

</frozen-after-approval>

## Implementation Notes

The shared flag factory and its PowerShell equivalent own the discrepancy. Keep native forced evaluation and receipt creation conditional. Use a separate Builds execution directory to test the exact downstream commit without changing its tracked dependencies.

The local Builds patch changes the Python and PowerShell flag lists, their independent test contract and operator guidance. Native reuse alone forces evaluation. No dependency, pinned configuration, workflow, warning or advisory exception changed. The unrelated catalog edit in the shared workspace was excluded.

The standalone checker diagnostic ran from a separate patched driver against the exact committed EventStore candidate. Its successful result cannot replace the delivered pre-push command. The new two-mode regression failed on the original code and passed after the change. A cold restore blocked the vulnerable package and accepted the fixed version. Three ordinary module graphs and one native graph failed with NU1903. Works hit HXW0003 first.

This plan records local implementation only. No commit, release, managed adoption, review or downstream approval occurred. R3 and R2 remain blocked.

## Plan Change Log

## Review Triage Log

## Verification

- Run shared pipeline, local checker and preparation regressions and the repository CI suites in disposable copies.
- Exercise the guarded EventStore candidate with the proposed implementation and verify clean inputs after execution. Keep this compatibility evidence separate from the mandatory delivered check.
- Check real advisory handling, diff hygiene and patch reproducibility.


The focused suite passed 89 tests. All 19 groups passed on Python 3.12 and runner Python. Builds recorded 3,693 passes, zero failures and 16 skips. Catalog suites, lint, local sample and the committed API baseline passed. Native hosted platforms and live qualification remain outside local evidence.

The EventStore diagnostic recorded 22,325 passes, zero failures and 60 skips. All 64 restored graphs retained full audit settings and 74 projects passed package authority. The four-path patch SHA-256 is `4ca0738715fc81b352f1784bf20ec2ae3ca4da3f0e72d6561294b5aa98ce7218`. The bounded results and limitations are in `/mnt/data/builds-34-3-r3/report.md`.

## Code Review

### 2026-12-25

**Code review complete.** 0 decision-needed, 4 patch, 2 defer, 5 rejected.

[PR #315](https://github.com/Hexalith/Hexalith.Builds/pull/315) merged as `2fe3e652167a5ed5d216109890e4cd1c28614f85`. Its first-parent diff against `67280ec94447d7151e5686904ad478e344bbcb2f` matches the recorded four-file patch digest. The intervening Folders change touched other paths. [Merge CI](https://github.com/Hexalith/Hexalith.Builds/actions/runs/51678169356) recorded nine successful jobs and two inapplicable repair jobs. Inspection found no blocking defect in the shared audit change. No tests or gates were rerun for this review.

- [ ] [Review][Patch] Medium — Assert that Debug/source preserves all three audit properties after transforming both build and MTP test flags. The two-mode test ends before hosted qualification. [Github/lib/ci_debug_source.py:96-99,248-268]
- [ ] [Review][Patch] Low — Check that only native restore commands receive `--force-evaluate`. The new assertion checks only the first command. [Github/lib/tests/test_ci_pipeline.py:236-237]
- [ ] [Review][Patch] Low — Isolate the fixture from inherited job and project timeouts. The environment overlay retains keys removed from the copy in setup. [Github/lib/tests/test_ci_pipeline.py:185-187,230]
- [ ] [Review][Patch] Low — Explain why managed restore can fail on NU1903 even though the general standards describe warning exemptions. Distinguish the release gate. [Tools/ci/README.md:70-72,484-487]
- [x] [Review][Defer] High downstream risk — deferred to consumer owners. Recheck the resolved YamlDotNet versions on current Commons, Conversations, Memories and Parties. All four have moved since the original failures. [Props/Directory.Packages.props:537]
- [x] [Review][Defer] Medium release scope — deferred to the Builds owner. The later main revision also changes README sample SDK selection. [Push CI](https://github.com/Hexalith/Hexalith.Builds/actions/runs/51681831519) recorded nine successful jobs for `d9c91e14376677edf7483a9b085b383963930d4f`. GO for the controlled Builds release at that revision. Verify the immutable release, CiCd delivery and EventStore checker before downstream acceptance. [Github/lib/release_state.py:277-310]

#### Rejected

- False — PowerShell has separate Windows and macOS command checks, including additional projects. [Github/lib/tests/test_ci_prepare.py:133-191]
- Low — A parser for alternate MSBuild switch spellings would add complexity. Both current factories emit only `-p:` audit properties. [Github/lib/tests/test_ci_pipeline.py:240]
- False — Both modes use the same error path. Existing tests assert the restore exit status and stop before build. The cold advisory control also recorded a failed restore. [Github/lib/tests/test_ci_pipeline.py:1191-1202]
- False — The plan explicitly reserves forced evaluation for native reuse. [Github/lib/ci_pipeline.py:623-630]
- False — The plan identifies the external EventStore driver as a diagnostic. The delivered checker remains a separate milestone. [Github/lib/local_check.py:150-158]
