# Memory service patterns

`dram_timing` shares the pair program's BRAM code, counters, clean/dirty
priming and dependent load construction. `DRAM_TIMING_SHIFT` defaults to 0;
simulation uses 3. `DRAM_TIMING_KERNELS` defaults to 0x3f:

| Bit | Output | Access pattern |
| --- | --- | --- |
| 0 | chase_dram | Random words over 64 MiB, clean victims |
| 1 | chase_dram_dirty | The same sequence, dirty victims |
| 2 | row_hits | 128 columns in one bank, then the next row, from 0xAF000000 |
| 3 | row_conflicts | 2,048 shuffled rows, eight passes, from 0x88000000 |
| 4 | refresh_samples | Random chase at 0x84000000 with per-hop cycle samples |
| 5 | seven_banks, one_bank | Seven independent loads to fresh lines at 0x82000000 |

Row patterns encode row at bit 16, high column at bit 9, and bank at bit 6.
The conflict pass uses column `(index + pass) & 127`: all 16,384 lines are
distinct. Scaling reduces row/hop counts and relocates bases; physical bank
and column bit positions remain fixed. The bank groups use seven different
L1 sets, leaving endpoint zero for stores. Group counts round down to complete
seven-load groups; the exact load count is printed in `bytes`. For group g,
row = `(g % (32 >> shift)) * 7 + lane`, column =
`(g / (32 >> shift) + lane) & 127`. The seven-bank variant selects bank lane;
the control selects bank zero. Every access to each participating bank
changes the open row; every line is distinct. This exposes activation spacing
instead of repeatedly hitting seven open rows. Both variants share the row
sequence and use seven distinct L1 sets.

Both programs use the framing and drain protocol described in
[copy_pair](../copy_pair/README.md). Any zero-cycle window latches a failure;
a later successful window cannot restore PASS.

The [opt-in CI service job](../../../tests/README.md#explicit-memory-capture-groups)
runs `dram_timing_main_{chases,rows,refresh,banks}` with respective masks
`003`, `00c`, `010` and `020` in hexadecimal. Each uses the disassembly from
its own BRAM build. These images have no timer handler and report no DMA
activity. Each window still requires a preceding drain and paired retirement
markers. The refresh shard also validates the histogram and sample counts.

The 8 KiB permutation table, 512 32-bit histogram bins and 4,096 16-bit
samples stay within the BRAM data budget. Histogram bin 511 includes all
samples at least 511 cycles. `overflow` counts samples beyond 65,535 cycles;
saved deltas saturate and overflow invalidates the capture. `HIST` and
`DELTAS` lines follow the sampled kernel. Samples include the dependent
address update and cycle-read overhead, which must also be present in any
comparison of tail distributions. All sources are read-only; arbitrary DDR
contents cannot change the address sequence.
