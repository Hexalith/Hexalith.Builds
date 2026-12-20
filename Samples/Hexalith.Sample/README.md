# Hexalith Sample

This consumer builds against the current Builds tree through the same central
build, package and version imports used by modules. It has its own SDK pin and
nested solution, with no nested Builds checkout and no repository-root props
import. The product is deliberately small so failures identify the consumer
surface rather than infrastructure.

## Quickstart

### Use the package

Install the sample from the temporary feed using the .NET 11 SDK.

```sh
dotnet package add Hexalith.Sample
```

```csharp
using Hexalith.Sample;

Console.WriteLine(Calculator.Add(19, 23));
```

```text
42
```

## CI coverage

Builds CI calls shared CI with `module-root: Samples/Hexalith.Sample` and
`expected-source: Samples/Hexalith.Sample/expected-source`. It restores and builds
once after guard succeeds, runs unit tests, the packaged example, the enabled root `after-unit-tests`
action, and integration tests. Its Linux stage enables Dapr and the native Aspire
environment so hosted CI exercises the authenticated installer, complete embedded
bundle comparison, managed runtime/namespace probes and hash-locked Python setup.
Other consumers retain disabled native setup unless they opt in. Dependent Windows and macOS jobs each prepare
a separate Release build and run the root `sample-windows` and `sample-macos`
actions respectively. Both platform suites assert their actual operating system
before exercising the sample product. The Windows suite also reads an actual
tracked path beyond MAX_PATH, proving pre-checkout long-path preparation on its
disposable hosted runner. These actions execute built tests only.
The configuration delegates those projects through `tests.exclude`, so they do
not also run in shared stages. Only this configuration enables the sample actions.

`buildsTag` records an exact released contract version; the sample intentionally
imports the Builds checkout under test rather than that older release.

The expected-source fixture has the delivered layout `rendered/Hexalith.Sample/`
and a sibling `Hexalith.Sample.perimeter.json`. Its v1 perimeter has one `whole`
entry owning `.github/hexalith-ci.json`. Stage 1 compares the committed sample
subtree with that committed expected configuration before prepare parses JSON
or initializes dependencies. An owned edit fails with the ownership diagnostic.
Dirty/staged content and sparse working-tree omissions do not affect this Git
object comparison.

After a match, guard validates committed CI configuration through the shared
loader and checks every enabled hook/job action at the workspace root.
Symlink/gitlink action metadata and missing regular `action.yml` files fail
without authorizing future restore. Both fixture inputs are required together,
and fixture controls are rejected outside Builds. Builds' separate root call
skips delivered-state lookup entirely. Create-mode sample release checks use
the same paired fixture controls; complete mode skips expected-state reads.
The sample guard audits only this subtree, lints all committed workspace-root
custom actions (including dormant metadata), and validates Builds-wide event
commit messages plus PR titles. It installs trusted locked parser/commitlint
tools once after ownership succeeds. Builds' root call bypasses these lints,
so commit policy runs once even when only a root file changes. PR title edits
also trigger validation. Lint failures emit no repair authorization and stop
preparation, tests and hooks. The former independent Builds caller is retired;
legacy consumers keep their frozen reusable commitlint workflow.
