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

"""Freeze inputs, verify ordered declarations and build the two scalar projections."""

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from .variants import (
    FOCUSED,
    MATRIX_OPTIONS,
    ALL_OPTIONS,
    PERIOD,
    Case,
    Features,
    require,
)

HERE = Path(__file__).resolve().parent
NARROW = [
    "hw/rtl/cpu_and_mem/" + name
    for name in (
        "cpu/riscv_pkg.sv",
        "cpu/mmu/dtlb.sv",
        "cpu/mmu/immu.sv",
        "imem_predecode_line.sv",
        "fetch_provider.sv",
    )
]
CLOCKS = {
    "i_clk": "sys",
    "i_cpu_clk": "core",
    "i_clk_div4": "prog",
    "i_dtm_bscan_tck": "tck",
    "i_nic_tx_clk": "tx",
    "i_nic_rx_clk": "rx",
    "i_free_clk": "free",
    "i_pcs_clk": "pcs",
}
DATA_COUNTS = (
    (),
    (31, 40, 735, 1033),
    (86, 99, 2404, 1396),
    (43, 46, 1867, 2361),
    (34, 51, 1046, 1223),
    (126, 158, 4661, 3377),
    (57, 41, 752, 711),
    (48, 36, 886, 830),
    (67, 35, 1966, 1629),
    (65, 66, 1071, 4574),
)
# With the 2 GiB alias, each physical address grows by one bit, including
# fields in coherence packets and VMT page numbers. The DDR AXI addresses in
# h7 grow with the aperture on every receiver.
DDR31_ADDRESS_BITS = (
    (),
    (0, 2),  # h1 fetch requests
    (3, 5),  # h2 coherence, fetch, walk and MA addresses
    (6, 10),  # h3 coherence packets, requests and faults
    (1, 3),  # h4 coherent request, AXI addresses and fault
    (10, 11),  # h5 dispatch and cluster banks
    (0, 5),  # h6 VMT segments, requests and fault
    (0, 2),  # h7 DDR AXI addresses
    (0, 6),  # h8 four backing targets and two fetch requests
    (6, 30),  # h9 router and L1D banks, including eight-lane packets
)
BUILD = dict(
    part="xcux35-vsva1365-3-e",
    release="2025.2",
    build=6299465,
    threads=2,
    mode="out_of_context",
    flatten="rebuilt",
    synth="AlternateRoutability",
    opt="Explore",
)
# Synthesis threads a plan may record in place of the default above.
THREADS = range(1, 9)


VEC_PKG = "hw/rtl/cpu_and_mem/cpu/vector/vec_pkg.sv"
HART = "hw/rtl/cpu_top/frost_hart.sv"
CPU = "hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.sv"
FROST = "hw/rtl/frost.sv"
PLATFORM = "hw/rtl/platform_top.sv"
CPU_TOP = "hw/rtl/cpu_top/cpu_top.sv"
HART_CACHE = "hw/rtl/lib/cache/coherent_hart_cache.sv"
# Statements in the sources that the focused views' wiring and parameter values
# were written from.
WIRING = {
    8: (
        (CPU, "assign o_pipeline_stall = 1'b0;"),
        # The fetch tier's geometry.
        (FROST, "parameter bit CACHE_NORMAL_MEMORY = 1'b1,"),
        (FROST, "parameter int unsigned NORMAL_FETCH_LINES = 256,"),
        (
            HART,
            "localparam int unsigned NormalFetchBytes = CACHE_NORMAL_MEMORY ? 32 : 8)",
        ),
    ),
    9: (
        (
            HART,
            "assign data_memory_address = cpu_data_mem_addr_xlen[riscv_pkg::PhysAddrBits-1:0];",
        ),
        (
            CPU,
            "wire cached_write_busy = i_cached_write_inflight && !i_cached_write_done;",
        ),
        (
            CPU,
            "assign o_cached_read_ready = router_cached_read_ready && !vec_unc_fast_read_q;",
        ),
        (CPU, ".i_block_new_requests(i_fatal_stop),"),
        (CPU, ".i_flush_all(lq_router_flush_all || i_fatal_stop),"),
        # h9 omits cpu_ooo's hold for its fixed-latency vector read.
        (CPU, "vec_unc_fast_read_q <= !VARIABLE_UNCACHED && vec_unc_read_launch;"),
        # The router's cached window and the L1D's look-ahead.
        (HART, "localparam longint unsigned CachedBase = riscv_pkg::DdrBase;"),
        (
            HART,
            "localparam longint unsigned CachedSizeBytes = riscv_pkg::DdrCapacityBytes;",
        ),
        (
            HART,
            "localparam bit StreamPrefetch = (CachedBase & 4095) == 0 &&"
            " ((CachedBase + CachedSizeBytes) & 4095) == 0;",
        ),
        # The geometry and settings that h9 gives the L1D.
        (FROST, "parameter int unsigned L1_CACHE_BYTES = 128 * 1024,"),
        (FROST, "parameter int unsigned L1D_WAYS = 4,"),
        (FROST, "parameter int unsigned L1D_NUM_MSHR = 8,"),
        (FROST, "parameter int unsigned L2_CACHE_BYTES = 2 * 1024 * 1024,"),
        (FROST, "parameter int unsigned L2_WAYS = 4,"),
        (FROST, "parameter int unsigned L2_LINE_BYTES = 64,"),
        (FROST, "parameter int unsigned MEMORY_LINK_STAGES = 0,"),
        (FROST, "parameter int unsigned SIM_FAST_MAINT = 0,"),
    ),
}


def passed(*names):
    """Map parameters that an instance hands on under their own names."""
    return {name: name for name in names}


FETCH_PARAMS = ("CACHE_NORMAL_MEMORY", "NORMAL_FETCH_LINES")
L1D_PARAMS = (
    "L1_CACHE_BYTES",
    "L1D_WAYS",
    "L1D_NUM_MSHR",
    "L2_CACHE_BYTES",
    "L2_WAYS",
    "SIM_FAST_MAINT",
)
# The instances that carry those values from frost.sv to the modules a focused
# view instantiates, with the parameters each must give.
FORWARDED = {
    8: (
        (FROST, "cpu_and_memory_subsystem", passed(*FETCH_PARAMS)),
        (PLATFORM, "cpu", passed(*FETCH_PARAMS)),
        (CPU_TOP, "hart", passed(*FETCH_PARAMS)),
        (HART, "cpu_inst", {"F1_OWNER_BYPASS": "1'b1"}),
    ),
    9: (
        (
            FROST,
            "cpu_and_memory_subsystem",
            passed(*L1D_PARAMS, "L2_LINE_BYTES", "MEMORY_LINK_STAGES"),
        ),
        (
            PLATFORM,
            "cpu",
            passed(*L1D_PARAMS, "L2_LINE_BYTES", "MEMORY_LINK_STAGES"),
        ),
        (
            CPU_TOP,
            "hart",
            {
                **passed(*L1D_PARAMS),
                "DATA_BYTES": "L2_LINE_BYTES",
                "WITHDRAW_ABSORBED_W": "MEMORY_LINK_STAGES!=0",
            },
        ),
        (
            HART,
            "hart_cache",
            {
                **passed("SIM_FAST_MAINT", "WITHDRAW_ABSORBED_W"),
                "ADDR_WIDTH": "riscv_pkg::PhysAddrBits",
                "TAG_BITS": "riscv_pkg::ReorderBufferTagWidth",
                "CACHE_BYTES": "L1_CACHE_BYTES",
                "WAYS": "L1D_WAYS",
                "L1D_MISSES": "L1D_NUM_MSHR",
                "HOME_CACHE_BYTES": "L2_CACHE_BYTES",
                "HOME_WAYS": "L2_WAYS",
                "HOME_LINE_BYTES": "DATA_BYTES",
                "L1D_STREAM_PREFETCH": "StreamPrefetch",
            },
        ),
        (
            HART,
            "cpu_inst",
            {
                "VARIABLE_UNCACHED": "1'b1",
                "MMIO_ADDR": "riscv_pkg::MmioWindowAddr",
                "CACHED_BASE": "CachedBase",
                "CACHED_SIZE_BYTES": "CachedSizeBytes",
            },
        ),
    ),
}
# The sources' own instances of modules that a view instantiates. Each parameter
# list must be exactly this one, so that an added override is noticed.
COPIED = {
    8: (
        (
            CPU,
            "if_stage_inst",
            {
                **passed("XLEN", "FAST_BTB_INDEX_BITS", "F1_OWNER_BYPASS"),
                "USE_EXTERNAL_TAGE_FOLD": "1'b1",
            },
        ),
    ),
    9: (
        (
            CPU,
            "data_mem_request_router_inst",
            passed(
                "VARIABLE_UNCACHED",
                "XLEN",
                "MMIO_ADDR",
                "CACHED_BASE",
                "CACHED_SIZE_BYTES",
            ),
        ),
        (
            HART_CACHE,
            "l1d",
            {
                **passed(
                    "ADDR_WIDTH",
                    "CACHE_BYTES",
                    "WAYS",
                    "TAG_BITS",
                    "HOME_CACHE_BYTES",
                    "HOME_WAYS",
                    "HOME_LINE_BYTES",
                    "WITHDRAW_ABSORBED_W",
                    "SIM_FAST_MAINT",
                ),
                "MISSES": "L1D_MISSES",
                "STREAM_PREFETCH": "L1D_STREAM_PREFETCH",
            },
        ),
    ),
}
# The fetch view copies this frost_hart block and these assignments, and
# connects its providers and if_stage as frost_hart connects them, with
# cpu_ooo passing if_stage's fetch signals through under their own names.
HART_BLOCK = (
    "logic [1:0][63:0] fetch_instr;",
    "wire normal_fetch_invalidate = fence_i_flush || debug_fetch_invalidate;",
)
HART_ASSIGNS = (
    "fetch_pa0_is_cached",
    "provider_sel[0]",
    "provider_sel[1]",
    "fetch_pc_metadata_by_provider_parity",
    "fetch_pc_pairability_by_provider_parity",
    "fetch_slot2_start_valid_lo_by_provider_parity",
)
HART_SLICES = (
    ("rst_leaf[RstLeafUncachedFetch]", "rst_self"),
    ("rst_leaf[RstLeafCachedFetch]", "rst_self"),
    ("|o_l1i_perf_events.miss_outstanding", "i_miss_outstanding_q"),
)
HART_NAMES = {
    "cpu_pc_xlen": "program_counter",
    "i_fatal_error": "i_fatal_error_q",
    "o_l1i_fetch_miss_stall": "o_l1i_fetch_miss_stall_d",
    "o_fetch_req_valid": "o_fetch_req_valid_d",
    "o_fetch_req_addr": "o_fetch_req_addr_d",
    "o_fetch_req_id": "o_fetch_req_id_d",
    "i_fetch_req_ready": "i_fetch_req_ready_q",
    "i_fetch_resp_valid": "i_fetch_resp_valid_q",
    "i_fetch_resp_error": "i_fetch_resp_error_q",
    "i_fetch_resp_id": "i_fetch_resp_id_q",
    "i_fetch_resp_data": "i_fetch_resp_data_q",
    "iup_req_valid": "o_iup_req_valid_d",
    "iup_req_write": "o_iup_req_write_d",
    "iup_req_addr": "o_iup_req_addr_d",
    "iup_req_wdata": "o_iup_req_wdata_d",
    "iup_req_wstrb": "o_iup_req_wstrb_d",
    "iup_req_id": "o_iup_req_id_d",
    "iup_req_ready": "i_iup_req_ready_q",
    "iup_resp_valid": "i_iup_resp_valid_q",
    "iup_resp_error": "i_iup_resp_error_q",
    "iup_resp_id": "i_iup_resp_id_q",
    "iup_resp_rdata": "i_iup_resp_data_q",
}


def digest(data):
    """Return the SHA-256 digest of exact bytes."""
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    """Use one encoding for content keys and stored JSON."""
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def read_json(path):
    """Reject duplicate fields, including nested ones."""

    def unique(pairs):
        require(len(dict(pairs)) == len(pairs), "duplicate JSON key")
        return dict(pairs)

    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def local(root, name):
    """Reject absolute, aliased and escaping input paths, including symlinks."""
    require(
        re.fullmatch(r"[\w./+-]+", name, re.ASCII)
        and name == str(Path(name))
        and not Path(name).is_absolute()
        and ".." not in Path(name).parts,
        name,
    )
    path = root / name
    require(path.resolve() == path and path.is_file(), f"unsafe or missing {path}")
    return path


def bare(text, *, mask_strings=False):
    """Replace comments with whitespace and optionally mask quoted strings."""

    def replace(found):
        lexeme = found[0]
        if found.lastgroup == "comment":
            return "\n" if "\n" in lexeme else " "
        if mask_strings and found.lastgroup == "string":
            return " "
        return lexeme

    return LEXEME.sub(replace, text)


def headers(files):
    """Normalize full module declarations, retaining bound order and signedness."""
    result = {}
    for name, body in files.items():
        if name.endswith(".sv"):
            for match in re.finditer(r"\bmodule\s+(\w+)\b[^;]*;", bare(body)):
                module = match[1]
                require(module not in result, f"duplicate module {module}")
                result[module] = (name, " ".join(match[0].split()))
    return result


def return_stack_depth(package):
    """Read the depth that sizes the return-stack fields in pipeline packets."""
    depth = re.findall(r"\bRasDepth\s*=\s*(\d+)\s*;", bare(package, mask_strings=True))
    require(depth in (["8"], ["16"]), "return stack depth")
    return int(depth[0])


def default_pma_map(package):
    """Check the literal map flag or the package's default address comparisons."""
    flag = re.search(r"\bPmaUsesFrostMap\s*=\s*([^;]+);", package)
    if not flag:
        return False
    terms = [term.strip() for term in flag[1].split("&&")]
    if len(terms) == 1:
        return terms[0] == "1'b1"

    def number(text):
        value = text.replace("_", "")
        if re.fullmatch(r"64'h[0-9a-fA-F]+", value):
            return int(value[4:], 16)
        if re.fullmatch(r"(?:64'd)?[0-9]+", value):
            return int(value.removeprefix("64'd"))
        return None

    defaults = dict(re.findall(r"`define\s+(FROST_PMA_\w+)\s+(\S+)", package))
    if not re.fullmatch(
        r"\(\s*`FROST_PMA_LEGACY_DEVICE_STORES\s*!=\s*0\s*\)", terms[0]
    ):
        return False
    if not number(defaults.get("FROST_PMA_LEGACY_DEVICE_STORES", "")):
        return False
    params = dict(re.findall(r"\b(\w+)\s*=\s*`(FROST_PMA_\w+)\s*;", package))
    for term in terms[1:]:
        match = re.fullmatch(r"(\w+)\s*==\s*(\S+)", term)
        if not match or match[1] not in params:
            return False
        value = number(defaults.get(params[match[1]], ""))
        if value is None or value != number(match[2]):
            return False
    return True


def has_ddr31_alias(package):
    """Identify an enabled 2 GiB alias at bit 32 in the default PMA map."""
    package = bare(package)
    enabled = re.search(
        r"\bPbmtAliasEnabled\s*=\s*(?:1'b1|PmaUsesFrostMap\s*&&\s*"
        r"DdrCapacityLog2Bytes\s*>=\s*(\d+))\s*;",
        package,
    )
    if not enabled:
        return False
    if enabled[1] is not None and (
        int(enabled[1]) > 31 or not default_pma_map(package)
    ):
        return False
    # A preceding capacity branch must leave DDR 31 reachable.
    return bool(
        re.search(
            r"\bPbmtAliasBit\s*=\s*"
            r"(?:\(\s*DdrCapacityLog2Bytes\s*<=\s*30\s*\)\s*\?\s*30\s*:\s*)?"
            r"\(\s*DdrCapacityLog2Bytes\s*==\s*31\s*\)\s*\?\s*32\s*:",
            package,
        )
    )


def normalized_case(case, staged):
    """Check recorded capabilities against the staged package for projections."""
    capabilities = case.get("capabilities") if isinstance(case, dict) else None
    if not isinstance(capabilities, dict):
        return case
    older = asdict(Features()).keys() - {
        "has_deep_ras",
        "has_ddr31_alias",
        "has_zvvm",
        "has_rvy",
        "has_rvy_hybrid",
        "has_reply_keys",
    }
    options = {"has_rolling", "has_dot_pair", "has_bf16"}
    if capabilities.keys() | options == older:
        require(
            return_stack_depth(local(staged, NARROW[0]).read_text()) == 8,
            "case lacks has_deep_ras but stages a 16-entry return stack",
        )
        capabilities = {**capabilities, "has_deep_ras": False}
    elif "has_deep_ras" in capabilities:
        deep_ras = return_stack_depth(local(staged, NARROW[0]).read_text()) == 16
        require(
            capabilities["has_deep_ras"] is deep_ras, "return stack depth capability"
        )
    shape = case.get("shape")
    if isinstance(shape, dict) and shape.get("ddr") == 31:
        alias = has_ddr31_alias(local(staged, NARROW[0]).read_text())
        require(
            capabilities.get("has_ddr31_alias", alias) is alias,
            "DDR 31 alias capability",
        )
        capabilities = {**capabilities, "has_ddr31_alias": alias}
    return {**case, "capabilities": capabilities}


def filelist(root, h):
    """Mirror the frontend order and retain all contributing lists and includes."""
    sources = []
    includes = []
    seen = {}
    active = set()

    def read(name):
        if name not in seen:
            seen[name] = local(root, name).read_text()
        return seen[name]

    def visit(name):
        require(name not in active, f"recursive filelist {name}")
        active.add(name)
        for raw in read(name).splitlines():
            line = raw.split("//")[0].split("#")[0].strip()
            if not line:
                continue
            if line.startswith("-f "):
                rel = line[3:].strip()
                visit(
                    rel[8:]
                    if rel.startswith("$(ROOT)/")
                    else str(Path(name).parent / rel)
                )
                continue
            inc = line.startswith("+incdir+")
            rel = line.removeprefix("+incdir+").removeprefix("$(ROOT)/")
            require(
                rel.startswith(("hw/rtl/", "hw/sim/")) and (inc or rel.endswith(".sv")),
                rel,
            )
            entries = includes if inc else sources
            if rel not in entries:
                entries.append(rel)
        active.remove(name)

    if h == 1:
        sources.extend(NARROW)
    else:
        visit("hw/rtl/frost.f" if h == 7 else "hw/rtl/cpu_top/cpu_top.f")
        require(includes == ["hw/rtl/lib/cache"], "include order")

    def include(name):
        active = [True]
        macros = {
            "SYNTHESIS",
            "FROST_XILINX_PRIMS",
            "FROST_VIVADO_SYNTH",
            "FROST_DDR_CAPACITY_LOG2_BYTES",
        }
        for command, inc in re.findall(
            r'(?m)^\s*\x60(ifdef|ifndef|else|endif|elsif|define|include)\b[ \t]*"?([\w.]*)',
            bare(read(name)),
        ):
            if command in ("ifdef", "ifndef"):
                active.append((inc in macros) == (command == "ifdef"))
            elif command == "else":
                active[-1] = not active[-1]
            elif command == "elsif":
                active[-1] = inc in macros
            elif command == "endif":
                active.pop()
            elif command == "define" and all(active):
                macros.add(inc)
            if command != "include" or not all(active):
                continue
            choices = {
                str(d / inc)
                for d in (Path(name).parent, *map(Path, includes))
                if (root / d / inc).is_file()
            }
            require(len(choices) == 1, f"unresolved include {inc}")
            child = choices.pop()
            if child not in seen:
                include(child)

    for name in sources:
        include(name)
    return sources, includes, seen


def capabilities(root):
    """Inspect the complete receiver even if a short view excludes a dependency."""
    sources, _, files = filelist(root, 7)
    modules = headers(files)

    def body(module):
        return bare(files[modules[module][0]])

    def param(module, key):
        return bool(
            re.search(r"\bparameter\b[^,]*\b" + key + r"\s*=", modules[module][1])
        )

    def reads(package, *options):
        # A macro that no source reads would leave the option silently off.
        names = [macro for option in options for macro in ALL_OPTIONS[option]]
        text = bare(files[package])
        return all(re.search(rf"`ifdef\s+{name}\b", text) for name in names)

    f = Features(
        param("immu", "FETCH_PAGE_KEYS"),
        param("vec_vmu", "ANY_FREE"),
        "PairBranchFallthrough" in files[NARROW[0]],
        return_stack_depth(files[NARROW[0]]) == 16,
        param("coherence_l1d", "PROBE_FILTER"),
        param("coherence_l1d", "WRITE_OVERLAP"),
        "cdc_reset_hold" in modules,
        "gen_sq_exclusion" in body("load_queue")
        and any(
            port in body("tomasulo_wrapper")
            for port in (
                ".i_wbuf_block(wbuf_exclude_block)",
                ".i_sq_exclude_enable(lq_wbuf_empty)",
            )
        ),
        "o_vec_pmu_pulse_q" in modules["vec_unit"][1],
        "o_uncached_write_pbmt" in modules["cpu_ooo"][1],
        reads(VEC_PKG, "rolling"),
        reads(VEC_PKG, "dot_pair"),
        reads(NARROW[0], "bf16", "bf16_rolling"),
        has_ddr31_alias=has_ddr31_alias(files[NARROW[0]]),
        has_zvvm=reads(NARROW[0], *MATRIX_OPTIONS)
        and "zvvm_datapaths" in bare(files[NARROW[0]]),
        has_rvy=bool(re.search(r"`ifdef\s+FROST_RVY\b", bare(files[NARROW[0]]))),
        has_rvy_hybrid=bool(
            re.search(r"`ifdef\s+FROST_RVY_HYBRID\b", bare(files[NARROW[0]]))
        ),
        has_reply_keys="o_r_key" in modules["coherence_l1d"][1],
    )
    for owner, port in (
        ("coherent_hart_cache", "o_r_key"),
        ("frost_hart", "o_coherent_r_key"),
        ("frost_cluster_memory", "i_coherent_r_key"),
        ("coherence_home", "i_r_key"),
    ):
        require((port in modules[owner][1]) == f.has_reply_keys, port)
    for owner in ("platform_top", "cpu_top", "frost_cluster_memory"):
        require(param(owner, "L2_VECTOR_PREFETCH_INFLIGHT") == f.has_vector, owner)
    for owner, port in (
        ("vec_unit", "o_unc_req_pbmt"),
        ("data_mem_request_router", "i_lq_mem_read_is_mmio"),
        ("data_mem_request_router", "o_lq_mem_request_is_mmio"),
    ):
        require((port in modules[owner][1]) == f.has_uncached_pbmt, port)
    require(("coherence_l1d_page_filter" in modules) == f.has_filter, "filter list")
    require(("cdc_reset_hold" in body("soc_top")) == f.has_reset_hold, "reset list")
    require(
        re.search(
            r"\bImemSidebandWidth\s*=\s*" + ("86" if f.has_pairing else "80") + r"\s*;",
            files[NARROW[0]],
        ),
        "sideband width",
    )
    if f.has_filter:
        idx = sources.index("hw/rtl/lib/cache/coherence_l1d.sv")
        require(
            [Path(p).stem for p in sources[idx - 2 : idx]]
            == ["coherence_read_stream", "coherence_l1d_page_filter"],
            "filter order",
        )
    return f, modules, files


def check_lock(root, lock):
    """Compare every reviewed header, package, list projection and shell."""
    f, modules, files = capabilities(root)
    records = {}
    for module, (path, header) in modules.items():
        records[module] = (path, digest(header.encode()))
    for path, body in files.items():
        if path.endswith("_pkg.sv") or path.endswith(".svh"):
            records["@" + path] = (path, digest(" ".join(bare(body).split()).encode()))
    for h in (1, 2, 7):
        src, inc, _ = filelist(root, h)
        records[f"@list{h}"] = ("-", digest(canonical([src, inc])))
    for pattern in ("templates/*.sv.in", "lint/*.sv.in"):
        for path in HERE.glob(pattern):
            records["@" + path.stem] = (
                str(path.relative_to(HERE)),
                digest(path.read_bytes()),
            )
    if lock:
        allowed = {}
        for line in lock.read_text().splitlines():
            module, path, *hashes = line.split()
            require(module not in allowed and hashes, module)
            allowed[module] = (path, hashes)
        for module, (path, sha) in records.items():
            require(
                module in allowed
                and path == allowed[module][0]
                and sha in allowed[module][1],
                f"review interface {module} in {path}",
            )
        for module in allowed.keys() - records.keys():
            require(
                module
                in (
                    "cdc_reset_hold",
                    "coherence_l1d_page_filter",
                    "ddr_axi_isolation",
                    "eth10g_clock_watch",
                    "eth10g_rx_recovery",
                    "loop_predictor",
                    "nic_pause_endpoint",
                    "nic_pause_recovery",
                ),
                f"missing interface {module}",
            )
    return f, modules, records


def preprocess(template, defines):
    """Select only the Boolean branches used by these templates."""
    active = [True]
    output = []
    for line in template.splitlines():
        if line.lstrip().startswith(chr(96)):
            command, *args = line.strip()[1:].split()
            if command in ("ifdef", "ifndef"):
                require(len(args) == 1 and args[0].startswith("OOC_"), line)
                active.append((args[0] in defines) == (command == "ifdef"))
            elif command == "else" and len(active) > 1:
                active[-1] = not active[-1]
            elif command == "endif" and len(active) > 1:
                active.pop()
            else:
                raise ValueError(line)
        elif all(active):
            output.append(line)
    require(len(active) == 1, "unterminated branch")
    return "\n".join(output) + "\n"


def expected_counts(c, f):
    """Independent non-clock name and packed bit counts."""
    ni, no, bi, bo = DATA_COUNTS[c.h]
    if c.trap:
        ni += 1
        no -= 1
        bi += 1
        bo -= 4
    if f.has_pairing:
        bi += 12 * (c.h in (2, 5))
        bo += 12 * (c.h == 1)
    if f.has_reply_keys and c.h in (3, 5, 9):
        # Each engine gets a six-bit ID and the address above bit four.
        width = 8 * (33 + int(c.ddr == 31 and f.has_ddr31_alias))
        if c.h == 5:
            ni += 1
            bi += width
        else:
            no += 1
            bo += width
    if f.has_deep_ras and c.h == 8:  # one recovery packet, two IF packets
        bi += 2
        bo += 4
    if f.has_vector_events and c.h == 6:
        no += 1
        bo += 16
    if f.has_uncached_pbmt:
        # h9's router also takes the load's bit, from a bank.
        ni += c.h == 9
        bi += c.h == 9
        no += c.h in (2, 5, 6, 9)
        bo += c.h in (2, 5, 6, 9)
    if c.h == 7:
        ni += c.por + 9 * c.dual
        no += 8 * c.dual
        bi += c.por + 50 * c.dual
        bo += 73 * c.dual
    if c.ddr == 31 and (f.has_ddr31_alias or c.h == 7):
        input_bits, output_bits = DDR31_ADDRESS_BITS[c.h]
        bi += input_bits
        bo += output_bits
    if c.rvy == 2:
        if c.h == 2:
            ni += 4
            no += 7
            bi += 195
            bo += 198
        elif c.h == 3:
            ni += 1
            no += 1
            bi += 73
            bo += 77
        elif c.h == 4:
            user_delta = c.beat // 16 - 1
            ni += 1
            no += 1
            bi += 66 + 2 * user_delta
            bo += 66 + 3 * user_delta
        elif c.h == 5:
            ni += 6
            no += 9
            bi += 212
            bo += 214
        elif c.h == 6:
            bi += 90
            bo += 90
            if c.rvy == 2:
                ni += 3
                bi += 394
        elif c.h == 8 and c.rvy == 2:
            ni += 1
            bi += 1
        elif c.h == 9:
            ni += 9
            no += 6
            bi += 200
            bo += 152
    return ni, no, bi - 192 * c.strict - 256 * (c.beat == 32), bo - 288 * (c.beat == 32)


def domain(name):
    """Derive the required clock independently of the sample process."""
    if name.startswith(("i_dtm_bscan", "o_dtm_bscan")):
        return "tck"
    if name.startswith(("i_instr_mem_", "i_nic_1g_phy_diag_")):
        return "prog"
    if name in (
        "i_nic_tx_clk_ok",
        "i_nic_rx_clk_ok",
        "i_nic_phy_status",
        "i_power_on_rst",
        "i_nic_1g_cdr_lock",
    ):
        return "free"
    if name.startswith(("i_nic_1g_rx_", "o_nic_1g_tx_", "i_nic_1g_clk_ok")):
        return "pcs"
    if name.startswith("o_nic_tx_raw_"):
        return "tx"
    if name.startswith("i_nic_rx_"):
        return "rx"
    return "sys"


def ports(c, f, text):
    """Match every selected ANSI data name to a single unconditional sample."""
    header = text.split(";", 1)[0]
    declarations = re.findall(
        r"(?m)^\s*(input|output)\s+(.+?)\s+(\w+)\s*,?\s*$", header.rsplit(")", 1)[0]
    )
    clocks = {"i_clk"}
    if c.h == 7:
        clocks.update(("i_free_clk", "i_dtm_bscan_tck", "i_nic_tx_clk", "i_nic_rx_clk"))
    if c.split:
        clocks.add("i_cpu_clk")
    if c.dual:
        clocks.add("i_pcs_clk")
    require(
        {n for d, t, n in declarations if n in CLOCKS and d == "input" and t == "logic"}
        == clocks,
        "clock ports",
    )
    samples = {}
    for edge, clk, block, statement in re.findall(
        r"always_ff\s*@\((pos|neg)edge (\w+)\)\s*(?:begin\b(.*?)\bend\b|([^;]+;))",
        text,
        re.S,
    ):
        for line in (block or statement).strip().splitlines():
            match = re.fullmatch(r"([io]_\w+)_q <= (\w+);", line.strip())
            if match:
                name, rhs = match.groups()
                require(
                    name not in samples
                    and rhs == name + ("_d" if name.startswith("o_") else ""),
                    name,
                )
                samples[name] = (CLOCKS[clk], edge)
    result = {}
    for direction, typ, name in declarations:
        if name in clocks:
            continue
        edge = "neg" if name.startswith("o_dtm_bscan_tdo_") else "pos"
        clock = domain(name)
        require(
            name not in result and samples.get(name) == (clock, edge),
            f"sample {name} {samples.get(name)}",
        )
        require(
            text.count(
                f'(* dont_touch = "true", shreg_extract = "no" *) {typ} {name}_q;'
            )
            == 1,
            name,
        )
        require(len(re.findall(rf"\b{name}_q <=", text)) == 1, name)
        if direction == "output":
            require(text.count(f"assign {name} = {name}_q;") == 1, name)
        result[name] = (direction, clock, edge, typ)
    require(samples.keys() == result.keys(), "sample set")
    require(
        tuple(sum(v[0] == d for v in result.values()) for d in ("input", "output"))
        == expected_counts(c, f)[:2],
        "port totals",
    )
    if c.h == 1:
        require(
            re.findall(r"\.o_instr_valid_next\((.*?)\)", text)
            == ["o_u_instr_valid_next_d", "o_c_instr_valid_next_d"],
            "next observation",
        )
    return result


def conditional(declaration, defines):
    """Keep a header's ifdef blocks only for the macros the view defines."""
    macros = {define.split("=", 1)[0] for define in defines}

    def keep(match):
        require("`" not in match[2], "nested header conditional")
        return match[2] if match[1] in macros else ""

    return re.sub(r"`ifdef\s+(\w+)(.*?)`endif", keep, declaration)


def associations(c, f, modules, text, defines):
    """Compare ordered direct associations against actual production declarations."""
    result = {}
    for module, params, inst, pins in re.findall(
        r"(?ms)^  (\w+) #\((.*?)\)\s+(\w+)\s*\((.*?)\);", text
    ):
        if module == "BUFGCE_DIV":
            require(
                inst == "prog_buf"
                and ".BUFGCE_DIVIDE(4)" in params
                and ".CE(1'b1), .CLR(1'b0)" in pins,
                inst,
            )
            continue
        declaration = conditional(modules[module][1], defines)
        want = re.findall(
            r"\b(?:input|output|inout)\b[^,;]*?\s([io]_\w+)\b", declaration
        )
        actual = re.findall(r"(?m)^\s*,?\s*\.(\w+)\(", pins)
        settings = re.findall(r"(?m)^\s*,?\s*\.(\w+)\(", params)
        require(
            want == actual, (module, len(want), len(actual), set(want) ^ set(actual))
        )
        require(
            len(settings) == len(set(settings))
            and all(re.search(r"\b" + s + r"\s*=", declaration) for s in settings),
            module,
        )
        require(inst not in result, inst)
        result[inst] = dict(
            module=module,
            parameters=settings,
            ports=actual,
            opens=re.findall(r"\.(\w+)\(\)", pins),
            bindings=digest((params + pins).encode()),
        )
    require(
        sum(len(v["ports"]) for v in result.values())
        == (0, 122, 203, 94, 90, 356, 100, 201, 219, 209)[c.h]
        + (2 if f.has_keys and c.h in (2, 5) else 0)
        + (1 if f.has_filter and c.h == 9 else 0)
        + (1 if f.has_reply_keys and c.h in (3, 5, 9) else 0)
        + (1 if f.has_vector_events and c.h == 6 else 0)
        + (1 if f.has_uncached_pbmt and c.h in (2, 5, 6) else 0)
        + (2 if f.has_uncached_pbmt and c.h == 9 else 0)
        + (1 if c.rvy == 2 and c.h in (1, 2, 5, 7, 8) else 0)
        + (3 if c.rvy == 2 and c.h == 6 else 0)
        + (1 if c.rvy == 2 and c.h == 8 else 0),
        "direct ports",
    )
    return result


def render(c, f, modules):
    """Derive sampler and association ledgers from the selected wrapper branch."""
    defines, params = c.flags(f)
    path = HERE / "templates" / (c.top + ".sv.in")
    template = path.read_text()
    require(template.count("@CLK_FREQ_HZ@") == int(c.h == 7), "clock placeholder")
    text = template.replace("@CLK_FREQ_HZ@", str(c.frequency))
    selected = preprocess(text, defines)
    return (
        text,
        ports(c, f, selected),
        associations(c, f, modules, selected, defines),
        defines,
        params,
    )


# Comments, strings and the text that lex() refuses, matched in one pass so that a
# quote in a comment opens no string and a comment mark in a string is only text.
# Refused are a quote that opens no complete string, as in macro quotes and strings
# in three quotes, a comment without an end, and a backslash that does not end its
# line, as in an escaped identifier.
LEXEME = re.compile(
    r"(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)"
    r'|(?P<string>"(?!"")(?:\\[\s\S]|[^"\\\n])*")'
    r'|(?P<other>\x60?"|/\*|\\(?!\n))'
)
# A comment like this makes synthesis skip the code that follows it.
SYNTHESIS_OFF = re.compile(
    r"(?:translate_|(?:synthesis|synopsys|pragma|xilinx)[\s_]+)off\b|^\W*off\W*$",
    re.I,
)
# A conditional or macro directive. The identifier is whole: endif$x is a use
# of another macro.
DIRECTIVE = re.compile(
    r"\x60(ifdef|ifndef|elsif|define|undef|undefineall|else|endif)(?![A-Za-z0-9_$])"
)
# The macro a directive names: a simple identifier on the same line, ended by
# blank space, by a definition's arguments or by the end of the text.
MACRO_NAME = re.compile(r"[ \t]+([A-Za-z_][A-Za-z0-9_$]*)(?![^\s(])", re.ASCII)
# The rest of a line with nothing on it.
BLANK = re.compile(r"[ \t\r\f\v]*$", re.M)
# What follows a macro's name in its definition: formal arguments, which may span
# lines, then the rest of the line and any continued lines.
DEFINITION = re.compile(r"(?:\([^()]*\)|(?!\())(?:[^\n\\]|\\\n)*")


def unread(text, start):
    """Say which text cannot be read: the rest of its line from start."""
    end = text.find("\n", start)
    return f"unsupported {text[start : len(text) if end < 0 else end].rstrip()}"


def lex(text):
    """Copy a source without its comments, and again for the directive search.

    The first copy has a space for each comment, or a newline for one that spans
    lines. The second matches it position for position, with strings overwritten.
    A definition runs past a comment that spans lines and past a // comment that
    ends in a backslash, so the second has a space for the one and a backslash for
    the other.
    """
    code, masked, end = [], [], 0
    for found in LEXEME.finditer(text):
        kind, lexeme = found.lastgroup, found[0]
        require(
            kind != "other"
            and not (kind == "comment" and SYNTHESIS_OFF.search(lexeme)),
            unread(text, found.start()),
        )
        plain = text[end : found.start()]
        end = found.end()
        if kind == "comment":
            code += plain, "\n" if "\n" in lexeme else " "
            masked += plain, "\\" if lexeme.endswith("\\") else " "
        else:
            code += plain, lexeme
            masked += plain, "#" * len(lexeme)
    return "".join(code) + text[end:], "".join(masked) + text[end:]


def directive(code, masked, found):
    """Return the macro a directive names, if it takes one, and where it ends.

    found is a match in the masked copy that lex() made. A name read short could
    select another branch, so it must be a whole simple identifier. Only a
    definition's arguments and body may follow on the line, without a directive,
    which would take effect where the macro is used.
    """
    command, end, name = found[1], found.end(), None
    refusal = unread(code, found.start())
    require(command != "undefineall", refusal)
    if command not in ("else", "endif"):
        operand = MACRO_NAME.match(code, end)
        require(operand, refusal)
        name, end = operand[1], operand.end()
    if command == "define":
        definition = DEFINITION.match(masked, end)
        require(definition and not DIRECTIVE.search(definition[0]), refusal)
        return name, definition.end()
    require(BLANK.match(code, end), refusal)
    return name, end


def synthesis_view(text, defines, hidden=()):
    """Keep what synthesis reads of a source, without its comments.

    SYNTHESIS, the view's defines and the source's own defines select the
    branches. Headers are not read, so a conditional on a name in hidden, the
    macros that headers define or undefine, is refused. So are text that lex() or
    directive() cannot read and an else or elsif after a conditional's else.
    """
    code, masked = lex(text)
    macros = {"SYNTHESIS", *(item.split("=", 1)[0] for item in defines)}
    # A frame per open conditional: whether the text around it is read, whether
    # one of its arms has been taken and whether its else has been seen.
    output, frames, position, live = [], [], 0, True
    for found in DIRECTIVE.finditer(masked):
        if live:
            output.append(code[position : found.start()])
        output.append(" ")
        command = found[1]
        name, position = directive(code, masked, found)
        if command in ("define", "undef"):
            if live:
                (macros.add if command == "define" else macros.discard)(name)
            continue
        if command in ("ifdef", "ifndef", "elsif"):
            require(name not in hidden, f"unsupported `{command} {name}")
        if command in ("ifdef", "ifndef"):
            frames.append([live, (name in macros) == (command == "ifdef"), False])
            live = live and frames[-1][1]
            continue
        require(frames, f"unmatched {command}")
        outer, taken, else_seen = frames[-1]
        if command == "endif":
            frames.pop()
            live = outer
        else:
            require(not else_seen, f"{command} after else")
            chosen = not taken and (command == "else" or name in macros)
            frames[-1] = [outer, taken or chosen, command == "else"]
            live = outer and chosen
    require(not frames, "unterminated conditional")
    output.append(code[position:])
    return "".join(output)


def opaque(code):
    """Spell each string by the digest of its text.

    The wiring checks then read nothing in one as code, and equal ones stay
    equal.
    """
    return LEXEME.sub(
        lambda m: (
            f'"{digest(m[0].encode())[:16]}"' if m.lastgroup == "string" else m[0]
        ),
        code,
    )


def statements(text):
    """Split comment-free SystemVerilog at semicolons, ignoring layout."""
    return [s for s in ("".join(part.split()) for part in text.split(";")) if s]


def connections(text, name):
    """Map one instance's parameters and ports to their connected expressions.

    The text holds no conditionals: they are selected before this.
    """
    found = list(re.finditer(rf"\)\s*{name}\s*\(", text))
    require(len(found) == 1, f"instance {name}")
    depth, opening = 0, found[0].start()
    while True:
        depth += (text[opening] == ")") - (text[opening] == "(")
        if not depth:
            break
        opening -= 1
    result = {}
    for kind, first in (("parameter", opening + 1), ("port", found[0].end())):
        depth, item, position = 1, "", first
        while depth:
            char = text[position]
            depth += (char == "(") - (char == ")")
            position += 1
            if depth and not (char == "," and depth == 1):
                item += char
                continue
            match = re.fullmatch(r"\s*\.(\w+)\s*(?:\((.*)\))?\s*", item, re.S)
            require(match, f"connection {name} {item}")
            require((kind, match[1]) not in result, f"repeated {name} {match[1]}")
            expr = match[1] if match[2] is None else match[2]
            result[kind, match[1]] = "".join(expr.split())
            item = ""
    return result


def renamed(text):
    """Spell hart signals the way the fetch view's boundary names them."""
    for old, new in HART_SLICES:
        text = text.replace(old, new)
    return re.sub(r"\b\w+\b", lambda m: HART_NAMES.get(m[0], m[0]), text)


def glue(root, c, text, defines):
    """Require a focused view's copy of the source wiring and parameters.

    The focused views reproduce wiring that has no module of its own, and give
    the modules they instantiate the values the sources forward. A change to
    either must be carried into the template before the view stages. Only the
    statements, parameters and connections listed here are compared, in the
    branches of the sources' conditionals that the view's defines select.
    Nothing in a comment or a string counts as one of them.
    """
    if c.h not in FOCUSED:
        return
    header_macros = set()
    for path in (root / "hw/rtl").rglob("*.svh"):
        code, masked = lex(path.read_text())
        header_macros.update(
            directive(code, masked, found)[0]
            for found in DIRECTIVE.finditer(masked)
            if found[1] in ("define", "undef", "undefineall")
        )
    sources = {
        name: opaque(
            synthesis_view(local(root, name).read_text(), defines, header_macros)
        )
        for name in (HART, CPU, FROST, PLATFORM, CPU_TOP, HART_CACHE)
    }
    packed = {name: "".join(body.split()) for name, body in sources.items()}

    def match(condition, what):
        require(condition, f"{what} differs from its source; update {c.top}.sv.in")

    for name, statement in WIRING[c.h]:
        match("".join(statement.split()) in packed[name], statement)
    for table, complete in ((FORWARDED, False), (COPIED, True)):
        for name, instance, expected in table[c.h]:
            given = {
                key: value
                for (kind, key), value in connections(sources[name], instance).items()
                if kind == "parameter"
            }
            for key, value in expected.items():
                match(given.get(key) == value, f"{instance} parameter {key}")
            if complete:
                match(given.keys() == expected.keys(), f"{instance} parameter list")
    if c.h != 8:
        return
    hart, view = renamed(sources[HART]), opaque(lex(text)[0])
    first, last = HART_BLOCK
    blocks = []
    for body in (hart, view):
        start = body.find(first)
        end = body.find(last, start)
        match(start >= 0 and end >= 0, "hart fetch block")
        blocks.append(statements(body[start : end + len(last)]))
    match(blocks[0] == blocks[1], "hart fetch block")
    for target in HART_ASSIGNS:
        pattern = rf"\bassign\s+{re.escape(target)}\s*=[^;]*;"
        found = [re.findall(pattern, body) for body in (hart, view)]
        if target == "fetch_pa0_is_cached" and "FROST_RVY=1" in defines:
            match(len(found[0]) == len(found[1]) == 0, target)
            continue
        match(
            len(found[0]) == len(found[1]) == 1
            and statements(found[0][0]) == statements(found[1][0]),
            target,
        )
    for name in ("uncached_fetch", "cached_fetch"):
        match(connections(hart, name) == connections(view, name), name)
    cpu = connections(hart, "cpu_inst")
    inner = connections(sources[CPU], "if_stage_inst")
    for (kind, port), expr in connections(view, "if_stage_inst").items():
        if kind == "port" and expr not in ("", port + "_q", port + "_d"):
            match(
                cpu.get((kind, port)) == expr and inner.get((kind, port)) == port,
                f"if_stage port {port}",
            )


def stage(root, out, c, f, modules):
    """Stage ordered immutable inputs and record the exact external edit ledger."""
    src, inc, files = filelist(root, c.h)
    text, banks, instances, defines, params = render(c, f, modules)
    glue(root, c, preprocess(text, defines), defines)
    edits = {}
    for name, before in files.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        after = c.edit(path.name, before)
        if before != after:
            edits[name] = dict(
                before=digest(before.encode()),
                after=digest(after.encode()),
                diff="".join(
                    difflib.unified_diff(
                        before.splitlines(True), after.splitlines(True), name, name
                    )
                ),
            )
        require(not path.exists(), name)
        path.write_text(after)
    expected = {
        file
        for file, requested in (
            ("if_stage.sv", c.keys is not None and c.h != 1),
            ("vec_unit.sv", c.any_free is not None),
            ("riscv_pkg.sv", c.pairing == 0),
            ("coherent_hart_cache.sv", c.overlap == 0 and c.h != 9),
        )
        if requested
    }
    require({Path(p).name for p in edits} == expected, "unapplied staged edit")
    wrapper = f"rtl/{c.top}.sv"
    (out / "rtl").mkdir()
    (out / wrapper).write_text(text)
    return dict(
        sources=src + [wrapper],
        incdirs=inc,
        defines=defines,
        generics=[f"{k}={v}" for k, v in params.items()],
        ports=[f"{d} {name} {clk} {e}" for name, (d, clk, e, _) in banks.items()],
        instances=instances,
        edits=edits,
        counts=list(expected_counts(c, f)),
        wrapper=digest(text.encode()),
    )


def owner_checks(c, f, plan):
    """Make lint-only constant checks bound in the actual consuming modules."""
    eff = c.effective(f)
    checks = {c.top: {"riscv_pkg::ImemSidebandWidth": eff["sideband"]}}
    for d, total in zip(("input", "output"), plan["counts"][2:], strict=True):
        names = [row.split()[1] for row in plan["ports"] if row.startswith(d + " ")]
        checks[c.top]["+".join(f"$bits({n})" for n in names)] = total
    if f.has_pairing:
        checks[c.top]["riscv_pkg::PairBranchFallthrough"] = int(c.pairing != 0)
    if c.rvy is not None:
        checks[c.top]["riscv_pkg::RVY"] = int(c.rvy == 2)
        if f.has_rvy_hybrid:
            checks[c.top]["riscv_pkg::RvyHybridDefined"] = int(c.rvy == 2)
    if c.h not in (6, 9) and f.has_keys:
        checks["immu"] = dict(
            FETCH_PAGE_KEYS=eff["keys"], TwoKeys=int(eff["keys"] == 2)
        )
    if c.h not in (1, *FOCUSED):
        checks["vec_unit"] = dict(VLEN=c.width, CACHED_TIER_EN=c.cached_tier)
        if f.has_zvvm:
            tile, integer, bf16 = (
                eff[k] for k in ("zvvm_tile", "zvvm_int", "zvvm_bf16")
            )
            checks["vec_head_mmu"] = {"ZvvmEnabled[0]": tile}
            for owner in ("vec_unit", "vec_engine"):
                checks.setdefault(owner, {}).update(
                    ZvvmEnabled=tile | (integer << 1) | (bf16 << 2),
                    ZvvmComputeEnabled=integer | bf16,
                )
            if c.h != 6:
                checks["csr_file"] = {
                    "riscv_pkg::zvvm_state_enabled(VECTOR, VLEN)": eff["zvvm_state"]
                }
        if f.has_vector:
            checks["vec_vmu"] = dict(ANY_FREE=eff["any_free"])
    # A requested option must take effect in the executor, not just set a macro.
    executor = dict(Rolling=c.rolling, Pair=c.dot_pair, Bf16Rolling=c.bf16_rolling)
    if c.bf16 is not None:
        executor["riscv_pkg::Bf16ConfigValid"] = 1
        executor["riscv_pkg::VectorZvfbfmin"] = int(c.bf16 > 0)
        executor["riscv_pkg::Bf16Mac"] = int(c.bf16 == 2)
    executor = {name: value for name, value in executor.items() if value is not None}
    if executor:
        checks["vec_fp_exec"] = executor
    if c.h in (1, 3, 4, 7, 8):
        checks["fetch_provider"] = {
            "LINE_BYTES == (CACHED_PROVIDER ? 32 : "
            + ("8" if c.strict else "32")
            + ")": 1,
            "ENABLE_RESPONSE_ERRORS": 1,
            "LINE_ID_BITS == (CACHED_PROVIDER ? 4 : 1)": 1,
        }
    if c.h in (3, 4, 7):
        checks["frost_hart"] = dict(
            NormalFetchBytes=8 if c.strict else 32, L1D_NUM_MSHR=c.misses
        )
    if c.h in (3, 4, 7, 9):
        cache = checks["coherence_l1d"] = dict(MISSES=c.misses, Multi=int(c.misses > 1))
        if f.has_overlap:
            cache.update(
                WRITE_OVERLAP=eff["overlap"],
                Overlap=int(c.misses > 1 and eff["overlap"]),
            )
        if f.has_filter:
            cache.update(
                PROBE_FILTER=eff["probe"],
                ProbeFilter=int(eff["probe"] > 0),
                ProbeFilterActive=int(eff["probe"] == 2),
            )
    if c.h in (4, 5, 7):
        agent = checks["coherence_prefetch_agent"] = dict(MAX_INFLIGHT=3, IF_INFLIGHT=1)
        if f.has_vector:
            agent.update(
                VECTOR_INFLIGHT=eff["fill"],
                VECTOR_CROSS_PAGE=eff["cross"],
                VECTOR_INTERVAL=15,
                RETURN_WINDOW=8,
            )
    if c.h in (4, 7):
        checks["cpu_top"] = dict(
            RESET_LEAVES=1,
            RESET_NEXT=1,
            RESET_ASYNC=0,
            NORMAL_MEMORY_WRITER=int(c.dual),
        )
    if c.h == 7:
        checks[c.top]["SeparateCpu"] = int(c.split)
        checks["platform_top"] = dict(
            CLK_FREQ_HZ=c.frequency,
            ASYNC_CPU_CLOCK=int(c.split),
            POWER_ON_RESET_ENABLE=int(c.por),
            ENABLE_1G_ETH=int(c.dual),
        )
        checks["soc_top"] = dict(CLK_FREQ_HZ=c.frequency)
        checks["nic_engine"] = dict(TICK_DEFAULT=c.frequency // 1000000)
        checks["BUFGCE_DIV"] = dict(BUFGCE_DIVIDE=4)
    return checks


def probe_source(checks):
    """Use Slang elaboration to check values without introducing native probes."""
    result = []
    for i, (owner, settings) in enumerate(checks.items()):
        for j, (expr, want) in enumerate(settings.items()):
            name = f"ooc_check_{i}_{j}"
            field = expr if len(expr) < 64 else f"packed_total_{j}"
            result.extend(
                [
                    f"module {name} #(parameter int ACTUAL=0) ();",
                    f'  if (ACTUAL !== {want}) $error("EFFECTIVE_OWNER_MISMATCH {owner}.{field} requested {want}, effective %0d", ACTUAL);',
                    "endmodule",
                    f"bind {owner} {name} #(.ACTUAL({expr})) u_{name} ();",
                ]
            )
    if "immu" in checks:
        # Resolve the branch and saved fields through the actual bound owner.
        # An absent or renamed active branch must fail elaboration too.
        result.append("""
module ooc_window_owner #(parameter bit ENABLE = 0) ();
  if (ENABLE) begin
    wire state_used = ^{immu.gen_saved_window.reusable_q, immu.saved_q.vpn,
                        immu.saved_q.ppn0, immu.saved_q.ppn1,
                        immu.saved_valid_q, immu.saved_mru_q};
  end
endmodule
bind immu ooc_window_owner #(.ENABLE(TwoKeys)) u_ooc_window_owner ();
""")
    return "\n".join(result) + "\n"


STEMS = dict(
    cold=28,
    frontend_hot=4,
    compressed=4,
    sideband=80,
    is_compressed_lo=1,
    is_compressed_hi=1,
    even_local_pair_valid=1,
    pairable_native_lo=1,
    pairable_compressed_hi=1,
    pairable_native_hi=1,
    slot2_start_valid_lo=1,
)


def memory(path, width, limit):
    """Check addresses, row widths, zero high padding and overlap."""
    cursor = 0
    words = {}
    for word in bare(path.read_text()).split():
        if word.startswith("@"):
            require(re.fullmatch(r"@[0-9a-fA-F]{1,8}", word), path)
            cursor = int(word[1:], 16)
            require(cursor < limit, path)
            continue
        require(
            re.fullmatch(r"[0-9a-fA-F]+", word)
            and len(word) == (width + 3) // 4
            and int(word, 16) < 1 << width,
            f"width {path}",
        )
        require(cursor < limit and cursor not in words, f"address {path}")
        words[cursor] = int(word, 16)
        cursor += 1
    require(words, path)
    return words


def verify_program(elf, image):
    """Reproduce the low memory words from the pinned little-endian RISC-V ELF."""
    raw = elf.read_bytes()
    require(
        raw[:6] == b"\x7fELF\x02\x01" and raw[18:20] == b"\xf3\x00",
        "ELF class, endian or target",
    )
    tool = os.environ.get("RISCV_PREFIX", "riscv64-linux-") + "objcopy"
    with tempfile.TemporaryDirectory(prefix="ooc-elf-") as folder:
        path = Path(folder) / "words"
        subprocess.run(
            [
                tool,
                "-O",
                "verilog",
                "--verilog-data-width",
                "4",
                "-R",
                ".comment",
                "-R",
                ".note.gnu.build-id",
                elf,
                path,
            ],
            check=True,
        )
        words = memory(path, 32, 1 << 30)
    # DDR sections begin at byte address 0x80000000. No other overflow
    # may be silently clipped from the low memory image.
    low = {i: v for i, v in words.items() if i < 0x80000000 // 4}
    require(low == memory(image, 32, 65536), "ELF program mismatch")
    return digest(raw)


def images(root, folder, out, width):
    """Reconstruct every parity row with the receiver's own generation recipe."""
    require(folder is not None, "--mem required for h7")
    folder = folder.resolve()
    words = memory(local(folder, "sw.mem"), 32, 65536)
    doubles = memory(local(folder, "sw64.mem"), 64, 32768)
    packed = {}
    for addr, word in words.items():
        index = addr // 2
        packed[index] = packed.get(index, 0) | (word << (32 * (addr % 2)))
    require(packed == doubles, "memory byte order")
    names = ["sw.mem", "sw64.mem"]
    with tempfile.TemporaryDirectory(prefix="ooc-images-") as temp:
        generator = local(root, "sw/common/generate_imem_predecode_init.py")
        cmd = [
            sys.executable,
            "-B",
            str(generator),
            str(folder / "sw.mem"),
            "--depth-words",
            "32768",
            "--image-words",
            "65536",
        ]
        for stem in STEMS:
            for parity in ("even", "odd"):
                name = f"sw_imem_{parity}_{stem}.mem"
                names.append(name)
                cmd.extend(
                    [f"--{parity}-{stem.replace('_', '-')}", str(Path(temp) / name)]
                )
                memory(
                    local(folder, name),
                    width if stem == "sideband" else STEMS[stem],
                    16384,
                )
        subprocess.run(cmd, check=True, cwd=temp)
        for name in names[2:]:
            require(
                (Path(temp) / name).read_bytes() == (folder / name).read_bytes(),
                f"image reconstruction {name}",
            )
    for name in names:
        shutil.copyfile(local(folder, name), out / name)
    return names


def identity(root, revision):
    """Bind the clean source tree and ordered parents to an explicit full object ID."""
    require(re.fullmatch("[0-9a-f]{40}", revision or ""), "full revision")

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(root), *args], text=True
        ).strip()

    require(git("rev-parse", "HEAD") == revision, "HEAD differs")
    require(
        not git(
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            "hw",
            "fpga/build",
            "sw/common",
            "tests/slang",
            "tests/slang_frontend.py",
        ),
        "dirty inputs",
    )
    return dict(
        revision=revision,
        tree=git("rev-parse", "HEAD^{tree}"),
        parents=git("show", "-s", "--format=%P", revision).split(),
    )


def hashes(root, paths):
    """Bind exact bytes, never a path alias or a timestamp."""
    return {name: digest(local(root, name).read_bytes()) for name in sorted(paths)}


def lines(values):
    """Encode ordered scalars with one LF per record, including the final one."""
    return "".join(
        str(int(v) if isinstance(v, bool) else v) + "\n" for v in values
    ).encode()


def projections(case, action):
    """Regenerate all Tcl data from the approved typed input."""
    c = Case(**case["shape"])
    f = Features(**case["capabilities"])
    eff = c.effective(f)
    defines, params = c.flags(f)
    plan = case["plan"]
    require(
        {**case["build"], "threads": BUILD["threads"]} == BUILD
        and type(case["build"].get("threads")) is int
        and case["build"]["threads"] in THREADS
        and case["format"] == 2
        and case["top"] == c.top
        and case["effective"] == eff
        and case["period"] == PERIOD[c.div],
        "case projection",
    )
    # Earlier sealed stages can lack these fields. The alias is used for the
    # count check and the native runner consumes the existing scalar fields.
    later = dict.fromkeys((*ALL_OPTIONS, "rvy"))
    later.update(
        has_rolling=False,
        has_dot_pair=False,
        has_bf16=False,
        has_ddr31_alias=False,
        has_zvvm=False,
        has_rvy=False,
        has_rvy_hybrid=False,
        has_reply_keys=False,
    )
    require(
        asdict(c) | asdict(f) == later | case["shape"] | case["capabilities"],
        "missing fields",
    )
    require(
        plan["defines"] == defines
        and plan["generics"] == [f"{k}={v}" for k, v in params.items()],
        "flags",
    )
    require(
        plan["counts"] == list(expected_counts(c, f))
        and plan["sources"][-1] == f"rtl/{c.top}.sv",
        "shell projection",
    )
    require(action in ("discover", "verify"), "action")
    settings = [2, c.h, c.top, c.split, c.dual, c.por, c.div, f.has_reset_hold]
    values = {
        **asdict(c),
        **asdict(f),
        **{"effective_" + k: v for k, v in eff.items()},
        "period": PERIOD[c.div],
    }
    # Record has_deep_ras only when set, so the scalars of a format-2 stage
    # sealed before it existed do not change.
    if not f.has_deep_ras:
        del values["has_deep_ras"]
    # The default thread count records no line, so a stage sealed before plans
    # could choose one still revalidates. flow.tcl uses 2 without it.
    if case["build"]["threads"] != BUILD["threads"]:
        values["threads"] = case["build"]["threads"]
    # Record these two capabilities only when present, so format-2 stages
    # sealed before they existed still revalidate byte for byte.
    for name in ("has_vector_events", "has_uncached_pbmt"):
        if not values[name]:
            del values[name]
    # For the same reason, name a vector or RVY option only when requested.
    for name in later:
        if name not in (*ALL_OPTIONS, "rvy") or values[name] is None:
            del values[name]
    scalars = [
        f"{k} {int(v) if type(v) is bool else 'default' if v is None else v}"
        for k, v in values.items()
    ]
    return dict(
        settings=settings,
        action=[action],
        variant=scalars,
        **{
            k: plan[k]
            for k in ("ports", "defines", "generics", "incdirs", "sources", "images")
        },
    )


def freeze(out, case, action, extra=(), discovery=None):
    """Write an immutable plan and print the digest for independent approval."""
    (out / "variant.json").write_bytes(canonical(case))
    for name, values in projections(normalized_case(case, out), action).items():
        (out / name).write_bytes(lines(values))
    names = [str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()]
    manifest = dict(
        format=2,
        action=action,
        case=digest(canonical(case)),
        files=hashes(out, names),
        discovery=discovery,
        map_id=digest(canonical(hashes(out, extra))) if extra else None,
    )
    data = canonical(manifest)
    (out / "manifest.json").write_bytes(data)
    return digest(data)


def fresh(path, root):
    """Keep all generated inputs and vendor artifacts outside source trees."""
    out = path.absolute()
    require(
        path.is_absolute()
        and out.resolve() == out
        and not out.is_relative_to(root)
        and not out.is_relative_to(HERE.parents[1]),
        "external absolute output",
    )
    out.mkdir(parents=True, exist_ok=False)
    return out


def plan(args, root, c, f, modules):
    """Prepare a discovery invocation without running any vendor commands."""
    receiver = identity(root, args.revision)
    for value in (args.role, args.side, args.comparison):
        require(
            re.fullmatch(r"[\w-]+", value or "", re.ASCII),
            "role, side and comparison required",
        )
    require(f"h{c.h}-div{c.div}" in args.out.name, "include hN-divD in output name")
    threads = BUILD["threads"] if args.threads is None else args.threads
    require(threads in THREADS, "threads")
    out = fresh(args.out, root)
    plan = stage(root, out, c, f, modules)
    plan["images"] = (
        images(root, args.mem, out, 86 if f.has_pairing else 80) if c.h == 7 else []
    )
    if c.h == 7:
        shutil.copyfile(local(args.mem.resolve(), "sw.elf"), out / "sw.elf")
        plan["elf"] = verify_program(out / "sw.elf", out / "sw.mem")
        plan["image_hashes"] = hashes(out, plan["images"])
    for path in HERE.glob("*.tcl"):
        shutil.copyfile(path, out / path.name)
    shutil.copyfile(
        local(root, "fpga/build/timing_checks.tcl"), out / "timing_checks.tcl"
    )
    shutil.copyfile(args.lock, out / "interfaces.lock")
    for path in HERE.glob("*.py"):
        target = out / "fpga/ooc" / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    scripts = [
        str(p.relative_to(HERE))
        for pattern in ("*.py", "*.tcl", "templates/*.in", "lint/*.in", "schema/*.json")
        for p in HERE.glob(pattern)
    ]
    receiver["inputs"] = hashes(
        root,
        set(filelist(root, 7)[2])
        | {
            "fpga/build/timing_checks.tcl",
            "sw/common/generate_imem_predecode_init.py",
            "tests/slang_frontend.py",
            "tests/slang/xilinx_primitives.sv",
        },
    )
    for path in HERE.glob("schema/*.json"):
        (out / "fpga/ooc/schema").mkdir(exist_ok=True)
        shutil.copyfile(path, out / "fpga/ooc/schema" / path.name)
    case = dict(
        format=2,
        top=c.top,
        shape=asdict(c),
        capabilities=asdict(f),
        effective=c.effective(f),
        period=PERIOD[c.div],
        receiver=receiver,
        role=args.role,
        side=args.side,
        comparison=args.comparison,
        build={**BUILD, "threads": threads},
        plan=plan,
        harness=digest(canonical(hashes(HERE, scripts))),
        lock=digest(args.lock.read_bytes()),
    )
    case["id"] = f"h{c.h}-div{c.div}-" + digest(canonical(case))
    validate_schema("case", case)
    print(out, freeze(out, case, "discover"))


def inventory(out, approval, *, before=False):
    """Re-hash all inputs and reconstruct projections before entering the tool."""
    data = local(out, "manifest.json").read_bytes()
    require(digest(data) == approval, "approval digest")
    manifest = read_json(out / "manifest.json")
    require(
        manifest["format"] == 2 and hashes(out, manifest["files"]) == manifest["files"],
        "changed input",
    )
    case = read_json(out / "variant.json")
    require(digest(canonical(case)) == manifest["case"], "case hash")
    # The hashes and the case ID cover the record as written. The schema,
    # projection and port checks read the copy.
    current = normalized_case(case, out)
    validate_schema("case", current)
    require(
        case["id"]
        == f"h{case['shape']['h']}-div{case['shape']['div']}-"
        + digest(canonical({k: v for k, v in case.items() if k != "id"})),
        "case id",
    )
    require(
        digest(local(out, "interfaces.lock").read_bytes()) == case["lock"],
        "interface lock",
    )
    plan = case["plan"]
    if case["shape"]["h"] == 7:
        require(
            manifest["files"]["sw.elf"] == plan["elf"]
            and len(plan["images"]) == len(set(plan["images"])) == 24
            and hashes(out, plan["images"]) == plan["image_hashes"],
            "image hashes",
        )
    else:
        require(not plan["images"], "unexpected image")
    for name in plan["sources"][:-1]:
        source = case["receiver"]["inputs"][name]
        edit = plan["edits"].get(name)
        if edit:
            require(edit["before"] == source and edit["diff"], name)
            source = edit["after"]
        require(manifest["files"][name] == source, f"source projection {name}")
    verify = manifest["action"] == "verify"
    require(
        verify == (manifest["discovery"] is not None)
        and verify == (manifest["map_id"] is not None),
        "review binding",
    )
    if verify:
        maps = [path for path in manifest["files"] if path.startswith("maps/")]
        require(
            maps and digest(canonical(hashes(out, maps))) == manifest["map_id"],
            "map digest",
        )
    for name, values in projections(current, manifest["action"]).items():
        require(local(out, name).read_bytes() == lines(values), f"projection {name}")
    wrapper = local(out, case["plan"]["sources"][-1])
    require(digest(wrapper.read_bytes()) == case["plan"]["wrapper"], "wrapper")
    c = Case(**case["shape"])
    banks = ports(
        c,
        Features(**current["capabilities"]),
        preprocess(wrapper.read_text(), case["plan"]["defines"]),
    )
    require(
        case["plan"]["ports"]
        == [f"{d} {k} {clk} {e}" for k, (d, clk, e, _) in banks.items()],
        "port projection",
    )
    if before:
        for marker in (
            "DISCOVERED",
            "COMPLETE",
            "receipts.json",
            "synth",
            "mapped",
            "reopened",
            "STARTED",
        ):
            require(not (out / marker).exists(), f"stale output {marker}")
    return case, manifest


def calibration(args, root):
    """Stage a byte-checked archived driver with one analysis hook at the end."""
    driver = args.driver.read_bytes()
    wrapper = args.wrapper.read_bytes()
    require(
        digest(driver)
        == "224c0ce0a6075d69d5aae50cf5d012a37eae0cddc417846a98d476cdacbfed1f",
        "archived driver",
    )
    require(
        digest(wrapper)
        == "8ccafd0c4d653b06c542f1737c516712e6b266731b6d537d0b311b0505187c76",
        "archived wrapper",
    )
    require(
        driver.count(b"close_project") == 1 and driver.endswith(b"close_project\n"),
        "driver close",
    )
    require(args.role in ("negative", "parent", "corrected"), "calibration role")
    require(re.fullmatch(r"[0-9a-f]{40}", args.revision or ""), "full revision")
    out = fresh(args.out, root)
    (out / "src").mkdir()
    for path in NARROW:
        data = subprocess.check_output(
            ["git", "-C", root, "show", args.revision + ":" + path]
        )
        (out / "src" / Path(path).name).write_bytes(data)
    pins = {
        "parent": "a50acea98956ee5e63c026fe66ee8b320656e607971ac406331c828ec4c54480",
        "negative": "f9c60632e0fb5b10cb35553d3c4d5362fedb9b6edd72157210a8a9d8098d7bcc",
        "corrected": "e63eae055a762204f562e453f5a6ad2083ff48c23f60b71389135a964ef0bfbb",
    }
    sources = {
        name: digest((out / "src" / Path(name).name).read_bytes()) for name in NARROW
    }
    require(digest(canonical(sources)) == pins[args.role], "calibration source pin")
    negative = args.role == "negative"
    keys = int(args.role != "parent")
    require(
        (b"FETCH_PAGE_KEYS" in (out / "src/immu.sv").read_bytes()) == bool(keys),
        "calibration capability",
    )
    hook = b""
    if negative:
        hook = b"source calibration.tcl\nhistorical_fetch\n"
    (out / "flow.tcl").write_bytes(
        driver.removesuffix(b"close_project\n") + hook + b"close_project\n"
    )
    (out / "immu_provider_ooc.sv").write_bytes(wrapper)
    shutil.copyfile(HERE / "calibration.tcl", out / "calibration.tcl")
    record = dict(
        revision=args.revision,
        role=args.role,
        original=digest(driver),
        hook=digest(hook),
        invocation=["src", "immu_provider_ooc.sv", str(keys), "result"],
        files=hashes(
            out, [str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()]
        ),
    )
    (out / "calibration.json").write_bytes(canonical(record))
    print(out, digest(canonical(record)))


def validate_schema(kind, data):
    """Check the restricted schema vocabulary used in the native Python environment."""
    types = {
        "string": str,
        "object": dict,
        "array": list,
        "boolean": bool,
        "null": type(None),
    }

    def visit(schema, value, field):
        require(
            schema.keys()
            <= {
                "$schema",
                "type",
                "properties",
                "required",
                "additionalProperties",
                "const",
                "minProperties",
                "minLength",
                "pattern",
                "enum",
                "items",
                "anyOf",
            },
            field,
        )
        if "anyOf" in schema:
            for choice in schema["anyOf"]:
                if types[choice["type"]] is type(value):
                    visit(choice, value, field)
                    return
            raise ValueError(field)
        if "type" in schema:
            require(type(value) is types[schema["type"]], field)
        if "const" in schema:
            require(canonical(value) == canonical(schema["const"]), field)
        if "enum" in schema:
            require(
                any(canonical(value) == canonical(v) for v in schema["enum"]), field
            )
        if "pattern" in schema:
            require(re.fullmatch(schema["pattern"], value), field)
        if "items" in schema:
            for item in value:
                visit(schema["items"], item, field)
        if "properties" in schema:
            children = schema["properties"]
            require(
                set(schema["required"]) <= value.keys() <= children.keys()
                and not schema["additionalProperties"],
                field,
            )
            for name in value:
                visit(children[name], value[name], field + "." + name)
        if "minProperties" in schema or "minLength" in schema:
            require(
                len(value) >= schema.get("minProperties", schema.get("minLength")),
                field,
            )

    visit(read_json(HERE / "schema" / (kind + ".json")), data, kind)
