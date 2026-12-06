"""Deny-only classification, AD-18 pre-publication controls, anti-squatting, and exact-byte publication.

Candidate bytes stay data. The first external package or Release mutation happens
only after AD-18 pre-publication checks, artifact authentication, classify(publish_authorized=True),
and the owner-controlled publication-started marker succeed.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
import socket
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import attestation
from canonical import (
    ContractError,
    canonical_bytes,
    canonical_digest,
    expect_commit,
    expect_identity,
    expect_login,
    expect_members,
    expect_safe_integer,
    expect_sha256,
    expect_string,
    expect_version,
)
from descriptor import (
    BUILDS_REPOSITORY,
    FRONTCOMPOSER_PUBLISH_WORKFLOW,
    FRONTCOMPOSER_RELEASE_WORKFLOW,
    FRONTCOMPOSER_REPOSITORY,
)
from handoff import durable_asset_names


NUGET_INDEX = "https://api.nuget.org/v3/index.json"
NUGET_PUSH = "https://www.nuget.org/api/v2/package"
NUGET_HOSTS = frozenset({"api.nuget.org", "www.nuget.org", "globalcdn.nuget.org"})
GITHUB_API = "https://api.github.com"
ARTIFACT_REDIRECT_EXACT_HOSTS = frozenset(
    {
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
ARTIFACT_REDIRECT_HOST_SUFFIXES = (
    ".blob.core.windows.net",
    ".actions.githubusercontent.com",
)


class Response:
    """One HTTP response observed by the publication transport."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = {key.lower(): value for key, value in headers.items()}
        self.body = body


class Transport:
    """Data-only HTTP transport. Implementations must not follow a second redirect."""

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
        raise NotImplementedError


class UrllibTransport(Transport):
    """Platform HTTP client that does not follow redirects."""

    def __init__(self, limit: int = 512 * 1024 * 1024) -> None:
        self.limit = limit

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
        import urllib.error
        import urllib.request

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, request, file_pointer, code, message, response_headers, new_url):
                return None

        opener = urllib.request.build_opener(_NoRedirect)
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with opener.open(request, timeout=60) as response:
                return Response(response.status, dict(response.headers), _read_limited(response, self.limit))
        except urllib.error.HTTPError as error:
            with error:
                return Response(error.code, dict(error.headers), _read_limited(error, self.limit))


def gate_allows(value: str | None) -> bool:
    """Return whether the deny-only publication gate is the literal string true."""

    return value == "true"


def classify(state: dict[str, Any]) -> dict[str, Any]:
    """Return the publisher classification. Builder claims are ignored."""

    denial = None
    authorized = True
    if not gate_allows(state.get("publish_gate")):
        authorized = False
        denial = None
    elif state.get("release_plan") is None:
        authorized = False
    elif state.get("attestation_verified") is not True:
        authorized = False
        denial = state.get("attestation_denial") or "attestation-unavailable"
    elif state.get("manifest_verified") is not True:
        authorized = False
        denial = "manifest-invalid"
    elif state.get("live_verified") is not True:
        authorized = False
        denial = "live-verification-failed"
    elif state.get("bindings_verified") is not True or state.get("archive_verified") is not True:
        authorized = False
        denial = "classification-blocked"
    if state.get("builder_authorizes") is True:
        authorized = False
        denial = denial or "classification-blocked"
    return {
        "publish_authorized": (
            authorized is True
            and denial is None
            and gate_allows(state.get("publish_gate"))
            and state.get("release_plan") is not None
        ),
        "prepublication_denial": denial,
    }


def verify_run_artifacts_clean(
    artifacts: list[dict[str, Any]],
    *,
    allowed_existing: set[str] | frozenset[str],
    forbidden_names: set[str] | frozenset[str],
) -> None:
    """Fail closed if any target or unexpected run artifact already exists (AD-15 anti-squatting)."""

    if not isinstance(artifacts, list):
        raise ContractError("run artifacts response must be an array")
    seen_names: set[str] = set()
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict):
            raise ContractError(f"run artifact[{index}] must be an object")
        name = expect_string(artifact.get("name"), f"run artifact[{index}].name")
        if not name:
            raise ContractError(f"run artifact[{index}].name must be non-empty")
        if name in forbidden_names:
            raise ContractError(f"pre-squatted target artifact {name!r} already exists on this run")
        if name not in allowed_existing:
            raise ContractError(f"unexpected run artifact {name!r} exists before protected upload")
        if name in seen_names:
            raise ContractError(f"duplicate run artifact {name!r} detected on this run")
        seen_names.add(name)


def verify_prepublication_controls(
    *,
    run_attempt: int,
    environment_response: dict[str, Any],
    branch_policies: list[dict[str, Any]],
    approvals: list[dict[str, Any]],
    release_owner_logins: list[str],
    dispatching_actor: str,
    triggering_actor: str,
    policy_nuget_user: str,
    workflow_nuget_user: str,
    run_artifacts: list[dict[str, Any]],
    run_id: int,
) -> dict[str, Any]:
    """Enforce AD-18 pre-publication checks and AD-15 run-artifact anti-squatting before attestation/NuGet/login."""

    if expect_safe_integer(run_attempt, "release run_attempt", minimum=1) != 1:
        raise ContractError("governed Release attempts require run_attempt == 1 before publication")
    expect_safe_integer(run_id, "release run_id", minimum=1)
    owners = attestation.validate_release_owner_logins(release_owner_logins)
    owner_set = set(owners)
    env_state = attestation.validate_production_environment_protection(
        environment_response,
        branch_policies,
        owner_count=len(owners),
    )
    env_id = env_state["environment_id"]
    if not isinstance(approvals, list):
        raise ContractError("run approvals response must be an array")
    approver_logins: set[str] = set()
    for row in approvals:
        if not isinstance(row, dict) or str(row.get("state", "")).lower() != "approved":
            continue
        envs = row.get("environments") or []
        if not any(
            isinstance(e, dict) and e.get("name") == "production" and e.get("id") == env_id
            for e in envs
        ):
            continue
        user = row.get("user") or {}
        login = expect_login(user.get("login"), "production approval user")
        approver_logins.add(login)
    authorized_approvers = sorted(
        (login for login in approver_logins if login.lower() in owner_set),
        key=lambda value: (value.lower(), value),
    )
    if not authorized_approvers:
        raise ContractError("production environment has no approved review from active release_owner_logins")
    dispatch_lower = expect_login(dispatching_actor, "dispatching_actor").lower()
    trigger_lower = expect_login(triggering_actor, "triggering_actor").lower()
    if len(owners) >= 2:
        if not any(login.lower() not in {dispatch_lower, trigger_lower} for login in authorized_approvers):
            raise ContractError("multi-owner production approval requires an authorized approver distinct from actors")
    pol_user = expect_string(policy_nuget_user, "policy nuget_user").strip()
    wf_user = expect_string(workflow_nuget_user, "workflow nuget_user").strip()
    if not pol_user or pol_user != wf_user:
        raise ContractError("workflow NuGet/login user does not match prior-base policy nuget_user")

    verify_run_artifacts_clean(
        run_artifacts,
        allowed_existing={f"publication-candidate-{run_id}-{run_attempt}"},
        forbidden_names={
            f"publication-started-{run_id}-{run_attempt}",
            f"release-publisher-evidence-{run_id}-{run_attempt}",
            f"release-verification-handoff-{run_id}-{run_attempt}",
        },
    )
    return {
        "ok": True,
        "environment_id": env_id,
        "authorized_approvers": authorized_approvers,
        "nuget_user": pol_user,
    }


def verify_release_policy_blobs(
    *,
    policy: dict[str, Any],
    caller_blob_sha256: str,
    publisher_blob_sha256: str,
) -> dict[str, Any]:
    """Candidate-free pre-call gate verifying release.yml and release-publish.yml blobs against prior-base policy."""

    caller_sha = expect_sha256(caller_blob_sha256, "candidate release.yml blob_sha256")
    publisher_sha = expect_sha256(publisher_blob_sha256, "candidate release-publish.yml blob_sha256")
    eval_auth = policy.get("evaluator_authorizations")
    if not isinstance(eval_auth, dict) or not isinstance(eval_auth.get("release"), list):
        raise ContractError("active policy has no evaluator_authorizations.release array")
    required_action_paths = policy.get("release_implementation_action_paths")
    if not isinstance(required_action_paths, list) or not required_action_paths:
        raise ContractError("active policy requires non-empty release_implementation_action_paths")
    required_set = {expect_string(p, "release_implementation_action_path") for p in required_action_paths}

    matches: list[dict[str, Any]] = []
    for index, row in enumerate(eval_auth["release"]):
        item = expect_members(row, {"stage", "caller", "reusable", "actions", "closure_digest"}, f"release row[{index}]")
        if item["stage"] != "release":
            continue
        caller = expect_members(item["caller"], {"repository", "workflow_path", "blob_sha256"}, f"release row[{index}] caller")
        reusable = expect_members(
            item["reusable"],
            {"repository", "workflow_path", "commit", "blob_sha256"},
            f"release row[{index}] reusable",
        )
        if (
            caller["repository"] == FRONTCOMPOSER_REPOSITORY
            and caller["workflow_path"] == FRONTCOMPOSER_RELEASE_WORKFLOW
            and caller["blob_sha256"] == caller_sha
            and reusable["repository"] == FRONTCOMPOSER_REPOSITORY
            and reusable["workflow_path"] == FRONTCOMPOSER_PUBLISH_WORKFLOW
            and reusable["blob_sha256"] == publisher_sha
        ):
            expected_digest = canonical_digest(
                {
                    "stage": item["stage"],
                    "caller": caller,
                    "reusable": reusable,
                    "actions": item["actions"],
                }
            )
            if expect_sha256(item["closure_digest"], f"release row[{index}] closure_digest") != expected_digest:
                raise ContractError(f"release row[{index}] closure_digest does not match canonical bytes")
            matches.append(item)

    if len(matches) != 1:
        raise ContractError(
            f"candidate release.yml ({caller_sha}) and release-publish.yml ({publisher_sha}) must match exactly one active release policy row (found {len(matches)})"
        )
    matched = matches[0]
    builds_pins: set[str] = set()
    covered_paths: set[str] = set()
    for action in matched["actions"]:
        if action.get("repository") == BUILDS_REPOSITORY and action.get("path") in required_set:
            covered_paths.add(action["path"])
            builds_pins.add(expect_commit(action["commit"], f"Builds action {action['path']} commit"))
    if covered_paths != required_set:
        raise ContractError(
            f"matched release policy row does not cover all release_implementation_action_paths: missing {sorted(required_set - covered_paths)}"
        )
    if len(builds_pins) != 1:
        raise ContractError("matched release policy row must pin all qualifying Builds implementation actions to one commit")
    return {
        "authorized": True,
        "closure_digest": matched["closure_digest"],
        "builds_execution_sha": next(iter(builds_pins)),
    }


def select_exact_push_run(
    runs: list[dict[str, Any]],
    *,
    workflow_path: str,
    candidate: str,
    repository: str = FRONTCOMPOSER_REPOSITORY,
) -> dict[str, Any]:
    """Select the unique completed successful push run on main for candidate (AD-13)."""

    expected_head = expect_commit(candidate, "candidate commit")
    expected_repo = expect_identity(repository, "repository")
    if not isinstance(runs, list):
        raise ContractError("workflow runs response must be an array")
    matching: list[dict[str, Any]] = []
    for row in runs:
        if not isinstance(row, dict):
            continue
        if (
            row.get("event") == "push"
            and row.get("head_branch") == "main"
            and row.get("status") == "completed"
            and row.get("conclusion") == "success"
            and row.get("head_sha") == expected_head
        ):
            matching.append(row)
    if len(matching) != 1:
        raise ContractError(
            f"expected exactly 1 completed successful push run of {workflow_path} on main for {expected_head}, found {len(matching)}"
        )
    selected = matching[0]
    return {
        "repository": expected_repo,
        "workflow_path": workflow_path,
        "run_id": expect_safe_integer(selected.get("id"), f"{workflow_path} run_id", minimum=1),
        "run_attempt": expect_safe_integer(selected.get("run_attempt", 1), f"{workflow_path} run_attempt", minimum=1),
        "event": "push",
        "branch": "main",
        "head_sha": expected_head,
        "conclusion": "success",
    }


def _nuget_url(resource: str) -> None:
    parsed = urlsplit(resource)
    if parsed.scheme != "https" or parsed.hostname not in NUGET_HOSTS or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ContractError(f"NuGet resource {resource!r} is outside the v3 index trust set")


def nuget_resources(index_payload: bytes) -> dict[str, str]:
    """Read the package publish and content bases from the NuGet v3 index."""

    document = json.loads(index_payload)
    resources = {}
    for row in document.get("resources", []):
        identifier = row.get("@type", "")
        if identifier.startswith("PackagePublish/"):
            resources["publish"] = row["@id"]
        elif identifier.startswith("PackageBaseAddress/"):
            resources["content"] = row["@id"]
    if set(resources) != {"publish", "content"}:
        raise ContractError("NuGet v3 index did not advertise publish and content resources")
    for resource in resources.values():
        _nuget_url(resource)
    return resources


def compare_repository_signed_package(original: bytes, published: bytes) -> None:
    """Require byte-equivalent ZIP members except the root repository signature."""

    from archive_scan import scan_archive

    before = {member.name: member.payload for member in scan_archive(original)}
    after = {member.name: member.payload for member in scan_archive(published)}
    signature = after.pop(".signature.p7s", None)
    if signature is None or not signature:
        raise ContractError("published package has no NuGet.org repository signature")
    if before != after:
        raise ContractError("published package bytes differ beyond the repository signature")


def publish_plan(descriptor: dict[str, Any], authorization_name: str) -> dict[str, Any]:
    """Build the collision-checked asset plan without contacting a service."""

    plan = descriptor["release_plan"]
    if plan is None:
        raise ContractError("publication requires a non-null release plan")
    version = expect_version(plan["version"], "publication version")
    names = [row["asset_name"] for row in descriptor["files"] if row["asset_name"] is not None]
    run = descriptor["release_run"]
    durable = durable_asset_names(run["run_id"], run["run_attempt"], names, authorization_name)
    return {"version": version, "tag": plan["tag"], "release_name": plan["release_name"], "assets": durable}


def execute_publication(
    *,
    transport: Transport,
    token: str,
    nuget_api_key: str,
    repository_slug: str,
    candidate: str,
    plan: dict[str, Any],
    notes: str,
    packages: list[tuple[str, str, bytes]],
    assets: list[tuple[str, bytes]],
    mark_started: Callable[[], None],
    fixed_release_record: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Run the legacy in-process probe, acknowledgment and writer contract."""

    destinations = probe_publication(
        transport=transport, token=token, repository_slug=repository_slug, plan=plan, packages=packages,
    )
    mark_started()
    return write_publication(
        transport=transport, token=token, nuget_api_key=nuget_api_key, repository_slug=repository_slug,
        candidate=candidate, plan=plan, notes=notes, packages=packages, assets=assets, destinations=destinations,
        fixed_release_record=fixed_release_record,
    )


def probe_publication(
    *,
    transport: Transport,
    token: str,
    repository_slug: str,
    plan: dict[str, Any],
    packages: list[tuple[str, str, bytes]],
    include_drafts: bool = False,
) -> dict[str, str]:
    """Read fresh destinations without giving any service the NuGet key."""

    owner, repository = repository_slug.split("/", 1)
    github_headers = _github_headers(token)
    fresh = {"cache-control": "no-cache"} if include_drafts else {}
    github_headers.update(fresh)
    tag_probe = transport.request("GET", f"{GITHUB_API}/repos/{owner}/{repository}/git/ref/tags/{plan['tag']}", github_headers, None)
    if tag_probe.status != 404:
        raise ContractError("publication tag already exists")
    release_probe = transport.request("GET", f"{GITHUB_API}/repos/{owner}/{repository}/releases/tags/{plan['tag']}", github_headers, None)
    if release_probe.status != 404:
        raise ContractError("publication release already exists")
    if include_drafts:
        _verify_no_draft_release(transport, token, repository_slug, plan["tag"])
    index = transport.request("GET", NUGET_INDEX, {"accept": "application/json", **fresh}, None)
    if index.status != 200:
        raise ContractError("NuGet v3 index is unavailable")
    resources = nuget_resources(index.body)
    for package_id, _package_name, _payload in packages:
        content = _package_content(resources["content"], package_id, plan["version"])
        _nuget_url(content)
        existing = transport.request("GET", content, fresh, None)
        if existing.status != 404:
            raise ContractError(f"NuGet version {plan['version']} already exists for {package_id}")
    return resources


def _verify_no_draft_release(transport: Transport, token: str, slug: str, tag: str) -> None:
    # Releases by tag omits drafts. Only the authenticated push-capable
    # caller can see them in this list. Build each page URL ourselves.
    for page in range(1, 101):
        response = transport.request(
            "GET", f"{GITHUB_API}/repos/{slug}/releases?per_page=100&page={page}",
            {**_github_headers(token), "cache-control": "no-cache"}, None,
        )
        if response.status != 200:
            raise ContractError("GitHub draft release collision probe failed")
        rows = json.loads(response.body)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ContractError("GitHub release list page is malformed")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("tag_name"), str) or type(row.get("draft")) is not bool:
                raise ContractError("GitHub release list entry is malformed")
            if row["tag_name"] == tag:
                raise ContractError("publication release or draft already exists")
        if len(rows) < 100:
            return
    raise ContractError("GitHub draft release collision probe exceeded the page ceiling")


def _package_multipart(payload: bytes) -> tuple[str, bytes]:
    """Wrap the original .nupkg as the first and only multipart item."""

    while True:
        boundary = secrets.token_hex(24)
        if boundary.encode("ascii") not in payload:
            break
    header = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="package"; filename="package.nupkg"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n'
    ).encode("ascii")
    return f"multipart/form-data; boundary={boundary}", header + payload + f"\r\n--{boundary}--\r\n".encode("ascii")


def validate_hosted_destinations(resources: dict[str, str]) -> dict[str, str]:
    destinations = expect_members(resources, {"publish", "content"}, "hosted NuGet destinations")
    if expect_string(destinations["publish"], "NuGet publish resource") not in {NUGET_PUSH, NUGET_PUSH + "/"}:
        raise ContractError("NuGet published an unexpected package push endpoint")
    _nuget_url(expect_string(destinations["content"], "NuGet content resource"))
    return destinations


def write_publication(
    *,
    transport: Transport,
    token: str,
    nuget_api_key: str,
    repository_slug: str,
    candidate: str,
    plan: dict[str, Any],
    notes: str,
    packages: list[tuple[str, str, bytes]],
    assets: list[tuple[str, bytes]],
    destinations: dict[str, str],
    fixed_release_record: Callable[[int], None] | None = None,
    multipart_nuget: bool = False,
) -> dict[str, Any]:
    """Write exact bytes to the destinations already probed and acknowledged."""

    resources = validate_hosted_destinations(destinations) if multipart_nuget else destinations
    owner, repository = repository_slug.split("/", 1)
    release_name = plan.get("release_name") or plan["version"]
    created = transport.request(
        "POST",
        f"{GITHUB_API}/repos/{owner}/{repository}/releases",
        _github_headers(token),
        canonical_bytes(
            {
                "tag_name": plan["tag"],
                "target_commitish": candidate,
                "name": release_name,
                "body": notes,
                "draft": True,
                "prerelease": "-" in plan["version"],
            }
        ),
    )
    if created.status not in (200, 201):
        raise ContractError("GitHub draft release was not created")
    release = json.loads(created.body)
    if fixed_release_record is None:
        release_id = release["id"]
        upload_url = str(release["upload_url"]).split("{", 1)[0]
    else:
        if not isinstance(release, dict):
            raise ContractError("created GitHub release response must be an object")
        release_id = expect_safe_integer(release.get("id"), "created GitHub release ID", minimum=1)
        fixed_release_record(release_id)
        upload_url = expect_string(release.get("upload_url"), "created GitHub release upload URL").split("{", 1)[0]
        expected_upload = f"https://uploads.github.com/repos/{owner}/{repository}/releases/{release_id}/assets"
        if upload_url != expected_upload:
            raise ContractError("GitHub draft returned an upload URL outside the created Release")
    for name, payload in assets:
        uploaded = transport.request(
            "POST",
            f"{upload_url}?name={name}",
            {**_github_headers(token), "content-type": "application/octet-stream"},
            payload,
        )
        if uploaded.status not in (200, 201):
            raise ContractError(f"GitHub Release asset {name} was not uploaded")
    for package_id, package_name, payload in packages:
        content_type, body = _package_multipart(payload) if multipart_nuget else ("application/octet-stream", payload)
        push_headers = {"X-NuGet-ApiKey": nuget_api_key, "content-type": content_type}
        if multipart_nuget:
            push_headers["X-NuGet-Protocol-Version"] = "4.1.0"
        pushed = transport.request(
            "PUT",
            resources["publish"],
            push_headers,
            body,
        )
        if pushed.status not in (200, 201, 202):
            raise ContractError(f"NuGet package {package_name} was not accepted")
        if not multipart_nuget:
            content = _package_content(resources["content"], package_id, plan["version"])
            verified = transport.request("GET", content, {}, None)
            if verified.status != 200:
                raise ContractError(f"published NuGet package {package_name} could not be read back")
            compare_repository_signed_package(payload, verified.body)
    if multipart_nuget:
        _verify_hosted_packages(transport, resources["content"], plan["version"], packages)
    published = transport.request(
        "PATCH",
        f"{GITHUB_API}/repos/{owner}/{repository}/releases/{release_id}",
        _github_headers(token),
        canonical_bytes({"draft": False}),
    )
    if published.status != 200:
        raise ContractError("GitHub Release draft was not published")
    tag = transport.request("GET", f"{GITHUB_API}/repos/{owner}/{repository}/git/ref/tags/{plan['tag']}", _github_headers(token), None)
    if tag.status != 200:
        raise ContractError("published tag could not be read back")
    tag_document = json.loads(tag.body)
    if tag_document.get("object", {}).get("sha") != candidate:
        raise ContractError("published tag does not resolve to the authenticated candidate")
    return {"github_release_id": release_id, "published": True}


def _package_content(base: str, package_id: str, version: str) -> str:
    name = package_id.lower()
    version = version.lower()
    return base.rstrip("/") + f"/{name}/{version}/{name}.{version}.nupkg"


def _verify_hosted_packages(
    transport: Transport, content_base: str, version: str, packages: list[tuple[str, str, bytes]],
) -> None:
    """Allow NuGet indexing to catch up without retrying any product write."""

    pending = packages
    deadline = time.monotonic() + 15 * 60
    for attempt in range(91):
        missing = []
        for package_id, name, payload in pending:
            content = _package_content(content_base, package_id, version)
            response = transport.request("GET", content, {"cache-control": "no-cache"}, None)
            if response.status == 404:
                missing.append((package_id, name, payload))
            elif response.status == 200:
                compare_repository_signed_package(payload, response.body)
            else:
                raise ContractError(f"published NuGet package {name} could not be read back")
        if not missing:
            return
        remaining = deadline - time.monotonic()
        if attempt == 90 or remaining <= 0:
            raise ContractError("published NuGet packages did not become readable before the indexing deadline")
        pending = missing
        time.sleep(min(10, remaining))


def _github_headers(token: str) -> dict[str, str]:
    return {
        "authorization": f"Bearer {token}",
        "accept": "application/vnd.github+json",
        "content-type": "application/json",
        "x-github-api-version": "2022-11-28",
    }


def _resolve_public_ips(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


def _assert_public_ips(ips: list[str], host: str) -> None:
    if not ips:
        raise ContractError(f"artifact redirect host {host!r} resolved to no IP addresses")
    for raw_ip in ips:
        address = ipaddress.ip_address(raw_ip)
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
            or address.is_unspecified
        ):
            raise ContractError(f"artifact redirect host {host!r} resolved to non-public IP {raw_ip}")


def download_archive(
    url: str,
    token: str,
    limit: int = 512 * 1024 * 1024,
    *,
    transport: Transport | None = None,
    resolve_host: Callable[[str], list[str]] = _resolve_public_ips,
) -> bytes:
    """Download one bounded archive, stripping credentials from the storage hop."""

    client = transport if transport is not None else UrllibTransport(limit)
    response = client.request("GET", url, artifact_request_headers(token), None)
    if response.status == 302:
        redirected, headers = redirected_artifact_request(response.headers.get("location", ""), resolve_host=resolve_host)
        response = client.request("GET", redirected, headers, None)
        if response.status != 200:
            raise ContractError("artifact redirect did not return the archive")
    if response.status != 200:
        raise ContractError(f"artifact download failed with HTTP {response.status}")
    if len(response.body) > limit:
        raise ContractError(f"artifact download exceeded the {limit}-byte ceiling")
    return response.body


def _read_limited(response, limit: int) -> bytes:
    chunks = []
    remaining = limit + 1
    while remaining:
        chunk = response.read(min(1024 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    payload = b"".join(chunks)
    if len(payload) > limit:
        raise ContractError(f"artifact download exceeded the {limit}-byte ceiling")
    return payload


def artifact_request_headers(token: str) -> dict[str, str]:
    """Return the authenticated artifact request headers that must be stripped on redirect."""

    return {"authorization": f"Bearer {token}", "accept": "application/vnd.github+json"}


def _allowed_redirect_host(host: str) -> bool:
    if not host or not host.isascii() or host.endswith(".") or ".." in host:
        return False
    lower = host.lower()
    try:
        ipaddress.ip_address(lower)
        return False
    except ValueError:
        pass
    if lower in ARTIFACT_REDIRECT_EXACT_HOSTS:
        return True
    for suffix in ARTIFACT_REDIRECT_HOST_SUFFIXES:
        if lower.endswith(suffix) and len(lower) > len(suffix):
            prefix = lower[: -len(suffix)]
            if not prefix.startswith(".") and not prefix.endswith("."):
                return True
    return False


def redirected_artifact_request(
    location: str,
    *,
    resolve_host: Callable[[str], list[str]] | None = None,
) -> tuple[str, dict[str, str]]:
    """Accept exactly one GitHub-supplied HTTPS 302 redirect on the AD-12 storage allowlist."""

    parsed = urlsplit(location)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or not _allowed_redirect_host(host)
    ):
        raise ContractError("artifact redirect is outside the allowed credential-free HTTPS storage hosts")
    if resolve_host is not None:
        _assert_public_ips(resolve_host(host), host)
    return location, {}
