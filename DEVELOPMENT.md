# Hexalith.Builds Development Guidance

This document contains repository-specific development guidance that does not
belong in the shared AI assistant entry points. Read it before changing
Hexalith build automation, shared .NET conventions, or release configuration.

## Hexalith.Builds References in GitHub Actions

For routine non-publication automation, use the current `main` branch:

```text
Hexalith/Hexalith.Builds/<action-path>@main
```

Publication workflows are the exception: pin the reusable release workflow to
a reviewed full commit SHA and pass that same literal as
`builds-execution-sha`. Do not use a branch, tag, expression, or repository
variable for release-tool identity.

The reusable CI workflow defaults to a 30-minute build and test job. Callers
can set its numeric `job-timeout-minutes` input for a larger suite. Builds uses
60 minutes for its full .NET catalog/workspace regression suite; sample jobs
retain the shared default.

CiCd's extended module execution contract supports isolated product jobs,
qualification schedules, native reports/coverage and shared prerequisites. See
[module adoption execution](docs/module-adoption-execution.md) for configuration,
private execution boundaries and the separate infrastructure-release prerequisite.

The complete CI document materializes required `ciTimeoutMinutes` (1–360,
renderer default 30). Adopted callers forward that value through CiCd's
generated workflow; select a compatible published Builds release before
adopting this contract. Builds' own document records its existing 60-minute
allowance. A new release waits up to the configured CI budget for an active
exact-source run, capped at 350 minutes within the 360-minute resolver job.
If that wait expires, the diagnostic identifies the source and last observed
run. Retry the release after CI succeeds. For Builds, release CodeQL runs both
C# and Python. New Builds releases link to their exact source catalog and live
qualification tooling. Acceptance requires a separate evidence packet with all
required live tests executed and owned resources cleaned up. The G-4 runner
expects the complete 13-case suite and needs a restored package consumer for
its two installed-tool profiles. Supply that directory using
`--package-consumer` or `HEXALITH_G4_PACKAGE_CONSUMER`.

The shared environment's private Dapr receipt contract is documented
in [Github/ci-environment/README.md](Github/ci-environment/README.md).

## Verified package preparation in domain workflows

Both domain CI and `Github/prepare-domain-release` accept the optional
`package-prepare-script` input. Select one caller-owned relative Bash script
when a build needs verified published dependency artifacts before restore.
Both paths apply the same path and symlink checks, propagate failures, and
allow at most 1800 seconds. Preparation runs before explicit Release restore;
the caller remains responsible for verifying the artifacts it selects.

## Running and debugging modules

`hexalith-module debug --manifest <declaration>` runs the active module and
root-declared source dependencies in Debug. It reports each project's launcher
process id (`dotnet run`); select the child application process in your debugger
to attach. A missing launcher id is reported by project name.

Startup uses one 600-second deadline from the request, including prerequisites
and the Platform model build. A justified module override must be from 0.001
through 3600 seconds; the largest declared override is used. Failed startup
reports each unready resource and a preserved diagnostics directory.
`hexalith-module down` stops only resources tagged for the selected run.

The private stdin regression controller uses a dedicated parent-bound readiness
record and the original ten-second wait. `HXLQ109` identifies a missing readiness
acknowledgement; `HXLQ110` identifies an invalid or unreadable record. Both report
the fixed `stdin-acknowledgement` checkpoint and redaction status. Timeout
diagnostics retain only allowlisted child stages and bounded scheduler facts;
refusals exclude private paths, tokens, payloads and file-exception text. These
resource-free controls exercise actual redirected input without composing services
and supply no hosted lifecycle or accepted-tool qualification.

## Technology Stack

- .NET 11 or later and C# 15 or later
- Dapr 1.18 or later for distributed applications
- Microsoft Fluent UI Blazor for user-interface components
- xUnit with Shouldly for unit tests

The repository and sample pin .NET SDK 11.0.100. Active tools, runner hosts,
probes and executable fixtures target `net11.0`. Compile MSBuild tasks against
catalog packages 18.12.2 with runtime assets excluded; the executing SDK supplies
its own MSBuild assemblies. Unit tests include those packages' runtime assets.
Roslyn catalog packages use 5.12.0, matching the compiler shipped in SDK
11.0.100. Current Hexalith package family versions (EventStore, Commons,
Conversations, McpCli, etc.) are maintained solely in
`Props/Directory.Packages.props`. bunit 2.15.2 uses AngleSharp 1.11.0.

ASP.NET Core, OAuth, Identity Stores, and `System.Collections.Immutable` use
version 11.0.0 unconditionally across all consumers. No consumer-local
`PackageVersion` or `VersionOverride` is authorized.

Authorization and SignalR advance with the host's ASP.NET Core runtime, removing
the mixed-major ABI constraints. OpenApi 3.11.1 and Swashbuckle 11.0.1 align with
ASP.NET Core OpenApi 11. Retain the Dapr hosting integration required by the
published EventStore package. Package migration evidence and remaining holds
are recorded in `docs/dotnet-11-migration.md`.

CI uses the .NET 11 SDK and runtimes. Historical framework reference packs
are read as inputs to the API compatibility checks.

The frozen `hexalith.module-manifest.v1` and G4 P0 acceptance contract records
EventStore 4.2.0, Dapr runtime/SDK 1.19.1 and FrontComposer 5.0.0.
`SupportedPlatformPins` describes that historical contract.

Current consumers of `Props/Directory.Packages.props` use one EventStore version.
This includes Parties, Platform, Timesheets and the packaged Builds hosts. When
adopting this release, remove references to `HexalithPartiesSdk42CatalogView`
and the other SDK 4.2 selectors. Read the current selection from
`HexalithEventStoreVersion`. Each Hexalith package family advances independently.
The build validates the resolved EventStore assemblies against the central
selection. Project-name evaluation and the materialized consumer snapshot
verify the selection used by the hosts.

## Composition catalog consumers

`CompositionDeclarationOptions.ConsumerProjectName` selects an actual recorded
MSBuild consumer view; null keeps the default view. Set it to
`CompositionDeclarationOptions.PlatformCompositionProjectName` for Platform's
shared composition model. Owner and package lookups use the same selected view,
including the `CatalogVersion(module, source, projectName)` overload.

Supply the existing run `Workspace` when loading declarations synchronously.
`CompositionDeclarationClosure.LoadForConsumerAsync` supports early package
startup by materializing the verified pin into a private temporary directory and
removing it before return. It creates no run identity or resources. An explicit
workspace with a missing snapshot or an unknown consumer refuses. Recorded
consumer reads validate the mapping, catalog pin and pinned file closure; they
never substitute the default view or rewrite its versions. Historical unscoped
APIs remain available for their original consumers.

## Commit Messages and Releases

All commits must follow Angular Conventional Commits so semantic-release can
calculate versions and publish packages correctly.

```text
<type>(<scope>): <short description>

<optional body>

<optional footer>
```

Supported types and their usual release effect are:

| Type | Use | Version bump |
| --- | --- | --- |
| `feat` | New feature | Minor |
| `fix` | Bug fix | Patch |
| `docs(readme)` | Republish an updated package README through the shared module release | Patch in modules |
| `docs` | Other documentation | None |
| `style` | Formatting or whitespace | None |
| `refactor` | Refactoring without a feature or fix | None |
| `perf` | Performance improvement | Patch |
| `test` | Add or modify tests | None |
| `build` | Build system or dependency change | None |
| `ci` | CI/CD change | None |
| `revert` | Revert a previous commit | None |

Never use `chore`: `commitlint.config.mjs` rejects it, and it hides whether a
change was a fix, a build change or CI work.

Follow these rules:

1. Write the subject in imperative mood, beginning with lowercase unless it is
   a proper noun.
2. Aim for a subject under 50 characters and omit its final period.
3. Aim to wrap the body at 72 characters.
4. For a breaking change, include a `BREAKING CHANGE:` footer; it triggers a
   major version release.

Rules 2 and 3 are recommendations for readability. The enforced limits are the
`header-max-length` and `body-max-line-length` rules in `commitlint.config.mjs`,
both 200 characters; commitlint fails a commit only when it exceeds those.

For example:

```text
feat(auth): add user authentication endpoint

Implement JWT-based authentication with refresh token support.

Closes #123
```

```text
fix(orders): correct tax calculation for international orders

BREAKING CHANGE: tax calculation now requires country code parameter
```

GitHub's default merge-commit subject (`Merge pull request #N from ...`) is not a
conventional header. The sample-module commitlint guard sets `defaultIgnores: false`,
so those subjects fail `type-empty` and `subject-empty` and block CI. Squash with a
conventional subject, or merge with a conventional header such as
`build: merge the mcpcli release-status verification`.

If a default merge commit has already landed and the sample guard rejects its
message, keep the failed run as evidence. Make the corrective change on top
of current `main` with a validated conventional message. Do not retry the same
merge SHA or rewrite shared history. Before dispatching Builds Release, require
a successful hosted Builds CI run for the exact successor SHA. For the next
merge, use the validated PR title as the commit subject or supply an explicit
conventional subject.

## Domain-Driven Design Architecture

Hexalith modules use vertical-slice architecture. Each layer is a separate
NuGet package with a clear responsibility.

```text
{ModuleName}/
├── references/Hexalith.Builds/         # Build configuration
├── src/
│   ├── examples/                       # Example implementations
│   └── libraries/
│       ├── Domain/                     # Domain packages
│       ├── Application/                # Commands, queries, handlers
│       ├── Infrastructure/             # Servers and web/API projects
│       └── Presentation/               # UI components, pages, resources
└── test/                               # Unit and integration tests
```

The package dependency direction is always:

```text
Presentation (UI.Components, UI.Pages, Localizations)
    ↓
Infrastructure (Servers, ApiServer, WebServer, WebApp)
    ↓
Application (Commands, Requests, Handlers, Projections)
    ↓
Domain (Aggregates, Events)
    ↓
Abstractions (value objects and interfaces)
```

Typical package responsibilities:

| Package suffix | Layer | Responsibility |
| --- | --- | --- |
| none, `.Abstractions`, `.Events` | Domain | Aggregates, entities, value objects, domain interfaces and events |
| `.Commands`, `.Requests`, `.Application`, `.Projections` | Application | CQRS definitions, handlers, services, and read models |
| `.Servers`, `.ApiServer`, `.WebServer`, `.WebApp` | Infrastructure | Shared server utilities and web/API hosts |
| `.UI.Components`, `.UI.Pages`, `.Localizations` | Presentation | UI components, pages, and localization resources |

## C# Standards

Use primary constructors for classes and records when they make the dependency
or value shape clearer. Document every public, protected, and internal member
with XML documentation. For a record with a primary constructor, document its
properties through `<param>` tags, for example:

```csharp
/// <summary>Represents a customer in the system.</summary>
/// <param name="Id">The unique customer identifier.</param>
/// <param name="Email">The customer's email address.</param>
public sealed record Customer(string Id, string Email);
```

Use these naming conventions:

| Element | Convention | Example |
| --- | --- | --- |
| Interface | `I` prefix | `IOrderRepository` |
| Asynchronous method | `Async` suffix | `GetOrderAsync` |
| Event handler | `Handler` suffix | `OrderPlacedHandler` |
| Command | Imperative verb | `PlaceOrder` |
| Event | Past tense | `OrderPlaced` |
| Value object | Noun | `Money` |
| Aggregate | Domain noun | `Order` |

For validation and errors:

- Use `ArgumentException.ThrowIfNullOrWhiteSpace()` for string validation.
- Use `ArgumentNullException.ThrowIfNull()` for null checks.
- Create domain-specific exceptions for business-rule violations.
- Use a Result pattern for expected failures.

Use source-generated logging with `LoggerMessageAttribute` for high-frequency
logs. The method must be `static partial`, `ILogger` must be its first
parameter, and an `Exception` (if present) must be its second parameter before
the values. Declare the containing class `partial` and use named structured
placeholders such as `{OrderId}`.

## Testing

Use xUnit and Shouldly. Name test methods in PascalCase and organize tests by
aggregate and then command, event, query, or aggregate behavior:

```text
test/
└── Hexalith.{Module}.Tests/
    └── {Aggregate}/
        ├── {Command}Tests.cs
        ├── {Event}Tests.cs
        ├── {Query}Tests.cs
        └── {Aggregate}Tests.cs
```

## Build Configuration and Running Applications

Consuming modules use the centralized configuration from `Hexalith.Builds`:

- `Hexalith.Build.props` for common build properties.
- `Hexalith.Package.props` for NuGet package properties.
- `Props/Directory.Packages.props` for centralized package versions.

Domain modules do not ship their own `*.AppHost` project. Run a consuming
module locally with `hexalith-module debug --manifest <declaration>` (see
[Running and debugging modules](#running-and-debugging-modules) above), or run
the full local topology with `aspire run` from the platform/host repository.

## Module-owned v2 tests

A v2 module may add an optional `tests` collection beside `identity`, `runtime`,
`surfaces`, `integration`, and `lifecycle`. Select exactly one named test with
`hexalith-module test --manifest module.json --profile retention --mode source`.
Selection is validated before composition. For example:

```json
"tests": [
  {
    "name": "retention",
    "executor": "python3",
    "entry": "tools/verify_retention.py",
    "reportFormat": "trx",
    "executionTimeoutSeconds": 14400,
    "stopTimeoutSeconds": 900,
    "mode": "source"
  }
]
```

The contract is closed: executable names, arbitrary arguments, environment or
credential inputs cannot be supplied. Executors are `python3`, `vstest`, and
`mtp`. Entries must exist in the declaring module, end in `.py` or `.csproj`
respectively, and cannot traverse symlinks, nested repositories or `references`.
Python currently supports source mode only; its fixed invocation is
`python3 -E -s -B <owned-entry>`. Adjacent helper imports work. Only the selected
entry and declaration bytes are bound; this is not a hermetic Python dependency
or interpreter pin. The .NET executors keep their native TRX switches. Package
mode continues to use the existing package mapping for native .NET tests.
Filters, attachment to existing runs and hosted environment reuse are refused.

Python receives the existing `HEXALITH_G4_*` native-test handoff and writes the
native TRX report to `HEXALITH_G4_TEST_REPORT_PATH`. No stdout protocol substitutes
for that report. The existing TRX parser requires a `TestRun` containing one
`ResultSummary` and complete consistent `Counters`. The process must exit zero,
the total must be positive, every selected test must pass, and no failed,
skipped, inconclusive or not-executed work may earn a selected-test pass.
Reports containing handoff credentials are rejected and removed, without a
retained copy. Safe reports, including failed reports, remain in private durable
run diagnostics and may be retained beside `--evidence` artifacts.

The execution lifetime is explicitly 1–14,400 seconds from the initial request;
startup and setup consume it. A monotonic command cancellation timer prevents a
wall-clock reversal from extending that lifetime. The plan, state, handoff and
evidence bind the precise original UTC execution expiry. JWT expiry rounds up
to the next whole second (less than one additional second) so credentials cover
the full execution lifetime. Execution still stops at its precise deadline;
stopping uses the runner's own process/resource
ownership and does not require module credentials. A separate total stopping
bound is 1–900 seconds. The independent startup default remains 600 seconds and
legacy native tests retain their existing 900-second test limit.

Local source failures retain surviving resources until explicit `down --run-id`;
retained AppHosts ignore parent-input EOF, keep output-observation metadata, and survive startup
failure. CI failures and successful tests clean owned resources before rendering
results. Withdrawal never earns test completion, and a previously recorded
failure remains the first outcome. Cleanup errors and unavailable scans disclose
remaining or unknown resources. The durable `selected-test.json` and safe native
report survive successful cleanup. Expected Platform and mapping identities are
labelled as declarations; absent loaded candidate/backend observations stay null
and these runner records grant no qualification credit.

This prerequisite does not supply PostgreSQL composition, a pinned Python tool,
backend capability and clock binding, direct packaged-candidate alignment, or a
Memories adapter. Those integration requirements must be implemented and observed
before accepting a PostgreSQL retention qualification. Source Debug runner
results and offline process-double tests do not substitute for that evidence.

Selected native reports are limited to 4 MiB and inspected under at most 30
seconds of the single declared stopping allowance. Symlinks, special files,
malformed XML and uninspectable output are discarded. XML encoding is honored
before credential detection, including cancellation output. Retained AppHost
output is limited to 128 fixed metadata observations per process. Offline tests
exercise the actual retention wait and bounded stop delegates; real Aspire,
PostgreSQL and resource orchestration remain integration checks requiring a
separately authorized workload run.
