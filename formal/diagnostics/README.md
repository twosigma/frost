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

These tasks are local because several deliberately ask for excluded traces
or challenge assertions outside their contract. The wider data searches also
lack CI runtime measurements. They keep the normal solver exit status. An
unreached cover is evidence only within its bound unless a constraint or
fixed connection excludes the event outright. A cover by itself establishes
no safety result. Run the matching safety task separately.

| Diagnostic target | Matching regression task | Question |
| --- | --- | --- |
| `lq_identity` | `load_queue:bmc_core_config` | What if the preissue tag differs from the selected candidate? |
| `lq_holders` | `coherent_cpu:coh_lq_reg_sector_prove` | Can an address update overlap another preissue or displace a probe? Can holders turn over, a cached ID return on a matching cut, and a flush leave one of two loads? |
| `sector_mask` | `vec_sector:prove_lemmas_{ff,stride}` and the dependent mask, control and value tasks | Do all 85 checks still hold with bits 0, 1, 2 and 16 free? The original reference still expects an active first element. |
| `store_walk_clients` | `vec_unit_prepare:store_walk_bmc` | Which clients request and use port 4? Can they contend, delay a walk or see invalidation under the certified bindings? |
| `head_grant` | `vec_head_mmu:run_hold_prove` | Can the second index lose its grant across a head mismatch and regain it after rematch? The two-element cover driver leaves the grant free. |
| `head_cancellation` | `vec_head_prepare:prepare_bmc` | Can a cancelled walk reply late, a reply meet invalidation, or an uncached fallback obtain the port? |
| `vmu_data` | `vec_vmu_ctx:route_bmc`, `route_v512_bmc`, `ctx_grant_bmc`, `err_bmc` | Can a changed nonzero byte reach a store, including after an overwrite? Can a grant stall and recover, or a load fail while its store waits? |
| `fp_owners` | `vec_fp_mem_overlap:queue_bmc` | Can the queue see a conflict beyond the first register, a mask dependency, another reader, a gather during an FP write, or a flush or error on promotion? |
| `array_lane` | `coherence_array_equiv:coh_array_equiv_bmc` and its BRAM, UltraRAM and hit-port data jobs | Can a held hit after a partial write actually enable data comparison? The enabled jobs choose a trace-constant byte and require a distinct written neighbor. |
| `pd_operands` | `pd_backing_redirect:bmc`, `pd_id_slot2_redirect:pd_id_slot2_bmc` | Can the early rs2 slice disagree with its instruction if one premise per slot is freed? |
| `csr_enables` | `csr_file:bmc` | Can a trap entry enable disagree with the trap decision when the three enable equalities are removed? |
| `bridge_address` | `coherence_control:coh_reader_prove`, `coh_ingress_prove` | Does the early reader depend on the home returning the right address? Can the constrained bridge reuse an identity and can DMA issue a write? |

The VMU route witnesses ask separately for the forwarding trigger and the
correct byte on the store bus. The overwrite case watches load 1 and store 2
and tracks an earlier write of the same byte by load 0. This keeps the
no-intervening-writer contract intact. Use `overwrite_cover` at depth 16 and
pair `overwrite_long_cover` with `route_long_bmc` at depth 24. The longer
cover asks for three full, aligned v8 spans and byte zero to reduce the
search. Its safety companion keeps the full range of routing inputs.
The separate `overwrite_program_cover` and `overwrite_program_bmc` replay
the same v8 goal for 36 cycles with eager service, a different store page
and no competing readers. They leave the initial byte and response data
free and keep all 36 route checks. They test this one schedule only.

For `fp_owners`, `owner_cover` checks all five conflict and recovery goals.
`fixed_inputs_cover` isolates the four direct exclusions from the computed
tail mask. `gather_cover` checks for service beside an FP write.

`LOCAL_FORMAL_TARGETS` in [the runner](../../tests/test_run_formal.py) lists
the local files and tasks. They share the runner's define checks and artifact
validation with [the main suite](../README.md). They are excluded from
pytest parametrization, CI result reuse, the default CLI run and a bare
`--task` filter. Use `--list-targets` to see both lists.
