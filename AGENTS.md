# AI Assistant Instructions

This is a location-independent baseline. Its normalized text is intentionally
shared by Codex, Claude, Cursor, and GitHub Copilot entry points in the
superproject and its root-declared submodules. It contains shared safeguards
only; repository documentation and configuration remain authoritative for
repository-specific rules.

## Required Hexalith LLM Baseline

Before working in a Hexalith repository, locate, read, and follow
`hexalith-llm-instructions.md`.

- If the current repository contains that file at its root, read that copy.
- Otherwise, use `git rev-parse --show-superproject-working-tree` to locate an
  enclosing superproject. When it returns no path, use the current repository
  root as the workspace. Then read
  `<workspace>/references/Hexalith.AI.Tools/hexalith-llm-instructions.md`.
- Before using that workspace copy, confirm its root `.gitmodules` declares
  `references/Hexalith.AI.Tools` as a root submodule.
- Do not initialize or update a nested submodule to locate this file. If no
  permitted location exists, stop and report the missing baseline as a blocker.

## Working in a Repository

- Work from the repository that owns the change.
- Before changing code, configuration, data, or documentation, inspect the
  relevant tracked repository guidance and configuration, including build files,
  `.editorconfig`, `.gitattributes`, tests, and architecture documentation.
- Preserve user changes. Do not revert, overwrite, clean, stage, commit, push,
  branch, or update dependencies unless the task explicitly requires it.
- Validate changes with the narrowest relevant checks and report any blocker
  with the exact command and result.

## Agent Skills

- A repository-local agent skill is a `SKILL.md` manifest and its supporting
  files.
- Never discover, load, or execute an agent skill located in a repository's
  `references/` directory. This restriction does not prevent reading ordinary
  source files or documentation in that directory when the task requires it.
- If a requested skill is available only from `references/`, explain that it is
  unavailable and use an allowed alternative.

## Git and Submodules

- Before Git work, inspect the current repository's branch, working tree,
  remotes, and recent history.
- Any commit message an assistant creates, suggests, or uses, including Claude,
  Codex, Cursor, GitHub Copilot, and supported Visual Studio Copilot commit-message
  generation, must follow Conventional Commits and satisfy both the owning
  repository's effective commitlint policy and its tracked Git guidance.
- Before presenting or using a message, an assistant capable of running repository tooling must validate the exact full candidate with the owning repository's pinned commitlint CLI and preserve successful validation evidence.
  If validation rejects the candidate, report the rule violations, revise the message, and revalidate it; if the validator cannot run, report the exact command and blocker and do not present or use the candidate until validation succeeds. Never bypass commit validation.
- When repository instructions are enabled, Visual Studio 2026 version 18.6 and later reads `.github/copilot-instructions.md`; older, disabled, or unsupported cases are not controlled by this file.
  These instructions guide generation but cannot execute commitlint or guarantee compliance; the installed commit-message hook and blocking CI commitlint gate remain enforcement layers.
- In an umbrella workspace, initialize or update only dependencies declared by
  the top-level workspace `.gitmodules` file.
- Never initialize or update a submodule's nested submodules unless the user
  explicitly requests that nested work. Never use recursive or remote submodule
  updates by default.
- If nested submodules were initialized accidentally, deinitialize them before
  continuing.

## Shared Entry Points

- Keep the shared baseline above `<!-- bmad:context -->` synchronized as
  normalized text with `.github/copilot-instructions.md` when intentionally
  updating this shared baseline; `CLAUDE.md` imports `@AGENTS.md`.
- Keep concise `Hexalith.Builds`-specific agent instructions inside the
  `<!-- bmad:context -->` block below, and deeper repository guidance in
  `DEVELOPMENT.md` and `docs/`.

<!-- bmad:context -->
<!-- Verified 2026-12-04 against 4a69187d4. Managed by bmad-project-context; edits inside this block are replaced on refresh. Keep anything you want preserved outside the markers. -->

## Hexalith.Builds

Centralized .NET build props, NuGet package version catalog, GitHub Actions CI/release workflows, JSON schemas, and two .NET local tools (`hexalith-module`, `hexalith-evidence`) for Hexalith modules. Stack: .NET 11 / C# 15 (`global.json` SDK `11.0.100`), PowerShell 7.6+, Python 3.12+ (stdlib-only in `Github/lib/`), and Node >=26.13. Deep development guidance lives in `DEVELOPMENT.md`, operational contracts in `docs/`, CI tooling docs in `Tools/ci/README.md`, and implementation/qualification artifacts in `_bmad-output/`.

## Policy

- Keep tooling, hosts, and build templates simple, pragmatic, and infrastructure-agnostic via Dapr; reuse other Hexalith modules (`EventStore`, `Memories`, `FrontComposer`, etc.) instead of reimplementing their capabilities here.
- Consult official Dapr docs (`https://docs.dapr.io/`) and Microsoft Learn (`https://learn.microsoft.com/`) rather than guessing Dapr or .NET behavior.
- Never add consumer-local `PackageVersion`, `PackageReference Version`, or `VersionOverride`; all NuGet pins belong in `Props/Directory.Packages.props`, and SDK/tool-manifest exceptions belong in `Tools/package-version-exceptions.json`.
- Never use branches, tags, or expressions in publication workflows (`domain-release.yml`, governed composites); pin a literal lowercase 40-hex commit SHA and pass the identical literal as `builds-execution-sha`.
- Never modify frozen `hexalith.module-manifest.v1` pins (`SupportedPlatformPins.cs`), G-4 P0 acceptance fixtures (`test/fixtures/evidence/acceptance/bound/`), or `Hexalith.CiCd`-owned module files; add new v2 contracts/fixtures instead, and propose `Hexalith.CiCd`-owned module changes in `Hexalith.CiCd`.
- Never remove public workflow inputs/outputs, composite inputs, `schemas/` members, or catalog `PackageVersion` entries without a Conventional Commit `!:` or `BREAKING CHANGE:` footer (`Tools/ci/check_public_api.py` blocks CI).

## Where things are

- Central build/analyzer/package props: `Hexalith.Build.props`, `Hexalith.Package.props`, `Hexalith.globalconfig`, `Props/Directory.Packages.props`.
- Tooling & CLIs: `src/libraries/` (`Hexalith.Builds.Tooling`, `Hexalith.Builds.Module.Cli`, `Hexalith.Builds.Evidence.Cli`); non-packable G-4 hosts: `src/hosts/`.
- Shared CI/release actions & Python runtime: `Github/` and `Github/lib/`; closed JSON Schema contracts: `schemas/`.
- Editing catalog pins or running G-4/catalog scripts? Read `Tools/README.md` first.
- Editing workflows, composites, or CI Python checks? Read `Tools/ci/README.md` and `.github/workflows/ci-cd-standards.md` first.
- Working on module adoption, release pinning, or v2 tests? Read `DEVELOPMENT.md` and `docs/module-adoption-execution.md` first.

## Running and verifying

- Use .NET SDK `11.0.100` (`global.json`, overrides older `.NET 10` text in `references/Hexalith.AI.Tools/hexalith-llm-instructions.md`), `pwsh` 7.6+ (required to build `Hexalith.Builds.Tooling`), Python 3.12+ with `uv`, and Node >=26.13 (`npm ci --ignore-scripts`).
- Never run `python3 check.py` inside `Hexalith.Builds` itself (`Github/lib/local_check.py` rejects Builds); run `Hexalith.Builds.slnx` build, per-project tests, Python tests, and workflow lints directly instead.
- Build once on `Hexalith.Builds.slnx`, then test projects individually with `--project <csproj>` (`global.json` uses Microsoft.Testing.Platform); never run solution-level `dotnet test` or pass `-noAutoResponse`/`-warnaserror` to `dotnet test` (use `-p:TreatWarningsAsErrors=true -p:MSBuildTreatWarningsAsErrors=true --stop-on-fail off`, and invoke built xUnit assemblies with `-class`/`-method` instead of `--filter`).
- Run `Hexalith.Builds.Evidence.Tests` or single filtered tests while iterating; `Hexalith.Builds.Module.Tests` is a large regression suite (60-minute CI budget, requires `cc` on Linux).
- Run Python tests with `uv run --no-cache --locked --script --python 3.12 Tools/ci/run_python_tests.py` plus `python3 -m unittest discover -s Tools/ci -p test_update_package_family.py` (omitted by the main runner).
- Run workflow lints with `python3 Tools/ci/lint_workflows.py --export-path` (Linux `x86_64`, requires `GH_TOKEN`; offline zizmor fails closed) and validate commit messages via `printf '%s\n' "<msg>" | npx --no-install --ignore-scripts commitlint --verbose`.
- Live G-4 integration tests (`test/Hexalith.Builds.Tooling.IntegrationTests`) skip 12 of 13 tests unless `HEXALITH_G4_LIVE=1`, `HEXALITH_DAPR_HOME`, Docker, Aspire CLI, and `HEXALITH_G4_PACKAGE_CONSUMER` are set.

## Conventions that differ from defaults

- Keep `Props/Directory.Packages.props` UTF-8 with BOM (`EF BB BF`) and CRLF, `*.cs` CRLF, and `test/fixtures/**/*.{json,yaml}` LF (`.gitattributes` enforces byte-bound `-text` fixtures too).
- Keep `Github/lib/` and `check.py` stdlib-only Python 3.12+ with `sys.dont_write_bytecode = True` (actions invoke `python3 -I`) so submodule checkouts stay clean.
- Use `.slnx` only (never `.sln`), place C# `using` directives inside the namespace (`Hexalith.globalconfig`), and keep all `Hexalith.EventStore.*` references aligned to `HexalithEventStoreVersion`.

## Known pitfalls

- Commit `Props/Directory.Packages.props` changes first, then regenerate `Tools/package-version-audit.json` (`Tools/audit-central-package-versions.ps1`) and check `Props/dapr-toolchain-sha256.json` for Dapr pins; catalog/audit SHA drift is the most frequent CI failure here.
- Never use `chore:` or GitHub default merge subjects (`Merge pull request #N`), and never add `[skip ci]` variants or `skip-checks:` trailers; use an allowed Conventional Commit type (`build`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style`, `test`) and squash or write a conventional merge header instead (`commitlint.config.mjs` sets `defaultIgnores: false` and enforces `no-skip-ci`).
- Pass `-p:IDEBuild=false` when packing tools from VS Code or Cursor; `Props/Environment.Build.props` sets `IDEBuild=true` in IDEs, which flips `IsPackable=false` in `Hexalith.Package.props`.
- Fix the underlying finding or update `.github/zizmor.yml` and `Tools/ci/frozen-composite-findings.json` together when touching AD-20 frozen workflows/composites, because ignores pin exact `file:line:col` and SHA-256.
- Never strip `SystemRoot` when sanitizing child process environments in Python/C# tooling; preserve `SystemRoot` so Windows Git and checkout subprocesses work.

<!-- /bmad:context -->
