"""Inert Works release inputs. No signing material or authority leaves this process."""
from datetime import datetime
from copy import deepcopy
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import secrets
from types import SimpleNamespace
import zipfile

import expected_state
import release_state
import release_version
from works_release import Handoff

REPO = "Hexalith/Hexalith.Works"
PRODUCT = "dd9e418155152473615bfa30c990529276ba56f0"
TREE = "5b26cffe51ce5cbe212add033bb6662989817dec"
DELIVERY = "22d62df6ce9fc4a7816c70e97b8132be537571fe"
BASE = "a4ba074bba204baefc290c29827cd7eab26bc5a4"
MAIN = "refs/heads/main"
ROLES = ("Works", "Builds", "CiCd")
PACKAGES = ["Hexalith.Works.Contracts", "Hexalith.Works.Projections", "Hexalith.Works.Reactor",
            "Hexalith.Works.Server", "Hexalith.Works.Testing"]
TESTS = {"passed": 919, "skipped": 0, "sha256": "ee53a23208f663e16e7ca8066c7bc8e9a05c40f1612a811c11dff8375eb9e27c"}
DEPENDENCIES = {
    "EventStore": ["7.4.0", "713f7c77071133f39b4246d3fc15b7ec63d9880f"],
    "PolymorphicSerializations": ["2.0.7", "42d990413c128f735d73cbffa4382d7a8a617d03"],
    "Builds": ["6.22.4", "27a6f6b1123fdc961388b149a0145ffa406a9f97"],
    "publishedBuilds": ["6.22.0", "b3f1e2a9c67a0c974a022697707aab8cfb7a3247"],
    "Platform": "5c9e5cabe0d923a0bc2187c0567e0effe203d9d7",
    "CiCd": DELIVERY,
}


def encoded(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def archive(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as result:
        for path, data in files.items():
            result.writestr(zipfile.ZipInfo(path, (2026, 12, 24, 0, 0, 0)), data)
    return stream.getvalue()


def packages(sha, version, *, rebuilt=False):
    manifest = dict(sha=sha, version=version, packages=[], containers=[])
    files, hashes = {}, {}
    for package in PACKAGES:
        name = f"{package}.{version}.nupkg"
        metadata = (f"<package><metadata><id>{package}</id><version>{version}</version>"
                    f'<repository commit="{sha}"/></metadata></package>')
        if rebuilt and package == "Hexalith.Works.Server":
            metadata += "\n"
        payload = archive({package + ".nuspec": metadata})
        hashes[name] = sha256(payload)
        hashes[f"{package}.{version}.snupkg"] = sha256(archive({package + ".pdb": b"inert symbols"}))
        files["packages/" + name] = payload
        manifest["packages"].append({"id": package, "path": "packages/" + name})
    return archive({"release-manifest.json": encoded(manifest), **files}), hashes


class AcceptedDelivery:
    """Read the actual perimeter and tag objects from wrapper-owned checkouts."""

    def clone(self, directory, branch):
        source = expected_state.Git(Path(os.environ["WORKS_RELEASE_DELIVERY"]))
        if (branch != "delivered/Hexalith.Works"
                or source.run("rev-parse", "refs/heads/" + branch).decode().strip() != DELIVERY
                or source.run("rev-parse", "HEAD").decode().strip() != DELIVERY):
            raise AssertionError("unexpected accepted branch")
        return source

    def builds(self, directory, tags):
        source = expected_state.Git(Path(os.environ["HexalithBuildsRoot"]))
        if tags != ("v6.22.4",) or source.run("rev-parse", "v6.22.4^{commit}").decode().strip() != (
                "27a6f6b1123fdc961388b149a0145ffa406a9f97"):
            raise AssertionError("unexpected catalog")
        return source


class Register:
    """Stand-in for protected issuance, principal authentication and revocation."""

    run_id = "4434df6e-863b-4817-ab62-09568128e570"
    operator = "inert-operator"
    instant = datetime.fromisoformat("2026-12-24T10:15:00Z")

    def __init__(self):
        self.keys = {role: secrets.token_bytes(32) for role in ROLES}
        self.revoked = set()
        self.current = {}
        self.signed = []
        self.rows = []
        self.receipt = None
        # Inert proposal, distinct from the actual accepted branch, which
        # has no package workflow. No rendered delivery or pin is changed.
        self.proposed = dict(revision="a" * 40, tree="b" * 40, rendered=sha256(b"inert qualification.yml"),
                             action="e64a4f8e1b0067973b0a5a7fec3650dcac98e8d32e15206e00897a04087d080c",
                             dependencies=sha256(encoded(DEPENDENCIES)))

    def proposal(self):
        return self.proposed.copy()

    def upload(self, request, selection):
        if (request, selection) != self.active or not self.receipt:
            raise ValueError("unbound upload")
        return self.receipt.copy()

    def sign(self, role, card):
        body = encoded(card)
        mac = hmac.digest(self.keys[role], b"hexalith-works-registry-release\0" + body, "sha256")
        return role, body, mac

    def reserve(self, request, selection):
        self.active = (sha256(encoded(request)), sha256(encoded(selection)))
        self.signed.clear()
        for index, role in enumerate(ROLES, 1):
            card = dict(schemaVersion=1, purpose="release", role=role, disposition="approved",
                        decisionId=f"90d4d490-aaad-4800-90ce-02423830ad0{index}",
                        decisionRef=f"record-{index}", approverRef=f"principal-{role}",
                        requestDigest=self.active[0], selectionDigest=self.active[1], runId=self.run_id,
                        decidedAtUtc="2026-12-24T10:05:00Z", validFromUtc="2026-12-24T10:10:00Z",
                        expiresAtUtc="2026-12-24T11:00:00Z", revocationRef=f"register-{role}",
                        dependencies=[], allowedActions=["compare-create"])
            self.current[role] = card["decisionId"]
            self.signed.append(self.sign(role, card))

    def pending(self):
        return self.active

    def generation(self):
        """Model a protected snapshot version without persisting any signing material."""
        return sha256(encoded([self.active, self.operator, self.proposed, self.rows,
                               sha256(self.report_bytes), self.receipt, self.current, sorted(self.revoked),
                               [(role, sha256(body), sha256(mac)) for role, body, mac in self.signed]]))

    def now(self):
        return self.instant

    def decisions(self):
        return self.signed

    def authenticate(self, purpose, signed):
        role, body, mac = signed
        if not hmac.compare_digest(mac, hmac.digest(self.keys[role], purpose.encode() + b"\0" + body, "sha256")):
            raise ValueError("unverified")
        card = json.loads(body)
        if (card["approverRef"] != f"principal-{role}" or card["revocationRef"] != f"register-{role}"
                or card["decisionId"] in self.revoked or self.current[role] != card["decisionId"]):
            raise ValueError("not current")
        return role, body

    def issued(self, request):
        if request != self.active[0]:
            raise ValueError("unknown request")
        return self.rows

    def report(self, run, attempt, check, artifact):
        if (run, attempt, check, artifact) != (11, 2, 31, 41):
            raise ValueError("unknown report")
        return self.report_bytes


class Fixture:
    """Use an ordinary local control or the explicit, reconstructed Works selection."""

    def __init__(self, api, git, transport, product, tree, delivery, tag, base, version):
        self.api, self.git, self.transport = api, git, transport
        self.sha, self.delivery = product, delivery
        self.ci = dict(id=10, head_sha=product, head_branch="main", event="push", run_attempt=1,
                       status="completed", conclusion="success")
        api.runs = [[self.ci]]
        api.clock = lambda: 0
        self.payload, hashes = packages(product, version)
        checksum = "sha256:" + sha256(self.payload)
        self.metadata = dict(id=21, name="release", expired=False, digest=checksum,
                             expires_at="2026-12-25T00:00:00Z", workflow_run=dict(id=20, head_sha=product))
        api.get = self.artifact
        api.artifact_bytes = self.download
        self.reader = Register()
        links = "aa511e74773f866782d0ef1ce888d8fac60663b13619842462c4a43992c0df43" if product == PRODUCT else sha256(b"")
        target = dict(repository=REPO, product=product, tree=tree, delivery=delivery,
                      gitlinks=links, proposal=self.reader.proposal())
        self.request = dict(runId=self.reader.run_id, purpose="release", policy="works-package-create-only/v1",
                            action="compare-create", ref=MAIN, target=deepcopy(target), operator=self.reader.operator,
                            rollbackOwner="inert-rollback", version=version, predecessor=dict(tag=tag, target=base),
                            packages=PACKAGES.copy(), tests=TESTS.copy())
        request = sha256(encoded(self.request))
        self.reader.report_bytes = encoded(dict(scope="works-package-inputs", request=request,
                target=target, version=version, consumers=PACKAGES, tests=TESTS, archives=hashes))
        report = sha256(self.reader.report_bytes)
        completed = "2026-12-24T10:02:00Z"
        self.check = dict(name="custom-package-inputs", id=31, status="completed", conclusion="success",
                          report=report, artifact=41, completedAtUtc=completed)
        self.attempt = dict(issued=3, run=11, attempt=2, request=request, issuer="github-actions",
                            target=target, ref=MAIN, workflow="qualification.yml", event="workflow_dispatch",
                            selector="package-inputs", status="completed", conclusion="success", checks=[self.check])
        self.reader.rows = [self.attempt]
        self.selection = dict(request=request, version=version, predecessor=dict(tag=tag, target=base),
                packages=PACKAGES.copy(), tests=TESTS.copy(), archives=hashes,
                ci=dict(workflow="ci.yml", run=10, attempt=1, event="push", product=product),
                proof=dict(issued=3, run=11, attempt=2, check=31, report=report, artifact=41, completedAtUtc=completed))
        self.reader.reserve(self.request, self.selection)
        self.review = SimpleNamespace(reader=self.reader, request=self.request, selection=self.selection)
        self.sink = []

    @classmethod
    def frozen(cls, api):
        git = release_state.Git(Path(os.environ["WORKS_ROOT"]))
        return cls(api, git, AcceptedDelivery(), PRODUCT, TREE, DELIVERY, "v2.2.1", BASE, "2.2.2")

    def artifact(self, path, *, deadline):
        if path != f"/repos/{REPO}/actions/artifacts/21":
            raise AssertionError("wrong artifact lookup")
        return self.metadata

    def bind(self, **report_changes):
        """Issue coherent records for a changed proposal or report."""
        self.request["tests"] = self.selection["tests"].copy()
        request = sha256(encoded(self.request))
        target = self.request["target"].copy()
        self.attempt.update(request=request, target=target)
        self.selection["request"] = request
        report = json.loads(self.reader.report_bytes)
        report.update(request=request, target=target, tests=self.selection["tests"])
        report.update(report_changes)
        self.reader.report_bytes = encoded(report)
        self.check["report"] = self.selection["proof"]["report"] = sha256(self.reader.report_bytes)
        self.reader.reserve(self.request, self.selection)

    def download(self, identity):
        if identity != 21:
            raise AssertionError("wrong artifact download")
        return self.payload

    def handoff(self, initial, increment="patch"):
        def plugins(operation, config, context):
            return increment if operation == "analyze" else "inert notes"

        computed = release_version.compute_version(self.git, plugins, repository=REPO, sha=self.sha)
        self.reader.receipt = dict(id=21, run=20, digest=self.metadata["digest"])
        build = {"artifact-id": "21", "artifact-digest": self.metadata["digest"]}
        return Handoff(initial, computed, build, 20)

    def resolve(self, **options):
        inputs = dict(sha=self.sha, ref=MAIN, switch="true", delivered_sha=self.delivery,
                      transport=self.transport, emit=self.sink.append, works_review=self.review)
        return release_state.resolve(self.git, self.api, **{**inputs, **options})
