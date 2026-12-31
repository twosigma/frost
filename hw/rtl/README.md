# FROST RTL

FROST's single-hart RV64GCB out-of-order CPU, memory system, and peripherals
are written directly in synthesizable SystemVerilog. The vector configuration
adds V. The CPU schedules with Tomasulo's algorithm,
decodes, renames, and commits up to two instructions per cycle, and runs
M, S, and U modes with Sv39 virtual memory.
Around it sit 256 KiB of on-chip BRAM, a three-cache hierarchy over a
configurable DDR aperture, an APLIC, a RISC-V debug module, and a 10GBASE-R
NIC.

The RTL is portable. Defining `FROST_XILINX_PRIMS` selects explicit Xilinx
primitives in a few modules. `FROST_RVFI_DII`, for simulation only, builds
the [TestRIG](../../verif/testrig/README.md) variant, which runs an injected
instruction stream and reports every retired instruction. Board integration
lives in `boards/` and `fpga/`, and `frost.f` lists every source in
compilation order.

## Top-Level Shape

The [CPU and system architecture diagram](../../docs/diagrams/frost-architecture.svg)
shows the datapath, translation, memory tiers, MMIO, and debug interfaces.
The [cache hierarchy diagram](../../docs/diagrams/cache-hierarchy.svg) shows
both the coherent CPU cache hierarchy and the line-cache hierarchy used by the
component benches.

`frost.sv` wraps `platform_top` with reset synchronization, UART clock
crossings, and MMIO FIFOs. `platform_top` connects the reusable
[cpu_top](cpu_top/README.md) to the FROST [soc_top](soc_top/README.md) through
one AXI4 master and an optional coherent-agent ingress. `cpu_top` contains the
pipeline, MMUs, caches and memory-system logic, as one hart (`frost_hart`)
and the shared L2 and AXI master below it (`frost_cluster_memory`). `soc_top`
owns low BRAM, peripheral registers, timers/APLIC, debug transport, NIC, DMA
and the DDR connection. `i_clk` runs SoC logic; `i_clk_div4` runs UART and
programming logic. With the default `ASYNC_CPU_CLOCK=0`, the CPU also uses
`i_clk`. With `ASYNC_CPU_CLOCK=1`, `i_cpu_clk` runs the CPU, coherent bridge,
IMSIC decoder and Debug Module. AXI asynchronous FIFOs and control
synchronizers in `soc_top` connect those domains. The standalone CPU has
one clock; its integrating wrapper owns clock crossings.

| Stage | Main files | Role |
|-------|------------|------|
| IF | `cpu_and_mem/cpu/if_stage/` | 64-bit fetch window, branch prediction, instruction alignment |
| PD | `cpu_and_mem/cpu/pd_stage/` | Compressed-instruction decoding and early branch redirects |
| ID | `cpu_and_mem/cpu/id_stage/` | Decode and prepare up to two instructions for dispatch |

The back end has a 32-entry ROB, separate integer and FP rename tables, four
reservation stations, load and store queues, and two result-broadcast lanes.
The integer station issues to two ALUs, and branches use the first; the other
stations issue one operation per cycle. See the
[CPU guide](cpu_and_mem/cpu/README.md) for the front end and
branch prediction, and the [Tomasulo guide](cpu_and_mem/cpu/tomasulo/README.md)
for scheduling, execution, and commit.

Sv39 translation uses a 16-entry ITLB, a 16-entry DTLB backed by a 256-entry
S1 4 KiB translation cache in the data MMU, a 2,048-entry second-level TLB
with a 32-entry superpage side array, and one read-only page-table walker
shared by both MMUs, with 4 KiB, 2 MiB, and 1 GiB pages.
Software manages the accessed and dirty bits (Svade): an access that needs
one set raises a page fault. `satp.ASID` is nine bits wide, and TLB entries
carry their ASID and the leaf's global bit, so a `satp` write that changes
only the ASID keeps the entries and `sfence.vma` flushes by address, by ASID,
or both. A `satp` write that changes the root under one ASID flushes every
entry.

## Supported RISC-V Extensions

G comprises IMAFD, Zicsr, and Zifencei. The table covers the integer-pointer
ISA, the optional vector unit, and privilege modes. See the
[RVY design](../../fpga/README.md#rvy-design) for the CHERI extensions,
[advertised ISA](../../linux/README.md#advertised-isa) for device-tree
properties, and [profile strings](../../verif/README.md#profile-strings)
for compiler options.

| Extension        | Description                                    |
|------------------|------------------------------------------------|
| **RV64I**        | Base 64-bit integer instruction set |
| **M**            | Integer multiply/divide                        |
| **A**            | Word and doubleword atomic memory operations (LR/SC and AMO) |
| **F**            | Single-precision floating-point (32-bit)       |
| **D**            | Double-precision floating-point (64-bit)       |
| **Zfh, Zfhmin**  | Half-precision floating-point (16-bit), and its subset of loads, stores, moves and conversions to and from single and double precision |
| **Zfbfmin**      | Scalar BF16 conversions to and from single precision (`fcvt.s.bf16`, `fcvt.bf16.s`). Enabled by default. Set `FROST_ZFBFMIN=0` to opt out, also setting `FROST_VECTOR_ZVFBFWMA=0` on vector builds. |
| **Zfa**          | `fli`, `fminm`/`fmaxm`, `fround`/`froundnx` and `fleq`/`fltq` at half, single and double precision, and `fcvtmod.w.d` |
| **C**            | Compressed instructions (16-bit encodings) |
| **Zcb**          | Compressed byte/halfword loads and stores, `c.zext.*`, `c.sext.*`, `c.not`, `c.mul`, expanded at instruction fill |
| **Zcmop**        | Compressed may-be-operations `c.mop.n`, which write no register |
| **B**            | Bit manipulation (B = Zba + Zbb + Zbs)         |
| **V**            | Vector extension (ELEN 64). X3 has VLEN 256 bits. VCU118 vector builds support VLEN 128, 256, or 512 bits (default 256). Integer, fixed-point, floating-point, mask and permutation instructions and every vector load and store form. |
| **Zvfhmin**      | Vector half-precision floating-point conversions (`vfwcvt.f.f.v`, `vfncvt.f.f.w`) |
| **Zvfh**         | Vector half-precision floating-point arithmetic, compares, reductions, moves and conversions at SEW 16 |
| **Zvfbfmin**     | Vector BF16 conversions to and from single precision (`vfwcvtbf16.f.f.v`, `vfncvtbf16.f.f.w`). Enabled by default on vector builds (`FROST_VECTOR_ZVFBFMIN=0` with `FROST_VECTOR_ZVFBFWMA=0` opts out). |
| **Zvfbfwma**     | Vector BF16 widening fused multiply-accumulate (`vfwmaccbf16.vv`, `vfwmaccbf16.vf`). Enabled by default on vector builds (`FROST_VECTOR_ZVFBFWMA=0` opts out). |
| **Zvbb, Zvkb**   | Vector basic bit-manipulation (`vandn`, `vbrev`, `vbrev8`, `vrev8`, `vclz`, `vctz`, `vcpop`, `vrol`, `vror`, `vwsll`) and its cryptography subset (`Zvkb`) |
| **Zvbc**         | Vector carry-less multiplication (`vclmul`, `vclmulh`) at SEW 64 |
| **Zvkned**       | Vector AES encryption/decryption rounds and key schedules (`vaes*`) |
| **Zvknha, Zvknhb** | Vector SHA-256 (SEW 32) and SHA-512 (SEW 64) compression and message schedules (`vsha2*`) |
| **Zvkg**         | Vector GCM/GMAC carry-less multiply-accumulate (`vghsh.vv`, `vgmul.vv`) |
| **Zvkt**         | Data-independent execution latency for the Zvkt vector instructions |
| **Zvkn, Zvknc, Zvkng** | Vector NIST cryptography suites (`Zvkn` = `Zvkned` + `Zvknhb` + `Zvkb` + `Zvkt`, `Zvknc` = `Zvkn` + `Zvbc`, `Zvkng` = `Zvkn` + `Zvkg`) |
| **Zvdot4a8i** | Vector packed 4x8-bit integer dot products with 32-bit accumulation at SEW 32 (formerly `Zvqdotq`), following version 0.7 of the draft specification. The `vdot4a*` mnemonics share encodings with the earlier `vqdot*` mnemonics. |
| **Zvvmtls, Zvvmttls** | Order-preserving and transposing vector tile loads and stores (`vmtl.v`, `vmts.v`, `vmttl.v`, `vmtts.v`) |
| **Zvvi16i32mm, Zvvi8i32mm, Zvvi4i32mm** | Integer matrix multiply-accumulate with 32-bit results (`vwmmacc.vv`, `vqmmacc.vv`, `v8wmmacc.vv`) |
| **Zvvbf16fp32mm** | BF16 matrix multiply-accumulate with FP32 results (`vfwmmacc.vv`) |
| **Zicsr**        | CSR access instructions                        |
| **Zicntr**       | Base counters (cycle, time, instret)           |
| **Zihpm**        | Performance counters `hpmcounter3`-`10`, gated by `mcounteren`/`scounteren` |
| **Zifencei**     | Instruction fence                              |
| **Zicond**       | Conditional zero                               |
| **Zbkb**         | Bit manipulation for crypto                    |
| **Zbc**          | Carry-less multiplication (clmul, clmulh, clmulr) |
| **Zbkc**         | Carry-less multiplication for crypto (clmul, clmulh) |
| **Zbkx**         | Crossbar permutations of nibbles and bytes (xperm4, xperm8) |
| **Zihintpause**  | Pause hint for spin-wait loops                 |
| **Zihintntl**    | Non-temporal locality hints (`ntl.*`, `c.ntl.*`), retired as no-ops |
| **Zimop**        | May-be-operations `mop.r.n`/`mop.rr.n`, which write zero to rd |
| **Zawrs**        | `wrs.nto`/`wrs.sto` retire at once. `wrs.nto` traps below M with `mstatus.TW` set |
| **Zicboz**       | Cache-block zero (`cbo.zero`, 64-byte blocks of cached DDR and low BRAM) |
| **Zicbom**       | Cache-block management for 64-byte blocks of coherent DDR through cacheable, NC, or IO mappings. Every permitted `cbo.inval` executes as `cbo.flush` at every privilege, so `cbo.clean`, `cbo.flush` and `cbo.inval` all write dirty coherent data back to DDR before completing, and `cbo.flush` and `cbo.inval` evict coherent data copies. Below M-mode, the applicable `menvcfg.CBIE` and `senvcfg.CBIE` fields gate legality (`00` traps, `10` stores `00`, and `01` and `11` are permitted and read back as written). On systems with a coherent DDR cache, CPU and device accesses to DDR share L2. Non-cacheable and I/O reads of DDR can hit there. Writing dirty data back on `cbo.inval` preserves an NC/IO store or coherent device write held in L2. The device tree declares `riscv,cbom-block-size = <64>`. Instruction-cache synchronization uses `fence.i`. |
| **Zicbop**       | Cache-block prefetch hints (`prefetch.i/r/w`), executed as no-ops |
| **Machine Mode** | M-mode privilege (mret, wfi, ecall, ebreak)    |
| **Supervisor Mode** | S-mode privilege, trap delegation, Sv39 virtual memory, Sstc timers |
| **Smaia, Ssaia** | AIA CSRs and machine/supervisor IMSIC files with 63 identities |
| **Smstateen, Ssstateen** | Machine state-enable controls for supervisor environment, AIA and state-enable CSRs. `sstateen0`–`sstateen3` are read-only zero without RVY. With RVY, `mstateen0.TIDC` and `sstateen0.TIDC` (bit 3) are writable, and `sstateen0.TIDC` reads zero and writes store zero while `mstateen0.TIDC` is zero. |
| **Sscofpmf**     | HPM counter overflow (OF, `scountovf`, local counter-overflow interrupt 13) and MINH/SINH/UINH privilege filtering on counters 3..10 |
| **Ssnpm**        | With MXR clear, `senvcfg.PMM` selects PMLEN 0, 7 or 16 for effective U-mode data accesses, including MPRV with MPP=U. Scalar loads, stores, AMOs, LR/SC, CBOs and vector element accesses replace the top PMLEN address bits by sign extension under Sv39 or zeros under Bare. MXR disables masking. Instruction fetch ignores PMM. In the hybrid RVY build it applies in integer pointer mode only, ahead of the `ddc` check. The purecap RVY build has no pointer masking and `senvcfg.PMM` reads zero. |
| **Supm**         | U-mode pointer masking supplied by Ssnpm and exposed by the pinned Debian 7.3 Linux kernel (`CONFIG_RISCV_ISA_SUPM`) through `prctl(PR_SET_TAGGED_ADDR_CTRL)` |
| **Sstvala**      | An illegal-instruction exception writes the faulting instruction's bits to `mtval` or `stval`, zero-extending a compressed instruction's 16 bits. An instruction or data access fault, misaligned fault, or page fault writes the faulting virtual address, including access faults from failed bus responses. |
| **Ssu64xl**      | UXLEN is 64. `mstatus.UXL` and `sstatus.UXL` read 2 and cannot change. |
| **Svade**        | Software-managed accessed and dirty bits. An access that needs one set raises a page fault. |
| **Svinval**      | Fine-grained address-translation cache invalidation (`sinval.vma`, `sfence.w.inval`, `sfence.inval.ir`) |
| **Svnapot**      | For 64 KiB NAPOT leaf PTEs (N = 1, PPN[3:0] = 1000 at level 0), each page translates with PPN[3:0] = VA[15:12] and fills the TLBs as a 4 KiB entry. Every other N encoding is a page fault. |
| **Svpbmt**       | With `menvcfg.PBMTE` enabled, PTE bits 62:61 select the memory type. Scalar NC and IO loads issue uncached at the ROB head. Interrupts and debug halts wait for an accepted IO load to retire. They can interrupt and replay an NC memory load. DDR mappings require a configured alias into the coherent DMA port. On systems with a coherent DDR cache, CPU and device accesses to DDR share L2. Non-cacheable and I/O reads of DDR can hit there. The X3 and VCU118 maps configure an alias, above 4 GiB on VCU118. Device mappings need none. AMO/LR/SC, `cbo.zero` and fetch on NC or IO pages are access faults. |
| **Svvptc**       | A PTE changed from invalid to valid becomes visible to the walker within a bounded time without `sfence.vma`. An access right after the store can still take a page fault and must be retried. Every other translation-affecting change whose new value must be observed needs `sfence.vma` ([details](cpu_and_mem/cpu/README.md#ordering-page-table-stores)) |
| **Zic64b, Ziccif, Ziccrse, Ziccamoa, Zicclsm, Za64rs, Zkt, Ssccptr, Sstvecd, Sscounterenw** | RVA22 profile properties: 64-byte cache blocks, instruction fetch, LR/SC, AMOs and misaligned loads and stores in cached memory (performed in hardware by default on the X3 and VCU118), reservation sets of at most 64 bytes, data-independent latency for the Zkt instructions, page-table walks of cached memory, direct-mode `stvec`, and a writable `scounteren` bit for each counter that is not read-only zero. |
| **User Mode**    | U-mode privilege and system calls |

## Directory Map

| Path | Purpose |
|------|---------|
| `frost.sv`, `frost.f` | SoC wrapper and RTL source list |
| `platform_top.sv` | FROST CPU/SoC composition |
| `cpu_top/` | Standalone CPU: one hart (`frost_hart.sv`), the shared L2 and outgoing AXI master (`frost_cluster_memory.sv`), and their composition (`cpu_top.sv`) |
| `soc_top/` | FROST memory, peripheral and debug integration |
| `cpu_and_mem/` | Shared pipeline and platform component implementations |
| `cpu_and_mem/imem_predecode.sv` | Low-BRAM instruction memory with optional fetch metadata |
| `cpu_and_mem/low_bram_fetch_presenter.sv` | Fixed-latency TestRIG and unit-bench fetch presenter |
| `cpu_and_mem/fetch_provider.sv` | Cached and uncached instruction fetch buffers |
| `cpu_and_mem/dma_test_engine.sv`, `dma_test_engine_axi.sv` | Coherent DMA copy/fill engine, and its AXI4 master |
| `cpu_and_mem/hang_triage.sv` | UART diagnostics for hardware hangs (`ENABLE_HANG_TRIAGE=1`; default 0) |
| `cpu_and_mem/memory_error_unit.sv` | DDR ECC and bus-error reporting peripheral |
| `cpu_and_mem/debug/` | JTAG transport and RISC-V debug module |
| `cpu_and_mem/cpu/cpu_ooo/` | CPU integration and pipeline control |
| [cpu_and_mem/cpu/tomasulo/](cpu_and_mem/cpu/tomasulo/README.md) | Dispatch, ROB, rename tables, queues, and functional-unit adapters |
| `cpu_and_mem/cpu/{if_stage,pd_stage,id_stage}/` | Front-end pipeline stages |
| `cpu_and_mem/cpu/mmu/` | Sv39 TLBs and hardware page-table walker |
| `cpu_and_mem/cpu/misaligned/` | Hardware misaligned-access engine (`ma_engine.sv`, `ma_pkg.sv`) |
| `cpu_and_mem/cpu/csr/`, `cpu_and_mem/cpu/control/trap_unit.sv` | Privileged state, exceptions, and interrupts |
| `cpu_and_mem/cpu/wb_stage/generic_regfile.sv` | Integer and FP register files |
| `cpu_and_mem/cpu/ex_stage/` | ALU, multiply/divide, FPU, and branch execution |
| `cpu_and_mem/cpu/vector/` | RV64V vector unit (control, legality, register file, execution units, VMT, and VMU) |
| [lib/cache/](lib/cache/README.md) | Coherent L1 caches in `coherent_hart_cache.sv`, the shared L2 home in `coherence_home.sv`, DDR bridge, and simulation DDR model |
| [lib/axi/](lib/axi/README.md) | AXI4 DMA interconnect, coherent ingress bridge, register slices and AXI4-Lite register bridge |
| `lib/` | RAM, FIFO, and clock-domain-crossing primitives; `line_align.sv`, which moves an access between register order and a pair of cache lines |
| [peripherals/imsic/](peripherals/imsic/README.md) | AIA IMSIC with machine and supervisor interrupt files in each CPU, with SoC MSI store decode |
| [peripherals/nic/](peripherals/nic/README.md) | Ethernet NIC with coherent DMA |
| [peripherals/aplic/](peripherals/aplic/README.md) | AIA APLIC with machine and supervisor domains, direct delivery and optional MSI forwarding |
| [net10g/](net10g/README.md) | Portable 10GBASE-R MAC/PCS |
| `peripherals/` | UART transmit and receive blocks |

## Memory Map

| Region | Address | Size | Contents |
|--------|---------|------|----------|
| ROM | `0x0000_0000` | 95 KiB | Code and read-only data (low BRAM) |
| DEBUG | `0x0001_7C00` | 1 KiB | Debug-module execution slice (see [Debug](#debug)); reserved by every linker script that uses low BRAM. The hart can also write the program buffer in Debug Mode |
| RAM | `0x0001_8000` | 160 KiB | Data, BSS, and stack (low BRAM) |
| MMIO | `0x4000_0000` | 196 KiB | Device registers (table below) |
| APLIC | `0x4400_0000` | 4 MiB | AIA direct and MSI delivery, M and S domains of 32 KiB each |
| IMSIC | `0x4800_0000` | 2 MiB | 4 KiB M and S pages at `0x4800_0000` and `0x4810_0000`, with `0x1000` hart stride |
| DDR | `0x8000_0000` | Configured 1–128 GiB (1 GiB default aperture) | Cached region: `.ddr_text` code, large data, and the heap; software must use the populated size |
| DDR uncached alias | DDR address with bit 30 set (`0xC000_0000`, 1 GiB of DDR), bit 32 set (`0x1_8000_0000`, 2 GiB of DDR) or bit c set (a 2^c-byte DDR window, c >= 32: `[2^c + 2^31, 2^(c+1))`) | The aliased DDR | Not in the PMA map. Svpbmt: the walker gives NC and IO leaves over DDR this alias; the MMUs make such an access MMIO (at the ROB head, no AMOs, no fetch) and the SoC turns it into a single-beat coherent DMA transfer of the real DDR address. An untranslated access there, or a leaf of any PBMT whose own PPN is there, is an access fault |

With less than 1 GiB of DDR, or with a custom PMA map, the uncached alias is disabled and NC or IO leaves based in DDR raise an access fault. With 2 GiB of DDR (`c = 31`, the VCU118) the alias lies above 4 GiB, so physical addresses are 33 bits and an NC or IO leaf that names `[0x1_0000_0000, 0x1_8000_0000)` or the alias raises an access fault. For `c >= 32`, the top 2 GiB of the DDR window (`[2^c, 2^c + 2^31)`) has no alias and NC or IO leaves there also raise an access fault.

Addresses outside the defined regions, including the rest of the device
quadrant `[0x4000_0000, 0x8000_0000)` and addresses at or beyond the
configured DDR end (`0x8000_0000 + 2^FROST_DDR_CAPACITY_LOG2_BYTES`), are
unmapped: a fetch, load, store, or AMO there raises a precise access fault
(cause 1, 5, or 7) and never aliases onto the map. DDR addresses above 4 GiB
remain valid when they are inside the configured aperture. At the default
1 GiB capacity, `0xc000_0000` and higher addresses fault (the Svpbmt alias
above DDR is reached only through an NC or IO page over DDR). Fetch also faults
in the low BRAM above its 128 KiB code region `[0, 0x2_0000)`. Under Sv39
the scalar data MMU checks translation and page permissions before physical
access permissions. In both Bare and Sv39, an access fault takes priority
over misalignment. A denied Sv39 permission raises a page fault even when
the physical address would be unmapped.

The ROM, DEBUG, and RAM regions divide the 256 KiB low BRAM as the unified
linker script (`sw/common/link.ld`) does. Low BRAM holds separate
instruction and data copies. The data copy covers all 256 KiB; the
instruction copy covers only the first 128 KiB, the code region, which holds
ROM, DEBUG, and the first 32 KiB of RAM. The JTAG loader writes both copies
(the instruction copy only below 128 KiB). Outside Debug Mode, ordinary CPU
stores reach only the data copy. The VCU118 [boot
controller](soc_top/README.md) has a separate programming path to both
copies. Present limitation: VCU118 boot SRAM writes through port A do not
invalidate CPU reservations. Keep the writer off every byte of the target
from `LR.W` or `LR.D` through its `SC`. After programming, wait for bit 1 of
`0x40023004` to clear and execute `FENCE I,R` before reading the data. Begin
any LR/SC update with a fresh `LR`. Put self-modifying code in DDR. Low-BRAM
data and instruction accesses cross the same variable-latency AXI boundary
as other CPU requests. FROST enables Normal read caching: 32-byte fetches
fill an 8 KiB direct instruction cache, and aligned dword data reads fill
L0. Stores remain narrow write-through accesses, and the debug data page
bypasses the read cache. The standalone CPU defaults to strict uncached
access with 8-byte instruction fetches. The CPU computes predecode metadata
from the returned bytes. The SoC executes each local access once and buffers
its completion independently of AXI backpressure; see the [CPU
interface](cpu_top/README.md).

Instruction fetch and data accesses both reach the cached region. The
default hierarchy has a 128 KiB L1D, a 16 KiB L1I and a shared 2 MiB L2.
X3 selects a 64 KiB L1I. VCU118 selects a 32 KiB L1I and a 4 MiB L2.
All three caches are 4-way set-associative. The L1I and L2 use tree
pseudo-LRU replacement, and the L1D uses 1-bit per-way NRU with 1/128
bimodal insertion. The L1I is
read-only. The L1D and L2 write back dirty
data; L1D stores acquire M before changing their sector. The L1s use 32-byte
lines; the L2 uses 64-byte lines, each holding two of them, and moves whole
lines to and from DDR as single 512-bit AXI transfers. With
`L2_LINE_BYTES=32` the L2 uses the L1s' line size and the DDR port is 256
bits wide. Cached accesses have variable latency, and L1 hits proceed while
misses are pending. The L1D, the page-table walker, the L1I, and DMA send
their requests to the L2's coherence home, which orders them by 32-byte
sector. DMA and page-table walks see dirty L1D data without software cache
maintenance. Code fetched from DDR passes through a 64-line direct-mapped
store with two fill engines in front of the L1I. See the
[cache guide](lib/cache/README.md).

`fence.i` drains stores through L1D installation, waits for instruction-copy
writes, invalidates the L1I, and flushes the fetch buffer before refetch.
The home probes L1D for instruction refills and PTE reads, so dirty data can
remain in L1D. Reset invalidates the caches.

With `ENABLE_CACHED_TIER=0`, fetch uses low BRAM only. The load queue
rejects DDR loads and LR with a load access fault (cause 5) and AMOs with
a store/AMO access fault (cause 7). Vector DDR loads and stores fault on
DECERR from the uncached port. Plain scalar DDR stores complete without
writing data. The NIC and DMA test engine windows read zero. With the
cached tier enabled, `USE_BEHAVIORAL_DDR=0` connects the DDR bridge to the
board's `o_ddr_axi_*` ports.

MMIO registers:

| Address | Name | Description |
|---------|------|-------------|
| `0x4000_0000` | UART_TX | UART transmit write |
| `0x4000_0004` | UART_RX_DATA | Pops one byte when data is available |
| `0x4000_0008` | FIFO0 | 32-bit FIFO. A word store (or doubleword store's low word) pushes one word. A load pops one word or returns zero when empty. |
| `0x4000_000C` | FIFO1 | 32-bit FIFO. A word store pushes one word. A load pops one word or returns zero when empty. |
| `0x4000_0010` | MTIME_LO | Machine timer low word |
| `0x4000_0014` | MTIME_HI | Machine timer high word |
| `0x4000_0018` | MTIMECMP_LO | Timer compare low word |
| `0x4000_001C` | MTIMECMP_HI | Timer compare high word |
| `0x4000_0020` | MSIP | Machine software interrupt pending |
| `0x4000_0024` | UART_RX_STATUS | Bit 0 is data available |
| `0x4000_0028` | UART_TX_STATUS | Bit 0 is TX ready: at least 64 more bytes fit in the transmit FIFO |
| `0x4000_1000`–`101C` | ns16550a UART face | 16550 register file (word stride) aliasing UART_TX/RX for the Linux 8250 driver |
| `0x4001_0000` | CLINT MSIP | SiFive CLINT alias of MSIP |
| `0x4001_4000`/`4004` | CLINT MTIMECMP_LO/HI | SiFive CLINT alias of MTIMECMP |
| `0x4001_BFF8`/`BFFC` | CLINT MTIME_LO/HI | SiFive CLINT alias of MTIME |
| `0x4002_0000`–`0057` | [DMA test engine](#dma-test-engine) | Legacy CTRL/ACK/SRC/DST/LEN/MODE/PATTERN/STATUS_ADDR/STATUS_VALUE/LINES plus versioned ABI_CTRL and SRC64/DST64/STATUS_ADDR64 (`dma_test_engine.sv`, `sw/lib/include/dma_engine.h`) |
| `0x4002_1000`–`1038` | Memory error unit | CAPS/STATUS/IRQ_EN/CE_COUNT/UE_COUNT/AXI_RD_ERRS/AXI_WR_ERRS/CE_ADDR/UE_ADDR/AXI_ERR/ECC_POLLS (`memory_error_unit.sv`, `sw/lib/include/memory_error.h`) |
| `0x4002_2000`–`2FFF` | 1G NIC | Secondary SGMII port with coherent DMA and shared APLIC source 2 (VCU118, `ENABLE_1G_ETH=1`) |
| `0x4002_3000`–`3017` | Boot SPI controller | Flash control, boot status, byte and word transfers, and instruction SRAM address and data (VCU118, `ENABLE_1G_ETH=1`) |
| `0x4002_4000`–`7FFF` | External AXI4-Lite window | Optional 16 KiB board peripheral window (`EXT_AXIL_WINDOW=1`) behind an `axil_register_slice` ([AXI integration guide](lib/axi/README.md#integrating-board-level-blocks)) |
| `0x4002_F000` | SYSRESET | Stores at this address with both low byte strobes set and low 16 bits `0x7777` reset the core domain like `ndmreset`, including doubleword stores; upper data bits are ignored and reads return zero. The CPU restarts at the boot address. BRAM and DDR storage survive, but dirty cache lines are discarded. OpenSBI uses it through `syscon-reboot` (see [reset contract](soc_top/README.md)). |
| `0x4003_0000`–`0FFF` | NIC | 4 KiB window: control and status, station address, rings, link and PHY, 64-bit counters (`peripherals/nic/nic_pkg.sv`, `sw/lib/include/nic.h`) |

Pushing a 32-bit word requires all four byte strobes of the addressed word to
be set. Byte and halfword stores do not push. A doubleword store at FIFO0
pushes only the low word into FIFO0.
Each FIFO holds 512 words and exposes no full flag to software. A push to a
full FIFO overwrites the oldest word and increments the count past capacity.
Further pushes can wrap the count to zero. Software must keep at most 512
words queued in each FIFO.


The [VCU118 device tree](../../boards/vcu118/dts/frost_vcu118.dts) describes
both `ethernet@40022000` and `spi@40023000`. The boot ROM, FSBL and U-Boot
use the SPI controller. The [Linux DTB generator](../../linux/buildroot-external/board/frost/frost_boot_image.py)
includes the 1G NIC on VCU118 and omits `spi@40023000` because the Linux
image has no driver for `frost,boot-spi`.

The UART console runs at 115200 baud, 8N1. For Linux, the same UART also
appears as an ns16550a at `0x4000_1000` (word stride: device tree
`reg-shift=2`, `reg-io-width=4`; `earlycon=uart8250,mmio32`), and the timer
as a SiFive CLINT at `0x4001_0000` (`mtimecmp` at `+0x4000`, `mtime` at
`+0xBFF8`). Both are aliases of the native registers, so the kernel's
standard 8250 and CLINT drivers work without a board-specific driver. The
16550's LSR.THRE and its THRE interrupt follow UART_TX_STATUS, so the 8250
driver's 16-byte burst per THRE always fits. LSR.TEMT reads 1 when the
transmit queue and shifter are both empty.

The native `UART_RX_DATA` register and the ns16550 RBR (with DLAB clear)
consume a byte only if it is available when the read captures its data.
Use `UART_RX_STATUS[0]` or `LSR.DR` to check for a byte. The data from an
empty read is unspecified, and the read leaves any later arrival queued.
If a frame completes while the receiver is still waiting to enqueue a
byte and the RX FIFO has no room, the receiver keeps the pending byte and
drops the newly completed frame.

Holding RX low for more than ten bit times signals a break. The receiver
queues one zero byte and waits for mark (high) and a fresh start bit (low)
before receiving again. A low stop bit alone discards the frame. The same
low cannot start another frame, even if software clears the RX FIFO.

When the break byte reaches the head of the queue, LSR at `0x4000_1014`
reports FE (bit 3) and BI (bit 4) together with DR (bit 0). Reading LSR
clears FE and BI for that byte. Reading RBR or `UART_RX_DATA` removes the
byte and its flags. With IER bit 2 enabled, the line status interrupt
(IIR code 6) takes priority over received data (code 4) and THRE (code 2).
With IER bit 0 enabled, received data keeps the interrupt asserted until
the queue is empty, including after the LSR read.

At `0x4000_1008` a write accesses FCR and a read accesses IIR. FCR bit 0
resets to 0 and sets both IIR bits 7:6 when enabled. A write that changes
bit 0 clears both queues. With bit 0 set, writing a 1 to FCR bit 1 clears
RX and writing a 1 to bit 2 clears TX. The clear bits are one-shot
commands. They discard queued bytes, including those waiting at a FIFO
output, while a frame in
either serial shifter continues. The physical buffers serve both MMIO
interfaces in either mode. The alias implements FIFO reporting and clears
with a fixed RX interrupt threshold of one byte and the existing TX status
threshold. Receive trigger selection and DMA mode are ignored. Line format
and baud stay fixed at 115200, 8N1.

The [APLIC](peripherals/aplic/README.md) implements AIA 1.0 direct and MSI delivery.
Its machine and supervisor domains at `0x4400_0000` and `0x4400_8000`
drive the CPU's IMSIC direct inputs. Each file resets to APLIC delivery;
its registered line supplies `mip.MEIP` or the external contribution to
`mip.SEIP`, which is ORed with the SEIP bit M-mode software can set. Each domain occupies 32 KiB and has one IDC for hart
0. The ns16550 UART is source 1, the DMA test engine is 3, the QSFP NIC is 4,
and the memory error unit is 5. Source 2 combines the external pin with the
optional 1G NIC interrupt by OR. OpenSBI delegates all five sources to the
supervisor domain. The generated Linux device tree describes the enabled
devices' level-high interrupts. Both APLIC domains reset to direct delivery
for programs that do not configure MSIs.
The generated firmware tree links both APLIC domains to their IMSIC nodes.

A `claimi` read returns the identity in bits 25:16 and priority in bits 7:0.
It clears detached and edge-sensitive pending bits; a level-sensitive source
stays pending until the device drops its level. There is no completion write.
The SoC performs claims only on naturally aligned 32-bit reads (see the
[data-tier bus contract](#data-tier-bus-contract)).

The memory error unit counts the DDR controller's corrected and uncorrectable
ECC errors and the error responses DDR returns to the cache hierarchy's AXI
bridge. It keeps the physical address of the latest ECC report of each kind
and the response code and AXI id of the latest error response, and interrupts
for the kinds `IRQ_EN` enables. The unit records an AXI error when the bridge
accepts the DDR error response. A failed fill leaves the line out of the
cache and a waiting demand load takes a precise load access fault (cause 5). A failed dirty
writeback stops the hart. On X3, `boards/x3/x3_ecc_reader.sv` reports the DDR4
controller's ECC status, normally waiting 262,144 CPU clocks between polls.
Consumer reset holds an outstanding report, preserves the CE baseline and
re-arms sticky UE reporting. Polling resumes immediately. A terminal bus
error delivers any sampled fields without incrementing `ECC_POLLS`. With
no ECC reader, `CAPS` bit 0 reads zero and only AXI error responses count.

If these addresses change, update `soc_top/soc_top.sv`, the device-window pages
in `riscv_pkg.sv` (`MmioFirstPage` through `ImsicLastPage`), the MMIO `PROVIDE`
symbols in the linker scripts under `sw/` (`sw/common/link.ld`,
`sw/common/link_ddr.ld`, and several app-specific scripts),
`sw/lib/include/mmio.h`, the address constants in the affected SoC tests, and
the Linux device tree generated by
`linux/buildroot-external/board/frost/frost_boot_image.py`. A simulation
stops at time zero if the device-window pages disagree with the windows in
`soc_top/soc_top.sv` or break the layout the PMA's page decodes assume (see the
check in `soc_top/soc_top.sv`). The debug slice's location is
`riscv_pkg::DebugSliceBase`. The common BRAM and DDR linker scripts reserve
it in the `DEBUG` region.

### DMA test engine

`CTRL` bit 3 reports the engine's IRQ level on APLIC source 3. An accepted
`START` clears `DONE` and `ERROR` and retains the current IRQ level. When the
transfer finishes, including after an abort or a coherent response error, the
engine sets the level to `MODE` bit 2 latched at `START`. If the IRQ is already
asserted, it stays high with that bit set and drops with it clear. A rejected
idle `START` clears `DONE`, sets `ERROR` and retains the IRQ level. To service
each completion by interrupt, read its status and write `ACK` while idle
before issuing the next `START`. The acknowledgement clears `DONE`, `ERROR`
and the IRQ level.

At `START`, each active range must start inside both the configured DDR
aperture and the DMA port's address space. The exclusive end may equal
either limit. The checks cover the destination, the source in copy mode
and all four bytes of the optional status word. The status address must
be word-aligned.

Copy mode requires `SRC` and `DST` to have the same offset within a 32-byte
line. The engine walks both ranges in increasing address order, completing
each destination write before reading the next source line. Overlapping
ranges are accepted. If `SRC < DST < SRC + LEN`, an earlier write can overwrite
bytes before a later source read. With no concurrent writes, copying two full
lines to a destination one line higher writes the first source line twice.

### Data-tier bus contract

The internal data-side interfaces between the queues, request router and
CPU adapters carry a 64-bit dword container (`riscv_pkg::MemDataBits`) with an 8-lane
byte strobe (`MemStrbBits`). The beat is selected by the configured physical
address bits above bit 2, and byte lane *i* has that same beat address with
byte offset *i*. Producers position data by
`addr[2:0]` and consumers extract by `addr[2:0]`:

- Scalar stores at the SQ output replicate their data across the beat
  (`{8{byte}}`, `{4{half}}`, `{2{word}}`, or the dword as is). The strobe
  selects lanes using `riscv_pkg::mem_strobe_for`:
  `BYTE = 8'h01 << addr[2:0]`, `HALF = 8'h03 << {addr[2:1], 1'b0}`,
  `WORD = addr[2] ? 8'hF0 : 8'h0F`, `DOUBLE = 8'hFF`.
- A plain cached write-buffer drain uses an aligned dword address and size.
  It carries the merged data and byte enables, which can select
  noncontiguous lanes. Only enabled lanes carry valid bytes.
- Cached reads and optional Normal read-cache fills return the whole beat.
  Strict uncached and Device AXI reads guarantee only the requested byte lanes
  and never fill L0. `load_unit` selects the word by `addr[2]`,
  then the halfword or byte, then sign- or zero-extends. LD and FLD take the
  beat whole.
- MMIO registers sit in their address-matching lanes (a 32-bit register at
  offset +4 occupies lanes [63:32]), so extraction has no MMIO special case.
- A dword access never spans beats, so there is no beat-crossing logic; the
  size-cased misalignment checks cover the 8-byte class (`|addr[2:0]`).
- The load queue's L0 cache and store-to-load forwarding work on dwords. The
  data BRAM's `$readmemh` image is the dword-paired `sw64.mem`
  (`sw/common/make_dword_mem.py`); `sw.mem`, `sw.txt`, and both DDR images
  stay in 32-bit words.
- Cached loads are tagged. The load queue names one of its
  `riscv_pkg::CachedLoadSlots` slots on each cached launch, and the response
  returns it beside the beat, so several cached loads can be in flight and
  complete in any order. The coherent L1D tracks each load in its own read
  slot and sends up to seven load misses to the home at once, one per
  32-byte sector.
  Uncached Normal and Device reads share one response owner until AXI R is
  consumed. The router arbitrates their completed response with cached beats;
  no later uncached read may overwrite that owner. The outgoing 256/512-bit
  AXI port preserves the original narrow Device size, address and strobes;
  optional Normal read caching widens only eligible reads. See the
  [CPU interface](cpu_top/README.md).

The MMIO bus follows the same rules. Both the native timer window and the
CLINT alias update `mtime` and `mtimecmp` byte by byte using the write
strobes. A write to any byte of `mtime` takes the place of that cycle's
tick. An aligned 64-bit load of either pair returns the whole register
atomically, and an aligned 64-bit store updates it on one edge.
MTIP registers the result of comparing the complete 64-bit values with
`mtime >= mtimecmp`, including after partial writes to either register.
An MSIP store updates bit 0 when byte 0 is strobed.
UART writes use the low byte of the addressed register. FIFO pushes require
all four bytes of the addressed word. A wider UART or FIFO store affects only
the addressed register. Each empty FIFO contributes zero to its 32-bit read
lane and an empty read pops nothing. A non-empty FIFO returns its head word;
only the addressed FIFO is popped. The response is captured before the pop
and stays stable through backpressure. The APLIC accepts
naturally aligned 32-bit accesses. A write's byte strobes must select exactly
the addressed word within the 64-bit register pair. Other writes are ignored
and other reads return zero without side effects. The DMA test engine, memory error unit, and NIC windows provide 32-bit registers.
A narrow write selects bytes within a word. Memory-error STATUS and IRQ_EN
use only the low byte of their respective words. DMA ACK is an address-only
command that accepts any strobed write. A 64-bit load returns an aligned
register pair, and a 64-bit store writes only the upper register.
The NIC's RX_BASE64/TX_BASE64 registers and the DMA
engine's SRC64/DST64/STATUS_ADDR64 bank accept complete aligned 64-bit
stores; partial writes to those dwords have no effect. The NIC and DMA
register windows use 64-bit AXI4-Lite. Each block's register bridge buffers
AW and W independently, applies the register access once, and holds its
registered OKAY response until accepted. Other windows use the local MMIO
sequence. Devices take loads and stores only inside the MMIO, APLIC and
IMSIC windows. A load or store elsewhere in the device quadrant raises an
access fault (cause 5 or 7). An AMO, LR or SC anywhere in the quadrant
raises cause 7, 5 or 7, respectively. These faults reach the ROB without
issuing a device read or write. The [memory map](#memory-map) gives the
fault priority.

IMSIC pages accept only aligned 32-bit stores, at offset 0 for little-endian
identity data or offset 4 for big-endian data. Other sizes and offsets are
ignored. All loads in the 2 MiB window return zero without side effects.
The SoC registers the decoded MSI in the CPU clock domain. With the optional
asynchronous boundary, a FIFO carries the MSI stores to that decoder.

Physical device accesses from one hart complete in program order without
fences. Stores to those devices wait for B before retirement, reads wait
for R, and errors raise precise access faults. With Normal read caching
enabled, plain scalar stores to write-through BRAM can retire before B,
including through Svpbmt NC and IO mappings. A late error on such a store
or a buffered cached store stops the CPU with a sticky fatal indication.
Failed cached reads do not fill caches. See the [CPU interface](cpu_top/README.md).

Scalar reads of physical devices and Svpbmt IO pages wait for committed
stores to drain. The interrupt and debug shield stays up from before
acceptance through retirement, so a UART RX pop or an APLIC claim happens
exactly once. NC memory loads remain replayable. Every data access through
an NC or IO page leaves the core with Device attributes and its own byte
address and size, over low BRAM as over DDR. See the
[load queue guide](cpu_and_mem/cpu/tomasulo/load_queue/README.md).

## Debug

The debug module in `cpu_and_mem/debug/` implements the RISC-V Debug Spec
0.13.2: a debugger can halt, inspect, patch, single-step, and resume the hart
over JTAG. In simulation and the portable synthesis targets, the transport is
a generic TAP with a five-bit IR on `frost`'s `i_jtag_*` pins
(`DEBUG_JTAG_TAP=1`). Its default IDCODE is `0x1F057093` with the Xilinx
JEP106 manufacturer field (bank 0, identity `0x49`). Set `jtag_tap.IDCODE`
to the implementing manufacturer's part ID for other targets. On Xilinx
FPGAs the transport uses two BSCANE2 USER chains on the FPGA's own TAP.
See the OpenOCD configurations in `fpga/debug/`.

An active module returns zero for absent DMI registers and ignores
writes to them. Only Access Register commands (type zero) are
implemented.

Halt and single-step requests use the trap machinery, which drains stores and
protects atomic operations and device reads. Debug Mode saves `dpc` and
`dcsr`, masks interrupts, and runs the module's commands from the reserved
low-BRAM debug slice. A `dmcontrol` write that sets both `haltreq` and
`resumereq` requests a halt. A halt requested across reset release saves
the boot address in `dpc`.

Only hart 0 is selectable. Both `hartsel` and `hasel` read zero.
`hartinfo` reads `0x002017b4` for two scratch registers and one
64-bit CSR at `0x7b4` that maps the data pair.
While `abstractcs.busy` is set, the debugger must leave `haltreq`,
`resumereq` and `ackhavereset` clear on writes to `dmcontrol`.
These writes can still change the halt request, clear the resume
acknowledgement or clear the reset indication, respectively.

The module supports 64-bit GPR transfers, 32-bit GPR reads into `data0`
that preserve `data1`, and an eight-word program buffer. A 32-bit GPR
write returns the unsupported-command error. The write-only
`command` register reads as zero. The module retains the last command for
autoexec. In `abstractauto`, bits 1:0 select the two data words and bits
23:16 select the eight program words. Reading or writing a selected
word through DMI repeats the command after that access. A program write
becomes visible to the hart before the command executes. Hart stores
do not trigger autoexec. The buffer supports AUIPC and control
transfers to code both inside and outside the buffer.

Access Register requires bit 23 to be zero. With no command in progress
and a clear `cmderr`, an unsupported command or option reports `cmderr` 2
before the hart state is checked. A supported command needs a halted,
parked hart and an idle resume state.

While a command runs, writes to `abstractcs`, `abstractauto` or `command`,
and reads or writes of data or program-buffer words set `cmderr` to 1 if
it was clear. These writes have no other effect. The command finishes,
but the busy error takes precedence over its result even on the last
busy cycle. Poll `abstractcs.busy` until clear before clearing error bits
by writing ones.
Debugger memory accesses run through the program buffer. There is no
system bus access.

With RVY the integer registers hold capabilities. Abstract register access
then also takes the 128 bits of a register (`aarsize` 4, data0-data3) and the
whole capability with its tag (`aarsize` 7, the tag in bit 0 of data10);
`datacount` is 11. A 64- or 128-bit GPR write clears the destination tag. A
32-bit transfer is read-only. Register reads replace only the selected
argument words and size 7 also returns the tag. During postexec, csrr reads
the whole ddata view and csrrw can replace it. The hart sees data10 bit 0
only for a well-formed subset of drootc. A capability CSR such as `dpc` is
reached through a temporary register and `csrrw` in the program buffer. A
debugger's memory accesses are ordinary loads and stores in the program
buffer, checked against the capability in their base register, which the
debugger derives from `drootc`.

After activation the Debug Module holds the first `haltreq` until the slice
writer has made the park loop (`jal x0, 0` at `0x17c00`) visible to fetch.
In an active module the reset bit reads back as written. If a first halt is
pending when the module samples core reset or a write clearing reset, a
separate register can extend reset until one clock after the loop is ready.
Clearing halt cancels the extension. Deactivation clears both requests. A
first halt on a running hart leaves reset alone.
Later command and program-buffer writes leave the halt level alone. Each
command or resume waits for a clean slice before presenting registered GO
with a stable target. Acknowledgement, module reset, `ndmreset`, core reset or
a fatal stop clears GO on that clock edge.

A resume completes when the module sees the hart outside Debug Mode, normally
after the `dret` at the resume word. Deactivating the module does not stop a
program running in Debug Mode, and after reactivation the module accepts a
`resumereq` while that program is running. If the program executes its own
`dret` before the hart takes GO, the module still completes the pending
resume when it observes the hart outside Debug Mode. This sets `resumeack`
unless a new `resumereq` without `haltreq` arrives on the same edge. The
running hart ignores the new request and the module clears both
acknowledgement bits. If the module has already presented GO, it can read 1
for the first clock outside Debug Mode. The module withdraws it on the next
edge, before a later halt can take it.

The system reset (the board-level reset, which on X3 follows the clock lock
and DDR readiness, and the image-load reset) also resets the debug module, so
`dmactive`, a pending halt request, and the program buffer do not survive it.
Debug Spec 0.13.2 recommends resetting the module at power-up and while
`dmactive` is 0. It permits a global reset of the entire platform.
A write clearing `dmactive` resets the module on the write edge and ignores
the other
`dmcontrol` bits. Inactive `dmstatus`
still reports version 2, authenticated and implicit `ebreak`. `ndmreset`
and SYSRESET reset only the core.

The transport reports `dtmcs` version 1, seven address bits and an
idle hint of three. On the first DMI capture after power-on reset,
the address, data and status read zero. A later capture following a
NOP has no specified payload.

A DMI request arriving during system reset waits for release. Writing
`dtmcs.dmireset` clears sticky status and keeps the request. Writing
`dtmcs.dmihardreset` also abandons the request immediately, so a new scan
can start without the old reply. The first capture after this hard
reset returns zero address, data and status, as specified for
`dtmhardreset` in Debug 1.0. The transport holds the old payload until
the core acknowledges cancellation and can buffer one replacement during
that handshake. Cancellation discards a reply racing with hard reset.
A write that already took effect stays in effect.

`ndmreset` and SYSRESET reset only the core. Core reset cancels an abstract
command waiting for GO acceptance with `cmderr` 4 unless a busy error
takes precedence. It also cancels a pending resume, including the wait
for `dret`, without setting `resumeack`.
An acknowledgement from an earlier completed resume survives core reset
until the next `resumereq`.

For `ndmreset` the module does this from the clock after the write and reports
the hart unavailable, without waiting to see the core in reset. With
independent CPU and SoC clocks the core enters reset a few clocks later. A GO
that is due when `ndmreset` is written can still read 1 for that one clock.
The next edge withdraws it, and a take on that edge is cancelled.

For a `dmcontrol` write that keeps the module active, `resumereq`
without `haltreq` clears `resumeack` even when a previous resume completes
on that clock. This holds with or without `ndmreset`. Otherwise the
completion sets `resumeack`. A request combined with `ndmreset` never
raises GO or stays pending, with either shared or independent clocks.
After reset the hart runs, or halts if `haltreq` is set. Debug Spec 0.13.2
sections 3.2 and 3.4 make the halt requests determine the state after reset.
An unavailable hart owes no response to a resume (section 3.5).

A fatal memory-error stop of the hart makes the debug module report it as
unavailable: `dmstatus` `allunavail` and `anyunavail` read 1, and `allrunning`,
`anyrunning`, `allhalted` and `anyhalted` read 0, also for a hart that was
already in Debug Mode when the stop arrived. `haltsum0` reads 0. The hart
refuses halt and step requests after the stop, in every configuration. An
otherwise supported abstract command written while the hart is unavailable
sets `cmderr` 4 without starting. A command in flight when the stop arrives
clears `abstractcs.busy` and reports 4 unless a busy error takes precedence.
A `resumereq` write without `haltreq` clears the resume acknowledge and
starts no resume. A resume in flight when the stop arrives ends with
the acknowledgement still 0.
`haltreq` remains at the level the debugger wrote, so a set `haltreq`
halts the hart once the reset has cleared the stop. System reset, `ndmreset`,
SYSRESET and the DDR or fabric reset clear the stop. Clearing `dmactive`
leaves the hart stopped. Inspecting a hart after a fatal stop is not supported
(see the roadmap).

Once the hart has accepted GO for a command, the module waits for it to park
again. A debugger write of the SYSRESET key through the program buffer can
therefore leave the command busy across core reset. Halt the rebooted hart
to complete it.

[`debug_slice_writer`](cpu_and_mem/debug/README.md) programs the module's
words through the BRAM programming port. It also mirrors Debug-Mode stores
to the low BRAM's code region into the instruction copy, so software
breakpoints and debugger writes to BRAM code are fetched. A mirror at the
FIFO head can read and write in isolated openings between loader accesses.
It captures the word one clock after the read and writes on the first free
edge after capture. A hart store into the program buffer also updates the
corresponding bytes of `progbuf0` through `progbuf7` for DMI readback.
In both clock configurations, `soc_top`
captures Debug Mode with the write address and keeps it across core reset.
The local store response waits for the mirror and the module copy. This keeps younger
stores away from the writer's BRAM read and orders the mirror before
FENCE.I through the committed-store drain. For code in DDR, OpenOCD executes
`fence.i` and refills obtain the patch through the home probe. Debug CSRs
and `dret` are illegal outside Debug Mode.

For OpenOCD, GDB, and VS Code use, see the
[FPGA guide](../../fpga/README.md#vs-code-debugging).

## Build and Simulation

The hardware DDR reset at `frost` masks AWVALID, WVALID, ARVALID,
BREADY and RREADY asynchronously, even with the SoC clock parked. In
common-clock mode a four-stage release chain feeds the raw mask flop.
Two clock-only samples and a distribution register drive the platform
transport reset. Starting live, with a caught pulse over before edge 1,
the distribution register asserts after edge 3 (4 for a late sample).
Transport samples reset on edge 4 (5 for a late sample) with the mask
still asserted. Owners sample it one edge later. The raw mask falls after
edge 5 and distribution after edge 8, so edge 9 is the first possible
live transport sample. With no other request the bridge and CPU resets
drop after edges 9 and 10 respectively. Clock stops suspend this sequence.

Interconnect reset cancels old traffic, including any apparent progress
inside the platform during detection. The peer must discard pending
halves and replies before reuse. Reused IDs cannot distinguish a late
old reply. A CPU-only reset leaves presented AXI requests live to drain.
Split-clock hardware keeps its three-stage release and paired catchers.
Behavioral memory uses system reset.

Reset belongs at the flop, as `if (rst) ... else ...`. Combinational outputs
can stay live in a first reset cycle, when every receiver on the same reset
ignores them. A reset term stays in combinational logic only where a receiver
is not reset by the same signal, with a comment saying why.
`tests/test_combinational_reset.py` fails on a term that
`tests/combinational_reset_allowlist.txt` does not list.

Synchronous resets establish pipeline validity, queue ownership, control
state, and architectural control registers. Cache reset clears tags and
replacement state before accepting requests; cache data arrays do not need
clearing. The coherent arrays use a per-set sweep in hardware. In simulation,
`SIM_FAST_MAINT=1` clears their metadata in one cycle after an observed reset,
then drains pending RAM writes before accepting requests. The BTB clears its
valid bits, and the return-address stack clears its occupancy. Direction and TAGE tables provide speculative hints;
their contents affect prediction accuracy rather than architectural state.
Payload RAMs are qualified by ownership or validity, or written before use.
Integer consumers substitute zero for x0; the unwritten register-file row
has an unspecified read value. Software initializes the other integer and
floating-point registers it uses. Program images supply the
instruction and data memories independently of reset.

`platform_top.i_power_on_rst` is an asynchronous power-on request, separate
from system reset. Assert both before the first clock edges and keep `i_clk`,
`i_clk_div4` and, with `ASYNC_CPU_CLOCK=1`, `i_cpu_clk` running during reset
(see the [SoC guide](soc_top/README.md)). With independent clocks, power-on
reset asynchronously sets the SoC and NIC reset registers so the DMA crossing
starts in reset even if a request is pending at power-up. The preset releases
through a two-stage SoC synchronizer. Keep system reset asserted through
power-on reset so both ends of the crossing reset together.
The core synchronizes the power-on request before synchronously resetting
the debug transport handshake and the debug module's pending DMI request.
These survive system reset. TCK reset asserts asynchronously, releases after
two TCK edges, and resets the TAP and transport handshake even if TCK is
stopped. TRST_N resets the TAP alone. Either transport domain may release
first: a held TCK produces no request, and a request launched while the core
is held waits for its answer after core reset releases.

The programming-clock domain also synchronizes power-on reset. It clears
instruction-memory staged write enables and blocks writes on the first
reset edge. System reset leaves this programming path available for image
loading. Fetch reset clears metadata readiness and repeated-address history.
FPGA tops tie the power-on request inactive, select `POWER_ON_RESET_ENABLE=0`
to omit its synchronizers, and use configuration-loaded initial values.
`platform_top` enables power-on reset by default. Simulation pulses it
independently of system reset in both ordinary and [random power-up mode](../../tests/README.md#random-power-up-state).
The random mode checks dependencies on initializers and uninitialized storage.

Full-board simulation with power-on reset tied inactive uses configuration
initializers. The DTM ownership assertions arm only after power-on reset in
their respective clock domains, so that configuration does not check DTM
ownership. Transport verification uses a bench that enables and pulses
power-on reset with the core clock running.

Use the [test guide](../../tests/README.md) for simulation, formal, and Yosys
runs in the pinned container, the [FPGA guide](../../fpga/README.md) for
native Vivado builds, and the [ASIC guide](../../asic/README.md) for the
OpenROAD flow. `frost.f` is the system source list and
`cpu_top/cpu_top.f` the standalone CPU's. TestRIG compiles
`hw/sim/frost_rvfi_platform.sv` for positional instruction injection and the
fixed-latency pipeline test interface. The `rvfi_memory` and
`rvfi_no_cached_tier` benches also compile it.

Simulation sets parameters with Verilator `-G` overrides. For the `frost`
top, `tests/Makefile` sets the low BRAM to its 256 KiB hardware size
(`SIM_MEM_SIZE_BYTES`), enables the cached tier with its default sizes, sets
the DDR model's size and latency, and turns on fast coherent-array reset
and L1I maintenance (`SIM_FAST_MAINT=1`). Individual entries in
`tests/test_run_cocotb.py` add
their own overrides, such as `-GFETCH_VALID_FUZZ=1` for the fetch-fuzz runs
and DDR latency jitter or reordering for stress runs. The line-cache
hierarchy tests use `frost_cache_test_harness`, which instantiates
`frost_cache_hierarchy`. Other cache benches use an individual block or
`coherence_cluster_test_harness` as the top. Many use smaller caches to
exercise evictions.

`ASYNC_CPU_CLOCK=1` selects an independent CPU clock on `i_cpu_clk`.
`CLK_FREQ_HZ` describes `i_clk`, including the NIC tick and UART divisors.
The machine timer increments on `i_clk`; the CPU reads coherent snapshots
through its time CSR. The boot address is a static parameter. Reset release
waits for both clocks. Power-on reset leaves these paired system and fabric
resets separate; they establish ownership in the CPU/SoC crossings.
The [SoC guide](soc_top/README.md) describes the crossings and reset ownership.

## Parameters

The main parameters; `frost.sv` documents the rest.

| Module | Parameter | Default | Description |
|--------|-----------|---------|-------------|
| `frost.sv` | `CLK_FREQ_HZ` | Defined in `frost.sv` | SoC clock frequency |
| `frost.sv` | `ASYNC_CPU_CLOCK` | `0` | 1 selects the independent `i_cpu_clk` input and asynchronous CPU boundary |
| `frost.sv` | `MEM_SIZE_BYTES` | `2 ** 18` | Low BRAM size. `soc_top` requires at least 256 KiB for the low data window. Instruction fetch reaches the first 128 KiB (`riscv_pkg::LowBramCodeAddrBits`) |
| `frost.sv` | `SIM_TIMER_SPEEDUP` | `1` | `mtime` increment per cycle (simulation) |
| `frost.sv` | `CACHED_BASE` | `32'h8000_0000` | Cached-region base address |
| `riscv_pkg.sv` | `FROST_DDR_CAPACITY_LOG2_BYTES` | `30` | Compile-time DDR aperture size as log2 bytes; 30–37 selects 1–128 GiB and derives the physical and AXI-offset widths |
| `frost.sv` | `CACHED_SIZE_BYTES` | `riscv_pkg::DdrCapacityBytes` | Physical DDR capacity including tag storage; must equal `riscv_pkg::DdrCapacityBytes`. PMA and DMA exclude the internal RVY tag table |
| `frost.sv` | `ENABLE_CACHED_TIER` | `0` | 1 builds the cache hierarchy; simulation sets it with `-G`, and boards with a DDR controller pass 1 |
| `frost.sv` | `L1_CACHE_BYTES` / `L1I_CACHE_BYTES` / `L2_CACHE_BYTES` | `128 KiB` / `16 KiB` / `2 MiB` | L1D, L1I, and L2 sizes |
| `frost.sv` | `L2_NUM_MSHR` | `8` | L2 home fills, up to 16. The minimum is one plus the L1D's borrowed store limit. Prefetch leaves `L2_NUM_MSHR / 4` fills for demand misses, rounded down. |
| `frost.sv` | `L2_PREFETCH` | `1` | 1 builds the coherence home's prefetch agent (`coherence_prefetch_agent`): Prefetch requests for the lines ahead of the hart's ascending data and instruction streams |
| `frost.sv` | `L2_PREFETCH_DISTANCE` / `L2_PREFETCH_INFLIGHT` | `8` / `3` | Lines of lookahead and data request identities (1 to 3), beside one instruction identity |
| `frost.sv` | `L2_VECTOR_PREFETCH_INFLIGHT` / `L2_VECTOR_CROSS_PAGE` | `6` / `1` | Vector fill budget and permission to read into the next cached DDR page after two consecutive page transitions |
| `frost.sv` | `USE_BEHAVIORAL_DDR` | `1` | 1 ends the tier in the simulation DDR model; 0 exports the bridge's AXI master on `o_ddr_axi_*` |
| `frost.sv` | `DDR_MODEL_BYTES` / `DDR_MODEL_LATENCY` | `64 MiB` / `80` | DDR size and base delay in cycles before jitter, scheduling and backpressure ([simulation timing](lib/cache/README.md)) |
| `frost.sv` | `DDR_MODEL_LATENCY_JITTER` / `DDR_MODEL_REORDER` | `0` / `0` | DDR model per-transaction latency jitter, and out-of-order completion across ids (simulation); `FROST_DDR_MODEL_SEED` draws these and the latency for a test run ([tests/README.md](../../tests/README.md#environment-and-output)) |
| `frost.sv` | `SIM_FAST_MAINT` | `0` | Simulation only: 1 clears coherent-array tags, states and replacement bits in one cycle and bulk-clears the L1I tag and replacement RAMs on reset and every invalidate-all; 0 keeps the per-set reset sweep. L1I invalidate-all clears the live flags for all rows of valid bits in one cycle in either mode |
| `frost.sv` | `FETCH_VALID_FUZZ` | `0` | Simulation only: 1 delays local instruction AXI responses to exercise variable fetch latency |
| `frost.sv` | `L1D_NUM_MSHR` | `8` | L1D request endpoints, 1 to 8. Endpoint 0 serves stores and atomics and also loads when it is the only endpoint. Nonzero endpoints serve load misses and optional stream prefetches. Look-ahead stores can borrow one with at least three endpoints. With at least four, a head store can also borrow one while endpoint 0 releases its request. |
| `frost.sv` | `PERF_COUNTERS` | `0` | 1 builds the `mperf*` profiling counters and sets `misa.X` |
| `frost.sv` | `VECTOR` / `VLEN` | `0` / `256` | 1 builds the RV64V vector unit (VRF, integer, floating-point and crypto execution units, VIQ, VMT, VMU, `vec_cfg_unit`, legality checks, `mstatus.VS` and vector CSRs); `VLEN` is the vector register width, 128, 256 or 512 bits ([CPU README](cpu_and_mem/cpu/README.md#vector-state)) |
| `frost.sv` | `VECTOR_ADVERTISE` | `0` | 1 requires `VECTOR=1` and sets `misa.V`; X3 enables both with `VLEN=256`, and VCU118 enables both with `--vector`. Software enables the vector state through `mstatus.VS` |
| `frost.sv` | `MISALIGNED_HW` | `0` | Enables hardware completion of plain misaligned loads and stores to cached DDR. Requires `ENABLE_CACHED_TIER`. The X3, VCU118 and simulation defaults enable it ([CPU README](cpu_and_mem/cpu/README.md#misaligned-accesses)) |
| `frost.sv` | `DEBUG_JTAG_TAP` | `1` | 1 uses the generic TAP on `i_jtag_*`; 0 takes the BSCAN bundle from the board |
| `frost.sv` | `RAW_LOOPBACK` | `1` | 1 builds the NIC's raw TX-to-RX loopback, which needs one clock on both MAC clock ports; 0 for a transceiver's independent clocks |
| `frost.sv` | `ENABLE_1G_ETH` | `0` | 1 enables the secondary 1 Gb/s GMII NIC (`nic_engine` + `nic_mac_1g`) at `0x4002_2000` and the boot SPI controller at `0x4002_3000` (VCU118). 0 omits both. |
| `frost.sv` | `EXT_DMA_PORTS` / `EXT_DMA_ID_BITS` | `0` / `3` | Number and ID width of optional external 256-bit coherent AXI4 DMA slave ports, each behind an `axi_register_slice` ([AXI integration guide](lib/axi/README.md#integrating-board-level-blocks)) |
| `frost.sv` | `EXTERNAL_MAC` | `0` | 1 omits `nic_mac_10g` and exports the primary `nic_engine`'s SoC-clock AXI4-Stream TX/RX and MAC sideband ports |
| `frost.sv` | `EXT_AXIL_WINDOW` | `0` | 1 exposes a 16 KiB 64-bit AXI4-Lite master window at `0x4002_4000`–`0x4002_7FFF` behind an `axil_register_slice` |
| `cpu_ooo.sv` | `MMIO_ADDR` | `32'h4000_0000` (`riscv_pkg::MmioWindowAddr`) | MMIO window base; the UART RX data and FIFO pop registers are fixed offsets from it |

The compile-time aperture is an address-transport limit, not a claim that a
board has that much installed DRAM. Bare-metal links retain a safe 1 GiB
usable-DRAM default and accept `FROST_DDR_USABLE_LOG2_BYTES=30..37` in
`sw/common/common.mk`; set it no larger than the installed memory and the RTL
aperture. Linux obtains its usable range from the generated device tree's
`/memory` node (`frost_boot_image.py --mem-size`), whose 64-bit cells support
the same 1–128 GiB matrix. The boot loader must supply the installed size;
neither the CPU PA width nor the 1 GiB default identifies a DIMM's capacity.

## License

Copyright 2026 Two Sigma Open Source, LLC

Licensed under the Apache License, Version 2.0.
