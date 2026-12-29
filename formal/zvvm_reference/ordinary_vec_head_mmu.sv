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

/*
  Head-executed legality, span calculation, and DMMU translation for vector
  loads and stores: unit-stride, whole-register and mask forms as one span in
  cached DDR, and head-executed runs for other forms. Aligned contiguous
  fault-only-first loads and stride-8 word loads group cached elements within
  one sector; other runs execute one element or segment at a time. With
  STRIDE_SPAN = 1 an unmasked stride-8 load of aligned words that starts at
  vstart 0 and lies inside one page is one span as well.

  A VLOAD or VSTORE dispatches with RS_NONE and waits for the ROB head. Once at
  the head with older CSR work settled, this unit prepares ordinary unmasked
  unit-stride spans while older vector work drains. With STRIDE_SPAN = 1 it
  prepares unmasked strided word loads too; one that turns out not to be a
  span waits for the backend before its run. Other forms wait for the
  backend before preparation. A prepared span that translates to cached DDR
  without a fault may also arm, complete and retire while older vector work
  still executes, once vec_unit reports that its retirement handoff has a
  place and that no older arithmetic waits to issue, or with EARLY_LOAD that
  all of it is queued (i_span_admit); vec_unit then orders its memory work
  behind that older work. Faults, fallbacks to an element run and every other
  form wait for the backend to drain.
  The last legal ordinary load and store retain their element width and
  register-group size. The operation, encoding modifiers and vtype must match
  and the current vector group must be aligned. A matching head requests its
  current base in the first wait cycle and registers both endpoints on the
  next edge. A newly decoded Bare span can use that address path after its
  extra head check when the store drain and admission credit are ready.
  A Bare span with registered endpoints checks PMA with the page split.
  Other page checks and fallbacks keep their service sequence. The tag check
  is registered against the candidate before acceptance. Configuration is
  sampled again, and translation and epoch checks run anew on every strip.

  Publication stays in instruction order:

    1. Reads architectural vl, vtype, vstart, integer base rs1 (via the extra
       integer RF read port; a strided form's stride rs2 follows on the same
       port), and v0 only for a masked ordinary form. Head mask/index and
       uncached-store reads wait for the shared VRF grant through capture.
    2. Checks register-group legality from architectural vtype (vill except on
       whole-register forms, EMUL in [1/8, 8], register-group alignment, a
       masked form's data group containing v0, a masked indexed form's index
       group containing v0, and an indexed store's data overlapping its index
       group at a different EEW: the last two read one register at two widths).
    3. Computes the active element mask [vstart, evl) & v0.t. Ordinary
       unmasked zero-vstart spans take bounds directly from vl; other forms
       reduce the lowest and highest indices across shallow 16-bit stages.
       Zero-active-element instructions perform no translation or memory check,
       record an empty VMT range, complete on CDB slot 6, and free their VMT
       entry on retirement.
    4. Translates up to two 4 KiB pages on the DMMU page-walker port and checks
       PMA, Svpbmt, and alignment rules matching scalar non-atomic loads and
       stores. Page-0 faults trap with zero memory accesses and
       vstart = first_p0_elem. Page-1 faults with no Page-0-only elements
       (including when first_p0_elem straddles the page boundary) also trap with
       zero memory accesses. When Page 0 is cached DDR with Page-0-only
       elements before a faulting Page 1, those Page-0-only elements execute
       on vec_vmu first (after committed scalar stores drain and under the
       interrupt shield), and the Page-1 fault then reports
       vstart = first_p1_elem. If either touched page of a span form maps to an
       uncached region (low BRAM, a device window, or an Svpbmt NC/IO page),
       the instruction transitions to the element-by-element head run.
    5. When all touched pages of a span form map to cached DDR, waits for
       committed scalar stores to drain, raises the head interrupt shield,
       writes the physical VMT segments, completes on CDB slot 6, and upon
       registered retirement hands the translated command to vec_unit for
       vec_vmu execution.

  Strided, indexed, segment, fault-only-first, and uncached span forms run
  their active elements in ascending element order at the head. For each
  element the unit forms the address, translates the one or two pages of the
  element's (or segment's) bytes through the same four-entry translation
  table as spans and preceding instructions, checks natural alignment on any uncached page
  (raising address-misaligned on low BRAM or device pages, or access fault on
  misaligned Svpbmt DDR alias pages, matching scalar rules), and executes each
  field either through vec_vmu (on a cached DDR page) or as a single exact-width
  beat on the uncached port (on an uncached page), waiting for completion
  before the next field or element. Ordered and unordered indexed forms both
  run in element order. Translation, PMA and alignment faults precede all
  fields of a segment. A cached or uncached response error stops at the
  failing field, retaining completed fields and suppressing that field's
  load writeback. It raises a load/store access fault with vstart = i, or
  trims vl to i for fault-only-first loads at i > 0. Each active element (or
  whole segment) raises the interrupt shield before launch (settling for a
  full cycle before any uncached beat) and drops it on completion so an armed
  interrupt or debug halt stops the run at an element boundary with vstart
  naming the next element (or next segment). Restarting a faulted segment
  can repeat accesses to earlier fields.
  The VMT range is never written for element-run instructions, so younger
  scalar loads and stores wait for the whole instruction; the VMT entry is
  freed when the instruction retires.

  For an aligned, non-segmented FF load or stride-8 word load, a successful
  cached page verdict admits the remaining elements of that 32-byte sector
  together. Each group starts at an active element and ends at the sector
  boundary or the last active element, preserving masks and prestart bytes.
  The next sector waits for all writes from this one, so a denied next page
  cannot publish data above a trimmed vl. A failed sector writes no bytes:
  its first active element supplies the precise access fault, or the FF trim
  when that absolute index is above zero. Interrupts yield between completed
  groups with vstart naming the next element. Cancellation drains an issued
  sector without further writes and drops any unpublished sector. Device,
  NC and IO accesses, segments and other strides keep their element rules.

  With STRIDE_SPAN = 1 a strided load skips the run when it is an unmasked,
  non-segment load of 4-byte words, vstart is 0, rs1 is word aligned, rs2
  holds 8 and all its bytes share one page. HM_DECODE registers the span
  bounds, HM_STRIDE_CAP every condition but the stride, and HM_SPAN0 compares
  the stride. The load then follows the span steps above: one page check, a
  VMT range from its first to its last byte, and memory accesses after
  retirement, or the element run when the page is uncached. A response error
  after retirement raises the hart's fatal error, as it does for every span.

  Element addresses take the Ssnpm pointer-masking transform of the data mode
  sampled with the translation state (riscv_pkg::pm_tval, sign extension under
  Sv39 and zero extension under Bare) before translation, and a fault's xtval
  is the transformed address. A load whose head-executed part (Case C or an
  element of a run) writes the VRF reports it on o_vmem_vs_dirty, so
  mstatus.VS becomes Dirty even when the following fault does not trap (Debug
  Mode).
*/
module ordinary_vec_head_mmu #(
    parameter int unsigned VLEN = 256,
    parameter bit CACHED_TIER_EN = 1'b1,
    // 1 runs a stride-8 word load inside one page as a span
    parameter bit STRIDE_SPAN = 1'b0,
    localparam int unsigned XLEN = riscv_pkg::XLEN,
    localparam int unsigned VlenBytes = VLEN / 8,
    localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned VmtIdxW = $clog2(riscv_pkg::VmtDepth),
    localparam int unsigned SegW = 1 + riscv_pkg::VmtPpnBits + 14
) (
`ifdef VEC_SECTOR_PROOF
    input wire  f_sec_environment_walk_pending,
`endif
    input logic i_clk,
    input logic i_rst,

    // ROB head tracking and retirement
    input logic [   TagW-1:0] i_head_tag,
    input logic               i_rob_empty,
    input logic               i_head_safe,
    input logic               i_head_is_vmem,
    input logic [       31:0] i_head_insn,
    input logic [VmtIdxW-1:0] i_head_vmt_idx,
    input logic               i_flush_all,
    input logic               i_fatal_stop,

    // Registered commit bus (1 cycle after ROB head retirement)
    input logic            i_commit_valid,
    input logic [TagW-1:0] i_commit_tag,
    input logic            i_commit_exception,

    // Ordering & quiescence inputs
    input  logic i_vec_idle,
    // Only ordinary unmasked spans, and unmasked strided word loads with
    // STRIDE_SPAN, may prepare while older work drains.
    input  logic i_prepare_enable = 1'b0,
    // A prepared cached span may arm beside older vector work (registered)
    input  logic i_span_admit = 1'b0,
    // Credit held from the arm edge through the retired descriptor handoff.
    output logic o_desc_reserved,
    input  logic i_older_vec_store_busy = 1'b0,
    input  logic i_vcfg_commit_valid = 1'b0,
    input  logic i_vl_trim_pending = 1'b0,
    input  logic i_flush_en = 1'b0,
    input  logic i_csr_wb_pending,
    input  logic i_sq_committed_empty,
    input  logic i_int_take_armed,

    // Architectural vector CSRs
    input logic [15:0] i_vl,
    input logic [ 8:0] i_vtype,
    input logic [15:0] i_vstart,

    // Integer RF extra read port (rs1)
    output logic            o_rf_read_en,
    output logic [     4:0] o_rf_read_addr,
    input  logic [XLEN-1:0] i_rf_read_data,

    // Shared VRF read port: request ahead of read, retain grant through capture.
    output logic            o_vrf_read_req,
    input  logic            i_vrf_read_grant,
    output logic            o_vrf_read_en,
    output logic [     4:0] o_vrf_read_addr,
    input  logic [VLEN-1:0] i_vrf_read_data,

    // Registered data-translation state & walker port
    input  logic                                              i_translate,
    input  logic                                              i_eff_priv_u,
    input  logic                                              i_sum,
    input  logic                                              i_mxr,
    // Data pointer-masking mode (Ssnpm), registered in csr_file
    input  riscv_pkg::pm_mode_t                               i_pm_mode,
    input  logic                                              i_tlb_invalidate,
    output logic                                              o_walk_req_valid,
    input  logic                                              i_walk_req_ready,
    output logic                 [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    input  logic                                              i_walk_resp_valid,
    input  riscv_pkg::ptw_resp_t                              i_walk_resp,

    // VMT range write & zero-element completion
    output logic               o_vmt_range_valid,
    output logic [VmtIdxW-1:0] o_vmt_range_idx,
    output logic [   SegW-1:0] o_vmt_range_seg0,
    output logic [   SegW-1:0] o_vmt_range_seg1,
    output logic               o_zero_vmt_done_valid,
    output logic [VmtIdxW-1:0] o_zero_vmt_done_idx,

    // Arbitrated CDB slot-6 completion
    input  logic                               i_grant,
    output riscv_pkg::fu_complete_t            o_vhead_complete,
    output logic                               o_cdb_done,
    output logic                    [TagW-1:0] o_cdb_done_tag,

    // Trap & CSR sideband
    output logic        o_pmu_active,
    output logic        o_pmu_wait,
    output logic        o_pmu_run,
    output logic        o_vmem_head_shield,
    output logic        o_vmem_head_fault,
    output logic        o_vmem_fault_vstart_valid,
    output logic [15:0] o_vmem_fault_vstart,
    output logic        o_retire_vload,
    output logic        o_retire_vstore,
    // A head-executed load part wrote the VRF (registered pulse)
    output logic        o_vmem_vs_dirty,
    // A fault-only-first load retires with vl trimmed to o_vl_trim
    output logic        o_vl_trim_valid,
    output logic [15:0] o_vl_trim,

    // Command launch to vec_unit / vec_vmu (retired, Case-C partial Page-0, or
    // one element, segment field or sector group of a run)
    output logic                             o_desc_valid,
    output logic [riscv_pkg::VmtPpnBits-1:0] o_desc_ppn0,
    output logic [riscv_pkg::VmtPpnBits-1:0] o_desc_ppn1,
    output logic [                     11:0] o_desc_page_offset,
    output logic [                     15:0] o_desc_first_elem,
    output logic [                     15:0] o_desc_last_elem,
    output logic [                      1:0] o_desc_eew_log2,
    // A checked run covers a single element/field or a group of loads
    // within a sector. A group can gather stride-8 words, and so can a
    // retired span with STRIDE_SPAN.
    output logic                             o_desc_run_element,
    output logic                             o_desc_run_sector,
    output logic                             o_desc_stride2,
    output logic [                 VLEN-1:0] o_desc_active_mask,
    output logic                             o_desc_is_store,
    output logic [                      4:0] o_desc_vd_vs3,
    output logic [              VmtIdxW-1:0] o_desc_vmt_idx,
    output logic                             o_desc_free_vmt_on_done,
    output logic [                 SegW-1:0] o_desc_seg0,
    output logic [                 SegW-1:0] o_desc_seg1,

    // Case-C partial Page-0 and run element completion from vec_vmu
    input logic i_vmu_done,
    input logic i_vmu_fatal,
    input logic i_vmu_run_error = 1'b0,
    input logic i_vmu_run_error_upper = 1'b0,

    // Head-executed uncached element load/store port (single in-flight beat)
    input  logic                                               i_unc_port_ready = 1'b1,
    output logic                                               o_unc_bus_hold,
    output logic                                               o_unc_req_valid,
    output logic                                               o_unc_req_write,
    output logic                 [riscv_pkg::PhysAddrBits-1:0] o_unc_req_addr,
    output riscv_pkg::mem_size_e                               o_unc_req_size,
    // The beat's page is mapped NC or IO: it carries Device attributes.
    output logic                                               o_unc_req_pbmt,
    output logic                 [ riscv_pkg::MemDataBits-1:0] o_unc_req_wdata,
    output logic                 [ riscv_pkg::MemStrbBits-1:0] o_unc_req_wstrb,
    input  logic                                               i_unc_resp_valid = 1'b0,
    input  logic                 [ riscv_pkg::MemDataBits-1:0] i_unc_resp_data = '0,
    input  logic                                               i_unc_resp_error = 1'b0,

    // VRF writeback port for uncached head-executed loads
    output logic                 o_vrf_write_en,
    output logic [          4:0] o_vrf_write_addr,
    output logic [     VLEN-1:0] o_vrf_write_data,
    output logic [VlenBytes-1:0] o_vrf_write_be
);

  initial begin
    if (VLEN != 128 && VLEN != 256 && VLEN != 512)
      $fatal(1, "vec_head_mmu: VLEN must be 128, 256 or 512");
  end

  localparam int unsigned NumGroups16 = VLEN / 16;
  localparam int unsigned ElemBits = 10;  // Covers 0..511 across VLEN <= 512

  typedef enum logic [5:0] {
    HM_IDLE,
    HM_WAIT,
    HM_DECODE,
    HM_SPAN0,
    HM_SPAN1,
    HM_SPAN1_ADD,
    HM_SPAN2,
    HM_P1_SPAN0,
    HM_P1_SPAN1,
    HM_P1_SPAN1_ADD,
    HM_P1_SPAN1_TVAL,
    HM_CHECK_P0,
    HM_WALK_REQ_P0,
    HM_WALK_WAIT_P0,
    HM_CHECK_P1,
    HM_WALK_REQ_P1,
    HM_WALK_WAIT_P1,
    HM_PARTIAL_ARM,
    HM_PARTIAL_SETTLE,
    HM_PARTIAL_RUN,
    HM_FAULT_ARM,
    HM_FAULT_SETTLE,
    HM_CDB_FAULT,
    HM_WAIT_TRAP,
    HM_COMMIT_ARM,
    HM_COMMIT_SETTLE,
    HM_CDB_OK,
    HM_WAIT_RETIRE,
    HM_FATAL,
    // Strided and indexed forms: the stride read, then the element run
    HM_STRIDE_RD,
    HM_STRIDE_CAP,
    HM_RUN_SEEK,
    HM_RUN_ADDR,
    HM_RUN_SPLIT,
    HM_RUN_ARM,
    HM_RUN_SETTLE,
    HM_RUN_LAUNCH,
    HM_RUN_WAIT,
    // An indexed element's index: the VRF read, capture, then address add
    HM_RUN_IDX,
    HM_RUN_IDX_CAP,
    HM_RUN_IDX_ADD,
    // A fault-only-first load that stops before a faulting element > 0
    HM_RUN_TRIM,
    HM_RUN_TRIM_SETTLE,
    // Head-executed uncached element path (single beat per field)
    HM_RUN_UNC_RD,
    HM_RUN_UNC_PRE,
    HM_RUN_UNC_WAIT,
    HM_RUN_UNC_WB,
    // Registered PMA evaluation of non-cached Sv39 leaves
    HM_WALK_EVAL_P0,
    HM_WALK_EVAL_P1,
    HM_PREPARED
  } hm_state_e;

  hm_state_e state_q, prepared_resume_q, service_state;
  logic preparing_q, prepare_eligible, prepare_unit, prepare_stride;
  logic prepare_cancel, prepare_context_changed, prepare_terminal;
  logic walk_safe_q;
  logic [1:0] prepare_epoch_q, walk_epoch_q;
  logic walk_owner_pending_q, walk_owner_usable_q;
  logic [riscv_pkg::Sv39VpnBits-1:0] walk_owner_vpn_q;
  logic walk_owner_response, walk_accept;
  logic wait_q;
  logic [TagW-1:0] tag_q;
  logic [31:0] insn_q;
  logic [VmtIdxW-1:0] vmt_idx_q;

  // Sampled CSR & translation state
  logic [15:0] vl_q, vstart_q;
  logic [8:0] vtype_q;
  logic translate_q, eff_priv_u_q, sum_q, mxr_q;
  riscv_pkg::pm_mode_t pm_mode_q;
  logic [XLEN-1:0] rs1_q;

  // Element run (strided and indexed forms): the current element, its
  // untransformed address, the stride, and whether at least one element has
  // started in this attempt; for an indexed form, the index group and
  // the index EEW
  logic run_q, run_started_q, idx_q;
  logic [4:0] vs2_q;
  logic [1:0] ieew_log2_q;
  // Segment forms: fields minus one, the field in progress, log2 of the
  // registers per field, and the segment's last byte offset (EEW - 1 when
  // nf = 0)
  logic [2:0] nf_q, field_q;
  logic [ 4:0] field_vd_q;
  logic [12:0] field_off_q;
  // Fault-only-first: the form, whether the run stopped at a fault, and the
  // element it stopped at (the new vl)
  logic ff_q, trim_q;
  logic [15:0] trim_vl_q;
  logic [1:0] emul_regs_log2_q;
  logic [XLEN-1:0] seg_last_q;
  logic [15:0] run_elem_q;
  logic [XLEN-1:0] run_addr_q, stride_q;
  logic run_sector_q, run_stride2_q;
  logic sector_candidate_q;
  logic [15:0] sector_last_q, run_last_q;
  logic [XLEN-1:0] sector_next_addr_q, run_next_addr_q;
  logic [ 5:0] sector_count;
  logic [15:0] sector_limit;
  logic sector_stride2, sector_candidate;
  logic [VLEN-1:0] idx_vrf_q;
  logic idx_vrf_cap_q;
  logic vs_dirty_q;

  // Decoded instruction attributes & active mask
  logic is_store_q, is_whole_q, is_mask_q, vm_q;
  logic [4:0] vd_vs3_q;
  logic [1:0] eew_log2_q;
  logic [15:0] evl_q;
  logic [VLEN-1:0] active_mask_q;
  logic zero_active_q;

  // Priority-encoder intermediate per-16b group registers
  logic [NumGroups16-1:0] grp_lo_any_q, grp_hi_any_q;
  logic [NumGroups16-1:0][3:0] grp_lo_idx_q, grp_hi_idx_q;
  logic [VLEN-1:0] p1_mask_q, p0_only_mask_q;

  // Span & page split registers
  logic [15:0] first_p0_elem_q, last_active_elem_q;
  logic [15:0] first_p1_elem_q, last_p0_only_elem_q;
  logic has_p1_q, has_p0_only_elems_q;
  logic [XLEN-1:0] va_first_q, va_last_end_q, va_first_p1_q, va_last_p0_only_end_q;
  logic [XLEN-1:0] p1_tval_q;

  typedef enum logic [1:0] {
    WE_PAGE_FAULT,
    WE_ACCESS_FAULT,
    WE_PBMT_NON_PMA,
    WE_PMA_CHECK
  } walk_eval_kind_e;

  // Walk & verdict registers
  logic [riscv_pkg::Sv39VpnBits-1:0] walk_vpn_q;
  logic walk_reissue_q, xlate_stale_q;
  walk_eval_kind_e walk_eval_kind_q;
  logic [riscv_pkg::VmtPpnBits-1:0] ppn0_q, ppn1_q;
  logic p0_cached_q, p1_cached_q;
  // An uncached page's leaf is NC or IO. Meaningful with pN_cached_q clear.
  logic p0_pbmt_q, p1_pbmt_q;
  riscv_pkg::vmt_seg_t seg0_q, seg1_q;

  // Registered single-beat uncached request and read response capture
  logic unc_bus_hold_q;
  logic unc_req_q;
  logic unc_is_store_q;
  logic [riscv_pkg::PhysAddrBits-1:0] unc_addr_q;
  logic unc_pbmt_q;
  riscv_pkg::mem_size_e unc_size_q;
  logic [riscv_pkg::MemDataBits-1:0] unc_wdata_q;
  logic [riscv_pkg::MemStrbBits-1:0] unc_wstrb_q;
  logic [riscv_pkg::MemDataBits-1:0] unc_rdata_q;

  // Fault & shield registers
  riscv_pkg::exc_cause_t fault_cause_q;
  logic [XLEN-1:0] fault_tval_q;
  logic fault_vstart_en_q;
  logic [15:0] fault_vstart_q;
  logic shield_q;
  logic fault_pending_q;
  logic zero_vmt_done_valid_q;
  logic [VmtIdxW-1:0] zero_vmt_done_idx_q;

  // --------------------------------------------------------------------------
  // Instruction field extraction & HM_DECODE legality/mask calculation
  // --------------------------------------------------------------------------
  logic dec_is_store, dec_vm, dec_is_whole, dec_is_mask, dec_strided, dec_indexed;
  logic dec_seg, dec_unit_seg, dec_ff;
  logic dec_needs_mask, vrf_read_d1_q;
  logic [4:0] dec_vd_vs3, dec_rs1, dec_umop;
  logic [2:0] dec_width, dec_nf;
  // The width field's EEW (an indexed form's index EEW) and the data EEW
  logic [1:0] dec_weew_log2, dec_eew_log2, dec_mop;

  assign dec_is_store = insn_q[5];
  assign dec_vd_vs3   = insn_q[11:7];
  assign dec_width    = insn_q[14:12];
  assign dec_rs1      = insn_q[19:15];
  // lumop/sumop for unit-stride addressing, rs2 (the stride) for strided,
  // vs2 (the index group) for indexed
  assign dec_umop     = insn_q[24:20];
  assign dec_vm       = insn_q[25];
  assign dec_mop      = insn_q[27:26];
  assign dec_nf       = insn_q[31:29];
  assign dec_strided  = (dec_mop == 2'b10);
  assign dec_indexed  = dec_mop[0];
  // A segment form: nf > 0 on any addressing but whole-register (nf counts
  // registers there); mask forms have nf = 0.
  assign dec_seg      = (dec_nf != 3'd0) && !dec_is_whole;
  // Fault-only-first (lumop 10000) runs as a unit-stride segment form,
  // with one field when nf = 0.
  assign dec_ff       = (dec_mop == 2'b00) && (dec_umop == 5'b10000);
  assign dec_unit_seg = (dec_seg || dec_ff) && (dec_mop == 2'b00);
  assign dec_is_whole = (dec_mop == 2'b00) && (dec_umop == 5'b01000);
  assign dec_is_mask  = (dec_mop == 2'b00) && (dec_umop == 5'b01011);

  function automatic logic [1:0] memory_width_log2(input logic [2:0] width);
    case (width)
      3'b000:  memory_width_log2 = 2'd0;
      3'b101:  memory_width_log2 = 2'd1;
      3'b110:  memory_width_log2 = 2'd2;
      default: memory_width_log2 = 2'd3;
    endcase
  endfunction
  assign dec_weew_log2 = dec_is_mask ? 2'd0 : memory_width_log2(dec_width);

  logic dec_vill;
  logic [2:0] dec_vsew, dec_vlmul;
  logic signed [4:0] dec_lmul_log2, dec_emul_log2;
  logic [4:0] dec_align_mask, dec_lmul_align_mask;
  // Indexed loads: the destination group (EEW SEW, EMUL LMUL) against the
  // index group (index EEW and EMUL), as register ranges
  logic [5:0] dec_d_hi, dec_i_hi;
  logic dec_idx_overlap, dec_idx_overlap_ok;
  // Segment forms: the data EMUL, registers per field (log2), the fields'
  // total registers and last register, and an indexed segment load's
  // overlap with the index group (always reserved)
  logic signed [4:0] dec_data_emul_log2;
  logic [1:0] dec_emul_regs_log2;
  logic [6:0] dec_seg_regs, dec_seg_hi, dec_seg_bytes;
  logic dec_seg_bad, dec_seg_idx_overlap;
  logic dec_illegal;
  logic [15:0] dec_evl;
  logic dec_ordinary_span;
  logic [15:0] dec_span_last;
  assign dec_ordinary_span = dec_vm && (dec_mop == 2'b00) &&
      (dec_nf == 3'd0) && (dec_umop == 5'd0) && (vstart_q == 16'd0);
  // Ordinary spans are unmasked, non-segmented and unit stride. Only the
  // configuration, EMUL and group alignment can reject one. Keep indexed
  // overlap and segment bounds out of the descriptor write enable.
  wire dec_group_illegal = dec_vill || dec_vsew[2] || (dec_vlmul == 3'b100) ||
      (dec_emul_log2 < -5'sd3) || (dec_emul_log2 > 5'sd3) ||
      ((dec_vd_vs3 & dec_align_mask) != 5'd0);
  wire dec_legal_span = dec_ordinary_span && !dec_group_illegal;
  // Match the bounded active mask even for an out-of-range CSR input.
  assign dec_span_last = ((vl_q < 16'(VLEN)) ? vl_q : 16'(VLEN)) - 16'd1;
  logic [VLEN-1:0] dec_active_mask;

  // Keep the last checked ordinary load and store descriptors separately so
  // alternating strips reuse both. Each instruction still samples its base
  // and CSRs, checks both page rights and owns a fresh walk epoch.
  logic [1:0] decode_valid_q;
  logic [31:0] decode_insn_q[2];
  logic [8:0] decode_vtype_q[2];
  logic [3:0] decode_desc_q[2];
  logic cached_head, cached_decode_q, use_cached_decode;
  logic checked_span_q;
  logic [3:0] cached_desc;
  logic [1:0] span_eew_q;
  logic capture_span;
  // span_step is log2 of the distance between elements in the bounds that
  // HM_DECODE registers. stride_span_take turns the strided load in HM_SPAN0
  // into a span, and stride_span marks that load until the next decode.
  logic [1:0] span_step;
  logic stride_span, stride_span_take;
  // With credit available, a newly decoded Bare span can register its
  // endpoints on the operand edge. The page check still validates the range
  // and takes fresh credit before reserving the descriptor.
  assign capture_span = use_cached_decode || (preparing_q && !translate_q &&
      dec_legal_span && i_sq_committed_empty && (i_vec_idle || i_span_admit));

  // Base and data register numbers are operands. The data group must be
  // aligned for the retained EMUL, and every other encoding bit must match.
  function automatic logic same_ordinary_decode(input logic [31:0] insn, input logic [31:0] saved,
                                                input logic [1:0] group_log2);
    logic [2:0] align_mask;
    align_mask = {group_log2 == 2'd3, group_log2 >= 2'd2, group_log2 != 0};
    same_ordinary_decode = {insn[31:20], insn[14:12], insn[6:0]} ==
        {saved[31:20], saved[14:12], saved[6:0]} && (insn[9:7] & align_mask) == 0;
  endfunction
  // Recheck the sampled configuration after the operand-read cycle. A CSR
  // change may discard preparation; it can never select an obsolete decode.
  assign use_cached_decode = cached_decode_q && decode_valid_q[insn_q[5]] && same_ordinary_decode(
      insn_q, decode_insn_q[insn_q[5]], cached_desc[1:0]
  ) && (decode_vtype_q[insn_q[5]] == vtype_q) && dec_ordinary_span;
  assign cached_desc = decode_desc_q[insn_q[5]];
  always_ff @(posedge i_clk) begin
    if (i_rst) decode_valid_q <= '0;
    else if ((state_q == HM_DECODE) && dec_legal_span) begin
      decode_valid_q[insn_q[5]] <= 1'b1;
      decode_insn_q[insn_q[5]]  <= insn_q;
      decode_vtype_q[insn_q[5]] <= vtype_q;
      decode_desc_q[insn_q[5]]  <= {dec_eew_log2, dec_emul_regs_log2};
    end
  end

  assign dec_vill  = vtype_q[8];
  assign dec_vsew  = vtype_q[5:3];
  assign dec_vlmul = vtype_q[2:0];

  always_comb begin
    unique case (dec_vlmul)
      3'b000:  dec_lmul_log2 = 5'sd0;
      3'b001:  dec_lmul_log2 = 5'sd1;
      3'b010:  dec_lmul_log2 = 5'sd2;
      3'b011:  dec_lmul_log2 = 5'sd3;
      3'b101:  dec_lmul_log2 = -5'sd3;
      3'b110:  dec_lmul_log2 = -5'sd2;
      default: dec_lmul_log2 = -5'sd1;
    endcase
    // Data EEW: SEW for an indexed form, else the width field's. EMUL from
    // the width field's EEW: the data EMUL, or an indexed form's index EMUL.
    dec_eew_log2 = dec_indexed ? dec_vsew[1:0] : dec_weew_log2;
    dec_emul_log2 = dec_lmul_log2 + $signed({3'b000, dec_weew_log2}) -
        $signed({3'b000, dec_vsew[1:0]});
    unique case (dec_emul_log2)
      5'sd1:   dec_align_mask = 5'b00001;
      5'sd2:   dec_align_mask = 5'b00011;
      5'sd3:   dec_align_mask = 5'b00111;
      default: dec_align_mask = 5'b00000;
    endcase
    unique case (dec_lmul_log2)
      5'sd1:   dec_lmul_align_mask = 5'b00001;
      5'sd2:   dec_lmul_align_mask = 5'b00011;
      5'sd3:   dec_lmul_align_mask = 5'b00111;
      default: dec_lmul_align_mask = 5'b00000;
    endcase
    // A destination group may overlap the index group only with equal EEWs,
    // at the index group's lowest register when the destination EEW is
    // smaller, or at the destination group's highest register when it is
    // larger and the index EMUL is at least 1.
    dec_d_hi = {1'b0, dec_vd_vs3} + {1'b0, dec_lmul_align_mask};
    dec_i_hi = {1'b0, dec_umop} + {1'b0, dec_align_mask};
    dec_idx_overlap = ({1'b0, dec_vd_vs3} <= dec_i_hi) && ({1'b0, dec_umop} <= dec_d_hi);
    dec_data_emul_log2 = dec_indexed ? dec_lmul_log2 : dec_emul_log2;
    dec_emul_regs_log2 = (dec_data_emul_log2 > 5'sd0) ? dec_data_emul_log2[1:0] : 2'd0;
    dec_seg_regs = 7'({1'b0, dec_nf} + 4'd1) << dec_emul_regs_log2;
    // A segment's bytes: NF * EEW (EEW when nf = 0), at most 64.
    dec_seg_bytes = 7'({1'b0, dec_seg ? dec_nf : 3'd0} + 4'd1) << dec_eew_log2;
    dec_seg_hi = {2'b00, dec_vd_vs3} + dec_seg_regs - 7'd1;
    dec_seg_bad = dec_seg && ((dec_seg_regs > 7'd8) || (dec_seg_hi > 7'd31));
    dec_seg_idx_overlap = ({2'b00, dec_vd_vs3} <= {1'b0, dec_i_hi}) &&
                          ({2'b00, dec_umop} <= dec_seg_hi);
    dec_idx_overlap_ok = (dec_weew_log2 == dec_vsew[1:0]) ||
        ((dec_vsew[1:0] < dec_weew_log2) && (dec_vd_vs3 == dec_umop)) ||
        ((dec_vsew[1:0] > dec_weew_log2) && (dec_emul_log2 >= 5'sd0) && (dec_i_hi == dec_d_hi));
  end

  always_comb begin
    if (dec_is_whole) begin
      dec_illegal = ((dec_vd_vs3 & {2'b00, dec_nf}) != 5'd0);
      dec_evl     = (({12'd0, dec_nf} + 16'd1) * 16'(VlenBytes)) >> dec_eew_log2;
    end else if (dec_is_mask) begin
      dec_illegal = dec_vill || dec_vsew[2] || (dec_vlmul == 3'b100);
      dec_evl     = (vl_q + 16'd7) >> 3;
    end else if (dec_indexed) begin
      dec_illegal = dec_vill || dec_vsew[2] || (dec_vlmul == 3'b100) ||
                    (dec_emul_log2 < -5'sd3) || (dec_emul_log2 > 5'sd3) ||
                    ((dec_vd_vs3 & dec_lmul_align_mask) != 5'd0) ||
                    ((dec_umop & dec_align_mask) != 5'd0) ||
                    (!dec_vm && (dec_vd_vs3 == 5'd0)) || (!dec_vm && (dec_umop == 5'd0)) ||
                    dec_seg_bad ||
                    (!dec_is_store && (dec_seg ? dec_seg_idx_overlap :
                                                 (dec_idx_overlap && !dec_idx_overlap_ok))) ||
                    (dec_is_store && (dec_weew_log2 != dec_vsew[1:0]) &&
                     (dec_seg ? dec_seg_idx_overlap : dec_idx_overlap));
      dec_evl = vl_q;
    end else begin
      dec_illegal = dec_group_illegal || (!dec_vm && (dec_vd_vs3 == 5'd0)) || dec_seg_bad;
      dec_evl = vl_q;
    end

    for (int i = 0; i < VLEN; i++) begin
      dec_active_mask[i] = (16'(i) >= vstart_q) && (16'(i) < dec_evl) &&
                           ((dec_vm || dec_is_whole || dec_is_mask) ? 1'b1 : i_vrf_read_data[i]);
    end
  end

  // --------------------------------------------------------------------------
  // Two-stage 16-bit group priority encoders (shared by HM_SPAN0/1 and HM_P1_SPAN0/1)
  // --------------------------------------------------------------------------
  logic span_use_p1_masks;
  logic [VLEN-1:0] enc_lo_src, enc_hi_src;
  logic [NumGroups16-1:0] grp_lo_any_d, grp_hi_any_d;
  logic [NumGroups16-1:0][3:0] grp_lo_idx_d, grp_hi_idx_d;
  logic red_lo_any, red_hi_any;
  logic [ElemBits-1:0] red_lo_elem, red_hi_elem;

  // Registered: set on the edge into HM_P1_SPAN0, so no state decode
  // reaches the encoders' VLEN-wide source muxes.
  logic span_p1_q;
  assign span_use_p1_masks = span_p1_q;
  assign enc_lo_src        = span_use_p1_masks ? p1_mask_q : active_mask_q;
  assign enc_hi_src        = span_use_p1_masks ? p0_only_mask_q : active_mask_q;

  always_comb begin
    for (int g = 0; g < NumGroups16; g++) begin
      logic [15:0] gl, gh;
      logic found_l;
      gl = enc_lo_src[16*g+:16];
      gh = enc_hi_src[16*g+:16];
      grp_lo_any_d[g] = |gl;
      grp_hi_any_d[g] = |gh;
      grp_lo_idx_d[g] = '0;
      grp_hi_idx_d[g] = '0;
      found_l = 1'b0;
      for (int k = 0; k < 16; k++) begin
        if (!found_l && gl[k]) begin
          grp_lo_idx_d[g] = 4'(k);
          found_l = 1'b1;
        end
        if (gh[k]) begin
          grp_hi_idx_d[g] = 4'(k);
        end
      end
    end

    red_lo_any  = 1'b0;
    red_hi_any  = 1'b0;
    red_lo_elem = '0;
    red_hi_elem = '0;
    for (int g = 0; g < NumGroups16; g++) begin
      if (!red_lo_any && grp_lo_any_q[g]) begin
        red_lo_any  = 1'b1;
        red_lo_elem = (ElemBits'(g) << 4) | ElemBits'(grp_lo_idx_q[g]);
      end
      if (grp_hi_any_q[g]) begin
        red_hi_any  = 1'b1;
        red_hi_elem = (ElemBits'(g) << 4) | ElemBits'(grp_hi_idx_q[g]);
      end
    end
  end

  // Span addresses & Page-1 candidate calculation (from registered element indices)
  logic [XLEN-1:0] eew_last_byte_mask;
  logic [XLEN-1:0] span_va_first, span_va_last_end;
  logic span_has_p1;
  logic [12:0] bytes_rem_p0;
  logic [15:0] cand_p1, cand_p1_q;
  logic [VLEN-1:0] p1_mask_d, p0_only_mask_d;
  logic [XLEN-1:0] va_first_p1_d, va_last_p0_only_end_d;

  assign eew_last_byte_mask = {
    61'd0, (eew_log2_q == 2'd3), (eew_log2_q >= 2'd2), (eew_log2_q >= 2'd1)
  };
  assign span_va_first = rs1_q + (64'(first_p0_elem_q) << eew_log2_q);
  assign span_va_last_end = rs1_q + ((64'(last_active_elem_q) << eew_log2_q) | eew_last_byte_mask);
  // The candidate supplies the width before the scalar operand arrives. An
  // ordinary span can register the base and last byte on its decode edge.
  // Page splitting and PMA then use the registered address pair.
  logic [XLEN-1:0] operand_base, operand_last_end, operand_byte_mask;
  logic [12:0] operand_page_bytes;
  assign operand_base = (dec_rs1 == 5'd0) ? '0 : i_rf_read_data;
  assign operand_byte_mask = {
    61'd0, (span_eew_q == 2'd3), (span_eew_q >= 2'd2), (span_eew_q >= 2'd1)
  };
  assign operand_last_end = operand_base + ((64'(dec_span_last) << span_step) | operand_byte_mask);
  assign operand_page_bytes = 13'd4096 - {1'b0, operand_base[11:0]};
  assign span_has_p1 = (va_first_q[XLEN-1:12] != va_last_end_q[XLEN-1:12]);
  // The first element on page 1, taken in HM_SPAN1_ADD from the
  // untransformed first address: pointer masking changes no bit below 12.
  assign bytes_rem_p0 = 13'd4096 - {1'b0, span_va_first[11:0]};
  assign cand_p1 = cand_p1_q;

  always_comb begin
    for (int i = 0; i < VLEN; i++) begin
      p1_mask_d[i]      = active_mask_q[i] && (16'(i) >= cand_p1);
      p0_only_mask_d[i] = active_mask_q[i] && (16'(i) < cand_p1);
    end
  end

  assign va_first_p1_d = rs1_q + (64'(first_p1_elem_q) << eew_log2_q);
  assign va_last_p0_only_end_d = rs1_q +
      ((64'(last_p0_only_elem_q) << eew_log2_q) | eew_last_byte_mask);

  // A run element's first and last byte addresses after pointer masking.
  // The transform keeps bits [11:0], so page offsets and the page split are
  // those of the effective address.
  localparam int unsigned ElemIdxW = $clog2(VLEN);
  logic [XLEN-1:0] run_va_d, run_va_last_d;
  assign run_va_d = riscv_pkg::pm_tval(run_addr_q, pm_mode_q, translate_q);
  assign run_va_last_d = riscv_pkg::pm_tval(run_addr_q + seg_last_q, pm_mode_q, translate_q);

  // Form only naturally aligned loads wholly inside the current sector.
  // The page verdict is still taken for the first active element before
  // HM_RUN_ARM selects this candidate. Masked bytes retain their VRF values.
  assign sector_stride2 = (insn_q[27:26] == 2'b10) && (eew_log2_q == 2'd2) && (stride_q == 64'd8);
  assign sector_candidate = !is_store_q && !idx_q && (nf_q == 3'd0) &&
      (ff_q || sector_stride2) && ((run_addr_q & eew_last_byte_mask) == 64'd0);
  assign sector_limit = run_elem_q + (sector_stride2 ?
      ({11'd0, ~run_addr_q[4:0]} >> 3) :
      ({11'd0, ~run_addr_q[4:0]} >> eew_log2_q));
  assign sector_count = 6'(sector_last_q - run_elem_q) + 6'd1;

  // Field f of a segment: its page offset from the segment's first byte, and
  // whether it starts on the segment's second page.
  logic [12:0] field_off, next_field_off;
  logic next_field_is_cached;
  assign field_off = field_off_q;
  assign next_field_off = field_off_q + (13'd1 << eew_log2_q);
  assign next_field_is_cached = (has_p1_q && next_field_off[12]) ? p1_cached_q : p0_cached_q;

  // An indexed element's index: byte offset i * EEW_index into the index
  // group, the register it lies in, its 64-bit word (an index never crosses
  // one), and the zero-extended value from the captured register.
  localparam int unsigned Log2VlenBytes = $clog2(VlenBytes);
  logic [ 2:0] idx_group_q;
  logic [15:0] idx_byte;
  logic [ 4:0] idx_reg;
  logic [63:0] idx_word, idx_shifted;
  logic [XLEN-1:0] idx_value;
  assign idx_byte = run_elem_q << ieew_log2_q;
  assign idx_reg  = vs2_q + {2'b00, idx_byte[Log2VlenBytes+:3]};
  always_comb begin
    idx_word = '0;
    for (int w = 0; w < VLEN / 64; w++) begin
      if (idx_byte[Log2VlenBytes-1:3] == (Log2VlenBytes - 3)'(w)) begin
        idx_word = idx_vrf_q[64*w+:64];
      end
    end
    idx_shifted = idx_word >> {idx_byte[2:0], 3'b000};
    unique case (ieew_log2_q)
      2'd0:    idx_value = {56'd0, idx_shifted[7:0]};
      2'd1:    idx_value = {48'd0, idx_shifted[15:0]};
      2'd2:    idx_value = {32'd0, idx_shifted[31:0]};
      default: idx_value = idx_shifted;
    endcase
  end

  // Data element VRF location and uncached beat payload assembly
  logic [15:0] elem_byte;
  logic [4:0] elem_vrf_reg;
  logic [Log2VlenBytes-1:0] elem_vrf_byte;
  logic [riscv_pkg::PhysAddrBits-1:0] unc_field_pa;
  logic [XLEN-1:0] field_va, field_upper_va;
  logic [12:0] field_last_off;
  logic [63:0] store_vrf_word, store_vrf_shifted, unc_store_wdata;
  logic [riscv_pkg::MemStrbBits-1:0] unc_store_wstrb;
  logic [63:0] load_mem_shifted, load_word_rep;
  logic [7:0] load_eew_be;
  logic [VLEN-1:0] unc_load_wdata;
  logic [VlenBytes-1:0] unc_load_wbe;

  assign elem_byte = run_elem_q << eew_log2_q;
  assign elem_vrf_reg = field_vd_q + {2'b00, elem_byte[Log2VlenBytes+:3]};
  assign elem_vrf_byte = elem_byte[Log2VlenBytes-1:0];
  assign unc_field_pa = {field_off[12] ? ppn1_q : ppn0_q, field_off[11:0]};
  assign field_va = va_first_q + (XLEN'(field_q) << eew_log2_q);

  // First accessed byte in the field's last sector. A split starts its
  // upper part at the sector base. Use the segment's transformed page
  // addresses so this also works across pages without another XLEN adder.
  assign field_last_off = field_off + eew_last_byte_mask[12:0];
  assign field_upper_va = {
    field_last_off[12] ? va_last_end_q[XLEN-1:12] : va_first_q[XLEN-1:12],
    field_last_off[11:5],
    (field_last_off[5] != field_off[5]) ? 5'd0 : field_off[4:0]
  };

  always_comb begin
    store_vrf_word = '0;
    for (int w = 0; w < VLEN / 64; w++) begin
      if (elem_vrf_byte[Log2VlenBytes-1:3] == (Log2VlenBytes - 3)'(w)) begin
        store_vrf_word = i_vrf_read_data[64*w+:64];
      end
    end
    store_vrf_shifted = store_vrf_word >> {elem_vrf_byte[2:0], 3'b000};
    unique case (eew_log2_q)
      2'd0:    unc_store_wdata = {8{store_vrf_shifted[7:0]}};
      2'd1:    unc_store_wdata = {4{store_vrf_shifted[15:0]}};
      2'd2:    unc_store_wdata = {2{store_vrf_shifted[31:0]}};
      default: unc_store_wdata = store_vrf_shifted;
    endcase
    unc_store_wstrb  = riscv_pkg::mem_strobe_for(eew_log2_q, field_off[2:0]);

    load_mem_shifted = unc_rdata_q >> {unc_addr_q[2:0], 3'b000};
    unique case (eew_log2_q)
      2'd0: begin
        load_word_rep = {8{load_mem_shifted[7:0]}};
        load_eew_be   = 8'h01;
      end
      2'd1: begin
        load_word_rep = {4{load_mem_shifted[15:0]}};
        load_eew_be   = 8'h03;
      end
      2'd2: begin
        load_word_rep = {2{load_mem_shifted[31:0]}};
        load_eew_be   = 8'h0F;
      end
      default: begin
        load_word_rep = load_mem_shifted;
        load_eew_be   = 8'hFF;
      end
    endcase
    unc_load_wdata = {(VLEN / 64) {load_word_rep}};
    unc_load_wbe   = VlenBytes'(load_eew_be) << elem_vrf_byte;
  end

  // --------------------------------------------------------------------------
  // Translation, region, and alignment checks (Bare and Sv39 walk responses)
  // --------------------------------------------------------------------------
  typedef enum logic [2:0] {
    WK_CACHED,
    WK_UNCACHED,
    WK_UNCACHED_ALIAS,
    WK_PAGE_FAULT,
    WK_ACCESS_FAULT
  } walk_class_e;

  logic [1:0][XLEN-1:0] check_va, walk_pa;
  logic [1:0] va_canonical, bare_cached_ok, bare_uncached_ok, walk_cached_fast;
  logic walk_resp_match, walk_oor;
  logic elem_misaligned;
  walk_class_e walk_class[2];
  riscv_pkg::exc_cause_t page_fault_cause, access_fault_cause, misalign_fault_cause;

  // Decode each page directly from its registered address. Selecting a page
  // or Bare/walk address before the PMA comparisons puts the state decode at
  // the front of the next-state and fault-write cones. Independent checks let
  // the state select only the completed outcomes, with no extra cycle.
  assign check_va[0] = va_first_q;
  assign check_va[1] = {va_last_end_q[XLEN-1:12], 12'h000};
  assign walk_owner_response = i_walk_resp_valid && walk_owner_pending_q &&
                               (i_walk_resp.vpn == walk_owner_vpn_q);
  assign walk_resp_match = walk_owner_response && walk_owner_usable_q &&
                           (walk_epoch_q == prepare_epoch_q) &&
                           (i_walk_resp.vpn == walk_vpn_q);

  for (genvar p = 0; p < 2; p++) begin : gen_page_check
    logic [XLEN-1:0] eval_pa;
    logic eval_cached, eval_data, eval_pbmt_alias;

    assign va_canonical[p] = riscv_pkg::sv39_va_canonical(check_va[p]);
    assign bare_cached_ok[p] = CACHED_TIER_EN && riscv_pkg::pma_cached_ok(check_va[p]);
    assign bare_uncached_ok[p] = !bare_cached_ok[p] && riscv_pkg::pma_data_ok(check_va[p]);
    assign walk_pa[p] = ma_pkg::leaf_pa(i_walk_resp.ppn, i_walk_resp.level, check_va[p]);

    // WAIT checks only the cached window. EVAL checks the registered PPN;
    // whenever !walk_oor, it contains every nonzero PPN bit of walk_pa[p].
    assign eval_pa = XLEN'({p == 0 ? ppn0_q : ppn1_q, 12'h000});
    assign eval_cached = CACHED_TIER_EN && riscv_pkg::pma_cached_ok(eval_pa);
    assign eval_data = riscv_pkg::pma_data_ok(eval_pa);
    assign eval_pbmt_alias = riscv_pkg::pma_pbmt_alias_ok(eval_pa);

    always_comb begin
      unique case (walk_eval_kind_q)
        WE_PAGE_FAULT:   walk_class[p] = WK_PAGE_FAULT;
        WE_ACCESS_FAULT: walk_class[p] = WK_ACCESS_FAULT;
        WE_PBMT_NON_PMA: begin
          walk_class[p] = eval_pbmt_alias ? WK_UNCACHED_ALIAS :
                          eval_data ? WK_UNCACHED : WK_ACCESS_FAULT;
        end
        default: begin
          walk_class[p] = eval_cached ? WK_CACHED : eval_data ? WK_UNCACHED : WK_ACCESS_FAULT;
        end
      endcase
    end
  end

  always_comb begin
    unique case (eew_log2_q)
      2'd1:    elem_misaligned = va_first_q[0];
      2'd2:    elem_misaligned = |va_first_q[1:0];
      2'd3:    elem_misaligned = |va_first_q[2:0];
      default: elem_misaligned = 1'b0;
    endcase
  end

  assign page_fault_cause = is_store_q ?
      riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcStorePageFault) :
      riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcLoadPageFault);
  assign access_fault_cause = is_store_q ?
      riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcStoreAccessFault) :
      riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcLoadAccessFault);
  assign misalign_fault_cause = is_store_q ?
      riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcStoreAddrMisalign) :
      riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcLoadAddrMisalign);

  logic walk_perm_ok;
  assign walk_perm_ok = ma_pkg::leaf_perm_ok(
      is_store_q,
      i_walk_resp.perm_r,
      i_walk_resp.perm_w,
      i_walk_resp.perm_x,
      i_walk_resp.perm_u,
      i_walk_resp.perm_d,
      eff_priv_u_q,
      sum_q,
      mxr_q
  );
  assign walk_oor = ma_pkg::leaf_ppn_out_of_range(i_walk_resp.ppn);
  // Fast cached Sv39 check on the registered walker response (zero added
  // cycles on cached translations). Only non-PMA PBMT leaves and non-cached
  // PMA leaves step into HM_WALK_EVAL_P0/P1 for local multi-window PMA checks.
  for (genvar p = 0; p < 2; p++) begin : gen_walk_cached
    assign walk_cached_fast[p] =
        (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) &&
        walk_perm_ok && !walk_oor &&
        (i_walk_resp.pbmt == riscv_pkg::PbmtPma) &&
        CACHED_TIER_EN && riscv_pkg::pma_cached_ok(
        walk_pa[p]
    );
  end

  // Fault decode uses only registered walker outputs and sampled permissions,
  // with no PMA comparator. WAIT takes these faults immediately; other leaves
  // register this classification for EVAL without extending the L2TLB path
  // through the multi-window PMA classifier.
  walk_eval_kind_e walk_eval_kind_d;
  always_comb begin
    unique case (i_walk_resp.fault_kind)
      riscv_pkg::DFAULT_PAGE: walk_eval_kind_d = WE_PAGE_FAULT;
      riscv_pkg::DFAULT_ACCESS: begin
        // A no-alias Svpbmt leaf carries permissions; its page fault wins.
        walk_eval_kind_d = ((i_walk_resp.pbmt != riscv_pkg::PbmtPma) && !walk_perm_ok) ?
            WE_PAGE_FAULT : WE_ACCESS_FAULT;
      end
      default: begin
        if (!walk_perm_ok) walk_eval_kind_d = WE_PAGE_FAULT;
        else if (walk_oor) walk_eval_kind_d = WE_ACCESS_FAULT;
        else if (i_walk_resp.pbmt != riscv_pkg::PbmtPma) walk_eval_kind_d = WE_PBMT_NON_PMA;
        else walk_eval_kind_d = WE_PMA_CHECK;
      end
    endcase
  end

  // VMT segment builders
  riscv_pkg::vmt_seg_t full_seg0_d, full_seg1_d, partial_seg0_d;
  always_comb begin
    full_seg0_d    = '0;
    full_seg1_d    = '0;
    partial_seg0_d = '0;
    if (!zero_active_q) begin
      full_seg0_d.valid = 1'b1;
      full_seg0_d.ppn   = ppn0_q;
      full_seg0_d.s_lo  = va_first_q[11:5];
      full_seg0_d.s_hi  = has_p1_q ? 7'd127 : va_last_end_q[11:5];
      if (has_p1_q) begin
        full_seg1_d.valid = 1'b1;
        full_seg1_d.ppn   = ppn1_q;
        full_seg1_d.s_lo  = 7'd0;
        full_seg1_d.s_hi  = va_last_end_q[11:5];
      end
    end
    partial_seg0_d.valid = 1'b1;
    partial_seg0_d.ppn   = ppn0_q;
    partial_seg0_d.s_lo  = va_first_q[11:5];
    partial_seg0_d.s_hi  = va_last_p0_only_end_q[11:5];
  end

  // --------------------------------------------------------------------------
  // Control & datapath state machine
  // --------------------------------------------------------------------------
  // Head metadata and cancellation are sampled locally. While idle, compare
  // against the candidate being captured on this edge. A checked descriptor
  // can therefore use the first HM_WAIT cycle to settle the scalar base read.
  // Cold descriptors retain the extra wait before the full decode.
  logic head_matches_q;
  logic head_vmem_q, flush_q, fatal_q;
  logic [TagW-1:0] head_tag_q;
  logic [31:0] head_insn_q;
  logic [VmtIdxW-1:0] head_vmt_idx_q;
  logic cancel_outputs;

  assign cached_head = prepare_unit && decode_valid_q[head_insn_q[5]] && same_ordinary_decode(
      head_insn_q, decode_insn_q[head_insn_q[5]], decode_desc_q[head_insn_q[5]][1:0]
  ) && (decode_vtype_q[head_insn_q[5]] == i_vtype);

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      head_vmem_q <= 1'b0;
      head_matches_q <= 1'b0;
      flush_q <= 1'b0;
      fatal_q <= 1'b0;
    end else begin
      head_vmem_q <= !i_rob_empty && i_head_is_vmem && i_head_safe;
      head_matches_q <= !i_rob_empty && i_head_safe &&
          (i_head_tag == ((state_q == HM_IDLE) ? head_tag_q : tag_q));
      flush_q <= i_flush_all;
      fatal_q <= i_fatal_stop || i_vmu_fatal;
    end
    head_tag_q <= i_head_tag;
    head_insn_q <= i_head_insn;
    head_vmt_idx_q <= i_head_vmt_idx;
  end

  // Suppress requests and publications immediately and throughout cleanup.
  // The fault-vstart sideband remains available on the trap-taking edge.
  assign cancel_outputs = i_flush_all || flush_q || i_fatal_stop || i_vmu_fatal || fatal_q;
  logic commit_hit;
  logic cdb_accepted_q;

  // A granted packet enters the registered CDB on this edge. Suppress its
  // valid while the state machine consumes the local acknowledgement;
  // the registered retirement bus cannot arrive before HM_WAIT_RETIRE.
  always_ff @(posedge i_clk) begin
    if (i_rst) cdb_accepted_q <= 1'b0;
    else cdb_accepted_q <= o_cdb_done;
  end

  assign commit_hit = (state_q == HM_WAIT_RETIRE) && i_commit_valid &&
                      (i_commit_tag == tag_q) && !i_commit_exception;


  // Eligibility only enables head preparation; the existing decode still
  // checks the full instruction and register groups. No v0 or indexed source
  // is read by these ordinary, fully active unit-stride forms.
  assign prepare_unit = i_prepare_enable && head_insn_q[25] &&
      (head_insn_q[27:26] == 2'b00) && (head_insn_q[31:29] == 3'd0) &&
      (head_insn_q[24:20] == 5'd0) && (i_vstart == 16'd0) && (i_vl != 16'd0);
  // A strided load reads no v0 or index register either. Its stride is not
  // known here, so with STRIDE_SPAN every unmasked strided word load prepares.
  assign prepare_stride = STRIDE_SPAN && i_prepare_enable && head_insn_q[25] &&
      !head_insn_q[5] && (head_insn_q[31:26] == 6'b000010) &&
      (head_insn_q[14:12] == 3'b110) && (i_vstart == 16'd0) && (i_vl != 16'd0);
  assign prepare_eligible = prepare_unit || prepare_stride;

  if (STRIDE_SPAN) begin : gen_stride_span
    logic [1:0] span_step_q;
    logic stride_span_q;
    always_ff @(posedge i_clk) begin
      // Only a stride of eight bytes uses the bounds of a strided form.
      if (state_q == HM_IDLE) begin
        span_step_q <= (head_insn_q[27:26] == 2'b10) ? 2'd3 : memory_width_log2(head_insn_q[14:12]);
      end
      case (state_q)
        HM_DECODE: stride_span_q <= 1'b0;
        // Every condition but the stride, which is registered on this edge
        HM_STRIDE_CAP: begin
          stride_span_q <= !is_store_q && vm_q && (nf_q == 3'd0) && (eew_log2_q == 2'd2) &&
              (vstart_q == 16'd0) && !zero_active_q && (rs1_q[1:0] == 2'b00) && !span_has_p1;
        end
        HM_SPAN0:  stride_span_q <= stride_span_take;
        default:   ;
      endcase
    end
    assign span_step = span_step_q;
    assign stride_span = stride_span_q;
    assign stride_span_take = stride_span_q && (stride_q == 64'd8);
  end else begin : gen_no_stride_span
    assign span_step = span_eew_q;
    assign stride_span = 1'b0;
    assign stride_span_take = 1'b0;
  end

  assign prepare_context_changed = (state_q != HM_WAIT) &&
      ((i_vl != vl_q) || (i_vtype != vtype_q) || (i_vstart != vstart_q) ||
       (i_translate != translate_q) || (i_eff_priv_u != eff_priv_u_q) ||
       (i_sum != sum_q) || (i_mxr != mxr_q) || (i_pm_mode != pm_mode_q));
  // A forwarded partial flush cancels unpublished preparation. Only a cold
  // descriptor needs a WAIT bubble. The cached candidate was checked. A started
  // element run is never unpublished preparation: only a full flush or fatal
  // stop ends it, and a head mismatch holds it (midrun_mismatch_hold below).
  assign prepare_cancel = preparing_q && !run_started_q &&
      (i_flush_en || i_vcfg_commit_valid || i_vl_trim_pending || i_csr_wb_pending ||
       i_tlb_invalidate || i_int_take_armed || !i_prepare_enable ||
       prepare_context_changed ||
       (!((state_q == HM_WAIT) && !wait_q) &&
        (!head_matches_q || !head_vmem_q || (head_insn_q != insn_q) ||
         (head_vmt_idx_q != vmt_idx_q))));
  assign prepare_terminal = (state_q == HM_COMMIT_ARM) || (state_q == HM_FAULT_ARM) ||
                            (state_q == HM_PARTIAL_ARM) || (state_q == HM_RUN_SEEK);
  // PREPARED executes the saved arm/seek transition on the first ready edge.
  // A ready instruction bypasses PREPARED altogether.
  assign service_state = (state_q == HM_PREPARED) ? prepared_resume_q : state_q;
  // A cached span with active elements is also ready once its handoff is
  // admitted; vec_unit orders its memory work behind older vector work.
  logic span_go;
  assign span_go = i_span_admit && (service_state == HM_COMMIT_ARM) && !zero_active_q && !run_q;
  // Unpublished preparation that reaches an arm or a seek waits in
  // HM_PREPARED until the older backend drains, or for an admitted span.
  // Only the four arm and seek branches below test it, which keeps it off
  // the write enables of the datapath registers that other states load.
  logic prepare_hold;
  assign prepare_hold = preparing_q && !run_started_q && !(i_vec_idle || span_go) &&
                        (prepare_terminal || (state_q == HM_PREPARED));

  // Svvptc requires older stores to finish before a translated walk starts.
  // Keep this admission rendezvous out of the shared walk request cone.
  always_ff @(posedge i_clk) begin
    if (i_rst) walk_safe_q <= 1'b0;
    else walk_safe_q <= i_sq_committed_empty && !i_older_vec_store_busy;
  end

  // The shared walker returns a VPN but no preparation epoch. A cancelled
  // owner therefore remains pending until its response, or the same discard
  // that clears the shared walker. No new head attempt can reuse its epoch.
  assign walk_accept = o_walk_req_valid && i_walk_req_ready && !i_tlb_invalidate;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      walk_owner_pending_q <= 1'b0;
      walk_owner_usable_q <= 1'b0;
      walk_epoch_q <= '0;
    end else if (i_tlb_invalidate) begin
      walk_owner_pending_q <= 1'b0;
      walk_owner_usable_q  <= 1'b0;
    end else begin
      if (walk_owner_response) begin
        walk_owner_pending_q <= 1'b0;
        walk_owner_usable_q  <= 1'b0;
      end
      if (prepare_cancel || cancel_outputs) walk_owner_usable_q <= 1'b0;
      if (walk_accept) begin
        walk_owner_pending_q <= 1'b1;
        walk_owner_usable_q <= !prepare_cancel && !cancel_outputs;
        walk_owner_vpn_q <= walk_vpn_q;
        walk_epoch_q <= prepare_epoch_q;
      end
    end
  end

  // Ordinary (non-tile) translation policy. The walker handles misses
  // and the table may satisfy either page from an earlier instruction.
  logic reuse_clear, reuse_fill, reuse_context_changed;
  logic [1:0] reuse_lookup, reuse_hold, reuse_hit;
  logic [riscv_pkg::VmtPpnBits-1:0] reuse_ppn0, reuse_ppn1, reuse_fill_ppn;
  logic [1:0] reuse_rights;
  logic reuse_priv, reuse_take0, reuse_take1;

  assign reuse_priv = i_walk_resp.perm_u ? eff_priv_u_q || sum_q : !eff_priv_u_q;
  assign reuse_rights[0] = reuse_priv && (i_walk_resp.perm_r || (mxr_q && i_walk_resp.perm_x));
  assign reuse_rights[1] = reuse_priv && i_walk_resp.perm_w && i_walk_resp.perm_d;
  assign reuse_context_changed = (i_translate != translate_q) ||
      (i_eff_priv_u != eff_priv_u_q) || (i_sum != sum_q) || (i_mxr != mxr_q) ||
      (i_pm_mode != pm_mode_q);
  assign reuse_clear = reuse_context_changed || i_tlb_invalidate || !i_translate ||
      cancel_outputs || state_q == HM_CDB_FAULT || (trim_q && state_q == HM_CDB_OK);
  assign reuse_fill = translate_q && walk_resp_match && !prepare_cancel && !walk_reissue_q &&
      !i_rst && !reuse_clear && ((state_q == HM_WALK_WAIT_P0 && walk_cached_fast[0]) ||
                              (state_q == HM_WALK_WAIT_P1 && walk_cached_fast[1]));
  assign reuse_fill_ppn = (state_q == HM_WALK_WAIT_P1) ? walk_pa[1][12+:riscv_pkg::VmtPpnBits] :
                                                         walk_pa[0][12+:riscv_pkg::VmtPpnBits];
  assign reuse_lookup[0] = translate_q &&
      (state_q == HM_RUN_SPLIT || state_q == HM_SPAN2 || state_q == HM_P1_SPAN1_TVAL);
  assign reuse_hold[0] = state_q == HM_CHECK_P0;
  assign reuse_lookup[1] = translate_q &&
      (state_q == HM_CHECK_P0 || state_q == HM_WALK_WAIT_P0 || state_q == HM_WALK_EVAL_P0);
  assign reuse_hold[1] = state_q == HM_CHECK_P1;
  assign reuse_take0 = !i_rst && !reuse_clear && !walk_reissue_q && reuse_hit[0];
  assign reuse_take1 = !i_rst && !reuse_clear && !xlate_stale_q && reuse_hit[1];

  vec_page_reuse u_page_reuse (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_clear(reuse_clear),
      .i_fill_valid(reuse_fill),
      .i_fill_vpn(walk_vpn_q),
      .i_fill_ppn(reuse_fill_ppn),
      .i_fill_permission(reuse_rights),
      .i_lookup(reuse_lookup),
      .i_hold(reuse_hold),
      .i_lookup_vpn0(check_va[0][38:12]),
      .i_lookup_vpn1(check_va[1][38:12]),
      .i_store(is_store_q),
      .o_hit(reuse_hit),
      .o_ppn0(reuse_ppn0),
      .o_ppn1(reuse_ppn1),
      .o_valid(),
      .o_victim(),
      .o_vpn(),
      .o_frame(),
      .o_permission()
  );
  // After the pages of the span (or of one run element) are translated.
  hm_state_e translated_next;
`ifdef VEC_UNIT_ADMIT_CONTRACT_PROOF
  wire f_admit_early_state = (state_q == HM_IDLE) || (state_q == HM_WAIT) || (state_q == HM_DECODE);
  wire f_admit_decode_write = !fatal_q && !flush_q &&
      service_state == HM_DECODE && head_matches_q && !i_int_take_armed;
`endif

  assign translated_next = run_q ? HM_RUN_ARM : HM_COMMIT_ARM;

  // A fault-only-first run's fault on an element above 0 ends the run.
  logic ff_trim;
  assign ff_trim = run_q && ff_q && (run_elem_q != 16'd0);

  // Once an element run has started, hold non-response run states on a head
  // mismatch (without reset, flush_q, or fatal_q) instead of advancing without
  // a matching head or abandoning to HM_IDLE and replaying from vstart.
  logic midrun_mismatch_hold;
  assign midrun_mismatch_hold = run_started_q && !head_matches_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state_q               <= HM_IDLE;
      preparing_q           <= 1'b0;
      prepared_resume_q     <= HM_IDLE;
      prepare_epoch_q       <= '0;
      wait_q                <= 1'b0;
      cached_decode_q       <= 1'b0;
      walk_reissue_q        <= 1'b0;
      xlate_stale_q         <= 1'b0;
      walk_eval_kind_q      <= WE_PAGE_FAULT;
      shield_q              <= 1'b0;
      fault_pending_q       <= 1'b0;
      run_started_q         <= 1'b0;
      idx_vrf_cap_q         <= 1'b0;
      fault_vstart_en_q     <= 1'b0;
      zero_vmt_done_valid_q <= 1'b0;
      zero_vmt_done_idx_q   <= '0;
      vs_dirty_q            <= 1'b0;
      span_p1_q             <= 1'b0;
      p0_cached_q           <= 1'b1;
      p1_cached_q           <= 1'b1;
      unc_bus_hold_q        <= 1'b0;
      unc_req_q             <= 1'b0;
    end else begin
      zero_vmt_done_valid_q <= 1'b0;
      span_p1_q <= 1'b0;
      unc_req_q <= 1'b0;
      // Case C's partial run, cached run elements, and uncached load
      // writebacks write the VRF before the instruction retires or traps.
      vs_dirty_q <= (!is_store_q && i_vmu_done && !cancel_outputs &&
                     ((state_q == HM_PARTIAL_RUN) ||
                      ((state_q == HM_RUN_WAIT) && !i_vmu_run_error))) ||
                    (!cancel_outputs && (state_q == HM_RUN_UNC_WB));

      if (fatal_q) begin
        preparing_q       <= 1'b0;
        state_q           <= HM_FATAL;
        shield_q          <= 1'b1;
        fault_pending_q   <= 1'b0;
        run_started_q     <= 1'b0;
        idx_vrf_cap_q     <= 1'b0;
        fault_vstart_en_q <= 1'b0;
        unc_bus_hold_q    <= 1'b0;
        unc_req_q         <= 1'b0;
      end else if (flush_q) begin
        preparing_q       <= 1'b0;
        // Outputs are inhibited from the flush cycle through this cleanup
        // edge. Retired memory work is owned by the VMU and is not cancelled.
        state_q           <= HM_IDLE;
        wait_q            <= 1'b0;
        walk_reissue_q    <= 1'b0;
        xlate_stale_q     <= 1'b0;
        shield_q          <= 1'b0;
        fault_pending_q   <= 1'b0;
        run_started_q     <= 1'b0;
        idx_vrf_cap_q     <= 1'b0;
        fault_vstart_en_q <= 1'b0;
        unc_bus_hold_q    <= 1'b0;
        unc_req_q         <= 1'b0;
      end else begin
        if (i_tlb_invalidate &&
            ((state_q == HM_WALK_REQ_P0) || (state_q == HM_WALK_WAIT_P0) ||
             (state_q == HM_WALK_EVAL_P0) || (state_q == HM_WALK_REQ_P1) ||
             (state_q == HM_WALK_WAIT_P1) || (state_q == HM_WALK_EVAL_P1))) begin
          walk_reissue_q <= 1'b1;
        end
        // Page verdicts of a translated run element go stale on an
        // invalidation after its page-0 check and before it arms, including
        // one that arrives while a head mismatch holds the run. Page 0's
        // check starts afresh and clears the mark.
        if (state_q == HM_CHECK_P0) begin
          xlate_stale_q <= 1'b0;
        end else if (i_tlb_invalidate && translate_q && run_q &&
                     ((state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
                      (state_q == HM_WALK_WAIT_P1) || (state_q == HM_WALK_EVAL_P1) ||
                      (state_q == HM_RUN_ARM))) begin
          xlate_stale_q <= 1'b1;
        end

        unique case (service_state)
          HM_IDLE: begin
            shield_q          <= 1'b0;
            fault_pending_q   <= 1'b0;
            run_started_q     <= 1'b0;
            idx_vrf_cap_q     <= 1'b0;
            fault_vstart_en_q <= 1'b0;
            unc_bus_hold_q    <= 1'b0;
            preparing_q       <= 1'b0;
            if (head_vmem_q && (i_vec_idle || prepare_eligible) &&
                !walk_owner_pending_q && !i_csr_wb_pending && !i_int_take_armed &&
                !i_vcfg_commit_valid && !i_vl_trim_pending &&
                !i_tlb_invalidate && !i_flush_en && !prepare_cancel) begin
              preparing_q     <= prepare_eligible;
              prepare_epoch_q <= prepare_epoch_q + 2'd1;
              tag_q           <= head_tag_q;
              insn_q          <= head_insn_q;
              vmt_idx_q       <= head_vmt_idx_q;
              wait_q          <= cached_head;
              cached_decode_q <= cached_head;
              state_q         <= HM_WAIT;
            end
          end

          HM_WAIT: begin
            if (!wait_q) begin
              wait_q <= 1'b1;
            end else if (!head_matches_q || i_int_take_armed) begin
              state_q <= HM_IDLE;
              wait_q  <= 1'b0;
            end else if ((i_vec_idle || preparing_q) && !i_csr_wb_pending &&
                         (!dec_needs_mask || i_vrf_read_grant)) begin
              // Older registered commits have landed in csr_file, VIQ, VRF,
              // and integer RF. The integer base is independent of port 4;
              // only a masked ordinary form samples v0 on this edge.
              vl_q         <= i_vl;
              vtype_q      <= i_vtype;
              vstart_q     <= i_vstart;
              translate_q  <= i_translate;
              eff_priv_u_q <= i_eff_priv_u;
              sum_q        <= i_sum;
              mxr_q        <= i_mxr;
              pm_mode_q    <= i_pm_mode;
              state_q      <= HM_DECODE;
            end
          end

          HM_DECODE: begin
            // The illegal-instruction cause, value, and run-element reset are
            // loaded whatever the checks say: faults ignore run_elem_q, and
            // later states overwrite these registers for every active form.
            fault_cause_q <= riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcIllegalInstr);
            fault_tval_q  <= XLEN'(insn_q);
            run_elem_q    <= 16'd0;
            if (!head_matches_q || i_int_take_armed) begin
              state_q <= HM_IDLE;
            end else begin
              rs1_q              <= (dec_rs1 == 5'd0) ? '0 : i_rf_read_data;
              is_store_q         <= dec_is_store;
              is_whole_q         <= dec_is_whole;
              is_mask_q          <= dec_is_mask;
              vm_q               <= dec_vm;
              vd_vs3_q           <= dec_vd_vs3;
              eew_log2_q         <= use_cached_decode ? cached_desc[3:2] : dec_eew_log2;
              evl_q              <= dec_evl;
              active_mask_q      <= dec_active_mask;
              run_q              <= dec_strided || dec_indexed || dec_unit_seg;
              run_started_q      <= 1'b0;
              idx_q              <= dec_indexed;
              ff_q               <= dec_ff;
              trim_q             <= 1'b0;
              vs2_q              <= dec_umop;
              ieew_log2_q        <= dec_weew_log2;
              nf_q               <= dec_seg ? dec_nf : 3'd0;
              emul_regs_log2_q   <= use_cached_decode ? cached_desc[1:0] : dec_emul_regs_log2;
              seg_last_q         <= XLEN'(dec_seg_bytes - 7'd1);
              // Preload the element/segment byte step (EEW when nf = 0) so
              // unit-stride span fallback reuses stride_q without an extra
              // write cone; a strided form overwrites stride_q in HM_STRIDE_CAP.
              stride_q           <= XLEN'(dec_seg_bytes);
              // Preload ordinary-span bounds unconditionally here; fault paths
              // ignore them, HM_COMMIT_ARM builds empty segments when
              // zero_active_q is set, and later states overwrite them for
              // every non-ordinary or active form.
              zero_active_q      <= (vl_q == 16'd0);
              first_p0_elem_q    <= 16'd0;
              last_active_elem_q <= dec_span_last;
              checked_span_q     <= capture_span && (vl_q != 16'd0);
              if (STRIDE_SPAN) begin
                // A strided load that becomes a span uses these bounds. Every
                // other path that needs bounds registers its own later.
                va_first_q    <= riscv_pkg::pm_tval(operand_base, pm_mode_q, translate_q);
                va_last_end_q <= riscv_pkg::pm_tval(operand_last_end, pm_mode_q, translate_q);
                run_addr_q    <= operand_base;
              end
              if (!use_cached_decode && dec_illegal) begin
                fault_vstart_en_q <= 1'b0;
                state_q           <= HM_FAULT_ARM;
              end else if (dec_ordinary_span) begin
                if (vl_q == 16'd0) begin
                  state_q <= HM_COMMIT_ARM;
                end else if (capture_span) begin
                  va_first_q <= riscv_pkg::pm_tval(operand_base, pm_mode_q, translate_q);
                  va_last_end_q <= riscv_pkg::pm_tval(operand_last_end, pm_mode_q, translate_q);
                  run_addr_q <= operand_base;
                  cand_p1_q <= 16'(operand_page_bytes >> span_eew_q);
                  state_q <= HM_SPAN2;
                end else begin
                  state_q <= HM_SPAN1_ADD;
                end
              end else begin
                state_q <= dec_strided ? HM_STRIDE_RD : HM_SPAN0;
              end
            end
          end

          // The extra read port presents rs2 (o_rf_read_addr) in both
          // states; the stride is taken at the end of the second.
          HM_STRIDE_RD: state_q <= HM_STRIDE_CAP;

          HM_STRIDE_CAP: begin
            stride_q <= (dec_umop == 5'd0) ? '0 : i_rf_read_data;
            state_q  <= HM_SPAN0;
          end

          HM_SPAN0: begin
            grp_lo_any_q <= grp_lo_any_d;
            grp_hi_any_q <= grp_hi_any_d;
            grp_lo_idx_q <= grp_lo_idx_d;
            grp_hi_idx_q <= grp_hi_idx_d;
            state_q      <= HM_SPAN1;
            // Elements 0 to vl - 1 are active and the bounds are registered.
            if (stride_span_take) begin
              run_q   <= 1'b0;
              state_q <= HM_SPAN2;
            end
          end

          HM_SPAN1: begin
            if (!red_lo_any) begin
              zero_active_q <= 1'b1;
              state_q       <= HM_COMMIT_ARM;
            end else begin
              zero_active_q      <= 1'b0;
              first_p0_elem_q    <= 16'(red_lo_elem);
              last_active_elem_q <= 16'(red_hi_elem);
              // Indexed runs and span fallbacks start at the first active
              // element; strided and unit-stride segment runs step from rs1.
              run_elem_q         <= (idx_q || !run_q) ? 16'(red_lo_elem) : 16'd0;
              run_addr_q         <= rs1_q;
              state_q            <= run_q ? HM_RUN_SEEK : HM_SPAN1_ADD;
            end
          end

          HM_SPAN1_ADD: begin
            va_first_q    <= riscv_pkg::pm_tval(span_va_first, pm_mode_q, translate_q);
            va_last_end_q <= riscv_pkg::pm_tval(span_va_last_end, pm_mode_q, translate_q);
            // Preserve the untransformed first-element address in case either
            // span page maps outside cached DDR and falls back to an element run.
            run_addr_q    <= span_va_first;
            cand_p1_q     <= first_p0_elem_q + 16'(bytes_rem_p0 >> eew_log2_q);
            state_q       <= HM_SPAN2;
          end

          HM_SPAN2: begin
            has_p1_q       <= span_has_p1;
            p1_mask_q      <= p1_mask_d;
            p0_only_mask_q <= p0_only_mask_d;
            if (!span_has_p1) begin
              has_p0_only_elems_q <= 1'b0;
              // A checked ordinary Bare span in one cached page can take
              // its PMA verdict alongside the registered-address split check.
              // Translation, uncached regions and page splits keep their
              // existing checks and fault/fallback transitions.
              if (checked_span_q && !run_q && !translate_q && bare_cached_ok[0]) begin
                ppn0_q <= check_va[0][12+:riscv_pkg::VmtPpnBits];
                p0_cached_q <= 1'b1;
                fault_vstart_q <= first_p0_elem_q;
                if (head_matches_q && !i_int_take_armed && i_sq_committed_empty &&
                    (i_vec_idle || i_span_admit)) begin
                  // Both addresses and the admission verdict are registered.
                  // Reserve the entry and its single Bare range together.
                  preparing_q <= 1'b0;
                  shield_q <= 1'b1;
                  seg0_q.valid <= 1'b1;
                  seg0_q.ppn <= va_first_q[12+:riscv_pkg::VmtPpnBits];
                  seg0_q.s_lo <= va_first_q[11:5];
                  seg0_q.s_hi <= va_last_end_q[11:5];
                  seg1_q <= '0;
                  state_q <= HM_COMMIT_SETTLE;
                end else begin
                  state_q <= HM_COMMIT_ARM;
                end
              end else begin
                state_q <= HM_CHECK_P0;
              end
            end else begin
              span_p1_q <= 1'b1;
              state_q   <= HM_P1_SPAN0;
            end
          end

          HM_P1_SPAN0: begin
            grp_lo_any_q <= grp_lo_any_d;
            grp_hi_any_q <= grp_hi_any_d;
            grp_lo_idx_q <= grp_lo_idx_d;
            grp_hi_idx_q <= grp_hi_idx_d;
            state_q      <= HM_P1_SPAN1;
          end

          HM_P1_SPAN1: begin
            first_p1_elem_q     <= 16'(red_lo_elem);
            last_p0_only_elem_q <= 16'(red_hi_elem);
            has_p0_only_elems_q <= red_hi_any;
            state_q             <= HM_P1_SPAN1_ADD;
          end

          HM_P1_SPAN1_ADD: begin
            va_first_p1_q <= riscv_pkg::pm_tval(va_first_p1_d, pm_mode_q, translate_q);
            va_last_p0_only_end_q <= riscv_pkg::pm_tval(
                va_last_p0_only_end_d, pm_mode_q, translate_q
            );
            state_q <= HM_P1_SPAN1_TVAL;
          end

          HM_P1_SPAN1_TVAL: begin
            p1_tval_q <= (va_first_p1_q[XLEN-1:12] == va_first_q[XLEN-1:12]) ?
                         {va_last_end_q[XLEN-1:12], 12'h000} : va_first_p1_q;
            state_q <= HM_CHECK_P0;
          end

          HM_CHECK_P0: begin
            if (!midrun_mismatch_hold) begin
              // The element this page check reports as vstart if it faults;
              // it is read only with fault_vstart_en_q.
              fault_vstart_q <= first_p0_elem_q;
              if (!translate_q) begin
                ppn0_q <= check_va[0][12+:riscv_pkg::VmtPpnBits];
                if (bare_cached_ok[0]) begin
                  p0_cached_q <= 1'b1;
                  state_q     <= has_p1_q ? HM_CHECK_P1 : translated_next;
                end else if (bare_uncached_ok[0]) begin
                  if (!run_q) begin
                    run_q   <= 1'b1;
                    state_q <= HM_RUN_SEEK;
                  end else if (elem_misaligned) begin
                    fault_cause_q     <= misalign_fault_cause;
                    fault_tval_q      <= va_first_q;
                    fault_vstart_en_q <= 1'b1;
                    state_q           <= ff_trim ? HM_RUN_TRIM : HM_FAULT_ARM;
                  end else begin
                    p0_cached_q <= 1'b0;
                    p0_pbmt_q   <= 1'b0;
                    state_q     <= has_p1_q ? HM_CHECK_P1 : HM_RUN_ARM;
                  end
                end else begin
                  fault_cause_q     <= access_fault_cause;
                  fault_tval_q      <= va_first_q;
                  fault_vstart_en_q <= 1'b1;
                  state_q           <= ff_trim ? HM_RUN_TRIM : HM_FAULT_ARM;
                end
              end else if (!va_canonical[0]) begin
                fault_cause_q     <= page_fault_cause;
                fault_tval_q      <= va_first_q;
                fault_vstart_en_q <= 1'b1;
                state_q           <= ff_trim ? HM_RUN_TRIM : HM_FAULT_ARM;
              end else if (reuse_take0) begin
                // A positive cached translation from the active context.
                ppn0_q      <= reuse_ppn0;
                p0_cached_q <= 1'b1;
                state_q     <= has_p1_q ? HM_CHECK_P1 : translated_next;
              end else if (walk_safe_q) begin
                walk_vpn_q     <= check_va[0][38:12];
                walk_reissue_q <= 1'b0;
                state_q        <= HM_WALK_REQ_P0;
              end
            end
          end

          HM_WALK_REQ_P0: begin
            if (i_tlb_invalidate) begin
              walk_reissue_q <= 1'b0;
            end else if (head_matches_q && i_walk_req_ready) begin
              walk_reissue_q <= 1'b0;
              state_q        <= HM_WALK_WAIT_P0;
            end
          end

          HM_WALK_WAIT_P0: begin
            fault_vstart_q <= first_p0_elem_q;
            // Preload the payload while waiting; only a matching fault makes
            // it valid below. Keep response/PMA decisions off its write enable.
            fault_cause_q <= (walk_eval_kind_d == WE_PAGE_FAULT) ?
                             page_fault_cause : access_fault_cause;
            fault_tval_q <= va_first_q;
            if (walk_reissue_q || i_tlb_invalidate) begin
              walk_reissue_q <= 1'b0;
              state_q        <= HM_WALK_REQ_P0;
            end else if (walk_resp_match) begin
              ppn0_q           <= walk_pa[0][12+:riscv_pkg::VmtPpnBits];
              walk_eval_kind_q <= walk_eval_kind_d;
              state_q          <= HM_WALK_EVAL_P0;
              if (walk_cached_fast[0]) begin
                p0_cached_q <= 1'b1;
                state_q     <= has_p1_q ? HM_CHECK_P1 : translated_next;
              end
              // Fault and cached outcomes are disjoint. A separate fault
              // decision preserves the cached path's existing write enables.
              if ((walk_eval_kind_d == WE_PAGE_FAULT) ||
                  (walk_eval_kind_d == WE_ACCESS_FAULT)) begin
                fault_vstart_en_q <= 1'b1;
                state_q <= ff_trim ? HM_RUN_TRIM : HM_FAULT_ARM;
              end
            end
          end

          HM_WALK_EVAL_P0: begin
            if (!midrun_mismatch_hold) begin
              fault_vstart_q <= first_p0_elem_q;
              if (walk_reissue_q || i_tlb_invalidate) begin
                walk_reissue_q <= 1'b0;
                state_q        <= HM_WALK_REQ_P0;
              end else if ((walk_class[0] == WK_UNCACHED) ||
                           (walk_class[0] == WK_UNCACHED_ALIAS)) begin
                if (!run_q) begin
                  run_q   <= 1'b1;
                  state_q <= HM_RUN_SEEK;
                end else if (elem_misaligned) begin
                  fault_cause_q     <= (walk_class[0] == WK_UNCACHED_ALIAS) ?
                                       access_fault_cause : misalign_fault_cause;
                  fault_tval_q <= va_first_q;
                  fault_vstart_en_q <= 1'b1;
                  state_q <= ff_trim ? HM_RUN_TRIM : HM_FAULT_ARM;
                end else begin
                  p0_cached_q <= 1'b0;
                  p0_pbmt_q   <= (walk_eval_kind_q == WE_PBMT_NON_PMA);
                  state_q     <= has_p1_q ? HM_CHECK_P1 : HM_RUN_ARM;
                end
              end else begin
                fault_cause_q     <= (walk_class[0] == WK_PAGE_FAULT) ?
                                     page_fault_cause : access_fault_cause;
                fault_tval_q <= va_first_q;
                fault_vstart_en_q <= 1'b1;
                state_q <= ff_trim ? HM_RUN_TRIM : HM_FAULT_ARM;
              end
            end
          end

          HM_CHECK_P1: begin
            if (!midrun_mismatch_hold) begin
              fault_vstart_q <= first_p1_elem_q;
              if (!translate_q) begin
                ppn1_q <= check_va[1][12+:riscv_pkg::VmtPpnBits];
                if (bare_cached_ok[1]) begin
                  p1_cached_q <= 1'b1;
                  state_q     <= translated_next;
                end else if (bare_uncached_ok[1]) begin
                  if (!run_q) begin
                    run_q   <= 1'b1;
                    state_q <= HM_RUN_SEEK;
                  end else if (elem_misaligned) begin
                    fault_cause_q     <= misalign_fault_cause;
                    fault_tval_q      <= va_first_q;
                    fault_vstart_en_q <= 1'b1;
                    state_q           <= ff_trim ? HM_RUN_TRIM : HM_FAULT_ARM;
                  end else begin
                    p1_cached_q <= 1'b0;
                    p1_pbmt_q   <= 1'b0;
                    state_q     <= HM_RUN_ARM;
                  end
                end else begin
                  fault_cause_q <= access_fault_cause;
                  fault_tval_q <= p1_tval_q;
                  fault_vstart_en_q <= 1'b1;
                  state_q           <= ff_trim ? HM_RUN_TRIM :
                                       has_p0_only_elems_q ? HM_PARTIAL_ARM : HM_FAULT_ARM;
                end
              end else if (run_q && (xlate_stale_q || i_tlb_invalidate)) begin
                // An invalidation after the element's page-0 check discards
                // both page verdicts, ahead of any page-1 fault: the
                // unexecuted element checks again.
                state_q <= HM_CHECK_P0;
              end else if (!va_canonical[1]) begin
                fault_cause_q <= page_fault_cause;
                fault_tval_q <= p1_tval_q;
                fault_vstart_en_q <= 1'b1;
                state_q           <= ff_trim ? HM_RUN_TRIM :
                                     has_p0_only_elems_q ? HM_PARTIAL_ARM : HM_FAULT_ARM;
              end else if (reuse_take1) begin
                ppn1_q      <= reuse_ppn1;
                p1_cached_q <= 1'b1;
                state_q     <= translated_next;
              end else if (walk_safe_q) begin
                walk_vpn_q     <= check_va[1][38:12];
                walk_reissue_q <= 1'b0;
                state_q        <= HM_WALK_REQ_P1;
              end
            end
          end

          HM_WALK_REQ_P1: begin
            if (i_tlb_invalidate) begin
              walk_reissue_q <= 1'b0;
              // A translated run element checks both pages again. Without a
              // matching head the request holds instead; the element is
              // marked stale.
              if (run_q && head_matches_q) state_q <= HM_CHECK_P0;
            end else if (head_matches_q && i_walk_req_ready) begin
              walk_reissue_q <= 1'b0;
              state_q        <= HM_WALK_WAIT_P1;
            end
          end

          HM_WALK_WAIT_P1: begin
            fault_vstart_q <= first_p1_elem_q;
            // As on Page 0, preload independently of the response decision.
            fault_cause_q <= (walk_eval_kind_d == WE_PAGE_FAULT) ?
                             page_fault_cause : access_fault_cause;
            fault_tval_q <= p1_tval_q;
            if (walk_reissue_q || i_tlb_invalidate) begin
              // A translated run element checks both pages again. Without a
              // matching head it asks again for page 1 instead and restarts
              // once that answers.
              walk_reissue_q <= 1'b0;
              state_q        <= (run_q && head_matches_q) ? HM_CHECK_P0 : HM_WALK_REQ_P1;
            end else if (walk_resp_match) begin
              ppn1_q           <= walk_pa[1][12+:riscv_pkg::VmtPpnBits];
              walk_eval_kind_q <= walk_eval_kind_d;
              state_q          <= HM_WALK_EVAL_P1;
              if (walk_cached_fast[1]) begin
                p1_cached_q <= 1'b1;
                state_q     <= translated_next;
              end
              if ((walk_eval_kind_d == WE_PAGE_FAULT) ||
                  (walk_eval_kind_d == WE_ACCESS_FAULT)) begin
                fault_vstart_en_q <= 1'b1;
                state_q           <= ff_trim ? HM_RUN_TRIM :
                                     has_p0_only_elems_q ? HM_PARTIAL_ARM : HM_FAULT_ARM;
              end
              // A run element's page-0 verdict that went stale while this
              // request waited for the head takes the answer and checks again.
              if (run_q && xlate_stale_q) begin
                fault_vstart_en_q <= 1'b0;
                state_q           <= HM_CHECK_P0;
              end
            end
          end

          HM_WALK_EVAL_P1: begin
            if (!midrun_mismatch_hold) begin
              fault_vstart_q <= first_p1_elem_q;
              if (walk_reissue_q || i_tlb_invalidate || (run_q && xlate_stale_q)) begin
                walk_reissue_q <= 1'b0;
                state_q        <= run_q ? HM_CHECK_P0 : HM_WALK_REQ_P1;
              end else if ((walk_class[1] == WK_UNCACHED) ||
                           (walk_class[1] == WK_UNCACHED_ALIAS)) begin
                if (!run_q) begin
                  run_q   <= 1'b1;
                  state_q <= HM_RUN_SEEK;
                end else if (elem_misaligned) begin
                  fault_cause_q     <= (walk_class[1] == WK_UNCACHED_ALIAS) ?
                                       access_fault_cause : misalign_fault_cause;
                  fault_tval_q <= (walk_class[1] == WK_UNCACHED_ALIAS) ? p1_tval_q : va_first_q;
                  fault_vstart_en_q <= 1'b1;
                  state_q <= ff_trim ? HM_RUN_TRIM : HM_FAULT_ARM;
                end else begin
                  p1_cached_q <= 1'b0;
                  p1_pbmt_q   <= (walk_eval_kind_q == WE_PBMT_NON_PMA);
                  state_q     <= HM_RUN_ARM;
                end
              end else begin
                fault_cause_q     <= (walk_class[1] == WK_PAGE_FAULT) ?
                                     page_fault_cause : access_fault_cause;
                fault_tval_q <= p1_tval_q;
                fault_vstart_en_q <= 1'b1;
                state_q <= ff_trim ? HM_RUN_TRIM :
                         has_p0_only_elems_q ? HM_PARTIAL_ARM : HM_FAULT_ARM;
              end
            end
          end

          // Case C: Page 0 valid with Page-0-only elements, Page 1 faults.
          HM_PARTIAL_ARM: begin
            if (prepare_hold) begin
              if (state_q != HM_PREPARED) prepared_resume_q <= state_q;
              state_q         <= HM_PREPARED;
              shield_q        <= 1'b0;
              fault_pending_q <= 1'b0;
            end else if (!head_matches_q || i_int_take_armed) begin
              state_q           <= HM_IDLE;
              fault_vstart_en_q <= 1'b0;
            end else if (i_sq_committed_empty) begin
              preparing_q <= 1'b0;
              seg0_q <= partial_seg0_d;
              seg1_q <= '0;
              shield_q <= 1'b1;
              state_q <= HM_PARTIAL_SETTLE;
            end
          end

          HM_PARTIAL_SETTLE: begin
            // The shield and head check have settled before the launch.
            state_q <= head_matches_q ? HM_PARTIAL_RUN : HM_IDLE;
            if (!head_matches_q) shield_q <= 1'b0;
          end

          HM_PARTIAL_RUN: begin
            if (i_vmu_done) begin
              fault_pending_q <= 1'b1;
              state_q         <= HM_CDB_FAULT;
            end
          end

          // Head fault. Before any run element executes, an armed interrupt or
          // head change yields to HM_IDLE; after a run element completes, stay
          // unshielded while an interrupt or debug halt is armed so it takes
          // with vstart = run_elem_q, or raise the shield to report the fault.
          HM_FAULT_ARM: begin
            if (prepare_hold) begin
              if (state_q != HM_PREPARED) prepared_resume_q <= state_q;
              state_q         <= HM_PREPARED;
              shield_q        <= 1'b0;
              fault_pending_q <= 1'b0;
            end else if (!head_matches_q || i_int_take_armed) begin
              if (!run_started_q) begin
                state_q           <= HM_IDLE;
                fault_vstart_en_q <= 1'b0;
              end
            end else begin
              preparing_q <= 1'b0;
              shield_q <= 1'b1;
              state_q <= HM_FAULT_SETTLE;
            end
          end

          HM_FAULT_SETTLE: begin
            if (!head_matches_q) begin
              if (!run_started_q) begin
                state_q           <= HM_IDLE;
                shield_q          <= 1'b0;
                fault_vstart_en_q <= 1'b0;
              end
            end else begin
              fault_pending_q <= 1'b1;
              state_q         <= HM_CDB_FAULT;
            end
          end

          HM_CDB_FAULT: begin
            if (cdb_accepted_q) begin
              state_q <= HM_WAIT_TRAP;
            end
          end

          HM_WAIT_TRAP: begin
            // Hold fault_vstart and shield_q until the synchronous trap takes
            // and asserts i_flush_all.
          end

          // Non-faulting completion & retirement.
          HM_COMMIT_ARM: begin
            if (prepare_hold) begin
              if (state_q != HM_PREPARED) prepared_resume_q <= state_q;
              state_q         <= HM_PREPARED;
              shield_q        <= 1'b0;
              fault_pending_q <= 1'b0;
            end else if (!head_matches_q || i_int_take_armed) begin
              state_q <= HM_IDLE;
            end else if (i_sq_committed_empty) begin
              preparing_q <= 1'b0;
              seg0_q <= full_seg0_d;
              seg1_q <= full_seg1_d;
              shield_q <= 1'b1;
              state_q <= HM_COMMIT_SETTLE;
            end
          end

          HM_COMMIT_SETTLE: begin
            state_q <= head_matches_q ? HM_CDB_OK : HM_IDLE;
            if (!head_matches_q) shield_q <= 1'b0;
          end

          HM_CDB_OK: begin
            if (cdb_accepted_q) begin
              state_q <= HM_WAIT_RETIRE;
            end
          end

          HM_WAIT_RETIRE: begin
            if (commit_hit) begin
              shield_q          <= 1'b0;
              run_started_q     <= 1'b0;
              fault_vstart_en_q <= 1'b0;
              state_q           <= HM_IDLE;
              // Nothing follows retirement for an instruction without
              // active elements or for a completed run.
              if (zero_active_q || run_q) begin
                zero_vmt_done_valid_q <= 1'b1;
                zero_vmt_done_idx_q   <= vmt_idx_q;
              end
            end
          end

          // Element run. Skip elements that are not active; an indexed
          // element reads its index first.
          HM_RUN_SEEK: begin
            if (prepare_hold) begin
              if (state_q != HM_PREPARED) prepared_resume_q <= state_q;
              state_q         <= HM_PREPARED;
              shield_q        <= 1'b0;
              fault_pending_q <= 1'b0;
            end else begin
              preparing_q <= 1'b0;
              if (!midrun_mismatch_hold) begin
                if (active_mask_q[run_elem_q[ElemIdxW-1:0]]) begin
                  if (idx_q && (!run_started_q || idx_byte[Log2VlenBytes+:3] != idx_group_q)) begin
                    state_q <= HM_RUN_IDX;
                  end else begin
                    if (idx_q) run_addr_q <= rs1_q + idx_value;
                    state_q <= HM_RUN_ADDR;
                  end
                end else begin
                  run_elem_q <= run_elem_q + 16'd1;
                  run_addr_q <= run_addr_q + stride_q;
                end
              end
            end
          end

          // The element's bytes as the span of one element: faults report
          // vstart = this element, and a fault of the second page reports
          // that page's base.
          HM_RUN_ADDR: begin
            if (!midrun_mismatch_hold) begin
              sector_candidate_q <= sector_candidate;
              sector_last_q      <= (sector_limit < last_active_elem_q) ?
                                     sector_limit : last_active_elem_q;
              run_last_q <= run_elem_q;
              run_next_addr_q <= run_addr_q + stride_q;
              run_sector_q <= 1'b0;
              run_stride2_q <= 1'b0;
              field_q <= '0;
              va_first_q <= run_va_d;
              va_last_end_q <= run_va_last_d;
              first_p0_elem_q <= run_elem_q;
              first_p1_elem_q <= run_elem_q;
              field_vd_q <= vd_vs3_q;
              field_off_q <= {1'b0, run_va_d[11:0]};
              has_p0_only_elems_q <= 1'b0;
              state_q <= HM_RUN_SPLIT;
            end
          end

          HM_RUN_SPLIT: begin
            if (!midrun_mismatch_hold) begin
              sector_next_addr_q <= run_addr_q + (XLEN'(sector_count) <<
                                     (sector_stride2 ? 2'd3 : eew_log2_q));
              has_p1_q <= span_has_p1;
              p1_tval_q <= {va_last_end_q[XLEN-1:12], 12'h000};
              state_q <= HM_CHECK_P0;
            end
          end

          // Both pages of the element are translated. The first access waits
          // for committed scalar stores and settles the shield before launch;
          // later cached elements raise the shield and launch directly once no
          // interrupt or debug halt is armed (a flush from an earlier take
          // cancels the launch through cancel_outputs and flush_q). Every
          // uncached element raises shield_q and unc_bus_hold_q, settles for
          // one cycle in HM_RUN_SETTLE, and waits for cpu_ooo's registered
          // grant (i_unc_port_ready) in HM_RUN_UNC_PRE before launching.
          HM_RUN_ARM: begin
            if (!head_matches_q || i_int_take_armed) begin
              if (!run_started_q) state_q <= HM_IDLE;
            end else if (translate_q && (xlate_stale_q || i_tlb_invalidate)) begin
              // The element is admitted when it arms; until then an
              // invalidation discards both page verdicts.
              state_q <= HM_CHECK_P0;
            end else if (run_started_q || i_sq_committed_empty) begin
              if (sector_candidate_q && p0_cached_q && !has_p1_q) begin
                run_sector_q    <= 1'b1;
                run_stride2_q   <= sector_stride2;
                run_last_q      <= sector_last_q;
                run_next_addr_q <= sector_next_addr_q;
              end
              seg0_q         <= full_seg0_d;
              seg1_q         <= full_seg1_d;
              shield_q       <= 1'b1;
              unc_bus_hold_q <= !p0_cached_q;
              state_q        <= (run_started_q && p0_cached_q) ? HM_RUN_LAUNCH : HM_RUN_SETTLE;
            end
          end

          HM_RUN_SETTLE: begin
            if (!head_matches_q) begin
              if (!run_started_q) begin
                state_q        <= HM_IDLE;
                shield_q       <= 1'b0;
                unc_bus_hold_q <= 1'b0;
              end
            end else if (p0_cached_q) begin
              state_q <= HM_RUN_LAUNCH;
            end else begin
              // Uncached store reads vs3 in HM_RUN_UNC_RD while the registered
              // uncached-port grant settles; uncached load enters
              // HM_RUN_UNC_PRE to consume the grant on the next cycle.
              state_q <= is_store_q ? HM_RUN_UNC_RD : HM_RUN_UNC_PRE;
            end
          end

          HM_RUN_LAUNCH: begin
            if (!head_matches_q) begin
              if (!run_started_q) begin
                state_q        <= HM_IDLE;
                shield_q       <= 1'b0;
                unc_bus_hold_q <= 1'b0;
              end
            end else begin
              run_started_q <= 1'b1;
              state_q       <= HM_RUN_WAIT;
            end
          end

          HM_RUN_WAIT: begin
            if (i_vmu_done && i_vmu_run_error) begin
              // The VMU has drained the whole field or group without
              // writing any of its load bytes. Keep the shield up through
              // the trap or trim, even when more segment fields remain.
              if (ff_trim) begin
                trim_q    <= 1'b1;
                trim_vl_q <= run_elem_q;
                state_q   <= HM_CDB_OK;
              end else begin
                fault_cause_q     <= access_fault_cause;
                fault_tval_q      <= i_vmu_run_error_upper ? field_upper_va : field_va;
                fault_vstart_q    <= run_elem_q;
                fault_vstart_en_q <= 1'b1;
                fault_pending_q   <= 1'b1;
                state_q           <= HM_CDB_FAULT;
              end
            end else if (i_vmu_done && (field_q != nf_q)) begin
              // The segment's next field, under the shield already up.
              field_q <= field_q + 3'd1;
              field_vd_q <= field_vd_q + (5'd1 << emul_regs_log2_q);
              field_off_q <= next_field_off;
              unc_bus_hold_q <= !next_field_is_cached;
              state_q        <= next_field_is_cached ? HM_RUN_LAUNCH :
                                is_store_q ? HM_RUN_UNC_RD : HM_RUN_UNC_PRE;
            end else if (i_vmu_done) begin
              if (run_last_q == last_active_elem_q) begin
                state_q <= HM_CDB_OK;
              end else begin
                shield_q   <= 1'b0;
                run_elem_q <= run_last_q + 16'd1;
                run_addr_q <= run_next_addr_q;
                state_q    <= HM_RUN_SEEK;
              end
            end
          end

          // o_vrf_read_addr presents the index register in this cycle.
          HM_RUN_IDX: begin
            if (!midrun_mismatch_hold && i_vrf_read_grant) begin
              idx_vrf_cap_q <= 1'b0;
              state_q       <= HM_RUN_IDX_CAP;
            end
          end

          // The run stops at a faulting element above 0 and completes; vl
          // becomes that element at retirement. Yield while unshielded if an
          // interrupt or debug halt is armed; otherwise raise the shield and,
          // once elements have already run, complete directly without a settle
          // cycle (a flush from an earlier take cancels completion).
          HM_RUN_TRIM: begin
            trim_q    <= 1'b1;
            trim_vl_q <= run_elem_q;
            if (!head_matches_q || i_int_take_armed) begin
              if (!run_started_q) state_q <= HM_IDLE;
            end else begin
              shield_q <= 1'b1;
              state_q  <= run_started_q ? HM_CDB_OK : HM_RUN_TRIM_SETTLE;
            end
          end

          HM_RUN_TRIM_SETTLE: begin
            if (!head_matches_q) begin
              if (!run_started_q) begin
                state_q  <= HM_IDLE;
                shield_q <= 1'b0;
              end
            end else begin
              state_q <= HM_CDB_OK;
            end
          end

          HM_RUN_IDX_CAP: begin
            if (midrun_mismatch_hold) begin
              idx_vrf_cap_q <= 1'b1;
            end else begin
              idx_vrf_cap_q <= 1'b0;
              state_q       <= HM_RUN_IDX_ADD;
            end
          end

          HM_RUN_IDX_ADD: begin
            if (!midrun_mismatch_hold) begin
              run_addr_q <= rs1_q + idx_value;
              state_q    <= HM_RUN_ADDR;
            end
          end

          // Uncached store: one cycle to present elem_vrf_reg on the VRF read port.
          HM_RUN_UNC_RD: begin
            if (!head_matches_q) begin
              if (!run_started_q) begin
                state_q        <= HM_IDLE;
                shield_q       <= 1'b0;
                unc_bus_hold_q <= 1'b0;
              end
            end else if (i_vrf_read_grant) begin
              state_q <= HM_RUN_UNC_PRE;
            end
          end

          // Register the single-beat uncached request once cpu_ooo's registered
          // grant (i_unc_port_ready) is asserted.
          HM_RUN_UNC_PRE: begin
            if (!head_matches_q) begin
              if (!run_started_q) begin
                state_q        <= HM_IDLE;
                shield_q       <= 1'b0;
                unc_bus_hold_q <= 1'b0;
              end
            end else if (i_unc_port_ready && !cancel_outputs &&
                         (!is_store_q || (i_vrf_read_grant && vrf_read_d1_q))) begin
              unc_req_q      <= 1'b1;
              unc_is_store_q <= is_store_q;
              unc_addr_q     <= unc_field_pa;
              unc_pbmt_q     <= field_off[12] ? p1_pbmt_q : p0_pbmt_q;
              unc_size_q     <= riscv_pkg::mem_size_e'(eew_log2_q);
              unc_wdata_q    <= is_store_q ? unc_store_wdata : '0;
              unc_wstrb_q    <= is_store_q ? unc_store_wstrb : '0;
              run_started_q  <= 1'b1;
              state_q        <= HM_RUN_UNC_WAIT;
            end
          end

          // First cycle drives the single-shot o_unc_req_valid pulse (unc_req_q);
          // subsequent cycles wait for the single response.
          HM_RUN_UNC_WAIT: begin
            if (!unc_req_q && i_unc_resp_valid) begin
              if (i_unc_resp_error) begin
                unc_bus_hold_q <= 1'b0;
                if (ff_trim) begin
                  trim_q    <= 1'b1;
                  trim_vl_q <= run_elem_q;
                  state_q   <= HM_CDB_OK;
                end else begin
                  fault_cause_q     <= access_fault_cause;
                  fault_tval_q      <= field_va;
                  fault_vstart_q    <= run_elem_q;
                  fault_vstart_en_q <= 1'b1;
                  fault_pending_q   <= 1'b1;
                  state_q           <= HM_CDB_FAULT;
                end
              end else if (!is_store_q) begin
                unc_rdata_q    <= i_unc_resp_data;
                unc_bus_hold_q <= (field_q != nf_q) && !next_field_is_cached;
                state_q        <= HM_RUN_UNC_WB;
              end else if (field_q != nf_q) begin
                field_q        <= field_q + 3'd1;
                field_vd_q     <= field_vd_q + (5'd1 << emul_regs_log2_q);
                field_off_q    <= next_field_off;
                unc_bus_hold_q <= !next_field_is_cached;
                state_q        <= next_field_is_cached ? HM_RUN_LAUNCH : HM_RUN_UNC_RD;
              end else if (run_elem_q == last_active_elem_q) begin
                unc_bus_hold_q <= 1'b0;
                state_q        <= HM_CDB_OK;
              end else begin
                shield_q       <= 1'b0;
                unc_bus_hold_q <= 1'b0;
                run_elem_q     <= run_elem_q + 16'd1;
                run_addr_q     <= run_addr_q + stride_q;
                state_q        <= HM_RUN_SEEK;
              end
            end
          end

          // Commit the uncached load element to the VRF and advance.
          HM_RUN_UNC_WB: begin
            if (field_q != nf_q) begin
              field_q        <= field_q + 3'd1;
              field_vd_q     <= field_vd_q + (5'd1 << emul_regs_log2_q);
              field_off_q    <= next_field_off;
              unc_bus_hold_q <= !next_field_is_cached;
              state_q        <= next_field_is_cached ? HM_RUN_LAUNCH : HM_RUN_UNC_PRE;
            end else if (run_elem_q == last_active_elem_q) begin
              unc_bus_hold_q <= 1'b0;
              state_q        <= HM_CDB_OK;
            end else begin
              shield_q       <= 1'b0;
              unc_bus_hold_q <= 1'b0;
              run_elem_q     <= run_elem_q + 16'd1;
              run_addr_q     <= run_addr_q + stride_q;
              state_q        <= HM_RUN_SEEK;
            end
          end

          default: ;  // HM_FATAL holds until reset
        endcase
      end

      // Cancelled preparation returns to HM_IDLE. Only control state is
      // overridden here, which keeps the cancel inputs off the write enables
      // of the datapath registers above. A register the case loads on this
      // edge holds no live value: the next attempt loads it again before
      // using it (a one-page access still carries a stale second-page PPN in
      // its descriptor, which the VMU never selects). HM_IDLE does not start
      // an attempt on a cancel edge.
      if (prepare_cancel && !fatal_q && !flush_q) begin
        state_q           <= HM_IDLE;
        preparing_q       <= 1'b0;
        wait_q            <= 1'b0;
        walk_reissue_q    <= 1'b0;
        shield_q          <= 1'b0;
        fault_pending_q   <= 1'b0;
        fault_vstart_en_q <= 1'b0;
        run_started_q     <= 1'b0;
        idx_vrf_cap_q     <= 1'b0;
        unc_bus_hold_q    <= 1'b0;
        unc_req_q         <= 1'b0;
      end
    end
  end

  // Register the raw VRF index word in fabric before word selection and the
  // 64-bit base addition (reset-free). Capture once on entry to HM_RUN_IDX_CAP
  // so holding HM_RUN_IDX_CAP on a mid-run head mismatch retains the response.
  always_ff @(posedge i_clk) begin
    if ((state_q == HM_RUN_IDX_CAP) && !idx_vrf_cap_q) begin
      idx_vrf_q   <= i_vrf_read_data;
      idx_group_q <= idx_byte[Log2VlenBytes+:3];
    end
  end

  // --------------------------------------------------------------------------
  // Outputs
  // --------------------------------------------------------------------------
  logic read_regs_now;
  assign dec_needs_mask = !dec_vm && !dec_is_whole && !dec_is_mask;
  always_ff @(posedge i_clk) begin
    if (i_rst) vrf_read_d1_q <= 1'b0;
    else vrf_read_d1_q <= o_vrf_read_en;
  end
  // The wait bubble and the element-seek/settle states reserve the port in
  // advance, so an uncontended read keeps its existing service interval.
  assign o_vrf_read_req = !cancel_outputs &&
      (((state_q == HM_WAIT) && dec_needs_mask) ||
       ((state_q == HM_RUN_SEEK) && idx_q) || (state_q == HM_RUN_IDX) ||
       (is_store_q && ((state_q == HM_RUN_UNC_RD) || (state_q == HM_RUN_UNC_PRE) ||
        ((state_q == HM_RUN_SETTLE) && !p0_cached_q) ||
        ((state_q == HM_RUN_WAIT) && i_vmu_done && !next_field_is_cached) ||
        ((state_q == HM_RUN_UNC_WAIT) && !next_field_is_cached))));
  assign read_regs_now = !cancel_outputs && (state_q == HM_WAIT) && wait_q &&
                         head_matches_q && !i_int_take_armed &&
                         (i_vec_idle || preparing_q) && !prepare_cancel &&
                         !i_csr_wb_pending &&
                         (!dec_needs_mask || i_vrf_read_grant);

  // Capture the scalar register number and ordinary element width with the
  // candidate. Both are ready before the register-file-to-span sum.
  logic [4:0] rf_read_addr_q;
  always_ff @(posedge i_clk) begin
    if (state_q == HM_IDLE) begin
      rf_read_addr_q <= head_insn_q[19:15];
      span_eew_q <= memory_width_log2(head_insn_q[14:12]);
    end else if (state_q == HM_DECODE && dec_strided) rf_read_addr_q <= dec_umop;
  end

  logic read_stride_now;
  assign read_stride_now = !cancel_outputs &&
                           ((state_q == HM_STRIDE_RD) || (state_q == HM_STRIDE_CAP));
  assign o_rf_read_en = read_regs_now || read_stride_now;
  assign o_rf_read_addr = rf_read_addr_q;
  logic read_index_now, read_store_vrf_now;
  assign read_index_now = !cancel_outputs && !midrun_mismatch_hold &&
      (state_q == HM_RUN_IDX) && i_vrf_read_grant;
  assign read_store_vrf_now = !cancel_outputs && !midrun_mismatch_hold &&
      is_store_q && i_vrf_read_grant &&
      ((state_q == HM_RUN_UNC_RD) || (state_q == HM_RUN_UNC_PRE));
  assign o_vrf_read_en = (read_regs_now && dec_needs_mask) || read_index_now || read_store_vrf_now;
  assign o_vrf_read_addr = (state_q == HM_RUN_IDX) ? idx_reg :
      (is_store_q && ((state_q == HM_RUN_UNC_RD) || (state_q == HM_RUN_UNC_PRE))) ?
      elem_vrf_reg : 5'd0;

  assign o_unc_bus_hold = unc_bus_hold_q && !flush_q && !fatal_q;
  assign o_unc_req_valid = unc_req_q && !flush_q && !fatal_q && !i_fatal_stop;
  assign o_unc_req_write = unc_is_store_q;
  assign o_unc_req_addr = unc_addr_q;
  assign o_unc_req_pbmt = unc_pbmt_q;
  assign o_unc_req_size = unc_size_q;
  assign o_unc_req_wdata = unc_wdata_q;
  assign o_unc_req_wstrb = unc_wstrb_q;

  assign o_vrf_write_en = !cancel_outputs && (state_q == HM_RUN_UNC_WB);
  assign o_vrf_write_addr = elem_vrf_reg;
  assign o_vrf_write_data = unc_load_wdata;
  assign o_vrf_write_be = unc_load_wbe;

  assign o_walk_req_valid = !cancel_outputs && head_matches_q &&
                            ((state_q == HM_WALK_REQ_P0) || (state_q == HM_WALK_REQ_P1));
  assign o_walk_vpn = walk_vpn_q;

  assign o_vmt_range_valid = !cancel_outputs && head_matches_q &&
                             ((state_q == HM_COMMIT_SETTLE) || (state_q == HM_PARTIAL_SETTLE));
  assign o_vmt_range_idx = vmt_idx_q;
  assign o_vmt_range_seg0 = seg0_q;
  assign o_vmt_range_seg1 = seg1_q;

  assign o_zero_vmt_done_valid = zero_vmt_done_valid_q;
  assign o_zero_vmt_done_idx = zero_vmt_done_idx_q;

  always_comb begin
    o_vhead_complete = '0;
    if (!cancel_outputs && head_matches_q && !cdb_accepted_q) begin
      if (state_q == HM_CDB_OK) begin
        o_vhead_complete.valid = 1'b1;
        o_vhead_complete.tag   = tag_q;
      end else if (state_q == HM_CDB_FAULT) begin
        o_vhead_complete.valid     = 1'b1;
        o_vhead_complete.tag       = tag_q;
        o_vhead_complete.exception = 1'b1;
        o_vhead_complete.exc_cause = fault_cause_q;
        o_vhead_complete.value     = riscv_pkg::FLEN'(fault_tval_q);
      end
    end
  end

  assign o_cdb_done = o_vhead_complete.valid && i_grant;
  assign o_cdb_done_tag = tag_q;

  // Between elements of a started run (shield down), report the next element
  // index so an interrupt or debug halt updates vstart on the same sideband as
  // a synchronous fault.
  logic run_async_vstart_valid;
  assign run_async_vstart_valid = run_started_q && !shield_q && !flush_q;

  assign o_pmu_active = state_q != HM_IDLE;
  assign o_pmu_wait = (state_q == HM_COMMIT_ARM && !i_span_admit) ||
      state_q == HM_WALK_REQ_P0 || state_q == HM_WALK_WAIT_P0 ||
      state_q == HM_WALK_REQ_P1 || state_q == HM_WALK_WAIT_P1;
  assign o_pmu_run = state_q >= HM_RUN_SEEK && state_q <= HM_RUN_UNC_WB;
  assign o_vmem_head_shield = shield_q;
  // A synchronous vector memory fault is pending for the matching ROB head
  // (HM_CDB_FAULT or HM_WAIT_TRAP) until flush cleanup.
  assign o_vmem_head_fault = fault_pending_q && head_matches_q && !flush_q;
  assign o_vmem_fault_vstart_valid =
      (!flush_q && fault_vstart_en_q &&
       ((state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP))) ||
      run_async_vstart_valid;
  assign o_vmem_fault_vstart = run_async_vstart_valid ? run_elem_q : fault_vstart_q;

  assign o_retire_vload = commit_hit && !is_store_q;
  assign o_retire_vstore = commit_hit && is_store_q;
  assign o_vmem_vs_dirty = vs_dirty_q;
  assign o_vl_trim_valid = commit_hit && trim_q;
  assign o_vl_trim = trim_vl_q;

  logic partial_launch, retire_launch, run_launch;
  assign partial_launch = !cancel_outputs && head_matches_q && (state_q == HM_PARTIAL_SETTLE);
  assign retire_launch = !cancel_outputs && commit_hit && !zero_active_q && !run_q;
  assign run_launch = !cancel_outputs && head_matches_q && (state_q == HM_RUN_LAUNCH);

  // A run descriptor covers one element/field or one checked sector; its segments
  // bound the requests for vec_vmu's check and are not written to the VMT.
  assign o_desc_reserved = !zero_active_q && !run_q &&
      ((state_q == HM_COMMIT_SETTLE) || (state_q == HM_CDB_OK) || (state_q == HM_WAIT_RETIRE));
  assign o_desc_valid = partial_launch || retire_launch || run_launch;
  assign o_desc_ppn0 = (run_q && field_off[12]) ? ppn1_q : ppn0_q;
  assign o_desc_ppn1 = ppn1_q;
  assign o_desc_page_offset = run_q ? field_off[11:0] : va_first_q[11:0];
  assign o_desc_first_elem = first_p0_elem_q;
  // Selected by state alone: a descriptor is valid in HM_PARTIAL_SETTLE only
  // for the partial launch, so the field needs none of the launch terms.
  assign o_desc_last_elem = run_q ? run_last_q :
                            (state_q == HM_PARTIAL_SETTLE) ? last_p0_only_elem_q :
                            last_active_elem_q;
  assign o_desc_eew_log2 = eew_log2_q;
  assign o_desc_run_element = run_q && !run_sector_q;
  assign o_desc_run_sector = run_q && run_sector_q;
  // A span that falls back to an element run takes the run's own layout.
  assign o_desc_stride2 = run_q ? run_stride2_q : stride_span;
  assign o_desc_active_mask = active_mask_q;
  assign o_desc_is_store = is_store_q;
  assign o_desc_vd_vs3 = run_q ? field_vd_q : vd_vs3_q;
  assign o_desc_vmt_idx = vmt_idx_q;
  assign o_desc_free_vmt_on_done = !partial_launch && !run_q;
  assign o_desc_seg0 = seg0_q;
  assign o_desc_seg1 = seg1_q;

`ifndef SYNTHESIS
`ifndef FORMAL
  logic hm_reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (i_rst) hm_reset_seen_q <= 1'b1;
    if (hm_reset_seen_q && !i_rst) begin
      assert (!use_cached_decode || (!dec_illegal &&
          cached_desc == {dec_eew_log2, dec_emul_regs_log2}));
      // Preparation owns metadata only. The terminal arm clears preparing_q
      // before any shield, publication or data access becomes visible.
      assert (!preparing_q || !(o_vmt_range_valid || o_desc_valid || o_cdb_done ||
              o_vmem_head_shield || o_vmem_head_fault || o_unc_req_valid || o_vrf_write_en));
      assert (!preparing_q || !o_vrf_read_en);
      assert (!walk_accept || !walk_owner_pending_q);
      // Completion is presented only while tag_q is the ROB head.
      assert (!o_vhead_complete.valid || (!i_rob_empty && (i_head_tag == tag_q)));
      // A retired non-faulting op waiting in HM_WAIT_RETIRE must never be flushed.
      assert (!((state_q == HM_WAIT_RETIRE) && i_flush_all));
      // The registered commit of the instruction arrives in HM_WAIT_RETIRE,
      // never in HM_CDB_OK, where commit_hit would miss it. The CDB is
      // registered before the ROB and the commit bus is registered again.
      assert (!(i_commit_valid && (i_commit_tag == tag_q) && (state_q == HM_CDB_OK)));
      // Case-C partial launch always stays inside Page 0.
      assert (!partial_launch || (last_p0_only_elem_q < first_p1_elem_q));
      // A run element launches under the shield, from the ROB head, for
      // an active element, and the run never takes Case C's partial path.
      assert (!run_launch || (shield_q && active_mask_q[run_elem_q[ElemIdxW-1:0]]));
      // A held started run issues no descriptor, walk request or VRF read, and
      // preparation never coexists with a started run.
      assert (!midrun_mismatch_hold || !(o_desc_valid || o_walk_req_valid || o_vrf_read_en));
      assert (!(preparing_q && run_started_q));
      assert (!(run_q && (state_q == HM_PARTIAL_ARM)));
      // The VMT range is written only for a span.
      assert (!(o_vmt_range_valid && run_q && !zero_active_q));
      // Between elements of a started run, the reported vstart names an
      // element strictly past the starting vstart and within the active span.
      assert (!(run_async_vstart_valid && ((state_q == HM_IDLE) || (state_q == HM_WAIT_RETIRE))));
      assert (!run_async_vstart_valid ||
              ((run_elem_q > vstart_q) && (run_elem_q <= last_active_elem_q)));
      // Uncached beats launch only under a settled head shield and bus hold
      // for an active element, never alongside a VMU descriptor, and VRF
      // writes belong to shielded uncached loads.
      assert (!o_unc_req_valid || (shield_q && o_unc_bus_hold &&
                                   active_mask_q[run_elem_q[ElemIdxW-1:0]]));
      assert (!(o_unc_req_valid && o_desc_valid));
      assert (!o_vrf_write_en || (!is_store_q && shield_q));
      assert (!(((state_q == HM_WALK_EVAL_P0) && (walk_class[0] == WK_CACHED)) ||
                ((state_q == HM_WALK_EVAL_P1) && (walk_class[1] == WK_CACHED))));
      // Head fault flag matches the synchronous fault states for this head and
      // never stays high during non-faulting completion or retirement wait.
      assert (fault_pending_q == ((state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP)));
      assert (!o_vmem_head_fault || (shield_q && head_matches_q && !flush_q));
      assert (!((state_q == HM_CDB_OK) || (state_q == HM_WAIT_RETIRE)) || !o_vmem_head_fault);
      assert (!(o_vhead_complete.valid && o_vhead_complete.exception) || o_vmem_head_fault);
      assert (!(o_vhead_complete.valid && !o_vhead_complete.exception) || !o_vmem_head_fault);
      // A started run must never see !head_matches_q before HM_WAIT_RETIRE
      // without a full flush (flush_q) or fatal stop (fatal_q): in cpu_ooo
      // (i_head_safe / i_head_tag / i_rob_empty and mispredict_recovery_pending
      // in misprediction_flush_controller), the admitted vector memory op at
      // tag_q cannot retire ahead of its CDB completion and no branch can
      // commit at the ROB head ahead of it, so !head_matches_q before
      // retirement coincides with i_flush_all (flush_q). If !head_matches_q
      // ever occurred standalone, the FSM holds every non-response run state
      // instead of advancing or abandoning to HM_IDLE. The head-control bench
      // drives the ROB head directly to exercise that hold, so it defines
      // FROST_TEST_VEC_HEAD_MISMATCH to drop this system-level check.
`ifndef FROST_TEST_VEC_HEAD_MISMATCH
      assert (!(!flush_q && !fatal_q && !head_matches_q && run_started_q &&
                (state_q != HM_WAIT_RETIRE)));
`endif
    end
  end
`endif
`endif

endmodule : ordinary_vec_head_mmu
