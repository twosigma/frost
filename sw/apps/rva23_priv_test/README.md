# RVA23 privilege tests

Run the standard CSR and trap cases with `./scripts/frost.py cocotb rva23_priv_test`.
The optional FROST companion runs first in the same DDR image and returns to
the standard program. From the repository root, select all five checks with

```bash
FROST_PRIV_STATE=1 FROST_COCOTB_MEM_CONFIG=ddr \
FROST_VERILATOR_EXTRA_ARGS="-DFROST_DDR_CAPACITY_LOG2_BYTES=30 -GDDR_MODEL_BYTES=1073741824 -DFROST_WIDE_DDR_TEST" \
./scripts/frost.py cocotb rva23_priv_test
```

The registry supplies the X3 vector, misalignment and cached-tier settings.
The arguments above select the full 1 GiB DDR aperture and sparse backing.
The DDR linker leaves low RAM at `0x18000` available for a length-prefixed
signature. After the standard program passes, cocotb checks every dword with
[priv_state.py](../../../verif/cocotb_tests/priv_state.py). Its success log
reports the following body counts.

| Extension | Bodies | Observations |
| --- | ---: | --- |
| Smstateen | 61 CSR probes | Grant and revoke S access to environment and AIA state. Check delegated illegal instructions, unchanged destinations and denied writes or claims. |
| Ssstateen | 40 CSR probes | Isolate the four SE gates, read back the M masks and zero-only S registers, and check S and U denials. |
| Smaia | 10 samples | Post 41 then 5. Check MEIP, masks, threshold equality and two cause-11 interrupt claims in priority order. |
| Ssaia | 10 samples | Delegate SEIP and post 53 then 7. Check the S indirect registers, two cause-9 interrupt claims and a masked software clear. |
| Svbare | 2 transitions | Load, store and execute in Sv39, then set satp to zero. Reuse the same addresses immediately in S and check both physical frames. |

The interrupt expectations use the IMSIC block model at settled points.
This single-hart check does not measure interrupt latency. The Sv39 mappings
redirect data at `0x90000038` and code at `0x90200040` by `0x10000000`.
The code tags differ and the second iteration observes both earlier stores.

These cases are opt-in FROST evidence. The pinned upstream suites lack the
state-enable and AIA probes. ACT's RV64 `vm_mprv_bare_mode.S` and
`vm_satp_access_tests.S` use unsupported PMP CSRs. Neither checks the
translated-to-physical instruction and data transition. The riscv-tests
physical environment supplies setup only. The ordinary CI matrix and the
qualified program's source remain unchanged.

Run the selection and signature controls with
`./scripts/frost.py run pytest tests/test_arch_compliance.py -k privilege_state`.

## Counter and supervisor trap companion

Run the counter and trap matrix separately with

```bash
FROST_RVA23_COUNTER_TRAPS=1 FROST_COCOTB_MEM_CONFIG=ddr \
DDR_MODEL_BYTES=1073741824 \
FROST_VERILATOR_EXTRA_ARGS="-DFROST_DDR_CAPACITY_LOG2_BYTES=30 -DFROST_WIDE_DDR_TEST" \
./scripts/frost.py cocotb rva23_priv_test
```

The program checks event selection, overflow, counter access, supervisor
trap entry and return, fault addresses and timer delivery. The
[counter and trap checker](../../../verif/cocotb_tests/counter_traps.py)
compares the BRAM records when the program prints `<<SIGNATURE>>`.
Both DDR companions use the same signature address. Select one of
`FROST_PRIV_STATE=1` and `FROST_RVA23_COUNTER_TRAPS=1` per run.
