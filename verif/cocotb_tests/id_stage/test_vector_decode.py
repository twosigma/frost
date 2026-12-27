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

"""Fixed encoding checks for the vector-enabled ID stage."""

import os
from typing import Any

import cocotb
from fpga.common.zvvm import Profile

from .decode_spec import vector_cases
from .test_id_stage import _check_encodings, _setup_test


@cocotb.test()
async def test_vector_encodings_and_neighbors(dut: Any) -> None:
    """Check both slots with the vector extension present, then disable VS."""
    await _setup_test(dut)
    profile = Profile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vlen=int(dut.VLEN.value),
    )
    cases = vector_cases(profile.decoded_forms)
    dut.i_mstatus_vs_off.value = 0
    await _check_encodings(dut, cases)
    # Only OPFVV and OPFVF require FS. Vector transfers share opcodes
    # with scalar FP memory instructions but are independent of FS.
    accepted = {word: op for word, op in cases.items() if op is not None}
    assert len(set(accepted.values())) == 11 + int(profile.integer or profile.bf16)
    dut.i_mstatus_fs_off.value = 1
    await _check_encodings(
        dut,
        {
            word: None if word & 127 == 0x57 and (word >> 12) & 7 in (1, 5) else op
            for word, op in accepted.items()
        },
    )
    dut.i_mstatus_fs_off.value = 0
    dut.i_mstatus_vs_off.value = 1
    await _check_encodings(dut, dict.fromkeys(accepted))
