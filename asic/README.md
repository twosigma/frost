# ASIC flow

This directory runs FROST through
[OpenROAD-flow-scripts](https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts)
(ORFS) on its Nangate45 platform: the FreePDK45 process with the Nangate
Open Cell Library. Yosys synthesizes `platform_top`; OpenROAD floorplans,
places, builds the clock trees, and routes it; KLayout writes the GDS.
The summary reports setup and hold at initial floorplan, global and detailed
placement, clock tree synthesis (CTS), global routing and extraction, and the
routed design's slew and capacitance violations and IR drop.
FreePDK45 is not a manufacturable
process, so the flow shows that the RTL maps onto standard cells and SRAM
macros and estimates its area and timing. It does not replace a foundry flow.

The memories behind the RAM wrappers in
[`hw/rtl/lib/ram`](../hw/rtl/lib/ram) are dual-port SRAM macros that
[OpenRAM](https://github.com/VLSIDA/OpenRAM) generates for FreePDK45: the
caches' data, the L1D's and the L2's tags, the data memory, the instruction
memory, and the NIC's packet FIFOs and MAC frame and packet buffers
([SRAM macros](#sram-macros)). The L2 holds 256 KiB,
where the X3's holds 2 MiB, which keeps the die and the memory that the
flow's stages need smaller ([The whole flow](#the-whole-flow)).
Arrays of 4,096 bits or less, such as the L1I's tags and the caches'
replacement state, become flip-flops. So do the cached fetch buffer's
data and sideband and the MAC's RX packet lengths, at full depth.
Other memories larger than 4,096 bits without a matching macro keep a
single row of flip-flops. These include arrays read without a clock, such
as the BTB tags, the TAGE tables, and banks of the ROB and the INT RS.
An ASIC would build
those asynchronous arrays from flip-flops or latches rather than SRAM.
Their area and the paths through them are therefore missing. The summary
lists the macro counts and the dimensions of memories Yosys shrank. A
single row aliases all addresses. The resulting netlist estimates cost and
timing and cannot run software correctly in general.

## Running

From the repository root:

```bash
./asic/orfs.py run                        # the whole flow, with a thread per CPU
./asic/orfs.py run --num-cores 16         # limit the tools' threads
./asic/orfs.py run --target grt           # stop after synth, floorplan, place, cts, grt, route, or finish (the default)
./asic/orfs.py run --from route           # rerun detailed routing and finishing from asic/build
./asic/orfs.py run --clock-period 1.6     # set the core clock period in ns
./asic/orfs.py run --cpu-clock-period 2.5 # give the CPU its own clock, period in ns (ASYNC_CPU_CLOCK)
./asic/orfs.py run --memory-limit 75%     # keep the ORFS container within three quarters of the RAM
./asic/orfs.py summary                    # summarize asic/build again
./asic/orfs.py paths --stage floorplan    # report setup paths with ideal clocks and no wire parasitics
./asic/orfs.py paths --stage grt          # report a stage's setup paths by block
```

The script needs Docker and the `frost` image (see the
[tooling guide](../docs/tooling.md)). Its first run pulls the ORFS image.
`--frost-image`, or `FROST_DOCKER_IMAGE`, names another frost image. Both
images run as the invoking user, with the checkout mounted at `/workspace`,
and everything the flow writes goes under `asic/build`, which git ignores.
For a completed run, `summary` adds the elapsed seconds in the ORFS step
logs and takes the largest individual process peak RSS. Preparation, other
container processes and swap can make these figures differ from the
wrapper's wall time and the container's total memory use.

`--memory-limit` sets the RAM that the ORFS container may hold, in GiB or
as a percentage of the host's RAM, at least 6 MiB, Docker's smallest. Past
it, the container can use swap already enabled on the host. Docker's
`--memory-swap=-1` permits that swap; it does not create any. Without host
swap, the RAM limit is a hard ceiling. If the kernel kills a worker,
`run` asks Docker whether the container ran out of memory. This diagnosis
is best effort. A failed command still fails the flow. The container's
processes have the highest out-of-memory score, so that when the host
runs out of memory, the kernel's
choice of a process to stop favors them over every process with a lower
score. With readable host memory counters, `run` logs host RAM and swap use
every minute. It adds the container's RAM use, limit, swap use, and memory
pressure when the corresponding cgroup counters are available. The
[CI job](#ci) sets the limit.

On hosts that expose them, the log includes the container's peak RAM
use (`memory.peak`, including file cache) and cumulative `memory.events`.
`max` counts attempts to exceed the limit, which reclaim may resolve.
`oom` counts times an allocation is about to fail at the limit.
`oom_kill` counts processes in the group killed by an out-of-memory
killer. This can include a host-wide shortage. Check the kernel log
to identify the cause. These counters span stages in the same container
and start over in a new one. Events after the last sample can be missed.

Every container that `orfs.py` starts for the flow, its summary, and `paths`
carries the label `org.frost.asic-flow`, and the flow's and the summary's
containers have names. When the flow ends, or SIGINT or SIGTERM stops `run`,
`run` asks Docker to remove the flow's container by name, with each Docker
call limited to a minute; a signal that arrives meanwhile takes effect once
that is done. If Docker does not remove the container, `run` names it and
fails. A run that is killed before Docker has removed its container leaves
it behind, and preparation's container, which has no label, runs until
preparation ends and then removes itself. This removes the flow's
containers:

```bash
docker ps --all --quiet --filter label=org.frost.asic-flow | xargs --no-run-if-empty docker rm --force
```

`run` has three steps:

1. In the frost image, `orfs.py prepare` converts the NIC, MAC/PCS
   and BF16 matrix pair sources with sv2v as [`tests/test_run_yosys.py`](../tests/test_run_yosys.py)
   does, and writes the source list from [`hw/rtl/frost.f`](../hw/rtl/frost.f)
   and header directories to `asic/build/sources.mk`. The SRAM macros have
   no initial contents, and the synthesis view reads no memory images.
2. The pinned ORFS image runs the flow with [`config.mk`](config.mk).
   Each stage gets a completion marker only after all its Make goals
   succeed. The wrapper also checks the stage database and constraints.
   Synthesis requires the SRAM inventory saved during elaboration. A
   floorplan retry keeps it. A missing or empty inventory requires a new
   synthesis run.
   Finishing requires the final DEF, Verilog, SPEF, GDS and per-clock report.
3. The wrapper combines the verified stages' metrics and the outcome of
   the run in `asic/build/summary.md`. It collects `make elapsed` separately
   and keeps the table and `elapsed.txt` only while all required outputs
   through the requested target still pass verification. A failed run leaves
   its step logs for diagnosis. Save them before retrying.

If SIGINT or SIGTERM interrupts the flow, `run` tries to write a partial
summary after container cleanup without launching `make elapsed`. The
wrapper replaces `summary.md` only after writing the report to a temporary
file. A hard kill can prevent this. Once the flow has stopped,
`./asic/orfs.py summary` can reconstruct the report. After a verified
global route, the summary breaks out pin access, the initial route,
incremental reroutes and repairs when their command times appear in
`5_1_grt.log`. These are selected calls within the step. The step total
also includes work such as estimating parasitics and writing reports.

Stages run in order from `synth` through `floorplan`, `place`, `cts`, `grt`
(global routing), `route` (detailed routing) and `finish`. A normal run
reuses consecutive successful stages whose inputs still match. Changes
to RTL, headers, file lists, generated inputs, SRAM views, synthesis hooks,
[`array_exceptions.txt`](array_exceptions.txt), constraints, `config.mk`
or `asic/build/settings.mk` restart synthesis. Placement and power hook
changes restart floorplanning. Editing the final report hook reruns
finishing. Rerunning a stage invalidates its old outputs and those of
later stages. These include `route.guide` from global routing and the
`cts_*.webp` images drawn during finishing.
Specifying an earlier `--target` also discards checkpoints
after that target, even if the requested stages are already current.

`--from` skips preparation and forces every stage from the named one
through the target. Its prerequisites must still be current. Use an
ordinary `run` if an earlier input changed or an earlier stage failed.
The wrapper records the clock configuration before canonicalization and
checks it against generated constraints. A new clock period, a change
between single and split clocks, or an older build missing the input
record requires an empty build directory. Move the old directory aside
to keep it. A resume uses the saved periods and rejects both clock options.
`paths` requires a current completed stage. `summary` uses the saved
dimensions for a build even when the checkout's LEFs have changed.

For an incomplete run with a verified prefix, the summary suggests the
first stage to retry. Keep the entire build directory and use the same
inputs. Set the thread count and memory limit again. For example, if the
summary says `Verified through **grt**`, restart detailed routing and finish
without repeating global routing or its repairs.

```bash
./asic/orfs.py run --from route --target finish --num-cores 8 --memory-limit 52
```

This restarts detailed routing from its beginning. If `route` already
passed verification, use `--from finish` instead. The wrapper checks the
saved clocks against the constraints it keeps. A partial constraint file
from a stage that `--from` discards can be regenerated on that retry.
The wrapper checks all generated constraints again after a successful
Make invocation.

| Output in `asic/build` | Contents |
| --- | --- |
| `build.json`, `.frost-complete-*` | Clock periods, input fingerprints, macro sizes, target, flow status and stage completion records |
| `summary.md` | Run status and periods, retry stage for a partial build, synthesis and final metrics, stage and final per-clock timing, final slew and capacitance violations and worst IR drop on VDD and VSS, detailed router marker count, global routing and repair times, step times and process peaks, SRAMs and mocked memories |
| `elapsed.txt` | The output of `make elapsed` for a verified, complete run |
| `paths_<stage>.md` | The setup report of `paths` for one stage |
| `orfs.log` | Preparation and flow output, reset on a normal run and appended on resume |
| `logs/nangate45/frost/base/` | A log and a metrics file for each step |
| `reports/nangate45/frost/base/` | Timing, DRC, and congestion reports, including `6_clock_slack.rpt` and the path tables of `paths` |
| `results/nangate45/frost/base/` | The SRAM inventory `1_1_expected_srams.txt`, netlists and OpenROAD databases of each stage, `6_final.gds`, and `6_final.spef` |

### Testing routing without incremental repair

The pinned ORFS Makefile reads `settings.mk` in the build directory
before it reads `config.mk`. To measure routing without the two costly
[repair commands](#the-whole-flow), use this override in a fresh
checkout with no `asic/build`.

```bash
mkdir asic/build &&
  printf '%s\n' 'override export SKIP_INCREMENTAL_REPAIR := 1' > asic/build/settings.mk &&
  ./asic/orfs.py run --num-cores 8 --memory-limit 52 --target finish
```

This skips both electrical and timing repair after global routing.
Clock tree repair, fresh pin access, detailed routing, extraction and
final checks still run. An incremental route for power recovery can
still appear in the log. The timing, electrical, DRC and power results
describe a different layout from one with the repairs. Keep them
separate. When the initial route time is available, the summary flags
missing repair times. An incomplete log can also cause missing times.

The override applies to every run in that build directory. Move the
directory aside before running the ordinary flow. Adding, removing or
changing `settings.mk` invalidates checkpoints from synthesis onward.

## Design

| Setting | Value |
| --- | --- |
| Top module | `platform_top` with `ENABLE_CACHED_TIER=1`, `USE_BEHAVIORAL_DDR=0` and `L2_CACHE_BYTES=262144`. The cached tier ends at the DDR AXI port and the L2 holds 256 KiB. |
| Low RAM | `MEM_SIZE_BYTES=262144` matches the CPU's 256 KiB data range and the linker script. The low 128 KiB remains executable. `soc_top` rejects data RAM smaller than the low PMA window at elaboration. |
| MAC clocks | `MAC_CLOCKS_SHARED=0` declares independent TX and recovered RX clocks. `RAW_LOOPBACK=0` removes the direct TX-to-RX path. The MAC rejects raw loopback with separate clocks. |
| CPU clock | `--cpu-clock-period` adds `ASYNC_CPU_CLOCK=1`. All other parameters retain their RTL defaults. |
| Defines | `SYNTHESIS`, and `FROST_SRAM_MACROS` for the [SRAM macros](#sram-macros); not `FROST_XILINX_PRIMS`, so every block uses its portable version |
| Memories | 98 SRAM macros. With `SYNTH_MOCK_LARGE_MEMORIES=1` and `SYNTH_MEMORY_MAX_BITS=4096`, remaining inferred memories over 4,096 bits keep one row. Smaller ones map to logic. |
| Die size | `DIE_AREA` is 5.13 by 9.005 mm. `CORE_AREA` leaves 15 um on each side. |
| Macro placement | [`macro_placement.tcl`](macro_placement.tcl) (`MACRO_PLACEMENT_TCL`) |
| Pin placement | `PLACE_PINS_ARGS`: the die's left and right edges only, which pass the logic band |
| Power grid | [`sram_power.tcl`](sram_power.tcl) adds the SRAM rules before the platform builds the grid. [`check_power_grid.tcl`](check_power_grid.tcl) checks inventory, logical supply bindings and physical connectivity. The floorplan stage fails if PDN generation drops any via (`orfs.py check-pdn`). |
| Placement density | `PLACE_DENSITY_LB_ADDON=0.10`: the initial target is the lower bound plus a tenth of the remaining room and 0.01, leaving whitespace for routing around the SRAM macros |
| Global placement | `GLOBAL_PLACEMENT_ARGS`: `-max_phi_coef 1.03`, which lets the density penalty grow more slowly than OpenROAD's 1.05 per iteration. At 1.05 the placement of the one-hart design diverges after about 470 iterations (the wirelength grows a hundredfold, reaches OpenROAD's 5,000-iteration limit, and takes hours); at 1.03 it converges in about 1,000. `run` stops the flow when the wirelength passes 30 times its first iteration's, or when OpenROAD reports its iteration limit (`GPL-1010`) |
| Synchroniser placement | [`place_synchronizers.tcl`](place_synchronizers.tcl) (`POST_GLOBAL_PLACE_TCL`) moves each synchroniser's stages, with the gates that drive only them, to its last stage; detailed placement spreads them over neighbouring sites |
| Clock tree synthesis | `CTS_ARGS`: ORFS's default arguments, with the clock ports' nets as the roots ([Timing constraints](#timing-constraints)) |
| Repairs after global routing | `SKIP_INCREMENTAL_REPAIR=0`: slew and capacitance repair over the routed wires, then setup and hold repair. These calls can take most of the [global routing step](#the-whole-flow). |
| Hold repair margin | `HOLD_SLACK_MARGIN=0.02`: hold repair at CTS and after global routing keeps a 0.02 ns margin at each endpoint |
| Antenna repair after global routing | `SKIP_ANTENNA_REPAIR=1`: it finds nothing to repair, and the placement check after it needs 4.5 GB of memory |
| Antenna repair after detailed routing | `SKIP_ANTENNA_REPAIR_POST_DRT=1`: the platform has no antenna diode cell to insert, and the final antenna check still writes `reports/.../drt_antennas.log` |
| Detailed routing | The script's default arguments, which include its own pin access. The repairs after global routing add and move cells, so the access points that global routing saved cannot be reused (`-no_pin_access`). |
| Equivalence check | `LEC_CHECK=0`: ORFS's formal check of the final netlist against synthesis needs over 40 GB of memory on this design |

[`canonicalize.tcl`](canonicalize.tcl) edits the elaborated design before
synthesis: it keeps the 10G receive parser's state encoding, as the Yosys
checks do. It preserves the coherence home engine's module boundary.
Yosys maps one engine definition and writes eight instances in the netlist.
OpenROAD links all eight instances into the design.

The same script maps three inferred arrays to flip-flops before ORFS
shrinks large memories. The cached fetch buffer's `direct_data_q`
(512 x 32) and `direct_sb_q` (512 x 86) encode the word within the line
in the row address. Keeping only row zero would discard seven of the
eight words and let synthesis remove three of each L1I bank's four SRAM
columns. The MAC's RX `packet_length` (512 x 14) keeps a separate length
for each queued packet. The uncached fetch arrays still use one row.

[`clock_slack.tcl`](clock_slack.tcl) runs after the final report
and writes each clock's worst setup and hold slack.

## SRAM macros

[`config.mk`](config.mk) defines `FROST_SRAM_MACROS`, as do the simulations
of the macros' models below; the FPGA build and the other simulations never
do. Under it, the RAM wrappers in
[`hw/rtl/lib/ram`](../hw/rtl/lib/ram) keep their storage in two modules:
[`frost_sram_1w1r`](sram/frost_sram_1w1r.sv), with a write port and a read
port, for `sdp_block_ram`, `sdp_block_ram_dc`, `sdp_block_ram_dc_init`,
`sdp_ram_byte_en`, and `sdp_packed_tag_uram`; and
[`frost_sram_2rw`](sram/frost_sram_2rw.sv), with two read and write ports on
their own clocks, for `tdp_bram_dc_byte_en`. The 1W1R wrapper tiles memories
larger than 4,096 bits when the depth, width, and write-mask lanes fit a
macro. High address bits select a row of macros, and each column holds a
slice of the word. Other 1W1R shapes stay behavioral arrays, which synthesis
builds from flip-flops or mocks above 4,096 bits. The 2RW wrapper stacks
4,096 × 64 macros by depth, with one 64-bit word and byte enables per port.
It requires at least 12 address bits (4,096 words), 64-bit data, and byte
enables. Unsupported shapes trigger `$fatal`.

| Macro | Words x bits | Write mask | Size (um) | Read (ns) | Minimum period (ns) | Instances | Memories |
| --- | --- | --- | --- | ---: | ---: | ---: | --- |
| `sram_1w1r_4096x64_m8` | 4,096 x 64 | Bytes | 751.9 x 845.1 | 0.514 to 0.581 | 2.15 | 9 | L2 data, 1 row of 8; the NIC's transmit frame buffer, 1 macro |
| `sram_2rw_4096x64_m8` | 4,096 x 64 | Bytes, both ports | 752.5 x 859.4 | 0.514 to 0.581 | 2.15 | 8 | Data memory, 8 rows |
| `sram_1w1r_1024x64_m8` | 1,024 x 64 | Bytes | 416.5 x 436.5 | 0.378 to 0.445 | 1.65 | 16 | L1D data, 1 row of 4 in each way's bank |
| `sram_1w1r_1024x20` | 1,024 x 20 | | 274.5 x 261.3 | 0.310 to 0.377 | 1.40 | 8 | L1D tags and the hit path's copy of them, one each for each way |
| `sram_1w1r_1024x18` | 1,024 x 18 | | 253.5 x 260.7 | 0.302 to 0.369 | 1.37 | 4 | L2 tags, 1 row of 4 ways |
| `sram_1w1r_512x68` | 512 x 68 | | 436.7 x 245.7 | 0.384 to 0.451 | 1.67 | 17 | The NIC's 8,192-word receive FIFO and 512-word transmit FIFO |
| `sram_1w1r_128x64_m8` | 128 x 64 | Bytes | 248.6 x 143.5 | 0.308 to 0.376 | 1.39 | 16 | L1I data, 1 row of 4 in each way's bank |
| `sram_1w1r_8192x28` | 8,192 x 28 | | 665.7 x 877.4 | 0.466 to 0.533 | 1.97 | 4 | Instruction memory's cold banks, 2 rows in each parity's |
| `sram_1w1r_8192x4` | 8,192 x 4 | | 173.1 x 871.8 | 0.268 to 0.335 | 1.24 | 8 | Instruction memory's frontend-hot and compressed banks, 2 rows in each |
| `sram_1w1r_4096x8` | 4,096 x 8 | | 234.2 x 489.9 | 0.294 to 0.362 | 1.34 | 8 | The NIC's receive packet buffer, 1 macro per byte lane |

The 98 macros hold 7,907,328 physical bits (965.25 KiB), including tags,
replicas and unused lanes. Data RAM accounts for 2,097,152 of these bits.

Read is the delay from the read clock's falling edge to the read data in the macro's Liberty
model, driving 0.84 fF and 53.5 fF: an OpenRAM macro registers its inputs at
the rising edge and reads in the second half of the cycle, so a read returns
its word in the next cycle, as a block RAM's registered read does. A macro
needs a clock period of at least its minimum period, so the 4,096 by 64
macros would limit a run with `--clock-period` below 2.15 ns. The macros
differ from the block RAMs they replace in these cases:

- A macro's read of the word that its write port writes in the same cycle
  returns undefined data, where a block RAM on one clock returns the old
  word. For the memories that write whole words on one clock, the L1D tags,
  `frost_sram_1w1r` keeps the block RAM's
  behavior: each write takes place one cycle after capture, and reads of
  that address use the registered value. The coherent array serializes
  tag and data reads with updates. The memories with write lanes, the caches'
  data and the L2's tags, keep the undefined read. The controllers consume
  their read results only after a valid lookup. Across the data memory's and the instruction
  memory's two clocks, such a read is undefined in a block RAM as well.
- A data memory port's read data after a cycle that writes that port is
  undefined, where the block RAM returns the written bytes. The CPU accepts
  no load while it stores, and the debug slice writer reads the
  program-loading port only in cycles that do not write it.
- The L2 data macros' read data is undefined in the cycle after one
  without a read, where the block RAM keeps the word it last read, and the
  read pipeline of `sdp_ram_byte_en` carries it on. Cache controllers use
  the array's read data only when a request's data is due. The instruction
  memory's banks and the MAC's transmit buffer keep the block RAM's behavior
  with a register of the last word read (`sdp_block_ram_dc_init`). Synthesis
  removes that register from the instruction banks, since `soc_top` reads
  them every cycle. The MAC's receive lanes also read every cycle and need
  no holding register.
- A macro completes a write half a write period after the rising edge.
  The first useful FIFO array read can occur 2.5 read periods after the
  write pointer advances. At 50% duty cycle this requires
  `Twrite < 5 × Tread`. RX writes on the MAC clock and reads on the SoC
  clock. TX reverses those roles. With both MAC periods fixed at 6.206 ns,
  **1.2412 ns < SoC period < 31.030 ns** before allowing for skew, duty
  cycle error and macro timing. Neither endpoint is safe. The runner
  rejects periods outside this open interval, including on resume.
  The SDC and reports for earlier runs retain warnings for unsafe periods.
  The separate CPU period has no effect on these limits. SRAM minimum
  periods and setup and hold checks still apply within the interval.
  For example, at 40 ns a TX read can precede the write at 20 ns and
  buffer stale data.
- The instruction memory takes its writes on the quarter-rate clock, so its
  macros complete a write two core cycles after the edge. `soc_top` reads the
  instruction memory every cycle, and the CPU fetches a written word only
  after the program loader releases the CPU's reset or after the debug slice
  writer reports the write done, four core cycles after the macros complete
  it.
- The MAC's frame and packet buffers have both ports on their direction's
  clock, TX or RX. TX sets `buffer_full` on the edge that writes the final
  beat, so its first read starts at least one rising edge later, after the
  macro completes that write at the intervening falling edge. Ingress cannot
  overwrite that buffer until transmission releases it. RX reads every
  clock, but copies a word only for a published packet. Publication follows
  the final write or shares its edge; the first word's final write edge
  precedes publication by at least seven clocks, and each copied word was
  fetched after its final write. Its macro write therefore completes at least
  half a period before the rising edge that requests that read. Output
  handshakes return storage credit after copying, so allocation cannot
  overwrite a word that the reader needs. Unused RX fetches may collide with
  writes; the reader discards them and fetches again. The RX simulation check
  rejects a copied word whose fetch shared a write's edge.
- The macros have no initial contents and no bulk clear. Simulation supplies
  program images to the data and instruction memories. A chip loads them
  through the program-loading port. Instruction images come from the app's
  block-RAM images, which its build writes with `GENERATE_IMEM_INIT=1`.
  Models loaded with program images start with inactive internal write
  selects; rising clock edges capture the write controls. The shared SoC bench
  loads program images while system reset is held, after cold-reset
  programming writes have drained.
  The caches clear their tags and replacement state with a sweep at reset;
  simulation's fast maintenance (`SIM_FAST_MAINT`) clears those macros'
  models directly.

The registry's `sram_macros_*` benches check the macro grid and compare
random reads and writes with a wrapper model, including forwarded reads
and quarter-rate instruction writes. The data RAM case also writes
the last word of every bank before reading them through the opposite port,
in both directions. `sram_macros_btb_payload` tests a standalone 256 × 36
tile. The current backing BTB uses two 512 × 62 payload images and a
512 × 177 update array, all behavioral arrays that synthesis mocks.

The `*_sram_macros` programs run `isa_test`, `ddr_test`, `ddr_exec_test`
and `nic_loopback` with the SRAM models and full-depth behavioral arrays.
The loopback simulation supplies a shared MAC clock.

The benches use seeded randomization of explicit X values. Common-clock
1W1R macros inject X on a same-address read and write unless the held write
supplies forwarded data. Independent-clock 1W1R and 2RW paths use the
model's collision data. `sdp_block_ram_dc_init` sets `COMMON_CLOCK` to zero
even for the MAC buffers on a common clock. The models' collision warnings
are disabled, and separate falling-edge processes can return data after a
temporary X at a rising edge. The MAC RX check independently rejects a
copied word fetched on a write edge.

The standalone [Ethernet benches](../tests/net10g/README.md) also run their
TX, RX, and MAC/PCS integration cases with `FROST_SRAM_MACROS`, including
stalls, wraparound, rotated frames, and reset. Their clocks exercise the
macro models' falling-edge writes and delayed reads.

Fast Python runs `tests/test_asic_macro_placement.py` with both CPU clock
modes and the parameters expanded by Make. It checks the cached fetch
data and sideband and RX lengths for 512 distinct rows each. Using the
frost image's Yosys, it independently walks the JSON hierarchy after
`proc` and `memory_collect`. It compares the synthesis inventory and the
counts above, then tests placement and disjointness with a Tcl stub.
The placement script checks each group's count, including all eight
data RAM banks. Even a partially missing group stops floorplanning.

The ASIC job uses ORFS's Yosys 0.68. Immediately after elaboration,
[`canonicalize.tcl`](canonicalize.tcl) records each SRAM instance path
and master in `1_1_expected_srams.txt`, before optimization or memory
reduction. It also records paths and dimensions for wrapper arrays larger
than 4,096 bits. Canonicalization stops before writing the inventory if
there are no SRAMs or the arrays differ from
[`array_exceptions.txt`](array_exceptions.txt). A cache change that
introduces such an array requires a macro that can build it or approval
of its exact path and dimensions in the exception list.

The BTB's two 512 × 62 payload images and 512 × 177 update RAM are
exceptions because neither 62 nor 177 is a multiple of any available
macro width. ORFS reduces each to one row, so the results omit the full
arrays' area and timing paths.

After PDN generation, [`check_power_grid.tcl`](check_power_grid.tcl)
matches every OpenROAD block to its expected path and master, even if
macro placement was skipped. It verifies the arrays against the synthesis
log and every block's `vdd` → `VDD` and `gnd` → `VSS` connections before
checking both grids.

[`openram.py`](openram.py) generates the macros:

```bash
./asic/openram.py generate                    # every macro, all at once
./asic/openram.py generate sram_1w1r_1024x18  # one macro
./asic/openram.py list
```

It runs OpenRAM in the ORFS image that `orfs.py` pins, in a virtual
environment of the Python packages that
[`sram/requirements.txt`](sram/requirements.txt) pins by hash, with OpenRAM
fetched at the commit that `OPENRAM_COMMIT` names, from its dev branch. The
last release, 1.2.48 from January 2024, connects an array's cells to the
supply nets in quadratic time and caps the slew at the address pins at
0.04 ns; the pinned development version improves supply-net routing.
OpenRAM characterizes the macros with its analytical delay model at the
Nangate45 library's corner, typical process at 1.1 V and 25 C, so no SPICE
simulator is needed. Its tables reach
53.5 fF of load and 0.5 ns of input slew (`LOAD_SCALES` and `SLEW_SCALES`);
with OpenRAM's defaults, which stop at 0.84 fF, the read data's maximum
capacitance would be below a single Nangate45 gate's input, so the flow
could not buffer it. OpenRAM sets the minimum period to 3.7 times the read
delay at the largest load. It skips DRC and LVS, which need Magic and
Netgen. Each macro has a supply ring on metal3 and metal4 and its pins on
its edges. The 4,096 by 64 macros can take over an hour to generate and
need several gigabytes of memory each, on one thread. Generating all shapes
concurrently increases memory pressure. Use `--jobs` to limit concurrency.
Duplicate names are rejected. A failed or killed compiler fails the
command, even if another macro succeeded. Each worker validates and
stages all three views before swapping that macro's directory atomically.
Successful macros stay installed if a different worker fails.
OpenRAM could not route the pins of a 512 by 128 macro to its edges, so the
L1s' data uses 64-bit macros, four to a way's 256-bit line. A macro holds at most 8,192
words, 512 rows of 16, so each of the instruction memory's 16,384-word
banks takes two rows of macros.

The MAC's receive packet buffer uses eight 4,096 by 8 macros, one per byte
lane, covering 0.918 mm^2. Frames starting on XGMII lane four write the two
four-byte lane groups at different word addresses in the same cycle, so
one 64-bit byte-write macro cannot supply those ports. Each lane has its own
write enable and address and shares the read address. The transmit frame
buffer uses one 4,096 by 64 byte-write macro, with all byte enables tied
together, covering 0.635 mm^2.

The generator copies each macro's abstract LEF, Liberty model, and Verilog
model into `sram/macros/<macro>/`, 445 KB in all, which git tracks, so the
flow and CI never run OpenRAM. It fixes Python's hash seed, which sets the
order in which OpenRAM writes shapes, so a rerun writes the same views byte
for byte. Everything else stays in `asic/build/openram`, which git ignores,
including each macro's GDS, 20 MB for a 4,096 by 64 macro. The final GDS
therefore leaves the macros' cells empty, as ORFS allows for macros without
layouts (`GDS_ALLOW_EMPTY`). OpenRAM draws FreePDK45 on a 2.5 nm grid, and
OpenROAD's router rejects a pin off Nangate45's 5 nm manufacturing grid, so
the generator widens the macro's outline and each rectangle in its LEF to
that grid, moving an edge outward by at most 2.5 nm. In the Verilog models,
the generator sets `VERBOSE` to 0, which also silences their collision
warnings, and their delays to 0.1 and 0.5 ns, to fit the simulations' 3 ns
clock.

[`macro_placement.tcl`](macro_placement.tcl) places the macros in three
bands across the core, with the logic in a band between the top two. The
bottom band holds the L2 data's eight 64-bit slices, a macro each, in two
blocks of two by two, with data RAM banks 0–3 between them. Banks 4–7
occupy a third row centered above those blocks. The next band holds the
instruction memory's twelve macros in a row. Each parity uses two macros
apiece for its cold, frontend-hot and compressed banks. The even parity
sits at the left and the odd parity mirrors it at the right. The top band holds the L1D data in the middle, a row of four
macros for each way; at its left the L1I data, arranged the same way, then
eight rows of two receive FIFO tiles, the transmit FIFO, and two rows
of four receive packet macros; and at its right the L1D tags, a row of four
below the hit path's copy, the L2 tags, and the transmit frame macro.
The L2 tags and the frame macro sit two cell rows lower than the other
spacing would put them, so that the L2 tags' top edge stays 3.6 um from a
metal7 strap (below).
The 5.1 mm by 8.975 mm core retains an approximately 800 um logic band.
The script stops the flow if the core leaves
less than 600 um for it. The transmit FIFO uses one macro; its checksum side
FIFO is small enough to use flip-flops.
Macros above one another stand 40 um apart and groups of macros 80 um.
Macros side by side stand 62 um apart, because the cell rows between them
take their power from the metal4 straps that cross the gap: the platform's
grid has a strap of each supply every 56 um and keeps the straps' vias 2 um
from a macro, so a 40 um gap can leave its rows without one. A 120 um ring
of free core surrounds the macros and carries the wires from the pins past
the macros' corners; with the macros against the core's edges, global
routing could not get the wires past them. The I/O placer puts the pins,
over a thousand of them the DDR port's, on the die's left and right edges
(`PLACE_PINS_ARGS`): the DDR port's write data beside the bottom band, its
read data beside the instruction memory's row and the logic band, and the
NIC's transceiver data beside the top band.
[`check_power_grid.tcl`](check_power_grid.tcl) stops the
floorplan if a macro or a row is cut off from the grid, which the final
report's IR drop analysis would otherwise find at the end of the flow. The
platform's grid straps each macro's supply ring through metal5 and metal6,
and [`sram_power.tcl`](sram_power.tcl) connects OpenRAM's `vdd` and `gnd`
pins to the grid's nets.

The grid's horizontal metal7 straps, one of each supply every 30 um, run
over the macros, but the macro grid's 2 um halo stops the metal4 straps
below them at each macro's edge. A macro edge just under a metal7 strap
leaves those metal4 straps too short an overlap for a via, and PDN
generation drops the vias and continues. The floorplan stage therefore
fails on any dropped via in its PDN log
([`orfs.py check-pdn`](orfs.py)).

### Instances built from SRAM macros

These RAM wrapper instances, named in `platform_top`'s hierarchy, keep their
memories in SRAM macros; synthesis names each macro after its instance, as
in `soc.data_memory.u_sram.gen_row[0].u_macro`. An index `w` runs from 0
to 3, one for each way.

| Instance | Wrapper | Memory | Macros |
| --- | --- | --- | --- |
| `cpu.cluster_memory.gen_coherent_tier.home.array.gen_single.data_array` | `sdp_ram_byte_en` | 4,096 x 512, byte lanes | 1 row of 8 `sram_1w1r_4096x64_m8` |
| `cpu.cluster_memory.gen_coherent_tier.home.array.gen_tag_ultra.tags` | `sdp_packed_tag_uram` | 4,096 tags of 18 bits, read four at a time | 1 row of 4 `sram_1w1r_1024x18` |
| `cpu.hart.gen_coherent_tier.hart_cache.l1d.array.gen_data_bank[w].data_array` | `sdp_ram_byte_en` | 1,024 x 256, byte lanes | 1 row of 4 `sram_1w1r_1024x64_m8` each |
| `cpu.hart.gen_coherent_tier.hart_cache.l1d.array.gen_tag_block.gen_way[w].tags` | `sdp_block_ram` | 1,024 x 20 | 1 `sram_1w1r_1024x20` each |
| `cpu.hart.gen_coherent_tier.hart_cache.l1d.array.gen_hit_port.gen_copy[w].tags` | `sdp_block_ram` | 1,024 x 20 | 1 `sram_1w1r_1024x20` each |
| `cpu.hart.gen_coherent_tier.hart_cache.l1i.gen_data_banks.gen_bank[w].data_bank` | `sdp_ram_byte_en` | 128 x 256, byte lanes | 1 row of 4 `sram_1w1r_128x64_m8` each |
| `soc.data_memory` | `tdp_bram_dc_byte_en` | 32,768 x 64, byte lanes, two ports | 8 rows of 1 `sram_2rw_4096x64_m8` |
| `soc.instruction_memory.u_even_cold` and `u_odd_cold` | `sdp_block_ram_dc_init` | 16,384 x 28 | 2 rows of 1 `sram_1w1r_8192x28` each |
| `soc.instruction_memory.u_even_frontend_hot`, `u_odd_frontend_hot`, `u_even_compressed`, and `u_odd_compressed` | `sdp_block_ram_dc_init` | 16,384 x 4 | 2 rows of 1 `sram_1w1r_8192x4` each |
| `soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc.u_rx_fifo.storage` | `sdp_block_ram_dc` | 8,192 x 68 | 16 `sram_1w1r_512x68` |
| `soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc.u_tx_fifo.storage` | `sdp_block_ram_dc` | 512 x 68 | 1 `sram_1w1r_512x68` |
| `soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_mac.mac_tx.u_frame_memory` | `sdp_block_ram_dc_init` | 4,096 x 64 | 1 `sram_1w1r_4096x64_m8` |
| `soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_mac.mac_rx.g_memory_lane[0..7].u_packet_memory` | `sdp_block_ram_dc_init` | 4,096 x 8 each | 1 `sram_1w1r_4096x8` each |

The SoC's instruction memory uses the data-only configuration. The narrow
`u_even_compressed` and `u_odd_compressed` banks use their three instruction
bits and share the four-bit macro geometry of the frontend-hot banks.

The asynchronous predictor memories below exceed the
4,096-bit limit and contribute one row each to the default design. The
32-by-6 tag-to-queue-index array stays at its full depth.

| Module | Memories | Rows per memory | Bits per row |
| --- | ---: | ---: | ---: |
| `ittage_predictor` lookup and training copies | 12 | 128 | 53 |
| `tage_predictor` lookup and training copies | 16 | 512 | 16 |
| `tage_history` early-recovery and training copies | 2 | 64 | 337 |

### Cold start

The macros power up with undefined contents, and reset does not clear them.
Until a clock edge samples reset, the write controls come from flip-flops
that hold arbitrary values: the port logic, which `frost_sram_2rw` passes to
its macros' chip selects, write enables and byte masks, and the registers
with which `frost_sram_1w1r` holds the writes of the L1D tags. Those edges
can write any word of a macro. The SRAM wrappers take no reset: the RAM
wrappers in `hw/rtl/lib/ram` that instantiate them have none to give, and a
synchronous reset could not cancel a write that a macro captures on the
first edge.

So every memory that these macros build is initialised after reset before
its contents are used. The caches clear their tags and replacement state
with a sweep and refuse requests until it finishes, and they use a data
array's read only for a line that the tags hold. The program loader writes
the instruction and data memories before the CPU runs, and software writes
other data before it reads it. The NIC's FIFOs and buffers read only words
written since reset. A new user of the SRAM wrappers must follow the same
rule.

## Timing constraints

[`constraint.sdc`](constraint.sdc) defines these clocks for the default
configuration:

| Clock | Port | Period | Source |
| --- | --- | --- | --- |
| `core_clk` | `i_clk` | `constraint.sdc` default, or `--clock-period` | The X3 CPU clock |
| `core_clk_div4` | `i_clk_div4` | Four core periods | The program-loading port's clock, a quarter of the CPU clock |
| `nic_tx_clk` | `i_nic_tx_clk` | `constraint.sdc` TX period | The X3 transceiver's TX user clock |
| `nic_rx_clk` | `i_nic_rx_clk` | `constraint.sdc` RX period | The X3 transceiver's recovered RX user clock |
| `jtag_tck` | `i_jtag_tck` | `constraint.sdc` JTAG period | The JTAG TAP inside `platform_top` (`DEBUG_JTAG_TAP=1`) |

`--cpu-clock-period NS` enables `ASYNC_CPU_CLOCK` and creates `cpu_clk`
on `i_cpu_clk`. In that configuration, `core_clk` names the SoC clock on
`i_clk`, and its I/O reference is a register feeding the SoC UART's receive
ready output.
The CPU clock has no data ports. Clock tree synthesis includes `i_cpu_clk`.
Start with an empty build directory when changing either clock configuration.

For the following asynchronous pairs the SDC applies `set_max_delay` at
0.8 of the shorter period and `set_min_delay` at zero in **both directions**.
The bounds include each domain's `_io` copy where present. They use
`-ignore_clock_latency` and have no overlapping clock-group cut.

| Pair | Paths | Default maximum (ns) |
| --- | --- | ---: |
| SoC and TX | TX data and checksum FIFO Gray pointers, checksum data, TX events, configuration mailbox and status | 2.4824 |
| SoC and RX | RX FIFO Gray pointers, RX events, limit and MAC address mailboxes and status | 2.4824 |
| RX and TX | Pause-event mailbox, acknowledgement and synchronized levels | 4.9648 |
| JTAG and CPU | DMI requests and replies, including their toggles. CPU uses `core_clk` by default and `cpu_clk` with the override | 2.4824 |
| CPU and SoC | Gray pointers and held payloads with the separate CPU clock | Depends on both periods |

The interval limits inter-bit delay spread on Gray buses and gives held
data time to settle before the synchronized request can trigger capture.
It also covers toggle and level paths to their first receive stages. Local
timing applies between synchronizer stages. The remaining 20% must cover
skew and other margin. These checks alone cannot establish CDC correctness.
The flow exempts the asynchronous control pins of the NIC TX/RX `sync_core`
and `sync_req` reset chains, the SoC power-on preset, and the optional CPU
boundary reset chains described below.

`core_clk_div4` is derived from the core clock, as on the X3, so the two are
related: both rise at time 0, and OpenSTA times the paths between them, as
Vivado does on the X3. The debug slice writer's crossing to the
program-loading port depends on that timing: its `dc_fifo` passes binary
pointers through synchronizers whose first stage must meet timing.

Hold `platform_top.i_rst` high for at least 20 `i_clk` cycles (five
`i_clk_div4` cycles), so that both sides of each `dc_fifo` clock their reset
registers while the other side is held in reset.

All core clocks run through reset: keep `i_clk`, `i_clk_div4` and, with a
separate CPU clock, `i_cpu_clk` running while system or power-on reset is
asserted. The core samples its resets on these clocks, so an edge that never
comes leaves state uninitialized. Power-on reset with a stopped CPU or CPU/4
clock is unsupported. This rule does not cover the NIC clocks, whose presence
`i_nic_tx_clk_ok` and `i_nic_rx_clk_ok` report, or TCK, which the TAP reset
below keeps parked.

**Soft reset.** SYSRESET and `ndmreset` reset only the core domain. The UART
receiver, its receive FIFO and the two MMIO FIFOs connect to `platform_top`
from outside, and `hw/rtl/frost.sv` resets them only with the external reset.
Characters and FIFO words that are queued when a soft reset arrives, and
characters received during it, reach the restarted program. This type-ahead is
intentional. A read removes its entry only if it takes effect before the edge
that raises `rst_core`. Any other read leaves the entry queued (see the
[SoC guide](../hw/rtl/soc_top/README.md)). A program that needs empty queues
reads the MMIO FIFOs until they are empty and clears the UART's through the
ns16550 FCR.

**External TAP reset.** With power-on reset inactive, `i_jtag_trst_n`
directly resets the rising-edge TAP state and falling-edge instruction
register. Assert it asynchronously. Release it 10–20 ns after TCK falls
and keep TCK parked low until at least 50 ns after that fall. The SDC
uses separate minimum and maximum delays from the falling edge of
`jtag_tck_io` and keeps recovery and removal checks at both edges.
The external controller must meet this window at the interface.
Power-on reset has its own synchronized release.

**NIC MAC asynchronous reset pins (`constraint.sdc`).** `asic/constraint.sdc`
enumerates eight MAC asynchronous reset pins (`u_tx_reset` and `u_rx_reset`,
each with two-stage `sync_core` and `sync_req`) and applies `set_false_path -to`
to all eight. Because the four `u_tx_reset` preset pins are cut rather than
bounded, the ASIC flow currently leaves TX reset assertion delay untimed and
unqualified; closing TX isolation in ASIC signoff requires an approved
`set_max_delay` bound (or an independently justified reset-width and
clock-relationship argument) followed by post-implementation physical review of
exception precedence, actual launch/capture clocks, endpoint cardinalities,
setup, hold, recovery, and removal.

For the other ports the flow assumes the same nominal external delay for
minimum and maximum timing, one fifth of their clock period. It times
the program-loading port on `core_clk_div4`, the raw transceiver data on the
NIC clocks, the JTAG pins on `jtag_tck`, and the other ports on `core_clk`.
These estimates do not include measured board delays or device-specific
min/max limits. The delays count from the clock as it arrives inside the design, as if a PLL
aligned the board's clock with a point inside the chip, or the logic beyond the ports shared the clock tree. Each interface clock
has an I/O copy, a generated
clock named after it with `_io` appended, defined at the clock pin of one
register at its interface, and each port's delay is set against its clock's
copy. The constraints traverse an interface port's combinational cone to
find registers, then select a clock pin carrying that interface's clock:

| Clock | Interface port | Registers searched |
| --- | --- | --- |
| `core_clk` | `o_ddr_axi_arvalid` | The DDR bridge's AXI read request register; with a separate CPU clock, `o_uart_rx_ready` selects the SoC UART instead |
| `core_clk_div4` | `i_instr_mem_wrdata[0]` | The program-loading ports of the memory macros |
| `nic_tx_clk` | `o_nic_tx_raw_data[0]` | The NIC's transmit gearbox |
| `nic_rx_clk` | `i_nic_rx_raw_data[0]` | The NIC's receive gearbox |
| `jtag_tck` | `i_jtag_tdi` | The TAP and debug transport's shift registers |

If several clock pins qualify, the first in full-name order is the
reference. The flow logs its choice and fails if the port is missing or no
register clock pin in that domain qualifies. No generated cell name is
required: synthesis can merge identical registers and keep either name.
For example, the TAP's BYPASS bit and IDCODE bit 31 capture zero and shift
in TDI together, so either register's name can survive their merger. The
SDC follows connectivity through that merger without preserving extra
hardware. A dual-clock macro contributes only the pin on the requested
clock.

The lookup relies on these properties of the current RTL and pinned ORFS
flow; clock membership alone would not establish them for another design:

1. OpenSTA's `get_cells -of_objects` expands a top-level port endpoint to
   every cell attached to its net. The default `o_ddr_axi_arvalid` fanin
   includes `i_ddr_axi_rst`, because
   [`cpu_axi_master.sv`](../hw/rtl/cpu_top/cpu_axi_master.sv) gates ARVALID
   with the external reset. On the synthesized design, that reset port
   attaches directly to two combinational cells, which have no register
   clock pins and therefore add no candidates. With `ASYNC_CPU_CLOCK=1`,
   the core reference instead uses `o_uart_rx_ready`, whose two startpoints
   are SoC registers on `i_clk`. None of the other four reference cones
   includes a top-level port endpoint. Thus port expansion cannot select
   an unrelated register in either supported configuration.
2. Lifting data endpoints to cells loses the association between a macro's
   data port and its clock. This matters only for `i_instr_mem_wrdata[0]`:
   it reaches the data memory's program-loading port, whose data and clock
   really are `din0` and `clk0 = i_clk_div4`, through
   [`soc_top.sv`](../hw/rtl/soc_top/soc_top.sv) and
   [`frost_sram_2rw.sv`](sram/frost_sram_2rw.sv). The query requests
   `core_clk_div4`, rejecting `clk1` on `core_clk`; the instruction-memory
   cone stops at its write-data register on `i_clk_div4`. The same input also
   reaches the debug slice writer's `mirror_word_q[0]` on `i_clk_div4`.
   The other five reference ports reach ordinary registers.
   A future reference driving only `din1` could incorrectly select `clk0`
   if queried for its domain; it would need a data-pin-to-clock check before
   reusing this lookup.
3. `is_register_clock` and clock membership do not distinguish a latch gate
   or an inverted clock from a rising-edge register clock. All six current
   reference cones end at rising-edge registers or SRAM clock pins fed by
   the non-inverted source clock, with no latch or inverted-clock candidate.
   In particular, `i_jtag_tdi`
   reaches the positive-edge shift registers in
   [`jtag_tap.sv`](../hw/rtl/cpu_and_mem/debug/jtag_tap.sv) and
   [`dtm_core.sv`](../hw/rtl/cpu_and_mem/debug/dtm_core.sv); traversal stops
   there, before the TAP's falling-edge instruction-update and TDO
   registers. Generating the I/O copies without `-invert` therefore
   preserves their edge sense.
4. Reset selection uses `all_registers -async_pins` and flattened RTL
   scopes under `soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc`
   and, in split mode, `soc.gen_clock_resets`. Each MAC direction has
   two release chains of two flops each, `soc.gen_soc_power_on.preset` has
   two flops, and split mode adds `soc.gen_cpu_power_on.preset` (two flops)
   plus four single-source CPU boundary reset pairs (`fabric_reset`,
   `debug_reset`, `sysreset_reset`, `ndmreset_reset`) with four five-flop
   chains each (`reset_a`, `reset_b`, `peer_a`, `peer_b`).
   The SDC requires ten pins in common-clock mode (eight NIC plus two
   power-on preset) and 92 pins in split mode (eight NIC, four power-on
   preset, and 80 pair pins). The synchronous paths to the CPU reset
   leaves stay timed. A partial match or hierarchy change stops synthesis.
   The flow preserves hierarchy only on `coherence_home_engine`, outside
   those scopes.

Changes to these cones or synthesis hierarchy must revisit those
assumptions. The fast SDC tests check all six reference ports against
`platform_top` and `soc_top`, and check that the reset scope still contains
the four conditional `cdc_reset_pair` instances.

After clock tree synthesis, a copy's edges arrive with the tree's delay to
its pin, and the paths through the ports are timed against the skew between
that pin and the registers they reach. Against the clock at the port, every
path to an output would lose the tree's whole delay, and the hold repair
would add as much in buffers in front of every input. Before clock tree
synthesis, while the clocks are ideal, a copy's edges are its clock's.
OpenSTA's `-reference_pin` option to `set_input_delay` would say the same,
but the OpenROAD build in the ORFS image crashes on any input delay that
uses it. Clock tree synthesis takes the nets of the clock ports as its
roots from `CTS_ARGS` in [`config.mk`](config.mk): from the SDC's clocks, it
would take each copy for a second clock on its master's net and stop.

The register at a copy's pin is clocked by the copy. In the tables of worst
slack by capture clock, in `summary.md` and the `paths` report, each copy
has its own row for the paths that it captures: those to the output ports
and to that register. The `paths` report's other tables count a copy's
paths as its clock's. The input exceptions cover `i_power_on_rst`, NIC
clock presence and PHY status. Successful execution can coexist with
negative setup or hold margins, outstanding detailed router markers or
unavailable metrics. Check the reports separately. The router count
excludes standalone layout DRC and antenna checks.

The data memory's macros clock their program-loading port with `i_clk_div4`
and their core port with `i_clk`, and the instruction memory's macros their
write port and their read port, as the X3's block RAMs do.

## Results with the SRAM macros

### Periodic full-flow runs

CI runs through floorplanning ([CI](#ci)). The following historical
snapshot used the earlier 128 KiB data RAM and clock exceptions. It
predates the current constraints and floorplan. The full run used
`./asic/orfs.py run --num-cores 8 --memory-limit 48 --target finish`
with the pinned `openroad/orfs:26Q3-705-gecb3cfdeb` image (`256 KiB` L2,
`3.103 ns` default core clock period, `PLACE_DENSITY_LB_ADDON=0.10`, and
`5.13 by 8.105 mm` die).

| Metric | Commit `15de5364e` (2026-11-21) |
| --- | ---: |
| Die area (`5.13 by 8.105 mm`) | `41.58 mm^2` (`41,578,600 um^2`) |
| Core area | `41.18 mm^2` (`41,176,200 um^2`) |
| SRAM macros | `97` (`19.00 mm^2` / `19,004,500 um^2`) |
| Standard cells, final | `1,635,946` (`3.00 mm^2` / `3,000,630 um^2`) |
| Utilization (total / standard-cell) | `53.4%` / `13.5%` |
| Nets / I/O pins | `1,776,453` / `4,499` |
| Total power (internal / switching / leakage) | `4.05 W` (`3.58 W` / `0.40 W` / `0.065 W`) |
| Worst IR drop (VDD / VSS) | `87.7 mV` / `76.4 mV` |
| Flow errors | `0` |
| Final GDS size | `1.74 GiB` (`1,864,028,834 B`) |
| Elapsed wall time (`8` threads, `48 GiB` limit) | `10 h 54 min 42 s` |

The `1,635,946` final standard cells comprise `987,288` multi-input
combinational cells, `247,024` sequential cells, `128,806` tap cells,
`122,053` timing-repair buffers, `96,425` clock buffers, `51,121` inverters,
and `3,229` clock inverters (excluding `4,358,359` fill cells). Worst VDD
voltage is `1.012 V` on a `1.10 V` supply (average drop `0.495 mV` on VDD,
`0.482 mV` on VSS).

IR drop is report-only. No value fails the flow until a trial of a stronger
power grid establishes a limit.

### Earlier comparison runs

These measurements predate the larger ingress FIFO and current floorplan;
their recorded die dimensions are retained below.

The 256 KiB L2 column uses the default `constraint.sdc` core clock and 16 threads,
with `PLACE_DENSITY_LB_ADDON=0.20` from an earlier `config.mk` rather than
the [Design](#design) table's 0.10.
The 2 MiB L2 column uses the X3's L2 size, with the instruction memory and
the MAC's frame and packet buffers mocked, at commit `3d8f3c7c5` without the
L1D's bimodal insertion from commit `e19d6bf58`. The mocked-memory column
uses commit `1a2378235`, before the caches became 4-way set-associative,
with every memory over 4,096 bits mocked and I/O delays counted from the
clock at its port.

| | Memories mocked | 2 MiB L2 | 256 KiB L2 |
| --- | ---: | ---: | ---: |
| Die | 1.89 by 1.89 mm, 3.58 mm^2 | 9.6 by 7.315 mm, 70.2 mm^2 | 5.13 by 6.105 mm, 31.3 mm^2 |
| SRAM macros | | 119, 49.0 mm^2 | 78, 17.1 mm^2 |
| Standard cells, final | 752,118, 1.46 mm^2 | 1,045,105, 1.78 mm^2 | 988,462, 1.83 mm^2 |
| Hold buffers from clock tree synthesis | 11,347 | 22,495 | 642 |
| Routed wire | 20.1 m | 68.6 m | 48.5 m |
| Detailed-route DRC errors | 0 | 0 | 0 |
| Worst IR drop on VDD | 49 mV | 193 mV | 88 mV |

The macros occupy 17.1 mm^2 of the 31.3 mm^2 die. The L2's eight data
macros take 5.1 mm^2, the instruction memory's twelve take 3.5 mm^2, and
the MAC's nine frame and packet macros take 1.55 mm^2. The logic fills the
band between the top macros and the instruction memory's row and the room
around the macros. The routed wire totals 48.5 m. Detailed routing
has no DRC errors. The worst IR drop is 88 mV on VDD and 65 mV on VSS.

## Finding the fmax

An aggressive target can help identify limiting register paths.
`--clock-period` sets the core clock period in ns with at most four decimals.
The [NIC FIFOs](#sram-macros) require `1.2412 < period < 31.03`. The
quarter-rate clock and the I/O delays follow it.
With a period shorter than the design reaches, ORFS's repair steps resize,
buffer, clone, and swap pins on the failing paths until no move helps. For a
register path whose launch and capture edges span f core periods, its slack
gives a minimum period of P - slack / f. The fmax estimate is the smallest
1 / (P - slack / f) across the reported register paths. The expression
1 / (period - WNS) applies only when those paths have a full core cycle.
OpenRAM reads launch on the falling edge and reach rising-edge registers
with half a cycle, so f is 0.5 for those core paths. Setup and hold repair
run at CTS and again after global routing.

The wrapper rejects periods outside the FIFO bounds. It marks runs
below the limiting Liberty periods as **characterization only**
in the log and both reports. The SoC data RAM requires 2.15 ns and the
CPU's L2 requires 2.149 ns. Both run on `core_clk` unless the CPU has
its own clock. Use `paths` to inspect one stage's setup paths.

```bash
./asic/orfs.py run --target grt --num-cores 16 --clock-period 2.2
./asic/orfs.py paths --stage place    # or floorplan, cts, grt, final
```

`paths` runs [`critical_paths.tcl`](critical_paths.tcl) in the ORFS image
with the parasitics and clocks of the stage's own report, logs OpenROAD to
`asic/build/logs/paths/`, and writes `asic/build/paths_<stage>.md`:

| Table | Contents |
| --- | --- |
| Capture clocks | Each clock's period (including generated frequency ratios), distinct endpoint pins, failing pins, signed worst setup margin and sum of negative margins |
| Paths between core clock registers | The qualifying register path with the smallest setup margin for each core clock pair and launch edge, and its estimated fmax |
| Core clock endpoints by block | The blocks whose registers have the worst core clock slack |
| Core clock paths by start and end block | Each endpoint's worst path, grouped by the blocks of its startpoint and endpoint, with its cells and notes on ports, the quarter-rate clock, and mocked memories |

An endpoint pin can appear in multiple path groups, for example for a
local path and a bounded crossing. The tables use the worst result per
capture clock and full pin, keeping different pins on one SRAM distinct.
The block tables combine `core_clk` with `core_clk_io`. A block is the first
four levels of the instance name, such as `cpu.hart.cpu_inst.u_tomasulo`.
In split mode these tables describe the SoC. The capture table also
includes `cpu_clk`. At floorplan the report uses ideal clocks and no
wire parasitics.

For the frequency estimate, OpenSTA starts at register clock pins,
including the registers on I/O copies, before ranking the paths. Each
launch domain, edge, and capture domain is searched separately, with one
path per group and endpoint. The report uses the first result ranked by
setup margin. The clock on each pin disambiguates dual-clock SRAMs. The
script reports empty edge combinations and rejects mismatched paths. The
estimate assumes fixed delays on register setup paths. Operating frequency
also depends on port paths, hold checks, FIFO bounds, SRAM minimum
periods, and paths on a separate CPU clock.

In `reports/nangate45/frost/base/`, `<database>_paths.tsv` holds one worst
path per endpoint per group. `<database>_register_paths.tsv` includes the
launch and capture edge times without latency. The pin-by-pin JSON dump
`<database>_worst_paths.json` selects the worst 100 paths across
`core_clk` and `core_clk_io` combined. `<database>_worst_paths.rpt` shows up to five
paths per group.

For a fixed RTL configuration the wrapper converts the core period from
ns to ps for ABC's `-D` argument. The pinned ABC script maps for delay
without using that target. In a previous comparison, the 1.6 ns build's
`1_synth.odb` matched the default build's byte for byte. The period steers
the steps after synthesis, which resize gates in the floorplan, weight the
global placement, and finish timing repair at clock tree synthesis.

### Results

Retain revision-specific area and cell-count results separately from
implementation-frequency studies, and evaluate mapping choices on a matching
netlist with representative memory structures alongside each run's
configuration.

## CI

CI checks that the design synthesizes to Nangate45's standard cells and the
SRAM macros and floorplans with them, with no via dropped from the power
grid. On `main`, the workflow runs after the
`CI` workflow finishes (whether `CI` passed or failed, but not when it was
cancelled) on the `CI` run's commit, so it does not compete with `CI` for
runners. On a pull request, adding the `run-asic` label runs the job in its
own workflow, [`.github/workflows/asic.yml`](../.github/workflows/asic.yml):
`./asic/orfs.py run --frost-image frost-dev:latest --target floorplan --memory-limit 75%`.
The initial floorplan is the only stage timing row expected in a fresh
CI summary. Neither `paths` nor a full run to GDS is scheduled here.
Fast Python runs only when the main CI workflow selects its full gate.
Adding `run-asic` does not require that job to pass. The separate MAC
synthesis test is excluded from Fast Python. A pull request's
run checks the commit that merges its head into `main`. The job's step
summary shows `summary.md`, and its `asic-flow-results` artifact holds the
logs, reports, and summary. A successful run requires nonempty synthesis
and floorplan metrics, synthesis statistics, the flow log, elapsed times
and summary. On failure the workflow keeps partial diagnostics.
Recent passing run steps took up to 3 h 20 m,
most of it in Yosys, which runs on one thread. A newer completed `CI` run on
`main` does not cancel a run in progress: the run finishes and the most
recently queued run waits behind it (GitHub keeps one pending run, so an
older pending run is canceled). A pull request keeps one run, on purpose:
adding the label again cancels the run in progress and starts a new one. To
run the job again after a later push, remove the label and add it again, or
start a manual run on the branch.

Yosys's recent peaks, in date order, approach the container's RAM limit:

| Commit | Result | Peak RAM (KiB) |
| --- | --- | ---: |
| `db0428f7d` | Passed | 11,824,352 |
| `aa49f0aeb` | Passed | 11,741,444 |
| `31ac54a1d` | Passed | 11,862,748 |
| `e9bd53603` | Passed | 11,956,032 |
| `e7efd1594` | Stopped for lack of memory | 12,009,324 |

The failed runner had no swap, while the last two passing runners had
3 GiB. The job now creates and enables an 8 GiB swap file at
`/mnt/frost-asic.swap` after freeing disk space; those passing jobs still
had 91 GiB of disk free after the flow. This adds room for growth beyond
the roughly 11.5 GiB RAM limit. Keeping `--memory-limit 75%` reserves about
3.8 GiB of the measured runner's 15.3 GiB for its own processes; raising
the limit would reduce that reserve for little growth margin. Swap setup
must succeed before the flow runs, and its step shows the active swap,
memory, and disk space.

Each step has a time limit of its own. The existing setup steps' limits
remain at least three times their earlier measured maxima, and swap setup
has a separate five-minute limit. Loading the Docker image has a 15-minute
limit. The run step keeps its 265-minute limit.
The longest of the recent passing steps, job `142624736508`, took
200 m 25 s, leaving 64 m 35 s (about 32%) for swapping and other growth.
This allowance has not been measured under heavier swapping. The job's
330-minute limit is the sum of the steps' limits and four minutes for the
runner's own setup and completion. The run step starts `orfs.py` with
`exec`, so that the signals with which the runner stops a step at its time
limit or on a cancellation reach it. The runner kills the step ten seconds
after its first signal, which leaves the flow's container if Docker has not
removed it by then: the next step removes every container with the label and
fails if Docker cannot, the job then logs its disk and memory use, and the
hosted machine is discarded after the job.

The rest of the flow, from placement to GDS, runs with `./asic/orfs.py run`
outside CI ([The whole flow](#the-whole-flow)); periodic full-flow snapshots
on `main` are recorded under
[Periodic full-flow runs](#periodic-full-flow-runs).

## The whole flow

An eight-thread run of `./asic/orfs.py run` at `a4bb297f5` took 19 hours
48 minutes from synthesis to GDS and used about 45 GiB of disk in
`asic/build`. It had 1,736,411 standard cells after synthesis. The
individual processes reached these peaks, rounded to 0.1 GiB.

| Stage | Peak RSS |
| --- | ---: |
| Synthesis | 15.4 GiB |
| Floorplanning | 7.4 GiB |
| Global placement | 22.5 GiB |
| Detailed placement | 18.7 GiB |
| Clock tree synthesis | 20.1 GiB |
| Global routing | 41.0 GiB |
| Detailed routing | 37.8 GiB |
| Final report | 51.6 GiB |

Allow room for other processes, the OS and design growth. The final
report alone came close to the container's 52 GiB RAM limit. The
step peaks and elapsed times depend on the design and host load.

Of the 9 hours 6 minutes in `5_1_grt`, `repair_design` took 6 hours
59 minutes and `repair_timing` another 65 minutes. The initial
`global_route` command took 14 minutes. With eight threads the step
averaged 1.4 CPUs (user plus system time divided by wall time).
Detailed routing averaged 7.1 CPUs. At `e8ba33147` the two repairs
together took 10 hours 41 minutes and the run reached detailed routing
after nearly 20 hours. Budget for the remaining steps separately.
On the completed run, detailed routing through GDS took another four
hours.

Pin access builds the detailed router's copy of the design. On an
earlier, smaller design this took 6 GiB including the database. The
global router added another 16 GiB for its grid, nets and routes while
the first copy was still in memory. Detailed routing held the 2.8 GiB
database, about 8 GiB of global routing data rebuilt by `detail_route.tcl`
to check that global routing finished, and its own copy of the design
with shapes, guides and routes. The final report held the database with
4.1 million fill cells, extracted parasitics, IR drop analysis and layout
images.

Detailed routing does its own pin access, since the repairs after global
routing add and move cells. Without those repairs, reusing global routing's
saved access points (`-no_pin_access`) cut its CPU time from 24,280 to
18,282 seconds with four threads and gave a byte-identical routed DEF.

## The ORFS image

[`orfs.py`](orfs.py) pins the image by digest:
`openroad/orfs:26Q3-705-gecb3cfdeb@sha256:6da005d1c3447799f7401215174196c75ba9ec7e28417624d0c20225f85d594c`.
It is the ORFS 26Q4 quarterly release, commit `ecb3cfdeb`, which Docker Hub
publishes under its `git describe` tag. It contains Yosys 0.68, OpenROAD
`c487fc70`, and KLayout 0.30.12; the frost image's Yosys 0.70 reads the same
sources. To update the image, recheck `detail_route.tcl`'s default
arguments, the platform's power grid, the PDN warning that `check-pdn`
matches and the netlist names that `place_synchronizers.tcl` matches, update
`ORFS_IMAGE` and the guards in `tests/test_asic_flow.py` as needed, and run
the whole flow.

The debug slice writer's `restart_sync_q` name lets the placement hook find
the two registers that sample the divided-clock reset. The ASIC tests check
placement using the register name from the RTL.
