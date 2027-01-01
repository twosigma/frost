# Local reachability diagnostics

Use these tasks to check which input contracts a result depends on. Select a
target explicitly. For example, from the repository root run

```sh
./scripts/frost.py formal --target bridge_address --task reuse_cover
./scripts/frost.py formal --target bridge_address --task bmc --verbose
```

The first command looks for a second grant with a reused identity. The second
allows a matching identity with a stale address and can fail
`p_grant_address`. A counterexample to a standalone component after removing
an input guarantee identifies a caller obligation. Check the actual producer
before treating it as a hardware failure.

The local files mix positive witnesses, deliberately excluded traces and
checks outside a caller's contract. They keep the normal solver exit status.
The [in-contract CI cases](../README.md#in-contract-witnesses) run separately. An
unreached cover is evidence only within its bound unless a constraint or
fixed connection excludes the event outright. A cover by itself establishes
no safety result. Run the matching safety task separately.

| Diagnostic target | Matching regression task | Question |
| --- | --- | --- |
| `lq_identity:bmc` | `load_queue:bmc_core_config_amo`, `load_queue:bmc_core_config_queue` | What if the preissue tag differs from the selected candidate? |
| `lq_holders` | `coherent_cpu:coh_lq_reg_sector_prove` | Can an address update overlap another preissue or displace a probe? Can holders turn over, a cached ID return on a matching cut, and a flush leave one of two loads? |
| `sector_mask` | `vec_sector:prove_lemmas_{ff,stride}` and the dependent mask, control and value tasks | Do all 85 checks still hold with bits 0, 1, 2 and 16 free? The original reference still expects an active first element. |
| `store_walk_clients` | `vec_unit_prepare:store_walk_bmc` | Which clients request and use port 4? Can they contend, delay a walk or see invalidation under the certified bindings? |
| `head_grant` | `vec_head_mmu:run_hold_prove` | Can the second index lose its grant across a head mismatch and regain it after rematch? The two-element cover driver leaves the grant free. |
| `head_cancellation` | `vec_head_prepare:prepare_bmc` | Can a cancelled walk reply late, a reply meet invalidation, or an uncached fallback obtain the port? |
| `vmu_data` | `vec_vmu_ctx:route_bmc`, `route_v512_bmc`, `ctx_fast_bmc`, `err_fast_bmc` | Can a changed nonzero byte reach a store, including after an overwrite? Can a grant stall and recover, or a load fail while its store waits? |
| `fp_owners` | `vec_fp_mem_overlap:queue_bmc` | Which owner conflicts are impossible under the queue bindings? |
| `array_lane` | `coherence_array_equiv:coh_array_equiv_bmc` and its BRAM, UltraRAM and hit-port data jobs | Can a held hit after a partial write actually enable data comparison? The enabled jobs choose a trace-constant byte and require a distinct written neighbor. |
| `pd_operands:backing_bmc` | `pd_backing_redirect:bmc` | Can slot 1's predecoded bits 24 through 20 disagree with the instruction without `a_slot1_rs2`? |
| `pd_operands:pd_source_bmc` | `pd_id_slot2_redirect:pd_id_slot2_bmc` | Can slot 2's early rs2 disagree with the instruction when `a_slot2_rs2` no longer constrains IF's bits 24 through 20? |
| `csr_enables` | `csr_file:bmc` | Can a trap entry enable disagree with the trap decision when the three enable equalities are removed? |
| `bridge_address` | `coherence_control:coh_reader_prove`, `coh_ingress_prove` | Does the early reader depend on the home returning the right address? Can the constrained bridge reuse an identity and can DMA issue a write? |

The two `pd_operands` tasks and `lq_identity:bmc` each remove one assumption
and keep every assertion and cover in the matching model. The load queue
check drops `a_preissue_candidate_tag` and uses the totals before the AMO
and queue split. A count mismatch stops preparation before the solver can
produce a counterexample. Run `test_local_diagnostic_property_counts` in
`tests/test_run_formal.py` to compare the scripts without running a solver.

The VMU route witnesses ask separately for the forwarding trigger and the
correct byte on the store bus. The byte and wide-byte witnesses use ordered
loads. The denied-read and error witnesses match the explicitly selected
`ctx_fast_bmc` and `err_fast_bmc` models. The overwrite case watches load 1 and store 2
and tracks an earlier write of the same byte by load 0. This keeps the
no-intervening-writer contract intact. Use `overwrite_cover` at depth 16 and
pair `overwrite_long_cover` with `route_long_bmc` at depth 24. The longer
cover asks for three full, aligned v8 spans and byte zero to reduce the
search. Its safety companion keeps the full range of routing inputs.
The separate `overwrite_program_cover` and `overwrite_program_bmc` replay
the same v8 goal for 36 cycles with eager service, a different store page
and no competing readers. They leave the initial byte, response data and
write hold release times free. The 41 route checks include the identity
of the older writer when both loads own the same register.

The registered [`vmu_forwarding`](../vmu_forwarding.sby) program now
reaches both overwrite goals by step 18. It uses the same commands and
watched byte as `overwrite_long_cover`, with additional scheduling
restrictions only. Each trace is also an example for the 24-frame goal.
The historical times below describe the original direct searches.
The scheduled pair leaves the unrestricted `route_long_bmc` open.
That search runs for 24 frames with early loads, fast turnaround and
stride spans enabled. The 16-frame `vec_vmu_ctx:route_bmc` uses ordered
loads with all three options off.

`LOCAL_FORMAL_TARGETS` in [the runner](../../tests/test_run_formal.py) lists
the local files and tasks. They share the runner's define checks and artifact
validation with [the main suite](../README.md). They are excluded from
pytest parametrization, CI result reuse, the default CLI run and a bare
`--task` filter. Use `--list-targets` to see both lists.

## Input contracts and measured bounds

The cached store walk drives a store and a load. It keeps the scalar
store queue empty, disables TLB invalidation and issues no vector move.
`store_walk_clients:cover` witnesses a VMU grant and a late store
response during preparation of the load. `exclude_bmc` checks the
other five events through the same 75 frames. It excludes service of
the head and move clients, contention, a scalar delay and invalidation
during a walk. These conclusions apply only to this program.

The FP queue model excludes v0 dependencies, head reads, flushes and
response errors. Each load writes four 32-bit elements at VLEN 128.
Removing the lowest register from its mask leaves no second register
that could conflict with the FP owner. `fp_owners:exclusions_prove`
checks all five exclusions by induction on the same inputs as
[`fp_store_gather:gather_cover`](../fp_store_gather.sby). That cover
still witnesses a promoted store gathering during an FP write. The
three `fp_owners` searches in the historical table below are retired.

In `array_lane:nolane_cover`, the held pair was reached at step 13 but
`DATA_BYTE=-1` disables the comparison. The enabled local searches choose
a symbolic byte. CI checks block RAM lanes 0 and 31 separately, UltraRAM
lane 5 and hit-port lane 0.

Four BMCs remove a caller guarantee. The early bridge releases
`a_home_grant_address` and fails `p_grant_address` at step 4. The two PD
tasks release `a_slot1_rs2` and `a_slot2_rs2` respectively. The load queue
releases `a_preissue_candidate_tag`. In the earlier pre-#1116 runs on
#1111, those last three stopped during model preparation (`ERROR (count)`,
exit code 16, before solving): Yosys counted 84, 100 and 257 assertions
against script pins of 82, 98 and 252, taking 0.895677495 s / 88,162,304 B,
3.255331323 s / 186,359,808 B and 13.460361059 s / 475,545,600 B. On #1112,
#1116 updated those pins to 84/26, 100/34 and 258/44 assertions/covers
(including `p_sq_exclude_disjoint_byte` added in #1112). All three repaired
scripts complete preparation and produce Boolector counterexamples at step 2
(`FAIL (assertion)`, exit code 2): `pd_stage.p_slot1_bits24_20_match_instruction`
for `backing_bmc`,
`pd_id_slot2_redirect_formal.u_pd_stage.p_formal_slot2_dir_redirect_is_its_branch`
and `pd_id_slot2_redirect_formal.u_pd_stage.p_slot2_early_rs2_matches_instruction`
for `pd_source_bmc`, and
`load_queue._witness_.check_assert_load_queue_sv_1621_22631` for
`lq_identity:bmc`.

The free VMU overwrite cover exhausts steps 0 through 15 without either
goal. The depth-24 cover reaches the query for step 22 before the external
limit. ABC last reports frame 13 in the depth-24 safety run. Both results
remain open. Step 24 of the directed program is outside both search
bounds.

The table records direct SBY wall seconds and container `memory.peak` in
bytes, one task per pinned container on 2026-12-21. The step is the last
reached cover or the failing assertion. A dash means no trace. The
external limits are 119.5 seconds for in-contract tasks, 75 seconds for
the earlier negative-control runs, and 180 seconds for the three #1116
runs. The CI budget records use separate complete pytest invocations.

| Local task | Kind | Depth | Result | Step | Seconds | Peak bytes |
| --- | --- | ---: | --- | ---: | ---: | ---: |
| `fp_owners:owner_cover` | Excluded | 20 | Timeout | - | 75.031499478 | 599,982,080 |
| `fp_owners:fixed_inputs_cover` | Excluded | 20 | FAIL (unreached) | - | 31.217567958 | 606,121,984 |
| `fp_owners:gather_cover` | In contract | 20 | PASS | 14 | 47.389949751 | 640,888,832 |
| `vmu_data:byte_cover` | In contract | 16 | PASS | 13 | 22.751052627 | 519,049,216 |
| `vmu_data:wide_byte_cover` | In contract | 15 | PASS | 13 | 68.181183846 | 1,566,666,752 |
| `vmu_data:denied_cover` | In contract | 18 | PASS | 7 | 5.129697563 | 134,615,040 |
| `vmu_data:overwrite_cover` | In contract | 16 | FAIL (unreached) | - | 37.996429927 | 726,949,888 |
| `vmu_data:overwrite_long_cover` | In contract | 24 | Timeout | - | 119.525327147 | 1,742,544,896 |
| `vmu_data:route_long_bmc` | In contract | 24 | Timeout | - | 119.589531565 | 981,823,488 |
| `vmu_data:overwrite_program_cover` | In contract | 36 | PASS | 24 | 11.297708039 | 292,904,960 |
| `vmu_data:overwrite_program_bmc` | In contract | 36 | PASS | - | 14.316501756 | 292,499,456 |
| `vmu_data:error_wait_cover` | In contract | 18 | PASS | 10 | 7.571685948 | 201,916,416 |
| `array_lane:nolane_cover` | Excluded | 30 | FAIL (unreached) | 13 | 21.777562637 | 561,713,152 |
| `array_lane:bram_cover` | In contract | 30 | PASS | 13 | 13.017434245 | 403,800,064 |
| `array_lane:uram_cover` | In contract | 40 | PASS | 21 | 30.719096636 | 707,096,576 |
| `array_lane:hit_port_cover` | In contract | 30 | PASS | 13 | 13.905844783 | 404,320,256 |
| `pd_operands:backing_bmc` | Premise removed (#1116) | 10 | FAIL (assertion) | 2 | 2.115045572 | 88,379,392 |
| `pd_operands:pd_source_bmc` | Premise removed (#1116) | 8 | FAIL (assertion) | 2 | 5.153170017 | 190,521,344 |
| `bridge_address:bmc` | Premise removed | 12 | FAIL (assertion) | 4 | 0.493401966 | 40,632,320 |
| `bridge_address:reuse_cover` | In contract | 20 | PASS | 9 | 0.705825727 | 42,278,912 |
| `bridge_address:dma_write_cover` | In contract | 20 | PASS | 2 | 0.444886187 | 37,011,456 |
| `lq_identity:bmc` | Premise removed (#1116) | 12 | FAIL (assertion) | 2 | 26.219405399 | 482,672,640 |

## Recovery and fetch

Run each side explicitly, for example
`./scripts/frost.py formal --target w3_flush_contract --task prove`
and `./scripts/frost.py formal --target w3_flush_contract --task cover`.
The observers bind to production instances. All searches start at reset.
The controller uses depth six for induction and reachability.

| Target | Tasks | What the checks establish |
| --- | --- | --- |
| `w3_flush_contract` | `prove`, `cover` | Check the four native capture properties, priority, registered copies, issued tags, checkpoint restore, free IDs and masks. The leaf assumes reset and six input relations. Its simultaneous pending case uses different tags to distinguish the early and retiring paths. |
| `w3_flush_parent` | `bmc`, `cover` | Check those six relations as assertions at the controller in the CPU. Check the ROB's actual cut, tag and after-head inputs. A launch can race retirement on the prior edge. An already active early redirect excludes raw misprediction retirement. |
| `w3_branch_ram` | `bmc`, `cover` | Compare the direct prediction bit with the actual immediate and predicted target at issue. Check the JALR link against both the immediate and the row PC plus instruction length. Exercise matches, mismatches, both lengths, killed issues and both update outcomes. |
| `w3_fetch_contract` | `bmc`, `cover` | Check illegal compressed allocations in either slot, JAL launch and checkpoint save qualification, live restore and matching owner. Follow a legal slot-2 JAL through a matching restore. |

The branch pair searches eight frames. It exposes just the two fetch BTB
valid rows as arbitrary inputs, so both direct prediction outcomes are
possible without training the table first. Lookup data, both ID lanes,
dispatch, the integer reservation station, its side RAM and branch
resolution stay connected. This checks the consumer for arbitrary valid
rows. A hit makes no claim about predictor training from a cold reset.
An earlier individual run passed all seven covers with a container
peak of 13,287,067,648 bytes. This exceeds the 12,000,000,000-byte CI scheduling budget.

The CPU jobs inherit the initial reset, response ownership and stalled
response stability rules of `fvtri_cpu`. The recovery parent uses 12 frames
and the fetch check uses nine. Only the parent and fetch checks
also require each accepted 64-bit instruction window to carry the sideband
generated from its two words. This covers normal and collapsed IF accepts.
The [fetch delivery checks](../README.md#fetch-sideband-delivery) use
`rvc_predecode`'s generator contract on the clean words IF needs. They
allow unused and faulting metadata to vary and require word 1 ready for a
full window with a clean first word. The two-word diagnostic assumption
does not express that readiness requirement.
An illegal compressed parcel can still reach ID. In particular, `16'h8002`
can keep a raw JALR bit while the branch class is killed. `c_reserved`
observes this distinction. The unconstrained `fv080_bmc` case remains
available to reproduce inconsistent input metadata.

## Buffered fence retirement

`w3_fence:bmc` and `w3_fence:cover` use the same 14 frames, ROB,
serializer, store queue and write buffer. The named black boxes leave
unrelated results free. The model assumes the reset sequence, legal
serializing classes, a live partial cut or recovery after a mispredicted
head, and router acknowledgement, credit and error rules. Translation,
flushes, interrupts and external completions have no witness-only ties.
Both checks and the first-frame search use one unconstrained translation
mode for the MMU and all six queue inputs, as the CSR file does.

A reset-sampled tag watches an accepted fence in either allocation slot
behind a nonempty buffer. A partial cut preserves the cut itself and older
entries by modular age. Full flush and recovery after head retirement drop
the watch. A matching first-lane retirement must identify a fence and find
an empty buffer. A watched fence cannot retire in the second lane.
`c_fire` asks only for the watched tag to retire in lane one. `c_survivor`
also requires a prior cut strictly younger than the watched fence.

`w3_fence_min_frame:cover` keeps just `c_fire` from that same model and
starts at step zero. The first hit is at solver step 10, sampling retirement
at step 9. The separate [memory boundary check](../README.md#first-legal-buffered-fence)
also starts at step zero. It requires first-slot allocation and a matching
FENCE retirement with an empty buffer. Its first legal hit is at step 12
under the buffer cover's input restrictions.

The [local CPU diagnostics](../README.md#local-cpu-diagnostics)
list the input models, bounds, time limits and goals for both modes
of the fence, branch and recovery checks.

## Standalone safety and reachability

Run the safety files from `formal/` in the image, for example
`sby -f -d /tmp/claim standalone/store_wbuf_claim.sby claim_bmc`.
For the witness column use `./scripts/frost.py formal --target <target>
--task <task>` from the repository root. The two `_free` targets require
explicit selection. Timeouts leave the corresponding question open.

| Standalone file | Safety task | Witness target and task | Depth |
| --- | --- | --- | ---: |
| `store_wbuf_claim` | `claim_bmc` | `store_wbuf_claim:claim_cover` | 24 |
| `vec_int_exec_mask_pair` | `pair_bmc` | `vec_int_exec_mask_pair:pair_cover` | 24 |
| `vec_hold_reuse` | `vhold_lq_bmc` | `vec_hold_reuse:vhold_lq_cover` | 16 |
| `vec_hold_reuse` | `vhold_sq_bmc` | `vec_hold_reuse:vhold_sq_cover` | 16 |
| `vec_hold_reuse` | `vhold_sq_cursor_bmc` | `vec_hold_reuse:vhold_sq_cursor_cover` | 16 |
| `fv118` | `fv118_bmc` | `fv118_free:fv118_free_cover` | 320 |
| `nic_dma_equal` | `equal_bmc` | `nic_dma_equal_free:equal_free_cover` | 96 |

The first five searches share the safety inputs. The mask-pair witness
also maps RAM for replay. The last two preserve the standalone reads and
assumption counts, leaving rollback and reply timing or DMA traffic free.
The original `fv118_cover` and `equal_cover` jobs retain their directed
schedules. A hit on either schedule cannot establish bounded safety.

### DMA peer backpressure

`./scripts/frost.py formal --target nic_dma_hold --task hold_cover` checks
the two long holds independently in the 96-frame free-input DMA model. A passive observer
waits for the equal-descriptor reply sequence to finish. It requires 64
consecutive cycles of an exact conflict with no intervening offers or
replies, then a blocked request from the other engine. That engine has
room below its cap, an empty buffer and no pending error. Neither stop
signal is active. Each hit implies the corresponding long-hold goal in
`nic_dma_equal_free`.

The search keeps every transition from reset and begins querying at
step 75. It selects only the two observer covers and retains the 19
assertions and three assumptions. A hit supplies a witness for one
direction of backpressure. It gives neither a minimum step nor a safety
verdict for the full DMA model.
