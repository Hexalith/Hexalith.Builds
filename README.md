# Hexalith.Builds

[![Version](https://img.shields.io/github/v/tag/Hexalith/Hexalith.Builds?filter=v*)](https://github.com/Hexalith/Hexalith.Builds/tags)

Common build, release, and repository automation assets for Hexalith
applications, modules, and libraries.

## Overview

This repository centralizes the shared build configuration used across the
Hexalith ecosystem. It provides MSBuild properties, analyzer configuration,
central package versions, GitHub composite actions, reusable workflows, release
configuration, and repository maintenance tools.

This repository:

- Centralizes package version management for consuming repositories.
- Provides common MSBuild settings for .NET projects and NuGet packages.
- Enforces shared analyzer, code style, nullable, and documentation settings.
- Provides reusable GitHub Actions for verification, release, Dapr bootstrap,
  and container deployment.
- Provides semantic-release configuration for Conventional Commit based
  releases.
- Keeps AI assistant instructions and repository conventions discoverable.

## Repository Structure

### Build Configuration

- `Hexalith.Build.props`: Common MSBuild properties, analyzers, source link,
  nullable, documentation, and package version settings.
- `Hexalith.Package.props`: NuGet package metadata and package build settings
  for library projects.
- `Props/Environment.Build.props`: CI and IDE build detection.
- `Props/Directory.Packages.props`: Central package versions for Hexalith
  projects.
- `Samples/Module.Directory.Build.props`: Sample module root
  `Directory.Build.props`.
- `Samples/Module.Directory.Packages.props`: Sample module
  `Directory.Packages.props`.

### Release Configuration

- `package.json`: semantic-release configuration for this repository.
- `package-lock.json`: Locked npm dependency graph for reproducible release
  jobs.
- `Github/package-release/release.config.json`: Shared semantic-release config
  for package-producing repositories (legacy — domain modules use
  `domain-release.yml` with a module `.releaserc.json`).
- `Github/scripts/build-packages.ps1`: Builds and packs library projects during
  semantic-release.
- `Github/scripts/publish-packages.ps1`: Publishes each primary NuGet package
  once during semantic-release; `dotnet` publishes its adjacent symbols package.

### Code Style and Analysis

- `.editorconfig`: Shared editor and analyzer style settings.
- `Hexalith.globalconfig`: Global C# analyzer configuration.
- `stylecop.json`: StyleCop configuration.

### AI Assistant Rules

- `AGENTS.md`, `CLAUDE.md`, and `.github/copilot-instructions.md`: the shared,
  location-independent baseline for Codex, Claude, and GitHub Copilot.
- [`DEVELOPMENT.md`](DEVELOPMENT.md): repository-specific Build, release, and
  C# development guidance.

### Tools

- [`Tools/`](Tools/README.md): Repository utility scripts.
  - `builds-submodule-init.ps1`: Initializes the recorded `Hexalith.Builds`
    submodule under `references/` and checks it out on `main`.
  - `editorconfig-symlink.ps1`: Creates a parent repository `.editorconfig`
    symlink pointing to `references/Hexalith.Builds/.editorconfig`.

### GitHub Composite Actions

- [`Github/ci-environment/`](Github/ci-environment/README.md): Prepare the shared
  CI tools and export private Dapr initialization evidence for product hooks.
- [`Github/create-release/`](Github/create-release/README.md): Run
  semantic-release without hard-coding package behavior; repositories may
  configure their own verified package lifecycle (legacy — modules use
  `domain-release.yml`).
- [`Github/dapr-init/`](Github/dapr-init/README.md): Install the Dapr CLI and
  run `dapr init` with retry.
- [`Github/governed-provenance/`](Github/governed-provenance/README.md):
  Validate the running job's reusable-workflow identity and emit the bounded
  static `uses:`-closure provenance the governed BUILD-REL-1 paths in
  `domain-ci.yml` and `domain-release.yml` hand to their callers.
- [`Github/initialize-build/`](Github/initialize-build/README.md): Initialize
  root-declared submodules without recursive or remote updates.
- [`Github/initialize-dotnet/`](Github/initialize-dotnet/README.md): Install
  the .NET SDK from `global.json` or an explicit version, with optional Aspire
  workload installation.
- [`Github/package-release/`](Github/package-release/README.md): Build and
  release package projects with semantic-release (legacy — modules use
  `domain-release.yml`).
- [`Github/publish-azure-container-app/`](Github/publish-azure-container-app/README.md):
  Update Azure Container Apps to a published image version (legacy
  HexalithApp-era).
- [`Github/publish-container-to-registry/`](Github/publish-container-to-registry/README.md):
  Build and publish Web/API containers to a registry (legacy — modules use
  `domain-release.yml` container publishing).
- [`Github/publish-containers/`](Github/publish-containers/README.md): Install
  the semantic-release container publish helper used by `domain-release.yml`.
- [`Github/release-build/`](Github/release-build/README.md): Audit, build, pack
  and containerize the frozen release source once into the original `release`
  artifact, stamping every image with one publisher-owned
  `ContainerProvenanceCreated` instant.
- [`Github/unit-tests/`](Github/unit-tests/README.md): Run and clean a standard
  Hexalith test project (legacy — modules use `domain-ci.yml`).
- [`Github/verify/`](Github/verify/README.md): CI gate that checks out,
  initializes, builds through tests, and does not publish (legacy — modules use
  `domain-ci.yml`).

### Reusable Workflows

- `.github/workflows/builds-ci.yml`: Validates this repository on pushes and pull requests.
- `.github/workflows/builds-release.yml`: Releases this repository with the local
  shared release and caller-owned `Github/publish` composite.
- `.github/workflows/domain-ci.yml`: Existing reusable domain module CI contract. See
  [domain-ci.md](.github/workflows/domain-ci.md).
- `.github/workflows/domain-ci-v2.yml`: Explicit strict package integration contract.
  See [domain-ci-v2.md](.github/workflows/domain-ci-v2.md).
- `.github/workflows/domain-release.yml`: Reusable domain module release
  pipeline. See [domain-release.md](.github/workflows/domain-release.md).

## Usage

### Check a Module Before Pushing

From a module repository, run the Builds-provided command:

```bash
python3 references/Hexalith.Builds/check.py
```

It runs the same guard, Release package-mode restore/build and classified unit
test executors as CI stages 1–3. All tests in a failing project complete, and
later projects stop. `solution: "none"` runs the guard and any enabled README checks. The command does
not run hooks, integration tests or environment setup, and installs no Git hook.

The optional `docs` setting in the delivered CI configuration selects `off`,
`warn` or `fail`. The next schema-aware CiCd render enables warnings by
default. Older configurations with no setting skip this check. After the guard,
the reusable CI prepare stage and local checker examine the root README and
README files alongside projects under `src/libraries/`. The check reports
missing or unreadable README files at the root, README length over 150 lines,
and badges naming a missing local workflow. Each finding includes its file,
line, rule ID and correction hint. Network access is unnecessary for these
checks. Preview them on uncommitted documentation with the same implementation:

```bash
python3 references/Hexalith.Builds/Github/lib/docs_check.py --root . --mode warn
```

Commit all module inputs first. Builds and every dependency listed in
`.github/hexalith-ci.json` must already be initialized at the module HEAD's
direct gitlink, with no staged, modified or untracked files. The Builds checkout,
its committed gitlink and the exact local `buildsTag` must identify the same
commit. Python 3.12+, Node 24+, npm, Git 2.31+, and (for a solution) the module's
`global.json` SDK are prerequisites. The module needs a standard GitHub HTTPS or
SSH `origin` using the canonical repository spelling and case that matches
CiCd's `delivered/<Repository>` branch, complete (non-shallow) module history,
a locally available `origin/main` and the exact Builds tag. Direct network
access (proxy settings are not applied) to the accepted CiCd delivered branch,
Builds tag objects and npm is required for the guard; package restore also needs NuGet access on cache misses.

The command checks committed guard content and the local `origin/main..HEAD`
commit range, so fetch the base before running it; for shallow clones, run
`git fetch --unshallow origin` first. Executable Git clean/process filters must
be disabled. Inputs are rechecked after the guard and product stages, so edits
made while it runs require another check on the intended commit. It does not fetch into the
caller, initialize dependencies, change checkouts or repair owned files. Normal
ignored build outputs and tool caches are the only expected local changes.
Warm NuGet caches are reused; for a fresh-download parity check use an empty
`NUGET_PACKAGES` directory. Existing ignored build outputs are reused too, so
run the command in a fresh clone for fresh-checkout parity. Cleanliness checks
ignore global Git settings such as `core.excludesFile` and `safe.directory`, so
the module and its checkouts must be owned by the invoking user. See [local-check prerequisites, cache policy and
failure recovery](Tools/ci/README.md#local-module-check) for details. Builds itself
uses its own CI instead of this module command.

### Add Hexalith.Builds as a Submodule

From a consuming repository root with a recorded Builds gitlink, initialize the
selected revision with Git:

```sh
git -c submodule.recurse=false submodule update --init --checkout -- references/Hexalith.Builds
```

For first-time adoption, select a reviewed release and verify its full commit SHA.
Add the submodule, select that SHA and review the staged gitlink before committing:

```sh
: "${BUILDS_COMMIT:?Set BUILDS_COMMIT to the verified release SHA}"
git -c submodule.recurse=false submodule add https://github.com/Hexalith/Hexalith.Builds.git references/Hexalith.Builds
git -C references/Hexalith.Builds -c submodule.recurse=false checkout --detach "$BUILDS_COMMIT"
git add -- .gitmodules references/Hexalith.Builds
git diff --cached --submodule=short
```

After checkout, `Tools/builds-submodule-init.ps1` in the Builds submodule can
repeat initialization from the consumer root as an ordinary user. It checks for
local changes and verifies the resulting revision.

### Import Build Properties

Use the sample files in `Samples/` as the starting point for consuming
repositories. A typical module root `Directory.Build.props` imports the shared
build props and then sets repository-specific package metadata:

```xml
<Project>
  <Import Project="references/Hexalith.Builds/Hexalith.Build.props"
          Condition="Exists('references/Hexalith.Builds/Hexalith.Build.props')" />

  <PropertyGroup>
    <Product>Hexalith.MyModule</Product>
    <RepositoryUrl>https://github.com/Hexalith/Hexalith.MyModule.git</RepositoryUrl>
    <PackageProjectUrl>https://github.com/Hexalith/Hexalith.MyModule</PackageProjectUrl>
    <PackageTags>hexalith;my module;</PackageTags>
    <Description>Hexalith MyModule Module</Description>
  </PropertyGroup>
</Project>
```

For library projects that should produce NuGet packages, import
`Hexalith.Package.props` from the source-level `Directory.Build.props`:

```xml
<Project>
  <PropertyGroup>
    <ParentDirectoryBuildProps>$([MSBuild]::GetPathOfFileAbove('Directory.Build.props', '$(MSBuildThisFileDirectory)../'))</ParentDirectoryBuildProps>
  </PropertyGroup>

  <Import Project="$(ParentDirectoryBuildProps)"
          Condition="Exists('$(ParentDirectoryBuildProps)')" />

  <Import Project="../references/Hexalith.Builds/Hexalith.Package.props"
          Condition="Exists('../references/Hexalith.Builds/Hexalith.Package.props')" />
</Project>
```

Ordinary builds do not create `.nupkg` or `.snupkg` archives. This prevents
timestamped local packages from accumulating under `bin` on every build.
Create a local package explicitly with
`dotnet pack <project.csproj> --configuration Debug`; release scripts explicitly
pack in Release configuration. Projects remain packable, and
`-p:GeneratePackageOnBuild=true` can opt a build into automatic packaging.

### Import Central Package Versions

`Props/Directory.Packages.props` is the sole NuGet package-reference version
authority for Hexalith repositories. A consumer-root `Directory.Packages.props`
is a version-free wrapper: it imports the shared catalog and may retain only
non-version CPM settings such as its existing transitive-pinning posture.

```xml
<Project>
  <Import Project="references/Hexalith.Builds/Props/Directory.Packages.props"
          Condition="Exists('references/Hexalith.Builds/Props/Directory.Packages.props')" />
</Project>
```

For consumers without transitive pinning, the catalog's
[Aspire target](Props/AspireAppHost.Build.targets) adds a version-free
`YamlDotNet` reference when a project directly references `Hexalith.Commons.Aspire`,
`Hexalith.Memories.Aspire`, or `Hexalith.Parties.Aspire`. For Parties it also
selects the catalog's `Hexalith.EventStore.Aspire` to resolve the patched
`Microsoft.Bcl.Cryptography` dependency. Existing direct references keep their
metadata. These references can appear in the packed library's dependency list.

Do not add consumer `PackageVersion` items, dependency-version properties,
`PackageReference Version` or `VersionOverride` metadata, or a CPM opt-out.
Add a missing dependency to the shared catalog through a reviewed Builds
change, then keep the consuming `PackageReference` version-free. MSBuild project
SDK pins and local tool-manifest pins cannot use CPM; they must be recorded in
`Tools/package-version-exceptions.json` and pass its alignment validator.

Run the catalog, consumer, and exception validators documented in
[`Tools/README.md`](Tools/README.md) before integrating a catalog or wrapper
change.

## Test environment contract consumption

The offline validator also exposes the same strict descriptor reader directly:

```sh
hexalith-module validate --environment /absolute/private/test-environment.json --output json
```

Use either `--environment` or `--manifest`; combining them, or combining an
environment descriptor with `--adoption`, refuses. This route validates schema,
document-local ownership and timing consistency without provisioning services,
fetching schemas, accepting qualification evidence or granting execution authority.
Platform's full-campaign environment uses this handoff contract.


The Tooling `Hexalith.Builds.Tooling.TestEnvironment` namespace provides
`TestEnvironmentContractReader.ReadDescriptor(path)` and `ReadResult(path)`.
They validate strict UTF-8 JSON against the embedded
[`hexalith.test-environment.v1`](schemas/hexalith.test-environment.v1.json) and
[`hexalith.test-result.v1`](schemas/hexalith.test-result.v1.json) schemas, returning
a detached `JsonElement` or atomic metadata-only diagnostics (`HXT101`–`HXT107`).
Both require policy `hexalith.platform.candidate-and-attachment-policy.v1`.
Unsupported versions name the supported version for the requested document kind.
Reads are offline, bounded to 1 MiB and 64 levels, reject duplicate keys and unknown
properties, preserve omitted versus explicit holds, and verify effective timing
and attached outcomes against their own hold.
The CLI package includes both schemas under `tools/net11.0/any/schemas/`.
Tooling is not published as a standalone package: the reader runs inside the
installed `hexalith-module` tool, and module fixtures that validate descriptors
themselves use the published schemas.

Platform owns the canonical contract schemas and lifecycle semantics; these
mirrors support independent consumption. The
[descriptor and result samples](test/fixtures/module/test-environment-v1/) are
fictional contract examples. They illustrate synthetic composition/catalog,
isolation, readiness, startup, deadline and attachment data; unavailable
tool, candidate and artifact producers remain `not-yet-populated`. These samples
grant no runtime qualification. Populated tool,
candidate, gate, loaded-artifact and completion fields remain claims to verify
under the policy. Successful reads never provision resources, authenticate
evidence, admit attachments or migrate the existing native handoff/internal run
records. Attachments are admitted only by `hexalith-module attach` (see G-4 Local Tools). Lifecycle and candidate adoption belong to downstream work.

## G-4 Local Tools

This repository owns two repository-scoped .NET tools. They are the only public
runner and readiness-validator contracts for the G-4 workflow:

| Package ID | Tool command | Purpose |
| --- | --- | --- |
| `Hexalith.Builds.Module.Cli` | `hexalith-module` | Validates a module manifest and owns supported runner lifecycle. |
| `Hexalith.Builds.Evidence.Cli` | `hexalith-evidence` | Validates `hexalith.readiness-evidence.v1` matrices. |

After an approved version is published, a consumer pins both exact versions in
its checked-in `.config/dotnet-tools.json`, then restores and invokes them from
the consumer checkout:

```powershell
dotnet tool restore
dotnet tool run hexalith-module run --manifest module/hexalith-projects.module.json
dotnet tool run hexalith-module down --manifest module/hexalith-projects.module.json
dotnet tool run hexalith-module test --manifest module/hexalith-projects.module.json --profile full
dotnet tool run hexalith-evidence validate _bmad-output/planning-artifacts/implementation-readiness-traceability-matrix.yaml
```

A passing readiness-matrix row binds the artifact's test command, profile and
filter to the row and verifies the hashes of the manifest and fixture. The
artifact's platform metadata is schema-checked. In the synthetic Source
readiness fixture, the reported Dapr runtime and SDK match the manifest for
consistency. Use G-4 P0 acceptance evidence to establish observed native platform
pins, which are checked explicitly against the accepted pin set.

`prepare-build --manifest module/hexalith.module-manifest.v2.json --mode source|package
--workspace <fresh-directory> --output human|json` validates the v2 declaration,
resolves the same workspace and materializes verified MSBuild imports without
allocating a run identity or starting resources. Its output parent must exist;
the destination must be absent and have no symbolic-link ancestors. Source mode
selects Debug; package mode selects Release and retains every Platform identity,
release tag and pinned catalog check. JSON returns `buildPreparation` containing
`workspace`, `mode`, `mappingHash` and the explicit `environment`. Pass those
imports to each restore/build process without evaluating shell text. Existing
files are never overwritten. The CI composite in `Github/prepare-module-build`
restores the exact local CLI pin and exports only validated mapping imports.
This candidate command is absent from accepted CLI 4.35.2: consumer pins and
root Builds revisions require separate producer qualification/publication before
CI can succeed; this change does not select a new accepted tool version.

Set `nativeBuildReuse: true` in the CiCd setup for a module with a v2
`moduleManifest` and a compatible pinned Platform model. The build stage audits
the package-mode Release restore, compiles the solution once, prepares the
composition dependencies, and seals the original MTP and VSTest outputs before
the hooks run. The job exports `CI_PREPARED_NATIVE_BUILD` and
`CI_PREPARED_NATIVE_BUILD_SHA256`.

The shared integration stage uses the immutable build-step outputs for those
two values, along with the same-job managed preparation and successful unit
state. The selected manifest must declare at least one native package suite
for classified integration projects, with no unpaired source-only classified
integration projects. Distinct source profiles for those projects can remain
available to the local runner. Shared CI runs each standalone package owner
suite at its project's ordinal position, with no direct `dotnet test`
fallback. When multiple package profiles are declared, optional
`nativeAttachedProfiles` maps compatible attached package profiles to their
standalone owner profile so they run against the owner's live environment
via repeatable `--attach-profile` reusing the same sealed Release build.
Configure `tests.minimumExpectedTests` for the expected native count. Passed
cases must be distinct, and skips never satisfy the runner-owned path.

The pinned module tool verifies the Release receipt and executable inventory
for the owner and any planned attached profiles before allocating the Platform
owner. CI requires its same-job owner receipt, verified exact-run teardown and
matching successful results with their native TRX reports. A separate
finalizer still recovers exact-run cleanup on cancellation across the legacy
owner receipt and all per-profile owner slots. Retained diagnostics are under
`TestResults/shared-ci/runner-owned` for single-profile modules and under
`TestResults/shared-ci/runner-owned/<profile>` for multi-profile and attached
executions. Shared report/coverage aggregation is not supported with this
runner-owned route and is refused, rather than silently dropping a report.

`nativeBuildReuse` does not enroll a new module in Platform. Use it only with
a package topology that the pinned Platform producer and runtime admit.

For a direct invocation of an admitted package suite:

```bash
dotnet tool run hexalith-module test --manifest module/hexalith.module-manifest.v2.json \
  --mode package --profile <declared-profile> \
  --prepared-native-build "$CI_PREPARED_NATIVE_BUILD" \
  --prepared-native-build-sha256 "$CI_PREPARED_NATIVE_BUILD_SHA256"
```

For local preparation, `prepare-native-build --manifest <manifest>
--build-inputs <inputs.json> --workspace <fresh-directory> --output json` seals
the already audited Release test outputs. Each input uses `role`, `entry`,
`assets` and `project`. For a test use `test.<profile>` and give the absolute
paths to its original DLL, restore assets and project. The command builds the
pinned Platform model and prepares missing composition components. If you supply
the already built model, supply its audited composition components as well.
Keep the returned `nativeBuildReceiptSha256` in the producing job's control channel
and pass it separately from the private `receipt.json`. An attaching suite
supplies the owner run ID and the declared profile. It uses the original
owner's verified test inventory.

`run` and `test` accept `--mode source|package` and default to `source`. CI jobs
that invoke this tool should pass `--mode package` explicitly. The tool resolves
the outermost Git superproject containing
the manifest once, selects the active module and every direct
`references/*` entry in that root's `.gitmodules`, and writes the resulting
mapping to the run workspace (`source-mapping/mapping.json`) and `plan.json`.
A standalone root with one validated v2 owner uses that declaration's canonical
repository identity, even when its checkout directory is renamed. Its source path
remains the actual active checkout. Legacy and multi-module declarations retain
the checkout directory identity; no arbitrary module is selected. Invalid v2
owners and identity collisions refuse before reference initialization. The resolved
identity determines generated mapping property names and the source/package
duplicate identity prefix.
Both modes require each declared direct reference to have exactly one staged
Git gitlink. For an individual module, package mode checks out the active module
when its manifest is in a direct reference. Its package-origin dependencies stay
uninitialized.
A missing or mismatched declaration fails before any build or launch.
Native tests and module projects launched by the AppHost receive the same
mapping hash and generated MSBuild imports. Builds verify the persisted mapping
against that hash before choosing dependencies. A workspace outside Git maps
only its active module.

In source mode, the active module and every root-declared direct reference build
in Debug. An uninitialized direct reference is checked out at its recorded
gitlink without `--recursive` or `--remote`. An initialized direct reference
whose HEAD differs from the staged gitlink fails with `HXW004` without moving
its checkout, except Platform and Builds identity mismatches, which warn in
source mode. Stage that checkout commit with
`git -C <root> add -- ':(literal)<reference>'`, or move it to the staged gitlink
with `git -C <root> submodule update --checkout -- ':(literal)<reference>'`.
The literal pathspec keeps a reference name with `[`, `*` or `?` from matching a
sibling reference. Deinitialize a broken checkout before retrying. An initialized nested submodule
stops resolution before any initialization; deinitialize it manually before
retrying. Package mode leaves dependencies as packages and builds the active
module in Release. Package versions continue to come from the workspace's
central package management. For packages defined by the Platform-pinned Builds
catalog, a generated guard compares the effective version, including
`VersionOverride` and restored versions, with the isolated pinned catalog.
The catalog is evaluated for the consumer project name, so conditional pins
apply to that project. Equivalent exact NuGet ranges are accepted before
restore; the guard checks the resolved package version after restore.
Composition can resolve an extension package with
`CompositionDeclarationOptions.CatalogPackageVersion(packageId, source, projectName)`.
A named consumer requires its recorded view in the Builds-materialized pinned
snapshot; an absent snapshot, absent view or changed snapshot refuses selection.
The two-argument overload retains the default snapshot/catalog behavior.
Without a snapshot, the fallback processes assignments in unconditional
top-level property groups in source order. Unconditional assignments replace the
current value; canonical self-empty guards assign only while it is unset or
empty. Conditional consumer branches remain excluded. Final values must be
nonempty literals; unresolved MSBuild expressions require a materialized snapshot.

McpCli is a short-lived tool, not a server, so its v2 declaration lists no
server. When the active v2 module is `mcpcli`, source-mode `run` and `debug`
build `src/Hexalith.McpCli/Hexalith.McpCli.csproj` under the mapped
`HexalithMcpCliRoot` before the Platform model and before any resource starts.
`test` needs `--profile` naming a declared test; the McpCli declaration
declares none, so `test` refuses it (`HXC002`) and builds nothing.
The build uses Debug, the run's pinned catalog with transitive pinning and
`--artifacts-path <run workspace>/tools/mcpcli`. It never packs or publishes,
and it writes no `bin` or `obj` into the checkout. A ready run reports
`HXI010` with field `mcpcli`, naming
`tools/mcpcli/bin/Hexalith.McpCli/debug/Hexalith.McpCli.dll` under the run
workspace and the mapped project it was built from, and `down` deletes it with
that workspace. A checkout that is unmapped, uninitialized or has no tool
project physically inside it fails with `HXW004`, and a failed build
with `HXR020`. Both name McpCli and the expected project path. A sibling or
nested copy is never used.

From the verified Platform root, use its serverless `platform` declaration to
select EventStore, Tenants, Parties, Folders, Projects, McpCli and Memories.
Projects brings in Conversations through its declaration. The runner checks the
owner graph before starting resources and uses the largest justified startup
deadline in that graph.

```bash
hexalith-module run --manifest module/hexalith.module-manifest.v2.json
hexalith-module debug --manifest module/hexalith.module-manifest.v2.json
hexalith-module run --manifest module/hexalith.module-manifest.v2.json --mode package
```

The complete source run requires root-mapped owner checkouts and McpCli support
for enrolling source Contracts. It builds McpCli in Debug before the AppHost
starts. The complete package run requires authenticated owner snapshots at the
catalog pins, including the released Projects extension, and the root-declared
McpCli gitlink. It initializes that direct checkout when needed and builds
McpCli in Release from a private copy of the recorded commit with catalog-pinned
Contracts. Both builds stay in the run workspace and support CLI and MCP stdio
use. After declared readiness succeeds, `HXI010` reports the effective deadline,
elapsed time and tool path. `hexalith-module down` removes the private build.

The Platform identity is the committed `references/Hexalith.Platform` gitlink
in a module workspace, or HEAD when `hexalith-platform.json` is tracked at
HEAD in the Platform repository. The record has `schemaVersion: 1` and an
optional NuGet `toolVersionRange`. Platform pins Builds through its own
`references/Hexalith.Builds` gitlink. The mapping and run plan record the
identity, composition checkout, release tag, catalog pin, and tool range;
the identity also contributes to the mapping hash. Resolution uses local Git
objects and refs only. Package mode initializes direct Platform and Builds
references at their recorded gitlinks. The complete Platform run also initializes
its root-declared McpCli tool checkout. Other package-origin references stay
uninitialized. Existing checkouts are never moved.

Package mode requires an aligned, clean Builds checkout, an aligned Platform
checkout with a local `v<SemVer>` tag and no changes, and a running tool within
the Platform range. Inside the Platform repository the identity is HEAD, so the
tag and clean-tree requirements do not apply. Source mode reports all identity
conditions as warnings and continues. A Git workspace missing the direct
Platform reference fails in both modes, while its other identity conditions
stay warnings in source mode; a standalone workspace warns in source mode and
refuses package mode. The `toolVersionRange` in Platform's
`hexalith-platform.json` is the record of which tool versions Platform accepts.

Mapping values override optional `Directory.Build.props` source probes and
reconcile references selected by consumer targets before restore. Builds fail
rather than using a sibling, ancestor, or nested source outside the map.
Source-tree Builds AppHost, EventStoreHost and UiHost projects participate in
source-mode reconciliation: EventStore.Aspire, EventStore.Gateway and
FrontComposer.Shell resolve to Debug projects under their mapped roots.
EventStore.Aspire keeps `IsAspireProjectResource="false"` when its package
reference becomes a project reference. In package mode, the source-tree
EventStoreHost and UiHost remain outside consumer reconciliation, preserving
their isolated central package selections. The published EventStore host uses
the public sidecar-channel authorization policy. Source-only route-catalog
and HTTP security APIs are compiled only against the mapped EventStore source;
requesting a run-scoped route catalog with the published package fails at startup.
Generated projects under a run
workspace's `hosts/` directory stay outside reconciliation in both modes;
their existing catalog validation still applies.

Retained source references may forward `Hexalith<Identity>Root` and
`Hexalith<Identity>FromSource` values only when they agree with the verified
mapping. Equivalent physical roots, including relative segments and trailing
separators, are cloned with the mapping's canonical spelling before child
project evaluation. A catalog-matching `Version` may accompany these values.
Unknown, malformed, duplicate, conflicting or unmapped assignments and all
configuration assignments fail with `HXW006` before dependent restore or
compilation. Existing package conversion refusals and child guards still apply;
forwarding cannot select another root or enable a package fallback.

Restoring and building this source graph is a separate prerequisite before use. `CompositionEngine`
launches an already-built Builds AppHost; resolving a run mapping does not
rebuild or select a different AppHost distribution. Source graph verification
therefore establishes a build boundary only. Distribution selection, ordinary
command execution, signed package qualification and hosted acceptance require
their own evidence.
The `HXW` diagnostics identify workspace failures: `HXW001` invalid active
root or manifest location, `HXW002` invalid root references or duplicate source
projects declaring the same package identity, `HXW003`
initialized nested reference, `HXW004` missing or stale direct source, `HXW005`
duplicate source and direct or restored package identity, and `HXW006` an
unmapped project or executable assembly, ambiguous package conversion, or
dependency metadata that changes the selected configuration. Each diagnostic
names the relevant identity or path and a reason.
`HXW007` reports an unavailable identity, record, or catalog pin; `HXW008`
reports composition commit mismatch; `HXW009` reports a Builds catalog pin or
checkout mismatch, or a pinned catalog that cannot be read, evaluated or
materialized, including a private catalog workspace left after refusal;
`HXW010` reports an unsupported or unavailable tool range; `HXW011` reports an
untagged or dirty Platform checkout; `HXW012` rejects a referenced package
version that differs from the pinned catalog, a missing or modified catalog
snapshot, unavailable restored assets, or a catalog package absent from the
active restored target. Package identity refusals list every holding condition
in one command result.

The checked-in [candidate consumer](test/fixtures/package-consumer/README.md)
pins both published tools to `4.29.1` from source
`21ce044ab465ccb2adab58b3d66e394ffbecf3c2`. Its isolated remote restore,
version checks, and synthetic positive/negative controls are recorded in
[the candidate evidence](evidence/g4/published-4.29.1-20261001/README.md).
The selected EventStore `3.110.0` tuple has independently recorded P1R acceptance;
fresh G-6 acceptance remains pending. Publication and contract controls do not
accept P0.
Use only versions actually published by semantic-release.

Pre-release consumers configure the Hexalith GitHub Packages NuGet source and
authenticated package-read access outside the checked-in tool manifest; stable
consumers restore from NuGet.org. Keep those credentials in user or CI NuGet
configuration/secret storage, never in a module manifest, filter, or retained
evidence artifact.

### Declared suites and v1 environment handoff

`hexalith-module test --manifest module/hexalith.module-manifest.v2.json --profile integration`
provisions a fresh runner-owned environment. Repeat `--profile` to execute a
compatible batch sequentially in that environment. Every entry must come from
the same manifest and agree on mode, composition graph and profile-specific
runtime/resources. Missing, duplicate or incompatible selections refuse before
services start. Legacy `--evidence` export supports a single entry only: a batch
with that option refuses before provisioning because the legacy format has only
one timing/report/count set. Normal batches retain each inspected entry report
in owned diagnostics without claiming future suite-completion proof. Source mode
builds Debug assets; package mode keeps the existing Release and pinned catalog
boundaries.

For a governed story lane, declare a unique suite name in the owning module's
`tests` array. Point `entry` at the repository-owned native test project for
that suite and declare its executor, mode, TRX format, and execution and stop
bounds. Keep the intended test membership in that entry. V2 selection takes
the exact suite name through `--profile` and refuses `--filter` before startup.
Run the following after the owner has enrolled a `durable-story-7-1` source
suite and pinned the accepted tool in `.config/dotnet-tools.json`.

```sh
dotnet tool restore
dotnet tool run hexalith-module -- test --manifest module/hexalith.module-manifest.v2.json --profile durable-story-7-1 --mode source --output json
```

The suite consumes the runner's environment handoff and checks persisted state
through the supported runtime. Restore and suite selection are preflight checks.
Governed qualification requires the native results and owned-resource cleanup
evidence from the selected run.

Startup defaults to 600 seconds from the environment request, including mapping
and builds. Valid justified declaration overrides use that same original clock.
Selected suite handoff refuses a caller fallback other than 600 seconds before
provisioning unless the authoritative declarations supply an existing justified
startup override. Actual execution context is also checked before provisioning:
local execution and complete GitHub Actions metadata are supported; other or
incomplete CI context refuses with the missing-context requirements. Every
resource must be healthy and every required per-start verification task must
pass before execution starts. Execution activates separately after readiness:
each entry receives its declared execution limit, and the batch bound includes
the sum of execution and stopping/processing allowances. Final stopping and
cleanup use the active entry's declared stop limit and original stopping
timestamp. Each entry's validated pre-launch descriptor and inspected native
report are archived durably without rereading child-writable paths or renewing
that stopping budget. `execution-timing.json` records activation and the
immutable absolute expiry before launching the child; retries never renew an
active expiry. Selected service and test builds use run-private output paths.
The legacy selection timestamps and source hashes remain immutable evidence
bindings.

Tests receive absolute `HEXALITH_TEST_ENVIRONMENT_PATH` pointing to private
`test-environment.json`, validated with `TestEnvironmentContractReader` before
handoff. It contains credential-free observed endpoints, real run/attempt/owner/
environment identities, authoritative composition content, verified catalog
commit and run instance, synthetic isolation, readiness, startup tasks and
independent deadlines. Credentials remain in the existing separate private
channel. Missing catalog identity or invalid observations refuse handoff;
unsupported descriptor ABIs still refuse. Unavailable candidate, loaded-artifact
and qualification proof stays `not-yet-populated`, and schema validity grants no
acceptance credit. Every resource needs explicit declaration ownership; shared
runner infrastructure belongs to the active selected module's declaration, or
the selected suite's declaring module when no active module is set. Servers and
Memories stores retain their declaring owners. A closure missing explicit
attribution refuses handoff with the prerequisite in its diagnostic.

Local declared suites apply the same lifecycle policy in source and package
modes: success automatically removes owned resources; test/startup failures and
startup/execution timeouts retain surviving resources until explicit cleanup.
Owner cancellation records `cancelled` and cleans up unless an earlier failure
already established retention. The first outcome, cause and UTC time are committed
before cleanup or optional archival and survive later cancellation and retries.
Automatic deletion requires a reader-valid durable terminal result. If publication
fails, the owner stays discoverable with pending cleanup; repair the result path
and retry exact cleanup. CI withdraws active same-job attachments and cleans every owned resource after all terminal paths.

Command terminal status and outcome preserve the first recorded observation.
Later archive or cleanup errors remain in diagnostics and cleanup disposition.
An exhausted stopping allowance does not suppress the finite metadata commit or
renew the execution, archive or cleanup allowance. Unreadable existing outcomes
refuse replacement.

```sh
hexalith-module list --output human
hexalith-module list --output json
hexalith-module down --run-id <owner-run-id> --output json
```

Listing reads durable owner/environment/attempt identities and creation times,
independently of current manifests. It reports failed owners, retention, pending
cleanup and recorded startup/execution deadlines. Execution activation is persisted
before child launch, so running suites expose their actual independent deadline.
Legacy unknowns stay unavailable. Accepted attachments are listed per owner with
their attached run ids, absolute hold deadlines and the latest live deadline; an owner
that passed with live holds shows cleanup as pending, unless an attached failure retained
the environment.

```sh
hexalith-module attach --owner-run-id <owner> --mode source --composition-identity <manifest-sha256> [--hold-seconds 300] --output json
hexalith-module attach --owner-run-id <owner> --mode source --composition-identity <manifest-sha256> --attachment-request-id <issued-id>
hexalith-module attach --end --owner-run-id <owner> --attached-run-id <issued-attached-run-id> --outcome passed
```

`attach` applies policy `hexalith.platform.candidate-and-attachment-policy.v1`. The hold is
omitted (1800 seconds) or whole seconds from 1 to 14400; anything else is refused with
`HXR032` and nothing is clamped, defaulted or recorded. `HXR033` refuses ineligible
targets (hosted, developer-started, unknown, legacy, cross-context or cross-job), `HXR034`
incompatible mode, composition, artifact identity, readiness or isolation, `HXR035` a
finished owner (naming its state; a ready local failure-retained environment stays
attachable until it is stopped or cleaned), and `HXR036` an unknown, ended or expired
retry. Artifact-identity matching is refused as unverifiable until Epic 3 populates expected
and loaded identities. Compatible active CI owners admit only same-repository/run/attempt/job attachments. Completion or cancellation withdraws active holds before cleanup; CI never waits for them beyond its job and never retains failures. The stable reason is the diagnostic field. An accepted attachment records the
original request or omission, acceptance time, effective seconds and absolute expiry, and
issues `originalAttachmentRequestId` and `attachedRunId`; a retry that presents either keeps
the first acceptance and expiry. `--end` requires `--outcome passed|failed|cancelled` and
ends only that attachment. A missing or invalid end outcome is refused with `HXR032`.
Mixed admission/end options, including `--outcome` without `--end`, are refused with
`HXC001`. An attachment's first outcome is immutable; a late end records `withdrawn`
with reason `expired` at the original expiry. Legacy terminal records without an outcome
are shown as `unknown`. Listings show each attachment's outcome, including passive expiry
as `withdrawn`, and include failed attached runs in `failed-runs`.

A passed local owner waits for live holds to end or expire. An attached failure ends that
wait and retains the environment for debugging, with fresh attachments allowed while it
remains ready. The passed owner reports `HXI012`, naming the failed attached runs and
instructing you to run `down` to release the environment. Later owner cancellation preserves
this failure retention; only explicit `down` releases it. Owner cancellation, including Ctrl+C during the success hold wait,
withdraws active attachments with reason `owner-cancelled` before cleanup. Explicit `down`
withdraws them with reason `developer-stop`. Earlier unrecorded expiries are recorded as
`expired` in the same pass, and `HXI011` reports withdrawn run ids and their reasons.
For local or CI selected-test owners that can accept attachments, cleanup state and withdrawal
must be durably recorded before cleanup starts: `down` returns retryable `HXR037` on a
recording failure, while owner cleanup remains pending with `HXT008`. Context-less
and environment-only owners cannot accept attachments; bookkeeping failures keep their
bounded exact-owner cleanup running and report `HXT008`. Cancellation metadata gets its
own finite allowance even when the resource stopping budget is exhausted. After durable
withdrawal, a session AppHost is stopped before provisioning-lock acquisition, including
when that lock later stalls. Sessions whose owners cannot accept attachments (Run,
Debug, profile and environment-only) stop their AppHost before any cleanup lock or
bookkeeping, killing it without waiting once the stopping budget is exhausted, so no
cleanup exit leaves it running. Each command reports each withdrawn run id once.

#### Runner-owned attached suites

```sh
hexalith-module test --manifest <same-v2-manifest> --profile <declared-suite> --mode source --attach-to <owner-run-id> [--hold-seconds 300] [--attachment-request-id <issued-id>] --output json
```

`test --attach-to` runs one declared suite from the owner's own manifest as a runner-owned
attached run of a *live* owner `test` command. It admits a hold under the same admission,
hold limits, lineage and retry rules as `attach`, records an execution request with the hold,
and the owner command picks it up under the attachment lock. The owner re-selects the suite
from its manifest, refuses incompatible or gate-requiring suites, creates
`<owner-workspace>/attachments/<attachedRunId>/` and writes there a private descriptor with
`role: attached`, a private endpoint credential channel bound to the attached run, its report
paths and its plan/readiness snapshots. The owner mints the bearer from its in-memory key.
The bearer uses the subject `g4-native-tests`, which Platform enrolls as a reader of the
synthetic tenant. Its JWT ID (`jti`) is `g4-attached-tests:<attachedRunId>` and its expiry is
`min(execution deadline, expiresAt)`. The owner hands the bearer only to the child, tags the
child with the attached run identity, and keeps the signing key in memory.
Attached runs are always `baseline-only` diagnostics. They use their own paths and run
independently of the owner's candidate decision and gate. The bearer shares the owner
environment's tenant, domain and permission scopes. When the owner supplies an endpoint
credential such as the environment-wide Dapr API token, the supervisor copies it into the
attachment's private credential channel. The access termination detail records the scope of
the attached run's access.
Attached `dotnet test` children run with MSBuild node reuse, the MSBuild server
and shared compilation disabled, so the run-tag kill never reaches build servers shared with the
owner or peers.

The child stops at the earliest of the runner's UTC `expiresAt` (even mid-execution; a later
passing report stays `withdrawn`/`hold-expired`), environment withdrawal (`owner-cancelled`,
`developer-stop`, `ci-job-completed`, `ci-job-cancelled`), or the attached command's own
cancellation (Ctrl+C records `cancelled`; the owner and other attachments keep running). Execution
deadlines and retries never extend the hold. Owner cancellation, explicit `down` and CI job end
keep the existing order: owner state, durable withdrawal, then the owner drains its supervisor
(stop the child, end its access, record termination) before any owner resource stops. A `down`
from another terminal waits up to half the stop budget for the live owner to finish that drain,
then kills processes still tagged with the attached run and records them itself (`HXI013`, or
`HXR038` with leftovers, which keeps owner cleanup incomplete and retryable).

Access counts as ended once the process tree is killed, a run-tag scan finds no surviving
process tagged with the attached run, and the attachment's credential and descriptor files are
deleted; its termination diagnostic states `bearer valid until <exp>; no holder`. There is no
service-side revocation. A surviving process or undeletable file records the item as `failed`
with its identities in `leftoverWorkIds`; it never changes the first outcome, extends the hold or
grants evidence. The attached result is published at
`<state-directory>/diagnostics/<attachedRunId>/test-result.json`, reader-valid with
`role: attached`, the run's own hold end, matching cause and populated `termination`; the
command relays its outcome and exit code (`0` passed, the failing exit for `failed`, `130` for
`cancelled` and `withdrawn`). A local attached failure retains the environment (`HXI012`); CI
never retains.

The live owner renews a lease in its diagnostics directory while it hosts attached suites and
closes it under the attachment lock before it stops hosting. Without a live owner (for example a
failed local owner command that has exited) attached-suite execution is refused before
admission with `HXR033` reason `owner-not-live`, while hold-only `attach` still works. A failed
local owner command stays open until its runner-owned attached runs end. A request the owner
never picks up is recorded as `failed` (`startup-failure`) with not-applicable termination. A
retry presenting the lineage reconnects to the same run without launching a second child and
keeps the first acceptance and expiry; ended or expired lineages refuse with `HXR036`, as do a
lineage that runs another suite (`lineage-suite-mismatch`) and a hold-only lineage
(`hold-only-lineage`, which stays hold-only). Hold-only `attach`/`attach --end` is unchanged; its
ended holds record `not-applicable` termination items, and `attach --end` refuses a runner-owned
attached suite (`HXR036` `runner-owned-attachment`). A `down` retries every runner-owned run
whose termination failed or whose result is unpublished, and an unverifiable drain refuses
teardown like an unrecorded withdrawal (`HXR037`), so nothing stops while attached work may live.
`--attach-to` with `--filter`, `--evidence`, `--candidate-request`, `--with-owner` or
`--ci-owner-receipt`, more than one `--profile`, or a suite needing an owner's retention gate or
access observation (a declared `daprRuntimeVersion`, Memories `functional-retention`) refuses
with `HXC002`; `--hold-seconds` or `--attachment-request-id` without `--attach-to` is a usage
error. `--eventstore-port` with `--attach-to` is also a usage error. Attached descriptors and
fallback results preserve the live owner's original executing
tool and measured environment startup, including its original request, deadline and override.
Attachment preparation never becomes environment startup. Attached suites can capture validated
immutable routing-catalog observations from their exact owner. The Parties lifecycle caller
requires compatible published Builds, Platform and EventStore Testing releases before hosted
qualification; no tool acceptance, qualification or pin is implied.
CI package integration additionally supports `test --ci-owner-receipt <external-file>`.
The tool publishes exact ownership before allocation and refuses an unwritable receipt.
The workflow-owned helper checks the receipt's repository/run/attempt/job bindings,
invokes exact `down --run-id` in a bounded finalizer, rejects unknown discovery or
leftovers and retains only classified redacted documents outside deleted workspaces.
The independent workflow `always()` finalizer retries after cancellation or partial
startup. The explicit `domain-ci-v2.yml` workflow requires isolated success before
blocking package integration and refuses direct/advisory fallbacks. The existing
`domain-ci.yml` entry point retains its legacy interface and supplies no Story 2.8
acceptance. See [domain-ci-v2.md](.github/workflows/domain-ci-v2.md) for migration,
explicit pull-only secrets and separate publication/hosted-qualification gates.

A fresh v2 qualification may explicitly add authenticated reference owners with
`test --with-owner tenants` (repeat the option for distinct `eventstore`, `tenants`
or `memories` owners). Selection is additive: each selected owner's declared
transitive dependencies remain included, and default/domain closure is unchanged.
Unknown, malformed and duplicate identities refuse before workspace resolution.
Expanded-owner runs bind the canonical request to their issued run, attempt,
source and composition identities with a purpose-separated authentication tag;
the per-run key stays in memory and the private AppHost environment. The parent
requires verification before either preflight or startup. Candidate reuse and
attachments are refused for this opt-in until they have a matching scope contract.
The shared v2 workflow exposes the same request as the optional
`integration-test-reference-owners` input. Selection grants no package capability:
Platform must independently admit the exact published cohort. In particular,
Memories package catalog runtime remains unqualified. The Memories version that
the catalog selects is the `HexalithMemoriesVersion` pin in
`Props/Directory.Packages.props`. That selection does not extend Platform's finite
package admission or prove full Parties runtime compatibility.
The package EventStore seed
enables its technical catalog receiver only for the actual resolved public Gateway
4.0.4, 4.1.0 or 4.2.0 assembly; unknown and near-miss versions retain the existing finite receiver.

The SDK 4.2 compatibility views select EventStore 4.2.0 from released source
`aa16227bd07f0564a3026d619a5abd973e02656f`. Its v2 declaration retains SHA-256
`21eda6da824d5ae6135ff342dd8a5aae950b02420319b953a836dddeb00ce495`; the older
4.1.0 release authority remains separately recorded. This adoption retains the
upstream Dapr runtime and CLI 1.19.1, Dapr .NET SDK 1.19.0 and Aspire 17.0.0
with Toolkit 17.0.0-beta.1052. Platform must independently enroll and qualify the
new package cohort before a sealed runtime run can use it.

Withdrawal records outcomes; termination of attached processes at expiry is deferred to
the Platform follow-up `attached-test-execution-and-expiry-enforcement`.
Exact cleanup accepts an omitted, missing or changed manifest, removes only the
requested owner's resources and claims, and can be retried safely. Exporting
`--evidence` requires an explicit `--manifest`. Incomplete cleanup exposes exact known container/process/workspace/claim leftovers and
explicit discovery uncertainty.
Valid listing rows remain visible alongside an incomplete-list diagnostic when
another state file is corrupt. Both output formats include known leftovers, and
explicit down returns the durable result path.

Validated `hexalith.test-result.v1` results live at
`<state-directory>/diagnostics/<run-id>/test-result.json`, outside deleted run
workspaces. The default state directory is the current user's local application
data directory under `hexalith-builds/g4-runs`. Classified diagnostics and inspected
native reports remain beside the result. A partial startup result preserves issued
identities and independent startup deadlines, with unavailable catalog, readiness,
endpoint and artifact proof explicitly unpopulated. Cleanup and retention advance
without replacing the first terminal outcome. These local results remain diagnostic
and grant no candidate acceptance or package runtime qualification.

Startup elapsed seconds freeze once when readiness, startup failure, timeout or interruption
is observed, before diagnostic collection or teardown. First and refreshed results, durable
owner state and startup summaries reuse that measurement and the original request/deadline.
A later exact `down` of an interrupted startup records when recovery observed the interruption;
it cannot reconstruct an unobserved death instant. Legacy unavailable facts remain unavailable
with classified lifecycle explanations.

Before allocation, the runner captures `hexalith-module`, its actual CLI informational version
without build metadata, and an executing-binary content identity. Hashing failure refuses fresh
provisioning. The digest subject is the exact UTF-8 bytes (no BOM or final newline) of a compact
JSON manifest with properties in this order: `schema: hexalith.executing-tool-manifest.v1`,
`algorithm: sha256`, then `binaries`. The binary array is sorted by ordinal filename and contains
`Hexalith.Builds.Module.Cli.dll` and `Hexalith.Builds.Tooling.dll`; each entry has `name`, then
`contentIdentity: sha256:<lowercase SHA256 of the entire binary file>`. The tool's content
identity is `sha256:<lowercase SHA256 of those manifest bytes>`. No paths, packages or credentials
enter the manifest. Exact original manifest bytes remain an internal, redacted,
content-addressed `executing-tool-<digest>.json` diagnostic after workspace deletion and through
CI artifact retention. This identifies binary content, not package provenance; the independent
adoption, acceptance and integration qualifications stay unavailable. A later cleaner or
reconnect preserves the original executor rather than hashing itself.

Owner termination separately reports native child work (`native:<run-id>`), environment work
(`environment:<run-id>`) and issued access (`access:<run-id>`). Unissued work/access is
`not-applicable`; retained environment services and issued access stay `pending`. Observed native
exit plus verified absence of native descendants can report terminated work while its environment remains pending.
Each selected native entry adds a private inherited execution tag, so bounded descendant stopping excludes
retained environment services and other entries. Selected dotnet children disable reusable MSBuild
and compiler workers to keep those workers inside their issuing execution. Discovery uncertainty
reports failed native termination and known unresolved process identities within the original stopping
allowance. Discovery proves absence of processes retaining the ownership tag; a child that removes
ownership tags escapes the existing tag-based cleanup boundary and supplies no process-containment proof.
Repeated publication preserves the observation time of each unchanged status.
Verified exact cleanup/deletion advances environment and access to `terminated`; failed or
unverifiable cleanup reports `failed` with classified diagnostics and known leftovers. A passing
test alone proves neither environment deletion nor access revocation. Recovery preserves the
first outcome, original executor and startup facts while termination observations advance.

Batch archives under `entries/<entry-name-sha256>/` are authoritative for each
entry. Top-level `test-environment.json` and `execution-timing.json` are
replaced for each entry and describe the last archived entry.

The closed `hexalith.module-run-evidence.v1` schema now adds `selections`,
`executionTiming`, and resource ownership/observation/endpoint fields. This is
an additive change that is forward-incompatible with validators embedding the
prior closed v1 schema: pinned validators must move with this tool. Earlier
artifacts remain supported by the current validator.

Managed exclusive listener claims are atomic across runner processes. When a
default allocation conflicts, the runner allocates fresh ports and retries, up to 64
attempts; only if every attempt conflicts does the run fail with `HXR031`
naming the last blocking run. An explicit `--eventstore-port` fails on its first conflict
and names that blocking owner. Independent environments coexist. Port
probes are not operating-system reservations. Claims are released only after the
existing ownership-limited cleanup verifies that the owning resources are gone.
`down --run-id <owner>` continues to target only that run.

### Explicit endpoints and attached routing snapshots

Fresh `run`, `debug` and `test` owners accept `--eventstore-port 18080`.
The integer must be 1–65535. The runner claims that actual EventStore HTTP
endpoint before binding it. Platform v2 binds this run-plan port through the
compatible Platform composition model release. A managed conflict fails as `HXR031`
and names the blocking owner. If the runner cannot bind the requested loopback endpoint
during its pre-launch probe, `HXR020` identifies that endpoint. Other endpoints retain
independent allocation. Combining
`--attach-to` with `--eventstore-port` produces a usage error before startup because
an attached suite uses the live owner's endpoints.

A declared attached suite may consume validated immutable public routing
snapshots from its exact owner and environment. It receives its own descriptor,
credentials, process identity, output and first result. Owner candidate gates and
live access observations remain refused. The original hold expiry bounds access
and is unchanged by reconnection. This prerequisite requires a compatible tool
release before downstream package callers can qualify it; it changes no tool pin
or qualification claim.

### Authenticated candidate selection (policy v1)

`hexalith-module test --manifest <v2-manifest> --profile <suite> --mode package
--candidate-request <signed-request.json>` selects only the committed revision
issued by the approved Builds `candidate-policy.yml` reusable workflow under
`hexalith.platform.candidate-and-attachment-policy.v1`. Calls without a candidate
request remain explicitly `baseline-only` diagnostics. Candidate selection refuses
local/source execution, uncommitted inputs, a different module/revision, unavailable
GitHub authentication, changed/closed/reopened/retargeted requests and superseded
attempts before services start. The candidate checkout must be clean and exact;
keep issuance and result files outside tracked candidate inputs (for example,
`RUNNER_TEMP`). Each job attempt permits one candidate invocation; preserved
diagnostics prevent reuse of its producing run even after active state cleanup. Selection does not confer acceptance or release authority.

The workflow issues a private envelope containing base64 payload bytes and a GitHub
OIDC attestation whose audience is `hexalith-candidate-v1:<sha256(payload)>`. The
runner verifies RS256 against GitHub's TLS JWKS, the exact reusable workflow ref
and SHA, protected environment, repository, run and attempt. Saved observation JSON
is never authentication. The original workflow run identifies the decision; reruns
retain it with distinct producing runs/attempts and `run_attempt` sequence. A new
release workflow dispatch on `refs/heads/main` is a distinct request, even at
identical bytes; other dispatch refs are refused. PR
selection also checks its original workflow-run head/base/merge identity, current
open epoch (including reopen/retarget events), exact committed merge parents and
current base branch tip. Only the newest registered workflow request/attempt can
qualify; queued, failed and cancelled successors supersede older passes.

Selection and final validation also require a fresh nonce-bound consumer OIDC
proof from the approved Builds consumer workflow at the same enrolled revision.
Only `candidate-consumer.yml` can supply that proof. Its fresh nonce binds the
decision digest and attempt. The host never archives a consumer proof.

The [protected enrollment](Github/governed-provenance/README.md#candidate-enrollment)
is empty. Each dedicated workflow resolves it at its own verified release
commit. The consumer supplies `HEXALITH_CANDIDATE_GATE_CONFIG` and the read-only
`HEXALITH_CANDIDATE_GITHUB_TOKEN` to the runner. It derives `WorkflowRef`,
`WorkflowSha`, `Repository`, `Environment`, `CallerWorkflowPath`,
`CallerContentIdentity`, `ConsumerJobId` and `ConsumerJobName` independently
from the repository entry, immutable release and exact managed caller.
None of these trusted coordinates are accepted from a candidate request. Missing
enrollment, reviewers, API access, signature keys or complete observations refuses.
Archived issuance attestations may outlive their JWT expiry: they authenticate only
the immutable original issuance; every use still requires fresh authenticated GitHub
request and attempt observations. They are never bearer access credentials.

`hexalith-module validate-result --candidate-request <signed-request.json>
--environment <test-environment.json> --result <test-result.json>` refetches authority,
compares immutable descriptor/result bindings, checks explicit empty reuse lineage,
package/Release disposable Linux GitHub-hosted execution, artifact identities,
required suite completion and applicable tool qualifications. All policy refusals
use `HXP301` with a stable named condition. It never promotes local, baseline,
cancelled, withdrawn, incomplete or foreign evidence.

`domain-ci.yml` and `domain-ci-v2.yml` carry no candidate wiring and request only
`contents: read`.
GitHub validates a called workflow's job permissions before evaluating `if:`, so
an opt-in job requesting `id-token: write` breaks every caller that grants only
`contents: read`. `candidate-policy.yml` remains a standalone reusable workflow.
CiCd delivers a separate caller only on explicit opt-in.
That workflow must supply the trusted gate configuration from Builds-owned
per-repository enrollment at its own workflow SHA, never from consumer scripts.
There are no publication permissions or provider credentials in this gate.

The protected [Builds issuer](Tools/tool-qualification/adopt.py) signs adoption
for the exact release and runner conformance cases. Platform separately issues
integration qualification and acceptance. The [tool verifier](src/libraries/Hexalith.Builds.Tooling/CandidatePolicy/ToolQualification.cs)
checks the three authenticated records against the original CLI and Tooling
manifest at launch and again during validation. Its fixed host policy and
archives must be provisioned independently under `/etc/hexalith/tool-qualification`.
See Platform's `eng/tool-qualification/README.md` for the issuance order and trust inputs.

Missing or invalid authority refuses with HXP301. The signed test records pass
only the tool check. Complete fixture documents still refuse with
`candidate-observation-authentication-unavailable` pending independent suite
and producer evidence. No live issuer or candidate is enrolled.

### Platform version catalog and startup prerequisites

The tools are published. The `toolVersionRange` in Platform's
`hexalith-platform.json` is the authoritative record of Platform-accepted
versions. Versions up to and including `4.32.0` are not Platform-accepted;
publication and local contract probes grant no Platform acceptance.

`Props/Directory.Packages.props` is the authority for package, AppHost SDK,
Dapr runtime/CLI and Redis selections. Tool builds embed a deterministic
snapshot of the evaluated catalog and the selected EventStore.Aspire package's
Toolkit dependency range. Installed tools read this snapshot offline outside
a source checkout. Missing, duplicate or malformed selections and missing or
invalid package metadata fail the build without fallback versions. Controlled
build overrides must agree with the catalog; changing a selection requires
editing the catalog before rebuilding.

The fixed legacy `schemas/hexalith.module-manifest.v1.json` contract retains
EventStore, Dapr runtime, Dapr SDK and FrontComposer consts. Edit those consts
alongside a catalog pin change; `PlatformPinSchemaAndRuntimeValidationRemainInParity`
enforces their parity. Bound evidence fixtures under `test/fixtures` record all
four pins and are validated against the catalog, so a change to any of them
requires requalifying those fixtures. An EventStore selection change also
requires updating `Tools/G4PackageQualification.functions.ps1` and
`Tools/test-g4-tool-package-contracts.ps1` before their expected run evidence
can change.

Building Tooling requires `pwsh` on `PATH` and access to configured NuGet feeds
when the selected EventStore.Aspire nuspec is not cached. Running
`Tools/validate-package-version-exceptions.ps1` also requires `python3`. Catalog
and installed-tool contract tests load the net11.0 Tooling assembly and require
PowerShell 7.6 or later.

Run `pwsh -NoProfile -File Tools/validate-platform-version-catalog.ps1` to
validate the Platform EventStore.Aspire/CommunityToolkit.Aspire.Hosting.Dapr
pair using NuGet dependency range semantics.

Before descriptor discovery or run resources, `run` and `test` of executable
manifests probe `aspire --version` within a finite bound. Aspire CLI must match
the selected AppHost SDK, including its prerelease identity; build metadata is ignored.
`HXR015` reports the observed CLI and expected SDK versions in human and JSON
diagnostics. Install the version named by the diagnostic and retry. Declaration
and evidence validation, help and `down` do not require Aspire.

The packaged AppHost's assembly metadata names the DCP, dashboard, project and
intermediate-output paths of the machine that built it. Before starting it,
`run`, `debug` and `test` resolve DCP and the dashboard from this machine's NuGet
global packages folder (`NUGET_PACKAGES`, otherwise `~/.nuget/packages`) at the
catalog Aspire version, and give the AppHost directory and the Aspire store
run-private directories under the run workspace. `HXR016` names a missing
`aspire.hosting.orchestration.<rid>` or `aspire.dashboard.sdk.<rid>` package;
no other location is tried. Restoring any AppHost that uses the catalog
`Aspire.AppHost.Sdk` version caches both packages.

### Platform Declaration v2 Enrollment

Validate local Platform declarations together before composition:

```powershell
dotnet tool run hexalith-module validate --manifest module/first.json --manifest module/second.json --output human
dotnet tool run hexalith-module validate --manifest module/first.json --output json
```

Add `--adoption` to report a domain module's static enrollment requirements:
`workspace`, `declaration`, `references`, `gitlinks`, `nested-references`,
`tool-pin`, `hosting-inventory`, `dependency-selectors`, `dapr-subscriptions`,
`eventstore-image` and `eventstore-extensions`. `eventstore-image` fails any tracked
module build file whose `ContainerRepository` or `ContainerImageName` publishes
`eventstore`, except the EventStore server owner's own
`src/Hexalith.EventStore/Hexalith.EventStore.csproj`. `eventstore-extensions` fails a
declared EventStore extension package whose tracked `src/<packageId>/<packageId>.csproj`
is missing or directly references a Dapr client (`Dapr.*`) or a known provider SDK,
unless the entry names the module's own AD-9 exception and the SDK is that exception's
own. Dapr reached through the EventStore extension API packages is the API itself and is
not inspected.
Each row gives the requirement, PASS/FAIL, a workspace-relative file and a reason.
JSON output adds the rows as `adoption` with the fixed `adoptionScope` statement.
Any failing row exits `1`, and independent requirements are still reported. The
check only reads the active module Git workspace and its tracked files. It never
initializes references, resolves a source mapping, restores packages or starts
resources. It is a bounded static check: it cannot prove runtime behavior or
replace human source review and SM-2 verification. Module owners follow the
Platform [domain-module enrollment guide](https://github.com/Hexalith/Hexalith.Platform/blob/main/docs/domain-module-enrollment.md).

The strict [Draft 2020-12 schema](schemas/hexalith.module-manifest.v2.json)
defines all five groups: identity, runtime, surfaces, integration and lifecycle.
Configuration keys preserve SDK spelling, including `APP_API_TOKEN` in secret
bindings and extension configuration inputs. Keys contain colon-separated
segments starting with an ASCII letter; single underscores may separate
alphanumeric words. Empty segments, whitespace and control characters are
rejected, and the complete key remains limited to 256 characters.
Unused capabilities use empty collections. Runtime replicas default to one;
startup defaults to 600 seconds (ten minutes). Overrides require a positive
finite duration and a nonblank justification. Required servers need usable
readiness. Tasks declare a scope and authority class; executable references
must be existing canonical repository-relative files. Validation only reads
these files. It never starts servers, executes tasks or changes declarations.

Optional `runtime.eventStoreExtensions` entries enroll EventStore extension
packages into the single Platform-composed `eventstore` host (AD-13). Each closed
entry supplies `packageId`, `extensionId`, a positive `extensionApiMajor`,
`configurationInputs` and an optional `providerException`. This field is distinct
from `runtime.extensions`, which names owner server and hosting packages. EventStore
owns the supported extension-API majors; Platform checks the declared major against
the composed server, so validation checks only its shape. Validation also reports:

- `HXP025` (`eventstore-extension-secret`): a `secret` or `dynamic-secret` input,
  unless the entry names the module's own AD-9 exception and the reference is that
  exception's own secret (`<exception>` or `<exception>-<purpose>`).
- `HXP026` (`eventstore-extension-dapr-role`): an input whose key or reference binds
  a declared `runtime.dapr` role; extension packages declare no Dapr roles.
- `HXP027` (`eventstore-extension-provider-exception`): a named AD-9 exception whose
  spine-admitted owner is another module (all four current exceptions belong to
  `memories`), or that the owner does not declare as its own `runtime.providerExceptions`
  entry. Self-declaring ownership grants nothing.
- `HXP028` (`eventstore-extension-duplicate`): the same extension id or package
  (package identity ignores case) declared twice in the declaration set, naming each
  declaring module once.

Each message names the module, the package and the offending key, role, exception or
duplicate.

The following complete example exercises every group. Its `README.md` task
references illustrate local path checks; a module supplies its own real task
files. The same example is retained as
[test/fixtures/module/platform/valid.json](test/fixtures/module/platform/valid.json).

```json
{
  "schema": "hexalith.module-manifest.v2",
  "modules": [
    {
      "identity": {
        "moduleId": "sample",
        "servers": [
          {
            "id": "api",
            "appId": "sample-api",
            "resourceId": "sample-api-host",
            "enabled": true,
            "required": true
          }
        ],
        "dependencies": []
      },
      "runtime": {
        "dapr": [
          {
            "role": "events",
            "capability": "pubsub",
            "recoveryClass": "rebuild-only",
            "configurationKey": "Dapr:EventsComponent"
          }
        ],
        "extensions": [
          {
            "packageId": "Hexalith.Sample.Extension",
            "configurationInputs": [
              {
                "key": "Sample:Setting",
                "source": "configuration",
                "reference": "sample-setting"
              }
            ]
          }
        ],
        "resources": [
          {
            "server": "api",
            "requests": {
              "cpu": 0.25,
              "memoryMiB": 128
            },
            "limits": {
              "cpu": 1,
              "memoryMiB": 512
            },
            "volumes": [
              {
                "name": "data",
                "mountPath": "/data",
                "sizeMiB": 1024,
                "accessMode": "read-write-once",
                "recoveryClass": "authoritative-restore"
              }
            ]
          }
        ]
      },
      "surfaces": {
        "interfaces": [
          {
            "name": "sample-api",
            "server": "api",
            "protocol": "http",
            "routePrefix": "/sample",
            "exposure": "internal-only",
            "surfaceClass": "agent",
            "authorization": {
              "policy": "authenticated",
              "permissions": [
                "sample.read"
              ]
            },
            "callers": [
              "mcpcli"
            ],
            "operations": [
              {
                "name": "read",
                "kind": "query",
                "authorizationPolicy": "sample.read"
              }
            ]
          }
        ]
      },
      "integration": {
        "topics": [
          {
            "name": "sample-events",
            "role": "events",
            "deadLetter": {
              "strategy": "topic",
              "topic": "sample-dead-letter"
            }
          }
        ],
        "secrets": [
          {
            "name": "provider-access",
            "configurationKey": "Sample:ProviderAccess"
          }
        ],
        "dynamicSecretNamespaces": [
          {
            "name": "sample-credentials",
            "owner": "sample",
            "configurationKey": "Sample:CredentialsNamespace"
          }
        ],
        "identityNeeds": [
          {
            "name": "sample-client",
            "audience": "sample-api",
            "roles": [
              "reader"
            ],
            "claims": [
              "eventstore:tenant"
            ],
            "applicationPrincipal": true
          }
        ],
        "egress": [
          {
            "name": "provider",
            "protocol": "https",
            "destination": "sample-provider"
          }
        ],
        "providers": [
          {
            "name": "sample-provider",
            "capability": "external-storage",
            "tenancy": {
              "mode": "per-environment",
              "configurationKey": "Sample:ProviderTenant"
            }
          }
        ],
        "workers": [
          {
            "name": "publish",
            "kind": "external-effect",
            "disableControl": {
              "configurationKey": "Sample:PublishDisabled",
              "disabledValue": true
            }
          }
        ]
      },
      "lifecycle": {
        "readiness": [
          {
            "server": "api",
            "kind": "http",
            "endpoint": "/health/ready"
          }
        ],
        "tasks": [
          {
            "name": "verify",
            "scope": "per-start-verify",
            "authorityClass": "application",
            "executable": "README.md",
            "arguments": []
          },
          {
            "name": "recover",
            "scope": "recovery",
            "authorityClass": "recovery",
            "executable": "README.md",
            "arguments": []
          }
        ],
        "recoveryHooks": [
          {
            "name": "restore",
            "task": "recover",
            "resource": "data"
          }
        ],
        "fenceHooks": [
          {
            "name": "fence",
            "task": "recover",
            "resource": "data"
          }
        ],
        "replay": {
          "reopenBeforeReplay": false
        },
        "startup": {},
        "criticalFlows": [
          {
            "name": "sample-read",
            "surface": "sample-api",
            "operations": [
              "read"
            ]
          }
        ],
        "smokeSurfaces": [
          {
            "name": "sample-smoke",
            "surface": "sample-api",
            "suite": "sample-smoke-suite"
          }
        ],
        "classification": {
          "changeClass": "additive",
          "reason": "Initial sample enrollment"
        },
        "recoveryInventory": [
          {
            "name": "data",
            "recoveryClass": "authoritative-restore",
            "owner": "sample",
            "dependencies": [],
            "restoreHook": "restore"
          }
        ]
      }
    }
  ]
}
```

File diagnostics include `source` (the supplied file relative to the current
working directory), `field` (the complete indexed property path), and `message`
(the reason), together with the stable `ruleId`, `phase`, `category` and optional
`hint`. JSON syntax failures also set optional `location` to `line:byte`: the
1-based line and the 1-based UTF-8 byte offset within that line, which differs
from the character column after non-ASCII text. Human output renders these same fields; JSON output returns a single
`status`, `outcome` and `diagnostics` object. Credential values are never copied
into diagnostics. Errors aggregate deterministically across files, including
all duplicate module, app and resource identity locations. Any error returns
exit `1` and no usable declaration set. Success returns `0`; cancellation
returns `130`. Validation accepts at most 256 files, with each UTF-8 document
at most 1 MiB and 64 levels deep. The schema is embedded in Tooling and shipped
under `tools/net11.0/any/schemas/`, so installed validation uses no source checkout
or remote schema downloads.

`source` and `field` are not present on every diagnostic:

- `HXP013` reports the 256-file limit (`source` `manifest`) and the 1 MiB file limit (the file `source`, field `$`). `HXP015` reports an empty request (`source` `manifest`) and a missing required field (the file `source` and the missing property path).
- Cancellation (`HXC130`) and usage (`HXC001`) diagnostics have no `source`.
- A credential-bearing manifest path is reported as `[redacted manifest path]`.
- On Windows, a manifest on a different volume from the working directory is reported by its absolute path.

The enrollment window accepts the current and previous Platform major, bounded
by the first Platform major, 2. Initially only `hexalith.module-manifest.v2`
is eligible. Legacy v1 continues to serve the existing `run`, `down` and `test`
qualification contracts and can never enroll in Platform. Local validation and
package contract probes do not grant Platform tool acceptance or change pins.

### Module Manifest and Runner Contract

`hexalith-module` accepts a strict `hexalith.module-manifest.v1` JSON file.
All descriptor, UI, and fixture paths are forward-slash, repository-relative
paths. Validation rejects unknown or duplicate fields, duplicate identifiers,
path escapes, placeholders, unreadable files, unsupported pins, malformed
dependencies, and secret-bearing values before any lifecycle work.

The profile classes are `pure-domain`, `host-contract`, `persisted-boundary`,
`restart`, `two-instance`, `authenticated-browser`, `authenticated-cli`, and
`authenticated-mcp`. They define runner handoff contracts; they do not turn a
product assertion into a runner-owned pass claim.

Use `--output json` for a machine-readable diagnostic, and `--evidence
<repository-relative>.json` to atomically retain canonical
`hexalith.module-run-evidence.v1` metadata. Filter values are retained only as
SHA-256 fingerprints. Evidence identifies volatile timestamps and run IDs so
semantic comparisons remain deterministic.

The exit-code contract is stable: `0` success, `1` usage/manifest, `2`
prerequisite unavailable, `3` topology/lifecycle, `4` product/test, `5`
persisted state, `6` evidence schema/policy, and `130` cancellation. The
first causal failure is retained; a later evidence-write failure cannot rewrite
an earlier runner failure.

The native-report parser validates TRX counters emitted by both VSTest and
Microsoft Testing Platform/xUnit v3. Missing or invalid reports, zero matching
tests, all-skipped tests, and failed test counts are explicit non-passing
product/test outcomes once a live test invocation supplies a report. Parser
coverage alone is not persisted-runtime proof.

G-6 evidence is validated against one dated baseline passed with `--baseline`;
each `Tools/runtime-toolchain-baseline*.json` file owns its exact tuple and
approval date, and packets bind their baseline by SHA-256. Approval authority
stays in the validator: the approver and the Builds, Platform and
FrontComposer/Web owner roles must match its allowlist, the approval date may
not follow the packet capture, a support-table-listed Dapr pair must equal the
tuple's runtime and .NET packages and carry an approval decision, and the
tuple's Aspire SDK must be one of the audited AppHost SDK pins. Every audited
literal pin must set the Dapr CLI, Dapr runtime or Aspire CLI role, either in its
own text or, for a `default:` or `version:` pin, through its YAML context (the
enclosing `dapr-version`/`dapr-runtime-version` workflow input, or the `with:`
block of a Dapr CLI setup step), and must equal that role's tuple value exactly;
each role needs at least one pin, and a pin that sets no role is rejected. The
mutation-controls command record must be exactly the self-test's
`G6-EVIDENCE-MUTATIONS-PASSED` result line, every count included. The pending
2026-09-29 candidate baseline records the explicit Dapr runtime `1.18.2` / .NET
package `1.18.10` exception with Toolkit `13.5.1-beta.770`; it is not a
support-table-listed pair. The selected Toolkit and Fluent UI versions are maintained in
`Props/Directory.Packages.props`. Live qualification requires fresh G-6
acceptance for those exact versions. The executable fixture and installed runner implement public
composition and the native `full`/`full-mtp` persisted profiles; retained Stage
5 evidence qualifies their historical local scope. `HXR003` applies to the
metadata-only descriptor fixture, and unsupported executable profiles return
`HXR029`. Neither result implies current published persisted qualification.
`down` remains idempotent and removes only invocation-owned resources.

### Evidence Validator Contract

`hexalith-evidence validate <matrix.yaml>` parses YAML with duplicate-key
checking before strict schema and policy validation. Diagnostics are sorted by
source, row, rule, field, location, and hint. The validator rejects an
undeclared row status such as the currently unresolved `blocked` matrix status;
it does not mutate a consumer-owned matrix or invent status semantics.

Rows that claim passed or failed execution must reference a readable,
repository-relative JSON artifact with the declared
`hexalith.module-run-evidence.v1` schema and SHA-256. Future-path references
remain valid for `pending`, `blocked-external`, and `not-verified` rows.
The positive evidence fixture is a schema/validator contract sample only; it
is not persisted-runtime acceptance evidence.

A `passed` row is additionally bound to the exact inputs its artifact records.
Its `verification_command` must be the canonical space-delimited `test`
invocation carrying `--manifest`, `--profile`, and `--filter` once each, its
`fixture` must be the repository-relative fixture the named manifest profile
selects, and the artifact's own command must be the canonical
`--filter-sha256` form the runner emits. The declared manifest and fixture are
re-hashed from the current checkout, so a `passed` row cannot cite inputs that
have since changed. Every mismatch is the stable `HXE152` policy failure, and
the raw filter is never retained in a diagnostic. Because those hashes are
byte identities, check out byte-bound manifests and fixtures with LF endings
on every platform, as this repository pins for its own evidence fixtures.

### Metadata and Troubleshooting

Do not put bearer tokens, credentials, source payloads, raw environment dumps,
or protected tenant/resource values in a manifest, filter, fixture, or
retained artifact. The tools reject manifest secret-bearing values and avoid
retaining raw filters. If a command returns `2`, resolve the documented
external prerequisite rather than treating the run as a pass. If a command
returns `6`, correct the evidence path, schema, hash, status declaration, or
policy diagnostic and rerun it.

## Tooling test prerequisites

On Linux, `Hexalith.Builds.Module.Tests` requires a C compiler available as `cc`
for its native metadata fault probes. The tests compile a private shim and run
it in isolated subprocesses to verify interrupted locks, failed storage flushes
and cancellation during flush retries.

## Environment Detection

The build properties set environment flags used by consuming projects:

- `CIBuild`: Set to `true` in GitHub Actions or Azure DevOps.
- `IDEBuild`: Set to `true` in Visual Studio, ReSharper, VS Code, or Cursor.

## Version and Release Management

Releases are driven by semantic-release and Angular Conventional Commits.
Release jobs analyze commits, calculate the next version, create a Git tag and
GitHub release, and publish the configured tool or NuGet packages. They do not
commit generated release files back to protected branches.

In modules using the shared `release.yml`, a documentation change with the
exact scope `readme` selects a patch so NuGet can display the updated packaged
README. Use `docs(readme)` for a change to the README shipped in a package.
Other documentation scopes leave the module version unchanged. The normal
CI, approval, and publication checks still apply.

Builds uses the local shared `release.yml` runtime and caller-owned
`Github/publish` composite. Manual dispatch on main requires green exact-source
`builds-ci.yml`, the exact boolean publishing switch and current-dispatch
security gates. Shared Builds rules select the stable version, build/pack once
with NuGet auditing, and produce the authenticated original release artifact.
The caller's `hexalith-release` publisher consumes its eight-field handoff,
publishes the original bytes with duplicate-safe retries and creates the tag
last. A workflow-tree change may produce `ready` for separate AD-18 publication.
Only the publisher receives OIDC and environment-scoped push credentials.

Interrupted releases complete from their authenticated original artifact,
without rebuilding or rechecking historical CI/configuration. If that artifact
is unavailable, any listed package retains the draft and fails conservatively;
anonymous package lookup cannot authorize deletion or version reuse. Preserve
existing tags, registry history and marked drafts until separately authorized
maintainer disposition. See [quality and release contracts](Tools/ci/README.md)
and the [3-6 rollout results](docs/cicd-3-6-builds-shared-release-results.md).

This repository's `commitlint.config.mjs` accepts `build`, `ci`, `docs`, `feat`,
`fix`, `perf`, `refactor`, `revert`, `style`, and `test` as commit types. Use
`build(deps)` for dependency catalog and package audit maintenance. Before
committing, validate the complete message from this repository with its pinned
CLI: `npx --no-install commitlint --edit /path/to/message.txt --verbose`.

Domain modules release intentionally through a manually dispatched caller and
the protected-environment reusable
[`domain-release.yml`](.github/workflows/domain-release.md) workflow with a
module-owned `.releaserc.json`. The legacy
[`Github/package-release`](Github/package-release/README.md) action and its
`release.config.json` remain only for pre-domain-workflow repositories.

Package publishing behavior:

- Stable versions are published to NuGet.org through Trusted Publishing. The
  protected Release job exchanges its GitHub OIDC token for a short-lived key
  immediately before publication; no stored NuGet API key is required.
- Pre-release versions are published to GitHub Packages with `GITHUB_TOKEN`.
- Debug and non-release local builds receive a generated `VersionSuffix` from
  `Hexalith.Package.props`.

The maintainer coordinates Builds' nuget.org Trusted Publishing policy for
repository `Hexalith/Hexalith.Builds`, caller `builds-release.yml`, environment
`hexalith-release` and package scope `Hexalith.Builds*`. The caller uses
`vars.HEXALITH_NUGET_USER`; its publisher receives the Builds-owned
`HEXALITH_REGISTRY_USERNAME/PASSWORD` environment secrets. The environment is
main-only without required reviewers or a wait timer. The reusable release
receives only named `HEXALITH_REGISTRY_PULL_USERNAME/PASSWORD` secrets.

Builds releases only by manual dispatch on main. Before a separately authorized
first production bootstrap, all AD-19 preconditions must pass, including
maintainer disposition of the retained probe draft/tags and reconciliation of
probe-only policies/credentials. A setting that returns 403 remains unverified.
Pushing the rewritten caller does not authorize publication. Domain modules keep
their existing protected release callers until their own migration.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for
details.
