# ASIC flow

This directory runs FROST through
[OpenROAD-flow-scripts](https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts)
(ORFS) on its Nangate45 platform: the FreePDK45 process with the Nangate
Open Cell Library. Yosys synthesizes `platform_top`; OpenROAD floorplans,
places, builds the clock trees, and routes it; KLayout writes the GDS.
OpenSTA reports timing after each stage. FreePDK45 is not a manufacturable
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
replacement state, become flip-flops. Memories larger than 4,096 bits
without a matching macro are mocked: each keeps a single row, built from
flip-flops. These include arrays read without a clock, such as the BTB tags,
the TAGE tables, and banks of the ROB and the INT RS. The MAC's registered
packet-length memory also lacks a matching macro. An ASIC would build
those asynchronous arrays from flip-flops or latches rather than SRAM.
Their area and the paths through them are therefore missing. The summary
lists the macros and every mocked memory with its dimensions.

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
./asic/orfs.py paths --stage grt          # report a stage's setup paths by block
```

The script needs Docker and the `frost` image (see the
[tooling guide](../docs/tooling.md)). Its first run pulls the ORFS image.
`--frost-image`, or `FROST_DOCKER_IMAGE`, names another frost image. Both
images run as the invoking user, with the checkout mounted at `/workspace`,
and everything the flow writes goes under `asic/build`, which git ignores.
`summary` reports the elapsed time and peak memory of each stage; the peak
counts RAM, not swap.

`--memory-limit` sets the RAM that the ORFS container may hold, in GiB or
as a percentage of the host's RAM, at least 6 MiB, Docker's smallest. Past
it, the container can use swap already enabled on the host. Docker's
`--memory-swap=-1` permits that swap; it does not create any. Without host
swap, the RAM limit is a hard ceiling. When the RAM limit and available
swap are exhausted, the kernel stops the flow, and `run` reports that the
flow ran out of memory. The container's processes have the highest
out-of-memory score, so that when the host runs out of memory, the kernel's
choice of a process to stop favors them over every process with a lower
score. While the flow runs, `run` logs a line every minute with the RAM and
swap in use, the container's share and limit, and the share of the last
minute that tasks waited for memory. The [CI job](#ci) sets the limit.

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

1. In the frost image, `orfs.py prepare` converts the NIC and MAC/PCS
   sources with sv2v as [`tests/test_run_yosys.py`](../tests/test_run_yosys.py)
   does, and writes the source list from [`hw/rtl/frost.f`](../hw/rtl/frost.f)
   and header directories to `asic/build/sources.mk`. The SRAM macros have
   no initial contents, and the synthesis view reads no memory images.
2. In the ORFS image, ORFS's Makefile runs the flow with
   [`config.mk`](config.mk). Make reruns only the stages whose input files
   changed since the last run. It does not track `config.mk`, so delete
   `asic/build` after changing the configuration, or rerun the affected
   stages with `--from`. Nor does it track the clock periods, so `run`
   refuses to continue a build made with another core clock period or CPU
   clock configuration. `--from` keeps the build's periods and refuses
   `--clock-period` and `--cpu-clock-period`, which take effect at synthesis.
3. `make elapsed` and the flow's metrics become `asic/build/summary.md`.

The stages follow ORFS's make targets: `grt` is global routing and `route`
is detailed routing. `--from` skips the first step and reruns every stage
from the one it names, whatever the files' timestamps, from the results of
the stage before it.

| Output in `asic/build` | Contents |
| --- | --- |
| `summary.md` | Core clock period, cell and macro counts and areas, worst slack for each clock, elapsed time and peak memory for each step, the SRAM macros, and the mocked memories |
| `paths_<stage>.md` | The setup report of `paths` for one stage |
| `orfs.log` | Output of both containers |
| `logs/nangate45/frost/base/` | A log and a metrics file for each step |
| `reports/nangate45/frost/base/` | Timing, DRC, and congestion reports, including `6_clock_slack.rpt` and the path tables of `paths` |
| `results/nangate45/frost/base/` | The netlists and OpenROAD databases of each stage, `6_final.gds`, and `6_final.spef` |

## Design

| Setting | Value |
| --- | --- |
| Top module | `platform_top`, with `ENABLE_CACHED_TIER=1` and `USE_BEHAVIORAL_DDR=0`, so the cached tier ends at the DDR AXI port, and `L2_CACHE_BYTES=262144`, a 256 KiB L2 where the X3's holds 2 MiB, which keeps the die and the memory that the flow's stages need smaller ([The whole flow](#the-whole-flow)); other parameters keep their defaults |
| Defines | `SYNTHESIS`, and `FROST_SRAM_MACROS` for the [SRAM macros](#sram-macros); not `FROST_XILINX_PRIMS`, so every block uses its portable version |
| Memories | Supported RAM wrapper shapes are SRAM macros. `SYNTH_MOCK_LARGE_MEMORIES=1`: memories over 4,096 bits without a matching macro keep one row; smaller ones become flip-flops |
| Die size | `DIE_AREA`: 5.13 by 8.105 mm; `CORE_AREA` leaves 15 um on each side. The core fits the macro placement |
| Macro placement | [`macro_placement.tcl`](macro_placement.tcl) (`MACRO_PLACEMENT_TCL`) |
| Pin placement | `PLACE_PINS_ARGS`: the die's left and right edges only, which pass the logic band |
| Power grid | The platform's, with [`sram_power.tcl`](sram_power.tcl) (`PRE_PDN_TCL`) connecting the macros' supply pins and [`check_power_grid.tcl`](check_power_grid.tcl) (`POST_PDN_TCL`) checking that everything placed reaches the grid |
| Placement density | `PLACE_DENSITY_LB_ADDON=0.10`: the initial target is the lower bound plus a tenth of the remaining room and 0.01, leaving whitespace for routing around the SRAM macros |
| Global placement | `GLOBAL_PLACEMENT_ARGS`: `-max_phi_coef 1.03`, which lets the density penalty grow more slowly than OpenROAD's 1.05 per iteration. At 1.05 the placement of the one-hart design diverges after about 470 iterations (the wirelength grows a hundredfold, reaches OpenROAD's 5,000-iteration limit, and takes hours); at 1.03 it converges in about 1,000. `run` stops the flow when the wirelength passes 30 times its first iteration's, or when OpenROAD reports its iteration limit (`GPL-1010`) |
| Clock tree synthesis | `CTS_ARGS`: ORFS's default arguments, with the clock ports' nets as the roots ([Timing constraints](#timing-constraints)) |
| Repairs after global routing | `SKIP_INCREMENTAL_REPAIR=1`: with 4 threads they add over two hours to global routing, 82 minutes of it repairing slew and capacitance over the routed wires and 49 the timing repair, and raise its peak memory from 15.6 to 21.1 GB; the repairs after placement and clock tree synthesis still run |
| Antenna repair after global routing | `SKIP_ANTENNA_REPAIR=1`: it finds nothing to repair, and the placement check after it needs 4.5 GB of memory |
| Antenna repair after detailed routing | `SKIP_ANTENNA_REPAIR_POST_DRT=1`: prevents diode insertion before another detailed routing call reuses pin access; the platform has no antenna diode cell, and the final antenna check still writes `reports/.../drt_antennas.log` |
| Detailed routing | `DETAILED_ROUTE_ARGS` replaces the script's defaults with `-droute_end_iter 64 -verbose 1 -drc_report_iter_step 5 -no_pin_access`, reusing global routing's saved access points; this requires all three repair skips above to stay 1 and `RECOVER_POWER` to stay at its default 0 so cells and placement stay unchanged |
| Equivalence check | `LEC_CHECK=0`: ORFS's formal check of the final netlist against synthesis needs over 40 GB of memory on this design |

[`canonicalize.tcl`](canonicalize.tcl) edits the elaborated design before
synthesis: it keeps the 10G receive parser's state encoding, as the Yosys
checks do. It preserves the coherence home engine's module boundary.
Yosys maps one engine definition and writes eight instances in the netlist;
OpenROAD links all eight instances into the design.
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
their own clocks, for `tdp_bram_dc_byte_en`. A memory of more than 4,096
bits whose depth and width are multiples of a macro's, with write-mask lanes
that the macro can build, becomes a grid of that macro: its high address
bits select a row of macros, and each column holds a slice of the word.
Other memories stay behavioral arrays, which synthesis builds from
flip-flops, or mocks above 4,096 bits. Without the define, the wrappers'
code is unchanged, and the FPGA build and the other simulations never read
these modules.

| Macro | Words x bits | Write mask | Size (um) | Read (ns) | Minimum period (ns) | Instances | Memories |
| --- | --- | --- | --- | ---: | ---: | ---: | --- |
| `sram_1w1r_4096x64_m8` | 4,096 x 64 | Bytes | 751.9 x 845.1 | 0.514 to 0.581 | 2.15 | 9 | L2 data, 1 row of 8; the NIC's transmit frame buffer, 1 macro |
| `sram_2rw_4096x64_m8` | 4,096 x 64 | Bytes, both ports | 752.5 x 859.4 | 0.514 to 0.581 | 2.15 | 4 | Data memory, 4 rows |
| `sram_1w1r_1024x64_m8` | 1,024 x 64 | Bytes | 416.5 x 436.5 | 0.378 to 0.445 | 1.65 | 16 | L1D data, 1 row of 4 in each way's bank |
| `sram_1w1r_1024x20` | 1,024 x 20 | | 274.5 x 261.3 | 0.310 to 0.377 | 1.40 | 8 | L1D tags and the hit path's copy of them, one each for each way |
| `sram_1w1r_1024x18` | 1,024 x 18 | | 253.5 x 260.7 | 0.302 to 0.369 | 1.37 | 4 | L2 tags, 1 row of 4 ways |
| `sram_1w1r_512x68` | 512 x 68 | | 436.7 x 245.7 | 0.384 to 0.451 | 1.67 | 17 | The NIC's 8,192-word receive FIFO and 512-word transmit FIFO |
| `sram_1w1r_128x64_m8` | 128 x 64 | Bytes | 248.6 x 143.5 | 0.308 to 0.376 | 1.39 | 16 | L1I data, 1 row of 4 in each way's bank |
| `sram_1w1r_8192x28` | 8,192 x 28 | | 665.7 x 877.4 | 0.466 to 0.533 | 1.97 | 4 | Instruction memory's cold banks, 2 rows in each parity's |
| `sram_1w1r_8192x4` | 8,192 x 4 | | 173.1 x 871.8 | 0.268 to 0.335 | 1.24 | 8 | Instruction memory's frontend-hot and compressed banks, 2 rows in each |
| `sram_1w1r_4096x8` | 4,096 x 8 | | 234.2 x 489.9 | 0.294 to 0.362 | 1.34 | 8 | The NIC's receive packet buffer, 1 macro per byte lane |

Read is the delay
from the read clock's falling edge to the read data in the macro's Liberty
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
- A macro completes a write half a write-clock period after the clock edge.
  The NIC's FIFOs use a word's read data only from two and a half
  read-clock periods after its write pointer leaves the write side, which
  covers that while the write clock's period is under five read-clock
  periods. The NIC's clocks keep their 6.206 ns period, twice the core
  clock's at the default target, so the receive FIFO, which the NIC writes
  and the core reads, needs a core clock period above 1.25 ns. The
  instruction memory takes its writes on the quarter-rate clock, so its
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

The registry's `sram_macros_*` benches build each wrapper with the
parameters of one of the design's memories and the macros' Verilog models,
check the grid of macros, and compare random reads and writes with a model
of the wrapper, including reads of the word being written where the macros
hold writes; the instruction memory's banks take writes on a clock a
quarter of the read clock's rate, as on the X3. The `*_sram_macros`
programs run `isa_test`, `ddr_test`, `ddr_exec_test`, and `nic_loopback` on
the SoC built from the macros. In
both, the X that a model drives for undefined read data becomes a random
value, as does a macro's read of the word that it writes in the same cycle,
so a user that depended on one would fail.

The standalone [Ethernet benches](../tests/net10g/README.md) also run their
TX, RX, and MAC/PCS integration cases with `FROST_SRAM_MACROS`, including
stalls, wraparound, rotated frames, and reset. Their clocks exercise the
macro models' falling-edge writes and delayed reads.

`tests/test_asic_macro_placement.py`, which CI's fast Python job runs,
elaborates `platform_top` as the flow does and checks, before any flow step,
that no RAM wrapper's memory of more than 4,096 bits falls back to an array
unless the test lists it (the BTB's two 512-row payload images and its update
memory, whose widths have no macro), that each macro has the instance count
of the table above, and that `macro_placement.tcl` places what elaboration
found. Allow a few minutes for this check. A memory that no macro matches,
such as a tag that gains a bit, fails there by name.
`macro_placement.tcl` itself stops with the name of a group that has no
macros, such as "no L1D tag macros".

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
concurrently increases memory pressure; use `--jobs` to limit concurrency.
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
blocks of two by two, and the data memory's four macros between them. The
band above it holds the instruction memory's twelve macros in a row: each
parity's cold, frontend-hot, and compressed banks side by side, two macros a
bank, the even parity at the left and the odd parity, in mirror order, at
the right. The top band holds the L1D data in the middle, a row of four
macros for each way; at its left the L1I data, arranged the same way, then
eight rows of two receive FIFO tiles, the transmit FIFO, and two rows
of four receive packet macros; and at its right the L1D tags, a row of four
with the hit path's copy in a second row, the L2 tags, and the transmit frame
macro. The 5.1 mm by 8.075 mm core retains an approximately 800 um logic band with
the larger ingress FIFO, and the script stops the flow if the core leaves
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
| `soc.data_memory` | `tdp_bram_dc_byte_en` | 16,384 x 64, byte lanes, two ports | 4 rows of 1 `sram_2rw_4096x64_m8` |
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
| `ittage_predictor` lookup and training copies | 12 | 128 | 46 |
| `tage_predictor` lookup and training copies | 16 | 512 | 16 |
| `tage_history` early-recovery and training copies | 2 | 64 | 337 |

## Timing constraints

[`constraint.sdc`](constraint.sdc) defines these clocks for the default
configuration:

| Clock | Port | Period | Source |
| --- | --- | --- | --- |
| `core_clk` | `i_clk` | 3.103 ns (322.265625 MHz), or `--clock-period` | The X3 CPU clock |
| `core_clk_div4` | `i_clk_div4` | Four core periods, 12.412 ns | The program-loading port's clock, a quarter of the CPU clock |
| `nic_tx_clk` | `i_nic_tx_clk` | 6.206 ns (161.1328125 MHz) | The X3 transceiver's TX user clock |
| `nic_rx_clk` | `i_nic_rx_clk` | 6.206 ns | The X3 transceiver's recovered RX user clock |
| `jtag_tck` | `i_jtag_tck` | 100 ns (10 MHz) | The JTAG TAP inside `platform_top` (`DEBUG_JTAG_TAP=1`) |

`--cpu-clock-period NS` enables `ASYNC_CPU_CLOCK` and creates `cpu_clk`
on `i_cpu_clk`. In that configuration, `core_clk` names the SoC clock on
`i_clk`, and its I/O reference is a register feeding the SoC UART's receive
ready output.
The CPU clock has no data ports. Clock tree synthesis includes `i_cpu_clk`.
The CPU, SoC and debug transport clocks belong to the same exception
group. Explicit maximum delays below the faster clock's period bound
Gray pointers and held handshake payloads in both CPU/SoC and CPU/TCK
directions, excluding clock-tree latency. Asynchronous control pins in the
RTL's `soc.gen_clock_resets` scope have false paths, selected by their
function rather than generated register names or library pin names.
Changing either clock configuration requires an empty build directory.

`core_clk_div4` is derived from the core clock, as on the X3, so the two are
related: both rise at time 0, and OpenSTA times the paths between them, as
Vivado does on the X3. The debug slice writer's crossing to the
program-loading port depends on that timing: its `dc_fifo` passes binary
pointers through synchronizers whose first stage must meet timing. The NIC's
TX and RX clocks and the JTAG clock are asynchronous to the core clocks and
to each other, and the RTL synchronizes those crossings with Gray-coded FIFOs,
two-flop synchronizers, and handshakes.

Inputs and outputs take a fifth of their clock's period outside the design:
the program-loading port on `core_clk_div4`, the raw transceiver data on the
NIC clocks, the JTAG pins on `jtag_tck`, and the other ports on `core_clk`.
The delays count from the clock as it arrives inside the design, as if a PLL
aligned the board's clock with a point inside the chip, or the logic beyond
the ports shared the clock tree. Each clock has an I/O copy, a generated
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
   cone stops at its write-data register on `i_clk_div4`. The other five
   reference ports reach ordinary registers rather than dual-clock macros.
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
4. The reset selector's literal `soc.gen_clock_resets.` prefix assumes
   flattened `.` hierarchy. The pinned ORFS synthesis defaults to
   `SYNTH_HIERARCHICAL=0`; [`config.mk`](config.mk) leaves that default, and
   [`canonicalize.tcl`](canonicalize.tcl) preserves hierarchy only on
   `coherence_home_engine`, outside the reset scope. Keeping hierarchy on
   `soc_top` or `cdc_reset_pair`, or enabling hierarchical synthesis,
   requires checking this selector again. A `/` replacing either literal
   dot in the prefix would leave it empty and stop with
   `CPU boundary reset pins are missing`. The literal dot also excludes
   sibling scopes such as `soc.gen_clock_resets_other`.

Changes to these cones or synthesis hierarchy must revisit those
assumptions. The fast SDC tests check all six reference ports against
`platform_top` and `soc_top`, and check that the reset scope still contains
the three conditional `cdc_reset_pair` instances.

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
paths as its clock's. The asynchronous levels (`i_power_on_rst`,
`i_jtag_trst_n`, the NIC's
clock-presence and PHY status inputs) are not timed. A missed target does
not stop the flow: ORFS's repair steps after synthesis work toward it, and
synthesis maps the same netlist for any target
([Finding the fmax](#finding-the-fmax)).

The data memory's macros clock their program-loading port with `i_clk_div4`
and their core port with `i_clk`, and the instruction memory's macros their
write port and their read port, as the X3's block RAMs do.

## Results with the SRAM macros

### Periodic full-flow runs

CI runs the flow through floorplanning ([CI](#ci)); the full flow to GDS
runs periodically on `main` with
`./asic/orfs.py run --num-cores 8 --memory-limit 48 --target finish`
using the pinned `openroad/orfs:26Q3-705-gecb3cfdeb` image (`256 KiB` L2,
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

### Earlier comparison runs

These measurements predate the larger ingress FIFO and current floorplan;
their recorded die dimensions are retained below.

The 256 KiB L2 column uses the default 3.103 ns core clock and 16 threads,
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
| Core clock latency, final | about 1 ns | 2.94 to 3.65 ns | 1.93 and 2.44 ns on the most-skewed path |
| Clock skew, final | 0.15 ns | 0.55 ns | 0.51 ns |
| Core clock setup WNS, final | 0.375 ns | -0.955 ns | -0.350 ns |
| Worst core path between registers, final | met | -0.955 ns | -0.350 ns |
| Core clock fmax estimate, final | | 199.5 MHz | 263.0 MHz |
| `core_clk_div4` setup WNS, final | 1.774 ns | 0.057 ns | 0.459 ns |
| Core clock hold WNS, final | 0.025 ns | -0.119 ns | -0.055 ns |
| Detailed-route DRC errors | 0 | 0 | 0 |
| Worst IR drop on VDD | 49 mV | 193 mV | 88 mV |

The macros occupy 17.1 mm^2 of the 31.3 mm^2 die. The L2's eight data
macros take 5.1 mm^2, the instruction memory's twelve take 3.5 mm^2, and
the MAC's nine frame and packet macros take 1.55 mm^2. The logic fills the
band between the top macros and the instruction memory's row and the room
around the macros. The routed wire totals 48.5 m. On the path with the most
setup skew, the core clock reaches the launching register 2.44 ns after its
pin and the capturing register 1.93 ns after it, 0.51 ns apart.

Between registers, the paths from the L1D's tag macros to its read-way
selection registers fail worst, by up to 0.350 ns. The data memory's macros
to `soc_top`'s local response register (`local_resp_data`) fail by up to
0.280 ns, the instruction memory's macros to that register by 0.231 ns,
and the BTB's payload tables to the PC controller by 0.079 ns. A macro
drives its read data 0.3 to 0.6 ns after the clock's falling edge, leaving
about 1 ns of the 3.103 ns cycle, less the clock skew, for the path to a
register. The worst path launches at 1.5515 ns and captures at 3.103 ns.
Its -0.349602125 ns slack gives a minimum period of 3.802204250 ns and an
estimated fmax of 263.0 MHz, using the saved final path report's unrounded
TSV slack. The L2 data macros' paths to their read registers meet setup
with at least 0.054 ns to spare.

The NIC TX clock has 1.061 ns of setup slack and 0.040 ns of hold slack;
RX has 2.252 ns and 0.018 ns. The quarter-rate and JTAG clocks and all I/O
clock copies also meet setup and hold. Clock tree synthesis inserts 642
hold buffers. The final design has 513 setup violations and 33 hold
violations, all on the core clock, with the worst hold slack at -0.055 ns.
The flow skips repairs after global routing, and the final design has
223 maximum-slew and 2,376 maximum-capacitance violations. Detailed routing
has no DRC errors. The worst IR drop is 88 mV on VDD and 65 mV on VSS.

## Finding the fmax

A target the design cannot meet shows how fast it can run and which paths
stop it. `--clock-period` sets the core clock period in ns, below 100 ns with
at most four decimals; the quarter-rate clock and the I/O delays follow it.
With a period shorter than the design reaches, ORFS's repair steps resize,
buffer, clone, and swap pins on the failing paths until no move helps. For a
register path whose launch and capture edges span f core periods, its slack
gives a minimum period of P - slack / f. The fmax estimate is the smallest
1 / (P - slack / f) across the reported register paths. The expression
1 / (period - WNS) applies only when those paths have a full core cycle.
OpenRAM reads launch on the falling edge and reach rising-edge registers
with half a cycle, so f is 0.5 for those core paths. The flow skips the
repairs after global routing, so clock tree synthesis is the last stage
that repairs timing in this configuration. Below 2.15 ns the 4,096 by 64
macros also miss their minimum period. `paths` reports the setup paths of
one stage's database:

```bash
./asic/orfs.py run --target grt --num-cores 16 --clock-period 2.2
./asic/orfs.py paths --stage place    # or cts, grt, final
```

`paths` runs [`critical_paths.tcl`](critical_paths.tcl) in the ORFS image
with the parasitics and clocks of the stage's own report, logs OpenROAD to
`asic/build/logs/paths/`, and writes `asic/build/paths_<stage>.md`:

| Table | Contents |
| --- | --- |
| Worst slack by capture clock | Endpoints, failing endpoints, WNS, and TNS of each clock |
| Paths between core clock registers | The worst path between registers for each pair of core clocks and launching edge, and the fmax it allows |
| Core clock endpoints by block | The blocks whose registers have the worst core clock slack |
| Core clock paths by start and end block | Each endpoint's worst path, grouped by the blocks of its startpoint and endpoint, with its cells and notes on ports, the quarter-rate clock, and mocked memories |

With an independent CPU clock, the core-clock tables describe the SoC
domain. The table of endpoints by capture clock includes `cpu_clk`.

A block is the first four levels of a register's instance name, such as
`cpu.hart.cpu_inst.u_tomasulo` for the out-of-order back end. The fmax
counts only paths between registers: the I/O delays are a fifth of the period
on each side of a port, so a port's slack shrinks faster than the period. The
tables behind the report are in `reports/nangate45/frost/base/`:
`<database>_paths.tsv` has the worst path to every endpoint,
`<database>_register_paths.tsv` the worst path for each pair of core clocks
and launching edge, including its launch and capture edge times without
clock latency, `<database>_worst_paths.json` the worst 100 core clock paths
pin by pin, and `<database>_worst_paths.rpt` the worst five paths of each clock.

Synthesis does not depend on the period. ORFS hands the period to ABC as a
delay target, but the ABC script it runs maps for delay without reading the
target, so every period gives the same netlist: the 1.6 ns build's
`1_synth.odb` matches the default build's byte for byte. The period steers
the steps after synthesis, which resize gates in the floorplan, weight the
global placement, and finish timing repair at clock tree synthesis.

### Results

These runs predate the SRAM macros: they used the RTL of commit `e6eb7a47`
with every memory over 4,096 bits mocked, I/O delays counted from the clock
at its port rather than from an I/O copy, eight threads each, and ORFS's
default repair settings, including the repairs after global routing, which
took 12 minutes at 1.6 ns; the 1.6 ns run took 2.7 hours through global
routing. The core
WNS, TNS, and failing endpoints are those of the core clock's endpoints, and
the fmax is that of the worst path between registers. A met target bounds the
fmax from below, since the repairs stop once a path meets it.

| Core period | Stage | Core WNS (ns) | Core TNS (ns) | Failing core endpoints | fmax (MHz) |
| --- | --- | ---: | ---: | ---: | ---: |
| 1.6 ns | Detailed placement | -0.620 | -94.4 | 982 | 450.3 |
| 1.6 ns | Clock tree synthesis | -0.510 | -54.3 | 2,231 | 474.0 |
| 1.6 ns | Global routing | -0.527 | -15.6 | 217 | 470.1 |
| 2.2 ns | Detailed placement | -0.227 | -23.7 | 130 | 448.3 |
| 2.2 ns | Clock tree synthesis | 0.005 | 0 | 0 | at least 455.6 |
| 2.2 ns | Global routing | 0.001 | 0 | 0 | at least 454.8 |
| 3.103 ns | Global routing | 0.453 | 0 | 0 | at least 377.3 |

The 2.2 ns run's worst core endpoint after placement is the program-loading
port's input to the data memory; its worst path between registers has -0.031
ns. Both over-constrained runs fail on the same path after placement, with
fmax estimates 2 MHz apart, and the 2.2 ns run meets its target after clock
tree synthesis, and after global routing with 0.001 ns to spare on that path.

| Stage | 3.103 ns cells | 3.103 ns area (um^2) | 2.2 ns cells | 2.2 ns area (um^2) | 1.6 ns cells | 1.6 ns area (um^2) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Synthesis | 704,111 | 1,357,860 | 704,111 | 1,357,860 | 704,111 | 1,357,860 |
| Detailed placement | 672,470 | 1,337,590 | 675,543 | 1,341,860 | 692,830 | 1,368,670 |
| Clock tree synthesis | 711,783 | 1,379,050 | 717,028 | 1,385,060 | 736,807 | 1,415,490 |
| Global routing | 712,593 | 1,380,190 | 717,615 | 1,385,960 | 737,252 | 1,416,420 |

Asking for 1.6 ns costs 3.5% more cells and 2.6% more area after global
routing than the default target, and 2.2 ns costs 0.7% and 0.4%.

### What limits the fmax

At 1.6 ns the worst path after every stage runs through the integer ALU's bit
count, Zbb's `cpop`: from the INT RS issue register that holds the operand,
through the population count and the result multiplexers, into the ALU
adapter's result register. Yosys merges the RTL's tree of small adders
(`cpop32` in `riscv_pkg.sv`) into a carry-save sum, and ORFS maps adders onto
the library's full-adder and half-adder cells before ABC runs (the platform's
`ADDER_MAP_FILE`), so ABC cannot restructure them. After global routing the
path passes through 14 of those cells, which take 1.43 ns of its 1.95 ns
between the registers. Both integer ALUs have it. Synthesized alone, the
64-bit count takes 1.21 ns through the full-adder cells and 0.82 ns when ABC
maps the same logic, which costs 15% more area.

The table gives the time each family needs, the core period less the slack of
its worst path, after global routing. These mocked-memory paths have a full
core cycle. The 3.103 ns run repairs a path only until it meets 3.103 ns, so
its column shows how each family comes out of synthesis and placement, and
the 1.6 ns column what the repairs reach.

| Family | Worst path | Cells at 1.6 ns | 3.103 ns run (ns) | 1.6 ns run (ns) |
| --- | --- | ---: | ---: | ---: |
| ALU bit count | INT RS operand to ALU adapter result | 26 | 2.42 | 2.13 |
| Multiplier, first stage | Multiplier operands to the 27 x 35 tile products | 32 | 2.26 | 1.86 |
| ROB to reservation stations | ROB head pointer to the INT RS dispatch-full flag | 28 | 2.35 | 1.67 |
| PC and fetch prediction loop | `fetch_pc_decoupled` PC to PC | 32 | 2.04 | 1.63 |
| Store queue early address repair | Repair immediate to `sq_address` | 31 | 2.00 | 1.59 |
| Wakeup to MEM RS payload | CDB valid to the MEM RS issue registers | - | 2.65 | 1.60 or less |
| Decoded queue to INT RS | RAT source address to INT RS source values | 24 | 2.16 | 1.54 |
| INT RS wakeup to MUL RS | CDB tag to MUL RS issue registers | 21 | 1.97 | 1.38 |
| L2 response to L1 MSHR | L2 MSHR response to L1 MSHR state | 19 | 1.40 | 1.32 |
| Data memory read to load queue | Data memory read register to LQ data | 14 | 1.07 | 0.97 |

One family holds the fmax back. The multiplier's first stage comes next:
`dsp_tiled_multiplier_unsigned` splits the product into 27 x 35 tiles that
the X3 maps to DSP48E2 slices, and here each tile is a gate-level multiplier.
After those two, the rest of the core comes within 0.07 ns of the 1.6 ns
target: after global routing, 217 core endpoints fail, 96 of them in the ALU
adapters and the multiplier, and the worst path between registers among the
rest needs 1.67 ns. That says the pipeline stages are close to one another
apart from the arithmetic; it does not say the rest of the core tops out near
600 MHz, since the repairs stop working on a path once it meets the target.
The worst path at the default target, from the CDB through the MEM RS's
wakeup and select to its payload read, needs 2.65 ns there and meets 1.6 ns
here, so sizing and buffering fix it; the bit count needs 2.42 ns at the
default target and comes down only to 2.13 ns. The worst 200 paths between
registers after global routing have a median of 34 cells, 7 of them buffers
or inverters.

The full-adder cells decide the bit count's place at the top. A third 1.6 ns
run with the platform's adder map turned off (`ADDER_MAP_FILE` empty in
`config.mk`, so that ABC maps the adders too), taken through clock tree
synthesis, reaches 505.8 MHz there instead of 474.0, and its bit count needs
1.61 ns instead of 2.11. The multiplier's first stage limits that build at
1.98 ns, and the FP shim, the store queue's early address repair, pre-decode
to decode, and the NIC's MAC follow within 0.15 ns, each about 0.2 ns slower
than with the full-adder cells; 2,692 core endpoints fail after clock tree
synthesis instead of 2,231. That build has 1.2% more cells after synthesis
and 0.6% less area. Without the full-adder cells, then, no single family
stands out, but the families behind the multiplier are slower.

### What the mocked memories hide

Each mocked memory is one row of flip-flops, so these timings leave out what
the memories cost. A synchronous read in these runs is a flip-flop feeding
the read register, where an SRAM macro puts its output; the paths after
those read registers had room at 1.6 ns: 0.63 ns from the data memory's read
register to the load queue, and 0.99 ns from the L1 data array's. With the
SRAM macros, the paths from the L1D's tags to its read-way selection
registers fail worst at the X3's clock, and with the X3's 2 MiB L2, those
from the L2 data
([Results with the SRAM macros](#results-with-the-sram-macros)).

The shallow arrays that the threshold also catches are distributed RAMs,
read without a clock, which the X3 builds from LUTs: the BTB and TAGE tables,
the ROB's allocation banks, the INT RS's branch payload banks, the decoded
queue, and the load queue's L0 data. Mocking removes their read multiplexers
and the address paths into them; the ROB's value banks and the other arrays
of 4,096 bits or less keep theirs. In this library, a 256 x 55 flip-flop
array like a BTB tag table takes 0.48 ns from its read address to its data
before wiring, and a 512 x 14 TAGE table 0.50 ns. The PC loop reads the BTB
and TAGE tables, so this flow understates the X3's worst family: here the path
from the BTB update table's row to the PC needs 1.40 ns, and a real table adds
its read in front.

The paths that end at a mocked row are timed (the worst, a write to the L0
data RAM, has 0.12 ns of slack at 1.6 ns), but not the write decoders, banking,
and ports that real memories add, and real memories would change placement
and congestion around them. The worst port path at 1.6 ns, a register to
`o_fifo0_wr_en` with its 0.32 ns output delay, misses by 0.11 ns, and the
paths that cross to or from `core_clk_div4` have at least 0.29 ns of slack.
All of these numbers use the typical corner without derating or clock
uncertainty, and global routing's parasitics.

### Compared with the X3

The X3's critical families are the PC and fetch prediction loop, INT RS
wakeup to the MUL RS, the data memory read to the load queue, the ROB's values
to the reservation stations, the store queue's early address repair, the
decoded queue to the INT RS, and the L2 response to the L1 MSHR, all in the
table above.
Here the repairs bring five of them to between 1.32 and 1.67 ns: the ROB to
the reservation stations, the early address repair, the decoded queue (whose
four-entry packet array is mocked, leaving out a small read multiplexer),
INT RS wakeup, and the L2 response. The two families that set the ASIC fmax
are arithmetic, which the X3 builds from carry chains and DSP slices, so the
results are consistent with FPGA-shaped arithmetic becoming expensive in this
mapping. The PC loop reads the BTB and TAGE tables, which the flow still
mocks, so it cannot rank that family until real arrays replace the mocks.

## CI

CI checks that the design synthesizes to Nangate45's standard cells and the
SRAM macros and floorplans with them. Every push to `main`, and a pull
request when the `run-asic` label is added to it, runs one job of its own
workflow, [`.github/workflows/asic.yml`](../.github/workflows/asic.yml):
`./asic/orfs.py run --target floorplan --memory-limit 75%`. A pull request's
run checks the commit that merges its head into `main`. The job's step
summary shows `summary.md`, and its `asic-flow-results` artifact holds the
logs, reports, and summary. Recent passing run steps took up to 3 h 20 m,
most of it in Yosys, which runs on one thread. A push to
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
has a separate five-minute limit. The run step keeps its 265-minute limit.
The longest of the recent passing steps, job `142624736508`, took
200 m 25 s, leaving 64 m 35 s (about 32%) for swapping and other growth.
This allowance has not been measured under heavier swapping. The job's
320-minute limit is the sum of the steps' limits and four minutes for the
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

`./asic/orfs.py run` takes the design from synthesis to GDS. The routing
stages and the final report need more memory than synthesis:

| Stage | Peak memory |
| --- | ---: |
| Synthesis | 10 to 11 GiB |
| Floorplanning | 6 GiB |
| Global placement | about 18 GiB |
| Detailed placement, clock tree synthesis | about 16 GiB |
| Global routing | 24 GiB |
| Detailed routing | 28 GiB or more |
| Final report | 35 GiB or more |

Detailed routing reached 28 GiB in the first 40% of its first iteration, and
the final report 35 GiB in its IR drop analysis, where their measurements
stopped; runs with 43 GiB and 51 GiB of RAM and swap together completed
them. For planning, take the whole flow to need about 50 GiB of RAM, between
the largest peak measured and the RAM and swap with which the final report
completed; a machine with 64 GiB has room for it. The flow also needs about
40 GiB of disk for `asic/build`. With four threads it takes about fifteen
hours: synthesis with floorplanning about two and a half, placement about
two, clock tree synthesis one to one and a half, global routing about two,
detailed routing about five and a half, and the GDS with the final report
about one and a half. Detailed routing keeps the threads busy for most of
its time and runs faster with more of them; synthesis runs on one thread for
most of its time.

Global routing's pin access step builds the detailed router's copy of the
design, 6 GiB with the database, and keeps it while the global router adds
its grid, nets, and routes, 16 GiB more, for the parasitics and the timing
report that follow. Detailed routing holds the 2.8 GiB database, the global
router's grid, nets, and routes, about 8 GiB, which `detail_route.tcl`
rebuilds to check that global routing finished and keeps through the step,
and its own copy of the design with its shapes, guides, and routes. The
final report holds the database with its 4.1 million fill cells, the
extracted parasitics, the IR drop analysis, and the layout images.

Detailed routing reuses the pin access saved in the global routing database.
On the same 256 KiB input with four threads, `-no_pin_access` cut its CPU
time from 24,280 to 18,282 seconds, about 25%, and produced byte-identical
routed DEF with no DRC or antenna violations.

## The ORFS image

[`orfs.py`](orfs.py) pins the image by digest:
`openroad/orfs:26Q3-705-gecb3cfdeb@sha256:6da005d1c3447799f7401215174196c75ba9ec7e28417624d0c20225f85d594c`.
It is the ORFS 26Q4 quarterly release, commit `ecb3cfdeb`, which Docker Hub
publishes under its `git describe` tag. It contains Yosys 0.68, OpenROAD
`c487fc70`, and KLayout 0.30.12; the frost image's Yosys 0.70 reads the same
sources. To update the image, recheck `detail_route.tcl`'s default arguments
and the pin access assumptions, update `ORFS_IMAGE`, `DETAILED_ROUTE_ARGS`,
and the guard in `tests/test_asic_flow.py` as needed, and run the whole flow.
