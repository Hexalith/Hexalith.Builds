"""Read-only Works release comparisons. No operational decision reader is installed."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import sys
from uuid import UUID

sys.dont_write_bytecode = True

from release_draft import artifact_inventory, artifact_metadata, strict_json, strict_successor
from release_state import WORKS_REPOSITORY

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


def decisions(reader, request, selection, completed, now):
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
                        dependencies=[], allowedActions=["compare-create"])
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
    try:
        initial = handoff.initial
        require(isinstance(initial, Comparison) and initial.product == sha)
        require(review.reader.pending() == (initial.request, initial.selection))
        selected = strict_json(encode(review.selection))
        require(digest(encode(selected)) == initial.selection)
        return actual_payload(api, sha, handoff, selected, review.reader)
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RecursionError):
        return None


def actual_payload(api, sha, handoff, selected, reader):
    version = selected["version"]
    computed = handoff.version_outputs
    require(computed["no-version"] == "false" and computed["version"] == version
            and computed["last-tag"] == selected["predecessor"]["tag"])
    # Upload identities exist only after build. The trusted release run
    # supplies the receipt, never the earlier package selection.
    artifact = reader.upload(handoff.initial.request, handoff.initial.selection)
    require(positive(handoff.run) and positive(artifact["id"]) and positive(artifact["run"])
            and handoff.run == artifact["run"])
    identity, checksum = artifact["id"], artifact["digest"]
    require(handoff.build_outputs == {"artifact-id": str(identity), "artifact-digest": checksum})
    metadata = api.get(f"/repos/{WORKS_REPOSITORY}/actions/artifacts/{identity}", deadline=api.clock() + 120)
    artifact_metadata(metadata, artifact_id=identity, run_id=handoff.run, digest=checksum, sha=sha, now=reader.now())
    checked = CheckedUpload(encode(artifact), encode(metadata))
    files = {}
    inventory = artifact_inventory(api.artifact_bytes(identity), sha=sha, version=version,
                                   digest=checksum, repository=WORKS_REPOSITORY, files=files)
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
        require(set(selection) == {"request", "version", "predecessor", "packages", "ci", "proof", "tests", "archives"})
        target = reviewed_target(git, sha, delivery, reader)
        require(encode(request) == encode(dict(runId=identifier(reader.run_id), purpose="release",
                policy=POLICY, action="compare-create", ref=MAIN, target=target, operator=reader.operator,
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
        current, expiry = decisions(reader, request_hash, selection_hash, utc(proof["completedAtUtc"]), now)
        result = Comparison(sha, target["tree"], delivery, request_hash, selection_hash, current)
        if handoff is not None:
            require(handoff.initial == result and isinstance(upload, CheckedUpload))
            receipt = reader.upload(request_hash, selection_hash)
            require(encode(receipt) == upload.receipt)
        # A pending pair alone does not change on revocation or a new attempt.
        # Require a consistent protected snapshot through the last owner read.
        require(reader.pending() == (request_hash, selection_hash) and generation == reader.generation())
        finished = reader.now()
        require(now <= finished < expiry)
        if handoff is not None:
            artifact_metadata(strict_json(upload.metadata), artifact_id=receipt["id"], run_id=receipt["run"],
                              digest=receipt["digest"], sha=sha, now=finished)
        return result
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RecursionError):
        return None
