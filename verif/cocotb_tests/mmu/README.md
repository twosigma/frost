# Checking translations in complete programs

Run a registered key from the repository root. For example, the following
commands run the two manual benchmarks. Both are excluded from the default
pytest application matrix.

```sh
./scripts/frost.py cocotb mmu_reach
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb mmu_resident
```

Use `FROST_COCOTB_MEM_CONFIG=bram` or `ddr` to select program placement.
The observer follows the application name in the registry on every boot.
No trace flag or second analysis step is needed.

| Key | Required evidence |
| --- | --- |
| `mmu_reach` | All 37 timing rows in order, with the specified work, signatures, cycle ranges, hot and cold comparisons, and switch costs. |
| `mmu_resident` | Every timed chase index and scan load at retirement. Each swept trial must retire 16 sweep loads and complete walks for the 16 distinct superpages before timing. |
| `ptw_bus_fault_test` | Both sectors admitted before the first error on a single failed fill. Both release and only the older load traps. |
| `ptw_coherence_test` | Each final load misses and walks through the published PMD to a dirty child. The seventh case fences off the old frame before publication. |
| `ptw_recovery_test` | A late wrong-path fault after a branch kill and an outstanding read discarded by SFENCE, each followed by a successful replacement. Two extra cold-root sweeps include a branch-dependent replacement. |
| `satp_drain_test` | Both CSR kinds encounter committed stores. Each pair installs before retirement. All writes flush, including Bare-to-Bare. |
| `ad_fault_test` | Unchanged physical words and PTEs at the faults, plus a distinct retry value. |
| `pma_fault_test` | Exact trap PC, cause and address for each expected fault. |
| `misaligned_test` | Only machine timer interrupts in the timer phase, with at least 20 resume PCs in the access loop. |
| `memerr_test` | Four precise faults at the labeled load, all with the original destination and a fresh DDR read error, before the fatal writeback. The unit's interrupt preempts the last two, nine times and once. |

The same checks apply to `ptw_coherence_test_equal_lines` and
`ptw_coherence_test_link1`. For explicit DDR apertures use `pma_fault_test_2g`,
`_4g`, `_8g`, `_16g`, `_32g`, `_64g` or `_128g` with the same prefix.
The memory error checks also run under `memerr_test_seeded`, `fatal_stop_irq`,
`fatal_stop_irq_with_engine`, `debug_fatal_stop` and `debug_fatal_stop_with_engine`.
The debug keys use the debugger bench for the final stop.

The timing bands in `reach.py` use the registered simulation settings in both
placements. Recalibrate against both placements when changing the translation
hierarchy or memory timing. The optional MMU and coherence traces remain
available for diagnosis.
