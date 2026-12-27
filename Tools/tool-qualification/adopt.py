"""Builds policy adoption producer."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qualification import BUILDS, command, digest, positive, require, sha, verify_release, verify_run, contents, parse


def check(evidence, root, binaries, get, pin):
    release = evidence["scope"]
    require(evidence["repository"] == BUILDS and evidence["tag"] == "v" + release["version"]
            and evidence["source"] == release["buildsCommit"])
    verify_release(get, BUILDS, evidence["tag"], release["buildsCommit"])
    verify_run(get, BUILDS, evidence["ciRun"], evidence["ciAttempt"], release["buildsCommit"],
               ".github/workflows/builds-ci.yml", "success")
    workflows = evidence["workflows"]
    require(set(workflows) == {"candidate-policy.yml", "candidate-consumer.yml", "ci.yml"})
    for name, value in workflows.items():
        path = f"repos/{BUILDS}/contents/.github/workflows/{name}?ref=" + release["buildsCommit"]
        require(sha(value) and value == digest(contents(get(path))))
    tests = evidence["conformance"]
    require(set(tests) == {"runner", "issuer", "consumer", "selection", "no-reuse", "attachments",
                           "deadlines", "withdrawal", "cleanup", "refusals"})
    require(set(pin["requiredTests"]) == set(tests))
    for group, test in tests.items():
        raw = (root/"reports"/(group + ".json")).read_bytes()
        require(digest(raw) == test["reportDigest"])
        report = parse(raw)
        expected = pin["requiredTests"][group]
        require(report["scope"] == release and report["policyId"] == evidence["policyId"]
                and report["group"] == group and report["runId"] == evidence["ciRun"]
                and report["attempt"] == evidence["ciAttempt"] and report["workflows"] == workflows
                and isinstance(expected, list) and all(isinstance(t, str) and t.strip() for t in expected)
                and len(set(expected)) == len(expected) == test["required"]
                and report["results"] == {case: "passed" for case in expected})
        require(positive(test["required"]) and positive(test["passed"]) and test["passed"] == test["required"]
                and test["skipped"] == 0 and type(test["skipped"]) is int and sha(test["reportDigest"]))


if __name__ == "__main__":
    command("buildsAdoption", check)
