"""Common external tool record encoding. Run only on a protected issuer host."""
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT = Path("/etc/hexalith/tool-qualification")
POLICY = "hexalith.platform.candidate-and-attachment-policy.v1"
KINDS = ("buildsAdoption", "integrationQualification", "platformAcceptance")
BUILDS = "Hexalith/Hexalith.Builds"
PLATFORM = "Hexalith/Hexalith.Platform"
PARTIES = "Hexalith/Hexalith.Parties"
ACTIVE = f"repos/{PLATFORM}/contents/eng/tool-qualification/active.v1.json?ref=main"
DLLS = ("Hexalith.Builds.Module.Cli.dll", "Hexalith.Builds.Tooling.dll")


def require(ok):
    if not ok:
        raise ValueError("tool-qualification-refused")


def encode(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def unique(pairs):
    require(len(pairs) == len(dict(pairs)))
    return dict(pairs)


def parse(raw):
    require(0 < len(raw) <= 1048576)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=lambda _: require(False))


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def positive(n):
    return type(n) is int and 0 < n <= 2**63 - 1


def sha(value):
    return bool(re.fullmatch("sha256:[0-9a-f]{64}", value))


def manifest(binaries):
    require(all(binaries))
    return digest(encode(dict(schema="hexalith.executing-tool-manifest.v1", algorithm="sha256",
                              binaries=[dict(name=n, contentIdentity=digest(b))
                                        for n, b in zip(DLLS, binaries, strict=True)])))


def verify(key, raw, signature):
    with tempfile.TemporaryDirectory() as tmp:
        public, sig = Path(tmp)/"public.der", Path(tmp)/"record.sig"
        public.write_bytes(base64.b64decode(key, validate=True))
        sig.write_bytes(signature)
        subprocess.run(["openssl", "dgst", "-sha256", "-keyform", "DER", "-verify", str(public),
                        "-signature", str(sig)], input=raw, stdout=subprocess.DEVNULL, check=True)


def validate_policy(policy, kinds):
    require(policy["schema"] == "hexalith.tool-trust.v1")
    scope = policy["scope"]
    release = scope["release"]
    require(re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", release["version"]))
    require(sha(release["contentIdentity"]) and len(base64.b64decode(release["packageHash"], validate=True)) == 64)
    require(re.fullmatch("[0-9a-f]{40}", release["buildsCommit"]))
    if len(kinds) > 1:
        require(sha(scope["ownerLock"]) and all(re.fullmatch("[0-9a-f]{40}", scope[k])
                                                for k in ("platformCommit", "referenceCommit")))
    keys, runs, workflows = set(), set(), set()
    for kind in kinds:
        pin = policy["issuers"][kind]
        origin = pin["origin"]
        repo = BUILDS if kind == KINDS[0] else PLATFORM
        require(origin["repository"] == repo and re.fullmatch(r"\.github/workflows/[a-zA-Z0-9_-]+\.yml", origin["workflow"]))
        require(re.fullmatch("[0-9a-f]{40}", origin["source"]) and sha(origin["workflowDigest"]))
        require(sha(pin["evidenceDigest"]) and all(positive(origin[k]) for k in ("repositoryId", "workflowId", "runId", "attempt")))
        key = base64.b64decode(pin["key"], validate=True)
        rsa = ["openssl", "rsa", "-pubin", "-inform", "DER"]
        require(subprocess.run(rsa + ["-outform", "DER"], input=key, capture_output=True, check=True).stdout == key)
        info = subprocess.run(rsa + ["-text", "-noout"], input=key, capture_output=True, check=True).stdout
        bits = re.match(rb"Public-Key: \(([0-9]+) bit\)", info)
        require(bits and int(bits[1]) >= 2048)
        keys.add(key)
        runs.add((repo, origin["runId"]))
        workflows.add((repo, origin["workflow"]))
    require(len(keys) == len(runs) == len(workflows) == len(kinds))


def payload(policy, kind, evidence, prerequisites):
    pin = policy["issuers"][kind]
    scope = policy["scope"]
    require(digest(encode(evidence)) == pin["evidenceDigest"])
    return encode(dict(schema="hexalith.tool-qualification.v1", kind=kind, policyId=POLICY,
                       origin=pin["origin"], scope=scope["release"] if kind == KINDS[0] else scope,
                       evidence=evidence, prerequisites=prerequisites))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        require(False)


def github(path):
    token = (ROOT / "read-token").read_text().strip()
    require(token)
    request = urllib.request.Request("https://api.github.com/" + path,
                                     headers={"Authorization": "Bearer " + token, "Cache-Control": "no-cache, no-store"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
        require(response.status == 200)
        return parse(response.read(1048577))


def contents(response):
    require(response["encoding"] == "base64" and response["type"] == "file")
    return base64.b64decode(response["content"].replace("\n", ""), validate=True)


def current(get):
    index = parse(contents(get(ACTIVE)))
    require(index["schema"] == "hexalith.tool-publications.v1" and set(index["records"]) <= set(KINDS))
    return index["records"]


def provenance(get, kind, pin, publication):
    o = pin["origin"]
    repo, run, attempt = o["repository"], o["runId"], o["attempt"]
    root = f"repos/{repo}/"
    require(publication == pin["publication"] and publication["status"] == "active")
    require(positive(publication["artifactId"]) and sha(publication["digest"]) and sha(publication["recordDigest"]))
    workflow = contents(get(root + "contents/" + o["workflow"] + "?ref=" + o["source"]))
    require(digest(workflow) == o["workflowDigest"])
    artifact = get(root + "actions/artifacts/" + str(publication["artifactId"]))
    require(artifact["id"] == publication["artifactId"] and artifact["expired"] is False
            and artifact["digest"] == publication["digest"] and artifact["name"] == f"{kind}-{run}-{attempt}")
    owner = artifact["workflow_run"]
    require(owner["id"] == run and owner["head_sha"] == o["source"]
            and owner["repository_id"] == owner["head_repository_id"] == o["repositoryId"])
    verify_run(get, repo, run, attempt, o["source"], o["workflow"], "success", o)


def verify_run(get, repo, run, attempt, source, workflow, conclusion, origin=None):
    require(positive(run) and positive(attempt) and re.fullmatch(r"\.github/workflows/[a-zA-Z0-9_-]+\.yml", workflow))
    for suffix in (f"/attempts/{attempt}", ""):
        result = get(f"repos/{repo}/actions/runs/{run}" + suffix)
        require(positive(result["id"]) and positive(result["run_attempt"])
                and result["id"] == run and result["run_attempt"] == attempt and result["status"] == "completed"
                and result["conclusion"] == conclusion and result["path"] == workflow and result["head_sha"] == source
                and all(result[k]["full_name"] == repo for k in ("repository", "head_repository")))
        if origin is not None:
            require(result["workflow_id"] == origin["workflowId"] and result["head_branch"] == "main"
                    and result["event"] in ("push", "workflow_dispatch")
                    and all(result[k]["id"] == origin["repositoryId"] for k in ("repository", "head_repository")))


    return result


def verify_release(get, repo, tag, commit):
    require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag))
    prefix = f"repos/{repo}/"
    release = get(prefix+"releases/tags/"+tag)
    ref = get(prefix+"git/ref/tags/"+tag)["object"]
    if ref["type"] == "tag":
        require(re.fullmatch("[0-9a-f]{40}", ref["sha"]))
        ref = get(prefix+"git/tags/"+ref["sha"])["object"]
    require(release["tag_name"] == tag and release["immutable"] is True and release["draft"] is False
            and release["prerelease"] is False and ref["type"] == "commit" and ref["sha"] == commit)


def prerequisite(root, policy, kind, previous, active, get):
    pin = policy["issuers"][kind]
    pub = active[kind]
    provenance(get, kind, pin, pub)
    archive = (root / (kind + ".zip")).read_bytes()
    require(digest(archive) == pub["digest"])
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        require(sorted(bundle.namelist()) == ["record.json", "record.sig"]
                and all(0 < entry.file_size <= 262144 for entry in bundle.infolist()))
        raw = bundle.read("record.json")
        require(digest(raw) == pub["recordDigest"])
        verify(pin["key"], raw, bundle.read("record.sig"))
    require(raw == payload(policy, kind, parse(raw)["evidence"], previous))
    return pub["recordDigest"]


def issue(kind, check, output, root=ROOT, get=github):
    policy = parse((root/"policy.json").read_bytes())
    prior = KINDS[:KINDS.index(kind)]
    validate_policy(policy, (*prior, kind))
    pin = policy["issuers"][kind]
    raw = (root/(kind + ".evidence.json")).read_bytes()
    require(digest(raw) == pin["evidenceDigest"])
    evidence = parse(raw)
    require(evidence["purpose"] == kind and evidence["policyId"] == POLICY)
    scope = policy["scope"]
    require(evidence["scope"] == (scope["release"] if not prior else scope))
    binaries = [(root/"executor"/name).read_bytes() for name in DLLS]
    require(manifest(binaries) == scope["release"]["contentIdentity"])
    check(evidence, root, binaries, get, pin)
    active = current(get) if prior else {}
    refs = {}
    for previous in prior:
        refs[previous] = prerequisite(root, policy, previous, refs, active, get)
    if prior:
        require(current(get) == active)
    body = payload(policy, kind, evidence, refs)
    require(len(body) <= 262144)
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(root/(kind + ".pem"))],
                         input=body, capture_output=True, check=True).stdout
    verify(pin["key"], body, sig)
    output.mkdir(mode=0o700)
    (output/"record.json").write_bytes(body)
    (output/"record.sig").write_bytes(sig)


def command(kind, check):
    try:
        require(len(sys.argv) == 2)
        issue(kind, check, Path(sys.argv[1]))
    except (ValueError, KeyError, TypeError, IndexError, OSError, subprocess.SubprocessError, zipfile.BadZipFile):
        sys.exit("tool-qualification-refused")
