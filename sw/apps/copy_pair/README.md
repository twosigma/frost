# Memory capture pair

`copy_pair` runs from BRAM with data in cached DDR. Build with its Makefile
or select the application explicitly in the software loader. The long
measurement stages `copy_pair` and `dram_timing` are excluded from the
default stage list in `fpga/hw_regression.py`.

`COPY_PAIR_SHIFT=0` uses the full sizes; simulation uses 3 with 16 KiB L1
and 256 KiB L2. Every offset from 0x80000000 and every length scales, but
32-byte sectors, 64-byte lines and the periodic DMA period do not. The offset
copy adds its final 64 bytes after scaling (destination 0x83012040 at shift 3).

`COPY_PAIR_KERNELS` selects groups (default 0x1ff):

| Bit | Group |
| --- | --- |
| 0 | Clean and dirty copy pairs, 512 KiB each |
| 1 | Clean and dirty write pairs, 512 KiB each |
| 2 | Clean and dirty read pairs, 512 KiB each |
| 3 | Steady and offset copies, two 4 MiB halves each |
| 4 | Steady write and read, two 4 MiB halves each |
| 5 | L2, DRAM and dirty-victim DRAM chases, 16,384 hops |
| 6 | Continuous DMA beside copy, read and 16/32-byte strides |
| 7 | Periodic DMA beside the same kernels |
| 8 | 16/32-byte strides over 4 MiB without DMA |

The source of each enabled copy is initialized with its physical word address
XOR 0x5a5a5a5a5a5a5a5a. Every destination word is checked against that pattern;
write kernels check the group index. Clean priming reads 4 MiB at 0x90000000;
dirty priming writes 4 MiB at 0x90400000. A separate clean read at 0x90800000
evicts initialized sources. Every chase uses seed 0x13579bd and an opaque
AND-to-zero after each load, retaining load dependence without depending on
initial DDR contents. The L2 chase repeats its 1 MiB sequence before capture.

DMA fills begin at 0x88000000 and move 16 MiB, doubled by each increment of
`COPY_PAIR_DMA_LEN_SHIFT` (0..3). A periodic transfer copies 512 bytes from
0xB6000000 to 0xB7000000 every 32,768 cycles. All transfers use single 32-byte
beats. Each window records completed lines and the final busy flag, disables
interrupts, aborts outstanding DMA, waits for idle and acknowledges it before
another kernel's priming. A zero busy flag invalidates continuous-overlap
interpretation; retain the result and repeat with a longer transfer.
`isr_cycles` measures the C interrupt body. Include the executable's register
save/restore and return overhead before applying the 0.5% handler duty limit;
the body measurement alone cannot establish that limit. Any refused start
invalidates the periodic schedule. Transfer errors stop the program.
The named RTL captures additionally print `CAPTURE_ISR` observations. Their
cost spans the last normal retirement before entry through the first normal
retirement after return, including any adjacent normal stalls. This provides
a conservative whole-handler bound, including a final interrupt during exit
bookkeeping. A bound above the limit does not establish the duty gate.

Each `PAIR` line reports payload bytes, counted movement, kernel cycles,
instructions, HPM3..8, DMA observations and every reported profiling counter.
Copies count both source and destination bytes; strides count the 8-byte loads.
Chases report hops in `bytes` and eight bytes per hop in `moved`. HPM selectors
are 3, 4, 21, 20, 7 and 8.
`pc` is absent when `mperfcount` is zero. The counter windows include snapshot
readout and bookkeeping; `cycles` brackets only the kernel and its two empty
marker calls. Half results are retained until both halves finish, so UART
output and data checks do not disturb the second half.

`pair_window_begin` and `pair_window_end` provide instruction-capture symbols.
Save the executable and disassembly with each capture: compiler changes can
change the loop. `<<PASS>>` requires data checks and nonzero cycle windows;
DMA duty and repeatability limits are analysis gates, separate from data validity.

`perf-modeling/tools/capture_results.py` requires the complete ordered set of
windows selected by the printed mask and all 141 counters. It preserves raw
records and sampled deltas and rejects incomplete output. Periodic duty remains
unset without a complete handler observation. Repetition statistics separate
the two applications even where they use the same kernel name.
