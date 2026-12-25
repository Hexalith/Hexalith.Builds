"""Replay the release build tests with the reviewed Works advisory snapshot.

Run inside the private, offline Builds copy with the frozen
scripts/tests/works-package-inputs.json as the first argument. Only this
process's tests use the snapshot and layerless base image. Neither provides
live audit or registry evidence.
"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import oci_archive
import release_build
import works_staging as staging


def stage_audit(home, cache, inputs):
    """Keep the original nuget.org source and the Builds SDK's own audit policy."""
    manifest = staging.read(inputs)
    staging.check(staging.digest(manifest) == "a77c26adb2c5feaacf7e029db98a5b569c113544888758083b37d738e396a6fc",
                  "unreviewed-works-inputs")
    audit = staging.strict_json(manifest)["audit"]
    pages = {name: audit[name] for name in ("vuln_index.dat", "vuln_data_base.dat", "vuln_data_update.dat")}
    # Unlike the Works package feed, NuGet.ci.Config uses the public service index.
    pages["service_index.dat"] = "5e763505b0587d013ddda3ddb24e80d3c6590ac6ce60916d4278fb9df018e07f"
    staging.check_sentinel(home)
    target = cache / staging.PAGES.name
    target.mkdir()
    for name, expected in pages.items():
        data = staging.read(home / staging.PAGES / name)
        staging.check(staging.digest(data) == expected, "advisory-drift")
        (target / name).write_bytes(data)
    return pages


def check_image(arguments):
    """Read each real SDK archive before assembly, independently of the test target."""
    path = next(arg.split("=", 1)[1] for arg in arguments if arg.startswith("-p:ContainerArchiveOutputPath="))
    files = oci_archive.archive_files(Path(path))
    child, = oci_archive.document(files["index.json"])["manifests"]
    manifest = oci_archive.document(files["blobs/sha256/" + child["digest"][7:]])
    config = oci_archive.document(files["blobs/sha256/" + manifest["config"]["digest"][7:]])["config"]
    assembly = Path(arguments[2]).stem
    staging.check(config.get("Entrypoint") == ["dotnet", f"/app/{assembly}.dll"]
                  and not config.get("Cmd"), "offline-image-command")


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: works_release_checks.py works-package-inputs.json [unittest options]")
    staging.check([row.split(":")[0].strip() for row in Path("/proc/net/dev").read_text().splitlines()[2:]]
                  == ["lo"], "offline-only")
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as temporary:
        cache = Path(temporary)
        pages = stage_audit(Path.home(), cache, Path(os.path.abspath(sys.argv[1])))
        image = Path(__file__).parent / "fixtures/works_offline_image.targets"
        execute = release_build.audited_command

        def verify(arguments, root, version):
            execute(arguments, root, version)
            if "-t:PublishContainer" in arguments:
                check_image(arguments)

        with (patch.dict(os.environ, NUGET_HTTP_CACHE_PATH=temporary, XDG_CACHE_HOME=temporary,
                         CustomAfterMicrosoftCSharpTargets=str(image)),
              patch.object(release_build, "audited_command", verify)):
            program = unittest.main(module="test_release_build", argv=[sys.argv[0], "-v", *sys.argv[2:]],
                                    exit=False)
        for name, expected in pages.items():
            staging.check(staging.digest(staging.read(cache / staging.PAGES.name / name)) == expected,
                          "staged-advisory-drift")
        result = program.result
        return 0 if result.testsRun and result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    sys.exit(main())
