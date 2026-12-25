#!/usr/bin/env python3
"""Authenticate, publish and finalize the original release artifact; stdlib only."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from oci_archive import inspect_archive
from oci_publish import Registry, publish as publish_oci
from release_draft import (DIGEST, MAX_ARCHIVE, MAX_JSON, DraftApi, artifact_inventory,
                           artifact_metadata, bounded, limited_read, match_release_trailers, release_body,
                           package_identity, strict_json, workflows_match)
from release_outcome import outcome_document, validate_outcome, write_document
from release_state import Git, ReleaseError, SHA, STABLE, is_works, outputs
import package_publication as publication
import memories_release as memories


class PublishApi(DraftApi):
    def upload_publication(self, identity, data, *, name=publication.ASSET_NAME, content_type="application/json"):
        """Upload once; an existing/conflicting asset is never deleted or replaced."""
        deadline = self.clock() + 120
        def request():
            path = f"/repos/{self.repository}/releases/{identity}/assets?name={name}"
            url = self._url(path, deadline)
            if self.base_url == "https://api.github.com":
                url = "https://uploads.github.com" + path
            headers = {"Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json",
                       "Content-Type": content_type, "X-GitHub-Api-Version": "2022-11-28"}
            try:
                with self.opener.open(urllib.request.Request(url, method="POST", data=data, headers=headers), timeout=60) as response:
                    if response.status != 201:
                        raise ReleaseError("GitHub publication asset upload did not return HTTP 201")
                    return strict_json(limited_read(response, MAX_JSON))
            except urllib.error.HTTPError as error:
                with error:
                    raise ReleaseError(f"GitHub publication asset upload returned HTTP {error.code}") from error
            except (OSError, http.client.HTTPException) as error:
                raise ReleaseError("GitHub publication asset upload transport failed") from error
        return bounded(request, deadline=deadline, clock=self.clock)

    def publication_bytes(self, identity, *, limit=publication.MAX_DOCUMENT):
        """Read actual asset bytes, keeping credentials off download redirects."""
        deadline = self.clock() + 120
        def request():
            url = self._url(f"/repos/{self.repository}/releases/assets/{identity}", deadline)
            headers = {"Authorization": "Bearer " + self.token, "Accept": "application/octet-stream",
                       "X-GitHub-Api-Version": "2022-11-28"}
            try:
                with self.opener.open(urllib.request.Request(url, headers=headers), timeout=60) as response:
                    if response.status != 200:
                        raise ReleaseError("GitHub publication asset read did not return HTTP 200")
                    return limited_read(response, limit)
            except urllib.error.HTTPError as error:
                with error:
                    if error.code != 302:
                        raise ReleaseError(f"GitHub publication asset read returned HTTP {error.code}") from error
                    location = error.headers.get("Location", "")
            except (OSError, http.client.HTTPException) as error:
                raise ReleaseError("GitHub publication asset transport failed") from error
            parsed = urllib.parse.urlsplit(location)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                raise ReleaseError("publication asset redirect must use uncredentialed HTTPS")
            try:
                # A fresh opener has no credentials and refuses a second redirect.
                from release_state import NoRedirect
                with urllib.request.build_opener(NoRedirect()).open(location, timeout=60) as response:
                    if response.status != 200:
                        raise ReleaseError("publication asset download did not return HTTP 200")
                    return limited_read(response, limit)
            except urllib.error.HTTPError as error:
                with error:
                    raise ReleaseError(f"publication asset download returned HTTP {error.code}") from error
            except (OSError, http.client.HTTPException) as error:
                raise ReleaseError("publication asset download transport failed") from error
        return bounded(request, deadline=deadline, clock=self.clock)

    def publish_draft(self, identity, document):
        deadline = self.clock() + 120
        def request():
            url = self._url(f"/repos/{self.repository}/releases/{identity}", deadline)
            request = urllib.request.Request(url, method="PATCH", data=json.dumps(document).encode(),
                headers={"Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json",
                         "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"})
            try:
                with self.opener.open(request, timeout=60) as response:
                    if response.status != 200:
                        raise ReleaseError("GitHub publication did not return HTTP 200")
                    return strict_json(limited_read(response, MAX_JSON))
            except urllib.error.HTTPError as error:
                with error:
                    raise ReleaseError(f"GitHub draft publication returned HTTP {error.code}") from error
            except (OSError, http.client.HTTPException) as error:
                raise ReleaseError("GitHub draft publication transport failed") from error
        return bounded(request, deadline=deadline, clock=self.clock)


def positive(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
        raise ReleaseError("release ID must be a positive decimal integer")
    return int(value)


def handoff(environment):
    if is_works(environment.get("GITHUB_REPOSITORY", "")):
        raise ReleaseError("Works release withheld")
    values = {name: environment.get("RELEASE_" + name.upper().replace("-", "_"), "") for name in
              ("publish", "sha", "version", "last-tag", "draft-id", "artifact-id", "artifact-digest", "artifact-run")}
    if (values["publish"] != "true" or not SHA.fullmatch(values["sha"])
            or not STABLE.fullmatch("v" + values["version"]) or not DIGEST.fullmatch(values["artifact-digest"])
            or (values["last-tag"] and not STABLE.fullmatch(values["last-tag"]))):
        raise ReleaseError("invalid authorized release handoff")
    for name in ("draft-id", "artifact-id", "artifact-run"):
        positive(values[name])
    return values


def validate_source(git, values):
    sha, last = values["sha"], values["last-tag"]
    if git.run("cat-file", "-t", sha).stdout.strip() != b"commit" or not git.ancestor(sha, "refs/heads/main"):
        raise ReleaseError("release source is not a commit ancestor of main")
    if last:
        base = git.run("rev-parse", "--verify", "refs/tags/" + last + "^{commit}").stdout.decode().strip()
        if not SHA.fullmatch(base) or not git.ancestor(base, sha):
            raise ReleaseError("captured last tag is not an ancestor of the built commit")
        if tuple(map(int, values["version"].split("."))) <= tuple(map(int, last[1:].split("."))):
            raise ReleaseError("release version is not above its captured last tag")
    elif values["version"] != "1.0.0":
        raise ReleaseError("a tagless release must have version 1.0.0")


def validate_release(document, values, *, draft, body=None):
    if (not isinstance(document, dict) or type(document.get("id")) is not int
            or document["id"] != positive(values["draft-id"])
            or not isinstance(document.get("author"), dict) or document["author"].get("login") != "github-actions[bot]"
            or document.get("draft") is not draft or document.get("prerelease") is not False
            or document.get("tag_name") != "v" + values["version"]
            or document.get("target_commitish") != values["sha"] or not isinstance(document.get("body"), str)):
        raise ReleaseError("live release identity/state mismatch")
    actual = document["body"]
    expected = release_body("", sha=values["sha"], run_id=positive(values["artifact-run"]),
        artifact_id=positive(values["artifact-id"]), digest=values["artifact-digest"], inventory=values["inventory"],
        pair=values if values.get("companion-id") else None)
    match_release_trailers(actual, expected)
    if body is not None and body != actual:
        raise ReleaseError("draft changed during publication")


def version_tag(api, values, *, required=False, create_only=False):
    """Only an explicit empty successful matching-refs response establishes absence."""
    tag = "v" + values["version"]
    ref = "refs/tags/" + tag
    refs = api.get(f"/repos/{api.repository}/git/matching-refs/tags/{tag}", deadline=api.clock() + 120)
    if not isinstance(refs, list) or any(not isinstance(item, dict) or not isinstance(item.get("ref"), str) for item in refs):
        raise ReleaseError("invalid live Git tag response")
    matches = [item for item in refs if item["ref"] == ref]
    if not matches and not required:
        return
    if create_only:
        raise ReleaseError("Works release tag already exists")
    message = "tag " + tag + " does not point at the built commit"
    if len(matches) != 1:
        raise ReleaseError(message)
    target = matches[0].get("object")
    seen = set()
    for _ in range(16):
        if not isinstance(target, dict) or not SHA.fullmatch(str(target.get("sha", ""))):
            raise ReleaseError(message)
        if target.get("type") == "commit":
            if target["sha"] != values["sha"]:
                raise ReleaseError(message)
            return
        if target.get("type") != "tag" or target["sha"] in seen:
            raise ReleaseError(message)
        seen.add(target["sha"])
        response = api.get(f"/repos/{api.repository}/git/tags/{target['sha']}", deadline=api.clock() + 120)
        if not isinstance(response, dict) or response.get("sha") != target["sha"]:
            raise ReleaseError(message)
        target = response.get("object")
    raise ReleaseError(message)


def caller_workflow_path(repository, workflow_ref):
    """Authenticate the current caller's main-branch workflow identity."""
    prefix = repository + "/"
    if (not workflow_ref.startswith(prefix) or not workflow_ref.endswith("@refs/heads/main")
            or not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", workflow_ref[len(prefix):].split("@")[0])):
        raise ReleaseError("publisher must be dispatched from a caller workflow on main")
    return workflow_ref[len(prefix):].split("@")[0]


def producer_identity(run, values, path):
    """Separate a well-formed identity mismatch from malformed service data."""
    if (not isinstance(run, dict) or type(run.get("id")) is not int or run["id"] < 1
            or any(not isinstance(run.get(key), str) or not run[key]
                   for key in ("path", "event", "head_branch", "head_sha"))
            or SHA.fullmatch(run["head_sha"]) is None):
        raise ReleaseError("original producer run metadata is malformed")
    return (run["id"] == positive(values["artifact-run"]) and run["path"] == path
            and run["event"] == "workflow_dispatch" and run["head_branch"] == "main"
            and run["head_sha"] == values["sha"])


def producer(api, values, workflow_ref):
    path = caller_workflow_path(api.repository, workflow_ref)
    run = api.get(f"/repos/{api.repository}/actions/runs/{values['artifact-run']}", deadline=api.clock() + 120)
    if not producer_identity(run, values, path):
        raise ReleaseError("original producer run/caller workflow/source identity mismatch")


def authenticate(git, api, values, directory, workflow_ref, *, registry=Registry, authenticated=lambda _values: None,
                 environment=os.environ, works=None):
    if works is not None:
        from works_release import Create, require_create, require, encode
        with Create.step(works, "authenticate", "publish"):
            require_create(works, git, api)
            require(directory is None and encode(values) == works.outputs
                    and workflow_ref == api.repository + "/.github/workflows/release.yml@refs/heads/main")
            validate_source(git, values)
            works._refresh()
            checked = dict(values, inventory={"packages": works.request["packages"], "containers": []})
            validate_release(strict_json(works.draft), checked, draft=True)
            return values.copy()
    if is_works(api.repository):
        raise ReleaseError("Works release withheld")
    validate_source(git, values)
    files, policies, package_paths = {}, {}, {}
    has_companion = any(values.get(key) for key in
                        ("artifact-attempt", "companion-id", "companion-digest", "receipt-id", "receipt-digest"))
    is_memories = api.repository == memories.REPOSITORY and has_companion
    recovery = is_memories and bool(values.get("receipt-id"))
    if is_memories:
        if not recovery and values["sha"] != environment.get("GITHUB_SHA"):
            raise ReleaseError("Memories publication source differs from the current dispatch")
        expected = memories.RECOVERY_WORKFLOW if recovery else memories.PRODUCTION_WORKFLOW
        if caller_workflow_path(api.repository, workflow_ref) != expected or environment.get("RELEASE_SWITCH") != "true":
            raise ReleaseError("Memories publication requires the enabled, scoped production caller")
        values["inventory"] = memories.verify_pair(git, api, values, workflow=memories.PRODUCTION_WORKFLOW,
            run_id=environment.get("GITHUB_RUN_ID", ""), run_attempt=environment.get("GITHUB_RUN_ATTEMPT", ""),
            receipt=receipt_input(values), files=files,
            package_paths=package_paths, package_policies=policies)
        memories.prove_current_source(api, environment.get("GITHUB_SHA", ""),
                                     original_sha=values["sha"] if recovery else "")
        memories.production_protection(api)
    else:
        if any(values.get(key) for key in ("artifact-attempt", "companion-id", "companion-digest", "receipt-id", "receipt-digest")):
            raise ReleaseError("Memories companion contract is repository-scoped")
        producer(api, values, workflow_ref)
        metadata = api.get(f"/repos/{api.repository}/actions/artifacts/{values['artifact-id']}", deadline=api.clock() + 120)
        artifact_metadata(metadata, artifact_id=positive(values["artifact-id"]), run_id=positive(values["artifact-run"]),
                          digest=values["artifact-digest"], sha=values["sha"])
        payload = api.artifact_bytes(positive(values["artifact-id"]))
        values["inventory"] = artifact_inventory(payload, sha=values["sha"], version=values["version"],
            digest=values["artifact-digest"], repository=api.repository, files=files, package_policies=policies, package_paths=package_paths)
    if policies:
        values["package-policies"] = policies
    else:
        values.pop("package-policies", None)
    values["repository"] = api.repository
    values["package-payloads"] = {
        identity: publication.payload_map(files[path]) for identity, path in package_paths.items()
    }
    live = api.get(f"/repos/{api.repository}/releases/{values['draft-id']}", deadline=api.clock() + 120)
    validate_release(live, values, draft=True)
    values["body"] = live["body"]
    version_tag(api, values)
    if is_memories:
        deployment_asset(api, values, files[memories.DEPLOYMENT])
    if is_memories and not recovery:
        memories.destination_preflight(api, values, username=environment.get("REGISTRY_USERNAME", ""),
                                       password=environment.get("REGISTRY_PASSWORD", ""))
    values["packages"], values["containers"] = [], []
    for name, data in files.items():
        destination = directory / name
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(data)
        if name.startswith("packages/"):
            values["packages"].append(name)
        elif name.startswith("containers/"):
            # Production handoff is uncompressed; gzip is only a build intermediate.
            try:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:"):
                    pass
            except tarfile.TarError as error:
                raise ReleaseError("release OCI archive must be an uncompressed tar") from error
            from oci_archive import archive_files, document
            container_name = document(archive_files(io.BytesIO(data))["index.json"])["manifests"][0]["annotations"]["org.opencontainers.image.ref.name"]
            container_name = container_name.removesuffix(":" + values["version"])
            graph = inspect_archive(io.BytesIO(data), revision=values["sha"], version=values["version"],
                                    repository=api.repository, name=container_name)
            values["containers"].append({"name": container_name, "path": name, "graph": graph})
    # Preflight every root before the first NuGet or registry publication write.
    for item in values["containers"]:
        registry(item["name"], os.environ.get("REGISTRY_USERNAME", ""), os.environ.get("REGISTRY_PASSWORD", "")).preflight(
            values["version"], item["graph"])
    if recovery:
        memories.recovery_package_preflight(api, values, publication)
    authenticated(values)
    return values


def push_packages(directory, values, key, *, run=subprocess.run, works=None):
    if works is not None:
        from works_release import Create, require_create, require, encode
        from types import MappingProxyType
        with Create.step(works, "publish", "recorded"):
            require_create(works, works.git, works.api)
            require(directory is None and not key and encode(values) == works.outputs)
            works._refresh()
            # Only original in-memory bytes can reach this sink. No path,
            # SDK subprocess, real permission or retry is available.
            archives = {name.removeprefix("packages/"): data for name, data in works.files.items()}
            require(archives == works.artifact.evidence.archives)
            works.attempts.record(works, works.recorder.publish, MappingProxyType(archives), final=True)
            return
    if is_works(values.get("repository")):
        raise ReleaseError("Works release withheld")
    if values["packages"] and (not key or key.isspace()):
        raise ReleaseError("NuGet login returned an empty temporary key")
    empty = directory / "empty"
    empty.mkdir(exist_ok=True)
    environment = {name: value for name, value in os.environ.items() if name in {"PATH", "LANG", "TMPDIR"}}
    environment.update(HOME=str(empty), DOTNET_CLI_HOME=str(empty), DOTNET_NOLOGO="true",
                       DOTNET_SKIP_FIRST_TIME_EXPERIENCE="true", DOTNET_CLI_TELEMETRY_OPTOUT="true")
    for name in values["packages"]:
        try:
            result = run(["dotnet", "nuget", "push", str(directory / name), "--source",
                          "https://api.nuget.org/v3/index.json", "--skip-duplicate", "--api-key", key],
                         cwd=empty, env=environment, capture_output=True, check=False, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ReleaseError("NuGet publication execution failed or timed out") from error
        if result.returncode:
            raise ReleaseError("NuGet publication failed")
        # Emit only fixed, recognized statuses; command output can contain credentials.
        output = result.stdout or b""
        if b"already exists" in output:
            print("NuGet package version already exists; skipped duplicate", flush=True)
        elif b"Your package was pushed" in output:
            print("NuGet package version published", flush=True)
        else:
            print("NuGet package push completed", flush=True)


def verify_packages(values, *, open_url=urllib.request.urlopen, clock=time.monotonic, sleep=time.sleep,
                    attempts=180, interval=10, run=None):
    """Verify the authenticated package inventory on nuget.org before finalization.

    Duplicate pushes are successful only when the indexed package has the
    original artifact's ID, version and source commit. Missing/indexing-delayed
    packages get bounded retries; a conflicting package fails immediately.
    Feed reads never receive the temporary push key or GitHub credentials.
    """
    if type(attempts) is not int or attempts < 1 or interval < 0:
        raise ReleaseError("invalid NuGet verification retry bounds")
    values.pop("package-publication", None)
    pending = set(values["inventory"]["packages"])
    if set(values["package-payloads"]) != pending:
        raise ReleaseError("original package payload inventory mismatch")
    records = []
    deadline = clock() + 1800

    def verify_one(package_id):
        name, version = package_id.lower(), values["version"]
        url = f"https://api.nuget.org/v3-flatcontainer/{name}/{version}/{name}.{version}.nupkg"
        def download():
            with open_url(url, timeout=min(30, max(0.001, deadline - clock()))) as response:
                if response.status != 200:
                    raise ReleaseError("NuGet verification did not return HTTP 200")
                return limited_read(response, MAX_ARCHIVE)
        try:
            data = bounded(download, deadline=deadline, clock=clock)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            if status not in (404, 408, 429) and not 500 <= status <= 599:
                raise ReleaseError(f"NuGet verification returned HTTP {status}") from error
            return None
        except (OSError, http.client.HTTPException):
            return None
        package_identity(data, package_id=package_id, version=version, sha=values["sha"])
        if package_id in values.get("package-policies", {}):
            from package_archive import body_inventory, verify_signature
            try:
                if body_inventory(data) != values["package-policies"][package_id]:
                    raise ValueError("public package nonsignature body differs from original artifact")
                verify_signature(data, run=run)
            except ValueError as error:
                raise ReleaseError(str(error)) from error
        try:
            return publication.record(package_id, data, values["package-payloads"][package_id])
        except publication.PublicationError as error:
            raise ReleaseError(str(error)) from error

    # Only public reads and independent validations overlap. Keep the retry
    # budget, inventory and publication decision in the coordinating thread.
    with ThreadPoolExecutor(max_workers=4) as readers:
        for attempt in range(attempts):
            names = sorted(pending)
            for package_id, record in zip(names, readers.map(verify_one, names), strict=True):
                if record is None:
                    continue
                records.append(record)
                pending.remove(package_id)
                print(f"Verified NuGet package {package_id} {values['version']}", flush=True)
            if not pending:
                values["package-publication"] = publication.validate({"schema": publication.SCHEMA,
                    "repository": values["repository"], "sha": values["sha"], "version": values["version"],
                    "artifactRun": positive(values["artifact-run"]), "artifactId": positive(values["artifact-id"]),
                    "artifactDigest": values["artifact-digest"], "packages": sorted(records, key=lambda item: item["id"])})
                return
            if attempt + 1 < attempts:
                remaining = deadline - clock()
                if remaining <= interval:
                    break
                sleep(interval)
    raise ReleaseError("NuGet publication incomplete: " + ", ".join(sorted(pending)))


def ensure_package_publication(api, values):
    """Authenticate an exact replay or upload and read back the immutable public bytes."""
    try:
        data = publication.serialize(values["package-publication"])
        document = publication.read(data)
    except (KeyError, publication.PublicationError) as error:
        raise ReleaseError("verified package publication is unavailable") from error
    expected = {"repository": api.repository, "sha": values["sha"], "version": values["version"],
                "artifactRun": positive(values["artifact-run"]), "artifactId": positive(values["artifact-id"]),
                "artifactDigest": values["artifact-digest"]}
    if any(document[key] != value for key, value in expected.items()) or [item["id"] for item in document["packages"]] != values["inventory"]["packages"]:
        raise ReleaseError("verified package publication identity/closure mismatch")
    assets = list(api.pages(f"/repos/{api.repository}/releases/{values['draft-id']}/assets?per_page=100",
                           deadline=api.clock() + 120))
    matches = [item for item in assets if item.get("name") == publication.ASSET_NAME]
    if len(matches) > 1:
        raise ReleaseError("duplicate public package publication asset")
    asset = matches[0] if matches else api.upload_publication(positive(values["draft-id"]), data)
    if (not isinstance(asset, dict) or type(asset.get("id")) is not int or asset["id"] < 1
            or asset.get("name") != publication.ASSET_NAME or asset.get("state") != "uploaded"
            or type(asset.get("size")) is not int or asset["size"] != len(data)
            or asset.get("digest") != "sha256:" + hashlib.sha256(data).hexdigest()):
        raise ReleaseError("public package publication asset metadata mismatch")
    observed = api.publication_bytes(asset["id"])
    if observed != data:
        raise ReleaseError("public package publication asset conflict")
    publication.read(observed)
    return {key: asset[key] for key in ("id", "size", "digest")}


def deployment_asset(api, values, data, *, upload=False):
    """Check every existing asset read-only; publish only from the terminal path."""
    memories.verify_deployment(data, values["version"])
    assets = list(api.pages(f"/repos/{api.repository}/releases/{values['draft-id']}/assets?per_page=100",
                            deadline=api.clock() + 120))
    matches = [item for item in assets if item.get("name") == memories.DEPLOYMENT]
    if len(matches) > 1:
        raise ReleaseError("duplicate Memories deployment asset")
    if not matches and not upload:
        return
    asset = matches[0] if matches else api.upload_publication(positive(values["draft-id"]), data,
                          name=memories.DEPLOYMENT, content_type="application/yaml")
    if (not isinstance(asset, dict) or type(asset.get("id")) is not int or asset["id"] < 1
            or asset.get("name") != memories.DEPLOYMENT or asset.get("state") != "uploaded"
            or type(asset.get("size")) is not int or asset["size"] != len(data)
            or asset.get("digest") != memories.digest_of(data)
            or api.publication_bytes(asset["id"], limit=len(data)) != data):
        raise ReleaseError("Memories release deployment asset mismatch")


def rehearse(git, api, values, environment):
    """Use only hosted reads. The caller may separately retain a simulated failure receipt."""
    if (environment.get("RELEASE_PUBLISH") != "false"
            or any(environment.get(key) for key in ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL",
                                                   "NUGET_API_KEY", "REGISTRY_PASSWORD"))
            or environment.get("GITHUB_WORKFLOW_REF") != f"{api.repository}/{memories.REHEARSAL_WORKFLOW}@refs/heads/main"):
        raise ReleaseError("Memories rehearsal requires its non-publishing caller without publish credentials")
    receipt = receipt_input(values)
    run = {"workflow": memories.REHEARSAL_WORKFLOW, "run_id": environment.get("GITHUB_RUN_ID", ""),
           "run_attempt": environment.get("GITHUB_RUN_ATTEMPT", ""), "receipt": receipt}
    if receipt and memories.positive(run["run_id"]) == memories.positive(values["artifact-run"]):
        raise ReleaseError("Memories rehearsal replay requires a separate dispatch")
    inventory = memories.verify_pair(git, api, values, **run)
    if not git.ancestor(values["sha"], "refs/heads/main"):
        raise ReleaseError("Memories rehearsal source is outside current main history")
    if not receipt and values["sha"] != environment.get("GITHUB_SHA"):
        raise ReleaseError("Memories rehearsal source differs from the current dispatch")
    memories.prove_current_source(api, environment.get("GITHUB_SHA", ""),
                                 original_sha=values["sha"] if receipt else "")
    memories.production_protection(api)
    if not receipt:
        memories.destination_preflight(api, {**values, "inventory": inventory},
                                       username=environment.get("REGISTRY_READ_USERNAME", ""),
                                       password=environment.get("REGISTRY_READ_PASSWORD", ""))
    negative = environment.get("RELEASE_REHEARSAL_NEGATIVE", "")
    if negative and (receipt or negative not in {"wrong-run", "wrong-digest", "both"}):
        raise ReleaseError("invalid Memories rehearsal negative control")
    controls = ("wrong-run", "wrong-digest") if negative == "both" else (negative,) if negative else ()
    for control in controls:
        invalid = dict(values)
        if control == "wrong-run":
            invalid["artifact-run"] = str(positive(values["artifact-run"]) + 1)
            expected = "Memories handoff must use this producer run and attempt"
        else:
            invalid["companion-digest"] = "sha256:" + ("0" if values["companion-digest"][7] != "0" else "1") + values["companion-digest"][8:]
            expected = "artifact ID/name/run/digest/source identity mismatch"
        try:
            memories.verify_pair(git, api, invalid, **run)
        except ReleaseError as error:
            if str(error) != expected:
                raise
        else:
            raise ReleaseError("Memories rehearsal negative control did not refuse")
    return {"verified-pair": "true", "refusal": negative, "replayed": str(receipt is not None).lower(),
            "package-count": str(len(inventory["packages"])), "container-count": str(len(inventory["containers"]))}


def pair_input(environment):
    return {key: environment.get("RELEASE_" + key.upper().replace("-", "_"), "") for key in
            ("sha", "version", *memories.PAIR_KEYS, "receipt-id", "receipt-digest")}


def receipt_input(values):
    receipt = (values.get("receipt-id", ""), values.get("receipt-digest", ""))
    if any(receipt):
        positive(receipt[0])
        if not DIGEST.fullmatch(receipt[1]):
            raise ReleaseError("invalid Memories failure receipt input")
        return receipt
    return None


def write_failure_receipt(values, workflow):
    directory = private_directory()
    path = directory / memories.RECEIPT
    path.write_bytes(memories.receipt_bytes(values, workflow))
    outputs({"receipt-path": str(path), "receipt-name": memories.artifact_names(values["artifact-attempt"])[2]})


def finalize_release(git, api, values, *, refresh=workflows_match):
    if is_works(api.repository):
        raise ReleaseError("Works release withheld")
    equal = refresh(git, api.repository, values["sha"])
    validate_source(git, values)
    live = api.get(f"/repos/{api.repository}/releases/{values['draft-id']}", deadline=api.clock() + 120)
    validate_release(live, values, draft=True, body=values["body"])
    version_tag(api, values)
    asset = ensure_package_publication(api, values)
    if not equal:
        document = outcome_document(values["sha"], "failed", values["version"])
        document.update(outcome="ready", draftId=positive(values["draft-id"]), lastTag=values["last-tag"])
        values["ready-asset"] = asset
        return validate_outcome(document)
    response = api.publish_draft(positive(values["draft-id"]), {
        "tag_name": "v" + values["version"], "target_commitish": values["sha"], "draft": False})
    validate_release(response, values, draft=False, body=values["body"])
    version_tag(api, values, required=True)
    document = outcome_document(values["sha"], "published", values["version"])
    document.update(draftId=positive(values["draft-id"]), lastTag=values["last-tag"])
    return validate_outcome(document)


def ready_document(values, outcome, environment):
    """Snapshot the original verified archive and asset for this ready attempt."""
    repository = environment.get("GITHUB_REPOSITORY", "")
    head = environment.get("GITHUB_SHA", "")
    if (is_works(repository) or outcome["outcome"] != "ready" or not repository or values["repository"] != repository
            or not SHA.fullmatch(head)
            or any(values[key] != outcome[key] for key in ("sha", "version"))
            or positive(values["draft-id"]) != outcome["draftId"] or values["last-tag"] != outcome["lastTag"]):
        raise ReleaseError("verified ready state differs from the publication outcome")
    asset = values["ready-asset"]
    if (set(asset) != {"id", "size", "digest"}
            or any(type(asset[key]) is not int or asset[key] < 1 for key in ("id", "size"))
            or asset["size"] > publication.MAX_DOCUMENT or not DIGEST.fullmatch(asset["digest"])):
        raise ReleaseError("verified ready asset identity is missing or malformed")
    return {"schema": "hexalith.release-ready.v1", "repository": repository, "dispatchHead": head,
            "runId": positive(environment.get("GITHUB_RUN_ID")),
            "runAttempt": positive(environment.get("GITHUB_RUN_ATTEMPT")),
            **{key: outcome[key] for key in ("sha", "version", "draftId", "lastTag")},
            "artifactRun": positive(values["artifact-run"]), "artifactId": positive(values["artifact-id"]),
            "artifactDigest": values["artifact-digest"], "packages": values["inventory"]["packages"],
            "containers": values["inventory"]["containers"], "asset": asset}


def private_directory():
    directory = Path(tempfile.mkdtemp(prefix="hexalith-release-publish-"))
    workspace = Path(os.environ.get("GITHUB_WORKSPACE", os.getcwd())).resolve()
    if directory.is_relative_to(workspace):
        directory.rmdir()
        raise ReleaseError("publisher temporary storage must be outside the workspace")
    return directory


def state_owner(directory, info):
    # The private payload spans steps. Keep its ownership independent of
    # state.json, which can be absent or malformed when the finalizer runs.
    identity = [directory.name, info.st_dev, info.st_ino,
                *(os.environ.get(key) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB"))]
    return ".publisher-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def retire_state(directory):
    """Only retire the physical scratch created by this publisher attempt."""
    if (directory.parent != Path(tempfile.gettempdir()) or not directory.name.startswith("hexalith-release-publish-")
            or directory.is_symlink() or not directory.is_dir() or directory.resolve() != directory):
        return
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return
        try:
            marker = os.stat(state_owner(directory, info), dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(marker.st_mode) or marker.st_nlink != 1:
            return
        # A renamed or substituted root must never redirect recursive removal.
        with os.scandir(descriptor) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.name, dir_fd=descriptor)
                else:
                    os.unlink(entry.name, dir_fd=descriptor)
        if os.path.samestat(directory.lstat(), info):
            directory.rmdir()
    finally:
        os.close(descriptor)


def write_state(directory, state):
    descriptor, name = tempfile.mkstemp(prefix=".state-", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
        temporary.replace(directory / "state.json")
    finally:
        temporary.unlink(missing_ok=True)


def publication_values(state, repository):
    values = state["values"]
    if not isinstance(values, dict) or values.get("repository") != repository:
        raise ReleaseError("release repository mismatch")
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "publish", "ready", "outcome", "rehearse"))
    args = parser.parse_args()
    directory = None
    try:
        if sys.version_info < (3, 12):
            raise ReleaseError("Python 3.12 or later is required")
        # A retry can carry state prepared by an earlier release revision.
        repository = os.environ.get("GITHUB_REPOSITORY", "")
        if args.phase != "outcome" and is_works(repository):
            raise ReleaseError("Works release withheld")
        if args.phase == "rehearse":
            if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or os.environ.get("GITHUB_REF") != "refs/heads/main":
                raise ReleaseError("Memories rehearsal requires workflow_dispatch on main")
            api = DraftApi(os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", ""),
                           os.environ.get("GITHUB_API_URL", "https://api.github.com"))
            memories.require_memories(api.repository)
            values = pair_input(os.environ)
            with tempfile.TemporaryDirectory(prefix="hexalith-memories-rehearsal-") as temporary:
                git = Git.fetch(temporary, api.repository)
                result = rehearse(git, api, values, os.environ)
            if os.environ.get("RELEASE_RETAIN_FAILURE_RECEIPT") == "true":
                if result["replayed"] == "true":
                    raise ReleaseError("only an original positive rehearsal can retain its failure receipt")
                write_failure_receipt(values, memories.REHEARSAL_WORKFLOW)
            outputs(result)
        elif args.phase == "prepare":
            directory = private_directory()
            (directory / state_owner(directory, directory.stat())).touch(mode=0o600, exist_ok=False)
            outputs({"state": str(directory)})
            state = {"document": outcome_document(os.environ.get("GITHUB_SHA", ""), "failed")}
            write_state(directory, state)
            if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or os.environ.get("GITHUB_REF") != "refs/heads/main":
                raise ReleaseError("publisher must run from workflow_dispatch on main")
            values = handoff(os.environ)
            api = PublishApi(os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", ""),
                             os.environ.get("GITHUB_API_URL", "https://api.github.com"))
            has_companion = any(os.environ.get("RELEASE_" + key) for key in
                                ("ARTIFACT_ATTEMPT", "COMPANION_ID", "COMPANION_DIGEST", "RECEIPT_ID", "RECEIPT_DIGEST"))
            if has_companion:
                if api.repository != memories.REPOSITORY:
                    raise ReleaseError("Memories companion contract is repository-scoped")
                values.update(pair_input(os.environ))
                memories.identity(values)
                receipt_input(values)
            (directory / "git").mkdir()
            git = Git.fetch(directory / "git", api.repository)
            def authenticated(identity):
                state["document"] = outcome_document(identity["sha"], "failed", identity["version"])
                if api.repository == memories.REPOSITORY and identity.get("companion-id") and not identity.get("receipt-id"):
                    state["failure-receipt"] = memories.identity(identity)
                write_state(directory, state)
            authenticate(git, api, values, directory, os.environ.get("GITHUB_WORKFLOW_REF", ""), authenticated=authenticated)
            state.update(values=values, document=outcome_document(values["sha"], "failed", values["version"]))
            write_state(directory, state)
            outputs({"packages": str(bool(values["packages"])).lower()})
        elif args.phase == "publish":
            directory = Path(os.environ["RELEASE_STATE"])
            state = strict_json((directory / "state.json").read_bytes())
            api = PublishApi(os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", ""),
                             os.environ.get("GITHUB_API_URL", "https://api.github.com"))
            values = publication_values(state, api.repository)
            if values.get("companion-id"):
                memories.prove_current_source(api, os.environ.get("GITHUB_SHA", ""))
                memories.production_protection(api)
            push_packages(directory, values, os.environ.get("NUGET_API_KEY", ""))
            verify_packages(values)
            for item in values["containers"]:
                publish_oci(directory / item["path"], item["name"], values["version"], item["graph"],
                            os.environ.get("REGISTRY_USERNAME", ""), os.environ.get("REGISTRY_PASSWORD", ""))
            if values.get("companion-id"):
                deployment_asset(api, values, (directory / memories.DEPLOYMENT).read_bytes(), upload=True)
            state["document"] = finalize_release(Git(directory / "git"), api, values)
            write_state(directory, state)
        elif args.phase == "ready":
            directory = Path(os.environ["RELEASE_STATE"])
            state = strict_json((directory / "state.json").read_bytes())
            document = validate_outcome(state["document"])
            values = publication_values(state, repository)
            if document["outcome"] == "ready":
                proof = ready_document(values, document, os.environ)
                ready_directory = directory / "ready-proof"
                ready_directory.mkdir()
                path = ready_directory / "ready.json"
                path.write_text(json.dumps(proof, ensure_ascii=True, sort_keys=True) + "\n", encoding="utf-8")
                outputs({"ready-path": str(path), "ready-name": f"hexalith-release-ready-{proof['runAttempt']}"})
        else:
            try:
                state_path = os.environ.get("RELEASE_STATE", "")
                directory = Path(state_path) if state_path else None
                if is_works(repository):
                    raise ReleaseError("Works release withheld")
                document = outcome_document(os.environ.get("GITHUB_SHA", ""), "failed")
                failure_receipt = None
                if directory:
                    try:
                        state = strict_json((directory / "state.json").read_bytes())
                        saved = validate_outcome(state["document"])
                        if saved["outcome"] != "failed" or "values" in state:
                            publication_values(state, repository)
                        document = saved
                        failure_receipt = state.get("failure-receipt")
                    except (ReleaseError, OSError, ValueError, KeyError, TypeError) as error:
                        print(f"release publication state unavailable ({type(error).__name__}); reporting failed dispatch",
                              file=sys.stderr)
                if (os.environ.get("RELEASE_PREPARE_RESULT") != "success"
                        or os.environ.get("RELEASE_LOGIN_RESULT") not in {"success", "skipped"}
                        or os.environ.get("RELEASE_PUBLISH_RESULT") != "success"):
                    document = outcome_document(document["sha"], "failed", document.get("version", ""))
                    if (failure_receipt and os.environ.get("RELEASE_PREPARE_RESULT") == "success"
                            and os.environ.get("RELEASE_PUBLISH_RESULT") == "failure"):
                        write_failure_receipt(failure_receipt, memories.PRODUCTION_WORKFLOW)
                missing_ready = (document["outcome"] == "ready"
                                 and os.environ.get("RELEASE_READY_UPLOAD_RESULT") != "success")
                if missing_ready:
                    document = outcome_document(document["sha"], "failed", document["version"])
                output = private_directory()
                path = write_document(output, document)
                outputs({"path": str(path), "outcome": document["outcome"]})
                if missing_ready:
                    raise ReleaseError("required ready proof was not uploaded")
            finally:
                if directory:
                    retire_state(directory)
        return 0
    except (ReleaseError, OSError, ValueError, KeyError, TypeError) as error:
        print("release publication failed: " + json.dumps(str(error), ensure_ascii=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
