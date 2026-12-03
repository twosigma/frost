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

import json
import hashlib
import os
import re
import resource
import shlex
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
FRONTEND_EQUIV_SECONDS = 180
FRONTEND_SAT_SECONDS = 600
MEMORY_LIMIT_BYTES = 14_000_000_000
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

    def limit_memory() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))

    with log.open("wb") as handle:
        process = subprocess.Popen(
            ["yosys", "-s", str(script)],
            cwd=cwd,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            preexec_fn=limit_memory,
        )
        try:
            status = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            handle.write(f"\nProcess timed out after {timeout}s\n".encode())
            status = 124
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
    sources = runner.convert_nic_sources(sources, native, defines, ELABORATION_SECONDS)
    native_read = [f"read_verilog -sv {defines} {path}" for path in sources]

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
    status, tail = run_yosys(
        work,
        f"map_{frontend}",
        [
            f"read_rtlil {source}",
            "opt_clean",
            "check -assert",
            "memory_collect",
            *(["memory_share -nosat -nowiden"] if not map_memories else []),
            *(["memory_map -keepdc"] if map_memories else []),
            "dffunmap",
            # Memory mapping can leave undriven leaves for out-of-range read addresses.
            "opt_expr -keepdc -undriven",
            "opt_clean",
            "check -assert",
            f"write_json {model}",
        ],
        work,
        LOWERING_SECONDS,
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


def canonical_memory_ports(
    gold: Module, gate: Module, ref: dict[str, Any], impl: dict[str, Any]
) -> None:
    """Align independent ports by shared address/clock names without changing logic."""
    cells = (ref, impl)
    geometry = ("WIDTH", "ABITS", "SIZE", "OFFSET", "RD_PORTS", "WR_PORTS")
    if any(ref["parameters"][key] != impl["parameters"][key] for key in geometry):
        return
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
        cell: dict[str, Any], names: dict[int, tuple[str, int]], prefix: str
    ) -> list[tuple[Any, ...]] | None:
        count = int(cell["parameters"][prefix + "_PORTS"], 2)
        field = prefix + ("_ADDR" if prefix == "RD" else "_CLK")
        width = int(cell["parameters"]["ABITS"], 2) if prefix == "RD" else 1
        result = []
        for port in range(count):
            signature = []
            for bit in cell["connections"][field][port * width : (port + 1) * width]:
                if isinstance(bit, int):
                    if bit not in names:
                        return None
                    signature.append(names[bit])
                else:
                    signature.append(("!constant", ord(bit)))
            result.append(tuple(signature))
        return result

    for prefix in ("RD", "WR"):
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
        labels = [
            keys(cell, names, prefix)
            for cell, names in zip(cells, aliases, strict=True)
        ]
        if any(label is None for label in labels):
            continue
        lhs, rhs = labels
        assert lhs is not None and rhs is not None
        if len(set(lhs)) != len(lhs) or set(lhs) != set(rhs):
            continue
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


def abstract_memories(gold: Module, gate: Module) -> int:
    """Prove equal memory transactions without expanding identical array layouts.

    Equal initial contents and identical port semantics establish related
    memory state. Shared arbitrary read words overapproximate that state;
    comparing every read address/control and write transaction preserves the
    relation. Layouts that differ are left for explicit state mapping.
    """
    memories = []
    for module in (gold, gate):
        found = {
            cell["parameters"]["MEMID"]: (name, cell)
            for name, cell in module["cells"].items()
            if cell["type"] == "$mem_v2"
        }
        memories.append(found)
    count = 0
    for memid in sorted(memories[0].keys() & memories[1].keys()):
        (gold_name, ref), (gate_name, impl) = (m[memid] for m in memories)
        canonical_memory_ports(gold, gate, ref, impl)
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
        prefix = "frost_memory_" + hashlib.sha256(memid.encode()).hexdigest()[:16]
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
        count += 1
    return count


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


def alias_packed_memories(gold: Module, gate: Module) -> None:
    """Relate mapped ascending unpacked words that slang packs into wider words.

    These aliases propose a state relation, not an assumption about its
    correctness: initialization and every related next-state bit still prove.
    Preserve each packed element's bit order while reversing the ascending
    inner dimension, which slang places most-significant element first.
    """
    families = []
    for model in (gold, gate):
        groups: dict[str, dict[int, list[Bit]]] = {}
        for name, net in model["netnames"].items():
            match = re.fullmatch(r"(.+)\[([0-9]+)\]", name)
            if match and not net["hide_name"]:
                groups.setdefault(match[1], {})[int(match[2])] = net["bits"]
        families.append(groups)
    states = [flop_bits(model) for model in (gold, gate)]
    for name in sorted(families[0].keys() & families[1].keys()):
        packed, flat = (groups[name] for groups in families)
        if any(set(words) != set(range(len(words))) for words in (packed, flat)):
            continue
        width = len(flat[0])
        entries, remainder = divmod(len(packed[0]), width)
        if (
            remainder
            or entries <= 1
            or len(flat) != len(packed) * entries
            or any(len(word) != width for word in flat.values())
            or any(len(word) != width * entries for word in packed.values())
        ):
            continue
        orders = [
            [
                bit
                for index in range(len(packed))
                for element in reversed(range(entries))
                for bit in packed[index][element * width : (element + 1) * width]
            ],
            [bit for index in range(len(flat)) for bit in flat[index]],
        ]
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


def _logged_frontends(log: Path) -> set[str]:
    """Read the frontend execution headers from this Yosys invocation."""
    header = re.compile(r"^(?:\d+\.)+ Executing ([\w-]+) frontend[.:]")
    with log.open(errors="replace") as lines:
        return {match[1] for line in lines if (match := header.match(line))}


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
    work.mkdir()
    gold, gate = (
        load_cut(
            directory, work, route, case, module_name, map_memories=not partitioned
        )
        for route in routes
    )
    if partitioned:
        abstract_memories(gold, gate)
        gold, gate = (
            lower_remaining_memories(model, work, route, module_name or case)
            for model, route in zip((gold, gate), routes, strict=True)
        )
        alias_packed_memories(gold, gate)
    output_bits = check_interface(gold, gate)
    state_bits, gold_free, gate_free = paired_transition(gold, gate)
    if partitioned:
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
    witness = work / "counterexample.json"
    models.write_text(json.dumps({"modules": {"gold": gold, "gate": gate}}))
    if partitioned:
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
            # directly before rejecting such a case. Avoid Boolean mapping:
            # word-level SAT retains the small shared arithmetic structure.
            observations = {}
            for index, name in enumerate(
                name
                for name, port in sorted(gold["ports"].items())
                if port["direction"] == "output"
            ):
                target = f"frost_observe_{index}"
                observations[target] = name
                for model in (gold, gate):
                    port = model["ports"].pop(name)
                    add_port(model, target, "output", port["bits"])
            (work / "observations.json").write_text(
                json.dumps(observations, indent=2) + "\n"
            )
            sat_models = work / "sat_models.json"
            sat_models.write_text(json.dumps({"modules": {"gold": gold, "gate": gate}}))
            queries = []
            for target in observations:
                comparison = "cmp_" + target
                queries += [
                    f"select -assert-count 1 miter/w:{comparison}",
                    f"select -set cone miter/w:{comparison} %ci* "
                    "miter/t:$assume %u %ci*",
                    f"sat -verify -prove {comparison} 1 -set-assumes "
                    f"-show-inputs -show {comparison} -dump_json {witness} @cone",
                ]
            fallback_status, fallback_tail = run_yosys(
                work,
                "sat_fallback",
                [
                    f"read_json {sat_models}",
                    "miter -equiv -flatten -make_outcmp -ignore_gold_x gold gate miter",
                    "hierarchy -top miter",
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
                    "opt_clean -purge",
                    *queries,
                ],
                work,
                FRONTEND_SAT_SECONDS,
            )
            with (work / "sat_fallback.log").open() as proof_log:
                successes = sum(
                    "SAT proof finished - no model found: SUCCESS!" in line
                    for line in proof_log
                )
            if fallback_status or successes != len(observations):
                pytest.fail(
                    f"{case}: unproven transition equivalence; SAT exit "
                    f"{fallback_status} ({work}):\n{fallback_tail}"
                )
        print(f"{case}: {output_bits} output bits, {state_bits} paired state bits")
        return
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
