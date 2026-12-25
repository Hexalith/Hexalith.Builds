"""Works release policy. No operational decision reader or write transport is installed."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import threading
from datetime import datetime, timezone
import hashlib
import json
import re
import sys
from uuid import UUID

sys.dont_write_bytecode = True

from release_draft import artifact_inventory, artifact_metadata, strict_json, strict_successor
from release_state import SHA, STABLE, WORKS_REPOSITORY, ReleaseError

OWNERS = ("Works", "Builds", "CiCd")
PACKAGES = tuple("Hexalith.Works." + name for name in
                 ("Contracts", "Projections", "Reactor", "Server", "Testing"))
POLICY = "works-package-create-only/v1"
MAIN = "refs/heads/main"


@dataclass(frozen=True)
class Comparison:
    """Immutable observation for rechecking the same request, never a capability."""
    product: str
    tree: str
    delivery: str
    request: str
    selection: str
    decisions: tuple[str, ...]


@dataclass(frozen=True)
class Handoff:
    initial: Comparison
    version_outputs: dict
    build_outputs: dict
    run: int


@dataclass(frozen=True)
class CheckedUpload:
    receipt: bytes
    metadata: bytes
    files: dict


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def require(condition):
    if not condition:
        raise ValueError("Works comparison refused")


def positive(value):
    return type(value) is int and value > 0


def utc(text):
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", text))
    return datetime.fromisoformat(text)


def identifier(value):
    require(str(UUID(value)) == value and UUID(value).int != 0)
    return value


def predecessor(git, sha, version):
    tag = strict_successor(git, sha, version)
    require(tag)
    target = git.run("rev-parse", "--verify", "refs/tags/" + tag + "^{commit}").stdout.decode().strip()
    return {"tag": tag, "target": target}


def check_tags(git, api, product, previous):
    # The frozen checkout cannot see a new intermediate tag. Inspect all
    # current tag pages, using local Git solely to prove reachability.
    bound = tuple(map(int, STABLE.fullmatch(previous["tag"]).groups()))
    stable = {}
    for tag in api.pages(f"/repos/{WORKS_REPOSITORY}/tags?per_page=100", deadline=api.clock() + 120):
        match = STABLE.fullmatch(tag["name"])
        if not match:
            continue
        version = tuple(map(int, match.groups()))
        sha = tag["commit"]["sha"]
        require(SHA.fullmatch(sha) and version not in stable)
        stable[version] = sha
        if version > bound:
            require(not git.ancestor(sha, product))
    require(stable.get(bound) == previous["target"])


def decisions(reader, request, selection, completed, now, action):
    # The independent reader authenticates exact bytes, signing purpose and
    # authorized principal. It checks the current register, including revocations.
    seen, references, records, expiries = set(), set(), {}, []
    for signed in reader.decisions():
        role, body = reader.authenticate("hexalith-works-registry-release", signed)
        require(role in OWNERS and role not in records)
        card = strict_json(body)
        identity = identifier(card["decisionId"])
        require(identity not in seen and card["decisionRef"] not in references)
        seen.add(identity)
        references.add(card["decisionRef"])
        require(completed <= utc(card["decidedAtUtc"]) <= utc(card["validFromUtc"]) <= now)
        expiries.append(utc(card["expiresAtUtc"]))
        expected = dict(schemaVersion=1, purpose="release", role=role, disposition="approved",
                        requestDigest=request, selectionDigest=selection, runId=reader.run_id,
                        dependencies=[], allowedActions=[action])
        for name in ("decisionId", "decisionRef", "approverRef", "revocationRef",
                     "decidedAtUtc", "validFromUtc", "expiresAtUtc"):
            require(isinstance(card[name], str) and card[name].strip())
            expected[name] = card[name]
        require(encode(card) == encode(expected))
        records[role] = digest(body)
    require(set(records) == set(OWNERS))
    return tuple(records[role] for role in OWNERS), min(expiries)


def package_proof(reader, target, request, proof, now):
    require(set(proof) == {"issued", "run", "attempt", "check", "artifact", "report", "completedAtUtc"})
    require(all(positive(proof[field]) for field in ("issued", "run", "attempt", "check", "artifact")))
    require(utc(proof["completedAtUtc"]) <= now)
    report = reader.report(proof["run"], proof["attempt"], proof["check"], proof["artifact"])
    require(digest(report) == proof["report"])
    # Issue order comes from the pending request's authenticated register.
    # An older run can be retried after a newer run. Never sort on completion
    # time, prefilter failures, or fall back to another passing job.
    issued, attempts = {}, set()
    for row in reader.issued(request):
        order, run, attempt = row["issued"], row["run"], row["attempt"]
        require(all(positive(n) for n in (order, run, attempt)))
        require(order not in issued and (run, attempt) not in attempts)
        issued[order] = row
        attempts.add((run, attempt))
    require(issued)
    latest = issued[max(issued)]
    check = dict(name="custom-package-inputs", id=proof["check"], status="completed", conclusion="success",
                 report=proof["report"], artifact=proof["artifact"], completedAtUtc=proof["completedAtUtc"])
    expected = dict(issued=proof["issued"], run=proof["run"], attempt=proof["attempt"], request=request,
                    issuer="github-actions", target=target, ref=MAIN, workflow="qualification.yml",
                    event="workflow_dispatch", selector="package-inputs", status="completed",
                    conclusion="success", checks=[check])
    require(encode(latest) == encode(expected))
    return strict_json(report)


def check_upload(api, sha, review, handoff):
    """Reconcile the upload against the original comparison before refreshing source evidence."""
    if not callable(getattr(api, "artifact_bytes", None)):
        raise ReleaseError("Works artifact download unavailable")
    try:
        initial = handoff.initial
        require(isinstance(initial, Comparison) and initial.product == sha)
        require(review.reader.pending() == (initial.request, initial.selection))
        selected = strict_json(encode(review.selection))
        require(digest(encode(selected)) == initial.selection)
        return actual_payload(api, sha, handoff, selected, review.reader, review if type(review) is Create else None)
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        return None


def actual_payload(api, sha, handoff, selected, reader, create):
    version = selected["version"]
    computed = handoff.version_outputs
    require(computed["no-version"] == "false" and computed["version"] == version
            and computed["last-tag"] == selected["predecessor"]["tag"])
    # Upload identities exist only after build. The trusted release run
    # supplies the receipt, never the earlier package selection.
    artifact = reader.upload(handoff.initial.request, handoff.initial.selection)
    require(positive(handoff.run) and positive(artifact["id"]) and positive(artifact["run"]))
    if create:
        require(encode(artifact) == encode(create.binding()) and handoff.run == create.run)
        create.producer()
    else:
        require(handoff.run == artifact["run"])
    identity, checksum = artifact["id"], artifact["digest"]
    require(handoff.build_outputs == {"artifact-id": str(identity), "artifact-digest": checksum})
    metadata = api.get(f"/repos/{WORKS_REPOSITORY}/actions/artifacts/{identity}", deadline=api.clock() + 120)
    artifact_metadata(metadata, artifact_id=identity, run_id=artifact["run"], digest=checksum, sha=sha, now=reader.now())
    files = {}
    checked = CheckedUpload(encode(artifact), encode(metadata), files)
    inventory = artifact_inventory(api.artifact_bytes(identity), sha=sha, version=version,
                                   digest=checksum, repository=WORKS_REPOSITORY, files=files,
                                   works=create.artifact if create else None)
    require(inventory == {"packages": list(PACKAGES), "containers": []})
    for package in PACKAGES:
        name = f"{package}.{version}.nupkg"
        require(digest(files["packages/" + name]) == selected["archives"][name])
    return checked


def reviewed_target(git, sha, delivery, reader):
    """Keep the proposed qualification separate from the accepted product perimeter."""
    require(git.run("rev-parse", "--verify", "refs/heads/main").stdout.decode().strip() == sha)
    tree = git.run("rev-parse", "--verify", sha + "^{tree}").stdout.decode().strip()
    links = digest(git.run("ls-tree", "-r", sha, "--", "references").stdout)
    proposal = reader.proposal()
    require(set(proposal) == {"revision", "tree", "rendered", "action", "dependencies"})
    for key in proposal:
        require(re.fullmatch("[0-9a-f]{40}" if key in ("revision", "tree") else "[0-9a-f]{64}", proposal[key]))
    return dict(repository=WORKS_REPOSITORY, product=sha, tree=tree, delivery=delivery,
                gitlinks=links, proposal=proposal)


def compare(git, api, sha, delivery, ci, review, handoff, upload):
    """Compare again after version and build, up to the final read-only boundary.

    The reader is a protected dependency, independent of the request. A caller
    cannot supply trust keys, a role map or a latest-attempt flag in the data.
    """
    try:
        reader = review.reader
        generation = reader.generation()
        # Snapshot mutable documents before inspecting them or calling readers.
        request, selection = strict_json(encode(review.request)), strict_json(encode(review.selection))
        request_hash, selection_hash = digest(encode(request)), digest(encode(selection))
        require(reader.pending() == (request_hash, selection_hash))
        require(api.repository == WORKS_REPOSITORY and reader.operator.strip() and request["rollbackOwner"].strip())
        create = review if type(review) is Create else None
        action = "create" if create else "compare-create"
        fields = {"request", "version", "predecessor", "packages", "ci", "proof", "tests", "archives"}
        require(set(selection) == (fields | {"binding"} if create else fields))
        target = reviewed_target(git, sha, delivery, reader)
        require(encode(request) == encode(dict(runId=identifier(reader.run_id), purpose="release",
                policy=POLICY, action=action, ref=MAIN, target=target, operator=reader.operator,
                rollbackOwner=request["rollbackOwner"], packages=list(PACKAGES), version=selection["version"],
                predecessor=selection["predecessor"], tests=selection["tests"])))
        proof = selection["proof"]
        require(selection["predecessor"] == predecessor(git, sha, selection["version"]))
        require(selection["packages"] == list(PACKAGES) and selection["request"] == request_hash)
        require(positive(ci["run_attempt"]) and ci["head_branch"] == "main")
        require(encode(selection["ci"]) == encode(dict(workflow="ci.yml", run=ci["id"],
                attempt=ci["run_attempt"], event=ci["event"], product=sha)))
        require(ci["id"] != proof["run"])
        now = reader.now()
        require(now.tzinfo == timezone.utc)
        report = package_proof(reader, target, request_hash, proof, now)
        if create:
            create.verify(selection, target, report)
        else:
            require(encode(report) == encode(dict(scope="works-package-inputs", request=request_hash,
                    target=target, version=selection["version"], consumers=list(PACKAGES),
                    tests=selection["tests"], archives=selection["archives"])))
        tests = report["tests"]
        require(set(tests) == {"passed", "skipped", "sha256"} and positive(tests["passed"])
                and type(tests["skipped"]) is int and tests["skipped"] == 0
                and re.fullmatch("[0-9a-f]{64}", tests["sha256"]))
        names = {f"{package}.{selection['version']}.{suffix}"
                 for package in PACKAGES for suffix in ("nupkg", "snupkg")}
        require(set(report["archives"]) == names and all(re.fullmatch("[0-9a-f]{64}", value)
                for value in report["archives"].values()))
        current, expiry = decisions(reader, request_hash, selection_hash, utc(proof["completedAtUtc"]), now, action)
        result = Comparison(sha, target["tree"], delivery, request_hash, selection_hash, current)
        if handoff is not None:
            require(handoff.initial == result and isinstance(upload, CheckedUpload))
            receipt = reader.upload(request_hash, selection_hash)
            require(encode(receipt) == upload.receipt)
        if create:
            create.authorize(request_hash, selection_hash)
        # A pending pair alone does not change on revocation or a new attempt.
        # Require a consistent protected snapshot through the last owner read.
        require(reader.pending() == (request_hash, selection_hash) and generation == reader.generation())
        finished = reader.now()
        require(now <= finished < expiry)
        if create:
            create.current(ci, delivery, selection["predecessor"])
        if handoff is not None:
            metadata = api.get(f"/repos/{WORKS_REPOSITORY}/actions/artifacts/{receipt['id']}",
                               deadline=api.clock() + 120)
            require(encode(metadata) == upload.metadata)
            artifact_metadata(metadata, artifact_id=receipt["id"], run_id=receipt["run"],
                              digest=receipt["digest"], sha=sha, now=reader.now())
            require(generation == reader.generation() and finished <= reader.now() < expiry)
        if create:
            require(create.generation == generation == reader.generation() and finished <= reader.now() < expiry)
            create.attempts.owned(create)
        return result
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RecursionError):
        return None


class Create:
    """Single-use, process-local custody. Never reconstructed from job outputs or CLI data."""

    def __init__(self, *, attempts, artifact, git, api, transport, reader, request, selection, run, recorder):
        self._lock = threading.Lock()
        self._transition_thread = None
        self.attempts, self.artifact = attempts, artifact
        attempts.claim(self, artifact, reader)
        self.git, self.api, self.transport, self.reader = git, api, transport, reader
        self.request, self.selection, self.run = request, selection, run
        self.recorder = recorder
        self.generation = reader.generation()
        self.plan = strict_json(artifact.plan)
        self.sha = request["target"]["product"]
        self.version = self.plan["version"]
        self.initial = self.handoff = self.draft = self.outputs = self.files = None
        self.phase = "resolve"

    @contextmanager
    def step(self, current, successor):
        # A failed transition burns the attempt. A concurrent caller cannot
        # observe a half-finished transition or repeat a sink invocation.
        require(type(self) is Create and self._lock.acquire(blocking=False))
        try:
            previous, self.phase = self.phase, "refused"
            require(previous == current)
            self.attempts.owned(self)
            self._transition_thread = threading.get_ident()
            yield
            self.phase = successor
        finally:
            self._transition_thread = None
            self._lock.release()

    def binding(self):
        issued = self.plan["issued"]
        receipt = self.artifact.receipt
        return dict(id=self.artifact.identity, digest=self.artifact.checksum, run=issued["run"],
                    attempt=issued["attempt"], check=issued["check"], issued=issued["issued"],
                    stage=receipt.attempt, report=receipt.report, ledger=receipt.ledger,
                    inputs=self.plan["inputs"], releaseRun=self.run, releaseAttempt=1)

    def producer(self):
        issued = self.plan["issued"]
        run = self.api.get(f"/repos/{WORKS_REPOSITORY}/actions/runs/{issued['run']}",
                           deadline=self.api.clock() + 120)
        expected = dict(id=issued["run"], run_attempt=issued["attempt"], head_sha=self.sha, head_branch="main",
                        event="workflow_dispatch", path=".github/workflows/qualification.yml",
                        status="completed", conclusion="success")
        require(encode({k: run[k] for k in expected}) == encode(expected))

    def verify(self, selected, target, report):
        from works_staging import receive
        proof = selected["proof"]
        require(positive(self.run) and self.run not in (proof["run"], selected["ci"]["run"]))
        require(encode(selected["binding"]) == encode(self.binding()))
        require(encode({k: proof[k] for k in self.plan["issued"]}) == encode(self.plan["issued"]))
        require(proof["artifact"] == self.artifact.identity and proof["report"] == self.artifact.receipt.report and selected["request"] == self.plan["request"])
        require(encode(report) == encode(receive(self.artifact.receipt, self.artifact.evidence)))
        require(report["request"] == selected["request"] and report["product"] == target["product"]
                and report["tree"] == target["tree"] and report["consumers"] == list(PACKAGES)
                and report["archives"] == selected["archives"] and encode(report["tests"]) == encode(selected["tests"])
                and report["version"] == selected["version"] == self.version["version"]
                and self.version["last-tag"] == selected["predecessor"]["tag"])
        # The protected observation binds the actual accepted perimeter AND
        # the reviewed workflow, action and dependency digests independently.
        proposal = target["proposal"]
        require(proposal["revision"] != target["delivery"])
        expected = dict(previous=target["delivery"], product=target["product"], tree=target["tree"],
                        revision=proposal["revision"], deliveryTree=proposal["tree"], rendered=proposal["rendered"],
                        action=proposal["action"], issued=self.plan["issued"], predecessor=selected["predecessor"])
        require(encode(self.reader.accepted()) == encode(expected))
        self.producer()

    def authorize(self, request, selection):
        dispatch = dict(repository=WORKS_REPOSITORY, ref=MAIN, workflow="release.yml", event="workflow_dispatch",
                        sha=self.sha, run=self.run, attempt=1, mode="create", environment="hexalith-release")
        require(encode(self.reader.dispatch()) == encode(dispatch))
        require(self.reader.permits(request, selection, "create", dispatch) is True)
        if self.draft is not None:
            require(self.reader.permits(request, selection, "publish", dispatch) is True)

    def current(self, ci, delivery, previous):
        """Re-read independent observations after the last owner read. Never wait for replacement CI."""
        from release_publish import version_tag
        from release_state import expected_state, require_green_ci
        current = expected_state.compare_repository(expected_state.Git(self.git.directory),
            repository=WORKS_REPOSITORY, ref=self.sha, transport=self.transport)
        current.require_clean()
        require(current.delivered_sha == delivery)
        require(reviewed_target(self.git, self.sha, delivery, self.reader) == self.request["target"])
        require(predecessor(self.git, self.sha, self.version["version"]) == previous)
        main = self.api.get(f"/repos/{WORKS_REPOSITORY}/git/ref/heads/main", deadline=self.api.clock() + 120)
        require(main["ref"] == MAIN and main["object"]["type"] == "commit" and main["object"]["sha"] == self.sha)
        check_tags(self.git, self.api, self.sha, previous)
        version_tag(self.api, dict(version=previous["tag"][1:], sha=previous["target"]), required=True)
        require(encode(require_green_ci(self.api, self.sha, "ci.yml", wait=False)) == encode(ci))
        self.producer()
        self.check_drafts()
        version_tag(self.api, self.version, create_only=True)

    def check_drafts(self):
        from release_state import select_release
        drafts = list(self.api.pages(f"/repos/{WORKS_REPOSITORY}/releases?per_page=100",
                                     deadline=self.api.clock() + 120))
        # Only the inline draft just recorded by this object can be present.
        # It never goes through the complete-mode selector as a retry.
        if self.draft is not None:
            own = strict_json(self.draft)
            require([encode(row) for row in drafts if row.get("id") == own["id"]] == [self.draft])
            drafts = [row for row in drafts if row.get("id") != own["id"]]
        # The general selector ignores unmarked and human drafts. A
        # Works create must never compete with either, even before tagging.
        require(all(isinstance(row, dict) and row.get("draft") is False for row in drafts))
        require(select_release(self.git, drafts, self.sha)["mode"] == "create")

    def refresh(self):
        """Start the single-use attempt through the public resolver."""
        from release_state import resolve
        return resolve(self.git, self.api, sha=self.sha, ref=MAIN, switch="true", transport=self.transport,
                       works_review=self)

    def _refresh(self):
        """Recheck the transfer only inside the transition that owns this thread."""
        from release_state import _resolve
        require(self._transition_thread == threading.get_ident() and isinstance(self.handoff, Handoff))
        return _resolve(self.git, self.api, sha=self.sha, ref=MAIN, switch="true", workflow="ci.yml",
                        module_root="", delivered_sha="", expected_source="", transport=self.transport,
                        emit=None, works_review=self, handoff=self.handoff, create=self)

    def transfer(self, sha, version, *, repository, prepared, output, memories):
        with self.step("build", "draft"):
            require(not memories and repository == self.api.repository and prepared is None and output is None)
            require(sha == self.sha and version == self.version["version"] and self.initial is not None)
            receipt = self.binding()
            outputs = {"artifact-id": str(receipt["id"]), "artifact-digest": receipt["digest"]}
            self.handoff = Handoff(self.initial, self.version, outputs, self.run)
            self._refresh()
            return outputs.copy()


def require_create(create, git, api):
    if type(create) is not Create or create.api is not api or create.git is not git or api.repository != WORKS_REPOSITORY:
        raise ReleaseError("Works release withheld")
