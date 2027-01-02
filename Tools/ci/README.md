# Builds quality checks

## Local module check

Run from the module repository, including before pushing its committed changes:

```bash
python3 references/Hexalith.Builds/check.py
```

This is a module command. Builds' own repository uses the quality checks below.
The command is validated on Linux; other platforms are untested.
Python 3.12 or later supplies the stdlib-only runtime. Install Git 2.31 or
later, Node 24 or later and npm; solution-bearing modules also need the SDK selected by their own
`global.json` on `PATH`. The command neither installs an SDK nor changes SDK
selection. The guard installs its locked, signature-checked npm tools into a
user-private verified cache directory (keyed by lockfile SHA-256 and
integrity-checked file by file on reuse; pass `--no-tool-cache` or set
`HEXALITH_CHECK_NO_TOOL_CACHE=1` to force a fresh disposable install, and
`HEXALITH_GUARD_TOOL_CACHE` to select the cache root). When `origin/main..HEAD`
is empty and the checkout has no `.github/actions/*/action.{yml,yaml}` files,
the guard skips npm tool installation altogether. It needs network access to
npm (on cache miss) and anonymous HTTPS access
to the fixed Hexalith.CiCd and Hexalith.Builds remotes. Proxy environment
variables and Git or npm proxy configuration are not applied, so these
connections must be direct. The module must already
have an accepted `delivered/<Repository>` branch in CiCd; an unavailable branch
fails the guard. There is no local substitute for accepted ownership data.

Prerequisites are committed, clean module inputs and clean required direct
dependency checkouts. Staged changes, modified files, untracked files and hidden
assume-unchanged/skip-worktree entries refuse, and the refusal names the paths.
Ignored build outputs and caches are allowed. Cleanliness checks read only the
repository's own Git configuration and ignore files: global and system settings
such as `core.excludesFile` or `core.autocrlf` are not applied. List files that
only global excludes ignore in `.git/info/exclude`, and keep required
line-ending settings in the repository configuration. Git's `safe.directory`
setting is not applied either, so the module and its checkouts must be owned by
the invoking user. A required dependency is Builds or a path in the strict
`.github/hexalith-ci.json` `submodules` list; each must be declared in committed
root `.gitmodules`, have a HEAD gitlink and have its own initialized checkout at
that exact commit. Unselected submodules are not initialized or inspected.
The command never initializes nested dependencies or retargets any checkout.

Before reading JSON, the command checks that HEAD records Builds as a direct
gitlink and that a separate initialized Builds checkout has the same full
commit identity. The strict shared loader then requires the exact stable
`buildsTag`; its locally available tag must peel to that same commit. The trusted
module identity comes from its local `origin` URL, supporting
`https://github.com/Owner/Repository.git`, `git@github.com:Owner/Repository.git`
and `ssh://git@github.com/Owner/Repository.git` (the `.git` suffix is optional).
Use the canonical repository spelling and case in `origin`, matching CiCd's
`delivered/<Repository>` branch: GitHub accepts URL case variations, but the
delivered branch name is case sensitive. Other origin forms are rejected.
JSON and inherited Actions context never
select a repository, event payload, workspace or workflow-output destination.

Fetch `origin/main` and the exact Builds tag yourself before checking; a missing
base or tag fails with instructions. Module history must be complete: shallow
clones refuse even when both endpoints are present because the range may be
truncated. Run `git fetch --unshallow origin` before checking a shallow clone.
The command freezes full commit endpoints
and passes `origin/main..HEAD` to the existing guard. An empty range lints no
commit messages. CI also lints a pull request's title, which has no local
equivalent. After a successful guard and the configured documentation check,
the shared executor restores once,
builds once in Release package mode, then evaluates solution membership and
`IsTestProject` in parallel with the module's SDK (caching evaluated properties
within the run). The shared classification chooses unit
projects and runs independent unit test projects concurrently with buffered
output (completing every test inside a failing project and reporting the
earliest failing project's exit status deterministically; pass
`--sequential-tests` or set `HEXALITH_CHECK_SEQUENTIAL_TESTS=1` for CI's
strict sequential fail-fast order, or `--max-workers N` to bound concurrency).
The optional README sample check runs after successful units.
`solution: "none"` needs no SDK and ends after the guard and documentation check.
Hooks, integration tests
and Dapr/browser/registry setup are outside stages 1–3 and never run locally.

Restore retains CI's fixed `NuGet.ci.Config`, required package signatures and
source mapping, analyzers and warnings-as-errors. Restore audits direct and
transitive packages at low severity and above, regardless of native build reuse.
Local warm global-package and HTTP caches can avoid downloads; a successful
restore does not prove that previously cached package contents were downloaded
and verified during this invocation. Use only trusted caches for routine checks.
If a cache is suspect, or fresh-download parity evidence is needed, select new
empty cache directories outside the repository rather than weakening the flags:

```bash
CHECK_CACHE="$(mktemp -d)"
NUGET_PACKAGES="$CHECK_CACHE/packages" NUGET_HTTP_CACHE_PATH="$CHECK_CACHE/http" \
  python3 references/Hexalith.Builds/check.py
```

An isolated cache requires NuGet network access and may expose a signature,
source or unavailable-package failure that a warm cache hid. CI remains the
authoritative hosted check; local success does not qualify integration tests or
a different platform. Remove the disposable cache when it is no longer needed.

Restore, build and unit tests run in the caller's worktree, so ignored files
such as existing `bin/` and `obj/` outputs or `*.csproj.user` files, and
initialized submodules that the configuration does not select, remain visible
to them although CI's fresh checkout lacks them. In particular, up-to-date
outputs from a build with different flags let MSBuild skip compilation, so
compiler and analyzer warnings that CI reports as errors may not appear. For
fresh-checkout parity evidence, run the command in a fresh clone of the
committed module with only Builds and the selected dependencies initialized.
These stages also inherit the caller's environment. In an IDE terminal
(`TERM_PROGRAM` set to `vscode` or `cursor`, or `VSCODE_PID`/`VSCODE_CWD` set),
Builds sets `IDEBuild`, which leaves package projects non-packable, unlike CI.
Run the command from a plain terminal for parity.

On failure, commit the intended product inputs and rerun; populate sparse paths
and clear hidden index flags first. The command's own Git inspections disable
fsmonitor helpers; the shared product executors and module tools run with the
caller's Git configuration. Effective executable clean/process filter configurations, including
included configurations, must be disabled before worktree comparisons can run.
The command checks the frozen module HEAD, Builds tag, required checkout pins
and clean inputs again after the guard, between product stages and before
success. A concurrent edit or pin change refuses without reverting that change;
rerun on the intended committed inputs. For a pin or dependency error, explicitly
initialize only the required root-declared dependency at its committed revision
or fetch the named tag, then rerun. The command performs no repair, checkout,
index, source-file or caller-ref writes apart from normal ignored build outputs
and tool caches. Module build tools that run `git status`, such as MinVer, may
still refresh the index's stat cache as a manual `git status` does; staged
content is unchanged. Guard ownership failures keep the instruction to fix product
code and leave pipeline repairs to Hexalith.CiCd. A `trusted guard tool failed`
or `commitlint tool failed` diagnostic reports a missing or failing Node/npm
prerequisite or network access, not a product or commit-message defect. SDK, restore, build and test
failures require fixing their reported prerequisite or product error; product
exit status is preserved.

## Documentation checks

Managed modules use `.github/hexalith-ci.json`. Set `docs` to `warn` to see findings
or `fail` to block on unsuppressed fail-level findings. Omitting `docs` or setting
it to `off` skips the content scan. The shared prepare step checks the checkout
after the guard and before restore, including repositories without a solution.

Standalone callers and repositories running their own CI commit
`.github/hexalith-docs.json`. For example, the guide hub uses

```json
{"mode": "warn", "profile": "hub", "suppressions": []}
```

Run the pinned checker from a clean checkout with Python 3.12 or later.

```bash
python3 -I /path/to/Builds/Github/lib/docs_check.py --root . --repository OWNER/REPOSITORY
```

The checker reads committed settings. For a standalone checkout without a
configuration, pass `--mode warn` or `--mode fail`. The default `module` profile
checks the root README, READMEs beside projects under `src/`, and directly
linked docs. The `hub` profile also follows links from `docs/overview.md`.
The `org` profile includes `profile/README.md` and community files and omits the
module skeleton. Other docs and new or widened checks remain advisory.
The checker resolves links locally, including self-links using `main` or
`refs/heads/main`. Registry comparisons, publication checks and live links
belong to the separate documentation and release checks.

Each stdout line contains `file`, `line`, `rule`, `level` and `hint`. Totals and
elapsed time go to stderr. Use `--summary PATH` for the bounded preview that
Actions writes to `GITHUB_STEP_SUMMARY`. Managed `docsSuppressions` and caller
`suppressions` are arrays of objects containing only `file`, `rule`, `match`
and `reason`. Use a repository-relative POSIX path, `D-PLANNING`, a full
lowercase SHA pinned by a workflow action or gitlink, and a review reason.
A badge finding cannot be suppressed.

### Packaged examples

Set `readmeSamples` to `true` in the CI configuration of a solution-bearing
repository. False and absent settings skip this step. Stage 3 runs examples
after successful units and before the hook. Failure stops CI even in
documentation warning mode. The local module check runs the same executor.
README consumers require the .NET 11 SDK and target `net11.0`. The stage runner
accepts `--tfm net11.0` as an explicit check. It rejects any other target.
The executor checks the selected SDK in the repository before packing. It
copies `global.json` to each isolated consumer and checks the SDK again before
restore.

Pack uses existing Release outputs with `--no-build --no-restore` and a fresh
prerelease version. Each package must embed its project README or the root
README when the project has none. Under “Use the package” in the root README
and “Usage” in project READMEs, put type declarations in separate `csharp`
fences followed by a final `csharp` program and one `text` result. Put the
optional quickstart prompt in its own `text` block after the result. Tool-only
packages and obsolescence notices need no C# example.

Each consumer uses fresh private caches and two sources. Exact local IDs map
to the temporary feed, and the wildcard maps to nuget.org for external
packages and targeting packs. The executor checks the resolved graph,
versions, archive bytes and local source before building, then compares
stdout line by line. It never runs README shell commands.

## Builds repository checks

Run from the Builds repository root on Linux x86_64 with Python 3.12 or later,
the .NET SDK from `global.json`, Node 26.13 or later, PowerShell 7.6 or later
(`pwsh` on `PATH`), and the locked npm tools. The shared Python suite launches
PowerShell unconditionally for composite and tooling contract tests.

```bash
npm ci --ignore-scripts
npm audit signatures
python3 Tools/ci/lint_workflows.py --install-only
```

`tools.json` pins actionlint 1.7.12, zizmor 1.33.1 and uv 0.13.10 to official
release archives and committed SHA256 digests. The installer checks archive
integrity on every invocation, including cached downloads, and extracts fresh
executables without executing archive paths. Archive and executable replacements
are atomic, so reinstalling tools does not interrupt running checks. The default tool directory is
`/tmp/hexalith-builds-ci-tools`; `--cache PATH` selects another directory.
`--export-path` appends the verified directory to GitHub Actions' `GITHUB_PATH`.

Authenticate GitHub's read-only online audits, then run:

```bash
export GH_TOKEN="$(gh auth token)"
python3 Tools/ci/lint_workflows.py
/tmp/hexalith-builds-ci-tools/uv run --no-cache --locked --script --python 3.12 Tools/ci/check_public_api.py
```

Actionlint checks every `.github/workflows/*.yml` and `*.yaml`; its external
ShellCheck and pyflakes integrations are disabled so runner-installed tool
versions cannot alter results. Zizmor checks those workflows and every
`Github/**/action.{yml,yaml}` and root `.github/actions/**/action.{yml,yaml}`, with strict
collection, the committed config, all online
audits enabled and no severity filtering. Missing credentials, invalid output,
integrity errors and failed processes fail the lane. Offline environment
overrides are rejected. Hexalith actions require at least a ref; other actions
require full commit hashes. The sole disabled audit is `self-repository`, as
allowed by AD-11 during the runtime freeze.

AD-20 prevents repairing preexisting module runtime files during this story.
`.github/zizmor.yml` therefore ignores only exact rule/line/column findings in
legacy workflows: unpinned action refs, checkout credential persistence, and
existing action version-comment mismatches. New workflow findings still fail.
Actionlint's narrow exceptions cover newer GitHub `$/` action syntax, the
`job.workflow_*` context and native workflow `cache-mode` key schema gaps.
Unsupported action inputs remain errors.

[Zizmor's configuration documentation](https://docs.zizmor.sh/configuration/#rulesidignore)
confirms composite actions cannot be ignored through config. Their existing
findings are recorded in `frozen-composite-findings.json`, outside the frozen
files. Every entry names its rule, repository path, all start/end locations,
feature SHA256 hashes, starting revision and rationale. This baseline accepts
only composite findings with an exact match; moved, changed or new findings
fail. These temporary exceptions should be removed when the frozen runtime and
legacy release workflows are rewritten. Do not add blanket audit disables or
regenerate this baseline to make new findings disappear.

The API checker reads complete Git objects at `HEAD` (or `--ref REVISION`),
compares them with the highest semantic-version **stable** `vMAJOR.MINOR.PATCH`
tag reachable from that revision, and prints both full revisions. Prerelease
and unreachable tags do not qualify. Shallow history fails with instructions to
fetch complete history/tags; CI checks out with `fetch-depth: 0`. No reachable
stable tag is an explicit bootstrap: current documents are still parsed and
validated, and no removal comparison is attempted. Fetch tags before local use.

The public surface includes reusable `workflow_call` inputs, secrets and outputs;
composite inputs; schema files, named properties/definitions and enum values;
the imported build/package/catalog props and public property names; and catalog
`PackageVersion` names. Local imports are followed transitively. Test-only
workflow inputs `module-root` and `expected-source`, plus module-root/expected-source
schema fixtures, are excluded; those names remain public for composite inputs,
secrets and outputs. YAML, JSON and XML are
parsed with real parsers; malformed documents fail clearly. PyYAML 6.0.3 is a
CI-only PEP 723 dependency whose artifacts and hashes are recorded in both
script `.lock` files. The test runner also pins jsonschema 4.26.0 and its
transitive dependencies in its lock. Runtime scripts gain no third-party dependencies.

Additions pass. Removals print their entries and fail unless a commit in
`baseline..HEAD` has a Conventional Commit `!` header or a
`BREAKING CHANGE:`/`BREAKING-CHANGE:` footer; intentional removals print the
authorizing commit revisions. Versions/defaults/constraint changes are outside
this removal-only check and still require human compatibility assessment.

Run the same suite with Python 3.12 and the runner interpreter captured before
any setup changes its PATH:

```bash
RUNNER_PYTHON="$(command -v python3)"
/tmp/hexalith-builds-ci-tools/uv run --no-cache --locked --script --python 3.12 Tools/ci/run_python_tests.py
/tmp/hexalith-builds-ci-tools/uv run --no-cache --locked --script --python "$RUNNER_PYTHON" Tools/ci/run_python_tests.py
```

The shared perimeter contract is `schemas/hexalith.perimeter.v1.json`.
`Github/lib/perimeter_config.py` strictly loads files (`load_config`) or Git
blob bytes (`load_bytes`), and `validate_config` checks an already parsed
document without inserting defaults. Duplicate serialized keys, non-JSON
constants, invalid UTF-8, unsafe paths and unknown keys fail. The trusted
loader derives its schema identity beside its own code. The public schema
uses the `regex` format for Python line expressions; schema consumers must
enable format checking. `Github/lib/tests/fixtures/perimeter-contract.json`
is the common positive/negative corpus for both validation engines and holds
the executable AD-4 ownership manifest, including all nine entry kinds.

`Github/lib/perimeter.py` supplies `Git`, `Snapshot`, `compare` and `apply`.
A caller creates trusted Git handles, pins the expected Git snapshot, supplies
the rendered-root prefix and tag-resolution repository, and optionally selects
zero-based entry indexes. `compare` accepts `repository.snapshot("HEAD")`, a
pinned tree, or `repository.snapshot("index")`; `apply` always derives repairs
from the current selected index. Both return sorted `Drift(path, kind, reason)`
records. Empty selections and empty manifests are valid. For example, after
loading these modules from their trusted Builds location:

```python
module = perimeter.Git(module_repository, index_file=optional_index_path)
expected = perimeter.Git(delivered_repository).snapshot(delivered_commit)
rules = perimeter_config.load_bytes(perimeter_blob, source="delivered perimeter")
drift = perimeter.compare(rules, module.snapshot("HEAD"), expected=expected,
                          rendered_root=rendered_prefix, builds=trusted_builds)
perimeter.apply(rules, module, expected=expected, rendered_root=rendered_prefix,
                builds=trusted_builds, selected=allowed_entry_indexes)
```

The library enumerates paths and reads blobs through Git, including sparse
paths. It never reads, writes or deletes module working-tree files, follows
owned symlinks, or initializes a submodule. Whole entries compare blob bytes
and expected modes before any partial parsing. Passing partial entries retain
their blob identity, including CRLF; repairs preserve foreign JSON values,
Gitmodules keys/sections, marker surroundings and unmatched hook lines.
Gitlinks resolve exact stable tags with `^{}` and require a commit.

All selected sources, selectors, ownership overlaps, index stages and path
conflicts are checked before application. Unmerged and intent-to-add indexes
are refused; fully stage new files before selecting the index snapshot. JSON
repairs retain foreign numeric tokens exactly, and text repairs retain foreign
line endings before Git conversion. Filters that change proposed content
beyond CRLF normalization are refused atomically. Application hashes regular
files with `--path` and preserves raw symlink targets,
stages cacheinfo and removes exact enumerated cached paths with NUL-delimited
literal pathspecs. Attributes come from a Git tree built from the selected
index's attribute blobs, so dirty working-tree attributes cannot steer hashing.
A private candidate index and the real index lock make failures atomic and
preserve unrelated staging and the caller's `GIT_INDEX_FILE`. Sparse candidates
are expanded for safe cacheinfo updates. These APIs contain no caller restore
policy, rendering or delivery. `Github/lib/expected_state.py` supplies the
read-only acquisition and comparison shared by guard and release resolve.
Focused real-repository engine controls run with:

```bash
python3 -m unittest discover -s Github/lib/tests -p 'test_perimeter*.py' -v
```

The policy regression tests require the verified actionlint/zizmor binaries and
archives installed by `--install-only` in the default tool directory, plus the
read-only GitHub token exported above. They invoke those binaries with the
committed policies and online audits enabled; missing prerequisites fail tests.

The runner invokes each `Tools/test-*.py` and `Tools/test_*.py` as a separate
script, then discovers every `Github/*/tests` group and the mandatory
`Tools/ci/tests` group in separate processes. By default it executes discovered
units concurrently in isolated worker subprocesses (keeping `setUpClass`/
`tearDownClass` classes and custom `load_tests` modules intact while sharding
stateless test modules, and opting out of .NET/PowerShell telemetry flushes);
pass `--sequential` (or set `HEXALITH_PYTHON_TESTS_SEQUENTIAL=1`) for single-
process per-group execution, or `--max-workers N` to bound concurrency. This
preserves hyphenated and assertion-based `__main__` suites as well as local
module imports. `--no-cache` gives concurrent interpreter runs independent uv
environments. Every group uses the selected interpreter and all failures
contribute to the exit status. Unit tests use temporary Git repositories and
synthetic API/tool fixtures. Existing shell execution/output tests remain;
workflow-source text assertions have been removed. Builds CI retains the shared
.NET product tests, sample, dependent Windows sample, catalog, quality and both
Python interpreter lanes. Each retained job determines the workflow conclusion
directly. The aggregator, legacy contracts/qualification job and push/PR CodeQL
call are retired; release still runs the shared current-dispatch CodeQL gate.
CI triggers on push/PR to main and manual dispatch. Only PR runs cancel by ref;
push/manual concurrency uses the source SHA and never cancels those exact-source
runs.

The catalog job retains all fifteen product checks, with the existing command,
arguments and language. SDK 11 from `global.json` and SDK 10.0.404 for offline
fixtures remain unchanged:

| `Tools/` file | Language | Product checked |
| --- | --- | --- |
| `validate-central-package-versions.ps1` | PowerShell | Evaluated NuGet identities/versions |
| `test-central-package-version-validator.ps1` | PowerShell | Catalog validator acceptance/rejection |
| `test-authoritative-package-catalog.ps1` | PowerShell | Required packages/authoritative family selections |
| `test-logging-generator-selection.py` | Python | Real MSBuild logging generator selection without duplicates |
| `validate-package-version-audit.ps1` | PowerShell | Catalog/source/dependency-disposition agreement |
| `test-package-version-audit-generator.ps1` | PowerShell | Audit generator behavior |
| `test-package-version-audit-validator.ps1` | PowerShell | Audit validator rejection controls |
| `validate-consumer-package-authority.ps1` | PowerShell | Effective consumer graph obeys central catalog |
| `test-consumer-package-authority-validator.ps1` | PowerShell | Consumer authority validator behavior |
| `validate-package-version-exceptions.ps1` | PowerShell | Exceptions match catalog and evaluated SDK requirements |
| `test-package-version-exception-validator.ps1` | PowerShell | Exception validator behavior |
| `validate-platform-version-catalog.ps1` | PowerShell | Catalog/EventStore metadata hosting compatibility |
| `test-platform-version-catalog.ps1` | PowerShell | Platform compatibility validator behavior |
| `validate-dapr-package-versions.ps1` | PowerShell | Evaluated Dapr family compatibility |
| `test-dapr-package-version-validator.ps1` | PowerShell | Dapr identity/timeout/rejection controls |

Story 3-6 retires the fourteen standalone G-4/G-6 qualification/evidence
regressions listed in the [implementation plan](../../docs/cicd-3-6-builds-shared-release-plan.md).
The runner no longer requires the empty `test/qualification` group; it does not
exclude retained tests or allow missing mandatory groups. The three .NET
product test projects remain. Deferred root npm release configuration still
calls `verify-g4-tool-release.ps1`, which calls
`test-g4-tool-package-contracts.ps1`; the build helper calls
`test-g4-packaged-platform-loader.ps1`, and contracts call
`test-g4-packaged-seed-subscriptions.ps1`. Preserve that executable chain until
final AD-20 cleanup. Historical evidence-validator artifact paths remain
historical identities; their retired regressions are no longer current checks.

The CI configuration contract is `schemas/hexalith.ci.v1.json` (draft 2020-12).
`Github/lib/tests/fixtures/contract.json` contains complete positive and negative
documents. The automatically discovered `Github/lib/tests` group passes each
document through jsonschema and the independent stdlib loader, checks both
against the expected result, and fails any disagreement. Both interpreters run
that same corpus and validate Builds' hand-written `.github/hexalith-ci.json`.

Schema `default` values are renderer metadata. Every configuration must explicitly
contain `schema`, `solution`, `dapr`, `browsers`, `registry`, `codeql`, `tests`,
`hooks`, `jobs` and `submodules`; readers never insert values. The renderer's
`codeql` default is `["csharp"]` with a solution and `[]` with `solution: "none"`.
The other defaults are `solution: "none"`, false booleans, and empty collections
(including both `tests.integration` and `tests.exclude`). An explicit empty
`codeql` list skips analysis. Supported CodeQL identifiers follow the
[GitHub language identifiers](https://docs.github.com/en/code-security/reference/code-scanning/workflow-configuration-options),
with `actions` forbidden by the CI contract.

`tests.integration` lists repository-relative `.csproj` paths. `tests.exclude`
maps such paths to enabled hook or job names; it cannot skip a test without an
action responsible for it. Hooks are `after-unit-tests`,
`after-integration-tests` and `nightly`. Jobs map other kebab-case names (excluding
`ci` and every fixed hook name) to closed `{"runner": "windows-latest"}` objects.
`submodules` lists additional direct repository-relative submodule paths. Builds
checkout is implicit; this list never requests recursive initialization. Paths
reject absolute/drive paths, backslashes, dot/traversal segments, empty segments,
trailing slashes, control characters and `${{` expressions. A solution is a
`.slnx` path or `none`; with `none`, hooks/jobs/tests are empty and dapr/browsers
are false.

Use the single loader in `Github/lib/ci_config.py` from every runtime reader:

```python
from ci_config import load_config, validate_config

config = load_config(path, repository=repository, module_root=module_root)
config = validate_config(document, repository=repository, module_root=module_root)
```

Add the trusted Builds `Github/lib` directory to the importing application's
module search path. `repository` is a required trusted owner/name supplied by
the caller, and `module_root` defaults to an empty string. Neither is read from
the document. Only `repository="Hexalith/Hexalith.Builds"` with an empty module
root may omit `buildsTag`; samples require it. When present, a tag must be an
exact stable `vMAJOR.MINOR.PATCH` (no prerelease, build metadata or leading zeros).
The loader resolves its schema identity beside its own file, returns the same
values, raises `ConfigError` on invalid input, rejects duplicate JSON keys and
non-JSON constants, and uses no third-party modules. The CLI prints validated
JSON, or a source/location diagnostic on stderr with a nonzero exit status:

```bash
python3 -I Github/lib/ci_config.py .github/hexalith-ci.json --repository Hexalith/Hexalith.Builds
```

Schema validation cannot know the trusted repository identity or correlate
exclusion targets with arbitrary job property names. Separate loader tests cover
missing tags in module/sample contexts and references to disabled actions.
Delivery's later per-module checks verify that action paths and submodules
actually exist; this contract does not initialize repositories or run commands.

The shared CI build/test stages live in `Github/lib/ci_pipeline.py`. Its importable
`build_flags`, `prepare_config`, `discover_test_projects`, `classify_projects`,
`restore_and_build` and `execute_unit_projects` functions are also the building
blocks for the future local check. From an initialized module workspace, run
the workflow-owned script, supplying trusted repository context:

```bash
python3 -I /path/to/trusted/Builds/Github/lib/ci_pipeline.py --workspace . --repository OWNER/REPOSITORY
```

`--phase prepare`, `build`, `unit` and `samples` run the corresponding composite phases;
the default `all` runs only stages 1–3, preserving the future local check's scope.
`--phase integration` runs classified integration projects without restoring,
building or setting up an environment. Preparation validates the complete document
through `ci_config.py`, then initializes Builds plus only the explicitly listed
root-declared gitlinks, with recursion disabled and literal Git pathspecs. It
uses `git submodule update --init --checkout`, so an already-initialized listed
submodule is detached at its recorded gitlink commit; run it in a disposable or
CI-like checkout rather than a working tree with advanced submodules. In
Builds' own repository the workspace is the Builds tree under test, so no Builds
gitlink is initialized, including under a test-only `module-root`; listed
submodule paths are prefixed with that root. It publishes `solution`,
`submodules` (a JSON array) and `global-json` through `GITHUB_OUTPUT` when set.
The solution output is workspace-relative, including a test-only `module-root`.
`module-root` and `expected-source` are accepted only in Builds' own repository.
`solution: none` validates configuration and invokes no SDK or submodule work.

The SDK is selected by the module's `global.json`, including `rollForward`.
The reusable workflow's optional `additional-sdk-version` installs another SDK
alongside that selection. Active tools and tests target .NET 11. Builds uses
.NET SDK 10.0.404 to supply the reference packs and runtime for isolated older
framework compatibility tests while `global.json` keeps the SDK on 11.0.100. No extra SDK is installed when the input is empty.
Restore runs once; the Release build enables analyzers, treats warnings as
errors and uses package mode. Restore, build, project evaluation and tests
share `NuGetAudit=true`, `NuGetAuditMode=all` and `NuGetAuditLevel=low`.
Native build reuse additionally forces restore evaluation. Every MSBuild CLI invocation uses
`-noAutoResponse` and the trusted `NuGet.ci.Config` beside the executing Builds
code. That config clears sources and mappings, maps every package to nuget.org,
requires signatures and trusts only nuget.org's repository signing certificates.
The SHA-256 fingerprints were checked against the actual DER certificate bytes
advertised by the [nuget.org signatures endpoint](https://api.nuget.org/v3-index/repository-signatures/5.0.0/index.json)
on 2026-11-09; historical certificates support timestamped older packages.
Behavioral tests derive variants that relax exactly one control of the real
config: a locally packed unsigned package fails restore with NU3004 under its
signature policy and with NU1101 under its source mapping, while the control
variant with both relaxed restores. Add nuget.org's new certificate fingerprint
here when it rotates its repository signing certificate.

Discovery asks the selected SDK for actual solution membership, then evaluates
`IsTestProject` with the same Release/package properties. Cross-targeted projects
are evaluated for every target framework, trimming entries and dropping empty
ones as the SDK does; inconsistent test identity fails.
Only evaluated test projects enter AD-13 classification. Overrides must identify
known test projects, and exclusions must name an enabled hook or job. Unit
projects execute in ordinal path order, with no build or restore. Failure leaves
all tests within that project running to completion, preserves its exit status,
and prevents the next project from starting. Integration projects use the same
executor, runner selection and complete-project behavior, in ordinal path order.
`execute_unit_projects` and the existing stages 1–3 Python APIs remain compatible.

After successful unit execution, `ci-unit-tests` publishes literal `true`/`false`
outputs for `dapr`, `browsers`, `registry`, `after-unit-tests` and
`after-integration-tests`. The browser output is true when configured or when a
classified integration project's name contains `E2E`; an excluded E2E project
does not enable browsers. Failed units publish no stage gates. YAML consumes
these validated outputs and never interprets the configuration JSON.
CI also captures the validated configuration, runner and project classification
after unit tests. A hook that changes them fails before integration execution,
so it cannot silently remove the projects that stage 3 classified for stage 4.

Stage 4 runs once in the existing read-only CI job: `ci-environment`, the enabled
workspace-root `./.github/actions/after-unit-tests` composite, integration tests,
then the enabled `./.github/actions/after-integration-tests` composite. Hook
directories that are not enabled stay dormant, including `nightly` in CI. Hooks
resolve from the workspace root even with a test-only module root, and assume
the existing restored Release build and prepared environment. They never repeat
checkout, restore, build or setup. Any failed step stops every successor and
test failures retain their original status.

`Github/ci-environment` is independently reusable after a Linux prepare build.
Its `solution` input is the validated workspace-relative solution output, and its
optional `dapr`, `browsers` and `registry` inputs are literal validated booleans
(default `false`). `CI_MODULE_ROOT` selects the already validated test-only module
root when needed. Its stdlib script reads no CI configuration, restores nothing
and builds nothing; disabled tools make no calls. `solution: none` makes no SDK,
tool or hook calls.

Dapr setup reads `HexalithDaprRuntimeVersion` and `HexalithDaprCliVersion` from
the executing workflow's Builds `Props/Directory.Packages.props`, never the
module gitlink. On Linux x86_64 it downloads the official versioned CLI archive,
checks its committed SHA-256 before extracting the single regular executable,
adds that verified directory to `GITHUB_PATH`, and runs
`dapr init --runtime-version <pin>`. A CLI pin change requires adding the official
release asset's independently verified digest to `DAPR_CLI_DIGESTS`; an unknown
version or mismatched download fails before execution. Dapr manages its pinned
runtime downloads. Docker must be available for self-hosted initialization.

Browser setup asks MSBuild for the solution projects' evaluated Release output
paths, including inner target frameworks, then uses built `playwright.ps1` next
to `Microsoft.Playwright.dll` and `.playwright/package/package.json`. It runs
`pwsh -NoProfile -File <built-script> install --with-deps` once per distinct built
Playwright package version, so browser binaries match the module's packages,
including when they differ from Builds' central version. It never installs a
global Playwright tool or searches source directories for scripts. Requested
browsers without complete built tooling fail clearly. See the official
[Playwright browser installation contract](https://playwright.dev/dotnet/docs/browsers)
and [versioned Dapr initialization](https://docs.dapr.io/reference/cli/dapr-init/).

Registry setup logs into `registry.hexalith.com` with only the optional reusable
workflow secrets `registry-pull-username` and `registry-pull-password`. Builds'
caller passes the org secrets `HEXALITH_REGISTRY_PULL_USERNAME` and
`HEXALITH_REGISTRY_PULL_PASSWORD` by name. They enter only the setup step as
`REGISTRY_PULL_USERNAME`/`REGISTRY_PULL_PASSWORD`, and the password reaches
`docker login` through stdin. Enabling registry without both credentials fails
before any optional setup. No publisher credential enters this job.

The environment tests execute the actual shared job and composite metadata in a
disposable behavioral harness with SDK/tool executables and temporary hook
actions. They observe setup and hook order, dormant actions, workspace-root
resolution, one build/restore, and every failure boundary. Separate archive
tests verify Dapr integrity and safe extraction before executing a command
double; real SDK tests verify both integration runner paths and completion of
all tests in a failing project.

Ordinary runners use positional `dotnet test`; Microsoft.Testing.Platform uses
`--project`. SDK 10's MTP CLI forwards `-noAutoResponse` and `-warnaserror` to the
test application, causing handshake exit 5. The shared `test_flags` adapter
therefore retains all MSBuild properties and expresses warning enforcement as
properties for MTP. Its in-process MSBuild evaluation consumes no automatic
response files. The real SDK tests prove this with poisoned `MSBuild.rsp` and
`Directory.Build.rsp` in both the workspace and project directories; they also
prove that all three tests in a failing xUnit project finish exactly once while
its successor never starts. The MSBuild CLI paths retain both switches unchanged.

Own-code resolution was verified **before implementation** by a temporary hosted
`$/Github/ci-runtime-probe` action with no workspace checkout: [run 42615634829](https://github.com/Hexalith/Hexalith.Builds/actions/runs/42615634829)
passed at `f2f0a08d8c38d34b390dc937659d2067c8a09cce` on runner 2.338.2.
`GITHUB_ACTION_PATH` resolved to that exact workflow commit's downloaded action.
The temporary probe files have been removed. Native `$/` works, so AD-9's pinned
own-code-checkout fallback is unnecessary. All new composites locate their
scripts through `GITHUB_ACTION_PATH`, independently of the module's Builds
gitlink. Checkout acquires the module objects without stored credentials or
recursive submodules, then `$/Github/guard` is stage 1 before prepare reads
configuration or initializes dependencies. The guard is enforced for
`solution: none` too. The sample guard enforces Builds' entire event commit range;
Builds' root call performs no delivered lookup or module lint/tool installation.
A manual `workflow_dispatch` of
`builds-ci.yml` runs every retained lane. Its concurrency group includes the
event and source SHA; dispatch and push runs never cancel one another.

The executor also overrides xUnit's within-project `stopOnFail` setting so
project-level failure never cancels the remaining tests in that project. xUnit
is identified by evaluated `XunitTestProject` metadata, read from each inner
build of a multi-targeted project because its outer evaluation has no
package-imported identity. MTP uses its supported `--stop-on-fail off` option;
VSTest uses `xUnit.StopOnFail=false`. The v3
VSTest adapter's separate executable can reload its JSON configuration, so only
evaluated build-output runner configs are temporarily merged with
`stopOnFail=false`, then restored byte-for-byte in `finally`. Multi-targeted
outputs are handled individually; source, tracked and escaping configurations
are rejected. Other runner settings are retained, and other test frameworks
receive no xUnit options. Real SDK tests exercise both runner paths.

`Github/prepare` prepares a separate custom job without running tests or hooks.
It always checks out without persisting credentials and without recursive submodules.
On Windows, pass shared CI's `solution`, `submodules` (the unchanged JSON-array
output), and `global-json` outputs. The SDK-path input defaults to `global.json`
for root modules; prefixed samples must pass the validated output explicitly.
Actions expressions decode the validated array to LF-delimited paths in an
environment variable. The PowerShell script reads no module configuration JSON
and invokes no Python or environment setup. An omitted Windows solution fails; explicit `none` skips preparation.
It rejects case-insensitive submodule destination collisions, unsafe paths, symlinks,
missing solutions/SDK files, undeclared submodules and non-gitlink paths before
SDK/product commands. It initializes only the exact requested root gitlinks,
with file transport and recursion disabled. The global.json directory controls
both SDK selection and cwd, including solutions nested below it or paths with
spaces. One restore and one no-restore Release build use the same mandatory
package/analyzer/warnings/audit/NuGet/response-file flags as shared Linux CI.
Native command failures preserve their status and stop every successor.

On Linux, prepare reads configuration through the same `ci_config.py` loader,
initializes direct dependencies, selects the module SDK, restores/builds once,
and calls the existing `ci-environment` composite once. It classifies projects
only to infer browsers from integration E2E names; it executes no test project
or hook. `module-root` is a Builds-only fixture input here too. Pull-only
registry credentials use the existing `REGISTRY_PULL_USERNAME` and
`REGISTRY_PULL_PASSWORD` environment contract. `solution: none` still validates
Linux configuration, while both OS paths skip SDK/build/environment/tests.
All preparation scripts resolve from the executing action's `GITHUB_ACTION_PATH`.

Builds' second shared-CI call targets `Samples/Hexalith.Sample`, a consumer with
its own SDK pin, a nested solution, central MSBuild imports, and four product
test projects. Shared CI runs units, the root `after-unit-tests` action, then
integration. The dependent Windows job has only prepare and the root
`sample-windows` action. Both custom actions invoke MTP projects with explicit
`--project`, `--no-build`, `--no-restore`, and Release selection; they reuse built
outputs and write no evidence. Only the sample configuration enables them and
delegates those projects through exclusions, avoiding duplicate test execution.
Both sample verdicts directly contribute to the Builds workflow conclusion.

The sample's expected-source fixture contains
`rendered/Hexalith.Sample/.github/hexalith-ci.json` and a sibling
`rendered/Hexalith.Sample.perimeter.json`. Its v1 perimeter owns the complete
sample configuration through one `whole` entry. Guard compares committed
`HEAD` content under `Samples/Hexalith.Sample` with the committed fixture,
then checks enabled actions at workspace-root `.github/actions/<name>/action.yml`.
Changing only the owned sample configuration fails before prepare; root
actions remain available to the unchanged Linux and dependent Windows lanes.
Both fixture inputs are required together and are accepted only in Builds.

For ordinary modules, guard anonymously shallow-sparse-clones only
`https://github.com/Hexalith/Hexalith.CiCd.git`, selecting
`delivered/<repository basename>` from trusted workflow repository context.
It pins that accepted tree and loads perimeter bytes through
`perimeter_config.load_bytes`, then delegates comparison to `perimeter.compare`.
Gitlink tags are peeled in a separate trusted Builds object repository, so
downloaded workflow actions need no `.git` directory. Anonymous Git receives
no token, inherited credential helper/header or URL rewrite; hooks, recursive
submodules and smudge/LFS execution are disabled.

Actual and expected enumeration and blob reads use pinned Git objects. Dirty
or staged changes and sparse working-tree omissions do not change the verdict.
Only after a match does guard materialize the committed CI JSON into a private
temporary file for `ci_config.load_config`, then check every enabled hook/job
action's committed regular `action.yml`. Missing files, symlinks and gitlinks
are unavailable. Guard parses every committed workspace-root custom-action
`action.yml` and `action.yaml`, including nested dormant actions. Each must be a
single composite mapping with valid steps; actual `uses` references must name a
normalized local `.github/actions/<directory>` with regular committed metadata,
or a third-party action at a full 40-hex commit SHA. Builds references are
forbidden. The deny list rejects checkout, SDK/cache setup, Dapr initialization,
solution-wide dotnet build/test, package push, registry login and semantic-release.
Explicit-project test commands, including the sample actions, remain allowed.

Audit lint reads every module snapshot blob (only the sample subtree in Builds).
It identifies MSBuild Project roots regardless of filename/namespace and inspects
descendants and attributes, plus response files and canonical or structurally
identified NuGet configurations. It rejects blocking NoWarn tokens NU1900/3/4/5,
NuGetAuditSuppress, MSBuildWarningsAsMessages, NuGetAudit-prefixed
TreatAsLocalProperty tokens, auditSources and the prohibited test-filter
properties. NU1901/2, unrelated local properties and ordinary source/binary files
remain accepted. No imports, expressions or indirect scripts are evaluated;
literal text matching can report false positives and obfuscation remains outside
this lint's scope. Release's existing real NuGet audit remains authoritative.

The guard installs only its action-sourced exact CLI/preset 21.3.0 and js-yaml
5.5.0 manifests/lock in a private temporary directory after clean ownership (for
action YAML and commit policy) and before emitting `drift=true` on owned drift
when commits or a pull request title exist (for commit policy only, without
parsing CI configuration or action YAML), using `npm ci --ignore-scripts`
followed by `npm audit signatures`. Parser and
commitlint share that installation. A sanitized process environment and explicit
action-sourced `--config` prevent module npm configuration, hooks, plugins or
Node injection from steering policy. Runtime policy is stdlib Python; YAML is
parsed as data by the pinned external CLI. Tool/signature failures fail closed.

Complete checkout history supports PR event `base..head` and title validation,
push `before..after` (zero-before means all reachable after commits), and dispatch
exactly frozen HEAD. Missing endpoints and unknown events fail; synthetic PR
merge checkouts never replace event endpoints. A trusted explicit local full-SHA
range API supports the later local check. The full conventional preset remains
effective: ten existing types, header/body 200, footer 100, its URL behavior and
merge linting. Python additionally rejects all five GitHub skip-marker forms
and every skip-checks trailer key anywhere in the complete raw message.
The same shared policy rejects numbered story, epic, FR, NFR, UJ and SM
references in the subject and scope, including the pull request title.
Keep planning references in the body when needed. Ordinary release versions
and the exact module package scope `docs(readme)` remain valid.

Owned differences print deterministic escaped diagnostics and
`CI/CD is owned by Hexalith.CiCd. Fix the product code, not the pipeline.`
Missing branches, malformed perimeters, unreadable expected blobs or failed tag
resolution fail closed before config parsing. The guard's internal `drift`
output is `true` only for completed perimeter comparisons with owned drift whose
evaluated commit range has no unapproved non-marker protected changes,
commit-policy violations, or invalid event endpoints; missing expected state,
unavailable actions, bundled policy violations and lint-only failures emit
`false`. The CI job keeps
that internal flag for the isolated restore job, without adding a public workflow
output or CI-job write permission. Lint failures stop prepare, SDK, build, tests and
hooks. The retired Builds commitlint caller is replaced by this sample guard;
PR title edits trigger the same validation. Frozen reusable commitlint remains
available to legacy module callers.

On a noncancelled push to `main` with literal `drift=true`, the separate
`restore` job runs `$/Github/restore` with only Contents and Actions write.
Reusable callers must grant both write permissions as the called workflow's
permission union (AD-10). The inner CI job, module hooks and Windows jobs stay
read-only. PRs, dispatches, Builds itself and every nonempty `module-root` skip
restoration; the script repeats these checks before network access.

Restore independently acquires live module main and accepted delivered state,
using a fresh bare repository and private index without executing module code.
It protects every workflow path/mode, permits Builds gitlink/section repair only
at the verified running tag, and additionally requires matching workflows to
repair CI configuration. It pushes at most one ordinary repair commit and then
dispatches `ci.yml` on `main`. When `RESTORE_SOURCE_SHA` (wired to `github.sha`
in `ci.yml`) is supplied, restore refuses to push a repair or dispatch CI if
live `main` has advanced past that validated commit, permitting dispatch-only
recovery only at that commit or its own single-parent bot restore child.
Rejected pushes stop without retry. A dispatch
failure preserves the pushed repair; already-clean main supports dispatch-only
recovery, while excluded-only drift waits for delivery. Guard failure remains
visible in the original run. The
[restore qualification results](../../docs/cicd-5-3-restore-job-results.md)
distinguish disposable-repository write/race controls from hosted Builds CI,
where restoration is deliberately skipped.

Prepare tests execute real PowerShell and the actual composite metadata in a
temporary workspace. External checkout/SDK actions and command doubles are
labeled controls, covering their inputs and failure boundaries. They provide
local behavioral evidence; the dependent job on `windows-latest` supplies the
separate hosted Windows evidence.

## Reusable release gates

`.github/workflows/release.yml` is the incremental release entry point. Its
caller grants the permission union `contents: write`, `actions: read` and
`security-events: write`. The reusable workflow starts with `permissions: {}`
and grants each job only its own permissions: resolve has exactly contents
write/actions read; CodeQL has contents read/security-events write; the hook
and reporter have contents read. Version and build have contents read; draft
has contents write/actions read. Resolve executes trusted stdlib Python and
anonymous Git object reads only. Both workflow and caller use `cache-mode:
none`, and concurrency belongs to the top-level caller. The only optional
secrets are `registry-pull-username` and `registry-pull-password`, passed to
prepare in the hook job and to recovery in the draft job as
`REGISTRY_PULL_USERNAME` and `REGISTRY_PULL_PASSWORD`.

Resolve freezes the release SHA and mode once. A valid marked draft selects
complete mode; otherwise the dispatch SHA selects create mode. Create mode
first runs the same read-only perimeter comparison as guard against the live
accepted delivered branch. An omitted `delivered-sha` selects its pinned live
tip; a supplied full commit SHA must equal that tip or be its ancestor. History
is deepened or unshallowed through the branch to prove ancestry. Resolve never
fetches the supplied bare SHA or falls back to the tip for an invalid input.
Builds root skips this lookup; its paired sample inputs compare the committed
fixture instead.

After a completed comparison, resolve loads dispatch-commit configuration
through `ci_config` and emits valid current-dispatch security settings. It then
rejects drift before checking the publishing switch or green CI. An ownership
failure wins if drift and configuration decoding both fail; unavailable
expected state fails before config parsing and emits no fabricated settings.
The default qualifying CI is `ci.yml`;
only the Builds repository may pass `ci-workflow: builds-ci.yml`. The exact
switch `HEXALITH_RELEASE_PUBLISH_ENABLED=false` disables publishing while
current-dispatch CodeQL and nightly preparation/hook still run. Invalid switch
values and red exact-source CI fail without suppressing validated nightly
settings. Complete mode selects the older draft's SHA and known version but
never fetches expected state, reads its old configuration or checks its CI
again. It reads only dispatch settings, and both nightly jobs always use the
dispatch SHA. Fixture controls are validated even in complete mode and cannot
enable a normal module to bypass comparison.

In create mode, version analysis and the audited build can overlap CodeQL
and the nightly hook once resolve succeeds. These jobs only prepare the
candidate. The draft still requires all enabled checks and the authenticated
build result. Complete mode still reuses the saved artifact.

An enabled hook may declare `.github/actions/nightly/shards.json` in the
dispatch commit. Use a regular non-executable UTF-8 file of at most 1024 bytes
containing a JSON array of 2 to 8 distinct names matching `[a-z][a-z0-9-]{0,31}`.
Each name gets its own prepared hosted runner. The hook receives
`HEXALITH_NIGHTLY_SHARD` and `HEXALITH_NIGHTLY_SHARD_COUNT` and must validate
the partition, run its share of the product checks and use distinct artifact
names. Without the file the hook runs once with an empty shard name. Matrix
failures allow siblings to finish and block the draft. The entire inventory
must also pass public NuGet verification before finalization. Up to four
pending packages are checked concurrently per retry round.

The final always-scheduled reporter writes only `outcome.json` in artifact
`hexalith-release-outcome`, with overwrite enabled for reruns. Its closed v1
schema is in `schemas/hexalith.release-outcome.v1.json`; runtime validation is
stdlib and the shared test corpus also uses the independent draft-2020-12
validator. Failed, cancelled, missing or unexpected job results dominate
successful disabled/no-op decisions. Explicit successful no-version produces
`nothing`. A validated successful draft hands publication and outcome ownership
to the publisher; the
reusable reporter then writes and uploads nothing. The publisher remains the
sole writer for published, ready and publishing-failure outcomes.

`Github/publish` now consumes that eight-field handoff in the caller-owned
`hexalith-release` job. Its permission union is `contents: write`, `actions:
read`, `id-token: write`; its only additional inputs are the NuGet user and
scoped registry push pair. It authenticates original files, preflights the Git
tag and every image before package writes, exchanges OIDC through pinned
NuGet/login, pushes original packages and complete OCI graphs, then creates
the GitHub tag last or reports `ready` when fresh workflow trees differ.
Its always-run finalizer owns the single outcome even when login or push fails.
See the [publisher interface](../../Github/publish/README.md) for retry, credential
and downstream caller boundaries. Builds now uses this caller contract;
module callers remain on their legacy release until their separate rewrite.

Builds' [builds-release.yml](../../.github/workflows/builds-release.yml) is manual
dispatch only, with `permissions: {}`, `cache-mode: none` and a serialized
`release` concurrency group without cancellation. Its local reusable `release`
call supplies `ci-workflow: builds-ci.yml`, `release-rules: builds` and only the
named pull secrets from `HEXALITH_REGISTRY_PULL_USERNAME/PASSWORD`. The call
has exactly contents write/actions read/security-events write. Builds has no
setup/delivered state, `buildsTag` or drift check.

The dependent caller `publish` job runs only after successful `publish=true`
handoff, in `hexalith-release`, with exactly contents write/actions read/OIDC
write. Its sole step uses `$/Github/publish` from the caller revision and
forwards `publish`, `version`, `sha`, `last-tag`, `draft-id`, `artifact-id`,
`artifact-digest` and `artifact-run` unchanged. Only this environment-bound job
receives `vars.HEXALITH_NUGET_USER` and the Builds-owned push secrets
`HEXALITH_REGISTRY_USERNAME/PASSWORD`. It does no checkout, login or source
build outside the publisher composite. The shared release receives neither
push credentials nor OIDC.

The maintainer coordinates nuget.org's Builds policy switch from `production`
to `hexalith-release`, for `builds-release.yml` and `Hexalith.Builds*`. A separate
production bootstrap requires a fresh complete AD-19 preflight. Retained probe
draft 441591623 and stable tags without published releases are explicit stops;
settings that return 403 stay unverified. See the [3-6 results](../../docs/cicd-3-6-builds-shared-release-results.md)
for the read-only inventory, exact access failures and current verification
limits. No implementation check authorizes a production dispatch or resource
cleanup.

Create mode computes a version, produces an audited original artifact and
creates a marked draft. `release-rules` defaults to `module`; only the actual
Builds repository with no sample `module-root` may select `builds`. Version
calls the pinned commit-analyzer 13.0.1 and release-notes-generator 14.1.1
directly, from an isolated lockfile installation verified by `npm audit
signatures`. It reads no product npm/release configuration and runs no
semantic-release lifecycle. A nonreleasable range logs `nothing to release`,
skips build/draft and reports `nothing` with `publish=false`.

Version, build and draft consume resolve's frozen SHA. Build checks out without
stored credentials, selects that source's SDK and initializes only configured
direct submodules. Release/package/version evaluation selects packable projects
and non-test `HexalithPublishContainer=true` projects. Restore/build enable
full low-level NuGet auditing and promote NU1900, NU1903, NU1904 and NU1905
despite inherited warning exemptions. NU1901/2 remain advisories;
compiler/analyzer policy remains active. Blocking audit failures log
`vX.Y.Z blocked by a vulnerable package` and preserve the SDK exit status.
Packages are packed without another restore/build and stamped with the actual
version and commit. Each selected container RID is published once through the
SDK; only a new OCI index is assembled around unchanged child manifests,
configs and layers, preserving labels containing colons.

GitHub exposes repository variables to the workflow caller, not directly to
these composite manifests. A protected Memories caller must pass the exact
`vars.HEXALITH_RELEASE_PUBLISH_ENABLED` value as `publication-flag` when invoking
release-build, release-draft or publish. Missing input stays empty and does not
authorize protected Memories publication. Ordinary publication still requires
the unchanged resolver and validated draft handoff.

`Github/release-build` exposes only `artifact-id` and the `sha256:`-prefixed
`artifact-digest`. Its one 90-day artifact named `release` contains exactly
`release-manifest.json`, `packages/*.nupkg` and `containers/*.tar`. The internal
closed manifest format is:

```json
{
  "sha": "<full frozen SHA>",
  "version": "2.4.0",
  "packages": [{"id": "Package.Id", "path": "packages/Package.Id.2.4.0.nupkg"}],
  "containers": [{"name": "image-name", "path": "containers/container-1.tar"}]
}
```

Container archives are named `container-<n>.tar` by the project's position in
the solution, so distinct image names never collide as filenames; the
manifest's `name` carries the image identity. Both lists may be empty. `solution: none` uploads only the manifest and runs
no SDK or submodule command. Draft authenticates artifact ID, name, run, expiry
and API digest, verifies downloaded bytes, and derives inventory from the
manifest and actual package/OCI metadata as data without extraction. It
independently accepts exactly one stable major/minor/patch increment over the
shared highest reachable tag (or only `1.0.0` without a base). Same-run retries
reuse only an identical marked draft; competing or invalid markers fail. The
complete frozen workflow tree must match fresh `main` immediately before
creation. No product, npm or build code runs with the write token.

The persisted bot draft holds exactly five trailers: `hexalith-release`,
`hexalith-release-run`, `hexalith-release-artifact`,
`hexalith-release-packages`, and `hexalith-release-containers`. Notes cannot
inject reserved lines. The reusable workflow exposes validated `publish`,
`version`, `sha`, `last-tag`, `draft-id`, `artifact-id`, `artifact-digest` and
`artifact-run`; only a successful identity-matching handoff with successful
required jobs authorizes `publish=true`. Draft creation does not report
`published` or `ready` and creates no Git ref.

Complete mode skips version/build and authenticates the selected draft's saved
producer workflow path, manual dispatch on main, source and exact original
artifact ID/digest. The caller receives the saved run identity even after a
later dispatch or Builds bump. Recovery reads the source through bare Git,
never executes it, and never reloads its historical configuration, CI or audit.
Current-dispatch CodeQL and nightly hooks keep their existing contract.

When the original producer is missing or mismatched, or its artifact is
verifiably absent or expired, any listed NuGet package retains the draft and
fails with `draft vX.Y.Z cannot be completed: its build artifact is gone`.
NuGet content HEAD 404 can occur during validation/indexing, including after a
successful push; anonymous lookup results and elapsed time cannot establish
that a package was never published. Recovery makes no NuGet request and uses no
quiet period. This also applies to unlisted packages and mixed package/image
inventories. Manual disposition requires a separate human decision that
preserves the rule against reusing a version with different content. A usable
authenticated original artifact still permits normal completion from its bytes.

Automatic deletion requires an explicitly empty package trailer and definite
absence of every listed container version. Registry HEAD accepts OCI and Docker
manifest/index media types; only its endpoint's HTTP 404 establishes absence.
Recovery uses only the existing endpoint-bound pull pair. Missing credentials,
redirects, throttling, authorization errors, malformed responses and timeouts
retain the draft. Digest/identity disagreement, corrupt bytes and GitHub service
failures never authorize stale deletion. Explicit empty package and container
inventories make no destination requests.

After these conditions hold, recovery revalidates the unchanged bot draft and
DELETEs that release ID, requiring HTTP 204. It emits internal
`stale-draft-deleted` and `publish=false`; the reusable reporter uploads the
single `nothing` outcome. No tag, replacement draft or build is created. Any
existing or uncertain destination fails with
`draft vX.Y.Z cannot be completed: its build artifact is gone`. A successful
original-artifact handoff instead transfers outcome ownership to the publisher;
the reusable reporter uploads nothing. Failed/cancelled gates and unexpected
recovery skips remain failures. Builds uses the original-artifact caller
handoff; module caller integration remains downstream work.

Module production callers remain on their existing workflows until adoption.
Shared create-mode release resolve now enforces `delivered-sha` ancestry and
owned-content drift. The paired test-only `module-root` and `expected-source`
inputs are guarded to Builds and excluded from the public module workflow API.
Reusable build/draft jobs use no publisher secret, OIDC or
attestation permission; the separate caller publisher uses the permissions above.

CodeQL and nightly-hook run after resolve failures but honor run
cancellation; only the reporter is unconditionally scheduled. The security
gate first requires this run's uploaded SARIF to report complete processing,
because the analyze action only warns when its bounded wait times out, then
reads alerts.

Focused behavioral controls (real disposable Git histories, local HTTP
pagination/redirect/error endpoints and executed composite adapters) run with
the command below. They need the locked runner's PyYAML and jsonschema and
`node` on `PATH`; on a bare interpreter, use the locked
`Tools/ci/run_python_tests.py` command above.

```bash
python3 -m unittest discover -s Github/lib/tests -p 'test_release_*.py' -v
```

[Story 3-2 verification results](../../docs/cicd-3-2-release-gates-results.md)
record exact-source hosted observations separately from deterministic local
controls, alongside dual-interpreter, workflow-lint, public-API and frozen-file
checks.

[Story 3-3 verification results](../../docs/cicd-3-3-release-create-mode-results.md)
record create-mode artifact/draft observations separately from deterministic
controls. The focused suite also executes the two pinned npm plugins, imported
and multitarget SDK evaluations, real NuGet vulnerability blocking, independent
audit-code controls, package commit/version inspection and dual-RID SDK OCI
publication with unchanged child bytes. Disposable fixtures live under
`test/fixtures/release/`; their packages and container names are qualification
payloads and must never be published. Temporary hosted probe callers/helpers
are removed after evidence collection. Frozen legacy runtime and production
caller bytes are compared with the canonical story's implementation baseline.

[Story 3-4 verification results](../../docs/cicd-3-4-publish-composite-results.md)
retain the isolated caller's successful Trusted Publishing exchange, original
package/complete OCI publication, `ready` outcome, and duplicate-safe
`published` replay from the same original handoff. Publisher tests execute
both tag forms and conflict refusal through the actual composite, cover every
failure/finalizer boundary, and ensure package status logs never expose raw
tool output or keys. Retained full source, run/artifact/release/tag identities
and public package observations distinguish hosted effects from local controls.


[Story 3-5 verification results](../../docs/cicd-3-5-release-complete-mode-results.md)
record original-artifact recovery, conservative absence/deletion controls and
actual reusable workflow handoff separately from hosted publication evidence.
The probe has no publisher job and preserves the retained 3-4 draft/resources.

## Recover a missing container for an immutable release

Use the [backfill workflow](../../.github/workflows/container-backfill.yml)
only after an authenticated registry lookup and a check of the publisher's
records. A matching image calls for recovery of its original provenance.
Stop on denied access, timeouts, conflicting evidence or incomplete provenance.

By default, the release must have an empty container inventory. The
[Tenants API policy](../../Github/lib/tenants-api-backfill.json) permits one
exception for `registry.hexalith.com/tenants-api:8.2.0` on Linux amd64.
It binds the API project to the original release, commit, archive digest,
five packages and existing `tenants` image. Preserve the release and tag.
Compare the original inventory and domain digest before and after the operation.

Before enabling the Tenants caller, verify that [Builds CI](../../.github/workflows/builds-ci.yml)
passed on the exact `main` commit selected for release. A pull request check
can pass before the sample module guard rejects the final merge subject.
In that case, follow the [merge recovery procedure](../../DEVELOPMENT.md#commit-messages-and-releases)
and qualify the successor commit.

Check that the immutable Builds release contains the Tenants API policy.
In the [CiCd-managed Tenants caller](https://github.com/Hexalith/Hexalith.CiCd/blob/e0c404d885e6788ecc59f3fbac5b3c935abf7c38/docs/tenants-api-backfill.md)
delivered to Tenants `main`, verify that the build workflow and publisher
action both pin the full commit SHA of that release.
Confirm required review on the main-only `hexalith-release` environment,
destination-scoped credentials and registry protection against concurrent
overwrites. The publisher checks the tag immediately before copying, but
that check alone cannot prevent a competing write.

1. With build approval, dispatch **build** on main. The build runs without
   publication credentials. Retain the successful run ID, artifact ID and
   SHA-256 of the `hexalith-container-backfill` ZIP. Check the project and
   `resolvedDependencies` in `backfill-manifest.json`. All four EventStore
   packages must resolve to 7.2.0, including the private REST generator.
2. Obtain separate approval for that ZIP digest and exact destination.
   Dispatch **publish** at the same main revision with the recorded IDs and
   the `sha256:`-prefixed ZIP digest. A changed main revision or an existing
   destination requires review. Never replace the tag or rerun the release.
3. Retain the [publisher](../../Github/publish-container-backfill/action.yml)
   outcome. Record the OCI index separately from the Linux amd64 child.
   Retrieve the child by digest and verify its bytes, source, full revision
   and version. Include the run and approval links, reviewer and UTC time in
   the redacted receipt. Exclude credentials and raw logs.
