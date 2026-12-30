/*
 *    Copyright (c) 2026 John Goodacre.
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

// RVY: vec_head_mmu's capability check, proved by induction from reset with
// every input free (all instructions, configurations, walks, responses,
// flushes, interrupts, preparation and reuse). Pointer masking is any mode on
// the hybrid build and off on the purecap one, as csr_file proves there
// (p_rvy_pmm_zero). f_mask_va is the ignore transformation: every address
// below is that of an element, a field or a byte computed from the base
// register and then transformed on its own. f_span_q is the
// authority as the specification names it, decoded here from the read port
// (NULL for x0) or, in Integer Pointer Mode, from ddc.
//
// p_out_*: nothing leaves the unit unless the authority allows it. A page
//   walk and a VMT range need the check of the bytes they were formed from. A
//   descriptor's every active element (f_k is any), a run element's field, a
//   sector group's every element and an uncached beat are each recomputed
//   from the base register, the element and the field, and checked alone.
// p_out_*_page: the pages of an access are those of the addresses checked,
//   and without translation the physical addresses are those addresses.
// p_reuse_*: page 0's check goes on, by a reuse table hit or otherwise, only
//   for an element that passed, and either page takes a hit only for bytes
//   this instruction's authority allows. The table starts the induction with
//   any entries, so also with those an earlier instruction filled under
//   another authority.
// p_fault_*: a CHERI fault names an active element with a refused byte range
//   at xtval, its fields ahead of xtval are allowed, and its cause is the
//   access's. A refused element reports nothing else. A segment refused only
//   because it runs past the end of the masked address space raises the access
//   fault at its first byte, which is in no memory region.
// A tile counts its elements in the order it accesses them: vstart, the active
// mask and run_elem_q do, and a run element's descriptor names its place in the
// register group instead (tile_desc_elem). A prepared tile whose elements leave
// no gap is a span of the register group's elements; refused or not translated
// whole, it starts again from its first element (HM_TILE_RESTART).
// A strided load that STRIDE_SPAN takes as a span has its elements eight bytes
// apart (f_span_shift).
// The other properties are the invariants that make these inductive.

logic f_past_valid = 1'b0;
always_ff @(posedge i_clk) begin
  f_past_valid <= 1'b1;
  if (!f_past_valid) assume (i_rst);
end
`ifdef FROST_RVY_HYBRID
always_comb assume (i_pm_mode != 2'b01);  // csr_file p_pm_mode_not_reserved
`else
always_comb assume (i_pm_mode == riscv_pkg::EnvcfgPmmOff);
`endif

// The authority.
logic f_decode_q;
riscv_pkg::yval_t f_rs1_q;
riscv_pkg::yacc_t f_acc;
riscv_pkg::yspan_t f_span_q;
`ifdef FROST_RVY_HYBRID
// ddc's decode is yaccess_decode's (rvy_csr_caps): infinite bounds are base 0
// and a top of at least 2^XLEN.
always_comb
  assume (i_rvy_ddc_acc.infinite == ((i_rvy_ddc_acc.base == '0) && i_rvy_ddc_acc.top[XLEN]));
assign f_acc = i_rvy_int_mode ? i_rvy_ddc_acc : riscv_pkg::yaccess_decode(f_rs1_q);
`else
assign f_acc = riscv_pkg::yaccess_decode(f_rs1_q);
`endif
always_ff @(posedge i_clk) begin
  f_decode_q <= !i_rst && (state_q == HM_DECODE);
  if (state_q == HM_DECODE)
    f_rs1_q <= (insn_q[19:15] == 5'd0) ? '0 : riscv_pkg::yval_t'(i_rf_read_data);
  if (f_decode_q) f_span_q <= riscv_pkg::yspan_decode(f_acc, insn_q[5]);
end

// The ignore transformation of an effective address, written out.
function automatic logic [XLEN-1:0] f_mask_va(input logic [XLEN-1:0] ea);
  f_mask_va = ea;
  if (pm_mode_q == riscv_pkg::EnvcfgPmmPmlen7) f_mask_va[63:57] = {7{translate_q && ea[56]}};
  if (pm_mode_q == riscv_pkg::EnvcfgPmmPmlen16) f_mask_va[63:48] = {16{translate_q && ea[47]}};
endfunction

// The check of one element or field of 2**eew_log2_q bytes at an address.
wire [XLEN-1:0] f_mask = (XLEN'(1) << eew_log2_q) - XLEN'(1);
function automatic logic f_allows(input logic [XLEN-1:0] first, input logic [XLEN-1:0] last);
`ifdef FROST_RVY_HYBRID
  f_allows = riscv_pkg::yspan_pm_ok(f_span_q, first, last, translate_q, pm_mode_q);
`else
  f_allows = riscv_pkg::yspan_ok(f_span_q, first, last, translate_q);
`endif
endfunction

// States by what they hold. A state saved by HM_PREPARED counts as itself.
hm_state_e f_st;
logic f_attempt, f_setup, f_span_held, f_run_walk, f_run_held, f_run_seek, f_field, f_refused;
assign f_st = service_state;
always_comb begin
  // An attempt has decoded its instruction.
  f_attempt = !((f_st == HM_IDLE) || (f_st == HM_WAIT) || (f_st == HM_DECODE) ||
                (f_st == HM_FATAL));
  f_setup = (f_st == HM_STRIDE_RD) || (f_st == HM_STRIDE_CAP) || (f_st == HM_TILE_STEP) ||
      (f_st == HM_SPAN0);
  f_run_walk = (f_st == HM_WALK_REQ_P0) || (f_st == HM_WALK_WAIT_P0) ||
      (f_st == HM_WALK_EVAL_P0) || (f_st == HM_CHECK_P1) || (f_st == HM_WALK_REQ_P1) ||
      (f_st == HM_WALK_WAIT_P1) || (f_st == HM_WALK_EVAL_P1);
  // A span past HM_SPAN2.
  f_span_held = (f_st == HM_P1_SPAN0) || (f_st == HM_P1_SPAN1) || (f_st == HM_P1_SPAN1_ADD) ||
      (f_st == HM_P1_SPAN1_TVAL) || (f_st == HM_CHECK_P0) || f_run_walk ||
      (f_st == HM_PARTIAL_ARM) || (f_st == HM_PARTIAL_SETTLE) || (f_st == HM_PARTIAL_RUN) ||
      (f_st == HM_COMMIT_ARM) || (f_st == HM_COMMIT_SETTLE) || (f_st == HM_CDB_OK) ||
      (f_st == HM_WAIT_RETIRE);
  f_run_seek = (f_st == HM_RUN_SEEK) || (f_st == HM_RUN_IDX) || (f_st == HM_RUN_IDX_CAP) ||
      (f_st == HM_RUN_IDX_ADD) || (f_st == HM_RUN_ADDR);
  // A run element past its page-0 check.
  f_run_held = f_run_walk || (f_st == HM_RUN_ARM) || (f_st == HM_RUN_SETTLE) ||
      (f_st == HM_RUN_LAUNCH) || (f_st == HM_RUN_WAIT) || (f_st == HM_RUN_UNC_RD) ||
      (f_st == HM_RUN_UNC_PRE) || (f_st == HM_RUN_UNC_WAIT) || (f_st == HM_RUN_UNC_WB);
  f_field = (f_st == HM_RVY_FIELD_ADDR) || (f_st == HM_RVY_FIELD_CHECK) ||
      (f_st == HM_RVY_FIELD_NEXT);
  f_refused = (f_st == HM_FAULT_ARM) || (f_st == HM_FAULT_SETTLE) || (f_st == HM_CDB_FAULT) ||
      (f_st == HM_WAIT_TRAP);
end
wire f_cheri = (fault_cause_q == riscv_pkg::ExcCodeCheriLoadFault) ||
               (fault_cause_q == riscv_pkg::ExcCodeCheriStoreFault);
// The tile and strided forms by their encodings, the distance between a span's
// elements, and a span of a tile that is about to start again.
wire f_tile = riscv_pkg::vector_tile_ok(insn_q, ZvvmEnabled[0]);
wire f_strided = !f_tile && (insn_q[27:26] == 2'b10);
wire [1:0] f_span_shift = f_strided ? 2'd3 : eew_log2_q;
wire f_restart = (f_st == HM_TILE_RESTART) || (tile_span_ok && (f_st == HM_FAULT_ARM));
// A run element's place in the register group.
wire [15:0] f_run_place = f_tile ? 16'(tile_desc_elem) : run_elem_q;
// Bytes of a sector group's step, and the last byte of its last element.
wire [1:0] f_group_shift = sector_stride2 ? 2'd3 : eew_log2_q;
wire [15:0] f_group_end = 16'(va_first_q[4:0]) + f_mask[15:0] +
    16'((sector_last_q - run_elem_q) << f_group_shift);
// Any active element, and the first of the segment's bytes.
(* anyconst *) logic [ElemIdxW-1:0] f_k;
wire [15:0] f_k16 = 16'(f_k);
wire [XLEN-1:0] f_field_ea = run_addr_q + (XLEN'(field_q) << eew_log2_q);
wire [XLEN-1:0] f_elem_ea = rs1_q + (XLEN'(f_k) << f_span_shift);
wire [XLEN-1:0] f_group_ea = run_addr_q + (XLEN'(f_k16 - run_elem_q) << f_group_shift);
wire [XLEN-1:0] f_field_first = f_mask_va(f_field_ea);
wire [XLEN-1:0] f_field_last = f_mask_va(f_field_ea + f_mask);
wire [XLEN-1:0] f_elem_first = f_mask_va(f_elem_ea);
wire [XLEN-1:0] f_elem_last = f_mask_va(f_elem_ea + f_mask);
wire [XLEN-1:0] f_group_first = f_mask_va(f_group_ea);
wire [XLEN-1:0] f_group_last = f_mask_va(f_group_ea + f_mask);
// A run element's bytes, all fields of a segment, and any one field of it:
// any value, chosen before reset ends and held in a register.
(* anyseq *) logic [2:0] f_j_any;
logic [2:0] f_j;
always_ff @(posedge i_clk) if (!f_past_valid) f_j <= f_j_any;
wire [XLEN-1:0] f_j_ea = run_addr_q + (XLEN'(f_j) << eew_log2_q);
wire f_j_allowed = f_allows(f_mask_va(f_j_ea), f_mask_va(f_j_ea + f_mask));
wire [XLEN-1:0] f_run_first = f_mask_va(run_addr_q);
wire [XLEN-1:0] f_run_last = f_mask_va(run_addr_q + seg_last_q);
// The element runs past the end of the masked address space.
`ifdef FROST_RVY_HYBRID
wire f_run_wraps = !translate_q && pm_mode_q[1] && (f_run_last < f_run_first);
`else
wire f_run_wraps = 1'b0;
`endif

// Past the page checks of an access without translation.
logic f_bare_page0, f_bare_page1, f_past_page0;
assign f_past_page0 = (f_run_held && run_q) || (f_st == HM_CHECK_P1) ||
    (f_st == HM_PARTIAL_ARM) || (f_st == HM_PARTIAL_SETTLE) || (f_st == HM_PARTIAL_RUN) ||
    (f_st == HM_COMMIT_ARM) || (f_st == HM_COMMIT_SETTLE) || (f_st == HM_CDB_OK && !run_q) ||
    (f_st == HM_WAIT_RETIRE && !run_q);
assign f_bare_page0 = f_past_page0 && !translate_q && !zero_active_q;
assign f_bare_page1 = f_bare_page0 && has_p1_q && (f_st != HM_CHECK_P1) &&
    (f_st != HM_PARTIAL_ARM) && (f_st != HM_PARTIAL_SETTLE) && (f_st != HM_PARTIAL_RUN);

// The decode cache's widths, and the encoders' first stage: each group's
// highest active element and an active element for the lowest.
logic f_cache_ok, f_groups_ok;
always_comb begin
  f_cache_ok = (!decode_valid_q[0] ||
                (decode_desc_q[0][3:2] == memory_width_log2(decode_insn_q[0][14:12]))) &&
      (!decode_valid_q[1] || (decode_desc_q[1][3:2] == memory_width_log2(decode_insn_q[1][14:12])));
  f_groups_ok = 1'b1;
  for (int g = 0; g < NumGroups16; g++) begin
    logic [15:0] group;
    group = active_mask_q[16*g+:16];
    if ((grp_lo_any_q[g] != (|group)) || (grp_hi_any_q[g] != (|group)) ||
        (grp_hi_any_q[g] && ((group >> grp_hi_idx_q[g]) != 16'd1)) ||
        (grp_lo_any_q[g] && !group[grp_lo_idx_q[g]]))
      f_groups_ok = 1'b0;
  end
end

always_comb begin
  if (f_past_valid && !i_rst) begin
    // The registered authority.
    if (rvy_decode_q) begin
      p_inv_decode : assert (f_decode_q && !rvy_span_valid_q);
      if (f_attempt)
        p_inv_decode_rs1 :
        assert ((rvy_rs1_q == f_rs1_q) &&
                ((state_q == HM_STRIDE_RD) || (state_q == HM_SPAN0) || (state_q == HM_SPAN1_ADD) ||
                 (state_q == HM_RVY_SPAN) || (state_q == HM_COMMIT_ARM) ||
                 (state_q == HM_FAULT_ARM)));
    end
    if (f_attempt) p_inv_store : assert (is_store_q == insn_q[5]);
    if (f_attempt && rvy_span_valid_q)
      p_inv_span :
      assert ((rvy_span_q == f_span_q) &&
              (f_span_q.infinite == ((f_span_q.base == '0) && f_span_q.top[XLEN])));
    if (f_attempt && !rvy_span_valid_q && !rvy_decode_q) p_inv_decoded : assert (1'b0);
`ifdef FROST_RVY_HYBRID
    if (f_attempt) p_inv_pm : assert (pm_mode_q != 2'b01);
`else
    if (f_attempt) p_inv_pm : assert (pm_mode_q == riscv_pkg::EnvcfgPmmOff);
`endif
    // The verdict is that of the registered addresses.
    if (f_attempt && rvy_ok_q)
      p_inv_ok : assert (rvy_span_valid_q && f_allows(va_first_q, va_last_end_q));
    if (f_setup || (f_st == HM_SPAN1) || (f_st == HM_SPAN1_ADD) || (f_st == HM_RVY_SPAN) ||
        (f_st == HM_RUN_SPLIT) || f_field)
      p_inv_not_ok : assert (!rvy_ok_q);

    // Saved states, the forms, and the active elements.
    p_inv_resume :
    assert ((state_q != HM_PREPARED) || (prepared_resume_q == HM_COMMIT_ARM) ||
            (prepared_resume_q == HM_FAULT_ARM) || (prepared_resume_q == HM_PARTIAL_ARM) ||
            (prepared_resume_q == HM_RUN_SEEK));
    if (f_attempt) begin
      p_inv_width :
      assert ((eew_log2_q == ((f_tile || insn_q[26]) ? vtype_q[4:3] :
                              ((insn_q[27:26] == 2'b00) && (insn_q[24:20] == 5'b01011)) ? 2'd0 :
                              memory_width_log2(
          insn_q[14:12]
      ))) || (f_refused && !f_cheri && !run_q && !tile_span_ok));
      p_inv_segment : assert (seg_last_q == ((XLEN'(nf_q) + XLEN'(1)) << eew_log2_q) - XLEN'(1));
    end
    if ((state_q == HM_WAIT) || (state_q == HM_DECODE)) begin
      p_inv_span_eew : assert (span_eew_q == memory_width_log2(insn_q[14:12]));
      p_inv_span_step :
      assert (span_step == ((STRIDE_SPAN && (insn_q[27:26] == 2'b10)) ? 2'd3 : span_eew_q));
    end
    if (state_q == HM_DECODE)
      p_inv_span_offset :
      assert (span_offset == ((19'(dec_span_last) << span_step) | 19'(operand_byte_mask)));
    // The offset holds for the cycle that adds the last address, the one after
    // HM_DECODE. A strided form spends that cycle in HM_STRIDE_RD.
    if (f_st == HM_STRIDE_RD) p_inv_stride_read : assert (rvy_decode_q);
    if (rvy_decode_q && ((f_st == HM_RVY_SPAN) ||
                         (STRIDE_SPAN && f_strided && (f_st == HM_STRIDE_RD))))
      p_inv_last_offset :
      assert (span_offset == ((19'(last_active_elem_q) << f_span_shift) | 19'(f_mask)));
    p_inv_cache : assert (f_cache_ok);

    // The states of tiles and strided forms. A tile runs by element only once
    // it has started again.
    if ((f_st == HM_STRIDE_RD) || (f_st == HM_STRIDE_CAP))
      p_inv_operand_form : assert (f_tile || f_strided);
    if ((f_st == HM_TILE_STEP) || (f_st == HM_TILE_RESTART)) p_inv_tile_state : assert (f_tile);
    if (f_tile && (f_setup || (f_st == HM_SPAN1))) p_inv_tile_setup : assert (!run_q);

    // Tiles: the mode, a form without fields or index, and the span, which no
    // state that accesses one element holds.
    if ((state_q != HM_IDLE) && (state_q != HM_FATAL))
      p_inv_tile_decode : assert (dec_tile == f_tile);
    if (f_attempt) p_inv_tile : assert (tile_mode == f_tile);
    if (f_attempt && f_tile) p_inv_tile_form : assert ((nf_q == 3'd0) && !idx_q && !ff_q);
    if (f_attempt && tile_span_ok)
      p_inv_tile_span :
      assert (f_tile && (f_st != HM_STRIDE_RD) && (f_st != HM_STRIDE_CAP) &&
              (f_st != HM_TILE_STEP) &&
              (!run_q || (f_st == HM_RUN_SEEK) || (f_st == HM_TILE_RESTART)));

    // A strided load that may become a span: its bounds are those of elements
    // eight bytes apart, registered before its stride is known.
    if (STRIDE_SPAN && f_strided && f_setup) begin
      p_inv_stride_start :
      assert ((first_p0_elem_q == 16'd0) && (run_elem_q == 16'd0) && (run_addr_q == rs1_q) &&
              (zero_active_q == (vl_q == 16'd0)));
      p_inv_stride_first : assert (va_first_q == f_mask_va(rs1_q));
      if (f_st != HM_STRIDE_RD)
        p_inv_stride_last :
        assert (va_last_end_q == f_mask_va(rs1_q + (XLEN'(last_active_elem_q) << 3) + f_mask));
      if (vm_q && (vstart_q == 16'd0) && !zero_active_q)
        p_inv_stride_bounds :
        assert ((last_active_elem_q < 16'(VLEN)) &&
                active_mask_q[last_active_elem_q[ElemIdxW-1:0]] &&
                (((active_mask_q >> last_active_elem_q) >> 1) == '0));
    end
    if (f_attempt && stride_span)
      p_inv_stride_span :
      assert (f_strided && !is_store_q && vm_q && (vstart_q == 16'd0) && (nf_q == 3'd0) &&
              (eew_log2_q == 2'd2) && !zero_active_q && (f_st != HM_STRIDE_RD) &&
              (f_st != HM_STRIDE_CAP) && ((f_st == HM_SPAN0) || (stride_q == 64'd8)));
    if (f_attempt && f_strided && !run_q)
      p_inv_stride_taken : assert (stride_span && !f_setup && (f_st != HM_SPAN1));
    if ((f_st == HM_SPAN1_ADD) || (f_st == HM_RVY_SPAN) || (f_st == HM_SPAN2) || f_run_seek ||
        (f_st == HM_RUN_SPLIT) || (f_st == HM_CHECK_P0) || f_run_held || f_field ||
        f_restart || (f_span_held && !run_q))
      p_inv_bounds :
      assert (zero_active_q || ((last_active_elem_q < 16'(VLEN)) &&
                                active_mask_q[last_active_elem_q[ElemIdxW-1:0]] &&
                                (((active_mask_q >> last_active_elem_q) >> 1) == '0)));
    if ((f_st == HM_SPAN1_ADD) || (f_st == HM_RVY_SPAN) || (f_st == HM_SPAN2) || f_run_seek ||
        (f_st == HM_RUN_SPLIT) || f_run_held || f_field || f_restart ||
        (f_span_held && (f_st != HM_COMMIT_ARM) && (f_st != HM_COMMIT_SETTLE) &&
         (f_st != HM_CDB_OK) && (f_st != HM_WAIT_RETIRE)))
      p_inv_active : assert (!zero_active_q);
    if (f_st == HM_SPAN1) p_inv_groups : assert (f_groups_ok);

    // The first active element, where a span that becomes a run starts.
    if (!run_q && !zero_active_q && ((f_st == HM_SPAN1_ADD) || (f_st == HM_RVY_SPAN) ||
                                     (f_st == HM_SPAN2) || f_span_held))
      p_inv_span_start :
      assert ((run_elem_q == first_p0_elem_q) && (first_p0_elem_q <= last_active_elem_q));
    if ((f_st == HM_WALK_REQ_P0) || (f_st == HM_WALK_WAIT_P0) || (f_st == HM_WALK_EVAL_P0))
      p_inv_vpn0 : assert (walk_vpn_q == va_first_q[38:12]);
    if ((f_st == HM_WALK_REQ_P1) || (f_st == HM_WALK_WAIT_P1) || (f_st == HM_WALK_EVAL_P1))
      p_inv_vpn1 : assert (walk_vpn_q == va_last_end_q[38:12]);

    // A span's addresses are its first and last active elements'.
    if ((f_st == HM_RVY_SPAN) || (f_st == HM_SPAN2) ||
        (f_span_held && !run_q && !zero_active_q)) begin
      p_inv_span_first :
      assert (va_first_q == f_mask_va(rs1_q + (XLEN'(first_p0_elem_q) << f_span_shift)));
      if (!rvy_decode_q)
        p_inv_span_last :
        assert (va_last_end_q == f_mask_va(
            rs1_q + (XLEN'(last_active_elem_q) << f_span_shift) + f_mask
        ));
    end
    if (f_span_held && !run_q && !zero_active_q) p_inv_span_ok : assert (rvy_ok_q);

    // A run element's addresses are its own, or its segment's.
    if (f_run_seek || (f_st == HM_RUN_SPLIT) || (f_run_held && !f_run_walk) || f_field ||
        (f_st == HM_RUN_TRIM) || (f_st == HM_RUN_TRIM_SETTLE))
      p_inv_run : assert (run_q);
    if ((f_st == HM_SPAN1_ADD) || (f_st == HM_RVY_SPAN) || (f_st == HM_SPAN2) ||
        (f_st == HM_P1_SPAN0) || (f_st == HM_P1_SPAN1) || (f_st == HM_P1_SPAN1_ADD) ||
        (f_st == HM_P1_SPAN1_TVAL) || (f_st == HM_PARTIAL_ARM) || (f_st == HM_PARTIAL_SETTLE) ||
        (f_st == HM_PARTIAL_RUN) ||
        (((f_st == HM_COMMIT_ARM) || (f_st == HM_COMMIT_SETTLE)) && !zero_active_q))
      p_inv_span_only : assert (!run_q);
    if (((f_st == HM_RUN_SPLIT) || (f_st == HM_CHECK_P0) || f_run_held) && run_q)
      p_inv_no_partial : assert (!has_p0_only_elems_q);
    if (f_run_seek && (f_st != HM_RUN_SEEK) || (f_st == HM_RUN_SPLIT) ||
        ((f_st == HM_CHECK_P0 || f_run_held) && run_q) || f_field)
      p_inv_run_active :
      assert ((run_elem_q <= last_active_elem_q) && active_mask_q[run_elem_q[ElemIdxW-1:0]]);
    if (f_st == HM_RUN_SEEK) p_inv_run_seek : assert (run_elem_q <= last_active_elem_q);
    if ((f_st == HM_RUN_SPLIT) || ((f_st == HM_CHECK_P0 || f_run_held) && run_q)) begin
      p_inv_run_first : assert (va_first_q == f_run_first);
      p_inv_run_last : assert (va_last_end_q == f_run_last);
      p_inv_run_elem : assert ((first_p0_elem_q == run_elem_q) && (field_q <= nf_q));
      p_inv_run_field :
      assert (field_off_q == {1'b0, run_addr_q[11:0]} + (13'(field_q) << eew_log2_q));
      if ((f_st != HM_RUN_LAUNCH) && (f_st != HM_RUN_WAIT) && (f_st != HM_RUN_UNC_RD) &&
          (f_st != HM_RUN_UNC_PRE) && (f_st != HM_RUN_UNC_WAIT) && (f_st != HM_RUN_UNC_WB))
        p_inv_run_field0 : assert (field_q == 3'd0);
      if (sector_candidate_q) begin
        p_inv_group_form :
        assert (!f_tile && (nf_q == 3'd0) && !is_store_q && (sector_last_q >= run_elem_q) &&
                (sector_last_q <= last_active_elem_q) && (sector_last_q - run_elem_q <= 16'd31) &&
                (f_group_end <= 16'd31));
        if (f_st != HM_RUN_SPLIT) p_inv_group_last : assert (rvy_group_last_q == f_group_end[4:0]);
        if ((f_st != HM_RUN_SPLIT) && (f_st != HM_CHECK_P0))
          p_inv_group_ok : assert (f_allows(va_first_q, {va_first_q[XLEN-1:5], rvy_group_last_q}));
      end
      p_inv_run_group :
      assert (run_sector_q ? (sector_candidate_q && (run_last_q == sector_last_q) &&
                              (run_stride2_q == sector_stride2)) :
                             (run_last_q == run_elem_q));
      p_inv_group_cached :
      assert (!run_sector_q || (p0_cached_q && !has_p1_q &&
                                ((f_st == HM_RUN_SETTLE) || (f_st == HM_RUN_LAUNCH) ||
                                 (f_st == HM_RUN_WAIT))));
    end
    if ((f_st == HM_CHECK_P0) && run_q)
      p_inv_run_verdict : assert (rvy_ok_q == f_allows(va_first_q, va_last_end_q));
    if (f_run_held && run_q) p_inv_run_ok : assert (rvy_ok_q);
    if (unc_req_q) begin
      p_inv_unc : assert ((state_q == HM_RUN_UNC_WAIT) && run_q && !run_sector_q);
      p_inv_unc_beat :
      assert ((unc_is_store_q == is_store_q) && (unc_size_q == riscv_pkg::mem_size_e'(eew_log2_q))
              && (unc_addr_q[11:0] == f_field_first[11:0]));
    end

    // A CHERI cause leads only to its fault or trim.
    if (f_attempt && f_cheri)
      p_inv_cheri :
      assert (f_field || f_refused || (f_st == HM_RUN_TRIM) || (f_st == HM_RUN_TRIM_SETTLE) ||
              (f_st == HM_CDB_OK) || (f_st == HM_WAIT_RETIRE));
    // The field search: the fields ahead of the field pass, each alone and,
    // unless the segment runs past the end of the masked space, as one range;
    // the segment does not.
    if (f_field) begin
      p_inv_field :
      assert (run_q && (nf_q != 3'd0) && (field_q <= nf_q) && (va_first_q == f_field_first) &&
              f_cheri && (fault_cause_q == cheri_fault_cause) && fault_vstart_en_q &&
              (fault_vstart_q == run_elem_q) && !ff_trim);
      p_inv_field_refused : assert (!f_allows(f_run_first, f_run_last));
      p_inv_field_ahead :
      assert ((field_q == 3'd0) || f_run_wraps || f_allows(
          f_run_first, f_mask_va(f_field_ea - XLEN'(1))
      ));
      p_inv_fields_ahead : assert ((f_j >= field_q) || f_j_allowed);
      if (f_st != HM_RVY_FIELD_ADDR) p_inv_field_last : assert (va_last_end_q == f_field_last);
      if (f_st == HM_RVY_FIELD_NEXT)
        p_inv_field_ok : assert (rvy_field_ok_q == f_allows(va_first_q, va_last_end_q));
      if ((f_st == HM_RVY_FIELD_NEXT) && (field_q == nf_q))
        p_fault_field_found : assert (!rvy_field_ok_q || f_run_wraps);
    end
    if (f_refused && f_cheri) begin
      p_fault_cause : assert (run_q && (fault_cause_q == cheri_fault_cause) && fault_vstart_en_q);
      p_fault_element :
      assert ((fault_vstart_q == run_elem_q) && active_mask_q[run_elem_q[ElemIdxW-1:0]] &&
              (run_elem_q <= last_active_elem_q));
      p_fault_tval : assert ((fault_tval_q == f_field_first) && (field_q <= nf_q));
      p_fault_refused : assert (!f_allows(f_field_first, f_field_last));
      p_fault_first :
      assert ((field_q == 3'd0) || f_run_wraps || f_allows(
          f_run_first, f_mask_va(f_field_ea - XLEN'(1))
      ));
      p_fault_fields_ahead : assert ((f_j >= field_q) || f_j_allowed);
    end
    if (f_attempt && trim_q)
      p_inv_trim :
      assert ((f_st == HM_RUN_TRIM) || (f_st == HM_RUN_TRIM_SETTLE) ||
                           (f_st == HM_CDB_OK) || (f_st == HM_WAIT_RETIRE));
    if ((f_st == HM_RUN_TRIM) || trim_q)
      p_fault_trim : assert (!f_attempt || (ff_q && run_q && (run_elem_q != 16'd0)));

    // What leaves the unit.
    if (o_walk_req_valid)
      p_out_walk :
      assert (f_allows(
          va_first_q, va_last_end_q
      ) && ((o_walk_vpn == va_first_q[38:12]) || (o_walk_vpn == va_last_end_q[38:12])));
    if (o_vmt_range_valid && !zero_active_q)
      p_out_range : assert (f_allows(va_first_q, va_last_end_q));
    if (o_desc_valid && !run_q) begin
      p_out_span : assert (f_allows(va_first_q, va_last_end_q) && !zero_active_q);
      p_out_span_layout :
      assert ((o_desc_eew_log2 == eew_log2_q) && (o_desc_stride2 == f_strided) &&
              (!f_strided || ((eew_log2_q == 2'd2) && (stride_q == 64'd8))));
      p_out_span_offset :
      assert (o_desc_page_offset == 12'(rs1_q + (XLEN'(o_desc_first_elem) << f_span_shift)));
      if (o_desc_active_mask[f_k] && (o_desc_first_elem <= f_k16) && (f_k16 <= o_desc_last_elem))
        p_out_span_element : assert (f_allows(f_elem_first, f_elem_last));
    end
    if (o_desc_valid && o_desc_run_element) begin
      p_out_element :
      assert (f_allows(
          f_field_first, f_field_last
      ) && (o_desc_page_offset == f_field_first[11:0]) && (o_desc_first_elem == f_run_place) &&
          (o_desc_last_elem == f_run_place) && active_mask_q[run_elem_q[ElemIdxW-1:0]]);
    end
    if (o_desc_valid && o_desc_run_sector) begin
      p_out_group :
      assert ((o_desc_first_elem == run_elem_q) && (o_desc_page_offset == run_addr_q[11:0]) &&
              !o_desc_is_store && (o_desc_stride2 == sector_stride2));
      if ((o_desc_first_elem <= f_k16) && (f_k16 <= o_desc_last_elem))
        p_out_group_element :
        assert (f_allows(
            f_group_first, f_group_last
        ) && (f_group_first[XLEN-1:5] == f_run_first[XLEN-1:5]));
    end
    if (o_unc_req_valid)
      p_out_uncached :
      assert (f_allows(
          f_field_first, f_field_last
      ) && (o_unc_req_addr[11:0] == f_field_first[11:0]) &&
          (o_unc_req_size == riscv_pkg::mem_size_e'(eew_log2_q)) &&
          (o_unc_req_write == is_store_q) && active_mask_q[run_elem_q[ElemIdxW-1:0]]);
    // The pages of an access are those of the addresses checked.
    if ((o_vmt_range_valid || o_desc_valid) && !run_q && !zero_active_q &&
        (first_p0_elem_q <= f_k16) && (f_k16 <= last_active_elem_q))
      p_out_span_page :
      assert (((f_elem_first[XLEN-1:12] == va_first_q[XLEN-1:12]) ||
               (f_elem_first[XLEN-1:12] == va_last_end_q[XLEN-1:12])) &&
              ((f_elem_last[XLEN-1:12] == va_first_q[XLEN-1:12]) ||
               (f_elem_last[XLEN-1:12] == va_last_end_q[XLEN-1:12])));
    if (o_desc_valid && run_q)
      p_out_run_page :
      assert (f_field_first[XLEN-1:12] == (field_off_q[12] ? va_last_end_q[XLEN-1:12] :
                                                             va_first_q[XLEN-1:12]));
    // Without translation the physical pages are the checked addresses'.
    if ((((f_st == HM_CHECK_P0) || f_run_held) && run_q) ||
        (f_span_held && !run_q && !zero_active_q))
      p_inv_split : assert (has_p1_q == (va_first_q[XLEN-1:12] != va_last_end_q[XLEN-1:12]));
    if ((f_st == HM_WALK_REQ_P0) || (f_st == HM_WALK_WAIT_P0) || (f_st == HM_WALK_EVAL_P0) ||
        (f_st == HM_WALK_REQ_P1) || (f_st == HM_WALK_WAIT_P1) || (f_st == HM_WALK_EVAL_P1))
      p_inv_walk : assert (translate_q);
    if (f_bare_page0)
      p_inv_bare_page0 :
      assert (riscv_pkg::pma_data_ok(
          va_first_q
      ) && (ppn0_q == va_first_q[12+:riscv_pkg::VmtPpnBits]));
    if (f_bare_page1)
      p_inv_bare_page1 :
      assert (riscv_pkg::pma_data_ok(
          {va_last_end_q[XLEN-1:12], 12'h000}
      ) && (ppn1_q == va_last_end_q[12+:riscv_pkg::VmtPpnBits]));
    if (unc_req_q && !translate_q) p_inv_unc_bare : assert (XLEN'(unc_addr_q) == f_field_first);
    if (o_desc_valid && run_q && !translate_q)
      p_out_bare_address : assert (XLEN'({o_desc_ppn0, o_desc_page_offset}) == f_field_first);
    if (o_unc_req_valid && !translate_q)
      p_out_bare_uncached : assert (XLEN'(o_unc_req_addr) == f_field_first);
    p_reuse_page1 : assert (!reuse_use[1] || rvy_ok_q);
    if (reuse_use != 2'b00) p_reuse_allowed : assert (f_allows(va_first_q, va_last_end_q));
  end
end

// A refused element goes to its fault, or trims, whatever its pages are.
always_ff @(posedge i_clk) begin
  if (f_past_valid && !i_rst && $past(!i_rst && (state_q == HM_CHECK_P0) && !rvy_ok_q))
    p_reuse_page0 :
    assert ((state_q != HM_CHECK_P1) && (state_q != HM_RUN_ARM) && (state_q != HM_COMMIT_ARM) &&
            (state_q != HM_WALK_REQ_P0));
  if (f_past_valid && !i_rst && $past(
          !i_rst && !fatal_q && !flush_q && (state_q == HM_CHECK_P0) && !rvy_ok_q &&
            !midrun_mismatch_hold && !prepare_cancel
      ))
    p_fault_ahead :
    assert (f_cheri && ((state_q == HM_RVY_FIELD_ADDR) || (state_q == HM_FAULT_ARM) ||
                        (state_q == HM_RUN_TRIM)));
  // A tile that starts again by element keeps no verdict of its span.
  if (f_past_valid && !i_rst && $past(
          !i_rst && !fatal_q && !flush_q && !prepare_cancel && (state_q == HM_TILE_RESTART)
      ))
    p_tile_restart_clears_rvy_ok : assert (!rvy_ok_q);
end

`ifdef FROST_RVY_HYBRID
// Every field of a refused segment is allowed: it runs past the end of the
// masked address space, and its fault is the access fault of its first byte,
// which no memory region holds.
wire f_none_refused = (state_q == HM_RVY_FIELD_NEXT) && rvy_field_ok_q && (field_q == nf_q);
always_ff @(posedge i_clk) begin
  if (f_past_valid && !i_rst && f_none_refused)
    p_fault_wrap_unmapped :
    assert (!riscv_pkg::pma_data_ok(f_run_first) && !riscv_pkg::pma_store_ok(f_run_first));
  if (f_past_valid && !i_rst && $past(
          !i_rst && !fatal_q && !flush_q && f_none_refused && !midrun_mismatch_hold &&
            !prepare_cancel
      ))
    p_fault_wrap :
    assert ((state_q == HM_FAULT_ARM) && (fault_cause_q == access_fault_cause) &&
            (fault_tval_q == f_run_first) && fault_vstart_en_q && (fault_vstart_q == run_elem_q));
end
`endif

// The cases the properties speak of, without the inputs that only delay or
// cancel an instruction. The reuse covers have translation on, the others off.
// The fault covers, the longest, take one form: a unit-stride load of 32-bit
// elements or segments from an idle vector unit.
`ifdef VEC_HEAD_MMU_RVY_COVER
always_comb begin
  assume (!f_past_valid || !i_rst);
  assume (!i_flush_all && !i_flush_en && !i_fatal_stop && !i_vmu_fatal && !i_int_take_armed);
  assume (!i_rob_empty && i_head_safe && i_head_is_vmem && !i_tlb_invalidate);
  assume (!i_csr_wb_pending && !i_vcfg_commit_valid && !i_vl_trim_pending);
  assume (i_sq_committed_empty && !i_older_vec_store_busy && i_vrf_read_grant && i_grant);
  assume (i_vl <= 16'd4);
`ifdef VEC_HEAD_MMU_RVY_REUSE_COVER
  assume (i_translate);
`else
  assume (!i_translate);
`endif
`ifdef VEC_HEAD_MMU_RVY_FAULT_COVER
  assume (i_vec_idle && !i_prepare_enable && !i_span_admit);
  assume (!i_head_insn[5] && ({i_head_insn[28:26], i_head_insn[24:20]} == 8'd0));
  assume ((i_vtype == 9'h010) && (i_vstart == 16'd0));
`endif
end
logic f_c_prepared_q, f_c_refused_q, f_c_launched_q, f_c_reuse_q, f_c_alone_q;
logic f_c_walked_q, f_c_known_q;
always_ff @(posedge i_clk) begin
  if (i_rst || !f_attempt) begin
    f_c_prepared_q <= 1'b0;
    f_c_refused_q <= 1'b0;
    f_c_launched_q <= 1'b0;
    f_c_reuse_q <= 1'b0;
    f_c_alone_q <= 1'b0;
    f_c_walked_q <= 1'b0;
    f_c_known_q <= 1'b0;
  end else begin
    if (state_q == HM_PREPARED) f_c_prepared_q <= 1'b1;
    if ((state_q == HM_SPAN2) && !rvy_ok_q) f_c_refused_q <= 1'b1;
    if (o_desc_valid) f_c_launched_q <= 1'b1;
    if (reuse_use[0] && rvy_ok_q) f_c_reuse_q <= 1'b1;
    if (o_walk_req_valid) f_c_walked_q <= 1'b1;
    if ((state_q == HM_CHECK_P0) && translate_q && reuse_hit[0] && !rvy_ok_q) f_c_known_q <= 1'b1;
    if ((state_q == HM_CHECK_P0) && rvy_ok_q && sector_candidate_q && !rvy_group_range_ok &&
        (sector_last_q != run_elem_q))
      f_c_alone_q <= 1'b1;
  end
  if (f_past_valid && !i_rst && !f_span_q.infinite) begin
`ifdef VEC_HEAD_MMU_RVY_TILE_COVER
    // A tile as one span, an element whose place in the register group is not
    // its number, and a refused span that starts again and faults.
    c_tile_span : cover (o_desc_valid && !run_q && f_tile);
    c_tile_place : cover (o_desc_valid && run_q && f_tile && (o_desc_first_elem != run_elem_q));
    c_tile_fault : cover (o_cdb_done && f_cheri && f_tile && f_c_refused_q);
    // A strided load as one span, and one refused as a span.
    c_stride_span : cover (o_desc_valid && !run_q && f_strided);
    c_stride_fault : cover (o_cdb_done && f_cheri && f_strided && f_c_refused_q);
`elsif VEC_HEAD_MMU_RVY_REUSE_COVER
    // A later element on a translation that an earlier one walked, a span on
    // one that an earlier instruction left, and a refused element whose page
    // is in the table.
    c_reuse : cover (o_desc_valid && run_q && f_c_reuse_q && f_c_walked_q);
    c_reuse_earlier : cover (o_desc_valid && !run_q && f_c_reuse_q && !f_c_walked_q);
    c_reuse_refused : cover (o_cdb_done && f_cheri && f_c_known_q);
`elsif VEC_HEAD_MMU_RVY_FAULT_COVER
    // A span whose second element or a later one is refused.
    c_span_fault : cover (o_cdb_done && f_cheri && f_c_refused_q && f_c_launched_q);
    c_segment_field : cover (o_cdb_done && f_cheri && (field_q == 3'd2));
`ifdef FROST_RVY_HYBRID
    // Under pointer masking: a span whose address had set masked bits, a
    // refused element, and segments that run past the end of the masked space
    // with a refused field and with none.
    c_masked_pointer :
    cover (o_vmt_range_valid && !run_q && !zero_active_q && (va_first_q != run_addr_q));
    c_masked_fault : cover (o_cdb_done && f_cheri && (f_run_first != run_addr_q));
    c_wrap_field : cover (o_cdb_done && f_cheri && f_run_wraps && (field_q == 3'd1));
    c_wrap_segment : cover (f_none_refused);
`endif
`else
    c_shortcut : cover (o_vmt_range_valid && !run_q && checked_span_q && is_store_q);
    c_masked_span : cover (o_vmt_range_valid && !run_q && !vm_q && !zero_active_q);
    c_prepared_span : cover (o_vmt_range_valid && f_c_prepared_q && !zero_active_q);
    c_partial : cover (o_desc_valid && (state_q == HM_PARTIAL_SETTLE));
    c_retired_span : cover (o_desc_valid && (state_q == HM_WAIT_RETIRE));
    c_group : cover (o_desc_valid && o_desc_run_sector && (run_last_q == run_elem_q + 16'd2));
    c_group_alone : cover (o_desc_valid && o_desc_run_element && f_c_alone_q);
    c_uncached : cover (o_unc_req_valid && o_unc_req_write);
    c_trim : cover (o_cdb_done && trim_q && f_cheri);
`endif
  end
end
`endif
