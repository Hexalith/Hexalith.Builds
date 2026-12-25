#!/usr/bin/env python3
"""Prepare Linux custom jobs through the single shared loader and build APIs."""

from __future__ import annotations

import argparse
from dataclasses import replace
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from ci_config import ConfigError
from ci_pipeline import (PipelineError, PreparedConfig, classified_projects, initialize_submodules,
                         preparation_environment, prepare_config, restore_and_build,
                         validate_qualification_request, write_outputs, write_stage_outputs)


def environment_config(prepared: PreparedConfig, job_name: str) -> PreparedConfig:
    """Select enabled per-job setup without changing discovery or test ownership."""
    if not job_name:
        return prepared
    jobs = prepared.document["jobs"]
    if job_name not in jobs:
        raise PipelineError("custom job is not enabled by the delivered CI configuration")
    document = dict(prepared.document)
    document.update(jobs[job_name].get("setup", {}))
    return replace(prepared, document=document)


def prepare_works_package_inputs(*, coordinator, inputs, repos, reader, parse_action, scratch, cache, attempts):
    """Run only the offline Works package action. No hosted phase selects this API."""
    import works_staging as staging

    attempt = attempts.begin()
    staging.check(not staging.PRODUCT_ENV.intersection(os.environ), "prefilled")
    scratch_path = staging.physical(scratch)
    scratch_info = scratch_path.stat()
    staging.check(scratch_path == Path(os.environ["TMPDIR"])
                  and scratch_info.st_uid == os.geteuid()
                  and scratch_info.st_mode & 0o077 == 0
                  and not scratch_path.is_relative_to(staging.physical(coordinator))
                  and not scratch_path.is_relative_to(staging.physical(repos)), "job-root")
    staging.check(all(line.split(":")[0].strip() == "lo"
                      for line in Path("/proc/net/dev").read_text().splitlines()[2:]), "offline-only")
    inputs = staging.strict_json(inputs)
    selection = staging.digest(staging.encode(inputs))
    staging.check(selection == reader.inputs_digest, "reviewed-inputs")
    revision = staging.selection(inputs, repos, reader)
    action = staging.action_files(coordinator, inputs, reader)
    step = staging.composite_step(parse_action, action[1])
    sdk = staging.physical(Path(os.environ["DOTNET_ROOT"]))
    staging.physical(sdk / "dotnet")

    create = inputs["request"]["action"] == "create"
    if create:
        from release_build import works_plan, seal_works
        plan = works_plan(inputs, repos, reader)
        attempts.reserve(attempt, staging.strict_json(plan)["issued"], reader)
    temporary = Path(tempfile.mkdtemp(dir=scratch_path, prefix="works-"))
    install_sigterm = threading.current_thread() is threading.main_thread()
    previous_sigterm = None
    if install_sigterm:
        def handle_sigterm(_signum, _frame):
            raise SystemExit(143)
        previous_sigterm = signal.signal(signal.SIGTERM, handle_sigterm)
    try:
        job = staging.physical(temporary)
        env = dict(PATH=f"{sdk}:/usr/bin:/bin", DOTNET_ROOT=str(sdk),
                   TMPDIR=str(job), TMP=str(job), TEMP=str(job), HOME=str(job / "home"),
                   PYTHONSAFEPATH="1", PYTHONNOUSERSITE="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file",
                   GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
                   DOTNET_CLI_TELEMETRY_OPTOUT="1", DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE="true",
                   DOTNET_GENERATE_ASPNET_CERTIFICATE="false", DOTNET_NOLOGO="1")
        binding, before = staging.stage(job, inputs, repos, env, prepare_config)
        staging.cache_inputs(job, cache, inputs, binding)
        before[staging.RESTORE_CACHE] = staging.restore_cache(job, empty=True)
        staging.check_sdk(job, inputs, env)
        env.update(WORKS_PRODUCT=str(job / "product"), WORKS_PRODUCT_REVISION=revision,
                   WORKS_ATTEMPT=attempt, WORKS_INPUTS=selection, WORKS_COORDINATOR=action[0],
                   WORKS_DIRECTORIES=staging.encode(before).decode())

        def recheck(*, empty):
            staging.check(attempts.current == attempt and selection == reader.inputs_digest
                          and revision == staging.selection(inputs, repos, reader), "selection-drift")
            staging.check(action == staging.action_files(coordinator, inputs, reader), "coordinator-drift")
            current = staging.snapshot(job, inputs)
            current[staging.RESTORE_CACHE] = staging.restore_cache(job, empty=empty)
            staging.check(before == current, "stage-replaced")
            staging.verify_cache(job, inputs)

        recheck(empty=True)
        staging.check(not os.path.lexists(job / "works-packages"), "reused-output")
        if create:
            staging.check(plan == works_plan(inputs, repos, reader), "issuance-drift")
        checksum = staging.execute(coordinator, step, env)
        receipt, evidence = staging.collect(job, inputs, attempt, action[0], checksum)
        recheck(empty=False)
        if create:
            staging.check(plan == works_plan(inputs, repos, reader), "issuance-drift")
            artifact = seal_works(plan, receipt, evidence, reader)
    finally:
        try:
            staging.retire_tree(temporary)
        finally:
            if install_sigterm and previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)
    if create:
        attempts.complete(receipt, artifact)
        return artifact
    attempts.complete(receipt)
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("request", "prepare", "build"), required=True)
    args = parser.parse_args()
    try:
        if sys.version_info < (3, 12):
            raise PipelineError("Python 3.12 or later is required")
        repository = os.environ.get("CI_REPOSITORY", "")
        module_root = os.environ.get("CI_MODULE_ROOT", "")
        preparation_environment(os.environ.get("CI_PREPARE_ENVIRONMENT", "setup"))
        if args.phase == "request":
            validate_qualification_request(os.environ.get("CI_AUTHORITY_SHA256", ""),
                                           os.environ.get("CI_SOURCE_SHA", ""), os.environ.get("GITHUB_SHA", ""))
            return 0
        prepared = prepare_config(Path(os.environ.get("GITHUB_WORKSPACE", ".")),
                                  repository=repository, module_root=module_root)
        job_name = os.environ.get("CI_CUSTOM_JOB", "")
        environment = environment_config(prepared, job_name)
        if args.phase == "prepare":
            initialize_submodules(prepared)
            write_outputs(prepared, repository=repository)
        else:
            if prepared.document.get("moduleManifest") or prepared.document.get("publishedBuilds"):
                from module_preparation import ensure_for_job
                ensure_for_job(prepared, repository=repository)
            restore_and_build(prepared)
            classified = classified_projects(prepared, repository=repository, module_root=module_root)
            infer_browsers = not (job_name and "browsers" in prepared.document["jobs"][job_name].get("setup", {}))
            write_stage_outputs(environment, classified, infer_browsers=infer_browsers)
        return 0
    except ConfigError as error:
        print(error, file=sys.stderr)
        return getattr(error, "returncode", 1)


if __name__ == "__main__":
    raise SystemExit(main())
