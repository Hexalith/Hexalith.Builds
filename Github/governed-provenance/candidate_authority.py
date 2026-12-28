"""Trusted Builds checkout only. Never import from the candidate or use its configuration."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
BUILDS = "Hexalith/Hexalith.Builds"
API = "https://api.github.com/repos/"
CALLER = ".github/workflows/candidate.yml"
ENVIRONMENT = "candidate-policy"
ISSUER = "https://token.actions.githubusercontent.com"
PR_TRIGGER = "  pull_request:\n    types: [opened, synchronize, reopened, edited]\n"


def require(ok, reason="authority-unavailable"):
    if not ok:
        raise ValueError(reason)


def unique(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), "duplicate-request-field")
    return value


def loads(value):
    return json.loads(value, object_pairs_hook=unique)


def get_json(url, token=None):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "hexalith-candidate-policy/1",
               "Cache-Control": "no-cache"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(1024 * 1024 + 1)
    require(len(data) <= 1024 * 1024, "authority-response-too-large")
    return loads(data)


def decode(value):
    require(re.fullmatch(r"[A-Za-z0-9_-]+", value))
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def proof(env, get, audience, role):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    endpoint = env["ACTIONS_ID_TOKEN_REQUEST_URL"]
    url = endpoint + ("&" if "?" in endpoint else "?") + "audience=" + urllib.parse.quote(audience, safe="")
    token = get(url, env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"])["value"]
    header, body, signature = token.split(".")
    metadata = loads(decode(header))
    keys = get(ISSUER + "/.well-known/jwks", None)["keys"]
    key, = [k for k in keys if k["kid"] == metadata["kid"]]
    require(metadata["alg"] == key.get("alg", "RS256") == "RS256" and key["kty"] == "RSA"
            and key.get("use", "sig") == "sig")
    numbers = rsa.RSAPublicNumbers(int.from_bytes(decode(key["e"]), "big"), int.from_bytes(decode(key["n"]), "big"))
    numbers.public_key().verify(decode(signature), (header + "." + body).encode("ascii"),
                                padding.PKCS1v15(), hashes.SHA256())
    claims = loads(decode(body))
    now = int(time.time())
    expected = {"iss": ISSUER, "aud": audience, "repository": env["GITHUB_REPOSITORY"],
                "run_id": env["GITHUB_RUN_ID"], "run_attempt": env["GITHUB_RUN_ATTEMPT"],
                "event_name": env["GITHUB_EVENT_NAME"], "sha": env["GITHUB_SHA"], "ref": env["GITHUB_REF"],
                "workflow_ref": env["GITHUB_REPOSITORY"] + "/" + CALLER + "@" + env["GITHUB_REF"],
                "workflow_sha": env["GITHUB_SHA"], "runner_environment": "github-hosted",
                "job_workflow_sha": env["CANDIDATE_BUILDS_WORKFLOW_SHA"]}
    if role == "policy":
        expected["environment"] = ENVIRONMENT
    require(all(claims.get(k) == v for k, v in expected.items())
            and all(type(claims[k]) is int for k in ("nbf", "iat", "exp"))
            and now - 60 <= claims["iat"] <= now < claims["exp"] <= claims["iat"] + 600
            and claims["nbf"] <= now, "issuer-authentication-required")
    prefix = BUILDS + "/.github/workflows/candidate-" + role + ".yml@"
    workflow = claims["job_workflow_ref"]
    tag = workflow.removeprefix(prefix).removeprefix("refs/tags/")
    require(workflow.startswith(prefix) and re.fullmatch(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", tag),
            "issuer-workflow-mismatch")
    return token, tag, claims


def enrollment(env, get, role):
    require(env["GITHUB_JOB"] == {"policy": "issue", "consumer": "integration"}[role],
            "issuer-workflow-mismatch")
    repo = env["GITHUB_REPOSITORY"]
    entry = loads((HERE / "candidate-enrollment.json").read_bytes()).get(repo)
    require(entry and re.fullmatch("[a-z][a-z0-9-]*", entry["ModuleId"])
            and type(entry["PullRequests"]) is bool and type(entry["ReviewerId"]) is int and entry["ReviewerId"] > 0
            and type(entry["ReleaseActorId"]) is int and entry["ReleaseActorId"] > 0
            and set(entry) == {"ModuleId", "ReviewerId", "ReleaseActorId", "PullRequests", "Artifacts", "IsolatedProjects", "ToolVersion", "Suite"}
            and entry["Suite"] and entry["Artifacts"] and entry["IsolatedProjects"], "issuer-not-enrolled")
    _, tag, claims = proof(env, get, "hexalith-candidate-bootstrap-" + role, role)
    sha = env["CANDIDATE_BUILDS_WORKFLOW_SHA"]
    checkout = subprocess.check_output(["git", "-C", HERE, "rev-parse", "HEAD"], text=True).strip()
    require(sha == checkout and re.fullmatch("[0-9a-f]{40}", sha), "issuer-workflow-mismatch")
    root = API + BUILDS
    release = get(root + "/releases/tags/" + tag, env["GH_TOKEN"])
    ref = get(root + "/git/ref/tags/" + tag, env["GH_TOKEN"])["object"]
    if ref["type"] == "tag":
        ref = get(root + "/git/tags/" + ref["sha"], env["GH_TOKEN"])["object"]
    require(release["tag_name"] == tag and release["immutable"] is True and release["draft"] is False
            and release["prerelease"] is False and ref["type"] == "commit" and ref["sha"] == sha,
            "issuer-workflow-mismatch")
    caller = (HERE / "candidate-caller.yml.in").read_bytes().replace(b"[[ builds_tag ]]", tag.encode())
    caller = caller.replace(b"[[ module ]]", entry["ModuleId"].encode()).replace(
        b"[[ pr_trigger ]]", PR_TRIGGER.encode() if entry["PullRequests"] else b"")
    source = get(f"{API}{repo}/contents/{CALLER}?ref={claims['workflow_sha']}", env["GH_TOKEN"])
    require(source["encoding"] == "base64" and base64.b64decode(source["content"]) == caller,
            "issuer-workflow-mismatch")
    require((entry["PullRequests"] and claims["event_name"] == "pull_request") or
            (claims["event_name"] == "workflow_dispatch" and claims["actor_id"] == str(entry["ReleaseActorId"])),
            "authenticated-request-required")
    # Bind the literal OIDC ref form used by this release for both workflows.
    return dict(entry, WorkflowRef=claims["job_workflow_ref"].replace("candidate-consumer.yml@", "candidate-policy.yml@"),
                WorkflowSha=sha, Repository=repo, Environment=ENVIRONMENT, CallerWorkflowPath=CALLER,
                CallerContentIdentity="sha256:" + hashlib.sha256(caller).hexdigest(),
                ConsumerJobId="integration", ConsumerJobName="consumer / integration")


def approval(root, env, get, entry):
    token = env["GH_TOKEN"]
    run_id, attempt = env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"]
    run = f"{root}/actions/runs/{run_id}"
    environment = get(root + "/environments/" + ENVIRONMENT, token)
    rules = [r for r in environment["protection_rules"] if r["type"] == "required_reviewers"]
    reason = "approval-unavailable"
    require(environment["name"] == ENVIRONMENT and environment["can_admins_bypass"] is False
            and len(rules) == 1 and len(rules[0]["reviewers"]) == 1, reason)
    policy = environment["deployment_branch_policy"]
    branches = get(root + "/environments/candidate-policy/deployment-branch-policies?per_page=100", token)
    expected = {"main", "refs/pull/*/merge"} if entry["PullRequests"] else {"main"}
    require(policy["protected_branches"] is False and policy["custom_branch_policies"] is True
            and branches["total_count"] == len(branches["branch_policies"]) == len(expected)
            and {rule["name"] for rule in branches["branch_policies"] if rule["type"] == "branch"} == expected,
            reason)
    reviewer = rules[0]["reviewers"][0]
    require(reviewer["type"] == "User" and reviewer["reviewer"]["id"] == entry["ReviewerId"], reason)
    reviews = [r for r in get(run + "/approvals", token)
               if any(e["name"] == ENVIRONMENT for e in r["environments"])]
    require(all(r["state"] == "approved" and r["user"]["id"] == entry["ReviewerId"]
                and len(r["environments"]) == 1 and r["environments"][0]["id"] == environment["id"]
                for r in reviews) and sum(r["comment"] == f"candidate-policy {run_id}/{attempt}" for r in reviews) == 1,
            reason)
    jobs = get(f"{run}/attempts/{attempt}/jobs?per_page=100&page=1", token)
    issuing = [j for j in jobs["jobs"] if j["name"] == "issuer / issue"]
    require(len(issuing) == 1 and jobs["total_count"] == len(jobs["jobs"]), reason)
    job = issuing[0]
    link = f"https://github.com/{env['GITHUB_REPOSITORY']}/actions/runs/{run_id}/job/{job['id']}"
    require(job["run_id"] == int(run_id) and job["run_attempt"] == int(attempt) and job["status"] == "in_progress"
            and job["runner_group_name"] == "GitHub Actions" and job["labels"] == ["ubuntu-latest"]
            and job["html_url"] == link, reason)
    deployments = get(f"{root}/deployments?environment=candidate-policy&sha={env['GITHUB_SHA']}&per_page=100", token)
    require(len(deployments) < 100, "authority-pagination-incomplete")
    matched = []
    for deployment in deployments:
        statuses = get(f"{root}/deployments/{deployment['id']}/statuses?per_page=100", token)
        require(len(statuses) < 100, "authority-pagination-incomplete")
        if (deployment["environment"] == ENVIRONMENT and deployment["sha"] == env["GITHUB_SHA"]
                and statuses and statuses[0]["log_url"] == link and statuses[0]["state"] == "in_progress"):
            matched.append(deployment["id"])
    require(len(matched) == 1, reason)
    return {"issuerJobId": job["id"], "deploymentId": matched[0], "environmentId": environment["id"]}
