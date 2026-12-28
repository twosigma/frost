# CoreMark front-end calibration

CI replays the retired BRAM instruction stream with the addresses,
dependencies and predictions captured from that binary. The signed check
is `model IPC / RTL IPC - 1` with a **10%** limit. With identical retirement
counts this is `RTL cycles / model cycles - 1`. The
[baseline](../calibration/ci_baseline.json) records the binary, stream,
model sources and measured event totals. Its figures are evidence for a
particular capture. Each CI run compares against its own RTL window.

## Interpreting a capture

Compare retirement counts and the binary identity before comparing IPC.
The timer printed on the UART spans a slightly different interval. To
account for cycles by function, align the instruction stream with both
slots of each retirement event in order. Assign the interval since the
last retirement to the first PC retiring on that edge. A second PC on
the same edge contributes zero cycles. Group PCs using the corresponding
ELF symbols. This accounts for the complete window and assigns work to
the callee.

The time an instruction waits at the head of the ROB includes producer
latency, issue contention and delays at the result bus. Varying one
mechanism on a fixed stream shows how sensitive that replay is to the
change. For example, forwarding benefits a dependent operation only if
it can issue on that edge. Compare cycles with an unready load at the head
to the separate CoreMark profile's
`Head wait MEM load` counter. The profile has its own counter window.
Phase and wait comparisons are diagnostics. CI gates total IPC.

## Scalar timing and RTL sources

Line numbers refer to RTL revision `9787f7463`. CPU sources live under
[`hw/rtl/cpu_and_mem/cpu`](../../hw/rtl/cpu_and_mem/cpu/).
`test_scalar_replay_matches_elaborated_cpu` in
[`test_perf_model.py`](../../tests/test_perf_model.py) elaborates
`platform_top` in Verilator with the cached DDR tier disabled. The test
reads the platform's Normal-memory setting and follows its hart to the
fetch, decoded queue, dispatch, scheduler, retirement,
multiply and memory instances. It compares resolved depths, port counts
and selected parameters with the CI configuration and the rules below.
It also checks the package switches for pairing, early recovery, load
wakeup and preparation, carryless multiplication and local store handling.
The integer station must track writeback hints, and the multiply and
memory result adapters must have direct grants.
The hart overrides the decoded queue depth, so the test checks the bare
CPU default separately. The elaboration check reads the selected parameters
and interfaces. Directed replay tests exercise the timing assumptions
against the model.

| Operation | Execution depth | Selection to registered broadcast without contention |
|---|---:|---:|
| Integer ALU | 0 | 2 |
| MUL | 4 | 6 |
| MULH, MULHSU, MULHU | 6 | 8 |
| MULW | 1 | 3 |
| CLMUL, CLMULH, CLMULR | 1 | 3 |

Selection precedes stage-2 launch by one edge and the product traverses
one registered common data bus (CDB) edge. The product depths are
`LowMulDepth`, `MulPipeDepth`, `WordMulDepth` and `ClMulDepth` in
`int_muldiv_shim.sv`. The processor selects the low-product tap and
short word path in `u_muldiv_shim`. The carry-less path follows
`riscv_pkg::ClMulTwoStage`. Replay allows one multiply
per cycle if the result slot is free. The station can stall for an extra
cycle after a gap. For example, after a MUL and a MULW, an idle issue
stage can retain the short opcode and delay a new MULH even when its
result slot is free.
Direct products bypass the result FIFO (`int_muldiv_shim.sv`, `DIRECT_MUL`).
A granted product can wake an integer consumer one edge before broadcast.

| Mechanism | Replay rule | RTL source |
|---|---|---|
| Parcel drain | One control per pair. A conditional can keep a sequential partner. Queued conditionals, JAL x0 and returns can keep a target on the surviving path. | `if_stage.sv` make_parcel and prepare_delivery, `pd_stage.sv` pd_slot2_nop and registered PC |
| Allocation | Admit one whole decoded bundle against registered resource availability. A paired LD can read the source of ADDI rd,rs,0 even when rd equals rs. ADD rd,x0,rs requires distinct rd and rs. | `dispatch.sv` 893–958 and 1488–1490, `cpu_ooo.sv` 1571–1626 and 3655–3697 |
| Resources | Four decoded bundles, 32 ROB entries, 12 checkpoints, 16 INT, 4 MUL and 8 MEM station entries, 8 loads and 16 stores in CI. | `riscv_pkg.sv` 3150–3190 |
| Integer issue | Port 0 prefers the oldest ready branch, then the oldest ready instruction. Port 1 takes the oldest other ready nonbranch across all 16 slots. Restricted windows use index order. | `tomasulo_wrapper.sv` 3352–3369, `reservation_station.sv` 25–31, 107–114, 3397–3400 and 5694–5695 |
| ALU forwarding | Both stage-2 ALUs can feed INT, MUL and MEM on the current issue edge. A missed issue does not retain a bypassed operand. A done but live rename at dispatch needs registered repair. | `reservation_station.sv` 155–168 and 1931–1943, `tomasulo_wrapper.sv` 3337–3340, 3546–3557, 4096–4106 and 4696–4720 |
| CDB pressure | Grant up to two in MUL, MEM, ALU, ALU2 order. Empty stages can refill behind held results. A resident writer needs space in an adapter. Conditional branches need none. ALU2 holds two results in order and sends one per grant. Port 0 can borrow a free ALU2 slot if port 1 has no packet and the writer is not JALR. | `cdb_arbiter.sv` 20–23, `tomasulo_wrapper.sv`, `int_rs_port0_admit_ready`, `int_rs_fu_ready_2` and `alu_result_via_alu2` |
| Early results | An idle registered lane admits a staged load to INT and MUL. MEM has a third pre-issue token. INT can use an idle lane 1 for a product when no load occupied the tag path. Buffered BRAM stores do not generate precise completions. | `cpu_ooo.sv` 3096, `tomasulo_wrapper.sv` 3119, 3661–3668, 3733–3748 and 3774–3804, `store_queue.sv` 1229–1234, 1260 and 1319–1325 |
| Branches | JAL completes at allocation. Conditional branches resolve without a CDB grant. Selection at T reaches execution at T+1 and redirection at T+2. The redirect and following partial flush block new issue and dispatch. Only the redirect holds stage 2. Surviving ALU results can drain during the partial flush. | `dispatch.sv` 31–33, `reservation_station.sv` 1940–1943, `early_misprediction_recovery.sv` 21–27, 241–286 and 303–304 |
| Retirement | Up to two ready entries can retire, including correctly predicted branches. Serial instructions and mispredictions prevent a pair. | `reorder_buffer.sv` 385, 962–975, 1015–1043 and 1235–1239 |

### Local memory timing

The normal BRAM instruction provider has 256 direct lines of 32 bytes
(`cpu_top/frost_hart.sv` 27, 71 and 739–746 under `hw/rtl`). The two
parity slots use AXI IDs 34 and 35. The registered lookup checks both
words. Fills survive redirects, and epochs discard stale publication.
The narrow local port takes two cycles, a wide read takes seven and the
response handshake adds a turnaround cycle (`soc_top/soc_top.sv`
1627–1628 and 1732–1787). The dependent BRAM alias chase takes ten cycles
per load including eight outside the port. A resident dependent chase
takes three cycles. The L0 has 512 doublewords (`riscv_pkg.sv` 1797).

**Store drain.** Data uses AXI ID 32. On an uncontended write at T,
BRAM responds at T+2. The master registers the response and the adapter
signals write completion, freeing the SQ entry at T+4. From the response
to the next request, allow one edge for the reply and one each for the
fabric's pending register and the AXI address register. The next data
request can issue at T+5. Fetches share the physical port and use
separate IDs. See `cpu_uncached_adapter.sv` 115–137 and 191,
`cpu_memory_fabric.sv` 211–267 and `cpu_axi_master.sv` 170–178,
212–227 and 267–308 under `hw/rtl/cpu_top`.

**Addresses and data.** The memory station selects the lowest ready
slot. Store selection requires both operands, but the address path
tracks the base register independently in each dispatch slot. A ready
base sent at dispatch reaches the SQ on the next edge. A live, completed
producer needs an extra edge for indexed repair. A waiting base can
use the registered CDB and a holding slot. Store issue supplies the
address again if an early update is lost. See
`tomasulo_wrapper.sv` 4091, 5035 and 5342–5418 and
`sq_early_addr_pipeline.sv` 18–44 and 238–330.

**Load probes.** Selection at T prepares the exclusions for address
delivery at T+1 and lookup at T+2. The two groups compare bits [6:3]
and {8:7,5:4} independently. If either group has no possible match,
the load can skip the SQ scan. Unknown addresses match both groups.
Different stores can supply the two matches. A possible match costs
one extra edge for a registered check, even on a false positive.
Committed stores participate until completion. The check waits for
all older addresses. Only the youngest overlapping store needs valid
data and must cover every requested byte to forward. A partial match
waits. See `lq_sq_exclusion`, `load_queue.sv` 3131–3179 and 4650–4739,
and `sq_forwarding_unit.sv` 245–281 and 373–383.

**L0 updates.** The low three tag bits are XORed into the doubleword
index. A full aligned store can allocate on a miss. A partial store
updates a hit. The deferred update takes the next edge and inhibits
same-beat hits on both edges (`lq_l0_cache.sv` 45–68, 260–305 and
562–597). The `l0_misses` counter counts load requests accepted below L0.
Backpressure retries have their own counters.

### Replay limits

Use RTL simulation to size, rank or approve hardware changes. A difference
between two replays cannot establish the gain of a hardware change. In one
test of this approach, the predicted gain was about three times the gain
measured in RTL. The 10% aggregate IPC check can miss regressions of a few
percent. For this capture, a 5% increase in RTL cycles would move the IPC
error from +0.69% to +5.72%. A 5% decrease would move it to −4.35%. Both
would pass. Calibration covers CoreMark in block RAM only.

Loop and unit results are diagnostics. Replay counts 3,040 cycles of integer
ROB-head wait against 4,580 in RTL (33.6% low), 16,860 of load wait against
17,219 (2.08% low) and 200 of store wait against 812 (75.4% low). The
second list search loop,
`list_find_inf` (`0x1a58`–`0x1a68`), takes 11,682 replay cycles against
12,097 in RTL (415 cycles, or 3.43%, low).

Replay starts cold and follows the architectural path. It waits for
recorded F0, PD and execute decisions and omits wrong-path dispatches
and their cache effects. Count execute redirects from the instruction
stream. The aggregate branch-miss counter samples commit recovery
(`verif/cocotb_tests/calibration_trace.py` 61 and 478–479). A predictor
change requires a fresh capture.

Replay uses eight-byte windows without line-end protection. It scans
loads in program order for service and simplifies LQ arbitration,
adapter buffering and contention for the first request after retirement.
The intermediate placement of the eight cycles outside the BRAM port
is approximate. The trace lacks operand values for divide service.

## Capture and reproduction

The instruction recorder binds original bytes to executable ELF `PT_LOAD`
segments, decodes operands from expanded instructions, tracks both commit
slots from warm-up, and aligns prediction annotations through accepted decoded
bundles to ROB allocations. The recorder includes the stop-PC commit and
stops sampling on later cycles. The fast window test verifies this even for calls
hundreds of thousands of cycles after `DONE`.

The real-program CI shard captures events, counters, manifest and compressed
instructions in one simulation. For a standalone capture, the
repository wrapper cleans the simulation build inside the pinned image.
Use the same startup seed as the job when reproducing a particular run.

```bash
commit=$(git rev-parse HEAD)
FROST_GIT_COMMIT="$commit" FROST_COCOTB_MEM_CONFIG=bram \
FROST_CALIBRATION_TEST=coremark \
FROST_CALIBRATION_TRACE_PATH=tests/calibration/coremark.jsonl \
FROST_CALIBRATION_COUNTERS_PATH=tests/calibration/coremark_counters.json \
FROST_CALIBRATION_MANIFEST_PATH=tests/calibration/coremark_manifest.json \
FROST_INSTRUCTION_TRACE_PATH=tests/calibration/coremark_instructions.jsonl.gz \
./scripts/frost.py pytest \
  -m 'cocotb and cocotb_real_program and not coremark_pro' \
  -k '[coremark] or [coremark_profile]' -v --durations=0

./scripts/frost.py run python3 perf-modeling/tools/run_calibration.py \
  --trace tests/calibration/coremark.jsonl \
  --instructions tests/calibration/coremark_instructions.jsonl.gz \
  --counters tests/calibration/coremark_counters.json \
  --manifest tests/calibration/coremark_manifest.json \
  --baseline perf-modeling/calibration/ci_baseline.json \
  --rtl-commit "$commit" --out tests/calibration/coremark_calibration.json
```

Add `--refresh` only after a passing comparison to update the stored figures
and source hashes. The baseline never substitutes for replaying the stream.
The [archived comparison](../results/coremark_bram_calibration/same_capture_comparison.json)
and its [manifest](../results/coremark_bram_calibration/manifest.json)
describe their recorded RTL and source revisions. Synthetic DDR pressure
workloads use separate configuration defaults.
