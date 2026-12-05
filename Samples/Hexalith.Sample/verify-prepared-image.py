"""Consume the sample's shared OCI input through Docker, without publishing."""
import json
import os
import subprocess

entry = json.loads(os.environ["HEXALITH_PREPARED_OCI"])["sample"]
if entry["platforms"] != ["linux/amd64", "linux/arm64"]:
    raise SystemExit("prepared sample platform inventory is wrong")
subprocess.run(["docker", "load", "--input", entry["dockerAmd64"]], check=True)
try:
    output = subprocess.check_output(["docker", "image", "inspect", entry["image"]], text=True)
    image, = json.loads(output)
    if (image["Os"], image["Architecture"], image["Config"]["Labels"]["org.opencontainers.image.revision"]) != (
            "linux", "amd64", os.environ["GITHUB_SHA"]):
        raise SystemExit("Docker view is not the prepared source-bound amd64 image")
finally:
    subprocess.run(["docker", "image", "rm", entry["image"]], check=True)
