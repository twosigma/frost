# X3 capture audit

The session used hardware/software revision `816a109e98801dbb7272e49db90393d74bf5ffe4`
with profiling counters enabled at the recorded CPU clock. The retained
image SHA-256 is `cb3721740ac176e4b74a2ab1b255190707c43e1a696a3a026ec191e2001956c1`;
an independent read of the saved image matches it. The DDR configuration is
MT40A1G16RC-062E, ROW_COLUMN_BANK, one rank, one bank-group bit, two bank bits,
72 data/ECC bits and ECC enabled. All twelve before/after/per-run ECC reports
are clean. The original implementation and clock configuration reports are retained in
the operator session.

The source logs and executables remain in the operator's original
`perfcapture_u08/runs` directory. `audit.json` binds every retained input by
SHA-256. Reproduce the audit with the tracked tool:

```sh
./scripts/frost.py run python3 perf-modeling/tools/audit_capture_session.py   <session-directory-mounted-in-the-worktree> --out /tmp/capture-audit.json
```

The audit reparses the raw UART, compares it with the saved measurements,
checks executable hashes against the manifest, and compares entry points and
every loaded segment, including permissions and BSS extents. Each application's
five ELF files differ in metadata but execute identical loaded programs.
It also checks the saved DDR IP hashes, ECC reports and five-run analysis gates.

## Why the session returned 4

`CAPTURE_ISR` was emitted only by `CaptureServiceMonitor` in cocotb. It watches
handler PCs and adjacent retirement signals and appends the observed count and
cycle bracket to a simulation log. Firmware emitted no such record: its
`isr_cycles` field starts after the compiler prologue and ends before the
compiler epilogue and MRET. The 141 hardware counters are present; none exposes
this per-interrupt retirement bracket. General flush and commit-stall counters
are not a substitute for all entry, save/restore and return costs.

The parser therefore left `periodic_duty_valid=null` for all six periodic
windows in each of five runs. The final result contains exactly 30 unmeasured
items, no measured gate failures and no repeat requests. Exit 4 was the older
procedure's acquisition-only exception; it never established native periodic
duty. Those 30 rows remain excluded from periodic calibration.

## Data that can be retained

All ten executions passed their functional checks, emitted ordered framing-2
records with all 141 counters, and passed the requested repetition checks.
The 160 nonperiodic windows (125 copy_pair and 35 dram_timing) pass the analysis
gates independently. Continuous DMA remains busy at every window end, refused
starts are zero, and writeback occupancy integrals have the expected ordering.
All refresh captures retain 16,384 histogram samples without overflow and
4,096 ordered deltas. The histogram mode is 88 cycles in all five runs.
Legacy counters 0 through 105 still include setup and are diagnostic only;
cache counters, HPM and instret use the documented tight windows.

Selected medians below use cycles per 64-byte line for streams, cycles per hop
for chases, and cycles per load for the other DRAM kernels. The chase result is
end-to-end service, not a value to copy directly into `DdrConfig.latency_cycles`.

| Application | Kernel | Median cycles | Spread | Cycles/unit | Prefetch share | Mean write response |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| copy_pair | copy_steady_h1 | 5,560,329 | 0.1376% | 84.8439 | 32.064% | 33.718 |
| copy_pair | copy_steady_h2 | 5,582,042 | 0.0783% | 85.1752 | 24.792% | 33.714 |
| copy_pair | read_steady_h1 | 2,957,301 | 0.6539% | 45.1248 | 58.572% | — |
| copy_pair | read_steady_h2 | 2,952,135 | 0.2902% | 45.0460 | 58.562% | — |
| copy_pair | stride16 | 2,607,016 | 0.5473% | 39.7799 | 71.535% | — |
| copy_pair | stride32 | 2,006,988 | 0.1058% | 30.6242 | 51.897% | — |
| copy_pair | write_steady_h1 | 2,558,767 | 0.0125% | 39.0437 | 0.000% | 33.930 |
| copy_pair | write_steady_h2 | 2,573,990 | 0.0007% | 39.2760 | 0.000% | 33.952 |
| dram_timing | chase_dram | 1,280,728 | 0.0586% | 78.1694 | 0.000% | — |
| dram_timing | chase_dram_dirty | 1,281,615 | 0.0514% | 78.2236 | 0.000% | 33.121 |
| dram_timing | one_bank | 452,539 | 0.0130% | 27.6275 | 0.000% | — |
| dram_timing | refresh_samples | 1,727,007 | 0.0779% | 105.4081 | 0.000% | — |
| dram_timing | row_conflicts | 1,156,907 | 0.0074% | 70.6120 | 0.000% | — |
| dram_timing | row_hits | 1,083,844 | 0.0056% | 66.1526 | 0.000% | — |
| dram_timing | seven_banks | 435,803 | 0.0158% | 26.6058 | 0.000% | — |

The full per-kernel table and source identities are in `audit.json`. Five
identical executions satisfy the 1% chase and 2% throughput spread limits.
Neither the missing periodic observation nor a session-wide exit 4 changes
these independent records into failed measurements.

## What this permits for U08

These are sufficient independent inputs for the plan's memory-service fit and
for validating read/stride predictions after establishing the required RTL
and model configuration. They are not an accepted U08 recalibration or closure.
No model parameter was changed in this revision.

The current model's `CoherentL1D.push_store` combines 32-byte sector records;
`_start_store` seals a record as soon as it is selected, and `_acquire_store`
uses an ordinary store acquisition. It lacks main's three-cycle gather and
twelve-cycle pair windows, combining credit, GetMZero/GrantMZero and twin
installation. The plan requires those mechanisms to be implemented and
validated against RTL before interpreting copy/write residuals. Tuning DDR
latency to absorb that difference would not satisfy U08.

The remaining calibration work is explicit:

- Establish `chase_l2` and memory service with RTL at the hardware session
  revision and a latency matched to the measured DRAM chase. Earlier R4
  sensitivity jobs have finished, but their older RTL source identities do
  not establish a match to this session revision.
- Fit only the DRAM chase, independently derive write-response service from
  counter 134 divided by counter 117, and seal predictions before evaluating
  the other kernels. Keep the observed priming and drained half boundaries.
- Validate the store mechanisms in simulation, then meet the plan's 10%
  cycle/pair-ratio/read/writeback gates and 10-point prefetch-share gate.
  Full-line writes retain the separate absolute-read-count requirement.
- Implement DMA-capable model behavior and obtain accepted native periodic
  duty before interpreting periodic DMA predictions. Replay the new executable
  including its checkpoints; its cycles cannot be compared with a model of
  the old uninstrumented loop.

## Repair and operator rerun

The new firmware prints `CAPTURE_DUTY` bounds from each scheduled timer deadline
through a checkpoint after returning to the interrupted kernel. Entry delay,
store-queue drain, save/restore, MRET and return recovery are inside the interval.
Normal work up to the checkpoint makes the bound conservative. A cycle/time
bracket checks the fixed clock offset, and independently observed simulation
request intervals must fit inside the firmware bound. The same strict 0.5%
window limit and 20% steady reserve remain in force. The burst schedule is
unchanged; the checkpoint instructions are part of the new periodic workload.

Follow [the exact rerun procedure](../../../sw/apps/copy_pair/rerun_periodic.md):
five periodic-only executions, mask `0x080`, shift 0, with the R5 software SHA
and the existing identified image. The final checked exit must be 0.
The old full-session files stay unchanged, and the new periodic series is kept
separate. There is no need to reacquire dram_timing, steady or stride windows
without DMA for this repair. `duty_validation.json` records the completed
qualification and source identities.

## Qualification

Three scaled executions of the session RTL passed all 18 periodic windows
at latencies 38, 80 and 160. Each firmware interval covers the independently
observed timer-request-to-normal-retirement interval, with matching interrupt
counts and valid clock brackets. Reparsing only the executable's UART lines
passes the same gates after removing every simulation observer record.

| Latency | Maximum bound (cycles/interrupt) | Maximum window duty | Maximum steady duty | Minimum reserve against 0.5% |
| --- | ---: | ---: | ---: | ---: |
| 38 | 297.600 | 0.2130% | 0.2271% | 54.59% |
| 80 | 323.000 | 0.2329% | 0.2464% | 50.71% |
| 160 | 299.667 | 0.2142% | 0.2286% | 54.27% |

The shortest L38 stride window contains an interrupt. All windows have zero
refused starts. The schedule remains 2,048 bytes every 131,072 cycles;
the strict 0.5% window gate and 0.4% steady qualification gate are unchanged.

Six nonperiodic program selections have identical loaded segments before
and after the repair. Clean reference builds also reproduce both retained
native programs, including entry points and BSS extents. Full and periodic-only
programs build at scales 0 and 3. This change modifies no RTL.

Validation also passed 117 directed tests, the main fast suite
(5,185 passed, 3 skipped), both model fast tests, all pre-commit hooks,
and the operator script syntax and six acceptance/rejection fixtures.
These checks qualify acquisition software. Fresh native periodic duty and
the calibration work above remain required.
