"""Authenticated, bounded GETs for the fixed post-release verifier."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
from http.client import HTTPException
from typing import Protocol
from urllib.parse import quote, urlsplit

from canonical import (
    ContractError, expect_commit, expect_identity, expect_path, expect_safe_integer,
    expect_sha256, expect_timestamp, parse_json, sha256_bytes,
)
from cryptographic_attestation import FRONTCOMPOSER_SLUG
from descriptor import FRONTCOMPOSER_REPOSITORY
from publication import (
    GITHUB_API, Response, UrllibTransport, _resolve_public_ips,
    redirected_artifact_request,
)

MAX_JSON = 16 * 1024 * 1024
MAX_DOWNLOAD = 512 * 1024 * 1024
_ACTIONS = f"/repos/{FRONTCOMPOSER_SLUG}/actions"
FLAT_CONTAINER = "https://api.nuget.org/v3-flatcontainer"
_SHA_PREFIX = "sha256:"


class ReadPort(Protocol):
    def get(self, url: str, headers: dict[str, str], limit: int) -> Response: ...


class NetworkReads:
    """No mutation method and no automatic redirect handling."""

    def get(self, url: str, headers: dict[str, str], limit: int) -> Response:
        return UrllibTransport(limit).request("GET", url, headers, None)


class Unavailable(ContractError):
    """The provider did not establish the fact, including absence."""


@dataclass(frozen=True)
class Coordinate:
    run_id: int
    run_attempt: int
    head_sha: str

    def __post_init__(self):
        expect_safe_integer(self.run_id, "run ID", minimum=1)
        expect_safe_integer(self.run_attempt, "run attempt", minimum=1)
        expect_commit(self.head_sha, "run head")

    def output(self, path: str) -> dict:
        return {"repository": FRONTCOMPOSER_REPOSITORY, "workflow_path": path,
                "run_id": self.run_id, "run_attempt": self.run_attempt, "head_sha": self.head_sha}


@dataclass(frozen=True)
class Artifact:
    name: str
    artifact_id: int
    digest: str
    created_at: str
    expired: bool

    def output(self) -> dict:
        return {"artifact_name": self.name, "artifact_id": self.artifact_id, "archive_sha256": self.digest}


class Reads:
    def __init__(self, port: ReadPort, token: str, *, resolve_host=_resolve_public_ips):
        self._port = port
        self._token = token
        self._resolve_host = resolve_host
        self._remaining = 3000
        self._commits = {}
        self._trees = {}
        self._blob_digests = {}
        self._tree_entry_count = 0

    def _get(self, url: str, headers: dict[str, str], limit: int) -> Response:
        self._remaining -= 1
        if self._remaining < 0:
            raise Unavailable("verification read budget exhausted")
        try:
            response = self._port.get(url, headers, limit)
        except (OSError, ValueError, HTTPException, EOFError) as error:
            raise Unavailable("provider read failed") from error
        length = response.headers.get("content-length")
        if length is not None and (not length.isascii() or not length.isdecimal() or len(length) > 16
                                   or len(response.body) != int(length)):
            raise Unavailable("provider gave an incomplete response body")
        if len(response.body) > limit:
            raise Unavailable("provider response exceeds the read limit")
        return response

    def github(self, path: str, *, binary=False, limit=MAX_JSON, missing=False) -> Response | None:
        if not path.startswith("/repos/") or path.startswith("//") or "\\" in path:
            raise ContractError("invalid GitHub API path")
        response = self._get(GITHUB_API + path, {
            "authorization": f"Bearer {self._token}",
            "accept": "application/octet-stream" if binary else "application/vnd.github+json",
            "x-github-api-version": "2022-11-28",
            "cache-control": "no-cache",
        }, limit)
        if response.status == 302 and binary:
            location, headers = redirected_artifact_request(
                response.headers.get("location", ""), resolve_host=self._resolve_host)
            response = self._get(location, headers, limit)
            # A storage 404 is not authoritative evidence of absent GitHub data.
            missing = False
        if response.status == 404 and missing:
            return None
        if response.status != 200:
            raise Unavailable("GitHub read could not be authenticated")
        return response

    def obj(self, path: str, *, missing=False):
        response = self.github(path, missing=missing)
        if response is None:
            return None
        parsed = parse_json(response.body, "GitHub API response", max_bytes=MAX_JSON)
        if not isinstance(parsed, dict):
            raise ContractError("expected a GitHub API object")
        return parsed

    def rows(self, path: str, key: str | None = None) -> list[dict]:
        # GitHub attempts and artifacts are bounded. A partial response must
        # never provide negative evidence. Reject rather than reading new pages.
        response = self.github(path)
        doc = parse_json(response.body, "GitHub API listing", max_bytes=MAX_JSON)
        if "rel=\"next\"" in response.headers.get("link", ""):
            raise ContractError("GitHub API listing exceeds the permitted page")
        rows = doc if key is None else doc.get(key) if isinstance(doc, dict) else None
        if not isinstance(rows, list) or len(rows) > 100 or any(not isinstance(row, dict) for row in rows):
            raise ContractError("GitHub API listing is malformed or incomplete")
        if key is not None and expect_safe_integer(doc.get("total_count"), "listing count") != len(rows):
            raise ContractError("GitHub API listing is incomplete")
        return rows

    def run(self, coordinate: Coordinate, path: str, event: str, *, completed=True, main=True, current=False) -> dict:
        run_path = f"{_ACTIONS}/runs/{coordinate.run_id}"
        item = self.obj(run_path if current else f"{run_path}/attempts/{coordinate.run_attempt}")
        repository, head_repository = item["repository"], item["head_repository"]
        repository_id = expect_safe_integer(repository["id"], "repository ID", minimum=1)
        if (
            expect_safe_integer(item["id"], "run ID", minimum=1) != coordinate.run_id
            or expect_safe_integer(item["run_attempt"], "attempt", minimum=1) != coordinate.run_attempt
            or item["head_sha"] != coordinate.head_sha
            or item["path"] not in (path, f"{path}@{item['head_branch']}", f"{path}@refs/heads/{item['head_branch']}")
            or item["event"] != event or (main and item["head_branch"] != "main")
            or repository["full_name"].lower() != FRONTCOMPOSER_SLUG.lower()
            or head_repository["full_name"].lower() != FRONTCOMPOSER_SLUG.lower()
            or head_repository["id"] != repository_id
            or (completed and item["status"] != "completed")
        ):
            raise ContractError("workflow run is not the selected original attempt")
        return item

    def jobs(self, coordinate: Coordinate) -> list[dict]:
        return self.rows(
            f"{_ACTIONS}/runs/{coordinate.run_id}/attempts/{coordinate.run_attempt}/jobs?per_page=100", "jobs")

    def artifacts(self, coordinate: Coordinate) -> list[dict]:
        return self.rows(f"{_ACTIONS}/runs/{coordinate.run_id}/artifacts?per_page=100", "artifacts")

    def artifact(self, row: dict, coordinate: Coordinate, run: dict, start: str) -> Artifact:
        digest = row["digest"]
        created = expect_timestamp(row["created_at"], "artifact creation time")
        if type(row["expired"]) is not bool or not isinstance(digest, str) or not digest.startswith(_SHA_PREFIX):
            raise ContractError("artifact metadata is not authenticated")
        if created < start:
            raise ContractError("artifact predates its producing job")
        workflow = row.get("workflow_run")
        if not isinstance(workflow, dict) or (
            workflow["id"] != coordinate.run_id or workflow["head_sha"] != coordinate.head_sha
            or workflow["head_branch"] != run["head_branch"]
            or workflow["repository_id"] != run["repository"]["id"]
            or workflow["head_repository_id"] != run["head_repository"]["id"]
        ):
            raise ContractError("artifact originates from a different workflow run")
        return Artifact(row["name"], expect_safe_integer(row["id"], "artifact ID", minimum=1),
                        expect_sha256(digest.removeprefix(_SHA_PREFIX), "archive digest"), created, row["expired"])

    def artifact_bytes(self, artifact_id: int, limit: int) -> bytes:
        artifact_id = expect_safe_integer(artifact_id, "artifact ID", minimum=1)
        return self.github(f"{_ACTIONS}/artifacts/{artifact_id}/zip", binary=True, limit=limit).body

    def archive(self, artifact: Artifact, limit: int) -> bytes:
        if artifact.expired:
            raise Unavailable("selected original artifact is expired")
        raw = self.artifact_bytes(artifact.artifact_id, limit)
        if sha256_bytes(raw) != artifact.digest:
            raise ContractError("archive does not match the authenticated artifact digest")
        return raw

    @staticmethod
    def repo(identity: str) -> str:
        return "/repos/" + expect_identity(identity, "GitHub object repository").removeprefix("github.com/")

    def commit(self, identity: str, commit: str) -> dict:
        key = (identity, expect_commit(commit, "Git object"))
        if key not in self._commits:
            value = self.obj(f"{self.repo(identity)}/git/commits/{commit}")
            if value["sha"] != commit:
                raise ContractError("provider returned a different commit")
            self._commits[key] = value
        return self._commits[key]

    def compare(self, identity: str, ancestor: str, candidate: str) -> dict:
        ancestor, candidate = expect_commit(ancestor, "ancestor"), expect_commit(candidate, "descendant")
        if ancestor == candidate:
            return {"status": "identical", "merge_base_commit": {"sha": ancestor}, "files": []}
        value = self.obj(f"{self.repo(identity)}/compare/{ancestor}...{candidate}?per_page=1")
        if value["status"] != "ahead" or value["merge_base_commit"]["sha"] != ancestor:
            raise ContractError("selected commit is outside the authorized lineage")
        return value

    def first_parent_base(self, identity: str, base: str, head: str) -> None:
        base = expect_commit(base, "historical prior base")
        current = expect_commit(head, "historical candidate")
        if current == base:
            raise ContractError("same-change policy cannot authorize a Release")
        for _ in range(128):
            parents = self.commit(identity, current)["parents"]
            if not isinstance(parents, list) or not parents:
                break
            current = expect_commit(parents[0]["sha"], "historical first parent")
            if current == base:
                return
        raise ContractError("historical policy is not on the original first-parent chain")

    def ls_tree(self, identity: str, commit: str) -> list[tuple[str, str, str]]:
        key = (identity, commit)
        if key not in self._trees:
            tree = expect_commit(self.commit(identity, commit)["tree"]["sha"], "Git tree")
            doc = self.obj(f"{self.repo(identity)}/git/trees/{tree}?recursive=1")
            if doc["sha"] != tree or doc["truncated"] is not False or len(doc["tree"]) > 65536:
                raise ContractError("Git tree did not provide a complete bounded inventory")
            records = {}
            for row in doc["tree"]:
                name = row["path"]
                if not isinstance(name, str) or not name or name in records:
                    raise ContractError("Git tree has invalid or duplicate paths")
                records[name] = (row["mode"], expect_commit(row["sha"], "Git tree entry"), name)
            self._tree_entry_count += len(records)
            if self._tree_entry_count > 262144:
                raise Unavailable("verification Git tree budget exhausted")
            self._trees[key] = records
        return list(self._trees[key].values())

    def blob(self, identity: str, commit: str, path: str, limit: int) -> bytes:
        expect_path(path, "Git blob path", max_depth=16)
        key = (identity, commit)
        if key not in self._trees:
            self.ls_tree(identity, commit)
        item = self._trees[key].get(path)
        if item is None:
            raise FileNotFoundError("Git blob not found at the selected commit")
        if item[0] not in ("100644", "100755"):
            raise ContractError("required Git blob is not a regular file")
        oid = item[1]
        doc = self.obj(f"{self.repo(identity)}/git/blobs/{oid}")
        size = expect_safe_integer(doc["size"], "Git blob length")
        if doc["sha"] != oid or doc["encoding"] != "base64" or size > limit:
            raise ContractError("unexpected Git blob metadata")
        raw = base64.b64decode("".join(doc["content"].splitlines()), validate=True)
        if len(raw) != size or hashlib.sha1(f"blob {size}\0".encode("ascii") + raw).hexdigest() != oid:
            raise ContractError("Git blob bytes do not match object identity")
        return raw

    def blob_sha256(self, identity: str, commit: str, path: str) -> str:
        key = (identity, commit, path)
        if key not in self._blob_digests:
            self._blob_digests[key] = sha256_bytes(self.blob(identity, commit, path, MAX_JSON))
        return self._blob_digests[key]

    def tag(self, tag: str) -> str | None:
        ref = self.obj(f"/repos/{FRONTCOMPOSER_SLUG}/git/ref/tags/{quote(tag, safe='')}", missing=True)
        if ref is None:
            return None
        if ref["ref"] != f"refs/tags/{tag}":
            raise ContractError("provider returned a different Git tag")
        item = ref["object"]
        for _ in range(5):
            oid = expect_commit(item["sha"], "tag object")
            if item["type"] == "commit":
                return oid
            if item["type"] != "tag":
                break
            doc = self.obj(f"/repos/{FRONTCOMPOSER_SLUG}/git/tags/{oid}")
            if doc["sha"] != oid:
                break
            item = doc["object"]
        raise ContractError("Git tag does not resolve to one bounded commit")

    def nuget(self, package: str, version: str) -> bytes | None:
        package, version = package.lower(), version.lower()
        url = f"{FLAT_CONTAINER}/{package}/{version}/{package}.{version}.nupkg"
        if urlsplit(url).hostname != "api.nuget.org":
            raise ContractError("invalid NuGet destination")
        response = self._get(url, {"cache-control": "no-cache"}, MAX_DOWNLOAD)
        if response.status == 404:
            return None
        if response.status != 200:
            raise Unavailable("NuGet read could not establish presence or absence")
        return response.body
