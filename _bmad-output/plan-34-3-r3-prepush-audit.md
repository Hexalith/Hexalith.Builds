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
