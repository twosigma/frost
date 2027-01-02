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

"""Select the RVY hardware once for simulated models and their programs."""

from collections.abc import Mapping
import sys

HYBRID_DEFINES = ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1")
_RVY = "FROST_RVY"
_HYBRID = "FROST_RVY_HYBRID"
_EXTERNAL = "FROST_RVY_EXTERNAL_TAGS"


def _definitions(args: str) -> dict[str, str]:
    """Read the three design switches in command order, including chained defines."""
    values: dict[str, str] = {}
    for arg in args.split():
        if arg.startswith("+define+"):
            entries = arg[8:].split("+")
        elif arg.startswith(("-D", "--D")):
            entries = [arg.lstrip("-")[1:]]
        elif arg.startswith(("-U", "--U")) and arg.lstrip("-")[1:] in (_RVY, _HYBRID):
            raise ValueError(f"Use FROST_RVY=0 instead of {arg}")
        else:
            continue
        for entry in entries:
            name, _, value = entry.partition("=")
            if name in (_RVY, _HYBRID, _EXTERNAL):
                if value != "1" and not (name == _EXTERNAL and value == "0"):
                    raise ValueError(
                        f"Invalid RVY option {arg}. Set FROST_RVY=0 in the environment to disable RVY"
                    )
                values[name] = value
    return values


def resolve_rvy_args(args: str, env: Mapping[str, str]) -> str:
    """Append the hybrid pair by default. An off build omits both HDL defines.

    Raw HDL options must describe a supported pair.
    """
    setting = env.get(_RVY)
    if setting not in (None, "0", "1"):
        raise ValueError("FROST_RVY must be 0 or 1")
    values = _definitions(args)
    if _HYBRID in values and _RVY not in values:
        raise ValueError("FROST_RVY_HYBRID=1 needs FROST_RVY=1")
    if _RVY in values and _HYBRID not in values:
        raise ValueError("FROST_RVY=1 needs FROST_RVY_HYBRID=1")
    if _HYBRID in env:
        raise ValueError("Use only FROST_RVY=0 or 1 to select the simulation design")
    if _RVY in values:
        if setting == "0":
            raise ValueError(
                f"FROST_RVY={setting} conflicts with FROST_VERILATOR_EXTRA_ARGS"
            )
        return args
    if setting == "0":
        return args
    return " ".join((args, *HYBRID_DEFINES)).strip()


def reader_defines(options: tuple[str, ...], env: Mapping[str, str]) -> tuple[str, ...]:
    """Select the same RVY profile for Yosys and explicit Slang tops as for simulation."""
    resolved = resolve_rvy_args(" ".join(options), env)
    return tuple(flag.replace("+define+", "-D") for flag in resolved.split())


def rvy_enabled(args: str) -> bool:
    """Check already resolved Verilator options without choosing a default."""
    return _RVY in _definitions(args)


def simulation_rvy_settings(args: str, env: Mapping[str, str]) -> dict[str, int]:
    """Match program predecode, startup and tag reservation to the simulated DUT."""
    values = _definitions(resolve_rvy_args(args, env))
    return {name: int(values.get(name, "0")) for name in (_RVY, _HYBRID, _EXTERNAL)}


if __name__ == "__main__":
    # GNU Make's shell function does not inherit variables set in the makefile.
    _, flags, origin, setting, hybrid_origin, hybrid_setting = sys.argv
    env = {} if origin == "undefined" else {_RVY: setting}
    if hybrid_origin != "undefined":
        env[_HYBRID] = hybrid_setting
    try:
        print(resolve_rvy_args(flags, env))
    except ValueError as error:
        sys.exit(str(error))
