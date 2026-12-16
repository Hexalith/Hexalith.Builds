# Product package validation

This composite packs an existing Release/package build with `--no-build
--no-restore`, runs the module's package payload/dependency validator, and
restores, builds and executes one isolated consumer per package. Product IDs,
assertions and consumer source files stay in the module. The runner evaluates
the build's package version, requires its assembly and symbols to exist, and
asserts that each restored assembly's informational version matches that version.
It never compiles the module again.

The qualified signing path is Linux with OpenSSL 3 and .NET SDK `11.0.100`,
selected by the module's `global.json` (including its allowed SDK patch roll
forward). Install those tools and allow access to nuget.org and the timestamp
authority below. Other operating systems fail before any SDK command or packing:
PFX key storage containment is not qualified there. Linux process-group and
child-subreaper support must be available; inability to establish containment
also fails closed. The runner does not change machine or user certificate stores.

The module supplies a JSON contract through the `contract` input:

```json
{
  "schema": "hexalith.product-validation.v1",
  "manifest": "tools/release-packages.json",
  "archiveValidator": "scripts/validate-product-packages.py",
  "targetFramework": "net10.0",
  "consumers": {
    "Example.Contracts": "tools/package-consumers/Contracts.cs"
  }
}
```

The manifest contains only a nonempty `packages` array, with `id` and `project`
for each package. Every project must be packable, use the selected single
framework and have the same evaluated version. `consumers` must cover those
exact IDs. Every source path must be a literal repository-relative file without
symlinks. The archive validator is invoked with the temporary feed directory as
its only argument; a checksum ledger named `release-artifacts.sha256` is provided.
The module validator retains its product-specific exact inventory, framework,
payload and restore-backed dependency assertions. Consumer files contain
top-level C# product assertions; the runner appends the version assertion.

Each consumer receives the module's `global.json`, an exact candidate package
reference, private package/HTTP/plugin caches and CLI home, and the shared
NuGet configuration with exact candidate-ID source mappings. Shared trusted
signers and `signatureValidationMode=require` are preserved. Audits stay enabled
for consumer restores and builds.

After the module validates the unsigned archive inventory, payloads, dependencies
and ledger, the runner creates one self-signed RSA/SHA-256 code-signing identity
for this private validation job. The certificate expires one day after issuance
and starts five minutes before issuance to accommodate runner/TSA clock skew
and the RFC 3161 timestamp accuracy interval. Its private key,
certificate and empty-password PFX stay in an owner-only scratch directory, with
owner-only files. No private material or password is put in logs, environment
variables or command arguments. OpenSSL and the selected .NET SDK supply the
tools; no machine or user certificate store is changed.
Signing children receive an owner-only job directory for `TMPDIR`, `TMP` and
`TEMP`, containing NuGet's intermediate signing archives. That directory and
the explicit signing files are cleaned with the job.

The runner signs only the exact manifest-selected regular `.nupkg` files at the
evaluated built version. The SDK requests SHA-256 RFC3161 timestamps from
`http://timestamp.digicert.com`, the documented endpoint of
[DigiCert's existing TSA](https://knowledge.digicert.com/general-information/rfc3161-compliant-time-stamp-authority-server),
following [NuGet signing guidance](https://learn.microsoft.com/en-us/nuget/create-packages/sign-a-package).
Timestamp refusal stops the job; no timestamp trust exception or local TSA is
introduced. This network dependency avoids missing-timestamp warning `NU3027`
under the retained warnings-as-errors policy. Symbol packages remain
byte-identical. The runner authenticates each package with
`dotnet nuget verify --all`, pinned to the job certificate's
SHA-256 fingerprint. OpenSSL separately verifies the job certificate's validity
and self-signature because a valid timestamp can extend a signature beyond its
certificate's lifetime. NuGet checks that the full timestamp interval falls
within the certificate's validity window. Job admission rejects `NU3037` even
when `dotnet nuget verify` emits it as a warning with a zero exit code.
Unsigned, altered,
expired and wrong-signer candidates fail before consumer execution. Every
original ZIP entry must retain its payload;
only authenticated `.signature.p7s` metadata may be added. Product archive
validators therefore need no signature exception.

Each private consumer configuration adds one author trust entry with that exact
fingerprint and `allowUntrustedRoot=true`. Public repository signers and their
root requirements are copied unchanged. Candidate source mappings remain exact
package IDs. Signing uses the SDK's `--allow-untrusted-root`; this scoped trust
never applies to shared production configuration or a public signer. After all
packages are authenticated, the signed-byte ledger is regenerated, signing
material is deleted, and the feed is frozen. Consumers then restore those exact
signed archives.

The runner verifies local-feed provenance, restored candidate bytes and versions
(including transitive candidates), and rejects source dependencies. It checks
that the feed and existing Release assembly/symbol outputs remain unchanged
throughout validation. The first failed pack, archive check, restore, consumer
build or execution stops subsequent work. All temporary files are cleaned on
success, failure, Ctrl-C and ordinary termination. Every command runs in a
private process group; termination stops that group, escalates to SIGKILL when
necessary, and observes/reaps forwarded descendants before scratch or keys are
removed.
Set `TMPDIR` outside the module repository; `run-with-temp` does this for local
checks. Forced process kills and host loss rely on the enclosing disposable job's
scratch cleanup.

The local equivalent is:

```bash
run-with-temp python3 -I /path/to/qualified/Builds/Github/lib/product_validation.py \
  --workspace /path/to/module --contract tools/product-validation.json
```

## Existing-feed mode

Modules that already have a release packer can use the runner directly without
evaluating, building or packing module projects. Pass the directory of unsigned
`.nupkg` files and the expected NuGet version explicitly:

```bash
run-with-temp python3 -I /path/to/qualified/Builds/Github/lib/product_validation.py \
  --workspace /path/to/module --contract tests/tooling/package-consumers.json \
  --existing-feed /path/to/module/nupkgs --version 0.0.0-ci-test
```

```json
{
  "schema": "hexalith.product-validation.existing-feed.v1",
  "manifest": "tools/release-packages.json",
  "archiveValidator": "scripts/validate-product-packages.py",
  "targetFramework": "net11.0",
  "archiveOnly": {"Example.Cli": "example"},
  "consumers": {
    "Example.Contracts": {
      "source": "tests/tooling/Contracts.cs",
      "assembly": "Example.Contracts"
    }
  }
}
```

The manifest's `packages` array uses the same `id` and `project` entries as the
build-output mode. The module's validator owns any other top-level manifest
fields. Consumer IDs and archive-only IDs must partition the manifest. Each
archive-only ID maps to the expected command in the `DotnetTool` settings.
The settings and their declared entry point must be present in the selected
framework's tool payload. The runner validates and authenticates that archive
without installing it or treating it as a library reference. Every non-tool
package needs a library consumer.

The input directory must contain exactly one regular, non-symlinked
`<id>.<version>.nupkg` per manifest entry. Unexpected files (including symbol
archives), duplicate or missing packages, and filename/nuspec mismatches are
errors. The validator receives private copies plus a generated checksum ledger.
Only those copies are signed, authenticated and restored. The runner compares
the caller's feed against its original byte snapshot before reporting success.

Each library runs in its own empty package/cache workspace. Exact package
references and source mappings reserve every candidate ID for the private
feed, including transitive candidate dependencies. Configuration with a
second exact mapping for a candidate ID is refused. Public sources supply
only other dependencies and audit data. The runner checks the actual
candidate version, cache archive bytes and feed recorded by NuGet. It checks
that NuGet chose compile and runtime assemblies from the direct candidate,
then builds without restore. The smoke program must finish its assembly
proof, which checks the loaded version and records a SHA-256 that must match
the selected runtime entry in the authenticated archive. An unavailable
dependency fails restore.

The composite action inputs and `hexalith.product-validation.v1` build-output
mode are unchanged, including their required symbol packages. Existing-feed
mode uses the same signature, timestamping, audit and process containment checks.

Job signing exists only for isolated product checks. These bytes and this
temporary identity are never release or publication inputs, and do not authorize
adoption or enable a production hook. Release and qualify the immutable interface
and complete CiCd action discovery before enabling one. Behavioral tests alone
do not establish package/catalog compatibility, real signature acceptance,
complete discovery or live runtime acceptance.
