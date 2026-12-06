"""Fixed-role FrontComposer post-release observation. No publication or ledger authority."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
from enum import StrEnum
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote
import zlib

import attestation
import archive_scan
from archive_scan import RAW_LIMIT, scan_archive
from canonical import (
    ContractError, FALLBACK_INVALIDATION_FILES, RELEASE_DEFINITION_FILES, canonical_bytes, canonical_digest,
    expect_asset_name, expect_commit, expect_identity, expect_login, expect_members, expect_path,
    expect_safe_integer, expect_sha256, expect_timestamp, expect_version, parse_json, sha256_bytes,
)
import cryptographic_attestation
import descriptor
from descriptor import BUILDS_REPOSITORY, FRONTCOMPOSER_REPOSITORY, FRONTCOMPOSER_RELEASE_WORKFLOW
import graph
import handoff
import manifest
from post_release_reads import Artifact, Coordinate, Reads, Unavailable, MAX_JSON
import protected_publisher as fixed
import publication
import repository_signature


SLUG = cryptographic_attestation.FRONTCOMPOSER_SLUG
STAGE_WORKFLOW = ".github/workflows/release-evidence.yml"
ACTION_PATH = "Github/verify-published-release/action.yml"
POLICY_PATH = "eng/dependency-graph-policy.json"
POLICY_SCHEMA = "hexalith.dependency-graph-policy.v1"
REPLAY_PATH = ".github/release-evidence-recovery.json"
LINEAGE = "a8a50859fa2f27f511a9470dfe1e3ae54d0ebc1a"
HANDOFF_FILE = "release-verification-handoff.json"
DEFERRED_FILE = "release-verification-handoff.deferred.json"
PUBLISHER_JOB = "release / publish-publication-candidate"
JOB_NAMES = {
    "verify-source": "verify-source",
    "verify-release-policy": "verify-release-policy",
    "build-publication-candidate": "release / build-publication-candidate",
    "release": PUBLISHER_JOB,
}
EMITTER_JOB = "emit-verification-handoff"
ROLES = {
    "candidate": ("publication-candidate", JOB_NAMES["build-publication-candidate"], None, RAW_LIMIT),
    "handoff": ("release-verification-handoff", EMITTER_JOB, None, 2 * MAX_JSON),
    "marker": ("publication-started", PUBLISHER_JOB, "Create the sole run-bound publication-started artifact",
               handoff.MARKER_ARCHIVE_LIMIT),
    "publisher": ("release-publisher-evidence", PUBLISHER_JOB, "Upload the sole terminal publisher evidence",
                  3 * MAX_JSON),
}
VALID_CONCLUSIONS = frozenset({"success", "failure", "cancelled", "skipped"})
API_CONCLUSIONS = VALID_CONCLUSIONS | {"action_required", "neutral", "stale", "startup_failure", "timed_out"}
_DATA_ERRORS = (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError, RecursionError, zlib.error, EOFError)


class State(StrEnum):
    PRESENT = "present"
    ABSENT = "verified-absent"
    UNKNOWN = "inconclusive"


def fact(state: State = State.UNKNOWN, **values) -> dict:
    return {"state": state, **values}


def _require(condition, message: str) -> None:
    if not condition:
        raise ContractError(message)


def _same(actual, expected, message: str) -> None:
    _require(canonical_bytes(actual) == canonical_bytes(expected), message)


def _document(raw: bytes) -> dict:
    return attestation.load_json_object(raw, "post-release evidence")


def _archive_members(raw: bytes, *, max_members=3) -> dict[str, bytes]:
    return {entry.name: entry.payload for entry in scan_archive(
        raw, max_members=max_members, max_member_uncompressed=MAX_JSON,
    )}


@dataclass(frozen=True)
class Verification:
    run: Coordinate
    event: str
    builds_sha: str
    before: str | None = None

    def __post_init__(self):
        expect_commit(self.builds_sha, "verifier Builds action SHA")
        if self.event == "push":
            expect_commit(self.before, "authenticated push before")
        elif self.event != "workflow_run" or self.before is not None:
            raise ContractError("verification event is not eligible")


def _policy(reads: Reads, commit: str) -> tuple[dict, dict, bytes]:
    raw = reads.blob(FRONTCOMPOSER_REPOSITORY, commit, POLICY_PATH, MAX_JSON)
    document = _document(raw)
    _require(document.get("schema") == POLICY_SCHEMA, "unexpected policy schema")
    return ({"repository": FRONTCOMPOSER_REPOSITORY, "path": POLICY_PATH, "commit": commit,
             "sha256": sha256_bytes(raw), "schema": POLICY_SCHEMA}, document, raw)


def _actions(reads: Reads, value: Any) -> None:
    _require(isinstance(value, list) and len(value) <= 128, "unauthenticated action closure")
    keys = []
    for row in value:
        expect_members(row, {"repository", "path", "commit", "blob_sha256"}, "action source")
        root = expect_identity(row["repository"], "action repository")
        path = expect_path(row["path"], "action path", max_depth=16)
        commit = expect_commit(row["commit"], "action commit")
        expected = expect_sha256(row["blob_sha256"], "action digest")
        _require(reads.blob_sha256(root, commit, path) == expected, "committed action blob mismatch")
        keys.append((root, path, commit, expected))
    _require(keys == sorted(set(keys)), "action closure is unsorted or has duplicate entries")


def _authorization(rows: list, stage: str, caller: dict, reusable: dict | None, actions: list | None) -> dict:
    _require(isinstance(rows, list) and len(rows) <= 256, "invalid authorization registry")
    caller = {key: value for key, value in caller.items() if key != "commit"}
    matches = []
    for entry in rows:
        row = expect_members(entry, {"stage", "caller", "reusable", "actions", "closure_digest"}, "policy row")
        _require(row["stage"] == stage, "wrong policy stage")
        if row["caller"] != caller:
            continue
        if stage == "release":
            review = expect_members(row["reusable"], {"repository", "workflow_path", "commit", "blob_sha256"},
                                    "reviewed publisher")
            if {k: v for k, v in review.items() if k != "commit"} != {
                k: v for k, v in reusable.items() if k != "commit"
            }:
                continue
        else:
            _require(row["reusable"] == reusable, "wrong policy reusable workflow")
        _require(canonical_digest({key: value for key, value in row.items() if key != "closure_digest"})
                 == expect_sha256(row["closure_digest"], "policy closure digest"), "stale authorization digest")
        matches.append(row)
    _require(len(matches) == 1, "there is not exactly one active authorization")
    row = matches[0]
    _require(actions is None or row["actions"] == actions, "committed policy does not authorize the runtime closure")
    return row


def verify_stage(reads: Reads, verification: Verification, release: Coordinate) -> tuple[dict, dict]:
    """Authorize the verifier at its original prior base, without a Release policy dependency."""
    item = reads.run(verification.run, STAGE_WORKFLOW, verification.event, completed=False)
    _require(item["status"] in ("in_progress", "completed") and item.get("referenced_workflows") in (None, []),
             "ineligible verifier run or reusable workflow")
    head = verification.run.head_sha
    if verification.event == "push":
        base = verification.before
        files = reads.compare(FRONTCOMPOSER_REPOSITORY, base, head)["files"]
        _require(len(files) == 1 and files[0]["filename"] == REPLAY_PATH
                 and files[0]["status"] in ("added", "modified"), "replay changes more than its selector")
        receipt = expect_members(_document(reads.blob(FRONTCOMPOSER_REPOSITORY, head, REPLAY_PATH, MAX_JSON)),
                                 {"schema", "upstream_run_id", "upstream_run_attempt", "expected_head_sha", "reason"},
                                 "committed replay selector")
        reason = receipt["reason"]
        _require(receipt["schema"] == "hexalith.release-evidence-recovery.v1"
                 and isinstance(reason, str) and 0 < len(reason) <= 512 and reason.isascii() and reason.isprintable(),
                 "invalid committed replay selector")
        _same((receipt["upstream_run_id"], receipt["upstream_run_attempt"], receipt["expected_head_sha"]),
              (release.run_id, release.run_attempt, release.head_sha), "replay selector names a different Release")
    else:
        parents = reads.commit(FRONTCOMPOSER_REPOSITORY, head)["parents"]
        _require(isinstance(parents, list) and parents, "verifier run has no prior base")
        base = expect_commit(parents[0]["sha"], "verifier first parent")
    projection, policy, _ = _policy(reads, base)
    caller = {"repository": FRONTCOMPOSER_REPOSITORY, "workflow_path": STAGE_WORKFLOW,
              "blob_sha256": reads.blob_sha256(FRONTCOMPOSER_REPOSITORY, head, STAGE_WORKFLOW)}
    row = _authorization(policy["evaluator_authorizations"]["post_release"], "post_release", caller, None, None)
    _actions(reads, row["actions"])
    local_action = Path(__file__).resolve().parents[2] / ACTION_PATH
    pinned = {"repository": BUILDS_REPOSITORY, "path": ACTION_PATH, "commit": verification.builds_sha,
              "blob_sha256": sha256_bytes(local_action.read_bytes())}
    _require(row["actions"].count(pinned) == 1, "running action is not the authorized verifier")
    reads.compare(BUILDS_REPOSITORY, LINEAGE, verification.builds_sha)
    wire = {"caller": {**caller, "commit": head}, "reusable": None, "actions": row["actions"]}
    return {"run": verification.run.output(STAGE_WORKFLOW), "event": verification.event, "policy": projection,
            "evaluator": {**wire, "definition_digest": canonical_digest(wire)}, "closure_digest": row["closure_digest"],
            "builds_execution_sha": verification.builds_sha}, policy


def _job_map(rows: list[dict], coordinate: Coordinate, *, recovery=False) -> tuple[dict[str, list[dict]], bool]:
    jobs = {}
    seen_ids = {}
    malformed = False
    for row in rows:
        try:
            job_id = expect_safe_integer(row["id"], "job ID", minimum=1)
            name = row["name"]
            conclusions = API_CONCLUSIONS if recovery and name == PUBLISHER_JOB else VALID_CONCLUSIONS
            _require(isinstance(name, str) and expect_safe_integer(row["run_id"], "job run ID") == coordinate.run_id
                     and expect_safe_integer(row.get("run_attempt", coordinate.run_attempt),
                                             "job run attempt") == coordinate.run_attempt
                     and row["status"] == "completed" and row["conclusion"] in conclusions,
                     "job does not belong to selected completed attempt")
        except _DATA_ERRORS:
            malformed = True
            continue
        seen_ids[job_id] = 1 + seen_ids.get(job_id, 0)
        jobs.setdefault(name, []).append(row)
    if any(count != 1 for count in seen_ids.values()):
        malformed = True
        jobs = {name: valid for name, entries in jobs.items()
                if (valid := [entry for entry in entries if seen_ids[entry["id"]] == 1])}
    return jobs, malformed


def _unique_job(jobs: dict, name: str) -> dict:
    candidates = jobs.get(name, [])
    _require(len(candidates) == 1, "missing or duplicate producing job")
    return candidates[0]


def _job_results(jobs: dict, reported: dict) -> dict:
    _require(set(jobs) <= {*JOB_NAMES.values(), EMITTER_JOB, "release"}, "unexpected Release job")
    results = {}
    for key, name in JOB_NAMES.items():
        if key == "release" and not jobs.get(name):
            _require(reported["release"] == "skipped", "missing non-skipped publisher job")
            if "release" in jobs:
                _require(_unique_job(jobs, "release")["conclusion"] == "skipped", "reusable call was not skipped")
            results[key] = "skipped"
            continue
        if key == "release":
            _require("release" not in jobs, "duplicate reusable publisher shape")
        results[key] = _unique_job(jobs, name)["conclusion"]
    _same(results, reported, "handoff jobs differ from authenticated Jobs API")
    return results


def _upload_succeeded(job: dict, step_name: str) -> None:
    steps = job.get("steps")
    _require(isinstance(steps, list) and len(steps) <= 256, "invalid producer steps")
    matches = [step for step in steps if step["name"] == step_name]
    _require(len(matches) == 1 and matches[0]["conclusion"] == "success"
             and matches[0]["status"] == "completed", "artifact upload step did not succeed")


def _artifact_name(prefix: str, run: Coordinate) -> str:
    return f"{prefix}-{run.run_id}-{run.run_attempt}"


def _ci_archive(reads: Reads, coord: Coordinate, run: dict, *, required: bool = True,
                originals=None) -> tuple[Artifact, bytes] | None:
    name = _artifact_name("dependency-release-handoff", coord)
    listing = reads.artifacts(coord)
    if originals is not None:
        originals.ci_artifacts = listing
    names = [expect_asset_name(item["name"], "CI artifact") for item in listing]
    _require(len(names) == len({item.lower() for item in names}), "duplicate CI artifacts")
    matches = [row for row in listing if row["name"].lower() == name.lower()]
    if not matches:
        if originals is not None:
            originals.missing("ci_handoff", "not-produced", "complete-ci-artifact-list")
        if not required:
            return None
    _require(len(matches) == 1 and matches[0]["name"] == name, "original CI artifact missing or duplicated")
    start = expect_timestamp(run["run_started_at"], "CI attempt start")
    artifact = reads.artifact(matches[0], coord, run, start)
    if originals is not None:
        raw = originals.fetch_ci(reads, artifact)
    else:
        raw = reads.archive(artifact, MAX_JSON)
    files = _archive_members(raw, max_members=1)
    _require(set(files) == {fixed.CI_NAME}, "CI artifact has a different file inventory")
    return artifact, files[fixed.CI_NAME]


def _successful_ci(reads: Reads, coordinate: Coordinate) -> dict:
    run = reads.run(coordinate, ".github/workflows/ci.yml", "push")
    _require(run["conclusion"] == "success", "original CI run did not succeed")
    return run


def _deferred_ci(reads: Reads, release: Coordinate, release_start: str, originals=None) -> None:
    candidates = reads.rows(
        f"/repos/{SLUG}/actions/workflows/ci.yml/runs?event=push&branch=main&head_sha={release.head_sha}&per_page=100",
        "workflow_runs",
    )
    selected = [row for row in candidates if row["status"] == "completed" and row["conclusion"] == "success"]
    _require(len(selected) == 1, "no unique original successful CI run for deferred absence")
    coord = Coordinate(selected[0]["id"], selected[0]["run_attempt"], release.head_sha)
    selected_run = _successful_ci(reads, coord)
    # The sentinel carries no CI run/attempt. Do not silently let an
    # originally unavailable coordinate become a later successful rerun.
    _require(coord.run_attempt == 1 and expect_timestamp(selected_run["updated_at"], "CI completion")
             <= release_start, "CI run cannot establish the historical deferred absence")
    _require(_ci_archive(reads, coord, selected_run, required=False, originals=originals) is None,
             "original CI artifact exists despite a deferred sentinel")


def _handoff(raw: bytes, release: Coordinate, jobs: dict, run: dict) -> tuple[dict, bytes | None]:
    files = _archive_members(raw)
    if set(files) == {HANDOFF_FILE, fixed.CI_NAME}:
        value = _document(files[HANDOFF_FILE])
        copy = files[fixed.CI_NAME]
    elif set(files) == {DEFERRED_FILE}:
        value = _document(files[DEFERRED_FILE])
        copy = None
    else:
        raise ContractError("handoff ZIP has a missing or mixed normative inventory")
    coordinate = value["release_run"]
    _same({key: val for key, val in coordinate.items() if key not in ("job_results", "conclusion")},
          fixed.ReleaseRun(release.head_sha, release.run_id, release.run_attempt).coordinate(), "handoff run mismatch")
    _require(value["candidate"] == release.head_sha, "handoff names a different candidate")
    if run["head_branch"] != "main":
        _require(copy is None, "off-main handoff is not a deferred sentinel")
        for role in (PUBLISHER_JOB, JOB_NAMES["build-publication-candidate"], "release"):
            _require(all(job["conclusion"] == "skipped" for job in jobs.get(role, [])),
                     "off-main Release entered a publication-capable job")
        results = coordinate["job_results"]
        api_conclusions = {job["conclusion"] for group in jobs.values() for job in group}
        aggregate = "failure" if "failure" in api_conclusions else "cancelled" if "cancelled" in api_conclusions else "success"
        _require(aggregate == run["conclusion"], "off-main aggregate jobs disagree with the original run")
    else:
        results = _job_results(jobs, coordinate["job_results"])
    if copy is None:
        _require(results["verify-source"] != "success" and results["release"] == "skipped",
                 "deferred handoff requires failed or unavailable CI and a skipped publisher")
    _require(coordinate["conclusion"] == handoff.project_conclusion(results), "handoff conclusion disagrees with jobs")
    # The emitter can itself fail, but a successful emitter cannot make a
    # failed/cancelled upstream Release look compliant.
    _require(run["conclusion"] == coordinate["conclusion"], "overall Release conclusion disagrees with handoff")
    projected = {**value, "release_run": {key: val for key, val in coordinate.items()
                                        if key not in ("job_results", "conclusion")}, "job_results": results}
    checked = (handoff.build_deferred_handoff(projected) if copy is None
               else handoff.build_verification_handoff(projected))
    _same(checked, value, "handoff is not the closed wire contract")
    return checked, copy


def _publisher_members(raw: bytes):
    # Authenticate the whole layout before inflating independent members.
    entries = archive_scan._central_members(raw, 8, MAX_JSON)
    members = {}
    ranges = []
    for entry in entries:
        name = entry["name"]
        _require(name not in members, "publisher archive has duplicate entries")
        _, end, compressed = archive_scan._read_member(raw, entry)
        ranges.append((entry["offset"], end))
        members[name] = (entry, compressed)
    ranges.sort()
    _require(all(left[1] <= right[0] for left, right in zip(ranges, ranges[1:])),
             "publisher archive has overlapping entries")

    def inflate(name):
        entry, compressed = members[name]
        payload = archive_scan._inflate(entry, compressed)
        _require(zlib.crc32(payload) == entry["crc"], "publisher archive member CRC differs")
        return payload

    return frozenset(members), inflate


def _publisher(raw: bytes, release: fixed.ReleaseRun) -> tuple[dict, dict[str, bytes], dict]:
    members, inflate = _publisher_members(raw)
    result_raw = inflate(fixed.RESULT_NAME)
    result = handoff.build_publisher_result(_document(result_raw))
    _same(result, _document(result_raw), "publisher result has unexpected members")
    for asset in result["assets"]:
        expect_asset_name(asset["name"], "terminal asset name")
    _require(result["candidate"] == release.candidate and result["release_run"] == release.coordinate(),
             "publisher evidence refers to a different Release")
    files = {fixed.RESULT_NAME: result_raw}
    auxiliary = {}
    expected = {fixed.RESULT_NAME}
    for kind, projection in (
        ("manifest", result["manifest"]),
        ("authorization", (result["attestation"]["bundle"] or result["attestation"]["fallback"])
         if result["attestation"] is not None else None),
    ):
        if projection is None:
            auxiliary[kind] = fact(State.ABSENT, claimed=False)
            continue
        name = projection["path"]
        expected.add(name)
        if name not in members:
            auxiliary[kind] = fact(State.ABSENT, claimed=True, path=name)
            continue
        try:
            payload = inflate(name)
            _require(sha256_bytes(payload) == projection["sha256"], "publisher auxiliary digest differs")
        except _DATA_ERRORS:
            auxiliary[kind] = fact(claimed=True, path=name)
        else:
            files[name] = payload
            auxiliary[kind] = fact(State.PRESENT, claimed=True, path=name, sha256=projection["sha256"])
    return result, files, {"members": auxiliary, "unexpected_members": bool(members - expected)}


def _completed_by(run: dict, deadline: str) -> str:
    completed = expect_timestamp(run["updated_at"], "completed attempt time")
    _require(expect_timestamp(run["run_started_at"], "attempt start") <= completed <= deadline,
             "workflow finished after the Release source selection")
    return completed


def _called_workflow(run: dict, source: dict, *, required: bool = True) -> None:
    references = run.get("referenced_workflows")
    if not required and references in (None, []):
        return
    _require(isinstance(references, list) and len(references) == 1, "wrong reusable workflow inventory")
    reference = references[0]
    path, separator, ref = reference["path"].partition("@")
    slug, marker, workflow = path.partition("/.github/workflows/")
    expected_ref = source["commit"]
    allowed_refs = {expected_ref}
    if source["repository"] == FRONTCOMPOSER_REPOSITORY:
        # Same-repository calls run at the caller SHA. GitHub may render
        # their ref as the branch alias, but the resolved SHA must be exact.
        allowed_refs.update({"refs/heads/main", "main"})
    _require(marker and separator and "github.com/" + slug.lower() == source["repository"]
             and ".github/workflows/" + workflow == source["workflow_path"]
             and ref in allowed_refs and reference["sha"] == source["commit"],
             "authenticated run called a different reusable workflow or revision")


def _release_reusable(release: Coordinate) -> dict:
    return {"repository": FRONTCOMPOSER_REPOSITORY, "workflow_path": descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW,
            "commit": release.head_sha}


def _read_ci(reads: Reads, release: Coordinate, projection: dict, deadline: str,
             originals=None) -> tuple[dict, Artifact, bytes, str]:
    projection = expect_members(projection, {"repository", "workflow_path", "run_id", "run_attempt", "evidence_sha256"},
                                "handoff CI binding")
    ci_coord = {key: value for key, value in projection.items() if key != "evidence_sha256"}
    _require(ci_coord["repository"] == FRONTCOMPOSER_REPOSITORY, "wrong CI repository")
    coordinate = Coordinate(ci_coord["run_id"], ci_coord["run_attempt"], release.head_sha)
    run = _successful_ci(reads, coordinate)
    completed = _completed_by(run, deadline)
    artifact, raw = _ci_archive(reads, coordinate, run, originals=originals)
    _require(artifact.created_at <= completed, "CI artifact was created after selected CI completion")
    candidate = release.head_sha if originals is None else expect_commit(
        _document(raw)["run"]["candidate"], "original CI candidate")
    ci = handoff.authenticate_ci_handoff(raw, projection["evidence_sha256"], ci_coord, candidate=candidate)
    _called_workflow(run, ci["evaluator"]["reusable"])
    if originals is not None:
        originals.claims["ci"] = candidate
        _require(candidate == release.head_sha, "original CI candidate differs from the original Release")
    return ci, artifact, raw, completed


def _fingerprints(reads: Reads, candidate: str) -> dict[str, str]:
    prefix = "references/Hexalith.Builds"
    links = [oid for mode, oid, path in reads.ls_tree(FRONTCOMPOSER_REPOSITORY, candidate)
             if mode == "160000" and path == prefix]
    _require(len(links) == 1, "candidate has no exact catalog gitlink")
    result = {}
    for path in RELEASE_DEFINITION_FILES:
        result[path] = reads.blob_sha256(
            BUILDS_REPOSITORY, links[0], path.removeprefix(prefix + "/"),
        ) if path.startswith(prefix + "/") else reads.blob_sha256(FRONTCOMPOSER_REPOSITORY, candidate, path)
    return result


def _historical_release(reads: Reads, base: str, evaluator: dict, policy: dict) -> tuple[str, dict]:
    release_row = _authorization(policy["evaluator_authorizations"]["release"], "release",
                                 evaluator["caller"], evaluator["reusable"],
                                 evaluator["actions"])
    _require(evaluator["reusable"]["repository"] == FRONTCOMPOSER_REPOSITORY
             and evaluator["reusable"]["workflow_path"] == descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW,
             "historical Release does not use the fixed split topology")
    _historical_blobs(reads, evaluator)
    review = release_row["reusable"]
    reads.compare(FRONTCOMPOSER_REPOSITORY, review["commit"], base)
    _require(reads.blob_sha256(review["repository"], review["commit"], review["workflow_path"])
             == review["blob_sha256"], "reviewed original publisher bytes differ")
    pins = publication.verify_release_policy_blobs(
        policy=policy, caller_blob_sha256=evaluator["caller"]["blob_sha256"],
        publisher_blob_sha256=evaluator["reusable"]["blob_sha256"],
    )
    builds_sha = pins["builds_execution_sha"]
    reads.compare(BUILDS_REPOSITORY, LINEAGE, builds_sha)
    return builds_sha, release_row


def _historical_blobs(reads: Reads, evaluator: dict) -> None:
    for source in (evaluator["caller"], evaluator["reusable"]):
        _require(reads.blob_sha256(source["repository"], source["commit"], source["workflow_path"])
                 == source["blob_sha256"], "committed historical workflow blob differs")
    _actions(reads, evaluator["actions"])


def _historical_evaluators(reads: Reads, ci: dict, evaluator: dict, policy: dict) -> tuple[str, dict, dict]:
    base = ci["dependency_policy"]["commit"]
    reads.first_parent_base(FRONTCOMPOSER_REPOSITORY, base, ci["run"]["candidate"])
    ci_evaluator = ci["evaluator"]
    ci_row = _authorization(policy["evaluator_authorizations"]["ci"], "ci", ci_evaluator["caller"],
                            ci_evaluator["reusable"], ci_evaluator["actions"])
    _historical_blobs(reads, ci_evaluator)
    builds_sha, release_row = _historical_release(reads, base, evaluator, policy)
    reads.compare(BUILDS_REPOSITORY, LINEAGE, ci_evaluator["reusable"]["commit"])
    return builds_sha, release_row, ci_row


def _historical_helper_version(reads: Reads, builds_sha: str) -> str:
    # Read a literal version declaration as data from the historical pin.
    # The verifier's own helper version is not evidence about the publisher.
    source = reads.blob(BUILDS_REPOSITORY, builds_sha, "Github/split-publication/attestation.py", MAX_JSON)
    values = re.findall(rb'^HELPER_VERSION = "([0-9a-z.-]+)"\r?$', source, flags=re.MULTILINE)
    _require(len(values) == 1, "historical publisher helper version is not declared exactly once")
    return expect_version(values[0].decode("ascii"), "historical publisher helper version")


def _helper_hash(reads: Reads, builds_sha: str) -> str:
    paths = {}
    for mode, _, path in reads.ls_tree(BUILDS_REPOSITORY, builds_sha):
        if not path.startswith(fixed.PUBLISHER_PATH + "/") or mode == "040000":
            continue
        _require(mode == "100644" and len(paths) < 128, "unrecognized publisher helper entry")
        paths[path] = reads.blob_sha256(BUILDS_REPOSITORY, builds_sha, path)
    _require(fixed.PUBLISHER_PATH + "/action.yml" in paths, "missing historical publisher action")
    return canonical_digest(paths)


def _environment(reads: Reads) -> tuple[dict, list[dict], dict]:
    root = f"/repos/{SLUG}/environments/production"
    environment = reads.obj(root)
    _require(environment["name"] == "production" and type(environment["can_admins_bypass"]) is bool,
             "invalid production environment")
    env_id = expect_safe_integer(environment["id"], "production environment ID", minimum=1)
    rules = environment["protection_rules"]
    _require(isinstance(rules, list) and len(rules) <= 100, "invalid production environment rules")
    required = [rule for rule in rules if rule["type"] == "required_reviewers"]
    _require(len(required) <= 1, "duplicate production reviewer rule")
    prevent_self, reviewers = None, []
    if required:
        rule = required[0]
        prevent_self = rule["prevent_self_review"]
        _require(type(prevent_self) is bool and isinstance(rule["reviewers"], list)
                 and len(rule["reviewers"]) <= 100, "invalid reviewer rule")
        for item in rule["reviewers"]:
            identity = item["reviewer"]
            key = item["type"]
            reviewer = {"type": key, "id": expect_safe_integer(identity["id"], "reviewer ID", minimum=1),
                        "login": None, "slug": None}
            if key == "User":
                reviewer["login"] = expect_login(identity["login"], "configured reviewer login")
            else:
                _require(key == "Team" and isinstance(identity["slug"], str)
                         and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", identity["slug"]), "invalid reviewer identity")
                reviewer["slug"] = identity["slug"]
            reviewers.append(reviewer)
    _require(len({(item["type"], item["id"]) for item in reviewers}) == len(reviewers),
             "duplicate configured reviewer")
    branches, branch_fact = [], None
    branch_policy = environment["deployment_branch_policy"]
    if branch_policy is not None:
        _require(type(branch_policy["protected_branches"]) is bool
                 and type(branch_policy["custom_branch_policies"]) is bool, "invalid deployment branch policy")
        if branch_policy["custom_branch_policies"]:
            branches = reads.rows(root + "/deployment-branch-policies?per_page=100", "branch_policies")
        policies = []
        for branch in branches:
            name = branch["name"]
            _require(branch["type"] in ("branch", "tag") and isinstance(name, str) and 0 < len(name) <= 255
                     and name.isprintable(), "invalid deployment rule")
            policies.append({"type": branch["type"], "name": name})
        branch_fact = {"protected_branches": branch_policy["protected_branches"],
                       "custom_branch_policies": branch_policy["custom_branch_policies"],
                       "policies": sorted(policies, key=lambda value: (value["type"], value["name"]))}
    return environment, branches, fact(
        State.PRESENT, environment_id=env_id, name="production", can_admins_bypass=environment["can_admins_bypass"],
        required_reviewers=sorted(reviewers, key=lambda value: (value["type"], value["id"])),
        prevent_self_review=prevent_self, deployment_branch_policy=branch_fact,
        observed_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _actors(run: dict) -> tuple[str, str]:
    return tuple(expect_login(run[key]["login"], "Release actor") for key in ("actor", "triggering_actor"))


def _actor_facts(run: dict) -> dict:
    actors = _actors(run)
    return fact(State.PRESENT, dispatching_actor=actors[0], triggering_actor=actors[1],
                dispatching_actor_id=expect_safe_integer(run["actor"]["id"], "dispatching actor ID", minimum=1),
                triggering_actor_id=expect_safe_integer(run["triggering_actor"]["id"], "triggering actor ID", minimum=1))


def _approval_rows(reads: Reads, release: Coordinate) -> list[dict]:
    # The reviews endpoint is run-ID-scoped. Bracket it with the current
    # run coordinate so later attempts cannot be attributed to attempt one.
    _require(release.run_attempt == 1, "re-run approvals are not attempt-scoped")
    reads.run(release, FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch", main=False, current=True)
    records = reads.rows(f"/repos/{SLUG}/actions/runs/{release.run_id}/approvals")
    reads.run(release, FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch", main=False, current=True)
    return records


def _review_facts(reviews: list[dict]) -> dict:
    identities = {}
    counts = {"approved": 0, "rejected": 0}
    for review in reviews:
        state = review["state"].lower()
        _require(state in {*counts, "pending"}, "invalid production review history state")
        if state == "pending":
            continue
        production = {expect_safe_integer(env["id"], "review environment ID", minimum=1)
                      for env in review["environments"] if env["name"] == "production"}
        if not production:
            continue
        user = review["user"]
        login = expect_login(user["login"], "review login")
        user_id = expect_safe_integer(user["id"], "review user ID", minimum=1)
        counts[state] += 1
        for env_id in production:
            identities[(state, login.lower(), login, user_id, env_id)] = {
                "review_state": state, "login": login, "user_id": user_id, "environment_id": env_id,
            }
    return fact(State.PRESENT if identities else State.ABSENT, **counts,
                reviewers=[identities[key] for key in sorted(identities)])


def _approvals(approvals: list[dict], environment: dict, branches: list[dict], run: dict, policy: dict) -> dict:
    actors = _actors(run)
    owners = attestation.validate_release_owner_logins(policy["release_owner_logins"])
    protected = attestation.validate_production_environment_protection(
        environment, branches, owner_count=len(owners))
    approvers = set()
    for review in approvals:
        if review["state"].lower() != "approved":
            continue
        if not any(item["name"] == "production" and item["id"] == protected["environment_id"]
                   for item in review["environments"]):
            continue
        login = expect_login(review["user"]["login"], "production approver").lower()
        if login in owners:
            approvers.add(login)
    _require(approvers and (len(owners) < 2 or approvers - {actor.lower() for actor in actors}),
             "no eligible production approval")
    return {"environment_id": protected["environment_id"], "approvers": sorted(approvers)}


def _verify_fallback(raw: bytes, release: fixed.ReleaseRun, run: dict, snapshot: fixed.Snapshot,
                     definition: dict, provenance: dict,
                     approvals: list[dict], environment: dict, branches: list[dict],
                     artifact_created: str, sealed_at: str, release_helper_version: str) -> None:
    value = expect_members(_document(raw), {"schema", "request", "request_sha256", "release_run", "approval"},
                           "fallback authorization")
    actors = _actors(run)
    projection = snapshot.ci["dependency_policy"]
    request = attestation.validate_fallback_request(value["request"], {
        "candidate": release.candidate,
        "ci_run": snapshot.descriptor["ci_run"],
        "actor": actors[0],
        "authority": {"policy_commit": projection["commit"], "policy_sha256": projection["sha256"]},
        "fingerprints_sha256": attestation.fallback_digest(
            {**{path: definition[path] for path in FALLBACK_INVALIDATION_FILES},
             "helper_version": sha256_bytes(release_helper_version.encode("ascii"))},
            definition["eng/release-package-inventory.json"], snapshot.ci["dependency_graph"]["graph_digest"],
            projection["sha256"], provenance["definition_digest"]),
    })
    observed = expect_timestamp(value["approval"]["observed_at"], "recorded fallback observation time")
    start = expect_timestamp(run["run_started_at"], "original Release start")
    _require(start <= observed <= sealed_at <= artifact_created, "fallback observation is outside original attempt")
    # The original clock value is retained in the authenticated publisher
    # bytes. A new HTTP Date would change historical evidence, not verify it.
    date = format_datetime(datetime.fromisoformat(observed.replace("Z", "+00:00")), usegmt=True)
    expected = attestation.authorize_fallback(request, approvals, {
        "attestation_capability": snapshot.policy["attestation_capability"], "http_date": date,
        "environment_response": environment, "branch_policies": branches,
        "release_owner_logins": snapshot.policy["release_owner_logins"],
        "repository": FRONTCOMPOSER_REPOSITORY, "caller_workflow": FRONTCOMPOSER_RELEASE_WORKFLOW,
        "run_id": release.run_id, "run_attempt": release.run_attempt,
        "dispatching_actor": actors[0], "triggering_actor": actors[1],
    })
    _same(value, expected, "fallback approval does not match the independently authenticated review")


def _manifest(reads: Reads, release: fixed.ReleaseRun, artifact: Artifact, snapshot: fixed.Snapshot,
              run: dict, builds_sha: str, terminal: dict, terminal_files: dict) -> dict:
    plan = snapshot.descriptor["release_plan"]
    _require(plan is not None, "manifest cannot verify without an original release plan")
    sealed = manifest.verify_manifest(_document(terminal_files[manifest.MANIFEST_PATH]), release.candidate)
    definition = _fingerprints(reads, release.candidate)
    provenance = fixed._provenance(snapshot, snapshot.descriptor["evaluator"], builds_sha)
    start = expect_timestamp(run["run_started_at"], "original Release start")
    _require(start <= sealed["seal"]["sealed_at"] <= artifact.created_at, "manifest is outside the original attempt")
    graph_policy = snapshot.policy["trusted_identities"]
    trusted = {expect_identity(row["identity"], "prior-base trusted identity") for row in graph_policy}
    live_graph = graph.verify_live(reads, snapshot.ci["dependency_graph"], trusted, policy=snapshot.policy)
    evidence = snapshot.descriptor["evidence_files"]
    auth = terminal["attestation"]
    expected = manifest.seal_manifest(
        commit_sha=release.candidate, tag=plan["tag"], run_id=release.run_id,
        workflow_ref=manifest.FRONTCOMPOSER_WORKFLOW_REF,
        sbom_hash=sha256_bytes(snapshot.members[evidence["sbom"]]),
        benchmark_summary_hash=sha256_bytes(snapshot.members[evidence["benchmark_summary"]]),
        packages=[{
            "package_id": row["package_id"], "version": row["version"], "commit_sha": release.candidate,
            "artifact_path": row["artifact_path"], "checksum": row["checksum"], "symbol_artifact": row["symbol_artifact"],
            "symbol_checksum": row["symbol_checksum"], "sbom_component": row["package_id"],
            "attestation_status": auth["status"], "publish_status": "pending",
        } for row in snapshot.package_rows],
        release_definition_fingerprints=definition, package_set_fingerprint=definition["eng/release-package-inventory.json"],
        helper_version={"version": _historical_helper_version(reads, builds_sha),
                        "content_sha256": _helper_hash(reads, builds_sha)},
        dependency_graph=live_graph, dependency_policy=snapshot.ci["dependency_policy"],
        quality_run=snapshot.descriptor["quality_run"], attestation=auth, workflow_provenance=provenance,
        sealed_at=sealed["seal"]["sealed_at"],
    )
    _same(sealed, expected, "sealed manifest differs from independently authenticated evidence")
    _require(terminal["manifest"]["seal"] == sealed["seal"]["hash"], "publisher manifest seal mismatch")
    return sealed


def _provenance(sealed: dict, auth: dict, snapshot: fixed.Snapshot, terminal_files: dict,
                release: fixed.ReleaseRun, run: dict, builds_sha: str, approval_data, artifact: Artifact) -> None:
    provenance = sealed["workflow_provenance"]
    if auth["status"] == "attested":
        environment = {
            "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": SLUG,
            "GITHUB_WORKFLOW_REF": manifest.FRONTCOMPOSER_WORKFLOW_REF, "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_SHA": release.candidate,
            "GITHUB_RUN_ID": str(release.run_id), "GITHUB_RUN_ATTEMPT": str(release.run_attempt),
            "GITHUB_REPOSITORY_ID": str(expect_safe_integer(run["repository"]["id"], "repository ID", minimum=1)),
            "GITHUB_REPOSITORY_OWNER_ID": str(expect_safe_integer(run["repository"]["owner"]["id"], "owner ID", minimum=1)),
        }
        cryptographic_attestation.verify_frontcomposer_attestation(
            terminal_files[manifest.ATTESTED_BUNDLE], snapshot.descriptor, provenance,
            builds_execution_sha=builds_sha, environment=environment, release_package_ids=fixed._package_ids(snapshot.policy),
        )
    else:
        _require(approval_data is not None, "fallback needs authenticated production approval reads")
        approvals, environment, branches = approval_data
        _verify_fallback(terminal_files[manifest.FALLBACK_RECORD], release, run, snapshot, sealed["release_definition_fingerprints"], provenance, approvals, environment, branches,
                         artifact.created_at, sealed["seal"]["sealed_at"], sealed["helper_version"]["version"])


def _release_inventory(reads: Reads, head: str) -> list[str]:
    value = expect_members(_document(reads.blob(
        FRONTCOMPOSER_REPOSITORY, head, "eng/release-package-inventory.json", MAX_JSON,
    )), {"packages"}, "committed package inventory")
    rows = value["packages"]
    _require(isinstance(rows, list) and 0 < len(rows) <= 64, "invalid committed release package inventory")
    parsed = []
    for row in rows:
        package = repository_signature.package_id(row["package_id"])
        _require(type(row["packable"]) is bool, "invalid packable flag")
        if row["packable"]:
            parsed.append(package)
    _require(parsed and len(set(package.lower() for package in parsed)) == len(parsed),
             "empty or duplicate release package inventory")
    return sorted(parsed)


def _expected_assets(release: fixed.ReleaseRun, snapshot: fixed.Snapshot, terminal_files: dict) -> dict[str, tuple[int, str]]:
    expected = {row["asset_name"]: (row["size"], row["sha256"])
                for row in snapshot.descriptor["files"] if row["asset_name"] is not None}
    sources = {
        release.artifact_name("publication-candidate") + ".zip": snapshot.archive,
        fixed.DESCRIPTOR_NAME: snapshot.members[fixed.DESCRIPTOR_NAME],
        fixed.CI_NAME: snapshot.ci_raw,
        **{name: raw for name, raw in terminal_files.items() if name != fixed.RESULT_NAME},
    }
    _require(not expected.keys() & sources.keys(), "asset names collide with mandatory evidence")
    expected.update({name: (len(raw), sha256_bytes(raw)) for name, raw in sources.items()})
    return expected


def _github_release(reads: Reads, tag: str) -> dict | None:
    root = f"/repos/{SLUG}/releases"
    found = reads.obj(f"{root}/tags/{quote(tag, safe='')}", missing=True)
    if found is not None:
        _require(found["tag_name"] == tag, "provider returned a different Release tag")
        return found
    # The tag lookup does not prove that a draft is absent.
    rows = reads.rows(root + "?per_page=100")
    matches = [row for row in rows if row["tag_name"] == tag]
    _require(len(matches) <= 1, "duplicate GitHub Releases for selected tag")
    if matches:
        return matches[0]
    return None


def _check_assets(session, release_id: int, expected: dict | None) -> None:
    root = f"/repos/{SLUG}/releases"
    rows = session.reads.rows(f"{root}/{release_id}/assets?per_page=100")
    seen_ids, seen_names = set(), set()
    for row in rows:
        asset_id = expect_safe_integer(row["id"], "asset ID", minimum=1)
        name = expect_asset_name(row["name"], "published asset name")
        size = expect_safe_integer(row["size"], "published asset size")
        _require(row["state"] == "uploaded" and asset_id not in seen_ids and name.lower() not in seen_names,
                 "invalid or duplicate asset inventory")
        seen_ids.add(asset_id)
        seen_names.add(name.lower())
        claimed = row.get("digest")
        digest = None
        if claimed is not None:
            _require(isinstance(claimed, str) and claimed.startswith("sha256:"), "invalid asset digest")
            digest = expect_sha256(claimed.removeprefix("sha256:"), "published asset digest")
        observed = fact(State.PRESENT, name=name, asset_id=asset_id, size=size, api_sha256=digest,
                        sha256=None, matches_original=None)
        session.facts["assets"].append(observed)
        if expected is not None and name in expected:
            original_size, original_hash = expected[name]
            def check():
                response = session.reads.github(f"{root}/assets/{asset_id}", binary=True,
                                                limit=min(original_size, RAW_LIMIT))
                actual = sha256_bytes(response.body)
                observed["sha256"] = actual
                observed["matches_original"] = (len(response.body) == size == original_size
                                                 and actual == original_hash and digest in (None, actual))
                _require(observed["matches_original"], "published asset bytes differ")
                return True
            session.capture("asset-bytes", check)
    if expected is not None:
        actual = {row["name"] for row in session.facts["assets"]}
        for name in sorted(set(expected) - actual):
            session.facts["assets"].append(fact(State.ABSENT, name=name))
        _require(actual == set(expected), "published asset inventory differs from the original release")


def _external(session, version: str, package_ids: list[str] | None, snapshot: fixed.Snapshot | None,
              terminal: dict | None, terminal_files: dict, *, expected_publication: bool,
              possible_activity: bool) -> None:
    facts, reads = session.facts, session.reads
    tag_name = "v" + version
    facts["external_version"] = version

    def inspect_release():
        row = _github_release(reads, tag_name)
        if row is None:
            # The read-only token cannot see drafts. This is only absence
            # from the visible Release listing, not absence of a draft.
            facts["github_release"] = fact(State.ABSENT, scope="visible")
            _require(not expected_publication, "successful publisher has no GitHub Release")
            return True
        release_id = expect_safe_integer(row["id"], "GitHub Release ID", minimum=1)
        _require(type(row["draft"]) is bool and type(row["prerelease"]) is bool
                 and type(row["immutable"]) is bool, "invalid GitHub Release state")
        facts["github_release"] = fact(State.PRESENT, release_id=release_id, tag=tag_name,
                                       draft=row["draft"], prerelease=row["prerelease"], immutable=row["immutable"])
        if row["draft"]:
            facts["github_draft"] = fact(State.PRESENT, release_id=release_id, tag=tag_name)
        expected = (_expected_assets(session.release_run, snapshot, terminal_files)
                    if snapshot is not None and snapshot.descriptor["release_plan"] is not None
                    and snapshot.descriptor["release_plan"]["version"] == version
                    and terminal is not None and terminal["manifest"] is not None
                    and all(item["state"] == State.PRESENT for item in facts["publisher_auxiliary"]["members"].values())
                    else None)
        session.capture("asset-inventory", lambda: _check_assets(session, release_id, expected))
        if terminal is not None and terminal["github_release_id"] is not None:
            _require(release_id == terminal["github_release_id"], "GitHub Release ID differs from publisher receipt")
        if expected_publication:
            _require(not row["draft"] and row["immutable"] and row["prerelease"] == ("-" in version),
                     "GitHub Release is not the final immutable version")
            _require(expected is not None, "immutable Release cannot be compared to an incomplete original inventory")
            receipt = [{"name": name, "size": size, "sha256": digest}
                       for name, (size, digest) in sorted(expected.items())]
            _require(terminal is not None and terminal["github_release_id"] == release_id
                     and terminal["assets"] == receipt, "terminal receipt differs from original asset bytes")
        return True

    def inspect_tag():
        commit = reads.tag(tag_name)
        if commit is None:
            facts["github_tag"] = fact(State.ABSENT)
            _require(not expected_publication, "successful publisher has no GitHub tag")
            return True
        facts["github_tag"] = fact(State.PRESENT, tag=tag_name, commit=commit)
        _require(commit == session.release.head_sha, "selected GitHub tag targets a different candidate")
        return True

    session.capture("github-release", inspect_release)
    session.capture("github-tag", inspect_tag)
    originals = {row["package_id"]: row for row in snapshot.package_rows} if snapshot is not None else {}
    if package_ids is not None:
        for package in package_ids:
            observed = fact(package_id=package, version=version)
            facts["packages"].append(observed)
            def inspect_package():
                payload = reads.nuget(package, version)
                if payload is None:
                    observed["state"] = State.ABSENT
                    _require(not expected_publication, "successful publisher has missing NuGet bytes")
                    return True
                observed.update(state=State.PRESENT, sha256=sha256_bytes(payload), signer=None, matches_original=None)

                original = originals.get(package)
                if original is not None and original["version"] == version:
                    def compare_members():
                        observed["matches_original"] = repository_signature.compare_members(
                            snapshot.members[original["artifact_path"]], payload, package, version)
                        _require(observed["matches_original"], "NuGet members differ from original")
                    session.capture("nuget-members", compare_members)
                def signature():
                    observed["signer"] = repository_signature.verify(payload, package, version)
                session.capture("nuget-signature", signature)
                if expected_publication:
                    _require(observed["matches_original"] is True, "NuGet bytes not authenticated against original")
                return True
            session.capture("nuget-package", inspect_package)
    observed = [facts["github_tag"], facts["github_release"], *facts["packages"]]
    if any(item["state"] == State.PRESENT for item in observed):
        facts["external_effects"] = State.PRESENT
    elif package_ids is not None and all(item["state"] == State.ABSENT for item in observed):
        facts["visible_external_effects"] = State.ABSENT
        if not possible_activity:
            facts["external_effects"] = State.ABSENT
    if facts["external_effects"] == State.PRESENT:
        facts["visible_external_effects"] = State.PRESENT
    if expected_publication:
        if facts["external_effects"] != State.PRESENT:
            session.add("external-publication-not-verified")
    elif facts["external_effects"] != State.ABSENT:
        session.add("external-absence-not-verified")


class Observation:
    def __init__(self, reads: Reads, verification: Verification | None, release: Coordinate, *, originals=None):
        self.reads, self.release = reads, release
        self.originals = originals
        self.release_run = fixed.ReleaseRun(release.head_sha, release.run_id, release.run_attempt)
        self.facts = {
            "verification": fact(run=verification.run.output(STAGE_WORKFLOW)) if verification else fact(),
            "release": fact(run=release.output(FRONTCOMPOSER_RELEASE_WORKFLOW)),
            "historical_policy": fact(),
            "ci": fact(),
            "quality": fact(),
            "artifacts": {role: fact() for role in ROLES},
            "handoff": fact(),
            "publication_started": State.UNKNOWN,
            "marker": fact(),
            "publisher": fact(),
            "publisher_auxiliary": fact(),
            "actors": fact(),
            "environment_protection": fact(),
            "approval": fact(),
            "production_reviews": fact(),
            "manifest": fact(),
            "provenance": fact(),
            "github_release": fact(),
            "github_draft": fact(),
            "github_tag": fact(),
            "assets": [],
            "packages": [],
            "external_version": None,
            "visible_external_effects": State.UNKNOWN,
            "external_effects": State.UNKNOWN,
            "problems": [],
        }

    def add(self, code: str) -> None:
        if code not in self.facts["problems"]:
            self.facts["problems"].append(code)

    def capture(self, code: str, operation):
        try:
            return operation()
        except Unavailable:
            self.add(code + "-unavailable")
        except _DATA_ERRORS:
            self.add(code + "-invalid")
        return None

    def collect_artifacts(self, run: dict, jobs: dict) -> dict:
        reads, release, facts = self.reads, self.release, self.facts
        listing = self.capture("release-artifact-inventory", lambda: reads.artifacts(release))
        if self.originals is not None:
            self.originals.release_artifacts = listing
        if listing is None:
            return {}
        names = {role: _artifact_name(values[0], release) for role, values in ROLES.items()}
        expected = set(names.values())
        indexed: dict[str, list[dict]] = {}
        ids = {}
        inventory_valid = True
        for row in listing:
            try:
                name = expect_asset_name(row["name"], "Release artifact name")
                artifact_id = expect_safe_integer(row["id"], "Release artifact ID", minimum=1)
                ids[artifact_id] = 1 + ids.get(artifact_id, 0)
                indexed.setdefault(name.lower(), []).append(row)
                if name not in expected:
                    inventory_valid = False
            except _DATA_ERRORS:
                inventory_valid = False
        if not inventory_valid or any(len(rows) != 1 for rows in indexed.values()) or any(v != 1 for v in ids.values()):
            self.add("release-artifact-inventory-invalid")
        complete = (sum(len(rows) for rows in indexed.values()) == len(listing)
                    and not any(len(rows) != 1 for rows in indexed.values()) and not any(v != 1 for v in ids.values()))
        artifacts = {}
        for role, name in names.items():
            rows = indexed.get(name.lower(), [])
            if not rows:
                if inventory_valid:
                    facts["artifacts"][role] = fact(State.ABSENT)
                # Other exact run-attempt artifacts in the run-ID listing can
                # break v3 compliance without preventing this absence check.
                if self.originals is not None and complete:
                    self.originals.missing_artifact(role, "not-produced", "complete-release-artifact-list")
                continue
            def load():
                _require(len(rows) == 1 and rows[0]["name"] == name and ids[rows[0]["id"]] == 1,
                         "artifact name or identity is not unique")
                _, producer, step, limit = ROLES[role]
                raw = None
                if self.originals is not None:
                    raw = self.originals.fetch(role, reads, rows[0], release, run, limit)
                    if role in ("marker", "publisher"):
                        _require(self.originals.publisher_source, "publisher reusable is not authenticated")
                job = _unique_job(jobs, producer)
                start = expect_timestamp(job["started_at"], "producer start")
                if role in ("candidate", "handoff"):
                    _require(job["conclusion"] == "success", "artifact production job did not succeed")
                if step:
                    _upload_succeeded(job, step)
                artifact = reads.artifact(rows[0], release, run, start)
                if self.originals is None:
                    raw = reads.archive(artifact, limit)
                else:
                    end = expect_timestamp(job["completed_at"], "producer completion")
                    _require(artifact.created_at <= end and sha256_bytes(raw) == artifact.digest,
                             "archive time or digest differs from its producing attempt")
                    self.originals.inspect(role, release, raw, jobs, run, artifact)
                facts["artifacts"][role] = fact(State.PRESENT, **artifact.output())
                return artifact, raw
            result = self.capture(role + "-artifact", load)
            if result is not None:
                artifacts[role] = result
        return artifacts

    def _review_context(self) -> tuple[tuple[dict, list[dict], dict] | None, list[dict] | None]:
        environment = self.capture("production-environment", lambda: _environment(self.reads))
        if environment is not None:
            self.facts["environment_protection"] = environment[2]
        reviews = self.capture("production-reviews", lambda: _approval_rows(self.reads, self.release))
        if reviews is not None:
            observed = self.capture("production-reviews", lambda: _review_facts(reviews))
            if observed is not None:
                self.facts["production_reviews"] = observed
            else:
                reviews = None
        return environment, reviews

    def run(self, verification: Verification) -> dict:
        facts, release, reads = self.facts, self.release, self.reads
        stage = self.capture("verification-policy", lambda: verify_stage(reads, verification, release))
        if stage is None:
            return facts
        stage_facts, policy = stage
        facts["verification"] = fact(State.PRESENT, **stage_facts)
        run = self.capture("release-run", lambda: reads.run(release, FRONTCOMPOSER_RELEASE_WORKFLOW,
                                                            "workflow_dispatch", main=False))
        return self.acquire(run, policy) if run is not None else facts

    def acquire(self, run: dict, stage_policy: dict | None) -> dict:
        """Observe an already authenticated original attempt, after the caller's own stage gate."""
        facts, release, reads = self.facts, self.release, self.reads
        self.stage_policy = stage_policy
        conclusion = run.get("conclusion")
        conclusions = API_CONCLUSIONS if self.originals is not None else VALID_CONCLUSIONS
        if conclusion not in conclusions - {"skipped"}:
            self.add("release-conclusion-invalid")
        facts["release"] = fact(State.PRESENT, run=release.output(FRONTCOMPOSER_RELEASE_WORKFLOW),
                                on_main=run["head_branch"] == "main",
                                conclusion=conclusion if conclusion in conclusions else None)
        actors = self.capture("release-actors", lambda: _actor_facts(run))
        if actors is not None:
            facts["actors"] = actors
        if release.run_attempt != 1:
            self.add("release-rerun-ineligible")
        jobs, malformed = self.capture("release-jobs", lambda: _job_map(
            reads.jobs(release), release, recovery=self.originals is not None)) or ({}, True)
        if malformed or any(len(rows) != 1 for rows in jobs.values()) or (
                run["head_branch"] == "main" and not set(jobs) <= {*JOB_NAMES.values(), EMITTER_JOB, "release"}):
            self.add("release-job-topology-invalid")
        # These individual job observations do not depend on the handoff.
        facts["release"]["jobs"] = {name: rows[0]["conclusion"] for name, rows in jobs.items()
                                    if len(rows) == 1 and name in {*JOB_NAMES.values(), EMITTER_JOB, "release"}}
        if self.originals is not None and (run.get("referenced_workflows") or
                facts["release"]["jobs"].get(PUBLISHER_JOB) not in (None, "skipped")):
            def authenticate_publisher_source():
                _called_workflow(run, _release_reusable(release))
                return True
            self.originals.publisher_source = bool(self.capture("release-reusable", authenticate_publisher_source))
        artifacts = self.collect_artifacts(run, jobs)
        marker, terminal, terminal_files, receipt, ci_copy = None, None, {}, None, None
        if "marker" in artifacts:
            artifact, raw = artifacts["marker"]

            def read_marker():
                marker_raw, checked = handoff.authenticate_marker_archive(raw, artifact.digest)
                _require(checked["candidate"] == release.head_sha and checked["release_run"] == self.release_run.coordinate(),
                         "marker is bound to another Release")
                start = expect_timestamp(_unique_job(jobs, PUBLISHER_JOB)["started_at"], "publisher start")
                _require(start <= checked["started_at"] <= artifact.created_at, "marker is outside the producing job")
                facts["marker"] = fact(State.PRESENT, **checked, sha256=sha256_bytes(marker_raw))
                facts["publication_started"] = State.PRESENT
                if self.originals is not None:
                    self.originals.accept("marker")
                return checked

            marker = self.capture("marker", read_marker)
        elif facts["artifacts"]["marker"]["state"] == State.ABSENT:
            facts["marker"] = fact(State.ABSENT)
            facts["publication_started"] = State.ABSENT
        if "publisher" in artifacts:
            artifact, raw = artifacts["publisher"]
            publisher = self.capture("publisher", lambda: _publisher(raw, self.release_run))
            if publisher is not None:
                terminal, terminal_files, auxiliary = publisher
                facts["publisher"] = fact(State.PRESENT, **terminal, result_sha256=sha256_bytes(
                    terminal_files[fixed.RESULT_NAME]))
                facts["publisher_auxiliary"] = fact(State.PRESENT, **auxiliary)
                if self.originals is not None:
                    self.originals.publisher(terminal, auxiliary)
                if auxiliary["unexpected_members"]:
                    self.add("publisher-auxiliary-inventory-invalid")
                for name, value in auxiliary["members"].items():
                    if value["claimed"] and value["state"] != State.PRESENT:
                        suffix = "missing" if value["state"] == State.ABSENT else "invalid"
                        self.add(f"publisher-{name}-{suffix}")
        elif facts["artifacts"]["publisher"]["state"] == State.ABSENT:
            facts["publisher"] = fact(State.ABSENT)
            if facts["release"]["jobs"].get(PUBLISHER_JOB) == "success" or marker is not None:
                self.add("required-publisher-artifact-missing")
        if "handoff" in artifacts:
            artifact, raw = artifacts["handoff"]
            observed = self.capture("handoff", lambda: _handoff(raw, release, jobs, run))
            if observed is not None:
                receipt, ci_copy = observed
                if self.originals is not None:
                    self.originals.accept("handoff")
                    if ci_copy is not None:
                        if self.capture("ci-copy-binding", lambda: self.originals.check_copy(receipt, ci_copy, release)):
                            self.originals.handoff_claim = receipt["release"]
                        else:
                            self.originals.quarantine("handoff")
                gate = receipt.get("release", receipt).get("publish_gate_variable")
                # Keep the actual Release literal without transporting an
                # arbitrary-length or control-bearing provider field.
                if gate is not None and (len(gate) > 1024 or not gate.isprintable()):
                    self.add("publish-gate-literal-invalid")
                    gate = None
                facts["handoff"] = fact(State.PRESENT, schema=receipt["schema"],
                                        job_results=receipt["release_run"]["job_results"], publish_gate_variable=gate)
        elif facts["artifacts"]["handoff"]["state"] == State.ABSENT:
            facts["handoff"] = fact(State.ABSENT)
            self.add("required-handoff-artifact-missing")

        independent_candidate = None
        if "candidate" in artifacts:
            artifact, raw = artifacts["candidate"]

            def read_descriptor():
                files = {item.name: item.payload for item in scan_archive(raw)}
                doc = descriptor.validate_descriptor(_document(files[fixed.DESCRIPTOR_NAME]), files)
                _require(doc["release_run"] == self.release_run.coordinate() and doc["candidate"] == release.head_sha,
                         "candidate archive binds a different Release")
                if self.originals is not None:
                    self.originals.plan = doc["release_plan"] is not None
                    self.originals.accept("candidate")
                    self.originals.accept("descriptor")
                return doc, sha256_bytes(files[fixed.DESCRIPTOR_NAME])

            independent_candidate = self.capture("candidate-descriptor", read_descriptor)
        elif (facts["artifacts"]["candidate"]["state"] == State.ABSENT
              and facts["release"]["jobs"].get(JOB_NAMES["build-publication-candidate"]) == "success"):
            self.add("required-candidate-artifact-missing")

        review_context = self._review_context()
        if run["head_branch"] != "main":
            # Never read an off-main caller or its commit tree. Only the
            # authenticated no-publication shape may be a valid deferral.
            allowed = receipt is not None and ci_copy is None and not any(
                role in artifacts for role in ("marker", "publisher", "candidate"))
            if not allowed or receipt["release_run"]["job_results"]["release"] != "skipped":
                self.add("off-main-release-ineligible")
            if receipt is not None and ci_copy is None:
                self.add("deferred-proof-inconclusive")
            return facts
        return self.bind(run, jobs, artifacts, receipt, ci_copy, independent_candidate, marker, terminal, terminal_files,
                         review_context)

    def bind(self, run: dict, jobs: dict, artifacts: dict, receipt: dict | None, ci_copy: bytes | None,
             independent_candidate, marker: dict | None, terminal: dict | None, terminal_files: dict,
             review_context) -> dict:
        reads, release, facts = self.reads, self.release, self.facts
        descriptor_doc, descriptor_hash = independent_candidate or (None, None)
        builder_plan = descriptor_doc["release_plan"] if descriptor_doc else None
        publisher_job = facts["release"]["jobs"].get(PUBLISHER_JOB)
        if receipt is not None and receipt["release_run"]["job_results"]["release"] == "skipped":
            publisher_job = "skipped"
            facts["release"]["publisher_conclusion"] = "skipped"
        elif publisher_job is not None:
            facts["release"]["publisher_conclusion"] = publisher_job
        selected_reusable = _release_reusable(release)
        def prove_called_workflow():
            required = publisher_job not in (None, "skipped")
            _called_workflow(run, selected_reusable, required=required)
            if required:
                facts["release"]["called_workflow"] = selected_reusable
            return True
        called_workflow_ok = self.capture("release-reusable", prove_called_workflow)
        if self.originals is not None and not self.originals.publisher_source:
            publisher_job = None
            facts["release"].pop("publisher_conclusion", None)
            self.originals.handoff_claim = {}
        gate = facts["handoff"].get("publish_gate_variable")
        release_claim = receipt["release"] if receipt is not None and ci_copy is not None else None
        enabled_success = publisher_job == "success" and gate == "true" and (
            builder_plan is not None or (release_claim is not None and release_claim["version"] is not None))
        if enabled_success and marker is None:
            self.add("required-marker-artifact-missing")
            facts["publication_started"] = State.UNKNOWN
        if enabled_success and (terminal is None or not terminal["published"] or release_claim is None
                                or not release_claim["published"]):
            self.add("publisher-success-without-publication")

        if facts["publication_started"] == State.ABSENT and PUBLISHER_JOB in jobs:
            # A completed upload step with no visible artifact is not proof
            # that publication never started.
            step_name = ROLES["marker"][2]
            if any(step.get("name") == step_name and step.get("conclusion") == "success"
                   for job in jobs[PUBLISHER_JOB] for step in (job.get("steps") or []) if isinstance(step, dict)):
                facts["publication_started"] = State.UNKNOWN
                facts["marker"] = fact()
                self.add("required-marker-artifact-missing")
        if marker is not None and publisher_job == "skipped":
            self.add("marker-contradicts-publisher-job")
        if terminal is not None:
            if marker is not None and not terminal["publication_started"]:
                self.add("publisher-result-contradicts-marker")
            if terminal["publication_started"] and marker is None:
                self.add("required-marker-artifact-missing")
                facts["publication_started"] = State.UNKNOWN
            if terminal["published"] != (marker is not None and publisher_job == "success"):
                self.add("publisher-result-contradicts-jobs")
        if marker is not None and builder_plan is not None and marker["version"] != builder_plan["version"]:
            self.add("marker-contradicts-candidate-plan")
        if marker is not None and descriptor_doc is not None and builder_plan is None:
            self.add("marker-contradicts-candidate-plan")

        ci_binding, quality_selection, evaluator = None, None, None
        def source_selection_deadline():
            selected = _unique_job(jobs, JOB_NAMES["verify-source"])
            start = expect_timestamp(selected["started_at"], "Release source-selection start")
            deadline = expect_timestamp(selected["completed_at"], "Release source-selection completion")
            _require(expect_timestamp(run["run_started_at"], "Release start") <= start <= deadline,
                     "invalid Release source-selection time")
            return deadline
        deadline = (self.capture("release-source-selection", source_selection_deadline)
                    if receipt is not None or descriptor_doc is not None else None)
        if receipt is not None and ci_copy is None:
            if "marker" in artifacts or "publisher" in artifacts or "candidate" in artifacts:
                self.add("deferred-handoff-contradicts-release-artifacts")
            if deadline is not None and self.capture("deferred-ci-absence", lambda: (_deferred_ci(
                    reads, release, deadline, self.originals), True)[1]):
                facts["ci"] = fact(State.ABSENT)
        elif receipt is not None:
            ci_binding, quality_selection, evaluator = receipt["ci_handoff"], receipt["quality_run"], receipt["evaluator"]
            if self.originals is not None and descriptor_doc is not None:
                candidate_ci = {**descriptor_doc["ci_run"], "evidence_sha256": descriptor_doc["ci_handoff_sha256"]}
                if candidate_ci != ci_binding:
                    self.add("handoff-ci-selection-mismatch")
                    self.originals.quarantine("handoff")
                    ci_binding, quality_selection = candidate_ci, descriptor_doc["quality_run"]
        elif descriptor_doc is not None:
            # A missing emitter archive remains a verification failure. The
            # candidate still supplies coordinates for independently reading CI.
            ci_binding = {**descriptor_doc["ci_run"], "evidence_sha256": descriptor_doc["ci_handoff_sha256"]}
            quality_selection, evaluator = descriptor_doc["quality_run"], descriptor_doc["evaluator"]

        def compare_receipt():
            release_claim = receipt["release"]
            version, tag = release_claim["version"], release_claim["tag"]
            if version is not None:
                _require(tag == "v" + expect_version(version, "handoff version"), "invalid handoff version or tag")
            else:
                _require(tag is None, "handoff tag without version")
            if descriptor_doc is not None:
                _require((version, tag) == ((builder_plan["version"], builder_plan["tag"]) if builder_plan
                                            else (None, None)), "handoff release plan differs from candidate")
                _same(receipt["evaluator"], descriptor_doc["evaluator"], "handoff evaluator differs from candidate")
            if release_claim["publish_gate_variable"] != "true":
                _require(publisher_job == "skipped" and marker is None,
                         "publisher ran without the exact enabled release gate")
            if marker is not None:
                _require(marker["version"] == version and release_claim["publication_started"],
                         "handoff contradicts authenticated start")
            _require(release_claim["publication_started"] == (marker is not None)
                     and release_claim["published"] == (marker is not None and publisher_job == "success"),
                     "handoff contradicts original jobs or marker")

            for role, field, digest_key in (
                ("candidate", "publication_candidate", "descriptor_sha256"),
                ("marker", "publication_started_artifact", None),
                ("publisher", "publisher_evidence", "result_sha256"),
            ):
                if role not in artifacts:
                    _require(receipt[field] is None, "handoff references missing Release artifact")
                    continue
                actual = artifacts[role][0].output()
                if digest_key is not None:
                    actual.update(run_id=release.run_id, run_attempt=release.run_attempt)
                    actual[digest_key] = descriptor_hash if role == "candidate" else facts["publisher"].get(digest_key)
                _same(receipt[field], actual, "handoff Release artifact differs from original")
            if terminal is not None:
                for key in ("github_release_id", "publication_started", "published"):
                    _same(release_claim[key], terminal[key], "handoff release fields differ from publisher artifact")
                for key in ("prepublication_denial", "manifest", "attestation", "assets"):
                    _same(receipt[key], terminal[key], "handoff differs from the terminal publisher evidence")
            else:
                _require(not (receipt["manifest"] or receipt["attestation"] or receipt["assets"]
                              or receipt["prepublication_denial"] or release_claim["github_release_id"]),
                         "handoff claims unavailable publisher evidence")
            return True

        if receipt is not None and ci_copy is not None:
            handoff_bindings = self.capture("handoff-bindings", compare_receipt)
            if self.originals is not None and not handoff_bindings:
                self.originals.quarantine("handoff")
        ci, policy, builds_sha, original_snapshot = None, None, None, None
        ci_required = (receipt is not None and ci_copy is not None) or (receipt is None and descriptor_doc is not None)
        ci_read = (self.capture("ci-handoff", lambda: _read_ci(reads, release, ci_binding, deadline, self.originals))
                   if ci_required and deadline is not None else None)
        if ci_read is not None:
            ci, ci_artifact, raw_ci, ci_completed_at = ci_read
            if self.originals is not None:
                self.originals.accept_ci(raw_ci, ci)
            facts["ci"] = fact(State.PRESENT, run={**ci["run"]}, evidence_sha256=ci["evidence_sha256"],
                               artifact=ci_artifact.output(), copy_matches=None, completed_at=ci_completed_at)
            if ci_copy is not None:
                facts["ci"]["copy_matches"] = raw_ci == ci_copy
                if raw_ci != ci_copy:
                    self.add("ci-normative-copy-mismatch")
                    if self.originals is not None:
                        self.originals.quarantine("handoff")
            def historical_policy():
                projection, document, raw_policy = _policy(reads, ci["dependency_policy"]["commit"])
                _same(projection, ci["dependency_policy"], "CI policy projection differs from committed bytes")
                return projection, document, raw_policy
            selected = self.capture("historical-policy", historical_policy)
            if selected is not None:
                projection, policy, raw_policy = selected
                facts["historical_policy"] = fact(State.PRESENT, policy=projection)
                if receipt is not None and receipt["dependency_policy"] != projection:
                    self.add("handoff-policy-mismatch")
                if evaluator is not None and called_workflow_ok:
                    matched = self.capture("historical-evaluators", lambda: _historical_evaluators(
                        reads, ci, evaluator, policy))
                    if matched is not None:
                        builds_sha, release_row, ci_row = matched
                        facts["historical_policy"].update(
                            builds_execution_sha=builds_sha, release_closure_sha256=release_row["closure_digest"],
                            ci_closure_sha256=ci_row["closure_digest"], release_evaluator=evaluator,
                            ci_evaluator=ci["evaluator"])
        elif ci_required:
            self.add("original-ci-not-verified")
            if self.originals is not None and evaluator is not None and self.originals.publisher_source:
                # A missing independent CI archive cannot authorize the
                # historical closure. It also must not conceal a readily
                # observable contradiction in the committed Release policy.
                declared = (descriptor_doc or receipt)["dependency_policy"]
                def check_historical_release():
                    base = declared["commit"]
                    reads.first_parent_base(FRONTCOMPOSER_REPOSITORY, base, release.head_sha)
                    projection, prior_policy, _ = _policy(reads, base)
                    _same(projection, declared, "declared historical policy differs from committed bytes")
                    _historical_release(reads, base, evaluator, prior_policy)
                self.capture("historical-release", check_historical_release)

        if self.originals is not None and (
            (evaluator is not None and any(evaluator["reusable"].get(key) != value
                                            for key, value in selected_reusable.items()))
            or (receipt is not None and ci_copy is not None and descriptor_doc is not None
                and (receipt["evaluator"] != descriptor_doc["evaluator"]
                     or receipt["dependency_policy"] != descriptor_doc["dependency_policy"]))
            or any(problem in facts["problems"] for problem in (
                "historical-policy-invalid", "historical-evaluators-invalid", "historical-release-invalid",
                "handoff-policy-mismatch"))
        ):
            self.add("publisher-historical-closure-contradiction")
            self.originals.reject_publisher()
            facts["release"].pop("publisher_conclusion", None)
            for role in ("marker", "publisher", "publisher_auxiliary"):
                facts[role] = fact()
            for role in ("marker", "publisher"):
                if role in artifacts:
                    facts["artifacts"][role] = fact()
            facts["publication_started"] = State.UNKNOWN
            marker, terminal, terminal_files, publisher_job, enabled_success = None, None, {}, None, False

        quality = None
        if quality_selection is not None:
            def quality_run():
                normalized = descriptor.validate_quality_run(quality_selection, candidate=release.head_sha)
                _require(normalized["repository"] == FRONTCOMPOSER_REPOSITORY, "wrong quality repository")
                coordinate = Coordinate(normalized["run_id"], normalized["run_attempt"], release.head_sha)
                response = reads.run(coordinate, normalized["workflow_path"], "push")
                _require(response["conclusion"] == "success", "original quality run was not successful")
                _require(deadline is not None, "original Release source-selection deadline not authenticated")
                return normalized, _completed_by(response, deadline)
            selected_quality = self.capture("quality-run", quality_run)
            if selected_quality is not None:
                quality, completed_at = selected_quality
                facts["quality"] = fact(State.PRESENT, run=quality, completed_at=completed_at)
        elif ci_required:
            self.add("quality-run-not-selected")
        if ci_read is not None and policy is not None and quality is not None and "candidate" in artifacts:
            source, raw = artifacts["candidate"]
            original_snapshot = self.capture("candidate-bindings", lambda: fixed.verify_publication_candidate(
                run=self.release_run, archive=raw, archive_sha256=source.digest, ci_raw=raw_ci,
                ci_sha256=ci["evidence_sha256"], ci_run={key: ci["run"][key] for key in (
                    "repository", "workflow_path", "run_id", "run_attempt")},
                quality_run=quality, policy_projection=projection, policy_raw=raw_policy,
            ))
        approvals = None
        environment, reviews = review_context
        if marker is not None or publisher_job not in (None, "skipped"):
            owner_policy = policy
            if owner_policy is None and facts["ci"]["state"] == State.ABSENT:
                owner_policy = self.stage_policy
            if owner_policy is None:
                self.add("original-approval-policy-inconclusive")
            elif reviews is not None and environment is not None:
                env, branch, environment_fact = environment
                def collect_approvals():
                    facts["approval"] = fact(State.PRESENT, **_approvals(reviews, env, branch, run, owner_policy),
                                             observed_at=environment_fact["observed_at"])
                    return reviews, env, branch
                approvals = self.capture("production-approval", collect_approvals)
        if terminal is not None and terminal["manifest"] is not None and original_snapshot is not None and builds_sha:
            artifact = artifacts["publisher"][0]
            checked = self.capture("manifest", lambda: _manifest(
                reads, self.release_run, artifact, original_snapshot, run, builds_sha, terminal, terminal_files))
            if checked is not None:
                if self.originals is not None:
                    self.originals.accept("manifest")
                facts["manifest"] = fact(State.PRESENT, **terminal["manifest"])
                auth = terminal["attestation"]
                def inspect_provenance():
                    _provenance(checked, auth, original_snapshot, terminal_files, self.release_run, run,
                                builds_sha, approvals, artifact)
                    facts["provenance"] = fact(State.PRESENT, **auth, workflow_provenance=checked["workflow_provenance"])
                    if self.originals is not None:
                        self.originals.accept("authorization")
                self.capture("authorized-provenance", inspect_provenance)
        elif marker is not None or (terminal and terminal["published"]):
            self.add("original-manifest-not-verified")

        version = None
        if marker is not None:
            version = marker["version"]
        elif builder_plan is not None:
            version = builder_plan["version"]
        elif terminal is not None and terminal["manifest"] is not None:
            def terminal_version():
                checked = manifest.verify_manifest(_document(terminal_files[manifest.MANIFEST_PATH]), release.head_sha)
                _require(checked["run_id"] == release.run_id, "terminal manifest refers to another run")
                return checked["tag"][1:]
            version = self.capture("publisher-version", terminal_version)
        elif (receipt is not None and ci_copy is not None and receipt["release"]["version"] is not None
              and (self.originals is None or self.originals.handoff_claim)):
            version = self.capture("handoff-version", lambda: expect_version(receipt["release"]["version"], "version"))
        expected_publication = enabled_success or (marker is not None and publisher_job == "success")
        possible_activity = (publisher_job != "skipped" or marker is not None
                             or bool(terminal and (terminal["publication_started"] or terminal["published"]))
                             or bool(facts["production_reviews"].get("approved")))
        if version is not None:
            def packages():
                # On loss of the original CI/archive, the exact authenticated
                # Release head still supplies the package destination inventory.
                # This is used only for external observation, never admission.
                inventory = _release_inventory(reads, release.head_sha)
                if policy is not None:
                    selected = [repository_signature.package_id(item) for item in fixed._package_ids(policy)]
                    _require(inventory == selected, "committed destinations differ from original policy")
                return inventory
            package_ids = self.capture("package-destinations", packages)
            _external(self, version, package_ids, original_snapshot, terminal, terminal_files,
                      expected_publication=expected_publication, possible_activity=possible_activity)
        elif possible_activity:
            self.add("external-destinations-inconclusive")
        if receipt is not None and ci_copy is None and (
                facts["external_effects"] != State.ABSENT
                or facts["production_reviews"]["state"] == State.UNKNOWN
                or facts["environment_protection"]["state"] == State.UNKNOWN):
            self.add("deferred-proof-inconclusive")
        if marker is None and facts["external_effects"] == State.PRESENT:
            self.add("external-bytes-without-authenticated-start")
        return facts


def verify(reads: Reads, verification: Verification, release: Coordinate) -> dict:
    """Return bounded independent observations, never a disposition or a ledger row."""
    observation = Observation(reads, verification, release)
    result = observation.run(verification)
    result["problems"].sort()
    return result
