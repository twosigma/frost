#!/usr/bin/env python3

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

"""Publish and fetch the FROST CI container image via GHCR with tar fallback.

Uses only the Python standard library and tests/ci_reuse.py so CI can invoke it
directly on the runner host before any container is available.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import ci_reuse

DEFAULT_REGISTRY = "ghcr.io"
IMAGE_PACKAGE_NAME = "frost-dev"
DEFAULT_ARCHIVE = Path("/tmp/frost-dev.tar")
DEFAULT_IMAGE = "frost-dev:latest"
PULL_RETRY_DELAYS = (5, 15)
PUSH_RETRY_DELAYS = (5,)

_PERMISSION_MARKERS = (
    "denied",
    "unauthorized",
    "forbidden",
    "permission",
    "authentication required",
    "write:packages",
    "401",
    "403",
)
_TAG_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def image_ref(repository: str, tools_id: str, registry: str = DEFAULT_REGISTRY) -> str:
    """Return the content-addressed OCI image reference for ``tools_id``."""
    repo = repository.strip().lower().strip("/")
    host = registry.strip().rstrip("/")
    tag = tools_id.strip()
    if not repo or "/" not in repo:
        raise ValueError(f"repository must be owner/name, got {repository!r}")
    if not host:
        raise ValueError("registry must be non-empty")
    if not _TAG_PATTERN.fullmatch(tag):
        raise ValueError(f"invalid OCI image tag: {tools_id!r}")
    return f"{host}/{repo}/{IMAGE_PACKAGE_NAME}:{tag}"


def _registry_from_ref(ref: str) -> str:
    """Extract the registry hostname from a full image reference."""
    host, sep, _ = ref.partition("/")
    if not sep or not host:
        raise ValueError(f"expected registry/repository:tag, got {ref!r}")
    return host


def _is_permission_error(text: str) -> bool:
    """Return True when docker stderr indicates registry auth or permission denial."""
    lowered = text.lower()
    return any(marker in lowered for marker in _PERMISSION_MARKERS)


def _summarize_error(result: subprocess.CompletedProcess[str]) -> str:
    """Return a concise single-line summary of a failed docker command."""
    detail = (result.stderr or result.stdout or "").strip()
    if not detail:
        return f"exit status {result.returncode}"
    return " | ".join(line.strip() for line in detail.splitlines()[-3:] if line.strip())


def _docker_login(registry: str, actor: str, token: str) -> tuple[bool, str]:
    """Authenticate Docker to ``registry`` without echoing the credential."""
    result = subprocess.run(
        ["docker", "login", registry, "-u", actor, "--password-stdin"],
        input=token,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode == 0:
        return True, ""
    return False, _summarize_error(result)


def _manifest_exists(ref: str) -> bool:
    """Return True when ``ref`` is already published and readable in the registry."""
    result = subprocess.run(
        ["docker", "manifest", "inspect", ref],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result.returncode == 0


def _push_with_retries(image: str, ref: str) -> tuple[bool, str]:
    """Tag and push ``image`` to ``ref``, stopping early on permission errors."""
    tag_result = subprocess.run(
        ["docker", "tag", image, ref],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if tag_result.returncode != 0:
        return False, _summarize_error(tag_result)

    attempts = len(PUSH_RETRY_DELAYS) + 1
    last_error = ""
    for attempt in range(attempts):
        push_result = subprocess.run(
            ["docker", "push", ref],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        if push_result.returncode == 0:
            return True, ""
        last_error = _summarize_error(push_result)
        if _is_permission_error(last_error) or attempt == attempts - 1:
            return False, last_error
        delay = PUSH_RETRY_DELAYS[attempt]
        print(
            f"docker push {ref} failed ({last_error}); retrying in {delay}s",
            flush=True,
        )
        time.sleep(delay)
    return False, last_error


def publish(
    image: str = DEFAULT_IMAGE,
    archive: Path = DEFAULT_ARCHIVE,
    *,
    registry: str = DEFAULT_REGISTRY,
    repository: str = "",
    actor: str = "",
    token: str = "",
    push_disabled: bool = False,
) -> dict[str, str]:
    """Publish ``image`` to GHCR tagged by ``tools_id`` and save a tar backup."""
    tools_id = ci_reuse.docker_identity(image)
    ref = image_ref(repository, tools_id, registry) if repository.strip() else ""
    source = "artifact"

    if not push_disabled and ref and token:
        logged_in, login_error = _docker_login(
            registry, actor.strip() or "github-actions", token
        )
        if logged_in:
            pushed, push_error = _push_with_retries(image, ref)
            if pushed:
                print(f"Published {ref} to {registry}.", flush=True)
                source = "ghcr"
            elif _is_permission_error(push_error) and _manifest_exists(ref):
                print(
                    f"Registry push to {ref} not permitted ({push_error}), "
                    f"but {ref} already exists in {registry}; consumers will "
                    "pull from GHCR with tar artifact fallback.",
                    flush=True,
                )
                source = "ghcr"
            else:
                print(
                    f"Registry push to {ref} failed ({push_error}); "
                    "falling back to tar artifact.",
                    flush=True,
                )
        else:
            print(
                f"Registry login to {registry} failed ({login_error}); "
                "falling back to tar artifact.",
                flush=True,
            )
    else:
        reason = (
            "disabled by FROST_IMAGE_PUSH_DISABLED"
            if push_disabled
            else ("no registry token or repository configured")
        )
        print(
            f"Registry publish skipped ({reason}); falling back to tar artifact.",
            flush=True,
        )

    archive.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["docker", "save", image, "-o", str(archive)],
        check=True,
        timeout=600,
    )
    print(f"Saved fallback Docker archive to {archive}.", flush=True)

    outputs = {
        "tools_id": tools_id,
        "image_ref": ref,
        "image_source": source,
    }
    for key, value in outputs.items():
        ci_reuse.write_output(key, value)
    return outputs


def fetch(
    source: str,
    *,
    ref: str = "",
    archive: Path = DEFAULT_ARCHIVE,
    image: str = DEFAULT_IMAGE,
    tools_id: str = "",
    actor: str = "",
    token: str = "",
    allow_fallback: bool = False,
) -> str:
    """Pull ``image`` from GHCR or load it from ``archive`` and verify ``tools_id``."""
    if source == "ghcr":
        try:
            if not ref.strip():
                raise ValueError("image_ref is required when image_source is 'ghcr'")
            registry = _registry_from_ref(ref)
            if token:
                logged_in, login_error = _docker_login(
                    registry, actor.strip() or "github-actions", token
                )
                if not logged_in:
                    print(
                        f"Registry login to {registry} failed ({login_error}); "
                        "attempting anonymous pull.",
                        flush=True,
                    )
            attempts = len(PULL_RETRY_DELAYS) + 1
            for attempt in range(attempts):
                pull = subprocess.run(
                    ["docker", "pull", ref],
                    timeout=600,
                    check=False,
                )
                if pull.returncode == 0:
                    break
                if attempt == attempts - 1:
                    raise subprocess.CalledProcessError(pull.returncode, pull.args)
                delay = PULL_RETRY_DELAYS[attempt]
                print(
                    f"docker pull {ref} failed (exit {pull.returncode}); "
                    f"retrying in {delay}s",
                    flush=True,
                )
                time.sleep(delay)
            loaded_id = ci_reuse.docker_identity(ref)
            if tools_id and loaded_id != tools_id:
                raise ValueError(
                    f"loaded image identity {loaded_id} does not match expected {tools_id}"
                )
            subprocess.run(["docker", "tag", ref, image], check=True, timeout=60)
        except (subprocess.SubprocessError, ValueError) as exc:
            if allow_fallback:
                print(
                    f"Registry pull of {ref or '<unset>'} failed ({exc}); "
                    "falling back to tar artifact.",
                    flush=True,
                )
                ci_reuse.write_output("loaded", "false")
                return ""
            raise
    elif source == "artifact":
        if not archive.is_file():
            raise FileNotFoundError(f"fallback Docker archive not found: {archive}")
        subprocess.run(
            ["docker", "load", "--input", str(archive)],
            check=True,
            timeout=600,
        )
        archive.unlink(missing_ok=True)
        loaded_id = ci_reuse.docker_identity(image)
        if tools_id and loaded_id != tools_id:
            raise ValueError(
                f"loaded image identity {loaded_id} does not match expected {tools_id}"
            )
    else:
        raise ValueError(f"unsupported image source: {source!r}")

    ci_reuse.write_output("loaded", "true")
    print(f"Ready: {image} ({loaded_id}) via {source}.", flush=True)
    return loaded_id


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for GitHub Actions composite steps."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    pub = subparsers.add_parser(
        "publish", help="publish frost-dev or write tar fallback"
    )
    pub.add_argument("--image", default=DEFAULT_IMAGE)
    pub.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    pub.add_argument(
        "--registry", default=os.environ.get("FROST_IMAGE_REGISTRY", DEFAULT_REGISTRY)
    )
    pub.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    pub.add_argument("--actor", default=os.environ.get("GITHUB_ACTOR", ""))

    get = subparsers.add_parser("fetch", help="pull frost-dev or load tar fallback")
    get.add_argument("--source", required=True)
    get.add_argument("--ref", default="")
    get.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    get.add_argument("--image", default=DEFAULT_IMAGE)
    get.add_argument("--tools-id", default="")
    get.add_argument("--actor", default=os.environ.get("GITHUB_ACTOR", ""))
    get.add_argument(
        "--allow-fallback",
        action="store_true",
        help="emit loaded=false instead of failing when GHCR pull fails",
    )

    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    if args.command == "publish":
        publish(
            image=args.image,
            archive=args.archive,
            registry=args.registry,
            repository=args.repository,
            actor=args.actor,
            token=token,
            push_disabled=os.environ.get("FROST_IMAGE_PUSH_DISABLED", "")
            in ("1", "true"),
        )
    elif args.command == "fetch":
        fetch(
            args.source,
            ref=args.ref,
            archive=args.archive,
            image=args.image,
            tools_id=args.tools_id,
            actor=args.actor,
            token=token,
            allow_fallback=args.allow_fallback,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
