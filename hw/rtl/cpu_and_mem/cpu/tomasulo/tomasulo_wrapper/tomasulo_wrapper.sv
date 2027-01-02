/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

`ifndef L0_STORE_BOUNDARY_PROOF
/*
 * Tomasulo Integration Wrapper
 *
 * The out-of-order back end, instantiated once by cpu_ooo: the ROB, RAT, four
 * reservation stations (INT, MUL, MEM, FP), LQ, SQ, data MMU, the two-lane CDB
 * arbiter, the FU shims and CDB adapters, and the logic that connects them.
 * The README in this directory describes each part.
 *
 * cpu_ooo sets SPLIT_RS_DISPATCH=1 and drives one dispatch packet per
 * station, so a station's inputs carry only the source lookups it uses;
 * wrapper tests can leave it at 0 and use the single-slot i_rs_dispatch bus.
 * The ROB's commit outputs are combinational: o_commit_comb/_2 export them
 * for cpu_ooo's same-cycle misprediction detection, while the internal
 * consumers (RAT, SQ commit, SC logic, coherence port) use the registered
 * copies, which also drive o_commit/_2.
 */

module tomasulo_wrapper #(
    parameter int unsigned BYPASS_TAG_COPIES = 1,
    parameter bit CACHE_NORMAL_MEMORY = 1'b0,
    // Zicbom CMOs of cached DDR go to the hierarchy (store_queue CMO_HOME).
    parameter bit CMO_HOME = 1'b0,
    parameter bit SPLIT_RS_DISPATCH = 1'b0,
    parameter int unsigned FP_FULL_COPIES = 1,
    parameter bit ENABLE_DISPATCH_DONE_REPAIR = 1'b0,
    parameter bit MEM_RESPONSE_ERRORS = 1'b0,
    parameter bit CACHED_TIER_EN = 1'b1,
    // RVY: the uncached port carries a capability-width access of the low
    // block RAM, 16 bytes and a tag (frost_hart's uncached adapter). 0, the
    // one-cycle local port: low RAM refuses the access (riscv_pkg::pma_cap_ok).
    parameter bit LOW_RAM_CAPS = 1'b0,
    // Address range for tagged cached-load slots and cached-store routing.
    parameter longint unsigned CACHED_BASE = riscv_pkg::DdrBase,
    parameter longint unsigned CACHED_SIZE_BYTES = riscv_pkg::DdrCapacityBytes,
    parameter int unsigned L0_CACHE_DEPTH = riscv_pkg::LqL0Depth,
    // Deferred LQ L0 store write (lq_l0_cache STORE_DEFER).
    parameter bit L0_STORE_DEFER = 1'b0,
    // With CACHE_NORMAL_MEMORY, a plain cached store's router write also
    // passes its byte strobes to the L0 (riscv_pkg::l0_cached_store_update_ok),
    // so it updates a matching dword or allocates a full one; 0 clears it.
    parameter bit ENABLE_L0_CACHED_STORE_UPDATE = riscv_pkg::NormalL0CachedStoreUpdate,
    parameter bit EARLY_LOAD_WAKEUP = riscv_pkg::EarlyLoadWakeup,
    // With EARLY_LOAD_WAKEUP, any multiply wakes INT_RS in the cycle the CDB
    // arbiter grants it, one cycle before its registered broadcast, whenever
    // CDB lane 1 is idle and no load is staged.
    parameter bit CL_PRODUCT_WAKEUP = 1'b0,
    // INT_RS issues a dependent operation in the cycle after its ALU producer
    // (reservation station B2B_WAKEUP).
    parameter bit INT_B2B_WAKEUP = 1'b1,
    // With INT_B2B_WAKEUP, MEM_RS and MUL_RS also wake from INT_RS's stage-2
    // registers and issue a dependent operation in the cycle after its ALU
    // producer.
    parameter bit MEM_B2B_WAKEUP = 1'b1,
    parameter bit MUL_B2B_WAKEUP = 1'b1,
    // FP work closes the back-to-back guard only while MEM_RS holds an FP
    // store. When disabled, two resident memory operations of any kind do.
    parameter bit MEM_RS_FP_STORE_SCOPE = riscv_pkg::MemRsFpStoreScope,
    // The guard reopens after 4 consecutive cycles without the overlap that
    // closes it. When disabled, after 16.
    parameter bit MEM_RS_FP_COOLDOWN_SHORT = riscv_pkg::MemRsFpCooldownShort,
    parameter bit PREPARE_LOAD_WHILE_BUSY = riscv_pkg::PrepareLoadWhileBusy,
    // Cached loads read memory during the store-queue probe (load_queue
    // PROBE_LAUNCH).
    parameter bit LQ_PROBE_LAUNCH = 1'b0,
    parameter int unsigned INT_RS_DEPTH = riscv_pkg::IntRsDepth,
    // Share the ROB link bank when a slot-2 branch allocation requires
    // slot 1's branch flag clear, as cpu_ooo guarantees. The default
    // allows any pair.
    parameter bit ROB_SHARED_LINK_BANK = 1'b0,
    // Disable back-end profiling counters and return zero when 0. cpu_ooo
    // passes its build option; the standalone default enables counters.
    parameter int unsigned PERF_COUNTERS = 1,
    // 1: the vector CSRs exist and need mstatus.VS (reorder buffer legality),
    // and MUL_RS's shim runs vsetvli/vsetivli/vsetvl, whose results go out on
    // CDB slot 5 and whose vl/vtype updates leave on o_vcfg_commit.
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256,
    // The LQ registers its same-sector matches from the coherent L1D's store
    // pushes and atomic state; cpu_ooo, which supplies both, enables it.
    parameter bit REGISTERED_SECTOR_MATCH = 1'b0,
    // Committed cached stores leave the SQ into the coalescing post-commit
    // write buffer (store_wbuf), which owns the cached write port to the
    // router; cpu_ooo enables it with the coherent hierarchy.
    parameter bit STORE_WBUF = 1'b0,
    // A second port can update Normal RAM while the hart is running.
    parameter bit NORMAL_MEMORY_WRITER = 1'b0
) (
    // Coherent store ownership and selected atomic context.
    input logic i_coherent_store_pending = 1'b0,
    input logic i_coherent_store_ready = 1'b1,
    input logic i_coherent_sc_pending = 1'b0,
    input logic i_coherent_atomic_live = 1'b0,
    input logic [7:0] i_coherent_block_valid = '0,
    input logic [7:0][7:0] i_coherent_block_word_mask = '1,
    input logic [7:0][riscv_pkg::XLEN-1:0] i_coherent_block_addr = '0,
    // The L1D write port's store push and its address.
    input logic i_coherent_store_push = 1'b0,
    input logic [riscv_pkg::XLEN-1:0] i_coherent_store_push_addr = '0,
    input logic i_coherent_cut_hold = 1'b0,
    output logic o_coherent_sc_valid,
    input logic i_coherent_sc_ready = 1'b0,
    output logic [riscv_pkg::XLEN-1:0] o_coherent_sc_addr,
    output logic [2:0] o_coherent_sc_size,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coherent_sc_tag,
    input logic i_coherent_sc_result_valid = 1'b0,
    output logic o_coherent_sc_result_ready,
    input logic i_coherent_sc_success = 1'b0,
    input logic i_coherent_sc_error = 1'b0,
    input logic i_coherent_sc_write_done = 1'b0,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_coherent_sc_write_tag = '0,
    output logic o_coherent_reservation_valid,
    output logic [riscv_pkg::XLEN-1:0] o_coherent_reservation_addr,
    output logic [2:0] o_coherent_reservation_size,
    input logic i_coherent_atomic_protected = 1'b0,
    // A pending interrupt won arbitration before this head could start.
    input logic i_atomic_start_hold = 1'b0,
    output logic o_coherent_arm_valid,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coherent_arm_tag,
    output logic [1:0] o_coherent_read_kind,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coherent_read_tag,
    output logic o_coherent_write_sc,
    output logic o_coherent_write_zero,
    // Zicbom requests for the coherent hierarchy (store_queue CMO_HOME).
    output logic o_cmo_valid,
    output riscv_pkg::cmo_kind_e o_cmo_kind,
    output logic [riscv_pkg::XLEN-1:0] o_cmo_addr,
    input logic i_cmo_ready = 1'b0,
    input logic i_cmo_done = 1'b0,
    output logic o_coherent_write_more,
    output logic o_coherent_next_same,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coherent_sq_write_tag,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coherent_amo_write_tag,
    input logic i_clk,
    input logic i_rst_n,

    // =========================================================================
    // FRM CSR (dynamic rounding-mode resolution at dispatch, and the ROB's
    // reserved-frm legality check)
    // =========================================================================
    input logic [2:0] i_frm_csr,

    // =========================================================================
    // ROB Allocation Interface (from Dispatch)
    // =========================================================================
    input  riscv_pkg::reorder_buffer_alloc_req_t  i_alloc_req,
    output riscv_pkg::reorder_buffer_alloc_resp_t o_alloc_resp,

    // Slot-2 allocation port for 2-wide dispatch.  alloc_valid_2 asserts only
    // when alloc_valid is also set.
    input  riscv_pkg::reorder_buffer_alloc_req_t  i_alloc_req_2,
    output riscv_pkg::reorder_buffer_alloc_resp_t o_alloc_resp_2,

    // =========================================================================
    // FU Completion Inputs
    // A valid internal adapter output takes priority on slots 0 to 5 and 7,
    // including vector configuration on slot 5. A valid i_fu_complete_6
    // takes priority over the pipelined FP adapter on slot 6.
    // =========================================================================
    input riscv_pkg::fu_complete_t i_fu_complete_0,
    input riscv_pkg::fu_complete_t i_fu_complete_1,
    input riscv_pkg::fu_complete_t i_fu_complete_2,
    input riscv_pkg::fu_complete_t i_fu_complete_3,
    input riscv_pkg::fu_complete_t i_fu_complete_4,
    input riscv_pkg::fu_complete_t i_fu_complete_5,
    input riscv_pkg::fu_complete_t i_fu_complete_6,
    input riscv_pkg::fu_complete_t i_fu_complete_7,

    // =========================================================================
    // CDB Grant (one bit per slot)
    // Each grant applies to the producer selected for that slot. Test drivers
    // sharing a slot with an internal producer must coordinate their offers
    // and consume a grant only when their packet was selected.
    // =========================================================================
    output logic [riscv_pkg::NumFus-1:0] o_cdb_grant,

    // =========================================================================
    // CDB Broadcast Output (observation only: test benches and debug; both lanes)
    // =========================================================================
    output riscv_pkg::cdb_broadcast_t o_cdb,
    output riscv_pkg::cdb_broadcast_t o_cdb_2,

    // =========================================================================
    // ROB Branch Update Interface (from Branch Unit)
    // =========================================================================
    input riscv_pkg::reorder_buffer_branch_update_t i_branch_update,

    // =========================================================================
    // ROB Checkpoint Recording (from Dispatch)
    // =========================================================================
    input logic                                    i_rob_checkpoint_valid,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] i_rob_checkpoint_id,

    // =========================================================================
    // Commit Outputs (the internal commit buses, registered and combinational)
    // =========================================================================
    output riscv_pkg::reorder_buffer_commit_t o_commit,
    // The vl/vtype update of a vector-config instruction on o_commit (VECTOR)
    output riscv_pkg::vcfg_commit_t           o_vcfg_commit,
    // Some ROB entry is a vector-config instruction (registered)
    output logic                              o_vcfg_in_flight,
    // The vector memory table, for the load and store queues' range-ordering
    // holds (all entries dead in a core without the vector unit)
    input  riscv_pkg::vmt_view_t              i_vmt = '0,
    // No retired vector memory instruction is still accessing memory
    // (registered); FENCE, FENCE.I, SFENCE.VMA and SC wait for it (V-O4)
    input  logic                              i_vmem_quiet = 1'b1,
    // Vector low-BRAM store invalidation for L0 cache and LR/SC reservations
    input  logic                              i_vec_inval_valid = 1'b0,
    input  logic [       riscv_pkg::XLEN-1:0] i_vec_inval_addr = '0,
    output riscv_pkg::reorder_buffer_commit_t o_commit_comb,
    output logic                              o_commit_valid_raw,
    output logic                              o_commit_misprediction_raw,
    output logic                              o_commit_correct_branch_raw,
    output logic                              o_commit_correct_branch_2_raw,
    output logic                              o_head_commit_misprediction_candidate,

    // Commit slot 2 (head+1), valid only for two-wide retirement. Registered
    // outputs follow one cycle later; full flush masks valid. Consumers must
    // ignore invalid payloads.
    output riscv_pkg::reorder_buffer_commit_t o_commit_2,
    output riscv_pkg::reorder_buffer_commit_t o_commit_comb_2,
    output logic                              o_commit_2_valid_raw,

    // =========================================================================
    // ROB External Coordination
    // =========================================================================
    output logic                                                o_csr_start,
    input  logic                                                i_csr_done,
    output logic                                                o_trap_pending,
    output logic                  [        riscv_pkg::XLEN-1:0] o_trap_pc,
    output logic                                                o_head_is_wfi,
    // Head is an AMO (trap unit's AMO interrupt shield; see reorder_buffer).
    output logic                                                o_head_is_amo,
    // The head memory instruction's fields (reorder_buffer).
    output logic                  [                        2:0] o_head_mem_funct3,
    output logic                  [                        4:0] o_head_mem_rs2,
    output logic                  [riscv_pkg::RegAddrWidth-1:0] o_head_dest_reg,
    output logic                                                o_head_dest_rf,
    output logic                                                o_head_dest_valid,
    output logic                                                o_head_mem_store,
    output logic                                                o_head_mem_fp_store,
    output logic                                                o_head_mem_atomic,
    output logic                  [        riscv_pkg::XLEN-1:0] o_head_fallthrough_pc,
    // Regfile-bypass field pre-decodes for cpu_ooo's bypass_p*_we_q
    // qualifiers, for timing only (see the reorder_buffer port comment).
    output logic                                                o_head_bypass_int_we_early,
    output logic                                                o_head_bypass_fp_we_early,
    output logic                                                o_head_next_bypass_int_we_early,
    output logic                                                o_head_next_bypass_fp_we_early,
    output logic                                                o_head_dir_train_early,
    output logic                                                o_head_branch_taken_early,
    output logic                                                o_head_next_dir_train_early,
    output logic                                                o_head_next_branch_taken_early,
    // Retired-next-PC precompute for cpu_ooo's interrupt_resume_pc, for
    // timing only (see the reorder_buffer port comment).
    output logic                  [        riscv_pkg::XLEN-1:0] o_head_retired_next_pc,
    output logic                  [        riscv_pkg::XLEN-1:0] o_head_next_retired_next_pc,
    output riscv_pkg::exc_cause_t                               o_trap_cause,
    output logic                  [        riscv_pkg::XLEN-1:0] o_trap_value,
    output logic                  [                       31:0] o_trap_insn,
    // RVY: the ROB head's CSR address and value (reorder_buffer port comment).
    output logic                  [                       11:0] o_rvy_head_csr_addr,
    output logic                  [        riscv_pkg::ValW-1:0] o_rvy_head_value,
    // The ROB head's exception is a bus-response access fault from the LQ or
    // SQ, and o_head_bus_fault_va is its virtual address (cause 5 or 7 xtval
    // in place of o_trap_value, which is zero for these faults).
    output logic                                                o_head_bus_fault,
    output logic                  [        riscv_pkg::XLEN-1:0] o_head_bus_fault_va,
    input  logic                                                i_trap_taken,
    output logic                                                o_mret_start,
    output logic                                                o_mret_start_is_sret,
    output logic                                                o_mret_start_is_dret,
    input  logic                                                i_mret_done,
    input  logic                  [        riscv_pkg::XLEN-1:0] i_mepc,
    input  logic                  [        riscv_pkg::XLEN-1:0] i_sepc,
    input  logic                  [        riscv_pkg::XLEN-1:0] i_dpc,
    input  logic                                                i_interrupt_pending,

    // Current privilege (PrivM/PrivS/PrivU), forwarded to the ROB for its
    // allocation-time CSR/xRET legality snapshot.
    input logic [1:0] i_priv,

    // Pre-composed privilege-legality bits from csr_file, sampled at ROB
    // allocation (see reorder_buffer).
    input logic [riscv_pkg::CounterMaskBits-1:0] i_counter_blocked,
    input logic i_stimecmp_blocked,
    input logic i_mireg_illegal = 1'b0,
    input logic [7:0] i_stateen_blocked = '0,
    input logic i_sireg_illegal = 1'b0,
    input logic i_stopei_illegal = 1'b0,
    // RVY: the PCC lacks the system-register permission (see the ROB).
    input logic i_rvy_asr_denied = 1'b0,
    // RVY: stidc ([0]) and utidc ([1]) blocked by Smstateen (see the ROB).
    input logic [1:0] i_rvy_tidc_blocked = '0,
    // RVY: the bits above XLEN of a JAL or JALR link (reorder_buffer).
    input logic [riscv_pkg::YValW-1:riscv_pkg::XLEN] i_rvy_link_hi = '0,
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: Integer Pointer Mode, where ddc authorises data accesses;
    // ddc decoded for that check and its load and store rules (csr_file,
    // registered), and the cycle after ddc changes, when they settle.
    input logic i_rvy_int_mode = 1'b0,
    input riscv_pkg::yacc_t i_rvy_ddc_acc = '0,
    input riscv_pkg::yauth_t i_rvy_ddc_yauth = '0,
    input logic i_rvy_ddc_settling = 1'b0,
`endif
    input logic i_sret_illegal,
    input logic i_sfence_illegal,
    input logic i_wfi_illegal,
    input logic i_priv_is_u,
    input logic i_debug_mode,

    // Raw mcounteren CY/TM/IR/HPM3..10 bits forwarded across the CSR/ROB interface;
    // allocation legality uses the privilege-resolved i_counter_blocked.
    input logic [riscv_pkg::CounterMaskBits-1:0] i_mcounteren,
    // mstatus.FS == Off, sampled by the ROB's FP-op legality check at
    // allocation.
    input logic                                  i_mstatus_fs_off,
    input logic                                  i_mstatus_vs_off = 1'b1,
    input logic                                  i_trap_misaligned_accesses,

    // =========================================================================
    // Data translation. The state inputs are registered in csr_file and
    // change only with a full flush (translation CSR write, trap, or xRET).
    // The page-table walker is in cpu_ooo, reached through the walk ports.
    // =========================================================================
    input  logic                                               i_translation_active,
    // Registered copies of i_translation_active for the queue muxes below.
    input  logic [5:0]                                         i_queue_translation_active,
    input  logic                                               i_mmu_sum,
    input  logic                                               i_mmu_mxr,
    input  logic                                               i_mmu_eff_priv_u,
    // Ssnpm pointer-masking mode of data accesses (registered in csr_file;
    // see riscv_pkg "Pointer masking"). It changes only after a senvcfg write
    // commits (ID holds younger instructions until then) or with a full
    // flush.
    input  riscv_pkg::pm_mode_t                                i_mmu_pm_mode,
    // The CSR file's registered translation-invalidate pulse. With the ROB's
    // SFENCE.VMA window it invalidates the DTLB and walker. Pipeline recovery
    // for the CSR write is separate: the ROB serializer classifies the CSR at
    // allocation and drains committed stores before it retires.
    input  logic                                               i_csr_translation_flush_req,
    // The DTLB flash-invalidate, exported for the walker's discard input:
    // the SFENCE.VMA window OR i_csr_translation_flush_req.
    output logic                                               o_tlb_invalidate,
    // Satp root switch or MPRV change: flush every TLB entry (with no filter).
    input  logic                                               i_csr_tlb_flush_all_req,
    // The TLB flush command: the retiring SFENCE.VMA's filter, or flush-all
    // for i_csr_tlb_flush_all_req.
    output riscv_pkg::tlb_flush_t                              o_tlb_flush,
    // satp.ASID that translations are tagged with (registered with the rest
    // of the translation bundle).
    input  logic                  [   riscv_pkg::AsidBits-1:0] i_mmu_asid,
    output logic                                               o_walk_req_valid,
    input  logic                                               i_walk_req_ready,
    output logic                  [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    output logic                                               o_walk_hold,
    input  logic                                               i_walk_resp_valid,
    input  riscv_pkg::ptw_resp_t                               i_walk_resp,
    // RVY: the capability field and A=0 mark of i_walk_resp (PTE bits 58:55;
    // riscv-cheri pte.rvy).
    input  riscv_pkg::ptw_rvy_t                                i_walk_resp_rvy = '0,
    // RVY (Svyrg): mstatus.YRGE, UYRG and SYRG, registered like SUM and MXR.
    input  logic                                               i_mmu_yrge = 1'b0,
    input  logic                                               i_mmu_uyrg = 1'b0,
    input  logic                                               i_mmu_syrg = 1'b0,

    // Widen-commit back-pressure: asserted when the downstream slot-2
    // retire path can accept a second commit this cycle.  cpu_ooo holds it
    // high, since slot 2 has its own register-file write ports, except during
    // debug single step, which forces one-wide commit.
    input logic i_widen_commit_ok,
    input logic i_commit_hold,

    // =========================================================================
    // Flush
    // =========================================================================
    input logic                                        i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic                                        i_flush_all,
    input logic                                        i_flush_after_head_commit,
    input logic                                        i_backend_recovery_hold,
    // Register copies of i_backend_recovery_hold for the dispatch router, one
    // per station ([0] INT_RS, [1] MUL_RS, [2] MEM_RS, [3] FP_RS).
    input logic [3:0]                                  i_station_backend_recovery_hold,
    // A cached store is in flight. Block LQ launches throughout its handshake
    // to avoid overwriting the router's single pending-load register.
    input logic                                        i_slow_write_inflight,
    // Protect the single uncached response owner until a variable-latency
    // read has returned. This is separate from an unaccepted router request.
    input logic                                        i_uncached_read_busy = 1'b0,
    // A cached load response is held behind the fast tier's fixed-latency
    // beat this cycle (router). The LQ registers it into its launch hold so
    // one launch is skipped and the held response gets the port.
    input logic                                        i_cached_read_held,
    // Router pending status must block the next LQ handoff through acceptance,
    // without another register. On full flush it distinguishes canceled pending
    // requests from accepted requests whose responses must still drain.
    input logic                                        i_lq_mem_request_pending,

    // DMA coherence handshake: the cache hierarchy's sequencer to
    // lq_coherence_port. Admit fires on ready, inval fires on done, release
    // is a pulse.
    input  logic                                       i_coh_admit_valid,
    input  logic [riscv_pkg::DmaCoherenceLockBits-1:0] i_coh_admit_slot,
    input  logic [                riscv_pkg::XLEN-1:0] i_coh_admit_addr,
    // The cut's address in its capture cycle (the L1D's probe channel).
    input  logic [                riscv_pkg::XLEN-1:0] i_coh_cut_capture_addr = '0,
    output logic                                       o_coh_admit_ready,
    output logic                                       o_coh_admit_clean,
    input  logic                                       i_coh_inval_valid,
    input  logic [riscv_pkg::DmaCoherenceLockBits-1:0] i_coh_inval_slot,
    output logic                                       o_coh_inval_done,
    input  logic                                       i_coh_release_valid,
    input  logic [riscv_pkg::DmaCoherenceLockBits-1:0] i_coh_release_slot,

    // =========================================================================
    // Early Misprediction Recovery
    // =========================================================================
    input logic                                        i_early_recovery_flush,
    input logic                                        i_early_recovery_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_early_recovery_tag,

    // =========================================================================
    // ROB Status
    // =========================================================================
    // FENCE.I cache-sync handshake (rob_serializer <-> the cache hierarchy).
    input  logic i_fence_i_sync_done,
    output logic o_fence_i_sync_req,
    output logic o_fence_i_flush,
    output logic o_fence_class_flush_event,
    output logic o_translation_csr_commit_shadow,

    // Shared committed-store drain status for trap/xRET, fence/AMO, and
    // router-accepted device reads, plus the store queue's copy of it for the
    // trap unit (equal on every cycle).
    output logic                                        o_sq_committed_empty,
    output logic                                        o_sq_committed_empty_trap,
    output logic                                        o_rob_full,
    output logic                                        o_rob_full_for_2,
    output logic                                        o_rob_empty,
    output logic [  riscv_pkg::ReorderBufferTagWidth:0] o_rob_count,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_head_tag,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_vector_head_tag,
    output logic                                        o_head_valid,
    output logic                                        o_head_done,

    // =========================================================================
    // ROB Entry State
    // =========================================================================
    output logic [riscv_pkg::ReorderBufferDepth-1:0] o_rob_entry_done_vec,
    input  logic [riscv_pkg::ReorderBufferDepth-1:0] i_rob_entry_epoch,

    // =========================================================================
    // Dispatch Done-Entry Bypass (generic source ports)
    // =========================================================================
    // Channels 1-3: slot-1 source tags. Channels 4-6: slot-2 source tags.
    // Production dispatch presents a valid query for every unresolved source;
    // the FP capture-edge wait register relies on that interface contract.
    input  logic                                        i_bypass_valid_1,
    input  logic [BYPASS_TAG_COPIES-1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_1,
    output logic [                 riscv_pkg::ValW-1:0] o_bypass_value_1,
    input  logic                                        i_bypass_valid_2,
    input  logic [BYPASS_TAG_COPIES-1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_2,
    output logic [                 riscv_pkg::ValW-1:0] o_bypass_value_2,
    input  logic                                        i_bypass_valid_3,
    input  logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_3,
    output logic [                 riscv_pkg::ValW-1:0] o_bypass_value_3,
    input  logic                                        i_bypass_valid_4,
    input  logic [BYPASS_TAG_COPIES-1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_4,
    output logic [                 riscv_pkg::ValW-1:0] o_bypass_value_4,
    input  logic                                        i_bypass_valid_5,
    input  logic [BYPASS_TAG_COPIES-1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_5,
    output logic [                 riscv_pkg::ValW-1:0] o_bypass_value_5,
    input  logic                                        i_bypass_valid_6,
    input  logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_6,
    output logic [                 riscv_pkg::ValW-1:0] o_bypass_value_6,
    // Per-station register copies of the six requests (index
    // riscv_pkg::RepairCopy*; element k is channel k+1), equal to the ports
    // above on every cycle: INT_RS, MUL_RS and MEM_RS read their own copy.
    input  logic [riscv_pkg::RepairCopies-1:0][5:0]     i_station_bypass_valid,
    input  logic [riscv_pkg::RepairCopies-1:0][5:0][riscv_pkg::ReorderBufferTagWidth-1:0]
        i_station_bypass_tag,

    // =========================================================================
    // RAT Source Lookups (combinational)
    // =========================================================================
    // Slot-1 source lookups
    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_int_src1_addr,
    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_int_src2_addr,
    output riscv_pkg::rat_lookup_t                               o_int_src1,
    output riscv_pkg::rat_lookup_t                               o_int_src2,

    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_fp_src1_addr,
    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_fp_src2_addr,
    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_fp_src3_addr,
    output riscv_pkg::rat_lookup_t                               o_fp_src1,
    output riscv_pkg::rat_lookup_t                               o_fp_src2,
    output riscv_pkg::rat_lookup_t                               o_fp_src3,

    // Slot-2 source lookups (2-wide dispatch).  Driven with slot-2's source
    // addresses; the integer results feed slot-2 rename in dispatch.
    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_int_src1_addr_2,
    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_int_src2_addr_2,
    output riscv_pkg::rat_lookup_t                               o_int_src1_2,
    output riscv_pkg::rat_lookup_t                               o_int_src2_2,

    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_fp_src1_addr_2,
    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_fp_src2_addr_2,
    input  logic                   [riscv_pkg::RegAddrWidth-1:0] i_fp_src3_addr_2,
    output riscv_pkg::rat_lookup_t                               o_fp_src1_2,
    output riscv_pkg::rat_lookup_t                               o_fp_src2_2,
    output riscv_pkg::rat_lookup_t                               o_fp_src3_2,

    // RAT Regfile data - slot 1
    input logic [riscv_pkg::ValW-1:0] i_int_regfile_data1,
    input logic [riscv_pkg::ValW-1:0] i_int_regfile_data2,
    input logic [riscv_pkg::FLEN-1:0] i_fp_regfile_data1,
    input logic [riscv_pkg::FLEN-1:0] i_fp_regfile_data2,
    input logic [riscv_pkg::FLEN-1:0] i_fp_regfile_data3,

    // RAT Regfile data - slot 2 (2-wide dispatch)
    input logic [riscv_pkg::ValW-1:0] i_int_regfile_data1_2,
    input logic [riscv_pkg::ValW-1:0] i_int_regfile_data2_2,
    input logic [riscv_pkg::FLEN-1:0] i_fp_regfile_data1_2,
    input logic [riscv_pkg::FLEN-1:0] i_fp_regfile_data2_2,
    input logic [riscv_pkg::FLEN-1:0] i_fp_regfile_data3_2,

    // =========================================================================
    // RAT Rename (from Dispatch)
    // =========================================================================
    // Slot 1
    input logic                                        i_rat_alloc_valid,
    input logic                                        i_rat_alloc_dest_rf,
    input logic [         riscv_pkg::RegAddrWidth-1:0] i_rat_alloc_dest_reg,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rat_alloc_rob_tag,

    // Slot 2 (2-wide dispatch).  valid_2 asserts when slot-2 renames a dest.
    input logic                                        i_rat_alloc_valid_2,
    input logic                                        i_rat_alloc_dest_rf_2,
    input logic [         riscv_pkg::RegAddrWidth-1:0] i_rat_alloc_dest_reg_2,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rat_alloc_rob_tag_2,

    // =========================================================================
    // RAT Checkpoint Save (from Dispatch on branch allocation)
    // =========================================================================
    input logic                                        i_checkpoint_save,
    input logic [    riscv_pkg::CheckpointIdWidth-1:0] i_checkpoint_id,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_checkpoint_branch_tag,
    input logic [           riscv_pkg::RasPtrBits-1:0] i_ras_tos,
    input logic [             riscv_pkg::RasPtrBits:0] i_ras_valid_count,
    input logic [                 riscv_pkg::XLEN-1:0] i_ras_top,
    // Slot-2-branch checkpoint flag: RAT overlays
    // slot-1's same-cycle rename onto the snapshot when this asserts.
    input logic                                        i_checkpoint_save_for_slot2,

    // Dispatch candidates are qualified by atomic bundle fire:
    // i_rat_alloc_valid = i_alloc_fire && i_alloc_has_dest, likewise for slot 2.
    // A saved checkpoint's slot-2 flag equals i_checkpoint_slot2_candidate.
    // The RAT applies fire after selecting candidates for timing.
    input logic i_alloc_fire,
    input logic i_alloc_has_dest,
    input logic i_alloc_has_dest_2,
    input logic i_checkpoint_slot2_candidate,

    // =========================================================================
    // RAT Checkpoint Restore (from flush controller on misprediction)
    // =========================================================================
    input  logic                                    i_checkpoint_restore,
    input  logic [riscv_pkg::CheckpointIdWidth-1:0] i_checkpoint_restore_id,
    input  logic                                    i_checkpoint_restore_reclaim_all,
    input  logic [   riscv_pkg::NumCheckpoints-1:0] i_checkpoint_flush_free_mask,
    output logic [       riscv_pkg::RasPtrBits-1:0] o_ras_tos,
    output logic [         riscv_pkg::RasPtrBits:0] o_ras_valid_count,
    output logic [             riscv_pkg::XLEN-1:0] o_ras_top,

    // =========================================================================
    // RAT Checkpoint Free (from the flush controller, when a branch releases
    // its checkpoint at commit or recovery)
    // =========================================================================
    input logic                                    i_checkpoint_free,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] i_checkpoint_free_id,
    input logic                                    i_checkpoint_free_2,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] i_checkpoint_free_id_2,

    // =========================================================================
    // RAT Checkpoint Availability
    // =========================================================================
    output logic                                    o_checkpoint_available,
    output logic [riscv_pkg::CheckpointIdWidth-1:0] o_checkpoint_alloc_id,

    // =========================================================================
    // RS Dispatch (from Dispatch)
    // =========================================================================
    input riscv_pkg::rs_dispatch_t i_rs_dispatch,
    input riscv_pkg::rs_dispatch_t i_int_rs_dispatch,
    input riscv_pkg::rs_dispatch_t i_mul_rs_dispatch,
    input riscv_pkg::rs_dispatch_t i_mem_rs_dispatch,
    input riscv_pkg::rs_dispatch_t i_fp_rs_dispatch,
    // Slot-2 RS dispatch ports (2-wide dispatch).  The dispatch unit drives
    // the slot-2 packet on the port for the RS family matching slot-2's
    // rs_type, asserting .valid only there when slot-2 fires.
    input riscv_pkg::rs_dispatch_t i_int_rs_dispatch_2,
    input riscv_pkg::rs_dispatch_t i_mul_rs_dispatch_2,
    input riscv_pkg::rs_dispatch_t i_mem_rs_dispatch_2,
    input riscv_pkg::rs_dispatch_t i_fp_rs_dispatch_2,
    output logic o_rs_full,

    // =========================================================================
    // RS Issue (to Functional Unit)
    // =========================================================================
    output riscv_pkg::rs_issue_t o_rs_issue,
    // Separate register copy of INT_RS's port-0 stage-2 tag, loaded on the
    // same edge; branch resolution in cpu_ooo uses it only for its checkpoint
    // and age compares.
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_rs_issue_branch_predicate_tag,
    input logic i_rs_fu_ready,

    // =========================================================================
    // RS Status (INT_RS)
    // =========================================================================
    output logic                              o_int_rs_full,
    output logic                              o_int_rs_full_for_2,
    output logic                              o_rs_empty,
    output logic [$clog2(INT_RS_DEPTH+1)-1:0] o_rs_count,

    // =========================================================================
    // MUL_RS (Integer multiply/divide, depth 4)
    // =========================================================================
    output riscv_pkg::rs_issue_t                                           o_mul_rs_issue,
    input  logic                                                           i_mul_rs_fu_ready,
    output logic                                                           o_mul_rs_full,
    output logic                                                           o_mul_rs_full_for_2,
    output logic                                                           o_mul_rs_empty,
    output logic                 [$clog2(riscv_pkg::MulRsDepth + 1) - 1:0] o_mul_rs_count,

    // =========================================================================
    // MEM_RS (Load/store, depth 8)
    // =========================================================================
    output riscv_pkg::rs_issue_t                                           o_mem_rs_issue,
    input  logic                                                           i_mem_rs_fu_ready,
    output logic                                                           o_mem_rs_full,
    output logic                                                           o_mem_rs_full_for_2,
    output logic                                                           o_mem_rs_empty,
    output logic                 [$clog2(riscv_pkg::MemRsDepth + 1) - 1:0] o_mem_rs_count,

    // =========================================================================
    // FP_RS (every FP compute operation, riscv_pkg::FpRsDepth entries)
    // =========================================================================
    output riscv_pkg::rs_issue_t                                          o_fp_rs_issue,
    input  logic                                                          i_fp_rs_fu_ready,
    output logic [FP_FULL_COPIES-1:0] o_fp_rs_full,
    output logic                                                          o_fp_rs_full_for_2,
    output logic                                                          o_fp_rs_empty,
    output logic                 [$clog2(riscv_pkg::FpRsDepth + 1) - 1:0] o_fp_rs_count,

    // =========================================================================
    // Store Queue: Memory Write Interface
    // =========================================================================
    output logic                                              o_sq_mem_write_en,
    output logic                 [       riscv_pkg::XLEN-1:0] o_sq_mem_write_addr,
    output logic                 [riscv_pkg::MemDataBits-1:0] o_sq_mem_write_data,
    output logic                 [riscv_pkg::MemStrbBits-1:0] o_sq_mem_write_byte_en,
    output logic                                              o_sq_mem_write_buffered,
    output riscv_pkg::mem_size_e                              o_sq_mem_write_size,
    output logic                                              o_sq_mem_write_is_mmio,
    output logic                                              o_sq_mem_write_is_cached,
    // RVY: the SQ write is a capability store; its high dword and its tag
    // (store_queue). Zero without RVY.
    output logic                                              o_sq_mem_write_cap,
    output logic                 [       riscv_pkg::XLEN-1:0] o_sq_mem_write_hi,
    output logic                                              o_sq_mem_write_ctag,
    input  logic                                              i_sq_mem_write_done,
    input  logic                                              i_sq_mem_write_error = 1'b0,
    output logic                                              o_uncached_store_pending,
    input  logic                                              i_uncached_store_shield = 1'b0,

    // =========================================================================
    // Load Queue: Memory Interface
    // =========================================================================
    output logic                                                     o_lq_mem_read_en,
    output logic                                                     o_lq_mem_addr_valid,
    output logic                 [              riscv_pkg::XLEN-1:0] o_lq_mem_read_addr,
    output riscv_pkg::mem_size_e                                     o_lq_mem_read_size,
    // RVY: the LQ read is a capability load.
    output logic                                                     o_lq_mem_read_cap,
    // Cached-tier slot id of the launching load; responses come back tagged
    // (is_cached + id) so the LQ knows which outstanding load they answer.
    output logic                 [riscv_pkg::CachedLoadSlotBits-1:0] o_lq_mem_read_id,
    // The launching load is an LR or an AMO (no line request shared with
    // other loads).
    output logic                                                     o_lq_mem_read_no_merge,
    // The launching load reads a device, the DDR alias, or an NC or IO page
    // of low BRAM.
    output logic                                                     o_lq_mem_read_is_mmio,
    input  logic                 [       riscv_pkg::MemDataBits-1:0] i_lq_mem_read_data,
    // RVY, with i_lq_mem_read_data: the other dword of the read dword's
    // 16-byte granule and the granule's capability tag.
    input  logic                 [              riscv_pkg::XLEN-1:0] i_lq_mem_read_hi = '0,
    input  logic                                                     i_lq_mem_read_ctag = 1'b0,
    input  logic                                                     i_lq_mem_read_valid,
    input  logic                                                     i_lq_mem_read_error = 1'b0,
    input  logic                                                     i_lq_mem_read_is_cached,
    input  logic                 [riscv_pkg::CachedLoadSlotBits-1:0] i_lq_mem_read_id,

    // =========================================================================
    // Load Queue: Status
    // =========================================================================
    output logic                                    o_lq_full,
    output logic                                    o_lq_full_for_2,
    output logic                                    o_lq_empty,
    output logic [$clog2(riscv_pkg::LqDepth+1)-1:0] o_lq_count,

    // =========================================================================
    // Store Queue: Status
    // =========================================================================
    output logic                                    o_sq_full,
    output logic                                    o_sq_full_for_2,
    output logic                                    o_sq_empty,
    output logic [$clog2(riscv_pkg::SqDepth+1)-1:0] o_sq_count,

    // =========================================================================
    // AMO Memory Write Interface (from LQ)
    // =========================================================================
    output logic                              o_amo_mem_write_en,
    output logic [       riscv_pkg::XLEN-1:0] o_amo_mem_write_addr,
    output logic [riscv_pkg::MemDataBits-1:0] o_amo_mem_write_data,
    output logic                              o_amo_mem_write_is_dword,
    // Registered cached-tier flag of o_amo_mem_write_addr (load_queue).
    output logic                              o_amo_mem_write_is_cached,
    // RVY: the AMO write is an AMOSWAP.Y's: the granule's high dword and the
    // tag to store, beside the low dword in o_amo_mem_write_data
    // (load_queue). Zero without RVY.
    output logic                              o_amo_mem_write_cap,
    output logic [       riscv_pkg::XLEN-1:0] o_amo_mem_write_hi,
    output logic                              o_amo_mem_write_ctag,
    input  logic                              i_amo_mem_write_done,
    input  logic                              i_amo_mem_write_error = 1'b0,

    // =========================================================================
    // Profiling Snapshot Interface
    // =========================================================================
    input  logic        i_perf_snapshot_capture,
    input  logic [ 7:0] i_perf_counter_select,
    output logic [63:0] o_perf_counter_data,
    // Per-cycle event pulses of the back-end counters, for the HPM counters.
    output logic [63:0] o_perf_event_pulse_q,

    // Width-funnel perf observers (registered at their sources, profiling
    // only).  Counted as top-level counters in perf_counter_aggregator, not
    // in this wrapper's back-end counter block.
    output logic o_perf_mem_rs_two_ready_one_issued,
    output logic o_perf_cdb_oversubscribed
);

  initial begin
    if (INT_RS_DEPTH < 2 || INT_RS_DEPTH > riscv_pkg::ReorderBufferDepth ||
        (INT_RS_DEPTH & (INT_RS_DEPTH - 1)) != 0)
      $fatal(1, "INT_RS_DEPTH must be a power of two between 2 and ROB depth");
  end

  // ===========================================================================
  // Internal commit bus: ROB -> RAT / SQ / SC
  // ===========================================================================
  // The combinational bus supports same-cycle misprediction detection.
  // Registered commits feed RAT, SQ, SC, and coherence for timing, with valid
  // masked during full flush. Only non-stores overlap a full flush. The SQ
  // also uses raw ROB store-commit pulses to clear committed-empty early.
  riscv_pkg::reorder_buffer_commit_t commit_bus;
  // Separate valid from payload so only valid resets.
  logic commit_bus_q_valid;
  // Pre-flush-mask registered valid (scan-only consumers; see
  // commit_bus_pipeline port comment).
  logic commit_bus_q_valid_raw;
  riscv_pkg::reorder_buffer_commit_t commit_bus_q;
  logic commit_q_dest_valid;
  logic commit_q_dest_rf;
  logic [riscv_pkg::RegAddrWidth-1:0] commit_q_dest_reg;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] commit_q_tag;
  logic commit_q_is_sc;
  logic commit_q_is_store_like;
  logic commit_q_sc_failed;
  logic commit_valid_raw;
  logic commit_store_like_raw;

  // Slot 2 never carries SC, AMO, or LR, so it needs no SC fields. Reset its
  // valid separately from payload, as for slot 1.
  riscv_pkg::reorder_buffer_commit_t commit_bus_2;
  riscv_pkg::reorder_buffer_commit_t commit_bus_2_q;
  logic commit_bus_2_q_valid;
  logic commit_bus_2_q_valid_raw;
  logic commit_q_2_dest_valid;
  logic commit_q_2_dest_rf;
  logic [riscv_pkg::RegAddrWidth-1:0] commit_q_2_dest_reg;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] commit_q_2_tag;
  logic commit_q_2_is_store_like;
  logic commit_2_valid_raw;
  logic commit_2_store_like_raw;

  // Registers for both commit slots (commit_bus/commit_bus_pipeline.sv).
  commit_bus_pipeline commit_bus_pipeline_inst (
      .i_clk                     (i_clk),
      .i_rst_n                   (i_rst_n),
      .i_flush_all               (i_flush_all),
      .i_commit_bus              (commit_bus),
      .i_commit_bus_2            (commit_bus_2),
      .o_commit_bus_q            (commit_bus_q),
      .o_commit_bus_q_valid      (commit_bus_q_valid),
      .o_commit_bus_q_valid_raw  (commit_bus_q_valid_raw),
      .o_commit_q_dest_valid     (commit_q_dest_valid),
      .o_commit_q_dest_rf        (commit_q_dest_rf),
      .o_commit_q_dest_reg       (commit_q_dest_reg),
      .o_commit_q_tag            (commit_q_tag),
      .o_commit_q_is_sc          (commit_q_is_sc),
      .o_commit_q_is_store_like  (commit_q_is_store_like),
      .o_commit_q_sc_failed      (commit_q_sc_failed),
      .o_commit_bus_2_q          (commit_bus_2_q),
      .o_commit_bus_2_q_valid    (commit_bus_2_q_valid),
      .o_commit_bus_2_q_valid_raw(commit_bus_2_q_valid_raw),
      .o_commit_q_2_dest_valid   (commit_q_2_dest_valid),
      .o_commit_q_2_dest_rf      (commit_q_2_dest_rf),
      .o_commit_q_2_dest_reg     (commit_q_2_dest_reg),
      .o_commit_q_2_tag          (commit_q_2_tag),
      .o_commit_q_2_is_store_like(commit_q_2_is_store_like)
  );

  // Reconstruct the commit bus with the qualified valid (reset and full-flush
  // masked) for downstream consumers.
  riscv_pkg::reorder_buffer_commit_t commit_bus_q_qualified;
  always_comb begin
    commit_bus_q_qualified       = commit_bus_q;
    commit_bus_q_qualified.valid = commit_bus_q_valid;
  end
  assign o_commit_valid_raw = commit_valid_raw;

  // Slot 2 likewise: a qualified view of the registered slot-2 commit for
  // cpu_ooo's slot-2 retirement (commit_actions).
  riscv_pkg::reorder_buffer_commit_t commit_bus_2_q_qualified;
  always_comb begin
    commit_bus_2_q_qualified       = commit_bus_2_q;
    commit_bus_2_q_qualified.valid = commit_bus_2_q_valid;
  end
  assign o_commit_2_valid_raw = commit_2_valid_raw;

  // Back-end profiling counters (params, storage, accumulate/snapshot/mux) live
  // in tomasulo_perf_counters; instantiated below.

  // Expose both the raw and registered commit buses.
  assign o_commit_comb        = commit_bus;
  assign o_commit             = commit_bus_q_qualified;
  assign o_commit_comb_2      = commit_bus_2;
  assign o_commit_2           = commit_bus_2_q_qualified;

  // ROB entry valid/done vectors: valid to the RAT (stale-rename check), done
  // to the dispatch done-repair below. o_rob_entry_done_vec exports the done
  // vector for the unit bench; cpu_ooo leaves it unconnected.
  logic [riscv_pkg::ReorderBufferDepth-1:0] rob_entry_valid;
  logic [riscv_pkg::ReorderBufferDepth-1:0] rob_entry_done;
  assign o_rob_entry_done_vec = rob_entry_done;

  // Dispatch done-repair: dispatch registers up to six renamed source ROB
  // tags (three per dispatch slot). One cycle later, the ROB's done bits and
  // values for those tags go to INT_RS, MUL_RS, and MEM_RS (each updates the
  // entry it allocated), to the FP dispatch buffer, and to the store
  // early-address repair. Only slot 1 carries FP compute ops, so the
  // three-source FP buffer uses channels 1 to 3.
  logic [riscv_pkg::ValW-1:0] bypass_value_1, bypass_value_2, bypass_value_3;
  logic [riscv_pkg::ValW-1:0] bypass_value_4, bypass_value_5, bypass_value_6;
  logic done_repair_valid_1;
  logic done_repair_valid_2;
  logic done_repair_valid_3;
  logic done_repair_valid_4;
  logic done_repair_valid_5;
  logic done_repair_valid_6;
  (* max_fanout = 32 *)logic int_done_repair_valid_1;
  (* max_fanout = 32 *)logic int_done_repair_valid_2;
  (* max_fanout = 32 *)logic int_done_repair_valid_3;
  (* max_fanout = 32 *)logic int_done_repair_valid_4;
  (* max_fanout = 32 *)logic int_done_repair_valid_5;
  (* max_fanout = 32 *)logic int_done_repair_valid_6;
  assign done_repair_valid_1 =
      ENABLE_DISPATCH_DONE_REPAIR && i_bypass_valid_1 && rob_entry_done[i_bypass_tag_1[0]];
  assign done_repair_valid_2 =
      ENABLE_DISPATCH_DONE_REPAIR && i_bypass_valid_2 && rob_entry_done[i_bypass_tag_2[0]];
  assign done_repair_valid_3 =
      ENABLE_DISPATCH_DONE_REPAIR && i_bypass_valid_3 && rob_entry_done[i_bypass_tag_3];
  assign done_repair_valid_4 =
      ENABLE_DISPATCH_DONE_REPAIR && i_bypass_valid_4 && rob_entry_done[i_bypass_tag_4[0]];
  assign done_repair_valid_5 =
      ENABLE_DISPATCH_DONE_REPAIR && i_bypass_valid_5 && rob_entry_done[i_bypass_tag_5[0]];
  assign done_repair_valid_6 =
      ENABLE_DISPATCH_DONE_REPAIR && i_bypass_valid_6 && rob_entry_done[i_bypass_tag_6];

  // Each station's done lookup reads its own copy of the request.
  (* max_fanout = 32 *)logic [5:0] mul_done_repair_valid;
  (* max_fanout = 32 *)logic [5:0] mem_done_repair_valid;
  logic [5:0] int_done_repair_valid;
  for (genvar ch = 0; ch < 6; ch++) begin : gen_station_done_repair
    assign int_done_repair_valid[ch] = ENABLE_DISPATCH_DONE_REPAIR &&
        i_station_bypass_valid[riscv_pkg::RepairCopyInt][ch] &&
        rob_entry_done[i_station_bypass_tag[riscv_pkg::RepairCopyInt][ch]];
    assign mul_done_repair_valid[ch] = ENABLE_DISPATCH_DONE_REPAIR &&
        i_station_bypass_valid[riscv_pkg::RepairCopyMul][ch] &&
        rob_entry_done[i_station_bypass_tag[riscv_pkg::RepairCopyMul][ch]];
    assign mem_done_repair_valid[ch] = ENABLE_DISPATCH_DONE_REPAIR &&
        i_station_bypass_valid[riscv_pkg::RepairCopyMem][ch] &&
        rob_entry_done[i_station_bypass_tag[riscv_pkg::RepairCopyMem][ch]];
  end
`ifndef SYNTHESIS
  // Arm diagnostic checks only after reset initializes the state.
  logic sc_check_armed;
`endif
  // Each select samples the same CSR state, including on a change of mode.
  logic sq_early_translate, sq_early_addr_translate, sq_early_addr_translate_2;
  logic sq_addr_translate, sq_data_translate, lq_translate;
  assign {lq_translate, sq_data_translate, sq_addr_translate, sq_early_addr_translate_2,
          sq_early_addr_translate, sq_early_translate} = i_queue_translation_active;

  // Dispatch and early recovery drive each copy from the same D as the
  // generic signal. Equality is assumed at the wrapper's ports in formal
  // and checked in simulation after reset.
`ifdef FORMAL
  always_comb begin
    for (int copy = 0; copy < int'(riscv_pkg::RepairCopies); copy++) begin
      assume (i_station_bypass_valid[copy] == {i_bypass_valid_6, i_bypass_valid_5,
          i_bypass_valid_4, i_bypass_valid_3, i_bypass_valid_2, i_bypass_valid_1});
      assume (i_station_bypass_tag[copy] == {i_bypass_tag_6, i_bypass_tag_5[0], i_bypass_tag_4[0],
          i_bypass_tag_3, i_bypass_tag_2[0], i_bypass_tag_1[0]});
    end
    assume (i_station_backend_recovery_hold == {4{i_backend_recovery_hold}});
  end
`elsif SYNTHESIS
`else
  always @(posedge i_clk)
    if (sc_check_armed && i_rst_n) begin
      for (int copy = 0; copy < int'(riscv_pkg::RepairCopies); copy++)
        assert (i_station_bypass_valid[copy] == {i_bypass_valid_6, i_bypass_valid_5,
            i_bypass_valid_4, i_bypass_valid_3, i_bypass_valid_2, i_bypass_valid_1} &&
            i_station_bypass_tag[copy] == {i_bypass_tag_6, i_bypass_tag_5[0], i_bypass_tag_4[0],
            i_bypass_tag_3, i_bypass_tag_2[0], i_bypass_tag_1[0]})
        else $error("tomasulo_wrapper: station repair copy %0d differs from the requests", copy);
      assert (i_station_backend_recovery_hold == {4{i_backend_recovery_hold}})
      else $error("tomasulo_wrapper: station hold copies differ from the hold");
    end
`endif
  assign int_done_repair_valid_1 = int_done_repair_valid[0];
  assign int_done_repair_valid_2 = int_done_repair_valid[1];
  assign int_done_repair_valid_3 = int_done_repair_valid[2];
  assign int_done_repair_valid_4 = int_done_repair_valid[3];
  assign int_done_repair_valid_5 = int_done_repair_valid[4];
  assign int_done_repair_valid_6 = int_done_repair_valid[5];

  // Head tag for RS partial flush
  (* max_fanout = 32 *) logic [riscv_pkg::ReorderBufferTagWidth-1:0] head_tag;
  riscv_pkg::rob_perf_events_t rob_perf_events;
  // Give SC, multiply/divide, load ordering, translation and vector their own tags.
  localparam int unsigned HeadTagCopies = VECTOR ? 6 : 5;
  logic [HeadTagCopies-1:0][riscv_pkg::ReorderBufferTagWidth-1:0] head_tags;
  assign o_head_tag = head_tags[0];
  if (VECTOR) begin : gen_vector_head
    assign o_vector_head_tag = head_tags[5];
  end else begin : gen_no_vector_head
    assign o_vector_head_tag = head_tags[0];
  end
  assign head_tag = o_head_tag;

  // Early misprediction recovery flushes by age (i_flush_en, i_flush_tag):
  // its branch need not be at the ROB head and older instructions must
  // survive, so every speculative structure takes the partial flush.  Full
  // flushes (trap, xRET, FENCE-class recovery) clear everything.
  //
  // i_flush_after_head_commit marks commit-time recovery, where the
  // offending branch has already retired at the ROB head; only that case is
  // promoted to a speculative full flush, and no head/tag relationship is
  // recomputed here.
  (* max_fanout = 32 *)logic full_flush_all;
  (* max_fanout = 32 *)logic speculative_flush_all;
  logic speculative_flush_en;
  logic lq_partial_flush_en;
  // Keep a local CDB kill copy for fanout.
  (* keep = "true" *)logic cdb_kill;
  assign full_flush_all = i_flush_all;
  assign speculative_flush_all = full_flush_all || i_flush_after_head_commit;
  assign speculative_flush_en = i_flush_en && !i_flush_after_head_commit;
  // Only early recovery reaches the LQ as partial flush. Feed it directly for
  // timing; commit recovery and architectural flush use speculative_flush_all.
  // If the partial signals differ, full flush clears every visible LQ update,
  // so any coincident payload capture is unused.
  assign lq_partial_flush_en = i_early_recovery_flush;
  assign cdb_kill = speculative_flush_all;

`ifndef SYNTHESIS
`ifndef FORMAL
  always @(posedge i_clk) begin
    if (sc_check_armed && !$isunknown(
            {lq_partial_flush_en, speculative_flush_en, speculative_flush_all}
        )) begin
      p_lq_partial_flush_exact_when_observable :
      assert (speculative_flush_all || (lq_partial_flush_en == speculative_flush_en));
    end
  end
`endif
`endif

  // ===========================================================================
  // CDB Arbiter: FU completions -> 2-lane CDB broadcast (o_cdb + o_cdb_2)
  // ===========================================================================
  riscv_pkg::cdb_broadcast_t cdb_bus_comb;  // combinational from arbiter
  // Registered metadata plus the arbiter's value-tree fallback value.
  // cdb_bus is the same registered packet with the live ALU value restored
  // (below).
  (* equivalent_register_removal = "no" *)riscv_pkg::cdb_broadcast_t cdb_bus_q;
  riscv_pkg::cdb_broadcast_t cdb_bus;
  // CDB copies for early store-address repair, sampled with cdb_bus_q. Keep
  // one XLEN value, tag, and valid copy per lane for fanout; avoid replicating
  // the wide payload further.
  typedef struct packed {
    logic                                        valid;
    logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag;
    logic [riscv_pkg::XLEN-1:0]                  value;
  } sq_cdb_local_t;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  sq_cdb_local_t sq_cdb_bus_q;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  sq_cdb_local_t sq_cdb_bus_2_q;
  riscv_pkg::cdb_broadcast_t sq_cdb_bus;
  riscv_pkg::cdb_broadcast_t sq_cdb_bus_2;
  // same-cycle INT_RS-local copy
  (* equivalent_register_removal = "no" *) riscv_pkg::cdb_broadcast_t cdb_bus_int_rs;
  // Preserve separate INT_RS copies while allowing max_fanout replication.
  // Do not use dont_touch here; it prevents that replication.
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 24 *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_bus_int_rs_tag;
  // The whole value: with RVY an INT_RS operand can be a capability.
  // Keep value copies unreplicated to limit wiring; tag copies may replicate.
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ValW-1:0] cdb_bus_int_rs_value;
  riscv_pkg::cdb_broadcast_t cdb_bus_2_comb;  // 2-wide CDB lane-1, combinational
  // Registered lane-1 metadata/fallback and its reconstructed view.
  (* equivalent_register_removal = "no" *) riscv_pkg::cdb_broadcast_t cdb_bus_2_q;
  riscv_pkg::cdb_broadcast_t cdb_bus_2;
  // Same-edge tag copies for FP_RS, for fanout. Keep one per lane without
  // replicating the wide value.
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_bus_fp_tag;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_bus_2_fp_tag;
  // Same-edge tag copies for MUL_RS and MEM_RS, for fanout.
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_bus_mul_tag;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_bus_2_mul_tag;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_bus_mem_tag;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_bus_2_mem_tag;
  // same-cycle INT_RS-local copy
  (* equivalent_register_removal = "no" *) riscv_pkg::cdb_broadcast_t cdb_bus_2_int_rs;
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 24 *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_bus_2_int_rs_tag;
  // Lane-1 value copy, kept unreplicated to limit wiring.
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ValW-1:0] cdb_bus_2_int_rs_value;

  // Forward declarations: adapter->arbiter signals (used here, defined below)
  riscv_pkg::fu_complete_t alu_adapter_to_arbiter;
  riscv_pkg::fu_complete_t mul_adapter_to_arbiter;
  riscv_pkg::fu_complete_t div_adapter_to_arbiter;
  riscv_pkg::fu_complete_t vcfg_adapter_to_arbiter;
  riscv_pkg::fu_complete_t mem_adapter_to_arbiter;
  riscv_pkg::fu_complete_t fp_adapter_to_arbiter;
  riscv_pkg::fu_complete_t fp_pipe_adapter_to_arbiter;
  riscv_pkg::fu_complete_t alu2_adapter_to_arbiter;
  riscv_pkg::fu_complete_t alu_shim_out;
  riscv_pkg::fu_complete_t alu2_shim_out;
  // Adapter inputs. A port-0 result passes through the ALU2 adapter while the
  // ALU adapter holds an older result; see alu_result_via_alu2.
  riscv_pkg::fu_complete_t alu_adapter_in;
  riscv_pkg::fu_complete_t alu2_adapter_in;
  logic alu_result_via_alu2;
  logic alu_adapter_result_pending;
  logic alu2_adapter_result_pending;
  logic alu2_adapter_full;
  logic [riscv_pkg::ValW-1:0] alu_adapter_held_value;
  logic [riscv_pkg::ValW-1:0] alu2_adapter_held_value;
  logic alu_value_is_live;
  logic alu2_value_is_live;
  logic [riscv_pkg::ValW-1:0] alu_tree_fallback_value;
  logic [riscv_pkg::ValW-1:0] alu2_tree_fallback_value;

  // Only fallback values feed the CDB value registers; live ALU values use
  // the registered restore selects below.
  logic [riscv_pkg::ValW-1:0] cdb_lane0_tree_fallback_value_comb;
  logic [riscv_pkg::ValW-1:0] cdb_lane1_tree_fallback_value_comb;
  logic cdb_lane0_select_alu_live_comb;
  logic cdb_lane0_select_alu2_live_comb;
  logic cdb_lane1_select_alu_live_comb;
  logic cdb_lane1_select_alu2_live_comb;

  // Register the selects with the CDB. Restore live ALU values from the
  // adapters' held payloads after the edge, avoiding duplicate value registers.
  logic cdb_lane0_select_alu_live_q;
  logic cdb_lane0_select_alu2_live_q;
  logic cdb_lane1_select_alu_live_q;
  logic cdb_lane1_select_alu2_live_q;
  logic [riscv_pkg::ValW-1:0] cdb_bus_restored_value;
  logic [riscv_pkg::ValW-1:0] cdb_bus_2_restored_value;
  logic [riscv_pkg::ValW-1:0] cdb_bus_int_rs_restored_value;
  logic [riscv_pkg::ValW-1:0] cdb_bus_2_int_rs_restored_value;
  logic [riscv_pkg::XLEN-1:0] sq_cdb_bus_restored_value;
  logic [riscv_pkg::XLEN-1:0] sq_cdb_bus_2_restored_value;

  // Route FU adapter outputs and external completions to the CDB arbiter.
  // cpu_ooo uses i_fu_complete_6 for the vector unit's scalar results and
  // ROB-head completions. That input is zero without the vector unit.
  // cpu_ooo ties the other external completion inputs to zero.
  riscv_pkg::fu_complete_t cdb_arb_in_0;
  riscv_pkg::fu_complete_t cdb_arb_in_1;
  riscv_pkg::fu_complete_t cdb_arb_in_2;
  riscv_pkg::fu_complete_t cdb_arb_in_3;
  // RVY: the MEM adapter's result is the fault of an op its authorising
  // capability refused ("RVY memory authority" section; zero without RVY),
  // or a page fault the MMU part marked with a CHERI cause (1: 36, 2: 35).
  logic rvy_mem_cheri_hit;
  logic [1:0] rvy_mem_ypte_hit;
  riscv_pkg::fu_complete_t cdb_arb_in_4;
  riscv_pkg::fu_complete_t cdb_arb_in_5;
  riscv_pkg::fu_complete_t cdb_arb_in_6;
  riscv_pkg::fu_complete_t cdb_arb_in_7;
  always_comb begin
    cdb_arb_in_0 = alu_adapter_to_arbiter.valid ? alu_adapter_to_arbiter : i_fu_complete_0;
    cdb_arb_in_1 = mul_adapter_to_arbiter.valid ? mul_adapter_to_arbiter : i_fu_complete_1;
    cdb_arb_in_2 = div_adapter_to_arbiter.valid ? div_adapter_to_arbiter : i_fu_complete_2;
    cdb_arb_in_3 = mem_adapter_to_arbiter.valid ? mem_adapter_to_arbiter : i_fu_complete_3;
    // RVY: the fault of a memory op its authorising capability refused is
    // the CHERI fault, whichever fault the op completed with. The LQ
    // completes a refused load, LR or AMO as a parked fault with a
    // load-family cause (4, 5 or 13) or, for an AMO, a store-family one
    // (6, 7 or 15: bit 1 set); a refused store or SC arrives with the CHERI
    // store fault already.
    if (riscv_pkg::RVY && rvy_mem_cheri_hit)
      cdb_arb_in_3.exc_cause = mem_adapter_to_arbiter.exc_cause[1] ?
          riscv_pkg::ExcCodeCheriStoreFault : riscv_pkg::ExcCodeCheriLoadFault;
    // RVY: an LQ resident's page fault that the MMU part marked is the CHERI
    // store/AMO page fault or the CHERI load capability fault.
    else if (riscv_pkg::RVY && (rvy_mem_ypte_hit != 2'd0))
      cdb_arb_in_3.exc_cause = (rvy_mem_ypte_hit == 2'd1) ?
          riscv_pkg::ExcCodeCheriPteStoreFault : riscv_pkg::ExcCodeCheriPteLoadFault;
    cdb_arb_in_4 = fp_adapter_to_arbiter.valid ? fp_adapter_to_arbiter : i_fu_complete_4;
    // The vector-config adapter on slot 5 is present when VECTOR is set.
    cdb_arb_in_5 = vcfg_adapter_to_arbiter.valid ? vcfg_adapter_to_arbiter : i_fu_complete_5;
    cdb_arb_in_6 = i_fu_complete_6.valid ? i_fu_complete_6 : fp_pipe_adapter_to_arbiter;
    cdb_arb_in_7 = alu2_adapter_to_arbiter.valid ? alu2_adapter_to_arbiter : i_fu_complete_7;
  end

  // Split ALU values into live and fallback paths. Valid with no pending
  // result selects the shim; partial flush suppresses valid. Fallback selects
  // held adapter data or test injection. Read held-register Q directly to
  // avoid a live-shim dependency for timing.
  assign alu_value_is_live = alu_adapter_to_arbiter.valid && !alu_adapter_result_pending;
  assign alu2_value_is_live = alu2_adapter_to_arbiter.valid && !alu2_adapter_result_pending;
  assign alu_tree_fallback_value =
      (alu_adapter_result_pending && alu_adapter_to_arbiter.valid) ?
      alu_adapter_held_value : i_fu_complete_0.value;
  assign alu2_tree_fallback_value =
      (alu2_adapter_result_pending && alu2_adapter_to_arbiter.valid) ?
      alu2_adapter_held_value : i_fu_complete_7.value;

  // Register CDB oversubscription for profiling: three or more completions
  // request two lanes, so at least one must wait.
  logic [3:0] perf_cdb_request_count;
  logic       perf_cdb_oversubscribed_q;
  assign perf_cdb_request_count =
      4'(cdb_arb_in_0.valid) + 4'(cdb_arb_in_1.valid) + 4'(cdb_arb_in_2.valid) +
      4'(cdb_arb_in_3.valid) + 4'(cdb_arb_in_4.valid) + 4'(cdb_arb_in_5.valid) +
      4'(cdb_arb_in_6.valid) + 4'(cdb_arb_in_7.valid);
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      perf_cdb_oversubscribed_q <= 1'b0;
    end else begin
      perf_cdb_oversubscribed_q <= (perf_cdb_request_count >= 4'd3);
    end
  end
  assign o_perf_cdb_oversubscribed = perf_cdb_oversubscribed_q;

  cdb_arbiter #(
      // Wrapper formal proves the auxiliary value contract without relying on
      // the standalone arbiter's environment assumption.
      .FORMAL_ASSUME_VALUE_SOURCE_CONTRACT(1'b0)
  ) u_cdb_arbiter (
      .i_clk                      (i_clk),
      .i_rst_n                    (i_rst_n),
      .i_fu_complete_0            (cdb_arb_in_0),
      .i_fu_complete_1            (cdb_arb_in_1),
      .i_fu_complete_2            (cdb_arb_in_2),
      .i_fu_complete_3            (cdb_arb_in_3),
      .i_fu_complete_4            (cdb_arb_in_4),
      .i_fu_complete_5            (cdb_arb_in_5),
      .i_fu_complete_6            (cdb_arb_in_6),
      .i_fu_complete_7            (cdb_arb_in_7),
      .i_alu_value_is_live        (alu_value_is_live),
      .i_alu_live_value           (alu_shim_out.value),
      .i_alu_tree_fallback_value  (alu_tree_fallback_value),
      .i_alu2_value_is_live       (alu2_value_is_live),
      .i_alu2_live_value          (alu2_adapter_in.value),
      .i_alu2_tree_fallback_value (alu2_tree_fallback_value),
      .i_kill                     (cdb_kill),
      .o_cdb                      (cdb_bus_comb),
      .o_cdb_2                    (cdb_bus_2_comb),
      .o_lane0_tree_fallback_value(cdb_lane0_tree_fallback_value_comb),
      .o_lane1_tree_fallback_value(cdb_lane1_tree_fallback_value_comb),
      .o_lane0_select_alu_live    (cdb_lane0_select_alu_live_comb),
      .o_lane0_select_alu2_live   (cdb_lane0_select_alu2_live_comb),
      .o_lane1_select_alu_live    (cdb_lane1_select_alu_live_comb),
      .o_lane1_select_alu2_live   (cdb_lane1_select_alu2_live_comb),
      .o_grant                    (o_cdb_grant),
      .o_grant_raw                ()
  );

  // Register broadcasts to RS and ROB for timing; grants remain combinational.
  // Reset only valid, with max_fanout for its consumers.
  (* max_fanout = 32 *)logic cdb_bus_valid;
  (* equivalent_register_removal = "no", max_fanout = 32 *)logic cdb_bus_int_rs_valid;

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) cdb_bus_valid <= 1'b0;
    else cdb_bus_valid <= cdb_bus_comb.valid;
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) cdb_bus_int_rs_valid <= 1'b0;
    else cdb_bus_int_rs_valid <= cdb_bus_comb.valid;
  end

  always_ff @(posedge i_clk) begin
    cdb_bus_q.valid              <= cdb_bus_comb.valid;
    cdb_bus_q.tag                <= cdb_bus_comb.tag;
    cdb_bus_q.value              <= cdb_lane0_tree_fallback_value_comb;
    cdb_bus_q.exception          <= cdb_bus_comb.exception;
    cdb_bus_q.exc_cause          <= cdb_bus_comb.exc_cause;
    cdb_bus_q.fp_flags           <= cdb_bus_comb.fp_flags;
    cdb_bus_q.fu_type            <= cdb_bus_comb.fu_type;
    sq_cdb_bus_q.valid           <= cdb_bus_comb.valid;
    sq_cdb_bus_q.tag             <= cdb_bus_comb.tag;
    sq_cdb_bus_q.value           <= cdb_lane0_tree_fallback_value_comb[riscv_pkg::XLEN-1:0];
    cdb_bus_int_rs.valid         <= cdb_bus_comb.valid;
    cdb_bus_int_rs.tag           <= cdb_bus_comb.tag;
    cdb_bus_int_rs.value         <= cdb_lane0_tree_fallback_value_comb;
    cdb_bus_int_rs.exception     <= cdb_bus_comb.exception;
    cdb_bus_int_rs.exc_cause     <= cdb_bus_comb.exc_cause;
    cdb_bus_int_rs.fp_flags      <= cdb_bus_comb.fp_flags;
    cdb_bus_int_rs.fu_type       <= cdb_bus_comb.fu_type;
    cdb_bus_int_rs_tag           <= cdb_bus_comb.tag;
    cdb_bus_fp_tag               <= cdb_bus_comb.tag;
    cdb_bus_mul_tag              <= cdb_bus_comb.tag;
    cdb_bus_mem_tag              <= cdb_bus_comb.tag;
    cdb_bus_int_rs_value         <= cdb_lane0_tree_fallback_value_comb;
    cdb_lane0_select_alu_live_q  <= cdb_lane0_select_alu_live_comb;
    cdb_lane0_select_alu2_live_q <= cdb_lane0_select_alu2_live_comb;
  end

  // Restore live ALU data from the adapter's held_result, captured on the same
  // edge as CDB metadata, fallback values, and selectors. Use separate restore
  // muxes for shared, INT_RS, and SQ consumers for fanout.
  cdb_live_value_restore u_cdb_lane0_registered_live_value_restore (
      .i_tree_fallback_value(cdb_bus_q.value),
      .i_select_alu_live    (cdb_lane0_select_alu_live_q),
      .i_alu_live_value     (alu_adapter_held_value),
      .i_select_alu2_live   (cdb_lane0_select_alu2_live_q),
      .i_alu2_live_value    (alu2_adapter_held_value),
      .o_value              (cdb_bus_restored_value)
  );

  cdb_live_value_restore #(
      .WIDTH(riscv_pkg::ValW)
  ) u_cdb_lane0_int_rs_live_value_restore (
      .i_tree_fallback_value(cdb_bus_int_rs_value),
      .i_select_alu_live    (cdb_lane0_select_alu_live_q),
      .i_alu_live_value     (alu_adapter_held_value),
      .i_select_alu2_live   (cdb_lane0_select_alu2_live_q),
      .i_alu2_live_value    (alu2_adapter_held_value),
      .o_value              (cdb_bus_int_rs_restored_value)
  );

  cdb_live_value_restore #(
      .WIDTH(riscv_pkg::XLEN)
  ) u_cdb_lane0_sq_live_value_restore (
      .i_tree_fallback_value(sq_cdb_bus_q.value),
      .i_select_alu_live    (cdb_lane0_select_alu_live_q),
      .i_alu_live_value     (alu_adapter_held_value[riscv_pkg::XLEN-1:0]),
      .i_select_alu2_live   (cdb_lane0_select_alu2_live_q),
      .i_alu2_live_value    (alu2_adapter_held_value[riscv_pkg::XLEN-1:0]),
      .o_value              (sq_cdb_bus_restored_value)
  );

  always_comb begin
    cdb_bus       = cdb_bus_q;
    cdb_bus.value = cdb_bus_restored_value;
  end

  // Expose combinational CDB for observation (grant timing matches)
  assign o_cdb   = cdb_bus_comb;
  assign o_cdb_2 = cdb_bus_2_comb;

  // Reconstruct CDB broadcast with reset-qualified valid for downstream consumers
  riscv_pkg::cdb_broadcast_t cdb_bus_qualified;
  always_comb begin
    cdb_bus_qualified       = cdb_bus;
    cdb_bus_qualified.valid = cdb_bus_valid;
  end

  // Per-station views of lane 0: the shared lane's valid, value, FU type, and
  // exception metadata, with only the tag replaced by that station's local
  // copy (registered on the same edge, so it always equals the shared tag).
  riscv_pkg::cdb_broadcast_t cdb_bus_fp_qualified;
  always_comb begin
    cdb_bus_fp_qualified     = cdb_bus_qualified;
    cdb_bus_fp_qualified.tag = cdb_bus_fp_tag;
  end
  riscv_pkg::cdb_broadcast_t cdb_bus_mul_qualified;
  always_comb begin
    cdb_bus_mul_qualified     = cdb_bus_qualified;
    cdb_bus_mul_qualified.tag = cdb_bus_mul_tag;
  end
  riscv_pkg::cdb_broadcast_t cdb_bus_mem_qualified;
  always_comb begin
    cdb_bus_mem_qualified     = cdb_bus_qualified;
    cdb_bus_mem_qualified.tag = cdb_bus_mem_tag;
  end

  // Use an equivalent same-edge CDB copy for INT_RS fanout.
  riscv_pkg::cdb_broadcast_t cdb_bus_int_rs_qualified;
  always_comb begin
    cdb_bus_int_rs_qualified = cdb_bus_int_rs;
    cdb_bus_int_rs_qualified.valid = cdb_bus_int_rs_valid;
    cdb_bus_int_rs_qualified.tag = cdb_bus_int_rs_tag;
    cdb_bus_int_rs_qualified.value = cdb_bus_int_rs_restored_value;
  end

  // Derive ROB CDB write from CDB broadcast
  riscv_pkg::reorder_buffer_cdb_write_t cdb_write_from_arbiter;
  always_comb begin
    cdb_write_from_arbiter.valid     = cdb_bus_valid;
    cdb_write_from_arbiter.tag       = cdb_bus.tag;
    cdb_write_from_arbiter.value     = cdb_bus.value;
    cdb_write_from_arbiter.exception = cdb_bus.exception;
    cdb_write_from_arbiter.exc_cause = cdb_bus.exc_cause;
    cdb_write_from_arbiter.fp_flags  = cdb_bus.fp_flags;
  end

  // Identical CDB tag copies for ROB head-match bypass comparisons, for fanout.
  (* equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_rob_match_tag;
  (* equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] cdb_rob_match_tag_2;
  always_ff @(posedge i_clk) begin
    cdb_rob_match_tag   <= cdb_bus_comb.tag;
    cdb_rob_match_tag_2 <= cdb_bus_2_comb.tag;
  end

  // ---- 2-wide CDB lane-1: registered mirror of the lane-0 pipeline above.
  (* max_fanout = 32 *)logic cdb_bus_2_valid;
  (* equivalent_register_removal = "no", max_fanout = 32 *)logic cdb_bus_2_int_rs_valid;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) cdb_bus_2_valid <= 1'b0;
    else cdb_bus_2_valid <= cdb_bus_2_comb.valid;
  end
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) cdb_bus_2_int_rs_valid <= 1'b0;
    else cdb_bus_2_int_rs_valid <= cdb_bus_2_comb.valid;
  end
  always_ff @(posedge i_clk) begin
    cdb_bus_2_q.valid            <= cdb_bus_2_comb.valid;
    cdb_bus_2_q.tag              <= cdb_bus_2_comb.tag;
    cdb_bus_2_q.value            <= cdb_lane1_tree_fallback_value_comb;
    cdb_bus_2_q.exception        <= cdb_bus_2_comb.exception;
    cdb_bus_2_q.exc_cause        <= cdb_bus_2_comb.exc_cause;
    cdb_bus_2_q.fp_flags         <= cdb_bus_2_comb.fp_flags;
    cdb_bus_2_q.fu_type          <= cdb_bus_2_comb.fu_type;
    cdb_bus_2_fp_tag             <= cdb_bus_2_comb.tag;
    cdb_bus_2_mul_tag            <= cdb_bus_2_comb.tag;
    cdb_bus_2_mem_tag            <= cdb_bus_2_comb.tag;
    sq_cdb_bus_2_q.valid         <= cdb_bus_2_comb.valid;
    sq_cdb_bus_2_q.tag           <= cdb_bus_2_comb.tag;
    sq_cdb_bus_2_q.value         <= cdb_lane1_tree_fallback_value_comb[riscv_pkg::XLEN-1:0];
    cdb_bus_2_int_rs.valid       <= cdb_bus_2_comb.valid;
    cdb_bus_2_int_rs.tag         <= cdb_bus_2_comb.tag;
    cdb_bus_2_int_rs.value       <= cdb_lane1_tree_fallback_value_comb;
    cdb_bus_2_int_rs.exception   <= cdb_bus_2_comb.exception;
    cdb_bus_2_int_rs.exc_cause   <= cdb_bus_2_comb.exc_cause;
    cdb_bus_2_int_rs.fp_flags    <= cdb_bus_2_comb.fp_flags;
    cdb_bus_2_int_rs.fu_type     <= cdb_bus_2_comb.fu_type;
    cdb_bus_2_int_rs_tag         <= cdb_bus_2_comb.tag;
    cdb_bus_2_int_rs_value       <= cdb_lane1_tree_fallback_value_comb;
    cdb_lane1_select_alu_live_q  <= cdb_lane1_select_alu_live_comb;
    cdb_lane1_select_alu2_live_q <= cdb_lane1_select_alu2_live_comb;
  end

  cdb_live_value_restore u_cdb_lane1_registered_live_value_restore (
      .i_tree_fallback_value(cdb_bus_2_q.value),
      .i_select_alu_live    (cdb_lane1_select_alu_live_q),
      .i_alu_live_value     (alu_adapter_held_value),
      .i_select_alu2_live   (cdb_lane1_select_alu2_live_q),
      .i_alu2_live_value    (alu2_adapter_held_value),
      .o_value              (cdb_bus_2_restored_value)
  );

  cdb_live_value_restore #(
      .WIDTH(riscv_pkg::ValW)
  ) u_cdb_lane1_int_rs_live_value_restore (
      .i_tree_fallback_value(cdb_bus_2_int_rs_value),
      .i_select_alu_live    (cdb_lane1_select_alu_live_q),
      .i_alu_live_value     (alu_adapter_held_value),
      .i_select_alu2_live   (cdb_lane1_select_alu2_live_q),
      .i_alu2_live_value    (alu2_adapter_held_value),
      .o_value              (cdb_bus_2_int_rs_restored_value)
  );

  cdb_live_value_restore #(
      .WIDTH(riscv_pkg::XLEN)
  ) u_cdb_lane1_sq_live_value_restore (
      .i_tree_fallback_value(sq_cdb_bus_2_q.value),
      .i_select_alu_live    (cdb_lane1_select_alu_live_q),
      .i_alu_live_value     (alu_adapter_held_value[riscv_pkg::XLEN-1:0]),
      .i_select_alu2_live   (cdb_lane1_select_alu2_live_q),
      .i_alu2_live_value    (alu2_adapter_held_value[riscv_pkg::XLEN-1:0]),
      .o_value              (sq_cdb_bus_2_restored_value)
  );

  always_comb begin
    cdb_bus_2       = cdb_bus_2_q;
    cdb_bus_2.value = cdb_bus_2_restored_value;
  end

  riscv_pkg::cdb_broadcast_t cdb_bus_2_qualified;
  always_comb begin
    cdb_bus_2_qualified       = cdb_bus_2;
    cdb_bus_2_qualified.valid = cdb_bus_2_valid;
  end
  // Per-station views of lane 1, built like the lane-0 views above.
  riscv_pkg::cdb_broadcast_t cdb_bus_2_fp_qualified;
  always_comb begin
    cdb_bus_2_fp_qualified = cdb_bus_2_qualified;
    cdb_bus_2_fp_qualified.tag = cdb_bus_2_fp_tag;
  end
  riscv_pkg::cdb_broadcast_t cdb_bus_2_mul_qualified;
  always_comb begin
    cdb_bus_2_mul_qualified = cdb_bus_2_qualified;
    cdb_bus_2_mul_qualified.tag = cdb_bus_2_mul_tag;
  end
  riscv_pkg::cdb_broadcast_t cdb_bus_2_mem_qualified;
  always_comb begin
    cdb_bus_2_mem_qualified = cdb_bus_2_qualified;
    cdb_bus_2_mem_qualified.tag = cdb_bus_2_mem_tag;
  end
  riscv_pkg::cdb_broadcast_t cdb_bus_2_int_rs_qualified;
  always_comb begin
    cdb_bus_2_int_rs_qualified = cdb_bus_2_int_rs;
    cdb_bus_2_int_rs_qualified.valid = cdb_bus_2_int_rs_valid;
    cdb_bus_2_int_rs_qualified.tag = cdb_bus_2_int_rs_tag;
    cdb_bus_2_int_rs_qualified.value = cdb_bus_2_int_rs_restored_value;
  end

  // Populate only fields used by sq_early_addr_pipeline. These copies sample
  // the same broadcasts on the same edges as the shared CDB registers.
  always_comb begin
    sq_cdb_bus = '0;
    sq_cdb_bus.valid = sq_cdb_bus_q.valid;
    sq_cdb_bus.tag = sq_cdb_bus_q.tag;
    sq_cdb_bus.value[riscv_pkg::XLEN-1:0] = sq_cdb_bus_restored_value;

    sq_cdb_bus_2 = '0;
    sq_cdb_bus_2.valid = sq_cdb_bus_2_q.valid;
    sq_cdb_bus_2.tag = sq_cdb_bus_2_q.tag;
    sq_cdb_bus_2.value[riscv_pkg::XLEN-1:0] = sq_cdb_bus_2_restored_value;
  end

`ifndef SYNTHESIS
  // Check local copies against shared CDB registers and restore selection.
  // Skip pre-reset payload checks because payload/select registers are unreset.
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (i_rst_n && sc_check_armed) begin
      p_cdb_lane0_post_q_restore_mux :
      assert (
        cdb_bus.value ==
        (cdb_lane0_select_alu_live_q ? alu_adapter_held_value :
         cdb_lane0_select_alu2_live_q ? alu2_adapter_held_value : cdb_bus_q.value)
      );
      p_cdb_lane1_post_q_restore_mux :
      assert (
        cdb_bus_2.value ==
        (cdb_lane1_select_alu_live_q ? alu_adapter_held_value :
         cdb_lane1_select_alu2_live_q ? alu2_adapter_held_value : cdb_bus_2_q.value)
      );

      p_sq_cdb_lane0_phase_identity :
      assert (sq_cdb_bus_q.valid == cdb_bus.valid && sq_cdb_bus_q.tag == cdb_bus.tag);
      p_sq_cdb_lane1_phase_identity :
      assert (sq_cdb_bus_2_q.valid == cdb_bus_2.valid && sq_cdb_bus_2_q.tag == cdb_bus_2.tag);
      p_int_rs_cdb_lane0_phase_identity :
      assert (cdb_bus_int_rs.valid == cdb_bus.valid && cdb_bus_int_rs_tag == cdb_bus.tag);
      p_int_rs_cdb_lane1_phase_identity :
      assert (cdb_bus_2_int_rs.valid == cdb_bus_2.valid && cdb_bus_2_int_rs_tag == cdb_bus_2.tag);
      p_fp_cdb_lane0_tag_phase_identity : assert (cdb_bus_fp_tag == cdb_bus.tag);
      p_fp_cdb_lane1_tag_phase_identity : assert (cdb_bus_2_fp_tag == cdb_bus_2.tag);
      p_mul_cdb_lane0_tag_phase_identity : assert (cdb_bus_mul_tag == cdb_bus.tag);
      p_mul_cdb_lane1_tag_phase_identity : assert (cdb_bus_2_mul_tag == cdb_bus_2.tag);
      p_mem_cdb_lane0_tag_phase_identity : assert (cdb_bus_mem_tag == cdb_bus.tag);
      p_mem_cdb_lane1_tag_phase_identity : assert (cdb_bus_2_mem_tag == cdb_bus_2.tag);

      if (cdb_bus.valid) begin
        p_sq_cdb_lane0_value_identity :
        assert (sq_cdb_bus_restored_value == cdb_bus.value[riscv_pkg::XLEN-1:0]);
        p_int_rs_cdb_lane0_value_identity :
        assert (cdb_bus_int_rs_restored_value == cdb_bus.value);
      end
      if (cdb_bus_2.valid) begin
        p_sq_cdb_lane1_value_identity :
        assert (sq_cdb_bus_2_restored_value == cdb_bus_2.value[riscv_pkg::XLEN-1:0]);
        p_int_rs_cdb_lane1_value_identity :
        assert (cdb_bus_2_int_rs_restored_value == cdb_bus_2.value);
      end
    end
  end

  // What a broadcast may carry with RVY. Only the units
  // fu_produces_capability names produce a capability; every other value is
  // a scalar, zero above XLEN. Every value is well formed: its derived fields
  // are those of its metadata (riscv_pkg::val_is_wellformed). A set tag does
  // not imply integrity: a capability load keeps the tag of a
  // malformed capability it reads, and the value's derived fields carry the
  // malformed flag. The store-queue copies above are XLEN wide because they
  // carry an address base only.
  if (riscv_pkg::RVY) begin : gen_rvy_cdb_value_checks
    always_comb begin
      if (i_rst_n && sc_check_armed && cdb_bus.valid) begin
        p_cdb_lane0_value_is_scalar :
        assert (riscv_pkg::fu_produces_capability(
            cdb_bus.fu_type
        ) || riscv_pkg::val_is_scalar(
            cdb_bus.value
        ));
        p_cdb_lane0_value_is_wellformed : assert (riscv_pkg::val_is_wellformed(cdb_bus.value));
      end
      if (i_rst_n && sc_check_armed && cdb_bus_2.valid) begin
        p_cdb_lane1_value_is_scalar :
        assert (riscv_pkg::fu_produces_capability(
            cdb_bus_2.fu_type
        ) || riscv_pkg::val_is_scalar(
            cdb_bus_2.value
        ));
        p_cdb_lane1_value_is_wellformed : assert (riscv_pkg::val_is_wellformed(cdb_bus_2.value));
      end
    end
  end

  // Independent one-cycle oracle: compare each valid reconstructed registered
  // packet against the exact combinational packet observed at the prior edge.
  logic cdb_post_q_phase_oracle_valid;
  riscv_pkg::cdb_broadcast_t cdb_lane0_phase_oracle;
  riscv_pkg::cdb_broadcast_t cdb_lane1_phase_oracle;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      cdb_post_q_phase_oracle_valid <= 1'b0;
    end else begin
      if (sc_check_armed && cdb_post_q_phase_oracle_valid) begin
        p_cdb_lane0_registered_valid_phase : assert (cdb_bus.valid == cdb_lane0_phase_oracle.valid);
        p_cdb_lane1_registered_valid_phase :
        assert (cdb_bus_2.valid == cdb_lane1_phase_oracle.valid);
        if (cdb_lane0_phase_oracle.valid) begin
          p_cdb_lane0_registered_packet_phase : assert (cdb_bus == cdb_lane0_phase_oracle);
        end
        if (cdb_lane1_phase_oracle.valid) begin
          p_cdb_lane1_registered_packet_phase : assert (cdb_bus_2 == cdb_lane1_phase_oracle);
        end
      end
      cdb_lane0_phase_oracle        <= cdb_bus_comb;
      cdb_lane1_phase_oracle        <= cdb_bus_2_comb;
      cdb_post_q_phase_oracle_valid <= 1'b1;
    end
  end
`endif
  riscv_pkg::reorder_buffer_cdb_write_t cdb_write_from_arbiter_2;
  always_comb begin
    cdb_write_from_arbiter_2.valid     = cdb_bus_2_valid;
    cdb_write_from_arbiter_2.tag       = cdb_bus_2.tag;
    cdb_write_from_arbiter_2.value     = cdb_bus_2.value;
    cdb_write_from_arbiter_2.exception = cdb_bus_2.exception;
    cdb_write_from_arbiter_2.exc_cause = cdb_bus_2.exc_cause;
    cdb_write_from_arbiter_2.fp_flags  = cdb_bus_2.fp_flags;
  end

  // ===========================================================================
  // Dispatch routing -> dispatch_routing/dispatch_rs_router.sv.
  // Receiving nets keep (* max_fanout = 32 *): the fanout to the RS instances
  // happens here, so the constraint must live on the wrapper-side net.
  // ===========================================================================
  // dispatch_rs_type is also read by the rs_type case below, so keep a wrapper
  // copy (the router computes its own internally from the same i_rs_dispatch).
  wire [2:0] dispatch_rs_type = i_rs_dispatch.rs_type;
  (* max_fanout = 32 *) logic int_rs_dispatch_valid;
  (* max_fanout = 32 *) logic mul_rs_dispatch_valid;
  (* max_fanout = 32 *) logic mem_rs_dispatch_valid;
  (* max_fanout = 32 *) logic fp_rs_dispatch_valid;
  (* max_fanout = 32 *) logic int_rs_dispatch_valid_2;
  (* max_fanout = 32 *) logic mul_rs_dispatch_valid_2;
  (* max_fanout = 32 *) logic mem_rs_dispatch_valid_2;
  (* max_fanout = 32 *) logic fp_rs_dispatch_valid_2;
  logic int_rs_intent_1;
  logic mul_rs_intent_1;
  logic mem_rs_intent_1;
  logic fp_rs_intent_1;

  dispatch_rs_router #(
      .SPLIT_RS_DISPATCH(SPLIT_RS_DISPATCH)
  ) dispatch_rs_router_inst (
      .i_rs_dispatch(i_rs_dispatch),
      .i_int_rs_dispatch(i_int_rs_dispatch),
      .i_mul_rs_dispatch(i_mul_rs_dispatch),
      .i_mem_rs_dispatch(i_mem_rs_dispatch),
      .i_fp_rs_dispatch(i_fp_rs_dispatch),
      .i_int_rs_dispatch_2(i_int_rs_dispatch_2),
      .i_mul_rs_dispatch_2(i_mul_rs_dispatch_2),
      .i_mem_rs_dispatch_2(i_mem_rs_dispatch_2),
      .i_fp_rs_dispatch_2(i_fp_rs_dispatch_2),
      .i_backend_recovery_hold(i_backend_recovery_hold),
      .i_station_backend_recovery_hold(i_station_backend_recovery_hold),
      .o_int_rs_dispatch_valid(int_rs_dispatch_valid),
      .o_mul_rs_dispatch_valid(mul_rs_dispatch_valid),
      .o_mem_rs_dispatch_valid(mem_rs_dispatch_valid),
      .o_fp_rs_dispatch_valid(fp_rs_dispatch_valid),
      .o_int_rs_dispatch_valid_2(int_rs_dispatch_valid_2),
      .o_mul_rs_dispatch_valid_2(mul_rs_dispatch_valid_2),
      .o_mem_rs_dispatch_valid_2(mem_rs_dispatch_valid_2),
      .o_fp_rs_dispatch_valid_2(fp_rs_dispatch_valid_2),
      .o_int_rs_intent_1(int_rs_intent_1),
      .o_mul_rs_intent_1(mul_rs_intent_1),
      .o_mem_rs_intent_1(mem_rs_intent_1),
      .o_fp_rs_intent_1(fp_rs_intent_1)
  );

  // Internal full signals for mux
  logic int_rs_full_w;
  logic mul_rs_full_w;
  logic mem_rs_full_w;
  logic fp_rs_full_w;
  logic fp_rs_full_raw;
  logic [FP_FULL_COPIES-1:0] fp_full_flags;
  logic fp_rs_empty_raw;
  logic [$clog2(riscv_pkg::FpRsDepth + 1) - 1:0] fp_rs_count_raw;

  // Per-RS full_for_2 outputs.  Plumbed through to consumers so dispatch
  // can independently gate slot-2.  FP_RS buffers dispatch through a 1-deep
  // pending stage, so its effective full_for_2 also accounts for the pending
  // slot.
  logic int_rs_full_for_2_w;
  logic mul_rs_full_for_2_w;
  logic mem_rs_full_for_2_w;
  logic fp_rs_full_for_2_raw;
  // Limit FP pending-valid fanout to capture and dispatch back-pressure.
  (* max_fanout = 32 *) logic fp_dispatch_pending_valid;
  riscv_pkg::rs_dispatch_t fp_dispatch_pending;
  riscv_pkg::rs_dispatch_t fp_rs_dispatch_to_rs;
  logic fp_dispatch_dequeue;
  logic fp_dispatch_dequeue_room;
  logic fp_dispatch_slot_available;
  logic fp_dispatch_pending_flushed;
  // High in E1, the cycle after an FP packet is captured, when the done-repair
  // response to its source queries (channels 1 to 3) arrives.
  logic fp_pending_repair_capture_q;
  // Register whether the packet has unresolved sources at capture for timing.
  // Production dispatch queries every unresolved source. Keep such a packet
  // through E1, then pass the repaired packet into FP_RS on a later edge.
  (* max_fanout = 32 *) logic fp_pending_repair_wait_q;
  logic fp_repair_window_block;

  // o_rs_full: dispatch-target mux (not the INT_RS full; use o_int_rs_full)
  always_comb begin
    case (dispatch_rs_type)
      riscv_pkg::RS_INT: o_rs_full = int_rs_full_w;
      riscv_pkg::RS_MUL: o_rs_full = mul_rs_full_w;
      riscv_pkg::RS_MEM: o_rs_full = mem_rs_full_w;
      riscv_pkg::RS_FP:  o_rs_full = fp_rs_full_w;
      default:           o_rs_full = 1'b0;
    endcase
  end

  // Per-RS full output ports (dedicated, not muxed)
  assign o_int_rs_full = int_rs_full_w;
  assign o_mul_rs_full = mul_rs_full_w;
  assign o_mem_rs_full = mem_rs_full_w;
  assign fp_rs_full_raw = fp_full_flags[0];
  assign o_fp_rs_full[0] = fp_rs_full_w;
  // A pending packet can drain whenever the station has room and no
  // repair is pending. Do not feed the primary full flag back through
  // dequeue_room to the other dispatch destinations.
  for (genvar c = 1; c < FP_FULL_COPIES; c++) begin : gen_fp_full
    assign o_fp_rs_full[c] = fp_full_flags[c] ||
        (fp_dispatch_pending_valid && fp_repair_window_block);
  end

  // Per-RS full_for_2 output ports.  For FP_RS the pending buffer occupies an
  // extra "virtual" slot, so it reports full_for_2 whenever its buffer is
  // occupied.  The other RSes forward the RS-internal full_for_2 signal.
  assign o_int_rs_full_for_2 = int_rs_full_for_2_w;
  assign o_mul_rs_full_for_2 = mul_rs_full_for_2_w;
  assign o_mem_rs_full_for_2 = mem_rs_full_for_2_w;
  assign o_fp_rs_full_for_2 = fp_rs_full_for_2_raw || fp_dispatch_pending_valid;

  assign fp_repair_window_block = fp_pending_repair_wait_q;
  assign fp_dispatch_dequeue_room = fp_dispatch_pending_valid &&
      !fp_rs_full_raw &&
      !fp_repair_window_block;
  assign fp_dispatch_dequeue = fp_dispatch_dequeue_room &&
      !speculative_flush_all &&
      !speculative_flush_en &&
      !i_backend_recovery_hold;
  assign fp_dispatch_slot_available = !fp_dispatch_pending_valid || fp_dispatch_dequeue_room;
  assign fp_dispatch_pending_flushed = speculative_flush_all ||
      (speculative_flush_en &&
       fp_dispatch_pending_valid &&
       is_younger(
      fp_dispatch_pending.rob_tag, i_flush_tag, head_tag
  ));
  assign fp_rs_full_w = fp_rs_full_raw || (fp_dispatch_pending_valid && !fp_dispatch_dequeue_room);
  assign o_fp_rs_empty = fp_rs_empty_raw && !fp_dispatch_pending_valid;
  assign o_fp_rs_count = fp_rs_count_raw + {{($bits(
      o_fp_rs_count
  ) - 1) {1'b0}}, fp_dispatch_pending_valid};

  // ===========================================================================
  // ALU Pipeline: INT_RS issue -> shim -> adapter -> CDB arbiter slot 0
  // ===========================================================================
  riscv_pkg::rs_issue_t int_rs_issue_raw;  // INT_RS issue output
  riscv_pkg::rs_issue_t int_rs_issue_w;  // INT_RS issue output
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] int_rs_branch_predicate_tag;
  logic int_rs_issue_is_jalr;  // port 0's stage2 holds a JALR
  // alu_shim_out, alu_adapter_to_arbiter, and its pending bit are declared
  // above because the effective CDB packet uses them before this pipeline.
  logic alu_fu_busy;  // always 0 for single-cycle ALU
  logic int_rs_fu_ready;
  logic int_rs_issue_writes_cdb_hint;
  // Second INT issue pipe (ALU2): its own adapter back-pressure gate.
  riscv_pkg::rs_issue_t int_rs_issue_2_raw;
  riscv_pkg::rs_issue_t int_rs_issue_2_w;
`ifdef FROST_RVY
  logic [5:0] int_rs_issue_shift_amount;
`endif
  logic [5:0] int_rs_issue_shift_amount_2;
  logic int_rs_fu_ready_2;
  logic int_rs_issue_writes_cdb_hint_2;
  logic alu2_fu_busy;

  // Both INT ports admit into an empty stage-2 register whenever the ready
  // base holds, even while an ALU CDB adapter holds a pending result. A
  // staged conditional branch on port 0 (writeback hint clear and not JALR)
  // produces no CDB write and issues without waiting on either adapter. A
  // staged port-0 writer waits on the ALU adapter unless it spills through an
  // available ALU2 slot while port 1 holds no staged packet and port 0 is not a
  // JALR: a JALR's branch update marks it done, so its link broadcast stays
  // on the ALU slot where alu_result_held_q guards retirement.
  logic int_rs_issue_ready_base;
  logic int_rs_issue_staged;
  logic int_rs_issue_2_staged;
  (* keep = "true" *) logic int_rs_port0_admit_ready;
  assign int_rs_issue_ready_base = i_rs_fu_ready && !i_backend_recovery_hold;

  assign alu_result_via_alu2 = alu_adapter_result_pending && !alu2_adapter_full &&
      int_rs_issue_staged && int_rs_issue_writes_cdb_hint && !int_rs_issue_is_jalr &&
      !int_rs_issue_2_staged;
  assign int_rs_port0_admit_ready = !int_rs_issue_staged || !alu_adapter_result_pending ||
      (!int_rs_issue_is_jalr &&
       (!int_rs_issue_writes_cdb_hint ||
        (!alu2_adapter_full && !int_rs_issue_2_staged)));
  assign int_rs_fu_ready = int_rs_issue_ready_base && int_rs_port0_admit_ready;
  assign int_rs_fu_ready_2 = int_rs_issue_ready_base &&
      (!int_rs_issue_2_staged || !alu2_adapter_full);

  // ===========================================================================
  // MUL/DIV Pipeline: MUL_RS issue -> shim -> adapters -> CDB arbiter slots 1,2
  // ===========================================================================
  riscv_pkg::rs_issue_t    mul_rs_issue_raw;  // MUL_RS issue output (internal)
  riscv_pkg::rs_issue_t    mul_rs_issue_w;  // MUL_RS issue output (internal)
  riscv_pkg::fu_complete_t mul_shim_out;  // shim MUL -> adapter
  logic mul_shim_is_cl;  // mul_shim_out is a carry-less product
  // Tag of the multiply that completes next cycle, if one does.
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] mul_shim_next_tag;
  riscv_pkg::fu_complete_t div_shim_out;  // shim DIV -> adapter
  riscv_pkg::fu_complete_t vcfg_shim_out;  // shim vector-config -> adapter
  /* verilator lint_off UNUSEDSIGNAL */
  riscv_pkg::vcfg_record_t vcfg_shim_record;
  /* verilator lint_on UNUSEDSIGNAL */
  logic                    vcfg_adapter_result_pending;
  // mul/div_adapter_to_arbiter declared above (forward declaration)
  logic                    mul_adapter_result_pending;
  logic                    div_adapter_result_pending;
  logic                    muldiv_busy;
  logic                    div_busy;
  logic                    mul_rs_fu_ready;

  // In direct mode muldiv_busy prevents completion-slot collisions.
  // Every MUL result wins a CDB lane; the divider holds its result until the
  // DIV adapter is free. MUL_RS holds divides back while div_busy is high.
  assign mul_rs_fu_ready = i_mul_rs_fu_ready & ~muldiv_busy & ~i_backend_recovery_hold;

  // MUL's always-granted adapter is idle on every cycle. DIV waits for its
  // registered adapter to drain before transferring another result.
  logic mul_result_accepted;
  assign mul_result_accepted = !mul_adapter_result_pending && mul_shim_out.valid;

  logic div_result_accepted;
  assign div_result_accepted = !div_adapter_result_pending && div_shim_out.valid;

  // The vector-config result moves to its registered adapter the same way.
  logic vcfg_result_accepted;
  assign vcfg_result_accepted = !vcfg_adapter_result_pending && vcfg_shim_out.valid;

  // ===========================================================================
  // MEM (Load) Pipeline: LQ -> adapter -> CDB arbiter slot 3
  // ===========================================================================
  riscv_pkg::fu_complete_t lq_fu_complete;  // LQ -> adapter
  logic lq_fu_complete_staged;  // registered LQ CDB-stage occupancy, flush-free
  logic lq_fu_complete_bus_error;  // lq_fu_complete is a bus-response fault
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] lq_fu_complete_tag_next;
  logic lq_fu_complete_tag_fire;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] lq_fu_complete_tag_fired;
  // mem_adapter_to_arbiter declared above (forward declaration)
  logic mem_adapter_result_pending;
  logic lq_result_accepted;
  logic lq_l0_hit;  // LQ L0 cache fast-path completion (perf counter)
  logic lq_l0_fill;  // LQ L0 cache fill from memory response (perf counter)
  logic lq_mem_outstanding;  // LQ has a memory response in flight (perf, router checks)
  // Head-load sub-bucket state (from LQ, split head_wait_load_no_outstanding)
  logic lq_head_load_addr_pending;
  logic lq_head_load_sq_disambig;
  logic lq_head_load_bus_blocked;
  logic lq_head_load_cdb_wait;
  logic lq_head_load_post_lq;
  // bus_blocked sub-buckets (mutually exclusive partition of bus_blocked)
  logic lq_head_load_bb_bus_busy;
  logic lq_head_load_bb_sq_wait;
  logic lq_head_load_bb_staging;
  logic lq_head_load_bbs_other_in_staging;
  logic lq_head_load_bbs_launch_gated;
  logic lq_head_load_bbs_capture_gap;

  function automatic logic is_mem_access_misaligned(input riscv_pkg::mem_size_e size,
                                                    input logic [riscv_pkg::XLEN-1:0] addr);
    unique case (size)
      riscv_pkg::MEM_SIZE_HALF:   is_mem_access_misaligned = addr[0];
      riscv_pkg::MEM_SIZE_WORD:   is_mem_access_misaligned = |addr[1:0];
      riscv_pkg::MEM_SIZE_DOUBLE: is_mem_access_misaligned = |addr[2:0];
      default:                    is_mem_access_misaligned = 1'b0;
    endcase
  endfunction

  // ===========================================================================
  // SQ <-> LQ Internal Wiring (store-to-load forwarding)
  // ===========================================================================
  logic sq_check_valid;
  logic sq_check_result_ready;
  logic sq_check_capture_valid;  // flush-free capture-enable variant
  logic [riscv_pkg::XLEN-1:0] sq_check_addr;
  // Identical same-edge LQ address copies, one per SQ CAM quarter, for fanout.
  logic [riscv_pkg::XLEN-1:0] sq_check_addr_b;
  logic [riscv_pkg::XLEN-1:0] sq_check_addr_c;
  logic [riscv_pkg::XLEN-1:0] sq_check_addr_d;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_check_rob_tag;
  riscv_pkg::mem_size_e sq_check_size;
  logic sq_all_older_addrs_known;
  riscv_pkg::sq_forward_result_t sq_forward;
  // The SQ's own forwarding result, and the write buffer's beside it.
  riscv_pkg::sq_forward_result_t sq_forward_sq, wbuf_forward;

  // With STORE_WBUF the SQ's registered write can reach the router through
  // the coalescing buffer or directly. The SQ's buffered flag permits L0 overlap.
  logic sq_wr_en;
  logic sq_route_en, sq_route_cached;
  logic [riscv_pkg::XLEN-1:5] sq_route_sector;
  logic [riscv_pkg::XLEN-1:0] sq_wr_addr;
  logic [riscv_pkg::MemDataBits-1:0] sq_wr_data;
  logic [riscv_pkg::MemStrbBits-1:0] sq_wr_byte_en;
  logic sq_wr_buffered, sq_wr_is_mmio, sq_wr_is_cached;
  riscv_pkg::mem_size_e sq_wr_size;
  logic sq_wr_done, sq_wr_error;
  logic sq_wr_sc, sq_wr_zero, sq_wr_more, sq_wr_next_same;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_wr_tag;
  // RVY: the SQ write's capability mark, high dword and tag (store_queue
  // o_mem_write_cap); with STORE_WBUF they pass through the buffer's lanes.
  logic sq_wr_cap, sq_wr_ctag;
  logic [riscv_pkg::XLEN-1:0] sq_wr_hi;
  logic sq_store_ready, sq_store_pending;
  logic sq_waits_drain;
  // A load skips the SQ probe when the SQ and the write buffer are empty, or
  // when neither holds its beat. The SQ names the beat of each live slot and
  // the buffer supplies its beats as two sets with a veto.
  logic lq_sq_empty;
  logic [riscv_pkg::SqDepth-1:0] sq_exclude_live, sq_exclude_single;
  logic [riscv_pkg::SqDepth*6-1:0] sq_exclude_key;
  logic [15:0] wbuf_exclude_present_a, wbuf_exclude_present_b;
  logic wbuf_exclude_block;
  logic lq_mem_launch_blocked;
  // The buffer holds or absorbs a byte of the staged load's dword: a cached
  // read launched in this cycle must not fill the L0.
  logic wbuf_fill_veto;
`ifdef WBUF_FILL_VETO_PROOF
  // formal/tomasulo_wbuf_fill.sby: the buffer's entries read at the
  // address on the LQ's memory port. The entries hold only cached bytes
  // because the SQ registers the write's cached flag with its address.
  logic [1:0] f_held_beat;
  logic f_fill_run_q = 1'b0;
  always_ff @(posedge i_clk) f_fill_run_q <= 1'b1;
  wire f_write_class_ok = {sq_route_en, sq_route_cached, sq_route_sector} ==
      {sq_wr_en, sq_wr_is_cached, sq_wr_addr[riscv_pkg::XLEN-1:5]} &&
      (!sq_wr_en || (sq_wr_is_cached == riscv_pkg::pma_cached_ok(sq_wr_addr)));
  always_comb begin
    if (f_fill_run_q && i_rst_n) begin
      // This proof removes the ROB. rob_occupancy checks its head tags.
      f_fill_heads : assume (head_tags == {HeadTagCopies{head_tag}});
`ifdef WBUF_FILL_FREE_SQ
      f_fill_write_class : assume (f_write_class_ok);
`else
      p_fill_write_class : assert (f_write_class_ok);
`endif
    end
  end
`endif
  logic wbuf_drain_write;
  logic [riscv_pkg::XLEN-1:0] wbuf_drain_addr;
  logic [2:0] wbuf_count;

  logic lq_full_exact;
  logic lq_full_for_2_exact;
  logic lq_empty_exact;
  logic [$clog2(riscv_pkg::LqDepth+1)-1:0] lq_count_exact;
  logic sq_full_exact;
  logic sq_full_for_2_exact;
  logic sq_empty_exact;
  logic [$clog2(riscv_pkg::SqDepth+1)-1:0] sq_count_exact;

  logic sq_cache_invalidate_valid;
  logic [riscv_pkg::XLEN-1:0] sq_cache_invalidate_addr;
  logic                       sq_cache_store_writethrough;
  logic [2:0] sq_cache_invalidate_index_lo;
  logic sq_cache_invalidate_block;
  // The L0 invalidation/update and the reservation snoop follow the writes on
  // the router port. With STORE_WBUF they are the buffer's drains (the merged
  // latest dword), pass-through writes and the SQ's Zicbom pulses, so a load
  // that read the L1D's old dword while the store sat in the buffer cannot
  // leave stale bytes in the L0.
  logic l0_inv_valid;
  logic [riscv_pkg::XLEN-1:0] l0_inv_addr;
  logic [2:0] l0_inv_index_lo;
  logic l0_inv_block;
  // The L0 store strobes' write-through permission, registered with the
  // router port's beat: the drain's from the buffer, else the SQ's.
  logic l0_store_writethrough;
  logic normal_write_buffered;
  // The L0 store strobes' update permission, separate from the write-through
  // policy (which also sets the buffered-store error policy below): the
  // write-through permission, or with ENABLE_L0_CACHED_STORE_UPDATE a plain
  // cached store outside a coherent cut hold. Without it the strobes are
  // zero and the store clears its L0 dword.
  logic l0_store_update;

  // Late errors follow the same physical write-through policy as store
  // retirement. An NC or IO mapping disables L0 overlap, but the store
  // still retired before B. SC always waits for its own response.
  assign o_sq_mem_write_buffered = MEM_RESPONSE_ERRORS && CACHE_NORMAL_MEMORY &&
      l0_store_writethrough && !o_coherent_write_sc;
  assign l0_store_update = l0_store_writethrough ||
      (ENABLE_L0_CACHED_STORE_UPDATE && CACHE_NORMAL_MEMORY &&
       riscv_pkg::l0_cached_store_update_ok(
      o_sq_mem_write_is_cached,
      o_sq_mem_write_is_mmio,
      o_coherent_write_sc,
      o_coherent_write_zero,
      i_coherent_cut_hold
  ));

  // ===========================================================================
  // Atomics Wiring (LR/SC/AMO support)
  // ===========================================================================
  // Reservation register (LQ -> SC resolution and the snoop invalidate below)
  logic lq_reservation_valid;
  logic [riscv_pkg::XLEN-1:0] lq_reservation_addr;

  // SQ committed-empty (SQ -> SC resolution, coherence port, and
  // o_sq_committed_empty). The ROB, the LQ, and the trap unit take the store
  // queue's placement copies of the same register.
  logic sq_committed_empty;
  logic sq_committed_empty_rob;
  logic sq_committed_empty_lq;
  assign o_sq_committed_empty = sq_committed_empty;

  // A coherent successful SC clears at its tagged write; other SCs clear at commit.
  logic sc_clear_reservation;
  assign sc_clear_reservation = (commit_bus_q_valid && commit_q_is_sc &&
      !(!commit_q_sc_failed &&
        i_coherent_atomic_live && commit_bus_q.tag == o_coherent_sc_tag)) ||
      (i_coherent_sc_write_done);

  // Reservation snoop invalidation: SQ write to the reservation address. The
  // reservation covers a 32-byte sector in cached memory; a cached cbo.zero
  // writes both sectors of its 64-byte block.
  logic reservation_snoop_invalidate;
  assign reservation_snoop_invalidate = l0_inv_valid &&
      lq_reservation_valid &&
      !(o_coherent_write_sc && o_sq_mem_write_is_cached) &&
      ((l0_inv_addr[riscv_pkg::XLEN-1:6] ==
        lq_reservation_addr[riscv_pkg::XLEN-1:6]) &&
       (l0_inv_block ||
        l0_inv_addr[5] == lq_reservation_addr[5]));
  assign o_coherent_reservation_valid = lq_reservation_valid;
  assign o_coherent_reservation_addr = lq_reservation_addr;

  // A failed SC invalidates its SQ entry via registered commit.
  logic sc_discard;
  assign sc_discard = commit_bus_q_valid && commit_q_sc_failed;

  // Store commits mark SQ entries for drain.
  logic sq_commit_valid;
  assign sq_commit_valid = commit_bus_q_valid && commit_q_is_store_like && !sc_discard;
  // Widen-commit slot 2: a second simultaneous store retire.  Slot 2 can
  // never be an SC, so no sc_discard gate.
  logic sq_commit_valid_2;
  assign sq_commit_valid_2 = commit_bus_2_q_valid && commit_q_2_is_store_like;

  // Forwarding scan pulses omit the full-flush mask for timing. LQ phase-2
  // state clears on that edge, making the captured result unused. Architectural
  // side effects, committed-empty, and flush exemptions must use masked pulses.
  logic sc_discard_raw;
  assign sc_discard_raw = commit_bus_q_valid_raw && commit_q_sc_failed;
  logic sq_commit_valid_scan;
  assign sq_commit_valid_scan = commit_bus_q_valid_raw && commit_q_is_store_like && !sc_discard_raw;
  logic sq_commit_valid_scan_2;
  assign sq_commit_valid_scan_2 = commit_bus_2_q_valid_raw && commit_q_2_is_store_like;

  // ===========================================================================
  // SC selection requires a ROB-head match and an empty committed SQ.
  // A selected coherent SC completes independently of that drain status.
  // ===========================================================================
  logic sc_pending;
  // Forward declaration (assigned in SQ address section below)
  logic [riscv_pkg::XLEN-1:0] sq_effective_addr;
  // The MEM_RS issue base after the Ssnpm transform (riscv_pkg "Pointer
  // masking"): every address adder takes it, so the transformed address
  // reaches the MMU, PMA checks, LQ and SQ alike. The store page decoder and
  // the untranslated completion test take src1 and apply the mode to terms
  // of the operands alone (coherent_store_pm_select), with the same result.
  // Only bits [XLEN-1:XLEN-16] can differ from src1.
  logic [riscv_pkg::XLEN-1:0] mem_rs_issue_base;
  assign mem_rs_issue_base = riscv_pkg::pm_base_transform(
      o_mem_rs_issue.src1_value[riscv_pkg::XLEN-1:0], i_mmu_pm_mode
  );
  // The SC table records the SC's address from its issue packet's src1
  // (an SC has no immediate): it sees the transformed base too, so its
  // reservation compare and fault address match the LR's.
  riscv_pkg::rs_issue_t sc_mem_rs_issue;
  always_comb begin
    sc_mem_rs_issue = o_mem_rs_issue;
    sc_mem_rs_issue.src1_value[riscv_pkg::XLEN-1:0] = mem_rs_issue_base;
  end

  // Compare ROB ages for FP pending-dispatch and store-fault flush guards.
  function automatic logic is_younger(input logic [riscv_pkg::ReorderBufferTagWidth-1:0] entry_tag,
                                      input logic [riscv_pkg::ReorderBufferTagWidth-1:0] flush_tag,
                                      input logic [riscv_pkg::ReorderBufferTagWidth-1:0] head);
    // Tags below head follow tags at or above it. Within either range,
    // numeric order holds; crossing head reverses that order.
    is_younger = (entry_tag > flush_tag) ^ ((entry_tag < head) ^ (flush_tag < head));
  endfunction

  // SC result computation (combinational)
  riscv_pkg::fu_complete_t sc_fu_complete;
  riscv_pkg::fu_complete_t sc_resolution;
  riscv_pkg::fu_complete_t uncached_store_complete;
  logic int_store_reply, mul_store_reply, mem_store_reply, fp_store_reply;
  logic uncached_store_result_ready;
  // A Normal SC can update L0 unless a full clear takes priority. With Normal
  // caching and `NORMAL_MEMORY_WRITER=1`, `SC.aqrl` clears L0 even on success.
  // It launches alone at the ROB head, with older stores drained. Keep its
  // physical address until the SQ reports the precise response. Only the
  // first error cycle arms the LQ's registered port 2 clear. Even if the
  // adapter accepts immediately, the ROB has yet to redirect the trap.
  logic normal_sc_pending_q;
  logic [riscv_pkg::XLEN-1:0] normal_sc_addr_q;
  wire normal_sc_launch = CACHE_NORMAL_MEMORY && MEM_RESPONSE_ERRORS &&
      sq_wr_en && sq_wr_sc && sq_cache_store_writethrough;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || full_flush_all) normal_sc_pending_q <= 1'b0;
    else if (normal_sc_launch) normal_sc_pending_q <= 1'b1;
    else if (uncached_store_complete.valid) normal_sc_pending_q <= 1'b0;
    if (normal_sc_launch) normal_sc_addr_q <= sq_wr_addr;
  end
  wire normal_sc_rejected = normal_sc_pending_q && uncached_store_complete.valid &&
      uncached_store_complete.exception;

  logic uncached_sc_success;
  logic coh_sc_hold, coh_sc_head_addr_valid, coh_sc_head_is_cached, coh_sc_fire_success;
  // Resolve the reservation at the head, but do not announce successful
  // uncached SC until the AXI write response. Failed SC still returns 1
  // immediately and the commit-side discard removes its SQ entry.
  logic sc_value_zero;
  if (1'b1) begin : gen_coherent_sc_value
    assign uncached_sc_success = MEM_RESPONSE_ERRORS && sc_resolution.valid &&
        sc_value_zero && !coh_sc_head_is_cached;
`ifndef SYNTHESIS
    always @(posedge i_clk) begin
      p_uncached_sc_exact :
      assert (uncached_sc_success == (MEM_RESPONSE_ERRORS && sc_resolution.valid &&
          (sc_resolution.value == '0) && !coh_sc_head_is_cached));
    end
`endif
  end
  always_comb begin
    sc_fu_complete = sc_resolution;
    sc_fu_complete.valid = sc_resolution.valid && !uncached_sc_success;
  end
  logic store_issue_fire;
  logic store_misalign_issue;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] store_complete_tag;

  // Stores that complete at issue, including permitted Zicbom operations,
  // mark the ROB done at MEM_RS issue without translation or at a successful
  // MMU S2 result with translation. SC completes through
  // sc_pending_unit, but still takes issue-time faults: the specs require
  // misaligned and permission-faulting SCs to raise exceptions even if their
  // reservations fail. Spike follows this rule; Linux futex COW depends on it.
  //
  // PMA faults (cause 7) share the misalignment strobe. Faulting stores never
  // commit or drain. In both Bare and Sv39, PMA faults outrank misalignment.
  // With translation, page permissions are checked before PMA.
  // PMA checks apply even when i_trap_misaligned_accesses is clear. SC uses the
  // atomic map, which excludes the device quadrant.
  //
  // With translation, all store faults come from MMU S2: VA misalignment,
  // page faults, or PA access faults. The legacy strobe is disabled, and SQ
  // address updates require an MMU-checked PA.
  logic store_pma_issue;
  logic store_misalign_issue_legacy;
  logic dmmu_store_fault;
  logic dmmu_store_ok;
  // RVY: the capability that authorises the access issuing from MEM_RS
  // refuses it (driven in the "RVY memory authority" section below; zero
  // without RVY). It outranks every other data fault (riscv-cheri,
  // "Synchronous exception priority"): the store and its SQ updates are
  // withheld as for a PMA fault, and the cause is the CHERI store fault.
  logic mem_iss_cheri_fault;
  // RVY: the access issuing from MEM_RS is a capability-width one (LY, SY)
  // that is not aligned to 16 bytes or, without translation, is outside the
  // memory a capability-width access may use (riscv_pkg::pma_cap_ok). It is
  // an access fault, after the authority check and before everything else.
  logic mem_iss_cap_fault;
  // Either refusal: the access is withheld from the queues and faults.
  logic mem_iss_refused;
  // The SQ and completion already take the shared PMA verdict last.
  logic mem_iss_refused_without_pma;
  logic mem_iss_early_refusal, mem_iss_range_fault;
  // Translation can take a pending check. Its range result follows the
  // issue by one cycle and overrides a capability alignment fault.
  logic dmmu_iss_refused;
`ifdef FROST_RVY
  logic mem_range_pending, mem_range_denied, dmmu_out_range_denied;
`else
  assign dmmu_iss_refused = 1'b0;
`endif
  // Refusal and cause of the op leaving the data MMU's S2.
  logic dmmu_out_cheri;
  logic dmmu_out_cap_fault;
  // RVY: the CHERI page-table cause of the op leaving S2 (the MMU part's
  // o_iss_out_y_fault: 1 store/AMO page fault, cause 36; 2 load capability
  // fault, cause 35), and its request to clear a loaded tag.
  logic [1:0] dmmu_out_y_fault;
  logic dmmu_out_y_load_clear;
  // RVY: the three op bits the data MMU's page rules take at issue (driven in
  // the "RVY memory authority" section; zero without RVY).
  logic mem_iss_y_cap, mem_iss_y_store_tag, mem_iss_y_load_c;
  // RVY capability width (LY, SY), all driven in the "RVY memory authority"
  // section and zero without RVY. At MEM_RS issue: the access is
  // capability-width; an SY's high dword under the tag it stores,
  // {tag, high dword}; the load rules of the authorising capability. The
  // same three for the op leaving the data MMU's S2. At dispatch: each
  // slot's MEM_RS entry is capability-width. The LQ's probe is an LY's.
  logic mem_iss_is_cap;
  logic [riscv_pkg::XLEN:0] mem_iss_store_hi_tag;
  riscv_pkg::yauth_t mem_iss_yauth;
  logic dmmu_out_is_cap;
  logic [riscv_pkg::XLEN:0] dmmu_out_store_hi_tag;
  riscv_pkg::yauth_t dmmu_out_yauth;
  logic rvy_alloc_cap, rvy_alloc_cap_2;
  logic lq_sq_check_cap;
  // The load rules handed to the LQ with its address update, and an
  // AMOSWAP.Y's {stored tag, high dword} of cs2 with it.
  riscv_pkg::yauth_t lq_addr_update_yauth;
  logic [riscv_pkg::XLEN:0] lq_addr_update_store_hi_tag;

  // Store immediates are sign-extended S-immediates or zero (SC, cbo.zero), so
  // they can move the base by at most one 4 KiB page. The low 13-bit sum
  // supplies the page carry and alignment bits. Stores can reach low BRAM,
  // cached DDR, and the MMIO, APLIC and IMSIC device windows.
  //
  // A one-page move changes membership only at interval boundaries. The
  // boundary checks in the decoder compute pma_store_ok(src1 + sext12(imm)). SC and
  // cbo.zero have a zero immediate and exclude device pages, yielding
  // pma_atomic_ok(src1). cbo.zero's byte size never misaligns, and its
  // 64-byte block stays inside the page and PMA region of src1.
  // Keep the 13-bit tap explicit for synthesis; sq_effective_addr retains the
  // full address for the SQ and xtval.
  (* keep = "true" *) logic [12:0] store_page_offset_sum;
  logic store_addr_pma_ok;
  logic store_addr_misaligned;
  logic mem_rs_issue_staged;
`ifdef FROST_RVY
  logic mem_rs_bounds_pending;
`endif
  logic mem_rs_issue_is_sc;
  (* keep = "true" *) logic mem_rs_issue_atomic_pma;
  logic mem_rs_issue_is_cmo;

  assign store_page_offset_sum =
      {1'b0, o_mem_rs_issue.src1_value[11:0]} + {1'b0, o_mem_rs_issue.imm[11:0]};
  assign mem_rs_issue_is_sc = o_mem_rs_issue.op == riscv_pkg::SC;
  // SC and cbo.zero use the atomic PMA map, excluding all device pages.
  assign mem_rs_issue_atomic_pma = (o_mem_rs_issue.op == riscv_pkg::SC) ||
      (o_mem_rs_issue.op == riscv_pkg::CBO_ZERO);
  // Zicbom ops take the ordinary store PMA map: a block in BRAM, DDR or a
  // device window is permitted. The store queue sends cacheable DDR blocks
  // to the home. Other permitted blocks complete locally. Outside the map
  // these instructions raise a store access fault at rs1.
  assign mem_rs_issue_is_cmo = (o_mem_rs_issue.op == riscv_pkg::CBO_CLEAN) ||
      (o_mem_rs_issue.op == riscv_pkg::CBO_FLUSH) || (o_mem_rs_issue.op == riscv_pkg::CBO_INVAL);
  // store_addr_pma_ok comes from coherent_store_pm_select below.
  assign store_addr_misaligned = is_mem_access_misaligned(
      riscv_pkg::mem_size_e'(o_mem_rs_issue.mem_size),
      {
        {(riscv_pkg::XLEN - 3) {1'b0}}, store_page_offset_sum[2:0]
      }
  );

  assign store_pma_issue =
      !i_translation_active &&
      o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq &&
      !store_addr_pma_ok;
  assign store_misalign_issue_legacy =
      store_pma_issue ||
      (riscv_pkg::RVY && !i_translation_active &&
       o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && mem_iss_refused) ||
      (!i_translation_active && i_trap_misaligned_accesses &&
       o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq &&
       store_addr_misaligned);
  assign store_misalign_issue = i_translation_active ? dmmu_store_fault
                                                     : store_misalign_issue_legacy;
  // Declared here, driven in the dmmu section below (the MMU's issue-out
  // pulse split by fault/ok and routed by its needs_sq echo).
  logic dmmu_out_sq_capture_valid;
  logic dmmu_out_is_sc;
  logic dmmu_out_is_cmo;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] dmmu_out_tag;
  // Factor the untranslated done predicate for timing. It uses the same PMA
  // and alignment checks as store_misalign_issue; fault priority is unchanged.
  (* keep = "true" *) logic store_issue_translated;
  (* keep = "true" *) logic store_issue_untranslated_without_pma;
  assign store_issue_translated = dmmu_store_ok && !dmmu_out_is_sc;
  assign store_issue_untranslated_without_pma =
      o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && !mem_rs_issue_is_sc &&
      !(riscv_pkg::RVY && mem_iss_refused_without_pma) &&
      (!i_trap_misaligned_accesses || !store_addr_misaligned);
  // The store PMA verdict and the untranslated completion at issue (the
  // address lies where no bus response can fault the store). The
  // pointer-masking mode reaches both only through terms of the issued
  // operands; the page decoder's verdict and the sum's low bits meet them
  // last.
  logic store_complete_untranslated;
  coherent_store_pm_select #(
      .MEM_RESPONSE_ERRORS(MEM_RESPONSE_ERRORS),
      .CACHE_NORMAL_MEMORY(CACHE_NORMAL_MEMORY),
      .CACHED_BASE(CACHED_BASE),
      .CACHED_SIZE_BYTES(CACHED_SIZE_BYTES)
  ) store_pm_select (
      .i_base(o_mem_rs_issue.src1_value[riscv_pkg::XLEN-1:0]),
      .i_imm(o_mem_rs_issue.imm),
      .i_effective_addr(sq_effective_addr),
      .i_pm_mode(i_mmu_pm_mode),
      .i_page_carry(store_page_offset_sum[12]),
      .i_atomic(mem_rs_issue_atomic_pma),
      .i_cmo(mem_rs_issue_is_cmo),
      .i_issue_without_pma(store_issue_untranslated_without_pma),
      .o_pma_ok(store_addr_pma_ok),
      .o_complete(store_complete_untranslated)
  );
  assign store_issue_fire = i_translation_active ? store_issue_translated :
      (store_issue_untranslated_without_pma && store_addr_pma_ok);
  assign store_complete_tag = i_translation_active ? dmmu_out_tag : o_mem_rs_issue.rob_tag;

`ifndef SYNTHESIS
`ifndef FORMAL
  // Full-address reference versions of the 4 KiB page split and the
  // untranslated store-fire reduction, compared with four-state equality.
  // The check applies only while translation is off; the translated DMMU
  // sidebands may be don't-care then.
  logic store_addr_pma_ok_full_ref;
  logic store_addr_misaligned_full_ref;
  logic store_misalign_issue_full_ref;
  logic store_issue_fire_full_ref;
  assign store_addr_pma_ok_full_ref = ((o_mem_rs_issue.op == riscv_pkg::SC) ||
                                       (o_mem_rs_issue.op == riscv_pkg::CBO_ZERO)) ?
      riscv_pkg::pma_atomic_ok(
      sq_effective_addr
  ) : riscv_pkg::pma_store_ok(
      sq_effective_addr
  );
  assign store_addr_misaligned_full_ref = is_mem_access_misaligned(
      riscv_pkg::mem_size_e'(o_mem_rs_issue.mem_size), sq_effective_addr
  );
  assign store_misalign_issue_full_ref =
      !i_translation_active && o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq &&
      (!store_addr_pma_ok_full_ref || (riscv_pkg::RVY && mem_iss_refused) ||
       (i_trap_misaligned_accesses && store_addr_misaligned_full_ref));
  assign store_issue_fire_full_ref = i_translation_active ?
      (dmmu_store_ok && !dmmu_out_is_sc) :
      (o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq &&
       (o_mem_rs_issue.op != riscv_pkg::SC) &&
       store_addr_pma_ok_full_ref && !(riscv_pkg::RVY && mem_iss_refused) &&
       (!i_trap_misaligned_accesses || !store_addr_misaligned_full_ref));
  always @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed && (i_translation_active === 1'b0) && !$isunknown(
            {o_mem_rs_issue.valid,
             o_mem_rs_issue.mem_needs_sq,
             o_mem_rs_issue.op,
             o_mem_rs_issue.src1_value[riscv_pkg::XLEN-1:0],
             o_mem_rs_issue.imm,
             i_trap_misaligned_accesses,
             o_mem_rs_issue.mem_size}
        )) begin
      if (o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq) begin
        p_store_simm12_contract :
        assert (
            o_mem_rs_issue.imm[riscv_pkg::XLEN-1:12] ==
            {(riscv_pkg::XLEN - 12) {o_mem_rs_issue.imm[11]}}
        );
        p_store_sc_imm_zero : assert (!mem_rs_issue_atomic_pma || (o_mem_rs_issue.imm == '0));
        if (o_mem_rs_issue.imm[riscv_pkg::XLEN-1:12] ==
            {(riscv_pkg::XLEN - 12) {o_mem_rs_issue.imm[11]}}) begin
          p_store_page_pma_exact : assert (store_addr_pma_ok === store_addr_pma_ok_full_ref);
          p_store_page_align_exact :
          assert (store_addr_misaligned === store_addr_misaligned_full_ref);
          p_store_misalign_exact :
          assert (store_misalign_issue_legacy === store_misalign_issue_full_ref);
        end
      end
      if (!o_mem_rs_issue.valid || !o_mem_rs_issue.mem_needs_sq ||
          (o_mem_rs_issue.imm[riscv_pkg::XLEN-1:12] ==
           {(riscv_pkg::XLEN - 12) {o_mem_rs_issue.imm[11]}})) begin
        p_store_issue_fire_flatten_exact : assert (store_issue_fire === store_issue_fire_full_ref);
      end
    end
  end
`endif
`endif

  riscv_pkg::fu_complete_t store_misalign_fu_complete_reg;

  // Register SC completion for timing, adding one cycle. A registered store
  // fault has priority because it cannot wait and another fault may follow.
  // SC holds its completion and cannot fire again until that result is consumed.
  //
  // Capture payload whenever no completion waits. Valid rises only on SC fire,
  // so the visible payload belongs to that SC and stays fixed until consumed.
  riscv_pkg::fu_complete_t sc_fu_complete_reg;
  logic sc_completion_held;
  assign sc_completion_held = sc_fu_complete_reg.valid && store_misalign_fu_complete_reg.valid;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || speculative_flush_all) sc_fu_complete_reg.valid <= 1'b0;
    else sc_fu_complete_reg.valid <= sc_fu_complete.valid || sc_completion_held;

    if (!sc_fu_complete_reg.valid) begin
      sc_fu_complete_reg.tag <= sc_fu_complete.tag;
      sc_fu_complete_reg.value <= sc_fu_complete.value;
      sc_fu_complete_reg.exception <= sc_fu_complete.exception;
      sc_fu_complete_reg.exc_cause <= sc_fu_complete.exc_cause;
      sc_fu_complete_reg.fp_flags <= sc_fu_complete.fp_flags;
    end
  end

`ifndef SYNTHESIS
  // Reference payload with the fire enable, for p_sc_completion_payload_exact
  // in the SC completion checks below.
  riscv_pkg::fu_complete_t sc_fu_complete_payload_ref_q;
  always_ff @(posedge i_clk) begin
    if (sc_fu_complete.valid) sc_fu_complete_payload_ref_q <= sc_fu_complete;
  end
`endif

  // Copies of sc_fu_complete_reg.valid for fanout. Each has the same reset
  // and transition function, so all copies stay equal. DONT_TOUCH prevents
  // synthesis from merging them.
  (* dont_touch = "true" *)logic sc_valid_adapter_q;
  (* dont_touch = "true" *)logic sc_valid_lq_q;
  (* dont_touch = "true" *)logic sc_valid_issue_q;
  (* dont_touch = "true" *)logic sc_valid_wakeup_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || speculative_flush_all) begin
      sc_valid_adapter_q <= 1'b0;
      sc_valid_lq_q      <= 1'b0;
      sc_valid_issue_q   <= 1'b0;
      sc_valid_wakeup_q  <= 1'b0;
    end else begin
      sc_valid_adapter_q <= sc_fu_complete.valid ||
          (sc_valid_adapter_q && store_misalign_fu_complete_reg.valid);
      sc_valid_lq_q <= sc_fu_complete.valid ||
          (sc_valid_lq_q && store_misalign_fu_complete_reg.valid);
      sc_valid_issue_q <= sc_fu_complete.valid ||
          (sc_valid_issue_q && store_misalign_fu_complete_reg.valid);
      sc_valid_wakeup_q <= sc_fu_complete.valid ||
          (sc_valid_wakeup_q && store_misalign_fu_complete_reg.valid);
    end
  end

  // Fault-kind echo and address from the dmmu (driven in its section below).
  riscv_pkg::data_fault_kind_e dmmu_out_fault;
  logic [riscv_pkg::XLEN-1:0] dmmu_out_addr;

  riscv_pkg::fu_complete_t store_misalign_fu_complete;
  always_comb begin
    store_misalign_fu_complete = '0;
    store_misalign_fu_complete.valid = store_misalign_issue;
    store_misalign_fu_complete.exception = 1'b1;
    if (i_translation_active) begin
      // Store-family causes from the MMU's fault kind: misalign (6), page
      // fault (15), access fault (7). SC rides the same strobe.
      store_misalign_fu_complete.tag = dmmu_out_tag;
      unique case (dmmu_out_fault)
        riscv_pkg::DFAULT_PAGE:
        store_misalign_fu_complete.exc_cause = riscv_pkg::exc_cause_t'(
            riscv_pkg::ExcStorePageFault[riscv_pkg::ExcCauseWidth-1:0]);
        riscv_pkg::DFAULT_ACCESS:
        store_misalign_fu_complete.exc_cause = riscv_pkg::exc_cause_t'(
            riscv_pkg::ExcStoreAccessFault[riscv_pkg::ExcCauseWidth-1:0]);
        default:
        store_misalign_fu_complete.exc_cause = riscv_pkg::exc_cause_t'(
            riscv_pkg::ExcStoreAddrMisalign[riscv_pkg::ExcCauseWidth-1:0]);
      endcase
      // RVY: a refusal at issue is the cause, whatever kind the MMU resolved
      // the refused op with: the authority's refusal, or the access fault of
      // a misaligned capability store. A page fault the MMU marks as
      // the CHERI store/AMO page fault takes that cause.
      if (riscv_pkg::RVY && dmmu_out_cheri)
        store_misalign_fu_complete.exc_cause = dmmu_out_cap_fault ?
            riscv_pkg::exc_cause_t'(riscv_pkg::ExcStoreAccessFault[riscv_pkg::ExcCauseWidth-1:0]) :
            riscv_pkg::ExcCodeCheriStoreFault;
      else if (riscv_pkg::RVY && (dmmu_out_y_fault == 2'd1))
        store_misalign_fu_complete.exc_cause = riscv_pkg::ExcCodeCheriPteStoreFault;
      // The MMU parks the virtual address for xtval on every fault.
      store_misalign_fu_complete.value = {
        {(riscv_pkg::ValW - riscv_pkg::XLEN) {1'b0}}, dmmu_out_addr
      };
    end else begin
      store_misalign_fu_complete.tag = o_mem_rs_issue.rob_tag;
      store_misalign_fu_complete.exc_cause = riscv_pkg::exc_cause_t'(
          store_pma_issue ? riscv_pkg::ExcStoreAccessFault[riscv_pkg::ExcCauseWidth-1:0] :
                            riscv_pkg::ExcStoreAddrMisalign[riscv_pkg::ExcCauseWidth-1:0]);
      // RVY: the authority's refusal comes first (the strobe is a store's),
      // then the access fault of a capability store that is misaligned or
      // outside pma_cap_ok.
      if (riscv_pkg::RVY && mem_iss_cheri_fault)
        store_misalign_fu_complete.exc_cause = riscv_pkg::ExcCodeCheriStoreFault;
      else if (riscv_pkg::RVY && mem_iss_cap_fault)
        store_misalign_fu_complete.exc_cause = riscv_pkg::exc_cause_t'(
            riscv_pkg::ExcStoreAccessFault[riscv_pkg::ExcCauseWidth-1:0]);
      // Carry the faulting VA in value for the ROB's xtval. The privileged spec
      // allows zero; a nonzero xtval must be the faulting VA.
      store_misalign_fu_complete.value = {
        {(riscv_pkg::ValW - riscv_pkg::XLEN) {1'b0}}, sq_effective_addr
      };
    end
  end

  // Register store faults for timing, adding one cycle. Reject faults younger
  // than a partial flush. The adapter filters a killed held packet; still
  // capture a new fault, which may be older and survive that flush.
  logic store_misalign_input_flushed;
  assign store_misalign_input_flushed = speculative_flush_en &&
      store_misalign_fu_complete.valid &&
      is_younger(
      store_misalign_fu_complete.tag, i_flush_tag, head_tag
  );
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || speculative_flush_all) begin
      store_misalign_fu_complete_reg.valid <= 1'b0;
    end else begin
      store_misalign_fu_complete_reg.valid <=
          store_misalign_fu_complete.valid && !store_misalign_input_flushed;
    end

    store_misalign_fu_complete_reg.tag <= store_misalign_fu_complete.tag;
    store_misalign_fu_complete_reg.value <= store_misalign_fu_complete.value;
    store_misalign_fu_complete_reg.exception <= store_misalign_fu_complete.exception;
    store_misalign_fu_complete_reg.exc_cause <= store_misalign_fu_complete.exc_cause;
    store_misalign_fu_complete_reg.fp_flags <= store_misalign_fu_complete.fp_flags;
  end

  // MEM priority is store fault, SC, uncached store, then LQ. Store faults cannot wait;
  // SC holds while a fault is present. Giving SC priority would broadcast it
  // while also holding it for a duplicate delivery.
  // Stores that complete at issue mark the ROB done through the direct port.
  riscv_pkg::fu_complete_t mem_fu_to_adapter;

  // For five-bit ROB tags, compare the low three bits in one LUT. The
  // upper two bits of each tag and that tie-breaker fit in the next LUT.
  localparam int unsigned MemTagBits = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned MemLoBits  = (MemTagBits + 1) / 2;
  function automatic logic mem_tag_lt(input logic [MemTagBits-1:MemLoBits] a_hi,
                                      input logic [MemTagBits-1:MemLoBits] b_hi,
                                      input logic low_lt);
    mem_tag_lt = (a_hi < b_hi) || ((a_hi == b_hi) && low_lt);
  endfunction

  // Keep all three comparisons parallel. As in is_younger, crossing the
  // head reverses numeric order. Leave the XOR free to combine with the
  // flush enable and the selected source's valid bit.
  logic [MemTagBits-1:0] mem_source_tag[4];
  (* keep = "true" *) logic mem_flush_low_lt;
  (* keep = "true" *) logic mem_flush_before_head;
  (* keep = "true" *) logic [3:0] mem_before_head;
  (* keep = "true" *) logic [3:0] mem_after_flush;
  logic [3:0] mem_younger;
  (* keep = "true" *) logic [3:0] mem_source_valid;
  (* keep = "true" *) logic [3:0] mem_source_live;
  logic mem_live_valid;
  riscv_pkg::fu_complete_t mem_filtered_to_adapter;
  assign mem_source_tag[0] = store_misalign_fu_complete_reg.tag;
  assign mem_source_tag[1] = sc_fu_complete_reg.tag;
  assign mem_source_tag[2] = uncached_store_complete.tag;
  assign mem_source_tag[3] = lq_fu_complete.tag;

  assign mem_flush_low_lt = i_flush_tag[MemLoBits-1:0] < head_tag[MemLoBits-1:0];
  assign mem_flush_before_head = mem_tag_lt(
      i_flush_tag[MemTagBits-1:MemLoBits], head_tag[MemTagBits-1:MemLoBits], mem_flush_low_lt
  );
  for (genvar i = 0; i < 4; i++) begin : gen_mem_age
    wire [MemTagBits-1:0] tag = mem_source_tag[i];
    (* keep = "true" *) logic before_head_low;
    (* keep = "true" *) logic after_flush_low;
    assign before_head_low = tag[MemLoBits-1:0] < head_tag[MemLoBits-1:0];
    assign after_flush_low = i_flush_tag[MemLoBits-1:0] < tag[MemLoBits-1:0];
    assign mem_before_head[i] = mem_tag_lt(
        tag[MemTagBits-1:MemLoBits], head_tag[MemTagBits-1:MemLoBits], before_head_low
    );
    assign mem_after_flush[i] = mem_tag_lt(
        i_flush_tag[MemTagBits-1:MemLoBits], tag[MemTagBits-1:MemLoBits], after_flush_low
    );
  end
  assign mem_younger = mem_after_flush ^ mem_before_head ^ {4{mem_flush_before_head}};

  // Bus fault capture checks both sources even when they lose priority.
  wire mem_uncached_store_younger = mem_younger[2];
  wire mem_lq_younger = mem_younger[3];

  // Choose sources using their original valid bits, even when the chosen
  // source is squashed. Qualification must never fall through to another source.
  assign mem_source_valid[0] = store_misalign_fu_complete_reg.valid;
  assign mem_source_valid[1] = !store_misalign_fu_complete_reg.valid && sc_valid_adapter_q;
  assign mem_source_valid[2] = !store_misalign_fu_complete_reg.valid && !sc_valid_adapter_q &&
      uncached_store_complete.valid;
  assign mem_source_valid[3] = !store_misalign_fu_complete_reg.valid && !sc_valid_adapter_q &&
      !uncached_store_complete.valid && lq_fu_complete.valid;
  assign mem_source_live = mem_source_valid & ~({4{speculative_flush_en}} & mem_younger);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT4 #(
      .INIT(16'hfffe)
  ) u_mem_live_valid (
      .I0(mem_source_live[0]),
      .I1(mem_source_live[1]),
      .I2(mem_source_live[2]),
      .I3(mem_source_live[3]),
      .O (mem_live_valid)
  );
`else
  assign mem_live_valid = |mem_source_live;
`endif
  always_comb begin
    if (store_misalign_fu_complete_reg.valid) begin
      mem_fu_to_adapter = store_misalign_fu_complete_reg;
    end else if (sc_valid_adapter_q) begin
      mem_fu_to_adapter = sc_fu_complete_reg;
      mem_fu_to_adapter.valid = 1'b1;
    end else if (uncached_store_complete.valid) begin
      mem_fu_to_adapter = uncached_store_complete;
    end else begin
      mem_fu_to_adapter = lq_fu_complete;
    end
  end
  // Keep the raw packet for diagnostics; only the adapter sees the qualified valid.
  always_comb begin
    mem_filtered_to_adapter = mem_fu_to_adapter;
    mem_filtered_to_adapter.valid = mem_live_valid;
  end

  // LQ yields to registered SC completions, uncached stores, and store faults. SC fires only
  // when the LQ has no result. Acceptance must match the presentation mux.
  // Unless cdb_kill is set, MEM always wins one of two CDB lanes: only MUL
  // outranks it. Pop each result once to avoid rebroadcasting a recycled tag.
  // A live store fault takes the MEM slot next cycle and needs no yield yet.
  assign uncached_store_result_ready = !sc_valid_adapter_q &&
      !store_misalign_fu_complete_reg.valid && !mem_adapter_result_pending;
  assign lq_result_accepted = lq_fu_complete.valid &&
                              !uncached_store_complete.valid &&
                              !sc_valid_lq_q &&
                              !store_misalign_fu_complete_reg.valid &&
                              !mem_adapter_result_pending;

`ifndef SYNTHESIS
  // ---------------------------------------------------------------------------
  // SC completion must broadcast exactly once. Observe the actual MEM packet
  // and grant: inferring delivery from mux priority could hide an SC broadcast
  // while a store fault holds it, followed by a duplicate on release.
  //
  // The MEM adapter must be idle on release; ALLOW_GRANT_REFILL=0 cannot accept
  // input while pending. A granted MEM packet with the SC tag completes the
  // handoff. Other MEM sources cannot carry this tag: faulting SCs lose their
  // table entries before they can fire, and LQ results belong to loads.
  logic sc_cdb_transfer;
  assign sc_cdb_transfer = sc_fu_complete_reg.valid && mem_adapter_to_arbiter.valid &&
      o_cdb_grant[riscv_pkg::FU_MEM] &&
      (mem_adapter_to_arbiter.tag == sc_fu_complete_reg.tag);

  // Use shadow registers so these checks work in simulation and formal.
  // sc_check_armed suppresses checks until reset initializes the state.
  logic sc_completion_valid_q;
  logic sc_completion_fire_q;
  logic sc_completion_flush_all_q;
  logic sc_cdb_transfer_q;

  // The arm bit has a time-zero initializer, so its clocked write uses always.
  initial sc_check_armed = 1'b0;
  always @(posedge i_clk) begin
    if (!i_rst_n) sc_check_armed <= 1'b1;
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      sc_completion_valid_q     <= 1'b0;
      sc_completion_fire_q      <= 1'b0;
      sc_completion_flush_all_q <= 1'b0;
      sc_cdb_transfer_q         <= 1'b0;
    end else begin
      sc_completion_valid_q     <= sc_fu_complete_reg.valid;
      sc_completion_fire_q      <= sc_fu_complete.valid;
      sc_completion_flush_all_q <= speculative_flush_all;
      sc_cdb_transfer_q         <= sc_cdb_transfer;
    end
  end

  always @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed) begin
      // 1. A new SC must not overwrite an undelivered completion.
      if (sc_fu_complete.valid) begin
        p_sc_fire_needs_free_completion_reg : assert (!sc_fu_complete_reg.valid);
      end

      // 2. Release requires an idle adapter. MEM is second in priority on a
      //    two-lane CDB, so every presented packet wins a lane unless cdb_kill
      //    also flushes the adapter. Recheck this if arbitration changes.
      if (sc_fu_complete_reg.valid && !store_misalign_fu_complete_reg.valid) begin
        p_sc_completion_release_adapter_idle : assert (!mem_adapter_result_pending);
      end

      // 3. A waiting SC is still the ROB head: it cannot retire before its
      //    result arrives. No partial-flush boundary can be older than it.
      if (sc_fu_complete_reg.valid && speculative_flush_en && !speculative_flush_all) begin
        p_sc_completion_partial_flush_cannot_kill :
        assert (!is_younger(sc_fu_complete_reg.tag, i_flush_tag, head_tag));
      end

      // 4. Without a higher-priority fault or full flush, the SC must broadcast.
      if (sc_fu_complete_reg.valid && !store_misalign_fu_complete_reg.valid &&
          !speculative_flush_all) begin
        p_sc_completion_release_is_granted : assert (sc_cdb_transfer);
      end

      // 5. A completion stays valid until broadcast or full flush. Clearing it
      //    early loses a result; holding it after broadcast duplicates one.
      p_sc_completion_token_conserved :
      assert (sc_fu_complete_reg.valid ==
              (!sc_completion_flush_all_q &&
               (sc_completion_fire_q || (sc_completion_valid_q && !sc_cdb_transfer_q))));

      // 6. All completion-valid copies must agree.
      p_sc_valid_copies_match :
      assert ({sc_valid_adapter_q, sc_valid_lq_q, sc_valid_issue_q, sc_valid_wakeup_q} ==
              {4{sc_fu_complete_reg.valid}});

      // 7. Idle payload capture must match capture enabled only by SC fire.
      if (sc_fu_complete_reg.valid) begin
        p_sc_completion_payload_exact :
        assert (sc_fu_complete_reg.tag == sc_fu_complete_payload_ref_q.tag &&
                sc_fu_complete_reg.value == sc_fu_complete_payload_ref_q.value &&
                sc_fu_complete_reg.exception == sc_fu_complete_payload_ref_q.exception &&
                sc_fu_complete_reg.exc_cause == sc_fu_complete_payload_ref_q.exc_cause &&
                sc_fu_complete_reg.fp_flags == sc_fu_complete_payload_ref_q.fp_flags);
      end
    end
  end
`endif

  // SC resolution and its pending table are in atomics/sc_pending_unit.sv
  // (instantiated below); the store-fault register, the MEM mux, and
  // lq_result_accepted are above.
  // ===========================================================================
  // DMA coherence port: admitted-line mirror, SC window, validation
  // table and the ROB's replay mask.
  // ===========================================================================
  logic coh_sc_head_query_match;
  logic [riscv_pkg::XLEN-1:0] coh_sc_head_addr;
  logic [riscv_pkg::XLEN-1:0] coh_lq_query_addr, coh_lq_inval_addr, coh_observe_addr;
  logic coh_lq_query_busy, coh_lq_query_held, coh_lq_inval_valid, coh_observe_valid;
  logic [riscv_pkg::DmaCoherenceLocks-1:0] coh_lq_block_valid;
  logic coh_lq_admit_pulse;
  logic [riscv_pkg::DmaCoherenceLocks-1:0][riscv_pkg::XLEN-1:0] coh_lq_block_addr;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] coh_observe_rob_tag;
  logic [riscv_pkg::ReorderBufferDepth-1:0] coh_replay_set_mask;
  logic coherent_sc_arm, coherent_amo_arm;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] coherent_sc_arm_tag, coherent_amo_arm_tag;
  if (1'b1) begin : gen_coherent_arm_select
    coherent_atomic_select #(
        .TAG_BITS(riscv_pkg::ReorderBufferTagWidth)
    ) arm_select (
        .i_sc_valid(coherent_sc_arm),
        .i_sc_tag(coherent_sc_arm_tag),
        .i_amo_valid(coherent_amo_arm),
        .i_amo_tag(coherent_amo_arm_tag),
        .i_head_tag(head_tag),
        .o_arm_valid(o_coherent_arm_valid),
        .o_arm_tag(o_coherent_arm_tag)
    );
`ifndef SYNTHESIS
    wire reference_valid = coherent_sc_arm || coherent_amo_arm;
    wire [riscv_pkg::ReorderBufferTagWidth-1:0] reference_tag =
        coherent_sc_arm ? coherent_sc_arm_tag : coherent_amo_arm_tag;
    always @(posedge i_clk) begin
      p_arm_qualification_exact :
      assert (o_coherent_arm_valid == (reference_valid && reference_tag == head_tag));
      if (o_coherent_arm_valid) p_arm_tag_exact : assert (o_coherent_arm_tag == reference_tag);
    end
`endif
  end

  lq_coherence_port #(
      .NUM_LOCK(riscv_pkg::DmaCoherenceLocks)
  ) u_coherence_port (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_admit_valid(i_coh_admit_valid),
      .i_admit_slot(i_coh_admit_slot),
      .i_admit_addr(i_coh_admit_addr),
      .o_admit_ready(o_coh_admit_ready),
      .o_admit_clean(o_coh_admit_clean),
      .i_inval_valid(i_coh_inval_valid),
      .i_inval_slot(i_coh_inval_slot),
      .o_inval_done(o_coh_inval_done),
      .i_release_valid(i_coh_release_valid),
      .i_release_slot(i_coh_release_slot),
      .o_lq_query_addr(coh_lq_query_addr),
      .i_lq_query_busy(1'b0),
      .i_lq_query_held(coh_lq_query_held),
      .o_lq_inval_valid(coh_lq_inval_valid),
      .o_lq_inval_addr(coh_lq_inval_addr),
      .o_lq_block_valid(coh_lq_block_valid),
      .o_lq_block_addr(coh_lq_block_addr),
      .o_lq_admit_pulse(coh_lq_admit_pulse),
      .i_observe_valid(coh_observe_valid),
      .i_observe_rob_tag(coh_observe_rob_tag),
      .i_observe_addr(coh_observe_addr),
      .i_sc_head_addr_valid(1'b0),
      .i_sc_head_addr(coh_sc_head_addr),
      .i_sc_head_query_match(1'b0),
      .i_sc_fire_success(1'b0),
      .i_sc_commit(1'b0),
      .i_sq_committed_empty(sq_committed_empty),
      .o_sc_hold(coh_sc_hold),
      .i_commit_valid(commit_bus_q_valid),
      .i_commit_tag(commit_q_tag),
      .i_commit_valid_2(commit_bus_2_q_valid),
      .i_commit_tag_2(commit_q_2_tag),
      .i_flush_all(speculative_flush_all),
      .i_flush_en(speculative_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_head_tag(head_tag),
      .o_replay_set_mask(coh_replay_set_mask)
  );

  sc_pending_unit #(
      .CACHED_BASE(CACHED_BASE),
      .CACHED_SIZE_BYTES(CACHED_SIZE_BYTES)
  ) sc_pending_unit_inst (
      .i_atomic_protected              (i_coherent_atomic_protected),
      .i_reservation_size              (o_coherent_reservation_size),
      .o_coherent_arm_valid            (coherent_sc_arm),
      .o_coherent_arm_tag              (coherent_sc_arm_tag),
      .o_coherent_valid                (o_coherent_sc_valid),
      .i_coherent_ready                (i_coherent_sc_ready),
      .o_coherent_addr                 (o_coherent_sc_addr),
      .o_coherent_size                 (o_coherent_sc_size),
      .o_coherent_tag                  (o_coherent_sc_tag),
      .i_coherent_result_valid         (i_coherent_sc_result_valid),
      .o_coherent_result_ready         (o_coherent_sc_result_ready),
      .i_coherent_success              (i_coherent_sc_success),
      .i_coherent_error                (i_coherent_sc_error),
      .o_sc_value_zero                 (sc_value_zero),
      .i_clk                           (i_clk),
      .i_rst_n                         (i_rst_n),
      .i_flush_en                      (i_flush_en),
      .i_flush_tag                     (i_flush_tag),
      .i_head_tag                      (head_tags[1]),
      .i_sq_committed_empty            (sq_committed_empty && i_vmem_quiet),
      .i_lq_reservation_valid          (lq_reservation_valid),
      .i_lq_reservation_addr           (lq_reservation_addr),
      .i_mem_adapter_result_pending    (mem_adapter_result_pending),
      .i_lq_fu_complete                (lq_fu_complete),
      .i_sc_completion_pending         (sc_fu_complete_reg.valid),
      .i_store_misalign_fu_complete_reg(store_misalign_fu_complete_reg),
      .i_mem_rs_issue                  (sc_mem_rs_issue),
      .i_sct_payload_alloc_valid       (mem_rs_issue_staged && mem_rs_issue_is_sc),
      .i_sq_effective_addr             (sq_effective_addr),
      .i_sct_alloc_addr_valid          (!i_translation_active),
      .i_sct_addr_fill_valid           (dmmu_store_ok && dmmu_out_is_sc),
      .i_sct_addr_fill_capture_valid   (dmmu_out_sq_capture_valid && dmmu_out_is_sc),
      .i_sct_addr_fill_tag             (dmmu_out_tag),
      .i_sct_addr_fill_addr            (dmmu_out_addr),
      .i_speculative_flush_all         (speculative_flush_all),
      .i_speculative_flush_en          (speculative_flush_en),
      .i_coh_sc_hold                   (i_atomic_start_hold),
      .i_coh_query_addr                (coh_lq_query_addr),
      .o_sc_head_query_match           (coh_sc_head_query_match),
      .o_sc_head_addr_valid            (coh_sc_head_addr_valid),
      .o_sc_head_addr                  (coh_sc_head_addr),
      .o_sc_head_is_cached             (coh_sc_head_is_cached),
      .o_sc_fire_success               (coh_sc_fire_success),
      .o_sc_pending                    (sc_pending),
      .o_sc_fu_complete                (sc_resolution)
  );

  // ===========================================================================
  // FP: FP_RS issue -> fp_shim -> fp_fma_pipe -> FIFO -> adapter -> CDB slot 6
  //                            -> fp_engine -> adapter -> CDB slot 4
  // ===========================================================================
  riscv_pkg::rs_issue_t fp_rs_issue_raw;  // FP_RS issue output (internal)
  riscv_pkg::rs_issue_t fp_rs_issue_w;  // FP_RS issue output (internal)
  riscv_pkg::fu_complete_t fp_shim_out;  // shim -> engine adapter
  riscv_pkg::fu_complete_t fp_pipe_out;  // shim FIFO head -> pipeline adapter
  // fp_adapter_to_arbiter declared above (forward declaration)
  logic fp_adapter_result_pending;
  logic fp_pipe_adapter_result_pending;
  logic fp_busy;
  logic fp_pipe_busy;
  logic fp_pipe_active;
  logic fp_engine_gate_busy;
  logic fp_rs_fu_ready;
  logic fp_fwd_wake_valid;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] fp_fwd_wake_tag;
  logic [riscv_pkg::FLEN-1:0] fp_fwd_value;

  // FP_RS issues on pipeline credits (registered). It presents an engine
  // operation only while the engine and its adapter are free (its divide
  // gate), so the engine's one-cycle result always finds the adapter idle.
  assign fp_rs_fu_ready = i_fp_rs_fu_ready & ~fp_pipe_busy & ~i_backend_recovery_hold;
  assign fp_engine_gate_busy = fp_busy | fp_adapter_result_pending;

  riscv_pkg::rs_issue_t mem_rs_issue_raw;
  riscv_pkg::rs_issue_t mem_rs_issue_w;
  logic mem_rs_next_is_sc;
  logic mem_rs_next_issue_valid;
  logic mem_rs_next_issue_needs_lq;
  logic mem_rs_fu_ready_base;
  logic mem_rs_fu_ready;

  // Multiple SCs may issue out of order; sc_pending_unit tracks each by ROB
  // tag. Gating all SC issue on sc_pending would let a younger SC block the
  // older head SC that must complete first.
  // dmmu_stall holds MEM_RS issue while the data MMU's skid register is
  // occupied (an op waiting behind a DTLB miss). It is zero while translation
  // is inactive.
  logic dmmu_stall;
  // A held stage 2 keeps both operands and the LQ's direct match current.
  // Gate the common ready so that issue, LQ forwarding and translation all
  // consume the same checked packet.
`ifdef FROST_RVY
  logic mem_auth_wait, mem_rs_ready_without_auth;
  assign mem_rs_fu_ready_base = mem_rs_ready_without_auth && !mem_auth_wait;
  assign mem_rs_ready_without_auth = i_mem_rs_fu_ready &&
`else
  assign mem_rs_fu_ready_base = i_mem_rs_fu_ready &&
`endif
                                !sc_valid_issue_q &&
                                !mem_adapter_result_pending &&
                                !i_backend_recovery_hold &&
                                !dmmu_stall;

  // mem_rs_fu_ready_base includes registered SC completion, avoiding the live
  // SC tag comparison for timing.
  assign mem_rs_fu_ready = mem_rs_fu_ready_base;

  // Port 0's issue valid feeds the ALU shim and branch resolution. At a high
  // ready base port 0 issues from stage 2 when the ALU adapter is idle, the
  // staged packet is a non-writing conditional branch (not JALR), or a
  // non-JALR writer spills into a free ALU2 slot with port 1 idle. The
  // kept registered part leaves the ready base for the last gate. This equals
  // the INT RS's issue valid with the recovery hold applied.
  (* keep = "true" *) logic int_rs_issue_staged_ready;
  assign int_rs_issue_staged_ready = int_rs_issue_staged && (!alu_adapter_result_pending ||
      (!int_rs_issue_is_jalr &&
       (!int_rs_issue_writes_cdb_hint ||
        (!alu2_adapter_full && !int_rs_issue_2_staged))));

  always_comb begin
    int_rs_issue_w = int_rs_issue_raw;
    int_rs_issue_w.valid = int_rs_issue_ready_base && int_rs_issue_staged_ready;
    int_rs_issue_2_w = int_rs_issue_2_raw;
    if (i_backend_recovery_hold) int_rs_issue_2_w.valid = 1'b0;

    mul_rs_issue_w = mul_rs_issue_raw;
    if (i_backend_recovery_hold) mul_rs_issue_w.valid = 1'b0;

    mem_rs_issue_w = mem_rs_issue_raw;
    if (i_backend_recovery_hold) mem_rs_issue_w.valid = 1'b0;

    fp_rs_issue_w = fp_rs_issue_raw;
    if (i_backend_recovery_hold) fp_rs_issue_w.valid = 1'b0;
  end

`ifndef SYNTHESIS
  // Port 0's issue valid matches the INT RS's with the recovery hold.
  // Simulation samples settled values at the clock edge.
`ifdef FORMAL
  wire int_issue_reset_seen_q = 1'b1;
  always_comb begin
    if (int_issue_reset_seen_q && i_rst_n)
      p_int_issue_valid_matches_station :
      assert (int_rs_issue_w.valid == (int_rs_issue_raw.valid && !i_backend_recovery_hold));
  end
`else
  logic int_issue_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) int_issue_reset_seen_q <= 1'b1;
  always @(posedge i_clk) begin
    if (int_issue_reset_seen_q && i_rst_n)
      p_int_issue_valid_matches_station :
      assert (int_rs_issue_w.valid == (int_rs_issue_raw.valid && !i_backend_recovery_hold));
  end
`endif

`endif

  // ===========================================================================
  // Reorder Buffer Instance
  // ===========================================================================
  // SFENCE serialized-window level from the ROB; with csr_file's registered
  // translation-invalidate pulse it forms the DTLB/walker invalidate.
  logic rob_sfence_window;
  assign o_tlb_invalidate = rob_sfence_window || i_csr_translation_flush_req;

  // A JALR becomes done on its branch update, when port 0 presents it, but
  // its link still has to reach the CDB. While the ALU adapter holds that
  // link, the JALR must not retire: a full ROB would reallocate its tag, and
  // the late broadcast would complete the new entry. alu_result_held_q marks
  // the entry whose result the adapter holds, which the ROB treats as not
  // done at the head, and slot 2 does not retire head+1 while the adapter
  // holds its result. Other entries are not done while their result is held,
  // and JALR issues only on port 0, so only a JALR waits here.
  //
  // The adapter holds a result exactly when it presented it in the previous
  // cycle without a grant or a full flush (a partially flushed result is not
  // presented), so the mask is a register beside the adapter's pending bit.
  // Commit permission (i_commit_hold) arrives late from cpu_ooo; the mask
  // joins the per-entry done bits instead, before the head read. The mask's
  // next state, which reads the late CDB grant, stays on the D input: mapped
  // onto the flops' reset pin, it put the grant behind a slower pin. The tag
  // decode with the full flush forms first, and the adapter's valid and the
  // grant join last.
  (* keep = "true" *) logic [riscv_pkg::ReorderBufferDepth-1:0] alu_result_held_select;
  logic alu_result_ungranted;
  always_comb begin
    alu_result_held_select = '0;
    if (!speculative_flush_all) alu_result_held_select[alu_adapter_to_arbiter.tag] = 1'b1;
  end
  assign alu_result_ungranted = alu_adapter_to_arbiter.valid && !o_cdb_grant[riscv_pkg::FU_ALU];
  (* extract_reset = "no" *) logic [riscv_pkg::ReorderBufferDepth-1:0] alu_result_held_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) alu_result_held_q <= '0;
    else
      alu_result_held_q <= alu_result_held_select &
          {riscv_pkg::ReorderBufferDepth{alu_result_ungranted}};
  end
  logic rob_head_next_result_held;
  assign rob_head_next_result_held = alu_adapter_result_pending &&
      (alu_adapter_to_arbiter.tag == riscv_pkg::ReorderBufferTagWidth'(head_tag + 1'b1));

  // SFENCE.VMA operands reach the ROB when the MEM_RS issues the operation:
  // rs1 gives the page, rs2 the ASID, and the dispatch immediate says whether
  // each register is other than x0.
  riscv_pkg::tlb_flush_t rob_sfence_flush;
  logic sfence_cap_valid;
  assign sfence_cap_valid = o_mem_rs_issue.valid && (o_mem_rs_issue.op == riscv_pkg::SFENCE_VMA);
  logic [riscv_pkg::Sv39VpnBits+riscv_pkg::AsidBits+1:0] sfence_cap_data;
  assign sfence_cap_data = {
    o_mem_rs_issue.src2_value[riscv_pkg::AsidBits-1:0],
    o_mem_rs_issue.src1_value[12+:riscv_pkg::Sv39VpnBits],
    o_mem_rs_issue.imm[1:0]
  };
  always_comb begin
    o_tlb_flush = rob_sfence_flush;
    if (i_csr_tlb_flush_all_req) begin
      o_tlb_flush = '0;
      o_tlb_flush.en = 1'b1;
    end
  end

  // Translated and untranslated store-completion cofactors; the untranslated
  // one comes from coherent_store_pm_select. The ROB marks a permitted Zicbom
  // op done at issue. After retirement the SQ waits for any home write-back.
  // A failed write response raises the home's fatal error.
  (* keep = "true" *) logic store_complete_translated;
  logic store_complete_valid;
  assign store_complete_translated = store_issue_translated &&
      (!MEM_RESPONSE_ERRORS || dmmu_out_is_cmo ||
       (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(dmmu_out_addr)) ||
       ((dmmu_out_addr >= riscv_pkg::XLEN'(CACHED_BASE)) &&
        (dmmu_out_addr < riscv_pkg::XLEN'(CACHED_BASE) + riscv_pkg::XLEN'(CACHED_SIZE_BYTES))));
  assign store_complete_valid = i_translation_active ? store_complete_translated :
      store_complete_untranslated;
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
    assert (store_complete_valid == (store_issue_fire &&
        (!MEM_RESPONSE_ERRORS ||
         (i_translation_active ? dmmu_out_is_cmo : mem_rs_issue_is_cmo) ||
         (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(
             i_translation_active ? dmmu_out_addr : sq_effective_addr
         )) || (((i_translation_active ? dmmu_out_addr : sq_effective_addr) >=
                 riscv_pkg::XLEN'(CACHED_BASE)) &&
                ((i_translation_active ? dmmu_out_addr : sq_effective_addr) <
                 riscv_pkg::XLEN'(CACHED_BASE) + riscv_pkg::XLEN'(CACHED_SIZE_BYTES))))));
`else
  always @(posedge i_clk)
    assert (store_complete_valid == (store_issue_fire &&
        (!MEM_RESPONSE_ERRORS ||
         (i_translation_active ? dmmu_out_is_cmo : mem_rs_issue_is_cmo) ||
         (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(
             i_translation_active ? dmmu_out_addr : sq_effective_addr
         )) || (((i_translation_active ? dmmu_out_addr : sq_effective_addr) >=
                 riscv_pkg::XLEN'(CACHED_BASE)) &&
                ((i_translation_active ? dmmu_out_addr : sq_effective_addr) <
                 riscv_pkg::XLEN'(CACHED_BASE) + riscv_pkg::XLEN'(CACHED_SIZE_BYTES))))));
`endif
`endif

  reorder_buffer #(
      .HEAD_TAG_COPIES(HeadTagCopies),
      .BYPASS_TAG_COPIES(BYPASS_TAG_COPIES),
      .SharedLinkBank(ROB_SHARED_LINK_BANK),
      .VECTOR(VECTOR),
      .SfenceOperands(1'b1)
  ) u_rob (
      .i_clk  (i_clk),
      .i_rst_n(i_rst_n),

      // Allocation
      .i_alloc_req(i_alloc_req),
      .o_alloc_resp(o_alloc_resp),
      .i_alloc_req_2(i_alloc_req_2),
      .o_alloc_resp_2(o_alloc_resp_2),

      // CDB (from arbiter)
      .i_cdb_write(cdb_write_from_arbiter),
      .i_cdb_write_2(cdb_write_from_arbiter_2),
      .i_cdb_match_tag(cdb_rob_match_tag),
      .i_cdb_match_tag_2(cdb_rob_match_tag_2),
      .i_store_complete_valid(store_complete_valid),
      .i_store_complete_tag(store_complete_tag),

      // Branch
      .i_branch_update(i_branch_update),

      // Checkpoint recording
      .i_checkpoint_valid(i_rob_checkpoint_valid),
      .i_checkpoint_id   (i_rob_checkpoint_id),

      // Memory-order replay flags (DMA coherence port)
      .i_replay_set_mask(coh_replay_set_mask),

      // Commit output -> internal bus + registered observation
      .o_commit                             (),
      .o_commit_comb                        (commit_bus),
      .o_commit_valid_raw                   (commit_valid_raw),
      .o_commit_store_like_raw              (commit_store_like_raw),
      .o_commit_misprediction_raw           (o_commit_misprediction_raw),
      .o_commit_correct_branch_raw          (o_commit_correct_branch_raw),
      .o_commit_correct_branch_2_raw        (o_commit_correct_branch_2_raw),
      .o_head_commit_misprediction_candidate(o_head_commit_misprediction_candidate),

      // Slot 2 has matching registered and combinational commit outputs.
      .o_commit_2               (),
      .o_commit_comb_2          (commit_bus_2),
      .o_commit_2_valid_raw     (commit_2_valid_raw),
      .o_commit_2_store_like_raw(commit_2_store_like_raw),
      .i_widen_commit_ok        (i_widen_commit_ok && !rob_head_next_result_held),

      // External coordination
      // The serializer's drain also waits for retired vector memory accesses.
      .i_sq_committed_empty           (sq_committed_empty_rob && i_vmem_quiet),
      .i_fence_i_sync_done            (i_fence_i_sync_done),
      .o_fence_i_sync_req             (o_fence_i_sync_req),
      .o_sfence_window                (rob_sfence_window),
      .o_sfence_flush                 (rob_sfence_flush),
      .i_sfence_cap_valid             (sfence_cap_valid),
      .i_sfence_cap_tag               (o_mem_rs_issue.rob_tag),
      .i_sfence_cap_data              (sfence_cap_data),
      .o_csr_start                    (o_csr_start),
      .i_csr_done                     (i_csr_done),
      .o_trap_pending                 (o_trap_pending),
      .o_trap_pc                      (o_trap_pc),
      .o_head_is_wfi                  (o_head_is_wfi),
      .o_head_is_amo                  (o_head_is_amo),
      .o_head_mem_funct3              (o_head_mem_funct3),
      .o_head_mem_rs2                 (o_head_mem_rs2),
      .o_head_dest_reg                (o_head_dest_reg),
      .o_head_dest_rf                 (o_head_dest_rf),
      .o_head_dest_valid              (o_head_dest_valid),
      .o_head_mem_store               (o_head_mem_store),
      .o_head_mem_fp_store            (o_head_mem_fp_store),
      .o_head_mem_atomic              (o_head_mem_atomic),
      .o_head_fallthrough_pc          (o_head_fallthrough_pc),
      .o_head_bypass_int_we_early     (o_head_bypass_int_we_early),
      .o_head_bypass_fp_we_early      (o_head_bypass_fp_we_early),
      .o_head_next_bypass_int_we_early(o_head_next_bypass_int_we_early),
      .o_head_next_bypass_fp_we_early (o_head_next_bypass_fp_we_early),
      .o_head_dir_train_early         (o_head_dir_train_early),
      .o_head_branch_taken_early      (o_head_branch_taken_early),
      .o_head_next_dir_train_early    (o_head_next_dir_train_early),
      .o_head_next_branch_taken_early (o_head_next_branch_taken_early),
      .o_head_retired_next_pc         (o_head_retired_next_pc),
      .o_head_next_retired_next_pc    (o_head_next_retired_next_pc),
      .o_trap_cause                   (o_trap_cause),
      .o_trap_value                   (o_trap_value),
      .o_trap_insn                    (o_trap_insn),
      .o_rvy_head_csr_addr            (o_rvy_head_csr_addr),
      .o_rvy_head_value               (o_rvy_head_value),
      .i_trap_taken                   (i_trap_taken),
      .o_mret_start                   (o_mret_start),
      .o_mret_start_is_sret           (o_mret_start_is_sret),
      .o_mret_start_is_dret           (o_mret_start_is_dret),
      .i_mret_done                    (i_mret_done),
      .i_mepc                         (i_mepc),
      .i_sepc                         (i_sepc),
      .i_dpc                          (i_dpc),
      .i_interrupt_pending            (i_interrupt_pending),
      .i_priv                         (i_priv),
      .i_counter_blocked              (i_counter_blocked),
      .i_stimecmp_blocked             (i_stimecmp_blocked),
      .i_mireg_illegal,
      .i_stateen_blocked,
      .i_sireg_illegal,
      .i_stopei_illegal,
      .i_rvy_asr_denied,
      .i_rvy_tidc_blocked,
      .i_rvy_link_hi,
      .i_sret_illegal                 (i_sret_illegal),
      .i_sfence_illegal               (i_sfence_illegal),
      .i_wfi_illegal                  (i_wfi_illegal),
      .i_priv_is_u                    (i_priv_is_u),
      .i_debug_mode                   (i_debug_mode),
      .i_mcounteren                   (i_mcounteren),
      .i_mstatus_fs_off               (i_mstatus_fs_off),
      .i_mstatus_vs_off               (i_mstatus_vs_off),
      .i_frm                          (i_frm_csr),
      .i_commit_hold                  (i_commit_hold),
      .i_result_held                  (alu_result_held_q),

      // Flush
      .i_flush_en(i_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_flush_all(full_flush_all),
      .i_flush_after_head_commit(i_flush_after_head_commit),

      // Early misprediction recovery
      .i_early_recovery_en (i_early_recovery_en),
      .i_early_recovery_tag(i_early_recovery_tag),

      // Status
      .o_fence_i_flush                (o_fence_i_flush),
      .o_fence_class_flush_event      (o_fence_class_flush_event),
      .o_translation_csr_commit_shadow(o_translation_csr_commit_shadow),
      .o_full                         (o_rob_full),
      .o_full_for_2                   (o_rob_full_for_2),
      .o_empty                        (o_rob_empty),
      .o_vcfg_in_flight               (o_vcfg_in_flight),
      .o_count                        (o_rob_count),
      .o_head_tag                     (head_tags),
      .o_head_valid                   (o_head_valid),
      .o_head_done                    (o_head_done),
      .o_entry_valid                  (rob_entry_valid),
      .o_entry_done                   (rob_entry_done),
      .o_perf_events                  (rob_perf_events),

      // Dispatch bypass value read
      .i_bypass_tag_1  (i_bypass_tag_1),
      .o_bypass_value_1(bypass_value_1),
      .i_bypass_tag_2  (i_bypass_tag_2),
      .o_bypass_value_2(bypass_value_2),
      .i_bypass_tag_3  (i_bypass_tag_3),
      .o_bypass_value_3(bypass_value_3),
      .i_bypass_tag_4  (i_bypass_tag_4),
      .o_bypass_value_4(bypass_value_4),
      .i_bypass_tag_5  (i_bypass_tag_5),
      .o_bypass_value_5(bypass_value_5),
      .i_bypass_tag_6  (i_bypass_tag_6),
      .o_bypass_value_6(bypass_value_6)
  );

  assign o_bypass_value_1 = bypass_value_1;
  assign o_bypass_value_2 = bypass_value_2;
  assign o_bypass_value_3 = bypass_value_3;
  assign o_bypass_value_4 = bypass_value_4;
  assign o_bypass_value_5 = bypass_value_5;
  assign o_bypass_value_6 = bypass_value_6;

  // ===========================================================================
  // Register Alias Table Instance
  // ===========================================================================
  register_alias_table u_rat (
      .i_clk  (i_clk),
      .i_rst_n(i_rst_n),

      // Source lookups - slot 1
      .i_int_src1_addr(i_int_src1_addr),
      .i_int_src2_addr(i_int_src2_addr),
      .o_int_src1     (o_int_src1),
      .o_int_src2     (o_int_src2),
      .i_fp_src1_addr (i_fp_src1_addr),
      .i_fp_src2_addr (i_fp_src2_addr),
      .i_fp_src3_addr (i_fp_src3_addr),
      .o_fp_src1      (o_fp_src1),
      .o_fp_src2      (o_fp_src2),
      .o_fp_src3      (o_fp_src3),

      // Source lookups - slot 2 (2-wide dispatch)
      .i_int_src1_addr_2(i_int_src1_addr_2),
      .i_int_src2_addr_2(i_int_src2_addr_2),
      .o_int_src1_2     (o_int_src1_2),
      .o_int_src2_2     (o_int_src2_2),
      .i_fp_src1_addr_2 (i_fp_src1_addr_2),
      .i_fp_src2_addr_2 (i_fp_src2_addr_2),
      .i_fp_src3_addr_2 (i_fp_src3_addr_2),
      .o_fp_src1_2      (o_fp_src1_2),
      .o_fp_src2_2      (o_fp_src2_2),
      .o_fp_src3_2      (o_fp_src3_2),

      // Regfile data - slot 1
      .i_int_regfile_data1(i_int_regfile_data1),
      .i_int_regfile_data2(i_int_regfile_data2),
      .i_fp_regfile_data1 (i_fp_regfile_data1),
      .i_fp_regfile_data2 (i_fp_regfile_data2),
      .i_fp_regfile_data3 (i_fp_regfile_data3),

      // Regfile data - slot 2 (2-wide dispatch)
      .i_int_regfile_data1_2(i_int_regfile_data1_2),
      .i_int_regfile_data2_2(i_int_regfile_data2_2),
      .i_fp_regfile_data1_2 (i_fp_regfile_data1_2),
      .i_fp_regfile_data2_2 (i_fp_regfile_data2_2),
      .i_fp_regfile_data3_2 (i_fp_regfile_data3_2),

      // Rename - slot 1
      .i_alloc_valid   (i_rat_alloc_valid),
      .i_alloc_dest_rf (i_rat_alloc_dest_rf),
      .i_alloc_dest_reg(i_rat_alloc_dest_reg),
      .i_alloc_rob_tag (i_rat_alloc_rob_tag),

      // Rename - slot 2 (2-wide dispatch)
      .i_alloc_valid_2   (i_rat_alloc_valid_2),
      .i_alloc_dest_rf_2 (i_rat_alloc_dest_rf_2),
      .i_alloc_dest_reg_2(i_rat_alloc_dest_reg_2),
      .i_alloc_rob_tag_2 (i_rat_alloc_rob_tag_2),

      // Registered RAT commit clear, delayed one cycle for timing.
      .i_commit_valid     (commit_bus_q_valid),
      .i_commit_dest_valid(commit_q_dest_valid),
      .i_commit_dest_rf   (commit_q_dest_rf),
      .i_commit_dest_reg  (commit_q_dest_reg),
      .i_commit_tag       (commit_q_tag),

      // Widen-commit slot 2 retire, same pipelined pattern.
      .i_commit_valid_2     (commit_bus_2_q_valid),
      .i_commit_dest_valid_2(commit_q_2_dest_valid),
      .i_commit_dest_rf_2   (commit_q_2_dest_rf),
      .i_commit_dest_reg_2  (commit_q_2_dest_reg),
      .i_commit_tag_2       (commit_q_2_tag),

      // Checkpoint save
      .i_checkpoint_save           (i_checkpoint_save),
      .i_checkpoint_id             (i_checkpoint_id),
      .i_checkpoint_branch_tag     (i_checkpoint_branch_tag),
      .i_ras_tos                   (i_ras_tos),
      .i_ras_valid_count           (i_ras_valid_count),
      .i_ras_top                   (i_ras_top),
      .i_checkpoint_save_for_slot2 (i_checkpoint_save_for_slot2),
      .i_alloc_fire                (i_alloc_fire),
      .i_alloc_has_dest            (i_alloc_has_dest),
      .i_alloc_has_dest_2          (i_alloc_has_dest_2),
      .i_checkpoint_slot2_candidate(i_checkpoint_slot2_candidate),

      // Checkpoint restore
      .i_checkpoint_restore            (i_checkpoint_restore),
      .i_checkpoint_restore_id         (i_checkpoint_restore_id),
      .i_checkpoint_restore_reclaim_all(i_checkpoint_restore_reclaim_all),
      .i_checkpoint_flush_free_mask    (i_checkpoint_flush_free_mask),
      .o_ras_tos                       (o_ras_tos),
      .o_ras_valid_count               (o_ras_valid_count),
      .o_ras_top                       (o_ras_top),

      // Checkpoint free
      .i_checkpoint_free   (i_checkpoint_free),
      .i_checkpoint_free_id(i_checkpoint_free_id),
      .i_checkpoint_free_2   (i_checkpoint_free_2),
      .i_checkpoint_free_id_2(i_checkpoint_free_id_2),

      // ROB entry valid (stale rename detection)
      .i_rob_entry_valid(rob_entry_valid),
      .i_rob_entry_epoch(i_rob_entry_epoch),
      .i_rob_head_tag   (head_tag),

      // Flush
      .i_flush_all(full_flush_all),

      // Checkpoint availability
      .o_checkpoint_available(o_checkpoint_available),
      .o_checkpoint_alloc_id (o_checkpoint_alloc_id)
  );

  // ===========================================================================
  // Reservation Station Instances
  // ===========================================================================

  // ---------------------------------------------------------------------------
  // INT_RS (INT_RS_DEPTH entries, default 16): Integer ALU ops, branches, CSR
  // ---------------------------------------------------------------------------
  // INT_RS dispatch with routed valid
  riscv_pkg::rs_dispatch_t int_rs_dispatch;
  riscv_pkg::rs_dispatch_t int_rs_dispatch_2;
  riscv_pkg::cdb_broadcast_t int_rs_wakeup_0, int_rs_wakeup_1;
  riscv_pkg::cdb_broadcast_t int_rs_cdb_0, int_rs_cdb_1;
  riscv_pkg::cdb_broadcast_t int_rs_issue_registered_0, int_rs_issue_registered_1;
  riscv_pkg::cdb_broadcast_t int_issue_wakeup_0, int_issue_wakeup_1;
  logic int_rs_early_load_injected;
  assign int_rs_cdb_0 = EARLY_LOAD_WAKEUP ? int_rs_wakeup_0 : cdb_bus_int_rs_qualified;
  // Lane 1 after the early-load merge and, when lane 1 is idle and no load is
  // staged, any completing multiply (gen_cl_wakeup below).
  localparam bit ClWakeup = CL_PRODUCT_WAKEUP && EARLY_LOAD_WAKEUP;
  riscv_pkg::cdb_broadcast_t int_rs_lane_1;
  assign int_rs_cdb_1 = EARLY_LOAD_WAKEUP ? int_rs_lane_1 : cdb_bus_2_int_rs_qualified;
  // CDB valid/tag copies for INT_RS issue compares, for fanout. They sample
  // the same edge as the INT-local packets; values are not duplicated. Each
  // tag register already holds its lane's tag after the early-load merge, so
  // the compares start at a flop. A lane's tag is meaningful while it is valid.
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic                                        int_rs_issue_cdb_valid;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] int_rs_issue_cdb_tag;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic                                        int_rs_issue_cdb_2_valid;
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] int_rs_issue_cdb_2_tag;
  // INT_RS head-tag scan splits head_wait_int into operand wait, ready but
  // not issued, stage2, and post-RS cycles.
  logic                                        int_rs_head_in_rs;
  logic                                        int_rs_head_rs_ready;
  logic                                        int_rs_head_in_stage2;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      int_rs_issue_cdb_valid   <= 1'b0;
      int_rs_issue_cdb_2_valid <= 1'b0;
    end else begin
      int_rs_issue_cdb_valid   <= cdb_bus_comb.valid;
      int_rs_issue_cdb_2_valid <= cdb_bus_2_comb.valid;
    end
  end
  // mem_wakeup_merge's lane choice, one edge early: lane 0 takes the load when
  // the registered lane 0 will be idle, and lane 1 when only lane 0 will be
  // busy. The load's tag is the LQ's fired tag when its CDB stage takes a
  // result and its staged tag otherwise. The take, the lanes' valids and their
  // tags all arrive late, so each tag bit is one gate of all of them.
  logic lane0_takes_load, lane1_takes_load;
  assign lane0_takes_load = EARLY_LOAD_WAKEUP && !cdb_bus_comb.valid;
  assign lane1_takes_load = EARLY_LOAD_WAKEUP && cdb_bus_comb.valid && !cdb_bus_2_comb.valid;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] issue_cdb_tag_next, issue_cdb_2_tag_next;
  for (genvar b = 0; b < riscv_pkg::ReorderBufferTagWidth; b++) begin : gen_issue_cdb_tag_bit
    if (EARLY_LOAD_WAKEUP) begin : gen_load_merge
      issue_lane_tag_bit #(
          .LANE1(1'b0)
      ) u_lane0 (
          .i_take(lq_fu_complete_tag_fire),
          .i_fired(lq_fu_complete_tag_fired[b]),
          .i_held(lq_fu_complete.tag[b]),
          .i_cdb_valid(cdb_bus_comb.valid),
          .i_cdb_2_valid(1'b0),
          .i_lane_tag(cdb_bus_comb.tag[b]),
          .o_tag(issue_cdb_tag_next[b])
      );
      if (ClWakeup) begin : gen_product_lane1
        // An idle lane 1 always takes the load's next tag, as lane 0 does.
        // With no load staged that tag's held input is free, so it carries the
        // tag of the multiply completing next cycle: the CDB grant and the
        // load's take still reach the register through one gate.
        issue_lane_tag_bit #(
            .LANE1(1'b0)
        ) u_lane1 (
            .i_take(lq_fu_complete_tag_fire),
            .i_fired(lq_fu_complete_tag_fired[b]),
            .i_held(lq_fu_complete_staged ? lq_fu_complete.tag[b] : mul_shim_next_tag[b]),
            .i_cdb_valid(cdb_bus_2_comb.valid),
            .i_cdb_2_valid(1'b0),
            .i_lane_tag(cdb_bus_2_comb.tag[b]),
            .o_tag(issue_cdb_2_tag_next[b])
        );
      end else begin : gen_load_lane1
        issue_lane_tag_bit #(
            .LANE1(1'b1)
        ) u_lane1 (
            .i_take(lq_fu_complete_tag_fire),
            .i_fired(lq_fu_complete_tag_fired[b]),
            .i_held(lq_fu_complete.tag[b]),
            .i_cdb_valid(cdb_bus_comb.valid),
            .i_cdb_2_valid(cdb_bus_2_comb.valid),
            .i_lane_tag(cdb_bus_2_comb.tag[b]),
            .o_tag(issue_cdb_2_tag_next[b])
        );
      end
    end else begin : gen_cdb_only
      assign issue_cdb_tag_next[b]   = cdb_bus_comb.tag[b];
      assign issue_cdb_2_tag_next[b] = cdb_bus_2_comb.tag[b];
    end
  end
  always_ff @(posedge i_clk) begin
    int_rs_issue_cdb_tag   <= issue_cdb_tag_next;
    int_rs_issue_cdb_2_tag <= issue_cdb_2_tag_next;
  end
  // Per-bank register copies of the issue tags for INT_RS's entry compares:
  // the same D as the tags above, one copy per quarter of the entries. Keep
  // and equivalent_register_removal hold them apart; without dont_touch,
  // max_fanout may replicate each further. The single tags keep their other
  // readers (the registered issue packets and checks).
  localparam int unsigned IntRsTagBanks = (INT_RS_DEPTH >= 4) ? 4 : INT_RS_DEPTH;
  // Earlier integer operands can reorder memory issues around FP stores.
  // Use CDB wakeup when FP work or results overlap at least two resident
  // memory operations. The registered station count excludes stage 2.
  // MEM_RS_FP_STORE_SCOPE also requires one of them to be an FP store.
  // Early lane exports stay live; only their admission changes. Reopen
  // after 16 consecutive cycles without this overlap, or after 4 with
  // MEM_RS_FP_COOLDOWN_SHORT: one full count of the quiet counter.
  localparam int unsigned B2bQuietBits = MEM_RS_FP_COOLDOWN_SHORT ? 2 : 4;
  (* max_fanout = 32 *) logic int_b2b_allow_q;
  logic [B2bQuietBits-1:0] b2b_quiet_count_q;
  // A staged packet remains outstanding even when backpressure suppresses
  // the issue pulse. Use the station's registered valid directly.
  logic fp_rs_issue_staged;
  logic mem_rs_has_fp_store;
  wire fp_all_idle = o_fp_rs_empty && !fp_rs_issue_staged &&
      !fp_busy && !fp_pipe_active &&
      !fp_adapter_result_pending && !fp_pipe_adapter_result_pending;
  wire fp_mem_contention = !fp_all_idle && (o_mem_rs_count >= 2) &&
      (!MEM_RS_FP_STORE_SCOPE || mem_rs_has_fp_store);
  wire int_b2b_allow_next = !fp_mem_contention && (&b2b_quiet_count_q);
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      b2b_quiet_count_q <= '1;
      int_b2b_allow_q <= 1'b1;
    end else begin
      if (fp_mem_contention) b2b_quiet_count_q <= '0;
      else if (!(&b2b_quiet_count_q)) b2b_quiet_count_q <= b2b_quiet_count_q + 1'b1;
      int_b2b_allow_q <= int_b2b_allow_next;
    end
  end
  // INT_RS's register copies of its back-to-back lanes: copy MemB2bCopy for
  // MEM_RS and MulB2bCopy for MUL_RS.
  localparam bit MemB2b = INT_B2B_WAKEUP && MEM_B2B_WAKEUP;
  localparam bit MulB2b = INT_B2B_WAKEUP && MUL_B2B_WAKEUP;
  localparam int unsigned IntB2bExports = (MemB2b ? 1 : 0) + (MulB2b ? 1 : 0);
  localparam int unsigned IntB2bExportsWidth = (IntB2bExports > 0) ? IntB2bExports : 1;
  localparam int unsigned MemB2bCopy = 0;
  localparam int unsigned MulB2bCopy = (MemB2b && MulB2b) ? 1 : 0;
  logic [IntB2bExportsWidth-1:0][1:0] int_b2b_lane_valid, int_b2b_lane_admitted;
  logic [IntB2bExportsWidth-1:0][1:0][riscv_pkg::ReorderBufferTagWidth-1:0] int_b2b_lane_tag;
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 24 *)
  logic [IntRsTagBanks-1:0][riscv_pkg::ReorderBufferTagWidth-1:0] int_rs_issue_cdb_tag_bank;
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 24 *)
  logic [IntRsTagBanks-1:0][riscv_pkg::ReorderBufferTagWidth-1:0] int_rs_issue_cdb_2_tag_bank;
  always_ff @(posedge i_clk) begin
    for (int bank = 0; bank < int'(IntRsTagBanks); bank++) begin
      int_rs_issue_cdb_tag_bank[bank]   <= issue_cdb_tag_next;
      int_rs_issue_cdb_2_tag_bank[bank] <= issue_cdb_2_tag_next;
    end
  end
`ifdef FORMAL
  // Neither the copies nor the tags reset, so only the initial state is
  // assumed equal. Both load the same D on every edge; every later cycle
  // asserts the equality.
  always_comb
    for (int bank = 0; bank < int'(IntRsTagBanks); bank++) begin
      if ($initstate) begin
        assume (int_rs_issue_cdb_tag_bank[bank] == int_rs_issue_cdb_tag);
        assume (int_rs_issue_cdb_2_tag_bank[bank] == int_rs_issue_cdb_2_tag);
      end else begin
        assert (int_rs_issue_cdb_tag_bank[bank] == int_rs_issue_cdb_tag);
        assert (int_rs_issue_cdb_2_tag_bank[bank] == int_rs_issue_cdb_2_tag);
      end
    end
`endif
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
    if (i_rst_n && sc_check_armed) begin
`else
  always @(posedge i_clk)
    if (i_rst_n && sc_check_armed) begin
`endif
      p_issue_cdb_tag_next_exact :
      assert (issue_cdb_tag_next ==
              (lane0_takes_load ? lq_fu_complete_tag_next : cdb_bus_comb.tag));
      p_issue_cdb_2_tag_next_exact :
      assert (issue_cdb_2_tag_next == ((ClWakeup && !cdb_bus_2_comb.valid) ?
              ((lq_fu_complete_tag_fire || lq_fu_complete_staged) ?
               lq_fu_complete_tag_next : mul_shim_next_tag) :
              (lane1_takes_load ? lq_fu_complete_tag_next : cdb_bus_2_comb.tag)));
    end
`endif

`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (i_rst_n && sc_check_armed) begin
      for (int c = 0; c < int'(IntB2bExportsWidth); c++) begin
        assert (int_b2b_lane_admitted[c] ==
            (int_b2b_lane_valid[c] & {2{int_b2b_allow_q}}));
      end
      p_int_rs_issue_cdb_lane0_anchor_phase_identity :
      assert (
        int_rs_issue_cdb_valid == cdb_bus_int_rs_valid &&
        (!int_rs_issue_cdb_valid || int_rs_issue_cdb_tag == cdb_bus_int_rs_tag)
      );
      p_int_rs_issue_cdb_lane1_anchor_phase_identity :
      assert (
        int_rs_issue_cdb_2_valid == cdb_bus_2_int_rs_valid &&
        (!int_rs_issue_cdb_2_valid || int_rs_issue_cdb_2_tag == cdb_bus_2_int_rs_tag)
      );
    end
  end
`endif

  always_comb begin
    int_rs_dispatch         = SPLIT_RS_DISPATCH ? i_int_rs_dispatch : i_rs_dispatch;
    int_rs_dispatch.valid   = int_rs_dispatch_valid;

    // Slot-2 only carries a meaningful packet in SPLIT mode; the single-slot
    // i_rs_dispatch port hard-zeros slot-2 otherwise.
    int_rs_dispatch_2       = SPLIT_RS_DISPATCH ? i_int_rs_dispatch_2 : '0;
    int_rs_dispatch_2.valid = int_rs_dispatch_valid_2;
  end

  reservation_station #(
      .PREPARE_ISSUE_CONTROLS(1'b1),
      .DEPTH(INT_RS_DEPTH),
      .HAS_SRC3(1'b0),
      .DISPATCH_REPAIR_BYPASS(1'b0),
      // Disable issue-time repair for timing. A source completed through repair
      // waits one extra cycle for registered rs_src_ready before issue.
      .ISSUE_REPAIR_BYPASS(1'b0),
      // The ROB repair response follows allocation by one cycle. Save the local
      // entry index and update its source directly.
      .ALLOC_INDEXED_REPAIR(1'b1),
      .TRACK_INT_WRITEBACK_HINT(1'b1),
      // Speculative data writes use i_intent_1 for timing; rs_valid gates visibility.
      .SPECULATIVE_DATA_WRITES(1'b1),
      // Prefill free entries for timing, selecting slot-2 payload only at
      // alloc_idx_2. rs_valid alone makes an entry visible.
      .BROADCAST_FREE_SOURCE_VALUES(1'b1),
      // Separate issue-time CDB tag matches from resident-value writes for timing.
      // Shadow tags may differ in unused entries but must match in every valid entry.
      .ISSUE2_WINDOW(INT_RS_DEPTH),
      .AGE_BRANCH_SCHED(1'b1),
      .ISSUE_CDB_TAG_SHADOW(1'b1),
      .ISSUE_CDB_META_ANCHORS(1'b1),
      .ISSUE_CDB_TAG_BANKS(IntRsTagBanks),
      .DISPATCH_CDB_2_VIEW(ClWakeup),
      .CAPTURE_PRIMARY_EFFECTIVE_OPERANDS(1'b1),
      .BRANCH_PREDICATE_TAG_ANCHOR(1'b1),
      // Dispatch checks full for slot 1 and full_for_2 when both slots target
      // INT_RS. Trust those checks when accepting per-RS valid bits.
      .TRUST_DISPATCH_VALID(1'b1),
      .DUAL_ISSUE(1'b1),
      // Wake consumers from both ALU stage-2 packets and capture the ALU
      // results, so a dependent operation issues in the next cycle. Export
      // the lanes to MEM_RS and MUL_RS.
      .B2B_WAKEUP(INT_B2B_WAKEUP),
      .B2B_PORT1(INT_B2B_WAKEUP),
      .B2B_REGISTER_ADMISSION(1'b1),
      .B2B_LANE_EXPORTS(IntB2bExports),
      // Keep the branch PC, link address, and predicted target in a ROB-tag-indexed
      // side RAM, read with port 0's stage2 tag, to reduce resident payload width.
      .TAG_INDEXED_BRANCH_PAYLOAD(1'b1),
      // tomasulo_wrapper.sby reads reservation_station.sv with -formal. Disable
      // its standalone environment assumptions: this wrapper includes the ROB
      // and routing logic. Dispatch is outside this boundary; the "RS dispatch
      // tag coordination" assumptions below model its tag handling.
      .FORMAL_STANDALONE_ENV(1'b0)
  ) u_int_rs (
      .i_clk  (i_clk),
      .i_rst_n(i_rst_n),
      .i_b2b_allow(int_b2b_allow_q),
      .i_b2b_allow_next(int_b2b_allow_next),

      // Dispatch
      .i_dispatch  (int_rs_dispatch),
      .i_dispatch_2(int_rs_dispatch_2),
      .i_intent_1  (int_rs_intent_1),
      .o_full      (int_rs_full_w),
      .o_full_for_2(int_rs_full_for_2_w),

      // Registered completions and the staged load result.
      .i_cdb(int_rs_cdb_0),
      .i_cdb_2(int_rs_cdb_1),
      .i_dispatch_cdb_2_valid(int_rs_wakeup_1.valid),
      .i_dispatch_cdb_2_tag(int_rs_wakeup_1.tag),
      .i_issue_cdb_valid(EARLY_LOAD_WAKEUP ? int_issue_wakeup_0.valid : int_rs_issue_cdb_valid),
      .i_issue_cdb_tag(int_rs_issue_cdb_tag),
      .i_issue_cdb_tag_bank(int_rs_issue_cdb_tag_bank),
      .i_issue_cdb_2_tag_bank(int_rs_issue_cdb_2_tag_bank),
      .i_issue_cdb_2_valid(EARLY_LOAD_WAKEUP ? int_issue_wakeup_1.valid : int_rs_issue_cdb_2_valid),
      .i_issue_cdb_2_tag(int_rs_issue_cdb_2_tag),
      .i_repair_valid_1(int_done_repair_valid_1),
      .i_repair_tag_1(i_station_bypass_tag[riscv_pkg::RepairCopyInt][0]),
      .i_repair_value_1(bypass_value_1),
      .i_repair_valid_2(int_done_repair_valid_2),
      .i_repair_tag_2(i_station_bypass_tag[riscv_pkg::RepairCopyInt][1]),
      .i_repair_value_2(bypass_value_2),
      .i_repair_valid_3(int_done_repair_valid_3),
      .i_repair_tag_3(i_station_bypass_tag[riscv_pkg::RepairCopyInt][2]),
      .i_repair_value_3(bypass_value_3),
      .i_repair_valid_4(int_done_repair_valid_4),
      .i_repair_tag_4(i_station_bypass_tag[riscv_pkg::RepairCopyInt][3]),
      .i_repair_value_4(bypass_value_4),
      .i_repair_valid_5(int_done_repair_valid_5),
      .i_repair_tag_5(i_station_bypass_tag[riscv_pkg::RepairCopyInt][4]),
      .i_repair_value_5(bypass_value_5),
      .i_repair_valid_6(int_done_repair_valid_6),
      .i_repair_tag_6(i_station_bypass_tag[riscv_pkg::RepairCopyInt][5]),
      .i_repair_value_6(bypass_value_6),

      // Issue (to internal wire for ALU shim)
      .o_issue(int_rs_issue_raw),
      .i_fu_ready(int_rs_fu_ready),
      .i_divider_busy(1'b0),
      // Each ALU's result for the packet its port presents.
      .i_b2b_value(alu_shim_out.value),
      .i_b2b_value_2(alu2_shim_out.value),
      .o_b2b_lane_valid(int_b2b_lane_valid),
      .o_b2b_lane_admitted(int_b2b_lane_admitted),
      .o_b2b_lane_tag(int_b2b_lane_tag),
      .o_issue_writes_cdb_hint(int_rs_issue_writes_cdb_hint),
      .o_branch_predicate_tag(int_rs_branch_predicate_tag),
      .o_issue_is_jalr(int_rs_issue_is_jalr),
      .o_issue_staged(int_rs_issue_staged),
      .o_issue_2(int_rs_issue_2_raw),
      .i_fu_ready_2(int_rs_fu_ready_2),
      .o_issue_2_staged(int_rs_issue_2_staged),
      .o_issue_writes_cdb_hint_2(int_rs_issue_writes_cdb_hint_2),
`ifdef FROST_RVY
      .o_issue_shift_amount(int_rs_issue_shift_amount),
      .o_mem_bounds_pending(),
`endif
      .o_issue_shift_amount_2(int_rs_issue_shift_amount_2),
      .o_next_issue_valid(),
      .o_next_issue_is_sc(),  // unused: no SC ops in INT_RS
      .o_next_issue_needs_lq(),
      .o_pre_issue_rob_tag(),
      .o_pre_issue_rob_tags(),
      .o_pre_issue_sel(),
      .o_pre_issue_ready(),
      .o_pre_issue_entry_tags(),
      .i_pre_issue_raw_valid('0),
      .i_pre_issue_raw_tags('0),
      .o_pre_issue_needs_lq(),

      // Flush (shared with ROB)
      .i_flush_en    (speculative_flush_en),
      .i_flush_tag   (i_flush_tag),
      .i_rob_head_tag(head_tag),
      .i_flush_all   (speculative_flush_all),

      // Status
      .o_empty(o_rs_empty),
      .o_count(o_rs_count),
      .o_has_fp_store(),

      // Head-wait diagnostic (only the INT_RS drives real counters)
      .i_head_query_tag           (head_tag),
      .o_head_query_in_rs         (int_rs_head_in_rs),
      .o_head_query_rs_ready      (int_rs_head_rs_ready),
      .o_head_query_in_stage2     (int_rs_head_in_stage2),
      .o_perf_two_ready_one_issued()
  );

  // INT_RS port-0 issue, for branch resolution in cpu_ooo and for test benches
  assign o_rs_issue                      = int_rs_issue_w;
  assign o_rs_issue_branch_predicate_tag = int_rs_branch_predicate_tag;

  // ---------------------------------------------------------------------------
  // MUL_RS (depth 4): Integer multiply/divide
  // ---------------------------------------------------------------------------
  riscv_pkg::rs_dispatch_t mul_rs_dispatch;
  riscv_pkg::rs_dispatch_t mul_rs_dispatch_2;
  riscv_pkg::cdb_broadcast_t mul_rs_wakeup_0, mul_rs_wakeup_1;
  riscv_pkg::cdb_broadcast_t mul_rs_cdb_0, mul_rs_cdb_1;
  logic mul_rs_early_load_injected;
  assign mul_rs_cdb_0 = EARLY_LOAD_WAKEUP ? mul_rs_wakeup_0 : cdb_bus_mul_qualified;
  assign mul_rs_cdb_1 = EARLY_LOAD_WAKEUP ? mul_rs_wakeup_1 : cdb_bus_2_mul_qualified;

  // Per-station flopped issue tags for MUL_RS issue compares: lane 0 takes the
  // staged load when lane 0 is idle, lane 1 when only lane 0 is busy (MUL_RS
  // does not take early multiply wakeup, so lane 1 uses LANE1=1).
  (* keep = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] mul_rs_issue_cdb_tag;
  (* keep = "true", equivalent_register_removal = "no" *)
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] mul_rs_issue_cdb_2_tag;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] mul_issue_cdb_tag_next, mul_issue_cdb_2_tag_next;
  for (genvar b = 0; b < riscv_pkg::ReorderBufferTagWidth; b++) begin : gen_mul_issue_cdb_tag_bit
    if (EARLY_LOAD_WAKEUP) begin : gen_load_merge
      issue_lane_tag_bit #(
          .LANE1(1'b0)
      ) u_lane0 (
          .i_take(lq_fu_complete_tag_fire),
          .i_fired(lq_fu_complete_tag_fired[b]),
          .i_held(lq_fu_complete.tag[b]),
          .i_cdb_valid(cdb_bus_comb.valid),
          .i_cdb_2_valid(1'b0),
          .i_lane_tag(cdb_bus_comb.tag[b]),
          .o_tag(mul_issue_cdb_tag_next[b])
      );
      issue_lane_tag_bit #(
          .LANE1(1'b1)
      ) u_lane1 (
          .i_take(lq_fu_complete_tag_fire),
          .i_fired(lq_fu_complete_tag_fired[b]),
          .i_held(lq_fu_complete.tag[b]),
          .i_cdb_valid(cdb_bus_comb.valid),
          .i_cdb_2_valid(cdb_bus_2_comb.valid),
          .i_lane_tag(cdb_bus_2_comb.tag[b]),
          .o_tag(mul_issue_cdb_2_tag_next[b])
      );
    end else begin : gen_cdb_only
      assign mul_issue_cdb_tag_next[b]   = cdb_bus_comb.tag[b];
      assign mul_issue_cdb_2_tag_next[b] = cdb_bus_2_comb.tag[b];
    end
  end
  always_ff @(posedge i_clk) begin
    mul_rs_issue_cdb_tag   <= mul_issue_cdb_tag_next;
    mul_rs_issue_cdb_2_tag <= mul_issue_cdb_2_tag_next;
  end

  always_comb begin
    mul_rs_dispatch         = SPLIT_RS_DISPATCH ? i_mul_rs_dispatch : i_rs_dispatch;
    mul_rs_dispatch.valid   = mul_rs_dispatch_valid;

    mul_rs_dispatch_2       = SPLIT_RS_DISPATCH ? i_mul_rs_dispatch_2 : '0;
    mul_rs_dispatch_2.valid = mul_rs_dispatch_valid_2;
  end

  reservation_station #(
      .DEPTH(riscv_pkg::MulRsDepth),
      .PREPARE_ISSUE_CONTROLS(1'b1),
      // Resolve the capability-width CDB mux before the issue register,
      // keeping its select off the word multiplier and vector length.
      .CAPTURE_PRIMARY_EFFECTIVE_OPERANDS(riscv_pkg::RVY),
      .ISSUE_CDB_META_ANCHORS(1'b1),
      // Dispatch checks capacity for both slots before asserting valid.
      .TRUST_DISPATCH_VALID(1'b1),
      .HAS_SRC3(1'b0),
      // Repair already-done operands through the indexed response one cycle
      // after allocation, for timing.
      .DISPATCH_REPAIR_BYPASS(1'b0),
      // Register repair before issue, as in INT_RS and MEM_RS.
      .ISSUE_REPAIR_BYPASS(1'b0),
      .ALLOC_INDEXED_REPAIR(1'b1),
      // Use the integrated formal environment, as in u_int_rs.
      .FORMAL_STANDALONE_ENV(1'b0),
      .SPECULATIVE_DATA_WRITES(1'b1),
      // The divider takes one divide at a time: divides wait in the station
      // while it is busy, and multiplies issue past them.
      .DIVIDE_ISSUE_GATE(1'b1),
      // Wake from INT_RS's stage-2 registers and capture the ALU results.
      .B2B_WAKEUP(MulB2b),
      .B2B_REGISTER_ADMISSION(1'b1),
      .B2B_EXTERNAL_LANES(1'b1)
  ) u_mul_rs (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_b2b_allow(int_b2b_allow_q),
      .i_dispatch(mul_rs_dispatch),
      .i_dispatch_2(mul_rs_dispatch_2),
      .i_intent_1(mul_rs_intent_1),
      .o_full(mul_rs_full_w),
      .o_full_for_2(mul_rs_full_for_2_w),
      .i_cdb(mul_rs_cdb_0),
      .i_cdb_2(mul_rs_cdb_1),
      .i_issue_cdb_valid(mul_rs_cdb_0.valid),
      .i_issue_cdb_tag(mul_rs_issue_cdb_tag),
      .i_issue_cdb_2_valid(mul_rs_cdb_1.valid),
      .i_issue_cdb_2_tag(mul_rs_issue_cdb_2_tag),
      .i_repair_valid_1(mul_done_repair_valid[0]),
      .i_repair_tag_1(i_station_bypass_tag[riscv_pkg::RepairCopyMul][0]),
      .i_repair_value_1(bypass_value_1),
      .i_repair_valid_2(mul_done_repair_valid[1]),
      .i_repair_tag_2(i_station_bypass_tag[riscv_pkg::RepairCopyMul][1]),
      .i_repair_value_2(bypass_value_2),
      .i_repair_valid_3(mul_done_repair_valid[2]),
      .i_repair_tag_3(i_station_bypass_tag[riscv_pkg::RepairCopyMul][2]),
      .i_repair_value_3(bypass_value_3),
      .i_repair_valid_4(mul_done_repair_valid[3]),
      .i_repair_tag_4(i_station_bypass_tag[riscv_pkg::RepairCopyMul][3]),
      .i_repair_value_4(bypass_value_4),
      .i_repair_valid_5(mul_done_repair_valid[4]),
      .i_repair_tag_5(i_station_bypass_tag[riscv_pkg::RepairCopyMul][4]),
      .i_repair_value_5(bypass_value_5),
      .i_repair_valid_6(mul_done_repair_valid[5]),
      .i_repair_tag_6(i_station_bypass_tag[riscv_pkg::RepairCopyMul][5]),
      .i_repair_value_6(bypass_value_6),
      .o_issue(mul_rs_issue_raw),
      .i_fu_ready(mul_rs_fu_ready),
      .i_divider_busy(div_busy),
      .i_b2b_value(alu_shim_out.value),
      .i_b2b_value_2(alu2_shim_out.value),
      .i_b2b_lane_valid(MulB2b ? int_b2b_lane_valid[MulB2bCopy] : 2'b00),
      .i_b2b_lane_admitted(MulB2b ? int_b2b_lane_admitted[MulB2bCopy] : 2'b00),
      .i_b2b_lane_tag(int_b2b_lane_tag[MulB2bCopy]),
      .o_b2b_lane_valid(),
        .o_b2b_lane_admitted(),
      .o_b2b_lane_tag(),
      .o_issue_writes_cdb_hint(),
      .o_branch_predicate_tag(),
      .o_issue_is_jalr(),
      .o_issue_staged(),
      .o_issue_2(),
      .i_fu_ready_2(1'b0),
      .o_issue_2_staged(),
      .o_issue_writes_cdb_hint_2(),
`ifdef FROST_RVY
      .o_issue_shift_amount(),
      .o_mem_bounds_pending(),
`endif
      .o_issue_shift_amount_2(),
      .o_next_issue_valid(),
      .o_next_issue_is_sc(),  // unused: no SC ops in MUL_RS
      .o_next_issue_needs_lq(),
      .o_pre_issue_rob_tag(),
      .o_pre_issue_rob_tags(),
      .o_pre_issue_sel(),
      .o_pre_issue_ready(),
      .o_pre_issue_entry_tags(),
      .i_pre_issue_raw_valid('0),
      .i_pre_issue_raw_tags('0),
      .o_pre_issue_needs_lq(),
      .i_flush_en(speculative_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_rob_head_tag(head_tag),
      .i_flush_all(speculative_flush_all),
      .o_empty(o_mul_rs_empty),
      .o_count(o_mul_rs_count),
      .o_has_fp_store(),
      .i_head_query_tag(head_tag),
      .o_head_query_in_rs(),
      .o_head_query_rs_ready(),
      .o_head_query_in_stage2(),
      .o_perf_two_ready_one_issued()
  );

  // Observation port: expose MUL_RS issue for testbench
  assign o_mul_rs_issue = mul_rs_issue_w;

  // ---------------------------------------------------------------------------
  // MEM_RS (depth 8): Loads/stores (both INT and FP)
  // ---------------------------------------------------------------------------
  riscv_pkg::rs_dispatch_t mem_rs_dispatch;
  riscv_pkg::rs_dispatch_t mem_rs_dispatch_2;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] mem_rs_pre_issue_rob_tag;
  logic mem_rs_pre_issue_needs_lq;
  logic [8*riscv_pkg::ReorderBufferTagWidth-1:0] mem_rs_pre_issue_rob_tags;
  logic [8*riscv_pkg::ReorderBufferTagWidth-1:0] mem_rs_pre_issue_rob_tags_final;
  logic [2:0] mem_rs_pre_issue_sel;
  logic [8*riscv_pkg::MemRsDepth-1:0] mem_rs_pre_issue_ready;
  logic [riscv_pkg::MemRsDepth*riscv_pkg::ReorderBufferTagWidth-1:0] mem_rs_pre_issue_entry_tags;

  riscv_pkg::cdb_broadcast_t mem_rs_wakeup_0, mem_rs_wakeup_1;
  riscv_pkg::cdb_broadcast_t mem_rs_cdb_0, mem_rs_cdb_1;
  logic mem_rs_early_load_injected;
  logic early_wakeup_without_store_reply;
  logic int_rs_early_wakeup_enable, mul_rs_early_wakeup_enable;
  logic mem_rs_early_wakeup_enable, fp_rs_early_wakeup_enable;
  logic [2:0] mem_rs_pre_issue_raw_valid;
  // The early token must use the same completion ownership as the MEM mux.
  // A simultaneous uncached-store B response delays the staged load.
  assign early_wakeup_without_store_reply = EARLY_LOAD_WAKEUP && !sc_valid_wakeup_q &&
      !store_misalign_fu_complete_reg.valid && !mem_adapter_result_pending;
  assign int_rs_early_wakeup_enable = early_wakeup_without_store_reply && !int_store_reply;
  assign mul_rs_early_wakeup_enable = early_wakeup_without_store_reply && !mul_store_reply;
  assign mem_rs_early_wakeup_enable = early_wakeup_without_store_reply && !mem_store_reply;
  assign fp_rs_early_wakeup_enable = early_wakeup_without_store_reply && !fp_store_reply;
  assign mem_rs_pre_issue_raw_valid = {
    mem_rs_early_wakeup_enable && lq_fu_complete_staged && !lq_fu_complete.exception,
    cdb_bus_2_mem_qualified.valid,
    cdb_bus_mem_qualified.valid
  };
`ifdef FROST_RVY
  // An uncached store reply can delay the staged load. Prepare the
  // other conditions first so the reply meets registered occupancy
  // at the last gate. Keep the payload from the usual lane merge.
  (* keep = "true" *) wire mem_load_without_store_reply;
  assign mem_load_without_store_reply = early_wakeup_without_store_reply &&
      lq_fu_complete_staged && !lq_fu_complete.exception;
  (* keep = "true" *) wire [1:0] mem_lane_valid;
  assign mem_lane_valid[0] = cdb_bus_mem_qualified.valid ||
      (mem_load_without_store_reply && !mem_store_reply);
  assign mem_lane_valid[1] = cdb_bus_2_mem_qualified.valid ||
      (cdb_bus_mem_qualified.valid && mem_load_without_store_reply &&
       !mem_store_reply);
  always_comb begin
    mem_rs_cdb_0 = EARLY_LOAD_WAKEUP ? mem_rs_wakeup_0 : cdb_bus_mem_qualified;
    mem_rs_cdb_1 = EARLY_LOAD_WAKEUP ? mem_rs_wakeup_1 : cdb_bus_2_mem_qualified;
    mem_rs_cdb_0.valid = mem_lane_valid[0];
    mem_rs_cdb_1.valid = mem_lane_valid[1];
  end
`ifndef SYNTHESIS
`ifndef FORMAL
  always @(posedge i_clk) if (sc_check_armed && i_rst_n)
    p_mem_lane_valid_exact :
    assert (mem_lane_valid == {mem_rs_wakeup_1.valid, mem_rs_wakeup_0.valid});
`endif
`endif
`else
  // With EARLY_LOAD_WAKEUP off, MEM_RS takes the registered lanes directly,
  // bit for bit (invalid payloads included), with no merge logic between.
  assign mem_rs_cdb_0 = EARLY_LOAD_WAKEUP ? mem_rs_wakeup_0 : cdb_bus_mem_qualified;
  assign mem_rs_cdb_1 = EARLY_LOAD_WAKEUP ? mem_rs_wakeup_1 : cdb_bus_2_mem_qualified;
`endif
  // The early token uses registered state and omits recovery gating for timing.
  // MEM_RS blocks new issue selection and dispatch during recovery. A retained
  // wakeup belongs to a surviving consumer, whose producer load is older and
  // also survives. That load's staged value is final, even if broadcast is
  // delayed: cdb_stage clears only on acceptance or recovery. Consumers of
  // killed loads are younger and die too. Unique live ROB tags prevent a
  // surviving consumer from matching a killed load.
  riscv_pkg::fu_complete_t lq_early_wakeup_load;
  always_comb begin
    lq_early_wakeup_load       = lq_fu_complete;
    lq_early_wakeup_load.valid = lq_fu_complete_staged;
  end
  mem_wakeup_merge #(
      .FORMAL_STANDALONE_ENV(1'b0)
  ) u_mem_wakeup_merge (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
`ifndef SYNTHESIS
      .i_check_enable(sc_check_armed && i_rst_n),
`endif
      // No reset gate is needed: MEM_RS entries, stage2, pending flags, and LQ
      // pre-issue state clear on reset, so a reset-cycle token has no lasting effect.
      .i_enable(mem_rs_early_wakeup_enable),
      .i_load(lq_early_wakeup_load),
      .i_registered_0(cdb_bus_mem_qualified),
      .i_registered_1(cdb_bus_2_mem_qualified),
      .o_wakeup_0(mem_rs_wakeup_0),
      .o_wakeup_1(mem_rs_wakeup_1),
      .o_injected(mem_rs_early_load_injected)
  );

  // INT_RS captures the staged load through an idle lane. Its issue compares
  // use separate registered lane tags and the same early-load selection.
  mem_wakeup_merge #(
      .FORMAL_STANDALONE_ENV(1'b0)
  ) u_int_wakeup_merge (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
`ifndef SYNTHESIS
      .i_check_enable(sc_check_armed && i_rst_n),
`endif
      .i_enable(int_rs_early_wakeup_enable),
      .i_load(lq_early_wakeup_load),
      .i_registered_0(cdb_bus_int_rs_qualified),
      .i_registered_1(cdb_bus_2_int_rs_qualified),
      .o_wakeup_0(int_rs_wakeup_0),
      .o_wakeup_1(int_rs_wakeup_1),
      .o_injected(int_rs_early_load_injected)
  );

  // MUL_RS captures the staged load through an idle lane, as MEM_RS, INT_RS,
  // and FP_RS do, while its issue compares read its flopped lane tags.
  mem_wakeup_merge #(
      .FORMAL_STANDALONE_ENV(1'b0)
  ) u_mul_wakeup_merge (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
`ifndef SYNTHESIS
      .i_check_enable(sc_check_armed && i_rst_n),
`endif
      .i_enable(mul_rs_early_wakeup_enable),
      .i_load(lq_early_wakeup_load),
      .i_registered_0(cdb_bus_mul_qualified),
      .i_registered_1(cdb_bus_2_mul_qualified),
      .o_wakeup_0(mul_rs_wakeup_0),
      .o_wakeup_1(mul_rs_wakeup_1),
      .o_injected(mul_rs_early_load_injected)
  );
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (sc_check_armed && i_rst_n
`ifndef FORMAL
        && !$isunknown(mul_rs_early_load_injected)
`endif
        ) begin
      p_mul_early_load_matches_mem :
      assert (mul_rs_early_load_injected == mem_rs_early_load_injected);
      p_mul_early_issue_lane0_identity :
      assert (!mul_rs_cdb_0.valid || mul_rs_issue_cdb_tag == mul_rs_cdb_0.tag);
      p_mul_early_issue_lane1_identity :
      assert (!mul_rs_cdb_1.valid || mul_rs_issue_cdb_2_tag == mul_rs_cdb_1.tag);
    end
  end
`else
  logic unused_mul_rs_early_load_injected;
  assign unused_mul_rs_early_load_injected = mul_rs_early_load_injected;
`endif

  // Any completing multiply wakes INT_RS in the cycle the arbiter grants it.
  // MUL has highest arbiter priority and always wins CDB lane 0, so a product
  // in the shim's last stage is a real completion unless a flush drops it. It
  // uses lane 1 whenever registered lane 1 is idle and no load is staged (even
  // while registered lane 0 carries a broadcast). Its registered broadcast
  // follows on lane 0 and then has no effect on a source that already captured
  // the value.
  //
  // Like the early load, the offer is built from registers and ignores
  // recovery. Only a flush in this cycle can drop the product. INT_RS then
  // selects nothing and removes every row that reads the product, since those
  // rows are younger.
  logic unused_mul_shim_is_cl;
  assign unused_mul_shim_is_cl = mul_shim_is_cl;
  logic int_cl_offer, int_cl_injected;
  if (ClWakeup) begin : gen_cl_wakeup
    // The issue tags' lane-1 registers hold the product's tag when the LQ
    // neither held nor took a load a cycle ago, so no load is staged now.
    logic int_cl_tag_prepared_q;
    always_ff @(posedge i_clk)
      int_cl_tag_prepared_q <= !lq_fu_complete_tag_fire && !lq_fu_complete_staged;
    // The registered FP and memory overlap gate closes this wakeup together
    // with the ALU ones.
    wire int_cl_admit = int_b2b_allow_q;
    assign int_cl_offer = mul_shim_out.valid && int_cl_tag_prepared_q && int_cl_admit;
    wire lanes_idle = !cdb_bus_2_int_rs_valid && int_cl_tag_prepared_q;
    assign int_cl_injected = int_cl_offer && lanes_idle;
    // Registered occupancy alone selects the payload; the offer reaches valid.
    always_comb begin
      int_rs_lane_1 = int_rs_wakeup_1;
      if (lanes_idle) begin
        int_rs_lane_1 = '0;
        int_rs_lane_1.valid = int_cl_offer;
        int_rs_lane_1.tag = mul_shim_out.tag;
        int_rs_lane_1.value = mul_shim_out.value;
        int_rs_lane_1.fu_type = riscv_pkg::FU_MUL;
      end
    end
`ifdef CL_PRODUCT_WAKEUP_PROOF
    // formal/cl_product_wakeup.sby keeps the shim's tracker, the MUL adapter,
    // the CDB arbiter and registers, and these lanes; every other unit's
    // outputs are free, and so are flushes, holds and competing completions.
    logic f_past_valid = 1'b0;
    logic f_granted_q = 1'b0;
    logic f_dropped_q = 1'b0;
    logic f_no_load_q = 1'b0;
    logic f_seen_q = 1'b0;
    riscv_pkg::fu_complete_t f_product_q;
    (* anyseq *) logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_reader_tag;
    wire f_reader = is_younger(f_reader_tag, mul_shim_out.tag, head_tag);
    wire f_product = mul_shim_out.valid;
    wire f_product_flushed = is_younger(mul_shim_out.tag, i_flush_tag, head_tag);
    wire f_reader_flushed = is_younger(f_reader_tag, i_flush_tag, head_tag);
    wire f_dropped = speculative_flush_all || (speculative_flush_en && f_product_flushed);
    wire f_recovery = i_flush_all || i_flush_en || i_flush_after_head_commit ||
        i_early_recovery_flush || i_early_recovery_en || i_backend_recovery_hold;
    always_ff @(posedge i_clk) begin
      f_past_valid <= 1'b1;
      f_granted_q  <= i_rst_n && int_cl_injected && !f_dropped;
      f_dropped_q  <= i_rst_n && int_cl_injected && f_dropped;
      f_no_load_q  <= !lq_fu_complete_tag_fire && !lq_fu_complete_staged;
      f_product_q  <= mul_shim_out;
      f_seen_q     <= i_rst_n && (f_seen_q || int_cl_injected);
    end
    always_comb begin
      if (!f_past_valid) assume (!i_rst_n);
      if (f_past_valid && i_rst_n) begin
        // Match the free ROB outputs to the tags proved in rob_occupancy.
        assume (head_tags == {HeadTagCopies{head_tag}});
        // Load-queue contract (load_queue.sv): cdb_stage_valid cannot be high
        // unless a load was already staged or captured on the prior edge.
        if (int_cl_tag_prepared_q) assume (!lq_fu_complete_staged);
        // The early packet is the completion the arbiter grants in this cycle
        // unless a flush drops it. FU_MUL is highest priority, always lane 0.
        if (int_cl_injected && !f_dropped) begin
          p_granted :
          assert (o_cdb_grant[riscv_pkg::FU_MUL] && !mul_adapter_result_pending &&
                  cdb_bus_comb.valid && cdb_bus_comb.fu_type == riscv_pkg::FU_MUL &&
                  cdb_bus_comb.tag == mul_shim_out.tag &&
                  cdb_bus_comb.value == mul_shim_out.value && !cdb_bus_comb.exception);
        end
        // That flush also covers every younger reader of the product.
        if (int_cl_injected && f_dropped) begin
          p_dropped : assert (!mul_adapter_to_arbiter.valid || !cdb_bus_comb.valid);
          p_readers_dropped : assert (!f_reader || speculative_flush_all || f_reader_flushed);
        end
        if (int_cl_injected) begin
          p_lane_packet :
          assert (int_rs_cdb_1.valid && int_rs_cdb_1.tag == mul_shim_out.tag &&
                  int_rs_cdb_1.value == mul_shim_out.value && !int_rs_cdb_1.exception);
          p_issue_tag : assert (int_rs_issue_cdb_2_tag == mul_shim_out.tag);
          p_issue_tag_banks :
          assert (int_rs_issue_cdb_2_tag_bank == {IntRsTagBanks{mul_shim_out.tag}});
        end
        // The registered broadcast of a granted product follows on lane 0.
        // A consecutive multiply still wakes on lane 1 when lane 1 is idle,
        // without disturbing lane 0's broadcast or issue tag; a busy lane 1
        // refuses it.
        if (f_granted_q) begin
          p_broadcast_follows :
          assert (cdb_bus_int_rs_valid && cdb_bus_int_rs_tag == f_product_q.tag &&
                  cdb_bus_int_rs_restored_value == f_product_q.value);
          if (cdb_bus_2_int_rs_valid) begin
            p_not_consecutive : assert (!int_cl_injected);
          end
          if (int_cl_injected) begin
            p_consecutive_preserves_lane0 :
            assert (int_rs_cdb_0.valid && int_rs_cdb_0.tag == f_product_q.tag &&
                    int_rs_cdb_0.value == f_product_q.value &&
                    int_rs_issue_cdb_tag == f_product_q.tag &&
                    !cdb_bus_2_int_rs_valid);
          end
        end
        // A registered lane-1 broadcast or a staged load keeps lane 1 unchanged.
        if (cdb_bus_2_int_rs_valid || !f_no_load_q) begin
          p_lane_kept : assert (int_rs_cdb_1 == int_rs_wakeup_1);
          p_lane_kept_valid : assert (!int_cl_injected);
        end
        // Dispatch sees lane 1 without the product, and nothing else differs.
        p_dispatch_view :
        assert (int_rs_wakeup_1.valid == (int_rs_cdb_1.valid && !int_cl_injected) &&
                (!int_rs_wakeup_1.valid || int_rs_wakeup_1.tag == int_rs_cdb_1.tag));
        // The issue compares' lane valids are the data lanes' valids.
        p_issue_valids :
        assert (int_issue_wakeup_0.valid == int_rs_cdb_0.valid &&
                int_issue_wakeup_1.valid == int_rs_cdb_1.valid);
        // Every completing multiply with lane 1 idle and no staged load takes
        // lane 1 while the admission guard is open, in recovery too.
        p_taken_when_free :
        assert (int_cl_injected == (f_product && f_no_load_q &&
                !cdb_bus_2_int_rs_valid && int_b2b_allow_q));

        c_injected : cover (int_cl_injected);
        c_injected_wrapped_tag : cover (int_cl_injected && mul_shim_out.tag == '0);
        c_second_product_refused : cover (f_granted_q && f_product && cdb_bus_2_int_rs_valid);
        c_consecutive_products_injected : cover (f_granted_q && int_cl_injected);
        c_product_beside_broadcasts :
        cover (f_product && cdb_bus_int_rs_valid && cdb_bus_2_int_rs_valid && int_rs_cdb_1.valid);
        c_load_takes_lane_1 :
        cover (f_product && cdb_bus_int_rs_valid && int_rs_early_load_injected);
        c_staged_load_refuses : cover (f_product && !f_no_load_q && !cdb_bus_int_rs_valid);
        c_taken_in_recovery : cover (int_cl_injected && f_recovery && !f_dropped);
        c_dropped_with_a_reader :
        cover (int_cl_injected && f_dropped && f_reader && !speculative_flush_all);
        c_taken_behind_a_dropped_product : cover (f_dropped_q && int_cl_injected);
        c_other_multiply_injected_lane0_busy :
        cover (mul_shim_out.valid && !mul_shim_is_cl && int_cl_injected && cdb_bus_int_rs_valid);
        c_idle_then_injected_again : cover (int_cl_injected && f_seen_q);
      end
    end
`endif
  end else begin : gen_no_cl_wakeup
    assign int_cl_offer = 1'b0;
    assign int_cl_injected = 1'b0;
    assign int_rs_lane_1 = int_rs_wakeup_1;
  end

  always_comb begin
    int_rs_issue_registered_0 = '0;
    int_rs_issue_registered_0.valid = int_rs_issue_cdb_valid;
    int_rs_issue_registered_0.tag = int_rs_issue_cdb_tag;
    int_rs_issue_registered_1 = '0;
    int_rs_issue_registered_1.valid = int_rs_issue_cdb_2_valid;
    int_rs_issue_registered_1.tag = int_rs_issue_cdb_2_tag;
  end
  riscv_pkg::cdb_broadcast_t int_issue_merged_0, int_issue_merged_1;
  mem_wakeup_merge #(
      .FORMAL_STANDALONE_ENV(1'b0)
  ) u_int_issue_wakeup_merge (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
`ifndef SYNTHESIS
      .i_check_enable(sc_check_armed && i_rst_n),
`endif
      .i_enable(int_rs_early_wakeup_enable),
      .i_load(lq_early_wakeup_load),
      .i_registered_0(int_rs_issue_registered_0),
      .i_registered_1(int_rs_issue_registered_1),
      .o_wakeup_0(int_issue_merged_0),
      .o_wakeup_1(int_issue_merged_1),
      .o_injected()
  );
`ifdef FROST_XILINX_PRIMS
  // Prepare load eligibility before applying the uncached-store completion
  // that owns the same MEM result lane. Registered occupancy selects the
  // packet payload independently, exactly as in the shared merge above.
  (* keep = "true" *) logic int_issue_early_without_store_complete;
  logic int_issue_valid_0, int_issue_valid_1;
  assign int_issue_early_without_store_complete = EARLY_LOAD_WAKEUP &&
      !sc_valid_wakeup_q && !store_misalign_fu_complete_reg.valid &&
      !mem_adapter_result_pending && lq_fu_complete_staged && !lq_fu_complete.exception;
  (* dont_touch = "true" *) LUT3 #(
      .INIT(8'hae)
  ) u_int_issue_valid_0 (
      .I0(int_rs_issue_registered_0.valid),
      .I1(int_issue_early_without_store_complete),
      .I2(int_store_reply),
      .O (int_issue_valid_0)
  );
  if (ClWakeup) begin : gen_cl_issue_valid
    // The product joins as its own pin. Whenever int_cl_offer is high, lane 1
    // is either already occupied (I0) or takes the early multiply (!I0).
    (* dont_touch = "true" *) LUT5 #(
        .INIT(32'hffff_aaea)
    ) u_int_issue_valid_1 (
        .I0(int_rs_issue_registered_1.valid),
        .I1(int_rs_issue_registered_0.valid),
        .I2(int_issue_early_without_store_complete),
        .I3(int_store_reply),
        .I4(int_cl_offer),
        .O (int_issue_valid_1)
    );
  end else begin : gen_load_issue_valid
    (* dont_touch = "true" *) LUT4 #(
        .INIT(16'haaea)
    ) u_int_issue_valid_1 (
        .I0(int_rs_issue_registered_1.valid),
        .I1(int_rs_issue_registered_0.valid),
        .I2(int_issue_early_without_store_complete),
        .I3(int_store_reply),
        .O (int_issue_valid_1)
    );
  end
  always_comb begin
    int_issue_wakeup_0 = int_issue_merged_0;
    int_issue_wakeup_1 = int_issue_merged_1;
    int_issue_wakeup_0.valid = int_issue_valid_0;
    int_issue_wakeup_1.valid = int_issue_valid_1;
  end
`else
  assign int_issue_wakeup_0 = int_issue_merged_0;
  always_comb begin
    int_issue_wakeup_1 = int_issue_merged_1;
    int_issue_wakeup_1.valid = int_issue_merged_1.valid || int_cl_injected;
  end
`endif

`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (sc_check_armed && i_rst_n) begin
      p_int_early_load_matches_mem :
      assert (int_rs_early_load_injected == mem_rs_early_load_injected);
      p_int_early_issue_lane0_identity :
      assert (int_issue_wakeup_0.valid == int_rs_wakeup_0.valid &&
              (!int_issue_wakeup_0.valid || int_rs_issue_cdb_tag == int_rs_wakeup_0.tag));
      p_int_early_issue_lane1_identity :
      assert (int_issue_wakeup_1.valid == int_rs_lane_1.valid &&
              (!int_issue_wakeup_1.valid || int_rs_issue_cdb_2_tag == int_rs_lane_1.tag));
    end
  end

`ifndef FORMAL
  // An early product is the one the arbiter grants in this cycle unless a
  // flush drops it, and the tag the issue compares hold is that product's tag.
  // formal/cl_product_wakeup.sby proves the same rules with the wakeup enabled.
  wire early_product_flushed = is_younger(mul_shim_out.tag, i_flush_tag, head_tag);
  wire early_product_dropped = speculative_flush_all ||
      (speculative_flush_en && early_product_flushed);
  always @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed && int_cl_injected) begin
      p_early_product_is_granted :
      assert (early_product_dropped ||
              (cdb_bus_comb.valid && cdb_bus_comb.tag == mul_shim_out.tag &&
               cdb_bus_comb.value == mul_shim_out.value && !cdb_bus_comb.exception));
      p_early_product_tag_prepared : assert (int_rs_issue_cdb_2_tag == mul_shim_out.tag);
      p_early_product_beside_no_load : assert (!lq_fu_complete_staged);
    end
  end
`endif

  // Outside recovery, the early token observes a real CDB broadcast; it is
  // neither a prediction nor a second completion. During recovery it may
  // precede that broadcast, while MEM_RS blocks new issue selection.
  always @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed && mem_rs_early_load_injected) begin
      p_early_load_accepted_or_recovering :
      assert (lq_result_accepted || speculative_flush_all || speculative_flush_en ||
              lq_partial_flush_en);
    end
    if (i_rst_n && sc_check_armed && mem_rs_early_load_injected && !speculative_flush_all &&
        !speculative_flush_en && !lq_partial_flush_en) begin
      p_early_load_really_broadcasts :
      assert (
          (cdb_bus_comb.valid && cdb_bus_comb.tag == lq_fu_complete.tag &&
           cdb_bus_comb.value == lq_fu_complete.value) ||
          (cdb_bus_2_comb.valid && cdb_bus_2_comb.tag == lq_fu_complete.tag &&
           cdb_bus_2_comb.value == lq_fu_complete.value));
    end
  end
`endif

  // Plain FENCE is done at ROB allocation. Its store drain needs no MEM_RS
  // issue and retirement does not flush a leftover row. Exclude it from both
  // slots and from slot-1 intent so a paired store takes the first free row.
  // Decode the opcode in parallel with dispatch admission.
  wire plain_fence_1 = (SPLIT_RS_DISPATCH ? i_mem_rs_dispatch.op : i_rs_dispatch.op) ==
      riscv_pkg::FENCE;
  wire plain_fence_2 = i_mem_rs_dispatch_2.op == riscv_pkg::FENCE;
  always_comb begin
    mem_rs_dispatch         = SPLIT_RS_DISPATCH ? i_mem_rs_dispatch : i_rs_dispatch;
    mem_rs_dispatch.valid   = mem_rs_dispatch_valid && !plain_fence_1;

    mem_rs_dispatch_2       = SPLIT_RS_DISPATCH ? i_mem_rs_dispatch_2 : '0;
    mem_rs_dispatch_2.valid = mem_rs_dispatch_valid_2 && !plain_fence_2;
  end

  // Enable ONEHOT_INDEX_ISSUE on MEM_RS so the station exports a one-hot
  // lowest-index winner per pre-issue candidate for load_queue's
  // PREISSUE_READY_ONEHOT reduction.
  reservation_station #(
      .DEPTH(riscv_pkg::MemRsDepth),
      .ONEHOT_INDEX_ISSUE(1'b1),
      .PREISSUE_VALID_COFACTOR(EARLY_LOAD_WAKEUP),
      .PREISSUE_RAW_WAKEUP(1'b1),
      .PREISSUE_READY_EXPORT(EARLY_LOAD_WAKEUP),
      .HAS_SRC3(1'b0),
      .DISPATCH_REPAIR_BYPASS(1'b0),
      .ISSUE_REPAIR_BYPASS(1'b0),
      .ALLOC_INDEXED_REPAIR(1'b1),
      .SPECULATIVE_DATA_WRITES(1'b1),
      .BROADCAST_FREE_SOURCE_VALUES(1'b1),
      // Dispatch checks MEM_RS full and full_for_2 before asserting valid.
      // Use the integrated formal environment, as in u_int_rs.
      .FORMAL_STANDALONE_ENV(1'b0),
      .TRUST_DISPATCH_VALID(1'b1),
      // Wake from INT_RS's stage-2 registers and capture the ALU results.
      .B2B_WAKEUP(MemB2b),
      .B2B_REGISTER_ADMISSION(1'b1),
      .B2B_EXTERNAL_LANES(1'b1),
      // Report resident FP stores to the back-to-back guard.
      .TRACK_FP_STORE(MEM_RS_FP_STORE_SCOPE)
  ) u_mem_rs (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_b2b_allow(int_b2b_allow_q),
      .i_dispatch(mem_rs_dispatch),
      .i_dispatch_2(mem_rs_dispatch_2),
      .i_intent_1(mem_rs_intent_1 && !plain_fence_1),
      .o_full(mem_rs_full_w),
      .o_full_for_2(mem_rs_full_for_2_w),
      .i_cdb(mem_rs_cdb_0),
      .i_cdb_2(mem_rs_cdb_1),
      .i_issue_cdb_valid(mem_rs_cdb_0.valid),
      .i_issue_cdb_tag(mem_rs_cdb_0.tag),
      .i_issue_cdb_2_valid(mem_rs_cdb_1.valid),
      .i_issue_cdb_2_tag(mem_rs_cdb_1.tag),
      .i_repair_valid_1(mem_done_repair_valid[0]),
      .i_repair_tag_1(i_station_bypass_tag[riscv_pkg::RepairCopyMem][0]),
      .i_repair_value_1(bypass_value_1),
      .i_repair_valid_2(mem_done_repair_valid[1]),
      .i_repair_tag_2(i_station_bypass_tag[riscv_pkg::RepairCopyMem][1]),
      .i_repair_value_2(bypass_value_2),
      .i_repair_valid_3(mem_done_repair_valid[2]),
      .i_repair_tag_3(i_station_bypass_tag[riscv_pkg::RepairCopyMem][2]),
      .i_repair_value_3(bypass_value_3),
      .i_repair_valid_4(mem_done_repair_valid[3]),
      .i_repair_tag_4(i_station_bypass_tag[riscv_pkg::RepairCopyMem][3]),
      .i_repair_value_4(bypass_value_4),
      .i_repair_valid_5(mem_done_repair_valid[4]),
      .i_repair_tag_5(i_station_bypass_tag[riscv_pkg::RepairCopyMem][4]),
      .i_repair_value_5(bypass_value_5),
      .i_repair_valid_6(mem_done_repair_valid[5]),
      .i_repair_tag_6(i_station_bypass_tag[riscv_pkg::RepairCopyMem][5]),
      .i_repair_value_6(bypass_value_6),
      .o_issue(mem_rs_issue_raw),
      .i_fu_ready(mem_rs_fu_ready),
      .i_divider_busy(1'b0),
      .i_b2b_value(alu_shim_out.value),
      .i_b2b_value_2(alu2_shim_out.value),
      .i_b2b_lane_valid(MemB2b ? int_b2b_lane_valid[MemB2bCopy] : 2'b00),
      .i_b2b_lane_admitted(MemB2b ? int_b2b_lane_admitted[MemB2bCopy] : 2'b00),
      .i_b2b_lane_tag(int_b2b_lane_tag[MemB2bCopy]),
      .o_b2b_lane_valid(),
        .o_b2b_lane_admitted(),
      .o_b2b_lane_tag(),
      .o_issue_writes_cdb_hint(),
      .o_branch_predicate_tag(),
      .o_issue_is_jalr(),
      .o_issue_staged(mem_rs_issue_staged),
      .o_issue_2(),
      .i_fu_ready_2(1'b0),
      .o_issue_2_staged(),
      .o_issue_writes_cdb_hint_2(),
`ifdef FROST_RVY
      .o_issue_shift_amount(),
      .o_mem_bounds_pending(mem_rs_bounds_pending),
`endif
      .o_issue_shift_amount_2(),
      .o_next_issue_valid(mem_rs_next_issue_valid),
      .o_next_issue_is_sc(mem_rs_next_is_sc),
      .o_next_issue_needs_lq(mem_rs_next_issue_needs_lq),
      .o_pre_issue_rob_tag(mem_rs_pre_issue_rob_tag),
      .o_pre_issue_rob_tags(mem_rs_pre_issue_rob_tags),
      .o_pre_issue_sel(mem_rs_pre_issue_sel),
      .o_pre_issue_ready(mem_rs_pre_issue_ready),
      .o_pre_issue_entry_tags(mem_rs_pre_issue_entry_tags),
      .i_pre_issue_raw_valid(mem_rs_pre_issue_raw_valid),
      .i_pre_issue_raw_tags({
        lq_fu_complete.tag, cdb_bus_2_mem_qualified.tag, cdb_bus_mem_qualified.tag
      }),
      .o_pre_issue_needs_lq(mem_rs_pre_issue_needs_lq),
      .i_flush_en(speculative_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_rob_head_tag(head_tag),
      .i_flush_all(speculative_flush_all),
      .o_empty(o_mem_rs_empty),
      .o_count(o_mem_rs_count),
      .o_has_fp_store(mem_rs_has_fp_store),
      .i_head_query_tag(head_tag),
      .o_head_query_in_rs(),
      .o_head_query_rs_ready(),
      .o_head_query_in_stage2(),
      // Width-funnel perf observer: >=2 MEM_RS entries ready, single issue
      // port fired (registered inside the RS).
      .o_perf_two_ready_one_issued(o_perf_mem_rs_two_ready_one_issued)
  );

  assign o_mem_rs_issue = mem_rs_issue_w;

  // ---------------------------------------------------------------------------
  // Resolve FRM_DYN before FP_RS. Production dispatch substitutes frm first,
  // so DYN arrives here only when frm is 7. Reserved frm values (5 to 7) used
  // through DYN fault at ROB allocation, so their results and flags cannot
  // retire. Clamp DYN to RNE for the station; values 5 and 6 pass unchanged.
  // ---------------------------------------------------------------------------
  wire [2:0] frm_safe = (i_frm_csr > riscv_pkg::FRM_RMM) ? riscv_pkg::FRM_RNE : i_frm_csr;
  function automatic logic [2:0] resolve_dispatch_rm(input logic [2:0] rm);
    begin
      resolve_dispatch_rm = (rm == riscv_pkg::FRM_DYN) ? frm_safe : rm;
    end
  endfunction

  // ---------------------------------------------------------------------------
  // FP_RS (riscv_pkg::FpRsDepth entries): every FP compute operation
  // (3 sources)
  // ---------------------------------------------------------------------------
  // With no E1 done repair, the registered lanes on the capture edge can
  // be the last delivery of a source. Snoop them for the incoming packet
  // even when replacing a departing packet. Production uses E1 repair and
  // keeps this compare and value mux off its dispatch path.
  function automatic logic [riscv_pkg::ValW:0] fp_entry_source(
      input logic ready, input logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag,
      input logic [riscv_pkg::ValW-1:0] value);
    if (!ready && cdb_bus_fp_qualified.valid && tag == cdb_bus_fp_qualified.tag)
      fp_entry_source = {1'b1, cdb_bus_fp_qualified.value};
    else if (!ready && cdb_bus_2_fp_qualified.valid && tag == cdb_bus_2_fp_qualified.tag)
      fp_entry_source = {1'b1, cdb_bus_2_fp_qualified.value};
    else fp_entry_source = {ready, value};
  endfunction

  riscv_pkg::rs_dispatch_t fp_rs_dispatch;
  always_comb begin
    fp_rs_dispatch             = SPLIT_RS_DISPATCH ? i_fp_rs_dispatch : i_rs_dispatch;
    fp_rs_dispatch.valid       = fp_rs_dispatch_valid;
    fp_rs_dispatch.rm          = resolve_dispatch_rm(fp_rs_dispatch.rm);

    fp_rs_dispatch_to_rs       = fp_dispatch_pending;
    fp_rs_dispatch_to_rs.valid = fp_dispatch_dequeue;
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      fp_dispatch_pending_valid <= 1'b0;
    end else if (fp_dispatch_pending_flushed) begin
      fp_dispatch_pending_valid <= 1'b0;
    end else if (fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                 !speculative_flush_all && !speculative_flush_en) begin
      fp_dispatch_pending_valid <= 1'b1;
    end else if (fp_dispatch_dequeue) begin
      fp_dispatch_pending_valid <= 1'b0;
    end
  end

  // Capture the FP dispatch payload without reset; pending-valid gates its use.
  // Before RS insertion, update it from E1 done repair and the CDB. Lane 0 wins
  // over lane 1, and both beat repair, matching resident-RS wakeup priority.
  // Source k uses repair channel k.
  always_ff @(posedge i_clk) begin
    if (fp_rs_dispatch.valid && fp_dispatch_slot_available &&
        !speculative_flush_all && !speculative_flush_en) begin
      fp_dispatch_pending <= fp_rs_dispatch;
      if (!ENABLE_DISPATCH_DONE_REPAIR) begin
        {fp_dispatch_pending.src1_ready, fp_dispatch_pending.src1_value} <=
            fp_entry_source(fp_rs_dispatch.src1_ready, fp_rs_dispatch.src1_tag,
                            fp_rs_dispatch.src1_value);
        {fp_dispatch_pending.src2_ready, fp_dispatch_pending.src2_value} <=
            fp_entry_source(fp_rs_dispatch.src2_ready, fp_rs_dispatch.src2_tag,
                            fp_rs_dispatch.src2_value);
        {fp_dispatch_pending.src3_ready, fp_dispatch_pending.src3_value} <=
            fp_entry_source(fp_rs_dispatch.src3_ready, fp_rs_dispatch.src3_tag,
                            fp_rs_dispatch.src3_value);
      end
    end else if (fp_dispatch_pending_valid &&
                 (cdb_bus_fp_qualified.valid || cdb_bus_2_fp_qualified.valid ||
                  (fp_pending_repair_capture_q &&
                   (done_repair_valid_1 || done_repair_valid_2 || done_repair_valid_3)))) begin
      if (!fp_dispatch_pending.src1_ready && cdb_bus_fp_qualified.valid &&
          fp_dispatch_pending.src1_tag == cdb_bus_fp_qualified.tag) begin
        fp_dispatch_pending.src1_ready <= 1'b1;
        fp_dispatch_pending.src1_value <= cdb_bus_fp_qualified.value;
      end else if (!fp_dispatch_pending.src1_ready && cdb_bus_2_fp_qualified.valid &&
          fp_dispatch_pending.src1_tag == cdb_bus_2_fp_qualified.tag) begin
        fp_dispatch_pending.src1_ready <= 1'b1;
        fp_dispatch_pending.src1_value <= cdb_bus_2_fp_qualified.value;
      end else if (!fp_dispatch_pending.src1_ready && fp_pending_repair_capture_q &&
                   done_repair_valid_1 &&
                   fp_dispatch_pending.src1_tag == i_bypass_tag_1[0]) begin
        fp_dispatch_pending.src1_ready <= 1'b1;
        fp_dispatch_pending.src1_value <= bypass_value_1;
      end

      if (!fp_dispatch_pending.src2_ready && cdb_bus_fp_qualified.valid &&
          fp_dispatch_pending.src2_tag == cdb_bus_fp_qualified.tag) begin
        fp_dispatch_pending.src2_ready <= 1'b1;
        fp_dispatch_pending.src2_value <= cdb_bus_fp_qualified.value;
      end else if (!fp_dispatch_pending.src2_ready && cdb_bus_2_fp_qualified.valid &&
          fp_dispatch_pending.src2_tag == cdb_bus_2_fp_qualified.tag) begin
        fp_dispatch_pending.src2_ready <= 1'b1;
        fp_dispatch_pending.src2_value <= cdb_bus_2_fp_qualified.value;
      end else if (!fp_dispatch_pending.src2_ready && fp_pending_repair_capture_q &&
                   done_repair_valid_2 &&
                   fp_dispatch_pending.src2_tag == i_bypass_tag_2[0]) begin
        fp_dispatch_pending.src2_ready <= 1'b1;
        fp_dispatch_pending.src2_value <= bypass_value_2;
      end

      if (!fp_dispatch_pending.src3_ready && cdb_bus_fp_qualified.valid &&
          fp_dispatch_pending.src3_tag == cdb_bus_fp_qualified.tag) begin
        fp_dispatch_pending.src3_ready <= 1'b1;
        fp_dispatch_pending.src3_value <= cdb_bus_fp_qualified.value;
      end else if (!fp_dispatch_pending.src3_ready && cdb_bus_2_fp_qualified.valid &&
          fp_dispatch_pending.src3_tag == cdb_bus_2_fp_qualified.tag) begin
        fp_dispatch_pending.src3_ready <= 1'b1;
        fp_dispatch_pending.src3_value <= cdb_bus_2_fp_qualified.value;
      end else if (!fp_dispatch_pending.src3_ready && fp_pending_repair_capture_q &&
                   done_repair_valid_3 &&
                   fp_dispatch_pending.src3_tag == i_bypass_tag_3) begin
        fp_dispatch_pending.src3_ready <= 1'b1;
        fp_dispatch_pending.src3_value <= bypass_value_3;
      end
    end
  end

  // Dispatch registers source queries on channels 1/2/3 for E1, the cycle
  // after packet capture. An unresolved queried packet waits through E1;
  // queries from later cycles must not update it.
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      fp_pending_repair_capture_q <= 1'b0;
      fp_pending_repair_wait_q    <= 1'b0;
    end else begin
      fp_pending_repair_capture_q <=
          ENABLE_DISPATCH_DONE_REPAIR && fp_rs_dispatch.valid && fp_dispatch_slot_available &&
          !speculative_flush_all && !speculative_flush_en;
      // These source-ready bits also drive dispatch's registered bypass-valid.
      // Capture whether this packet must wait for its E1 response.
      fp_pending_repair_wait_q <=
          ENABLE_DISPATCH_DONE_REPAIR && fp_rs_dispatch.valid && fp_dispatch_slot_available &&
          !speculative_flush_all && !speculative_flush_en &&
          (!fp_rs_dispatch.src1_ready || !fp_rs_dispatch.src2_ready ||
           !fp_rs_dispatch.src3_ready);
    end
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  always_ff @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed) begin
      if (fp_pending_repair_capture_q) begin
        p_fp_pending_repair_packet_phase : assert (fp_dispatch_pending_valid);
        if (!$isunknown(
                {
                  fp_pending_repair_wait_q,
                  fp_dispatch_pending.src1_ready,
                  fp_dispatch_pending.src2_ready,
                  fp_dispatch_pending.src3_ready
                }
            )) begin
          p_fp_pending_repair_wait_matches_packet :
          assert (fp_pending_repair_wait_q ==
                  (!fp_dispatch_pending.src1_ready ||
                   !fp_dispatch_pending.src2_ready ||
                   !fp_dispatch_pending.src3_ready));
        end
        p_fp_pending_repair_channel1_phase :
        assert (!i_bypass_valid_1 || i_bypass_tag_1[0] == fp_dispatch_pending.src1_tag);
        p_fp_pending_repair_channel2_phase :
        assert (!i_bypass_valid_2 || i_bypass_tag_2[0] == fp_dispatch_pending.src2_tag);
        p_fp_pending_repair_channel3_phase :
        assert (!i_bypass_valid_3 || i_bypass_tag_3 == fp_dispatch_pending.src3_tag);
      end

      p_fp_pending_repair_wait_has_phase :
      assert (!fp_pending_repair_wait_q || fp_pending_repair_capture_q);
      p_fp_repair_window_blocks_dequeue : assert (!(fp_repair_window_block && fp_dispatch_dequeue));
      p_fp_repair_window_blocks_refill :
      assert (!(fp_repair_window_block && fp_dispatch_slot_available));
    end
  end
`endif
`endif

  // dispatch.sv serializes slot-2 FP compute, so fp_rs_dispatch_fire_2 is
  // always zero. Tie the unused packet to zero for timing.
  riscv_pkg::rs_dispatch_t fp_rs_dispatch_to_rs_2;
  assign fp_rs_dispatch_to_rs_2 = '0;

  // FP early load wakeup: the staged load result takes an idle lane on FP_RS's
  // inputs, as for MEM_RS and INT_RS (same enable and safety argument).
  riscv_pkg::cdb_broadcast_t fp_rs_wakeup_0, fp_rs_wakeup_1;
  riscv_pkg::cdb_broadcast_t fp_rs_cdb_0, fp_rs_cdb_1;
  logic fp_rs_early_load_injected;
  mem_wakeup_merge #(
      .FORMAL_STANDALONE_ENV(1'b0)
  ) u_fp_wakeup_merge (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
`ifndef SYNTHESIS
      .i_check_enable(sc_check_armed && i_rst_n),
`endif
      .i_enable(fp_rs_early_wakeup_enable),
      .i_load(lq_early_wakeup_load),
      .i_registered_0(cdb_bus_fp_qualified),
      .i_registered_1(cdb_bus_2_fp_qualified),
      .o_wakeup_0(fp_rs_wakeup_0),
      .o_wakeup_1(fp_rs_wakeup_1),
      .o_injected(fp_rs_early_load_injected)
  );
  assign fp_rs_cdb_0 = EARLY_LOAD_WAKEUP ? fp_rs_wakeup_0 : cdb_bus_fp_qualified;
  assign fp_rs_cdb_1 = EARLY_LOAD_WAKEUP ? fp_rs_wakeup_1 : cdb_bus_2_fp_qualified;
`ifndef SYNTHESIS
  // FP_RS's lanes carry the same valids as MEM_RS's, so the merges agree.
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (sc_check_armed && i_rst_n
`ifndef FORMAL
        && !$isunknown(fp_rs_early_load_injected)
`endif
        ) begin
      p_fp_early_load_matches_mem :
      assert (fp_rs_early_load_injected == mem_rs_early_load_injected);
    end
  end
`else
  logic unused_fp_rs_early_load_injected;
  assign unused_fp_rs_early_load_injected = fp_rs_early_load_injected;
`endif

  reservation_station #(
      .DEPTH(riscv_pkg::FpRsDepth),
      .FULL_COPIES(FP_FULL_COPIES),
      .HAS_SRC3(1'b1),
      // Capture ROB-done repair in the pending packet before insertion; resident
      // entries use CDB wakeup. Use the integrated formal environment, as in u_int_rs.
      .FORMAL_STANDALONE_ENV(1'b0),
      .ISSUE_REPAIR_BYPASS(1'b0),
      // Pipelined operations pass waiting engine operations; dependents of a
      // pipelined result issue on its forward wake.
      .DIVIDE_ISSUE_GATE(1'b1),
      .FP_ENGINE_GATE(1'b1),
      .FWD_WAKE(1'b1)
  ) u_fp_rs (
      .i_clk                      (i_clk),
      .i_rst_n                    (i_rst_n),
      .i_b2b_allow(int_b2b_allow_q),
      .i_dispatch                 (fp_rs_dispatch_to_rs),
      .i_dispatch_2               (fp_rs_dispatch_to_rs_2),
      // FP dispatch is single-slot, so alloc_idx_2 never selects a real allocation.
      // i_intent_1 follows the other stations' wiring.
      .i_intent_1                 (fp_rs_intent_1),
      .o_full                     (fp_full_flags),
      .o_full_for_2               (fp_rs_full_for_2_raw),
      .i_cdb                      (fp_rs_cdb_0),
      .i_cdb_2                    (fp_rs_cdb_1),
      .i_issue_cdb_valid          (fp_rs_cdb_0.valid),
      .i_issue_cdb_tag            (fp_rs_cdb_0.tag),
      .i_issue_cdb_2_valid        (fp_rs_cdb_1.valid),
      .i_issue_cdb_2_tag          (fp_rs_cdb_1.tag),
      // Repair is complete before dequeue; resident entries need only CDB snooping.
      .i_repair_valid_1           (1'b0),
      .i_repair_tag_1             ('0),
      .i_repair_value_1           ('0),
      .i_repair_valid_2           (1'b0),
      .i_repair_tag_2             ('0),
      .i_repair_value_2           ('0),
      .i_repair_valid_3           (1'b0),
      .i_repair_tag_3             ('0),
      .i_repair_value_3           ('0),
      .i_repair_valid_4           (1'b0),
      .i_repair_tag_4             ('0),
      .i_repair_value_4           ('0),
      .i_repair_valid_5           (1'b0),
      .i_repair_tag_5             ('0),
      .i_repair_value_5           ('0),
      .i_repair_valid_6           (1'b0),
      .i_repair_tag_6             ('0),
      .i_repair_value_6           ('0),
      .o_issue                    (fp_rs_issue_raw),
      .i_fu_ready                 (fp_rs_fu_ready),
      .i_divider_busy             (fp_engine_gate_busy),
      .i_fwd_wake_valid           (fp_fwd_wake_valid),
      .i_fwd_wake_tag             (fp_fwd_wake_tag),
      .i_fwd_value                (fp_fwd_value),
      .o_b2b_lane_valid           (),
        .o_b2b_lane_admitted(),
      .o_b2b_lane_tag             (),
      .o_issue_writes_cdb_hint    (),
      .o_branch_predicate_tag     (),
      .o_issue_is_jalr            (),
      .o_issue_staged             (fp_rs_issue_staged),
      .o_issue_2                  (),
      .i_fu_ready_2               (1'b0),
      .o_issue_2_staged           (),
      .o_issue_writes_cdb_hint_2  (),
`ifdef FROST_RVY
      .o_issue_shift_amount     (),
      .o_mem_bounds_pending     (),
`endif
      .o_issue_shift_amount_2     (),
      .o_next_issue_valid         (),
      .o_next_issue_is_sc         (),                        // unused: no SC ops in FP_RS
      .o_next_issue_needs_lq      (),
      .o_pre_issue_rob_tag        (),
      .o_pre_issue_rob_tags       (),
      .o_pre_issue_sel            (),
      .o_pre_issue_ready          (),
      .o_pre_issue_entry_tags     (),
      .i_pre_issue_raw_valid      ('0),
      .i_pre_issue_raw_tags       ('0),
      .o_pre_issue_needs_lq       (),
      .i_flush_en                 (speculative_flush_en),
      .i_flush_tag                (i_flush_tag),
      .i_rob_head_tag             (head_tag),
      .i_flush_all                (speculative_flush_all),
      .o_empty                    (fp_rs_empty_raw),
      .o_count                    (fp_rs_count_raw),
      .o_has_fp_store             (),
      .i_head_query_tag           (head_tag),
      .o_head_query_in_rs         (),
      .o_head_query_rs_ready      (),
      .o_head_query_in_stage2     (),
      .o_perf_two_ready_one_issued()
  );

  // Observation port: expose FP RS issue for testbench
  assign o_fp_rs_issue = fp_rs_issue_w;

  // ===========================================================================
  // ALU Shim: translate rs_issue_t -> ALU -> fu_complete_t
  // ===========================================================================
`ifdef FROST_RVY
  int_alu_shim #(
      .USE_SHIFT_AMOUNT_HINT(1'b1)
  ) u_alu_shim (
`else
  int_alu_shim u_alu_shim (
`endif
      .i_clk                  (i_clk),
      .i_rst_n                (i_rst_n),
      .i_rs_issue             (int_rs_issue_w),
      .i_issue_writes_cdb_hint(int_rs_issue_writes_cdb_hint),
`ifdef FROST_RVY
      .i_shift_amount_hint    (int_rs_issue_shift_amount),
`else
      .i_shift_amount_hint    (6'b0),
`endif
      .o_fu_complete          (alu_shim_out),
      .o_fu_busy              (alu_fu_busy)
  );

  // ===========================================================================
  // ALU CDB Adapter: result holding register between ALU and CDB arbiter
  // ===========================================================================
  // The input valids are formed from stage2 with the adapter capacity bits
  // last. With the ALU adapter idle, port 0's ready is the ready base, so its
  // result valid is stage2's packet with the CDB-write hint. The two-entry
  // ALU2 adapter takes a valid input while not full, which leaves its port-0
  // select as alu2_input_from_port0 at a high ready base; either port's ready
  // is then the ready base. The payload follows alu_result_via_alu2.
  logic alu_issue_staged_writes_cdb;
  logic alu2_issue_staged_writes_cdb;
  logic alu2_input_from_port0;
  assign alu_issue_staged_writes_cdb = int_rs_issue_staged && int_rs_issue_writes_cdb_hint;
  assign alu2_issue_staged_writes_cdb = int_rs_issue_2_staged && int_rs_issue_writes_cdb_hint_2;
  assign alu2_input_from_port0 = alu_adapter_result_pending && alu_issue_staged_writes_cdb &&
      !int_rs_issue_is_jalr && !int_rs_issue_2_staged;
  // Both ports' stage2 tags against the partial flush, selected like the
  // input valid's port: whenever the ALU2 adapter's input is valid,
  // alu2_input_from_port0 equals alu_result_via_alu2, which selects the tag.
  logic alu_issue_younger;
  logic alu2_issue_younger;
  logic alu2_input_younger;
  assign alu_issue_younger  = is_younger(int_rs_issue_raw.rob_tag, i_flush_tag, head_tag);
  assign alu2_issue_younger = is_younger(int_rs_issue_2_raw.rob_tag, i_flush_tag, head_tag);
  assign alu2_input_younger = alu2_input_from_port0 ? alu_issue_younger : alu2_issue_younger;
  always_comb begin
    alu_adapter_in = alu_shim_out;
    alu_adapter_in.valid  = !alu_adapter_result_pending && int_rs_issue_ready_base &&
        alu_issue_staged_writes_cdb;
    alu2_adapter_in = alu_result_via_alu2 ? alu_shim_out : alu2_shim_out;
    alu2_adapter_in.valid = !alu2_adapter_full && int_rs_issue_ready_base &&
        (alu2_input_from_port0 ? alu_issue_staged_writes_cdb : alu2_issue_staged_writes_cdb);
  end

  fu_cdb_adapter #(
      // Pending clears the adapter's input valid, so input-valid and pending are
      // mutually exclusive. The held-payload write enable can omit grant-refill
      // checks.
      .ALLOW_GRANT_REFILL_PAYLOAD_WRITE(1'b0)
  ) u_alu_adapter (
      .i_clk              (i_clk),
      .i_rst_n            (i_rst_n),
      .i_fu_result        (alu_adapter_in),
      .i_fu_result_younger(1'b0),
      .o_fu_complete      (alu_adapter_to_arbiter),
      .o_held_value       (alu_adapter_held_value),
      .i_grant            (o_cdb_grant[0]),
      .o_result_pending   (alu_adapter_result_pending),
      .o_result_full      (),
      .i_flush            (speculative_flush_all),
      .i_flush_en         (speculative_flush_en),
      .i_flush_tag        (i_flush_tag),
      .i_rob_head_tag     (head_tag)
  );

  // ===========================================================================
  // ALU2 Shim + CDB Adapter: second integer pipe.
  // Branch-class entries are steered to port 0 inside the INT RS, so this
  // pipe never resolves a branch and needs no branch_resolution tap.
  // ===========================================================================
  int_alu_shim #(
      .USE_SHIFT_AMOUNT_HINT(1'b1)
  ) u_alu2_shim (
      .i_clk                  (i_clk),
      .i_rst_n                (i_rst_n),
      .i_rs_issue             (int_rs_issue_2_w),
      .i_issue_writes_cdb_hint(int_rs_issue_writes_cdb_hint_2),
      .i_shift_amount_hint    (int_rs_issue_shift_amount_2),
      .o_fu_complete          (alu2_shim_out),
      .o_fu_busy              (alu2_fu_busy)
  );

  fu_cdb_adapter #(
      // Two-entry FIFO buffering on slot 7 so one held ALU2 result does not
      // stall port-1 issue or port-0 spill-to-ALU2 execution.
      .DEPTH(2),
      // The input tag follows the late port select; alu2_input_younger forms
      // the age compare from both ports' stage2 tags instead.
      .INPUT_YOUNGER_PRECOMPUTED(1'b1)
  ) u_alu2_adapter (
      .i_clk              (i_clk),
      .i_rst_n            (i_rst_n),
      .i_fu_result        (alu2_adapter_in),
      .i_fu_result_younger(alu2_input_younger),
      .o_fu_complete      (alu2_adapter_to_arbiter),
      .o_held_value       (alu2_adapter_held_value),
      .i_grant            (o_cdb_grant[riscv_pkg::FU_ALU2]),
      .o_result_pending   (alu2_adapter_result_pending),
      .o_result_full      (alu2_adapter_full),
      .i_flush            (speculative_flush_all),
      .i_flush_en         (speculative_flush_en),
      .i_flush_tag        (i_flush_tag),
      .i_rob_head_tag     (head_tag)
  );

`ifndef SYNTHESIS
  // A full adapter takes no input, which protects the ALU adapter's simplified
  // payload write enable and prevents overwriting a held second ALU2 result.
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (i_rst_n && sc_check_armed) begin
      p_alu_pending_blocks_payload_refill :
      assert (!(alu_adapter_result_pending && alu_adapter_in.valid));
      p_alu2_full_blocks_payload_refill :
      assert (!(alu2_adapter_full && alu2_adapter_in.valid));
    end
  end

  // Port 0 presents a CDB-writing result while the ALU adapter holds one only
  // through the ALU2 adapter, which then carries the whole port-0 packet and
  // nothing from port 1 (pure conditional branches emit alu_shim_out.valid==0).
  // alu_result_via_alu2 reads registered stage2/adapter state, and these checks
  // sample settled shim and adapter packets at the clock edge.
  always @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed) begin
      p_alu_held_result_presents_via_alu2 :
      assert (!(alu_adapter_result_pending && alu_shim_out.valid) || alu_result_via_alu2);
      if (alu_result_via_alu2) begin
        p_alu_redirect_port1_idle : assert (!alu2_shim_out.valid);
        p_alu_redirect_packet : assert (alu2_adapter_in == alu_shim_out);
      end
    end
  end

  // No entry retires while an ALU adapter still holds its result, so a late
  // broadcast cannot reach a reallocated tag. The ALU checks follow from the
  // held mask and the slot-2 gate above. The ALU2 checks rely on the producer
  // contracts (the ALU2 pipe takes no branch, so an ALU2 result is its
  // entry's only completion), which the wrapper's formal environment leaves
  // free (test-port results and branch updates), so they run in simulation
  // only.
  always @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed) begin
      p_alu_result_held_matches_adapter :
      assert (alu_result_held_q == (alu_adapter_result_pending ?
          (riscv_pkg::ReorderBufferDepth'(1) << alu_adapter_to_arbiter.tag) : '0));
      if (commit_bus.valid) begin
        p_commit_waits_for_held_alu_result :
        assert (!(alu_adapter_result_pending && alu_adapter_to_arbiter.tag == commit_bus.tag));
      end
      if (commit_bus_2.valid) begin
        p_commit_2_waits_for_held_alu_result :
        assert (!(alu_adapter_result_pending && alu_adapter_to_arbiter.tag == commit_bus_2.tag));
      end
`ifndef FORMAL
      if (commit_bus.valid) begin
        p_commit_waits_for_held_alu2_result :
        assert (!(alu2_adapter_result_pending && alu2_adapter_to_arbiter.tag == commit_bus.tag));
        p_commit_waits_for_held_alu2_slot1 :
        assert (!(alu2_adapter_full && u_alu2_adapter.slot1_result.tag == commit_bus.tag));
      end
      if (commit_bus_2.valid) begin
        p_commit_2_waits_for_held_alu2_result :
        assert (!(alu2_adapter_result_pending && alu2_adapter_to_arbiter.tag == commit_bus_2.tag));
        p_commit_2_waits_for_held_alu2_slot1 :
        assert (!(alu2_adapter_full && u_alu2_adapter.slot1_result.tag == commit_bus_2.tag));
      end
`endif
    end
  end
`endif

  // Back-to-back wakeup: an entry of INT_RS, MEM_RS or MUL_RS issued on one
  // of INT_RS's stage-2 lanes takes the ALU result of the packet in that
  // stage-2 register. Every consumer of a producer must take the same word,
  // the producer's ROB entry must stay live, and the producer's CDB broadcast
  // must carry that word. Each producer tag keeps the word from its first
  // capture until its broadcast or a flush that removes it. The rules
  // rs_b2b_wakeup assumes of the stations' environment are checked here too:
  // no CDB lane the three stations see carries the tag of either stage-2
  // packet, and no INT_RS dispatch reuses the tag in port 1's stage 2.
`ifndef SYNTHESIS
`ifndef FORMAL
  if (INT_B2B_WAKEUP) begin : gen_b2b_contract
    localparam int TagWidth = riscv_pkg::ReorderBufferTagWidth;
    // Issues that take each lane's result, on any station.
    wire lane_take_0 = (u_int_rs.issue_fire &&
                        (u_int_rs.issue_src1_b2b_0 || u_int_rs.issue_src2_b2b_0)) ||
                       (u_int_rs.issue_fire_2 &&
                        (u_int_rs.issue2_b2b_sel[0] || u_int_rs.issue2_b2b_sel[2])) ||
                       (u_mem_rs.issue_fire &&
                        (u_mem_rs.issue_src1_b2b_0 || u_mem_rs.issue_src2_b2b_0)) ||
                       (u_mul_rs.issue_fire &&
                        (u_mul_rs.issue_src1_b2b_0 || u_mul_rs.issue_src2_b2b_0));
    wire lane_take_1 = (u_int_rs.issue_fire &&
                        (u_int_rs.issue_src1_b2b_1 || u_int_rs.issue_src2_b2b_1)) ||
                       (u_int_rs.issue_fire_2 &&
                        (u_int_rs.issue2_b2b_sel[1] || u_int_rs.issue2_b2b_sel[3])) ||
                       (u_mem_rs.issue_fire &&
                        (u_mem_rs.issue_src1_b2b_1 || u_mem_rs.issue_src2_b2b_1)) ||
                       (u_mul_rs.issue_fire &&
                        (u_mul_rs.issue_src1_b2b_1 || u_mul_rs.issue_src2_b2b_1));
    function automatic logic staged_tag(input riscv_pkg::cdb_broadcast_t lane);
      staged_tag = lane.valid &&
          ((int_rs_issue_staged && lane.tag == int_rs_issue_raw.rob_tag) ||
           (int_rs_issue_2_staged && lane.tag == int_rs_issue_2_raw.rob_tag));
    endfunction
    always_ff @(posedge i_clk) begin
      if (i_rst_n && sc_check_armed) begin
        if (staged_tag(int_rs_cdb_0) || staged_tag(int_rs_cdb_1) ||
            (MemB2b && (staged_tag(mem_rs_cdb_0) || staged_tag(mem_rs_cdb_1))) ||
            (MulB2b && (staged_tag(mul_rs_cdb_0) || staged_tag(mul_rs_cdb_1))))
          $error("%m: a CDB lane carries the tag of an INT_RS stage-2 packet");
        if (!speculative_flush_all && !speculative_flush_en && int_rs_issue_2_staged &&
            ((int_rs_dispatch_valid && int_rs_dispatch.rob_tag == int_rs_issue_2_raw.rob_tag) ||
             (int_rs_dispatch_valid_2 && int_rs_dispatch_2.rob_tag == int_rs_issue_2_raw.rob_tag)))
          $error("%m: INT_RS dispatch reuses the tag in port 1's stage 2");
      end
    end
    for (genvar k = 0; k < riscv_pkg::ReorderBufferDepth; k++) begin : gen_tag
      wire [TagWidth-1:0] tag = TagWidth'(k);
      wire killed = speculative_flush_all ||
          (speculative_flush_en && is_younger(tag, i_flush_tag, head_tag));
      wire take_0 = lane_take_0 && int_rs_issue_raw.rob_tag == tag;
      wire take_1 = lane_take_1 && int_rs_issue_2_raw.rob_tag == tag;
      wire [riscv_pkg::ValW-1:0] word = take_0 ? alu_shim_out.value : alu2_shim_out.value;
      wire bus0 = cdb_bus_valid && cdb_bus.tag == tag;
      wire bus1 = cdb_bus_2_valid && cdb_bus_2.tag == tag;
      logic offer_q;
      logic [riscv_pkg::ValW-1:0] word_q;
      always_ff @(posedge i_clk) begin
        if (!i_rst_n) begin
          offer_q <= 1'b0;
        end else begin
          if (sc_check_armed) begin
            if (take_0 && take_1) $error("%m: tag %0d takes both back-to-back lanes", tag);
            if (offer_q && (take_0 || take_1) && word != word_q)
              $error("%m: tag %0d forwarded %h after %h", tag, word, word_q);
            if (offer_q && !killed) begin
              if (!rob_entry_valid[tag])
                $error("%m: forwarded tag %0d left the ROB before its broadcast", tag);
              if (bus0 && cdb_bus.value != word_q)
                $error("%m: tag %0d broadcast %h after forwarding %h", tag, cdb_bus.value, word_q);
              if (bus1 && cdb_bus_2.value != word_q)
                $error("%m: tag %0d broadcast %h after forwarding %h", tag, cdb_bus_2.value,
                       word_q);
            end
          end
          if (killed || bus0 || bus1) begin
            offer_q <= 1'b0;
          end else if (take_0 || take_1) begin
            offer_q <= 1'b1;
            if (!offer_q) word_q <= word;
          end
        end
      end
    end
  end
`endif
`endif

  // ===========================================================================
  // MUL/DIV Shim: translate rs_issue_t -> multiplier/divider -> fu_complete_t
  // ===========================================================================
  int_muldiv_shim #(
      .DIRECT_MUL(1'b1),
      .VECTOR    (VECTOR),
      .VLEN      (VLEN)
  ) u_muldiv_shim (
      .i_clk             (i_clk),
      .i_rst_n           (i_rst_n),
      .i_rs_issue        (mul_rs_issue_w),
      .o_mul_fu_complete (mul_shim_out),
      .o_div_fu_complete (div_shim_out),
      .o_vcfg_fu_complete(vcfg_shim_out),
      .o_vcfg_record     (vcfg_shim_record),
      .o_mul_is_cl       (mul_shim_is_cl),
      .o_mul_next_tag    (mul_shim_next_tag),
      .o_fu_busy         (muldiv_busy),
      .o_div_busy        (div_busy),
      .i_flush           (speculative_flush_all),
      .i_flush_en        (speculative_flush_en),
      .i_flush_tag       (i_flush_tag),
      .i_rob_head_tag    (head_tags[2]),
      .i_mul_accepted    (mul_result_accepted),
      .i_div_accepted    (div_result_accepted),
      .i_vcfg_accepted   (vcfg_result_accepted)
  );

  // ===========================================================================
  // Vector-config CDB adapter (slot 5) and per-tag side record (VECTOR)
  // ===========================================================================
  // The record of a ROB tag is written when its result moves into the
  // adapter and read when that tag commits. A squashed instruction's record
  // is never read: its tag's next allocation completes, and so rewrites the
  // record, before it can commit. tag_is_vcfg marks the entries allocated as
  // vector-config instructions.
  if (VECTOR) begin : gen_vcfg_path
    fu_cdb_adapter #(
        .ALLOW_GRANT_REFILL(1'b0),
        .REGISTER_OUTPUT(1'b1)
    ) u_vcfg_adapter (
        .i_clk              (i_clk),
        .i_rst_n            (i_rst_n),
        .i_fu_result        (vcfg_shim_out),
        .i_fu_result_younger(1'b0),
        .o_fu_complete      (vcfg_adapter_to_arbiter),
        .o_held_value       (),
        .i_grant            (o_cdb_grant[riscv_pkg::FU_FP_MUL]),
        .o_result_pending   (vcfg_adapter_result_pending),
        .o_result_full      (),
        .i_flush            (speculative_flush_all),
        .i_flush_en         (speculative_flush_en),
        .i_flush_tag        (i_flush_tag),
        .i_rob_head_tag     (head_tag)
    );
    // Plain vectors: native Yosys drops the array dimension of a variable
    // declared with a packed struct type. Store the four Zvvm bits in a
    // separate array only for configurations with upper vtype fields.
    localparam int unsigned VcfgBaseBits = 1 + 8 + 1 + 16 + 16;
    logic [VcfgBaseBits-1:0] vcfg_record_q[riscv_pkg::ReorderBufferDepth];
    logic [riscv_pkg::ReorderBufferDepth-1:0] tag_is_vcfg_q;
    logic [3:0] commit_zvvm;
    always_ff @(posedge i_clk) begin
      if (vcfg_result_accepted)
        vcfg_record_q[vcfg_shim_record.tag] <= {
          vcfg_shim_record.vill,
          vcfg_shim_record.vtype,
          vcfg_shim_record.rs1_x0,
          vcfg_shim_record.vlmax,
          vcfg_shim_record.vl
        };
      if (i_alloc_req.alloc_valid && o_alloc_resp.alloc_ready)
        tag_is_vcfg_q[o_alloc_resp.alloc_tag] <= i_alloc_req.is_vcfg;
      if (i_alloc_req_2.alloc_valid && o_alloc_resp_2.alloc_ready)
        tag_is_vcfg_q[o_alloc_resp_2.alloc_tag] <= i_alloc_req_2.is_vcfg;
    end
    if (riscv_pkg::zvvm_state_enabled(VECTOR, VLEN)) begin : gen_vcfg_zvvm
      logic [3:0] vcfg_zvvm_q[riscv_pkg::ReorderBufferDepth];
      always_ff @(posedge i_clk) begin
        if (vcfg_result_accepted)
          vcfg_zvvm_q[vcfg_shim_record.tag] <= {
            vcfg_shim_record.written,
            vcfg_shim_record.bs,
            vcfg_shim_record.altfmt_a,
            vcfg_shim_record.altfmt_b
          };
      end
      assign commit_zvvm = vcfg_zvvm_q[o_commit.tag];
    end else begin : gen_no_vcfg_zvvm
      assign commit_zvvm = 4'b0;
    end
    logic [VcfgBaseBits-1:0] commit_base;
    assign commit_base = vcfg_record_q[o_commit.tag];
    always_comb begin
      o_vcfg_commit.valid = o_commit.valid && tag_is_vcfg_q[o_commit.tag] && !o_commit.exception;
      o_vcfg_commit.vill = commit_base[41];
      o_vcfg_commit.vtype = commit_base[40:33];
      o_vcfg_commit.written = commit_zvvm[3];
      o_vcfg_commit.bs = commit_zvvm[2];
      o_vcfg_commit.altfmt_a = commit_zvvm[1];
      o_vcfg_commit.altfmt_b = commit_zvvm[0];
      // rd = x0 leaves dest_valid clear.
      o_vcfg_commit.keep = commit_base[32] && !o_commit.dest_valid && !commit_base[41];
      o_vcfg_commit.vlmax = commit_base[31:16];
      o_vcfg_commit.vl = commit_base[15:0];
    end
  end else begin : gen_no_vcfg_path
    assign vcfg_adapter_to_arbiter = '0;
    assign vcfg_adapter_result_pending = 1'b0;
    assign o_vcfg_commit = '0;
  end

  // ===========================================================================
  // MUL CDB Adapter: result pass-through -> CDB arbiter slot 1
  // ===========================================================================
  // MUL always wins lane 0 unless full flush discards its result on the same
  // edge, so adapter pending state is unreachable.
  fu_cdb_adapter #(
      .ALLOW_GRANT_REFILL(1'b0),
      .ALWAYS_GRANTED(1'b1)
  ) u_mul_adapter (
      .i_clk              (i_clk),
      .i_rst_n            (i_rst_n),
      .i_fu_result        (mul_shim_out),
      .i_fu_result_younger(1'b0),
      .o_fu_complete      (mul_adapter_to_arbiter),
      .o_held_value       (),
      .i_grant            (o_cdb_grant[1]),
      .o_result_pending   (mul_adapter_result_pending),
      .o_result_full      (),
      .i_flush            (speculative_flush_all),
      .i_flush_en         (speculative_flush_en),
      .i_flush_tag        (i_flush_tag),
      .i_rob_head_tag     (head_tag)
  );

  // ===========================================================================
  // DIV CDB Adapter: result holding register -> CDB arbiter slot 2
  // ===========================================================================
  fu_cdb_adapter #(
      .ALLOW_GRANT_REFILL(1'b0),
      .REGISTER_OUTPUT(1'b1)
  ) u_div_adapter (
      .i_clk              (i_clk),
      .i_rst_n            (i_rst_n),
      .i_fu_result        (div_shim_out),
      .i_fu_result_younger(1'b0),
      .o_fu_complete      (div_adapter_to_arbiter),
      .o_held_value       (),
      .i_grant            (o_cdb_grant[2]),
      .o_result_pending   (div_adapter_result_pending),
      .o_result_full      (),
      .i_flush            (speculative_flush_all),
      .i_flush_en         (speculative_flush_en),
      .i_flush_tag        (i_flush_tag),
      .i_rob_head_tag     (head_tag)
  );

  // ===========================================================================
  // Load Queue: Allocation from Dispatch
  // ===========================================================================
  // The ROB drains older accesses before retiring FENCE. On a strict
  // Normal port or a platform with a second writer, the LQ must also keep
  // younger loads from sampling memory early across read fences, LR.aq/aqrl,
  // and SC.aqrl (AMOs use older_amo_dep). Include input successors
  // conservatively for FIOM. Svinval also uses is_fence, with a CSR opcode.
  logic read_fence_valid;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] read_fence_tag;
  if (!CACHE_NORMAL_MEMORY || NORMAL_MEMORY_WRITER) begin : gen_read_fences
    function automatic logic orders_reads(input riscv_pkg::reorder_buffer_alloc_req_t req);
      orders_reads = (req.is_fence && req.insn_bits[6:0] == riscv_pkg::OPC_MISC_MEM &&
          (|req.insn_bits[27:24]) && (req.insn_bits[23] || req.insn_bits[21])) ||
          (req.insn_bits[26] && (req.is_lr || (req.is_sc && req.insn_bits[25])));
    endfunction

    // Both dispatch lanes write on the same edge as the ROB. Its valid
    // bits handle retirement, recovery and reset, including tag reuse.
    logic [riscv_pkg::ReorderBufferDepth-1:0] orders_reads_q;
    always_ff @(posedge i_clk) begin
      if (i_alloc_req.alloc_valid && o_alloc_resp.alloc_ready)
        orders_reads_q[o_alloc_resp.alloc_tag] <= orders_reads(i_alloc_req);
      if (i_alloc_req_2.alloc_valid && o_alloc_resp_2.alloc_ready)
        orders_reads_q[o_alloc_resp_2.alloc_tag] <= orders_reads(i_alloc_req_2);
    end
    // Only the oldest fence matters. Prefer live tags from head to
    // the end of the ROB, then wrap and take the lowest remaining tag.
    localparam int unsigned Entries = riscv_pkg::ReorderBufferDepth;
    logic [Entries-1:0] live, before_wrap, candidates, oldest;
    assign live = orders_reads_q & rob_entry_valid;
    assign before_wrap = live & ({Entries{1'b1}} << head_tag);
    assign candidates = |before_wrap ? before_wrap : live;
    assign oldest = candidates & (~candidates + 1'b1);
    assign read_fence_valid = |live;
    always_comb begin
      read_fence_tag = '0;
      for (int unsigned t = 0; t < Entries; t++) begin
        if (oldest[t]) read_fence_tag |= riscv_pkg::ReorderBufferTagWidth'(t);
      end
    end
  end else begin : gen_private_normal
    assign read_fence_valid = 1'b0;
    assign read_fence_tag = '0;
  end

  // Build either slot's LQ allocation from its routed MEM_RS packet.
  function automatic riscv_pkg::lq_alloc_req_t make_lq_alloc(
      input logic valid_routed, input riscv_pkg::rs_dispatch_t dispatch);
    riscv_pkg::lq_alloc_req_t r;
    begin
      r.valid = valid_routed && dispatch.mem_needs_lq;
      r.rob_tag = dispatch.rob_tag;
      r.is_fp = dispatch.is_fp_mem;
      r.size = dispatch.mem_size;
      r.sign_ext = dispatch.mem_signed;
      r.is_lr = dispatch.op == riscv_pkg::LR;
      r.is_amo   = (dispatch.op == riscv_pkg::AMOSWAP)
                || (dispatch.op == riscv_pkg::AMOADD)
                || (dispatch.op == riscv_pkg::AMOXOR)
                || (dispatch.op == riscv_pkg::AMOAND)
                || (dispatch.op == riscv_pkg::AMOOR)
                || (dispatch.op == riscv_pkg::AMOMIN)
                || (dispatch.op == riscv_pkg::AMOMAX)
                || (dispatch.op == riscv_pkg::AMOMINU)
                || (dispatch.op == riscv_pkg::AMOMAXU);
      r.amo_op = dispatch.op;
      make_lq_alloc = r;
    end
  endfunction

  riscv_pkg::lq_alloc_req_t lq_alloc_req;
  riscv_pkg::lq_alloc_req_t lq_alloc_req_2;
  always_comb begin
    lq_alloc_req   = make_lq_alloc(mem_rs_dispatch_valid, mem_rs_dispatch);
    // Slot-2 LQ alloc derived from slot-2's mem_rs_dispatch packet; valid when
    // slot-2 is a load.
    lq_alloc_req_2 = make_lq_alloc(mem_rs_dispatch_valid_2, mem_rs_dispatch_2);
  end

  // ===========================================================================
  // Load Queue: Address Update from MEM_RS Issue
  // ===========================================================================
  logic [riscv_pkg::XLEN-1:0] lq_effective_addr;
  // Keep the full AGU address for xtval. The LQ checks PMA and alignment
  // before launch, so downstream decodes see only in-map addresses.
  assign lq_effective_addr = mem_rs_issue_base + o_mem_rs_issue.imm;

  // MMIO detection: only the zero-extended 01 address quadrant
  // [0x4000_0000, 0x8000_0000). Upper DDR addresses can have the same low
  // quadrant bits and must remain cached accesses.
  logic lq_addr_is_mmio;
  assign lq_addr_is_mmio = riscv_pkg::pma_device_quadrant(lq_effective_addr);

  riscv_pkg::lq_addr_update_t lq_addr_update;
  always_comb begin
    lq_addr_update.valid   = mem_rs_next_issue_valid && mem_rs_next_issue_needs_lq &&
                              mem_rs_fu_ready_base;
    lq_addr_update.rob_tag = o_mem_rs_issue.rob_tag;
    lq_addr_update.address = lq_effective_addr;
    lq_addr_update.is_mmio = lq_addr_is_mmio;
    // Translation-stage faults arrive only from the data MMU; this
    // untranslated producer never faults (the LQ's own staged checks do).
    // RVY: an access its authorising capability refuses is parked as a
    // fault with its address and never launches; the parked fault outranks
    // the LQ's PMA and alignment checks, and its cause becomes the CHERI
    // fault where the MEM adapter's result enters the CDB arbiter
    // (rvy_mem_cheri_hit).
    // A capability load that is misaligned or outside pma_cap_ok parks the
    // same way and keeps the load access fault.
    lq_addr_update.fault_kind = (riscv_pkg::RVY && mem_iss_refused) ?
        riscv_pkg::DFAULT_ACCESS : riscv_pkg::DFAULT_NONE;
    lq_addr_update.amo_rs2 = o_mem_rs_issue.src2_value[riscv_pkg::XLEN-1:0];
  end

  // LQ packet and look-ahead signals. Inactive translation uses MEM_RS.
  // Active translation uses the DMMU S2 packet and the tag from a surviving
  // S1 operation or live issue. Packet valid qualifies the registered match.
  riscv_pkg::lq_addr_update_t lq_addr_update_final;
  logic dmmu_out_pbmt_io;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] dmmu_pre_rob_tag;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] mem_rs_pre_issue_rob_tag_final;
  logic mem_rs_pre_issue_needs_lq_final;
  logic pre_issue_direct;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] pre_issue_direct_tag;

  // ===========================================================================
  // Load Queue Instance
  // ===========================================================================
`endif
  load_queue #(
      .CACHE_NORMAL_MEMORY(CACHE_NORMAL_MEMORY),
      .STORE_STRB_PMA_CHECKED(1'b1),

`ifdef L0_STORE_BOUNDARY_PROOF
      .MEM_RESPONSE_ERRORS(1'b1)
  ) u_lq (
`else
      .MEM_RESPONSE_ERRORS(MEM_RESPONSE_ERRORS),
      .CACHE_UNCACHED_DATA(!MEM_RESPONSE_ERRORS),
      .PREISSUE_CANDIDATES(EARLY_LOAD_WAKEUP),
      .PREISSUE_SEL_WIDTH(3),
      .PREISSUE_READY_PICK(EARLY_LOAD_WAKEUP),
      .PREISSUE_READY_ONEHOT(1'b1),
      .PREISSUE_RS_DEPTH(riscv_pkg::MemRsDepth),
      .L0_CACHE_DEPTH(L0_CACHE_DEPTH),
      .L0_STORE_INDEX_IN(1'b1),
      .L0_STORE_DEFER(L0_STORE_DEFER),
      .PREPARE_LOAD_WHILE_BUSY(PREPARE_LOAD_WHILE_BUSY),
      .PROBE_LAUNCH(LQ_PROBE_LAUNCH),
      .CACHED_TIER_EN(CACHED_TIER_EN),
      .CACHED_BASE(CACHED_BASE),
      .CACHED_SIZE_BYTES(CACHED_SIZE_BYTES),
      .ENABLE_SQ_FORWARD_FAST_PATH(1'b1),
      .REGISTERED_SECTOR_MATCH(REGISTERED_SECTOR_MATCH),
      .VECTOR(VECTOR)
  ) u_lq (
      .i_coherent_cut_hold(i_coherent_cut_hold),
      .i_coherent_cut_addr(i_coh_admit_addr),
      .i_coherent_cut_capture_addr(i_coh_cut_capture_addr),
      .i_coherent_block_valid(i_coherent_block_valid),
      .i_coherent_block_word_mask(i_coherent_block_word_mask),
      .i_coherent_block_addr(i_coherent_block_addr),
      .i_coherent_store_push(i_coherent_store_push),
      .i_coherent_store_push_addr(i_coherent_store_push_addr),
      .i_coherent_atomic_live(i_coherent_atomic_live),
      .i_coherent_atomic_protected(i_coherent_atomic_protected),
      .o_coherent_arm_valid(coherent_amo_arm),
      .o_coherent_arm_tag(coherent_amo_arm_tag),
      .o_coherent_read_kind(o_coherent_read_kind),
      .o_coherent_read_tag(o_coherent_read_tag),
      .o_coherent_write_tag(o_coherent_amo_write_tag),
      .o_reservation_size(o_coherent_reservation_size),
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),

      // Allocation (from dispatch)
      .i_alloc(lq_alloc_req),
      .i_alloc_cap(rvy_alloc_cap),
      .i_alloc_cap_2(rvy_alloc_cap_2),
      .i_addr_update_yauth(lq_addr_update_yauth),
      .i_addr_update_store_hi_tag(lq_addr_update_store_hi_tag),
      .o_sq_check_cap(lq_sq_check_cap),
      .i_alloc_2(lq_alloc_req_2),
      .o_full(lq_full_exact),
      .o_full_for_2(lq_full_for_2_exact),
      .o_dispatch_full(o_lq_full),
      .o_dispatch_full_for_2(o_lq_full_for_2),

      // Address update (from MEM_RS issue; under active translation it is
      // the data MMU's S2 packet: a PA, or the VA with a fault)
      .i_addr_update(lq_addr_update_final),
      .i_addr_update_pbmt_io(lq_translate && dmmu_out_pbmt_io),
      .i_vmt(i_vmt),

      // The look-ahead tag precedes each valid address-update packet by one
      // cycle. Active translation selects a surviving S1 tag or live issue tag.
      .i_pre_issue_rob_tag(mem_rs_pre_issue_rob_tag_final),
      .i_pre_issue_rob_tags(mem_rs_pre_issue_rob_tags_final),
      .i_pre_issue_sel(mem_rs_pre_issue_sel),
      .i_pre_issue_needs_lq(mem_rs_pre_issue_needs_lq_final),
      // A held load and the MMU share the direct port. In ready-pick mode
      // the candidate tags above feed only simulation checks.
      .i_pre_issue_ready(mem_rs_pre_issue_ready),
      .i_pre_issue_entry_tags(mem_rs_pre_issue_entry_tags),
      .i_pre_issue_direct(pre_issue_direct),
      .i_pre_issue_direct_tag(pre_issue_direct_tag),

      // SQ disambiguation (internal wiring to store_queue)
      .o_sq_check_valid          (sq_check_valid),
      .o_sq_check_capture_valid  (sq_check_capture_valid),
      .o_sq_check_result_ready   (sq_check_result_ready),
      .o_sq_check_addr           (sq_check_addr),
      .o_sq_check_addr_b         (sq_check_addr_b),
      .o_sq_check_addr_c         (sq_check_addr_c),
      .o_sq_check_addr_d         (sq_check_addr_d),
      .o_sq_check_rob_tag        (sq_check_rob_tag),
      .o_sq_check_size           (sq_check_size),
      .i_sq_all_older_addrs_known(sq_all_older_addrs_known),
      .i_sq_forward              (sq_forward),

      // Memory interface (external)
      .o_mem_read_en(o_lq_mem_read_en),
      .o_mem_addr_valid(o_lq_mem_addr_valid),
      .o_mem_read_addr(o_lq_mem_read_addr),
      .o_mem_read_size(o_lq_mem_read_size),
      .o_mem_read_cap(o_lq_mem_read_cap),
      .o_mem_read_id(o_lq_mem_read_id),
      .o_mem_read_no_merge(o_lq_mem_read_no_merge),
      .o_mem_read_is_mmio(o_lq_mem_read_is_mmio),
      .i_mem_read_data(i_lq_mem_read_data),
      .i_mem_read_hi(i_lq_mem_read_hi),
      .i_mem_read_ctag(i_lq_mem_read_ctag),
      .i_mem_read_valid(i_lq_mem_read_valid),
      .i_mem_read_error(i_lq_mem_read_error),
      .i_mem_read_is_cached(i_lq_mem_read_is_cached),
      .i_mem_read_id(i_lq_mem_read_id),
      // Keep the exact router Q separate from the composite busy expression:
      // full-flush bookkeeping uses it to distinguish a canceled staged read
      // from an accepted read whose stale response is still owed.
      .i_mem_request_pending(i_lq_mem_request_pending),
      // AMO writes share the load port. Block younger loads and L0 hits through
      // AMO completion to avoid stale data. Cached stores hold busy throughout
      // their variable-latency handshake.
      // Cover every router write-busy term so read handoff cannot overlap a busy
      // write port. The router's one-entry hold is reserved for device reads.
      .i_mem_bus_busy  (o_sq_mem_write_en || o_amo_mem_write_en || i_backend_recovery_hold ||
                        i_slow_write_inflight || i_uncached_read_busy || i_lq_mem_request_pending),
      // Allow L0 hits and SQ-probe load launches during a plain cached store
      // drain (non-SC, non-cbo.zero): cached stores target the coherent tier
      // rather than the L0/uncached bus and remain in SQ disambiguation until
      // accepted.
      .i_l0_hit_allowed(CACHE_NORMAL_MEMORY &&
          !((o_sq_mem_write_en && !normal_write_buffered &&
             !(o_sq_mem_write_is_cached && !o_coherent_write_sc && !o_coherent_write_zero)) ||
            o_amo_mem_write_en || i_backend_recovery_hold || i_lq_mem_request_pending)),
      .i_cached_resp_held(i_cached_read_held),

      // CDB result (to MEM adapter; back-pressured when SC or store uses the slot)
      .o_fu_complete(lq_fu_complete),
      .o_fu_complete_bus_error(lq_fu_complete_bus_error),
      .o_fu_complete_staged(lq_fu_complete_staged),
      .o_fu_complete_tag_next(lq_fu_complete_tag_next),
      .o_fu_complete_tag_fire(lq_fu_complete_tag_fire),
      .o_fu_complete_tag_fired(lq_fu_complete_tag_fired),
      // Unused by the LQ but kept for Vivado mapping stability; see the
      // i_adapter_result_pending port comment in load_queue.sv before
      // removing it.
      .i_adapter_result_pending(mem_adapter_result_pending || sc_fu_complete_reg.valid ||
                                store_misalign_issue ||
                                store_misalign_fu_complete_reg.valid),
      .i_result_accepted(lq_result_accepted),

      // ROB ordering for MMIO and read fences
      .i_rob_head_tag(head_tags[3]),
      .i_read_fence_valid(read_fence_valid),
      .i_read_fence_tag(read_fence_tag),

      // Reservation register (LR/SC)
      .o_reservation_valid           (lq_reservation_valid),
      .o_reservation_addr            (lq_reservation_addr),
      .i_sc_clear_reservation        (sc_clear_reservation),
      .i_reservation_snoop_invalidate(reservation_snoop_invalidate),

      // SQ empty / committed-empty (for issue gating)
      .i_sq_empty(lq_sq_empty),
      .i_sq_exclude_live(sq_exclude_live),
      .i_sq_exclude_single(sq_exclude_single),
      .i_sq_exclude_key(sq_exclude_key),
      .i_wbuf_present_a(wbuf_exclude_present_a),
      .i_wbuf_present_b(wbuf_exclude_present_b),
      .i_wbuf_block(wbuf_exclude_block),
      .i_wbuf_fill_veto(wbuf_fill_veto),
`ifdef WBUF_FILL_VETO_PROOF
      .i_f_held_beat(f_held_beat),
`endif
      // Use the existing drain interlock for both AMO selection and launch.
      // The trap unit sees the actual drain status and can still take entry.
      .i_sq_committed_empty(sq_committed_empty_lq && !i_atomic_start_hold),
      .i_trap_misaligned_accesses(i_trap_misaligned_accesses),

      // AMO memory write interface
      .o_amo_mem_write_en(o_amo_mem_write_en),
      .o_amo_mem_write_addr(o_amo_mem_write_addr),
      .o_amo_mem_write_data(o_amo_mem_write_data),
      .o_amo_mem_write_is_dword(o_amo_mem_write_is_dword),
      .o_amo_mem_write_is_cached(o_amo_mem_write_is_cached),
      .o_amo_mem_write_cap(o_amo_mem_write_cap),
      .o_amo_mem_write_hi(o_amo_mem_write_hi),
      .o_amo_mem_write_ctag(o_amo_mem_write_ctag),
      .i_amo_mem_write_done(i_amo_mem_write_done),
      .i_amo_mem_write_error(i_amo_mem_write_error),

      // L0 cache invalidation (from SQ)
`endif
`ifdef L0_STORE_BOUNDARY_PROOF
      .i_cache_invalidate_valid(sq_cache_invalidate_valid),
      .i_cache_invalidate_addr(sq_cache_invalidate_addr),
      .i_cache_invalidate_index_lo(sq_cache_invalidate_index_lo),
      .i_cache_invalidate_block(sq_cache_invalidate_block),
      .i_cache_store_data(o_sq_mem_write_data),
      .i_cache_store_strb(sq_cache_store_writethrough ? o_sq_mem_write_byte_en : '0),
`else
      // The router port's write beat (a drain or the SQ's own write) with its
      // registered write-through PMA or plain cached class (the proof above
      // checks the STORE_WBUF=0 write-through wiring, where both come from
      // the SQ).
      .i_cache_invalidate_valid(l0_inv_valid),
      .i_cache_invalidate_addr(sq_cache_invalidate_addr),
      .i_cache_drain(wbuf_drain_write),
      .i_cache_drain_addr(wbuf_drain_addr),
      .i_cache_invalidate_index_lo(l0_inv_index_lo),
      .i_cache_invalidate_block(l0_inv_block),
      .i_cache_invalidate_cap(riscv_pkg::RVY && o_sq_mem_write_cap),
      .i_cache_store_data(o_sq_mem_write_data),
      .i_cache_store_strb(l0_store_update ? o_sq_mem_write_byte_en : '0),
`endif

`ifdef L0_STORE_BOUNDARY_PROOF
      .o_port_valid, .o_port_addr, .o_port_block, .o_port_data, .o_port_strb(effective_store_strb)
  );
  store_queue u_sq (
`else
      .i_sc_fault_valid(normal_sc_rejected),
      .i_sc_fault_addr(normal_sc_addr_q),
      .i_vec_inval_valid(i_vec_inval_valid),
      .i_vec_inval_addr(i_vec_inval_addr),
      // DMA coherence (lq_coherence_port)
      .i_coh_inval_valid(coh_lq_inval_valid),
      .i_coh_inval_addr(coh_lq_inval_addr),
      .i_coh_block_valid(coh_lq_block_valid),
      .i_coh_block_addr(coh_lq_block_addr),
      .i_coh_admit_pulse(coh_lq_admit_pulse),
      .i_coh_query_addr(coh_lq_query_addr),
      .o_coh_query_busy(coh_lq_query_busy),
      .o_coh_query_held(coh_lq_query_held),
      .o_coh_observe_valid(coh_observe_valid),
      .o_coh_observe_rob_tag(coh_observe_rob_tag),
      .o_coh_observe_addr(coh_observe_addr),

      // Flush
      .i_flush_en(lq_partial_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_flush_all(speculative_flush_all),
      .i_full_flush(full_flush_all),
      .i_early_recovery_flush(i_early_recovery_flush),

      // Status
      .o_empty(lq_empty_exact),
      .o_dispatch_empty(o_lq_empty),
      .o_count(lq_count_exact),
      .o_dispatch_count(o_lq_count),

      // L0 cache profile pulses
      .o_l0_hit(lq_l0_hit),
      .o_l0_fill(lq_l0_fill),
      .o_mem_outstanding(lq_mem_outstanding),

      // Head-load sub-bucket diagnostics
      .o_head_load_addr_pending(lq_head_load_addr_pending),
      .o_head_load_sq_disambig (lq_head_load_sq_disambig),
      .o_head_load_bus_blocked (lq_head_load_bus_blocked),
      .o_head_load_cdb_wait    (lq_head_load_cdb_wait),
      .o_head_load_post_lq     (lq_head_load_post_lq),

      // bus_blocked sub-bucket decomposition
      .o_head_load_bb_bus_busy         (lq_head_load_bb_bus_busy),
      .o_mem_launch_blocked            (lq_mem_launch_blocked),
      .o_head_load_bb_sq_wait          (lq_head_load_bb_sq_wait),
      .o_head_load_bb_staging          (lq_head_load_bb_staging),
      .o_head_load_bbs_other_in_staging(lq_head_load_bbs_other_in_staging),
      .o_head_load_bbs_launch_gated    (lq_head_load_bbs_launch_gated),
      .o_head_load_bbs_capture_gap     (lq_head_load_bbs_capture_gap)
  );

  // ===========================================================================
  // MEM CDB Adapter: result pass-through -> CDB arbiter slot 3
  // ===========================================================================
  // Only MUL outranks MEM on the two-lane bus. MEM always wins a grant unless
  // full flush discards it, so pending state is unreachable.
  fu_cdb_adapter #(
      .ALLOW_GRANT_REFILL(1'b0),
      .ALWAYS_GRANTED(1'b1),
      .INPUT_YOUNGER_PRECOMPUTED(1'b1)
  ) u_mem_adapter (
      .i_clk              (i_clk),
      .i_rst_n            (i_rst_n),
      .i_fu_result        (mem_filtered_to_adapter),
      // Every remaining valid input is already not younger on a partial flush.
      .i_fu_result_younger(1'b0),
      .o_fu_complete      (mem_adapter_to_arbiter),
      .o_held_value       (),
      .i_grant            (o_cdb_grant[3]),
      .o_result_pending   (mem_adapter_result_pending),
      .o_result_full      (),
      .i_flush            (speculative_flush_all),
      .i_flush_en         (speculative_flush_en),
      .i_flush_tag        (i_flush_tag),
      .i_rob_head_tag     (head_tag)
  );

  // ===========================================================================
  // Store Queue: Allocation from Dispatch
  // ===========================================================================
  // Build either slot's SQ allocation with the address invalid.
  // sq_early_addr_pipeline supplies it a cycle later when the base is ready;
  // otherwise it waits for operand repair or MEM_RS issue.
  // A Zicbom op's kind; the SQ uses it only on Zicbom entries.
  function automatic riscv_pkg::cmo_kind_e cmo_kind_of(input riscv_pkg::instr_op_e op);
    cmo_kind_of = (op == riscv_pkg::CBO_CLEAN) ? riscv_pkg::CMO_CLEAN :
        (op == riscv_pkg::CBO_FLUSH) ? riscv_pkg::CMO_FLUSH : riscv_pkg::CMO_INVAL;
  endfunction
  function automatic riscv_pkg::sq_alloc_req_t make_sq_alloc(
      input logic valid_routed, input riscv_pkg::rs_dispatch_t dispatch);
    riscv_pkg::sq_alloc_req_t r;
    logic is_cmo;
    begin
      is_cmo = (dispatch.op == riscv_pkg::CBO_CLEAN) || (dispatch.op == riscv_pkg::CBO_FLUSH) ||
          (dispatch.op == riscv_pkg::CBO_INVAL);
      r.valid = valid_routed && dispatch.mem_needs_sq;
      r.rob_tag = dispatch.rob_tag;
      r.is_fp = dispatch.is_fp_mem;
      r.size = dispatch.mem_size;
      r.is_sc = dispatch.op == riscv_pkg::SC;
      r.is_zero = dispatch.op == riscv_pkg::CBO_ZERO;
      r.is_cmo = is_cmo;
      r.cmo_kind = cmo_kind_of(dispatch.op);
      r.addr_valid = 1'b0;
      r.address = '0;
      r.is_mmio = 1'b0;
      make_sq_alloc = r;
    end
  endfunction

  riscv_pkg::sq_alloc_req_t sq_alloc_req;
  riscv_pkg::sq_alloc_req_t sq_alloc_req_2;
  always_comb begin
    sq_alloc_req   = make_sq_alloc(mem_rs_dispatch_valid, mem_rs_dispatch);
    // Slot-2 SQ alloc derived from slot-2's mem_rs_dispatch packet; valid when
    // slot-2 is a store.
    sq_alloc_req_2 = make_sq_alloc(mem_rs_dispatch_valid_2, mem_rs_dispatch_2);
  end

  // ===========================================================================
  // Pipelined early store address: register dispatch base+imm, compute next cycle
  // ===========================================================================
  // store_addr/sq_early_addr_pipeline.sv registers each slot's base and
  // immediate, then adds them the next cycle for timing.
  riscv_pkg::sq_addr_update_t sq_early_addr_update;
  riscv_pkg::sq_addr_update_t sq_early_addr_update_2;
  logic sq_early_addr_capture_valid;
  logic sq_early_addr_capture_valid_2;
  // While Ssnpm pointer masking is on, stores take no early address: the
  // pipeline adds the untransformed dispatch base. Their addresses arrive
  // at MEM_RS issue, as for any store the pipeline does not cover. The mode
  // changes only with a full flush or after a senvcfg write commits, so no
  // candidate from the other mode survives the change.
  riscv_pkg::sq_alloc_req_t sq_early_alloc_req, sq_early_alloc_req_2;
  always_comb begin
    sq_early_alloc_req = sq_alloc_req;
    sq_early_alloc_req.valid = sq_alloc_req.valid && !i_mmu_pm_mode[1];
    sq_early_alloc_req_2 = sq_alloc_req_2;
    sq_early_alloc_req_2.valid = sq_alloc_req_2.valid && !i_mmu_pm_mode[1];
  end
  // The store queue's copies of the packets' address and MMIO flag (zero
  // under translation); two address copies per slot serve the two halves of
  // the store queue. See sq_early_addr_update_final.
  logic [1:0][riscv_pkg::XLEN-1:0] sq_early_sq_address;
  logic [1:0][riscv_pkg::XLEN-1:0] sq_early_sq_address_hi;
  logic [1:0] sq_early_sq_is_mmio;
  sq_early_addr_pipeline sq_early_addr_pipeline_inst (
      .i_clk                          (i_clk),
      .i_rst_n                        (i_rst_n),
      .i_flush_all                    (i_flush_all),
      .i_flush_en                     (i_flush_en),
      // The SQ-local registered CDB lanes for the persistent-repair snoop, and
      // the MEM_RS issue tap that cancels a candidate or hold whose store is
      // issuing.
      .i_cdb                          (sq_cdb_bus),
      .i_cdb_2                        (sq_cdb_bus_2),
      .i_mem_rs_issue_valid           (o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq),
      .i_mem_rs_issue_rob_tag         (o_mem_rs_issue.rob_tag),
      .i_done_repair_valid_1          (done_repair_valid_1),
      .i_done_repair_valid_4          (done_repair_valid_4),
      .i_bypass_tag_1                 (i_bypass_tag_1[0]),
      .i_bypass_tag_4                 (i_bypass_tag_4[0]),
      .i_bypass_value_1               (bypass_value_1),
      .i_bypass_value_4               (bypass_value_4),
      .i_mem_rs_dispatch              (mem_rs_dispatch),
      .i_mem_rs_dispatch_2            (mem_rs_dispatch_2),
      .i_sq_alloc_req                 (sq_early_alloc_req),
      .i_sq_alloc_req_2               (sq_early_alloc_req_2),
      .i_sq_full                      (o_sq_full),
      .i_sq_full_for_2                (o_sq_full_for_2),
      .i_translation_active           (sq_early_translate),
      .o_sq_early_addr_update         (sq_early_addr_update),
      .o_sq_early_addr_update_2       (sq_early_addr_update_2),
      .o_sq_early_addr_capture_valid  (sq_early_addr_capture_valid),
      .o_sq_early_addr_capture_valid_2(sq_early_addr_capture_valid_2),
      .o_sq_early_sq_address          (sq_early_sq_address),
      .o_sq_early_sq_address_hi       (sq_early_sq_address_hi),
      .o_sq_early_sq_is_mmio          (sq_early_sq_is_mmio)
  );

  // ===========================================================================
  // Data MMU translation stage. Inactive translation selects the bypass
  // packets. i_translation_active changes only under a translation-CSR,
  // trap, or xRET flush.
  // ===========================================================================
  // The MMU takes LQ issue from lq_addr_update and SQ issue from MEM_RS
  // stage2 valid, which includes fu_ready. Both use the same base+imm sum.
  logic dmmu_iss_valid;
  assign dmmu_iss_valid = i_translation_active &&
      ((mem_rs_next_issue_valid && mem_rs_next_issue_needs_lq && mem_rs_fu_ready_base) ||
       (o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq));

  logic [riscv_pkg::XLEN-1:0] dmmu_out_store_data;

  // AMOs and SC require write permission and D; LR needs read permission.
  // Inline enum comparisons work around Yosys package-function elaboration.
  logic dmmu_iss_is_amo;
  assign dmmu_iss_is_amo =
      (o_mem_rs_issue.op == riscv_pkg::AMOSWAP) || (o_mem_rs_issue.op == riscv_pkg::AMOADD) ||
      (o_mem_rs_issue.op == riscv_pkg::AMOXOR) || (o_mem_rs_issue.op == riscv_pkg::AMOAND) ||
      (o_mem_rs_issue.op == riscv_pkg::AMOOR) || (o_mem_rs_issue.op == riscv_pkg::AMOMIN) ||
      (o_mem_rs_issue.op == riscv_pkg::AMOMAX) || (o_mem_rs_issue.op == riscv_pkg::AMOMINU) ||
      (o_mem_rs_issue.op == riscv_pkg::AMOMAXU);
  // LR joins AMOs and SC in the MMU's atomic class (no device access).
  logic dmmu_iss_is_lr;
  assign dmmu_iss_is_lr = o_mem_rs_issue.op == riscv_pkg::LR;

  logic dmmu_out_valid;
  logic dmmu_out_lq_capture_valid;
  logic dmmu_out_is_mmio;
  logic dmmu_out_needs_sq;
  logic [riscv_pkg::XLEN-1:0] dmmu_out_amo_rs2;

  // Early opportunistic results (used by the packet muxes below).
  logic dmmu_early_ok, dmmu_early2_ok;
  logic [riscv_pkg::XLEN-1:0] dmmu_early_pa, dmmu_early2_pa;
  logic dmmu_early_is_mmio, dmmu_early2_is_mmio;
  // MMU look-ahead qualifier; its tag is declared with the LQ signals.
  logic dmmu_pre_needs_lq;

  dmmu u_dmmu (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_active(i_translation_active),
      .i_sum(i_mmu_sum),
      .i_mxr(i_mmu_mxr),
      .i_eff_priv_u(i_mmu_eff_priv_u),
      .i_yrge(i_mmu_yrge),
      .i_uyrg(i_mmu_uyrg),
      .i_syrg(i_mmu_syrg),
      .i_trap_misaligned(i_trap_misaligned_accesses),
      .i_flush_all(speculative_flush_all),
      .i_flush_en(speculative_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_head_tag(head_tags[4]),
      .i_tlb_invalidate(o_tlb_invalidate),
      .i_tlb_flush(o_tlb_flush),
      .i_asid(i_mmu_asid),
      .i_iss_valid(dmmu_iss_valid),
      .i_iss_rob_tag(o_mem_rs_issue.rob_tag),
      .i_iss_base(mem_rs_issue_base),
      .i_iss_offset(o_mem_rs_issue.imm),
      .i_iss_size(riscv_pkg::mem_size_e'(o_mem_rs_issue.mem_size)),
      .i_iss_needs_sq(o_mem_rs_issue.mem_needs_sq),
      // A Zicbom op is permitted wherever a load is (R, or X with MXR; A set,
      // D ignored); its faults are still store faults (cmo.adoc,
      // norm:cbm_access, norm:cbm_unperm_fault), since it is SQ-resident.
      .i_iss_store_perms((o_mem_rs_issue.mem_needs_sq && !mem_rs_issue_is_cmo) || dmmu_iss_is_amo),
      .i_iss_is_sc(mem_rs_issue_is_sc),
      .i_iss_is_cmo(mem_rs_issue_is_cmo),
      // The capability bit already excludes device pages. The atomic
      // bit on a capability additionally excludes local RAM. LY and SY
      // need that restriction only when local RAM cannot hold a tag.
      .i_iss_atomic(dmmu_iss_is_amo || dmmu_iss_is_lr || mem_rs_issue_atomic_pma ||
                    (riscv_pkg::RVY && !LOW_RAM_CAPS && mem_iss_is_cap)),
      .i_iss_store_data(o_mem_rs_issue.src2_value[riscv_pkg::XLEN-1:0]),
      .i_iss_amo_rs2(o_mem_rs_issue.src2_value[riscv_pkg::XLEN-1:0]),
      .i_iss_cheri(dmmu_iss_refused),
`ifdef FROST_RVY
      .i_iss_range_pending(mem_range_pending),
      .i_range_denied(mem_range_denied),
      .o_iss_out_range_denied(dmmu_out_range_denied),
`endif
      .o_iss_out_cheri(dmmu_out_cheri),
      // RVY: the page-table rules for capability loads and stores
      // (riscv-cheri pte.rvy and Svyrg). The op bits come from the memory
      // authority section; without RVY they are zero and so are the results.
      .i_iss_y_cap(mem_iss_y_cap),
      .i_iss_y_store_tag(mem_iss_y_store_tag),
      .i_iss_y_load_c(mem_iss_y_load_c),
      .o_iss_out_y_fault(dmmu_out_y_fault),
      .o_iss_out_y_load_clear(dmmu_out_y_load_clear),
      .o_iss_out_valid(dmmu_out_valid),
      .o_iss_out_lq_capture_valid(dmmu_out_lq_capture_valid),
      .o_iss_out_sq_capture_valid(dmmu_out_sq_capture_valid),
      .o_iss_out_rob_tag(dmmu_out_tag),
      .o_iss_out_addr(dmmu_out_addr),
      .o_iss_out_is_mmio(dmmu_out_is_mmio),
      .o_iss_out_pbmt_io(dmmu_out_pbmt_io),
      .o_iss_out_fault(dmmu_out_fault),
      .o_iss_out_needs_sq(dmmu_out_needs_sq),
      .o_iss_out_is_sc(dmmu_out_is_sc),
      .o_iss_out_is_cmo(dmmu_out_is_cmo),
      .o_iss_out_store_data(dmmu_out_store_data),
      .o_iss_out_amo_rs2(dmmu_out_amo_rs2),
      .o_pre_rob_tag(dmmu_pre_rob_tag),
      .o_pre_needs_lq(dmmu_pre_needs_lq),
      .o_stall(dmmu_stall),
      .i_early_valid(sq_early_addr_update.valid),
      .i_early_va(sq_early_addr_update.address),
      .i_early2_valid(sq_early_addr_update_2.valid),
      .i_early2_va(sq_early_addr_update_2.address),
      .o_early_ok(dmmu_early_ok),
      .o_early_pa(dmmu_early_pa),
      .o_early_is_mmio(dmmu_early_is_mmio),
      .o_early2_ok(dmmu_early2_ok),
      .o_early2_pa(dmmu_early2_pa),
      .o_early2_is_mmio(dmmu_early2_is_mmio),
      .o_walk_req_valid(o_walk_req_valid),
      .i_walk_req_ready(i_walk_req_ready),
      .o_walk_vpn(o_walk_vpn),
      .o_walk_hold(o_walk_hold),
      .i_walk_resp_valid(i_walk_resp_valid),
      .i_walk_resp(i_walk_resp),
      .i_walk_resp_rvy(i_walk_resp_rvy)
  );

  // Store-family split of the issue-out pulse.
  assign dmmu_store_fault = dmmu_out_valid && dmmu_out_needs_sq &&
      (dmmu_out_fault != riscv_pkg::DFAULT_NONE);
  assign dmmu_store_ok = dmmu_out_valid && dmmu_out_needs_sq &&
      (dmmu_out_fault == riscv_pkg::DFAULT_NONE);

  // ===========================================================================
  // RVY memory authority
  // ===========================================================================
  // Every data access is authorised by a capability (riscv-cheri,
  // "Capability Checks" and "Changes to Load/Stores"): integer and FP loads
  // and stores, LR, SC and the AMOs alike. The check is made on the access
  // issuing from MEM_RS, over every byte of it, at the address the queues
  // and the data MMU take. A load or LR needs R, a store or SC needs W and
  // an AMO needs both. A refusal is the CHERI load fault for a load or LR
  // and the CHERI store fault for a store, SC or AMO, with the effective
  // address as the trap value, before misalignment, translation and PMA.
  //
  // The cache-block operations also issue from MEM_RS, as store-queue
  // residents, and are checked over their 64-byte block
  // (riscv_pkg::yaccess_block_ok): a
  // refusal is the CHERI store fault with cs1's address (the immediate is
  // zero), withheld from the queue and the data MMU as a refused store is.
  //
  // The capability load and store (LY, SY) are the LOAD and STORE operations
  // at capability width: 16 bytes are checked; a misaligned one, or one
  // outside the memory a capability-width access may use, is an access
  // fault; an LY's result takes the authority's load rules and an SY stores
  // the tag the authority allows.
  if (riscv_pkg::RVY) begin : gen_rvy_mem_auth
    // The authorising capability. In Capability Pointer Mode it is the base
    // register; this is the one place a build with Integer Pointer Mode
    // selects ddc instead (the Sail's get_cheri_mode_cap_addr), below.
    riscv_pkg::yval_t mem_authority_cap;
    assign mem_authority_cap = riscv_pkg::yval_t'(o_mem_rs_issue.src1_value);
    logic mem_access_needs_read, mem_access_needs_write, mem_rs_issue_is_cbo;
    // LQ residents read: loads, LR and the AMOs. SQ residents and the AMOs
    // write.
    assign mem_access_needs_read = !o_mem_rs_issue.mem_needs_sq;
    assign mem_access_needs_write = o_mem_rs_issue.mem_needs_sq || dmmu_iss_is_amo;
    assign mem_rs_issue_is_cbo = mem_rs_issue_is_cmo ||
        (o_mem_rs_issue.op == riscv_pkg::CBO_ZERO);
    // Capability width (LY, SY, LR.Y, SC.Y, AMOSWAP.Y): the mark dispatch
    // left beside the access size, on the LOAD, STORE, LR, SC and AMOSWAP
    // operations only. The access is the 16 bytes at its address; the queues
    // hold it as the doubleword there. A capability atomic is one of the
    // last three.
    logic mem_iss_is_cap_atomic;
    assign mem_iss_is_cap_atomic = o_mem_rs_issue.rm[riscv_pkg::YMemCapRmBit] &&
        ((o_mem_rs_issue.op == riscv_pkg::LR) || (o_mem_rs_issue.op == riscv_pkg::SC) ||
         (o_mem_rs_issue.op == riscv_pkg::AMOSWAP));
    assign mem_iss_is_cap = mem_iss_is_cap_atomic || (o_mem_rs_issue.rm[riscv_pkg::YMemCapRmBit] &&
        ((o_mem_rs_issue.op == riscv_pkg::LOAD) || (o_mem_rs_issue.op == riscv_pkg::STORE)));
    // A cache-block operation needs W, and R unless it is CBO.ZERO; every
    // byte of its block is in bounds for CBO.ZERO, CBO.INVAL and a cbo.inval
    // that CSR state executes as a flush (the dispatch mark), one byte for
    // CBO.CLEAN and CBO.FLUSH.
    logic mem_iss_cbo_whole;
    assign mem_iss_cbo_whole = (o_mem_rs_issue.op == riscv_pkg::CBO_ZERO) ||
        (o_mem_rs_issue.op == riscv_pkg::CBO_INVAL) ||
        o_mem_rs_issue.rm[riscv_pkg::YMemCboInvalRmBit];
    riscv_pkg::ydrv_t mem_authority_drv;
    assign mem_authority_drv = riscv_pkg::ydrv(mem_authority_cap);

    // All scalar offsets are signed 12-bit values, including zero for
    // atomics and block operations. Reject an unrepresentable offset even
    // when the authority covers every address. Neighbouring groups share a
    // bit, so every group is uniform exactly when bits [XLEN-1:11] are equal.
    localparam int unsigned OffsetGroups = (riscv_pkg::XLEN - 12 + 4) / 5;
    logic mem_iss_offset_ok;
    (* keep = "true" *) logic [OffsetGroups-1:0] offset_uniform;
    for (genvar group = 0; group < OffsetGroups; group++) begin : gen_offset_uniform
      localparam int unsigned Lsb = 11 + 5 * group;
      localparam int unsigned Bits = (riscv_pkg::XLEN - Lsb < 6) ? riscv_pkg::XLEN - Lsb : 6;
      assign offset_uniform[group] = (o_mem_rs_issue.imm[Lsb+:Bits] == '0) ||
          (o_mem_rs_issue.imm[Lsb+:Bits] == '1);
    end
    assign mem_iss_offset_ok = &offset_uniform;

`ifdef FROST_RVY
    // Invalid authorities always refuse. Infinite bounds never need an
    // address comparison, even across a wrap. For E = 52, the low twelve
    // bits of B form the base above bit 51 and T[12] is the top's bit 64.
    // Check those bits explicitly, even for arbitrary derived fields.
    logic cap_valid, cap_infinite, check_bounds, permitted, need_read;
    assign cap_valid = mem_authority_cap.ctag && !mem_authority_cap.meta[riscv_pkg::YMetaCT] &&
        !mem_authority_drv.malformed;
    assign cap_infinite = mem_authority_drv.e == 6'd52 && mem_authority_drv.t_msb[0] &&
        (mem_authority_cap.meta[11:3] == '0) &&
        (!mem_authority_cap.meta[riscv_pkg::YMetaEF] || mem_authority_cap.meta[2:0] == '0);
    assign need_read = mem_rs_issue_is_cbo ? o_mem_rs_issue.op != riscv_pkg::CBO_ZERO :
        mem_access_needs_read;
    always_comb begin
      // MEM_RS registers the check request with its src1 operand.
      check_bounds = mem_rs_bounds_pending;
      permitted = cap_valid && (!need_read || mem_authority_cap.meta[riscv_pkg::YMetaApLo+2]) &&
          (!mem_access_needs_write || mem_authority_cap.meta[riscv_pkg::YMetaApLo+1]);
`ifdef FROST_RVY_HYBRID
      if (i_rvy_int_mode) begin
        check_bounds = i_rvy_ddc_acc.ok && !i_rvy_ddc_acc.infinite;
        permitted = i_rvy_ddc_acc.ok && (!need_read || i_rvy_ddc_acc.r) &&
            (!mem_access_needs_write || i_rvy_ddc_acc.w);
      end
`endif
    end

    // Allocate the queue entry as usual. Wait for the finite-bounds
    // check before issuing an update or completing the access. Without
    // translation, stage 2 holds the packet, including through stalls.
    // Under translation the MMU takes ownership of the check on issue.
    // A covering flush cancels the packet and its answer in either case.
    logic pending, killed, decoded_q;
    assign pending = mem_rs_issue_staged &&
        (o_mem_rs_issue.mem_needs_lq || o_mem_rs_issue.mem_needs_sq) && check_bounds;
    assign killed = speculative_flush_all || (speculative_flush_en &&
        is_younger(o_mem_rs_issue.rob_tag, i_flush_tag, head_tag));
    assign mem_range_pending = check_bounds;
    assign mem_auth_wait = !i_translation_active && pending && !decoded_q;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n || killed || mem_rs_fu_ready_base) decoded_q <= 1'b0;
      else decoded_q <= !i_translation_active && pending;
    end

    // Compare the first and last bytes with both pairs of bounds. Whole
    // blocks use their two endpoints. For an overlap, compare the block's
    // last byte against the base and its first against the top, and require
    // nonempty bounds. Both endpoints share the same canonical address bits.
    riscv_pkg::yacc_t src1_authority, authority;
    riscv_pkg::ycand_t bounds, bounds_q;
    logic ok_q, infinite_q;
    logic [riscv_pkg::XLEN-1:0] first, last, first_q, last_q;
    logic [3:0] last_delta;
    logic overlap_q, translated_q;
    assign last_delta = mem_iss_is_cap ? 4'd15 : (4'd1 << o_mem_rs_issue.mem_size) - 4'd1;
    always_comb begin
      first = lq_effective_addr;
      last = mem_rs_issue_base + o_mem_rs_issue.imm + riscv_pkg::XLEN'(last_delta);
      if (mem_rs_issue_is_cbo) begin
        first[riscv_pkg::CboBlockLog2-1:0] = {riscv_pkg::CboBlockLog2{!mem_iss_cbo_whole}};
        last = {
          lq_effective_addr[riscv_pkg::XLEN-1:riscv_pkg::CboBlockLog2],
          {riscv_pkg::CboBlockLog2{mem_iss_cbo_whole}}
        };
      end
    end
`ifdef FROST_RVY_HYBRID
    riscv_pkg::pm_mode_t mode, mode_q;
    assign mode = i_rvy_int_mode ? i_mmu_pm_mode : riscv_pkg::EnvcfgPmmOff;
    assign authority = i_rvy_int_mode ? i_rvy_ddc_acc : src1_authority;
`else
    assign authority = src1_authority;
`endif
    assign src1_authority = riscv_pkg::yaccess_decode(mem_authority_cap);

    // Carry both corrections alongside the endpoint addresses. The
    // shifted-address comparison selects the verdict after capture.
    // DDC supplies already selected bounds in candidate zero.
    always_comb begin
      bounds = src1_authority.cand;
`ifdef FROST_RVY_HYBRID
      if (i_rvy_int_mode) begin
        bounds.top0 = i_rvy_ddc_acc.top;
        bounds.base0 = i_rvy_ddc_acc.base;
        bounds.a_hi = 1'b0;
      end
`endif
    end
    always_ff @(posedge i_clk) begin
`ifdef FROST_RVY_HYBRID
      mode_q <= mode;
      first_q <= riscv_pkg::pm_check_addr(first, i_translation_active, mode);
      last_q <= riscv_pkg::pm_check_addr(last, i_translation_active, mode);
`else
      first_q <= first;
      last_q <= last;
`endif
      bounds_q <= bounds;
      ok_q <= authority.ok;
      infinite_q <= authority.infinite;
      overlap_q <= mem_rs_issue_is_cbo && !mem_iss_cbo_whole;
      translated_q <= i_translation_active;
    end
    // Check each correction independently, including the nonempty
    // test for an overlapping cache block. Only the selected decision
    // counts. A malformed source already clears authority.ok, so it
    // fails both checks regardless of the candidate addresses.
    function automatic logic denied(input riscv_pkg::yspan_t span);
      logic range_ok;
`ifdef FROST_RVY_HYBRID
      range_ok = riscv_pkg::yspan_pm_ok(span, first_q, last_q, translated_q, mode_q);
`else
      range_ok = riscv_pkg::yspan_ok(span, first_q, last_q, translated_q);
`endif
      denied = !range_ok || (overlap_q && span.top <= {1'b0, span.base});
    endfunction
    logic deny0, deny1;
    always_comb begin
      deny0 = denied({bounds_q.top0, bounds_q.base0, ok_q, infinite_q});
      deny1 = denied({bounds_q.top1, bounds_q.base1, ok_q, infinite_q});
    end
    assign mem_range_denied = bounds_q.a_hi ? deny1 : deny0;
    assign mem_iss_range_fault = decoded_q && mem_range_denied;
    assign mem_iss_cheri_fault = !mem_iss_offset_ok || !permitted || mem_iss_range_fault;
    // Only the faults already known at issue feed the bypass and S0.
    // The physical memory check belongs to the translated result.
    assign dmmu_iss_refused = !mem_iss_offset_ok || !permitted ||
        (mem_iss_is_cap && (|lq_effective_addr[3:0]));

`ifndef SYNTHESIS
`ifndef FORMAL
    // Compare every accepted packet with the relative-bounds expression
    // at its own operands. This also checks the direct path and holds.
    logic mem_iss_auth_ok, mem_iss_cap_auth_ok;
    assign mem_iss_cap_auth_ok = riscv_pkg::yaccess_rel_ok(
        mem_authority_cap, o_mem_rs_issue.imm[11:0],
        mem_iss_is_cap ? 5'd16 : (5'd1 << o_mem_rs_issue.mem_size),
        mem_rs_issue_is_cbo ? (o_mem_rs_issue.op != riscv_pkg::CBO_ZERO) : mem_access_needs_read,
        mem_access_needs_write, mem_rs_issue_is_cbo, mem_iss_cbo_whole, i_translation_active);
`ifdef FROST_RVY_HYBRID
    logic mem_iss_ddc_auth_ok;
    assign mem_iss_ddc_auth_ok = mem_rs_issue_is_cbo ?
        riscv_pkg::yaccess_block_pm_ok(
        i_rvy_ddc_acc,
        lq_effective_addr,
        o_mem_rs_issue.op != riscv_pkg::CBO_ZERO,
        mem_iss_cbo_whole,
        i_translation_active,
        i_mmu_pm_mode
    ) : riscv_pkg::yaccess_range_pm_ok(
        i_rvy_ddc_acc,
        lq_effective_addr,
        mem_iss_is_cap ? riscv_pkg::YAccLenW'(16) :
                         riscv_pkg::YAccLenW'(riscv_pkg::YAccLenW'(1) << o_mem_rs_issue.mem_size),
        mem_access_needs_read,
        mem_access_needs_write,
        i_translation_active,
        i_mmu_pm_mode
    );
    assign mem_iss_auth_ok = i_rvy_int_mode ? mem_iss_ddc_auth_ok : mem_iss_cap_auth_ok;
`else
    assign mem_iss_auth_ok = mem_iss_cap_auth_ok;
`endif
    // Compare the answer with checking the decoded bounds directly,
    // even when an earlier permission check already refused the access.
    riscv_pkg::yspan_t check_span_q;
    logic check_translation_q, check_failed_q, check_expected_q;
    always_ff @(posedge i_clk) begin
      check_span_q <= {authority.top, authority.base, authority.ok, authority.infinite};
      if (sc_check_armed && i_rst_n && (decoded_q || check_translation_q))
        p_range_correction : assert (mem_range_denied == denied(check_span_q));
      check_translation_q <= sc_check_armed && i_rst_n && !killed && dmmu_iss_valid &&
          mem_range_pending;
      check_failed_q <= mem_iss_cheri_fault;
      check_expected_q <= !(mem_iss_auth_ok && mem_iss_offset_ok);
      if (sc_check_armed && i_rst_n && mem_rs_issue_staged)
        p_mem_bounds_match : assert (mem_rs_bounds_pending == (cap_valid && !cap_infinite));
      if (sc_check_armed && i_rst_n && check_translation_q)
        p_translation_answer_exact :
        assert ((check_failed_q || mem_range_denied) == check_expected_q);
      if (sc_check_armed && i_rst_n && !killed && o_mem_rs_issue.valid &&
          (o_mem_rs_issue.mem_needs_lq || o_mem_rs_issue.mem_needs_sq)) begin
        if (i_translation_active) begin
          p_initial_refusal : assert (dmmu_iss_refused == mem_iss_refused);
        end else begin
          p_authority_answer_present : assert (!check_bounds || decoded_q);
          if (mem_iss_is_cap && !mem_iss_cheri_fault)
            p_bare_cap_region_exact :
            assert (mem_iss_cap_fault == ((|lq_effective_addr[3:0]) ||
                (mem_iss_is_cap_atomic ? !riscv_pkg::pma_cap_atomic_ok(lq_effective_addr) :
                 !riscv_pkg::pma_cap_ok(lq_effective_addr, LOW_RAM_CAPS))));
        end
        if (!i_translation_active || !mem_range_pending)
          p_authority_exact :
          assert (mem_iss_cheri_fault == !(mem_iss_auth_ok && mem_iss_offset_ok));
      end
    end
`endif
`endif
`else
    assign mem_iss_range_fault = 1'b0;
    assign mem_iss_cheri_fault = 1'b0;
`endif

    // A capability-width access must be aligned to 16 bytes and, without
    // translation, lie in the memory such an access may use; otherwise it is
    // an access fault at its address (riscv-cheri, "Instructions to Load
    // and Store Capability Data"; the Sail's cap_mem_standard_errors), after
    // the authority check. Under translation the alignment is tested here
    // and the physical address in the MMU, before the read generation
    // test. A capability atomic may use cached main memory only
    // (pma_cap_atomic_ok). LR.Y faults with cause 5,
    // SC.Y and AMOSWAP.Y with 7, before an SC.Y looks at its reservation.
    // This test is combined with the ordinary PMA result. On the FROST
    // map a signed 12-bit offset can cross a page but cannot bridge the
    // gaps between local RAM, devices and DDR. For an in-map sum:
    //   local RAM has a base near zero, possibly just below it,
    //   a device has base[34:29] equal to 1 or 2,
    //   DDR has a base at least 0x7fff_f801 and below 16 GiB.
    // Pointer masking leaves these six bits unchanged.
    function automatic logic bare_cap_region_ok(input logic [riscv_pkg::XLEN-1:0] base,
                                                input logic [riscv_pkg::XLEN-1:0] addr,
                                                input logic atomic, input logic low_ram_caps);
      logic cached, local_ram;
      if (riscv_pkg::PmaUsesFrostMap && riscv_pkg::DdrLimit < 64'h2_0000_0000) begin
        cached = !base[34] && ((|base[33:31]) || (&base[30:29]));
        local_ram = base[34] || !(|base[33:29]);
        bare_cap_region_ok = cached || (local_ram && !atomic && low_ram_caps);
      end else begin
        bare_cap_region_ok = atomic ? riscv_pkg::pma_cap_atomic_ok(addr) :
            riscv_pkg::pma_cap_ok(addr, low_ram_caps);
      end
    endfunction
    wire cap_region_ok = bare_cap_region_ok(
        mem_rs_issue_base, lq_effective_addr, mem_iss_is_cap_atomic, LOW_RAM_CAPS
    );
    // The MMU input already covers authority, offset and capability
    // alignment. Add the bare region check in parallel with the range
    // comparison. A range fault still takes priority over an access fault.
    assign mem_iss_early_refusal = dmmu_iss_refused ||
        (!i_translation_active && mem_iss_is_cap && !cap_region_ok);
    assign mem_iss_refused_without_pma = mem_iss_early_refusal || mem_iss_range_fault;
    assign mem_iss_refused = mem_iss_refused_without_pma ||
        (!i_translation_active && mem_iss_is_cap && !store_addr_pma_ok);
    assign mem_iss_cap_fault = mem_iss_refused && !mem_iss_cheri_fault;

    // What the authorising capability does to the capability the access
    // moves (riscv-cheri, C, LM, LG and SL permissions): the rules an LY,
    // LR.Y or AMOSWAP.Y applies to what it loads, and the tag an SY, SC.Y or
    // AMOSWAP.Y stores, cleared without C and, for a capability that is not
    // global, without SL.
`ifdef FROST_RVY_HYBRID
    assign mem_iss_yauth = i_rvy_int_mode ? i_rvy_ddc_yauth :
        riscv_pkg::yauth_of(mem_authority_cap.meta, mem_authority_drv.malformed);
`ifndef SYNTHESIS
    // ddc's decoded view is a cycle behind ddc; no access issues in that
    // cycle (rvy_csr_caps). Debug Mode entry and DRET change ddc with a full
    // flush in that cycle, whose consumers discard a packet still presented.
    always_ff @(posedge i_clk) begin
      if (i_rst_n && !i_flush_all && i_rvy_int_mode && i_rvy_ddc_settling)
        p_rvy_ddc_settled_at_issue : assert (!o_mem_rs_issue.valid);
    end
`endif
`else
    assign mem_iss_yauth = riscv_pkg::yauth_of(mem_authority_cap.meta, mem_authority_drv.malformed);
`endif
    riscv_pkg::yval_t mem_store_cap;
    assign mem_store_cap = riscv_pkg::yval_t'(o_mem_rs_issue.src2_value);
    assign mem_iss_store_hi_tag = {
      riscv_pkg::ystore_tag(mem_store_cap.meta, mem_store_cap.ctag, mem_iss_yauth),
      mem_store_cap.meta
    };

    // Each slot's MEM_RS entry at dispatch, for the queues' allocations: an
    // LY, LR.Y or AMOSWAP.Y load-queue entry, an SY or SC.Y store-queue one.
    assign rvy_alloc_cap = mem_rs_dispatch.rm[riscv_pkg::YMemCapRmBit] &&
        ((mem_rs_dispatch.op == riscv_pkg::LOAD) || (mem_rs_dispatch.op == riscv_pkg::STORE) ||
         (mem_rs_dispatch.op == riscv_pkg::LR) || (mem_rs_dispatch.op == riscv_pkg::SC) ||
         (mem_rs_dispatch.op == riscv_pkg::AMOSWAP));
    assign rvy_alloc_cap_2 = mem_rs_dispatch_2.rm[riscv_pkg::YMemCapRmBit] &&
        ((mem_rs_dispatch_2.op == riscv_pkg::LOAD) || (mem_rs_dispatch_2.op == riscv_pkg::STORE) ||
         (mem_rs_dispatch_2.op == riscv_pkg::LR) || (mem_rs_dispatch_2.op == riscv_pkg::SC) ||
         (mem_rs_dispatch_2.op == riscv_pkg::AMOSWAP));

    // What an op's issue decided, by ROB tag, for the op as it leaves the
    // data MMU a cycle or more later: capability width, a provisional
    // capability alignment fault that a later bounds refusal overrides,
    // the load rules and an SY's, SC.Y's or
    // AMOSWAP.Y's high dword and stored tag (the MMU's store-data sideband is
    // XLEN wide). S2 holds the virtual address for a physical access
    // fault. Every op issues from MEM_RS before it leaves the MMU, and a
    // ROB tag is reused only after its instruction has left the ROB.
    typedef struct packed {
      logic                     is_cap;
      logic                     cap_fault;
      riscv_pkg::yauth_t        yauth;
      logic [riscv_pkg::XLEN:0] store_hi_tag;
    } mem_iss_y_t;
    mem_iss_y_t mem_iss_y, dmmu_out_y;
    assign mem_iss_y = {
      mem_iss_is_cap, mem_iss_cap_fault, mem_iss_yauth, mem_iss_store_hi_tag
    };
    logic mem_iss_fire;
    assign mem_iss_fire = lq_addr_update.valid ||
        (o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq);
    sdp_dist_ram #(
        .ADDR_WIDTH(riscv_pkg::ReorderBufferTagWidth),
        .DATA_WIDTH($bits(mem_iss_y))
    ) u_mem_iss_y (
        .i_clk,
        .i_write_enable (mem_iss_fire),
        .i_write_address(o_mem_rs_issue.rob_tag),
        .i_read_address (dmmu_out_tag),
        .i_write_data   (mem_iss_y),
        .o_read_data    (dmmu_out_y)
    );
    assign dmmu_out_is_cap = dmmu_out_y.is_cap;
`ifdef FROST_RVY
    assign dmmu_out_cap_fault = dmmu_out_y.cap_fault && !dmmu_out_range_denied;
`else
    assign dmmu_out_cap_fault = 1'b0;
`endif
    assign dmmu_out_store_hi_tag = dmmu_out_y.store_hi_tag;
    // The page may clear the tag an LY, LR.Y or AMOSWAP.Y loads (the MMU
    // part's o_iss_out_y_load_clear): the load then behaves as without C.
    // Only the load rules change: the tag an AMOSWAP.Y stores was fixed at
    // issue (mem_iss_store_hi_tag, from mem_iss_yauth) and rides apart, in
    // lq_addr_update_store_hi_tag.
    always_comb begin
      dmmu_out_yauth = dmmu_out_y.yauth;
      if (dmmu_out_y_load_clear) dmmu_out_yauth.c = 1'b0;
    end
    assign lq_addr_update_yauth = lq_translate ? dmmu_out_yauth : mem_iss_yauth;
    assign lq_addr_update_store_hi_tag =
        lq_translate ? dmmu_out_store_hi_tag : mem_iss_store_hi_tag;

    // The MMU's capability interface. The data
    // MMU takes three bits with the issue (u_dmmu above) and returns the
    // CHERI cause of a page fault (dmmu_out_y_fault) and the request to clear
    // a loaded tag (dmmu_out_y_load_clear). The store bit is the tag memory
    // would receive (ystore_tag: C on the authority, SL or G) of an op that
    // writes: an SY or SC.Y (store-queue residents) or an AMOSWAP.Y. The load
    // bit is C of an op that loads: an LY, LR.Y or AMOSWAP.Y (load-queue
    // residents). An AMOSWAP.Y sets both. The tag clear leaves the stored tag
    // of an AMOSWAP.Y alone (above).
    assign mem_iss_y_cap = mem_iss_is_cap;
    assign mem_iss_y_store_tag = mem_iss_is_cap &&
        (o_mem_rs_issue.mem_needs_sq || dmmu_iss_is_amo) && mem_iss_store_hi_tag[riscv_pkg::XLEN];
    assign mem_iss_y_load_c = mem_iss_is_cap && !o_mem_rs_issue.mem_needs_sq && mem_iss_yauth.c;

    // Whether a memory op's authority refused it, by ROB tag. Every op that
    // completes through the MEM adapter issued from MEM_RS first, and the
    // bit is written there (at the data MMU's result under translation), so
    // it describes the op that completes with the tag. An alignment
    // refusal alone keeps its access-fault cause. Beside
    // it, the MMU part's CHERI cause of a page fault.
    logic [riscv_pkg::ReorderBufferDepth-1:0] mem_cheri_by_tag;
    // A flat vector, two bits a ROB tag: Yosys's Verilog frontend mis-reads
    // a multidimensional packed array declared in a generate block.
    logic [2*riscv_pkg::ReorderBufferDepth-1:0] mem_ypte_by_tag;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        mem_cheri_by_tag <= '0;
        mem_ypte_by_tag  <= '0;
      end else if (i_translation_active) begin
        if (dmmu_out_lq_capture_valid || dmmu_out_sq_capture_valid) begin
          mem_cheri_by_tag[dmmu_out_tag] <= dmmu_out_cheri && !dmmu_out_cap_fault;
          mem_ypte_by_tag[2*dmmu_out_tag+:2] <= dmmu_out_y_fault;
        end
      end else if (mem_iss_fire) begin
        mem_cheri_by_tag[o_mem_rs_issue.rob_tag] <= mem_iss_cheri_fault;
        mem_ypte_by_tag[2*o_mem_rs_issue.rob_tag+:2] <= 2'd0;
      end
    end
    assign rvy_mem_cheri_hit = mem_adapter_to_arbiter.valid && mem_adapter_to_arbiter.exception &&
        mem_cheri_by_tag[mem_adapter_to_arbiter.tag];
    assign rvy_mem_ypte_hit =
        (mem_adapter_to_arbiter.valid && mem_adapter_to_arbiter.exception) ?
        mem_ypte_by_tag[2*mem_adapter_to_arbiter.tag+:2] : 2'd0;
`ifndef SYNTHESIS
`ifndef FORMAL
    // A refused op never completes without a fault.
    always_ff @(posedge i_clk) begin
      if (i_rst_n && mem_adapter_to_arbiter.valid && mem_cheri_by_tag[mem_adapter_to_arbiter.tag])
        p_rvy_refused_access_faults : assert (mem_adapter_to_arbiter.exception);
    end
    // The MMU checks every capability atomic against cached memory.
    always_ff @(posedge i_clk) begin
      if (i_rst_n && u_dmmu.i_iss_valid && u_dmmu.i_iss_y_cap)
        p_rvy_mmu_cached_only :
        assert (u_dmmu.i_iss_atomic == (mem_iss_is_cap_atomic || !LOW_RAM_CAPS));
    end
    // A capability-width op (LY, SY, LR.Y, SC.Y, AMOSWAP.Y) never completes
    // with an address-misaligned cause: a misaligned one is an access fault
    // (riscv-cheri, "Instructions to Load and Store Capability Data"), so the
    // misaligned-access engine, which takes only causes 4 and 6 at the ROB
    // head, never emulates one.
    logic [riscv_pkg::ReorderBufferDepth-1:0] mem_cap_by_tag;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) mem_cap_by_tag <= '0;
      else if (mem_iss_fire) mem_cap_by_tag[o_mem_rs_issue.rob_tag] <= mem_iss_is_cap;
      if (i_rst_n && mem_adapter_to_arbiter.valid && mem_adapter_to_arbiter.exception &&
          mem_cap_by_tag[mem_adapter_to_arbiter.tag])
        p_rvy_cap_access_never_misaligned_cause :
        assert ((cdb_arb_in_3.exc_cause != riscv_pkg::exc_cause_t'(
                     riscv_pkg::ExcLoadAddrMisalign[riscv_pkg::ExcCauseWidth-1:0])) &&
                (cdb_arb_in_3.exc_cause != riscv_pkg::exc_cause_t'(
                     riscv_pkg::ExcStoreAddrMisalign[riscv_pkg::ExcCauseWidth-1:0])));
    end
`endif
`endif
  end else begin : gen_no_rvy_mem_auth
    assign mem_iss_cheri_fault = 1'b0;
    assign mem_iss_cap_fault = 1'b0;
    assign mem_iss_refused_without_pma = 1'b0;
    assign mem_iss_early_refusal = 1'b0;
    assign mem_iss_range_fault = 1'b0;
    assign mem_iss_refused = 1'b0;
    assign mem_iss_is_cap = 1'b0;
    assign mem_iss_store_hi_tag = '0;
    assign mem_iss_yauth = '0;
    assign dmmu_out_is_cap = 1'b0;
    assign dmmu_out_cap_fault = 1'b0;
    assign dmmu_out_store_hi_tag = '0;
    assign dmmu_out_yauth = '0;
    assign mem_iss_y_cap = 1'b0;
    assign mem_iss_y_store_tag = 1'b0;
    assign mem_iss_y_load_c = 1'b0;
    assign rvy_alloc_cap = 1'b0;
    assign rvy_alloc_cap_2 = 1'b0;
    assign lq_addr_update_yauth = '0;
    assign lq_addr_update_store_hi_tag = '0;
    assign rvy_mem_cheri_hit = 1'b0;
    assign rvy_mem_ypte_hit = 2'd0;
  end

  // Delay early packets two cycles to align with registered MMU lookups.
  // Flush drops delayed valids: otherwise a stale address could reach a
  // reused ROB tag, and the SQ keeps the first address written. Dropping a
  // surviving store's early packet is safe because issue translates every
  // store and supplies its address. Payload shifts unconditionally.
  riscv_pkg::sq_addr_update_t sq_early_addr_update_q, sq_early_addr_update_2_q;
  riscv_pkg::sq_addr_update_t sq_early_addr_update_q2, sq_early_addr_update_2_q2;
  logic sq_early_delay_drop;
  assign sq_early_delay_drop = speculative_flush_all || speculative_flush_en;
  always_ff @(posedge i_clk) begin
    sq_early_addr_update_q <= sq_early_addr_update;
    sq_early_addr_update_2_q <= sq_early_addr_update_2;
    sq_early_addr_update_q2 <= sq_early_addr_update_q;
    sq_early_addr_update_2_q2 <= sq_early_addr_update_2_q;
    if (!i_rst_n || sq_early_delay_drop) begin
      sq_early_addr_update_q.valid <= 1'b0;
      sq_early_addr_update_2_q.valid <= 1'b0;
      sq_early_addr_update_q2.valid <= 1'b0;
      sq_early_addr_update_2_q2.valid <= 1'b0;
    end
  end

  // Without translation, early packets pass through. With translation, accept
  // the delayed packet and PA only on a permitted, dirty, in-map hit. Drop
  // other results; issue re-translates every store and reports faults.
  riscv_pkg::sq_addr_update_t sq_early_addr_update_final, sq_early_addr_update_2_final;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_hi_final, sq_early_addr_hi_2_final;
  logic sq_early_addr_capture_valid_final, sq_early_addr_capture_valid_2_final;
  always_comb begin
    if (sq_early_translate) begin
      sq_early_addr_update_final.valid = sq_early_addr_update_q2.valid && dmmu_early_ok;
      sq_early_addr_update_final.rob_tag = sq_early_addr_update_q2.rob_tag;
      sq_early_addr_update_final.address = dmmu_early_pa;
      sq_early_addr_update_final.is_mmio = dmmu_early_is_mmio;
      sq_early_addr_update_2_final.valid = sq_early_addr_update_2_q2.valid && dmmu_early2_ok;
      sq_early_addr_update_2_final.rob_tag = sq_early_addr_update_2_q2.rob_tag;
      sq_early_addr_update_2_final.address = dmmu_early2_pa;
      sq_early_addr_update_2_final.is_mmio = dmmu_early2_is_mmio;
      // The opportunistic translation result is delayed relative to the raw
      // repair sideband. Only a real translated hit has phase-aligned data.
      sq_early_addr_capture_valid_final = sq_early_addr_update_final.valid;
      sq_early_addr_capture_valid_2_final = sq_early_addr_update_2_final.valid;
    end else begin
      sq_early_addr_update_final = sq_early_addr_update;
      sq_early_addr_update_2_final = sq_early_addr_update_2;
      sq_early_addr_capture_valid_final = sq_early_addr_capture_valid;
      sq_early_addr_capture_valid_2_final = sq_early_addr_capture_valid_2;
    end
    // Address and MMIO flag: the pipeline's SQ copies, zero under
    // translation, OR the MMU's, masked off without it. Two separate address
    // nets per slot feed the lower and upper halves of the store queue.
    sq_early_addr_update_final.address = sq_early_sq_address[0] |
        (dmmu_early_pa & {riscv_pkg::XLEN{sq_early_addr_translate}});
    sq_early_addr_hi_final = sq_early_sq_address_hi[0] |
        (dmmu_early_pa & {riscv_pkg::XLEN{sq_early_addr_translate}});
    sq_early_addr_update_final.is_mmio = sq_early_sq_is_mmio[0] |
        (dmmu_early_is_mmio & sq_early_addr_translate);
    sq_early_addr_update_2_final.address = sq_early_sq_address[1] |
        (dmmu_early2_pa & {riscv_pkg::XLEN{sq_early_addr_translate_2}});
    sq_early_addr_hi_2_final = sq_early_sq_address_hi[1] |
        (dmmu_early2_pa & {riscv_pkg::XLEN{sq_early_addr_translate_2}});
    sq_early_addr_update_2_final.is_mmio = sq_early_sq_is_mmio[1] |
        (dmmu_early2_is_mmio & sq_early_addr_translate_2);
  end

`ifdef SQ_EARLY_SQ_COPY_PROOF
  // Check the consumed packets and capture enables against the translation
  // select, including the delayed tag and valid bits.
  for (genvar slot = 0; slot < 2; slot++) begin : gen_sq_copy_consumer_proof
    wire riscv_pkg::sq_addr_update_t raw_packet =
        slot == 0 ? sq_early_addr_update : sq_early_addr_update_2;
    wire riscv_pkg::sq_addr_update_t delayed_packet =
        slot == 0 ? sq_early_addr_update_q2 : sq_early_addr_update_2_q2;
    wire riscv_pkg::sq_addr_update_t final_packet =
        slot == 0 ? sq_early_addr_update_final : sq_early_addr_update_2_final;
    wire [riscv_pkg::XLEN-1:0] final_hi_addr =
        slot == 0 ? sq_early_addr_hi_final : sq_early_addr_hi_2_final;
    wire [riscv_pkg::XLEN-1:0] pa = slot == 0 ? dmmu_early_pa : dmmu_early2_pa;
    wire mmio = slot == 0 ? dmmu_early_is_mmio : dmmu_early2_is_mmio;
    wire hit = slot == 0 ? dmmu_early_ok : dmmu_early2_ok;
    wire raw_capture = slot == 0 ? sq_early_addr_capture_valid : sq_early_addr_capture_valid_2;
    wire final_capture =
        slot == 0 ? sq_early_addr_capture_valid_final : sq_early_addr_capture_valid_2_final;
    riscv_pkg::sq_addr_update_t reference_packet;
    always_comb begin
      reference_packet = raw_packet;
      if (i_translation_active) begin
        reference_packet.valid   = delayed_packet.valid && hit;
        reference_packet.rob_tag = delayed_packet.rob_tag;
        reference_packet.address = pa;
        reference_packet.is_mmio = mmio;
      end
      assert (final_packet == reference_packet);
      assert (final_hi_addr == reference_packet.address);
      assert (final_capture == (i_translation_active ? reference_packet.valid : raw_capture));
    end
  end
`endif

  // The translated LQ packet carries the S2 PA, or VA and fault kind. Its
  // valid omits recovery kills for timing: killed updates may write payload,
  // but LQ visibility and SQ-check control clear or block on that edge. Only
  // LQ and SQ payload capture use raw pulses; other consumers use dmmu_out_valid.
  //
  // The LQ look-ahead uses the surviving S1 tag or the live issue tag.
  // An address-update packet qualifies the corresponding registered match.
  always_comb begin
    if (lq_translate) begin
      lq_addr_update_final.valid = dmmu_out_lq_capture_valid;
      lq_addr_update_final.rob_tag = dmmu_out_tag;
      lq_addr_update_final.address = dmmu_out_addr;
      lq_addr_update_final.is_mmio = dmmu_out_is_mmio;
      lq_addr_update_final.fault_kind = dmmu_out_fault;
      // RVY: a misaligned capability load is an access fault, whatever kind
      // the MMU resolved the refused op with.
      if (riscv_pkg::RVY && dmmu_out_cheri && dmmu_out_cap_fault)
        lq_addr_update_final.fault_kind = riscv_pkg::DFAULT_ACCESS;
      lq_addr_update_final.amo_rs2 = dmmu_out_amo_rs2;
    end else begin
      lq_addr_update_final = lq_addr_update;
    end
  end

  // A blocked MEM_RS cannot refill stage 2. Repeat its registered load tag
  // through the LQ's direct CAM on every hold edge, so the registered match
  // is still current when the address transfers. On release, look ahead to
  // the new winner as usual. Translation always owns the direct port.
  assign pre_issue_direct = i_translation_active || !mem_rs_fu_ready_base;
  assign pre_issue_direct_tag = i_translation_active ? dmmu_pre_rob_tag : o_mem_rs_issue.rob_tag;
  assign mem_rs_pre_issue_rob_tag_final =
      pre_issue_direct ? pre_issue_direct_tag : mem_rs_pre_issue_rob_tag;
  assign mem_rs_pre_issue_rob_tags_final =
      pre_issue_direct ? {8{pre_issue_direct_tag}} : mem_rs_pre_issue_rob_tags;
  assign mem_rs_pre_issue_needs_lq_final = i_translation_active ? dmmu_pre_needs_lq :
      (mem_rs_pre_issue_needs_lq || (!mem_rs_fu_ready_base && mem_rs_next_issue_needs_lq));

  // ===========================================================================
  // Bus-fault virtual addresses (xtval for Sstvala)
  // ===========================================================================
  // LQ and SQ entries keep only the physical address, so a bus-response
  // access fault cannot take its virtual address from there. Only an LQ or
  // SQ operation owns an address. Use its staged queue bits to qualify the
  // write so a fence can never write by tag. MEM_RS supplies rs1 + imm (the
  // immediate is zero for AMO, LR, SC and cbo.zero), and this table records
  // it by ROB tag, written from registered copies one cycle after issue. A
  // response, and so a bus fault, comes back later than that. A tag is reused
  // only after its instruction has left the ROB, and the next owner issues
  // before it can fault.
  //
  // bus_fault_tag_q names the oldest live instruction whose LQ or SQ result is
  // a bus-response fault. It is set while that result is presented to the MEM
  // adapter, so no later than the edge on which the ROB records the exception;
  // the trap unit latches xtval on a later edge. Such an instruction leaves
  // the ROB only by its trap or by a flush, so a full flush clears the
  // register and a partial flush clears it when it kills that instruction.
  logic issue_va_we_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] issue_va_tag_q;
  logic [riscv_pkg::XLEN-1:0] issue_va_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) issue_va_we_q <= 1'b0;
    else issue_va_we_q <= o_mem_rs_issue.valid &&
        (o_mem_rs_issue.mem_needs_lq || o_mem_rs_issue.mem_needs_sq);
  end
  always_ff @(posedge i_clk) begin
    issue_va_tag_q <= o_mem_rs_issue.rob_tag;
    issue_va_q <= lq_effective_addr;
  end

  logic bus_fault_valid_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] bus_fault_tag_q;
  sdp_dist_ram #(
      .ADDR_WIDTH(riscv_pkg::ReorderBufferTagWidth),
      .DATA_WIDTH(riscv_pkg::XLEN)
  ) u_issue_va (
      .i_clk,
      .i_write_enable (issue_va_we_q),
      .i_write_address(issue_va_tag_q),
      .i_read_address (bus_fault_tag_q),
      .i_write_data   (issue_va_q),
      .o_read_data    (o_head_bus_fault_va)
  );

  // A presented bus fault that this cycle's flush does not kill. An SQ fault
  // is a precise uncached store at the ROB head, so it is the older of two.
  logic lq_bus_fault_live, sq_bus_fault_live, bus_fault_in_valid, bus_fault_keep, bus_fault_take;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] bus_fault_in_tag;
  assign lq_bus_fault_live = lq_fu_complete.valid && lq_fu_complete_bus_error &&
      !speculative_flush_all && !(speculative_flush_en && mem_lq_younger);
  assign sq_bus_fault_live = uncached_store_complete.valid && uncached_store_complete.exception &&
      !speculative_flush_all && !(speculative_flush_en && mem_uncached_store_younger);
  assign bus_fault_in_valid = lq_bus_fault_live || sq_bus_fault_live;
  assign bus_fault_in_tag = sq_bus_fault_live ? uncached_store_complete.tag : lq_fu_complete.tag;
  assign bus_fault_keep = bus_fault_valid_q && !speculative_flush_all &&
      !(speculative_flush_en && is_younger(
      bus_fault_tag_q, i_flush_tag, head_tag
  ));
  assign bus_fault_take = bus_fault_in_valid && (!bus_fault_keep || is_younger(
      bus_fault_tag_q, bus_fault_in_tag, head_tag
  ));
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) bus_fault_valid_q <= 1'b0;
    else bus_fault_valid_q <= bus_fault_keep || bus_fault_in_valid;
  end
  always_ff @(posedge i_clk) begin
    if (bus_fault_take) bus_fault_tag_q <= bus_fault_in_tag;
  end
  assign o_head_bus_fault  = bus_fault_valid_q && (bus_fault_tag_q == head_tag);

  // ===========================================================================
  // Store Queue: Address + Data Update from MEM_RS Issue
  // ===========================================================================
  // Keep the full store address for xtval. Without translation, store_pma_issue
  // rejects out-of-map stores before their SQ entries can drain.
  assign sq_effective_addr = mem_rs_issue_base + o_mem_rs_issue.imm;

  logic sq_addr_is_mmio;
  // MMIO quadrant test; see lq_addr_is_mmio above.
  assign sq_addr_is_mmio = riscv_pkg::pma_device_quadrant(sq_effective_addr);

  // With translation, MMU S2 supplies the checked PA and aligned store data.
  // Faulting updates set neither address-valid nor data-valid. Early prefill
  // may already have set address-valid, but data stays invalid and the store
  // never commits or drains.
  riscv_pkg::sq_addr_update_t sq_addr_update;
  logic sq_addr_update_capture_valid;
  // Prepare the common address and data gate without waiting for the
  // bounds comparison. The selected range result and the PMA verdict
  // can then veto both updates together, including a store-conditional.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic store_update_eligible;
  assign store_update_eligible = o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq &&
      !(riscv_pkg::RVY && mem_iss_early_refusal) &&
      (!i_trap_misaligned_accesses || !store_addr_misaligned);
  logic store_update_without_pma;
  assign store_update_without_pma = store_update_eligible && !mem_iss_range_fault;
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
    if (!i_translation_active)
      assert ((store_update_without_pma && store_addr_pma_ok) ==
          (o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && !store_misalign_issue));
`else
  always @(posedge i_clk)
    if (!i_translation_active)
      assert ((store_update_without_pma && store_addr_pma_ok) ==
          (o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && !store_misalign_issue));
`endif
`endif
  always_comb begin
    if (sq_addr_translate) begin
      sq_addr_update.valid   = dmmu_store_ok;
      sq_addr_update.rob_tag = dmmu_out_tag;
      sq_addr_update.address = dmmu_out_addr;
      sq_addr_update.is_mmio = dmmu_out_is_mmio;
    end else begin
      sq_addr_update.valid   = store_update_without_pma && store_addr_pma_ok;
      sq_addr_update.rob_tag = o_mem_rs_issue.rob_tag;
      sq_addr_update.address = sq_effective_addr;
      sq_addr_update.is_mmio = sq_addr_is_mmio;
    end
  end
  // Capture payload even on faults and flushes for timing. Faults leave data
  // invalid even if early prefill set address-valid; flush invalidates killed
  // entries, so neither can drain. Under translation, raw S2 drives capture
  // while dmmu_store_ok controls visibility.
`ifdef FROST_RVY
  // For a bare store, leave the authority check off the wide payload
  // enables. A held packet can refresh an unresolved entry a cycle early.
  // Only an accepted store sets data-valid. That edge writes the data
  // and any address the early pipeline has yet to supply.
  logic sq_bare_capture;
  assign sq_bare_capture = mem_rs_issue_staged && mem_rs_ready_without_auth &&
      o_mem_rs_issue.mem_needs_sq;
  assign sq_addr_update_capture_valid = sq_addr_translate ?
      dmmu_out_sq_capture_valid : sq_bare_capture;
`else
  assign sq_addr_update_capture_valid = sq_addr_translate ?
      dmmu_out_sq_capture_valid :
      (o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq);
`endif

  // Data update: store data from src2_value (the MMU sideband's delayed
  // copy when translation is active). A scalar or FP store writes a memory
  // image: with RVY the source register can hold a capability, and its
  // metadata and tag are not store data. Both arms take the low MemDataBits,
  // so the stored image does not depend on translation; the MMU sideband is
  // XLEN wide. A capability store (SY) puts the granule as memory takes it
  // on both arms: the low dword, the high dword and the tag to store.
  riscv_pkg::sq_data_update_t sq_data_update;
  logic sq_data_update_capture_valid;
  always_comb begin
    if (sq_data_translate) begin
      sq_data_update.valid   = dmmu_store_ok;
      sq_data_update.rob_tag = dmmu_out_tag;
      sq_data_update.data    = riscv_pkg::ValW'(dmmu_out_store_data);
      // RVY: a capability store's high dword and stored tag were kept at
      // issue (the MMU sideband is XLEN wide).
      if (riscv_pkg::RVY && dmmu_out_is_cap)
        sq_data_update.data = riscv_pkg::ValW'({dmmu_out_store_hi_tag, dmmu_out_store_data});
    end else begin
      sq_data_update.valid = store_update_without_pma && store_addr_pma_ok;
      sq_data_update.rob_tag = o_mem_rs_issue.rob_tag;
      sq_data_update.data = riscv_pkg::ValW'(o_mem_rs_issue.src2_value[riscv_pkg::MemDataBits-1:0]);
      // RVY: a capability store writes the whole granule and its tag.
      if (riscv_pkg::RVY && mem_iss_is_cap)
        sq_data_update.data = riscv_pkg::ValW'({mem_iss_store_hi_tag,
                                               o_mem_rs_issue.src2_value[riscv_pkg::XLEN-1:0]});
    end
  end
  // Visibility is governed by sq_data_update.valid.  This broader write
  // enable only refreshes payload storage that a fault leaves invalid.
  assign sq_data_update_capture_valid = sq_addr_update_capture_valid;

`ifndef SYNTHESIS
`ifndef FORMAL
  // The raw translated-store pulse omits recovery kills, so it may write
  // payload only.  These checks keep any consumer from turning it into
  // architectural visibility or a completion side effect.
  always @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed && (i_translation_active === 1'b1) && !$isunknown(
            {dmmu_out_valid, dmmu_out_sq_capture_valid, dmmu_out_needs_sq,
             sq_addr_update.valid, sq_data_update.valid, dmmu_store_ok,
             dmmu_store_fault, store_issue_fire, dmmu_out_is_sc}
        )) begin
      if (dmmu_out_valid && dmmu_out_needs_sq) begin
        a_dmmu_store_valid_implies_raw_capture :
        assert (dmmu_out_sq_capture_valid)
        else $error("tomasulo_wrapper: translated store valid escaped raw SQ capture");
      end
      if (dmmu_out_sq_capture_valid && !dmmu_out_valid) begin
        a_dmmu_raw_sq_capture_has_no_visibility :
        assert (!sq_addr_update.valid && !sq_data_update.valid)
        else $error("tomasulo_wrapper: killed translated store set SQ visibility");
        a_dmmu_raw_sq_capture_has_no_side_effect :
        assert (!dmmu_store_ok && !dmmu_store_fault && !store_issue_fire &&
                !(dmmu_store_ok && dmmu_out_is_sc))
        else $error("tomasulo_wrapper: killed translated store escaped payload-only capture");
      end
    end
  end
`endif
`endif

  // ===========================================================================
  // Store Queue Instance
  // ===========================================================================
  store_queue #(
      .STORE_WBUF(STORE_WBUF),
      .CACHE_NORMAL_MEMORY(CACHE_NORMAL_MEMORY),
      .CMO_HOME(CMO_HOME),
      .PRECISE_UNCACHED(MEM_RESPONSE_ERRORS),
      .CACHED_BASE(CACHED_BASE),
      .CACHED_SIZE_BYTES(CACHED_SIZE_BYTES),
      .L0_HASH_LSB(3 + $clog2(L0_CACHE_DEPTH)),
      // sq_alloc_req.valid derives from mem_rs_dispatch_valid(_2), which
      // dispatch gates on the SQ's registered conservative room flags, so the
      // local re-checks are redundant (see the parameter comment).
      .TRUST_DISPATCH_VALID(1'b1)
  ) u_sq (
      .i_coherent_store_pending(sq_store_pending),
      .i_coherent_store_ready(sq_store_ready),
      .i_coherent_sc_pending(i_coherent_sc_pending),
      .i_coherent_sc_tag(o_coherent_sc_tag),
      .o_coherent_write_sc(sq_wr_sc),
      .o_coherent_write_zero(sq_wr_zero),
      .o_cmo_valid(o_cmo_valid),
      .o_cmo_kind(o_cmo_kind),
      .o_cmo_addr(o_cmo_addr),
      .i_cmo_ready(i_cmo_ready),
      .i_cmo_done(i_cmo_done),
      .o_coherent_write_more(sq_wr_more),
      .o_coherent_next_same(sq_wr_next_same),
      .o_cursor_waits_drain(sq_waits_drain),
      .o_coherent_write_tag(sq_wr_tag),
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),

      // Allocation (from dispatch)
      .i_alloc(sq_alloc_req),
      .i_alloc_2(sq_alloc_req_2),
      .o_full(sq_full_exact),
      .o_full_for_2(sq_full_for_2_exact),
      .o_dispatch_full(o_sq_full),
      .o_dispatch_full_for_2(o_sq_full_for_2),

      // The slots have distinct ROB tags, so early updates target distinct SQ
      // entries. Translation adds two cycles and requires a permitted MMU hit.
      .i_early_addr_update(sq_early_addr_update_final),
      .i_early_addr_update_2(sq_early_addr_update_2_final),
      .i_early_addr_hi(sq_early_addr_hi_final),
      .i_early_addr_hi_2(sq_early_addr_hi_2_final),
      .i_early_addr_capture_valid(sq_early_addr_capture_valid_final),
      .i_early_addr_capture_valid_2(sq_early_addr_capture_valid_2_final),

      // Address update (from MEM_RS issue)
      .i_addr_update              (sq_addr_update),
      .i_vmt                      (i_vmt),
      .i_addr_update_capture_valid(sq_addr_update_capture_valid),

      // Data update (from MEM_RS issue)
      .i_data_update              (sq_data_update),
      .i_data_update_capture_valid(sq_data_update_capture_valid),

      // Registered SQ commit, delayed one cycle for timing.
      .i_commit_valid  (sq_commit_valid),
      .i_commit_rob_tag(commit_q_tag),

      // Registered slot-2 commit; the tag is meaningful only when valid.
      .i_commit_valid_2  (sq_commit_valid_2),
      .i_commit_rob_tag_2(commit_q_2_tag),

      // Commit pulses without the full-flush mask, for the forwarding probe's
      // scan only (see the sq_commit_valid_scan definition above for the
      // contract).
      .i_commit_valid_scan  (sq_commit_valid_scan),
      .i_commit_valid_scan_2(sq_commit_valid_scan_2),

      // Raw ROB store commits clear committed-empty one cycle before registered
      // commit reaches the SQ. Otherwise a trap could see an empty SQ and flush
      // a retired store. ROB commit is suppressed during flush.
      .i_commit_valid_comb(commit_store_like_raw),

      // Slot 2 likewise: commit_bus_2_q_valid is still one cycle away from
      // the SQ.
      .i_commit_valid_comb_2(commit_2_store_like_raw),

      // Store-to-load forwarding (from LQ)
      .i_sq_check_capture_valid  (sq_check_capture_valid),
      .i_sq_check_addr           (sq_check_addr),
      .i_sq_check_addr_b         (sq_check_addr_b),
      .i_sq_check_addr_c         (sq_check_addr_c),
      .i_sq_check_addr_d         (sq_check_addr_d),
      .i_sq_check_rob_tag        (sq_check_rob_tag),
      .i_sq_check_size           (sq_check_size),
      .o_sq_all_older_addrs_known(sq_all_older_addrs_known),
      .o_sq_forward              (sq_forward_sq),

      // Memory write interface (external)
      .i_alloc_cap                  (rvy_alloc_cap),
      .i_alloc_cap_2                (rvy_alloc_cap_2),
      .i_sq_check_cap               (lq_sq_check_cap),
      .o_mem_write_cap              (sq_wr_cap),
      .o_mem_write_hi               (sq_wr_hi),
      .o_mem_write_ctag             (sq_wr_ctag),
`endif
`ifdef L0_STORE_BOUNDARY_PROOF
      .o_mem_write_en               (o_sq_mem_write_en),
      .o_mem_write_addr             (o_sq_mem_write_addr),
      .o_mem_write_data             (o_sq_mem_write_data),
      .o_mem_write_byte_en          (o_sq_mem_write_byte_en),
      .o_mem_write_buffered         (o_sq_mem_write_buffered),
      .o_mem_write_size             (o_sq_mem_write_size),
      .o_mem_write_is_mmio          (o_sq_mem_write_is_mmio),
      .o_mem_write_is_cached        (o_sq_mem_write_is_cached),
`else
      .o_route_write_en             (sq_route_en),
      .o_route_write_cached         (sq_route_cached),
      .o_route_write_sector         (sq_route_sector),
      .o_mem_write_en               (sq_wr_en),
      .o_mem_write_addr             (sq_wr_addr),
      .o_mem_write_data             (sq_wr_data),
      .o_mem_write_byte_en          (sq_wr_byte_en),
      .o_mem_write_buffered         (sq_wr_buffered),
      .o_mem_write_size             (sq_wr_size),
      .o_mem_write_is_mmio          (sq_wr_is_mmio),
      .o_mem_write_is_cached        (sq_wr_is_cached),
`endif

`ifndef L0_STORE_BOUNDARY_PROOF
      .i_mem_write_done             (sq_wr_done),
      .i_mem_write_error            (sq_wr_error),
      .o_uncached_store_pending,
      .i_uncached_store_shield,
      .i_head_side_effects_allowed  (!i_commit_hold && !i_backend_recovery_hold && o_head_valid),
      .i_uncached_sc_success        (uncached_sc_success),
      .i_uncached_sc_tag            (sc_resolution.tag),
      .o_uncached_store_complete    (uncached_store_complete),
      .o_uncached_store_wakeup_valid({fp_store_reply, mem_store_reply, mul_store_reply,
                                      int_store_reply}),
      .i_uncached_store_result_ready(uncached_store_result_ready),

      // L0 cache invalidation (to LQ)
`endif
      .o_cache_invalidate_valid(sq_cache_invalidate_valid),
      .o_cache_invalidate_addr(sq_cache_invalidate_addr),
      .o_cache_invalidate_index_lo(sq_cache_invalidate_index_lo),
      .o_cache_invalidate_block(sq_cache_invalidate_block),
      .o_cache_store_writethrough(sq_cache_store_writethrough),

`ifdef L0_STORE_BOUNDARY_PROOF
      .*
  );
`else
      // SC discard (pipelined: uses commit_bus_q)
      .i_sc_discard        (sc_discard),
      .i_sc_discard_rob_tag(commit_q_tag),

      // ROB head tag
      .i_rob_head_tag(head_tag),

      // Flush
      .i_flush_en(i_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_flush_all(full_flush_all),
      .i_flush_after_head_commit(i_flush_after_head_commit),

      // Status
      .o_exclude_live        (sq_exclude_live),
      .o_exclude_single      (sq_exclude_single),
      .o_exclude_key         (sq_exclude_key),
      .o_empty               (sq_empty_exact),
      .o_dispatch_empty      (o_sq_empty),
      .o_committed_empty     (sq_committed_empty),
      .o_committed_empty_rob (sq_committed_empty_rob),
      .o_committed_empty_trap(o_sq_committed_empty_trap),
      .o_committed_empty_lq  (sq_committed_empty_lq),
      .o_count               (sq_count_exact),
      .o_dispatch_count      (o_sq_count)
  );

  // ===========================================================================
  // Post-commit write buffer
  // ===========================================================================
  if (STORE_WBUF) begin : gen_store_wbuf
    // A short burst cannot hide the registered gather/drain latency at
    // FENCE. Vector memory also needs older scalar stores to become visible
    // before it can run. Use the previous nonempty interval to predict when
    // to send stores straight to the L1D and when to gather a scalar stream.
    // Count one buffer's worth of dwords, saturating at capacity.
    localparam int unsigned Beats = 4 * riscv_pkg::StoreWbufDepth;
    localparam int unsigned BeatW = $clog2(Beats + 1);
    logic [BeatW-1:0] beats_q;
    logic vector_q, direct_q;
    logic unused_wbuf_en, buffer_ready, buffer_done, buffer_error, buffer_next_same;
    logic wbuf_empty;
    wire gather_store = sq_wr_is_cached && !sq_wr_sc && !sq_wr_is_mmio;
    wire fence = commit_bus_q_valid && commit_bus_q.is_fence;
    // No request can launch on the old credit and take the new route.
    // A younger allocated store can conservatively defer the switch.
    wire drained = sq_empty_exact && sq_committed_empty && !sq_wr_en && wbuf_empty;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        direct_q <= 1'b0;
        vector_q <= 1'b0;
        beats_q  <= '0;
      end else if (fence) begin
        if (drained && beats_q != '0) direct_q <= vector_q || beats_q < BeatW'(Beats);
        vector_q <= 1'b0;
        beats_q  <= '0;
      end else begin
        if (o_vcfg_commit.valid || !i_vmem_quiet) vector_q <= 1'b1;
        if (sq_wr_en && gather_store && beats_q < BeatW'(Beats)) beats_q <= beats_q + 1'b1;
      end
    end

    // With no drain the buffer already passes through the SQ payload. Route
    // valid, credit, lookahead and completion as a unit, including errors.
    // No absorbed acknowledgement or buffer forward is possible in direct mode.
    // The buffer passes every non-gather write. Select the registered drain
    // or SQ pulse here so returning credit need not traverse the absorb logic.
    // Route the address and tier here too. The buffer keeps the original
    // sector for gathering. The router and L0 take the matching SQ copy.
    assign o_sq_mem_write_addr = wbuf_drain_write ? wbuf_drain_addr :
        {sq_route_sector, sq_wr_addr[4:0]};
    assign o_sq_mem_write_is_cached = wbuf_drain_write || sq_route_cached;
    wire route_gather = sq_route_cached && !sq_wr_sc && !sq_wr_is_mmio;
    assign o_sq_mem_write_en = wbuf_drain_write || (sq_route_en && (direct_q || !route_gather));
    assign o_coherent_next_same = direct_q ? sq_wr_next_same : buffer_next_same;
    assign sq_wr_done = direct_q ? i_sq_mem_write_done : buffer_done;
    assign sq_wr_error = direct_q ? i_sq_mem_write_error : buffer_error;
    assign sq_store_ready = direct_q ? i_coherent_store_ready : buffer_ready;

`ifndef SYNTHESIS
    // Random start leaves direct_q, the buffer and reset arbitrary, and a clock
    // edge can come before reset: check the direct route only after reset has
    // been sampled. Formal starts in reset. The SQ proves the copies equal
    // after one edge.
`ifdef FORMAL
    wire route_reset_seen_q = 1'b1;
`else
    logic route_reset_seen_q = 1'b0;
    always_ff @(posedge i_clk) if (!i_rst_n) route_reset_seen_q <= 1'b1;
`endif
    always_ff @(posedge i_clk) begin
      if (route_reset_seen_q && i_rst_n)
        p_write_route : assert (o_sq_mem_write_en == (unused_wbuf_en || (direct_q && sq_wr_en)));
      if (route_reset_seen_q && i_rst_n && direct_q) begin
        p_bypass_idle :
        assert (wbuf_empty && !unused_wbuf_en && !buffer_done && !wbuf_forward.match);
        p_bypass_ack : assert (o_sq_mem_write_en == sq_wr_en && sq_wr_done == i_sq_mem_write_done);
        if (sq_wr_en)
          p_direct_payload :
          assert ({o_sq_mem_write_addr, o_sq_mem_write_data, o_sq_mem_write_byte_en,
                   o_coherent_write_zero, o_coherent_write_sc, o_coherent_sq_write_tag} ==
                  {sq_wr_addr, sq_wr_data, sq_wr_byte_en, sq_wr_zero, sq_wr_sc, sq_wr_tag});
      end
    end
`endif

    logic [$clog2(riscv_pkg::StoreWbufDepth+1)-1:0] wbuf_count_raw;
    logic [2:0] wbuf_drain_index_lo;
    logic wbuf_drain_writethrough;
    store_wbuf #(
        .L0_HASH_LSB(3 + $clog2(L0_CACHE_DEPTH))
    ) u_wbuf (
        .i_clk,
        .i_rst_n,
        .i_fence              (fence),
        .i_sq_write_en        (sq_wr_en && !direct_q),
        .i_sq_write_addr      (sq_wr_addr),
        .i_sq_write_data      (sq_wr_data),
        .i_sq_write_byte_en   (sq_wr_byte_en),
        .i_sq_write_size      (sq_wr_size),
        .i_sq_write_buffered  (sq_wr_buffered),
        .i_sq_write_is_mmio   (sq_wr_is_mmio),
        .i_sq_write_is_cached (sq_wr_is_cached),
        .i_sq_write_sc        (sq_wr_sc),
        .i_sq_write_zero      (sq_wr_zero),
        .i_sq_write_more      (sq_wr_more),
        .i_sq_write_tag       (sq_wr_tag),
        .i_sq_write_cap       (sq_wr_cap),
        .i_sq_write_hi        (sq_wr_hi),
        .i_sq_write_ctag      (sq_wr_ctag),
        .i_sq_waits_drain     (sq_waits_drain),
        .o_sq_write_done      (buffer_done),
        .o_sq_write_error     (buffer_error),
        .o_sq_store_ready     (buffer_ready),
        .o_sq_store_pending   (sq_store_pending),
        .i_l1d_store_ready    (i_coherent_store_ready),
        .i_l1d_store_pending  (i_coherent_store_pending),
        .o_write_en           (unused_wbuf_en),
        .o_write_addr         (),
        .o_write_data         (o_sq_mem_write_data),
        .o_write_byte_en      (o_sq_mem_write_byte_en),
        .o_write_size         (o_sq_mem_write_size),
        .o_write_buffered     (normal_write_buffered),
        .o_write_is_mmio      (o_sq_mem_write_is_mmio),
        .o_write_is_cached    (),
        .o_write_sc           (o_coherent_write_sc),
        .o_write_zero         (o_coherent_write_zero),
        .o_write_more         (o_coherent_write_more),
        .o_next_same          (buffer_next_same),
        .o_write_tag          (o_coherent_sq_write_tag),
        .o_write_cap          (o_sq_mem_write_cap),
        .o_write_hi           (o_sq_mem_write_hi),
        .o_write_ctag         (o_sq_mem_write_ctag),
        .i_write_done         (i_sq_mem_write_done && !direct_q),
        .i_write_error        (i_sq_mem_write_error && !direct_q),
        .i_check_capture_valid(sq_check_capture_valid),
        .i_check_addr         (sq_check_addr),
        .i_check_size         (sq_check_size),
        .i_check_cap          (lq_sq_check_cap),
        .o_forward            (wbuf_forward),
        .o_fill_veto          (wbuf_fill_veto),
`ifdef WBUF_FILL_VETO_PROOF
        .i_f_read_addr        (o_lq_mem_read_addr),
        .o_f_held_beat        (f_held_beat),
`endif
        .i_lq_launch_blocked  (lq_mem_launch_blocked),
        .o_empty              (wbuf_empty),
        .o_count              (wbuf_count_raw),
        .o_drain_write        (wbuf_drain_write),
        .o_drain_addr         (wbuf_drain_addr),
        .o_drain_index_lo     (wbuf_drain_index_lo),
        .o_drain_writethrough (wbuf_drain_writethrough),
        .o_exclude_present_a  (wbuf_exclude_present_a),
        .o_exclude_present_b  (wbuf_exclude_present_b),
        .o_exclude_block      (wbuf_exclude_block)
    );
    // A drain, or the SQ's own pulse: a pass-through write (the buffer is
    // empty) or a Zicbom pulse (no write on the SQ port). An absorbed write
    // reaches the L0 when it drains.
    assign l0_inv_valid = wbuf_drain_write ||
        (sq_cache_invalidate_valid &&
         !(sq_wr_en && !direct_q && gather_store));
    // The router already selects the drain address when draining and
    // the matching SQ address otherwise. The SQ uses sq_wr_addr for invalidation,
    // including a maintenance operation without a data write.
    assign l0_inv_addr = o_sq_mem_write_addr;
    assign l0_inv_index_lo = wbuf_drain_write ? wbuf_drain_index_lo :
        sq_cache_invalidate_index_lo;
    // RVY: a capability drain writes both dwords of its granule and pulses
    // the whole block, as the SQ's capability store does.
    assign l0_inv_block = wbuf_drain_write ?
        (o_coherent_write_zero || (riscv_pkg::RVY && o_sq_mem_write_cap)) :
        sq_cache_invalidate_block;
    assign l0_store_writethrough = wbuf_drain_write ? wbuf_drain_writethrough :
        sq_cache_store_writethrough;
    assign wbuf_count = 3'(wbuf_count_raw);
    // A store in the buffer is older than every load in the LQ: the SQ's
    // result wins when it matches (its stores are younger), else the buffer's.
    assign sq_forward.match = sq_forward_sq.match || wbuf_forward.match;
    assign sq_forward.can_forward = sq_forward_sq.match ? sq_forward_sq.can_forward :
        wbuf_forward.can_forward;
    assign sq_forward.data = sq_forward_sq.match ? sq_forward_sq.data : wbuf_forward.data;
    assign lq_sq_empty = o_sq_empty && wbuf_empty;
  end else begin : gen_no_store_wbuf
    assign o_sq_mem_write_en = sq_wr_en;
    assign o_sq_mem_write_addr = sq_wr_addr;
    assign o_sq_mem_write_data = sq_wr_data;
    assign o_sq_mem_write_byte_en = sq_wr_byte_en;
    assign o_sq_mem_write_size = sq_wr_size;
    assign normal_write_buffered = sq_wr_buffered;
    assign o_sq_mem_write_is_mmio = sq_wr_is_mmio;
    assign o_sq_mem_write_is_cached = sq_wr_is_cached;
    assign o_coherent_write_sc = sq_wr_sc;
    assign o_coherent_write_zero = sq_wr_zero;
    assign o_coherent_write_more = sq_wr_more;
    assign o_coherent_next_same = sq_wr_next_same;
    assign o_coherent_sq_write_tag = sq_wr_tag;
    assign o_sq_mem_write_cap = sq_wr_cap;
    assign o_sq_mem_write_hi = sq_wr_hi;
    assign o_sq_mem_write_ctag = sq_wr_ctag;
    assign sq_wr_done = i_sq_mem_write_done;
    assign sq_wr_error = i_sq_mem_write_error;
    assign sq_store_ready = i_coherent_store_ready;
    assign sq_store_pending = i_coherent_store_pending;
    assign sq_forward = sq_forward_sq;
    assign wbuf_forward = '0;
    assign wbuf_fill_veto = 1'b0;
    assign lq_sq_empty = o_sq_empty;
    assign wbuf_exclude_present_a = '0;
    assign wbuf_exclude_present_b = '0;
    assign wbuf_exclude_block = 1'b0;
    assign wbuf_drain_write = 1'b0;
    assign wbuf_drain_addr = '0;
    assign wbuf_count = '0;
    assign l0_inv_valid = sq_cache_invalidate_valid;
    assign l0_inv_addr = sq_cache_invalidate_addr;
    assign l0_inv_index_lo = sq_cache_invalidate_index_lo;
    assign l0_inv_block = sq_cache_invalidate_block;
    assign l0_store_writethrough = sq_cache_store_writethrough;
    logic unused_wbuf;
    assign unused_wbuf = ^{lq_mem_launch_blocked, wbuf_forward, sq_waits_drain};
  end

  // ===========================================================================
  // FP Shim: FP_RS issue -> fp_engine (every FP compute operation) ->
  // fu_complete_t
  // ===========================================================================
  // FP_RS guarantees a bubble after an issue covered by a flush.
  // The shim uses that bubble to squash a launch without delaying its enables.
  fp_shim #(
      .LAUNCH_SQUASH(1'b1),
      .PIPELINE     (1'b1)
  ) u_fp_shim (
      .i_clk           (i_clk),
      .i_rst_n         (i_rst_n),
      .i_rs_issue      (fp_rs_issue_w),
      .o_fu_complete   (fp_shim_out),
      .o_fu_busy       (fp_busy),
      .o_pipe_complete (fp_pipe_out),
      // The adapter takes the FIFO head whenever it holds nothing.
      .i_pipe_accepted (!fp_pipe_adapter_result_pending),
      .o_pipe_busy     (fp_pipe_busy),
      .o_pipe_active   (fp_pipe_active),
      .o_fwd_wake_valid(fp_fwd_wake_valid),
      .o_fwd_wake_tag  (fp_fwd_wake_tag),
      .o_fwd_value     (fp_fwd_value),
      .i_flush         (speculative_flush_all),
      .i_flush_en      (speculative_flush_en),
      .i_flush_tag     (i_flush_tag),
      .i_rob_head_tag  (head_tag)
  );

  // ===========================================================================
  // FP CDB Adapter: result holding register -> CDB arbiter slot 4
  // ===========================================================================
  fu_cdb_adapter #(
      .ALLOW_GRANT_REFILL(1'b0),
      .REGISTER_OUTPUT(1'b1)
  ) u_fp_adapter (
      .i_clk              (i_clk),
      .i_rst_n            (i_rst_n),
      .i_fu_result        (fp_shim_out),
      .i_fu_result_younger(1'b0),
      .o_fu_complete      (fp_adapter_to_arbiter),
      .o_held_value       (),
      .i_grant            (o_cdb_grant[4]),
      .o_result_pending   (fp_adapter_result_pending),
      .o_result_full      (),
      .i_flush            (speculative_flush_all),
      .i_flush_en         (speculative_flush_en),
      .i_flush_tag        (i_flush_tag),
      .i_rob_head_tag     (head_tag)
  );

  // ===========================================================================
  // FP pipeline CDB adapter: FIFO head -> CDB arbiter slot 6 (FU_FP_DIV)
  // ===========================================================================
  // The head comes from registers (FIFO count, flushed bits, LUTRAM), so it
  // passes straight through; an ungranted result waits here and the FIFO
  // holds the rest.
  fu_cdb_adapter #(
      .ALLOW_GRANT_REFILL(1'b0),
      .REGISTER_OUTPUT(1'b0)
  ) u_fp_pipe_adapter (
      .i_clk              (i_clk),
      .i_rst_n            (i_rst_n),
      .i_fu_result        (fp_pipe_out),
      .i_fu_result_younger(1'b0),
      .o_fu_complete      (fp_pipe_adapter_to_arbiter),
      .o_held_value       (),
      // Slot 6's grant is the pipeline's only while cpu_ooo presents nothing there.
      .i_grant            (o_cdb_grant[riscv_pkg::FU_FP_DIV] && !i_fu_complete_6.valid),
      .o_result_pending   (fp_pipe_adapter_result_pending),
      .o_result_full      (),
      .i_flush            (speculative_flush_all),
      .i_flush_en         (speculative_flush_en),
      .i_flush_tag        (i_flush_tag),
      .i_rob_head_tag     (head_tag)
  );

  // The FIFO removes its head as soon as the adapter is empty. Check both
  // outcomes of that transfer at the real adapter and registered CDB. With
  // a stalled grant the same word must remain present on every later edge.
`ifndef SYNTHESIS
`ifndef FORMAL
`define FP_ROUTE_CHECKS_PROOF
`endif
`endif
`ifdef FP_FORWARD_ROUTE_PROOF
`define FP_ROUTE_CHECKS_PROOF
`endif
`ifdef FP_ROUTE_CHECKS_PROOF
  if (1'b1) begin : gen_forward_route
    localparam int TagWidth = riscv_pkg::ReorderBufferTagWidth;
    wire pending = fp_pipe_adapter_result_pending;
    wire grant = o_cdb_grant[riscv_pkg::FU_FP_DIV] && !i_fu_complete_6.valid;
    riscv_pkg::fu_complete_t source;
    assign source = pending ? fp_pipe_adapter_to_arbiter : fp_pipe_out;
    wire killed = speculative_flush_all || (speculative_flush_en &&
        is_younger(source.tag, i_flush_tag, head_tag));
    logic expect_hold_q, expect_cdb_q;
    logic [TagWidth-1:0] tag_q;
    logic [riscv_pkg::ValW-1:0] value_q;
    wire hold_killed = speculative_flush_all || (speculative_flush_en &&
        is_younger(tag_q, i_flush_tag, head_tag));
    wire lane0 = cdb_bus_valid && cdb_bus.fu_type == riscv_pkg::FU_FP_DIV &&
                 cdb_bus.tag == tag_q && cdb_bus.value == value_q;
    wire lane1 = cdb_bus_2_valid && cdb_bus_2.fu_type == riscv_pkg::FU_FP_DIV &&
                 cdb_bus_2.tag == tag_q && cdb_bus_2.value == value_q;
`ifdef FP_FORWARD_ROUTE_PROOF
    logic armed = 1'b0;
    always @(posedge i_clk) if (!i_rst_n) armed <= 1'b1;
`define FP_ROUTE_CHECK(name, condition) name: assert (condition);
`else
    wire armed = sc_check_armed;
`define FP_ROUTE_CHECK(name, condition) begin : name if (!(condition)) $error("%m"); end
`endif
    always @(posedge i_clk) begin
      if (!i_rst_n) begin
        expect_hold_q <= 1'b0;
        expect_cdb_q <= 1'b0;
      end else begin
        expect_hold_q <= source.valid && !killed && !grant;
        expect_cdb_q <= source.valid && !killed && grant;
        tag_q <= source.tag;
        value_q <= source.value;
        if (armed) begin
          `FP_ROUTE_CHECK(p_fifo_accept, u_fp_shim.i_pipe_accepted == !pending)
          if (expect_hold_q && !hold_killed) begin
            `FP_ROUTE_CHECK(p_adapter_retains_offer, pending && fp_pipe_adapter_to_arbiter.valid &&
                           fp_pipe_adapter_to_arbiter.tag == tag_q &&
                           fp_pipe_adapter_to_arbiter.value == value_q)
          end
`ifdef FP_FORWARD_ROUTE_PROOF
          c_held_grant : cover (expect_hold_q && !hold_killed && grant && pending);
          c_grant_lane0 : cover (expect_cdb_q && lane0 && |value_q);
          c_grant_lane1 : cover (expect_cdb_q && lane1 && |value_q);
`endif
          if (expect_cdb_q) begin
            `FP_ROUTE_CHECK(p_grant_registers_offer, lane0 ^ lane1)
          end
          // If slot 6 is available, failure to request service could otherwise
          // leave a correctly held result waiting forever.
          if (source.valid && !killed && !i_fu_complete_6.valid &&
              $onehot0({cdb_arb_in_1.valid, cdb_arb_in_3.valid, cdb_arb_in_0.valid,
                        cdb_arb_in_7.valid, cdb_arb_in_2.valid})) begin
            `FP_ROUTE_CHECK(p_available_slot_grants, grant)
          end
        end
      end
    end
  end
`undef FP_ROUTE_CHECK
`undef FP_ROUTE_CHECKS_PROOF
`endif

  // A forward offer is made one edge before its data. Keep it until the
  // registered CDB delivers it or recovery kills this generation of the tag.
  // Standalone cocotb tops also run the checks when Verilator assertions are off.
`ifndef SYNTHESIS
`ifndef FORMAL
`define FP_WRAPPER_CHECKS_PROOF
`endif
`endif
`ifdef FP_FORWARD_WAKE_PROOF
`define FP_WRAPPER_CHECKS_PROOF
`endif
`ifdef FP_WRAPPER_CHECKS_PROOF
  if (1'b1) begin : gen_forward_contract
    localparam int TagWidth = riscv_pkg::ReorderBufferTagWidth;
`ifdef FP_FORWARD_WAKE_PROOF
    (* anyseq *) logic [TagWidth-1:0] reset_choice;
    logic [TagWidth-1:0] watched_tag;
    always @(posedge i_clk) if (!i_rst_n) watched_tag <= reset_choice;
    localparam int Watches = 1;
    logic armed = 1'b0;
    always @(posedge i_clk) if (!i_rst_n) armed <= 1'b1;
`define FP_WRAPPER_CHECK(name, condition) name: assert (condition);
`else
    localparam int Watches = riscv_pkg::ReorderBufferDepth;
    wire armed = sc_check_armed;
`define FP_WRAPPER_CHECK(name, condition) begin : name if (!(condition)) $error("%m %d", tag); end
`endif
    // rs_divide_gate allows an arbitrary finish while busy. An unsquashed
    // engine issue must set busy on the next edge and is its only way to rise.
    wire engine_busy = u_fp_rs.i_divider_busy;
    logic engine_busy_q, engine_launch_q;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        engine_busy_q   <= 1'b0;
        engine_launch_q <= 1'b0;
      end else begin
        engine_busy_q   <= engine_busy;
        engine_launch_q <= u_fp_rs.o_issue.valid && u_fp_rs.stage2_is_divide &&
                           !u_fp_rs.stage2_should_flush;
        if (armed && (engine_launch_q || !engine_busy_q)) begin
`ifdef FP_FORWARD_WAKE_PROOF
          p_engine_busy_transition : assert (engine_busy == engine_launch_q);
`else
          if (engine_busy !== engine_launch_q)
            $error("%m: FP station busy=%b after busy=%b, unsquashed engine issue=%b",
                   engine_busy, engine_busy_q, engine_launch_q);
`endif
        end
      end
    end

    // A slot-6 service opportunity is independent of the pipeline request:
    // the vector input is idle and at most one higher-priority FU requests.
    wire service = !i_fu_complete_6.valid && $onehot0({
      cdb_arb_in_1.valid, cdb_arb_in_3.valid, cdb_arb_in_0.valid,
      cdb_arb_in_7.valid, cdb_arb_in_2.valid
    });
    // At most 16 FIFO entries and one held result can be ahead. A held grant
    // cannot refill on the same edge. Allow two service edges per result,
    // plus the tail capture and registered broadcast edges.
    localparam int ServiceLimit = 2 * (16 + 1) + 2;
    for (genvar k = 0; k < Watches; k++) begin : gen_tag
`ifdef FP_FORWARD_WAKE_PROOF
      wire [TagWidth-1:0] tag = watched_tag;
`else
      wire [TagWidth-1:0] tag = TagWidth'(k);
`endif
      wire killed = speculative_flush_all ||
          (speculative_flush_en && is_younger(tag, i_flush_tag, head_tag));
      wire wake = fp_fwd_wake_valid && fp_fwd_wake_tag == tag;
      wire issue = fp_rs_issue_w.valid && fp_rs_issue_w.rob_tag == tag;
      wire allocated = (i_alloc_req.alloc_valid && o_alloc_resp.alloc_ready &&
                        o_alloc_resp.alloc_tag == tag) ||
                       (i_alloc_req_2.alloc_valid && o_alloc_resp_2.alloc_ready &&
                        o_alloc_resp_2.alloc_tag == tag);
      wire bus0 = cdb_bus_valid && cdb_bus.tag == tag;
      wire bus1 = cdb_bus_2_valid && cdb_bus_2.tag == tag;
      wire station0 = fp_rs_cdb_0.valid && fp_rs_cdb_0.tag == tag;
      wire station1 = fp_rs_cdb_1.valid && fp_rs_cdb_1.tag == tag;
      wire held = fp_pipe_adapter_result_pending && fp_pipe_adapter_to_arbiter.valid &&
                  fp_pipe_adapter_to_arbiter.tag == tag;
      logic issued_q, offer_q, wake_q, take_word_q;
`ifdef FP_FORWARD_WAKE_PROOF
      logic killed_offer_q;
      always_ff @(posedge i_clk) begin
        if (!i_rst_n || allocated) killed_offer_q <= 1'b0;
        else if (offer_q && killed) killed_offer_q <= 1'b1;
      end
`endif
      // The forwarded FP word, zero-extended as an FP result is on the CDB.
      logic [riscv_pkg::ValW-1:0] word_q;
      logic [$clog2(ServiceLimit+1)-1:0] services_q;

      always_ff @(posedge i_clk) begin
        if (!i_rst_n) begin
          issued_q <= 1'b0;
          offer_q <= 1'b0;
          wake_q <= 1'b0;
          take_word_q <= 1'b0;
          services_q <= '0;
        end else begin
          // Keep the raw previous wake for the two-cycle exclusion, including
          // a wake coincident with a flush. Only surviving offers capture data.
          // offer_q rises on the wake edge while take_word_q captures word_q
          // one cycle later from fp_fwd_value. The registered-CDB word check
          // reads word_q without gating out that capture cycle because the
          // fp_shim result FIFO has no same-cycle bypass, so a broadcast for
          // tag cannot arrive before word_q is loaded. Adding a FIFO bypass
          // would require gating the word_q check or comparing fp_fwd_value
          // while take_word_q is high.
          wake_q <= wake;
          take_word_q <= wake && !killed;
          if (take_word_q) word_q <= riscv_pkg::ValW'(fp_fwd_value);
          if (killed || bus0 || bus1) begin
            issued_q <= 1'b0;
            offer_q <= 1'b0;
          end else begin
            if (issue) issued_q <= 1'b1;
            if (wake) offer_q <= 1'b1;
          end
          if (!offer_q || killed || bus0 || bus1) services_q <= '0;
          else if (service) services_q <= services_q + 1'b1;

          if (armed) begin
            if (issue) begin
              `FP_WRAPPER_CHECK(p_fresh_fp_issue, !issued_q)
              `FP_WRAPPER_CHECK(p_pipeline_credit, !fp_pipe_busy)
              `FP_WRAPPER_CHECK(p_engine_class, u_fp_rs.stage2_is_divide == u_fp_shim.eng_issue)
              if (u_fp_shim.eng_issue) begin
                `FP_WRAPPER_CHECK(p_engine_available, !fp_busy && !fp_adapter_result_pending)
              end
            end
            if (allocated) begin
              `FP_WRAPPER_CHECK(p_no_reallocation, !(issued_q || wake || offer_q))
            end
            if (wake) begin
              `FP_WRAPPER_CHECK(p_wake_has_issuer, issued_q)
            end
            if (wake || wake_q) begin
              `FP_WRAPPER_CHECK(p_wake_excludes_lane0, !station0)
              `FP_WRAPPER_CHECK(p_wake_excludes_lane1, !station1)
            end
            if (offer_q && !killed) begin
              `FP_WRAPPER_CHECK(p_offer_rob_owner, rob_entry_valid[tag])
              `FP_WRAPPER_CHECK(p_offer_retained,
                                u_fp_shim.g_pipe.forward_resident[tag] || held || bus0 || bus1)
              `FP_WRAPPER_CHECK(p_station_offer_owner, !(station0 || station1) || bus0 || bus1)
              if (bus0) begin
                `FP_WRAPPER_CHECK(p_forward_word_lane0,
                                  cdb_bus.fu_type == riscv_pkg::FU_FP_DIV &&
                                  cdb_bus.value == word_q)
              end
              if (bus1) begin
                `FP_WRAPPER_CHECK(p_forward_word_lane1,
                                  cdb_bus_2.fu_type == riscv_pkg::FU_FP_DIV &&
                                  cdb_bus_2.value == word_q)
              end
              `FP_WRAPPER_CHECK(p_forward_service, int'(services_q) < ServiceLimit)
            end
          end
        end
      end
`ifdef FP_FORWARD_WAKE_PROOF
      always @(posedge i_clk) if (armed && i_rst_n) begin
        c_wake : cover (wake && !killed);
        c_word_lane0 :
        cover (offer_q && !killed && bus0 && |word_q &&
               cdb_bus.fu_type == riscv_pkg::FU_FP_DIV && cdb_bus.value == word_q);
        c_word_lane1 :
        cover (offer_q && !killed && bus1 && |word_q &&
               cdb_bus_2.fu_type == riscv_pkg::FU_FP_DIV && cdb_bus_2.value == word_q);
        c_wake_with_early_load : cover (wake && fp_rs_early_load_injected && !killed);
        c_reuse_after_killed_offer : cover (killed_offer_q && allocated);
        c_offer_full_kill : cover (offer_q && speculative_flush_all);
        c_offer_partial_kill : cover (offer_q && killed && !speculative_flush_all);
        c_offer_survives_partial : cover (offer_q && speculative_flush_en && !killed);
      end
`endif
    end
  end
`undef FP_WRAPPER_CHECK
`undef FP_WRAPPER_CHECKS_PROOF
`endif

  // ===========================================================================
  // Backend Profiling Counters
  // ===========================================================================
  // PERF_COUNTERS enables tomasulo_perf_counters.
  generate
    if (PERF_COUNTERS != 0) begin : gen_perf_counters
      tomasulo_perf_counters #(
          .INT_RS_DEPTH(INT_RS_DEPTH),
          .LocalResetCopy(1'b1)
      ) tomasulo_perf_counters_inst (
          .i_clk,
          .i_rst_n,
          .i_rob_perf_events(rob_perf_events),
          .i_int_rs_fu_ready(int_rs_fu_ready),
          .i_o_rs_empty(o_rs_empty),
          .i_mul_rs_fu_ready(mul_rs_fu_ready),
          .i_o_mul_rs_empty(o_mul_rs_empty),
          .i_mem_fu_to_adapter(mem_fu_to_adapter),
          .i_mem_adapter_result_pending(mem_adapter_result_pending),
          .i_fp_rs_fu_ready(fp_rs_fu_ready),
          .i_o_fp_rs_empty(o_fp_rs_empty),
          .i_sq_check_result_valid(sq_check_valid && sq_check_result_ready),
          .i_sq_all_older_addrs_known(sq_all_older_addrs_known),
          .i_sq_committed_empty(sq_committed_empty),
          .i_o_sq_mem_write_en(sq_wr_en),
          .i_wbuf_drain_write(wbuf_drain_write),
          .i_wbuf_count(wbuf_count),
          .i_o_lq_mem_read_en(o_lq_mem_read_en),
          .i_o_rob_count(o_rob_count),
          .i_o_lq_count(o_lq_count),
          .i_o_sq_count(o_sq_count),
          .i_o_rs_count(o_rs_count),
          .i_o_mul_rs_count(o_mul_rs_count),
          .i_o_mem_rs_count(o_mem_rs_count),
          .i_o_fp_rs_count(o_fp_rs_count),
          .i_lq_l0_hit(lq_l0_hit),
          .i_lq_l0_fill(lq_l0_fill),
          .i_lq_mem_outstanding(lq_mem_outstanding),
          .i_lq_head_load_addr_pending(lq_head_load_addr_pending),
          .i_lq_head_load_sq_disambig(lq_head_load_sq_disambig),
          .i_lq_head_load_bus_blocked(lq_head_load_bus_blocked),
          .i_lq_head_load_cdb_wait(lq_head_load_cdb_wait),
          .i_lq_head_load_post_lq(lq_head_load_post_lq),
          .i_lq_head_load_bb_bus_busy(lq_head_load_bb_bus_busy),
          .i_lq_head_load_bb_sq_wait(lq_head_load_bb_sq_wait),
          .i_lq_head_load_bb_staging(lq_head_load_bb_staging),
          .i_lq_head_load_bbs_other_in_staging(lq_head_load_bbs_other_in_staging),
          .i_lq_head_load_bbs_launch_gated(lq_head_load_bbs_launch_gated),
          .i_lq_head_load_bbs_capture_gap(lq_head_load_bbs_capture_gap),
          .i_int_rs_head_in_rs(int_rs_head_in_rs),
          .i_int_rs_head_rs_ready(int_rs_head_rs_ready),
          .i_int_rs_head_in_stage2(int_rs_head_in_stage2),
          .i_perf_snapshot_capture(i_perf_snapshot_capture),
          .i_perf_counter_select(i_perf_counter_select),
          .o_perf_counter_data(o_perf_counter_data),
          .o_perf_event_pulse_q(o_perf_event_pulse_q)
      );
    end else begin : gen_no_perf_counters
      // No counters: the read port is zero; the event sources keep their
      // registers in their own modules and nothing reads them.
      assign o_perf_counter_data = '0;
      assign o_perf_event_pulse_q = '0;
      logic unused_perf_events;
      assign unused_perf_events = &{
          1'b0, i_perf_snapshot_capture, i_perf_counter_select, rob_perf_events,
          int_rs_fu_ready, o_rs_empty, mul_rs_fu_ready, o_mul_rs_empty, mem_fu_to_adapter,
          mem_adapter_result_pending, fp_rs_fu_ready, o_fp_rs_empty, sq_check_valid,
          sq_check_result_ready,
          sq_all_older_addrs_known, sq_committed_empty, o_sq_mem_write_en, o_lq_mem_read_en,
          o_rob_count, o_lq_count, o_sq_count, o_rs_count, o_mul_rs_count, o_mem_rs_count,
          o_fp_rs_count, lq_l0_hit, lq_l0_fill,
          lq_mem_outstanding, lq_head_load_addr_pending, lq_head_load_sq_disambig,
          lq_head_load_bus_blocked, lq_head_load_cdb_wait, lq_head_load_post_lq,
          lq_head_load_bb_bus_busy, lq_head_load_bb_sq_wait, lq_head_load_bb_staging,
          lq_head_load_bbs_other_in_staging, lq_head_load_bbs_launch_gated,
          lq_head_load_bbs_capture_gap, int_rs_head_in_rs, int_rs_head_rs_ready,
          int_rs_head_in_stage2, wbuf_drain_write, wbuf_count
      };
    end
  endgenerate

`ifndef SYNTHESIS
`ifndef FORMAL
  // Router pending requires an LQ-tracked request. Full-flush cancellation
  // uses this to distinguish an unaccepted staged request from an accepted
  // one whose stale response is still due.
  always @(posedge i_clk) begin
    if (i_rst_n && sc_check_armed && i_lq_mem_request_pending && !lq_mem_outstanding)
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0) else
`endif
      $error("tomasulo_wrapper: router pending request has no LQ response owner");
  end
`endif
`endif


  // ===========================================================================
  // Formal Verification
  // ===========================================================================
`ifdef FORMAL

  // The integrated wakeup merger's reachable-tag contract starts after this
  // initial reset edge; its combinational identities also hold before reset.
  initial assume (!i_rst_n);

`ifndef WRAPPER_MEMORY_BOUNDARY
  // These checks constrain translation to the inactive bypass path.
  always_comb assume (!i_translation_active);
  always_comb assume (!i_csr_translation_flush_req);
`endif
  // Ssnpm: any mode csr_file produces, changing only with a full flush. (A
  // senvcfg write changes it with ID held until the write commits, which
  // leaves the back end equally free of younger operations.)
  always_comb assume (i_mmu_pm_mode != 2'b01);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

`ifdef TOMASULO_WRAPPER_DEPTH6_COVERS
  reg [3:0] f_d6_cycle;
  initial f_d6_cycle = 4'd0;
  always @(posedge i_clk) begin
    if (f_d6_cycle != 4'd15) f_d6_cycle <= f_d6_cycle + 4'd1;
  end
`endif

  always @(posedge i_clk) begin
    if (f_past_valid) assume (i_rst_n);
    if (f_past_valid && !$past(i_flush_all)) assume (i_mmu_pm_mode == $past(i_mmu_pm_mode));
  end

  // Model dispatch's registered query channels to check that E1 repair
  // updates only the matching pending packet.
  generate
    if (ENABLE_DISPATCH_DONE_REPAIR) begin : g_formal_fp_pending_repair
      always_comb begin
        if (fp_pending_repair_capture_q) begin
          // dispatch.sv registers a ROB query for each renamed FP source on the
          // packet-capture edge. The E1 wait decision must match these queries.
          a_fp_repair_channel1_valid_matches_src1 :
          assume (i_bypass_valid_1 == !fp_dispatch_pending.src1_ready);
          a_fp_repair_channel2_valid_matches_src2 :
          assume (i_bypass_valid_2 == !fp_dispatch_pending.src2_ready);
          a_fp_repair_channel3_valid_matches_src3 :
          assume (i_bypass_valid_3 == !fp_dispatch_pending.src3_ready);
          if (i_bypass_valid_1) begin
            a_fp_repair_channel1_owns_src1 :
            assume (i_bypass_tag_1[0] == fp_dispatch_pending.src1_tag);
          end
          if (i_bypass_valid_2) begin
            a_fp_repair_channel2_owns_src2 :
            assume (i_bypass_tag_2[0] == fp_dispatch_pending.src2_tag);
          end
          if (i_bypass_valid_3) begin
            a_fp_repair_channel3_owns_src3 :
            assume (i_bypass_tag_3 == fp_dispatch_pending.src3_tag);
          end
        end
      end

      always @(posedge i_clk) begin
        if (i_rst_n) begin
          p_fp_repair_phase_has_packet :
          assert (!fp_pending_repair_capture_q || fp_dispatch_pending_valid);
          p_fp_repair_wait_has_phase :
          assert (!fp_pending_repair_wait_q || fp_pending_repair_capture_q);
          if (fp_pending_repair_capture_q) begin
            p_fp_repair_wait_matches_packet :
            assert (fp_pending_repair_wait_q ==
                    (!fp_dispatch_pending.src1_ready ||
                     !fp_dispatch_pending.src2_ready ||
                     !fp_dispatch_pending.src3_ready));
          end
          p_fp_repair_wait_matches_retired_query_gate :
          assert (fp_pending_repair_wait_q ==
                  (fp_pending_repair_capture_q &&
                   ((!fp_dispatch_pending.src1_ready && i_bypass_valid_1) ||
                    (!fp_dispatch_pending.src2_ready && i_bypass_valid_2) ||
                    (!fp_dispatch_pending.src3_ready && i_bypass_valid_3))));
          p_fp_repair_hold_prevents_dequeue :
          assert (!fp_repair_window_block || !fp_dispatch_dequeue);
          p_fp_repair_hold_prevents_refill :
          assert (!fp_repair_window_block || !fp_dispatch_slot_available);
        end

        if (f_past_valid && i_rst_n && $past(i_rst_n)) begin
          p_fp_repair_phase_is_exactly_one_cycle :
          assert (fp_pending_repair_capture_q == $past(
              fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                !speculative_flush_all && !speculative_flush_en
          ));
          p_fp_repair_wait_is_capture_edge_unresolved :
          assert (fp_pending_repair_wait_q == $past(
              fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                !speculative_flush_all && !speculative_flush_en &&
                (!fp_rs_dispatch.src1_ready || !fp_rs_dispatch.src2_ready ||
                 !fp_rs_dispatch.src3_ready)
          ));

          if ($past(fp_dispatch_pending_flushed)) begin
            p_fp_pending_flush_clears_packet : assert (!fp_dispatch_pending_valid);
          end

          // CDB wakeup updates a buffered packet in every cycle it waits, not
          // only in E1. A cycle that captures a replacement packet is excluded
          // because the capture overwrites the packet register on that edge.
          if ($past(
                  fp_dispatch_pending_valid && !fp_dispatch_pending_flushed &&
                  !(fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                    !speculative_flush_all && !speculative_flush_en) &&
                  !fp_dispatch_pending.src1_ready && cdb_bus_fp_qualified.valid &&
                  fp_dispatch_pending.src1_tag == cdb_bus_fp_qualified.tag
              )) begin
            p_fp_src1_cdb0_sets_ready : assert (fp_dispatch_pending.src1_ready);
            p_fp_src1_cdb0_value :
            assert (fp_dispatch_pending.src1_value == $past(cdb_bus_fp_qualified.value));
          end else if ($past(
                  fp_dispatch_pending_valid && !fp_dispatch_pending_flushed &&
                  !(fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                    !speculative_flush_all && !speculative_flush_en) &&
                  !fp_dispatch_pending.src1_ready &&
                  !(cdb_bus_fp_qualified.valid &&
                    fp_dispatch_pending.src1_tag == cdb_bus_fp_qualified.tag) &&
                  cdb_bus_2_fp_qualified.valid &&
                  fp_dispatch_pending.src1_tag == cdb_bus_2_fp_qualified.tag
              )) begin
            p_fp_src1_cdb1_sets_ready : assert (fp_dispatch_pending.src1_ready);
            p_fp_src1_cdb1_value :
            assert (fp_dispatch_pending.src1_value == $past(cdb_bus_2_fp_qualified.value));
          end

          if ($past(
                  fp_dispatch_pending_valid && !fp_dispatch_pending_flushed &&
                  !(fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                    !speculative_flush_all && !speculative_flush_en) &&
                  !fp_dispatch_pending.src2_ready && cdb_bus_fp_qualified.valid &&
                  fp_dispatch_pending.src2_tag == cdb_bus_fp_qualified.tag
              )) begin
            p_fp_src2_cdb0_sets_ready : assert (fp_dispatch_pending.src2_ready);
            p_fp_src2_cdb0_value :
            assert (fp_dispatch_pending.src2_value == $past(cdb_bus_fp_qualified.value));
          end else if ($past(
                  fp_dispatch_pending_valid && !fp_dispatch_pending_flushed &&
                  !(fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                    !speculative_flush_all && !speculative_flush_en) &&
                  !fp_dispatch_pending.src2_ready &&
                  !(cdb_bus_fp_qualified.valid &&
                    fp_dispatch_pending.src2_tag == cdb_bus_fp_qualified.tag) &&
                  cdb_bus_2_fp_qualified.valid &&
                  fp_dispatch_pending.src2_tag == cdb_bus_2_fp_qualified.tag
              )) begin
            p_fp_src2_cdb1_sets_ready : assert (fp_dispatch_pending.src2_ready);
            p_fp_src2_cdb1_value :
            assert (fp_dispatch_pending.src2_value == $past(cdb_bus_2_fp_qualified.value));
          end

          if ($past(
                  fp_dispatch_pending_valid && !fp_dispatch_pending_flushed &&
                  !(fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                    !speculative_flush_all && !speculative_flush_en) &&
                  !fp_dispatch_pending.src3_ready && cdb_bus_fp_qualified.valid &&
                  fp_dispatch_pending.src3_tag == cdb_bus_fp_qualified.tag
              )) begin
            p_fp_src3_cdb0_sets_ready : assert (fp_dispatch_pending.src3_ready);
            p_fp_src3_cdb0_value :
            assert (fp_dispatch_pending.src3_value == $past(cdb_bus_fp_qualified.value));
          end else if ($past(
                  fp_dispatch_pending_valid && !fp_dispatch_pending_flushed &&
                  !(fp_rs_dispatch.valid && fp_dispatch_slot_available &&
                    !speculative_flush_all && !speculative_flush_en) &&
                  !fp_dispatch_pending.src3_ready &&
                  !(cdb_bus_fp_qualified.valid &&
                    fp_dispatch_pending.src3_tag == cdb_bus_fp_qualified.tag) &&
                  cdb_bus_2_fp_qualified.valid &&
                  fp_dispatch_pending.src3_tag == cdb_bus_2_fp_qualified.tag
              )) begin
            p_fp_src3_cdb1_sets_ready : assert (fp_dispatch_pending.src3_ready);
            p_fp_src3_cdb1_value :
            assert (fp_dispatch_pending.src3_value == $past(cdb_bus_2_fp_qualified.value));
          end

          if ($past(
                  fp_dispatch_pending_valid && fp_pending_repair_capture_q &&
                  !fp_dispatch_pending_flushed && !fp_dispatch_pending.src1_ready &&
                  done_repair_valid_1 &&
                  fp_dispatch_pending.src1_tag == i_bypass_tag_1[0]
              )) begin
            p_fp_src1_repair_retains_packet : assert (fp_dispatch_pending_valid);
            p_fp_src1_repair_sets_ready : assert (fp_dispatch_pending.src1_ready);
            if ($past(
                    cdb_bus_fp_qualified.valid &&
                    fp_dispatch_pending.src1_tag == cdb_bus_fp_qualified.tag
                )) begin
              p_fp_src1_cdb0_priority :
              assert (fp_dispatch_pending.src1_value == $past(cdb_bus_fp_qualified.value));
            end else if ($past(
                    cdb_bus_2_fp_qualified.valid &&
                             fp_dispatch_pending.src1_tag == cdb_bus_2_fp_qualified.tag
                )) begin
              p_fp_src1_cdb1_priority :
              assert (fp_dispatch_pending.src1_value == $past(cdb_bus_2_fp_qualified.value));
            end else begin
              p_fp_src1_done_repair_value :
              assert (fp_dispatch_pending.src1_value == $past(bypass_value_1));
            end
          end

          if ($past(
                  fp_dispatch_pending_valid && fp_pending_repair_capture_q &&
                  !fp_dispatch_pending_flushed && !fp_dispatch_pending.src2_ready &&
                  done_repair_valid_2 &&
                  fp_dispatch_pending.src2_tag == i_bypass_tag_2[0]
              )) begin
            p_fp_src2_repair_retains_packet : assert (fp_dispatch_pending_valid);
            p_fp_src2_repair_sets_ready : assert (fp_dispatch_pending.src2_ready);
            if ($past(
                    cdb_bus_fp_qualified.valid &&
                    fp_dispatch_pending.src2_tag == cdb_bus_fp_qualified.tag
                )) begin
              p_fp_src2_cdb0_priority :
              assert (fp_dispatch_pending.src2_value == $past(cdb_bus_fp_qualified.value));
            end else if ($past(
                    cdb_bus_2_fp_qualified.valid &&
                             fp_dispatch_pending.src2_tag == cdb_bus_2_fp_qualified.tag
                )) begin
              p_fp_src2_cdb1_priority :
              assert (fp_dispatch_pending.src2_value == $past(cdb_bus_2_fp_qualified.value));
            end else begin
              p_fp_src2_done_repair_value :
              assert (fp_dispatch_pending.src2_value == $past(bypass_value_2));
            end
          end

          if ($past(
                  fp_dispatch_pending_valid && fp_pending_repair_capture_q &&
                  !fp_dispatch_pending_flushed && !fp_dispatch_pending.src3_ready &&
                  done_repair_valid_3 &&
                  fp_dispatch_pending.src3_tag == i_bypass_tag_3
              )) begin
            p_fp_src3_repair_retains_packet : assert (fp_dispatch_pending_valid);
            p_fp_src3_repair_sets_ready : assert (fp_dispatch_pending.src3_ready);
            if ($past(
                    cdb_bus_fp_qualified.valid &&
                    fp_dispatch_pending.src3_tag == cdb_bus_fp_qualified.tag
                )) begin
              p_fp_src3_cdb0_priority :
              assert (fp_dispatch_pending.src3_value == $past(cdb_bus_fp_qualified.value));
            end else if ($past(
                    cdb_bus_2_fp_qualified.valid &&
                             fp_dispatch_pending.src3_tag == cdb_bus_2_fp_qualified.tag
                )) begin
              p_fp_src3_cdb1_priority :
              assert (fp_dispatch_pending.src3_value == $past(cdb_bus_2_fp_qualified.value));
            end else begin
              p_fp_src3_done_repair_value :
              assert (fp_dispatch_pending.src3_value == $past(bypass_value_3));
            end
          end
        end
      end
    end
  endgenerate

  // The router holds one request. While pending, the LQ must not hand off
  // another; otherwise the held payload could be overwritten.
  always_comb begin
    if (i_rst_n && i_lq_mem_request_pending) begin
      // The router is outside this standalone formal top. Constrain its input
      // to the same integration invariant the simulation check above tests.
      a_router_pending_has_lq_response_owner : assume (lq_mem_outstanding);
      p_router_pending_blocks_lq_handoff : assert (!o_lq_mem_read_en);
    end
  end

  // Check live/fallback values against the effective adapter or test-injection
  // packet. These checks replace the arbiter's standalone input assumptions.
  riscv_pkg::fu_complete_t f_cdb_arb_in_0_generic;
  riscv_pkg::fu_complete_t f_cdb_arb_in_7_generic;
  always_comb begin
    f_cdb_arb_in_0_generic =
        alu_adapter_to_arbiter.valid ? alu_adapter_to_arbiter : i_fu_complete_0;
    f_cdb_arb_in_7_generic =
        alu2_adapter_to_arbiter.valid ? alu2_adapter_to_arbiter : i_fu_complete_7;

    p_cdb_alu_effective_packet_equiv : assert (cdb_arb_in_0 == f_cdb_arb_in_0_generic);
    p_cdb_alu_live_packet_valid : assert (!alu_value_is_live || cdb_arb_in_0.valid);
    p_cdb_alu_live_value_contract :
    assert (!alu_value_is_live || alu_adapter_in.value == cdb_arb_in_0.value);
    p_cdb_alu_fallback_value_contract :
    assert (alu_value_is_live || alu_tree_fallback_value == cdb_arb_in_0.value);

    if (alu_value_is_live) begin
      p_cdb_alu_live_is_shim_valid : assert (alu_adapter_in.valid);
      p_cdb_alu_live_adapter_identity :
      assert (alu_adapter_to_arbiter.value == alu_adapter_in.value);
    end
    if (alu_adapter_result_pending && alu_adapter_to_arbiter.valid) begin
      p_cdb_alu_pending_output_is_held :
      assert (alu_adapter_to_arbiter.value == alu_adapter_held_value);
      p_cdb_alu_held_fallback_source : assert (alu_tree_fallback_value == alu_adapter_held_value);
    end else begin
      p_cdb_alu_injection_fallback_source :
      assert (alu_tree_fallback_value == i_fu_complete_0.value);
    end

    p_cdb_alu2_effective_packet_equiv : assert (cdb_arb_in_7 == f_cdb_arb_in_7_generic);
    p_cdb_alu2_live_packet_valid : assert (!alu2_value_is_live || cdb_arb_in_7.valid);
    p_cdb_alu2_live_value_contract :
    assert (!alu2_value_is_live || alu2_adapter_in.value == cdb_arb_in_7.value);
    p_cdb_alu2_fallback_value_contract :
    assert (alu2_value_is_live || alu2_tree_fallback_value == cdb_arb_in_7.value);

    if (alu2_value_is_live) begin
      p_cdb_alu2_live_is_shim_valid : assert (alu2_adapter_in.valid);
      p_cdb_alu2_live_adapter_identity :
      assert (alu2_adapter_to_arbiter.value == alu2_adapter_in.value);
    end
    if (alu2_adapter_result_pending && alu2_adapter_to_arbiter.valid) begin
      p_cdb_alu2_pending_output_is_held :
      assert (alu2_adapter_to_arbiter.value == alu2_adapter_held_value);
      p_cdb_alu2_held_fallback_source :
      assert (alu2_tree_fallback_value == alu2_adapter_held_value);
    end else begin
      p_cdb_alu2_injection_fallback_source :
      assert (alu2_tree_fallback_value == i_fu_complete_7.value);
    end

  end

  // -------------------------------------------------------------------------
  // Structural constraints
  // -------------------------------------------------------------------------

  // No allocation during flush
  always_comb begin
    assume (!(i_alloc_req.alloc_valid && (i_flush_en || i_flush_all)));
  end

  // No rename during full flush
  always_comb assume (!(i_rat_alloc_valid && i_flush_all));
  always_comb assume (!(i_rat_alloc_valid_2 && i_flush_all));

  // No rename during checkpoint restore
  always_comb assume (!(i_rat_alloc_valid && i_checkpoint_restore));
  always_comb assume (!(i_rat_alloc_valid_2 && i_checkpoint_restore));

  // Slot-2 RAT alloc can fire without slot-1 RAT alloc when slot-1 has no
  // destination (no formal assumption needed).

  // Dispatch qualifies early allocation candidates with bundle fire.
  always_comb begin
    assume (i_alloc_fire == i_alloc_req.alloc_valid);
    assume (i_rat_alloc_valid == (i_alloc_fire && i_alloc_has_dest));
    assume (i_rat_alloc_valid_2 == (i_alloc_fire && i_alloc_has_dest_2));
    if (i_checkpoint_save) assume (i_checkpoint_save_for_slot2 == i_checkpoint_slot2_candidate);
  end

  // Checkpoint save and restore are mutually exclusive
  always_comb assume (!(i_checkpoint_save && i_checkpoint_restore));

  always_comb begin
    if (i_checkpoint_restore_reclaim_all) assume (i_checkpoint_restore);
  end

  // Shadow-track checkpoint validity
  reg [riscv_pkg::NumCheckpoints-1:0] f_cp_valid;

  initial f_cp_valid = '0;

  always @(posedge i_clk) begin
    if (!i_rst_n) begin
      f_cp_valid <= '0;
    end else if (i_flush_all) begin
      f_cp_valid <= '0;
    end else if (i_checkpoint_restore_reclaim_all) begin
      f_cp_valid <= '0;
    end else begin
      if (i_checkpoint_save) f_cp_valid[i_checkpoint_id] <= 1'b1;
      if (i_checkpoint_free) f_cp_valid[i_checkpoint_free_id] <= 1'b0;
      if (i_checkpoint_free_2) f_cp_valid[i_checkpoint_free_id_2] <= 1'b0;
    end
  end

  always_comb begin
    if (i_checkpoint_restore) assume (f_cp_valid[i_checkpoint_restore_id]);
  end

  // Checkpoint IDs name a real checkpoint; NumCheckpoints need not be a
  // power of two.
  always_comb begin
    if (i_checkpoint_save)
      assume (i_checkpoint_id < riscv_pkg::CheckpointIdWidth'(riscv_pkg::NumCheckpoints));
    if (i_checkpoint_free)
      assume (i_checkpoint_free_id < riscv_pkg::CheckpointIdWidth'(riscv_pkg::NumCheckpoints));
    if (i_checkpoint_free_2)
      assume (i_checkpoint_free_id_2 < riscv_pkg::CheckpointIdWidth'(riscv_pkg::NumCheckpoints));
    if (i_checkpoint_restore)
      assume (i_checkpoint_restore_id < riscv_pkg::CheckpointIdWidth'(riscv_pkg::NumCheckpoints));
  end

  // Dispatch never renames x0 to INT (either slot)
  always_comb begin
    if (i_rat_alloc_valid && !i_rat_alloc_dest_rf) assume (i_rat_alloc_dest_reg != '0);
    if (i_rat_alloc_valid_2 && !i_rat_alloc_dest_rf_2) assume (i_rat_alloc_dest_reg_2 != '0);
  end

  // Dispatch tag coordination
  always_comb begin
    if (i_alloc_req.alloc_valid && i_rat_alloc_valid) begin
      assume (i_rat_alloc_rob_tag == o_alloc_resp.alloc_tag);
    end
  end

  // dispatch.sv routes an RS packet only with allocation and uses that cycle's
  // allocated ROB tag. Model this to check the side RAM against real allocation.
  always_comb begin
    if (i_rs_dispatch.valid) begin
      assume (i_alloc_req.alloc_valid);
      assume (i_rs_dispatch.rob_tag == o_alloc_resp.alloc_tag);
    end
  end

  // This formal environment requires a live ROB tag for partial flush. Tail
  // rewinds to tag + 1; an arbitrary out-of-window tag could alias retained
  // entries. Production commit-time recovery can instead name a retired head
  // and sets i_flush_after_head_commit.
  always_comb begin
    if (i_flush_en && !i_flush_all) begin
      assume (!o_rob_empty);
      assume ({1'b0, i_flush_tag - head_tag} < o_rob_count);
    end
  end

  // Checkpoint ID coordination
  always_comb begin
    if (i_rob_checkpoint_valid && i_checkpoint_save) begin
      assume (i_rob_checkpoint_id == i_checkpoint_id);
    end
  end

  // No RS dispatch during flush
  always_comb begin
    assume (!(i_rs_dispatch.valid && (i_flush_en || i_flush_all)));
  end

  // No RS dispatch when targeted RS is full
  always_comb begin
    if (o_rs_full) assume (!i_rs_dispatch.valid);
  end

`ifdef TOMASULO_WRAPPER_LQ_SQ_DISJOINT
  // instr_operand_classifier sets at most one of needs_lq or needs_sq for any
  // decoded instruction.
  always_comb begin
    if (i_rs_dispatch.valid) begin
      a_dispatch_lq_sq_disjoint :
      assume (!(i_rs_dispatch.mem_needs_lq && i_rs_dispatch.mem_needs_sq));
    end
  end
`endif

  // No MEM_RS load dispatch when LQ is full
  always_comb begin
    if (o_lq_full && i_rs_dispatch.mem_needs_lq) assume (!mem_rs_dispatch_valid);
  end

  // No MEM_RS store dispatch when SQ is full
  always_comb begin
    if (o_sq_full && i_rs_dispatch.mem_needs_sq) assume (!mem_rs_dispatch_valid);
  end

`ifdef WRAPPER_MEMORY_BOUNDARY
  `include "tomasulo_memory_boundary.svh"
`else
  // No LQ memory response during a flush
  always_comb begin
    assume (!(i_lq_mem_read_valid && (i_flush_en || i_flush_all)));
  end

  // SQ memory write done not during flush
  always_comb begin
    assume (!(i_sq_mem_write_done && i_flush_all));
  end
`endif

  // Dispatch routing mutual exclusion: at most one RS receives valid
  always_comb begin
    if (i_rs_dispatch.valid) begin
      p_dispatch_routes_to_exactly_one :
      assert ($onehot0(
          {
            fp_rs_dispatch_valid,
            mem_rs_dispatch_valid,
            mul_rs_dispatch_valid,
            int_rs_dispatch_valid
          }
      ));
    end
  end

  // -------------------------------------------------------------------------
  // Observation: track an arbitrary INT register via lookups
  // -------------------------------------------------------------------------
  (* anyconst *)reg [riscv_pkg::RegAddrWidth-1:0] f_int_track;
  (* anyconst *)reg [riscv_pkg::RegAddrWidth-1:0] f_fp_track;

  always_comb begin
    assume (f_int_track != '0);
    assume (i_int_src1_addr == f_int_track);
    assume (i_fp_src1_addr == f_fp_track);
  end

  // -------------------------------------------------------------------------
  // Commit bus assertions
  // -------------------------------------------------------------------------
  always @(posedge i_clk) begin
    if (i_rst_n) begin
      p_commit_output_identity : assert (o_commit_comb == commit_bus);
      p_commit_observation_identity : assert (o_commit == commit_bus_q_qualified);
      p_commit_requires_head_ready : assert (!commit_bus.valid || (o_head_valid && o_head_done));
      p_commit_tag_is_head : assert (!commit_bus.valid || (commit_bus.tag == o_head_tag));
      // Slot 2 cannot retire without slot 1.
      p_commit_2_output_identity : assert (o_commit_comb_2 == commit_bus_2);
      p_commit_2_observation_identity : assert (o_commit_2 == commit_bus_2_q_qualified);
      p_commit_2_implies_commit_1 : assert (!commit_bus_2.valid || commit_bus.valid);
    end
  end

  // A slot-2 rename of a register wins over slot 1's on the same RAT edge.
  logic f_slot2_renames_int_track;
  assign f_slot2_renames_int_track =
      i_rat_alloc_valid_2 && !i_rat_alloc_dest_rf_2 && i_rat_alloc_dest_reg_2 == f_int_track;

  // -------------------------------------------------------------------------
  // Sequential: commit propagation and flush
  // -------------------------------------------------------------------------
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_rst_n)) begin

      // o_fence_i_flush registers two mutually exclusive ROB events:
      //   native: FENCE.I/SFENCE.VMA retires from SERIAL_FENCE_I_SYNC.
      //   translation: satp or mstatus/sstatus writes retire from
      //     SERIAL_CSR_TRANSLATION_DRAIN. An extra register lets csr_file
      //     consume the registered commit before flush.
      //
      // A native FENCE.I commit implies flush, but the converse is false:
      // translation CSR commits have no is_fence_i bit and precede flush by
      // an extra cycle. A satp write retiring at T appears in commit_bus_q
      // with o_translation_csr_commit_shadow at T+1, then raises flush at
      // T+2 with commit_bus_q.is_fence_i low.
      p_registered_native_fence_implies_flush :
      assert (!commit_bus_q.is_fence_i || o_fence_i_flush);

      // The translation shadow leads flush by one cycle. Excluding that event
      // leaves exactly the native FENCE.I commit and rejects unexplained pulses.
      p_native_fence_copy_matches_non_translation_flush :
      assert (commit_bus_q.is_fence_i == (o_fence_i_flush && !$past(
          o_translation_csr_commit_shadow
      )));
    end
  end

  // -------------------------------------------------------------------------
  // Sequential: rename-vs-commit same-cycle precedence
  // -------------------------------------------------------------------------
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_rst_n)) begin
      // RAT receives commit_bus_q, so same-cycle precedence is rename
      // vs pipelined commit.
      if ($past(
              i_rat_alloc_valid
          ) && !$past(
              i_rat_alloc_dest_rf
          ) && $past(
              i_rat_alloc_dest_reg
          ) == f_int_track && $past(
              commit_bus_q_valid
          ) && $past(
              commit_bus_q.dest_valid
          ) && !$past(
              commit_bus_q.dest_rf
          ) && $past(
              commit_bus_q.dest_reg
          ) == f_int_track && !$past(
              i_flush_all
          ) && !$past(
              i_checkpoint_restore
          )) begin
        p_rename_wins_over_commit :
        assert (o_int_src1.renamed &&
                o_int_src1.tag == ($past(f_slot2_renames_int_track) ? $past(i_rat_alloc_rob_tag_2) :
                                                                      $past(i_rat_alloc_rob_tag)));
      end
    end
  end

  // -------------------------------------------------------------------------
  // Sequential: flush / recovery composition
  // -------------------------------------------------------------------------
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_rst_n)) begin
      // flush_all empties ROB
      if ($past(i_flush_all)) begin
        p_flush_all_empties_rob : assert (o_rob_empty);
      end

      // flush_all empties all RS
      if ($past(i_flush_all)) begin
        p_flush_all_empties_int_rs : assert (o_rs_empty);
        p_flush_all_empties_mul_rs : assert (o_mul_rs_empty);
        p_flush_all_empties_mem_rs : assert (o_mem_rs_empty);
        p_flush_all_empties_fp_rs : assert (o_fp_rs_empty);
      end

      // flush_all frees all checkpoints
      if ($past(i_flush_all)) begin
        p_flush_all_frees_checkpoints : assert (o_checkpoint_available);
      end

      // flush_all clears INT rename
      if ($past(i_flush_all)) begin
        p_flush_all_clears_int_rename : assert (!o_int_src1.renamed);
      end

      // flush_all clears FP rename
      if ($past(i_flush_all)) begin
        p_flush_all_clears_fp_rename : assert (!o_fp_src1.renamed);
      end

      // flush_all empties LQ
      if ($past(i_flush_all)) begin
        p_flush_all_empties_lq : assert (o_lq_empty);
      end

      // flush_all empties SQ
      if ($past(i_flush_all)) begin
        p_flush_all_empties_sq : assert (o_sq_empty);
      end
    end

    // Reset properties
    if (f_past_valid && i_rst_n && !$past(i_rst_n)) begin
      p_reset_rob_empty : assert (o_rob_empty);
      p_reset_int_rs_empty : assert (o_rs_empty);
      p_reset_mul_rs_empty : assert (o_mul_rs_empty);
      p_reset_mem_rs_empty : assert (o_mem_rs_empty);
      p_reset_fp_rs_empty : assert (o_fp_rs_empty);
      p_reset_checkpoints_available : assert (o_checkpoint_available);
      p_reset_int_not_renamed : assert (!o_int_src1.renamed);
      p_reset_fp_not_renamed : assert (!o_fp_src1.renamed);
      p_reset_lq_empty : assert (o_lq_empty);
      p_reset_sq_empty : assert (o_sq_empty);
    end
  end

`ifdef TOMASULO_WRAPPER_DEPTH6_COVERS
  // Combinational non-vacuity covers for the depth-6 abstract-FU and wakeup
  // environments (evaluation steps align directly with BMC frame indices).
  always_comb begin
    if (i_rst_n && sc_check_armed) begin
      // Narrowed wakeup environment (i_fu_complete_0..7 = 0, LQ/SQ disjoint)
      cover_d6_w_load_and_store_inflight : cover (!o_lq_empty && !o_sq_empty);
      cover_d6_w_recovery_both_queues : cover (speculative_flush_en && !o_lq_empty && !o_sq_empty);
      cover_d6_w_flush_both_queues : cover (i_flush_all && !o_lq_empty && !o_sq_empty);
      cover_d6_w_mem_wakeup_f4 :
      cover (f_d6_cycle == 4'd4 && mem_rs_early_wakeup_enable && mem_rs_wakeup_0.valid);
      cover_d6_w_mem_wakeup_f5_staged :
      cover (f_d6_cycle == 4'd5 && mem_rs_early_wakeup_enable && lq_fu_complete_staged);
      cover_d6_w_mem_wakeup_f5_merge :
      cover (f_d6_cycle == 4'd5 && mem_rs_early_wakeup_enable && lq_fu_complete_staged &&
             cdb_bus_mem_qualified.valid);
      cover_d6_w_alu_cdb :
      cover ((cdb_bus_qualified.valid && cdb_bus_qualified.fu_type == riscv_pkg::FU_ALU) ||
             (cdb_bus_2_qualified.valid && cdb_bus_2_qualified.fu_type == riscv_pkg::FU_ALU));
      cover_d6_w_alu2_cdb :
      cover ((cdb_bus_qualified.valid && cdb_bus_qualified.fu_type == riscv_pkg::FU_ALU2) ||
             (cdb_bus_2_qualified.valid && cdb_bus_2_qualified.fu_type == riscv_pkg::FU_ALU2));

      // Multi-cycle abstracted FU completions reaching the CDB (with FU test ports zero)
      cover_d6_fu_clmul_cdb :
      cover (mul_adapter_to_arbiter.valid &&
             (u_muldiv_shim.mul_trk_rsel[riscv_pkg::MulPipeDepth-1] == u_muldiv_shim.MUL_SEL_CL) &&
             ((cdb_bus_comb.valid && cdb_bus_comb.fu_type == riscv_pkg::FU_MUL) ||
              (cdb_bus_2_comb.valid && cdb_bus_2_comb.fu_type == riscv_pkg::FU_MUL)));
      cover_d6_fu_mulw_cdb :
      cover (mul_adapter_to_arbiter.valid &&
             (u_muldiv_shim.mul_trk_rsel[riscv_pkg::MulPipeDepth-1] ==
              u_muldiv_shim.MUL_SEL_SEXT_W) &&
             ((cdb_bus_comb.valid && cdb_bus_comb.fu_type == riscv_pkg::FU_MUL) ||
              (cdb_bus_2_comb.valid && cdb_bus_2_comb.fu_type == riscv_pkg::FU_MUL)));
      cover_d6_fu_fp_eng_cdb :
      cover ((cdb_bus_comb.valid && cdb_bus_comb.fu_type == riscv_pkg::FU_FP_ADD) ||
             (cdb_bus_2_comb.valid && cdb_bus_2_comb.fu_type == riscv_pkg::FU_FP_ADD));

      // Depth-6 bmc_depth6 environment (free test-injection ports)
      cover_d6_env_alu_via_alu2 : cover (alu_result_via_alu2 && alu_shim_out.valid);
      cover_d6_env_head_done_result_held :
      cover (!o_rob_empty && rob_entry_done[head_tag] && alu_result_held_q[head_tag]);
      cover_d6_env_mem_wakeup_f4 :
      cover (f_d6_cycle == 4'd4 && mem_rs_early_wakeup_enable && mem_rs_wakeup_0.valid);
      cover_d6_env_mem_wakeup_f5_merge :
      cover (f_d6_cycle == 4'd5 && mem_rs_early_wakeup_enable && lq_fu_complete_staged &&
             cdb_bus_mem_qualified.valid);
    end
  end
`endif

`ifdef TOMASULO_WRAPPER_WBUF_PROOF
  // -------------------------------------------------------------------------
  // Post-commit write buffer and deferred L0 store write (STORE_WBUF=1,
  // L0_STORE_DEFER=1; formal/tomasulo_wbuf.sby)
  // -------------------------------------------------------------------------
  // One symbolic byte of cached memory, f_wb_addr. f_wb_latest_q is its
  // value as committed stores leave the SQ (absorbed into the buffer, or a
  // pass-through write), and f_wb_mem_q its value as the router port has
  // written it. Both start at the same unknown value. While they differ, an
  // absorbed store of the byte has not been written yet: the buffer holds it,
  // and the L1D and the L0 hold an older value. An AMO write of the byte's
  // dword stops the value checks (f_wb_untracked_q).
  //   - ordering: a load of the byte checked while it is stale matches the
  //     store check. A buffer forward carries the latest value and cannot
  //     overlap an absorb of the byte on the probe edge. A load that skips the
  //     check does not read the byte's dword while the byte is stale, and its
  //     read does not fill the L0 with that dword while the byte is stale.
  //   - L0 coherence: no L0 hit returns the byte while it is stale, and no
  //     L0 hit is for the dword (or zero block) of a drain beat on the port;
  //     every drain beat drives the L0 store port with its address, block,
  //     hashed index bits and write-through permission, and outside a cut
  //     hold with the cached-store update permission; an update permission
  //     beyond write-through names a plain cached write outside a cut hold.
  //     lq_l0_cache checks the deferred action and lookup suppression on
  //     the next cycle. The byte's memory here changes at the router write;
  //     formal/lq_l0_store_update.sby checks the L0 against the L1D's later
  //     installation and coherent cuts.
  //   - drain: beats follow the L1D's store credit, pass-through writes find
  //     the buffer empty with no beat outstanding, an empty buffer has
  //     written the latest value, and an unblocked buffer with credit drains
  //     after four quiet cycles, or five for a repeated byte.
  // The router acknowledges only outstanding writes. No store dispatches in
  // the cycle after a partial flush. The program uses the memory station
  // alone (no INT, MUL or FP dispatch).
  if (STORE_WBUF) begin : gen_wbuf_proof
    localparam int unsigned L0HashLsb = 3 + $clog2(L0_CACHE_DEPTH);
    (* anyconst *) logic [riscv_pkg::XLEN-1:0] f_wb_addr;
    (* anyconst *) logic [7:0] f_wb_init;

    // Environment: the byte lies in cached memory; the router acknowledges a
    // write only while one is outstanding; memory operations only.
    logic [2:0] f_wb_out_q;
    // The SQ rebuilds its tail in the cycle after a partial flush.
    logic f_wb_pullback_q;
    always_ff @(posedge i_clk) f_wb_pullback_q <= i_rst_n && i_flush_en && !i_flush_all;
    always_comb begin
      assume (riscv_pkg::pma_cached_ok(f_wb_addr) &&
              f_wb_addr == riscv_pkg::canonical_paddr(f_wb_addr));
      if (i_sq_mem_write_done) assume (f_wb_out_q != 3'd0);
      assume (!int_rs_dispatch_valid && !int_rs_dispatch_valid_2);
      assume (!mul_rs_dispatch_valid && !mul_rs_dispatch_valid_2);
      assume (!fp_rs_dispatch_valid && !fp_rs_dispatch_valid_2);
      // No instruction that the ROB creates already done (JAL, FENCE,
      // FENCE.I, WFI, MRET): every entry completes through its station, so an
      // older load cannot retire before it runs.
      assume (!i_alloc_req.is_jal && !i_alloc_req.is_fence && !i_alloc_req.is_fence_i &&
              !i_alloc_req.is_wfi && !i_alloc_req.is_mret);
      assume (!i_alloc_req_2.is_jal && !i_alloc_req_2.is_fence &&
              !i_alloc_req_2.is_fence_i && !i_alloc_req_2.is_wfi && !i_alloc_req_2.is_mret);
      // The core's early-recovery flush is the partial flush that is not a
      // commit-time recovery (speculative_flush_en; checked in simulation).
      assume (i_early_recovery_flush == (i_flush_en && !i_flush_after_head_commit));
      // No store dispatches while the SQ rebuilds its tail. One allocated at
      // the stale tail can be overwritten by a younger store, which can then
      // inherit its commit and write ahead of an older load. The core's
      // front end is empty in this cycle (a_no_alloc_during_pullback checks
      // it in simulation).
      if (f_wb_pullback_q) assume (!sq_alloc_req.valid && !sq_alloc_req_2.valid);
    end

    wire wb_absorb = sq_wr_en && sq_wr_is_cached && !sq_wr_sc && !sq_wr_is_mmio;
    wire wb_sq_pass = sq_wr_en && !wb_absorb;
    // A write covers the byte: its dword and byte enable, or a zero write's block.
    wire wb_sq_hits = sq_wr_zero ?
        sq_wr_addr[riscv_pkg::XLEN-1:6] == f_wb_addr[riscv_pkg::XLEN-1:6] :
        sq_wr_addr[riscv_pkg::XLEN-1:3] == f_wb_addr[riscv_pkg::XLEN-1:3] &&
        sq_wr_byte_en[f_wb_addr[2:0]];
    wire [7:0] wb_sq_val = sq_wr_zero ? 8'd0 : sq_wr_data[f_wb_addr[2:0]*8+:8];
    wire wb_port_hits = o_coherent_write_zero ?
        o_sq_mem_write_addr[riscv_pkg::XLEN-1:6] == f_wb_addr[riscv_pkg::XLEN-1:6] :
        o_sq_mem_write_addr[riscv_pkg::XLEN-1:3] == f_wb_addr[riscv_pkg::XLEN-1:3] &&
        o_sq_mem_write_byte_en[f_wb_addr[2:0]];
    wire [7:0] wb_port_val = o_coherent_write_zero ? 8'd0 :
        o_sq_mem_write_data[f_wb_addr[2:0]*8+:8];
    wire wb_amo_hits = o_amo_mem_write_en &&
        o_amo_mem_write_addr[riscv_pkg::XLEN-1:3] == f_wb_addr[riscv_pkg::XLEN-1:3];

    logic [7:0] f_wb_latest_q, f_wb_mem_q;
    logic f_wb_untracked_q, f_wb_credit_q, f_wb_absorbed_q;
    logic [1:0] f_wb_drain_out_q;
    always_ff @(posedge i_clk) begin
      f_wb_credit_q <= i_coherent_store_ready;
      if (!i_rst_n) begin
        f_wb_latest_q <= f_wb_init;
        f_wb_mem_q <= f_wb_init;
        f_wb_untracked_q <= 1'b0;
        f_wb_absorbed_q <= 1'b0;
        f_wb_out_q <= '0;
        f_wb_drain_out_q <= '0;
      end else begin
        if (sq_wr_en && wb_sq_hits) f_wb_latest_q <= wb_sq_val;
        if (wb_absorb && wb_sq_hits) f_wb_absorbed_q <= 1'b1;
        if (o_sq_mem_write_en && wb_port_hits) f_wb_mem_q <= wb_port_val;
        if (wb_amo_hits) f_wb_untracked_q <= 1'b1;
        f_wb_out_q <= f_wb_out_q + 3'(o_sq_mem_write_en) - 3'(i_sq_mem_write_done);
        f_wb_drain_out_q <= f_wb_drain_out_q + 2'(wbuf_drain_write) -
            2'(i_sq_mem_write_done && f_wb_drain_out_q != 2'd0);
      end
    end
    wire f_wb_stale = !f_wb_untracked_q && f_wb_latest_q != f_wb_mem_q;

    // The LQ's store check (and its L0 lookup) for a load whose bytes
    // include the symbolic byte.
    wire [7:0] wb_ld_mask = riscv_pkg::mem_strobe_for(2'(sq_check_size), sq_check_addr[2:0]);
    wire wb_ld_hits = sq_check_addr[riscv_pkg::XLEN-1:3] == f_wb_addr[riscv_pkg::XLEN-1:3] &&
        wb_ld_mask[f_wb_addr[2:0]];
    // The staged load's result still matters: its ROB entry is live (within
    // head..head+count) and not done. The environment's free branch-update
    // and CDB inputs can mark a load's entry done, and it can retire, while
    // the LQ still holds the load; the ROB then ignores the L0 hit's result.
    wire wb_ld_live = ({1'b0, sq_check_rob_tag - head_tag} < o_rob_count) &&
        !rob_entry_done[sq_check_rob_tag];
    logic f_wb_chk_q, f_wb_chk_stale_q, f_wb_chk_absorb_q;
    logic [7:0] f_wb_chk_latest_q;
    always_ff @(posedge i_clk) begin
      f_wb_chk_q <= i_rst_n && sq_check_capture_valid && wb_ld_hits && !f_wb_untracked_q;
      f_wb_chk_stale_q <= i_rst_n && sq_check_capture_valid && wb_ld_hits && f_wb_stale;
      // The buffer's data read precedes this edge's absorb. An overlapping
      // load must retry even when an older entry covers the whole load.
      f_wb_chk_absorb_q <= wb_absorb && wb_sq_hits;
      f_wb_chk_latest_q <= f_wb_latest_q;
    end

    // A read of a load that no store check has seen since its allocation. The
    // load saw an empty SQ and buffer, or neither held its beat when its
    // address arrived. A checked load is left out: it may read a dword of
    // which the buffer holds other bytes, and the fill veto keeps that beat out
    // of the L0. Follow a live read of the byte's dword by its slot until the
    // response.
    logic f_wb_checked_q;
    logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_wb_checked_tag_q;
    wire [riscv_pkg::ReorderBufferTagWidth-1:0] wb_checked_tag =
        sq_check_valid ? sq_check_rob_tag : f_wb_checked_tag_q;
    always_ff @(posedge i_clk) begin
      f_wb_checked_tag_q <= wb_checked_tag;
      f_wb_checked_q <= i_rst_n && (sq_check_valid || f_wb_checked_q) &&
          !(lq_alloc_req.valid && lq_alloc_req.rob_tag == wb_checked_tag) &&
          !(lq_alloc_req_2.valid && lq_alloc_req_2.rob_tag == wb_checked_tag);
    end
    wire wb_unchecked_read = o_lq_mem_read_en && wb_ld_live && !sq_check_valid &&
        !(f_wb_checked_q && f_wb_checked_tag_q == sq_check_rob_tag);
    wire wb_read_dword = o_lq_mem_read_addr[riscv_pkg::XLEN-1:3] == f_wb_addr[riscv_pkg::XLEN-1:3];
    logic [riscv_pkg::CachedLoadSlots-1:0] f_wb_read_q;
    logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_wb_read_tag_q[riscv_pkg::CachedLoadSlots];
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) f_wb_read_q <= '0;
      else if (o_lq_mem_read_en)
        f_wb_read_q[o_lq_mem_read_id] <= wb_unchecked_read && wb_read_dword;
      if (o_lq_mem_read_en) f_wb_read_tag_q[o_lq_mem_read_id] <= sq_check_rob_tag;
    end
    wire [riscv_pkg::ReorderBufferTagWidth-1:0] wb_fill_tag = f_wb_read_tag_q[i_lq_mem_read_id];
    wire wb_unchecked_fill = lq_l0_fill && i_lq_mem_read_is_cached &&
        f_wb_read_q[i_lq_mem_read_id] && !rob_entry_done[wb_fill_tag] &&
        ({1'b0, wb_fill_tag - head_tag} < o_rob_count);

    // The dword (a zero beat: the 64-byte block) of the drain beat on the port.
    wire wb_l0_in_beat = o_coherent_write_zero ?
        sq_check_addr[riscv_pkg::XLEN-1:6] == o_sq_mem_write_addr[riscv_pkg::XLEN-1:6] :
        sq_check_addr[riscv_pkg::XLEN-1:3] == o_sq_mem_write_addr[riscv_pkg::XLEN-1:3];

    // Reconstruct byte reuse from the SQ port, independently of the buffer.
    // History survives a drain. A fence, pass-through or non-byte write ends
    // the run, and the first byte in a different sector starts a new mask.
    logic [riscv_pkg::XLEN-1:5] f_wb_sector_q;
    logic [31:0] f_wb_seen_q;
    logic f_wb_repeat_q;
    wire wb_fence = commit_bus_q_valid && commit_bus_q.is_fence;
    wire wb_byte = !sq_wr_zero && sq_wr_size == riscv_pkg::MEM_SIZE_BYTE;
    wire [31:0] wb_prior = sq_wr_addr[riscv_pkg::XLEN-1:5] == f_wb_sector_q ? f_wb_seen_q : '0;
    always_ff @(posedge i_clk) begin
      if (wb_absorb) f_wb_sector_q <= sq_wr_addr[riscv_pkg::XLEN-1:5];
      if (!i_rst_n || wb_fence || wb_sq_pass || (wb_absorb && !wb_byte)) f_wb_seen_q <= '0;
      else if (wb_absorb) f_wb_seen_q <= wb_prior | (32'd1 << sq_wr_addr[4:0]);
      // Latch the deadline at absorption. Clearing history later cannot
      // shorten the window of the store already in the buffer.
      if (!i_rst_n) f_wb_repeat_q <= 1'b0;
      else if (wb_absorb) f_wb_repeat_q <= !wb_fence && wb_byte && wb_prior[sq_wr_addr[4:0]];
    end

    // Count every quiet cycle. Saturation keeps the drain obligation live
    // if credit returns or a load stops blocking after the deadline.
    wire [2:0] wb_limit = f_wb_repeat_q ? 3'd5 : 3'd4;
    logic [2:0] f_wb_quiet_q;
    logic f_wb_blocked_q, f_wb_cursor_q, f_wb_plain_q;
    logic [4:0] f_wb_age_q;
    logic f_wb_idle_q, f_wb_hold_q, f_wb_first_q;
    wire wb_unblocked = wbuf_count != 3'd0 && i_coherent_store_ready &&
        f_wb_out_q == 3'd0 && !o_sq_mem_write_en && !sq_wr_en && !f_wb_blocked_q;
    // Only a lone, unsealed plain entry must wait. A waiting cursor, a
    // blocked forward or a 16-cycle head wait can force an earlier drain.
    // Time since empty bounds the head wait from above.
    wire wb_gather = wbuf_count == 3'd1 && f_wb_plain_q && f_wb_age_q < 5'd16 &&
        !f_wb_cursor_q && !(wbuf_forward.match && !wbuf_forward.can_forward);
    always_ff @(posedge i_clk) begin
      if (!i_rst_n || wb_absorb) f_wb_quiet_q <= '0;
      else if (f_wb_quiet_q < wb_limit) f_wb_quiet_q <= f_wb_quiet_q + 3'd1;
      if (!i_rst_n || wbuf_count == 3'd0) f_wb_age_q <= '0;
      else if (f_wb_age_q < 5'd16) f_wb_age_q <= f_wb_age_q + 5'd1;
      if (!i_rst_n) f_wb_plain_q <= 1'b0;
      else if (wb_absorb) f_wb_plain_q <= !sq_wr_zero;
      else if (wbuf_drain_write) f_wb_plain_q <= 1'b0;
      f_wb_blocked_q <= lq_mem_launch_blocked;
      f_wb_cursor_q <= sq_waits_drain;
      // The router sees the decision one cycle later. Only the early-drain
      // check depends on gathering. Progress still applies to every entry.
      f_wb_idle_q <= i_rst_n && f_past_valid && wb_unblocked && f_wb_quiet_q == wb_limit;
      f_wb_hold_q <= i_rst_n && f_past_valid && wb_unblocked && wb_gather &&
          f_wb_quiet_q < wb_limit;
      f_wb_first_q <= f_wb_hold_q && wb_gather && !wbuf_drain_write;
    end

    always_comb
      if (i_rst_n && f_past_valid) begin
        // Ordering.
        if (f_wb_chk_stale_q) p_wbuf_stale_load_matches : assert (sq_forward.match);
        if (f_wb_chk_q && sq_forward.can_forward && !sq_forward_sq.match)
          p_wbuf_forward_latest :
          assert (!f_wb_chk_absorb_q && sq_forward.data[f_wb_addr[2:0]*8+:8] == f_wb_chk_latest_q);
        if (wb_unchecked_read && wb_read_dword)
          p_wbuf_unchecked_read_current : assert (!f_wb_stale);
        // L0 coherence.
        if (wb_unchecked_fill) p_wbuf_unchecked_fill_current : assert (!f_wb_stale);
        if (lq_l0_hit && wb_ld_hits && wb_ld_live)
          p_wbuf_l0_hit_not_stale : assert (!f_wb_stale);
        if (lq_l0_hit && wbuf_drain_write) p_wbuf_l0_hit_not_drained : assert (!wb_l0_in_beat);
        if (wbuf_drain_write)
          p_wbuf_drain_l0_port :
          assert (l0_inv_valid && l0_inv_addr == o_sq_mem_write_addr &&
                  wbuf_drain_addr == o_sq_mem_write_addr &&
                  l0_inv_block == o_coherent_write_zero &&
                  l0_inv_index_lo == (o_sq_mem_write_addr[5:3] ^
                                      o_sq_mem_write_addr[L0HashLsb+:3]) &&
                  l0_store_writethrough == riscv_pkg::pma_writethrough_ok(
              o_sq_mem_write_addr
          ));
        // L0 update permission: a drain is a plain write, so outside a cut
        // hold it carries the cached-store update permission. Any other
        // dword launch whose permission goes beyond write-through is a plain
        // write of cached memory (its own address and kind) outside a cut
        // hold. A block clear, such as a Zicbom pulse without a write,
        // ignores the strobes.
        if (wbuf_drain_write && !o_coherent_write_zero && !i_coherent_cut_hold)
          p_wbuf_drain_l0_update :
          assert (l0_store_update == (ENABLE_L0_CACHED_STORE_UPDATE || l0_store_writethrough));
        if (l0_inv_valid && !l0_inv_block && l0_store_update && !l0_store_writethrough)
          p_wbuf_l0_update_plain_cached :
          assert (ENABLE_L0_CACHED_STORE_UPDATE && !i_coherent_cut_hold && o_sq_mem_write_en &&
                  o_sq_mem_write_is_cached && !o_sq_mem_write_is_mmio &&
                  riscv_pkg::pma_cached_ok(o_sq_mem_write_addr) &&
                  !o_coherent_write_sc && !o_coherent_write_zero);
        // Drain.
        if (wbuf_drain_write) p_wbuf_drain_after_credit : assert (f_wb_credit_q);
        if (wb_sq_pass)
          p_wbuf_pass_alone :
          assert (wbuf_count == 3'd0 && !wbuf_drain_write && f_wb_drain_out_q == 2'd0);
        if (wbuf_count == 3'd0 && !f_wb_untracked_q)
          p_wbuf_no_loss : assert (f_wb_mem_q == f_wb_latest_q);
        if (f_wb_idle_q) p_wbuf_drain_progress : assert (wbuf_drain_write);
        if (f_wb_hold_q) p_wbuf_no_early_drain : assert (!wbuf_drain_write);
      end

    // Non-vacuity.
    always_comb
      if (i_rst_n && f_past_valid) begin
        cover_wbuf_stale_load : cover (f_wb_chk_stale_q);
        cover_wbuf_forward :
        cover (f_wb_chk_q && sq_forward.can_forward && !sq_forward_sq.match);
        cover_wbuf_unchecked_read : cover (wb_unchecked_read && !wb_read_dword && f_wb_stale);
        cover_wbuf_l0_hit_during_drain : cover (lq_l0_hit && wbuf_drain_write);
        // A stale L0 hit for a load the ROB no longer waits on (unasserted).
        cover_wbuf_l0_hit_stale_dead :
        cover (lq_l0_hit && wb_ld_hits && !wb_ld_live && f_wb_stale);
        cover_wbuf_l0_hit_after_drain :
        cover (lq_l0_hit && wb_ld_hits && f_wb_absorbed_q && !f_wb_stale);
        cover_wbuf_sq_pass : cover (wb_sq_pass);
        cover_wbuf_drained_empty :
        cover (f_wb_absorbed_q && wbuf_count == 3'd0 && f_wb_mem_q != f_wb_init);
        // Credit was available one cycle too soon and on the deadline.
        cover_wbuf_progress :
        cover (f_wb_first_q && f_wb_idle_q && !f_wb_repeat_q && wbuf_drain_write);
        cover_wbuf_progress_repeat :
        cover (f_wb_first_q && f_wb_idle_q && f_wb_repeat_q && wbuf_drain_write);
      end
  end
`endif

  // -------------------------------------------------------------------------
  // Cover properties
  // -------------------------------------------------------------------------
  always @(posedge i_clk) begin
    if (i_rst_n) begin
      // CDB simultaneously present with RS dispatch
      cover_cdb_and_rs_dispatch : cover (cdb_bus_valid && i_rs_dispatch.valid);

      // flush_all while RS non-empty
      cover_flush_while_rs_nonempty : cover (i_flush_all && !o_rs_empty);

      // Commit fires
      cover_commit : cover (commit_bus.valid);

      // Port 0 presents through the ALU2 adapter while the ALU adapter holds,
      // and the passed-through result is granted or held there
      cover_port0_through_alu2_granted :
      cover (alu_result_via_alu2 && alu_shim_out.valid && o_cdb_grant[riscv_pkg::FU_ALU2]);
      cover_port0_through_alu2_held :
      cover (alu_result_via_alu2 && alu_shim_out.valid && !o_cdb_grant[riscv_pkg::FU_ALU2] &&
             !cdb_kill);

      // A done head waits for the result the ALU adapter holds (JALR link)
      cover_head_done_result_held :
      cover (!o_rob_empty && rob_entry_done[head_tag] && alu_result_held_q[head_tag]);


      // Commit clears tracked INT register
      cover_commit_clears_int :
      cover (
        commit_bus.valid && commit_bus.dest_valid && !commit_bus.dest_rf &&
        commit_bus.dest_reg == f_int_track &&
        o_int_src1.renamed && o_int_src1.tag == commit_bus.tag
      );

      // Rename and commit target same INT register in same cycle
      cover_rename_commit_same_cycle :
      cover (
        i_rat_alloc_valid && !i_rat_alloc_dest_rf &&
        i_rat_alloc_dest_reg == f_int_track &&
        commit_bus.valid && commit_bus.dest_valid &&
        !commit_bus.dest_rf && commit_bus.dest_reg == f_int_track
      );

      // WAW: commit for tracked register with tag mismatch
      cover_waw_tag_mismatch :
      cover (
        commit_bus.valid && commit_bus.dest_valid && !commit_bus.dest_rf &&
        commit_bus.dest_reg == f_int_track &&
        o_int_src1.renamed && o_int_src1.tag != commit_bus.tag
      );

      // flush_all while tracked INT register is renamed
      cover_flush_while_renamed : cover (i_flush_all && o_int_src1.renamed);

      // Checkpoint save + ROB checkpoint recording in same cycle
      cover_checkpoint_save : cover (i_checkpoint_save && i_rob_checkpoint_valid);

      // Checkpoint restore (misprediction recovery)
      cover_checkpoint_restore : cover (i_checkpoint_restore);

      // FP commit via internal bus
      cover_fp_commit_via_bus :
      cover (commit_bus.valid && commit_bus.dest_valid && commit_bus.dest_rf);

      // Dispatch routing: dispatch to each RS type
      cover_dispatch_to_mul_rs : cover (mul_rs_dispatch_valid);
      cover_dispatch_to_mem_rs : cover (mem_rs_dispatch_valid);
      cover_dispatch_to_fp_rs : cover (fp_rs_dispatch_valid);

      // LQ allocation
      cover_lq_alloc : cover (lq_alloc_req.valid);

      // SQ allocation
      cover_sq_alloc : cover (sq_alloc_req.valid);

`ifdef FORMAL_DEEP_COVER
      // Optional deep covers for memory issue.
      cover_lq_mem_issue : cover (o_lq_mem_read_en);
      cover_sq_mem_write : cover (o_sq_mem_write_en);

      // Optional deep covers for RS issue and SQ commit.
      cover_rs_issue : cover (o_rs_issue.valid);
      cover_sq_commit : cover (sq_commit_valid);
`endif
    end
  end

`endif  // FORMAL

  // ===========================================================================
  // Check both commit slots for all tags. Track a selectable tag through reuse.
`ifdef FV089
  localparam int FV89W = riscv_pkg::ReorderBufferTagWidth;
  localparam int FV89MaxAge = 95;
  (* anyseq *) logic [FV89W-1:0] fv89_pick;
  logic [FV89W-1:0] fv89_tag;
  logic fv89_prev, fv89_seen, fv89_retired, fv89_race;
  logic fv89_admit_d, fv89_inval_d;
  logic [63:5] fv89_adm_line;
  logic [FV89W-1:0] fv89_prev_tag;
  logic [riscv_pkg::XLEN-1:5] fv89_line;
  logic [6:0] fv89_age;
  wire fv89_obs = coh_observe_valid && coh_observe_rob_tag == fv89_tag;
  wire fv89_c0 = commit_bus_q_valid && commit_q_tag == fv89_tag;
  wire fv89_c1 = commit_bus_2_q_valid && commit_q_2_tag == fv89_tag;
  wire fv89_alloc = (i_alloc_req.alloc_valid && o_alloc_resp.alloc_ready &&
                     o_alloc_resp.alloc_tag == fv89_tag) ||
                    (i_alloc_req_2.alloc_valid && o_alloc_resp_2.alloc_ready &&
                     o_alloc_resp_2.alloc_tag == fv89_tag);
  wire fv89_offer = i_rst_n && i_coherent_cut_hold && i_coh_admit_valid &&
                    i_coh_admit_slot == 0 && !i_coh_inval_valid && !i_coh_release_valid &&
                    i_coh_admit_addr[4:0] == 0;
  wire fv89_cut = i_coherent_cut_hold && !i_coh_admit_valid && !i_coh_release_valid &&
                  i_coh_inval_valid && i_coh_inval_slot == 0;
  wire fv89_inv = fv89_inval_d && coh_lq_inval_valid && fv89_cut &&
                  coh_lq_inval_addr[63:5] == fv89_line && fv89_adm_line == fv89_line;
  always @(posedge i_clk) begin
    if (!i_rst_n) begin
      fv89_tag <= fv89_pick;
      fv89_prev <= 0;
      fv89_seen <= 0;
      fv89_admit_d <= 0;
      fv89_inval_d <= 0;
      fv89_retired <= 0;
      fv89_race <= 0;
      fv89_age <= 0;
    end else begin
      fv89_admit_d <= fv89_offer && o_coh_admit_ready && !o_coh_admit_clean &&
          $past(fv89_offer) && $past(i_rst_n && !i_coherent_cut_hold,3) &&
          i_coh_admit_addr == $past(i_coh_cut_capture_addr,2) &&
          $past(fv89_offer,2) && i_coh_admit_addr == $past(i_coh_admit_addr) &&
          i_coh_admit_addr == $past(i_coh_admit_addr,2);
      if (fv89_offer && o_coh_admit_ready) fv89_adm_line <= i_coh_admit_addr[63:5];
      fv89_inval_d <= fv89_admit_d && fv89_cut;
      fv89_prev <= coh_observe_valid;
      fv89_prev_tag <= coh_observe_rob_tag;
      if (commit_bus_q_valid)
        assert (!(coh_observe_valid && commit_q_tag == coh_observe_rob_tag) &&
                !(fv89_prev && commit_q_tag == fv89_prev_tag));
      if (commit_bus_2_q_valid)
        assert (!(coh_observe_valid && commit_q_2_tag == coh_observe_rob_tag) &&
                !(fv89_prev && commit_q_2_tag == fv89_prev_tag));
      if (fv89_seen && (fv89_c0 || fv89_c1)) begin
        cover (fv89_c0);
        cover (fv89_c1);
        cover (fv89_inv && fv89_age <= FV89MaxAge);
        fv89_retired <= 1;
        fv89_race <= fv89_inv && fv89_age <= FV89MaxAge;
        fv89_seen <= 0;
      end
      if (fv89_retired) begin
        assert (!u_coherence_port.obs_valid_q[fv89_tag]);
        assert (!(u_coherence_port.obs_pend_valid_q &&
                  u_coherence_port.obs_pend_tag_q == fv89_tag));
      end
      if (fv89_seen) fv89_age <= fv89_age + 1'b1;
      if (fv89_alloc) begin
        cover (fv89_retired && fv89_race && !u_coherence_port.obs_valid_q[fv89_tag] &&
               !(u_coherence_port.obs_pend_valid_q && u_coherence_port.obs_pend_tag_q == fv89_tag));
        fv89_retired <= 0;
        fv89_race <= 0;
        fv89_seen <= 0;
      end
      if (fv89_obs) begin
        fv89_seen <= 1;
        fv89_age <= 1;
        fv89_line <= coh_observe_addr[63:5];
      end
      if (speculative_flush_all || (speculative_flush_en &&
          is_younger(fv89_tag,i_flush_tag,head_tag))) fv89_seen <= 0;
    end
  end
`endif

  // ===========================================================================
  // Simulation-only: assert FRM_DYN is resolved before entering FP RS
  // ===========================================================================
`ifdef VERILATOR
  always @(posedge i_clk)
    if (i_rst_n && sc_check_armed) begin
      if (fp_rs_dispatch.valid) assert (fp_rs_dispatch.rm != riscv_pkg::FRM_DYN);
    end

  // ===========================================================================
  // Independently check each actual shortcut against the live SQ, using
  // ROB order and both commit tags in flight instead of the allocation mask.
  // A retired store may still be live after the ROB head or its tag wraps.
  // RVY: a capability access covers its 16-byte granule, so when either side
  // is one the two must be in different granules.
  // ===========================================================================
  for (genvar slot = 0; slot < riscv_pkg::SqDepth; slot++) begin : gen_check_ld_exclusion
    wire [riscv_pkg::ReorderBufferTagWidth-1:0] tag = u_sq.sq_rob_tag[slot];
    wire [riscv_pkg::ReorderBufferTagWidth-1:0] store_age = tag - u_lq.i_rob_head_tag;
    wire [riscv_pkg::ReorderBufferTagWidth-1:0] load_age =
        u_lq.issue_mem_rob_tag - u_lq.i_rob_head_tag;
    wire older = u_sq.sq_committed[slot] || (sq_commit_valid && tag == commit_q_tag) ||
        (sq_commit_valid_2 && tag == commit_q_2_tag) || (store_age < load_age);
    always_ff @(posedge i_clk) begin
      if (i_rst_n && sc_check_armed && !speculative_flush_all && u_lq.sq_check_payload_en &&
          u_lq.sq_exclude_hit && u_sq.sq_valid[slot] && older) begin
        p_excluded_store_disjoint :
        assert (u_sq.sq_addr_valid[slot] && !u_sq.sq_is_zero[slot] && !u_sq.sq_is_cmo[slot] &&
                !u_sq.sq_is_sc[slot] && !u_sq.sq_is_mmio[slot] &&
                !is_mem_access_misaligned(u_sq.sq_size[slot], u_sq.sq_address[slot]) &&
                ((riscv_pkg::RVY &&
                  (u_sq.sq_is_cap[slot] || u_lq.lq_is_cap[u_lq.issue_mem_idx])) ?
                 u_sq.sq_address[slot][8:4] != u_lq.issue_mem_addr[8:4] :
                 u_sq.sq_address[slot][8:3] != u_lq.issue_mem_addr[8:3]));
      end
    end
  end
  // Every buffered store is older than the load. Compare whole addresses with
  // the entries themselves, not with the sets that the shortcut reads.
  if (STORE_WBUF) begin : gen_check_ld_buffer_exclusion
    for (genvar entry = 0; entry < riscv_pkg::StoreWbufDepth; entry++) begin : gen_entry
      wire [riscv_pkg::XLEN-1:5] sector = gen_store_wbuf.u_wbuf.sec_q[entry];
      wire holds_beat = gen_store_wbuf.u_wbuf.zero_q[entry] ?
          sector[riscv_pkg::XLEN-1:6] == u_lq.issue_mem_addr[riscv_pkg::XLEN-1:6] :
          sector == u_lq.issue_mem_addr[riscv_pkg::XLEN-1:5] &&
          |gen_store_wbuf.u_wbuf.mask_q[entry][u_lq.issue_mem_addr[4:3]];
      always_ff @(posedge i_clk) begin
        if (i_rst_n && sc_check_armed && !speculative_flush_all && u_lq.sq_check_payload_en &&
            u_lq.sq_exclude_hit && gen_store_wbuf.u_wbuf.v_q[entry]) begin
          p_excluded_buffer_disjoint : assert (!holds_beat);
        end
      end
    end
  end

  // ===========================================================================
  // Simulation-only: stale-CDB producer diagnostics.
  //
  // reorder_buffer.sv detects free-entry deliveries but loses fu_type at its
  // input. Registered CDB lanes retain the producer here. A delivery outside
  // the recent-commit exception below indicates a missed flush kill or a
  // duplicate broadcast. Even if the ROB absorbs it, the same error after
  // tag reuse could corrupt a live entry; delivery in its drain window is fatal.
  // ===========================================================================
  int unsigned dbg_stale_cyc_since_flush;
  int unsigned dbg_stale_logged;
  always @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all || i_flush_en) dbg_stale_cyc_since_flush <= 0;
    else dbg_stale_cyc_since_flush <= dbg_stale_cyc_since_flush + 1;
  end
  // Filter tags committed in the last two cycles. A JALR's link value is
  // stored at allocation and branch_update marks it done, so it retires no
  // earlier than the cycle its link broadcast reaches the ROB: it is not done
  // at the head while the ALU adapter holds the link (alu_result_held_q). The
  // filter may also hide a stray write on a reallocation cycle, which the ROB
  // absorbs. Report later free-entry writes.
  logic [3:0] dbg_recent_commit_valid;
  logic [3:0][riscv_pkg::ReorderBufferTagWidth-1:0] dbg_recent_commit_tag;
  always @(posedge i_clk) begin
    if (!i_rst_n) dbg_recent_commit_valid <= '0;
    else begin
      dbg_recent_commit_valid <= {
        dbg_recent_commit_valid[1:0], commit_bus_2.valid, commit_bus.valid
      };
      dbg_recent_commit_tag <= {dbg_recent_commit_tag[1:0], commit_bus_2.tag, commit_bus.tag};
    end
  end
  function automatic logic dbg_recently_committed(
      input logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag);
    dbg_recently_committed = 1'b0;
    for (int k = 0; k < 4; k++) begin
      if (dbg_recent_commit_valid[k] && dbg_recent_commit_tag[k] == tag) begin
        dbg_recently_committed = 1'b1;
      end
    end
  endfunction
  // Snapshot MEM sources at grant: the broadcast arrives one cycle later.
  // This identifies whether a stale result came from SC, a store fault,
  // LQ cdb_stage, or the held adapter packet.
  logic dbg_prev_sc_valid, dbg_prev_mis_valid, dbg_prev_lq_valid;
  logic dbg_prev_adapter_pending;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] dbg_prev_lq_tag, dbg_prev_adapter_tag;
  always @(posedge i_clk) begin
    dbg_prev_sc_valid        <= sc_fu_complete_reg.valid;
    dbg_prev_mis_valid       <= store_misalign_fu_complete_reg.valid;
    dbg_prev_lq_valid        <= lq_fu_complete.valid;
    dbg_prev_lq_tag          <= lq_fu_complete.tag;
    dbg_prev_adapter_pending <= mem_adapter_result_pending;
    dbg_prev_adapter_tag     <= u_mem_adapter.held_result.tag;
  end
  always @(posedge i_clk) begin
    if (sc_check_armed && i_rst_n && dbg_stale_logged < 16) begin
      if (cdb_bus_valid && !u_rob.rob_valid[cdb_bus.tag] && !dbg_recently_committed(
              cdb_bus.tag
          )) begin
        dbg_stale_logged <= dbg_stale_logged + 1;
        $warning("tomasulo_wrapper: stale CDB lane0 tag=%0d fu_type=%0d (%0d cyc after last flush)",
                 cdb_bus.tag, cdb_bus.fu_type, dbg_stale_cyc_since_flush);
        if (cdb_bus.fu_type == riscv_pkg::FU_MEM) begin
          $warning(
              "  MEM sources at grant: sc=%0d mis=%0d lq_v=%0d lq_tag=%0d adp_held=%0d adp_tag=%0d",
              dbg_prev_sc_valid, dbg_prev_mis_valid, dbg_prev_lq_valid, dbg_prev_lq_tag,
              dbg_prev_adapter_pending, dbg_prev_adapter_tag);
        end
      end
      if (cdb_bus_2_valid && !u_rob.rob_valid[cdb_bus_2.tag] && !dbg_recently_committed(
              cdb_bus_2.tag
          )) begin
        dbg_stale_logged <= dbg_stale_logged + 1;
        $warning("tomasulo_wrapper: stale CDB lane1 tag=%0d fu_type=%0d (%0d cyc after last flush)",
                 cdb_bus_2.tag, cdb_bus_2.fu_type, dbg_stale_cyc_since_flush);
      end
    end
  end

  // A stale tag at cdb_stage capture points to the LQ issue or bypass path.
  // If capture is live but delivery is stale, check the kill before grant.
  always @(posedge i_clk) begin
    if (sc_check_armed && i_rst_n && dbg_stale_logged < 16) begin
      if (u_lq.issue_cdb_fire && !u_rob.rob_valid[u_lq.issue_cdb_result.tag]) begin
        $warning("tomasulo_wrapper: LQ captured DEAD tag=%0d via issue path (idx=%0d)",
                 u_lq.issue_cdb_result.tag, u_lq.issue_cdb_idx);
      end
      if (u_lq.bypass_fire && !u_rob.rob_valid[u_lq.bypass_tag]) begin
        $warning("tomasulo_wrapper: LQ captured DEAD tag=%0d via bypass (r=%0d h=%0d f=%0d m=%0d)",
                 u_lq.bypass_tag, u_lq.resp_bypass_fire, u_lq.cache_hit_bypass_fire,
                 u_lq.fwd_bypass_fire, u_lq.misalign_bypass_fire);
      end
    end
  end
`endif


`ifdef RS_SPLIT_HISTORY
  `include "rs_producer.svh"
`endif
`ifdef MEM_RS_GUARD_PROOF
  `include "rs_mem_guard.svh"
`endif
`ifdef MEM_RS_STORE_WAIT_PROOF
  `include "rs_mem_store_wait.svh"
`endif


`ifdef F071_SOURCE
logic f71_lost_q, f71_grant_q, f71_delivered, f71_retired;
logic f71_wait_q = 0, f71_reset_q = 0;
wire f71_lost = i_branch_update.valid && !i_branch_update.mispredicted &&
    i_branch_update.tag == 2 && alu_adapter_to_arbiter.valid &&
    alu_adapter_to_arbiter.tag == 2 && !alu_adapter_result_pending &&
    mul_adapter_to_arbiter.valid && mul_adapter_to_arbiter.tag == 1 &&
    mem_adapter_to_arbiter.valid && mem_adapter_to_arbiter.tag == 0 &&
    o_cdb_grant[riscv_pkg::FU_MUL] && o_cdb_grant[riscv_pkg::FU_MEM] &&
    !o_cdb_grant[riscv_pkg::FU_ALU];
wire f71_held = u_rob.rob_valid[2] && u_rob.rob_done[2] &&
    u_rob.rob_f_is_branch[2] && !u_rob.rob_exception[2] &&
    alu_adapter_result_pending && alu_adapter_to_arbiter.tag == 2 &&
    u_rob.i_result_held[2];
wire f71_wfi = u_rob.rob_valid[3] && u_rob.rob_f_is_wfi[3] &&
    u_rob.rob_done[3] && !u_rob.rob_exception[3] && !u_rob.i_result_held[3];
wire f71_overlap = f71_lost_q && f71_held && f71_wfi &&
    u_rob.i_cdb_write.valid && u_rob.i_cdb_write.tag == 1 &&
    u_rob.i_cdb_write_2.valid && u_rob.i_cdb_write_2.tag == 0;
wire f71_link = u_rob.i_cdb_write.valid && u_rob.i_cdb_write.tag == 2 &&
    !u_rob.i_cdb_write.exception && u_rob.i_cdb_write.value[63:0] == 64'h800c &&
    !alu_adapter_result_pending && !u_rob.i_result_held[2];
wire f71_retire = (commit_bus.valid && commit_bus.tag == 2 && commit_bus.is_jalr) ||
    (commit_bus_2.valid && commit_bus_2.tag == 2 && commit_bus_2.is_jalr);
wire f71_wait = u_rob.serial_state == riscv_pkg::SERIAL_WFI_WAIT;
wire f71_clear = u_rob.serial_state == riscv_pkg::SERIAL_IDLE && u_rob.empty &&
    u_rob.rob_valid == '0 && !alu_adapter_result_pending && u_rob.i_result_held == '0 &&
    !u_rob.i_cdb_write.valid && !u_rob.i_cdb_write_2.valid &&
    !commit_bus.valid && !commit_bus_2.valid;
always @(posedge i_clk) begin
  f71_reset_q <= !i_rst_n && f71_wait_q && f71_wait;
  if (!i_rst_n) begin
    f71_lost_q <= 0;
    f71_grant_q <= 0;
    f71_delivered <= 0;
    f71_retired <= 0;
    f71_wait_q <= 0;
  end else begin
    p_f71_mask: assert (u_rob.i_result_held == (alu_adapter_result_pending ?
        (riscv_pkg::ReorderBufferDepth'(1) << alu_adapter_to_arbiter.tag) : '0));
    if (alu_adapter_result_pending) begin
      p_f71_slot1: assert (!commit_bus.valid || commit_bus.tag != alu_adapter_to_arbiter.tag);
      p_f71_slot2: assert (!commit_bus_2.valid || commit_bus_2.tag != alu_adapter_to_arbiter.tag);
    end
    f71_lost_q <= f71_lost;
    if (f71_lost_q) p_f71_hold: assert (f71_held);
    c_f71_source_overlap: cover (f71_overlap);
    f71_grant_q <= f71_overlap && o_cdb_grant[riscv_pkg::FU_ALU];
    if (f71_grant_q) p_f71_link: assert (f71_link);
    if (f71_grant_q && f71_link) f71_delivered <= 1;
    if ((f71_delivered || (f71_grant_q && f71_link)) && f71_retire)
      f71_retired <= 1;
    f71_wait_q <= f71_retired && f71_wait && f71_wfi && u_rob.head_idx == 3 &&
        u_rob.head_stored_ready && !i_interrupt_pending && !commit_bus.valid;
    if (f71_reset_q) p_f71_clear: assert (f71_clear);
    c_f71_source_reset: cover (f71_reset_q && f71_clear);
  end
end
`endif

endmodule


// One bit of an INT RS issue-compare lane tag: the CDB lane's tag, or the load
// queue's next completion tag when the early-load merge puts the load on the
// lane. Lane 0 takes the load when its CDB lane is idle, lane 1 when only lane
// 0 is busy. The load queue's take, the lanes' valids and the lane's tag reach
// the bit through one gate.
module issue_lane_tag_bit #(
    parameter bit LANE1 = 1'b0
) (
    input  logic i_take,         // load queue's CDB stage takes a result
    input  logic i_fired,        // that result's tag bit
    input  logic i_held,         // the staged result's tag bit
    input  logic i_cdb_valid,    // CDB lane 0 valid
    input  logic i_cdb_2_valid,  // CDB lane 1 valid (lane 1 only)
    input  logic i_lane_tag,     // this lane's CDB tag bit
    output logic o_tag
);
`ifdef FROST_XILINX_PRIMS
  if (LANE1) begin : gen_lane1
    (* dont_touch = "true" *) LUT6 #(
        .INIT(64'hFFFFD8FF0000D800)
    ) u_tag (
        .I0(i_take),
        .I1(i_fired),
        .I2(i_held),
        .I3(i_cdb_valid),
        .I4(i_cdb_2_valid),
        .I5(i_lane_tag),
        .O (o_tag)
    );
  end else begin : gen_lane0
    (* dont_touch = "true" *) LUT5 #(
        .INIT(32'hFFD800D8)
    ) u_tag (
        .I0(i_take),
        .I1(i_fired),
        .I2(i_held),
        .I3(i_cdb_valid),
        .I4(i_lane_tag),
        .O (o_tag)
    );
  end
`else
  wire takes_load = LANE1 ? (i_cdb_valid && !i_cdb_2_valid) : !i_cdb_valid;
  assign o_tag = takes_load ? (i_take ? i_fired : i_held) : i_lane_tag;
`endif
endmodule

// Keep the store page decoder as a native synthesis unit. Its carry tap and
// permission result retain the wrapper's original combinational interface.
// The verdict is that of the base after the pointer-masking transform
// (riscv_pkg::pm_base_transform under i_pm_mode). The bounded-map decoder
// reads only bits [32:0] of the base, which the transform keeps; the mode
// chooses which of the base's upper bits form its all-zero and all-one
// qualifiers (a masked base copies bit XLEN-8 or XLEN-17 into its top bits).
// verilog_format: off
`ifdef FROST_XILINX_PRIMS
(* keep_hierarchy = "yes" *)
`endif
// verilog_format: on
module coherent_store_pma (
    // MEM_RS src1 before the pointer-masking transform.
    input logic [riscv_pkg::XLEN-1:0] i_base,
    input riscv_pkg::pm_mode_t i_pm_mode,
    // The transformed base plus the immediate.
    input logic [riscv_pkg::XLEN-1:0] i_effective_addr,
    input logic i_imm_negative,
    input logic i_page_carry,
    input logic i_atomic,
    output logic o_pma_ok
);
  logic store_cmp_base_z18;
  logic store_cmp_base_z19;
  logic store_cmp_base_z32;
  logic store_cmp_base_ddr_ok;
  logic store_cmp_base_page_lo6_zero;
  logic store_cmp_base_page_lo6_ones;
  logic store_cmp_base_memory_ok;
  logic store_cmp_base_page_eq_0;
  logic store_cmp_base_page_eq_3f;
  logic store_cmp_base_page_eq_40;
  logic store_cmp_base_page_eq_ddr_before;
  logic store_cmp_base_page_eq_ddr_first;
  logic store_cmp_base_page_eq_ddr_last;
  logic store_cmp_base_page_eq_ddr_end;
  logic store_cmp_base_page_eq_max;
  logic store_cmp_page_inc_toggle;
  logic store_cmp_page_dec_toggle;
  (* keep = "true" *)logic store_cmp_memory_no_carry;
  (* keep = "true" *)logic store_cmp_memory_carry;
  (* keep = "true" *)logic store_cmp_device_no_carry;
  (* keep = "true" *)logic store_cmp_device_carry;

  // Decode the bounded map before its high-address qualifier arrives. Other
  // configurations retain the original full-address decoder.
  localparam bit StorePmaLowCofactor = riscv_pkg::PmaUsesFrostMap &&
      riscv_pkg::DdrLimit < 64'h2_0000_0000;
  logic [riscv_pkg::XLEN-1:0] base_transformed;
  logic [riscv_pkg::XLEN-1:0] store_pma_compare_address;
  (* keep = "true" *) logic store_pma_compared_ok;

  assign base_transformed = riscv_pkg::pm_base_transform(i_base, i_pm_mode);
  assign store_pma_compare_address = StorePmaLowCofactor ?
      {{(riscv_pkg::XLEN-33){1'b0}}, i_base[32:0]} :
      base_transformed;

  assign store_cmp_base_z18 = !(|store_pma_compare_address[riscv_pkg::XLEN-1:18]);
  assign store_cmp_base_z19 = !(|store_pma_compare_address[riscv_pkg::XLEN-1:19]);
  assign store_cmp_base_z32 = !(|store_pma_compare_address[riscv_pkg::XLEN-1:32]);
  assign store_cmp_base_ddr_ok = riscv_pkg::pma_cached_ok(
      store_pma_compare_address[riscv_pkg::XLEN-1:0]
  );
  assign store_cmp_base_page_lo6_zero = !(|store_pma_compare_address[17:12]);
  assign store_cmp_base_page_lo6_ones = &store_pma_compare_address[17:12];
  assign store_cmp_base_memory_ok = store_cmp_base_z18 || store_cmp_base_ddr_ok;
  assign store_cmp_base_page_eq_0 = store_cmp_base_z18 && store_cmp_base_page_lo6_zero;
  assign store_cmp_base_page_eq_3f = store_cmp_base_z18 && store_cmp_base_page_lo6_ones;
  assign store_cmp_base_page_eq_40 = store_cmp_base_z19 && store_pma_compare_address[18] &&
      store_cmp_base_page_lo6_zero;
  assign store_cmp_base_page_eq_ddr_before =
      store_pma_compare_address[riscv_pkg::XLEN-1:12] ==
      (riscv_pkg::XLEN-12)'((riscv_pkg::DdrBase - 4096) >> 12);
  assign store_cmp_base_page_eq_ddr_first =
      store_pma_compare_address[riscv_pkg::XLEN-1:12] ==
      (riscv_pkg::XLEN-12)'(riscv_pkg::DdrBase >> 12);
  assign store_cmp_base_page_eq_ddr_last =
      store_pma_compare_address[riscv_pkg::XLEN-1:12] ==
      (riscv_pkg::XLEN-12)'((riscv_pkg::PmaCachedLimit - 4096) >> 12);
  assign store_cmp_base_page_eq_ddr_end =
      store_pma_compare_address[riscv_pkg::XLEN-1:12] ==
      (riscv_pkg::XLEN-12)'(riscv_pkg::PmaCachedLimit >> 12);
  assign store_cmp_base_page_eq_max = &store_pma_compare_address[riscv_pkg::XLEN-1:12];

  // Memory changes permission only at the first and last pages of BRAM and DDR.
  assign store_cmp_page_inc_toggle = store_cmp_base_page_eq_max || store_cmp_base_page_eq_3f ||
      store_cmp_base_page_eq_ddr_last || store_cmp_base_page_eq_ddr_before;
  assign store_cmp_page_dec_toggle = store_cmp_base_page_eq_0 || store_cmp_base_page_eq_40 ||
      store_cmp_base_page_eq_ddr_end || store_cmp_base_page_eq_ddr_first;

  // A signed store offset moves the base by at most one page. Shift the
  // constant window bounds so the device and memory decodes run in parallel
  // from the base, for either carry of the low sum. The carry selects the
  // verdict last. The operation meets the prepared device verdicts there too:
  // SC and cbo.zero exclude every device page.
  function automatic logic device_after_step(input logic [19:0] page, input logic [19:0] step);
    device_after_step =
        ((page >= riscv_pkg::MmioFirstPage - step) && (page <= riscv_pkg::MmioLastPage - step)) ||
        ((page >= riscv_pkg::AplicFirstPage - step) && (page <= riscv_pkg::AplicLastPage - step)) ||
        ((page >= riscv_pkg::ImsicFirstPage - step) && (page <= riscv_pkg::ImsicLastPage - step));
  endfunction
  logic [19:0] base_page;
  logic device_same, device_prev, device_next;
  assign base_page = store_pma_compare_address[31:12];
  assign device_same = riscv_pkg::pma_device_page_ok(base_page);
  assign device_prev = device_after_step(base_page, -20'd1);
  assign device_next = device_after_step(base_page, 20'd1);
  assign store_cmp_memory_no_carry = store_cmp_base_memory_ok ^
      (i_imm_negative && store_cmp_page_dec_toggle);
  assign store_cmp_memory_carry = store_cmp_base_memory_ok ^
      (!i_imm_negative && store_cmp_page_inc_toggle);
  assign store_cmp_device_no_carry = store_cmp_base_z32 &&
      (i_imm_negative ? device_prev : device_same);
  assign store_cmp_device_carry = store_cmp_base_z32 &&
      (i_imm_negative ? device_same : device_next);
  // The reduced page-carry decoder is specific to FROST's map. Other
  // integrations use the full configured PMA predicate on the effective PA.
  assign store_pma_compared_ok = riscv_pkg::PmaUsesFrostMap ?
      (i_page_carry ? (store_cmp_memory_carry || (store_cmp_device_carry && !i_atomic)) :
       (store_cmp_memory_no_carry || (store_cmp_device_no_carry && !i_atomic))) :
      (i_atomic ? riscv_pkg::pma_atomic_ok(
      i_effective_addr
  ) : riscv_pkg::pma_store_ok(
      i_effective_addr
  ));
  if (StorePmaLowCofactor) begin : gen_store_pma_cofactor
    // The upper base bits [XLEN-1:33] in seven groups, with bits XLEN-16 and
    // XLEN-7 each starting one: the PMLEN 16 base's upper bits are all zero
    // (all one) exactly when groups 0 to 2 are, the PMLEN 7 base's when
    // groups 0 to 4 are, and the base as issued's when every group is.
    localparam int HighGroups = 7;
    localparam logic [HighGroups*8-1:0] GroupLsbs = {
      8'(riscv_pkg::XLEN - 1),
      8'(riscv_pkg::XLEN - 7),
      8'(riscv_pkg::XLEN - 10),
      8'(riscv_pkg::XLEN - 16),
      8'd45,
      8'd39,
      8'd33
    };
    localparam logic [HighGroups*8-1:0] GroupWidths = {
      8'd1, 8'd6, 8'd3, 8'd6, 8'(riscv_pkg::XLEN - 16 - 45), 8'd6, 8'd6
    };
    (* keep = "true" *) wire [HighGroups-1:0] high_zero_groups;
    (* keep = "true" *) wire [HighGroups-1:0] high_one_groups;
    (* keep = "true" *) wire high_zero;
    (* keep = "true" *) wire high_ones;
    wire low_page_ones;
    wire positive_carry;
    wire select_pmlen7, select_pmlen16;
    for (genvar group_index = 0; group_index < HighGroups; group_index++) begin : gen_high
      localparam int GroupLsb = int'(GroupLsbs[group_index*8+:8]);
      localparam int GroupBits = int'(GroupWidths[group_index*8+:8]);
      localparam logic [5:0] OneMatch = 6'((1 << GroupBits) - 1);
      wire [5:0] terms;
      for (genvar bit_index = 0; bit_index < 6; bit_index++) begin : gen_bit
        if (bit_index < GroupBits) assign terms[bit_index] = i_base[GroupLsb+bit_index];
        else assign terms[bit_index] = 1'b0;
      end
`ifdef FROST_XILINX_PRIMS
      (* dont_touch = "true" *) LUT6 #(
          .INIT(64'h1)
      ) u_zero (
          .I0(terms[0]),
          .I1(terms[1]),
          .I2(terms[2]),
          .I3(terms[3]),
          .I4(terms[4]),
          .I5(terms[5]),
          .O (high_zero_groups[group_index])
      );
      (* dont_touch = "true" *) LUT6 #(
          .INIT(64'h1 << OneMatch)
      ) u_one (
          .I0(terms[0]),
          .I1(terms[1]),
          .I2(terms[2]),
          .I3(terms[3]),
          .I4(terms[4]),
          .I5(terms[5]),
          .O (high_one_groups[group_index])
      );
`else
      assign high_zero_groups[group_index] = terms == 6'b0;
      assign high_one_groups[group_index]  = terms == OneMatch;
`endif
    end
    // The mode chooses the groups; the never-produced 01 takes every group,
    // as pm_base_transform keeps the base.
    assign select_pmlen7 = i_pm_mode == riscv_pkg::EnvcfgPmmPmlen7;
    assign select_pmlen16 = i_pm_mode == riscv_pkg::EnvcfgPmmPmlen16;
    assign high_zero = (&high_zero_groups[2:0]) && (select_pmlen16 ||
        ((&high_zero_groups[4:3]) && (select_pmlen7 || (&high_zero_groups[6:5]))));
    assign high_ones = (&high_one_groups[2:0]) && (select_pmlen16 ||
        ((&high_one_groups[4:3]) && (select_pmlen7 || (&high_one_groups[6:5]))));
    assign low_page_ones = &i_base[32:12];
    assign positive_carry = !i_imm_negative && i_page_carry;
    // A positive move from the last full-width page wraps into legal page0.
`ifdef FROST_XILINX_PRIMS
    (* dont_touch = "true" *) LUT5 #(
        .INIT(32'hf8888888)
    ) u_allow (
        .I0(store_pma_compared_ok),
        .I1(high_zero),
        .I2(high_ones),
        .I3(low_page_ones),
        .I4(positive_carry),
        .O (o_pma_ok)
    );
`else
    assign o_pma_ok = (high_zero && store_pma_compared_ok) ||
        (high_ones && low_page_ones && positive_carry);
`endif
  end else begin : gen_store_pma_full_address
    assign o_pma_ok = store_pma_compared_ok;
  end
endmodule

// The untranslated store's PMA verdict and its completion at issue, for the
// base after the pointer-masking transform, with the mode applied only to
// terms that depend on the issued operands alone. i_effective_addr is the
// transformed base plus the immediate.
//
// coherent_store_pma takes the issued base and the mode. Completion at issue
// needs the address in write-through memory or cached DDR. Both regions lie
// below 2**CompleteBits, so an address qualifies when its bits
// [XLEN-1:CompleteBits] are zero and its low bits lie in a region. The
// transform changes only base bits [XLEN-1:XLEN-16], so the issue sum's bits
// [CompleteBits:0] are the same for every mode. When sum bit CompleteBits is
// zero, bits [XLEN-1:CompleteBits+1] of a + b are zero exactly when
// a[i] ^ b[i] == (a[i-1] | b[i-1]) for every i in that range (the carry into
// bit i is then a[i-1] | b[i-1]). Each base the transform can produce
// evaluates these terms on its own operand bits, and the mode chooses
// between them before they meet the sum's low bits. Completion regions above
// bit XLEN-18, and a write-through region whose limit wraps past 2**XLEN,
// keep the test on the transformed sum.
module coherent_store_pm_select #(
    parameter bit MEM_RESPONSE_ERRORS = 1'b0,
    parameter bit CACHE_NORMAL_MEMORY = 1'b0,
    parameter longint unsigned CACHED_BASE = riscv_pkg::DdrBase,
    parameter longint unsigned CACHED_SIZE_BYTES = riscv_pkg::DdrCapacityBytes
) (
    // MEM_RS src1 before the pointer-masking transform, and the immediate.
    input logic [riscv_pkg::XLEN-1:0] i_base,
    input logic [riscv_pkg::XLEN-1:0] i_imm,
    // The transformed base plus the immediate.
    input logic [riscv_pkg::XLEN-1:0] i_effective_addr,
    input riscv_pkg::pm_mode_t i_pm_mode,
    input logic i_page_carry,
    input logic i_atomic,
    input logic i_cmo,
    // The untranslated issue terms that do not depend on the address.
    input logic i_issue_without_pma,
    output logic o_pma_ok,
    // The untranslated store completes at issue: no bus response can fault it.
    output logic o_complete
);
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam longint unsigned WriteThroughLimit = (riscv_pkg::PmaUncachedBytes == 0) ? 64'd0 :
      riscv_pkg::PmaUncachedBase + riscv_pkg::PmaUncachedBytes;
  localparam longint unsigned CachedLimit = CACHED_BASE + CACHED_SIZE_BYTES;
  localparam int unsigned CompleteBits = ($clog2(WriteThroughLimit) > $clog2(CachedLimit)) ?
      $clog2(WriteThroughLimit) : $clog2(CachedLimit);
  localparam bit CompleteSplit = (CompleteBits >= 1) && (CompleteBits <= XLEN - 18) &&
      ((riscv_pkg::PmaUncachedBytes == 0) || (WriteThroughLimit > riscv_pkg::PmaUncachedBase));

  coherent_store_pma store_pma (
      .i_base(i_base),
      .i_pm_mode(i_pm_mode),
      .i_effective_addr(i_effective_addr),
      .i_imm_negative(i_imm[11]),
      .i_page_carry(i_page_carry),
      .i_atomic(i_atomic),
      .o_pma_ok(o_pma_ok)
  );

  // The address and operation part of the completion test. It is kept so
  // that the issue terms, which can include a permission check, and the PMA
  // verdict meet it in the last term, as store_complete_valid takes them.
  (* keep = "true" *) logic complete_region;
  if (CompleteSplit) begin : gen_complete_split
    logic [XLEN-1:0] base_pmlen7, base_pmlen16;
    assign base_pmlen7  = riscv_pkg::pm_base_transform(i_base, riscv_pkg::EnvcfgPmmPmlen7);
    assign base_pmlen16 = riscv_pkg::pm_base_transform(i_base, riscv_pkg::EnvcfgPmmPmlen16);

    // The completion regions on the sum's low bits, the same for every mode.
    logic [XLEN-1:0] low_addr;
    logic low_complete;
    assign low_addr = {{(XLEN - CompleteBits) {1'b0}}, i_effective_addr[CompleteBits-1:0]};
    assign low_complete = (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(low_addr)) ||
        ((low_addr >= XLEN'(CACHED_BASE)) &&
         (low_addr < XLEN'(CACHED_BASE) + XLEN'(CACHED_SIZE_BYTES)));

    // The carry-free terms of the sum's bits above CompleteBits, per base.
    logic [XLEN-1:CompleteBits+1] high_terms_base, high_terms_pmlen7, high_terms_pmlen16;
    assign high_terms_base = ~((i_base[XLEN-1:CompleteBits+1] ^ i_imm[XLEN-1:CompleteBits+1]) ^
                               (i_base[XLEN-2:CompleteBits] | i_imm[XLEN-2:CompleteBits]));
    assign high_terms_pmlen7 =
        ~((base_pmlen7[XLEN-1:CompleteBits+1] ^ i_imm[XLEN-1:CompleteBits+1]) ^
          (base_pmlen7[XLEN-2:CompleteBits] | i_imm[XLEN-2:CompleteBits]));
    assign high_terms_pmlen16 =
        ~((base_pmlen16[XLEN-1:CompleteBits+1] ^ i_imm[XLEN-1:CompleteBits+1]) ^
          (base_pmlen16[XLEN-2:CompleteBits] | i_imm[XLEN-2:CompleteBits]));
    // Terms through bit XLEN-17 are the same for every base, and through bit
    // XLEN-8 for the base as issued and PMLEN 7. The mode chooses the rest;
    // the never-produced 01 takes the base as issued, as pm_base_transform
    // does.
    logic select_pmlen7, select_pmlen16;
    logic high_zero_low, high_zero_rest;
    (* keep = "true" *) logic high_zero;
    assign select_pmlen7 = i_pm_mode == riscv_pkg::EnvcfgPmmPmlen7;
    assign select_pmlen16 = i_pm_mode == riscv_pkg::EnvcfgPmmPmlen16;
    assign high_zero_low = &high_terms_base[XLEN-17:CompleteBits+1];
    assign high_zero_rest = select_pmlen16 ? (&high_terms_pmlen16[XLEN-1:XLEN-16]) :
        ((&high_terms_base[XLEN-8:XLEN-16]) && (select_pmlen7 ?
        (&high_terms_pmlen7[XLEN-1:XLEN-7]) : (&high_terms_base[XLEN-1:XLEN-7])));
    assign high_zero = high_zero_low && high_zero_rest;

    assign complete_region = !MEM_RESPONSE_ERRORS || i_cmo ||
        (!i_effective_addr[CompleteBits] && low_complete && high_zero);
  end else begin : gen_complete_full
    assign complete_region = !MEM_RESPONSE_ERRORS || i_cmo ||
        (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(i_effective_addr)) ||
        ((i_effective_addr >= XLEN'(CACHED_BASE)) &&
         (i_effective_addr < XLEN'(CACHED_BASE) + XLEN'(CACHED_SIZE_BYTES)));
  end
  assign o_complete = i_issue_without_pma && complete_region && o_pma_ok;

endmodule
`endif
