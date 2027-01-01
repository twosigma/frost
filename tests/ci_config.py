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

"""Declarative registry of architectural build configurations for tiered CI.

Pure standard-library module runnable directly on hosted runners before Docker
or third-party Python packages are available.
"""

from __future__ import annotations

import argparse
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import sys

PROFILE_ENV_VAR = "FROST_CI_PROFILE"
PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
VALID_TIERS = (0, 1, 2)
VALID_SOFTWARE_ABIS = ("rv64gc", "rv64y_purecap")
DEFAULT_SAIL_CONFIG = "verif/testrig/sail_frost.json"

# Must stay a subset of scripts/frost.py FORWARDED_ENV_PREFIXES / FORWARDED_ENV_NAMES
# so every profile.env setting reaches container executions via ./scripts/frost.py.
FROST_FORWARDED_ENV_PREFIXES: tuple[str, ...] = ("COCOTB_", "FROST_")
FROST_FORWARDED_ENV_NAMES: frozenset[str] = frozenset(
    {
        "DDR_MODEL_BYTES",
        "DDR_MODEL_LATENCY",
        "ENABLE_CACHED_TIER",
        "EXTRA_CFLAGS",
        "FPGA_CPU_CLK_FREQ",
        "MEMORY_LINK_STAGES",
        "MISALIGNED_HW",
        "NUMBER_OF_CPU_CORES",
        "PYTEST_ADDOPTS",
        "SIM_FAST_MAINT",
        "SIM_MEM_SIZE_BYTES",
        "WAVES",
    }
)
# Workflow/tier-owned knobs that profiles must not override via profile.env.
RESERVED_PROFILE_ENV_KEYS: frozenset[str] = frozenset(
    {
        PROFILE_ENV_VAR,
        "FROST_SAIL_CONFIG",
        "FROST_VERILATOR_EXTRA_ARGS",
        "FROST_SIM_CXX",
        "FROST_COVERAGE",
        "FROST_COVERAGE_TOGGLE",
        "FROST_RANDOM_START",
        "FROST_VERILATOR_THREADS",
        "FROST_SKIP_SUBMODULE_INIT",
        "FROST_COCOTB_MEM_CONFIG",
        "FROST_SIM_MODELS",
        "FROST_SIM_SCOPE",
        "FROST_SIM_IMPORT",
        "FROST_SIM_EXPORT",
    }
)
# Environment variables that CocotbRunner._raw_arguments() translates into
# -D<NAME>=<VAL> compile defines at runtime. Profiles must pass them via
# verilator_extra_args so planner and runtime model keys stay identical.
RUNNER_TRANSLATED_DEFINE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "FROST_VEC_FP_ROLLING",
        "FROST_DOT_FP_PAIR",
        "FROST_VEC_FAST_TURN",
        "FROST_VEC_EARLY_LOAD",
        "FROST_VEC_STRIDE_SPAN",
        "FROST_VEC_SUM_UNIT",
    }
)
# Fail-closed allowlist of profile.env keys: every non-reserved Makefile build
# variable plus explicit non-build profile runtime knobs, all forwarded by
# scripts/frost.py.
ALLOWED_PROFILE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DDR_MODEL_BYTES",
        "DDR_MODEL_LATENCY",
        "ENABLE_CACHED_TIER",
        "EXTRA_CFLAGS",
        "FROST_CPU_PERIOD_PS",
        "FROST_FULL_VISIBILITY",
        "FROST_HANG_PROBE",
        "FROST_RETIRE_TRACE",
        "FROST_RVY",
        "FROST_SAIL_RISCV_SIM",
        "MEMORY_LINK_STAGES",
        "MISALIGNED_HW",
        "SIM_FAST_MAINT",
        "SIM_MEM_SIZE_BYTES",
        "WAVES",
    }
)


@dataclass(frozen=True)
class ConfigProfile:
    """One architectural build configuration in the tiered CI policy."""

    name: str
    display_name: str
    tier: int
    enabled: bool
    verilator_extra_args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    supports_vector: bool = True
    software_abi: str = "rv64gc"
    sail_config: str = DEFAULT_SAIL_CONFIG
    tier1_unit_mark: str = ""
    tier1_formal_prefix: str = ""
    tier1_exclude_shards: tuple[str, ...] = ()
    elab_top: str = "frost"
    slang_defines: tuple[str, ...] = ()
    identity_check: bool = False


PROFILES: tuple[ConfigProfile, ...] = (
    ConfigProfile(
        name="rvy-hybrid",
        display_name="RVY hybrid",
        tier=0,
        enabled=True,
        verilator_extra_args=(),
        env=(),
        supports_vector=True,
        software_abi="rv64gc",
        sail_config=DEFAULT_SAIL_CONFIG,
        elab_top="frost",
        slang_defines=(),
        identity_check=False,
    ),
    ConfigProfile(
        name="non-rvy",
        display_name="non-RVY",
        tier=1,
        enabled=False,
        verilator_extra_args=(),
        env=(("FROST_RVY", "0"),),
        supports_vector=True,
        software_abi="rv64gc",
        sail_config=DEFAULT_SAIL_CONFIG,
        elab_top="frost",
        slang_defines=(),
        identity_check=True,
    ),
    ConfigProfile(
        name="rvy-purecap",
        display_name="RVY purecap",
        tier=2,
        enabled=False,
        verilator_extra_args=(),
        env=(),
        supports_vector=False,
        software_abi="rv64y_purecap",
        sail_config=DEFAULT_SAIL_CONFIG,
        elab_top="frost",
        slang_defines=(),
        identity_check=False,
    ),
)


def sail_config_path(profile: ConfigProfile, *, root: Path | None = None) -> Path:
    """Resolve the Sail base in the same checkout as the other inputs."""
    if root is None:
        root = Path(__file__).resolve().parents[1]
    directory = root / "verif" / "testrig"
    name = Path(profile.sail_config).name
    path = directory / name
    if (
        profile.sail_config != f"verif/testrig/{name}"
        or not re.fullmatch(r"[A-Za-z0-9_-]+[.]json", name)
        or path.is_symlink()
        or not path.is_file()
    ):
        raise ValueError(
            f"profile {profile.name!r} has invalid or missing sail_config "
            f"{profile.sail_config!r}"
        )
    return path


def _makefile_build_variables() -> tuple[str, ...]:
    """Return the Makefile variables that affect compiled Verilator models."""
    import ci_sim_models

    return tuple(ci_sim_models.MAKEFILE_BUILD_VARIABLES)


def profile_env(profile: ConfigProfile) -> dict[str, str]:
    """Return a mutable dict copy of a profile's extra environment variables."""
    return dict(profile.env)


def profile_verilator_args(profile: ConfigProfile) -> str:
    """Return the space-joined Verilator arguments for a profile."""
    return " ".join(profile.verilator_extra_args).strip()


def is_frost_forwarded_env(key: str) -> bool:
    """Return whether ``scripts/frost.py`` forwards ``key`` into containers."""
    return (
        key.startswith(FROST_FORWARDED_ENV_PREFIXES) or key in FROST_FORWARDED_ENV_NAMES
    )


def validate_profile_env_mapping(
    env_map: Mapping[str, str], *, context: str = "profile.env"
) -> dict[str, str]:
    """Validate and copy a profile environment mapping for safe export."""
    cleaned: dict[str, str] = {}
    for key, value in env_map.items():
        if not isinstance(key, str) or not ENV_KEY_RE.fullmatch(key):
            raise ValueError(f"{context} has invalid env key {key!r}")
        if key in RESERVED_PROFILE_ENV_KEYS:
            raise ValueError(f"{context} must not set reserved key {key!r}")
        if key in RUNNER_TRANSLATED_DEFINE_ENV_KEYS:
            raise ValueError(
                f"{context} must not set runner-translated define env {key!r}; "
                f"pass -D{key}=0|1 in verilator_extra_args instead"
            )
        if not is_frost_forwarded_env(key):
            raise ValueError(
                f"{context} key {key!r} is not forwarded by scripts/frost.py"
            )
        if key not in ALLOWED_PROFILE_ENV_KEYS:
            raise ValueError(
                f"{context} key {key!r} is not an allowed profile env variable"
            )
        if not isinstance(value, str) or any(c in value for c in ("\n", "\r", "\0")):
            raise ValueError(f"{context} key {key!r} has invalid value {value!r}")
        if key == "FROST_RVY" and value not in ("0", "1"):
            raise ValueError(f"{context} FROST_RVY must be 0 or 1")
        if key == "FROST_SAIL_RISCV_SIM" and not value.strip():
            raise ValueError(
                f"{context} key 'FROST_SAIL_RISCV_SIM' must be non-empty "
                "(omit the key to use the default executable)"
            )
        cleaned[key] = value
    return cleaned


def write_profile_env(
    env_map: Mapping[str, str],
    *,
    github_env: Path | None = None,
    docker_env_file: Path | None = None,
) -> dict[str, str]:
    """Validate profile env vars and emit them to GITHUB_ENV and/or a docker env-file."""
    cleaned = validate_profile_env_mapping(env_map, context="profile_env")
    lines = "".join(f"{key}={value}\n" for key, value in sorted(cleaned.items()))
    if github_env is not None and lines:
        github_env.parent.mkdir(parents=True, exist_ok=True)
        with github_env.open("a", encoding="utf-8") as stream:
            stream.write(lines)
    if docker_env_file is not None:
        docker_env_file.parent.mkdir(parents=True, exist_ok=True)
        docker_env_file.write_text(lines, encoding="utf-8")
    return cleaned


def effective_build_signature(
    profile: ConfigProfile,
    build_variables: Collection[str] | None = None,
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Return the effective Verilator build signature of a profile.

    Only ``verilator_extra_args`` and profile environment variables tracked in
    ``ci_sim_models.MAKEFILE_BUILD_VARIABLES`` affect compiled simulator keys.
    Non-build variables (such as ``FROST_SAIL_RISCV_SIM``) are excluded so two
    enabled profiles cannot share the same compiled model key unintentionally.
    """
    import ci_sim_models

    tracked = (
        set(_makefile_build_variables())
        if build_variables is None
        else set(build_variables)
    )
    filtered_env = {k: v for k, v in profile.env if k in tracked}
    filtered_env["FROST_SIM_CXX"] = ci_sim_models.IMAGE_DEFAULT_SIM_CXX
    filtered_env["FROST_VERILATOR_EXTRA_ARGS"] = profile_verilator_args(profile)
    canonical = ci_sim_models.settings(profile.elab_top, filtered_env)
    args = tuple(canonical.get("FROST_VERILATOR_EXTRA_ARGS", "").split())
    env_items = tuple(
        sorted(
            (k, v)
            for k, v in canonical.items()
            if k not in ("TOPLEVEL", "FROST_VERILATOR_EXTRA_ARGS")
        )
    )
    return (args, env_items)


def validate_profiles(
    profiles: Sequence[ConfigProfile] = PROFILES,
    *,
    build_variables: Collection[str] | None = None,
) -> None:
    """Validate structural and build-isolation invariants for a profile list."""
    seen_names: set[str] = set()
    tier0_enabled: list[ConfigProfile] = []
    tier1_enabled: list[ConfigProfile] = []
    seen_signatures: dict[tuple[tuple[str, ...], tuple[tuple[str, str], ...]], str] = {}

    for profile in profiles:
        if not PROFILE_NAME_RE.fullmatch(profile.name):
            raise ValueError(f"invalid profile name: {profile.name!r}")
        if profile.name in seen_names:
            raise ValueError(f"duplicate profile name: {profile.name!r}")
        seen_names.add(profile.name)

        if profile.tier not in VALID_TIERS:
            raise ValueError(
                f"profile {profile.name!r} has invalid tier {profile.tier!r}; "
                f"expected one of {VALID_TIERS}"
            )
        if profile.software_abi not in VALID_SOFTWARE_ABIS:
            raise ValueError(
                f"profile {profile.name!r} has invalid software_abi "
                f"{profile.software_abi!r}; expected one of {VALID_SOFTWARE_ABIS}"
            )
        if not profile.display_name.strip():
            raise ValueError(f"profile {profile.name!r} has empty display_name")
        if not profile.elab_top.strip():
            raise ValueError(f"profile {profile.name!r} has empty elab_top")
        if not profile.sail_config.strip():
            raise ValueError(f"profile {profile.name!r} has empty sail_config")
        if any(not arg.strip() for arg in profile.verilator_extra_args):
            raise ValueError(
                f"profile {profile.name!r} has blank entry in verilator_extra_args"
            )
        if any(not d.strip() for d in profile.slang_defines):
            raise ValueError(
                f"profile {profile.name!r} has blank entry in slang_defines"
            )

        env_keys: set[str] = set()
        for key, _ in profile.env:
            if not key.strip():
                raise ValueError(f"profile {profile.name!r} has blank env key")
            if key in env_keys:
                raise ValueError(f"profile {profile.name!r} duplicates env key {key!r}")
            env_keys.add(key)
        validate_profile_env_mapping(
            dict(profile.env), context=f"profile {profile.name!r} env"
        )

        if not profile.enabled:
            continue

        sail_config_path(profile)
        if profile.tier == 0 and profile.sail_config != DEFAULT_SAIL_CONFIG:
            raise ValueError(
                f"enabled Tier-0 profile {profile.name!r} must use default "
                f"sail_config {DEFAULT_SAIL_CONFIG!r}, got {profile.sail_config!r}"
            )

        if profile.tier == 0:
            tier0_enabled.append(profile)
        elif profile.tier == 1:
            tier1_enabled.append(profile)
        elif profile.tier == 2 and profile.software_abi != "rv64y_purecap":
            raise ValueError(
                f"enabled Tier-2 profile {profile.name!r} must use "
                f"software_abi='rv64y_purecap', got {profile.software_abi!r}"
            )

        if profile.tier != 2 and profile.software_abi != "rv64gc":
            raise ValueError(f"ordinary programs require rv64gc in {profile.name!r}")
        sig = effective_build_signature(profile, build_variables=build_variables)
        if sig in seen_signatures:
            other = seen_signatures[sig]
            raise ValueError(
                f"enabled profiles {other!r} and {profile.name!r} share the "
                f"same effective Verilator build signature: {sig!r}"
            )
        seen_signatures[sig] = profile.name

    if len(tier0_enabled) != 1:
        names = [p.name for p in tier0_enabled]
        raise ValueError(
            f"expected exactly 1 enabled Tier-0 profile, found {len(names)}: {names}"
        )
    if len(tier1_enabled) > 1:
        names = [p.name for p in tier1_enabled]
        raise ValueError(
            f"expected at most 1 enabled Tier-1 profile, found {len(names)}: {names}"
        )


def enabled_profiles(
    profiles: Sequence[ConfigProfile] = PROFILES,
) -> tuple[ConfigProfile, ...]:
    """Return all enabled profiles after validating the registry."""
    validate_profiles(profiles)
    return tuple(p for p in profiles if p.enabled)


def default_profile(
    profiles: Sequence[ConfigProfile] = PROFILES,
) -> ConfigProfile:
    """Return the sole enabled Tier-0 default profile."""
    validate_profiles(profiles)
    for profile in profiles:
        if profile.enabled and profile.tier == 0:
            return profile
    raise ValueError("no enabled Tier-0 profile found")


def secondary_profile(
    profiles: Sequence[ConfigProfile] = PROFILES,
) -> ConfigProfile | None:
    """Return the enabled Tier-1 secondary profile, or None when inactive."""
    validate_profiles(profiles)
    for profile in profiles:
        if profile.enabled and profile.tier == 1:
            return profile
    return None


def tier2_profiles(
    profiles: Sequence[ConfigProfile] = PROFILES,
) -> tuple[ConfigProfile, ...]:
    """Return all enabled Tier-2 elaboration/weekly profiles."""
    validate_profiles(profiles)
    return tuple(p for p in profiles if p.enabled and p.tier == 2)


def resolve_profile(
    name: str | None = None,
    env: Mapping[str, str] | None = None,
    *,
    profiles: Sequence[ConfigProfile] = PROFILES,
) -> ConfigProfile:
    """Resolve an active configuration profile from an explicit name or environment.

    Unset or blank names resolve to the Tier-0 default profile. Unknown or
    disabled profiles raise ``ValueError`` (fail closed).
    """
    validate_profiles(profiles)
    if name is None:
        env_map = os.environ if env is None else env
        selected = env_map.get(PROFILE_ENV_VAR, "").strip()
    else:
        selected = name.strip()
    if not selected:
        return default_profile(profiles)
    by_name = {p.name: p for p in profiles}
    if selected not in by_name:
        raise ValueError(
            f"unknown configuration profile {selected!r}; "
            f"known profiles: {sorted(by_name)}"
        )
    profile = by_name[selected]
    if not profile.enabled:
        raise ValueError(f"configuration profile {selected!r} is disabled")
    return profile


def _profile_to_dict(profile: ConfigProfile) -> dict[str, object]:
    """Serialize a ConfigProfile to a JSON-friendly dictionary."""
    data = asdict(profile)
    data["env"] = dict(profile.env)
    return data


def main(argv: Sequence[str] | None = None) -> int:
    """Validate, list, or resolve CI configuration profiles."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("validate", help="Validate the profile registry")

    list_parser = subparsers.add_parser("list", help="List registered profiles")
    list_parser.add_argument(
        "--enabled", action="store_true", help="Show only enabled profiles"
    )
    list_parser.add_argument("--json", action="store_true", help="Emit JSON output")

    resolve_parser = subparsers.add_parser(
        "resolve", help="Resolve a profile name or FROST_CI_PROFILE"
    )
    resolve_parser.add_argument("name", nargs="?", default=None)
    resolve_parser.add_argument("--json", action="store_true", help="Emit JSON output")

    env_parser = subparsers.add_parser(
        "write-env",
        help="Validate and write profile_env JSON to GITHUB_ENV and/or a docker env-file",
    )
    env_parser.add_argument(
        "--env-json", required=True, help="JSON object of profile environment variables"
    )
    env_parser.add_argument(
        "--github-env", default="", help="Path to GitHub Actions GITHUB_ENV file"
    )
    env_parser.add_argument(
        "--docker-env-file", default="", help="Path to docker --env-file output"
    )

    args = parser.parse_args(None if argv is None else list(argv))
    if args.command == "validate":
        validate_profiles(PROFILES)
        active = enabled_profiles(PROFILES)
        print(
            f"Validated {len(PROFILES)} configuration profiles "
            f"({len(active)} enabled: {', '.join(p.name for p in active)})."
        )
        return 0
    if args.command == "list":
        validate_profiles(PROFILES)
        selected = enabled_profiles(PROFILES) if args.enabled else PROFILES
        if args.json:
            print(
                json.dumps(
                    [_profile_to_dict(p) for p in selected],
                    separators=(",", ":"),
                )
            )
        else:
            for profile in selected:
                state = "enabled" if profile.enabled else "disabled"
                print(
                    f"{profile.name}\ttier={profile.tier}\t{state}\t"
                    f"vector={int(profile.supports_vector)}\tabi={profile.software_abi}"
                )
        return 0
    if args.command == "resolve":
        profile = resolve_profile(args.name)
        if args.json:
            print(json.dumps(_profile_to_dict(profile), separators=(",", ":")))
        else:
            print(profile.name)
        return 0
    if args.command == "write-env":
        raw = json.loads(args.env_json) if args.env_json.strip() else {}
        if not isinstance(raw, Mapping):
            raise ValueError("--env-json must decode to a JSON object")
        write_profile_env(
            raw,
            github_env=Path(args.github_env) if args.github_env else None,
            docker_env_file=(
                Path(args.docker_env_file) if args.docker_env_file else None
            ),
        )
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
