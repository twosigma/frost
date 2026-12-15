# Memory capture pair

`copy_pair` runs from BRAM with data in cached DDR. Build with its Makefile
or select the application explicitly in the software loader. The long
measurement stages `copy_pair` and `dram_timing` are excluded from the
default stage list in `fpga/hw_regression.py`.

`COPY_PAIR_SHIFT=0` uses the full sizes; simulation uses 3 with 16 KiB L1
and 256 KiB L2. Kernel and continuous-DMA lengths and every address offset
from 0x80000000 scale. The 32-byte sectors, 64-byte lines, periodic DMA burst
length and period stay fixed. The offset copy adds its final 64 bytes after
scaling (destination 0x83012040 at shift 3).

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
write destinations start with the same XOR pattern at their own addresses
before eviction. Each write group stores its first word's address four times,
so both steady halves have distinct expected values. Clean priming reads 4 MiB at 0x90000000;
dirty priming writes 4 MiB at 0x90400000. A separate clean read at 0x90800000
evicts initialized sources. Every chase uses seed 0x13579bd and an opaque
AND-to-zero after each load, retaining load dependence without depending on
initial DDR contents. The L2 chase always starts with clean priming and repeats its 1 MiB sequence before capture, including when groups are combined.

DMA fills begin at 0x88000000 and move 16 MiB, doubled by each increment of
`COPY_PAIR_DMA_LEN_SHIFT` (0..3). A periodic transfer copies 2,048 bytes from
0xB6000000 to 0xB7000000 every 131,072 cycles. All transfers use single 32-byte
beats. A DMA window masks interrupts before its final cycle read and counter
snapshot, then records completed lines and the final busy flag, aborts
outstanding DMA, waits for idle and acknowledges it before
another kernel's priming. A zero busy flag invalidates continuous-overlap
interpretation; retain the result and repeat with a longer transfer.
`isr_cycles` measures the C interrupt body. Include the executable's register
save/restore and return overhead before applying the 0.5% handler duty limit;
the body measurement alone cannot establish that limit. Any refused start
invalidates the periodic schedule. Transfer errors stop the program.
Each periodic window additionally prints
`CAPTURE_DUTY kernel=<name> method=deadline_resume_v1 interrupts=<n> cycles=<c> clock_ok=1`.
This firmware observation covers the timer deadline through a checkpoint in
the interrupted kernel after return. It includes pending entry (and store-queue
drain), save/restore, MRET, return recovery and ordinary work up to the checkpoint.
It is an upper bound, with no simulated allowance added to a native C-body count.

The program samples `cycle`, `time`, then `cycle` before enabling the timer.
Both counters advance once per core cycle on the common-clock X3 configuration
(`ASYNC_CPU_CLOCK=0`, `SIM_TIMER_SPEEDUP=1`). Adding the period to the first cycle
sample gives a deadline no later than timer expiry. Fixed-period interrupt
counts identify subsequent deadlines; a checkpoint consumes only the count it
observed, leaving an interrupt during collection for the next checkpoint.
On this RTL, CSR reads sample at commit and the common-clock `time` input is
the same counter used by the timer comparator. Thus the checkpoint's cycle
sample follows normal retirement after MRET, while its deadline precedes
timer assertion. Subtracting those endpoints bounds the entire request-to-resume
interval, even if collection is delayed across another interrupt.
The final checkpoint follows interrupt masking and precedes the final cycle
read. A second cycle/time bracket must overlap the initial offset interval;
other clock ratios, counter rewrites or an impossible early observation fail.

Checkpoints follow each four-load/store group in the periodic copy/read/stride
kernels. Their work remains in the measured cycles and instructions. These are
new instrumented workloads; do not mix their repeats or predictions with older
periodic executables. Nonperiodic kernels and the DMA burst schedule are unchanged.
In simulation `CAPTURE_IRQ` independently measures timer expiry through the first
normal retirement after MRET. The parser requires the firmware bound to cover it
and both interrupt counts to agree. The older `CAPTURE_ISR` retirement bracket is
retained as a separate diagnostic.

The periodic header is `DMA_PERIODIC period=131072 bytes=2048`; the result
parser requires it whenever group 7 is enabled. It replaces 1,024 bytes per
65,536 cycles (and the earlier 512 bytes per 32,768 cycles). Each schedule
offers 1/64 byte per cycle; this version halves the interrupt rate again and
doubles each burst. This represents aggregated background traffic, not one
Ethernet frame. Model comparisons must reproduce its burst shape as well as
its average rate.

At 65,536 cycles, L80 copy_dmap_h2 used 323.4 observed cycles per interrupt
against a 327.68-cycle budget. Its 0.4556% window duty hid a 0.4935% steady
bound because only 12 interrupts occurred in almost 13 periods. Register
save/restore, MRET commit blocking, flush recovery and front-end bubbles are
included in the observer; store-queue drain on entry also grows with memory
service latency. A small C-body count cannot justify that narrow margin.

The new period allows 655.36 cycles per interrupt under the strict 0.5%
limit. Qualification additionally requires the observed cycles divided by
`interrupts * 131072` to be at most 0.4%, reserving at least 20% of that
budget (131.072 cycles per interrupt). The result reports both window and
steady bounds, plus the remaining fraction of the 0.5% budget. At least one
interrupt, strict window duty below 0.5%, and zero refused starts remain
mandatory. L38, L80 and L160 must all qualify, including the shortest L38
stride window, before native acquisition. Native captures must establish these
same limits with `CAPTURE_DUTY`; no simulated bound substitutes for a missing
native observation. The processor and its profiling counter bank are unchanged.

Each `PAIR` line reports payload bytes, counted movement, kernel cycles,
instructions, HPM3..8, DMA observations and every reported profiling counter.
Copies count both source and destination bytes; strides count the 8-byte loads.
Chases report hops in `bytes` and eight bytes per hop in `moved`. HPM selectors
are 3, 4, 21, 20, 7 and 8.
`CAPTURE ... framing=2` identifies the measurement boundaries. Instret and
HPM3..8 are sampled beside the cycle reads. Cache counters pc[106..140] use
the current and preceding snapshot banks; their readout happens after the
end snapshot. Legacy counters pc[0..105] lack a preceding bank and remain
diagnostics that include setup; do not compare them to kernel-only predictions.
The cycle interval includes both marker calls. DMA windows also include
interrupt masking, and periodic DMA windows include the final checkpoint.

Before priming returns and before every window, FENCE drains hart stores and
software polls L1D-miss, L2-fill and L2-writeback-valid occupancy integrals
(pc[119], pc[120], pc[135]). All three must remain unchanged across snapshots
separated by at least 256 cycles. A 2^24-cycle timeout fails the program. The
141-counter build is required. Named RTL runs independently check that no
writeback remains at `capture_quiescent`, and print `CAPTURE_QUIESCENT` and
`CAPTURE_WINDOW` retirement observations to check the instruction framing.

Each half has a drained phase boundary. The readout and next preparation
separate the halves; half 2 retains cache contents but has no outstanding
work from half 1. Model preparation must drain after each phase on the same
hierarchy. Half results are retained until both finish, so UART output and
data checks occur after both halves.

`pair_window_begin` and `pair_window_end` provide instruction-capture symbols.
Save the executable and disassembly with each capture: compiler changes can
change the loop. `<<PASS>>` requires data checks and nonzero cycle windows;
DMA duty and repeatability limits are analysis gates, separate from data validity.

The [opt-in CI service job](../../../tests/README.md#explicit-memory-capture-groups)
runs `copy_pair_main_{pairs,steady,chases,dma_cont,dma_periodic,strides}` with
respective masks `007`, `018`, `020`, `040`, `080` and `100` in hexadecimal.
The monitor pairs the retired markers and requires a fresh writeback drain
for each window. CI checks for completed DMA lines and prefetch pause cycles
in every window of both DMA masks. Only mask `080` links the timer handler.

`perf-modeling/tools/capture_results.py` requires the complete ordered set of
windows selected by the printed mask and all 141 counters. It preserves raw
records and sampled deltas and rejects incomplete output. Without a complete
handler observation, periodic duty remains unmeasured unless its C-body lower
bound already fails the limit. Repetition statistics separate applications,
scale, kernel mask, DMA length, periodic schedule, observation method and service setting. Use
`--check-gates --min-runs 5` at session end: exit 1 means a failed gate,
3 requests more repetitions, 4 means missing whole-handler duty evidence,
and only 0 accepts every analysis gate. The revised native executable must
produce exit 0. An older exit-4 session can retain its validated nonperiodic
windows, but its periodic observations lack whole-interrupt evidence. See the
[periodic rerun procedure](rerun_periodic.md). Without `--check-gates`, the command only
validates and records output; it does not accept the analysis gates.
