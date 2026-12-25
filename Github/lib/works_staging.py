"""Private Works package comparison. This module has no hosted reader or output sink."""
from __future__ import annotations

import hashlib
import os
import re
import selectors
import shutil
import stat
import subprocess
import sys
import time
import threading
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from xml.etree import ElementTree

sys.dont_write_bytecode = True

import expected_state
import published_builds
import release_state
from release_draft import NoDeclarations, strict_json
from works_release import MAIN, PACKAGES, POLICY, digest, encode, identifier, predecessor, reviewed_target

DIRECT = ("Builds", "EventStore", "PolymorphicSerializations")
PRODUCT_ENV = {"WORKS_PRODUCT", "WORKS_PRODUCT_REVISION", "WORKS_ATTEMPT",
               "WORKS_COORDINATOR", "WORKS_INPUTS", "WORKS_DIRECTORIES"}
RESTORE_CACHE = "home/.nuget/packages"
SDK = Path(".dotnet/sdk-vulnerability-cache")
GIT_SAFE = ("-c", "submodule.recurse=false", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false")
ALLOWED_COORDINATOR_SCRIPTS = frozenset({
    "scripts/verify-package-inputs.py",
    "scripts/lint-scripts.sh",
    "scripts/tests/test_platform_parity_ci.py",
    "scripts/tests/works_package_staging.py",
    "scripts/tests/works-package-inputs.json",
    "scripts/tests/rehearse-package-inputs.sh",
})
ACTION_REFUSAL_CODES = frozenset({
    "isolated-product", "reviewed-inputs", "ambient-cache", "coordinator-product",
    "stage-inventory", "stage-replaced", "reused-cache", "source-drift", "product-tree",
    "builds-pin", "sdk", "source-pairs", "active-advisory", "audit-coverage",
    "unit-inventory", "unit-summary", "unit-identities", "archive-hashes",
    "archive-provenance", "archive-body", "consumer-version", "consumer-cache",
    "consumer-archive", "consumer-identity", "package-cache", "restored-archive",
    "package-graph", "unit-graph", "archive-drift",
})
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MARKER_RE = re.compile(rb"^works-package-report ([0-9a-f]{64})$")
UNIT = "Hexalith.Works.UnitTests"


def cache_key(url):
    return hashlib.sha256(url.encode()).hexdigest()[:40] + "$" + url[-32:].replace("/", "_").replace("__", "_")


PAGES = Path(".local/share/NuGet/http-cache") / cache_key("https://api.nuget.org/v3/index.json")


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def physical(path):
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise ValueError("physical-path") from None
    check(path.is_absolute() and resolved == path, "physical-path")
    return path


def identity(path):
    info = physical(path).stat()
    check(stat.S_ISDIR(info.st_mode), "physical-directory")
    return [info.st_dev, info.st_ino]


def read(path, *, limit=64 * 1024 * 1024):
    target = physical(path)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise ValueError("regular-file") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit, "regular-file")
        data = stream.read(limit + 1)
    check(len(data) == info.st_size, "regular-file")
    return data


def retire_tree(path):
    """Remove an owned scratch tree even if a child created non-writable/unreadable dirs or symlinks."""
    if not os.path.lexists(path):
        return
    stack = [os.fspath(path)]
    while stack:
        current = stack.pop()
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            continue
        os.chmod(current, 0o700)
        with os.scandir(current) as entries:
            for entry in entries:
                if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
    shutil.rmtree(path)


def git(path, *args):
    return expected_state.Git(path).run(*args).decode().strip()


class LocalDelivery:
    def __init__(self, repos):
        self.repos = repos

    def clone(self, directory, branch):
        source = self.repos / "CiCd"
        check(branch == "delivered/Hexalith.Works"
              and git(source, "rev-parse", "refs/heads/" + branch) == git(source, "rev-parse", "HEAD"), "delivery")
        return expected_state.Git(source)

    def builds(self, directory, tags):
        return expected_state.Git(self.repos / "Builds")


def builds_tags(builds, dependencies):
    for key, reason in (("Builds", "workflow-pin"), ("publishedBuilds", "tool-pin")):
        version, revision = dependencies[key]
        check(git(builds, "rev-parse", "refs/tags/v" + version + "^{commit}") == revision, reason)


def selection(inputs, repos, reader):
    request = inputs["request"]
    target = request["target"]
    revision = target["product"]
    # Compare the pending 13.19 request only. There is no outcome or owner decision yet.
    check(digest(encode(request)) == reader.request_digest and release_state.SHA.fullmatch(revision)
          and request["runId"] == identifier(reader.run_id) and request["operator"] == reader.operator
          and request["policy"] == POLICY and request["ref"] == MAIN and request["purpose"] == "release"
          and request["action"] in ("compare-create", "create") and request["packages"] == list(PACKAGES),
          "reviewed-request")
    for owner in ("Works", *DIRECT, "CiCd"):
        check(git(physical(repos / owner), "rev-parse", "--is-bare-repository") == "true", "local-objects")
    source = release_state.Git(repos / "Works")
    delivery = expected_state.compare_repository(expected_state.Git(source.directory),
        repository=release_state.WORKS_REPOSITORY, ref=revision, transport=LocalDelivery(repos))
    delivery.require_clean()
    check(target == reviewed_target(source, revision, delivery.delivered_sha, reader)
          and request["predecessor"] == predecessor(source, revision, request["version"]), "reviewed-target")
    deps = inputs["dependencies"]
    check(digest(encode(deps)) == target["proposal"]["dependencies"], "manifest")
    for name in (*DIRECT, "CiCd", "Platform"):
        link = git(source.directory, "rev-parse", revision + ":references/Hexalith." + name)
        check(link == (deps[name][1] if name in DIRECT else deps[name]), "gitlink")
    builds_tags(repos / "Builds", deps)
    for owner in ("EventStore", "PolymorphicSerializations"):
        version, source_revision = deps[owner]
        # The reviewed source pair and the producer of a released package can differ.
        producer = inputs["serializerProducer"] if owner == "PolymorphicSerializations" else source_revision
        check(git(repos / owner, "rev-parse", "refs/tags/v" + version + "^{commit}") == producer,
              "package-producer")
    return revision


def checkout(source, path, sha, env):
    physical(path.parent)
    check(not path.is_symlink() and (not path.exists() or (physical(path).is_dir() and not any(path.iterdir()))),
          "reused-checkout")
    subprocess.run(["git", *GIT_SAFE, "clone", "--template=", "-qn", "--local", "--no-hardlinks", "--", source, path],
                   check=True, env=env)
    subprocess.run(["git", "-C", path, *GIT_SAFE, "checkout", "-q", "--detach", sha],
                   check=True, env=env)


def snapshot(job, inputs):
    product = job / "product"
    paths = {"product": inputs["request"]["target"]["product"]}
    paths.update({"product/references/Hexalith." + name: inputs["dependencies"][name][1] for name in DIRECT})
    ids = {".": identity(job)}
    for relative, expected in paths.items():
        path = job / relative
        ids[relative] = identity(path)
        ids[relative + "/.git"] = identity(path / ".git")
        check(git(path, "rev-parse", "--show-toplevel") == str(path)
              and git(path, "rev-parse", "HEAD") == expected
              and git(path, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
              and not re.search(r"^[a-zS] ", git(path, "ls-files", "-v"), re.M)
              and not git(path, "status", "--porcelain", "--untracked-files=all", "--ignored",
                          "--ignore-submodules=none"), "source-drift")
    check(git(product, "rev-parse", "HEAD^{tree}") == inputs["request"]["target"]["tree"], "product-tree")
    builds_tags(product / "references/Hexalith.Builds", inputs["dependencies"])
    return ids


def stage(job, inputs, repos, env, prepare_config):
    target = inputs["request"]["target"]
    product = job / "product"
    check(not any(job.iterdir()), "reused-job")
    checkout(repos / "Works", product, target["product"], env)
    for name in DIRECT:
        checkout(repos / name, product / ("references/Hexalith." + name), inputs["dependencies"][name][1], env)
    directories = snapshot(job, inputs)
    prepared = prepare_config(product, repository=target["repository"])
    return check_config(product, inputs, prepared), directories


def check_config(product, inputs, prepared):
    builds = product / "references/Hexalith.Builds"
    check(prepared.document["buildsTag"] == "v" + inputs["dependencies"]["Builds"][0], "workflow-pin")
    binding = published_builds.binding(prepared)
    version, revision = inputs["dependencies"]["publishedBuilds"]
    check(strict_json(read(product / ".config/dotnet-tools.json"))["tools"] ==
          {"hexalith.builds.module.cli": {"version": version, "commands": ["hexalith-module"],
                                         "rollForward": False}}, "tool-pin")
    catalog = binding["producer"]["catalog"]
    builds_git = expected_state.Git(builds)
    blob = builds_git.run("rev-parse", revision + ":Props/Directory.Packages.props").decode().strip()
    catalog_data = builds_git.run("cat-file", "blob", blob)
    check((blob, digest(catalog_data)) == (catalog["blob"], catalog["sha256"]), "tool-catalog")
    pairs = strict_json(read(product / "tools/source-debug-dependencies.json"))["dependencies"]
    check(pairs == source_pairs(inputs), "source-pairs")
    check(strict_json(read(product / "global.json"))["sdk"]["version"] == inputs["sdk"], "sdk-pin")
    return binding


def source_pairs(inputs):
    return {"references/Hexalith." + name: dict(releaseProperty="Hexalith" + name + "Version",
            releaseVersion=inputs["dependencies"][name][0], sourceRevision=inputs["dependencies"][name][1])
            for name in DIRECT if name != "Builds"}


def producer_metadata(files, package, version, owner, revision, *, reason="package-producer"):
    specs = [data for path, data in files.items() if "/" not in path and path.endswith(".nuspec")]
    check(len(specs) == 1, reason)
    try:
        root = ElementTree.fromstring(specs[0], parser=ElementTree.XMLParser(target=NoDeclarations()))
    except (ElementTree.ParseError, release_state.ReleaseError):
        raise ValueError(reason) from None
    metas = root.findall("{*}metadata")
    check(len(metas) == 1, reason)
    metadata = metas[0]
    ids = metadata.findall("{*}id")
    versions = metadata.findall("{*}version")
    repos = metadata.findall("{*}repository")
    check(len(ids) == 1 and len(versions) == 1 and len(repos) == 1, reason)
    repository = repos[0]
    check(ids[0].text == package and versions[0].text == version
          and repository.get("commit") == revision
          and repository.get("url", "").removesuffix(".git") == "https://github.com/Hexalith/Hexalith." + owner,
          reason)


def audit_path(name):
    return (SDK if name.startswith("sdk-") else PAGES) / name


def check_sentinel(path):
    try:
        sentinel = physical(path / SDK / ".sentinel")
        fd = os.open(sentinel, os.O_RDONLY | os.O_NOFOLLOW)
    except (OSError, ValueError):
        raise ValueError("sdk-advisory") from None
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 <= time.time() - info.st_mtime < 86400,
          "sdk-advisory")
    return info.st_mtime


def cache_inputs(job, cache, inputs, binding):
    """Only import reviewed archive bytes. Never reuse an unpacked user package."""
    version, revision = inputs["dependencies"]["publishedBuilds"]
    publication = binding["publication"]
    check(publication["version"] == version and publication["sourceRevision"] == revision, "published-binding")
    name = "hexalith.builds.module.cli"
    path = cache / ".nuget/packages" / name / version / f"{name}.{version}.nupkg"
    tool = read(path)
    check(digest(tool) == publication["archiveSha256"], "published-archive")
    files = published_builds.members(tool, require_signature=True)
    producer_metadata(files, "Hexalith.Builds.Module.Cli", version, "Builds", revision)
    check(digest(files["tools/net11.0/any/Hexalith.Builds.Tooling.dll"]) == publication["toolingSha256"],
          "tooling-assembly")
    home = job / "home"
    for item in (SDK, PAGES, Path(".nuget/packages"), Path("feed")):
        (home / item).mkdir(parents=True)
    for name, checksum in inputs["audit"].items():
        relative = audit_path(name)
        data = read(cache / relative)
        check(digest(data) == checksum, "advisory")
        (home / relative).write_bytes(data)
    mtime = check_sentinel(cache)
    sentinel_dest = home / SDK / ".sentinel"
    fd = os.open(sentinel_dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    os.utime(sentinel_dest, (mtime, mtime))
    producers = {"Hexalith.EventStore.Contracts": "EventStore",
                 "Hexalith.PolymorphicSerializations": "PolymorphicSerializations",
                 "Hexalith.PolymorphicSerializations.CodeGenerators": "PolymorphicSerializations"}
    for key, checksum in inputs["packages"].items():
        name, version = key.lower().split("/")
        filename = f"{name}.{version}.nupkg"
        data = read(cache / ".nuget/packages" / name / version / filename)
        check(digest(data) == checksum, "cached-package")
        package = key.split("/")[0]
        if package in producers:
            owner = producers.pop(package)
            release, source = inputs["dependencies"][owner]
            check(release == version, "producer-version")
            revision = source if owner == "EventStore" else inputs["serializerProducer"]
            producer_metadata(published_builds.members(data, require_signature=True),
                              package, version, owner, revision)
        (home / "feed" / filename).write_bytes(data)
    check(not producers, "missing-producer")


def restore_cache(job, *, empty):
    path = job / RESTORE_CACHE
    inode = identity(path)
    check(not empty or not any(path.iterdir()), "reused-cache")
    return inode


def verify_cache(job, inputs):
    home = job / "home"
    check({path.name: digest(read(path)) for path in (home / "feed").iterdir()} ==
          {key.lower().replace("/", ".") + ".nupkg": value for key, value in inputs["packages"].items()},
          "staged-feed")
    check_sentinel(home)
    for item, checksum in inputs["audit"].items():
        check(digest(read(home / audit_path(item))) == checksum, "staged-advisory")


@dataclass(frozen=True)
class Evidence:
    report: bytes
    ledger: bytes
    archives: dict[str, bytes]


@dataclass(frozen=True)
class Receipt:
    attempt: str
    report: str
    ledger: str


def receive(receipt, evidence):
    """The recipient keeps the expected receipt separately from untrusted bytes."""
    check(digest(evidence.report) == receipt.report and digest(evidence.ledger) == receipt.ledger, "stale-evidence")
    report = strict_json(evidence.report)
    check(report["attempt"] == receipt.attempt and report["ledger"] == receipt.ledger
          and report["qualifying"] is False and report["publication"] == "withheld", "attempt")
    hashes = {name: digest(data) for name, data in evidence.archives.items()}
    check(report["archives"] == hashes and evidence.ledger ==
          "".join(f"{hashes[name]}  {name}\n" for name in sorted(hashes)).encode(), "archive-transport")
    return report


def collect(job, inputs, attempt, coordinator, action_checksum):
    """Validate the actual output against the pre-build request, independently of the action."""
    request = inputs["request"]
    target = request["target"]
    root = job / "works-packages"
    for relative, checksum in inputs["restoreAudit"].items():
        check(digest(read(root / "restore" / relative)) == checksum, "active-advisory")
    version = inputs["fixtureVersion"]
    names = {f"{package}.{version}.{suffix}" for package in PACKAGES for suffix in ("nupkg", "snupkg")}
    folder = root / "packages"
    check({path.name for path in physical(folder).iterdir()} == names | {"release-artifacts.sha256"}, "archive-set")
    archives = {name: read(folder / name) for name in names}
    archive_hashes = {name: digest(data) for name, data in archives.items()}
    ledger = read(folder / "release-artifacts.sha256")
    raw = read(root / "report.json")
    check(action_checksum == digest(raw), "package-report")
    results = strict_json(read(root / "tests.json"))["results"]
    rows = results["tests"]
    case_ids = sorted(row["extra"]["id"] for row in rows)
    check(len(set(case_ids)) == len(rows) and all(SHA256_RE.fullmatch(item) for item in case_ids), "test-identities")
    counts = dict(tests=len(rows), passed=len(rows), skipped=0, failed=0, pending=0, other=0)
    check(encode({key: results["summary"][key] for key in counts}) == encode(counts), "test-summary")
    labels = sorted(row["name"] for row in rows)
    tests = dict(passed=len(labels), skipped=0, sha256=digest("\n".join(labels).encode()))
    check(encode(tests) == encode(request["tests"]) and all(row["status"] == "passed" for row in rows),
          "test-inventory")
    release_projects = {entry["id"]: entry["project"]
                        for entry in strict_json(read(job / "product/tools/release-packages.json"))["packages"]}
    consumers = {}
    for package in PACKAGES:
        nupkg_name = f"{package}.{version}.nupkg"
        snupkg_name = f"{package}.{version}.snupkg"
        dll = f"{package}.dll"
        pdb = f"{package}.pdb"
        project_rel = Path(release_projects[package])
        check(not project_rel.is_absolute(), "archive-body")
        built_dir = physical((root / "product" / project_rel).parent / "bin/Release/net11.0")
        check(built_dir.is_relative_to(root / "product"), "archive-body")
        nupkg_files = published_builds.members(archives[nupkg_name])
        producer_metadata(nupkg_files, package, version, "Works", target["product"], reason="archive-provenance")
        binary = nupkg_files["lib/net11.0/" + dll]
        check(binary == read(built_dir / dll), "archive-body")
        snupkg_files = published_builds.members(archives[snupkg_name])
        producer_metadata(snupkg_files, package, version, "Works", target["product"], reason="archive-provenance")
        symbols = snupkg_files["lib/net11.0/" + pdb]
        check(bool(symbols) and symbols == read(built_dir / pdb), "archive-body")
        directory = root / "consumers" / package
        path = directory / "bin/Release/net11.0"
        check(read(path / dll) == binary, "consumer-body")
        check(read(directory / "cache" / package.lower() / version / nupkg_name.lower()) == archives[nupkg_name],
              "consumer-package")
        consumers[package] = dict(identity=f"{package}|{version}+" + target["product"], dll=digest(binary),
                                  probe=digest(read(path / "PackageConsumer.dll")),
                                  assets=digest(read(directory / "obj/project.assets.json")))
    for relative, expected_graph in inputs["graphs"].items():
        assets = strict_json(read(root / relative))
        libraries = assets["libraries"]
        packages = {key: value for key, value in libraries.items() if value["type"] == "package"}
        if relative.startswith("consumers/"):
            consumer_pkg = Path(relative).parts[1]
            check(len(packages) == len(libraries) and f"{consumer_pkg}/{version}" in packages, "package-graph")
        else:
            check(all(value["type"] == "project" and key.startswith("Hexalith.Works.")
                      for key, value in libraries.items() if key not in packages), "package-graph")
        cache = (root / relative).parents[1] / "cache" if relative.startswith("consumers/") else (job / RESTORE_CACHE)
        check(physical(cache) == cache and list(map(Path, assets["packageFolders"])) == [cache], "package-cache")
        external = []
        for key in packages:
            pkg_name, pkg_version = key.split("/")
            filename = f"{pkg_name}.{pkg_version}.nupkg"
            pkg_path = cache / pkg_name.lower() / pkg_version / filename.lower()
            if key.startswith("Hexalith.Works."):
                checksum = archive_hashes[filename]
            else:
                checksum = inputs["packages"][key]
                external.append(key)
            check(digest(read(pkg_path)) == checksum, "restored-archive")
        check(digest("\n".join(sorted(external)).encode()) == expected_graph, "package-graph")
        if UNIT in relative:
            graph = sorted(f"{key} {row['sha512']}" for key, row in packages.items())
            check(digest("\n".join(graph).encode()) == inputs["unitGraph"], "unit-graph")
    expected = dict(scope="works-package-inputs", qualifying=False, publication="withheld",
                    request=digest(encode(request)), inputs=digest(encode(inputs)), attempt=attempt,
                    coordinator=coordinator, product=target["product"], tree=target["tree"], version=version,
                    dependencies=inputs["dependencies"], sourcePairs=source_pairs(inputs), tests=tests,
                    testIds=digest(encode(case_ids)), serializerProducer=inputs["serializerProducer"],
                    sdk=inputs["sdk"],
                    graphs=inputs["graphs"], audit=inputs["audit"], restoreAudit=inputs["restoreAudit"],
                    consumers=list(PACKAGES), consumerProofs=consumers, ledger=digest(ledger),
                    archives=archive_hashes)
    check(raw == encode(expected), "package-report")
    receipt = Receipt(attempt, digest(raw), digest(ledger))
    evidence = Evidence(raw, ledger, MappingProxyType(archives))
    receive(receipt, evidence)
    return receipt, evidence


def action_files(coordinator, inputs, reader):
    revision = git(physical(coordinator), "rev-parse", "HEAD")
    action = read(coordinator / ".github/actions/package-inputs/action.yml")
    script_status = expected_state.Git(coordinator).run(
        "status", "--porcelain", "--untracked-files=all", "--ignored", "--", "scripts").decode()
    dirty_scripts = {line[3:] for line in script_status.splitlines() if line}
    check(git(coordinator, "rev-parse", "--show-toplevel") == str(coordinator)
          and revision != inputs["request"]["target"]["product"]
          and dirty_scripts <= ALLOWED_COORDINATOR_SCRIPTS
          and digest(action) == inputs["request"]["target"]["proposal"]["action"]
          and digest(read(coordinator / "scripts/verify-package-inputs.py")) == reader.verifier_digest
          and digest(encode(strict_json(read(coordinator / "scripts/tests/works-package-inputs.json"))))
          == reader.inputs_digest, "coordinator")
    return revision, action, identity(coordinator)


def composite_step(parse, action):
    """Validate pinned composite action schema before execution."""
    try:
        document = parse(action)
    except Exception:
        raise ValueError("composite") from None
    check(isinstance(document, dict) and isinstance(document.get("runs"), dict), "composite")
    runs = document["runs"]
    steps = runs.get("steps")
    check(runs.get("using") == "composite" and isinstance(steps, list) and len(steps) == 1, "composite")
    step = steps[0]
    check(isinstance(step, dict) and set(step) == {"name", "shell", "run"}
          and step["shell"] == "bash" and isinstance(step["run"], str) and bool(step["run"].strip()), "composite")
    return step["run"]


def execute(coordinator, step, env, *, timeout=600, max_output=4 * 1024 * 1024):
    """Run the composite inside a per-attempt private PID namespace with bounded time and output."""
    prefix = ["unshare", "--pid", "--fork", "--kill-child=KILL", "--mount-proc"]
    if os.geteuid() != 0:
        prefix = ["unshare", "--user", "--map-root-user", "--pid", "--fork", "--kill-child=KILL", "--mount-proc"]
    deadline = time.monotonic() + timeout
    process = subprocess.Popen([*prefix, "bash", "-eu", "-o", "pipefail", "-c", step],
                               cwd=coordinator, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return _collect_result(process, deadline, max_output)


def _collect_result(process, deadline, max_output):
    """Bound the running child's lifetime and streams, then verify its completion marker."""
    stdout = bytearray()
    stderr = bytearray()
    try:
        os.set_blocking(process.stdout.fileno(), False)
        os.set_blocking(process.stderr.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, stdout)
            selector.register(process.stderr, selectors.EVENT_READ, stderr)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("action-refused timeout")
                for key, _ in selector.select(min(remaining, 0.1)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    key.data.extend(chunk)
                    if len(stdout) + len(stderr) > max_output:
                        raise ValueError("action-refused output-limit")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("action-refused timeout")
        try:
            code = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise ValueError("action-refused timeout") from None
    finally:
        try:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
        finally:
            process.stdout.close()
            process.stderr.close()
    if code != 0:
        err_lines = stderr.splitlines()
        reason = err_lines[-1].decode(errors="replace").removeprefix("ValueError: ").strip() if err_lines else ""
        raise ValueError("action-refused " + (reason if reason in ACTION_REFUSAL_CODES else "process"))
    markers = [match.group(1).decode("ascii")
               for line in stdout.splitlines() if (match := MARKER_RE.fullmatch(line))]
    check(len(markers) == 1, "action-refused marker")
    return markers[0]


def check_sdk(job, inputs, env):
    sdk = subprocess.check_output(["dotnet", "--version"], env=env, cwd=job / "product", text=True, timeout=60)
    check(sdk.strip() == inputs["sdk"], "sdk-version")


class Attempts:
    """One local issuance stream. Reissue invalidates even a completed, unconsumed receipt."""
    def __init__(self):
        self._lock = threading.Lock()
        self.current = self.receipt = self._artifact = self._owner = self._reader = None
        self._issued = set()

    def begin(self):
        from uuid import uuid4
        with self._lock:
            self.current = str(uuid4())
            self.receipt = self._artifact = self._owner = self._reader = None
            return self.current

    def reserve(self, attempt, issued, reader):
        # A local UUID does not confer permission to run the same job twice.
        # Keep the tombstone even on cancellation, supersession or cleanup failure.
        key = issued["run"], issued["attempt"]
        with self._lock:
            check(reader.attempts is self, "issuance-stream")
            check(self.current == attempt and key not in self._issued, "repeated-issuance")
            self._issued.add(key)
            self._reader = reader

    def complete(self, receipt, artifact=None):
        with self._lock:
            check(self.current == receipt.attempt and self.receipt is None, "superseded")
            self.receipt, self._artifact = receipt, artifact

    def consume(self, evidence):
        with self._lock:
            receipt = self.receipt
            check(receipt is not None and receipt.attempt == self.current, "stale-evidence")
            self.receipt = self.current = self._artifact = None
            return receive(receipt, evidence)

    def claim(self, owner, artifact, reader):
        """Exchange the original sealed receipt for one in-process release attempt."""
        with self._lock:
            check(self.receipt is not None and artifact is self._artifact and reader is self._reader
                  and self.current == artifact.receipt.attempt and self.receipt == artifact.receipt,
                  "stale-evidence")
            self.receipt = self.current = self._artifact = None
            self._owner = owner

    def owned(self, owner):
        with self._lock:
            check(self._owner is owner, "superseded")

    def record(self, owner, sink, value, *, final=False):
        # Reissue cannot intervene between the check and either recording sink.
        with self._lock:
            check(self._owner is owner, "superseded")
            if final:
                self._owner = None
            return sink(value)
