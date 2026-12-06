"""Candidate-free, protected incident-recovery action. No hosted clearance adapter."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys
from typing import Protocol

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from attestation import validate_release_owner_logins
from canonical import (ContractError, canonical_bytes, expect_commit, expect_login,
                       expect_safe_integer, parse_json, sha256_bytes)
from descriptor import BUILDS_REPOSITORY
from incident_recovery import Attempt, ROOT, REPOSITORY, RUNS, WORKFLOW, authenticate_original, build, collect, require
from incident_recovery_store import Store, prior_inventory
import post_release as observation
from post_release_reads import Coordinate, NetworkReads, Reads


ACTION_PATH = "Github/preserve-release-incident/action.yml"
SLUG = observation.SLUG
LINEAGE = observation.LINEAGE


@dataclass(frozen=True)
class Recovery:
    run: Coordinate
    builds_sha: str
    repository_id: int
    owner_id: int
    dispatcher: str
    dispatcher_id: int
    trigger: str

    def __post_init__(self):
        expect_commit(self.builds_sha, "recovery action pin")
        expect_safe_integer(self.repository_id, "repository ID", minimum=1)
        expect_safe_integer(self.owner_id, "repository owner ID", minimum=1)
        expect_safe_integer(self.dispatcher_id, "dispatcher ID", minimum=1)
        expect_login(self.dispatcher, "dispatcher")
        expect_login(self.trigger, "triggering actor")
        # GitHub's review endpoint is run-ID-scoped. It cannot prove a new
        # approval was granted specifically to a recovery rerun.
        require(self.run.run_attempt == 1, "recovery rerun approval cannot be attributed to this attempt")


@dataclass(frozen=True)
class ClearanceScope:
    """The trusted adapter must approve this exact immutable audience and byte inventory."""

    repository: str
    repository_id: int
    visibility: str
    tag: str
    candidate: str
    assets: tuple[tuple[str, int, str], ...]


@dataclass(frozen=True)
class Clearance:
    """An in-process result from the owner-delivered trusted adapter, never a dispatch field."""

    approved_scope: ClearanceScope


class ClearanceAuthority(Protocol):
    def clearance_for(self, scope: ClearanceScope) -> Clearance | None: ...


def _decimal(value: str) -> int:
    require(isinstance(value, str) and value.isascii() and value.isdecimal() and not value.startswith("0")
            and len(value) <= 16, "invalid GitHub coordinate")
    return expect_safe_integer(int(value), "GitHub coordinate", minimum=1)


def contexts(environment: dict[str, str]) -> tuple[Recovery, Attempt, Attempt | None]:
    workflow = f"{SLUG}/{WORKFLOW}@refs/heads/main"
    required = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_API_URL": "https://api.github.com",
                "GITHUB_REPOSITORY": SLUG, "GITHUB_WORKFLOW_REF": workflow, "GITHUB_REF": "refs/heads/main",
                "GITHUB_EVENT_NAME": "workflow_dispatch", "RECOVERY_ACTION_REPOSITORY": "Hexalith/Hexalith.Builds",
                "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Linux", "ImageOS": "ubuntu24"}
    require(all(environment.get(name) == value for name, value in required.items()),
            "recovery requires its fixed eligible GitHub context")
    head = expect_commit(environment["GITHUB_WORKFLOW_SHA"], "recovery workflow SHA")
    require(environment["GITHUB_SHA"] == head, "recovery workflow does not match the run head")
    with Path(environment["GITHUB_EVENT_PATH"]).open("rb") as stream:
        event = parse_json(stream.read(1024 * 1024 + 1), "GitHub dispatch", max_bytes=1024 * 1024)
    repo_id = _decimal(environment["GITHUB_REPOSITORY_ID"])
    owner_id = _decimal(environment["GITHUB_REPOSITORY_OWNER_ID"])
    actor_id = _decimal(environment["GITHUB_ACTOR_ID"])
    require(event["ref"] in ("main", "refs/heads/main") and event["repository"]["full_name"] == SLUG
            and event["repository"]["id"] == repo_id and event["repository"]["owner"]["id"] == owner_id
            and event["sender"]["id"] == actor_id and event["sender"]["login"] == environment["GITHUB_ACTOR"],
            "GitHub dispatch repository or actor does not match runner context")
    release = Attempt.parse(parse_json(environment["RECOVERY_RELEASE_COORDINATES"].encode(),
                                       "Release coordinates", max_bytes=1024))
    selected = environment["RECOVERY_VERIFICATION_COORDINATES"]
    verification = (Attempt.parse(parse_json(selected.encode(), "verification coordinates", max_bytes=1024))
                    if selected else None)
    dispatch = event["inputs"]
    require(isinstance(dispatch, dict) and set(dispatch) <= {"release_run_id", "release_run_attempt",
                                                            "verification_run_id", "verification_run_attempt"},
            "invalid incident dispatch input set")
    require((_decimal(dispatch["release_run_id"]), _decimal(dispatch["release_run_attempt"]))
            == (release.run_id, release.run_attempt), "Release selection differs from the event")
    v_id, v_attempt = dispatch.get("verification_run_id", ""), dispatch.get("verification_run_attempt", "")
    require((verification is None and v_id == v_attempt == "") or (verification is not None
            and (_decimal(v_id), _decimal(v_attempt)) == (verification.run_id, verification.run_attempt)),
            "verification selection differs from the event")
    coordinate = Coordinate(_decimal(environment["GITHUB_RUN_ID"]), _decimal(environment["GITHUB_RUN_ATTEMPT"]), head)
    return Recovery(coordinate, environment["RECOVERY_ACTION_REF"], repo_id, owner_id, environment["GITHUB_ACTOR"],
                    actor_id, environment["GITHUB_TRIGGERING_ACTOR"]), release, verification


def _live_main(reads: Reads, recovery: Recovery) -> None:
    row = reads.obj(ROOT + "/git/ref/heads/main")
    require(row["ref"] == "refs/heads/main" and row["object"]["type"] == "commit"
            and row["object"]["sha"] == recovery.run.head_sha, "the recovery dispatch is not current main")


def _current(reads: Reads, recovery: Recovery) -> dict:
    item = reads.run(recovery.run, WORKFLOW, "workflow_dispatch", completed=False, current=True)
    dispatch, trigger = observation._actors(item)
    require(item["status"] == "in_progress" and item.get("referenced_workflows") in (None, [])
            and item["repository"]["id"] == recovery.repository_id
            and item["repository"]["owner"]["id"] == recovery.owner_id
            and (dispatch, item["actor"]["id"], trigger) == (recovery.dispatcher, recovery.dispatcher_id, recovery.trigger),
            "wrong recovery workflow, repository, status or actor")
    return item


def _authorization(reads: Reads, recovery: Recovery) -> dict:
    _live_main(reads, recovery)
    _current(reads, recovery)
    head = recovery.run.head_sha
    parents = reads.commit(REPOSITORY, head)["parents"]
    require(isinstance(parents, list) and parents, "recovery workflow has no first parent")
    base = expect_commit(parents[0]["sha"], "recovery prior base")
    _, policy, _ = observation._policy(reads, base)
    caller = {"repository": REPOSITORY, "workflow_path": WORKFLOW,
              "blob_sha256": reads.blob_sha256(REPOSITORY, head, WORKFLOW)}
    rows = policy["evaluator_authorizations"]["incident_recovery"]
    selected = observation._authorization(rows, "incident_recovery", caller, None, None)
    observation._actions(reads, selected["actions"])
    pinned = {"repository": BUILDS_REPOSITORY, "path": ACTION_PATH, "commit": recovery.builds_sha,
              "blob_sha256": sha256_bytes((Path(__file__).resolve().parents[2] / ACTION_PATH).read_bytes())}
    require(selected["actions"].count(pinned) == 1 and sum(
        item["repository"] == BUILDS_REPOSITORY and item["path"] == ACTION_PATH for item in selected["actions"]
    ) == 1, "recovery action is not the unique policy-authorized literal pin")
    reads.compare(BUILDS_REPOSITORY, LINEAGE, recovery.builds_sha)
    return policy


def _production(reads: Reads, recovery: Recovery, policy: dict):
    first = _current(reads, recovery)
    owners = validate_release_owner_logins(policy["release_owner_logins"])
    ids = policy.get("release_owner_user_ids")
    if ids is not None:
        require(isinstance(ids, dict) and set(ids) == set(owners), "invalid pinned Release Owner IDs")
        pinned_ids = [expect_safe_integer(value, "Release Owner user ID", minimum=1) for value in ids.values()]
        require(len(set(pinned_ids)) == len(owners), "duplicate pinned Release Owner IDs")
    for key in ("actor", "triggering_actor"):
        user = first[key]
        login = expect_login(user["login"], "recovery actor").lower()
        user_id = expect_safe_integer(user["id"], "recovery actor ID", minimum=1)
        require(login in owners and (ids is None or ids[login] == user_id), "recovery actor is not a Release Owner")
    environment, branches, environment_fact = observation._environment(reads)
    # The run-ID-scoped approval may only be attributed to the authenticated
    # first attempt, bracketed by stable in-progress run observations.
    reviews = reads.rows(f"{RUNS}/{recovery.run.run_id}/approvals")
    latest = _current(reads, recovery)
    require(latest["run_started_at"] == first["run_started_at"]
            and latest["triggering_actor"]["id"] == first["triggering_actor"]["id"],
            "recovery run changed while checking production approval")
    approval = observation._approvals(reviews, environment, branches, first, policy)
    production = []
    for row in reviews:
        entries = [item for item in row["environments"]
                   if item["name"] == "production" or item["id"] == approval["environment_id"]]
        if not entries:
            continue
        require(len(entries) == 1 and entries[0]["name"] == "production"
                and type(entries[0]["id"]) is int and entries[0]["id"] == approval["environment_id"]
                and row["state"].lower() == "approved", "production approval is stale or ambiguous")
        login = expect_login(row["user"]["login"], "production approver").lower()
        user_id = expect_safe_integer(row["user"]["id"], "approver ID", minimum=1)
        require(login in owners and (ids is None or ids[login] == user_id), "unexpected production reviewer")
        if len(owners) >= 2:
            require(login not in {recovery.dispatcher.lower(), recovery.trigger.lower()}
                    and user_id not in {first["actor"]["id"], first["triggering_actor"]["id"]}, "self-approved recovery")
        production.append((login, user_id))
    require(production and len({login for login, _ in production}) == len(production)
            and len({user_id for _, user_id in production}) == len(production), "ambiguous production reviewers")
    return (canonical_bytes({k: v for k, v in environment_fact.items() if k != "observed_at"}), tuple(sorted(production)))


def _scope(reads: Reads, recovery: Recovery, incident) -> ClearanceScope:
    row = reads.obj(ROOT)
    require(expect_safe_integer(row["id"], "destination repository ID", minimum=1) == recovery.repository_id
            and row["full_name"] == SLUG and row["owner"]["id"] == recovery.owner_id
            and row["visibility"] in ("public", "private", "internal")
            and row["private"] is (row["visibility"] != "public"), "unknown destination audience")
    return ClearanceScope(REPOSITORY, recovery.repository_id, row["visibility"], incident.tag,
                          incident.candidate, incident.digests)


def preserve(reads: Reads, recovery: Recovery, release: Attempt, verification: Attempt | None, *,
             authority: ClearanceAuthority | None, store: Store | None):
    require(recovery.run.run_id != release.run_id and (verification is None or verification.run_id not in (
        recovery.run.run_id, release.run_id)), "selected workflow run identities overlap")
    policy = _authorization(reads, recovery)
    approval = _production(reads, recovery, policy)
    coord, original_run = authenticate_original(reads, release)
    require(original_run["repository"]["id"] == recovery.repository_id
            and original_run["repository"]["owner"]["id"] == recovery.owner_id, "original repository does not match")
    if authority is None or store is None:
        raise ContractError("hosted Security clearance adapter has not been activated")
    originals, facts = collect(reads, coord, original_run, verification)
    prior = prior_inventory(reads, release, recovery.run)
    incident = build(coord, recovery.run, originals, facts, prior)
    scope = _scope(reads, recovery, incident)
    receipt = authority.clearance_for(scope)
    require(type(receipt) is Clearance and receipt.approved_scope == scope, "clearance does not cover these exact bytes and audience")

    def before_first_write():
        require(prior_inventory(reads, release, recovery.run) == prior, "prior recovery inventory changed")
        require(_scope(reads, recovery, incident) == scope, "incident destination audience changed")
        require(_production(reads, recovery, policy) == approval, "production approval changed while preparing evidence")
        _live_main(reads, recovery)

    store.write(incident, before_first_write=before_first_write)
    return incident


def main() -> int:
    result = {"status": "incomplete"}
    try:
        recovery, release, verification = contexts(dict(os.environ))
        token = os.environ["RECOVERY_GITHUB_TOKEN"]
        require(token and token.isascii() and token.isprintable(), "invalid GitHub token")
        # Deliberately no hosted receipt parser, credential source or writer
        # construction. Activation requires a new owner-approved adapter.
        preserve(Reads(NetworkReads(), token), recovery, release, verification, authority=None, store=None)
    except (ValueError, KeyError, TypeError, OSError, AttributeError, OverflowError, RecursionError):
        print("::error::Incident preservation was held or could not establish completion.")
    try:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write("result=" + canonical_bytes(result).decode("ascii") + "\n")
    except (KeyError, OSError):
        print("::error::Incident result output unavailable.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
