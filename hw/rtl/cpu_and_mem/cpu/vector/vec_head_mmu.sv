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
  unit-stride spans and enabled unmasked tiles with zero vstart while older
  vector work drains. With STRIDE_SPAN = 1 it prepares unmasked strided
  word loads too. Element runs wait for the backend. Other forms wait for the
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
  element's (or segment's) bytes using the same four cached page translations
  as spans and earlier instructions in the same context, checks natural
  alignment on any uncached page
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

  RVY builds check every access against its authorising capability before its
  translation: rs1's in Capability Pointer Mode, ddc in Integer Pointer Mode.
  The capability is decoded once per instruction into registered bounds
  (rvy_span_q) in the cycle after HM_DECODE, which also adds the last address
  of a span captured there. Registered addresses are compared with the bounds
  into a registered verdict:
    - A span is checked whole, from its first to its last active byte, in
      HM_RVY_SPAN, before HM_SPAN2 can commit or translate it. Bounds are one
      interval, so the verdict holds for each active element. A refused span
      becomes an element run, which finds the first element that fails.
      A strided load that STRIDE_SPAN runs as a span is checked the same way:
      the words it skips lie between its first and its last element. So is a
      prepared tile whose elements leave no gap; refused, it starts again from
      its first element in HM_TILE_RESTART.
    - A run element is checked in HM_RUN_SPLIT, a segment as a whole, and
      HM_CHECK_P0 needs the verdict before translation, the reuse table and
      every access. The rest of a sector group needs its own verdict, made in
      HM_CHECK_P0; without it the element goes alone. A tile's elements are
      run elements in the order it accesses them, which vstart counts; each
      has its own verdict, whatever ran before the tile started again.
    - A refused element raises a CHERI load or store fault with vstart naming
      it and xtval its address, ahead of alignment and page faults, or trims
      vl as other faults do. Nothing of a refused segment is accessed; xtval
      is the first byte of its first refused field, found in HM_RVY_FIELD_*.
  Elements that are not active are not checked. In Integer Pointer Mode the
  addresses compared are those after pointer masking, below. A range that runs
  past the end of the masked address space is refused by finite bounds, so a
  span there runs as elements, each masked and checked alone, and a segment's
  fields are masked and checked singly. If every field of such a segment is
  allowed, its first byte is still outside every memory region, and it raises
  the access fault. Capability Pointer Mode does not mask (csr_file).

  Element addresses take the Ssnpm pointer-masking transform of the data mode
  sampled with the translation state (riscv_pkg::pm_tval, sign extension under
  Sv39 and zero extension under Bare) before translation, and a fault's xtval
  is the transformed address. A load whose head-executed part (Case C or an
  element of a run) writes the VRF reports it on o_vmem_vs_dirty, so
  mstatus.VS becomes Dirty even when the following fault does not trap (Debug
  Mode).
*/
module vec_head_mmu #(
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
    // Unmasked ordinary spans, tiles and (with STRIDE_SPAN) strided
    // word loads can prepare while older work drains.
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

    // Integer RF extra read port (rs1; an RVY build reads its capability)
    output logic                                   o_rf_read_en,
    output logic             [                4:0] o_rf_read_addr,
    input  logic             [riscv_pkg::ValW-1:0] i_rf_read_data,
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: Integer Pointer Mode, where ddc authorises data accesses, and
    // ddc decoded for that check (csr_file, registered), with the cycle after
    // ddc changes, when the decode settles.
    input  logic                                   i_rvy_int_mode = 1'b0,
    input  riscv_pkg::yacc_t                       i_rvy_ddc_acc = '0,
    input  logic                                   i_rvy_ddc_settling = 1'b0,
`endif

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
  localparam logic [2:0] ZvvmEnabled = riscv_pkg::zvvm_datapaths(1'b1, VLEN);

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
    // First active index in a register needs a read, capture and address add.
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
`ifdef FROST_RVY
    // The capability check of a span, and the search for the first refused
    // field of a refused segment: address, verdict, step
    HM_RVY_SPAN,
    HM_RVY_FIELD_ADDR,
    HM_RVY_FIELD_CHECK,
    HM_RVY_FIELD_NEXT,
`endif
    HM_PREPARED,
    // Zvvm tile load/store leading-dimension step and element-path restart
    HM_TILE_STEP,
    HM_TILE_RESTART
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
  logic dec_seg, dec_unit_seg, dec_ff, dec_tile;
  logic tile_mode, tile_trans, tile_span_ok;
  logic dec_tile_q;
  // A full e8,m8 transfer can name element 511 at VLEN 512.
  localparam int unsigned TileIndexW = (VLEN == 512) ? 9 : 8;
  logic [TileIndexW-1:0] tile_desc_elem;
  logic [XLEN-1:0] tile_next_addr;
  logic dec_needs_mask, vrf_read_d1_q;
  logic [4:0] dec_vd_vs3, dec_rs1, dec_umop;
  logic [2:0] dec_width, dec_nf;
  // The width field's EEW (an indexed form's index EEW) and the data EEW
  logic [1:0] dec_weew_log2, dec_eew_log2, dec_mop;

  assign dec_tile     = ZvvmEnabled[0] && dec_tile_q;
  assign dec_is_store = insn_q[5];
  assign dec_vd_vs3   = insn_q[11:7];
  assign dec_width    = insn_q[14:12];
  assign dec_rs1      = insn_q[19:15];
  // lumop/sumop for unit-stride addressing, rs2 (the stride or tile leading
  // dimension) for strided/tile, vs2 (the index group) for indexed
  assign dec_umop     = insn_q[24:20];
  assign dec_vm       = insn_q[25];
  assign dec_mop      = insn_q[27:26];
  assign dec_nf       = insn_q[31:29];
  assign dec_strided  = !dec_tile && (dec_mop == 2'b10);
  assign dec_indexed  = !dec_tile && dec_mop[0];
  // A segment form: nf > 0 on any addressing but whole-register (nf counts
  // registers there); mask and tile forms have no segment fields.
  assign dec_seg      = !dec_tile && (dec_nf != 3'd0) && !dec_is_whole;
  // Fault-only-first (lumop 10000) runs as a unit-stride segment form,
  // with one field when nf = 0.
  assign dec_ff       = !dec_tile && (dec_mop == 2'b00) && (dec_umop == 5'b10000);
  assign dec_unit_seg = (dec_seg || dec_ff) && (dec_mop == 2'b00);
  assign dec_is_whole = !dec_tile && (dec_mop == 2'b00) && (dec_umop == 5'b01000);
  wire mask_encoding = (dec_mop == 2'b00) && (dec_umop == 5'b01011);
  assign dec_is_mask = !dec_tile && mask_encoding;

  function automatic logic [1:0] memory_width_log2(input logic [2:0] width);
    case (width)
      3'b000:  memory_width_log2 = 2'd0;
      3'b101:  memory_width_log2 = 2'd1;
      3'b110:  memory_width_log2 = 2'd2;
      default: memory_width_log2 = 2'd3;
    endcase
  endfunction
  assign dec_weew_log2 = dec_is_mask ? 2'd0 : memory_width_log2(dec_width);

  // Compute ordinary group bounds in parallel with tile selection.
  // Tiles use LMUL directly and have their own legality check. Preserve
  // the actual width field above for the captured index width.
  wire [1:0] ordinary_weew = mask_encoding ? 2'd0 : memory_width_log2(dec_width);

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
  logic [1:0] dec_emul_regs_log2, ordinary_regs_log2;
  logic [6:0] dec_seg_regs, dec_seg_hi, dec_seg_bytes;
  logic dec_seg_bad, dec_seg_idx_overlap;
  logic dec_illegal;
  logic [15:0] dec_evl;
  logic dec_ordinary_span;
  logic [15:0] dec_span_last;
  assign dec_ordinary_span = !dec_tile && dec_vm && (dec_mop == 2'b00) &&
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
  // span_step is log2 of the distance between elements in a captured span's
  // bounds. stride_span_take turns the strided load in HM_SPAN0 into a span,
  // and stride_span marks that load until the next decode.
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
    // Data EEW: SEW for an indexed or tile form, else the width field's. EMUL
    // from the width field's EEW: the data EMUL, or an indexed form's index EMUL.
    dec_eew_log2 = (dec_indexed || dec_tile) ? dec_vsew[1:0] : dec_weew_log2;
    dec_emul_log2 = dec_lmul_log2 + $signed({3'b000, ordinary_weew}) -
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
    // Indexed data uses LMUL. Tile instructions never consume segment
    // bounds, so choose their group size only for descriptor capture.
    dec_data_emul_log2 = dec_mop[0] ? dec_lmul_log2 : dec_emul_log2;
    ordinary_regs_log2 = (dec_data_emul_log2 > 5'sd0) ? dec_data_emul_log2[1:0] : 2'd0;
    dec_emul_regs_log2 = dec_tile ?
        ((dec_lmul_log2 > 5'sd0) ? dec_lmul_log2[1:0] : 2'd0) : ordinary_regs_log2;
    dec_seg_regs = 7'({1'b0, dec_nf} + 4'd1) << ordinary_regs_log2;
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
    if (dec_tile) begin
      dec_illegal = riscv_pkg::vector_tile_illegal(vtype_q, insn_q, VLEN, vl_q);
      dec_evl     = vl_q;
    end else if (dec_is_whole) begin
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
  // Page splitting and PMA then use the registered address pair. With
  // capabilities the last byte is added one cycle later, while the authority
  // is decoded, from the registered base: the sum does not follow the read of
  // the integer registers.
  logic [XLEN-1:0] operand_base, operand_last_end, operand_byte_mask;
  assign operand_base = (dec_rs1 == 5'd0) ? '0 : i_rf_read_data[XLEN-1:0];
  assign operand_byte_mask = {
    61'd0, (span_eew_q == 2'd3), (span_eew_q >= 2'd2), (span_eew_q >= 2'd1)
  };
  // VL and both widths are available in HM_WAIT. Capture the last
  // byte offset before the scalar operand arrives to keep the shift
  // and subtraction off the address adder feeding the page check.
  logic [18:0] span_offset;
  if (ZvvmEnabled[0]) begin : gen_span_offset
    logic [15:0] bounded_last;
    assign bounded_last = ((i_vl < 16'(VLEN)) ? i_vl : 16'(VLEN)) - 16'd1;
    always_ff @(posedge i_clk) begin
      if (state_q == HM_WAIT)
        span_offset <= (19'(bounded_last) << span_step) | 19'(operand_byte_mask);
    end
  end else begin : gen_no_span_offset
    assign span_offset = (19'(dec_span_last) << span_step) | 19'(operand_byte_mask);
  end
`ifdef FROST_RVY
  assign operand_last_end = rs1_q + 64'(span_offset);
`else
  assign operand_last_end = operand_base + 64'(span_offset);
`endif
  // Negate 4096 plus the offset in 13 bits, then shift right by the log2 of
  // the element size in bytes. A nonzero low part borrows one from the field
  // above it.
  (* keep = "true" *) logic [12:0] page_elems_low_clear, page_elems_low_set;
  (* keep = "true" *)logic [12:0] page_offset_low;
  logic [12:0] operand_page_elems;
  for (genvar b = 0; b < 13; b++) begin : gen_page_elems
    // The offset bits that a width can shift here; bit 12 stands for 4096.
    localparam logic [3:0] InPage = 4'(16'h1fff >> b);
    logic [3:0] field;
    assign field = 4'({4'b0001, operand_base[11:0]} >> b);
    assign page_elems_low_clear[b] = 1'(((-field) & InPage) >> span_eew_q);
    assign page_elems_low_set[b] = 1'(((~field) & InPage) >> span_eew_q);
    assign page_offset_low[b] = |(operand_base[11:0] & 12'((13'd1 << b) - 13'd1));
    assign operand_page_elems[b] =
        page_offset_low[b] ? page_elems_low_set[b] : page_elems_low_clear[b];
  end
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
  // Reuse the same step on a masked skip and at HM_RUN_ADDR.
  logic [XLEN-1:0] next_element_addr;
  assign next_element_addr = tile_mode ? tile_next_addr : (run_addr_q + stride_q);
  assign run_va_d = riscv_pkg::pm_tval(run_addr_q, pm_mode_q, translate_q);
  assign run_va_last_d = riscv_pkg::pm_tval(run_addr_q + seg_last_q, pm_mode_q, translate_q);

  // Form only naturally aligned loads wholly inside the current sector.
  // The page verdict is still taken for the first active element before
  // HM_RUN_ARM selects this candidate. Masked bytes retain their VRF values.
  assign sector_stride2 = !tile_mode && (insn_q[27:26] == 2'b10) &&
      (eew_log2_q == 2'd2) && (stride_q == 64'd8);
  assign sector_candidate = !tile_mode && !is_store_q && !idx_q && (nf_q == 3'd0) &&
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
  // one), and the zero-extended value from the captured register. Each
  // attempt reads its first active index even at nonzero vstart. Once a
  // descriptor has launched, run_started_q qualifies the most recent
  // capture until the attempt ends. Compare all three register-offset bits
  // because masked elements can skip a register boundary.
  //
  // No other instruction can change this operand during a run. A legal
  // overlapping load only writes bytes of this or earlier indices. Keeping
  // the original register also preserves the indices above those bytes.
  // An interrupt restarts with run_started_q clear and reads the VRF again.
  localparam int unsigned Log2VlenBytes = $clog2(VlenBytes);
  logic [15:0] idx_byte;
  logic [ 4:0] idx_reg;
  logic [2:0] idx_group, idx_group_q;
  logic idx_reuse;
  logic [XLEN-1:0] idx_addr;
  logic [63:0] idx_word, idx_shifted;
  logic [XLEN-1:0] idx_value;
  // The same mask decision drives the 64-bit step and all of the
  // TileWalk counters. Share it outside the address mux.
  logic run_active;
  assign run_active = active_mask_q[run_elem_q[ElemIdxW-1:0]];
  assign idx_byte = run_elem_q << ieew_log2_q;
  assign idx_group = idx_byte[Log2VlenBytes+:3];
  assign idx_reg = vs2_q + {2'b00, idx_group};
  assign idx_reuse = run_started_q && (idx_group == idx_group_q);
  assign idx_addr = rs1_q + idx_value;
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

  assign elem_byte = (tile_mode ? 16'(tile_desc_elem) : run_elem_q) << eew_log2_q;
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
  // is read by these ordinary, fully active unit-stride, strided or tile forms.
  logic head_is_tile, prepare_tile;
  assign head_is_tile = riscv_pkg::vector_tile_ok(head_insn_q, ZvvmEnabled[0]);
  assign prepare_unit = !head_is_tile && i_prepare_enable && head_insn_q[25] &&
      (head_insn_q[27:26] == 2'b00) && (head_insn_q[31:29] == 3'd0) &&
      (head_insn_q[24:20] == 5'd0) && (i_vstart == 16'd0) && (i_vl != 16'd0);
  // A strided load reads no v0 or index register either. Its stride is not
  // known here, so with STRIDE_SPAN every unmasked strided word load prepares.
  assign prepare_stride = !head_is_tile && STRIDE_SPAN && i_prepare_enable && head_insn_q[25] &&
      !head_insn_q[5] && (head_insn_q[31:26] == 6'b000010) &&
      (head_insn_q[14:12] == 3'b110) && (i_vstart == 16'd0) && (i_vl != 16'd0);
  assign prepare_tile = ZvvmEnabled[0] && i_prepare_enable && head_is_tile &&
      head_insn_q[25] && (i_vstart == 16'd0) && (i_vl != 16'd0);
  assign prepare_eligible = prepare_unit || prepare_stride || prepare_tile;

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
          stride_span_q <= !tile_mode && !is_store_q && vm_q && (nf_q == 3'd0) &&
              (eew_log2_q == 2'd2) && (vstart_q == 16'd0) && !zero_active_q &&
              (rs1_q[1:0] == 2'b00) && !span_has_p1;
        end
        HM_SPAN0: stride_span_q <= stride_span_take;
        HM_TILE_RESTART: if (ZvvmEnabled[0]) stride_span_q <= 1'b0;
        default: ;
      endcase
    end
    assign span_step = span_step_q;
    assign stride_span = stride_span_q;
    assign stride_span_take = !tile_mode && stride_span_q && (stride_q == 64'd8);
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

  // Svvptc requires older stores to finish before a shared walk starts.
  // A hit here uses an already accessible, positive translation.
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

  // Only a positive cached result under the sampled context can be reused.
  // Save both access rights even when the fill was a load. The walk owner
  // tracks the instruction epoch separately from the resident translation.
  logic reuse_clear, reuse_fill, reuse_context_changed;
  logic [1:0] reuse_lookup, reuse_hold, reuse_use, reuse_hit;
  logic [1:0] reuse_fill_permission;
  logic [riscv_pkg::VmtPpnBits-1:0] reuse_ppn0, reuse_ppn1, reuse_fill_ppn;
  logic [3:0] reuse_valid;
  logic [1:0] reuse_victim;
  logic [3:0][riscv_pkg::Sv39VpnBits-1:0] reuse_vpn;
  logic [3:0][riscv_pkg::VmtPpnBits-1:0] reuse_frame;
  logic [3:0][1:0] reuse_permission;
  assign reuse_fill_permission[0] = ma_pkg::leaf_perm_ok(
      1'b0,
      i_walk_resp.perm_r,
      i_walk_resp.perm_w,
      i_walk_resp.perm_x,
      i_walk_resp.perm_u,
      i_walk_resp.perm_d,
      eff_priv_u_q,
      sum_q,
      mxr_q
  );
  assign reuse_fill_permission[1] = ma_pkg::leaf_perm_ok(
      1'b1,
      i_walk_resp.perm_r,
      i_walk_resp.perm_w,
      i_walk_resp.perm_x,
      i_walk_resp.perm_u,
      i_walk_resp.perm_d,
      eff_priv_u_q,
      sum_q,
      mxr_q
  );
  assign reuse_context_changed = (i_translate != translate_q) ||
      (i_eff_priv_u != eff_priv_u_q) || (i_sum != sum_q) || (i_mxr != mxr_q) ||
      (i_pm_mode != pm_mode_q);
  // The CPU folds satp, SFENCE.VMA and SINVAL.VMA into the same discard.
  // Core contract: any i_tlb_invalidate while a non-run span has already
  // latched ppn0_q is accompanied by i_flush_all (SFENCE/SINVAL only execute
  // at ROB head; satp/mstatus writes flush). A full squash (including debug or
  // trap cleanup) or fatal stop cancels outputs immediately. Drop faulting and
  // trimmed commands at publication. A partial squash only cancels unpublished
  // work through prepare_cancel.
  assign reuse_clear = i_tlb_invalidate || cancel_outputs || !i_translate ||
      reuse_context_changed || (state_q == HM_CDB_FAULT) ||
      ((state_q == HM_CDB_OK) && trim_q) || (ZvvmEnabled[0] && (state_q == HM_TILE_RESTART));
  // Reset overrides both page-check branches and clears table validity
  // at the edge. An invalid payload can still sample a matching reply.
  assign reuse_fill = translate_q && !prepare_cancel && !walk_reissue_q &&
                      !reuse_clear && walk_resp_match &&
                      (((state_q == HM_WALK_WAIT_P0) && walk_cached_fast[0]) ||
                       ((state_q == HM_WALK_WAIT_P1) && walk_cached_fast[1]));
  assign reuse_fill_ppn = (state_q == HM_WALK_WAIT_P1) ? walk_pa[1][12+:riscv_pkg::VmtPpnBits] :
                                                         walk_pa[0][12+:riscv_pkg::VmtPpnBits];
  // Look up each page one cycle before its check. On a split span P0
  // enters its check after the P1 fault address has been calculated.
  assign reuse_lookup[0] = translate_q && ((state_q == HM_RUN_SPLIT) ||
      (state_q == HM_SPAN2) || (state_q == HM_P1_SPAN1_TVAL));
  assign reuse_hold[0] = (state_q == HM_CHECK_P0);
  assign reuse_lookup[1] = translate_q &&
      ((state_q == HM_CHECK_P0) || (state_q == HM_WALK_WAIT_P0) || (state_q == HM_WALK_EVAL_P0));
  assign reuse_hold[1] = (state_q == HM_CHECK_P1);
  logic access_refused;
  logic reuse_take0, reuse_take1;
  assign reuse_take0  = reuse_hit[0] && !walk_reissue_q && !reuse_clear && !access_refused;
  assign reuse_take1  = reuse_hit[1] && !xlate_stale_q && !reuse_clear;
  assign reuse_use[0] = (state_q == HM_CHECK_P0) && translate_q && va_canonical[0] && reuse_take0;
  assign reuse_use[1] = (state_q == HM_CHECK_P1) && translate_q && va_canonical[1] && reuse_take1;

  vec_page_reuse u_page_reuse (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_clear(reuse_clear),
      .i_fill_valid(reuse_fill),
      .i_fill_vpn(walk_vpn_q),
      .i_fill_ppn(reuse_fill_ppn),
      .i_fill_permission(reuse_fill_permission),
      .i_lookup(reuse_lookup),
      .i_hold(reuse_hold),
      .i_lookup_vpn0(check_va[0][38:12]),
      .i_lookup_vpn1(check_va[1][38:12]),
      .i_store(is_store_q),
      .o_hit(reuse_hit),
      .o_ppn0(reuse_ppn0),
      .o_ppn1(reuse_ppn1),
      .o_valid(reuse_valid),
      .o_victim(reuse_victim),
      .o_vpn(reuse_vpn),
      .o_frame(reuse_frame),
      .o_permission(reuse_permission)
  );

`ifdef FROST_RVY
  // The capability check. HM_DECODE registers rs1's whole value; the next
  // cycle decodes it, or takes ddc's decode in Integer Pointer Mode, into the
  // bounds and static verdict that hold for the rest of the instruction
  // (rvy_span_valid_q). The range compared is that of the addresses in
  // va_first_q and va_last_end_q: a span's active bytes, a run element's or
  // segment's bytes, or one field's in the search below.
  riscv_pkg::yval_t  rvy_rs1_q;
  riscv_pkg::yacc_t  rvy_authority;
  riscv_pkg::yspan_t rvy_span_q;
  logic rvy_decode_q, rvy_span_valid_q;
  logic rvy_range_ok, rvy_group_range_ok;
  // rvy_ok_q: the capability allows the span or the run element whose
  // addresses are registered. rvy_field_ok_q: the field under search.
  logic rvy_ok_q, rvy_field_ok_q;
  logic [4:0] rvy_group_last_q;
  riscv_pkg::exc_cause_t cheri_fault_cause;
`ifdef FROST_RVY_HYBRID
  assign rvy_authority = i_rvy_int_mode ? i_rvy_ddc_acc : riscv_pkg::yaccess_decode(rvy_rs1_q);
`else
  assign rvy_authority = riscv_pkg::yaccess_decode(rvy_rs1_q);
`endif
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      rvy_decode_q <= 1'b0;
      rvy_span_valid_q <= 1'b0;
    end else begin
      rvy_decode_q <= (state_q == HM_DECODE);
      rvy_span_valid_q <= (state_q != HM_DECODE) && (rvy_decode_q || rvy_span_valid_q);
    end
    if (state_q == HM_DECODE)
      rvy_rs1_q <= (dec_rs1 == 5'd0) ? '0 : riscv_pkg::yval_t'(i_rf_read_data);
    if (rvy_decode_q) rvy_span_q <= riscv_pkg::yspan_decode(rvy_authority, is_store_q);
  end
`ifdef FROST_RVY_HYBRID
  assign rvy_range_ok = rvy_span_valid_q && riscv_pkg::yspan_pm_ok(
      rvy_span_q, va_first_q, va_last_end_q, translate_q, pm_mode_q
  );
`else
  assign rvy_range_ok = rvy_span_valid_q && riscv_pkg::yspan_ok(
      rvy_span_q, va_first_q, va_last_end_q, translate_q
  );
`endif
  // A group ends in the sector its first element starts, at the last byte of
  // its last element (rvy_group_last_q, registered in HM_RUN_SPLIT), so it
  // never runs past the end of the masked address space.
  assign rvy_group_range_ok = rvy_span_valid_q && riscv_pkg::yspan_ok(
      rvy_span_q, va_first_q, {va_first_q[XLEN-1:5], rvy_group_last_q}, translate_q
  );
  assign cheri_fault_cause = is_store_q ?
      riscv_pkg::ExcCodeCheriStoreFault : riscv_pkg::ExcCodeCheriLoadFault;
  assign access_refused = !rvy_ok_q;
`else
  assign access_refused = 1'b0;
`endif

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
`ifdef FROST_RVY
      rvy_ok_q       <= 1'b0;
      rvy_field_ok_q <= 1'b0;
`endif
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
              dec_tile_q      <= head_is_tile;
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
`ifdef FROST_RVY
            rvy_ok_q <= 1'b0;
`endif
            if (!head_matches_q || i_int_take_armed) begin
              state_q <= HM_IDLE;
            end else begin
              rs1_q              <= (dec_rs1 == 5'd0) ? '0 : i_rf_read_data[XLEN-1:0];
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
                va_first_q <= riscv_pkg::pm_tval(operand_base, pm_mode_q, translate_q);
`ifndef FROST_RVY
                va_last_end_q <= riscv_pkg::pm_tval(operand_last_end, pm_mode_q, translate_q);
`endif
                run_addr_q <= operand_base;
              end
              // Only an ordinary captured span consumes this value. A
              // strided span stays in one page, and HM_SPAN1_ADD supplies
              // its own index on every path that needs the general split.
              if (ZvvmEnabled[0]) cand_p1_q <= 16'(operand_page_elems);
              if (!use_cached_decode && dec_illegal) begin
                fault_vstart_en_q <= 1'b0;
                state_q           <= HM_FAULT_ARM;
              end else if (dec_ordinary_span) begin
                if (vl_q == 16'd0) begin
                  state_q <= HM_COMMIT_ARM;
                end else if (capture_span) begin
                  // STRIDE_SPAN has already captured the same bounds.
                  if (!STRIDE_SPAN) begin
                    va_first_q <= riscv_pkg::pm_tval(operand_base, pm_mode_q, translate_q);
`ifndef FROST_RVY
                    va_last_end_q <= riscv_pkg::pm_tval(operand_last_end, pm_mode_q, translate_q);
`endif
                    run_addr_q <= operand_base;
                  end
                  if (!ZvvmEnabled[0]) cand_p1_q <= 16'(operand_page_elems);
`ifdef FROST_RVY
                  state_q <= HM_RVY_SPAN;
`else
                  state_q <= HM_SPAN2;
`endif
                end else begin
                  state_q <= HM_SPAN1_ADD;
                end
              end else begin
                state_q <= (dec_strided || dec_tile) ? HM_STRIDE_RD : HM_SPAN0;
              end
            end
          end

          // The extra read port presents rs2 (o_rf_read_addr) in both
          // states; the stride or tile leading dimension is taken on the second.
          HM_STRIDE_RD: begin
`ifdef FROST_RVY
            // The last address of a load that may become a span; HM_RVY_SPAN
            // adds that of an ordinary span.
            if (STRIDE_SPAN)
              va_last_end_q <= riscv_pkg::pm_tval(operand_last_end, pm_mode_q, translate_q);
`endif
            state_q <= HM_STRIDE_CAP;
          end

          HM_STRIDE_CAP: begin
            stride_q <= (dec_umop == 5'd0) ? '0 : i_rf_read_data[XLEN-1:0];
            state_q  <= tile_mode ? HM_TILE_STEP : HM_SPAN0;
          end

          HM_TILE_STEP: state_q <= HM_SPAN0;

          HM_TILE_RESTART: begin
            run_q               <= 1'b1;
            run_started_q       <= 1'b0;
            run_elem_q          <= 16'd0;
            run_addr_q          <= rs1_q;
            fault_vstart_en_q   <= 1'b0;
            fault_pending_q     <= 1'b0;
            sector_candidate_q  <= 1'b0;
            run_sector_q        <= 1'b0;
            run_stride2_q       <= 1'b0;
            trim_q              <= 1'b0;
            idx_q               <= 1'b0;
            idx_vrf_cap_q       <= 1'b0;
            ff_q                <= 1'b0;
            nf_q                <= 3'd0;
            has_p1_q            <= 1'b0;
            has_p0_only_elems_q <= 1'b0;
            unc_bus_hold_q      <= 1'b0;
            walk_reissue_q      <= 1'b0;
            xlate_stale_q       <= 1'b0;
`ifdef FROST_RVY
            rvy_ok_q <= 1'b0;
`endif
            state_q <= HM_RUN_SEEK;
          end

          HM_SPAN0: begin
            grp_lo_any_q <= grp_lo_any_d;
            grp_hi_any_q <= grp_hi_any_d;
            grp_lo_idx_q <= grp_lo_idx_d;
            grp_hi_idx_q <= grp_hi_idx_d;
            state_q      <= HM_SPAN1;
            // Elements 0 to vl - 1 are active and the bounds are registered.
            if (stride_span_take) begin
              run_q <= 1'b0;
`ifdef FROST_RVY
              state_q <= HM_RVY_SPAN;
`else
              state_q <= HM_SPAN2;
`endif
            end
          end

          HM_SPAN1: begin
            if (!red_lo_any) begin
              zero_active_q <= 1'b1;
              state_q       <= HM_COMMIT_ARM;
            end else begin
              zero_active_q <= 1'b0;
              first_p0_elem_q <= 16'(red_lo_elem);
              last_active_elem_q <= 16'(red_hi_elem);
              // Indexed runs and span fallbacks start at the first active
              // element; strided and unit-stride segment runs step from rs1.
              run_elem_q <= (idx_q || !run_q) ? 16'(red_lo_elem) : 16'd0;
              run_addr_q <= rs1_q;
              state_q            <= tile_mode ? (tile_span_ok ? HM_SPAN1_ADD : HM_TILE_RESTART) :
                                    (run_q ? HM_RUN_SEEK : HM_SPAN1_ADD);
            end
          end

          HM_SPAN1_ADD: begin
            va_first_q    <= riscv_pkg::pm_tval(span_va_first, pm_mode_q, translate_q);
            va_last_end_q <= riscv_pkg::pm_tval(span_va_last_end, pm_mode_q, translate_q);
            // Preserve the untransformed first-element address in case either
            // span page maps outside cached DDR and falls back to an element run.
            run_addr_q    <= span_va_first;
            cand_p1_q     <= first_p0_elem_q + 16'(bytes_rem_p0 >> eew_log2_q);
`ifdef FROST_RVY
            state_q <= HM_RVY_SPAN;
`else
            state_q <= HM_SPAN2;
`endif
          end

`ifdef FROST_RVY
          // The span's bytes, first to last active, against the bounds. A
          // span captured in HM_DECODE takes two cycles here: the first
          // decodes the authority and adds the last address.
          HM_RVY_SPAN: begin
            if (!rvy_span_valid_q)
              va_last_end_q <= riscv_pkg::pm_tval(operand_last_end, pm_mode_q, translate_q);
            rvy_ok_q <= rvy_range_ok;
            if (rvy_span_valid_q) state_q <= HM_SPAN2;
          end
`endif

          HM_SPAN2: begin
            has_p1_q       <= span_has_p1;
            p1_mask_q      <= p1_mask_d;
            p0_only_mask_q <= p0_only_mask_d;
            if (access_refused) begin
              // Retry in element order to locate the first refused access.
              // HM_RUN_SEEK restarts a tile at its first memory element.
              run_q   <= 1'b1;
              state_q <= HM_RUN_SEEK;
            end else if (!span_has_p1) begin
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
`ifdef FROST_RVY
              // An element whose sector group is not allowed whole goes alone.
              if (!rvy_group_range_ok) sector_candidate_q <= 1'b0;
`endif
              if (access_refused) begin
`ifdef FROST_RVY
                fault_cause_q <= cheri_fault_cause;
                fault_tval_q <= va_first_q;
                fault_vstart_en_q <= 1'b1;
                state_q           <= ff_trim ? HM_RUN_TRIM :
                                     (nf_q != 3'd0) ? HM_RVY_FIELD_ADDR : HM_FAULT_ARM;
`endif
              end else if (!translate_q) begin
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
                // Only misses need the shared walker and its drain guard.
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

`ifdef FROST_RVY
          // A refused segment: step the registered addresses through its
          // fields to the first that fails, whose first byte is the trap
          // value. The segment's bounds test fails only if a field's does,
          // except for a segment that runs past the end of the masked address
          // space; the last field ends the search in any case.
          HM_RVY_FIELD_ADDR: begin
            if (!midrun_mismatch_hold) begin
`ifdef FROST_RVY_HYBRID
              va_last_end_q <=
                  riscv_pkg::pm_tval(va_first_q + eew_last_byte_mask, pm_mode_q, translate_q);
`else
              va_last_end_q <= va_first_q + eew_last_byte_mask;
`endif
              state_q <= HM_RVY_FIELD_CHECK;
            end
          end

          HM_RVY_FIELD_CHECK: begin
            if (!midrun_mismatch_hold) begin
              rvy_field_ok_q <= rvy_range_ok;
              state_q        <= HM_RVY_FIELD_NEXT;
            end
          end

          HM_RVY_FIELD_NEXT: begin
            if (!midrun_mismatch_hold) begin
              if (!rvy_field_ok_q || (field_q == nf_q)) begin
                fault_tval_q <= va_first_q;
                state_q      <= HM_FAULT_ARM;
`ifdef FROST_RVY_HYBRID
                // Every field is allowed: the segment runs past the end of
                // the masked address space, where there is no memory.
                if (rvy_field_ok_q) begin
                  fault_cause_q <= access_fault_cause;
                  fault_tval_q  <= run_va_d;
                end
`endif
              end else begin
                field_q <= field_q + 3'd1;
`ifdef FROST_RVY_HYBRID
                va_first_q <= riscv_pkg::pm_tval(va_last_end_q + XLEN'(1), pm_mode_q, translate_q);
`else
                va_first_q <= va_last_end_q + XLEN'(1);
`endif
                state_q <= HM_RVY_FIELD_ADDR;
              end
            end
          end
`endif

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

          // A failed linear tile reaches PARTIAL_ARM, FAULT_ARM or
          // RUN_SEEK through the ordinary span exits. Check the saved
          // span bit here, before publishing a fault or starting any
          // transfer. Restart then clears it for the element walk.
          // Case C: Page 0 valid with Page-0-only elements, Page 1 faults.
          HM_PARTIAL_ARM: begin
            if (tile_span_ok) begin
              state_q <= HM_TILE_RESTART;
            end else if (prepare_hold) begin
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
            if (tile_span_ok) begin
              state_q <= HM_TILE_RESTART;
            end else if (prepare_hold) begin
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

          // Reuse the same adder as HM_RUN_IDX_ADD on a register hit.
          // Inactive elements neither read nor replace the snapshot.
          HM_RUN_SEEK: begin
            if (tile_span_ok) begin
              state_q <= HM_TILE_RESTART;
            end else if (prepare_hold) begin
              if (state_q != HM_PREPARED) prepared_resume_q <= state_q;
              state_q         <= HM_PREPARED;
              shield_q        <= 1'b0;
              fault_pending_q <= 1'b0;
            end else begin
              preparing_q <= 1'b0;
              if (!midrun_mismatch_hold) begin
                if (run_active) begin
                  if (idx_q && idx_reuse) run_addr_q <= idx_addr;
                  state_q <= (idx_q && !idx_reuse) ? HM_RUN_IDX : HM_RUN_ADDR;
                end else begin
                  run_elem_q <= run_elem_q + 16'd1;
                  if (!ZvvmEnabled[0]) run_addr_q <= next_element_addr;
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
              run_next_addr_q <= next_element_addr;
              run_sector_q <= 1'b0;
              run_stride2_q <= 1'b0;
              field_q <= '0;
`ifdef FROST_RVY
              rvy_ok_q <= 1'b0;
`endif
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
`ifdef FROST_RVY
              // The element's bytes, all fields of a segment, against the
              // bounds, and where its sector group would end.
              rvy_ok_q <= rvy_range_ok;
              rvy_group_last_q <= run_addr_q[4:0] + eew_last_byte_mask[4:0] +
                  (5'(sector_last_q - run_elem_q) << (sector_stride2 ? 2'd3 : eew_log2_q));
`endif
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
              run_addr_q <= idx_addr;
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
                shield_q <= 1'b0;
                unc_bus_hold_q <= 1'b0;
                run_elem_q <= run_elem_q + 16'd1;
                if (ZvvmEnabled[0]) run_addr_q <= run_next_addr_q;
                else run_addr_q <= run_addr_q + stride_q;
                state_q <= HM_RUN_SEEK;
              end
            end
          end

          // HM_RUN_ADDR already captured the next address for both
          // uncached cases. Only fully cached sector runs replace it.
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
              shield_q <= 1'b0;
              unc_bus_hold_q <= 1'b0;
              run_elem_q <= run_elem_q + 16'd1;
              if (ZvvmEnabled[0]) run_addr_q <= run_next_addr_q;
              else run_addr_q <= run_addr_q + stride_q;
              state_q <= HM_RUN_SEEK;
            end
          end

          default: ;  // HM_FATAL holds until reset
        endcase
        // A masked skip uses the sum immediately. Put its select after
        // the shared span, indexed and completed-run address choices.
        if (ZvvmEnabled[0] && service_state == HM_RUN_SEEK &&
            !prepare_hold && !midrun_mismatch_hold && !run_active)
          run_addr_q <= next_element_addr;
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
    if ((state_q == HM_RUN_IDX_CAP) && !idx_vrf_cap_q) idx_vrf_q <= i_vrf_read_data;
    if ((state_q == HM_RUN_IDX_CAP) && !idx_vrf_cap_q) idx_group_q <= idx_group;
  end

  // Zvvm 0.9.0 tile load/store state, walk recurrence, and
  // register-flat coordinate permutation. All tile registers live inside this
  // generate block so ZvvmTileEnabled = 0 adds zero state or logic.
  if (ZvvmEnabled[0]) begin : gen_zvvm_tile
    logic       tile_q;
    logic       tile_trans_q;
    logic       tile_span_ok_q;
    logic [4:0] tile_e_q;
    localparam int unsigned RowBits = $clog2(VLEN / 32);
    localparam int unsigned LineW   = (VLEN == 512) ? 4 : 3;
    logic [     LineW-1:0] tile_line_q;
    logic [      XLEN-1:0] tile_line_addr_q;
    logic [      XLEN-1:0] tile_elem_step_q;
    logic [      XLEN-1:0] tile_line_step_q;
    logic [           4:0] run_next_e_q;
    logic [     LineW-1:0] run_next_line_q;
    logic [      XLEN-1:0] run_next_line_addr_q;
    logic [TileIndexW-1:0] desc_elem_q;

    // Derived tile geometry from registered eew_log2_q, emul_regs_log2_q, tile_trans_q
    logic [           1:0] tile_lam_log2;
    logic [2:0] tile_lam, tile_ls_log2;
    logic [5:0] tile_linesize, tile_nat_ld;
    logic [4:0] tile_ls_m1;
    logic [4:0] tile_m;
    logic [TileIndexW:0] tile_epr, tile_vlmax, tile_span_bytes;
    logic [12:0] tile_span_page_end;

    assign tile_lam_log2 = (eew_log2_q == 2'd0) ? 2'd2 : (eew_log2_q == 2'd1) ? 2'd1 : 2'd0;
    assign tile_lam = 3'd1 << tile_lam_log2;
    assign tile_ls_log2 = {1'b0, tile_lam_log2} + {1'b0, emul_regs_log2_q};
    assign tile_linesize = 6'd1 << tile_ls_log2;
    assign tile_ls_m1 = 5'(tile_linesize - 6'd1);
    assign tile_m = (eew_log2_q == 2'd3) ? 5'(VLEN / 64) : 5'(VLEN / 32);
    assign tile_epr = (TileIndexW + 1)'(VlenBytes >> eew_log2_q);
    assign tile_vlmax = tile_epr << emul_regs_log2_q;
    assign tile_nat_ld = tile_trans_q ? {1'b0, tile_m} : tile_linesize;

    // Test raw unsigned 64-bit rs2 value for zero before scaling to bytes.
    logic tile_ld_is_zero;
    logic [XLEN-1:0] tile_ld_eff, tile_ld_bytes, tile_eew_bytes;
    logic [XLEN-1:0] tile_elem_step_d, tile_line_step_d;

    assign tile_ld_is_zero  = (stride_q == 64'd0);
    assign tile_ld_eff      = tile_ld_is_zero ? XLEN'(tile_nat_ld) : stride_q;
    assign tile_ld_bytes    = tile_ld_eff << eew_log2_q;
    assign tile_eew_bytes   = XLEN'(1) << eew_log2_q;
    assign tile_elem_step_d = tile_trans_q ? tile_ld_bytes : tile_eew_bytes;
    assign tile_line_step_d = tile_trans_q ? tile_eew_bytes : tile_ld_bytes;

    // Linear-span eligibility & wrap guard (catches 64-bit wrap and Ssnpm PMM7/PMM16 tag carry).
    logic tile_span_wraps, tile_ld_is_lam, tile_ld_is_m, tile_shape_linear, tile_span_ok_d;

    assign tile_span_bytes = vl_q[TileIndexW:0] << eew_log2_q;
    assign tile_span_page_end = {1'b0, rs1_q[11:0]} + 13'(tile_span_bytes);
    assign tile_span_wraps = (&rs1_q[47:12]) && tile_span_page_end[12];
    assign tile_ld_is_lam = (tile_ld_eff == XLEN'(tile_lam));
    assign tile_ld_is_m = (tile_ld_eff == XLEN'(tile_m));
    assign tile_shape_linear  = tile_trans_q
        ? ((tile_lam_log2 == 2'd0) &&
           ((emul_regs_log2_q == 2'd0) || (tile_ld_is_m && (vl_q == 16'(tile_vlmax)))))
        : ((emul_regs_log2_q == 2'd0) && tile_ld_is_lam);
    assign tile_span_ok_d     = preparing_q && vm_q && (vstart_q == 16'd0) && (vl_q != 16'd0) &&
                                !tile_span_wraps && tile_shape_linear;

    // At VLEN 512 compute both possible addresses in parallel. The row
    // boundary then selects a result without driving either carry chain.
    logic             tile_end_of_line;
    logic [      4:0] tile_next_e;
    logic [LineW-1:0] tile_next_line;
    logic [ XLEN-1:0] tile_next_line_addr;

    assign tile_end_of_line = (tile_e_q == tile_ls_m1);
    assign tile_next_e = tile_end_of_line ? 5'd0 : (tile_e_q + 5'd1);
    assign tile_next_line = tile_end_of_line ? (tile_line_q + 1'b1) : tile_line_q;
    if (VLEN == 512) begin : gen_wide_addr
      assign tile_next_addr = tile_end_of_line ? (tile_line_addr_q + tile_line_step_q) :
                              (run_addr_q + tile_elem_step_q);
    end else begin : gen_shared_addr
      assign tile_next_addr = (tile_end_of_line ? tile_line_addr_q : run_addr_q) +
                              (tile_end_of_line ? tile_line_step_q : tile_elem_step_q);
    end
    assign tile_next_line_addr = tile_end_of_line ? tile_next_addr : tile_line_addr_q;

    // Register-flat element coordinate {e_hi, line, e_lo}
    logic [TileIndexW-1:0] tile_reg_elem_d;
    always_comb begin
      unique case (eew_log2_q)
        2'd0:
        tile_reg_elem_d = TileIndexW'({tile_e_q[4:2], tile_line_q[RowBits-1:0], tile_e_q[1:0]});
        2'd1: tile_reg_elem_d = TileIndexW'({tile_e_q[3:1], tile_line_q[RowBits-1:0], tile_e_q[0]});
        2'd2: tile_reg_elem_d = TileIndexW'({tile_e_q[2:0], tile_line_q[RowBits-1:0]});
        default: tile_reg_elem_d = TileIndexW'({tile_e_q[2:0], tile_line_q[RowBits-2:0]});
      endcase
    end

    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        tile_q         <= 1'b0;
        tile_span_ok_q <= 1'b0;
      end else begin
        if (fatal_q || flush_q) begin
          tile_q         <= 1'b0;
          tile_span_ok_q <= 1'b0;
        end else begin
          unique case (service_state)
            HM_IDLE: begin
              tile_q         <= 1'b0;
              tile_span_ok_q <= 1'b0;
            end
            HM_DECODE: begin
              if (head_matches_q && !i_int_take_armed) begin
                tile_q         <= dec_tile;
                tile_trans_q   <= insn_q[26];
                tile_span_ok_q <= 1'b0;
              end else begin
                tile_q         <= 1'b0;
                tile_span_ok_q <= 1'b0;
              end
            end
            HM_TILE_STEP: begin
              tile_elem_step_q <= tile_elem_step_d;
              tile_line_step_q <= tile_line_step_d;
              tile_span_ok_q   <= tile_span_ok_d;
            end
            HM_TILE_RESTART: begin
              tile_e_q         <= 5'd0;
              tile_line_q      <= '0;
              tile_line_addr_q <= rs1_q;
              tile_span_ok_q   <= 1'b0;
            end
            HM_RUN_SEEK: begin
              if (!prepare_hold && !midrun_mismatch_hold && !run_active) begin
                tile_e_q         <= tile_next_e;
                tile_line_q      <= tile_next_line;
                tile_line_addr_q <= tile_next_line_addr;
              end
            end
            HM_RUN_ADDR: begin
              if (!midrun_mismatch_hold) begin
                run_next_e_q         <= tile_next_e;
                run_next_line_q      <= tile_next_line;
                run_next_line_addr_q <= tile_next_line_addr;
                desc_elem_q          <= tile_reg_elem_d;
              end
            end
            HM_RUN_WAIT: begin
              if (i_vmu_done && !i_vmu_run_error && (field_q == nf_q) &&
                  (run_last_q != last_active_elem_q)) begin
                tile_e_q         <= run_next_e_q;
                tile_line_q      <= run_next_line_q;
                tile_line_addr_q <= run_next_line_addr_q;
              end
            end
            HM_RUN_UNC_WAIT: begin
              if (!unc_req_q && i_unc_resp_valid && !i_unc_resp_error && is_store_q &&
                  (field_q == nf_q) && (run_elem_q != last_active_elem_q)) begin
                tile_e_q         <= run_next_e_q;
                tile_line_q      <= run_next_line_q;
                tile_line_addr_q <= run_next_line_addr_q;
              end
            end
            HM_RUN_UNC_WB: begin
              if ((field_q == nf_q) && (run_elem_q != last_active_elem_q)) begin
                tile_e_q         <= run_next_e_q;
                tile_line_q      <= run_next_line_q;
                tile_line_addr_q <= run_next_line_addr_q;
              end
            end
            default: ;
          endcase
        end
        if (prepare_cancel && !fatal_q && !flush_q) begin
          tile_q         <= 1'b0;
          tile_span_ok_q <= 1'b0;
        end
      end
    end

    assign tile_mode      = tile_q;
    assign tile_trans     = tile_trans_q;
    assign tile_span_ok   = tile_span_ok_q;
    assign tile_desc_elem = desc_elem_q;
  end else begin : gen_no_zvvm_tile
    assign tile_mode      = 1'b0;
    assign tile_trans     = 1'b0;
    assign tile_span_ok   = 1'b0;
    assign tile_desc_elem = '0;
    assign tile_next_addr = '0;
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
    end else if (state_q == HM_DECODE && (dec_strided || dec_tile)) rf_read_addr_q <= dec_umop;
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
        o_vhead_complete.value     = riscv_pkg::ValW'(fault_tval_q);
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
  assign o_desc_first_elem = (tile_mode && run_q) ? 16'(tile_desc_elem) : first_p0_elem_q;
  // Selected by state alone: a descriptor is valid in HM_PARTIAL_SETTLE only
  // for the partial launch, so the field needs none of the launch terms.
  assign o_desc_last_elem = run_q ? (tile_mode ? 16'(tile_desc_elem) : run_last_q) :
                            (state_q == HM_PARTIAL_SETTLE) ? last_p0_only_elem_q :
                            last_active_elem_q;
  assign o_desc_eew_log2 = eew_log2_q;
  assign o_desc_run_element = run_q && !run_sector_q;
  assign o_desc_run_sector = run_q && run_sector_q;
  // A span that falls back to an element run takes the run's own layout.
  assign o_desc_stride2 = run_q ? run_stride2_q : (stride_span && !tile_mode);
  assign o_desc_active_mask = (tile_mode && run_q) ? {VLEN{1'b1}} : active_mask_q;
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
      if (state_q == HM_DECODE) begin
        logic signed [4:0] group_log2;
        group_log2 = (dec_indexed || dec_tile) ? dec_lmul_log2 :
            dec_lmul_log2 + $signed({3'b000, dec_weew_log2}) - $signed({3'b000, dec_vsew[1:0]});
        p_decoded_data_group :
        assert (dec_emul_regs_log2 == ((group_log2 > 0) ? group_log2[1:0] : 2'd0));
        // At VLEN 512 a tile transfer still uses at most eight registers.
        // Its sixteen rows are independent of the ordinary segment count.
        if (dec_tile) begin
          p_tile_bounds :
          assert (!dec_seg && !dec_ordinary_span && !use_cached_decode &&
                  (dec_evl == vl_q) && (dec_eew_log2 == vtype_q[4:3]) &&
                  (dec_illegal == riscv_pkg::vector_tile_illegal(
              vtype_q, insn_q, VLEN, vl_q
          )));
          if (!dec_illegal) begin
            p_tile_data_group : assert (dec_emul_regs_log2 == vtype_q[1:0]);
          end
        end
      end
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
      if (ZvvmEnabled[0] && state_q == HM_DECODE)
        p_span_offset_capture :
        assert (64'(span_offset) == ((64'(dec_span_last) << span_step) | operand_byte_mask));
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
`ifdef FROST_RVY
      // Nothing leaves for memory, translation or the VMT without the
      // capability's verdict on the addresses it was formed from. The bounds
      // are decoded before a range is compared, from a settled ddc.
      assert (rvy_ok_q || !((o_vmt_range_valid && !zero_active_q) || o_desc_valid ||
                            o_unc_req_valid || o_walk_req_valid));
      assert ((state_q != HM_RUN_SPLIT) || rvy_span_valid_q);
`ifdef FROST_RVY_HYBRID
      // Debug Mode entry and DRET change ddc with a full flush.
      assert (!(rvy_decode_q && i_rvy_int_mode && i_rvy_ddc_settling && !i_flush_all));
`endif
`endif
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


`ifdef FORMAL
`ifndef VEC_HEAD_MMU_DECODE_CACHE_PROOF
`ifndef VEC_HEAD_MMU_RVY_PROOF
  // The run-hold proof leaves the shared read grant free with every other
  // input; its cover task and the other component tasks assume it.
`ifndef VEC_HEAD_MMU_RUN_HOLD_PROOF
  always_comb assume (i_vrf_read_grant);
`elsif VEC_HEAD_MMU_RUN_HOLD_COVER_PROOF
`ifndef VEC_HEAD_MMU_GRANT_WITNESS
  always_comb assume (i_vrf_read_grant);
`endif
`endif
`ifndef VEC_HEAD_MMU_PREPARE_PROOF
`ifndef VEC_HEAD_MMU_RUN_HOLD_PROOF
  // Retained component tasks exercise the serialized interface. Preparation
  // cancellation and ownership are covered by their dedicated composed tasks.
  always_comb begin
    assume (!i_prepare_enable && !i_span_admit && !i_older_vec_store_busy);
    assume (!i_vcfg_commit_valid && !i_vl_trim_pending && !i_flush_en);
  end
`endif
`endif
`endif
`endif
`endif

`ifdef VEC_HEAD_MMU_PROOF
  logic f_past_valid = 1'b0;
  logic f_cdb_accepted = 1'b0;
  logic f_cdb_registered = 1'b0;
  logic f_launched = 1'b0;
  logic f_retired = 1'b0;
  logic [1:0] f_walks = '0;
  logic f_walk_pending = 1'b0;
  logic [riscv_pkg::Sv39VpnBits-1:0] f_pending_vpn;
  logic [1:0] f_pages_checked = '0;
  (* anyconst *) logic f_page1_fault;
  (* anyconst *) logic f_vmem_clear_d1;
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid)
      assume (i_rst);
      else assume (!i_rst);
    assume (!i_flush_all && !i_fatal_stop && !i_vmu_fatal);
    assume (i_head_tag == 3 && !i_rob_empty && i_head_safe);
    // vec_unit clears the head's vector memory flag one cycle after CDB
    // acceptance through vhead_cdb_done_q (allow both N and N+1 clears).
    assume (i_head_is_vmem == !(f_vmem_clear_d1 ? f_cdb_registered : f_cdb_accepted) &&
            i_head_insn == 32'h02056407);
    assume (i_head_vmt_idx == 0 && i_vec_idle && !i_csr_wb_pending && !i_int_take_armed);
    assume (i_vl == 4 && i_vtype == 9'h10 && i_vstart == 0);
    assume (i_rf_read_data == 64'h400ff8 && i_vrf_read_data == '1);
    assume (i_translate && !i_eff_priv_u && !i_sum && !i_mxr && !i_tlb_invalidate);
    assume (i_unc_port_ready && !i_unc_resp_valid && !i_unc_resp_error && (i_unc_resp_data == '0));
    // The CDB is registered before the ROB, whose earliest (bypass) commit
    // follows in the next cycle, and the commit bus is registered again: the
    // registered commit arrives at least two cycles after the acceptance.
    assume (!i_commit_valid || (f_cdb_registered && !f_page1_fault && !f_retired));
    assume (i_commit_tag == 3 && !i_commit_exception);
    assume (!i_vmu_done || f_launched);
    if (!i_rst) begin
      p_cached_no_unc_req : assert (!o_unc_req_valid && !o_unc_bus_hold && !o_vrf_write_en);
      p_head_fault_state :
      assert (fault_pending_q == ((state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP)));
      if (state_q == HM_WAIT_RETIRE) p_head_fault_low_retire : assert (!o_vmem_head_fault);
    end
    if (i_walk_resp_valid) begin
      assume (f_walk_pending);
      assume (i_walk_resp.vpn == f_pending_vpn);
      assume (i_walk_resp.ppn == (f_pending_vpn == 27'h400 ? 44'h83000 : 44'h83100));
      assume (i_walk_resp.level == 0 && i_walk_resp.pbmt == 0);
      assume (i_walk_resp.perm_r && i_walk_resp.perm_w && i_walk_resp.perm_d);
      assume (!i_walk_resp.perm_u);
      assume (i_walk_resp.fault_kind == ((f_pending_vpn == 27'h401 && f_page1_fault) ?
          riscv_pkg::DFAULT_PAGE : riscv_pkg::DFAULT_NONE));
    end
    if (i_rst) begin
      f_cdb_accepted <= 1'b0;
      f_cdb_registered <= 1'b0;
      f_launched <= 1'b0;
      f_retired <= 1'b0;
      f_walks <= '0;
      f_walk_pending <= 1'b0;
      f_pending_vpn <= '0;
      f_pages_checked <= '0;
    end else begin
      if (o_walk_req_valid && i_walk_req_ready) begin
        f_walk_pending <= 1'b1;
        f_pending_vpn  <= o_walk_vpn;
      end
      if (i_walk_resp_valid) begin
        f_walk_pending <= 1'b0;
        f_walks <= f_walks + 1'b1;
        if (f_pending_vpn == 27'h400) f_pages_checked[0] <= 1'b1;
        if (f_pending_vpn == 27'h401) f_pages_checked[1] <= 1'b1;
      end
      if (o_cdb_done) begin
        f_cdb_accepted <= 1'b1;
        p_single_completion : assert (!f_cdb_accepted);
      end
      if (f_cdb_accepted) f_cdb_registered <= 1'b1;
      if (i_commit_valid) f_retired <= 1'b1;
      // Every commit of the instruction is consumed: it retires the load and
      // launches its descriptor.
      if (i_commit_valid) p_commit_consumed : assert (o_desc_valid && o_retire_vload);
      p_commit_not_early :
      assert (!(i_commit_valid && (i_commit_tag == tag_q) && (state_q == HM_CDB_OK)));
      if (o_desc_valid) begin
        f_launched <= 1'b1;
        p_translate_before_access : assert (f_walks == 2 && f_pages_checked == 2'b11);
        p_single_launch : assert (!f_launched);
        if (f_page1_fault) begin
          p_fault_boundary :
          assert (o_desc_first_elem == 0 && o_desc_last_elem == 1 && o_desc_seg1 == 0);
        end else begin
          p_retirement : assert (i_commit_valid);
        end
      end
      if (o_desc_valid) begin
        p_launch_shield : assert (o_vmem_head_shield);
      end
      if (o_vhead_complete.valid) begin
        p_commit_shield : assert (o_vmem_head_shield && $past(o_vmem_head_shield));
        p_head_fault_exact : assert (o_vmem_head_fault == f_page1_fault);
        p_fault_cause :
        assert (o_vhead_complete.exception == f_page1_fault &&
                (!f_page1_fault ||
                 o_vhead_complete.exc_cause == riscv_pkg::ExcLoadPageFault));
      end
      if ($rose(o_vmem_head_shield)) begin
        p_store_drain : assert ($past(i_sq_committed_empty));
      end
      c_partial : cover (o_desc_valid && f_page1_fault);
      c_retired : cover (o_desc_valid && !f_page1_fault);
      // The commit at the earliest cycle the registered buses allow.
      // Observe the actual head flag between acceptance and commit.
      c_earliest_commit :
      cover (!f_vmem_clear_d1 && i_commit_valid && !$past(
          f_cdb_registered
      ) && !$past(
          i_head_is_vmem
      ));
      c_earliest_commit_d1 :
      cover (f_vmem_clear_d1 && i_commit_valid && !$past(
          f_cdb_registered
      ) && $past(
          i_head_is_vmem
      ));
    end
  end

  // The formatter joins macro arguments onto one line; keep these as written.
  // verilog_format: off
`ifdef VEC_HEAD_MMU_SPAN_LEMMAS
  // Helper lemmas for the span tasks. The older-store drain before each
  // translated walk can last any number of cycles, so every later state can
  // occur at almost any frame of a bounded check, which would have to rebuild
  // each register from its history. These relations give the registers of
  // each reachable state directly. span_lemma_prove proves them, with the
  // properties above, by induction under this environment; bmc and cover
  // assume them.
`ifdef VEC_HEAD_MMU_LEMMA_PROVE
`define VHM_LEMMA(name, prop) name : assert (prop);
`else
`define VHM_LEMMA(name, prop) name : assume (prop);
`endif
  logic f_s_idle, f_s_wait, f_s_span, f_s_p0, f_s_p1, f_s_commit, f_s_partial;
  logic f_s_from_span2, f_s_from_p1_span1, f_s_from_p1_add;
  assign f_s_idle = (state_q == HM_IDLE);
  assign f_s_wait = (state_q == HM_WAIT);
  assign f_s_span = (state_q == HM_SPAN0) || (state_q == HM_SPAN1) || (state_q == HM_SPAN1_ADD) ||
                    (state_q == HM_SPAN2) || (state_q == HM_P1_SPAN0) ||
                    (state_q == HM_P1_SPAN1) || (state_q == HM_P1_SPAN1_ADD) ||
                    (state_q == HM_P1_SPAN1_TVAL);
  assign f_s_p0 = (state_q == HM_CHECK_P0) || (state_q == HM_WALK_REQ_P0) ||
                  (state_q == HM_WALK_WAIT_P0);
  assign f_s_p1 = (state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
                  (state_q == HM_WALK_WAIT_P1);
  assign f_s_commit = (state_q == HM_COMMIT_ARM) || (state_q == HM_COMMIT_SETTLE) ||
                      (state_q == HM_CDB_OK) || (state_q == HM_WAIT_RETIRE);
  assign f_s_partial = (state_q == HM_PARTIAL_ARM) || (state_q == HM_PARTIAL_SETTLE) ||
                       (state_q == HM_PARTIAL_RUN) || (state_q == HM_CDB_FAULT) ||
                       (state_q == HM_WAIT_TRAP);
  assign f_s_from_span2 = (state_q == HM_P1_SPAN0) || (state_q == HM_P1_SPAN1) ||
                          f_s_from_p1_span1;
  assign f_s_from_p1_span1 = (state_q == HM_P1_SPAN1_ADD) || f_s_from_p1_add;
  assign f_s_from_p1_add = (state_q == HM_P1_SPAN1_TVAL) || f_s_p0 || f_s_p1 || f_s_commit ||
                           f_s_partial;
  // Set on the edge out of HM_P1_SPAN1_TVAL, before any drain wait, so it has
  // the same value in every trace of a given length; the facts fixed before
  // the first page check then hold unconditionally once it is set.
  logic f_s_span_seen = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) f_s_span_seen <= 1'b0;
    else if (state_q == HM_P1_SPAN1_TVAL) f_s_span_seen <= 1'b1;
  end
  always_comb begin
    if (f_past_valid) begin
      `VHM_LEMMA(l_s_states,
          f_s_idle || f_s_wait || (state_q == HM_DECODE) || f_s_span || f_s_p0 || f_s_p1 ||
          f_s_commit || f_s_partial)
      `VHM_LEMMA(l_s_span_seen,
          f_s_span_seen == (f_s_p0 || f_s_p1 || f_s_commit || f_s_partial ||
                            (f_s_idle && f_retired)))
      `VHM_LEMMA(l_s_quiet,
          !preparing_q && !run_started_q && !unc_bus_hold_q && !unc_req_q && !walk_reissue_q &&
          p0_cached_q && p1_cached_q && !flush_q && !fatal_q && !zero_vmt_done_valid_q &&
          (span_p1_q == (state_q == HM_P1_SPAN0)) && (head_tag_q == TagW'(3)) &&
          (head_vmt_idx_q == '0) && (head_insn_q == 32'h02056407))
      if (!f_s_idle || f_s_span_seen) begin
        `VHM_LEMMA(l_s_admitted,
            (tag_q == TagW'(3)) && (insn_q == 32'h02056407) && (vmt_idx_q == '0))
      end
      if (!(f_s_idle || f_s_wait) || f_s_span_seen) begin
        `VHM_LEMMA(l_s_sampled,
            (vl_q == 16'd4) && (vtype_q == 9'h10) && (vstart_q == 16'd0) && translate_q &&
            !eff_priv_u_q && !sum_q && !mxr_q)
      end
      if (!(f_s_idle || f_s_wait || (state_q == HM_DECODE)) || f_s_span_seen) begin
        `VHM_LEMMA(l_s_decoded,
            (rs1_q == XLEN'(64'h400ff8)) && !is_store_q && !is_whole_q && !is_mask_q &&
            vm_q && (vd_vs3_q == 5'd8) && (eew_log2_q == 2'd2) && (evl_q == 16'd4) &&
            (active_mask_q == VLEN'(4'hf)) && !run_q && !idx_q && !ff_q && !trim_q &&
            (nf_q == 3'd0) && (emul_regs_log2_q == 2'd0) && (seg_last_q == XLEN'(3)) &&
            (stride_q == XLEN'(4)))
      end
      if (!(f_s_idle || f_s_wait || (state_q == HM_DECODE) || (state_q == HM_SPAN0) ||
            (state_q == HM_SPAN1)) || f_s_span_seen) begin
        `VHM_LEMMA(l_s_span1,
            !zero_active_q && (first_p0_elem_q == 16'd0) && (last_active_elem_q == 16'd3) &&
            (run_elem_q == 16'd0))
      end
      if (((state_q == HM_SPAN2) || f_s_from_span2) || f_s_span_seen) begin
        `VHM_LEMMA(l_s_span_add,
            (va_first_q == XLEN'(64'h400ff8)) && (va_last_end_q == XLEN'(64'h401007)) &&
            (cand_p1_q == 16'd2))
      end
      if (f_s_from_span2 || f_s_span_seen) begin
        `VHM_LEMMA(l_s_span2,
            has_p1_q && (p1_mask_q == VLEN'(4'b1100)) && (p0_only_mask_q == VLEN'(4'b0011)))
      end
      if (f_s_from_p1_span1 || f_s_span_seen) begin
        `VHM_LEMMA(l_s_p1_span1,
            (first_p1_elem_q == 16'd2) && (last_p0_only_elem_q == 16'd1) && has_p0_only_elems_q)
      end
      if (f_s_from_p1_add || f_s_span_seen) begin
        `VHM_LEMMA(l_s_p1_add,
            (va_first_p1_q == XLEN'(64'h401000)) && (va_last_p0_only_end_q == XLEN'(64'h400fff)))
      end
      if (f_s_span_seen) begin
        `VHM_LEMMA(l_s_tval, p1_tval_q == XLEN'(64'h401000))
      end
      if ((state_q == HM_WALK_REQ_P0) || (state_q == HM_WALK_WAIT_P0)) begin
        `VHM_LEMMA(l_s_walk_vpn0, walk_vpn_q == 27'h400)
      end
      if ((state_q == HM_WALK_REQ_P1) || (state_q == HM_WALK_WAIT_P1)) begin
        `VHM_LEMMA(l_s_walk_vpn1, walk_vpn_q == 27'h401)
      end
      // One command starting from reset. Until the first response
      // there is no page to reuse. Its fill cannot satisfy page 1.
      `VHM_LEMMA(l_s_walk_owner,
          ((f_s_span_seen && !f_s_p0) || (reuse_valid == '0 && reuse_victim == '0)) &&
          (!f_s_p1 || (reuse_valid[3:1] == '0 &&
                       (!reuse_valid[0] || reuse_vpn[0] == 27'h400))) &&
          ((state_q != HM_CHECK_P0) || !reuse_hit[0]) &&
          ((state_q != HM_CHECK_P1) || !reuse_hit[1]) &&
          (f_walk_pending == walk_owner_pending_q) &&
          (f_walk_pending == ((state_q == HM_WALK_WAIT_P0) || (state_q == HM_WALK_WAIT_P1))) &&
          (!f_walk_pending || ((f_pending_vpn == walk_vpn_q) && (walk_owner_vpn_q == walk_vpn_q) &&
                               walk_owner_usable_q && (walk_epoch_q == prepare_epoch_q))))
      if (f_s_p1) begin
        `VHM_LEMMA(l_s_page0_done, (f_walks == 2'd1) && (f_pages_checked == 2'b01))
      end else if (f_s_commit || f_s_partial || (f_s_idle && f_retired)) begin
        `VHM_LEMMA(l_s_pages_done, (f_walks == 2'd2) && (f_pages_checked == 2'b11))
      end else begin
        `VHM_LEMMA(l_s_pages_none, (f_walks == 2'd0) && (f_pages_checked == 2'b00))
      end
      `VHM_LEMMA(l_s_outcome,
          (!f_s_commit || !f_page1_fault) && (!f_s_partial || f_page1_fault) &&
          (fault_vstart_en_q == f_s_partial))
      if (f_s_partial) begin
        `VHM_LEMMA(l_s_fault_regs,
            (fault_vstart_q == 16'd2) &&
            (fault_cause_q == riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcLoadPageFault)) &&
            (fault_tval_q == XLEN'(64'h401000)))
      end
      if (f_s_partial && (state_q != HM_PARTIAL_ARM)) begin
        `VHM_LEMMA(l_s_partial_seg, seg1_q == '0)
      end
      `VHM_LEMMA(l_s_shield,
          (shield_q == ((state_q == HM_COMMIT_SETTLE) || (state_q == HM_CDB_OK) ||
                        (state_q == HM_WAIT_RETIRE) || (state_q == HM_PARTIAL_SETTLE) ||
                        (state_q == HM_PARTIAL_RUN) || (state_q == HM_CDB_FAULT) ||
                        (state_q == HM_WAIT_TRAP))) &&
          (fault_pending_q == ((state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP))))
      `VHM_LEMMA(l_s_launched,
          f_launched == ((state_q == HM_PARTIAL_RUN) || (state_q == HM_CDB_FAULT) ||
                         (state_q == HM_WAIT_TRAP) || (f_s_idle && f_retired)))
      if ((state_q == HM_CDB_OK) || (state_q == HM_CDB_FAULT)) begin
        `VHM_LEMMA(l_s_cdb_wait,
            (cdb_accepted_q == f_cdb_accepted) && !f_cdb_registered && !f_retired)
      end else if ((state_q == HM_WAIT_RETIRE) || (state_q == HM_WAIT_TRAP) ||
                   (f_s_idle && f_retired)) begin
        `VHM_LEMMA(l_s_cdb_done,
            f_cdb_accepted && f_cdb_registered && !cdb_accepted_q && (f_retired == f_s_idle))
      end else begin
        `VHM_LEMMA(l_s_cdb_none,
            !f_cdb_accepted && !f_cdb_registered && !cdb_accepted_q && !f_retired)
      end
      if (!f_s_idle && !(f_s_wait && !wait_q)) begin
        `VHM_LEMMA(l_s_head_match, head_matches_q)
      end
      if (f_s_idle && f_retired) begin
        `VHM_LEMMA(l_s_idle_done, !head_vmem_q)
      end
    end
  end
`ifdef VEC_HEAD_MMU_LEMMA_COVER
  // The assumed lemmas still admit a page check held 24 cycles by the drain,
  // after which the instruction completes on the CDB.
  logic [4:0] f_s_drain_wait_q = '0;
  logic f_s_long_drain_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_s_drain_wait_q <= '0;
      f_s_long_drain_q <= 1'b0;
    end else begin
      if (((state_q == HM_CHECK_P0) || (state_q == HM_CHECK_P1)) && !walk_safe_q) begin
        if (f_s_drain_wait_q != 5'd31) f_s_drain_wait_q <= f_s_drain_wait_q + 5'd1;
      end else begin
        f_s_drain_wait_q <= '0;
      end
      if (f_s_drain_wait_q == 5'd24) f_s_long_drain_q <= 1'b1;
      c_s_long_drain_complete : cover (f_s_long_drain_q && o_cdb_done);
    end
  end
`endif
`undef VHM_LEMMA
`endif
  // verilog_format: on
`endif

`ifdef VEC_HEAD_MMU_STRIDE_PROOF
  // vlse32.v v8, (x10), x11 (or vsse32.v) with vl = 3: x10 = 0x400ffe (with a
  // tag in bits 63:57 when pointer masking is on) and x11 = 0x800, so the
  // elements are at 0x400ffe (pages 0x400 and 0x401), 0x4017fe (0x401) and
  // 0x401ffe (0x401 and 0x402). One page may fault. The indexed variant,
  // vluxei32.v or vloxei32.v (or the stores) with v16 = {0, 0x800, 0x1000},
  // reaches the same elements through one index register. The walker accepts every
  // request and answers in the next cycle, and the memory unit completes an
  // element in the cycle after its launch. Any completion can signal a bus
  // error, including on either sector of a split element. The order, translation,
  // fault and shield properties do not depend on those latencies. Element 0 walks pages
  // 0x400 and 0x401; elements 1 and 2 take page 0x401 from the reuse table, so
  // only element 2's second page walks again: three walks in all.
  logic f_past_valid = 1'b0;
  logic f_cdb_accepted = 1'b0;
  logic f_cdb_registered = 1'b0;
  logic f_retired = 1'b0;
  logic f_walk_pending = 1'b0;
  logic [riscv_pkg::Sv39VpnBits-1:0] f_pending_vpn;
  logic [2:0] f_ok_since = '0;  // pages 0x400..0x402 translated in this attempt
  logic [1:0] f_walks = '0;  // walk requests accepted
  logic [2:0] f_launches = '0;
  logic f_vmu_busy = 1'b0;
  logic [2:0] f_dones = '0;  // successful elements
  logic f_bus_fault = 1'b0, f_bus_upper;
  // On a bus error the faulting descriptor has launched, but its element
  // does not join the completed prefix. Use that prefix to predict xtval.
  wire [XLEN-1:0] f_bus_tval =
      (f_dones == 3'd1) ? (f_bus_upper ? 64'h401800 : 64'h4017fe) :
      (f_dones == 3'd0) ? (f_bus_upper ? 64'h401000 : 64'h400ffe) :
                          (f_bus_upper ? 64'h402000 : 64'h401ffe);
  logic [2:0] f_dirties = '0;
  logic f_drained = 1'b0;
  (* anyconst *) logic f_store;
  wire [riscv_pkg::ExcCauseWidth-1:0] f_expected_cause = f_bus_fault ?
      (f_store ? riscv_pkg::ExcStoreAccessFault : riscv_pkg::ExcLoadAccessFault) :
      (f_store ? riscv_pkg::ExcStorePageFault : riscv_pkg::ExcLoadPageFault);
  (* anyconst *) logic f_indexed;
  (* anyconst *) logic f_ordered;
  logic [4:0] f_vrf_addr_q = '0;
  (* anyconst *) logic [1:0] f_fault_page;  // 0..2: that page faults; 3: none
  (* anyconst *) logic [6:0] f_tag;
  (* anyconst *) riscv_pkg::pm_mode_t f_pm;
  // 0: uninterrupted; 1: interrupt or debug halt arms during element 0, pauses
  // element 1 in HM_RUN_ARM, then drops on the flush edge (the take-to-flush
  // cycle where HM_RUN_ARM enters HM_RUN_LAUNCH under cancel_outputs); 3: arms
  // during element 0, pauses element 1 in HM_RUN_ARM, and withdraws without a
  // flush so the run resumes to completion or a later fault.
  (* anyconst *) logic [1:0] f_irq_mode;
  (* anyconst *) logic f_vmem_clear_d1;
  logic [1:0] f_irq_wait_q = '0;
  logic f_irq_flushed_q = 1'b0;
  logic f_irq_arm_now;
  logic f_irq_flush_now;
  assign f_irq_flush_now = (f_irq_mode == 2'd1) && !f_irq_flushed_q && (f_irq_wait_q == 2'd2);
  assign f_irq_arm_now =
      ((f_irq_mode == 2'd1) && (f_launches >= 3'd1) &&
       !f_irq_flush_now && !f_irq_flushed_q) ||
      ((f_irq_mode == 2'd3) && (f_launches >= 3'd1) && (f_irq_wait_q < 2'd2));
  // The indexed variant is its own task (VEC_HEAD_MMU_INDEXED).
`ifdef VEC_HEAD_MMU_INDEXED
  // Pointer masking is the same logic for both forms; the strided task
  // covers it, while the indexed task covers mid-run interrupt arming,
  // flush to idle, and withdrawal-and-resume.
  always_comb assume (f_indexed && f_pm == riscv_pkg::EnvcfgPmmOff);
`ifdef VEC_HEAD_MMU_INDEX_NOIRQ_PROOF
  always_comb assume (f_irq_mode == 2'd0);
`endif
`ifdef VEC_HEAD_MMU_INDEX_IRQ_PROOF
  always_comb assume (f_irq_mode != 2'd0);
`endif
`ifdef VEC_HEAD_MMU_INDEX_IRQ_FLUSH_PROOF
  always_comb assume (f_irq_mode == 2'd1);
`endif
`ifdef VEC_HEAD_MMU_INDEX_IRQ_RESUME_PROOF
  always_comb assume (f_irq_mode == 2'd3);
`endif
`else
  // Mid-run interrupt arming/flush/withdraw is the same FSM logic for both
  // forms and is proved by the indexed task; the strided task still proves
  // the between-element shield drop and vstart sideband alongside pointer
  // masking.
  always_comb assume (!f_indexed && f_irq_mode == 2'd0);
`endif
`ifdef VEC_HEAD_MMU_RUN_NOFAULT_PROOF
  always_comb assume (f_fault_page == 2'd3);
`endif
`ifdef VEC_HEAD_MMU_RUN_FAULT_E0_PROOF
  always_comb assume (!f_fault_page[1]);
`endif
`ifdef VEC_HEAD_MMU_RUN_FAULT_E2_PROOF
  always_comb assume (f_fault_page == 2'd2);
`endif
  // The first element touching the faulting page, and the fault's xtval.
  logic [2:0] f_fault_elem;
  logic [XLEN-1:0] f_fault_tval;
  wire [XLEN-1:0] f_expected_tval = f_bus_fault ? f_bus_tval : f_fault_tval;
  always_comb begin
    unique case (f_fault_page)
      2'd0: begin
        f_fault_elem = 3'd0;
        f_fault_tval = 64'h400ffe;
      end
      2'd1: begin
        f_fault_elem = 3'd0;
        f_fault_tval = 64'h401000;
      end
      2'd2: begin
        f_fault_elem = 3'd2;
        f_fault_tval = 64'h402000;
      end
      default: begin
        f_fault_elem = 3'd3;
        f_fault_tval = '0;
      end
    endcase
  end
  // Element k's first page and whether it straddles into the next one.
  function automatic logic [1:0] f_first_page(input logic [2:0] k);
    f_first_page = (k == 3'd0) ? 2'd0 : 2'd1;
  endfunction
  function automatic logic f_straddles(input logic [2:0] k);
    f_straddles = (k == 3'd0) || (k == 3'd2);
  endfunction
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid)
      assume (i_rst);
      else assume (!i_rst);
    assume (i_flush_all == f_irq_flush_now && !i_fatal_stop && !i_vmu_fatal);
    assume (i_head_tag == 3 && !i_rob_empty &&
            (i_head_safe == (!f_irq_flush_now && !f_irq_flushed_q)));
    // vec_unit clears the head's vector memory flag one cycle after CDB
    // acceptance through vhead_cdb_done_q (allow both N and N+1 clears).
    assume (i_head_is_vmem ==
            (!(f_vmem_clear_d1 ? f_cdb_registered : f_cdb_accepted) && !f_irq_flushed_q) &&
            i_head_insn == (f_indexed ? ((f_ordered ? 32'h0f056407 : 32'h07056407) |
                                         (f_store ? 32'h20 : 32'h0)) :
                                        (f_store ? 32'h0ab56427 : 32'h0ab56407)));
    assume (i_head_vmt_idx == 0 && i_vec_idle && !i_csr_wb_pending &&
            (i_int_take_armed == f_irq_arm_now));
    assume (i_vl == 3 && i_vtype == 9'h10 && i_vstart == 0);
    // The VRF read port answers the previous cycle's address: v16 holds the
    // indices, v0 (the mask) is all ones.
    assume (i_vrf_read_data == ((f_vrf_addr_q == 5'd16) ? VLEN'(96'h00001000_00000800_00000000) :
                                                         '1));
    assume (f_pm != riscv_pkg::EnvcfgPmmOff || f_tag == 0);
    assume (f_pm != 2'b01 && i_pm_mode == f_pm);
    // Avoid redundant cross-products: pointer masking and element-0 faults are
    // proved exhaustively in f_irq_mode == 0, stop-and-flush (1) flushes after
    // element 0 before element 2, and withdraw-and-resume (3) covers both full
    // completion (fault_page == 3) and a subsequent element-2 fault (2).
    assume (f_irq_mode != 2'd2);
    assume (f_irq_mode == 2'd0 || f_pm == riscv_pkg::EnvcfgPmmOff);
    assume (f_irq_mode != 2'd1 || f_fault_page == 2'd3);
    assume (f_irq_mode != 2'd3 || f_fault_page >= 2'd2);
    assume (i_rf_read_data == ((o_rf_read_addr == 5'd10) ? {f_tag, 57'h400ffe} :
                               (o_rf_read_addr == 5'd11) ? 64'h800 : 64'h0));
    assume (i_translate && !i_eff_priv_u && !i_sum && !i_mxr && !i_tlb_invalidate);
    assume (i_unc_port_ready && !i_unc_resp_valid && !i_unc_resp_error && (i_unc_resp_data == '0));
    assume (!i_commit_valid || (f_cdb_registered && f_fault_page == 2'd3 && !f_retired &&
                                !f_irq_flushed_q));
    assume (i_commit_tag == 3 && !i_commit_exception);
    assume (i_vmu_done == f_vmu_busy && i_walk_req_ready);
    assume (i_walk_resp_valid == f_walk_pending);
    if (i_walk_resp_valid) begin
      assume (f_walk_pending);
      assume (i_walk_resp.vpn == f_pending_vpn);
      assume (i_walk_resp.ppn == 44'h83000 + 44'(f_pending_vpn[1:0]) * 44'h100);
      assume (i_walk_resp.level == 0 && i_walk_resp.pbmt == 0);
      assume (i_walk_resp.perm_r && i_walk_resp.perm_w && i_walk_resp.perm_d);
      assume (!i_walk_resp.perm_u);
      assume (i_walk_resp.fault_kind == ((f_pending_vpn == 27'h400 + 27'(f_fault_page)) ?
          riscv_pkg::DFAULT_PAGE : riscv_pkg::DFAULT_NONE));
    end
    f_vrf_addr_q <= o_vrf_read_addr;
    if (i_rst) begin
      f_cdb_accepted <= 1'b0;
      f_cdb_registered <= 1'b0;
      f_retired <= 1'b0;
      f_walk_pending <= 1'b0;
      f_pending_vpn <= '0;
      f_ok_since <= '0;
      f_walks <= '0;
      f_launches <= '0;
      f_vmu_busy <= 1'b0;
      f_dones <= '0;
      f_bus_fault <= 1'b0;
      f_dirties <= '0;
      f_drained <= 1'b0;
      f_irq_wait_q <= '0;
      f_irq_flushed_q <= 1'b0;
    end else begin
      p_stride_no_unc : assert (!o_unc_req_valid && !o_unc_bus_hold && !o_vrf_write_en);
      p_stride_midrun_mismatch_unreachable :
      assert (!(!flush_q && !fatal_q && !head_matches_q && run_started_q &&
                (state_q != HM_WAIT_RETIRE)));
      if (f_irq_flush_now) f_irq_flushed_q <= 1'b1;
      if (((f_irq_mode == 2'd1) || (f_irq_mode == 2'd3)) &&
          (f_dones == 3'd1) && (state_q == HM_RUN_ARM)) begin
        if (f_irq_wait_q != 2'd2) f_irq_wait_q <= f_irq_wait_q + 2'd1;
      end
      if (o_walk_req_valid && i_walk_req_ready) begin
        f_walk_pending <= 1'b1;
        f_pending_vpn  <= o_walk_vpn;
        if (f_walks != 2'd3) f_walks <= f_walks + 2'd1;
        // Pointer masking removed the tag before translation.
        p_walk_masked : assert (o_walk_vpn >= 27'h400 && o_walk_vpn <= 27'h402);
      end
      if (i_walk_resp_valid) begin
        f_walk_pending <= 1'b0;
        if (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE)
          f_ok_since[f_pending_vpn[1:0]] <= 1'b1;
      end
      if (o_desc_valid) begin
        f_launches <= f_launches + 3'd1;
        f_vmu_busy <= 1'b1;
        // One element per descriptor, in element order, never before the
        // element's pages are translated in this attempt (by its own walk or
        // one an earlier element made), never at or after a faulting one, and
        // never past an armed interrupt boundary.
        p_order :
        assert (o_desc_first_elem == 16'(f_launches) && o_desc_last_elem == 16'(f_launches));
        p_before_fault : assert (!f_bus_fault && f_launches < f_fault_elem);
        if (f_irq_mode == 2'd1) begin
          p_stop_at_irq_boundary : assert (f_launches < 3'd1);
        end
        p_pages_translated :
        assert (f_ok_since[f_first_page(
            f_launches
        )] && (!f_straddles(
            f_launches
        ) || f_ok_since[f_first_page(
            f_launches
        )+2'd1]));
        p_descriptor :
        assert (o_desc_ppn0 == 20'h83000 + 20'(f_first_page(
            f_launches
        )) * 20'h100 && o_desc_page_offset == ((f_launches[0]) ? 12'h7fe : 12'hffe) &&
            (!f_straddles(
            f_launches
        ) || o_desc_ppn1 == 20'h83100 + 20'(f_first_page(
            f_launches
        )) * 20'h100) && o_desc_is_store == f_store && !o_desc_free_vmt_on_done);
        p_launch_shield :
        assert (o_vmem_head_shield && ($past(
            o_vmem_head_shield
        ) || ((f_launches != 3'd0) && !$past(
            i_int_take_armed
        ) && !$past(
            i_flush_all
        ))));
        p_one_at_a_time : assert (!f_vmu_busy);
      end
      if (i_vmu_done) begin
        f_vmu_busy <= 1'b0;
        if (i_vmu_run_error) begin
          f_bus_fault <= 1'b1;
          f_bus_upper <= i_vmu_run_error_upper;
        end else f_dones <= f_dones + 3'd1;
      end
      if (o_vmem_vs_dirty) f_dirties <= f_dirties + 3'd1;
      if (o_vmem_vs_dirty) p_dirty_load_only : assert (!f_store);
      if (o_cdb_done) begin
        f_cdb_accepted <= 1'b1;
        p_single_completion : assert (!f_cdb_accepted);
        p_stride_head_fault_exact :
        assert (o_vmem_head_fault == (f_bus_fault || f_fault_page != 2'd3));
        // Each page walks once. A bus fault on 0 or 1 stops before page 0x402.
        p_reuse_walks :
        assert (f_walks == ((f_fault_page == 2'd0) ? 2'd1 :
                ((f_fault_page == 2'd1) || (f_bus_fault && f_dones < 3'd2)) ? 2'd2 : 2'd3));
        if (f_fault_page == 2'd3 && !f_bus_fault) begin
          p_complete_all :
          assert (f_launches == 3'd3 && f_dones == 3'd3 && !o_vhead_complete.exception);
        end else begin
          // Precise: every element before the faulting one is performed.
          p_fault_precise :
          assert (o_vhead_complete.exception && o_vmem_fault_vstart_valid &&
                  (f_bus_fault ? (f_dones < f_fault_elem && f_launches == f_dones + 3'd1) :
                                 (f_launches == f_fault_elem && f_dones == f_fault_elem)) &&
                  o_vmem_fault_vstart == 16'(f_dones) &&
                  o_vhead_complete.exc_cause == f_expected_cause &&
                  o_vhead_complete.value == riscv_pkg::ValW'(f_expected_tval));
        end
      end
      if (f_cdb_accepted) f_cdb_registered <= 1'b1;
      if (i_commit_valid && !f_bus_fault) f_retired <= 1'b1;
      // A commit input following a bus fault cannot retire the faulting head.
      if (i_commit_valid)
        p_commit_no_launch :
        assert (!o_desc_valid && (f_bus_fault ? (!o_retire_vload && !o_retire_vstore) :
                                                (o_retire_vload != f_store)));
      if (f_past_valid && $past(i_commit_valid))
        p_commit_frees : assert (o_zero_vmt_done_valid == !$past(f_bus_fault));
      p_no_range : assert (!o_vmt_range_valid);
      if (state_q == HM_WAIT_RETIRE) p_stride_head_fault_low_retire : assert (!o_vmem_head_fault);
      if (o_vhead_complete.valid) begin
        p_commit_shield : assert (o_vmem_head_shield && $past(o_vmem_head_shield));
      end
      // No element is accessed before older committed stores have drained
      // (none can be added while the instruction is at the head).
      if (i_sq_committed_empty) f_drained <= 1'b1;
      if (o_desc_valid) p_store_drain : assert (f_drained);
      // A successful non-final element drops the shield with vstart naming
      // the next element. A bus fault keeps it up at the failed element.
      p_shield_in_flight : assert (!f_vmu_busy || o_vmem_head_shield);
      if (f_past_valid && !$past(i_rst) && $past(i_vmu_done) && (f_dones != 3'd3)) begin
        p_boundary_drops_shield :
        assert ((o_vmem_head_shield == f_bus_fault) && o_vmem_fault_vstart_valid &&
                (o_vmem_fault_vstart == 16'(f_dones)));
      end
      if ((f_dones != 3'd0) && !o_vmem_head_shield && !f_retired && !f_irq_flushed_q) begin
        p_async_vstart_exact :
        assert (o_vmem_fault_vstart_valid && (o_vmem_fault_vstart == 16'(f_dones)));
      end
      if (f_irq_flushed_q) p_flushed_no_launch : assert (!o_desc_valid);
      if (f_past_valid && $past(f_irq_flushed_q)) begin
        p_flushed_clean :
        assert (!o_vmem_head_shield && !o_vmem_head_fault && !o_vmem_fault_vstart_valid &&
                !o_desc_valid);
      end
      // Loads report each VRF write by the completion (the pulse is
      // registered one cycle after the element's completion).
      if (o_cdb_done && !f_store)
        p_dirty_count : assert (f_dirties + 3'(o_vmem_vs_dirty) == f_dones);
      c_stride_retired : cover (f_irq_mode == 2'd0 && !f_bus_fault && i_commit_valid);
      c_stride_mid_fault :
      cover (f_irq_mode == 2'd0 && !f_bus_fault && o_cdb_done && f_launches == 3'd2);
`ifdef VEC_HEAD_MMU_INDEXED
      c_indexed_retired : cover (f_irq_mode == 2'd0 && !f_bus_fault && i_commit_valid && f_indexed);
      c_indexed_mid_fault :
      cover (f_irq_mode == 2'd0 && !f_bus_fault && o_cdb_done && f_launches == 3'd2 && f_indexed);
      c_indexed_irq_stop :
      cover (f_irq_mode == 2'd1 && f_irq_flushed_q && (state_q == HM_IDLE) && f_indexed);
      c_indexed_irq_withdraw :
      cover (f_irq_mode == 2'd3 && !f_bus_fault && i_commit_valid && f_indexed);
`else
      // The indexed tasks fix pointer masking off and prove mid-run interrupt
      // pausing, flush, and withdrawal.
      c_stride_tagged : cover (f_irq_mode == 2'd0 && !f_bus_fault && i_commit_valid && f_tag != 0);
`endif
    end
  end

  // The formatter joins macro arguments onto one line; keep these as written.
  // verilog_format: off
`ifdef VEC_HEAD_MMU_STRIDE_LEMMAS
  // Helper lemmas for the strided and indexed tasks, for the same reason as
  // the span lemmas: the older-store drain before every translated walk can
  // last any number of cycles. stride_lemma_prove and index_lemma_prove prove
  // them, with the properties above, by induction under the most general
  // strided and indexed environments (every fault page and interrupt mode);
  // the strided and indexed bounded and cover tasks only restrict those
  // environments and assume them.
`ifdef VEC_HEAD_MMU_LEMMA_PROVE
`define VHM_LEMMA(name, prop) name : assert (prop);
`else
`define VHM_LEMMA(name, prop) name : assume (prop);
`endif
  logic [31:0] f_l_insn;
  logic [2:0] f_l_k, f_l_page0, f_l_pages;
  logic [1:0] f_l_fp;
  logic [XLEN-1:0] f_l_off, f_l_va, f_l_va_last, f_l_p1_tval;
  logic [riscv_pkg::VmtPpnBits-1:0] f_l_ppn0, f_l_ppn1;
  logic f_l_strad;
  logic f_l_idle, f_l_wait, f_l_prep, f_l_seek, f_l_split, f_l_p0, f_l_p1, f_l_arm;
  logic f_l_vmu, f_l_fault, f_l_done, f_l_elem, f_l_addressed, f_l_checked;
  logic f_l_fresh, f_l_before_arm1, f_l_after_arm1;
  assign f_l_insn = f_indexed ? ((f_ordered ? 32'h0f056407 : 32'h07056407) |
                                 (f_store ? 32'h20 : 32'h0)) :
                                (f_store ? 32'h0ab56427 : 32'h0ab56407);
  // Element k: its offset from the base, masked first and last byte, pages
  // translated before launch, and the leaf PPNs the walker returns for them.
  assign f_l_k = run_elem_q[2:0];
  assign f_l_off = (f_l_k == 3'd0) ? XLEN'(0) : (f_l_k == 3'd1) ? XLEN'(64'h800) :
                                                                  XLEN'(64'h1000);
  assign f_l_va = XLEN'(64'h400ffe) + f_l_off;
  assign f_l_va_last = XLEN'(64'h401001) + f_l_off;
  assign f_l_p1_tval = {f_l_va_last[XLEN-1:12], 12'h000};
  assign f_l_strad = f_straddles(f_l_k);
  assign f_l_fp = f_first_page(f_l_k);
  assign f_l_page0 = 3'b001 << f_l_fp;
  assign f_l_pages = f_l_page0 | (f_l_strad ? (f_l_page0 << 1) : 3'b000);
  assign f_l_ppn0 = (f_l_fp == 2'd0) ? riscv_pkg::VmtPpnBits'(20'h83000) :
                                       riscv_pkg::VmtPpnBits'(20'h83100);
  assign f_l_ppn1 = (f_l_fp == 2'd0) ? riscv_pkg::VmtPpnBits'(20'h83100) :
                                       riscv_pkg::VmtPpnBits'(20'h83200);
  // Disjoint state classes of one attempt.
  assign f_l_idle = (state_q == HM_IDLE);
  assign f_l_wait = (state_q == HM_WAIT);
  assign f_l_prep = (state_q == HM_DECODE) || (state_q == HM_SPAN0) || (state_q == HM_SPAN1) ||
                    (!f_indexed && ((state_q == HM_STRIDE_RD) || (state_q == HM_STRIDE_CAP)));
  assign f_l_seek = (state_q == HM_RUN_SEEK) || (state_q == HM_RUN_ADDR) ||
                    (f_indexed && ((state_q == HM_RUN_IDX) || (state_q == HM_RUN_IDX_CAP) ||
                                   (state_q == HM_RUN_IDX_ADD)));
  assign f_l_split = (state_q == HM_RUN_SPLIT);
  assign f_l_p0 = (state_q == HM_CHECK_P0) || (state_q == HM_WALK_REQ_P0) ||
                  (state_q == HM_WALK_WAIT_P0);
  assign f_l_p1 = (state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
                  (state_q == HM_WALK_WAIT_P1);
  assign f_l_arm = (state_q == HM_RUN_ARM) || (state_q == HM_RUN_SETTLE) ||
                   (state_q == HM_RUN_LAUNCH);
  assign f_l_vmu = (state_q == HM_RUN_WAIT);
  assign f_l_fault = (state_q == HM_FAULT_ARM) || (state_q == HM_FAULT_SETTLE) ||
                     (state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP);
  assign f_l_done = (state_q == HM_CDB_OK) || (state_q == HM_WAIT_RETIRE);
  assign f_l_checked = f_l_p0 || f_l_p1 || f_l_arm || f_l_vmu || f_l_fault || f_l_done;
  assign f_l_addressed = f_l_split || f_l_checked;
  assign f_l_elem = f_l_seek || f_l_addressed;
  assign f_l_fresh = f_l_idle && !f_retired && !f_irq_flushed_q;
  // Expected pages translated in this attempt, walks made and reuse table:
  // none until element 0's page-0 walk answers, then 0x400 until its page-1
  // walk answers, then 0x400 and 0x401 (as elements 1 and 2 begin), and all
  // three once element 2's page-1 walk answers. A faulting walk adds no page
  // and no entry.
  logic [2:0] f_l_ok;
  logic [1:0] f_l_walks;
  logic f_l_k0_pre, f_l_k2_post;
  assign f_l_k0_pre = f_l_wait || f_l_prep || f_l_fresh ||
      ((f_l_k == 3'd0) && (f_l_seek || f_l_split || f_l_p0 ||
                           (f_l_fault && (f_fault_page == 2'd0))));
  assign f_l_k2_post = ((f_l_k == 3'd2) && (f_l_arm || f_l_vmu || f_l_done || f_bus_fault)) ||
                       (f_l_idle && f_retired);
  always_comb begin
    if (f_l_k0_pre) begin
      f_l_ok    = 3'b000;
      f_l_walks = (state_q == HM_WALK_WAIT_P0) || f_l_fault ? 2'd1 : 2'd0;
    end else if ((f_l_k == 3'd0) && (f_l_p1 || (f_l_fault && !f_bus_fault))) begin
      f_l_ok    = 3'b001;
      f_l_walks = (state_q == HM_WALK_WAIT_P1) || f_l_fault ? 2'd2 : 2'd1;
    end else if (f_l_k2_post) begin
      f_l_ok    = 3'b111;
      f_l_walks = 2'd3;
    end else begin
      f_l_ok    = 3'b011;
      f_l_walks = ((f_l_k == 3'd2) && ((state_q == HM_WALK_WAIT_P1) || f_l_fault)) ? 2'd3 : 2'd2;
    end
  end
  // Element 1's arm counts the interrupt wait in the indexed interrupt modes.
  assign f_l_before_arm1 = f_l_wait || f_l_prep || f_l_fresh ||
      (f_l_elem && (f_l_k == 3'd0)) ||
      ((f_l_k == 3'd1) && (f_l_seek || f_l_split || f_l_p0 || f_l_p1));
  assign f_l_after_arm1 = ((f_l_k == 3'd1) &&
      ((state_q == HM_RUN_LAUNCH) || f_l_vmu || f_bus_fault)) ||
      (f_l_elem && (f_l_k == 3'd2)) || (f_l_idle && f_retired);
  // Set on the edge out of the first HM_RUN_SPLIT, before any drain wait, so
  // it has the same value in every trace of a given length; the facts fixed
  // before the first page check then hold unconditionally once it is set.
  logic f_l_split_seen = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) f_l_split_seen <= 1'b0;
    else if (state_q == HM_RUN_SPLIT) f_l_split_seen <= 1'b1;
  end
  always_comb begin
    if (f_past_valid) begin
      `VHM_LEMMA(l_states,
          (f_l_idle || f_l_wait || f_l_prep || f_l_elem) &&
          (!f_bus_fault || (state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP)))
      `VHM_LEMMA(l_split_seen,
          f_l_split_seen == !(f_l_fresh || f_l_wait || f_l_prep ||
                              ((f_l_k == 3'd0) && (f_l_seek || f_l_split))))
      `VHM_LEMMA(l_quiet,
          !preparing_q && !unc_bus_hold_q && !unc_req_q && !walk_reissue_q && !xlate_stale_q &&
          !span_p1_q && !idx_vrf_cap_q && p0_cached_q && p1_cached_q && !fatal_q &&
          (head_tag_q == TagW'(3)) &&
          (head_vmt_idx_q == '0) && (head_insn_q == f_l_insn) && (f_irq_wait_q != 2'd3) &&
          ((f_irq_mode != 2'd0) || (f_irq_wait_q == 2'd0)) &&
          ((f_irq_mode == 2'd1) || !f_irq_flushed_q) && !(f_retired && f_irq_flushed_q))
      if (!f_l_idle || f_l_split_seen) begin
        `VHM_LEMMA(l_admitted, (tag_q == TagW'(3)) && (insn_q == f_l_insn) && (vmt_idx_q == '0))
      end
      if (!(f_l_idle || f_l_wait) || f_l_split_seen) begin
        `VHM_LEMMA(l_sampled,
            (vl_q == 16'd3) && (vtype_q == 9'h10) && (vstart_q == 16'd0) && translate_q &&
            !eff_priv_u_q && !sum_q && !mxr_q && (pm_mode_q == f_pm))
      end
      if (!(f_l_idle || f_l_wait || (state_q == HM_DECODE)) || f_l_split_seen) begin
        `VHM_LEMMA(l_decoded,
            (rs1_q == {f_tag, 57'h400ffe}) && (is_store_q == f_store) && !is_whole_q &&
            !is_mask_q && vm_q && (vd_vs3_q == 5'd8) && (eew_log2_q == 2'd2) &&
            (evl_q == 16'd3) && (active_mask_q == VLEN'(3'b111)) && run_q &&
            (idx_q == f_indexed) && !ff_q && !trim_q && (nf_q == 3'd0) &&
            (emul_regs_log2_q == 2'd0) && (seg_last_q == XLEN'(3)) &&
            (vs2_q == (f_indexed ? 5'd16 : 5'd11)) && (ieew_log2_q == 2'd2))
      end
      if (!(f_l_idle || f_l_wait || (state_q == HM_DECODE) || (state_q == HM_STRIDE_RD) ||
            (state_q == HM_STRIDE_CAP)) || f_l_split_seen) begin
        `VHM_LEMMA(l_stride, stride_q == (f_indexed ? XLEN'(4) : XLEN'(64'h800)))
      end
      if (f_l_elem || f_l_split_seen) begin
        `VHM_LEMMA(l_span, !zero_active_q && (last_active_elem_q == 16'd2))
      end
      if (f_l_elem) begin
        `VHM_LEMMA(l_element,
            (run_elem_q <= 16'({1'b0, f_fault_elem})) && (run_elem_q <= 16'd2) &&
            (!(f_l_arm || f_l_vmu) || (f_l_k < f_fault_elem)) &&
            (!f_l_done || (f_fault_page == 2'd3)) &&
            (!f_l_fault || (f_bus_fault ? (f_l_k < f_fault_elem) :
                             ((f_l_k == f_fault_elem) && (f_fault_page != 2'd3)))))
      end
      if ((f_l_elem && !f_indexed) || (f_indexed && ((state_q == HM_RUN_ADDR) ||
                                                    f_l_addressed))) begin
        `VHM_LEMMA(l_run_addr, run_addr_q == rs1_q + f_l_off)
      end
      if (f_indexed && ((state_q == HM_RUN_SEEK) || (state_q == HM_RUN_IDX)) &&
          (f_l_k == 3'd0)) begin
        `VHM_LEMMA(l_run_addr_first, run_addr_q == rs1_q)
      end
      if (state_q == HM_RUN_IDX_CAP) begin
        `VHM_LEMMA(l_index_addr, f_vrf_addr_q == 5'd16)
      end
      // All three offsets occupy v16. Prove that the first capture survives
      // the checks and launches, including the seek for the next element.
      if ((state_q == HM_RUN_IDX_ADD) ||
          (f_indexed && ((state_q == HM_RUN_ADDR) || f_l_addressed || run_started_q))) begin
        `VHM_LEMMA(l_index_data,
            (idx_group_q == 3'd0) && (idx_vrf_q == VLEN'(96'h00001000_00000800_00000000)))
      end
      if (f_l_addressed) begin
        `VHM_LEMMA(l_address,
            (va_first_q == f_l_va) && (va_last_end_q == f_l_va_last) &&
            (first_p0_elem_q == run_elem_q) && (first_p1_elem_q == run_elem_q) &&
            (run_last_q == run_elem_q) && (run_next_addr_q == run_addr_q + stride_q) &&
            !sector_candidate_q && !run_sector_q && !run_stride2_q &&
            !has_p0_only_elems_q && (field_q == 3'd0) &&
            (field_vd_q == vd_vs3_q) && (field_off_q == {1'b0, f_l_va[11:0]}))
      end
      if (f_l_checked) begin
        `VHM_LEMMA(l_split, (has_p1_q == f_l_strad) && (p1_tval_q == f_l_p1_tval))
      end
      if ((state_q == HM_WALK_REQ_P0) || (state_q == HM_WALK_WAIT_P0)) begin
        `VHM_LEMMA(l_walk_vpn0, walk_vpn_q == f_l_va[38:12])
      end
      if ((state_q == HM_WALK_REQ_P1) || (state_q == HM_WALK_WAIT_P1)) begin
        `VHM_LEMMA(l_walk_vpn1, walk_vpn_q == f_l_va_last[38:12])
      end
      `VHM_LEMMA(l_walk_owner,
          (f_walk_pending == walk_owner_pending_q) &&
          (f_walk_pending == ((state_q == HM_WALK_WAIT_P0) || (state_q == HM_WALK_WAIT_P1))) &&
          (!f_walk_pending || ((f_pending_vpn == walk_vpn_q) && (walk_owner_vpn_q == walk_vpn_q) &&
                               walk_owner_usable_q && (walk_epoch_q == prepare_epoch_q))))
      if (f_l_p1 || f_l_arm || f_l_vmu) begin
        `VHM_LEMMA(l_ppn0, ppn0_q == f_l_ppn0)
      end
      if ((f_l_arm || f_l_vmu) && f_l_strad) begin
        `VHM_LEMMA(l_ppn1, ppn1_q == f_l_ppn1)
      end
      // Every state after the first page check has seen older stores drain.
      if (f_l_split_seen && !((f_l_k == 3'd0) && (state_q == HM_CHECK_P0))) begin
        `VHM_LEMMA(l_drained, f_drained)
      end
      // Pages translated in this attempt and walks made. Element 0 walks
      // both its pages; element 1 never walks; element 2 walks only page
      // 0x402. Page 0's check of elements 1 and 2 takes the reuse hit, so they
      // never request page 0, and element 1 has no second page.
      if ((state_q == HM_WALK_REQ_P0) || (state_q == HM_WALK_WAIT_P0)) begin
        `VHM_LEMMA(l_walk0_first, f_l_k == 3'd0)
      end
      if (f_l_p1) begin
        `VHM_LEMMA(l_p1_straddle, (f_l_k != 3'd1) && (f_fault_page != f_l_fp))
      end
      `VHM_LEMMA(l_ok_attempt, f_ok_since == f_l_ok)
      `VHM_LEMMA(l_walks_attempt, f_walks == f_l_walks)
      // Reset starts this one-command model with no residents. The
      // three possible fills enter slots 0, 1 and 2, in that order.
      if ((!f_l_idle || f_l_fresh) && !f_l_fault && !f_irq_flushed_q) begin
        `VHM_LEMMA(l_reuse_table,
            (reuse_valid == {1'b0, f_l_ok}) &&
            (reuse_victim == (f_l_ok[2] ? 2'd3 : f_l_ok[1] ? 2'd2 : f_l_ok[0] ? 2'd1 : 2'd0)) &&
            (!f_l_ok[0] || ((reuse_vpn[0] == 27'h400) &&
                            (reuse_frame[0] == riscv_pkg::VmtPpnBits'(20'h83000)) &&
                            (&reuse_permission[0]))) &&
            (!f_l_ok[1] || ((reuse_vpn[1] == 27'h401) &&
                            (reuse_frame[1] == riscv_pkg::VmtPpnBits'(20'h83100)) &&
                            (&reuse_permission[1]))) &&
            (!f_l_ok[2] || ((reuse_vpn[2] == 27'h402) &&
                            (reuse_frame[2] == riscv_pkg::VmtPpnBits'(20'h83200)) &&
                            (&reuse_permission[2]))))
      end
      // Page 0's registered lookup hits entry 1 (0x401) for elements 1 and 2
      // and misses for element 0; page 1's misses for both straddling elements.
      if (state_q == HM_CHECK_P0) begin
        `VHM_LEMMA(l_reuse_page0,
            (reuse_hit[0] == (f_l_k != 3'd0)) &&
            ((f_l_k == 3'd0) || (reuse_ppn0 == riscv_pkg::VmtPpnBits'(20'h83100))))
      end
      if (state_q == HM_CHECK_P1) begin
        `VHM_LEMMA(l_reuse_page1, !reuse_hit[1])
      end
      // Launch and completion counts of the harness.
      if (f_l_wait || f_l_prep || f_l_fresh) begin
        `VHM_LEMMA(l_count_none, (f_launches == 3'd0) && (f_dones == 3'd0) && !f_vmu_busy)
      end
      if (f_l_seek || f_l_split || f_l_p0 || f_l_p1 || f_l_arm || f_l_fault ||
          (f_l_idle && f_irq_flushed_q)) begin
        `VHM_LEMMA(l_count_elem,
            (f_launches == f_l_k + 3'(f_bus_fault)) && (f_dones == f_l_k) && !f_vmu_busy)
      end
      if (f_l_vmu) begin
        `VHM_LEMMA(l_count_vmu,
            (f_launches == f_l_k + 3'd1) && (f_dones == f_l_k) && f_vmu_busy)
      end
      if (f_l_done || (f_l_idle && f_retired)) begin
        `VHM_LEMMA(l_count_all,
            (f_launches == 3'd3) && (f_dones == 3'd3) && !f_vmu_busy && (f_l_k == 3'd2))
      end
      `VHM_LEMMA(l_dirty,
          f_store ? ((f_dirties == 3'd0) && !vs_dirty_q) :
                    ((f_dirties + 3'(vs_dirty_q) == f_dones) &&
                     (!vs_dirty_q || (state_q == HM_RUN_SEEK) || (state_q == HM_CDB_OK))))
      `VHM_LEMMA(l_started, run_started_q == (!f_l_idle && (f_launches != 3'd0)))
      // Shield, synchronous fault state and fault payload.
      `VHM_LEMMA(l_shield,
          (shield_q == ((state_q == HM_RUN_SETTLE) || (state_q == HM_RUN_LAUNCH) || f_l_vmu ||
                        (state_q == HM_FAULT_SETTLE) || (state_q == HM_CDB_FAULT) ||
                        (state_q == HM_WAIT_TRAP) || f_l_done)) &&
          (fault_pending_q == ((state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP))) &&
          (fault_vstart_en_q == f_l_fault))
      if (f_l_fault) begin
        `VHM_LEMMA(l_fault_regs,
            (fault_vstart_q == run_elem_q) &&
            (fault_cause_q == f_expected_cause) &&
            (fault_tval_q == f_expected_tval))
      end
      // Completion and retirement.
      if ((state_q == HM_CDB_OK) || (state_q == HM_CDB_FAULT)) begin
        `VHM_LEMMA(l_cdb_wait, (cdb_accepted_q == f_cdb_accepted) && !f_cdb_registered &&
                               !f_retired)
      end else if ((state_q == HM_WAIT_RETIRE) || (state_q == HM_WAIT_TRAP) ||
                   (f_l_idle && f_retired)) begin
        `VHM_LEMMA(l_cdb_done, f_cdb_accepted && f_cdb_registered && !cdb_accepted_q &&
                               (f_retired == f_l_idle))
      end else begin
        `VHM_LEMMA(l_cdb_none, !f_cdb_accepted && !f_cdb_registered && !cdb_accepted_q &&
                               !f_retired)
      end
      `VHM_LEMMA(l_zero_done, !zero_vmt_done_valid_q || (f_l_idle && f_retired))
      // Head match, and the interrupt modes of the indexed tasks.
      if (!f_l_idle && !(f_l_wait && !wait_q) && !f_irq_flushed_q) begin
        `VHM_LEMMA(l_head_match, head_matches_q)
      end
      if (f_irq_flushed_q) begin
        `VHM_LEMMA(l_flushed,
            !head_matches_q && (f_irq_mode == 2'd1) && (f_irq_wait_q == 2'd2) &&
            (f_l_k == 3'd1) && (f_l_idle || (state_q == HM_RUN_LAUNCH)))
      end
      `VHM_LEMMA(l_flush_q, flush_q == (f_irq_flushed_q && (state_q == HM_RUN_LAUNCH)))
      if (f_l_idle && (f_retired || f_irq_flushed_q)) begin
        `VHM_LEMMA(l_idle_done, !head_vmem_q && !shield_q && !run_started_q && !f_walk_pending)
      end
      if (f_irq_mode != 2'd0) begin
        if (f_l_before_arm1) begin
          `VHM_LEMMA(l_irq_before, f_irq_wait_q == 2'd0)
        end
        if (f_l_after_arm1) begin
          `VHM_LEMMA(l_irq_after, f_irq_wait_q == 2'd2)
        end
      end
    end
  end
`ifdef VEC_HEAD_MMU_LEMMA_COVER
  // The assumed lemmas still admit a page check held 24 cycles by the drain,
  // after which the instruction completes on the CDB.
  logic [4:0] f_l_drain_wait_q = '0;
  logic f_l_long_drain_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_l_drain_wait_q <= '0;
      f_l_long_drain_q <= 1'b0;
    end else begin
      if (((state_q == HM_CHECK_P0) || (state_q == HM_CHECK_P1)) && !walk_safe_q) begin
        if (f_l_drain_wait_q != 5'd31) f_l_drain_wait_q <= f_l_drain_wait_q + 5'd1;
      end else begin
        f_l_drain_wait_q <= '0;
      end
      if (f_l_drain_wait_q == 5'd24) f_l_long_drain_q <= 1'b1;
      c_l_long_drain_complete : cover (f_l_long_drain_q && o_cdb_done && !f_bus_fault);
    end
  end
`endif
`undef VHM_LEMMA
`endif
  // verilog_format: on
`endif

`ifdef VEC_HEAD_MMU_LEMMA_PROVE
  // The span, stride and index harnesses admit only ordinary loads and
  // stores. Prove that an arbitrary induction state cannot use a tile
  // address or restart a tile span. Decode is valid after admission.
  always_comb begin
    if (f_past_valid) begin
      l_ordinary : assert (!tile_mode && !tile_span_ok && ((state_q == HM_IDLE) || !dec_tile));
    end
  end
`endif

`ifdef VEC_HEAD_MMU_UNCACHED_PROOF
  // Uncached Bare-mode proof over MMIO / low BRAM with vl = 2, EEW = 32:
  //   f_form 0: unit-stride (vle32.v / vse32.v) falling back from span to run
  //   f_form 1: strided (vlse32.v / vsse32.v, stride = 0x10)
  //   f_form 2: fault-only-first (vle32ff.v, load only)
  //   f_form 3: 2-field unit-stride segment (vlseg2e32.v / vsseg2e32.v)
  // Covers alignment faults (f_misalign), bus errors on element 1 (f_bus_err),
  // and mid-run interrupt stop-and-flush at the element 1 boundary (f_irq_stop).
  logic f_past_valid = 1'b0;
  logic f_cdb_accepted = 1'b0;
  logic f_cdb_registered = 1'b0;
  logic f_retired = 1'b0;
  logic f_drained = 1'b0;
  logic f_unc_busy = 1'b0;
  logic f_unc_grant_q = 1'b0;
  logic f_withheld_grant_q = 1'b0;
  logic [2:0] f_unc_launches = '0;
  logic [2:0] f_unc_dones = '0;
  logic [2:0] f_vrf_writes = '0;
  logic [1:0] f_irq_wait_q = '0;
  logic f_sq_wait_q = 1'b0;
  logic f_irq_flushed_q = 1'b0;
  (* anyseq *) logic f_grant_allow;
  (* anyconst *) logic f_store;
  (* anyconst *) logic [1:0] f_form;
  (* anyconst *) logic f_misalign;
  (* anyconst *) logic f_bus_err;
  (* anyconst *) logic f_irq_stop;
  (* anyconst *) logic f_mmio;  // 0: low BRAM 0x18000, 1: MMIO 0x40000008
  (* anyconst *) logic f_drain_delay;  // 0..1 cycles of SQ drain wait in HM_RUN_ARM
  (* anyconst *) logic f_vmem_clear_d1;

`ifdef VEC_HEAD_MMU_UNCACHED_ELEM_PROOF
  always_comb assume (f_form != 2'd3);
`endif
`ifdef VEC_HEAD_MMU_UNCACHED_SEG_PROOF
  always_comb assume (f_form == 2'd3);
`endif
`ifdef VEC_HEAD_MMU_UNCACHED_OK_PROOF
  always_comb assume (!f_misalign && !f_bus_err && !f_irq_stop);
`endif
`ifdef VEC_HEAD_MMU_UNCACHED_FAULT_PROOF
  always_comb assume (f_misalign || f_bus_err);
`endif
`ifdef VEC_HEAD_MMU_UNCACHED_IRQ_PROOF
  always_comb assume (f_irq_stop);
`endif

  logic [2:0] f_fields_per_elem;
  logic [2:0] f_total_beats;
  logic [31:0] f_insn;
  logic [XLEN-1:0] f_base_addr;
  logic f_irq_flush_now, f_irq_arm_now;
  assign f_fields_per_elem = (f_form == 2'd3) ? 3'd2 : 3'd1;
  assign f_total_beats = (f_form == 2'd3) ? 3'd4 : 3'd2;
  assign f_base_addr = (f_mmio ? 64'h4000_0008 : 64'h0001_8000) | (f_misalign ? 64'd2 : 64'd0);
  always_comb begin
    unique case (f_form)
      2'd0:    f_insn = f_store ? 32'h0205_6427 : 32'h0205_6407;  // vse32 / vle32 v8,(x10)
      2'd1:    f_insn = f_store ? 32'h0ab5_6427 : 32'h0ab5_6407;  // vsse32 / vlse32 v8,(x10),x11
      2'd2:    f_insn = 32'h0305_6407;  // vle32ff v8,(x10)
      default: f_insn = f_store ? 32'h2205_6427 : 32'h2205_6407;  // vsseg2e32 / vlseg2e32
    endcase
  end
  assign f_irq_flush_now = f_irq_stop && !f_irq_flushed_q && (f_irq_wait_q == 2'd2);
  assign f_irq_arm_now = f_irq_stop && (f_unc_launches >= 3'd1) &&
      !f_irq_flush_now && !f_irq_flushed_q;

  // Expected physical address of beat k (k in 0..3).
  function automatic logic [riscv_pkg::PhysAddrBits-1:0] f_beat_pa(input logic [2:0] k);
    logic [2:0] elem_k, field_k;
    logic [XLEN-1:0] stride_k;
    elem_k = (f_form == 2'd3) ? {1'b0, k[2:1]} : k;
    field_k = (f_form == 2'd3) ? {2'b00, k[0]} : 3'd0;
    stride_k = (f_form == 2'd1) ? 64'h10 : (f_form == 2'd3) ? 64'h8 : 64'h4;
    f_beat_pa = riscv_pkg::PhysAddrBits'(f_base_addr + XLEN'(elem_k) * stride_k +
                                         (XLEN'(field_k) << 2));
  endfunction

  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid)
      assume (i_rst);
      else assume (!i_rst);
    // Keep fault / irq modes mutually exclusive for clean case coverage.
    assume (!(f_form == 2'd2 && f_store));
    assume ({2'b00, f_misalign} + {2'b00, f_bus_err} + {2'b00, f_irq_stop} <= 3'd1);
    assume (i_sq_committed_empty ==
            (f_drained || ((state_q == HM_RUN_ARM) && (f_sq_wait_q == f_drain_delay))));
    assume (i_grant == o_vhead_complete.valid);
    assume (i_flush_all == f_irq_flush_now && !i_fatal_stop && !i_vmu_fatal);
    assume (i_head_tag == 3 && !i_rob_empty &&
            (i_head_safe == (!f_irq_flush_now && !f_irq_flushed_q)));
    // vec_unit clears the head's vector memory flag one cycle after CDB
    // acceptance through vhead_cdb_done_q (allow both N and N+1 clears).
    assume (i_head_is_vmem ==
            (!(f_vmem_clear_d1 ? f_cdb_registered : f_cdb_accepted) && !f_irq_flushed_q) &&
            i_head_insn == f_insn);
    assume (i_head_vmt_idx == 0 && i_vec_idle && !i_csr_wb_pending &&
            (i_int_take_armed == f_irq_arm_now));
    assume (i_vl == 2 && i_vtype == 9'h10 && i_vstart == 0);
    assume (i_rf_read_data == ((o_rf_read_addr == 5'd10) ? f_base_addr :
                               (o_rf_read_addr == 5'd11) ? 64'h10 : 64'h0));
    assume (i_vrf_read_data == '1);
    assume (!i_translate && !i_eff_priv_u && !i_sum && !i_mxr && !i_tlb_invalidate &&
            i_pm_mode == riscv_pkg::EnvcfgPmmOff);
    assume (!i_vmu_done && !i_walk_resp_valid && i_walk_req_ready);
    // Model cpu_ooo's registered one-cycle uncached-port grant, allowing the
    // environment to withhold the grant on arbitrary cycles (for example,
    // while an older buffered scalar uncached store is still in flight).
    assume (i_unc_port_ready == (f_unc_grant_q && f_grant_allow));
    assume (i_unc_resp_valid == f_unc_busy);
    assume (i_unc_resp_data == 64'h11223344_55667788);
    // Inject bus error on the first beat of element 1 when f_bus_err is set.
    assume (i_unc_resp_error == (f_bus_err && f_unc_busy && (f_unc_dones == f_fields_per_elem)));
    assume (i_commit_valid ==
            (f_cdb_registered && !f_misalign && (!f_bus_err || f_form == 2'd2) &&
             !f_irq_stop && !f_retired));
    assume (i_commit_tag == 3 && !i_commit_exception);
    if (i_rst) begin
      f_cdb_accepted <= 1'b0;
      f_cdb_registered <= 1'b0;
      f_retired <= 1'b0;
      f_drained <= 1'b0;
      f_unc_busy <= 1'b0;
      f_unc_grant_q <= 1'b0;
      f_withheld_grant_q <= 1'b0;
      f_unc_launches <= '0;
      f_unc_dones <= '0;
      f_vrf_writes <= '0;
      f_irq_wait_q <= '0;
      f_sq_wait_q <= 1'b0;
      f_irq_flushed_q <= 1'b0;
    end else begin
      f_unc_grant_q <= o_unc_bus_hold && !f_unc_busy && !o_unc_req_valid && !i_flush_all;
      if ((state_q == HM_RUN_UNC_PRE) && f_unc_grant_q && !i_unc_port_ready)
        f_withheld_grant_q <= 1'b1;
      if (f_irq_flush_now) f_irq_flushed_q <= 1'b1;
      if (!f_drained && (state_q == HM_RUN_ARM)) f_sq_wait_q <= 1'b1;
      if (f_irq_stop && (f_unc_dones == f_fields_per_elem) && (state_q == HM_RUN_ARM)) begin
        if (f_irq_wait_q != 2'd2) f_irq_wait_q <= f_irq_wait_q + 2'd1;
      end
      if (i_sq_committed_empty) f_drained <= 1'b1;
      p_unc_no_desc : assert (!o_desc_valid);
      p_unc_no_vmt_range : assert (!o_vmt_range_valid);
      p_unc_midrun_mismatch_unreachable :
      assert (!(!flush_q && !fatal_q && !head_matches_q && run_started_q &&
                (state_q != HM_WAIT_RETIRE)));
      if (state_q == HM_WAIT_RETIRE) p_unc_head_fault_low_retire : assert (!o_vmem_head_fault);
      if (o_unc_req_valid) begin
        f_unc_launches <= f_unc_launches + 3'd1;
        f_unc_busy <= 1'b1;
        // Every uncached beat follows older-store drain, settles the shield for
        // at least one full cycle before launching, holds the bus and consumes
        // cpu_ooo's registered grant, flies alone, and matches exact
        // element/field order and address.
        p_unc_store_drain : assert (f_drained);
        p_unc_settled_shield : assert (o_vmem_head_shield && $past(o_vmem_head_shield));
        p_unc_hold_on_launch : assert (o_unc_bus_hold && $past(o_unc_bus_hold));
        p_unc_grant_before_launch : assert ($past(i_unc_port_ready));
        p_unc_one_at_a_time : assert (!f_unc_busy);
        p_unc_no_misalign_launch : assert (!f_misalign);
        p_unc_addr_order : assert (o_unc_req_addr == f_beat_pa(f_unc_launches));
        p_unc_kind_size :
        assert (o_unc_req_write == f_store && o_unc_req_size == riscv_pkg::MEM_SIZE_WORD);
        // Bare mode has no leaf, so low BRAM keeps its physical attributes.
        // The run-hold proof covers the class of translated pages.
        p_unc_page_class : assert (!o_unc_req_pbmt);
        if (f_irq_stop) p_unc_stop_at_irq : assert (f_unc_launches < f_fields_per_elem);
        if (f_bus_err) p_unc_stop_at_bus_err : assert (f_unc_launches <= f_fields_per_elem);
      end
      if (i_unc_resp_valid) begin
        f_unc_busy  <= 1'b0;
        f_unc_dones <= f_unc_dones + 3'd1;
      end
      if (o_vrf_write_en) begin
        f_vrf_writes <= f_vrf_writes + 3'd1;
        p_unc_vrf_load_only : assert (!f_store);
      end
      if (f_unc_busy) p_unc_shield_inflight : assert (o_vmem_head_shield);
      if (o_cdb_done) begin
        f_cdb_accepted <= 1'b1;
        p_unc_single_cdb : assert (!f_cdb_accepted);
        p_unc_head_fault_exact : assert (o_vmem_head_fault == o_vhead_complete.exception);
        if (f_misalign) begin
          p_unc_misalign_exact :
          assert (o_vhead_complete.exception && f_unc_launches == 3'd0 &&
                  o_vhead_complete.exc_cause ==
                  (f_store ? riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcStoreAddrMisalign) :
                             riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcLoadAddrMisalign)) &&
                  o_vmem_fault_vstart_valid && o_vmem_fault_vstart == 16'd0 &&
                  o_vhead_complete.value == riscv_pkg::ValW'(f_base_addr));
        end else if (f_bus_err) begin
          if (f_form == 2'd2) begin
            p_unc_fof_bus_trim :
            assert (!o_vhead_complete.exception && f_vrf_writes == 3'd1 && f_unc_launches == 3'd2);
          end else begin
            p_unc_bus_err_precise :
            assert (o_vhead_complete.exception &&
                    o_vhead_complete.exc_cause ==
                    (f_store ? riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcStoreAccessFault) :
                               riscv_pkg::ExcCauseWidth'(riscv_pkg::ExcLoadAccessFault)) &&
                    o_vmem_fault_vstart_valid && o_vmem_fault_vstart == 16'd1 &&
                    f_vrf_writes == (f_store ? 3'd0 : f_fields_per_elem));
          end
        end else begin
          p_unc_complete_all :
          assert (!o_vhead_complete.exception && f_unc_launches == f_total_beats &&
                  f_unc_dones == f_total_beats &&
                  f_vrf_writes == (f_store ? 3'd0 : f_total_beats));
        end
      end
      if (f_cdb_accepted) f_cdb_registered <= 1'b1;
      if (i_commit_valid) begin
        f_retired <= 1'b1;
        if (f_bus_err && f_form == 2'd2) begin
          p_unc_fof_vl_trim : assert (o_vl_trim_valid && o_vl_trim == 16'd1);
        end
      end
      if (f_past_valid && $past(i_commit_valid)) p_unc_frees_vmt : assert (o_zero_vmt_done_valid);
      if (f_irq_stop && (f_unc_dones == f_fields_per_elem) && !o_vmem_head_shield &&
          !f_irq_flushed_q && (state_q == HM_RUN_ARM)) begin
        p_unc_irq_vstart : assert (o_vmem_fault_vstart_valid && o_vmem_fault_vstart == 16'd1);
      end
      if (f_irq_flushed_q) p_unc_flushed_no_launch : assert (!o_unc_req_valid);
      if (f_past_valid && $past(f_irq_flushed_q))
        p_unc_flushed_no_head_fault : assert (!o_vmem_head_fault);
      c_unc_unit_retire :
      cover (f_form == 2'd0 && !f_misalign && !f_bus_err && !f_irq_stop && i_commit_valid);
      c_unc_seg_retire :
      cover (f_form == 2'd3 && !f_misalign && !f_bus_err && !f_irq_stop && i_commit_valid);
      c_unc_misalign : cover (f_misalign && o_cdb_done);
      c_unc_bus_err : cover (f_bus_err && f_form != 2'd2 && o_cdb_done);
      c_unc_fof_bus_trim : cover (f_bus_err && f_form == 2'd2 && i_commit_valid);
      c_unc_irq_stop : cover (f_irq_stop && f_irq_flushed_q && (state_q == HM_IDLE));
      c_unc_withheld_grant : cover (o_unc_req_valid && f_withheld_grant_q);
    end
  end
`endif

`ifdef VEC_HEAD_MMU_RUN_HOLD_PROOF
  // Unbounded transition proof from arbitrary state with all inputs free:
  //   1. An inductive structural invariant (f_run_inv) proves that once
  //      run_started_q is set, state_q can only occupy the run-path states
  //      (f_is_run_started_state) with run_q && !has_p0_only_elems_q,
  //      idx_vrf_cap_q is only set in HM_RUN_IDX_CAP, and HM_PREPARED saves
  //      only an arm/seek state whose run_q matches the state it resumes.
  //   2. Across EVERY run-path state (no selected subset), when run_started_q
  //      is set and !head_matches_q without reset, flush_q, or fatal_q:
  //        - every non-response run state (element seek, indexed prep, addr,
  //          split, per-page checks/walk req/walk eval, arm, settle, launch,
  //          uncached rd/pre, trim, fault arm/settle) strictly holds state_q,
  //          run_started_q, shield_q, unc_bus_hold_q, and in-progress datapath
  //          registers (including single-capture idx_vrf_q), and launches no
  //          descriptor, walk request, uncached beat, VRF read, or CDB
  //          completion;
  //        - every already-accepted-work state (HM_WALK_WAIT_P0/P1,
  //          HM_RUN_WAIT, HM_RUN_UNC_WAIT, HM_RUN_UNC_WB) holds when waiting,
  //          keeps responding to the already-accepted work when it arrives,
  //          never abandons to HM_IDLE, keeps run_started_q, and launches no
  //          new request;
  //        - completion/retirement/trap states (HM_CDB_OK, HM_CDB_FAULT,
  //          HM_WAIT_RETIRE, HM_WAIT_TRAP) suppress new CDB publications and
  //          advance only on already-accepted cdb_accepted_q or commit_hit.
  //   3. Before run_started_q is set, !head_matches_q in settle/launch/uncached
  //      states cleanly abandons to HM_IDLE with shield (and bus hold) cleared,
  //      and walk-request states hold without advancing, except that
  //      unpublished preparation cancels to HM_IDLE.
  //   4. fault_pending_q inductively tracks (HM_CDB_FAULT || HM_WAIT_TRAP) and
  //      gates o_vmem_head_fault with head_matches_q and !flush_q.
  //   5. A failed tile span rewinds in private before it can park.
  //      Parking and cancellation raise no shield or fault flag. A span
  //      cannot still be armed once a run has started.
  //   6. A second inductive invariant (f_class_inv) follows the leaf class of
  //      each page from its walk response, or from a Bare check, to the beat:
  //      o_unc_req_pbmt is high exactly when the page that supplies the
  //      beat's address is mapped NC or IO, in either page of a segment.
  function automatic logic f_is_run_hold_state(input hm_state_e st);
    case (st)
`ifdef FROST_RVY
      HM_RVY_FIELD_ADDR, HM_RVY_FIELD_CHECK, HM_RVY_FIELD_NEXT: f_is_run_hold_state = 1'b1;
`endif
      HM_RUN_SEEK, HM_RUN_IDX, HM_RUN_IDX_CAP, HM_RUN_IDX_ADD,
      HM_RUN_ADDR, HM_RUN_SPLIT,
      HM_CHECK_P0, HM_WALK_REQ_P0, HM_WALK_EVAL_P0,
      HM_CHECK_P1, HM_WALK_REQ_P1, HM_WALK_EVAL_P1,
      HM_RUN_ARM, HM_RUN_SETTLE, HM_RUN_LAUNCH,
      HM_RUN_UNC_RD, HM_RUN_UNC_PRE,
      HM_RUN_TRIM, HM_RUN_TRIM_SETTLE,
      HM_FAULT_ARM, HM_FAULT_SETTLE:
      f_is_run_hold_state = 1'b1;
      default: f_is_run_hold_state = 1'b0;
    endcase
  endfunction

  function automatic logic f_is_run_started_state(input hm_state_e st);
    case (st)
      HM_WALK_WAIT_P0, HM_WALK_WAIT_P1,
      HM_RUN_WAIT, HM_RUN_UNC_WAIT, HM_RUN_UNC_WB,
      HM_CDB_OK, HM_WAIT_RETIRE, HM_CDB_FAULT, HM_WAIT_TRAP:
      f_is_run_started_state = 1'b1;
      default: f_is_run_started_state = f_is_run_hold_state(st);
    endcase
  endfunction

  // RVY: the capability check of a whole range and the search for a segment's
  // refused field have states of their own.
  logic f_state_rvy_span, f_state_rvy_field;
`ifdef FROST_RVY
  assign f_state_rvy_span = (state_q == HM_RVY_SPAN);
  assign f_state_rvy_field = (state_q == HM_RVY_FIELD_ADDR) ||
      (state_q == HM_RVY_FIELD_CHECK) || (state_q == HM_RVY_FIELD_NEXT);
`else
  assign f_state_rvy_span  = 1'b0;
  assign f_state_rvy_field = 1'b0;
`endif
  logic f_state_nonrun_only;
  logic f_state_run_pre_addr;
  logic f_state_run_post_addr;
  logic f_state_check_walk;
  logic f_run_inv;
  logic f_span_inv, f_private_span, f_tile_retry;
  assign f_tile_retry = tile_span_ok && ((state_q == HM_PARTIAL_ARM) ||
      (state_q == HM_FAULT_ARM) || (state_q == HM_RUN_SEEK));
  logic [riscv_pkg::VmtPpnBits-1:0] f_walk_ppn0, f_walk_ppn1;
  assign f_walk_ppn0 = walk_pa[0][12+:riscv_pkg::VmtPpnBits];
  assign f_walk_ppn1 = walk_pa[1][12+:riscv_pkg::VmtPpnBits];
  always_comb begin
    f_state_nonrun_only = f_state_rvy_span ||
        (state_q == HM_SPAN1_ADD) || (state_q == HM_SPAN2) ||
        (state_q == HM_P1_SPAN0) || (state_q == HM_P1_SPAN1) ||
        (state_q == HM_P1_SPAN1_ADD) || (state_q == HM_P1_SPAN1_TVAL) ||
        (state_q == HM_PARTIAL_ARM) || (state_q == HM_PARTIAL_SETTLE) ||
        (state_q == HM_PARTIAL_RUN);
    f_state_run_pre_addr =
        (state_q == HM_RUN_SEEK) || (state_q == HM_RUN_IDX) ||
        (state_q == HM_RUN_IDX_CAP) || (state_q == HM_RUN_IDX_ADD) ||
        (state_q == HM_RUN_ADDR);
    f_state_run_post_addr =
        (state_q == HM_RUN_SPLIT) || (state_q == HM_RUN_ARM) ||
        (state_q == HM_RUN_SETTLE) || (state_q == HM_RUN_LAUNCH) ||
        (state_q == HM_RUN_WAIT) || (state_q == HM_RUN_UNC_RD) ||
        (state_q == HM_RUN_UNC_PRE) || (state_q == HM_RUN_UNC_WAIT) ||
        (state_q == HM_RUN_UNC_WB) || (state_q == HM_RUN_TRIM) ||
        (state_q == HM_RUN_TRIM_SETTLE);
    f_state_check_walk =
        (state_q == HM_CHECK_P0) || (state_q == HM_WALK_REQ_P0) ||
        (state_q == HM_WALK_WAIT_P0) || (state_q == HM_WALK_EVAL_P0) ||
        (state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
        (state_q == HM_WALK_WAIT_P1) || (state_q == HM_WALK_EVAL_P1);
    // verilog_format: off
    // Only an unpublished span can take the tile retry. The registered
    // span flag survives a successful handoff until the next idle cycle.
    f_private_span = f_state_rvy_span || f_state_rvy_field ||
        (state_q == HM_SPAN0) || (state_q == HM_SPAN1) ||
        (state_q == HM_SPAN1_ADD) || (state_q == HM_SPAN2) ||
        (state_q == HM_P1_SPAN0) || (state_q == HM_P1_SPAN1) ||
        (state_q == HM_P1_SPAN1_ADD) || (state_q == HM_P1_SPAN1_TVAL) ||
        f_state_check_walk || f_tile_retry || (state_q == HM_TILE_RESTART) ||
        (state_q == HM_COMMIT_ARM) ||
        ((state_q == HM_PREPARED) && (prepared_resume_q == HM_COMMIT_ARM));
    f_span_inv =
        (((state_q != HM_WAIT) && (state_q != HM_DECODE)) || (!shield_q && !fault_pending_q)) &&
        (((state_q != HM_TILE_STEP) &&
          (!tile_mode || ((state_q != HM_STRIDE_RD) && (state_q != HM_STRIDE_CAP)))) ||
          (!run_q && !shield_q && !fault_pending_q)) &&
        (!tile_span_ok || (!run_started_q &&
         ((f_private_span && preparing_q && !shield_q && !fault_pending_q &&
           (!run_q || (state_q == HM_RUN_SEEK) || (state_q == HM_TILE_RESTART))) ||
          (state_q == HM_IDLE) || (state_q == HM_COMMIT_SETTLE) ||
          (state_q == HM_CDB_OK) || (state_q == HM_WAIT_RETIRE))));
    f_run_inv =
        f_span_inv &&
        (!f_state_nonrun_only || !run_q) &&
        (!f_state_run_pre_addr || run_q) &&
        (!f_state_run_post_addr || (run_q && !has_p0_only_elems_q)) &&
        (!(run_q && f_state_check_walk) || !has_p0_only_elems_q) &&
        (!run_started_q || (run_q && !has_p0_only_elems_q && f_is_run_started_state(state_q))) &&
        (!idx_vrf_cap_q || (state_q == HM_RUN_IDX_CAP)) &&
        ((state_q != HM_PREPARED) ||
         (((prepared_resume_q == HM_COMMIT_ARM) || (prepared_resume_q == HM_FAULT_ARM) ||
           (prepared_resume_q == HM_PARTIAL_ARM) || (prepared_resume_q == HM_RUN_SEEK)) &&
          ((prepared_resume_q != HM_RUN_SEEK) || run_q) &&
          ((prepared_resume_q != HM_PARTIAL_ARM) || !run_q)));
    // verilog_format: on
    p_head_fault_comb :
    assert (o_vmem_head_fault == (fault_pending_q && head_matches_q && !flush_q));
    // A held started run issues no descriptor, walk request or VRF read.
    p_mismatch_no_new_access :
    assert (!(f_run_inv && midrun_mismatch_hold) ||
            !(o_desc_valid || o_walk_req_valid || o_vrf_read_en));
  end

  // The class of each page, NC or IO against PMA, sampled where the RTL
  // accepts the page's answer. The beat's own class follows the same page
  // select as its address.
  logic [1:0] f_page_class_q;
  logic f_unc_class_q, f_walk_accepted;
  assign f_walk_accepted = walk_resp_match && !walk_reissue_q && !i_tlb_invalidate;
  always_ff @(posedge i_clk) begin
    if ((state_q == HM_CHECK_P0) && !translate_q) f_page_class_q[0] <= 1'b0;
    else if ((state_q == HM_WALK_WAIT_P0) && f_walk_accepted)
      f_page_class_q[0] <= (i_walk_resp.pbmt != riscv_pkg::PbmtPma);
    if ((state_q == HM_CHECK_P1) && !translate_q) f_page_class_q[1] <= 1'b0;
    else if ((state_q == HM_WALK_WAIT_P1) && f_walk_accepted)
      f_page_class_q[1] <= (i_walk_resp.pbmt != riscv_pkg::PbmtPma);
    if (state_q == HM_RUN_UNC_PRE) f_unc_class_q <= f_page_class_q[field_off_q[12]];
  end

  logic f_decoded, f_first_field, f_any_field, f_page0_done, f_page1_done;
  logic f_seg_has_p1, f_class_inv;
  logic [6:0] f_seg_bytes, f_bytes_left;
  logic [13:0] f_end_off;
  always_comb begin
    f_decoded = (state_q != HM_IDLE) && (state_q != HM_WAIT) && (state_q != HM_DECODE) &&
        (state_q != HM_FATAL);
    // Both pages of the element are settled.
    f_page1_done =
        (state_q == HM_RUN_ARM) || (state_q == HM_RUN_SETTLE) || (state_q == HM_RUN_LAUNCH) ||
        (state_q == HM_RUN_WAIT) || (state_q == HM_RUN_UNC_RD) || (state_q == HM_RUN_UNC_PRE) ||
        (state_q == HM_RUN_UNC_WAIT) || (state_q == HM_RUN_UNC_WB);
    f_page0_done = f_page1_done || (state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
        (state_q == HM_WALK_WAIT_P1) || (state_q == HM_WALK_EVAL_P1);
    // Until the first field launches, the field offset is the element's.
    f_first_field = run_q && (f_state_check_walk || (state_q == HM_RUN_SPLIT) ||
                              (state_q == HM_RUN_ARM) || (state_q == HM_RUN_SETTLE));
    f_any_field = f_first_field || (run_q && f_page1_done);
    // Last byte of the segment, relative to the element's first page. It
    // does not move while the fields advance.
    f_seg_bytes = ({4'd0, nf_q} + 7'd1) << eew_log2_q;
    f_bytes_left = ({4'd0, nf_q - field_q} + 7'd1) << eew_log2_q;
    f_end_off = {1'b0, field_off_q} + {7'd0, f_bytes_left} - 14'd1;
    f_seg_has_p1 = (state_q == HM_RUN_SPLIT) ? span_has_p1 : has_p1_q;
    // verilog_format: off
    f_class_inv =
        (!f_decoded || (nf_q == 3'd0) || (seg_last_q == XLEN'(f_seg_bytes) - XLEN'(1))) &&
        (!f_first_field || ((field_q == 3'd0) && !field_off_q[12])) &&
        (!f_any_field || ((field_q <= nf_q) &&
         ((nf_q == 3'd0) ? !field_off_q[12] :
          ((f_end_off < 14'd4160) && ((f_end_off >= 14'd4096) == f_seg_has_p1))))) &&
        ((state_q != HM_WALK_EVAL_P0) || (walk_eval_kind_q == WE_PAGE_FAULT) ||
         (walk_eval_kind_q == WE_ACCESS_FAULT) ||
         ((walk_eval_kind_q == WE_PBMT_NON_PMA) == f_page_class_q[0])) &&
        ((state_q != HM_WALK_EVAL_P1) || (walk_eval_kind_q == WE_PAGE_FAULT) ||
         (walk_eval_kind_q == WE_ACCESS_FAULT) ||
         ((walk_eval_kind_q == WE_PBMT_NON_PMA) == f_page_class_q[1])) &&
        (!f_page0_done || p0_cached_q || (p0_pbmt_q == f_page_class_q[0])) &&
        (!f_page1_done || !has_p1_q || p1_cached_q || (p1_pbmt_q == f_page_class_q[1])) &&
        (((state_q != HM_RUN_UNC_RD) && (state_q != HM_RUN_UNC_PRE)) ||
         (field_off_q[12] ? (has_p1_q && !p1_cached_q) : !p0_cached_q)) &&
        (!unc_req_q || (unc_pbmt_q == f_unc_class_q));
    // verilog_format: on
    p_unc_beat_page_class :
    assert (!(f_class_inv && o_unc_req_valid) || (o_unc_req_pbmt == f_unc_class_q));
  end

  logic f_past_valid = 1'b0;
  logic f_resume_ok;
  assign f_resume_ok = (state_q != HM_PREPARED) || (prepared_resume_q == HM_COMMIT_ARM) ||
                       (prepared_resume_q == HM_FAULT_ARM) ||
                       (prepared_resume_q == HM_PARTIAL_ARM) || (prepared_resume_q == HM_RUN_SEEK);
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (f_past_valid) begin
      if ($past(i_rst) || $past(f_run_inv)) begin
        p_run_inv_inductive : assert (f_run_inv);
      end
      if ($past(i_rst) || $past(f_run_inv && f_class_inv)) begin
        p_class_inv_inductive : assert (f_class_inv);
      end
      // The hold is tested in the arm and seek branches, so the hold
      // properties cover states whose saved resume state is one of them
      // (f_resume_ok), which p_prepared_resume_inductive keeps invariant.
      if ($past(
              !i_rst && !flush_q && !fatal_q && !prepare_cancel && f_resume_ok &&
                (!tile_span_ok || f_span_inv) &&
                preparing_q && !run_started_q && !(i_vec_idle || span_go) &&
                (prepare_terminal || state_q == HM_PREPARED)
          )) begin
        // A failed tile range stays private and rewinds before parking.
        p_prepared_hold_private :
        assert (state_q == ($past(
            f_tile_retry
        ) ? HM_TILE_RESTART : HM_PREPARED) && preparing_q && !run_started_q && !shield_q &&
            !fault_pending_q);
      end
      // Admission releases only a held cached span: a held fault, partial
      // run or element-run fallback still waits for the backend to drain.
      if ($past(
              !i_rst && !flush_q && !fatal_q && !prepare_cancel && f_resume_ok &&
                (!tile_span_ok || f_span_inv) &&
                preparing_q &&
                !run_started_q && !i_vec_idle && state_q == HM_PREPARED &&
                prepared_resume_q != HM_COMMIT_ARM
          )) begin
        p_admission_only_spans : assert (state_q == HM_PREPARED);
      end
      if ($past(
              i_rst || state_q != HM_PREPARED ||
                prepared_resume_q == HM_COMMIT_ARM || prepared_resume_q == HM_FAULT_ARM ||
                prepared_resume_q == HM_PARTIAL_ARM || prepared_resume_q == HM_RUN_SEEK
          )) begin
        p_prepared_resume_inductive :
        assert (state_q != HM_PREPARED ||
            prepared_resume_q == HM_COMMIT_ARM || prepared_resume_q == HM_FAULT_ARM ||
            prepared_resume_q == HM_PARTIAL_ARM || prepared_resume_q == HM_RUN_SEEK);
      end
      if ($past(!i_rst && !flush_q && !fatal_q && prepare_cancel)) begin
        p_prepare_cancel_state : assert (state_q == HM_IDLE && !preparing_q && !shield_q);
      end
      if ($past(i_rst)) begin
        p_rst_fault_pending : assert (!fault_pending_q && !o_vmem_head_fault);
        p_rst_run_started : assert (!run_started_q);
        p_rst_idx_vrf_cap : assert (!idx_vrf_cap_q);
      end else if ($past(flush_q) || $past(fatal_q)) begin
        p_flush_or_fatal_clears_fault : assert (!fault_pending_q && !o_vmem_head_fault);
        p_flush_or_fatal_clears_started : assert (!run_started_q);
        p_flush_or_fatal_clears_idx_cap : assert (!idx_vrf_cap_q);
      end else if ($past(run_started_q) && !$past(head_matches_q)) begin
        if ($past(f_run_inv) && ($past(state_q) != HM_WAIT_RETIRE)) begin
          p_midrun_mismatch_never_idle : assert (state_q != HM_IDLE);
          p_midrun_mismatch_keeps_started : assert (run_started_q);
          p_midrun_mismatch_no_new_req :
          assert (!unc_req_q && !$past(
              o_desc_valid
          ) && !$past(
              o_walk_req_valid
          ) && !$past(
              o_cdb_done
          ));
        end
        if (!$past(tile_span_ok) && f_is_run_hold_state($past(state_q))) begin
          p_midrun_mismatch_holds_state : assert (state_q == $past(state_q));
          p_midrun_mismatch_holds_ctrl :
          assert (run_started_q && (shield_q == $past(
              shield_q
          )) && (unc_bus_hold_q == $past(
              unc_bus_hold_q
          )) && !unc_req_q);
          p_midrun_mismatch_holds_pub :
          assert (!$past(o_desc_valid) && !$past(o_walk_req_valid) && !$past(o_cdb_done));
        end
        if ($past(state_q) == HM_RUN_SEEK) begin
          p_midrun_mismatch_seek_stable :
          assert ((run_elem_q == $past(run_elem_q)) && (run_addr_q == $past(run_addr_q)));
        end
        if ($past(state_q) == HM_RUN_IDX) begin
          p_midrun_mismatch_idx_no_vrf_rd : assert (!$past(o_vrf_read_en));
        end
        if ($past(state_q) == HM_RUN_IDX_CAP) begin
          p_midrun_mismatch_idx_cap_preserves :
          assert (idx_vrf_cap_q && ($past(
              idx_vrf_cap_q
          ) ? (idx_vrf_q == $past(
              idx_vrf_q
          )) : (idx_vrf_q == $past(
              i_vrf_read_data
          ))));
        end
        if ($past(state_q) == HM_RUN_IDX_ADD) begin
          p_midrun_mismatch_idx_add_stable : assert (run_addr_q == $past(run_addr_q));
        end
        if ($past(state_q) == HM_RUN_ADDR) begin
          p_midrun_mismatch_addr_stable :
          assert ((field_q == $past(
              field_q
          )) && (va_first_q == $past(
              va_first_q
          )) && (va_last_end_q == $past(
              va_last_end_q
          )));
        end
        if ($past(state_q) == HM_RUN_SPLIT) begin
          p_midrun_mismatch_split_stable :
          assert ((has_p1_q == $past(has_p1_q)) && (p1_tval_q == $past(p1_tval_q)));
        end
        if ($past(state_q) == HM_WALK_WAIT_P0) begin
          p_midrun_walk_wait_p0_resp :
          assert ($past(
              walk_reissue_q || i_tlb_invalidate
          ) ? (state_q == HM_WALK_REQ_P0) : $past(
              walk_resp_match
          ) ? ((state_q != HM_WALK_WAIT_P0) && (ppn0_q == $past(
              f_walk_ppn0
          ))) : (state_q == HM_WALK_WAIT_P0));
        end
        if ($past(state_q) == HM_WALK_WAIT_P1) begin
          p_midrun_walk_wait_p1_resp :
          assert ($past(
              walk_reissue_q || i_tlb_invalidate
          ) ? (state_q == HM_WALK_REQ_P1) : $past(
              walk_resp_match
          ) ? ((state_q != HM_WALK_WAIT_P1) && (ppn1_q == $past(
              f_walk_ppn1
          ))) : (state_q == HM_WALK_WAIT_P1));
        end
        if ($past(state_q) == HM_RUN_WAIT) begin
          p_midrun_vmu_wait_resp :
          assert (!$past(
              i_vmu_done
          ) ? ((state_q == HM_RUN_WAIT) && (shield_q == $past(
              shield_q
          )) && (unc_bus_hold_q == $past(
              unc_bus_hold_q
          ))) : ((state_q != HM_IDLE) && (state_q != HM_RUN_WAIT)));
        end
        if ($past(state_q) == HM_RUN_UNC_WAIT) begin
          p_midrun_unc_wait_resp :
          assert (($past(
              unc_req_q
          ) || !$past(
              i_unc_resp_valid
          )) ? ((state_q == HM_RUN_UNC_WAIT) && (shield_q == $past(
              shield_q
          )) && (unc_bus_hold_q == $past(
              unc_bus_hold_q
          ))) : ((state_q != HM_IDLE) && (state_q != HM_RUN_UNC_WAIT)));
        end
        if ($past(state_q) == HM_RUN_UNC_WB) begin
          p_midrun_unc_wb_resp :
          assert (($past(
              o_vrf_write_en
          ) == !$past(
              cancel_outputs
          )) && (state_q != HM_IDLE) && (state_q != HM_RUN_UNC_WB));
        end
        if ($past(state_q) == HM_CDB_OK) begin
          p_midrun_cdb_ok_hold_or_ack :
          assert (!$past(
              o_vhead_complete.valid
          ) && (state_q == ($past(
              cdb_accepted_q
          ) ? HM_WAIT_RETIRE : HM_CDB_OK)));
        end
        if ($past(state_q) == HM_CDB_FAULT) begin
          p_midrun_cdb_fault_hold_or_ack :
          assert (!$past(
              o_vhead_complete.valid
          ) && (state_q == ($past(
              cdb_accepted_q
          ) ? HM_WAIT_TRAP : HM_CDB_FAULT)));
        end
        if ($past(state_q) == HM_WAIT_RETIRE) begin
          p_midrun_wait_retire_hold_or_commit :
          assert ($past(
              commit_hit
          ) ? ((state_q == HM_IDLE) && !run_started_q && !shield_q) :
              ((state_q == HM_WAIT_RETIRE) && run_started_q && (shield_q == $past(
              shield_q
          ))));
        end
        if ($past(state_q) == HM_WAIT_TRAP) begin
          p_midrun_wait_trap_hold :
          assert ((state_q == HM_WAIT_TRAP) && run_started_q && (shield_q == $past(shield_q)));
        end
      end else if (!$past(run_started_q) && !$past(head_matches_q)) begin
        if (($past(
                state_q
            ) == HM_RUN_SETTLE) || ($past(
                state_q
            ) == HM_RUN_LAUNCH) || ($past(
                state_q
            ) == HM_RUN_UNC_RD) || ($past(
                state_q
            ) == HM_RUN_UNC_PRE)) begin
          p_prestart_unc_mismatch_abandons :
          assert ((state_q == HM_IDLE) && !shield_q && !unc_bus_hold_q && !run_started_q &&
                  !unc_req_q && !$past(
              o_desc_valid
          ));
        end else if (($past(
                state_q
            ) == HM_RUN_TRIM_SETTLE) || ($past(
                state_q
            ) == HM_FAULT_SETTLE)) begin
          p_prestart_settle_mismatch_abandons : assert ((state_q == HM_IDLE) && !shield_q);
        end else if (($past(state_q) == HM_WALK_REQ_P0) || ($past(state_q) == HM_WALK_REQ_P1)) begin
          p_prestart_walk_req_holds :
          assert ((state_q == ($past(
              preparing_q
          ) ? HM_IDLE : $past(
              state_q
          ))) && !$past(
              o_walk_req_valid
          ));
        end
      end
      if (($past(
              state_q
          ) != HM_PREPARED || $past(
              prepared_resume_q
          ) == HM_COMMIT_ARM || $past(
              prepared_resume_q
          ) == HM_FAULT_ARM || $past(
              prepared_resume_q
          ) == HM_PARTIAL_ARM || $past(
              prepared_resume_q
          ) == HM_RUN_SEEK) && ($past(
              i_rst
          ) || ($past(
              fault_pending_q
          ) == (($past(
              state_q
          ) == HM_CDB_FAULT) || ($past(
              state_q
          ) == HM_WAIT_TRAP))))) begin
        p_fault_pending_inductive :
        assert (fault_pending_q == ((state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP)));
      end
    end
  end
`endif

`ifdef VEC_HEAD_MMU_RUN_HOLD_COVER_PROOF
  // Unit-level reachability witnesses from reset for mid-run head-mismatch
  // holds, already-issued response consumption during a mismatch, resume to
  // completion, and flush cancellation during a hold. Use the final index
  // of v16 and first of v17 so the second element must request a new read.
  // The translated vloxei32.v v8, (x10), v16 uses e32,m2 and rs1=0x400000.
  // i_head_safe remains unconstrained. One optional flush can occur anywhere.
  localparam logic [15:0] FcSecond = 16'(VLEN / 32);
  localparam logic [15:0] FcFirst = FcSecond - 16'd1;
  localparam logic [VLEN-1:0] FcIdxValid = VLEN'(32'h0000_1000);
  localparam logic [VLEN-1:0] FcIdxStale = {VLEN / 32{32'h0000_9000}};
  logic fc_past_valid = 1'b0;
  logic fc_issue_win_q = 1'b0;
  logic fc_vrf_rd_en_q = 1'b0;
  logic [4:0] fc_vrf_rd_addr_q = '0;
  logic fc_walk_pending_q = 1'b0;
  logic [riscv_pkg::Sv39VpnBits-1:0] fc_pending_vpn_q = '0;
  logic fc_vmu_busy_q = 1'b0;
  logic [2:0] fc_launches_q = '0;
  logic [2:0] fc_dones_q = '0;
  logic fc_first_ok_q = 1'b0;
  logic fc_second_ok_q = 1'b0;
  logic fc_cdb_done_ok_q = 1'b0;
  logic fc_cdb_registered_q = 1'b0;
  logic fc_retired_q = 1'b0;
  logic fc_ever_flushed_q = 1'b0;
  logic fc_held_any_q = 1'b0;
  logic fc_launch_entered_mismatch_q = 1'b0;
  logic fc_held_launch_q = 1'b0;
  logic fc_held_check_p0_q = 1'b0;
  logic fc_held_idx_cap_retain_q = 1'b0;
  logic fc_walk_resp_mismatch_q = 1'b0;
  logic fc_vmu_resp_mismatch_q = 1'b0;

  always_ff @(posedge i_clk) begin
    fc_past_valid <= 1'b1;
    if (!fc_past_valid)
      assume (i_rst);
      else assume (!i_rst);
    assume (!i_fatal_stop && !i_vmu_fatal && !i_int_take_armed && !i_tlb_invalidate);
    // Present the single vector memory op once after reset while leaving
    // i_head_safe unconstrained every cycle so head_matches_q can drop and
    // return freely without any assumption keeping the head matched.
    assume (i_head_tag == 3 && !i_rob_empty && (i_head_is_vmem == fc_issue_win_q));
    assume (!fc_ever_flushed_q || !i_flush_all);
    assume (i_head_insn == 32'h0f05_6407 && i_head_vmt_idx == '0);
    assume (i_vec_idle && !i_csr_wb_pending && i_sq_committed_empty);
    assume (i_vl == FcSecond + 16'd1 && i_vtype == 9'h11 && i_vstart == FcFirst);
    assume (i_rf_read_data == ((o_rf_read_addr == 5'd10) ? 64'h400000 : 64'h0));
    // Model a 1-cycle synchronous VRF read port that drives a distinct stale
    // value whenever no read was issued on the previous cycle, so holding in
    // HM_RUN_IDX_CAP must rely on idx_vrf_cap_q to retain the captured index.
    assume (i_vrf_read_data ==
            (!fc_vrf_rd_en_q ? FcIdxStale :
             (fc_vrf_rd_addr_q == 5'd16) ? '0 :
             (fc_vrf_rd_addr_q == 5'd17) ? FcIdxValid : '1));
    assume (i_translate && !i_eff_priv_u && !i_sum && !i_mxr &&
            (i_pm_mode == riscv_pkg::EnvcfgPmmOff));
    assume (i_unc_port_ready && !i_unc_resp_valid && !i_unc_resp_error && (i_unc_resp_data == '0));
    assume (i_grant == o_vhead_complete.valid);
    assume (i_commit_valid == (fc_cdb_registered_q && !fc_retired_q && !fc_ever_flushed_q));
    assume (i_commit_tag == 3 && !i_commit_exception);
    assume (i_vmu_done == fc_vmu_busy_q && i_walk_req_ready);
    assume (i_walk_resp_valid == fc_walk_pending_q);
    if (i_walk_resp_valid) begin
      assume (i_walk_resp.vpn == fc_pending_vpn_q);
      assume (i_walk_resp.ppn == 44'h83000 + 44'(fc_pending_vpn_q[3:0]) * 44'h100);
      assume (i_walk_resp.level == 0 && i_walk_resp.pbmt == 0);
      assume (i_walk_resp.perm_r && i_walk_resp.perm_w && i_walk_resp.perm_d &&
              !i_walk_resp.perm_u);
      assume (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE);
    end

    if (i_rst) begin
      fc_issue_win_q               <= 1'b1;
      fc_vrf_rd_en_q               <= 1'b0;
      fc_vrf_rd_addr_q             <= '0;
      fc_walk_pending_q            <= 1'b0;
      fc_pending_vpn_q             <= '0;
      fc_vmu_busy_q                <= 1'b0;
      fc_launches_q                <= '0;
      fc_dones_q                   <= '0;
      fc_first_ok_q                <= 1'b0;
      fc_second_ok_q               <= 1'b0;
      fc_cdb_done_ok_q             <= 1'b0;
      fc_cdb_registered_q          <= 1'b0;
      fc_retired_q                 <= 1'b0;
      fc_ever_flushed_q            <= 1'b0;
      fc_held_any_q                <= 1'b0;
      fc_launch_entered_mismatch_q <= 1'b0;
      fc_held_launch_q             <= 1'b0;
      fc_held_check_p0_q           <= 1'b0;
      fc_held_idx_cap_retain_q     <= 1'b0;
      fc_walk_resp_mismatch_q      <= 1'b0;
      fc_vmu_resp_mismatch_q       <= 1'b0;
    end else begin
      fc_issue_win_q   <= 1'b0;
      fc_vrf_rd_en_q   <= o_vrf_read_en;
      fc_vrf_rd_addr_q <= o_vrf_read_addr;
      if (i_flush_all || flush_q) fc_ever_flushed_q <= 1'b1;

      if (o_walk_req_valid && i_walk_req_ready) begin
        fc_walk_pending_q <= 1'b1;
        fc_pending_vpn_q  <= o_walk_vpn;
      end else if (i_walk_resp_valid) begin
        fc_walk_pending_q <= 1'b0;
      end

      if (o_desc_valid) begin
        fc_launches_q <= fc_launches_q + 3'd1;
        fc_vmu_busy_q <= 1'b1;
        if ((fc_launches_q == 3'd0) && (o_desc_first_elem == FcFirst) &&
            (o_desc_last_elem == FcFirst) && (o_desc_ppn0 == 20'h83000)) begin
          fc_first_ok_q <= 1'b1;
        end
        if ((fc_launches_q == 3'd1) && (o_desc_first_elem == FcSecond) &&
            (o_desc_last_elem == FcSecond) && (o_desc_ppn0 == 20'h83100)) begin
          fc_second_ok_q <= 1'b1;
        end
      end else if (i_vmu_done) begin
        fc_vmu_busy_q <= 1'b0;
      end
      if (i_vmu_done) fc_dones_q <= fc_dones_q + 3'd1;

      if (o_cdb_done && !o_vhead_complete.exception) fc_cdb_done_ok_q <= 1'b1;
      if (fc_cdb_done_ok_q) fc_cdb_registered_q <= 1'b1;
      if (commit_hit) fc_retired_q <= 1'b1;

      if (fc_past_valid) begin
        if ($past(
                f_is_run_hold_state(
                    state_q
                ) && midrun_mismatch_hold && !flush_q && (fc_dones_q >= 3'd1)
            ) && (state_q == $past(
                state_q
            )) && run_started_q) begin
          fc_held_any_q <= 1'b1;
        end
        if ((state_q == HM_RUN_LAUNCH) && ($past(
                state_q
            ) == HM_RUN_ARM) && midrun_mismatch_hold && !flush_q && !o_desc_valid &&
                (fc_dones_q >= 3'd1)) begin
          fc_launch_entered_mismatch_q <= 1'b1;
        end
        if ($past(
                (state_q == HM_RUN_LAUNCH) && midrun_mismatch_hold && !flush_q &&
                  !o_desc_valid && (fc_dones_q >= 3'd1)
            ) && fc_launch_entered_mismatch_q && (state_q == HM_RUN_LAUNCH) && run_started_q) begin
          fc_held_launch_q <= 1'b1;
        end
        if ($past(
                (state_q == HM_CHECK_P0) && midrun_mismatch_hold && !flush_q && (fc_dones_q >= 3'd1)
            ) && (state_q == HM_CHECK_P0) && run_started_q) begin
          fc_held_check_p0_q <= 1'b1;
        end
        if ($past(
                (state_q == HM_RUN_IDX_CAP) && idx_vrf_cap_q && run_started_q && !flush_q &&
                  (fc_dones_q >= 3'd1) && (i_vrf_read_data == FcIdxStale) &&
                  (idx_vrf_q == FcIdxValid)
            ) && (idx_vrf_q == FcIdxValid)) begin
          fc_held_idx_cap_retain_q <= 1'b1;
        end
        if ($past(
                (state_q == HM_WALK_WAIT_P0) && midrun_mismatch_hold && !flush_q &&
                  walk_resp_match && (fc_dones_q >= 3'd1)
            ) && (state_q == HM_RUN_ARM) && (ppn0_q == 20'h83100) && run_started_q) begin
          fc_walk_resp_mismatch_q <= 1'b1;
        end
        if ($past(
                (state_q == HM_RUN_WAIT) && midrun_mismatch_hold && !flush_q &&
                  i_vmu_done && (fc_dones_q == 3'd1)
            ) && (state_q == HM_CDB_OK) && run_started_q) begin
          fc_vmu_resp_mismatch_q <= 1'b1;
        end
      end

`ifdef VEC_HEAD_MMU_GRANT_WITNESS
      // The second index is requested after a real first element. Lose the
      // head for one cycle, regain it without a grant, then service the read.
      c_witness_idx_resume :
      cover (!fc_ever_flushed_q && fc_first_ok_q && !flush_q && !fatal_q &&
             state_q == HM_RUN_IDX && head_matches_q && o_vrf_read_req && i_vrf_read_grant &&
             $past(
          !i_rst && !flush_q && !fatal_q && state_q == HM_RUN_IDX &&
                   run_started_q && head_matches_q && o_vrf_read_req && !i_vrf_read_grant
      ) && $past(
          !i_rst && !flush_q && !fatal_q && state_q == HM_RUN_IDX &&
                   run_started_q && !head_matches_q && o_vrf_read_req && !i_vrf_read_grant,
          2
      ));
`endif
      c_hold_launch_resume_complete :
      cover (fc_held_launch_q && !fc_ever_flushed_q && fc_first_ok_q && fc_second_ok_q &&
             (fc_launches_q == 3'd2) && (fc_dones_q == 3'd2) && fc_cdb_done_ok_q && commit_hit);
      c_hold_check_p0_resume_complete :
      cover (fc_held_check_p0_q && !fc_ever_flushed_q && fc_first_ok_q && fc_second_ok_q &&
             (fc_launches_q == 3'd2) && (fc_dones_q == 3'd2) && fc_cdb_done_ok_q && commit_hit);
      c_hold_idx_cap_retain_resume_complete :
      cover (fc_held_idx_cap_retain_q && !fc_ever_flushed_q && fc_first_ok_q && fc_second_ok_q &&
             (fc_launches_q == 3'd2) && (fc_dones_q == 3'd2) && fc_cdb_done_ok_q && commit_hit);
      c_resp_walk_during_mismatch_resume_complete :
      cover (fc_walk_resp_mismatch_q && !fc_ever_flushed_q && fc_first_ok_q && fc_second_ok_q &&
             (fc_launches_q == 3'd2) && (fc_dones_q == 3'd2) && fc_cdb_done_ok_q && commit_hit);
      c_resp_vmu_during_mismatch_resume_complete :
      cover (fc_vmu_resp_mismatch_q && !fc_ever_flushed_q && fc_first_ok_q && fc_second_ok_q &&
             (fc_launches_q == 3'd2) && (fc_dones_q == 3'd2) && fc_cdb_done_ok_q && commit_hit);
      c_hold_flush_cancel :
      cover (fc_past_valid && fc_first_ok_q && $past(
          fc_held_any_q && f_is_run_hold_state(state_q) && midrun_mismatch_hold && flush_q
      ) && (state_q == HM_IDLE) && !run_started_q && !shield_q && !fault_pending_q &&
          !idx_vrf_cap_q && !o_desc_valid && !o_walk_req_valid && !o_vhead_complete.valid);
      c_hold_idx_cap_flush_cancel :
      cover (fc_past_valid && fc_first_ok_q && $past(
          (state_q == HM_RUN_IDX_CAP) && idx_vrf_cap_q && midrun_mismatch_hold &&
                   flush_q && (fc_dones_q >= 3'd1)
      ) && (state_q == HM_IDLE) && !run_started_q && !shield_q && !fault_pending_q &&
          !idx_vrf_cap_q && !o_desc_valid && !o_walk_req_valid && !o_vhead_complete.valid);
    end
  end
`endif

  // The formatter splits the casts and per-element tables below; keep them as written.
  // verilog_format: off
`ifdef VEC_HEAD_MMU_REUSE_PROOF
  // Two translated runs that reuse page translations, at VLEN 128.
  //   Eviction (VEC_HEAD_MMU_REUSE_EVICT): vluxei32.v v8, (x10), v16 (or
  //   vsuxei32.v) with vl = 3 and x10 = 0x3ff000. Element 0 at 0x400ffe
  //   fills 0x400 and 0x401. Element 1 either hits at 0x401010 or fills
  //   0x402 and 0x403 at 0x402ffe. Element 2 at 0x3ffffe fills 0x3ff,
  //   evicting 0x400 in the second case. Its page 1 uses the copy taken
  //   on that same edge. Any of the three original pages may fault.
  //   Invalidation (otherwise): vlse32.v v8, (x10), x11 (or vsse32.v) with
  //   vl = 2, x10 = 0x400ffe and x11 = 0x800: element 0 at 0x400ffe (pages
  //   0x400 and 0x401) and element 1 at 0x4017fe (0x401, from the table). The
  //   walker may hold a request for a cycle and answers one or two cycles after
  //   accepting it; one invalidation arrives at any cycle and discards the walk
  //   in flight. (The rules proof covers any sequence of invalidations, one
  //   transition at a time.)
  // The memory unit completes an element in the cycle after its launch.
  // A bus fault can precede a later page fault. Check the failed element's
  // two possible addresses independently of the head's translation state.
  logic f_past_valid = 1'b0;
  (* anyconst *) logic f_store;
`ifdef VEC_HEAD_MMU_REUSE_EVICT
  localparam bit FEvict = 1'b1;
  (* anyconst *) logic [1:0] f_fault_page;  // 0..2: page 0x3ff + n faults; 3: none
  wire f_ready = 1'b1;
  wire f_inval = 1'b0;
  logic f_reply;
  assign f_reply = 1'b1;
`else
  localparam bit FEvict = 1'b0;
  wire [1:0] f_fault_page = 2'd3;
  (* anyseq *) logic f_ready_any, f_reply_any, f_inval_any;
  logic f_stalled_q = 1'b0;  // a request was held last cycle
  logic f_waited_q = 1'b0;  // the walk in flight was not answered last cycle
  logic f_inval_used_q = 1'b0;
  logic f_ready, f_reply, f_inval;
  assign f_ready = f_ready_any || f_stalled_q;
  assign f_reply = f_reply_any || f_waited_q;
  assign f_inval = f_inval_any && !f_inval_used_q;
`endif
  logic f_cdb_accepted = 1'b0;
  logic f_cdb_registered = 1'b0;
  logic f_retired = 1'b0;
  logic f_walk_pending = 1'b0;
  logic [riscv_pkg::Sv39VpnBits-1:0] f_pending_vpn;
  // Pages 0x3ff..0x403 answered without a fault since the last invalidation
  logic [4:0] f_fresh = '0;
  logic [1:0] f_launches = '0;
  logic f_bus_fault = 1'b0;
  logic [XLEN-1:0] f_bus_tval;
  logic [1:0] f_bus_elem;
  logic f_vmu_busy = 1'b0;
  logic [4:0] f_vrf_addr_q = '0;
  // Races seen: an invalidation in page 0's check holding a hit, in page 0's
  // walk wait, in element 0's page-1 phase, and in the arm
  logic f_inval_p0_hit = 1'b0;
  logic f_inval_wait0 = 1'b0;
  logic f_inval_p1 = 1'b0;
  logic f_inval_arm = 1'b0;
  logic [1:0] f_walks_since_launch = '0;
`ifndef VEC_HEAD_MMU_REUSE_EVICT
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_stalled_q <= 1'b0;
      f_waited_q <= 1'b0;
      f_inval_used_q <= 1'b0;
    end else begin
      f_stalled_q <= o_walk_req_valid && !f_ready;
      f_waited_q <= f_walk_pending && !i_walk_resp_valid && !i_tlb_invalidate && !walk_accept;
      if (i_tlb_invalidate) f_inval_used_q <= 1'b1;
    end
  end
`endif
  logic [1:0] f_k;
  logic [2:0] f_pg0, f_pg1;
  (* anyconst *) logic f_full;
  wire f_replace = FEvict && f_full;
  logic f_strad;
  logic [11:0] f_off;
  // Element k: its first page, whether it straddles, its second page and its
  // offset; a page's frame; and the element of the first fault and its xtval.
  assign f_k = run_elem_q[1:0];
  always_comb begin
    unique case (f_k)
      2'd0: begin
        f_pg0 = 3'd1; f_strad = 1'b1; f_pg1 = 3'd2; f_off = 12'hffe;
      end
      2'd1: begin
        f_pg0 = f_replace ? 3'd3 : 3'd2; f_strad = f_replace;
        f_pg1 = f_replace ? 3'd4 : 3'd2; f_off = f_replace ? 12'hffe : FEvict ? 12'h010 : 12'h7fe;
      end
      default: begin
        f_pg0 = 3'd0; f_strad = 1'b1; f_pg1 = 3'd1; f_off = 12'hffe;
      end
    endcase
  end
  function automatic logic [riscv_pkg::VmtPpnBits-1:0] f_frame(input logic [2:0] pg);
    f_frame = riscv_pkg::VmtPpnBits'(20'h82f00) + riscv_pkg::VmtPpnBits'(pg) * 20'h100;
  endfunction
  logic [1:0] f_fault_elem, f_elems;
  logic [XLEN-1:0] f_fault_tval;
  assign f_elems = FEvict ? 2'd3 : 2'd2;
  always_comb begin
    unique case (f_fault_page)
      2'd0: begin  // element 2's first page
        f_fault_elem = 2'd2;
        f_fault_tval = 64'h3ffffe;
      end
      2'd1: begin  // element 0's first page
        f_fault_elem = 2'd0;
        f_fault_tval = 64'h400ffe;
      end
      2'd2: begin  // element 0's second page
        f_fault_elem = 2'd0;
        f_fault_tval = 64'h401000;
      end
      default: begin
        f_fault_elem = 2'd3;
        f_fault_tval = '0;
      end
    endcase
  end
  logic f_resp_ok;
  assign f_resp_ok = i_walk_resp_valid && (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE);
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid)
      assume (i_rst);
      else assume (!i_rst);
    assume (!i_flush_all && !i_fatal_stop && !i_vmu_fatal);
    assume (i_head_tag == 3 && !i_rob_empty && i_head_safe);
    assume (i_head_is_vmem == !f_cdb_registered &&
            i_head_insn == (FEvict ? (f_store ? 32'h07056427 : 32'h07056407) :
                                     (f_store ? 32'h0ab56427 : 32'h0ab56407)));
    assume (i_head_vmt_idx == 0 && i_vec_idle && !i_csr_wb_pending && !i_int_take_armed);
    assume (i_vl == (FEvict ? 16'd3 : 16'd2) && i_vtype == 9'h10 && i_vstart == 0);
    assume (i_vrf_read_data == ((f_vrf_addr_q == 5'd16) ?
                                (f_replace ? VLEN'(96'h00000ffe_00003ffe_00001ffe) :
                                             VLEN'(96'h00000ffe_00002010_00001ffe)) : '1));
    assume (i_rf_read_data == ((o_rf_read_addr == 5'd10) ? (FEvict ? 64'h3ff000 : 64'h400ffe) :
                               (o_rf_read_addr == 5'd11) ? 64'h800 : 64'h0));
    assume (i_translate && !i_eff_priv_u && !i_sum && !i_mxr &&
            i_pm_mode == riscv_pkg::EnvcfgPmmOff);
    assume (i_tlb_invalidate == f_inval && i_sq_committed_empty && i_walk_req_ready == f_ready);
    assume (i_unc_port_ready && !i_unc_resp_valid && !i_unc_resp_error && (i_unc_resp_data == '0));
    assume (i_vmu_done == f_vmu_busy);
    assume (i_walk_resp_valid == (f_walk_pending && f_reply));
    assume (i_walk_resp.vpn == f_pending_vpn &&
            i_walk_resp.ppn == 44'(f_frame(3'(f_pending_vpn - 27'h3ff))) &&
            i_walk_resp.level == 0 && i_walk_resp.pbmt == riscv_pkg::PbmtPma &&
            i_walk_resp.perm_r && i_walk_resp.perm_w && i_walk_resp.perm_d && !i_walk_resp.perm_u &&
            i_walk_resp.fault_kind == ((f_fault_page != 2'd3 &&
                                       f_pending_vpn == 27'h3ff + 27'(f_fault_page)) ?
                                       riscv_pkg::DFAULT_PAGE : riscv_pkg::DFAULT_NONE));
    assume (i_commit_valid == (f_cdb_registered && (f_fault_page == 2'd3) && !f_retired));
    assume (i_commit_tag == 3 && !i_commit_exception);
    f_vrf_addr_q <= o_vrf_read_addr;
    if (i_rst) begin
      f_cdb_accepted <= 1'b0;
      f_cdb_registered <= 1'b0;
      f_retired <= 1'b0;
      f_walk_pending <= 1'b0;
      f_fresh <= '0;
      f_launches <= '0;
      f_bus_fault <= 1'b0;
      f_vmu_busy <= 1'b0;
      f_inval_p0_hit <= 1'b0;
      f_inval_wait0 <= 1'b0;
      f_inval_p1 <= 1'b0;
      f_inval_arm <= 1'b0;
      f_walks_since_launch <= '0;
    end else begin
      if (i_walk_resp_valid) f_walk_pending <= 1'b0;
      if (walk_accept) begin
        f_walk_pending <= 1'b1;
        f_pending_vpn  <= o_walk_vpn;
        if (f_walks_since_launch != 2'd3) f_walks_since_launch <= f_walks_since_launch + 2'd1;
        p_reuse_walk_vpn :
        assert (o_walk_vpn >= 27'h3ff && o_walk_vpn <= (f_replace ? 27'h403 : 27'h401));
      end
      if (i_tlb_invalidate) begin
        f_walk_pending <= 1'b0;
        f_fresh <= '0;
      end else if (f_resp_ok) begin
        f_fresh[3'(f_pending_vpn - 27'h3ff)] <= 1'b1;
      end
      if (i_tlb_invalidate && (state_q == HM_CHECK_P0) && reuse_hit[0]) f_inval_p0_hit <= 1'b1;
      if (i_tlb_invalidate && (state_q == HM_WALK_WAIT_P0) && f_walk_pending) f_inval_wait0 <= 1'b1;
      if (i_tlb_invalidate && ((state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
                               (state_q == HM_WALK_WAIT_P1)))
        f_inval_p1 <= 1'b1;
      if (i_tlb_invalidate && (state_q == HM_RUN_ARM)) f_inval_arm <= 1'b1;
      // Every valid entry holds a page the walker answered without a fault
      // since the last invalidation, with that page's frame: faults, stale
      // and invalidated replies never fill.
      if (reuse_valid[0]) begin
        p_reuse_entry0_fresh :
        assert ((reuse_vpn[0] >= 27'h3ff) && (reuse_vpn[0] <= 27'h403) &&
                f_fresh[3'(reuse_vpn[0] - 27'h3ff)] &&
                (reuse_frame[0] == f_frame(3'(reuse_vpn[0] - 27'h3ff))));
      end
      if (reuse_valid[1]) begin
        p_reuse_entry1_fresh :
        assert ((reuse_vpn[1] >= 27'h3ff) && (reuse_vpn[1] <= 27'h403) &&
                f_fresh[3'(reuse_vpn[1] - 27'h3ff)] &&
                (reuse_frame[1] == f_frame(3'(reuse_vpn[1] - 27'h3ff))));
      end
      if (reuse_valid[2]) begin
        p_reuse_entry2_fresh :
        assert ((reuse_vpn[2] >= 27'h3ff) && (reuse_vpn[2] <= 27'h403) &&
                f_fresh[3'(reuse_vpn[2] - 27'h3ff)] &&
                (reuse_frame[2] == f_frame(3'(reuse_vpn[2] - 27'h3ff))));
      end
      if (reuse_valid[3]) begin
        p_reuse_entry3_fresh :
        assert ((reuse_vpn[3] >= 27'h3ff) && (reuse_vpn[3] <= 27'h403) &&
                f_fresh[3'(reuse_vpn[3] - 27'h3ff)] &&
                (reuse_frame[3] == f_frame(3'(reuse_vpn[3] - 27'h3ff))));
      end
      // An element arms only when each of its pages was answered without a
      // fault since the last invalidation, and none arrives as it arms.
      if (f_past_valid && $rose(shield_q) &&
          ((state_q == HM_RUN_SETTLE) || (state_q == HM_RUN_LAUNCH))) begin
        p_reuse_arm_fresh :
        assert ($past(!i_tlb_invalidate && f_fresh[f_pg0] && (!f_strad || f_fresh[f_pg1])));
      end
      if (o_desc_valid) begin
        f_launches <= f_launches + 2'd1;
        f_vmu_busy <= 1'b1;
        f_walks_since_launch <= '0;
        // One element at a time, in order, before any faulting element, with
        // each page's own frame (element 2's second page from its copy).
        p_reuse_order :
        assert (!f_bus_fault && !f_vmu_busy && (o_desc_first_elem == 16'(f_launches)) &&
                (o_desc_last_elem == 16'(f_launches)) && (f_launches < f_fault_elem));
        p_reuse_frames :
        assert ((o_desc_ppn0 == f_frame(f_pg0)) && (!f_strad || (o_desc_ppn1 == f_frame(f_pg1))) &&
                (o_desc_page_offset == f_off) && (o_desc_is_store == f_store));
      end
      if (i_vmu_done) begin
        f_vmu_busy <= 1'b0;
        if (i_vmu_run_error) begin
          f_bus_fault <= 1'b1;
          f_bus_elem <= f_launches - 2'd1;
          case (f_launches)
            2'd1: f_bus_tval <= i_vmu_run_error_upper ? 64'h401000 : 64'h400ffe;
            2'd2: f_bus_tval <= f_replace ? (i_vmu_run_error_upper ? 64'h403000 : 64'h402ffe) :
                                FEvict ? 64'h401010 :
                                (i_vmu_run_error_upper ? 64'h401800 : 64'h4017fe);
            default: f_bus_tval <= i_vmu_run_error_upper ? 64'h400000 : 64'h3ffffe;
          endcase
        end
      end
      if (o_cdb_done) begin
        f_cdb_accepted <= 1'b1;
        // The first fault is reported exactly, after the elements before it.
        p_reuse_completion :
        assert (!f_vmu_busy && (f_bus_fault ?
                (o_vhead_complete.exception && f_launches == f_bus_elem + 2'd1 &&
                 f_bus_elem < f_fault_elem && o_vmem_fault_vstart_valid &&
                 (o_vmem_fault_vstart == 16'(f_bus_elem)) &&
                 (o_vhead_complete.exc_cause == (f_store ? riscv_pkg::ExcStoreAccessFault :
                                                           riscv_pkg::ExcLoadAccessFault)) &&
                 (o_vhead_complete.value == riscv_pkg::ValW'(f_bus_tval))) :
                ((o_vhead_complete.exception == (f_fault_page != 2'd3)) &&
                 (f_launches == ((f_fault_page == 2'd3) ? f_elems : f_fault_elem)) &&
                 ((f_fault_page == 2'd3) ||
                  (o_vmem_fault_vstart_valid && (o_vmem_fault_vstart == 16'(f_fault_elem)) &&
                   (o_vhead_complete.exc_cause == (f_store ? riscv_pkg::ExcStorePageFault :
                                                             riscv_pkg::ExcLoadPageFault)) &&
                   (o_vhead_complete.value == riscv_pkg::ValW'(f_fault_tval)))))));
      end
      if (f_cdb_accepted) f_cdb_registered <= 1'b1;
      if (i_commit_valid) f_retired <= 1'b1;
      c_reuse_retire : cover (i_commit_valid && !f_bus_fault);
      c_reuse_p0_hit :
      cover (o_desc_valid && (f_launches == 2'd1) && (f_walks_since_launch == 2'd0));
`ifdef VEC_HEAD_MMU_REUSE_EVICT
      c_reuse_evicted_copy :
      cover (o_desc_valid && f_replace && (f_launches == 2'd2) && (f_walks_since_launch == 2'd1) &&
             (&reuse_valid) && (reuse_vpn[0] == 27'h3ff) && (o_desc_ppn1 == f_frame(3'd1)));
      c_reuse_fault : cover (o_cdb_done && !f_bus_fault && (f_fault_page == 2'd0));
`else
      c_reuse_inval_p0_hit : cover (f_inval_p0_hit && i_commit_valid && !f_bus_fault);
      c_reuse_inval_wait0 : cover (f_inval_wait0 && i_commit_valid && !f_bus_fault);
      c_reuse_inval_p1 : cover (f_inval_p1 && i_commit_valid && !f_bus_fault);
      c_reuse_inval_arm : cover (f_inval_arm && i_commit_valid && !f_bus_fault);
`endif
    end
  end
`endif

  // verilog_format: on

  // verilog_format: off
`ifdef VEC_HEAD_MMU_REUSE_RULES_PROOF
  // Translation reuse rules from arbitrary state, checked across one
  // transition. The shared component assumptions above apply: the read grant
  // is given, and no preparation, older vector store, configuration commit,
  // vl trim or partial flush arrives. Every other input is free.
  //   1. Each translated check can skip the shared walk only on a
  //      canonical, authorized hit in the current context. A miss must
  //      respect the registered older-store drain.
  //   2. An invalidation in page 1's check, its walk states or the arm of a
  //      translated run element marks the element stale, also while a head
  //      mismatch holds the run. An invalidation after the element's page-0
  //      check and before it arms, in this cycle or marked earlier, sends it
  //      back to page 0's check: from the page-1 check (ahead of its faults)
  //      and evaluation unless a head mismatch holds the run, from the page-1
  //      request and wait and the arm when the head matches, and from a
  //      page-1 response to a marked element in any case.
  //   3. Only successful, owned, cacheable replies fill the table.
  //      A clear outside reset blocks use and fill immediately. Reset
  //      wins at the sampling edge. Both drop resident and saved hits.
  logic f_past_valid = 1'b0;
  logic f_case, f_page1_phase;
  assign f_case = !i_rst && !fatal_q && !flush_q && !prepare_cancel &&
                  !(preparing_q && !run_started_q && !i_vec_idle &&
                    (prepare_terminal || (state_q == HM_PREPARED)));
  assign f_page1_phase = (state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
                         (state_q == HM_WALK_WAIT_P1) || (state_q == HM_WALK_EVAL_P1) ||
                         (state_q == HM_RUN_ARM);
  wire f_discard = i_rst || i_tlb_invalidate || i_flush_all || flush_q ||
      i_fatal_stop || i_vmu_fatal || fatal_q || !i_translate || !translate_q ||
      (i_eff_priv_u != eff_priv_u_q) || (i_sum != sum_q) || (i_mxr != mxr_q) ||
      (i_pm_mode != pm_mode_q) || (state_q == HM_CDB_FAULT) ||
      (state_q == HM_CDB_OK && trim_q) || (ZvvmEnabled[0] && state_q == HM_TILE_RESTART);
  wire f_priv_ok = i_walk_resp.perm_u ? (sum_q || eff_priv_u_q) : !eff_priv_u_q;
  wire [XLEN-1:0] f_fill_pa = ma_pkg::leaf_pa(
      i_walk_resp.ppn, i_walk_resp.level, check_va[state_q == HM_WALK_WAIT_P1]);
  always_comb begin
    p_rights :
    assert (!reuse_fill ||
        (reuse_fill_permission == {f_priv_ok && i_walk_resp.perm_w && i_walk_resp.perm_d,
                                   f_priv_ok && (i_walk_resp.perm_r ||
                                                 (mxr_q && i_walk_resp.perm_x))}));
    p_fill_matched :
    assert (!reuse_fill ||
            (translate_q && !prepare_cancel && !walk_reissue_q && !i_tlb_invalidate &&
             i_walk_resp_valid && walk_owner_pending_q && walk_owner_usable_q &&
             (walk_epoch_q == prepare_epoch_q) && (walk_owner_vpn_q == walk_vpn_q) &&
             (walk_vpn_q == i_walk_resp.vpn) && i_walk_resp.pbmt == riscv_pkg::PbmtPma &&
             i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
             !ma_pkg::leaf_ppn_out_of_range(i_walk_resp.ppn) &&
             reuse_fill_permission[is_store_q] && CACHED_TIER_EN &&
             riscv_pkg::pma_cached_ok(f_fill_pa) &&
             (reuse_fill_ppn == f_fill_pa[12+:riscv_pkg::VmtPpnBits]) &&
             ((state_q == HM_WALK_WAIT_P0) || (state_q == HM_WALK_WAIT_P1))));
    p_no_eval_fill :
    assert (!(reuse_fill && ((state_q == HM_WALK_EVAL_P0) || (state_q == HM_WALK_EVAL_P1))));
    p_bare_no_take : assert (translate_q || (reuse_use == 2'b00));
  end
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    // The current non-reset edge still forbids a request on discard.
    // After a reset edge no request could have installed a translation
    // or advanced a page check, even if its raw enable was high.
    p_discard_now :
    assert ((!f_discard || i_rst || (!reuse_fill && !reuse_take0 && !reuse_take1)) &&
            (!f_past_valid || !$past(i_rst) ||
             (state_q == HM_IDLE && reuse_hit == '0 && reuse_valid == '0 && reuse_victim == '0)));
    if (f_past_valid && $past(f_discard)) begin
      p_inval_drops : assert ((reuse_hit == 2'b00) && (reuse_valid == 4'b0));
    end
    if (f_past_valid && !$past(i_rst)) begin
      if ($past(f_case && state_q == HM_CHECK_P0) && state_q == HM_WALK_REQ_P0)
        p_drain0 : assert ($past(walk_safe_q));
      if ($past(f_case && state_q == HM_CHECK_P1) && state_q == HM_WALK_REQ_P1)
        p_drain1 : assert ($past(walk_safe_q));
      if ($past(f_case && i_tlb_invalidate && translate_q && run_q && f_page1_phase)) begin
        p_stale_mark : assert (xlate_stale_q);
      end
      if ($past(f_case && (state_q == HM_CHECK_P0) && translate_q) &&
          ((state_q == HM_CHECK_P1) || (state_q == HM_RUN_ARM) || (state_q == HM_COMMIT_ARM))) begin
        p_take0_checked :
        assert ($past(reuse_hit[0] && va_canonical[0] && !f_discard &&
                      !i_tlb_invalidate && !walk_reissue_q) && (ppn0_q == $past(reuse_ppn0)));
      end
      if ($past(f_case && (state_q == HM_CHECK_P1) && translate_q) &&
          ((state_q == HM_RUN_ARM) || (state_q == HM_COMMIT_ARM))) begin
        p_take1_checked :
        assert ($past(reuse_hit[1] && va_canonical[1] && !f_discard &&
                      !i_tlb_invalidate && !xlate_stale_q) && (ppn1_q == $past(reuse_ppn1)));
      end
      if ($past(f_case && translate_q && run_q &&
                ((!midrun_mismatch_hold &&
                  (((state_q == HM_CHECK_P1) && (xlate_stale_q || i_tlb_invalidate)) ||
                   ((state_q == HM_WALK_EVAL_P1) &&
                    (walk_reissue_q || i_tlb_invalidate || xlate_stale_q)))) ||
                 (head_matches_q &&
                  (((state_q == HM_WALK_REQ_P1) && i_tlb_invalidate) ||
                   ((state_q == HM_WALK_WAIT_P1) && (walk_reissue_q || i_tlb_invalidate)))) ||
                 ((state_q == HM_WALK_WAIT_P1) && !walk_reissue_q && !i_tlb_invalidate &&
                  xlate_stale_q && walk_resp_match) ||
                 ((state_q == HM_RUN_ARM) && head_matches_q && !i_int_take_armed &&
                  (xlate_stale_q || i_tlb_invalidate))))) begin
        p_both_page_restart : assert (state_q == HM_CHECK_P0);
      end
    end
  end
`endif
  // verilog_format: on

`ifdef VEC_HEAD_MMU_BOUNDS_PROOF
  // Compare the direct ordinary-span bounds with the general active-mask
  // search for arbitrary instruction and CSR register contents.
  logic f_bounds_any;
  logic [15:0] f_bounds_first, f_bounds_last;
  always_comb begin
    f_bounds_any   = 1'b0;
    f_bounds_first = '0;
    f_bounds_last  = '0;
    for (int k = 0; k < VLEN; k++) begin
      if (dec_active_mask[k]) begin
        if (!f_bounds_any) f_bounds_first = 16'(k);
        f_bounds_last = 16'(k);
        f_bounds_any  = 1'b1;
      end
    end
    if (dec_ordinary_span) begin
      p_direct_empty : assert (f_bounds_any == (vl_q != 0));
      p_direct_first : assert (!f_bounds_any || f_bounds_first == 0);
      p_direct_last : assert (!f_bounds_any || f_bounds_last == dec_span_last);
    end
    c_empty_bounds : cover (dec_ordinary_span && vl_q == 0);
    c_single_bounds : cover (dec_ordinary_span && vl_q == 1 && dec_eew_log2 == 3);
    c_full_bounds : cover (dec_ordinary_span && vl_q == VLEN && dec_eew_log2 == 0);
  end
`endif

`ifdef VEC_HEAD_MMU_PREPARE_PROOF
  // One architectural head with nondeterministic older-store completion,
  // cancellation and walker latency. Walk responses are bound to independent
  // request ownership and survive ordinary flush; invalidation discards them.
  logic f_past_valid = 1'b0;
  (* anyconst *) logic f_translated, f_fault, f_uncached, f_older_store;
`ifdef VEC_HEAD_MMU_ADMISSION_PROOF
  (* anyconst *) logic f_decode_store;
`endif
  (* anyseq *) logic f_older_done, f_scalar_done, f_reply;
  logic f_older_done_q, f_scalar_done_q, f_pending_q;
  logic [riscv_pkg::Sv39VpnBits-1:0] f_vpn_q;
  logic f_cdb_q, f_cdb_d1_q, f_retired_q;
  logic f_cancelled_walk_q, f_drained_cancel_q;
  wire f_head_live = !f_cdb_q;
  always_comb begin
    assume (i_prepare_enable && i_vrf_read_grant);
    assume (i_head_tag == 3 && !i_rob_empty && i_head_safe);
`ifdef VEC_HEAD_MMU_ADMISSION_PROOF
    assume (i_head_is_vmem == f_head_live &&
            i_head_insn == (f_decode_store ? 32'h02056427 : 32'h02056407));
`elsif VEC_HEAD_MMU_STRIDE_PREPARE_PROOF
    // vlse32.v v8,(x10),x11. x11 holds 8 below.
    assume (i_head_is_vmem == f_head_live && i_head_insn == 32'h0ab56407);
`else
    assume (i_head_is_vmem == f_head_live && i_head_insn == 32'h02056407);
`endif
    assume (i_head_vmt_idx == 1 && i_vl == 4 && i_vtype == 9'h10 && i_vstart == 0);
`ifdef VEC_HEAD_MMU_STRIDE_PREPARE_PROOF
    assume (i_rf_read_data == ((o_rf_read_addr == 5'd11) ? 64'd8 :
            f_translated ? 64'h400100 : 64'h80000100));
`else
    assume (i_rf_read_data == (f_translated ? 64'h400100 : 64'h80000100));
`endif
    assume (i_translate == f_translated && !i_eff_priv_u && !i_sum && !i_mxr &&
            i_pm_mode == riscv_pkg::EnvcfgPmmOff);
    assume (i_vec_idle == f_older_done_q);
    assume (i_older_vec_store_busy == (f_older_store && !f_older_done_q));
    assume (i_sq_committed_empty == f_scalar_done_q);
    assume (!i_vmu_done && !i_vmu_fatal && !i_fatal_stop);
    assume (!i_unc_port_ready && !i_unc_resp_valid && !i_unc_resp_error);
    assume (i_walk_resp_valid == (f_pending_q && f_reply && !i_tlb_invalidate));
    assume (i_walk_resp.vpn == f_vpn_q && i_walk_resp.ppn == 44'h80000 &&
            i_walk_resp.level == 0 && i_walk_resp.perm_r && i_walk_resp.perm_w &&
            i_walk_resp.perm_d && !i_walk_resp.perm_u &&
            i_walk_resp.pbmt == (f_uncached ? riscv_pkg::PbmtNc : riscv_pkg::PbmtPma) &&
            i_walk_resp.fault_kind == (f_fault ? riscv_pkg::DFAULT_PAGE : riscv_pkg::DFAULT_NONE));
    assume (i_commit_valid == (f_cdb_d1_q && !f_retired_q && !f_fault && !f_uncached));
    assume (i_commit_tag == 3 && !i_commit_exception);
    // Ordinary flush may discard only work that has not completed on CDB.
    if (f_cdb_q) assume (!i_flush_all);
  end
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    assume (i_rst == !f_past_valid);
    if (i_rst) begin
      f_older_done_q <= 1'b0;
      f_scalar_done_q <= 1'b0;
      f_pending_q <= 1'b0;
      f_cdb_q <= 1'b0;
      f_cdb_d1_q <= 1'b0;
      f_retired_q <= 1'b0;
      f_cancelled_walk_q <= 1'b0;
      f_drained_cancel_q <= 1'b0;
    end else begin
      f_older_done_q  <= f_older_done_q || f_older_done;
      f_scalar_done_q <= f_scalar_done_q || f_scalar_done;
      if (i_tlb_invalidate || i_walk_resp_valid) f_pending_q <= 1'b0;
      if (walk_accept) begin
        f_pending_q <= 1'b1;
        f_vpn_q <= o_walk_vpn;
      end
      if (o_cdb_done) f_cdb_q <= 1'b1;
      f_cdb_d1_q <= f_cdb_q;
      if (i_commit_valid) f_retired_q <= 1'b1;
      if (prepare_cancel && f_pending_q) f_cancelled_walk_q <= 1'b1;
      if (f_cancelled_walk_q && i_walk_resp_valid) f_drained_cancel_q <= 1'b1;

      p_prepare_quiet :
      assert (!preparing_q || !(o_vmt_range_valid || o_desc_valid ||
          o_cdb_done || o_vmem_head_shield || o_vmem_head_fault ||
          o_vrf_write_en || o_unc_req_valid));
      p_prepare_no_vrf_read : assert (!preparing_q || !o_vrf_read_en);
      p_prepared_fault_private : assert (state_q != HM_PREPARED || !fault_pending_q);
      p_walk_reference_owner : assert (walk_owner_pending_q == f_pending_q);
      if (walk_accept) begin
        p_walk_no_overwrite : assert (!f_pending_q);
        p_walk_after_stores : assert (f_scalar_done_q && (!f_older_store || f_older_done_q));
      end
      p_response_owned :
      assert (!walk_resp_match || (f_pending_q && walk_owner_usable_q &&
          walk_epoch_q == prepare_epoch_q && i_walk_resp.vpn == f_vpn_q));
      p_cdb_head : assert (!o_vhead_complete.valid || (head_matches_q && !preparing_q));
      p_descriptor_head : assert (!o_desc_valid || (head_matches_q && !preparing_q));
      if (f_past_valid && !$past(i_rst)) begin
        if ($past(prepare_cancel && !flush_q && !fatal_q)) begin
          p_cancel_state : assert (state_q == HM_IDLE && !preparing_q);
          p_cancel_epoch : assert (prepare_epoch_q == $past(prepare_epoch_q));
        end
        if ($past(walk_owner_pending_q)) begin
          p_no_inflight_epoch_reuse : assert (prepare_epoch_q == $past(prepare_epoch_q));
        end
        if ($past(state_q == HM_IDLE && walk_owner_pending_q && !flush_q && !fatal_q)) begin
          p_pending_blocks_admission : assert (state_q == HM_IDLE);
        end
        if ($past(
                (state_q == HM_WALK_WAIT_P0 || state_q == HM_WALK_WAIT_P1) &&
                  !cancel_outputs && !prepare_cancel && !i_tlb_invalidate && !walk_reissue_q
            )) begin
          if ($past(
                  i_walk_resp_valid && walk_owner_pending_q && walk_owner_usable_q &&
                    i_walk_resp.vpn == walk_owner_vpn_q && walk_epoch_q == prepare_epoch_q
              )) begin
            p_fresh_reply_consumed : assert (state_q != $past(state_q));
          end else begin
            p_no_stale_reply : assert (state_q == $past(state_q));
          end
        end
        if ($rose(shield_q)) begin
          // A fault-free cached span may arm on admission; a translated
          // fault or uncached fallback arms only after the older backend
          // drains. Without translation the span is cached and faultless.
          p_execution_after_drain :
          assert ($past(
              i_vec_idle
          ) || ($past(
              i_span_admit
          ) && (!f_translated || (!f_fault && !f_uncached))));
        end
      end
      c_bare_overlap : cover (!f_translated && state_q == HM_PREPARED && !i_vec_idle);
      c_walk_overlap : cover (f_translated && state_q == HM_PREPARED && !i_vec_idle);
      c_prepared_fault :
      cover (f_fault && state_q == HM_PREPARED && prepared_resume_q == HM_FAULT_ARM);
      c_fault_after_drain : cover (f_fault && o_cdb_done && f_older_done_q);
      c_store_drain : cover (f_older_store && walk_accept && f_older_done_q);
      c_cancelled_reply_drained : cover (f_drained_cancel_q && walk_accept);
      c_retire : cover (o_desc_valid && i_commit_valid);
      c_admitted_arm : cover (f_past_valid && $rose(shield_q) && !$past(i_vec_idle));
      c_uncached_fallback : cover (f_uncached && state_q == HM_RUN_ADDR && !preparing_q);
`ifdef VEC_HEAD_MMU_CANCEL_WITNESS
      c_witness_invalidate_reply : cover (f_pending_q && i_tlb_invalidate && i_walk_resp_valid);
      c_witness_late_reply :
      cover (f_past_valid && $past(
          !i_rst && prepare_cancel && f_pending_q && !i_walk_resp_valid && !i_tlb_invalidate
      ) && f_pending_q && i_walk_resp_valid);
      // HM_RUN_UNC_PRE samples the grant one cycle before the request pulse.
      c_witness_uncached_request :
      cover (f_translated && f_uncached && !f_fault && o_unc_req_valid && $past(
          !i_rst && state_q == HM_RUN_UNC_PRE && i_unc_port_ready
      ));
`endif
    end
  end
`endif

`ifdef VEC_HEAD_MMU_DECODE_CACHE_PROOF
  // Independent ordinary-form reference for both retained entries. Inputs
  // remain arbitrary, including configuration changes, tag reuse and flushes.
  // The retained descriptors are proved here, never supplied as assumptions.
  function automatic logic [4:0] f_decode_reference(input logic [31:0] insn,
                                                    input logic [8:0] vtype);
    logic [1:0] eew;
    logic signed [4:0] emul;
    logic [4:0] alignment;
    logic legal;
    eew = (insn[14:12] == 0) ? 2'd0 : (insn[14:12] == 5) ? 2'd1 : (insn[14:12] == 6) ? 2'd2 : 2'd3;
    emul = 5'($signed(vtype[2:0])) + $signed({3'd0, eew}) - $signed({3'd0, vtype[4:3]});
    alignment = (emul > 0) ? (5'd1 << emul) - 5'd1 : 5'd0;
    legal = !riscv_pkg::vector_tile_ok(insn, ZvvmEnabled[0]) && insn[25] && insn[27:26] == 0 &&
        insn[31:29] == 0 && insn[24:20] == 0 && !vtype[8] && !vtype[5] && vtype[2:0] != 4 &&
        emul >= -3 && emul <= 3 && (insn[11:7] & alignment) == 0;
    f_decode_reference = {legal, eew, (emul > 0) ? emul[1:0] : 2'd0};
  endfunction
  logic f_decode_past = 1'b0;
  logic f_fast_span_q;
  always_ff @(posedge i_clk) begin
    f_decode_past <= 1'b1;
    assume (i_rst == !f_decode_past);
    f_fast_span_q <= !i_rst && state_q == HM_DECODE && capture_span && vl_q != 0 &&
        head_matches_q && !i_int_take_armed && !cancel_outputs && !prepare_cancel;
    if (f_decode_past) begin
      // A parked head resumes a terminal decision. It cannot replay IDLE
      // or an operand read with a different saved instruction.
      p_prepared_resume_terminal :
      assert (state_q != HM_PREPARED || prepared_resume_q == HM_COMMIT_ARM ||
          prepared_resume_q == HM_PARTIAL_ARM || prepared_resume_q == HM_FAULT_ARM ||
          prepared_resume_q == HM_RUN_SEEK);
      p_scalar_base_address :
      assert (!((state_q == HM_WAIT) || (state_q == HM_DECODE)) || o_rf_read_addr == dec_rs1);
      p_scalar_stride_address :
      assert (!((state_q == HM_STRIDE_RD) || (state_q == HM_STRIDE_CAP)) ||
          o_rf_read_addr == dec_umop);
      p_operand_tile_key :
      assert (!(state_q == HM_WAIT || state_q == HM_DECODE) ||
          dec_tile == riscv_pkg::vector_tile_ok(
          insn_q, ZvvmEnabled[0]
      ));
      p_operand_width_key :
      assert (!(state_q == HM_WAIT || state_q == HM_DECODE) || (span_eew_q == memory_width_log2(
          insn_q[14:12]
      ) && span_step == ((STRIDE_SPAN && insn_q[27:26] == 2'b10) ? 2'd3 : span_eew_q)));
      p_captured_width :
      assert (!(state_q == HM_DECODE && dec_ordinary_span) || span_eew_q == dec_eew_log2);
      p_ordinary_legality : assert (dec_legal_span == (dec_ordinary_span && !dec_illegal));
      c_new_span_capture :
      cover (state_q == HM_DECODE && !use_cached_decode && capture_span &&
          vl_q != 0 && head_matches_q && !cancel_outputs && !prepare_cancel);
      p_load_decode :
      assert (!decode_valid_q[0] || f_decode_reference(
          decode_insn_q[0], decode_vtype_q[0]
      ) == {1'b1, decode_desc_q[0]});
      p_store_decode :
      assert (!decode_valid_q[1] || f_decode_reference(
          decode_insn_q[1], decode_vtype_q[1]
      ) == {1'b1, decode_desc_q[1]});
      p_hit_decode :
      assert (!use_cached_decode || (!dec_illegal &&
          cached_desc == {dec_eew_log2, dec_emul_regs_log2}));
      if (f_fast_span_q) begin
        p_cached_first :
        assert (va_first_q == riscv_pkg::pm_tval(span_va_first, pm_mode_q, translate_q));
        p_cached_last :
        assert (va_last_end_q == riscv_pkg::pm_tval(span_va_last_end, pm_mode_q, translate_q));
        p_cached_run_base : assert (run_addr_q == span_va_first);
        p_cached_page_split :
        assert (cand_p1_q == first_p0_elem_q + 16'(bytes_rem_p0 >> eew_log2_q));
      end
      c_load_decode : cover (state_q == HM_DECODE && use_cached_decode && !dec_is_store);
      c_store_decode : cover (state_q == HM_DECODE && use_cached_decode && dec_is_store);
      c_changed_operands :
      cover (state_q == HM_DECODE && use_cached_decode &&
          insn_q[19:15] != decode_insn_q[insn_q[5]][19:15] &&
          insn_q[11:7] != decode_insn_q[insn_q[5]][11:7]);
      c_misaligned_operand :
      cover (state_q == HM_DECODE && !use_cached_decode &&
          decode_valid_q[insn_q[5]] && dec_ordinary_span && dec_illegal &&
          vtype_q == decode_vtype_q[insn_q[5]] &&
          (insn_q ^ decode_insn_q[insn_q[5]]) == 32'h0000_0080);
    end
  end
`endif

`ifdef VEC_HEAD_MMU_ADMISSION_PROOF
  // Track a ready ordinary Bare span from its first operand read. All readiness
  // inputs are observed. A cancelled or stalled interval creates no deadline.
  logic [5:0] f_ready_span_q;
  logic f_span_ready;
  assign f_span_ready = !f_translated && !f_fault && !f_uncached &&
      (!preparing_q || (i_sq_committed_empty && (i_vec_idle || i_span_admit))) &&
      i_grant && !i_flush_en && !i_vcfg_commit_valid && !i_vl_trim_pending &&
      !i_csr_wb_pending && !i_tlb_invalidate && !i_int_take_armed &&
      !cancel_outputs && !prepare_cancel;
  always_ff @(posedge i_clk) begin
    if (i_rst || !f_span_ready) f_ready_span_q <= '0;
    else f_ready_span_q <= {f_ready_span_q[4:0], read_regs_now && (cached_decode_q || preparing_q)};
    if (!i_rst && f_span_ready && f_ready_span_q[5]) begin
      p_checked_retire_progress : assert (o_desc_valid && i_commit_valid);
      c_checked_retire_overlap : cover (cached_decode_q && !i_vec_idle && o_desc_valid);
      c_cold_retire_overlap : cover (!cached_decode_q && !i_vec_idle && o_desc_valid);
    end
  end

  logic f_cached_read_q, f_cached_decode_q, f_cached_cancel_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_cached_read_q   <= 1'b0;
      f_cached_decode_q <= 1'b0;
      f_cached_cancel_q <= 1'b0;
    end else begin
      f_cached_read_q <= read_regs_now && cached_decode_q && !cancel_outputs && !prepare_cancel;
      f_cached_decode_q <= state_q == HM_DECODE && use_cached_decode &&
          !cancel_outputs && !prepare_cancel && head_matches_q && !i_int_take_armed;
      if (cached_decode_q && prepare_cancel) f_cached_cancel_q <= 1'b1;
      p_cached_decode :
      assert (!use_cached_decode || (!dec_illegal &&
          cached_desc == {dec_eew_log2, dec_emul_regs_log2}));
      p_cached_read_head :
      assert (!(read_regs_now && cached_decode_q) ||
          (head_matches_q && preparing_q && !walk_owner_pending_q));
      p_cached_read_progress : assert (!f_cached_read_q || state_q == HM_DECODE);
      p_cached_decode_progress : assert (!f_cached_decode_q || state_q == HM_SPAN2);
      if (f_past_valid && !$past(
              i_rst
          ) && $past(
              state_q == HM_IDLE && cached_head && !cancel_outputs &&
              !walk_owner_pending_q && !i_csr_wb_pending && !i_int_take_armed &&
              !i_vcfg_commit_valid && !i_vl_trim_pending && !i_tlb_invalidate &&
              !i_flush_en && !prepare_cancel && head_vmem_q
          )) begin
        p_cached_admission : assert (state_q == HM_WAIT && wait_q && cached_decode_q);
        p_cached_epoch : assert (prepare_epoch_q == $past(prepare_epoch_q) + 2'd1);
      end
      if (f_past_valid && !$past(
              i_rst
          ) && $past(
              state_q == HM_SPAN2
          ) && state_q == HM_COMMIT_SETTLE) begin
        p_direct_arm_range : assert (seg0_q == full_seg0_d && seg1_q == full_seg1_d);
        p_direct_arm_credit :
        assert (o_desc_reserved && shield_q && !preparing_q && $past(
            i_sq_committed_empty && (i_vec_idle || i_span_admit)
        ));
      end
      p_checked_completion_shield :
      assert (!(checked_span_q && o_cdb_done) || (shield_q && $past(shield_q)));
      c_direct_arm :
      cover (f_past_valid && $past(
          state_q == HM_SPAN2 && !i_vec_idle
      ) && state_q == HM_COMMIT_SETTLE && o_vmt_range_valid);
      c_cached_load_overlap : cover (f_cached_decode_q && !i_vec_idle && !f_decode_store);
      c_cached_store_overlap : cover (f_cached_decode_q && !i_vec_idle && f_decode_store);
      c_cached_cancel_retry : cover (f_cached_cancel_q && f_cached_decode_q);
      c_cached_admitted : cover (cached_decode_q && o_cdb_done && !i_vec_idle);
    end
  end
`endif

`ifdef VEC_SECTOR_PROOF
  `include "vec_sector_head.svh"
`endif

`ifdef VEC_HEAD_MMU_RVY_PROOF
  `include "vec_head_rvy.svh"
`endif

endmodule : vec_head_mmu

// Four normalized 4 KiB translations in one context. Page 0 and page 1
// each keep a snapshot from before the fill edge. In particular a page-0
// fill can evict the entry just selected for page 1 of a split access.
module vec_page_reuse #(
    parameter int unsigned VpnBits = riscv_pkg::Sv39VpnBits,
    parameter int unsigned PpnBits = riscv_pkg::VmtPpnBits
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_clear,
    input logic i_fill_valid,
    input logic [VpnBits-1:0] i_fill_vpn,
    input logic [PpnBits-1:0] i_fill_ppn,
    input logic [1:0] i_fill_permission,
    input logic [1:0] i_lookup,
    input logic [1:0] i_hold,
    input logic [VpnBits-1:0] i_lookup_vpn0,
    input logic [VpnBits-1:0] i_lookup_vpn1,
    input logic i_store,
    output logic [1:0] o_hit,
    output logic [PpnBits-1:0] o_ppn0,
    output logic [PpnBits-1:0] o_ppn1,
    // Observation ports for the head proofs.
    output logic [3:0] o_valid,
    output logic [1:0] o_victim,
    output logic [3:0][VpnBits-1:0] o_vpn,
    output logic [3:0][PpnBits-1:0] o_frame,
    output logic [3:0][1:0] o_permission
);
  // The payload travels as a unit. Bits 0 and 1 authorize load and store.
  localparam int unsigned DataBits = PpnBits + 2;
  logic [3:0] ent_valid_q;
  logic [3:0][VpnBits-1:0] ent_vpn_q;
  logic [3:0][DataBits-1:0] ent_data_q;
  logic [1:0] victim_q, res_hit_q;
  logic [1:0][DataBits-1:0] res_data_q, selected;
  logic [1:0][VpnBits-1:0] lookup_vpn;
  logic [1:0][3:0] match;

  assign lookup_vpn[0] = i_lookup_vpn0;
  assign lookup_vpn[1] = i_lookup_vpn1;
  for (genvar p = 0; p < 2; p++) begin : gen_page
    for (genvar s = 0; s < 4; s++) begin : gen_entry
      assign match[p][s] = ent_valid_q[s] && ent_vpn_q[s] == lookup_vpn[p];
    end
    always_comb begin
      selected[p] = '0;
      for (int s = 0; s < 4; s++) begin
        if (match[p][s]) selected[p] |= ent_data_q[s];
      end
    end
    assign o_hit[p] = res_hit_q[p] && (i_store ? res_data_q[p][1] : res_data_q[p][0]);
  end
  assign o_ppn0 = res_data_q[0][DataBits-1:2];
  assign o_ppn1 = res_data_q[1][DataBits-1:2];
  assign o_valid = ent_valid_q;
  assign o_victim = victim_q;
  assign o_vpn = ent_vpn_q;
  for (genvar s = 0; s < 4; s++) begin : gen_observe
    assign {o_frame[s], o_permission[s]} = ent_data_q[s];
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || i_clear) begin
      ent_valid_q <= '0;
      victim_q <= '0;
      res_hit_q <= '0;
    end else begin
      for (int p = 0; p < 2; p++) begin
        if (i_lookup[p]) res_hit_q[p] <= |match[p];
        else if (!i_hold[p]) res_hit_q[p] <= 1'b0;
      end
      if (i_fill_valid) begin
        // An access missing a right can walk again for the same page.
        for (int s = 0; s < 4; s++) begin
          if (victim_q == 2'(s)) ent_valid_q[s] <= 1'b1;
          else if (ent_vpn_q[s] == i_fill_vpn) ent_valid_q[s] <= 1'b0;
        end
        victim_q <= victim_q + 2'd1;
      end
    end
    // Invalid payloads are never read. Keep clear off the data enables.
    if (i_fill_valid) begin
      ent_vpn_q[victim_q]  <= i_fill_vpn;
      ent_data_q[victim_q] <= {i_fill_ppn, i_fill_permission};
    end
    for (int p = 0; p < 2; p++) begin
      if (i_lookup[p]) res_data_q[p] <= selected[p];
    end
  end

  // verilog_format: off
`ifdef VEC_PAGE_REUSE_PROOF
  // Arbitrary inputs after the first reset. Track an arbitrary full
  // translation, including both rights. No resident or held copy survives
  // any number of fills and lookups across a clear without a new fill.
  (* anyconst *) logic [VpnBits-1:0] f_vpn;
  (* anyconst *) logic [DataBits-1:0] f_data;
  logic f_past_valid = 1'b0;
  logic f_filled_q;
  logic [1:0][VpnBits-1:0] f_res_vpn_q;
  logic [1:0] f_lookup_hit;
  logic [1:0][DataBits-1:0] f_lookup_data;
  logic f_unique, f_entries, f_results, f_rights;
  // Check an arbitrary other slot independently of the fill target.
  (* anyconst *) logic [1:0] f_slot;
  wire [VpnBits-1:0] f_key = o_vpn[f_slot];
  wire [DataBits-1:0] f_value = ent_data_q[f_slot];
  wire f_survives = o_valid[f_slot] && f_key != i_fill_vpn;
  logic [1:0] f_newest;
  assign f_newest = victim_q - 2'd1;
  always_comb begin
    f_unique = 1'b1;
    f_entries = 1'b1;
    f_results = 1'b1;
    f_rights = 1'b1;
    f_lookup_hit = '0;
    f_lookup_data = '0;
    for (int s = 0; s < 4; s++) begin
      for (int t = s + 1; t < 4; t++)
        f_unique &= !o_valid[s] || !o_valid[t] || o_vpn[s] != o_vpn[t];
      f_entries &= !o_valid[s] || o_vpn[s] != f_vpn || ent_data_q[s] != f_data || f_filled_q;
      for (int p = 0; p < 2; p++) begin
        if (o_valid[s] && (o_vpn[s] == lookup_vpn[p])) begin
          f_lookup_hit[p] = 1'b1;
          f_lookup_data[p] = ent_data_q[s];
        end
      end
    end
    for (int p = 0; p < 2; p++) begin
      f_results &= !res_hit_q[p] || (f_res_vpn_q[p] != f_vpn) ||
                   (res_data_q[p] != f_data) || f_filled_q;
      f_rights &= o_hit[p] == (res_hit_q[p] && |(res_data_q[p][1:0] &
                                                (i_store ? 2'b10 : 2'b01)));
    end
  end
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (i_rst || i_clear) f_filled_q <= 1'b0;
    else if (i_fill_valid && i_fill_vpn == f_vpn &&
             {i_fill_ppn, i_fill_permission} == f_data) f_filled_q <= 1'b1;
    for (int p = 0; p < 2; p++) begin
      if (i_lookup[p]) f_res_vpn_q[p] <= lookup_vpn[p];
    end
    if (f_past_valid) begin
      p_unique : assert (f_unique);
      p_entry_provenance : assert (f_entries);
      p_hit_provenance : assert (f_results);
      p_authorized : assert (f_rights);
      p_output_copy :
      assert ((!o_hit[0] || o_ppn0 == res_data_q[0][DataBits-1:2]) &&
              (!o_hit[1] || o_ppn1 == res_data_q[1][DataBits-1:2]));
      if ($past(i_rst || i_clear)) begin
        p_kill_wins : assert ((o_valid == '0) && (res_hit_q == '0) && (o_victim == '0));
      end else if ($past(i_fill_valid)) begin
        p_fill_kept :
        assert (f_newest == $past(o_victim) && o_valid[f_newest] &&
                (o_vpn[f_newest] == $past(i_fill_vpn)) &&
                ent_data_q[f_newest] == $past({i_fill_ppn, i_fill_permission}) &&
                ((f_slot == f_newest) ||
                 ((o_valid[f_slot] == $past(f_survives)) &&
                  (!o_valid[f_slot] || (f_key == $past(f_key) && f_value == $past(f_value))))));
      end else begin
        p_no_fill :
        assert (o_victim == $past(o_victim) && o_valid == $past(o_valid) &&
                o_vpn == $past(o_vpn) && ent_data_q == $past(ent_data_q));
      end
      c_hit_after_fill : cover (o_hit[0] && f_filled_q && o_ppn0 == f_data[DataBits-1:2]);
      c_both_pages : cover (&o_valid && &o_hit && f_res_vpn_q[0] != f_res_vpn_q[1]);
      c_evicted_copy :
      cover (o_hit[1] && (&o_valid) && (f_res_vpn_q[1] != o_vpn[0]) &&
             (f_res_vpn_q[1] != o_vpn[1]) && (f_res_vpn_q[1] != o_vpn[2]) &&
             (f_res_vpn_q[1] != o_vpn[3]));
      c_dropped : cover ($past(res_hit_q[0] && i_clear && i_fill_valid) && !res_hit_q[0]);
    end
  end
  for (genvar p = 0; p < 2; p++) begin : gen_lookup_proof
    // Give $past a whole vector. The native formal reader can size a
    // parameter-indexed packed array element as a single bit here.
    wire [DataBits-1:0] lookup_data = f_lookup_data[p];
    wire [DataBits-1:0] held_data = res_data_q[p];
    wire [VpnBits-1:0] lookup_page = lookup_vpn[p];
    wire [VpnBits-1:0] held_page = f_res_vpn_q[p];
    always_ff @(posedge i_clk) begin
      if (f_past_valid && !$past(i_rst || i_clear)) begin
        if ($past(i_lookup[p])) begin
          assert (res_hit_q[p] == $past(f_lookup_hit[p]) &&
                  (!res_hit_q[p] || (held_data == $past(lookup_data) &&
                                    held_page == $past(lookup_page))));
        end else if ($past(i_hold[p])) begin
          assert (res_hit_q[p] == $past(res_hit_q[p]) && held_data == $past(held_data) &&
                  held_page == $past(held_page));
        end else begin
          assert (!res_hit_q[p]);
        end
      end
    end
  end
`endif
  // verilog_format: on
endmodule : vec_page_reuse
