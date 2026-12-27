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

"""Physical memory attribute boundaries for vector accesses to low BRAM.

A vector run that leaves low BRAM must stop at the first element outside it,
and every element accessed through a Svpbmt NC or IO page must reach the bus as
its own Device transfer. Needs a VECTOR=1 build with CACHE_NORMAL_MEMORY=1.
"""

from typing import Any

import cocotb
from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import (
    BRAM_END,
    System,
    addi,
    csr,
    store,
    trap_program,
)
from cocotb_tests.integration.test_cpu_top_pma_boundaries import (
    CAUSE_WRITE,
    DATA_PA,
    DEVICE,
    EPC_WRITE,
    FALL_THROUGH,
    TVAL_WRITE,
    _put,
    _put64,
    _run_until,
    check_device,
    data_transfers,
    map_low_bram,
)

VS_DIRTY = [addi(5, 0, 0x600), csr(0, 5, 0x300, 2)]  # set mstatus.VS
VSET_E32_M1_4 = 0xC1027057  # vsetivli zero,4,e32,m1,tu,mu
VSET_E64_M2_4 = 0xC1927057  # vsetivli zero,4,e64,m2,tu,mu
VSET_E64_M1_1 = 0xC180F057  # vsetivli zero,1,e64,m1,tu,mu
VMV_V8_5 = 0x5E02B457  # vmv.v.i v8, 5
VLE32 = 0x02026407  # vle32.v v8, (x4)
VSE32 = 0x02026427  # vse32.v v8, (x4)
VLE64 = 0x02027407  # vle64.v v8, (x4)
VSE64 = 0x02027427  # vse64.v v8, (x4)
VMV_X6_V8 = 0x42802357  # vmv.x.s x6, v8
VSLIDEDOWN_V10 = 0x3E80B557  # vslidedown.vi v10, v8, 1
VMV_X7_V10 = 0x42A023D7  # vmv.x.s x7, v10
VSTART = 0x008


async def _vector_pbmt_access(dut: Any, pbmt: int, write: bool) -> list:
    """Run one four-element e32 access of DATA_PA and return its transfers."""
    system = System(dut)
    data = bytes(range(0xA0, 0xC0))
    _put(system, DATA_PA, data)
    body = map_low_bram(system, pbmt) + VS_DIRTY + [VSET_E32_M1_4]
    if write:
        body += [VMV_V8_5, VSE32]
    else:
        body += [VLE32, VMV_X6_V8]
        for element in range(1, 4):
            # Each slide reads a distinct v8 element. Extract it into x7..x9.
            body += [
                VSLIDEDOWN_V10 + ((element - 1) << 15),
                VMV_X7_V10 + ((element - 1) << 7),
            ]
    body += [
        0x0FF0000F,  # fence iorw,iorw
        csr(0, 0, 0x300),  # leave MPRV before the MMIO report
    ]
    if not write:
        body += [store(6 + i, 1, 0x50 + 8 * i, 3) for i in range(4)]
    body.append(store(0, 1, 0x28, 3))
    trap_program(system, body)
    await system.reset()
    effects = await _run_until(system, dut, DEVICE + 0x28, TVAL_WRITE)
    assert TVAL_WRITE not in effects, effects
    transfers = data_transfers(system)
    assert transfers
    assert {kind for kind, *_ in transfers} == {"write" if write else "read"}
    if write:
        stored = bytes(system.memory[DATA_PA + i] for i in range(16))
        assert stored == (5).to_bytes(4, "little") * 4, stored.hex()
    else:
        for i in range(4):
            expected = int.from_bytes(data[4 * i : 4 * i + 4], "little", signed=True)
            assert effects[DEVICE + 0x50 + 8 * i] == expected & ((1 << 64) - 1), i
    return transfers


@cocotb.test()
async def bram_pbmt_vector_controls(dut: Any) -> None:
    """Check that PMA pages give write-through vector transfers on the same path."""
    loads = await _vector_pbmt_access(dut, 0, False)
    assert all(size == 3 and cache == 0xE for _, _, size, cache in loads), loads
    assert [addr for _, addr, *_ in loads] == [DATA_PA + 8 * (i // 2) for i in range(4)]
    stores = await _vector_pbmt_access(dut, 0, True)
    assert stores == [("write", DATA_PA + 4 * i, 2, 0x6) for i in range(4)], stores


@cocotb.test()
@cocotb.parametrize(access=["nc_load", "nc_store", "io_load", "io_store"])
async def bram_pbmt_vector_is_device(dut: Any, access: str) -> None:
    """Require one Device transfer per vector element of an NC or IO page."""
    pbmt = 1 if access.startswith("nc") else 2
    write = access.endswith("store")
    transfers = await _vector_pbmt_access(dut, pbmt, write)
    check_device(dut, pbmt, transfers, [(DATA_PA + 4 * i, 2) for i in range(4)])


@cocotb.test()
@cocotb.parametrize(write=[False, True])
async def vector_access_across_bram_end(dut: Any, write: bool) -> None:
    """Fault element 2 of a run that leaves low BRAM, keeping elements 0 and 1."""
    base = BRAM_END - 16
    system = System(dut)
    _put64(system, base, 0x1111111111111111)
    _put64(system, base + 8, 0x2222222222222222)
    body = VS_DIRTY + [VSET_E64_M2_4] + literal(4, base) + [VMV_V8_5]
    body.append(VSE64 if write else VLE64)
    fault_pc = trap_program(
        system,
        body,
        trap_prefix=(
            csr(5, 0, VSTART, 2),  # read before vsetivli clears it
            store(5, 1, 0x38, 3),
            VSET_E64_M1_1,
            VMV_X6_V8,
            store(6, 1, 0x40, 3),
            VSLIDEDOWN_V10,
            VMV_X7_V10,
            store(7, 1, 0x48, 3),
        ),
    ) + 4 * (len(body) - 1)
    await system.reset()
    effects = await _run_until(system, dut, FALL_THROUGH, TVAL_WRITE)
    traffic = [
        (kind, addr)
        for _, kind, addr, *_ in system.transactions
        if BRAM_END - 64 <= addr < BRAM_END + 64
    ]
    dut._log.info("vector end write=%d traffic=%s report=%s", write, traffic, effects)
    assert effects[CAUSE_WRITE] == (7 if write else 5)
    assert effects[EPC_WRITE] == fault_pc
    assert effects[TVAL_WRITE] == BRAM_END
    assert effects[DEVICE + 0x38] == 2  # vstart
    assert traffic == [("write" if write else "read", base + 8 * i) for i in (0, 1)]
    loaded = (effects[DEVICE + 0x40], effects[DEVICE + 0x48])
    if write:
        assert loaded == (5, 5)
        stored = bytes(system.memory[base + i] for i in range(16))
        assert stored == (5).to_bytes(8, "little") * 2, stored.hex()
        assert BRAM_END not in system.memory
    else:
        assert loaded == (0x1111111111111111, 0x2222222222222222)
