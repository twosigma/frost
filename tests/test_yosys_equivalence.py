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

"""Prove Yosys frontend equivalence and vector FP normalization on real RTL."""

import copy
import json
import hashlib
import os
import re
import resource
import shlex
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from slang_frontend import UNROLL_LIMIT, top_cases
from test_run_yosys import YosysRunner


TOP = "platform_top"
RTL_OPTIONS = "-DSYNTHESIS"
CPU = "cpu/hart/cpu_inst"
BACKEND = f"{CPU}/u_tomasulo"
HOME_INSTANCE = "cpu/cluster_memory/gen_coherent_tier.home"

CASES = {
    "soc_top": "soc",
    "tage_history": f"{CPU}/u_tage_history",
    "dmmu": f"{BACKEND}/u_dmmu",
    "branch_jump_unit": f"{CPU}/branch_resolution_inst/u_branch_resolve",
    "axi_mux": "soc/gen_cached_tier.dma_interconnect",
    "fetch_btb_2w": f"{CPU}/if_stage_inst/u_fetch_btb_2w",
    "lq_coherence_port": f"{BACKEND}/u_coherence_port",
    "store_queue": f"{BACKEND}/u_sq",
    "coherence_home_completions": f"{HOME_INSTANCE}/completions",
    "cpu_ooo": CPU,
    "coherence_l1d": "cpu/hart/gen_coherent_tier.hart_cache/l1d",
    "load_queue": f"{BACKEND}/u_lq",
    "coherence_home": HOME_INSTANCE,
}

ELABORATION_SECONDS = 900
LOWERING_SECONDS = 180
PROOF_SECONDS = 420
# The longest completed ordinary equivalence and word-level SAT attempts took
# 179.76 s and 559.91 s. The former 2.2x rule required at least 396 s and
# 1,232 s in whole seconds. Keep round budgets of 400 s and 21 minutes for
# these bounded attempts, 4 s and 28 s above those minimums respectively.
FRONTEND_EQUIV_SECONDS = 400
FRONTEND_SAT_SECONDS = 1260
# A word-level comparison that runs longer, or that the stage's allowance does
# not reach, is proved again in the second stage (prove_observations), first
# at word level within SECOND_STAGE_WORD_SECONDS of its whole allowance.
SAT_QUERY_SECONDS = 20
SECOND_STAGE_SECONDS = 1200
SECOND_STAGE_WORD_SECONDS = 120
# Map at most this many observation groups together. Mapping expands each
# reader's variable shifts and selects, including their undefined-bit logic.
BIT_LEVEL_GROUPS = 32
# The partitioned proof's allowances after extraction: collection and memory
# mapping for each reader, ordinary equivalence and both SAT stages. A retry
# runs within what the first attempt left of it.
PROVE_SECONDS = (
    4 * LOWERING_SECONDS
    + FRONTEND_EQUIV_SECONDS
    + FRONTEND_SAT_SECONDS
    + SECOND_STAGE_SECONDS
)
# When set, no Yosys process runs past this time.monotonic() value.
DEADLINE: float | None = None
# A cut with more observed ports than this compares the ports of each large
# family (names that differ only in their indices) in groups of up to
# OBSERVATION_GROUP_BITS bits (observation_groups). The Xilinx view's
# coherence_home observes 21,437 ports, most of them single pins of per-bit
# LUT primitives; one query each does not fit the SAT stages' allowances.
OBSERVATION_GROUP_THRESHOLD = 4096
OBSERVATION_GROUP_BITS = 256
OBSERVATION_FAMILY_MIN = 64
MEMORY_LIMIT_BYTES = 14_000_000_000
# Limit each reader's whole-memory retry to this many state/mux bit estimates:
# SIZE * (WIDTH + total read-data width + total write-data width). The mapped
# 65,536-bit direct_data_q, with eight reads and eight writes, costs 1,114,112
# and exhausted a 16 GiB runner. A 262,144 budget is less than a quarter of
# that expansion, leaving room for both readers, xprop and SAT. This is a
# conservative work estimate, not a bound on the solver's memory consumption.
RETRY_MEMORY_BIT_LIMIT = 262_144
# These children load simulation images through file tasks or hierarchical writes.
# Only their port declarations are needed at the proof boundary.
IMAGE_MODULES = ("axi_behavioral_memory", "imem_predecode", "tdp_bram_dc_byte_en")
# Ascending unpacked scalar arrays: logic name[BANKS][ENTRIES]. Native
# read_verilog flattens both dimensions into scalar memory words; slang keeps
# BANKS words and packs each ascending inner dimension into a word, MSB first.
# Give their mapped flops the same logical bank/entry order before pairing.
BANKED_SCALAR_MEMORIES = {"fetch_btb_2w": {"btb_valid": 2}}

Bit = int | str
Module = dict[str, Any]
FLOP_TYPES = {"$dff", "$adff", "$aldff"}


class UnsupportedModelError(ValueError):
    """The compared netlists fall outside the proof model."""


def run_yosys(
    directory: Path, name: str, commands: list[str], cwd: Path, timeout: int
) -> tuple[int, str]:
    """Save the exact script and full log and return the exit status and log tail."""
    script = directory / f"{name}.ys"
    log = directory / f"{name}.log"
    script.write_text("\n".join(commands) + "\n")
    started = time.monotonic()
    effective_timeout: float = timeout
    if DEADLINE is not None:
        remaining = DEADLINE - started
        if remaining <= 0:
            log.write_text(f"\nProof deadline exceeded before {name}\n")
            pytest.fail(f"{name}: proof deadline exceeded ({directory})")
        effective_timeout = min(float(timeout), remaining)
    if effective_timeout <= 0:
        result = "No time budget for this stage\nExit 124, elapsed 0.00s\n"
        log.write_text(result)
        return 124, result

    def limit_memory() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))

    with log.open("wb") as handle:
        process = subprocess.Popen(
            ["yosys", "-s", str(script)],
            cwd=cwd,
            stdout=handle,
            stderr=subprocess.STDOUT,
            # Keep the supervising comparison worker's session so it can reap
            # this process group even if the worker is killed. Each tool step
            # still has its own group for the timeout below.
            process_group=0,
            preexec_fn=limit_memory,
        )
        try:
            status = process.wait(timeout=effective_timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            handle.write(
                f"\nProcess timed out after {effective_timeout:.2f}s\n".encode()
            )
            status = 124
        except BaseException:
            # A terminated comparison must not leave its tool group running.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
        handle.write(
            f"\nExit {status}, elapsed {time.monotonic() - started:.2f}s\n".encode()
        )
    with log.open("rb") as log_reader:
        log_reader.seek(max(0, log.stat().st_size - 3600))
        return status, log_reader.read().decode(errors="replace")


def cut_commands(directory: Path, cases: list[str]) -> list[str]:
    """Follow instance paths in both elaborations and expose direct child ports."""
    copy = directory / "copy_cut.tcl"
    copy.write_text(
        "set file [lindex $argv 0]\n"
        "yosys tee -q -o $file select -list-mod @cut\n"
        "set handle [open $file]\n"
        "set module [string trim [read $handle]]\n"
        "close $handle\n"
        "yosys copy $module frost_equiv_cut\n"
    )
    commands = []
    for case in cases:
        commands.append(f"select -set cut {TOP}")
        for instance in CASES[case].split("/"):
            selection = f"*/c:{instance} @cut %i"
            commands.extend(
                [
                    f"select -assert-count 1 {selection}",
                    f"select -set cut {selection} %M",
                ]
            )
        commands.extend(
            [
                "select -assert-mod-count 1 @cut",
                f"dump -n -o {directory / (case + '.instance.il')} @cut",
                f"tcl {copy} {directory / (case + '.module')}",
                "proc -norom frost_equiv_cut",
                "expose -evert frost_equiv_cut/c:*",
                "select -assert-none frost_equiv_cut/t:$paramod* "
                "frost_equiv_cut/t:* frost_equiv_cut/t:$* %d",
                "select frost_equiv_cut",
                f"write_rtlil -selected {directory / (case + '.il')}",
                "select -clear",
                "delete frost_equiv_cut",
            ]
        )
    return commands


def slang_read(slang: Path, root: Path) -> str:
    """Write the generic slang read set with initialized state in the selected modules."""
    (source_unit,) = next(
        case.units
        for case in top_cases(root)
        if case.name == f"synthesis/generic/{TOP}"
    )
    options = (
        "--top",
        TOP,
        "--no-synthesis-define",
        "--no-proc",
        "--best-effort-hierarchy",
        *(f"--blackboxed-module={module}" for module in IMAGE_MODULES),
        f"--unroll-limit={UNROLL_LIMIT}",
        *source_unit.options,
        *source_unit.sources,
    )
    args = slang / "read_slang.f"
    args.write_text(shlex.join(options) + "\n")
    return f"read_slang -f {args}"


def elaborate(directory: Path, cases: list[str]) -> None:
    """Build both frontend views from the repository synthesis filelist."""
    runner = YosysRunner()
    native, slang = directory / "native", directory / "slang"
    for path in (native, slang):
        path.mkdir()

    sources = runner.parse_filelist(runner.filelist)
    defines = " ".join(
        (RTL_OPTIONS, *(f"-I{path}" for path in sorted(runner.include_dirs)))
    )
    sources = runner.convert_sv2v_sources(sources, native, defines, ELABORATION_SECONDS)
    # Match the full frontend workflow and elaborate the parameterizations
    # reachable from platform_top once, during hierarchy.
    native_read = [f"read_verilog -sv -defer {defines} {path}" for path in sources]

    for path, commands in (
        (native, native_read),
        (slang, [slang_read(slang, runner.root_dir)]),
    ):
        status, tail = run_yosys(
            path,
            "elaborate",
            [*commands, f"hierarchy -check -top {TOP}", *cut_commands(path, cases)],
            runner.test_dir,
            ELABORATION_SECONDS,
        )
        if status:
            pytest.fail(f"{path.name} elaboration/cut exit {status} ({path}):\n{tail}")


@dataclass(frozen=True)
class FlopBit:
    """A bit of state and the signals/constants controlling its update."""

    data: Bit
    clock: Bit
    clock_polarity: int
    reset: Bit | None
    reset_polarity: int | None
    reset_value: Bit


def flop_bits(module: Module) -> dict[int, FlopBit]:
    """Treat asynchronous set/reset as an asynchronous load of a constant word."""
    state: dict[int, FlopBit] = {}
    for cell in module["cells"].values():
        if cell["type"] not in FLOP_TYPES:
            continue
        connections, params = cell["connections"], cell["parameters"]
        if cell["type"] == "$aldff":
            reset = connections["ALOAD"][0]
            polarity = int(params["ALOAD_POLARITY"], 2)
            values = connections["AD"]
        elif cell["type"] == "$adff":
            reset = connections["ARST"][0]
            polarity = int(params["ARST_POLARITY"], 2)
            values = list(reversed(params["ARST_VALUE"]))
        else:
            reset, polarity = None, None
            values = ["0"] * len(connections["Q"])
        for index, (q, d) in enumerate(
            zip(connections["Q"], connections["D"], strict=True)
        ):
            if not isinstance(q, int) or q in state:
                raise UnsupportedModelError(
                    f"invalid or multiply driven flop Q bit {q}"
                )
            state[q] = FlopBit(
                d,
                connections["CLK"][0],
                int(params["CLK_POLARITY"], 2),
                reset,
                polarity,
                values[index],
            )
    return state


def initial_bits(module: Module) -> dict[int, str]:
    """Record defined initialization by bit, including memory map's word state."""
    values: dict[int, str] = {}
    for net in module["netnames"].values():
        init = net["attributes"].get("init")
        if init is None:
            continue
        for bit, value in zip(net["bits"], reversed(init), strict=True):
            if value == "x":
                continue
            if not isinstance(bit, int) or values.setdefault(bit, value) != value:
                raise UnsupportedModelError(
                    f"invalid or conflicting initial value on bit {bit}"
                )
    return values


def match_state(
    gold: Module,
    gate: Module,
    gold_state: dict[int, FlopBit],
    gate_state: dict[int, FlopBit],
) -> dict[int, int]:
    """Pair state bits one-to-one by public net name and bit position."""
    pairs: dict[int, int] = {}
    inverse: dict[int, int] = {}
    for name, ref in gold["netnames"].items():
        impl = gate["netnames"].get(name)
        if ref["hide_name"] or impl is None or impl["hide_name"]:
            continue
        if (
            ref.get("offset", 0) != impl.get("offset", 0)
            or ref.get("upto", 0) != impl.get("upto", 0)
            or len(ref["bits"]) != len(impl["bits"])
        ):
            continue
        for lhs, rhs in zip(ref["bits"], impl["bits"], strict=True):
            if (
                lhs in gold_state
                and rhs in gate_state
                and (
                    pairs.setdefault(lhs, rhs) != rhs
                    or inverse.setdefault(rhs, lhs) != lhs
                )
            ):
                raise UnsupportedModelError(f"conflicting state aliases at {name}")
    return pairs


def alias_banked_memory(module: Module, name: str, banks: int, frontend: str) -> None:
    """Name every bit of an ascending banked scalar memory in bank/entry order.

    This only adds a public wire alias. The cells, ports, initial values and
    transition functions remain intact, and the usual one-to-one state checks
    still apply. Reject unexpected layouts rather than guessing a pairing.
    """
    pattern = re.compile(rf"{re.escape(name)}\[([0-9]+)\]")
    words = {
        int(match[1]): net["bits"]
        for netname, net in module["netnames"].items()
        if (match := pattern.fullmatch(netname)) and not net["hide_name"]
    }
    if not words or set(words) != set(range(len(words))):
        raise UnsupportedModelError(f"{frontend}: noncontiguous memory {name}")
    if frontend == "native":
        entries, remainder = divmod(len(words), banks)
        width = 1
        bits = [bit for index in range(len(words)) for bit in words[index]]
        valid_shape = entries > 0 and remainder == 0
    elif frontend == "slang":
        entries = width = len(words[0])
        bits = [bit for index in range(len(words)) for bit in reversed(words[index])]
        valid_shape = entries > 0 and len(words) == banks
    else:
        raise UnsupportedModelError(f"unknown memory frontend {frontend}")
    if not valid_shape or any(len(word) != width for word in words.values()):
        raise UnsupportedModelError(f"{frontend}: unexpected memory layout for {name}")
    state = flop_bits(module)
    if len(set(bits)) != banks * entries or any(bit not in state for bit in bits):
        raise UnsupportedModelError(f"{frontend}: {name} is not distinct flop state")
    alias = f"frost_banked_state_{name}"
    if alias in module["netnames"]:
        raise UnsupportedModelError(f"memory state alias already exists: {alias}")
    module["netnames"][alias] = {"hide_name": 0, "bits": bits, "attributes": {}}


def add_port(module: Module, name: str, direction: str, bits: list[Bit]) -> None:
    """Expose the given bit IDs as a port in the JSON netlist."""
    if name in module["netnames"]:
        raise UnsupportedModelError(f"transition port already exists: {name}")
    module["netnames"][name] = {"hide_name": 0, "bits": bits, "attributes": {}}
    module["ports"][name] = {"direction": direction, "bits": bits}


def expose_transition(
    module: Module,
    state: dict[int, FlopBit],
    paired: list[int],
    free: list[int],
    peer_free_count: int,
    *,
    reference: bool,
) -> None:
    """Expose shared paired state and independent state for each design."""
    module["cells"] = {
        name: cell
        for name, cell in module["cells"].items()
        if cell["type"] not in FLOP_TYPES
    }
    for net in module["netnames"].values():
        net["attributes"].pop("init", None)
    # Pad the other design's free inputs with disconnected bits. The miter
    # can then share the interface without ever relating unpaired state.
    last_bit = max(
        (
            bit
            for net in module["netnames"].values()
            for bit in net["bits"]
            if isinstance(bit, int)
        ),
        default=1,
    )
    unused = list(range(last_bit + 1, last_bit + 1 + peer_free_count))
    inputs = paired + (free + unused if reference else unused + free)
    if inputs:
        add_port(module, "frost_state_q", "input", list(inputs))
    if not paired:
        return
    add_port(module, "frost_state_d", "output", [state[bit].data for bit in paired])
    add_port(module, "frost_state_clk", "output", [state[bit].clock for bit in paired])
    add_port(
        module,
        "frost_state_arst",
        "output",
        [reset if (reset := state[bit].reset) is not None else "0" for bit in paired],
    )
    add_port(
        module,
        "frost_state_arst_value",
        "output",
        [state[bit].reset_value for bit in paired],
    )


def paired_transition(gold: Module, gate: Module) -> tuple[int, int, int]:
    """Check paired initial state and turn both designs into combinational transitions."""
    gold_state, gate_state = flop_bits(gold), flop_bits(gate)
    pairs = match_state(gold, gate, gold_state, gate_state)
    gold_init, gate_init = initial_bits(gold), initial_bits(gate)
    if gold_init.keys() - gold_state.keys() or gate_init.keys() - gate_state.keys():
        raise UnsupportedModelError("initialization outside flop state")
    for lhs, rhs in pairs.items():
        ref, impl = gold_state[lhs], gate_state[rhs]
        if (
            ref.clock_polarity != impl.clock_polarity
            or ref.reset_polarity != impl.reset_polarity
        ):
            raise UnsupportedModelError(
                f"different flop controls on paired bits {lhs}, {rhs}"
            )
        if gold_init.get(lhs) != gate_init.get(rhs):
            raise UnsupportedModelError(
                f"different initialization on paired bits {lhs}, {rhs}"
            )
    gold_free = sorted(gold_state.keys() - pairs.keys())
    gate_free = sorted(gate_state.keys() - set(pairs.values()))
    expose_transition(
        gold, gold_state, list(pairs), gold_free, len(gate_free), reference=True
    )
    expose_transition(
        gate,
        gate_state,
        list(pairs.values()),
        gate_free,
        len(gold_free),
        reference=False,
    )
    return len(pairs), len(gold_free), len(gate_free)


def load_cut(
    directory: Path,
    work: Path,
    frontend: str,
    case: str,
    module_name: str | None = None,
    *,
    map_memories: bool = True,
) -> Module:
    """Collect memories, optionally map their state, and read the normalized cut."""
    source = directory / frontend / f"{case}.il"
    derived = source.with_suffix(".module").read_text().strip().lstrip("\\")
    if derived.startswith("$paramod"):
        _, _, derived = derived.partition("\\")
        observed_name = derived.partition("\\")[0]
    else:
        observed_name = derived.partition("$")[0]
    expected_name = module_name or case
    if observed_name != expected_name:
        raise UnsupportedModelError(
            f"{frontend} instance for {case} has type {observed_name}"
        )
    model = work / f"{frontend}.json"
    # A synthesis keep_hierarchy attribute on the source module would stop the
    # miter's flatten from inlining either design.
    read = [
        f"read_rtlil {source}",
        "setattr -mod -unset keep_hierarchy frost_equiv_cut",
    ]
    lowering = [
        *(["memory_share -nosat -nowiden"] if not map_memories else []),
        *(["memory_map -keepdc"] if map_memories else []),
        "dffunmap",
        # Memory mapping can leave undriven leaves for out-of-range read addresses.
        "opt_expr -keepdc -undriven",
        "opt_clean",
        "check -assert",
        f"write_json {model}",
    ]
    if map_memories:
        status, tail = run_yosys(
            work,
            f"map_{frontend}",
            [*read, "opt_clean", "check -assert", "memory_collect", *lowering],
            work,
            LOWERING_SECONDS,
        )
    else:
        # Unpack memories before checking: check's loop analysis is
        # quadratic in port width, and a packed word can hold 8192 bits.
        started = time.monotonic()
        collected = work / f"{frontend}_collected.json"
        status, tail = run_yosys(
            work,
            f"collect_{frontend}",
            [*read, "opt_clean", "memory_collect", f"write_json {collected}"],
            work,
            LOWERING_SECONDS,
        )
        if not status:
            design = json.loads(collected.read_text())
            unpack_memories(design["modules"]["frost_equiv_cut"])
            collected.write_text(json.dumps(design))
            # Both steps share one collection allowance.
            remaining = LOWERING_SECONDS - round(time.monotonic() - started)
            status, tail = run_yosys(
                work,
                f"map_{frontend}",
                [f"read_json {collected}", "opt_clean", *lowering],
                work,
                max(remaining, 1),
            )
    if status:
        pytest.fail(f"{case} {frontend} memory/state lowering exit {status}:\n{tail}")
    cut = json.loads(model.read_text())["modules"]["frost_equiv_cut"]
    if map_memories:
        for memory, banks in BANKED_SCALAR_MEMORIES.get(expected_name, {}).items():
            alias_banked_memory(cut, memory, banks, frontend)
    return cut


def memory_logic(
    module: Module, kind: str, lhs: list[Bit], rhs: list[Bit], width: int
) -> list[Bit]:
    """Build a small guard that observes only semantically active memory inputs."""
    bits = [bit for net in module["netnames"].values() for bit in net["bits"]]
    bits += [
        bit
        for cell in module["cells"].values()
        for connection in cell["connections"].values()
        for bit in connection
    ]
    first = max((bit for bit in bits if isinstance(bit, int)), default=1) + 1
    output: list[Bit] = list(range(first, first + width))
    name = f"$frost_memory_guard${first}"
    connections = {"A": lhs, "Y": output}
    params = {
        "A_SIGNED": "0",
        "A_WIDTH": format(len(lhs), "032b"),
        "Y_WIDTH": format(width, "032b"),
    }
    if kind == "$mux":
        connections = {"A": ["0"] * width, "B": lhs, "S": rhs, "Y": output}
        params = {"WIDTH": format(width, "032b")}
    elif kind == "$and":
        connections["B"] = rhs
        params.update(B_SIGNED="0", B_WIDTH=format(len(rhs), "032b"))
    module["cells"][name] = {
        "hide_name": 1,
        "type": kind,
        "parameters": params,
        "attributes": {},
        "port_directions": {
            port: "output" if port == "Y" else "input" for port in connections
        },
        "connections": connections,
    }
    return output


def memory_observations(module: Module, cell: dict[str, Any]) -> dict[str, list[Bit]]:
    """Ignore disabled write data/addresses and clocks of asynchronous ports."""
    connections = {name: list(bits) for name, bits in cell["connections"].items()}
    params = cell["parameters"]
    width, abits = (int(params[key], 2) for key in ("WIDTH", "ABITS"))
    write_en = connections["WR_EN"]
    if write_en:
        connections["WR_DATA"] = memory_logic(
            module, "$and", connections["WR_DATA"], write_en, len(write_en)
        )
        addresses = []
        for port in range(int(params["WR_PORTS"], 2)):
            enables = write_en[port * width : (port + 1) * width]
            active = memory_logic(module, "$reduce_or", enables, [], 1)
            address = connections["WR_ADDR"][port * abits : (port + 1) * abits]
            addresses += memory_logic(module, "$mux", address, active, abits)
        connections["WR_ADDR"] = addresses
    for prefix in ("RD", "WR"):
        enabled = list(reversed(params[prefix + "_CLK_ENABLE"]))
        connections[prefix + "_CLK"] = [
            bit if enabled[port] == "1" else "0"
            for port, bit in enumerate(connections[prefix + "_CLK"])
        ]
    return connections


def constant_arithmetic_bits(module: Module) -> dict[int, str]:
    """Return constant bits of address sums, including constant stride products.

    Native read_verilog addresses an element of a two-dimensional array as the
    outer index's offset plus the inner index. With a constant outer index, as
    in each bank's read of fetch_provider's direct_data_q[w][index], the sum's
    high bits are w, but opt_expr keeps the $add whole. Fold constant $mul
    offsets too, then propagate them through sums regardless of cell order.
    Evaluate sums and constant-stride products with every signal bit unknown;
    products with two variable operands stay unknown. This only finds
    invariant bits, not general address relations or array-bound constraints.
    Non-power-of-two strides pair only when enough bits distinguish ports:
    stride 5 plus a three-bit inner index leaves no constant bits for banks
    2 and 3 in a five-bit address. An odd stride times a full-width variable
    bank can likewise leave no constant bits. Without unique matching shared
    names or bit signatures, canonical_memory_ports keeps the port order.
    These bits only choose port pairs; all paired transactions still prove.
    """

    def both(x: str | None, y: str | None) -> str | None:
        return "0" if "0" in (x, y) else "1" if x == y == "1" else None

    def either(x: str | None, y: str | None) -> str | None:
        return "1" if "1" in (x, y) else "0" if x == y == "0" else None

    def differ(x: str | None, y: str | None) -> str | None:
        return None if x is None or y is None else "01"[x != y]

    def add(lhs: list[str | None], rhs: list[str | None]) -> list[str | None]:
        carry: str | None = "0"
        result = []
        for left, right in zip(lhs, rhs, strict=True):
            result.append(differ(differ(left, right), carry))
            carry = either(
                either(both(left, right), both(left, carry)), both(right, carry)
            )
        return result

    constants: dict[int, str] = {}
    arithmetic = [
        cell for cell in module["cells"].values() if cell["type"] in ("$add", "$mul")
    ]
    while True:
        previous = len(constants)
        for cell in arithmetic:
            params, connections = cell["parameters"], cell["connections"]
            output = connections["Y"]
            signed = all(int(params[key], 2) for key in ("A_SIGNED", "B_SIGNED"))
            operands = []
            for port in ("A", "B"):
                values: list[str | None] = [
                    constants.get(bit)
                    if isinstance(bit, int)
                    else bit
                    if bit in ("0", "1")
                    else None
                    for bit in connections[port]
                ]
                fill = values[-1] if signed and values else "0"
                operands.append((values + [fill] * len(output))[: len(output)])
            totals: list[str | None] = []
            if cell["type"] == "$mul":
                known = [
                    all(value is not None for value in operand) for operand in operands
                ]
                if not any(known):
                    continue
                if all(known):
                    left, right = (
                        int("".join(value or "0" for value in reversed(operand)), 2)
                        for operand in operands
                    )
                    totals = [
                        str((left * right >> bit) & 1) for bit in range(len(output))
                    ]
                else:
                    factor, value = operands if known[0] else operands[::-1]
                    totals = ["0"] * len(output)
                    for shift, coefficient in enumerate(factor):
                        if coefficient == "1":
                            partial: list[str | None] = ["0"] * shift
                            partial.extend(value[: len(output) - shift])
                            totals = add(totals, partial)
            else:
                totals = add(operands[0], operands[1])
            for bit, total in zip(output, totals, strict=True):
                if isinstance(bit, int) and total is not None:
                    constants[bit] = total
        if len(constants) == previous:
            break
    return constants


def canonical_memory_ports(
    gold: Module, gate: Module, ref: dict[str, Any], impl: dict[str, Any]
) -> bool:
    """Align independent ports by shared address/clock names without changing logic.

    Where names do not tell the ports apart or pair them, address bits that
    arithmetic holds constant (constant_arithmetic_bits) take their place:
    slang's unpacked layout of fetch_provider's direct_data_q puts each read's
    bank in constant bits, and native read_verilog in the high bits of a sum.
    Return whether every direction with more than one port was aligned.
    """
    cells = (ref, impl)
    geometry = ("WIDTH", "ABITS", "SIZE", "OFFSET", "RD_PORTS", "WR_PORTS")
    if any(ref["parameters"][key] != impl["parameters"][key] for key in geometry):
        return False
    unaligned = []
    folded: list[dict[int, str]] | None = None
    aliases: list[dict[int, tuple[str, int]]] = [{}, {}]
    for name in sorted(gold["netnames"].keys() & gate["netnames"].keys()):
        nets = [model["netnames"][name] for model in (gold, gate)]
        if (
            any(net["hide_name"] for net in nets)
            or any(
                nets[0].get(field, 0) != nets[1].get(field, 0)
                for field in ("offset", "upto")
            )
            or len(nets[0]["bits"]) != len(nets[1]["bits"])
        ):
            continue
        for names, net in zip(aliases, nets, strict=True):
            for index, bit in enumerate(net["bits"]):
                if isinstance(bit, int):
                    names.setdefault(bit, (name, index))

    def keys(
        cell: dict[str, Any],
        names: dict[int, tuple[str, int]],
        prefix: str,
        constants: dict[int, str],
    ) -> list[tuple[Any, ...]]:
        count = int(cell["parameters"][prefix + "_PORTS"], 2)
        field = prefix + ("_ADDR" if prefix == "RD" else "_CLK")
        width = int(cell["parameters"]["ABITS"], 2) if prefix == "RD" else 1
        result = []
        for port in range(count):
            signature = []
            for bit in cell["connections"][field][port * width : (port + 1) * width]:
                value = constants.get(bit, bit) if isinstance(bit, int) else bit
                if isinstance(value, int):
                    # An internal address bit, such as another memory's read
                    # data, still distinguishes this port from constant ones.
                    signature.append(names.get(value, ("!internal", 0)))
                else:
                    signature.append(("!constant", ord(value)))
            result.append(tuple(signature))
        return result

    for prefix in ("RD", "WR"):
        if int(ref["parameters"][prefix + "_PORTS"], 2) > 1:
            unaligned.append(prefix)
        relationships = ["RD_TRANSPARENCY_MASK", "RD_COLLISION_X_MASK"]
        relationships += (
            ["RD_WIDE_CONTINUATION"]
            if prefix == "RD"
            else ["WR_PRIORITY_MASK", "WR_WIDE_CONTINUATION"]
        )
        if any(
            set(cell["parameters"][key]) - {"0"}
            for cell in cells
            for key in relationships
        ):
            continue
        lhs, rhs = (
            keys(cell, names, prefix, {})
            for cell, names in zip(cells, aliases, strict=True)
        )
        if len(set(lhs)) != len(lhs) or set(lhs) != set(rhs):
            if folded is None:
                folded = [constant_arithmetic_bits(model) for model in (gold, gate)]
            lhs, rhs = (
                keys(cell, names, prefix, constants)
                for cell, names, constants in zip(cells, aliases, folded, strict=True)
            )
        # Ports that remain indistinguishable keep their order. Any order is
        # sound: the paired addresses, enables and write data are compared.
        if len(set(lhs)) != len(lhs) or set(lhs) != set(rhs):
            continue
        if prefix in unaligned:
            unaligned.remove(prefix)
        for cell, label in zip(cells, (lhs, rhs), strict=True):
            count = len(label)
            if not count:
                continue
            order = sorted(range(count), key=label.__getitem__)
            for port, bits in list(cell["connections"].items()):
                if port.startswith(prefix + "_"):
                    width, remainder = divmod(len(bits), count)
                    if remainder:
                        raise UnsupportedModelError(f"invalid memory connection {port}")
                    cell["connections"][port] = [
                        bit
                        for index in order
                        for bit in bits[index * width : (index + 1) * width]
                    ]
            for parameter, value in list(cell["parameters"].items()):
                if not parameter.startswith(prefix + "_") or parameter.endswith(
                    ("_PORTS", "_MASK")
                ):
                    continue
                width, remainder = divmod(len(value), count)
                if remainder:
                    raise UnsupportedModelError(f"invalid memory parameter {parameter}")
                bits = list(reversed(value))
                reordered = [
                    bit
                    for index in order
                    for bit in bits[index * width : (index + 1) * width]
                ]
                cell["parameters"][parameter] = "".join(reversed(reordered))
    return not unaligned


def drop_dead_write_ports(cell: dict[str, Any]) -> None:
    """Remove write ports whose enables are all constant zero.

    Such a port never writes, so removing it with its priority, transparency
    and collision relations leaves the memory's behavior unchanged. Native
    read_verilog keeps a write whose enable folds to zero as a separate port
    with an undefined address; slang merges it into a live port. Ports of a
    wide write stay: each part takes its address and clock from the first.
    """
    params, connections = cell["parameters"], cell["connections"]
    if "1" in params["WR_WIDE_CONTINUATION"]:
        return
    width, abits = int(params["WIDTH"], 2), int(params["ABITS"], 2)
    ports, reads = int(params["WR_PORTS"], 2), int(params["RD_PORTS"], 2)
    live = [
        port
        for port in range(ports)
        if any(
            bit != "0"
            for bit in connections["WR_EN"][port * width : (port + 1) * width]
        )
    ]
    if len(live) == ports:
        return
    for name, size in (
        ("WR_ADDR", abits),
        ("WR_DATA", width),
        ("WR_EN", width),
        ("WR_CLK", 1),
    ):
        bits = connections[name]
        connections[name] = [
            bit for port in live for bit in bits[port * size : (port + 1) * size]
        ]

    def keep(name: str, positions: list[int]) -> None:
        bits = list(reversed(params[name]))
        params[name] = "".join(reversed([bits[index] for index in positions]))

    for name in ("WR_CLK_ENABLE", "WR_CLK_POLARITY", "WR_WIDE_CONTINUATION"):
        keep(name, live)
    keep("WR_PRIORITY_MASK", [port * ports + other for port in live for other in live])
    for name in ("RD_TRANSPARENCY_MASK", "RD_COLLISION_X_MASK"):
        keep(name, [read * ports + port for read in range(reads) for port in live])
    params["WR_PORTS"] = format(len(live), "032b")


def widen_addresses(cell: dict[str, Any], abits: int) -> None:
    """Zero-extend every address port of a memory to abits.

    The extension keeps each address's value, so the memory behaves the same.
    Native read_verilog sizes address ports from the index expression, slang
    from the array depth: axi_behavioral_memory has 30 and 24 address bits.
    """
    params, connections = cell["parameters"], cell["connections"]
    width = int(params["ABITS"], 2)
    if width >= abits:
        return
    for name, ports in (("RD_ADDR", "RD_PORTS"), ("WR_ADDR", "WR_PORTS")):
        bits = connections[name]
        connections[name] = [
            bit
            for port in range(int(params[ports], 2))
            for bit in bits[port * width : (port + 1) * width] + ["0"] * (abits - width)
        ]
    params["ABITS"] = format(abits, "032b")


def unpack_memories(module: Module) -> int:
    """Give every element of a memory packed by its inner index its own word.

    slang keeps a two-dimensional unpacked array as one word per outer index
    holding every inner element: each read selects its element with $bmux and
    each write enables one element with $demux. Native read_verilog gives each
    element a word. fetch_provider's direct-mapped arrays hold 256 elements
    per word. Packed word a's slot j becomes word a * K + K - 1 - j, since
    slang puts the first element in the top slot, and every port keeps its
    data, so the memory's state and behavior do not change. A memory with any
    other read or write, or with clocked reads, stays as it is.
    """
    cells = module["cells"]
    drivers: dict[int, tuple[str, str, int]] = {}
    uses: dict[int, int] = {}
    bmuxes: dict[str, dict[str, Any]] = {}
    for name, cell in cells.items():
        if cell["type"] == "$bmux":
            bmuxes[name] = cell
        for port, bits in cell["connections"].items():
            output = cell["port_directions"].get(port) == "output"
            for index, bit in enumerate(bits):
                if isinstance(bit, int):
                    if output:
                        drivers[bit] = (name, port, index)
                    else:
                        uses[bit] = uses.get(bit, 0) + 1
    exposed = {
        bit
        for port in module["ports"].values()
        for bit in port["bits"]
        if isinstance(bit, int)
    }
    named = [bit for net in module["netnames"].values() for bit in net["bits"]]
    next_bit = 1 + max(
        (bit for bit in [*drivers, *uses, *exposed, *named] if isinstance(bit, int)),
        default=1,
    )

    def driving(bits: list[Bit]) -> dict[str, Any] | None:
        """Return the cell whose whole output Y is bits, in order."""
        if not bits or not isinstance(bits[0], int) or bits[0] not in drivers:
            return None
        name = drivers[bits[0]][0]
        driver = cells[name]
        if driver["connections"].get("Y") != bits or any(
            not isinstance(bit, int) or drivers.get(bit) != (name, "Y", index)
            for index, bit in enumerate(bits)
        ):
            return None
        return driver

    def plan(cell: dict[str, Any]) -> tuple[Any, ...] | None:
        params, connections = cell["parameters"], cell["connections"]
        width, size = int(params["WIDTH"], 2), int(params["SIZE"], 2)
        reads, writes = int(params["RD_PORTS"], 2), int(params["WR_PORTS"], 2)
        if (
            not reads
            or "1" in params["OFFSET"]
            or len(params["INIT"]) != size * width
            or any(
                "1" in params[key]
                for key in (
                    "RD_CLK_ENABLE",
                    "RD_WIDE_CONTINUATION",
                    "WR_WIDE_CONTINUATION",
                    "RD_TRANSPARENCY_MASK",
                    "RD_COLLISION_X_MASK",
                )
            )
            or any(
                set(params[key]) - {"x"}
                for key in ("RD_ARST_VALUE", "RD_SRST_VALUE", "RD_INIT_VALUE")
            )
        ):
            return None
        element = None
        selectors = []
        for port in range(reads):
            data = connections["RD_DATA"][port * width : (port + 1) * width]
            if (
                any(not isinstance(bit, int) for bit in data)
                or len(set(data)) != width
                or any(bit in exposed or uses.get(bit) != 1 for bit in data)
            ):
                return None
            # Every data bit's one use is the A input of a single $bmux.
            names = {
                name
                for name, other in bmuxes.items()
                if other["connections"]["A"] == data
            }
            if len(names) != 1:
                return None
            (name,) = names
            selector = cells[name]
            shape = tuple(
                int(selector["parameters"][key], 2) for key in ("WIDTH", "S_WIDTH")
            )
            if element is None:
                element = shape
            if shape != element or not shape[1] or shape[0] << shape[1] != width:
                return None
            selectors.append(name)
        assert element is not None
        enables = []
        for port in range(writes):
            enable = connections["WR_EN"][port * width : (port + 1) * width]
            driver = driving(enable)
            condition = None
            if driver is not None and driver["type"] == "$mux":
                if set(driver["connections"]["A"]) != {"0"}:
                    return None
                condition = driver["connections"]["S"]
                driver = driving(driver["connections"]["B"])
            # The enable is zero outside the slot the $demux selects.
            if (
                driver is None
                or driver["type"] != "$demux"
                or tuple(
                    int(driver["parameters"][key], 2) for key in ("WIDTH", "S_WIDTH")
                )
                != element
            ):
                return None
            enables.append(
                (driver["connections"]["A"], driver["connections"]["S"], condition)
            )
        return element, selectors, enables

    def add_cell(kind: str, connections: dict[str, list[Bit]], **params: int) -> None:
        values = {name: format(value, "032b") for name, value in params.items()}
        if kind == "$not":
            values["A_SIGNED"] = "0"
        cells[f"$frost_unpack${connections['Y'][0]}"] = {
            "hide_name": 1,
            "type": kind,
            "parameters": values,
            "attributes": {},
            "port_directions": {
                port: "output" if port == "Y" else "input" for port in connections
            },
            "connections": connections,
        }

    def fresh(width: int) -> list[Bit]:
        nonlocal next_bit
        next_bit += width
        return list(range(next_bit - width, next_bit))

    def element_address(select: list[Bit], address: list[Bit]) -> list[Bit]:
        # Slot j holds element K - 1 - j: the low address bits are ~select.
        low = fresh(len(select))
        add_cell("$not", {"A": select, "Y": low}, A_WIDTH=len(select), Y_WIDTH=len(low))
        return low + address

    count = 0
    for memory in [name for name, cell in cells.items() if cell["type"] == "$mem_v2"]:
        cell = cells[memory]
        found = plan(cell)
        if found is None:
            continue
        (element, select_bits), selectors, enables = found
        params, connections = cell["parameters"], cell["connections"]
        width, size = int(params["WIDTH"], 2), int(params["SIZE"], 2)
        abits = int(params["ABITS"], 2)
        slots = 1 << select_bits
        reads = len(selectors)
        read_address, read_data, stale = [], [], set()
        for port, name in enumerate(selectors):
            selector = cells.pop(name)["connections"]
            bmuxes.pop(name, None)
            stale.update(selector["A"])
            read_data += selector["Y"]
            address = connections["RD_ADDR"][port * abits : (port + 1) * abits]
            read_address += element_address(selector["S"], address)
        write_address, write_data, write_enable = [], [], []
        for port, (mask, select, condition) in enumerate(enables):
            data = connections["WR_DATA"][port * width : (port + 1) * width]
            if all(data[index] == data[index % element] for index in range(width)):
                write_data += data[:element]
            else:
                picked = fresh(element)
                add_cell(
                    "$bmux",
                    {"A": data, "S": select, "Y": picked},
                    WIDTH=element,
                    S_WIDTH=select_bits,
                )
                write_data += picked
            if condition is None:
                write_enable += mask
            else:
                gated = fresh(element)
                add_cell(
                    "$mux",
                    {"A": ["0"] * element, "B": mask, "S": condition, "Y": gated},
                    WIDTH=element,
                )
                write_enable += gated
            address = connections["WR_ADDR"][port * abits : (port + 1) * abits]
            write_address += element_address(select, address)
        init = list(reversed(params["INIT"]))
        flat = [
            bit
            for word in range(size)
            for slot in reversed(range(slots))
            for bit in init[
                (word * slots + slot) * element : (word * slots + slot + 1) * element
            ]
        ]
        params.update(
            WIDTH=format(element, "032b"),
            SIZE=format(size * slots, "032b"),
            ABITS=format(abits + select_bits, "032b"),
            INIT="".join(reversed(flat)),
            **{
                key: "x" * (reads * element)
                for key in ("RD_ARST_VALUE", "RD_SRST_VALUE", "RD_INIT_VALUE")
            },
        )
        connections.update(
            RD_ADDR=read_address,
            RD_DATA=read_data,
            WR_ADDR=write_address,
            WR_DATA=write_data,
            WR_EN=write_enable,
        )
        # The packed read data no longer has a driver.
        for net in module["netnames"].values():
            net["bits"] = ["x" if bit in stale else bit for bit in net["bits"]]
        count += 1
    return count


def abstract_memories(
    gold: Module, gate: Module, mapped: frozenset[str] = frozenset()
) -> dict[str, bool]:
    """Prove equal memory transactions without expanding identical array layouts.

    Equal initial contents and identical port semantics establish related
    memory state. Shared arbitrary read words overapproximate that state;
    comparing every read address/control and write transaction preserves the
    relation. Layouts that differ, and the memories in mapped, are left for
    explicit state mapping. Return each abstracted memory and whether its
    ports were aligned (canonical_memory_ports); unaligned ports keep their
    order.
    """
    memories = []
    for module in (gold, gate):
        found = {
            cell["parameters"]["MEMID"]: (name, cell)
            for name, cell in module["cells"].items()
            if cell["type"] == "$mem_v2"
        }
        memories.append(found)
    abstracted = {}
    for memid in sorted(memories[0].keys() & memories[1].keys() - mapped):
        (gold_name, ref), (gate_name, impl) = (m[memid] for m in memories)
        # Normalize copies: a memory that is not abstracted keeps its own
        # ports for state mapping.
        ref, impl = copy.deepcopy(ref), copy.deepcopy(impl)
        abits = max(int(cell["parameters"]["ABITS"], 2) for cell in (ref, impl))
        for cell in (ref, impl):
            drop_dead_write_ports(cell)
            widen_addresses(cell, abits)
        aligned = canonical_memory_ports(gold, gate, ref, impl)
        semantics = [
            {key: value for key, value in cell["parameters"].items() if key != "INIT"}
            for cell in (ref, impl)
        ]
        if semantics[0] != semantics[1]:
            continue
        if ref["parameters"]["INIT"] != impl["parameters"]["INIT"]:
            raise UnsupportedModelError(f"different initialization of memory {memid}")
        connections = [cell["connections"] for cell in (ref, impl)]
        shapes = [{name: len(bits) for name, bits in c.items()} for c in connections]
        if shapes[0] != shapes[1]:
            raise UnsupportedModelError(f"different memory port shape: {memid}")
        prefix = memory_prefix(memid)
        for module, cell in zip((gold, gate), (ref, impl), strict=True):
            connection = memory_observations(module, cell)
            reads = connection["RD_DATA"]
            if any(not isinstance(bit, int) for bit in reads) or len(set(reads)) != len(
                reads
            ):
                raise UnsupportedModelError(f"invalid memory read data: {memid}")
            if reads:
                add_port(module, prefix + "_read", "input", list(reads))
            for port, bits in sorted(connection.items()):
                if port != "RD_DATA" and bits:
                    add_port(module, prefix + "_" + port, "output", list(bits))
        del gold["cells"][gold_name]
        del gate["cells"][gate_name]
        abstracted[memid] = aligned
    return abstracted


def memory_prefix(memid: str) -> str:
    """Name the observation ports of an abstracted memory."""
    return "frost_memory_" + hashlib.sha256(memid.encode()).hexdigest()[:16]


def failing_memories(work: Path, memids: list[str]) -> set[str]:
    """Return the memories among memids whose observations a counterexample breaks."""
    witness = work / "counterexample.json"
    observations = work / "observations.json"
    if not witness.exists() or not observations.exists():
        return set()
    names = json.loads(observations.read_text())
    failed = set()
    for trace in json.loads(witness.read_text()).get("signal", []):
        if not isinstance(trace, dict):
            continue
        name = str(trace.get("name", "")).lstrip("\\")
        for prefix in ("cmp_", "ok_"):
            if name.startswith(prefix) and name[len(prefix) :] in names:
                members = names[name[len(prefix) :]]
                failed.update(members if isinstance(members, list) else [members])
    return {
        memid
        for memid in memids
        if any(name.startswith(memory_prefix(memid) + "_") for name in failed)
    }


def lower_remaining_memories(
    module: Module, work: Path, frontend: str, module_name: str
) -> Module:
    """Map remaining layouts under the stage limits and retain state aliases."""
    if not any(cell["type"] == "$mem_v2" for cell in module["cells"].values()):
        return module
    source, result = (
        work / f"{frontend}_unmapped.json",
        work / f"{frontend}_mapped.json",
    )
    source.write_text(json.dumps({"modules": {"frost_equiv_cut": module}}))
    status, tail = run_yosys(
        work,
        f"memory_{frontend}",
        [
            f"read_json {source}",
            "memory_map -keepdc",
            "dffunmap",
            "opt_expr -keepdc -undriven",
            "opt_clean",
            "check -assert",
            f"write_json {result}",
        ],
        work,
        LOWERING_SECONDS,
    )
    if status:
        pytest.fail(f"{module_name}: {frontend} memory mapping exit {status}:\n{tail}")
    mapped = json.loads(result.read_text())["modules"]["frost_equiv_cut"]
    for memory, banks in BANKED_SCALAR_MEMORIES.get(module_name, {}).items():
        alias_banked_memory(mapped, memory, banks, frontend)
    return mapped


def check_retry_memory_budget(
    models: tuple[Module, Module], case: str, mapped: frozenset[str]
) -> None:
    """Reject an expensive retry before either reader maps any remaining memory.

    Charge state bits and a full word-selection/write mux per data port and
    word. Sum all remaining memories per reader: several individually small
    arrays can otherwise create the same oversized transition miter. Include
    layouts that were already left for mapping in the first attempt. Report
    every reader over budget, distinguishing those layouts from memories
    selected for retry because their ports did not align.
    """
    # MEMID identifies counterparts, but charge every cell even if names repeat.
    memories = [
        [cell for cell in model["cells"].values() if cell["type"] == "$mem_v2"]
        for model in models
    ]
    exceeded = []
    for reader, frontend in enumerate(("slang", "native")):
        total = 0
        offender = None
        for cell in sorted(
            memories[reader], key=lambda cell: cell["parameters"]["MEMID"]
        ):
            params = cell["parameters"]
            memid = params["MEMID"]
            size, width, reads, writes = (
                int(params[key], 2) for key in ("SIZE", "WIDTH", "RD_PORTS", "WR_PORTS")
            )
            cost = size * width * (1 + reads + writes)
            total += cost
            if total > RETRY_MEMORY_BIT_LIMIT and offender is None:
                other = next(
                    (
                        candidate
                        for candidate in memories[1 - reader]
                        if candidate["parameters"]["MEMID"] == memid
                    ),
                    None,
                )
                if memid in mapped:
                    reason = "unaligned ports require explicit state"
                elif other is None:
                    reason = "memory layout differs: array exists only in this reader"
                elif any(
                    params[key] != other["parameters"][key]
                    for key in ("WIDTH", "SIZE", "OFFSET")
                ):
                    reason = "memory layouts differ between readers"
                else:
                    reason = "memory port semantics differ between readers"
                offender = (
                    f"{frontend} memory {memid}: {reason}; "
                    f"{size} words x {width} bits, {reads * width} read-data bits, "
                    f"{writes * width} write-data bits estimate {cost} state/mux bits"
                )
        if offender is not None:
            exceeded.append(
                f"{offender} ({total} total > {RETRY_MEMORY_BIT_LIMIT} retry limit)"
            )
    if exceeded:
        raise UnsupportedModelError(
            f"{case}: refusing whole-memory retry for " + "; ".join(exceeded) + ". "
            "Align the memory ports, match the layouts or split the memory before "
            "retrying on a 16 GiB runner."
        )


def alias_packed_memories(gold: Module, gate: Module) -> None:
    """Relate flat words to the wider words emitted by the other reader.

    These aliases propose a state relation, not an assumption about its
    correctness: initialization and every related next-state bit still prove.
    Preserve each packed element's bit order while reversing the normalized
    inner-element order between packed and flat words.
    Mapped slang memories pack inner dimensions into each word. An array
    assigned whole can be a single vector in either reader: slang keeps
    async_fifo's two-entry skid array as one 136-bit register, where native
    read_verilog makes one register per element. Native flat words can have
    gaps where optimization removed unread words; relate the words that
    remain. Memory normalization can instead leave native wide words and
    slang flat words, as for store_wbuf's packed dword dimension. Relate
    that layout in the same normalized element order.
    """
    families: list[dict[str, dict[int, list[Bit]]]] = []
    vectors: list[dict[str, list[Bit]]] = []
    for model in (gold, gate):
        groups: dict[str, dict[int, list[Bit]]] = {}
        for name, net in model["netnames"].items():
            match = re.fullmatch(r"(.+)\[([0-9]+)\]", name)
            if match and not net["hide_name"]:
                groups.setdefault(match[1], {})[int(match[2])] = net["bits"]
        families.append(groups)
        vectors.append(
            {
                name: net["bits"]
                for name, net in model["netnames"].items()
                if not net["hide_name"]
            }
        )
    # Each candidate is (name, packed words, flat words, side of the packed
    # words, fewest elements per packed word).
    candidates = []
    for name in sorted(families[0].keys() | families[1].keys()):
        if name in families[0] and name in families[1]:
            candidates.append((name, families[0][name], families[1][name], 0, 2))
            candidates.append((name, families[1][name], families[0][name], 1, 2))
        elif name in families[1] and name in vectors[0] and name not in vectors[1]:
            candidates.append((name, {0: vectors[0][name]}, families[1][name], 0, 1))
        elif name in families[0] and name in vectors[1] and name not in vectors[0]:
            candidates.append((name, {0: vectors[1][name]}, families[0][name], 1, 1))
    states = [flop_bits(model) for model in (gold, gate)]
    for name, packed, flat, side, fewest in candidates:
        if set(packed) != set(range(len(packed))):
            continue
        present = sorted(flat)
        width = len(flat[present[0]])
        entries, remainder = divmod(len(packed[0]), width)
        if (
            remainder
            or entries < fewest
            or present[-1] >= len(packed) * entries
            or any(len(word) != width for word in flat.values())
            or any(len(word) != width * entries for word in packed.values())
        ):
            continue
        # Flat word i is element i % entries of packed word i // entries.
        packed_order = [
            bit
            for index in present
            for element in [entries - 1 - index % entries]
            for bit in packed[index // entries][element * width : (element + 1) * width]
        ]
        flat_order = [bit for index in present for bit in flat[index]]
        orders = [packed_order, flat_order] if side == 0 else [flat_order, packed_order]
        if any(
            len(set(bits)) != len(bits) or any(bit not in state for bit in bits)
            for bits, state in zip(orders, states, strict=True)
        ):
            continue
        for model, bits in zip((gold, gate), orders, strict=True):
            alias = "frost_packed_state_" + name
            if alias in model["netnames"]:
                raise UnsupportedModelError(
                    f"memory state alias already exists: {alias}"
                )
            model["netnames"][alias] = {
                "hide_name": 0,
                "bits": bits,
                "attributes": {},
            }


def check_interface(gold: Module, gate: Module) -> int:
    """Require identical ports and a separate source for each input bit."""
    signatures = []
    for module in (gold, gate):
        inputs = []
        signature = {}
        for name, port in module["ports"].items():
            direction, bits = port["direction"], port["bits"]
            if direction == "input":
                inputs.extend(bits)
            elif direction != "output":
                raise UnsupportedModelError(
                    f"{name} has unsupported direction {direction}"
                )
            signature[name] = (direction, len(bits))
        if any(not isinstance(bit, int) for bit in inputs) or len(inputs) != len(
            set(inputs)
        ):
            raise UnsupportedModelError("the cut ties together or drives input bits")
        signatures.append(signature)
    if signatures[0] != signatures[1]:
        raise UnsupportedModelError("cut port names, directions or widths differ")
    output_bits = sum(
        width for direction, width in signatures[0].values() if direction == "output"
    )
    if output_bits == 0:
        raise UnsupportedModelError("the cut has no outputs")
    return output_bits


# Check and merge a flattened comparison netlist and add explicit
# undefined-bit tracking before a SAT stage selects its comparisons. Prove
# xprop's defined-input assertions once with the same Boolean SAT semantics
# used for the comparisons. Their logic is independent of the transition.
MITER_PASSES = (
    "check -assert",
    "select -assert-none t:$assert t:$assume t:$check t:$any*",
    "select -assert-none t:$mem* t:$ff t:$*dff* t:$*latch* t:$sr",
    "opt_merge -keepdc",
    "opt_expr -keepdc",
    "opt_clean",
    "xprop -required -formal -assume-def-inputs",
    "setattr -unset keep",
    "opt_expr -keepdc",
    "opt_merge -keepdc",
    "chformal -assume -assume2assert",
    # Fold complementary input rails at bit granularity before checking them.
    "simplemap t:$assert %ci* t:$assert %d",
    "opt_expr -keepdc t:$assert %ci*",
    # Include output wires so the selection names the miter even with no inputs.
    "select -set input_checks t:$assert %ci* o:* %u",
    "sat -verify -prove-asserts @input_checks",
    "chformal -assert -remove",
    "select -assert-none t:$assert t:$assume t:$check",
    "opt_clean -purge",
)
# Build the transition miter of two observation models.
MITER_COMMANDS = (
    "miter -equiv -flatten -make_outcmp -ignore_gold_x gold gate miter",
    "hierarchy -top miter",
    *MITER_PASSES,
)


def comparison_queries(
    targets: list[str],
    witness: Path,
    timeout: int | None = None,
    *,
    prefix: str = "cmp_",
    module: str = "miter",
) -> list[str]:
    """Prove each comparison on its complete input cone and defined inputs."""
    verify = f"-timeout {timeout} -verify-no-timeout" if timeout else "-verify"
    queries = []
    for target in targets:
        comparison = prefix + target
        queries += [
            f"select -assert-count 1 {module}/w:{comparison}",
            f"select -set cone {module}/w:{comparison} %ci*",
            f"sat {verify} -prove {comparison} 1 "
            f"-show-inputs -show {comparison} -dump_json {witness} @cone",
        ]
    return queries


def sat_outcomes(log: Path, prefix: str = "cmp_") -> dict[str, str]:
    """Read each comparison's result; a timed-out or interrupted one stays open."""
    constraint = re.compile(rf"Import proof-constraint: \\{re.escape(prefix)}(\S+) = ")
    outcomes: dict[str, str] = {}
    current = None
    with log.open(errors="replace") as lines:
        for line in lines:
            if match := constraint.search(line):
                current = match[1]
                outcomes[current] = "open"
            elif current and "SAT proof finished - no model found: SUCCESS!" in line:
                outcomes[current], current = "pass", None
            elif current and "SAT proof finished - model found: FAIL!" in line:
                outcomes[current], current = "fail", None
            elif line.startswith("Import proof-constraint: "):
                current = None
    return outcomes


def keep_comparisons(outputs: list[str], module: str) -> list[str]:
    """Keep complete logic cones for a subset of comparison outputs."""
    selected = " ".join(f"{module}/o:{output}" for output in outputs)
    return [
        f"select -set comparisons {selected}",
        f"select -assert-count {len(outputs)} @comparisons",
        f"delete -output {module}/o:* @comparisons %d",
        "setattr -unset keep",
        "opt_clean -purge",
    ]


# Cells whose output can be defined while an input is undefined. Giving such
# an input a value can change the output, so a gate with one is not refined.
UNDEFINED_OBSERVERS = {"$eqx", "$nex", "$bweqx"}


def second_stage_checks(model: Module, targets: list[str]) -> Module:
    """Check the gate's undefined bits and a refined gate's values in one netlist.

    The module instantiates gold, gate and gate_refined on shared inputs.
    Output ok_<group> is 1 when every bit of the group is undefined in gold or
    defined in the gate. Output cmp_<group> compares gold with gate_refined
    as miter -ignore_gold_x compares gold with the gate.
    """
    ports: dict[str, Any] = {}
    netnames: dict[str, Any] = {}
    cells: dict[str, Any] = {}
    next_bit = 2

    def fresh(width: int) -> list[Bit]:
        nonlocal next_bit
        next_bit += width
        return list(range(next_bit - width, next_bit))

    def cell(kind: str, connections: dict[str, list[Bit]], **widths: int) -> list[Bit]:
        output = connections["Y"]
        parameters = {name: format(value, "032b") for name, value in widths.items()}
        parameters.update(
            (name.replace("WIDTH", "SIGNED"), "0")
            for name in widths
            if name in ("A_WIDTH", "B_WIDTH")
        )
        cells[f"$frost_second_stage${len(cells)}"] = {
            "hide_name": 1,
            "type": kind,
            "parameters": parameters,
            "attributes": {},
            "port_directions": {
                port: "output" if port == "Y" else "input" for port in connections
            },
            "connections": connections,
        }
        return output

    def undefined(bits: list[Bit]) -> list[Bit]:
        return [
            flag
            for bit in bits
            for flag in cell(
                "$eqx",
                {"A": [bit], "B": ["x"], "Y": fresh(1)},
                A_WIDTH=1,
                B_WIDTH=1,
                Y_WIDTH=1,
            )
        ]

    def output(name: str, bits: list[Bit]) -> None:
        ports[name] = {"direction": "output", "bits": bits}
        netnames[name] = {"hide_name": 0, "bits": bits, "attributes": {}}

    inputs = {}
    for name, port in model["ports"].items():
        if port["direction"] == "input":
            inputs[name] = fresh(len(port["bits"]))
            ports[name] = {"direction": "input", "bits": inputs[name]}
            netnames[name] = {"hide_name": 0, "bits": inputs[name], "attributes": {}}
    results = {}
    for instance in ("gold", "gate", "gate_refined"):
        connections = dict(inputs)
        for name, port in model["ports"].items():
            if port["direction"] == "output":
                connections[name] = fresh(len(port["bits"]))
        cells[instance] = {
            "hide_name": 0,
            "type": instance,
            "parameters": {},
            "attributes": {},
            "port_directions": {
                name: model["ports"][name]["direction"] for name in connections
            },
            "connections": connections,
        }
        results[instance] = connections
    for target in targets:
        gold, gate, refined = (results[name][target] for name in results)
        width = len(gold)
        gold_x = undefined(gold)
        defined = cell(
            "$not",
            {"A": undefined(gate), "Y": fresh(width)},
            A_WIDTH=width,
            Y_WIDTH=width,
        )
        allowed = cell(
            "$or",
            {"A": gold_x, "B": defined, "Y": fresh(width)},
            A_WIDTH=width,
            B_WIDTH=width,
            Y_WIDTH=width,
        )
        output(
            "ok_" + target,
            cell(
                "$reduce_and", {"A": allowed, "Y": fresh(1)}, A_WIDTH=width, Y_WIDTH=1
            ),
        )
        masked = [
            cell(
                "$or",
                {"A": bits, "B": gold_x, "Y": fresh(width)},
                A_WIDTH=width,
                B_WIDTH=width,
                Y_WIDTH=width,
            )
            for bits in (gold, refined)
        ]
        output(
            "cmp_" + target,
            cell(
                "$eqx",
                {"A": masked[0], "B": masked[1], "Y": fresh(1)},
                A_WIDTH=width,
                B_WIDTH=width,
                Y_WIDTH=1,
            ),
        )
    return {"attributes": {}, "ports": ports, "cells": cells, "netnames": netnames}


def observation_groups(widths: dict[str, int]) -> list[list[str]]:
    """Group observed ports, given their widths, for the SAT comparisons.

    Each port is its own group unless the cut has more than
    OBSERVATION_GROUP_THRESHOLD of them. Then the ports of a family with more
    than OBSERVATION_FAMILY_MIN members, names that differ only in their
    indices, are combined in name order into groups of up to
    OBSERVATION_GROUP_BITS bits. Comparing a group's concatenation is the
    conjunction of comparing its ports.
    """
    names = sorted(widths)
    if len(names) <= OBSERVATION_GROUP_THRESHOLD:
        return [[name] for name in names]
    families: dict[str, list[str]] = {}
    for name in names:
        families.setdefault(re.sub(r"\[\d+\]", "[]", name), []).append(name)
    groups: list[list[str]] = []
    for members in families.values():
        if len(members) <= OBSERVATION_FAMILY_MIN:
            groups.extend([name] for name in members)
            continue
        current: list[str] = []
        width = 0
        for name in members:
            if current and width + widths[name] > OBSERVATION_GROUP_BITS:
                groups.append(current)
                current, width = [], 0
            current.append(name)
            width += widths[name]
        groups.append(current)
    return sorted(groups)


def prove_observations(work: Path, case: str, gold: Module, gate: Module) -> None:
    """Prove every output and next-state group with complete input cones.

    A cut with very many observed ports compares the ports of each large family
    in groups (observation_groups); observations.json lists each group's ports.
    Word-level SAT retains the small shared arithmetic structure and proves
    most groups quickly. Groups that exceed their query limit, or that the
    stage's allowance does not reach, are proved again in two parts on one
    netlist. The gate must be defined wherever gold is, and a refinement of
    the gate, with each undefined mux input and constant given a defined
    value, must equal gold wherever gold is defined. Together these are the
    word-level comparison: where the gate is defined, every refinement has its
    value. That needs every gate cell to propagate undefined values, so a gate
    that observes them is compared unrefined. The refined gate loses the
    undefined values that native read_verilog gives function results outside
    the branch that calls them, which kept eth10g_mac_rx's CRC chains from
    matching slang's; word-level queries prove those parts. Parts still open
    are mapped and proved in bounded-size groups. Each mapping starts
    with only those comparisons' cones. Constant shift and select amounts
    fold, and ABC merges functionally equivalent nodes before the same
    queries. Every open part must reach a partition and report a completed proof.
    """
    observations: dict[str, str | list[str]] = {}
    widths = {
        name: len(port["bits"])
        for name, port in gold["ports"].items()
        if port["direction"] == "output"
    }
    for index, group in enumerate(observation_groups(widths)):
        target = f"frost_observe_{index}"
        observations[target] = group[0] if len(group) == 1 else group
        for model in (gold, gate):
            bits = [bit for name in group for bit in model["ports"].pop(name)["bits"]]
            add_port(model, target, "output", bits)
    (work / "observations.json").write_text(json.dumps(observations, indent=2) + "\n")
    sat_models = work / "sat_models.json"
    sat_models.write_text(json.dumps({"modules": {"gold": gold, "gate": gate}}))
    witness = work / "counterexample.json"
    status, tail = run_yosys(
        work,
        "sat_fallback",
        [
            f"read_json {sat_models}",
            *MITER_COMMANDS,
            *comparison_queries(list(observations), witness, SAT_QUERY_SECONDS),
        ],
        work,
        FRONTEND_SAT_SECONDS,
    )
    outcomes = sat_outcomes(work / "sat_fallback.log")
    if "fail" in outcomes.values() or status not in (0, 124):
        pytest.fail(
            f"{case}: unproven transition equivalence; SAT exit {status} "
            f"({work}):\n{tail}"
        )
    remaining = [target for target in observations if outcomes.get(target) != "pass"]
    if not remaining:
        return
    checks = work / "second_stage.json"
    checks.write_text(
        json.dumps(
            {
                "modules": {
                    "gold": gold,
                    "gate": gate,
                    "frost_second_stage": second_stage_checks(gold, remaining),
                }
            }
        )
    )
    refine = not any(
        cell["type"] in UNDEFINED_OBSERVERS for cell in gate["cells"].values()
    )
    top = "frost_second_stage"
    netlist = [
        f"read_json {checks}",
        "copy gate gate_refined",
        # Refine the copy's undefined values; gold and the gate keep theirs.
        *(
            ["opt_expr -mux_undef gate_refined", "setundef -zero gate_refined"]
            if refine
            else []
        ),
        f"hierarchy -top {top}",
        "flatten",
        f"hierarchy -top {top}",
        # The passes of the comparison miter, which flattens the same way.
        "opt_expr -keepdc -undriven",
        "opt_clean",
    ]

    def compare_parts(
        name: str, parts: dict[str, list[str]], limit: int, *, bit_level: bool
    ) -> dict[str, list[str]]:
        prune, mapping = [], []
        if bit_level:
            outputs = [prefix + target for prefix in parts for target in parts[prefix]]
            prune = keep_comparisons(outputs, top)
            mapping = [
                "wreduce -keepdc",
                "opt_expr -keepdc",
                "techmap",
                "opt -fast -keepdc -noff",
                "abc -g simple",
                "opt_clean",
                "check -assert",
            ]
        queries = [
            query
            for prefix, targets in parts.items()
            for query in comparison_queries(
                targets,
                witness,
                None if bit_level else SAT_QUERY_SECONDS,
                prefix=prefix,
                module=top,
            )
        ]
        status, tail = run_yosys(
            work,
            name,
            [*netlist, *prune, *MITER_PASSES, *mapping, *queries],
            work,
            limit,
        )
        proven = {
            prefix: sat_outcomes(work / f"{name}.log", prefix) for prefix in parts
        }
        open_parts = {
            prefix: [
                target for target in targets if proven[prefix].get(target) != "pass"
            ]
            for prefix, targets in parts.items()
        }
        if (
            status not in ((0,) if bit_level else (0, 124))
            or any("fail" in outcomes.values() for outcomes in proven.values())
            or (bit_level and any(open_parts.values()))
        ):
            level = "bit-level" if bit_level else "word-level"
            pytest.fail(
                f"{case}: unproven transition equivalence; {level} second-stage SAT "
                f"exit {status} ({work / name}):\n{tail}"
            )
        return open_parts

    parts = {prefix: remaining for prefix in ("ok_", "cmp_")}
    started = time.monotonic()
    word_limit = min(SECOND_STAGE_WORD_SECONDS, SECOND_STAGE_SECONDS)
    if word_limit > 0:
        parts = compare_parts("sat_second", parts, word_limit, bit_level=False)

    def observation_order(target: str) -> tuple[str, int]:
        names = observations[target]
        first = names if isinstance(names, str) else names[0]
        prefix, _, offset = first.rpartition("_")
        if prefix == "frost_state_d" and offset.isdecimal():
            return prefix, int(offset)
        return first, 0

    # Consecutive words of one register can share the same wide cone.
    pending = sorted(set().union(*parts.values()), key=observation_order)
    compared: set[tuple[str, str]] = set()
    for offset in range(0, len(pending), BIT_LEVEL_GROUPS):
        limit = SECOND_STAGE_SECONDS - round(time.monotonic() - started)
        if limit <= 0:
            pytest.fail(
                f"{case}: bit-level second-stage SAT deadline exceeded ({work})"
            )
        group_targets = set(pending[offset : offset + BIT_LEVEL_GROUPS])
        chunk = {
            prefix: [target for target in targets if target in group_targets]
            for prefix, targets in parts.items()
        }
        name = (
            f"sat_bitlevel_{offset // BIT_LEVEL_GROUPS}" if offset else "sat_bitlevel"
        )
        compare_parts(name, chunk, limit, bit_level=True)
        compared.update((p, t) for p, ts in chunk.items() for t in ts)
    if compared != {(p, t) for p, ts in parts.items() for t in ts}:
        pytest.fail(f"{case}: bit-level stage skipped comparisons ({work})")


def _logged_frontends(log: Path) -> set[str]:
    """Read the frontend execution headers from this Yosys invocation."""
    header = re.compile(r"^(?:\d+\.)+ Executing ([\w-]+) frontend[.:]")
    with log.open(errors="replace") as lines:
        return {match[1] for line in lines if (match := header.match(line))}


def prove_partitioned(
    directory: Path, work: Path, case: str, module_name: str | None
) -> None:
    """Prove the transition with memories abstracted, retrying once if needed.

    Unaligned ports keep their order, so the readers can list them
    differently: fetch_parcel_queue reads each bank's row and next row, which
    slang lists bank by bank and native read_verilog statement by statement.
    When a counterexample breaks such a memory's port comparisons, the proof
    runs once more with that memory mapped to explicit state, within the time
    the first attempt left. Before either reader maps any memory on that
    retry, check_retry_memory_budget rejects expansions above the documented
    state/mux bit estimate; the original counterexample remains available.
    """
    global DEADLINE
    started = time.monotonic()
    abstracted: dict[str, bool] = {}
    work.mkdir()
    try:
        prove_transition(directory, work, case, module_name, frozenset(), abstracted)
        return
    except pytest.fail.Exception:
        unaligned = [memid for memid, aligned in abstracted.items() if not aligned]
        mapped = frozenset(failing_memories(work, unaligned))
        if not mapped or time.monotonic() >= started + PROVE_SECONDS:
            raise
    first = work.with_name(work.name + ".abstracted")
    shutil.rmtree(first, ignore_errors=True)
    work.rename(first)
    work.mkdir()
    DEADLINE = started + PROVE_SECONDS
    try:
        prove_transition(directory, work, case, module_name, mapped, {})
    finally:
        DEADLINE = None


def prove_transition(
    directory: Path,
    work: Path,
    case: str,
    module_name: str | None,
    mapped: frozenset[str],
    abstracted: dict[str, bool],
) -> None:
    """Prove one partitioned transition; record the memories it abstracted."""
    routes = ("slang", "native")
    gold, gate = (
        load_cut(directory, work, route, case, module_name, map_memories=False)
        for route in routes
    )
    abstracted.update(abstract_memories(gold, gate, mapped))
    if mapped:
        check_retry_memory_budget((gold, gate), case, mapped)
    gold, gate = (
        lower_remaining_memories(model, work, route, module_name or case)
        for model, route in zip((gold, gate), routes, strict=True)
    )
    alias_packed_memories(gold, gate)
    output_bits = check_interface(gold, gate)
    state_bits, _, _ = paired_transition(gold, gate)
    # Keep the same complete transition assertion, but do not group every
    # unrelated register into one SAT query in equiv_simple.
    for model in (gold, gate):
        data = model["ports"].pop("frost_state_d", None)
        if data is not None:
            del model["netnames"]["frost_state_d"]
            for start in range(0, len(data["bits"]), 32):
                add_port(
                    model,
                    f"frost_state_d_{start}",
                    "output",
                    data["bits"][start : start + 32],
                )
    models = work / "transition.json"
    models.write_text(json.dumps({"modules": {"gold": gold, "gate": gate}}))
    status, tail = run_yosys(
        work,
        "prove",
        [
            f"read_json {models}",
            "equiv_make gold gate equiv",
            "hierarchy -top equiv",
            "check -assert",
            "equiv_simple -undef",
            "equiv_status -assert",
        ],
        work,
        FRONTEND_EQUIV_SECONDS,
    )
    if status or "Equivalence successfully proven!" not in tail:
        if status not in (1, 124) or (status == 1 and "unproven" not in tail):
            pytest.fail(
                f"{case}: transition equivalence exit {status} ({work}):\n{tail}"
            )
        # Internal named wires can differ while every observable output
        # and next-state bit agrees. Check the complete transition miter
        # directly before rejecting such a case.
        prove_observations(work, case, gold, gate)
    print(f"{case}: {output_bits} output bits, {state_bits} paired state bits")


def prove(
    directory: Path,
    case: str,
    module_name: str | None = None,
    *,
    partitioned: bool = False,
) -> None:
    """Prove port and transition equality for every paired state and input."""
    routes = ("slang", "native")
    for route, expected in zip(routes, ("SLANG", "Verilog-2005"), strict=True):
        log = directory / route / "elaborate.log"
        observed = _logged_frontends(log)
        if observed != {expected}:
            readers = ", ".join(sorted(observed)) or "none"
            pytest.fail(
                f"Expected only the {expected} frontend in {log}. Observed {readers}."
            )

    work = directory / case
    if partitioned:
        prove_partitioned(directory, work, case, module_name)
        return
    work.mkdir()
    gold, gate = (
        load_cut(directory, work, route, case, module_name, map_memories=True)
        for route in routes
    )
    output_bits = check_interface(gold, gate)
    state_bits, gold_free, gate_free = paired_transition(gold, gate)
    models = work / "transition.json"
    witness = work / "counterexample.json"
    models.write_text(json.dumps({"modules": {"gold": gold, "gate": gate}}))
    status, tail = run_yosys(
        work,
        "prove",
        [
            f"read_json {models}",
            "miter -equiv -flatten -make_assert -ignore_gold_x gold gate miter",
            "hierarchy -top miter",
            "check -assert",
            "select -assert-count 1 t:$assert",
            "select -assert-none t:$assume t:$check t:$any*",
            "select -assert-none t:$mem* t:$ff t:$*dff* t:$*latch* t:$sr",
            "opt_merge -keepdc",
            "opt_expr -keepdc",
            "opt_clean",
            # Encode the undefined-bit checks before reducing the Boolean miter.
            "xprop -required -formal -assume-def-inputs",
            "setattr -unset keep",
            "opt_expr -keepdc",
            "opt_merge -keepdc",
            "opt_clean -purge",
            "techmap",
            "opt -fast -keepdc -noff",
            "abc -g simple",
            "opt_clean",
            "check -assert",
            "select -assert-count 1 t:$assert",
            "sat -verify -prove-asserts -set-assumes "
            f"-show-inputs -show-outputs -dump_json {witness} miter",
        ],
        work,
        PROOF_SECONDS,
    )
    if status == 124:
        pytest.fail(
            f"{case}: transition proof inconclusive after {PROOF_SECONDS}s ({work})"
        )
    if witness.exists():
        pytest.fail(f"{case}: transition counterexample in {witness}\n{tail}")
    if status or "SAT proof finished - no model found: SUCCESS!" not in tail:
        pytest.fail(
            f"{case}: transition proof tool error (exit {status}, {work}):\n{tail}"
        )
    print(
        f"{case}: {output_bits} output bits, {state_bits} paired state bits, "
        f"{gold_free}/{gate_free} independent slang/native state bits"
    )


def verify_logs() -> None:
    """Validate the generic synthesis job's complete set of comparison logs."""
    root = Path(os.environ["FROST_YOSYS_EQUIV_DIR"])
    paths = [root / route / "elaborate.log" for route in ("slang", "native")]
    paths.extend(root / case / "prove.log" for case in CASES)
    for path in paths:
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing comparison log: {path}")


@pytest.fixture(scope="module")
def frontend_cuts(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """Share elaboration across the selected cases and keep full proof artifacts."""
    cases = [
        str(item.callspec.params["case"])
        for item in request.session.items
        if isinstance(item, pytest.Function)
        and item.module is request.module
        and item.originalname == "test_yosys_frontend_equivalence"
    ]
    evidence = os.environ.get("FROST_YOSYS_EQUIV_DIR")
    directory = (
        Path(evidence).resolve() if evidence else tmp_path_factory.mktemp("yosys-equiv")
    )
    directory.mkdir(parents=True, exist_ok=True)
    elaborate(directory, cases)
    return directory


@pytest.mark.synthesis
@pytest.mark.parametrize("case", CASES)
def test_yosys_frontend_equivalence(frontend_cuts: Path, case: str) -> None:
    """Prove that both frontends implement the same module transition."""
    prove(frontend_cuts, case)


@pytest.mark.synthesis
@pytest.mark.parametrize("exp,frac", [(5, 10), (8, 23), (11, 52)])
def test_vec_fma_normalizing_shift(tmp_path: Path, exp: int, frac: int) -> None:
    """Prove the native Yosys shift clamp for every signed head value."""
    root = Path(__file__).resolve().parent.parent
    rtl = root / "hw/rtl/cpu_and_mem/cpu/vector/vec_fma.sv"
    head_width = exp + 6
    limit = 3 * (frac + 1) + 6
    shift_width = limit.bit_length()
    reference = tmp_path / "shift_check.sv"
    reference.write_text(
        f"""\
module shift_check (
    input wire i_clk,
    input wire signed [{head_width - 1}:0] head,
    output wire [{shift_width - 1}:0] actual,
    output reg [{shift_width - 1}:0] expected,
    output wire ok
);
  vec_fma dut (.i_clk(i_clk), .s8_head(head), .s9_ramt(actual));
  // Use ordinary integer arithmetic as an independent reference.
  wire signed [31:0] extended_head = head;
  always @(posedge i_clk)
    expected <= extended_head < -{limit} ? {limit} : -extended_head;
  assign ok = actual == expected;
endmodule
"""
    )
    status, tail = run_yosys(
        tmp_path,
        "normalizing_shift",
        [
            f"read_verilog -sv {rtl}",
            f"chparam -set EXP {exp} -set FRAC {frac} vec_fma",
            "hierarchy -check -top vec_fma",
            "proc",
            # Cut only the input register; keep the actual stage-9 logic and flop.
            "expose -input vec_fma/w:s8_head",
            "expose vec_fma/w:s9_ramt",
            "setattr -mod -unset top vec_fma",
            f"read_verilog -sv {reference}",
            "prep -top shift_check -flatten",
            "check -assert",
            # The original FP16 expression returned 39 for head == 0.
            "sat -seq 2 -set-at 1 head 0 -prove actual 0 -prove-skip 1 "
            "-verify -show head -show actual",
            "sat -seq 2 -prove ok 1 -prove-skip 1 -verify "
            "-show head -show actual -show expected",
        ],
        root,
        LOWERING_SECONDS,
    )
    assert status == 0, tail


BANKED_MEMORY_SOURCE = """\
module fetch_btb_2w (
    input logic i_clk, i_rst, i_write, i_bank, i_data,
    input logic [1:0] i_row,
    output logic o_data
);
  logic btb_valid[2][4];
  initial begin
    for (int b = 0; b < 2; b++)
      for (int r = 0; r < 4; r++)
        btb_valid[b][r] = ((b * 4 + r) % 3) == 0;
  end
  assign o_data = btb_valid[i_bank][i_row];
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      for (int b = 0; b < 2; b++)
        for (int r = 0; r < 4; r++) btb_valid[b][r] <= 1'b0;
    end else if (i_write) begin
      btb_valid[i_bank][i_row] <= i_data;
    end
  end
endmodule
"""
BANKED_MEMORY_MUTATIONS = {
    "none": ("", ""),
    "read_bank": ("btb_valid[i_bank][i_row];", "btb_valid[!i_bank][i_row];"),
    "read_row": ("btb_valid[i_bank][i_row];", "btb_valid[i_bank][i_row ^ 2'b01];"),
    "write_data": ("<= i_data;", "<= !i_data;"),
    "reset": ("<= 1'b0;", "<= 1'b1;"),
    "initial": ("% 3", "% 2"),
}


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", BANKED_MEMORY_MUTATIONS)
def test_banked_memory_state_equivalence(tmp_path: Path, fault: str) -> None:
    """Pair both layouts and reject changes to reads, updates, reset or init."""
    case = "fetch_btb_2w"
    for frontend in ("slang", "native"):
        directory = tmp_path / frontend
        directory.mkdir()
        source = BANKED_MEMORY_SOURCE
        if frontend == "native" and fault != "none":
            before, after = BANKED_MEMORY_MUTATIONS[fault]
            assert source.count(before) == 1
            source = source.replace(before, after)
        rtl = directory / "banked.sv"
        rtl.write_text(source)
        (directory / f"{case}.module").write_text(case)
        read = (
            f"read_slang --no-proc --top {case} {rtl}"
            if frontend == "slang"
            else f"read_verilog -sv {rtl}"
        )
        status, tail = run_yosys(
            directory,
            "elaborate",
            [
                read,
                f"hierarchy -check -top {case}",
                "proc -norom",
                f"rename {case} frost_equiv_cut",
                f"write_rtlil {directory / (case + '.il')}",
            ],
            tmp_path,
            LOWERING_SECONDS,
        )
        assert status == 0, tail
    if fault == "initial":
        with pytest.raises(UnsupportedModelError, match="different initialization"):
            prove(tmp_path, case)
    elif fault != "none":
        with pytest.raises(pytest.fail.Exception, match="transition counterexample"):
            prove(tmp_path, case)
    else:
        prove(tmp_path, case)
        models = json.loads((tmp_path / case / "transition.json").read_text())
        for module in models["modules"].values():
            # Eight paired bits, no independent state, and every next-state bit
            # is compared even when the array read does not select that bit.
            assert len(module["ports"]["frost_state_q"]["bits"]) == 8
            assert len(module["ports"]["frost_state_d"]["bits"]) == 8
