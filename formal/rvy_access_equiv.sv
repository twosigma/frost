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

// The authority check of a data access, against a plain transcription of the
// Sail's ext_data_get_addr (model/cheri/cheri_addr_checks.sail) with the
// specification's invalid-address rule (riscv-priv-integration.adoc, "Invalid
// Virtual Address Handling": under translation every byte of the access must
// be at a valid, Sv39-canonical, address unless the bounds are infinite; the
// Sail treats every address as valid). The bounds, integrity and permissions
// of the reference come from rvy_cap_reference, written independently of
// riscv_pkg.
//
// For every authority (address, metadata, tag), effective address and need:
//  * p_data_access: riscv_pkg::yaccess_ok for a 1-, 2-, 4-, 8- or 16-byte
//    access equals the reference with every byte in bounds (Sail Read(Data),
//    Write(Data), ReadWrite: canR, canW, inCapBounds);
//  * p_cbo_block: riscv_pkg::yaccess_block_ok of the 64-byte block containing
//    the address equals the reference at the block's base with width 64 and
//    W: with R and every byte in bounds for CBO.INVAL (Cache(Inval)), with R
//    and one byte (anyByteInCapBounds) for CBO.CLEAN and CBO.FLUSH
//    (Cache(CleanFlush)), and without R with every byte for CBO.ZERO
//    (Cache(Zero)). The caller picks R and the rule; the wrapper's choice is
//    tested by its bench (test_rvy_cbo_authority).
// No assumption other than the data access's length. The task access_data_bmc
// proves p_data_access alone and the task access_cbo_bmc p_cbo_block alone.
//
// The issue form, riscv_pkg::yaccess_rel_ok, at the authority's address plus
// a 12-bit signed offset (the effective address rel_eff):
//  * p_rel_data and p_rel_cbo (tasks rel_data_bmc, rel_cbo_bmc): it equals
//    the same reference for a data access and for a cache block;
//  * p_rel_old_data and p_rel_old_cbo (tasks rel_old_data_bmc,
//    rel_old_cbo_bmc): it equals yaccess_range_ok and yaccess_block_ok of
//    yaccess_decode for every authority value, its derived fields free
//    (drv_x), so with no register-value invariant.
//
// The registered-address form, riscv_pkg::yspan_ok of yspan_decode, for a
// range of 1 to 512 bytes (span_len) from eff to its last byte:
//  * p_span_range (task span_range_bmc): it equals the same reference for a
//    read (R) or a write (W) of the whole range;
//  * p_span_part (task span_part_bmc): a range it passes passes for every
//    part of it, for any decoded authority, so a span's one check stands for
//    each of its elements.
module rvy_access_equiv (
    input logic [                63:0] addr,
    input logic [                63:0] meta,
    input logic                        tag,
    input logic [                63:0] eff,
    input logic [                 4:0] len,
    input logic                        need_r,
    input logic                        need_w,
    input logic                        whole,
    input logic                        translation,
    input logic [                11:0] off,
    input logic [riscv_pkg::YDrvW-1:0] drv_x,
    input logic [                11:0] span_len,
    input logic [                11:0] part_first,
    input logic [                11:0] part_last
);
  // The reference: Sail ext_data_get_addr's condition, at address a with
  // width w, any_byte selecting anyByteInCapBounds alone.
  function automatic logic ref_canonical(input logic [63:0] va);
    ref_canonical = (va == {{25{va[38]}}, va[38:0]});
  endfunction
  function automatic logic ref_ok(input logic [63:0] cap_addr, input logic [63:0] cap_meta,
                                  input logic cap_tag, input logic [63:0] a, input logic [11:0] w,
                                  input logic r_needed, input logic w_needed, input logic any_byte,
                                  input logic va_checked);
    rvy_cap_reference::ref_bounds_t b;
    logic infinite, in_bounds, any_in_bounds, valid, perm_r, perm_w, sealed;
    logic [65:0] a_end, top_capped;
    b = rvy_cap_reference::ref_decode(cap_addr, cap_meta);
    // decodedBoundsInfinite; a malformed capability has no bounds.
    infinite = !b.mal && (b.base == '0) && (b.top >= {1'b1, 64'd0});
    a_end = {2'b00, a} + 66'(w);
    top_capped = (b.top > {1'b1, 64'd0}) ? {1'b0, 1'b1, 64'd0} : {1'b0, b.top};
    // inCapBounds and anyByteInCapBounds (cheri_cap_common.sail).
    in_bounds = !b.mal && (((a >= b.base) && (a_end <= top_capped)) || infinite);
    any_in_bounds = !b.mal && (((b.top > {1'b0, b.base}) && ({1'b0, a} < b.top) &&
                                (a_end > {2'b00, b.base})) || infinite);
    // Every byte at a valid address: the range does not wrap and its first
    // and last bytes are canonical (the range between is then canonical too).
    valid = (a_end <= {2'b01, 64'd0}) && ref_canonical(a) && ref_canonical(a + 64'(w) - 64'd1);
    // canR, canW: the R and W bits of the architectural permissions; AP bit i
    // is metadata bit 45 + i (C, W, R, ...). Sealed: CT, bit 27.
    perm_w = cap_meta[46];
    perm_r = cap_meta[47];
    sealed = cap_meta[27];
    ref_ok = cap_tag && !b.mal && !sealed && (!r_needed || perm_r) && (!w_needed || perm_w) &&
        (!va_checked || valid || infinite) && any_in_bounds && (any_byte || in_bounds);
  endfunction

  riscv_pkg::yval_t auth;
  riscv_pkg::yacc_t c;
  rvy_cap_reference::ref_bounds_t rb;
  logic bounds_infinite;
  logic [63:0] block;
  logic data_ok, data_ref, cbo_ok, cbo_ref;
  assign auth = riscv_pkg::ymake(addr, meta, tag);
  assign c = riscv_pkg::yaccess_decode(auth);
  assign rb = rvy_cap_reference::ref_decode(addr, meta);
  assign bounds_infinite = !rb.mal && (rb.base == '0) && rb.top[64];
  assign block = {eff[63:6], 6'd0};
  assign data_ok = riscv_pkg::yaccess_ok(
      auth, eff, riscv_pkg::YAccLenW'(len), need_r, need_w, translation
  );
  assign data_ref = ref_ok(addr, meta, tag, eff, 12'(len), need_r, need_w, 1'b0, translation);
  assign cbo_ok = riscv_pkg::yaccess_block_ok(c, eff, need_r, whole, translation);
  assign cbo_ref = ref_ok(addr, meta, tag, block, 12'd64, need_r, 1'b1, !whole, translation);

  logic len_legal;
  assign len_legal = (len == 5'd1) || (len == 5'd2) || (len == 5'd4) || (len == 5'd8) ||
      (len == 5'd16);

  // The issue form (yaccess_rel_ok).
  logic [63:0] rel_eff, rel_block;
  riscv_pkg::yval_t auth_free;
  riscv_pkg::yacc_t c_free;
  logic rel_data_ok, rel_data_ref, rel_cbo_ok, rel_cbo_ref, rel_free_data, rel_free_cbo;
  logic old_free_data, old_free_cbo;
  assign rel_eff = addr + {{52{off[11]}}, off};
  assign rel_block = {rel_eff[63:6], 6'd0};
  assign auth_free = {drv_x, tag, meta, addr};
  assign c_free = riscv_pkg::yaccess_decode(auth_free);
  assign rel_data_ok = riscv_pkg::yaccess_rel_ok(
      auth, off, len, need_r, need_w, 1'b0, whole, translation
  );
  assign rel_data_ref = ref_ok(
      addr, meta, tag, rel_eff, 12'(len), need_r, need_w, 1'b0, translation
  );
  assign rel_cbo_ok = riscv_pkg::yaccess_rel_ok(
      auth, off, len, need_r, need_w, 1'b1, whole, translation
  );
  assign rel_cbo_ref = ref_ok(
      addr, meta, tag, rel_block, 12'd64, need_r, 1'b1, !whole, translation
  );
  assign rel_free_data = riscv_pkg::yaccess_rel_ok(
      auth_free, off, len, need_r, need_w, 1'b0, whole, translation
  );
  assign rel_free_cbo = riscv_pkg::yaccess_rel_ok(
      auth_free, off, len, need_r, need_w, 1'b1, whole, translation
  );
  assign old_free_data = riscv_pkg::yaccess_range_ok(
      c_free, rel_eff, riscv_pkg::YAccLenW'(len), need_r, need_w, translation
  );
  assign old_free_cbo = riscv_pkg::yaccess_block_ok(c_free, rel_eff, need_r, whole, translation);

  // The registered-address form (yspan_ok).
  logic span_legal, span_pass, span_ref, part_pass;
  logic [63:0] span_last;
  riscv_pkg::yspan_t span;
  assign span_legal = (span_len != '0) && (span_len <= 12'd512);
  assign span_last = eff + 64'(span_len) - 64'd1;
  assign span = riscv_pkg::yspan_decode(c, need_w);
  assign span_pass = riscv_pkg::yspan_ok(span, eff, span_last, translation);
  assign span_ref = ref_ok(addr, meta, tag, eff, span_len, !need_w, need_w, 1'b0, translation);
  assign part_pass = riscv_pkg::yspan_ok(
      span, eff + 64'(part_first), eff + 64'(part_last), translation
  );

  always_comb begin
`ifdef RVY_ACCESS_SPAN_RANGE
    if (span_legal) begin
      p_span_range : assert (span_pass == span_ref);
    end
    c_span_ok : cover (span_legal && span_pass && !span.infinite && translation);
    c_span_last_byte :
    cover (span_legal && !span_pass && (span_len == 12'd256) && riscv_pkg::yspan_ok(
        span, eff, span_last - 64'd1, translation
    ));
    c_span_at_top : cover (span_legal && span_pass && !span.infinite && (span_last == '1));
`endif
`ifdef RVY_ACCESS_SPAN_PART
    if (span_legal && span_pass && (part_first <= part_last) && (part_last < span_len)) begin
      p_span_part : assert (part_pass);
    end
`endif
`ifndef RVY_ACCESS_CBO_ONLY
    if (len_legal) begin
      p_data_access : assert (data_ok == data_ref);
    end
`endif
`ifndef RVY_ACCESS_DATA_ONLY
    p_cbo_block : assert (cbo_ok == cbo_ref);
`endif
`ifdef RVY_ACCESS_REL_DATA
    if (len_legal) begin
      p_rel_data : assert (rel_data_ok == rel_data_ref);
    end
`endif
`ifdef RVY_ACCESS_REL_CBO
    p_rel_cbo : assert (rel_cbo_ok == rel_cbo_ref);
`endif
`ifdef RVY_ACCESS_REL_OLD_DATA
    if (len_legal) begin
      p_rel_old_data : assert (rel_free_data == old_free_data);
    end
`endif
`ifdef RVY_ACCESS_REL_OLD_CBO
    p_rel_old_cbo : assert (rel_free_cbo == old_free_cbo);
`endif

    c_data_ok : cover (len_legal && data_ok && !bounds_infinite && translation);
    c_data_refused_by_bounds :
    cover (len_legal && !data_ok && tag && !meta[27] && c.ok && c.r && c.w && !translation);
    // An access whose last byte is the last of the address space.
    c_data_at_top :
    cover (len_legal && data_ok && !bounds_infinite && translation &&
                           ({1'b0, eff} + 65'(len) == {1'b1, 64'd0}));
    c_cbo_one_byte_ok :
    cover (cbo_ok && !whole && !bounds_infinite && !riscv_pkg::yaccess_block_ok(
        c, eff, need_r, 1'b1, translation
    ));
    c_cbo_whole_ok : cover (cbo_ok && whole && !bounds_infinite);
    c_cbo_empty_bounds :
    cover (!cbo_ok && !whole && c.ok && c.r && c.w && (c.top == {1'b0, c.base})
                                && (c.base[63:6] == eff[63:6]));
    c_cbo_at_top :
    cover (cbo_ok && translation && !bounds_infinite && (block == 64'hFFFF_FFFF_FFFF_FFC0));
`ifdef RVY_ACCESS_REL_COVER
    // The issue form: an access whose offset carries its address out of the
    // window above or below, accepted; and one past 2^64, refused.
    c_rel_carry_up_ok :
    cover (len_legal && rel_data_ok && !bounds_infinite && !off[11] &&
           (rel_eff[63:12] != addr[63:12]) && (rel_eff[63:20] != addr[63:20]));
    c_rel_carry_down_ok :
    cover (len_legal && rel_data_ok && !bounds_infinite && off[11] &&
           (rel_eff[63:20] != addr[63:20]));
    c_rel_wrap_refused :
    cover (len_legal && !rel_data_ok && c.ok && c.r && c.w && !off[11] && (rel_eff < addr));
    c_rel_block_ok : cover (rel_cbo_ok && !bounds_infinite && (off != '0));
`endif
  end
endmodule : rvy_access_equiv
