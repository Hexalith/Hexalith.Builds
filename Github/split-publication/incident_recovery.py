"""Fixed AD-15 incident eligibility and custody of original evidence bytes."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field

from archive_scan import scan_archive
from canonical import (ContractError, canonical_bytes, expect_asset_name, expect_bool, expect_commit, expect_login, expect_members,
                       expect_safe_integer, expect_sha256, expect_timestamp, expect_version, parse_json, sha256_bytes)
import descriptor
import handoff
import manifest
import post_release as observation
from post_release_reads import Coordinate, MAX_JSON, Unavailable
import protected_publisher as fixed


WORKFLOW = ".github/workflows/release-incident-preservation.yml"
RELEASE_WORKFLOW = descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW
REPOSITORY = descriptor.FRONTCOMPOSER_REPOSITORY
ROOT = f"/repos/{observation.SLUG}"
RUNS = ROOT + "/actions/runs"
SCHEMA = "frontcomposer.release-incident-evidence.v1"
DISPOSITION = "partial-publish-incident"
DOCUMENT = "incident-evidence.json"
LEDGER_FILE = "release-ledger-record.json"
LEDGER_JOB = "verify-published-release"
LEDGER_UPLOAD = "Upload verification evidence artifact"
SLOTS = {
    "candidate": ("publication_candidate", "publication-candidate.zip"),
    "descriptor": ("descriptor", fixed.DESCRIPTOR_NAME),
    "ci_handoff": ("ci_handoff", fixed.CI_NAME),
    "handoff": ("release_handoff", "release-verification-handoff.zip"),
    "marker": ("publication_started", "publication-started.zip"),
    "publisher": ("publisher_evidence", "release-publisher-evidence.zip"),
    "manifest": ("manifest", manifest.MANIFEST_PATH),
    "authorization": ("authorization", None),
    "ledger_observation": ("ledger_observation", LEDGER_FILE),
    "github_inventory": ("github_inventory", "github-inventory.json"),
    "nuget_inventory": ("nuget_inventory", "nuget-inventory.json"),
    "prior_recovery_inventory": ("prior_recovery_inventory", "prior-recovery-inventory.json"),
}
ABSENCE = {"not-produced", "not-recorded", "expired", "api-unavailable"}
LEDGER_MEMBERS = set("""schema release_run reported_conclusion quality_run verification_run candidate disposition
    prepublication_denial published tag manifest_verified attestation_verified published_bytes_verified
    repository_signatures_verified incident evaluator actors environment_protection publish_gate_variable""".split())
INVENTORIES = {"github_inventory", "nuget_inventory", "prior_recovery_inventory"}


def require(condition, message: str) -> None:
    if not condition:
        raise ContractError(message)


@dataclass(frozen=True)
class Attempt:
    run_id: int
    run_attempt: int

    def __post_init__(self):
        expect_safe_integer(self.run_id, "run ID", minimum=1)
        expect_safe_integer(self.run_attempt, "run attempt", minimum=1)

    def at(self, head: str) -> Coordinate:
        return Coordinate(self.run_id, self.run_attempt, head)

    def projection(self, workflow: str) -> dict:
        return {"repository": REPOSITORY, "workflow_path": workflow,
                "run_id": self.run_id, "run_attempt": self.run_attempt}

    @classmethod
    def parse(cls, value) -> Attempt:
        row = expect_members(value, {"run_id", "run_attempt"}, "attempt")
        return cls(row["run_id"], row["run_attempt"])

    @classmethod
    def of(cls, coordinate: Coordinate) -> Attempt:
        return cls(coordinate.run_id, coordinate.run_attempt)

    @property
    def key(self) -> str:
        return f"{self.run_id}-{self.run_attempt}"

    @property
    def path(self) -> str:
        return f"{RUNS}/{self.run_id}/attempts/{self.run_attempt}"


def key(release: Attempt, recovery: Attempt) -> str:
    return f"release-evidence/incident/{release.key}/{recovery.key}"


def authenticate_original(reads, attempt: Attempt) -> tuple[Coordinate, dict]:
    # The input selects run/attempt only. The API is the sole source of its head.
    raw = reads.obj(attempt.path)
    release = attempt.at(raw["head_sha"])
    return release, reads.run(release, RELEASE_WORKFLOW, "workflow_dispatch")


def _artifact_listing(rows: list | None) -> list | None:
    # Only evidence-relevant fields, not provider URLs or redirect credentials.
    if rows is None:
        return None
    keys = ("id", "name", "digest", "expired", "created_at", "size_in_bytes")
    binding = ("id", "head_sha", "head_branch", "repository_id", "head_repository_id")
    def projection(row, fields):
        return {field: row[field] for field in fields
                if field in row and type(row[field]) in (str, bool, int, type(None))}
    return [{**projection(row, keys), "workflow_run": projection(row.get("workflow_run"), binding)
             if isinstance(row.get("workflow_run"), dict) else None} for row in rows]


class Originals:
    """Keep raw byte custody separate from facts that assert authentication."""

    def __init__(self):
        self.payloads = {}
        self.events = {}
        self.claims = {}
        self.plan = False
        self.handoff_claim = {}
        self.publisher_source = False
        self.archives = {}
        self.ci_copy = None
        self.release_artifacts = self.ci_artifacts = self.ledger_artifacts = None
        self.verification = None
        self.verification_selection = None
        self.verification_producer = None

    def record(self, role, payload, *, name=None):
        self.payloads[role] = (name or SLOTS[role][1], payload, False)
        self.events[role] = {"basis": "original-member-or-archive", "sha256": sha256_bytes(payload),
                             "size": len(payload)}

    def accept(self, role):
        if role in self.payloads:
            name, payload, _ = self.payloads[role]
            self.payloads[role] = name, payload, True

    def quarantine(self, role):
        if role in self.payloads:
            name, payload, _ = self.payloads[role]
            self.payloads[role] = name, payload, False
        if role == "handoff":
            self.handoff_claim = {}

    def reject_publisher(self):
        self.publisher_source = False
        for role in ("marker", "publisher", "manifest", "authorization", "handoff"):
            self.quarantine(role)
        for role in ("marker", "publisher"):
            self.claims.pop(role, None)

    def missing(self, role, reason, basis):
        # Never erase earlier custody merely because subsequent verification failed.
        if role not in self.payloads:
            self.events[role] = {"basis": basis, "reason": reason}

    def missing_artifact(self, role, reason, basis):
        self.missing(role, reason, basis)
        for derived in {"candidate": ("descriptor",), "publisher": ("manifest", "authorization")}.get(role, ()):
            self.missing(derived, reason, basis)

    def fetch(self, role, reads, row, release, run, limit):
        # Authenticate the listing's run linkage before following its artifact ID.
        # A bad digest or producer is not a license to discard downloaded bytes.
        try:
            bound = row["workflow_run"]
            require(isinstance(bound, dict) and bound["head_sha"] == release.head_sha
                    and bound["head_branch"] == run["head_branch"]
                    and expect_safe_integer(bound["id"], "artifact run ID", minimum=1) == release.run_id
                    and expect_safe_integer(bound["repository_id"], "artifact repository ID", minimum=1)
                    == run["repository"]["id"]
                    and expect_safe_integer(bound["head_repository_id"], "artifact head repository ID", minimum=1)
                    == run["head_repository"]["id"], "unbound archive ID")
            artifact_id = expect_safe_integer(row["id"], "archive ID", minimum=1)
            if row.get("expired") is True:
                self.missing_artifact(role, "expired", "authenticated-artifact-list-entry")
                raise Unavailable("original archive expired")
            payload = reads.artifact_bytes(artifact_id, limit)
        except Unavailable:
            if role not in self.events:
                self.missing_artifact(role, "api-unavailable", "archive-download-unavailable")
            raise
        self.record(role, payload)
        self.extract(role, payload)
        return payload

    @staticmethod
    def _members(role, raw):
        if role == "candidate":
            return {member.name: member.payload for member in scan_archive(raw)}
        return observation._archive_members(raw, max_members=8 if role == "publisher" else 3)

    def extract(self, role, raw):
        fields = {
            "candidate": ((fixed.DESCRIPTOR_NAME, "descriptor"),),
            "handoff": ((fixed.CI_NAME, "ci_handoff"),),
            "publisher": ((manifest.MANIFEST_PATH, "manifest"), (manifest.ATTESTED_BUNDLE, "authorization"),
                          (manifest.FALLBACK_RECORD, "authorization")),
        }.get(role, ())
        if not fields:
            return
        files = {}
        try:
            if role == "publisher":
                names, inflate = observation._publisher_members(raw)
                for name, _ in fields:
                    if name in names:
                        try:
                            files[name] = inflate(name)
                        except observation._DATA_ERRORS:
                            pass  # The raw ZIP retains the unreadable member.
            else:
                files = self._members(role, raw)
        except observation._DATA_ERRORS:
            pass
        for slot in {slot for _, slot in fields}:
            selected = [(name, files[name]) for name, kind in fields if kind == slot and name in files]
            if len(selected) == 1:
                name, payload = selected[0]
                self.record(slot, payload, name=name)
            else:
                # Ambiguous or unextractable bytes remain in the ZIP slot.
                self.missing(slot, "not-recorded", "no-unique-readable-member-in-retained-archive")

    def inspect(self, role, release, raw, jobs, run, artifact):
        # Only a ZIP whose digest, producer and original attempt authenticated
        # reaches this check. Reject a second valid candidate claim, even when
        # the ordinary verifier would report a generic malformed binding.
        expected = Attempt.of(release).projection(RELEASE_WORKFLOW)
        try:
            if role == "marker":
                _, doc = handoff.authenticate_marker_archive(raw, artifact.digest)
                started = observation._unique_job(jobs, observation.PUBLISHER_JOB)["started_at"]
                require(started <= doc["started_at"] <= artifact.created_at, "marker time differs")
            elif role == "publisher":
                _, inflate = observation._publisher_members(raw)
                doc = handoff.build_publisher_result(observation._document(inflate(fixed.RESULT_NAME)))
            elif role == "candidate":
                files = self._members(role, raw)
                doc = descriptor.validate_descriptor(observation._document(files[fixed.DESCRIPTOR_NAME]), files)
            else:
                files = self._members(role, raw)
                name = (observation.HANDOFF_FILE if observation.HANDOFF_FILE in files else observation.DEFERRED_FILE)
                head = expect_commit(observation._document(files[name])["candidate"], "handoff candidate claim")
                doc, _ = observation._handoff(raw, Coordinate(release.run_id, release.run_attempt, head), jobs, run)
            coordinate = doc["release_run"]
            if {k: v for k, v in coordinate.items() if k not in ("job_results", "conclusion")} == expected:
                self.claims[role] = expect_commit(doc["candidate"], "original candidate claim")
        except observation._DATA_ERRORS:
            return

    def check_copy(self, receipt, raw, release):
        selected = receipt["ci_handoff"]
        self.ci_copy = {"sha256": sha256_bytes(raw), "size": len(raw), "expected_sha256": selected["evidence_sha256"],
                        "bound": False}
        ci_run = {k: v for k, v in selected.items() if k != "evidence_sha256"}
        claim = expect_commit(observation._document(raw)["run"]["candidate"], "CI copy candidate")
        handoff.authenticate_ci_handoff(raw, selected["evidence_sha256"], ci_run, candidate=claim)
        self.claims["ci_copy"] = claim
        require(claim == release.head_sha, "embedded CI copy names a different candidate")
        self.ci_copy["bound"] = True
        return True

    def unpack_archive(self, role, artifact, raw, member):
        """Retain the exact source even if the bounded member cannot be read."""
        files = None
        try:
            files = observation._archive_members(raw)
        except observation._DATA_ERRORS:
            basis = "archive-parse-failed"
        else:
            basis = "archive-member-missing" if member not in files else "archive-member-received"
        payload = files.get(member) if files is not None else None
        if payload is not None:
            try:
                observation._document(payload)
            except observation._DATA_ERRORS:
                basis = "member-json-parse-failed"
        observed = sha256_bytes(raw)
        self.archives[role] = (raw, payload, {
            **artifact.output(), "created_at": artifact.created_at, "observed_archive_sha256": observed,
            "observed_archive_size": len(raw), "basis": basis,
            "member_sha256": sha256_bytes(payload) if payload is not None else None,
            "member_size": len(payload) if payload is not None else None,
        }, observed != artifact.digest or basis != "archive-member-received" or set(files or ()) != {member})
        if payload is None:
            self.missing(role, "not-recorded", basis)
        elif role not in self.payloads:
            self.record(role, payload)
        require(observed == artifact.digest and files is not None and set(files) == {member},
                "original transport archive has an invalid digest or member inventory")
        return payload

    def captured_archives(self):
        result, total = {}, 0
        for role, (raw, payload, details, retain) in self.archives.items():
            result[role] = details.copy()
            if retain or (payload is not None and self.payloads[role][1] != payload):
                total += len(raw)
                require(total <= MAX_JSON // 2, "original ZIPs exceed the bounded recovery inventory")
                result[role]["archive_base64"] = base64.b64encode(raw).decode("ascii")
        return result

    def fetch_ci(self, reads, artifact):
        if artifact.expired:
            self.missing("ci_handoff", "expired", "authenticated-ci-artifact-list-entry")
            raise Unavailable("CI archive expired")
        try:
            raw = reads.artifact_bytes(artifact.artifact_id, MAX_JSON)
        except Unavailable:
            self.missing("ci_handoff", "api-unavailable", "ci-archive-download-unavailable")
            raise
        self.unpack_archive("ci_handoff", artifact, raw, fixed.CI_NAME)
        return raw

    def accept_ci(self, raw, ci):
        # A failed second source cannot replace the original already in custody.
        self.record("ci_handoff", raw)
        self.accept("ci_handoff")
        self.claims["ci"] = ci["run"]["candidate"]

    def publisher(self, result, auxiliary):
        if not auxiliary["unexpected_members"] and all(
            row["state"] == observation.State.PRESENT or not row["claimed"] for row in auxiliary["members"].values()
        ):
            self.accept("publisher")
        for role, row in auxiliary["members"].items():
            if not row["claimed"]:
                self.missing(role, "not-produced", "authenticated-terminal-result-and-retained-archive")

    def absence(self, role, facts):
        if role not in self.events:
            prefix = {"candidate": "candidate-artifact", "descriptor": "candidate-descriptor",
                      "handoff": "handoff-artifact", "marker": "marker-artifact", "publisher": "publisher-artifact",
                      "authorization": "authorized-provenance", "manifest": "manifest",
                      "ci_handoff": "ci-handoff", "ledger_observation": "ledger-observation"}[role]
            self.missing(role, "api-unavailable", "exact-source-not-established")
            self.events[role]["diagnostics"] = [item for item in facts["problems"] if item.startswith(prefix)]
        return self.events[role]["reason"]


def _ledger_environment(actors, protection, release_run):
    observed_at = None
    if protection is not None:
        env = expect_members(protection, {"name", "observed_at", "required_reviewers", "prevent_self_review",
                                         "can_admins_bypass", "deployment_branch_policy"}, "ledger protection")
        require(env["name"] == "production", "invalid ledger environment")
        observed_at = expect_timestamp(env["observed_at"], "ledger protection observation time")
        expect_bool(env["prevent_self_review"], "ledger self-review protection")
        expect_bool(env["can_admins_bypass"], "ledger bypass protection")
        reviewers = env["required_reviewers"]
        require(isinstance(reviewers, list) and len(reviewers) <= 100, "invalid ledger reviewers")
        pairs = []
        for item in reviewers:
            row = expect_members(item, {"type", "id", "login", "slug"}, "ledger required reviewer")
            pairs.append((row["type"], expect_safe_integer(row["id"], "ledger reviewer ID", minimum=1)))
            if row["type"] == "User":
                expect_login(row["login"], "ledger reviewer")
                require(row["slug"] is None, "invalid ledger user reviewer")
            else:
                require(row["type"] == "Team" and row["login"] is None, "invalid ledger team reviewer")
                expect_asset_name(row["slug"], "ledger reviewer team")
        require(pairs == sorted(set(pairs)), "duplicate or unsorted ledger reviewers")
        branch = env["deployment_branch_policy"]
        if branch is not None:
            branch = expect_members(branch, {"protected_branches", "custom_branch_policies", "policies"},
                                    "ledger deployment branch policy")
            expect_bool(branch["protected_branches"], "ledger protected branches")
            custom = expect_bool(branch["custom_branch_policies"], "ledger custom branch policies")
            entries = branch["policies"]
            require(isinstance(entries, list) and len(entries) <= 100 and (custom or not entries),
                    "invalid ledger branch policy inventory")
            policies = []
            for entry in entries:
                row = expect_members(entry, {"name", "type"}, "ledger branch policy")
                require(row["type"] in ("branch", "tag") and isinstance(row["name"], str)
                        and 0 < len(row["name"]) <= 255 and row["name"].isprintable(), "invalid ledger branch policy")
                policies.append((row["type"], row["name"]))
            require(policies == sorted(set(policies)), "duplicate or unsorted ledger branch policy")
    try:
        expected_actors = observation._actors(release_run)
    except observation._DATA_ERRORS:
        expected_actors = None
    if actors is None:
        require(expected_actors is None, "ledger actors do not bind the authenticated Release")
        return
    actors = expect_members(actors, {"dispatching_actor", "triggering_actor", "environment"}, "ledger actors")
    actual_actors = tuple(expect_login(actors[key], "ledger Release actor")
                          for key in ("dispatching_actor", "triggering_actor"))
    require(actual_actors == expected_actors, "ledger actors do not bind the authenticated Release")
    if actors["environment"] is not None:
        review = expect_members(actors["environment"], {"name", "review_state", "approvers", "approval_observed_at"},
                                "ledger environment review")
        require(review["name"] == "production" and observed_at is not None
                and review["approval_observed_at"] == observed_at, "ledger review does not bind protection")
        logins = review["approvers"]
        require(isinstance(logins, list) and len(logins) <= 100, "invalid ledger approver inventory")
        logins = [expect_login(login, "ledger approver") for login in logins]
        state = review["review_state"]
        require(logins == sorted(logins, key=lambda x: (x.lower(), x))
                and len({login.lower() for login in logins}) == len(logins)
                and state in {"not-requested", "approved", "missing-approval", "unexpected-approval"}
                and (state != "not-requested" or not logins)
                and (state not in {"approved", "unexpected-approval"} or bool(logins)), "invalid ledger review state")


def _ledger(reads, originals: Originals, selected: Attempt | None, release: Coordinate, release_run: dict):
    if selected is None:
        originals.missing("ledger_observation", "not-recorded", "no-verification-attempt-selected")
        return
    raw = reads.obj(selected.path)
    coordinate = selected.at(raw["head_sha"])
    event = raw["event"]
    require(event in ("workflow_run", "push"), "unsupported verification event")
    run = reads.run(coordinate, observation.STAGE_WORKFLOW, event)
    require(run["repository"]["id"] == release_run["repository"]["id"]
            and run.get("referenced_workflows") in (None, []), "verification has a different repository or closure")
    originals.verification_selection = coordinate.output(observation.STAGE_WORKFLOW)
    name = f"release-ledger-record-{selected.key}"
    listing = reads.artifacts(coordinate)
    originals.ledger_artifacts = listing
    names = [expect_asset_name(item["name"], "ledger artifact name") for item in listing]
    ids = [expect_safe_integer(item["id"], "ledger artifact ID", minimum=1) for item in listing]
    require(len(set(ids)) == len(ids) and len({name.lower() for name in names}) == len(names),
            "verification artifact inventory has duplicate identities")
    matches = [item for item in listing if item["name"].lower() == name.lower()]
    if not matches:
        originals.missing("ledger_observation", "not-recorded", "complete-verification-artifact-list")
        return
    row = matches[0]
    require(row["name"] == name, "ledger artifact has unexpected capitalization")
    artifact = reads.artifact(row, coordinate, run, expect_timestamp(run["run_started_at"], "verification start"))
    require(artifact.created_at <= expect_timestamp(run["updated_at"], "verification completion"),
            "ledger artifact was created after the selected verification attempt")
    if artifact.expired:
        originals.missing("ledger_observation", "expired", "authenticated-verification-artifact-list-entry")
        return
    try:
        archive = reads.artifact_bytes(artifact.artifact_id, MAX_JSON)
    except Unavailable:
        originals.missing("ledger_observation", "api-unavailable", "ledger-archive-download-unavailable")
        raise
    payload = originals.unpack_archive("ledger_observation", artifact, archive, LEDGER_FILE)
    doc = expect_members(observation._document(payload), LEDGER_MEMBERS, "ledger observation")
    require(doc["schema"] == "frontcomposer.release-ledger-record.v2", "unexpected ledger schema")
    def run_projection(key, expected, authenticated):
        projected = expect_members(doc[key], set(expected) | {"conclusion"}, f"ledger {key}")
        require(authenticated["conclusion"] in observation.API_CONCLUSIONS, "invalid ledger run conclusion")
        # Compare canonical wire types, including IDs and attempt integers.
        require(canonical_bytes(projected) == canonical_bytes({**expected, "conclusion": authenticated["conclusion"]}),
                f"ledger {key} does not match the selected attempt")
    run_projection("release_run", Attempt.of(release).projection(RELEASE_WORKFLOW), release_run)
    run_projection("verification_run", selected.projection(observation.STAGE_WORKFLOW), run)
    jobs, malformed = observation._job_map(reads.jobs(coordinate), coordinate)
    require(not malformed, "verification job inventory is invalid")
    producer = observation._unique_job(jobs, LEDGER_JOB)
    observation._upload_succeeded(producer, LEDGER_UPLOAD)
    upload = next(step for step in producer["steps"] if step["name"] == LEDGER_UPLOAD)
    require(expect_timestamp(producer["started_at"], "ledger job start")
            <= expect_timestamp(upload["started_at"], "ledger upload start") <= artifact.created_at
            <= expect_timestamp(upload["completed_at"], "ledger upload completion")
            <= expect_timestamp(producer["completed_at"], "ledger job completion"),
            "ledger artifact is outside the authenticated upload")
    evaluator = expect_members(doc["evaluator"], {"caller", "reusable", "actions", "definition_digest"},
                               "ledger verification evaluator")
    head = coordinate.head_sha
    parents = reads.commit(REPOSITORY, head)["parents"]
    require(isinstance(parents, list) and parents, "verification has no first parent")
    base = expect_commit(parents[0]["sha"], "verification policy base")
    if event == "push":
        # A committed selector is not proof of the delivered event.before.
        # Keep the exact optional bytes, but do not grant them authenticity
        # using a substitute policy base from a later read.
        raise ContractError("push replay policy base cannot be authenticated from run metadata")
    _, policy, _ = observation._policy(reads, base)
    caller = {"repository": REPOSITORY, "workflow_path": observation.STAGE_WORKFLOW, "commit": head,
              "blob_sha256": reads.blob_sha256(REPOSITORY, head, observation.STAGE_WORKFLOW)}
    row = observation._authorization(policy["evaluator_authorizations"]["post_release"], "post_release", caller,
                                     None, evaluator["actions"])
    observation._actions(reads, row["actions"])
    require(sum(item["path"] == observation.ACTION_PATH and item["repository"] == descriptor.BUILDS_REPOSITORY
                for item in row["actions"]) == 1, "ledger has no unique verifier action")
    wire = {"caller": caller, "reusable": None, "actions": row["actions"]}
    require(evaluator == {**wire, "definition_digest": observation.canonical_digest(wire)},
            "ledger evaluator differs from the verification policy")
    candidate = expect_commit(doc["candidate"], "ledger candidate")
    incident = expect_members(doc["incident"], {"kind", "phase"}, "ledger incident")
    require(doc["disposition"] == incident["kind"] == DISPOSITION and incident["phase"] in {
        "ci-authentication", "quality-authentication", "builder", "publisher", "handoff", "github-release",
        "nuget", "post-release", "ledger",
    }, "ledger does not record a Priority 1 incident")
    for flag in ("published", "manifest_verified", "attestation_verified", "published_bytes_verified",
                 "repository_signatures_verified"):
        expect_bool(doc[flag], f"ledger {flag}")
    gate = doc["publish_gate_variable"]
    require((gate is None or isinstance(gate, str) and bool(gate)) and doc["prepublication_denial"] is None
            and doc["reported_conclusion"] in (None, "success", "failure", "cancelled"),
            "invalid original ledger observations")
    if doc["tag"] is not None:
        require(isinstance(doc["tag"], str) and doc["tag"].startswith("v"), "invalid original ledger tag")
        expect_version(doc["tag"][1:], "ledger release version")
    if doc["quality_run"] is not None:
        quality_workflow = ".github/workflows/quality.yml"
        quality = expect_members(doc["quality_run"], {"repository", "workflow_path", "run_id", "run_attempt",
                                                    "conclusion"}, "ledger quality run")
        require(quality["repository"] == REPOSITORY and quality["workflow_path"] == quality_workflow
                and quality["conclusion"] == "success", "ledger quality run does not identify a successful quality push")
        quality_attempt = Attempt(quality["run_id"], quality["run_attempt"])
        quality_run = reads.run(quality_attempt.at(candidate), quality_workflow, "push")
        require(quality_run["conclusion"] == "success", "ledger quality run did not succeed")
        run_projection("quality_run", quality_attempt.projection(quality_workflow), quality_run)
    _ledger_environment(doc["actors"], doc["environment_protection"], release_run)
    originals.claims["ledger"] = candidate
    originals.verification = originals.verification_selection
    originals.verification_producer = {"job_id": producer["id"], "job_name": LEDGER_JOB, "upload_step": LEDGER_UPLOAD,
                                       "started_at": upload["started_at"], "completed_at": upload["completed_at"]}
    originals.accept("ledger_observation")


def priority_one(facts: dict, originals: Originals, release: Coordinate) -> bool:
    publisher = facts["publisher"]
    conclusion = facts["release"].get("publisher_conclusion")
    started = facts["publication_started"] == observation.State.PRESENT
    published = publisher.get("published") is True or originals.handoff_claim.get("published") is True
    enabled = bool(originals.handoff_claim) and facts["handoff"].get("publish_gate_variable") == "true"
    plan = originals.plan or originals.handoff_claim.get("version") is not None
    external = facts["external_effects"]
    compliant = (release.run_attempt == 1 and not facts["problems"] and started and enabled and plan
                 and conclusion == "success" and publisher.get("published") is True
                 and publisher.get("prepublication_denial") is None and external == observation.State.PRESENT
                 and all(facts[role]["state"] == observation.State.PRESENT for role in (
                     "approval", "manifest", "provenance", "ci", "quality", "github_tag", "github_release")))
    if compliant:
        return False
    return (started or external == observation.State.PRESENT
            or (external == observation.State.UNKNOWN and conclusion in observation.API_CONCLUSIONS - {"skipped"})
            or (published and (not started or conclusion != "success"))
            or (conclusion == "success" and enabled and plan and (not started or not published)))


@dataclass(frozen=True)
class Incident:
    release: Attempt
    recovery: Attempt
    candidate: str
    assets: tuple[tuple[str, bytes], ...]
    observed_at: str = field(init=False)

    def __post_init__(self):
        expect_commit(self.candidate, "preserved candidate")
        require(type(self.assets) is tuple and all(type(item) is tuple and len(item) == 2
                and type(item[1]) is bytes for item in self.assets), "incident assets must be immutable byte buffers")
        require(len(self.assets) == len(dict(self.assets)), "duplicate incident assets")
        object.__setattr__(self, "observed_at", validate_assets(self, dict(self.assets)))

    @property
    def tag(self) -> str:
        return key(self.release, self.recovery)

    @property
    def digests(self) -> tuple[tuple[str, int, str], ...]:
        return tuple(sorted((name, len(raw), sha256_bytes(raw)) for name, raw in self.assets))


def validate_assets(incident: Incident, assets: dict[str, bytes]) -> str:
    require(DOCUMENT in assets and len(assets) <= len(SLOTS) + 1, "invalid required incident assets")
    names = [expect_asset_name(name, "incident asset") for name in assets]
    require(len(names) == len({name.lower() for name in names}), "incident asset names collide by case")
    doc = expect_members(parse_json(assets[DOCUMENT], DOCUMENT, max_bytes=MAX_JSON),
                         {"schema", "release_run", "recovery_run", "candidate", "disposition", "observed_at", "slots"},
                         "incident evidence")
    require(doc["schema"] == SCHEMA and doc["disposition"] == DISPOSITION
            and doc["candidate"] == incident.candidate, "incorrect incident identity")
    require(canonical_bytes(doc["release_run"]) == canonical_bytes(incident.release.projection(RELEASE_WORKFLOW))
            and canonical_bytes(doc["recovery_run"]) == canonical_bytes(incident.recovery.projection(WORKFLOW)),
            "incorrect incident coordinates")
    observed_at = expect_timestamp(doc["observed_at"], "incident observation time")
    expected = expect_members(doc["slots"], {slot for slot, _ in SLOTS.values()}, "incident slots")
    referenced = {DOCUMENT}
    for key, name in SLOTS.values():
        slot = expect_members(expected[key], {"status", "name", "sha256", "size", "reason"}, "incident slot")
        if slot["status"] == "absent":
            require(key not in INVENTORIES and slot["reason"] in ABSENCE
                    and all(slot[k] is None for k in ("name", "sha256", "size")), "invalid absent incident slot")
            continue
        actual = expect_asset_name(slot["name"], "incident slot asset")
        valid_names = (manifest.ATTESTED_BUNDLE, manifest.FALLBACK_RECORD) if name is None else (name,)
        require(actual in valid_names and actual not in referenced and actual in assets,
                "unbound or repeated incident asset")
        referenced.add(actual)
        size = expect_safe_integer(slot["size"], "incident asset size")
        digest = expect_sha256(slot["sha256"], "incident asset digest")
        require(size == len(assets[actual]) and digest == sha256_bytes(assets[actual]), "incident asset differs")
        require((slot["status"] == "present" and slot["reason"] is None)
                or (key not in INVENTORIES and slot["status"] == "quarantined"
                    and slot["reason"] == "authentication-failed"), "invalid incident slot state")
    require(referenced == set(assets), "unexpected incident assets")
    return observed_at


def collect(reads, release: Coordinate, run: dict, verification: Attempt | None):
    originals = Originals()
    session = observation.Observation(reads, None, release, originals=originals)
    # The recovery authorization must never authenticate the historical publisher.
    facts = session.acquire(run, None)
    require(set(originals.claims.values()) <= {release.head_sha}, "authenticated original candidate identities disagree")
    if not priority_one(facts, originals, release):
        raise ContractError("original attempt did not establish Priority 1")
    if verification is not None:
        # An explicitly selected attempt must identify the fixed verifier even
        # if its ledger artifact is missing or unusable.
        raw = reads.obj(verification.path)
        require(raw["event"] in ("workflow_run", "push"), "unsupported verification event")
        reads.run(verification.at(raw["head_sha"]), observation.STAGE_WORKFLOW, raw["event"])
    session.capture("ledger-observation", lambda: _ledger(reads, originals, verification, release, run))
    require(set(originals.claims.values()) <= {release.head_sha}, "authenticated original candidate identities disagree")
    return originals, facts


def build(release: Coordinate, recovery: Coordinate, originals: Originals, facts: dict, prior: dict, *,
          observed_at: str) -> Incident:
    original_id, recovery_id = Attempt.of(release), Attempt.of(recovery)
    priority = ("ci", "ci_copy", "handoff", "marker")
    source_slots = {"ci": "ci_handoff", "ci_copy": "handoff", "handoff": "handoff", "marker": "marker"}
    source = next((role for role in priority if role in originals.claims
                   and originals.payloads.get(source_slots[role], (None, None, False))[2]),
                  "authenticated-release-api-head")
    candidate = originals.claims.get(source, release.head_sha)
    github = {name: facts[name] for name in ("release", "github_release", "github_draft", "github_tag", "assets",
                                            "external_version", "visible_external_effects", "external_effects",
                                            "publication_started", "problems")}
    github.update(release_artifacts=_artifact_listing(originals.release_artifacts),
                  ci_artifacts=_artifact_listing(originals.ci_artifacts),
                  verification_artifacts=_artifact_listing(originals.ledger_artifacts),
                  verification=originals.verification, verification_selection=originals.verification_selection,
                  verification_producer=originals.verification_producer,
                  original_transport_archives=originals.captured_archives(), ci_copy=originals.ci_copy,
                  candidate_claim_sources=sorted(originals.claims),
                  candidate_source=source)
    inventories = {"github_inventory": github, "nuget_inventory": {"version": facts["external_version"],
                   "packages": facts["packages"], "problems": [name for name in facts["problems"]
                                                               if name.startswith(("nuget-", "package-", "external-"))]},
                   "prior_recovery_inventory": prior}
    for role, value in inventories.items():
        if role == "github_inventory":
            for source in SLOTS.keys() - INVENTORIES - originals.payloads.keys():
                originals.absence(source, facts)
            value["sources"] = originals.events.copy()
        payload = canonical_bytes(value)
        require(len(payload) <= MAX_JSON, "incident inventory exceeds its byte limit")
        originals.record(role, payload)
        originals.accept(role)
    slots, assets = {}, {}
    for role, (slot, _) in SLOTS.items():
        if role in originals.payloads:
            name, raw, present = originals.payloads[role]
            require(name not in assets, "duplicate original names")
            assets[name] = raw
            slots[slot] = {"status": "present" if present else "quarantined", "name": name,
                           "sha256": sha256_bytes(raw), "size": len(raw),
                           "reason": None if present else "authentication-failed"}
        else:
            slots[slot] = {"status": "absent", "name": None, "sha256": None, "size": None,
                           "reason": originals.absence(role, facts)}
    assets[DOCUMENT] = canonical_bytes({"schema": SCHEMA, "release_run": original_id.projection(RELEASE_WORKFLOW),
                                       "recovery_run": recovery_id.projection(WORKFLOW), "candidate": candidate,
                                       "disposition": DISPOSITION, "observed_at": observed_at, "slots": slots})
    return Incident(original_id, recovery_id, candidate, tuple(assets.items()))
