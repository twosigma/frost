#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Transfer CI inputs on the hosted runner, before the container starts."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

IMAGE = Path("/tmp/frost-dev.tar.zst")
IMAGE_TIMEOUT = 210
SUBMODULE_TIMEOUT = 240
DELAYS = (5, 10)
# Restrict retries to transport diagnostics. A missing artifact, bad gitlink,
# authorization error or digest mismatch cannot be repaired by another attempt.
TRANSIENT = re.compile(
    r"early EOF|unexpected EOF|connection (?:reset|timed out)|i/o timeout|operation too slow\b|"
    r"curl (?:18|28|52|55|56|92)\b|HTTP(?:/\S+)?[ :]+(?:408|429|500|502|503|504)\b|"
    r"returned error: (?:408|429|500|502|503|504)\b|temporary failure in name resolution",
    re.IGNORECASE,
)


def transfer(command: list[str], attempt: int, *, timeout: int | None = None) -> bool:
    """Return False only when another transfer attempt is warranted."""
    try:
        result = subprocess.run(
            command, stderr=subprocess.PIPE, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        if attempt == len(DELAYS):
            raise
        print(f"Transfer timed out after {timeout}s", file=sys.stderr)
    else:
        print(result.stderr, end="", file=sys.stderr)
        if result.returncode == 0:
            return True
        timed_out = command[0] == "timeout" and result.returncode == 124
        if timed_out:
            print(
                f"Submodule transfer timed out after {SUBMODULE_TIMEOUT}s",
                file=sys.stderr,
            )
        if attempt == len(DELAYS) or not (timed_out or TRANSIENT.search(result.stderr)):
            result.check_returncode()
    delay = DELAYS[attempt]
    print(f"Transient transfer failure, retrying in {delay}s", flush=True)
    time.sleep(delay)
    return False


def download_image(digest: str) -> None:
    """Publish only a complete archive matching the image built by this run."""
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("missing or invalid image SHA-256")
    for attempt in range(len(DELAYS) + 1):
        print(
            f"Downloading frost-docker-image, attempt {attempt + 1}/{len(DELAYS) + 1}",
            flush=True,
        )
        with TemporaryDirectory(dir=IMAGE.parent) as fresh:
            command = [
                "gh",
                "run",
                "download",
                os.environ["GITHUB_RUN_ID"],
                "--name",
                "frost-docker-image",
                "--dir",
                fresh,
            ]
            if not transfer(command, attempt, timeout=IMAGE_TIMEOUT):
                continue
            archive = Path(fresh) / IMAGE.name
            with archive.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError("Docker image checksum differs from build-docker")
            archive.replace(IMAGE)
            return


def check_submodules(paths: list[str], recursive: bool) -> None:
    """Check each requested gitlink and reject missing or unpinned children."""
    flags = ["--recursive"] if recursive else []
    status = subprocess.check_output(
        ["git", "submodule", "status", *flags, "--", *paths], text=True
    )
    print(status, end="")
    # Git marks uninitialized, mismatched and conflicted submodules -, + and U.
    lines = status.splitlines()
    if any(not line.startswith(" ") for line in lines) or not set(paths) <= {
        line.split()[1] for line in lines
    }:
        raise ValueError(f"missing or mismatched submodule: {paths}")


def fetch_submodules(paths: list[str], *, recursive: bool = False) -> None:
    """Fetch pinned submodules in a clean Actions checkout."""
    if not paths:
        return
    # Git stores objects under the submodule's logical name, which can
    # differ from its checkout path. Only remove state created by this call.
    git_dir = Path(
        subprocess.check_output(["git", "rev-parse", "--git-dir"], text=True).strip()
    )
    entries = subprocess.check_output(
        [
            "git",
            "config",
            "-z",
            "-f",
            ".gitmodules",
            "--get-regexp",
            r"^submodule\..*\.path$",
        ],
        text=True,
    )
    stores = {}
    for entry in entries.rstrip("\0").split("\0"):
        key, value = entry.split("\n", 1)
        if value in paths:
            name = Path(key.removeprefix("submodule.").removesuffix(".path"))
            if (
                not name.parts
                or name.is_absolute()
                or ".." in name.parts
                or value in stores
            ):
                raise ValueError(f"invalid or ambiguous submodule name for {value}")
            stores[value] = git_dir / "modules" / name
    for path in paths:
        entry = subprocess.check_output(
            ["git", "ls-tree", "HEAD", "--", path], text=True
        )
        if path not in stores or not re.fullmatch(
            r"160000 commit [a-f0-9]{40}\t" + re.escape(path) + r"\n", entry
        ):
            raise ValueError(f"expected a pinned submodule: {path}")
        if stores[path].exists() or (Path(path).exists() and any(Path(path).iterdir())):
            raise ValueError(f"expected a fresh submodule checkout: {path}")
    # Submodule update and status both use the index. Bind it to the checkout.
    subprocess.run(
        ["git", "diff", "--cached", "--exit-code", "HEAD", "--", *paths], check=True
    )
    flags = ["--recursive"] if recursive else []
    for attempt in range(len(DELAYS) + 1):
        # Bound the whole Git process group, including parallel clone helpers.
        # Killing just the parent could leave a clone writing during cleanup.
        command = [
            "timeout",
            "--kill-after=5s",
            f"{SUBMODULE_TIMEOUT}s",
            "git",
            "-c",
            "protocol.version=2",
            "-c",
            "http.lowSpeedLimit=1024",
            "-c",
            "http.lowSpeedTime=60",
            "submodule",
            "update",
            "--init",
            "--checkout",
            "--depth",
            "1",
            "--jobs",
            "8",
            *flags,
            "--",
            *paths,
        ]
        if transfer(command, attempt):
            check_submodules(paths, recursive)
            return
        for path in paths:
            for partial in (Path(path), stores[path]):
                if partial.exists():
                    shutil.rmtree(partial)


if __name__ == "__main__":
    if sys.argv[1:] == ["image"]:
        download_image(os.environ["IMAGE_SHA256"])
    elif sys.argv[1:] == ["submodules"]:
        fetch_submodules(os.environ["PATHS"].split())
        fetch_submodules(os.environ["RECURSIVE"].split(), recursive=True)
    else:
        sys.exit("expected image or submodules")
