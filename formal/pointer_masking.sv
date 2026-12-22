// Copyright (c) 2026 John Goodacre.
// SPDX-License-Identifier: Apache-2.0

// Ssnpm pointer masking: FROST transforms the base register at MEM_RS issue
// (riscv_pkg::pm_base_transform, a sign extension from bit XLEN-PMLEN-1) and
// adds the immediate after it. For every base, 12-bit immediate and offered
// PMLEN this proves that the result is what the Pointer Masking extension's
// ignore transformation of base + imm gives to every consumer:
//   - Sv39: the same canonical verdict as the transformed address, and the
//     same address whenever it is canonical.
//   - Bare: the same verdict as the zero-extended transformed address from
//     every PMA predicate the load and store paths use, and the same
//     address whenever the data map accepts it.
//   - xtval: riscv_pkg::pm_tval of the result is the transformed address.
// The assist receives pm_tval(sum_t). If its lower part is an accepted
// address, its upper sector address is also the exact ignore transformation
// of that constituent access. pmm_warl keeps unsupported writes unchanged.
//
// With Zyhybrid (FROST_RVY_HYBRID) the ddc check of an Integer Pointer Mode
// access (riscv_pkg::yaccess_range_pm_ok, yaccess_block_pm_ok) is given sum_t.
// For any decoded authority, access and translation state:
//   - it decides as yaccess_range_ok or yaccess_block_ok of the transformed
//     address, except that finite bounds refuse an access without translation
//     that runs past the end of the masked address space (2^57 or 2^48);
//   - an access it passes and the memory pipeline accepts (canonical, or in a
//     memory region) is made at the address that was checked, and each of its
//     bytes, transformed on its own, is that address plus the byte's number;
//   - the maps of capability-width accesses decide sum_t as the transformed
//     address;
//   - it agrees with a check of each byte, transformed on its own (the Pointer
//     Masking extension, misaligned accesses), but for one case: an access
//     past the end of the masked space under finite bounds that hold the whole
//     masked space, which it refuses and the bytes one by one pass. No memory
//     is there: the first byte of any access past the end is in no region, so
//     only the cause differs, a CHERI fault instead of an access fault;
//   - the vector head's yspan_pm_ok of the transformed first and last bytes
//     passes only a range whose every byte, transformed on its own, passes.
module pointer_masking (
    input logic [63:0] base,
    input logic [11:0] imm12,
    input logic        pmlen16,
    input logic [ 1:0] written,
    input logic [ 1:0] old
`ifdef FROST_RVY_HYBRID
    ,
    input riscv_pkg::yval_t authority,
    input logic [4:0] bytes,
    input logic need_r,
    input logic need_w,
    input logic whole,
    input logic virt,
    input logic off,
    input logic [11:0] range_last,
    input logic [11:0] range_byte
`endif
);
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  riscv_pkg::pm_mode_t mode;
  logic [XLEN-1:0] imm, base_t, sum_t, ea, ref_virt, ref_bare;

  assign mode = pmlen16 ? riscv_pkg::EnvcfgPmmPmlen16 : riscv_pkg::EnvcfgPmmPmlen7;
  assign imm = {{(XLEN - 12) {imm12[11]}}, imm12};
  assign base_t = riscv_pkg::pm_base_transform(base, mode);
  assign sum_t = base_t + imm;
  assign ea = base + imm;
  // The extension's ignore transformation, written out independently.
  assign ref_virt = pmlen16 ? {{16{ea[47]}}, ea[47:0]} : {{7{ea[56]}}, ea[56:0]};
  assign ref_bare = pmlen16 ? {16'b0, ea[47:0]} : {7'b0, ea[56:0]};

  logic offered;
  assign offered = pmlen16 ? riscv_pkg::SsnpmPmlen16 : riscv_pkg::SsnpmPmlen7;

  logic [XLEN-1:0] upper_ea, upper_virt, upper_bare;
  assign upper_ea = ma_pkg::upper_va(ea);
  assign upper_virt = pmlen16 ? {{16{upper_ea[47]}}, upper_ea[47:0]} :
      {{7{upper_ea[56]}}, upper_ea[56:0]};
  assign upper_bare = pmlen16 ? {16'b0, upper_ea[47:0]} : {7'b0, upper_ea[56:0]};

`ifdef FROST_RVY_HYBRID
  riscv_pkg::yacc_t acc;
  riscv_pkg::yspan_t span;
  riscv_pkg::pm_mode_t any_mode;
  logic [XLEN-1:0] issue, exact;
  logic [XLEN-1:0] range_first_va, range_last_va, range_byte_va;
  logic bytes_legal, runs_past, range_ok, block_ok, accepted, span_pass;
  assign acc = riscv_pkg::yaccess_decode(authority);
  assign span = riscv_pkg::yspan_decode(acc, need_w);
  assign any_mode = off ? riscv_pkg::EnvcfgPmmOff : mode;
  assign issue = riscv_pkg::pm_base_transform(base, any_mode) + imm;
  assign exact = off ? ea : virt ? ref_virt : ref_bare;
  assign bytes_legal = (bytes == 5'd1) || (bytes == 5'd2) || (bytes == 5'd4) || (bytes == 5'd8) ||
      (bytes == 5'd16);
  // The first byte past the end of the masked space without translation.
  assign runs_past = !off && !virt &&
      (({1'b0, exact} + 65'(bytes)) > (pmlen16 ? 65'h1_0000_0000_0000 : 65'h200_0000_0000_0000));
  assign range_ok = riscv_pkg::yaccess_range_pm_ok(
      acc, issue, riscv_pkg::YAccLenW'(bytes), need_r, need_w, virt, any_mode
  );
  assign block_ok = riscv_pkg::yaccess_block_pm_ok(acc, issue, need_r, whole, virt, any_mode);
  assign accepted = virt ? riscv_pkg::sv39_va_canonical(issue) : riscv_pkg::pma_data_ok(issue);
  // One byte of the access, and of a range of up to 4096 bytes, transformed.
  function automatic logic [XLEN-1:0] ignore(input logic [XLEN-1:0] a);
    ignore = off ? a : pmlen16 ? {{16{virt && a[47]}}, a[47:0]} : {{7{virt && a[56]}}, a[56:0]};
  endfunction
  assign range_first_va = ignore(ea);
  assign range_last_va = ignore(ea + XLEN'(range_last));
  assign range_byte_va = ignore(ea + XLEN'(range_byte));
  assign span_pass = riscv_pkg::yspan_pm_ok(span, range_first_va, range_last_va, virt, any_mode);

  // The check of one byte at an address after the transformation.
  function automatic logic byte_ok(input logic [XLEN-1:0] a);
    byte_ok = riscv_pkg::yaccess_range_ok(
        acc, a, riscv_pkg::YAccLenW'(1), need_r, need_w, virt
    );
  endfunction
  logic [XLEN-1:0] space_last;
  logic ends_ok, holds_space, carries, runs_past_64;
  assign runs_past_64 = ({1'b0, exact} + 65'(bytes)) > {1'b1, 64'd0};
  assign space_last = pmlen16 ? 64'h0000_FFFF_FFFF_FFFF : 64'h01FF_FFFF_FFFF_FFFF;
  // Every byte passes when these do: the first and the last of the access,
  // and, when it runs past the end of the masked space or past 2^64, the
  // bytes on both sides of that end.
  assign ends_ok = byte_ok(exact) && byte_ok(ignore(ea + XLEN'(bytes) - XLEN'(1))) &&
      (!runs_past || (byte_ok(space_last) && byte_ok('0))) &&
      (!runs_past_64 || (byte_ok('1) && byte_ok('0)));
  assign holds_space = (acc.base == '0) && (acc.top > {1'b0, space_last});
  // The offset carries into or borrows from the masked bits.
  assign carries = !off && (pmlen16 ? (base[63:48] != ea[63:48]) : (base[63:57] != ea[63:57]));

  always_comb begin
    if (bytes_legal && range_ok && (range_byte < 12'(bytes))) begin
      p_bytes_allowed : assert (byte_ok(range_byte_va));
    end
    if (bytes_legal && !range_ok && ends_ok) begin
      p_bytes_refused : assert (runs_past && holds_space && !acc.infinite);
    end
    if (bytes_legal && runs_past) begin
      p_runs_past_unmapped :
      assert (!riscv_pkg::pma_data_ok(exact) && !riscv_pkg::pma_store_ok(exact));
    end
    if (bytes_legal) begin
      p_ddc_range :
      assert (range_ok == (riscv_pkg::yaccess_range_ok(
          acc, exact, riscv_pkg::YAccLenW'(bytes), need_r, need_w, virt
      ) && (acc.infinite || !runs_past)));
    end
    p_ddc_block :
    assert (block_ok == riscv_pkg::yaccess_block_ok(acc, exact, need_r, whole, virt));
    if (accepted) begin
      p_ddc_address : assert (issue == exact);
      p_ddc_checked_address :
      assert (riscv_pkg::pm_check_addr(issue, virt, any_mode) == issue);
    end
    if (bytes_legal && accepted && range_ok && !acc.infinite && (range_byte < 12'(bytes))) begin
      p_ddc_bytes : assert (range_byte_va == issue + XLEN'(range_byte));
    end
    if (!virt) begin
      p_cap_bare :
      assert ((riscv_pkg::pma_cap_ok(issue, 1'b0) == riscv_pkg::pma_cap_ok(exact, 1'b0)) &&
              (riscv_pkg::pma_cap_ok(issue, 1'b1) == riscv_pkg::pma_cap_ok(exact, 1'b1)) &&
              (riscv_pkg::pma_cap_atomic_ok(issue) == riscv_pkg::pma_cap_atomic_ok(exact)));
    end
    if (span_pass && !span.infinite && (range_byte <= range_last)) begin
      p_span_bytes :
      assert (riscv_pkg::yspan_ok(
          span, range_byte_va, range_byte_va, virt
      ) && (range_byte_va == range_first_va + XLEN'(range_byte)));
    end
    // The cases at the end of the masked space.
    c_ddc_masked : cover (accepted && range_ok && !acc.infinite && (ea != exact) && !off);
    c_ddc_bare_exact :
    cover (!virt && !off && range_ok && !acc.infinite && (issue != exact) && bytes_legal);
    c_ddc_runs_past : cover (bytes_legal && runs_past && !range_ok && acc.ok && acc.r && acc.w &&
                             (exact >= acc.base) && ({1'b0, exact} + 65'(bytes) <= acc.top));
    // An allowed access whose offset carries across bit 56 or bit 47.
    c_carry_bare7 : cover (carries && !pmlen16 && !virt && accepted && range_ok && !acc.infinite);
    c_carry_bare16 : cover (carries && pmlen16 && !virt && accepted && range_ok && !acc.infinite);
    c_carry_virt7 : cover (carries && !pmlen16 && virt && accepted && range_ok && !acc.infinite);
    c_carry_virt16 : cover (carries && pmlen16 && virt && accepted && range_ok && !acc.infinite);
    // Invalid before the transformation and valid after it, and the reverse
    // of the verdict: invalid after it, inside finite bounds.
    c_made_valid :
    cover (virt && !off && range_ok && !acc.infinite && !riscv_pkg::sv39_va_canonical(ea));
    c_invalid_in_bounds :
    cover (virt && !off && !range_ok && acc.ok && acc.r && acc.w && (exact >= acc.base) &&
           ({1'b0, exact} + 65'(bytes) <= acc.top) && bytes_legal);
    c_bytes_differ : cover (bytes_legal && !range_ok && ends_ok);
    c_span_runs_past :
    cover (!span_pass && riscv_pkg::yspan_ok(span, range_first_va, range_last_va, virt));
  end
`endif

  always_comb begin
    // The FROST map offers both values.
    p_pmlen7_offered : assert (riscv_pkg::SsnpmPmlen7);
    p_pmlen16_offered : assert (riscv_pkg::SsnpmPmlen16);
    // Off leaves the base alone; on, only the masked bits change.
    p_off_identity : assert (riscv_pkg::pm_base_transform(base, riscv_pkg::EnvcfgPmmOff) == base);
    p_low_bits_kept : assert (base_t[47:0] == base[47:0]);

    // Sv39.
    p_sv39_verdict :
    assert (riscv_pkg::sv39_va_canonical(sum_t) == riscv_pkg::sv39_va_canonical(ref_virt));
    p_sv39_address : assert (!riscv_pkg::sv39_va_canonical(sum_t) || (sum_t == ref_virt));

    if (offered) begin
      // Bare: every untranslated PMA decode the wrapper and LQ use.
      p_bare_data : assert (riscv_pkg::pma_data_ok(sum_t) == riscv_pkg::pma_data_ok(ref_bare));
      p_bare_store : assert (riscv_pkg::pma_store_ok(sum_t) == riscv_pkg::pma_store_ok(ref_bare));
      p_bare_atomic :
      assert (riscv_pkg::pma_atomic_ok(sum_t) == riscv_pkg::pma_atomic_ok(ref_bare));
      p_bare_cached :
      assert (riscv_pkg::pma_cached_ok(sum_t) == riscv_pkg::pma_cached_ok(ref_bare));
      p_bare_device :
      assert (riscv_pkg::pma_device_ok(sum_t) == riscv_pkg::pma_device_ok(ref_bare));
      p_bare_address :
      assert (!(riscv_pkg::pma_data_ok(
          sum_t
      ) || riscv_pkg::pma_store_ok(
          sum_t
      )) || (sum_t == ref_bare));
    end

    // xtval.
    p_tval_virt : assert (riscv_pkg::pm_tval(sum_t, mode, 1'b1) == ref_virt);
    p_tval_bare : assert (riscv_pkg::pm_tval(sum_t, mode, 1'b0) == ref_bare);
    p_tval_off : assert (riscv_pkg::pm_tval(ea, riscv_pkg::EnvcfgPmmOff, pmlen16) == ea);

    // cpu_ooo supplies the transformed trap value to the assist. The engine
    // decides the lower part first and performs no access if it faults.
    p_assist_upper_virt :
    assert (!riscv_pkg::sv39_va_canonical(
        ref_virt
    ) || ma_pkg::upper_va(
        riscv_pkg::pm_tval(sum_t, mode, 1'b1)
    ) == upper_virt);
    p_assist_upper_bare :
    assert (!riscv_pkg::pma_cached_ok(
        ref_bare
    ) || ma_pkg::upper_va(
        riscv_pkg::pm_tval(sum_t, mode, 1'b0)
    ) == upper_bare);

    // senvcfg.PMM WARL.
    p_warl :
    assert (riscv_pkg::pmm_warl(
        written, old
    ) == (((written == 2'b00) || (written == 2'b10) || (written == 2'b11)) ? written : old));
  end
endmodule
