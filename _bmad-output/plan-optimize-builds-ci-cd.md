---
title: Shorten Builds CI and release
type: refactor
created: '2026-12-07'
status: built
baseline_revision: b8ef4c255318e08d0d18515541ce93885983cb74
route: oneshot
route_source: auto
risk: low
review: quick
review_source: pinned
lenses_ran: [quick]
---
<frozen-after-approval>

## Intent

Reduce repeated work in the Builds test and release workflows. Exercise the full syntax matrix on real files with the production scanner, retain Git-backed enrollment coverage, run the authoritative catalog check once, and fetch complete commit and tag history without historical file contents for version calculation. Keep release gates and artifact checks in order.

</frozen-after-approval>

## Implementation Notes

The timed CI bottleneck is the module tests. Two theories rebuild an enrollment workspace for each syntax input. The publisher verifies both public NuGet packages and that remains part of release completion.

## Verification

Compare focused xUnit timings, run the adoption class, validate the hosted workflow syntax, and exercise release version selection with a remote that supports filtered fetch.

The 179 Dapr and dependency-selector syntax cases passed in 108.768 seconds on the local baseline assembly and 0.308 seconds on the changed Release assembly. The complete adoption class passed all 417 tests in a disposable checkout. Release solution build completed with zero warnings and errors. The workflow linters reported zero new findings, and all 101 platform catalog scenarios passed. Python 3.12 passed all 13 release-version tests and 35 release-state tests. A filtered fetch from GitHub omitted 13,488 objects and produced the same main SHA, highest reachable stable tag and commit messages as the full local checkout.

## Review Triage Log

- The adapter test originally exercised a history of empty commits. Added a committed file and checked that its blob is actually missing from the filtered clone while both release-rule selections return their expected results.
