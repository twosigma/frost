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

// verilog_syntax: parse-as-module-body

// Launch history drives the reply contract independently of the DUT's
// inflight counters. Plain cached writes return in the next cycle. The
// second record of a zero can take arbitrarily long to become available.
logic f_plain_q, f_zero_pending_q, f_pass_q, f_absorbed_q;
logic f_zero_wait_q, f_pass_wait_q, f_pass_sc_q, f_pass_mmio_q;
logic [IdxW-1:0] f_zero_head_q;
logic f_drained_q, f_serial_q, f_success_q, f_error_q;
(* anyconst *) logic [XLEN-1:7] f_other_prefix;

always_comb begin
  if (i_sq_write_en) begin
    assume (f_ready_q && i_rst_n);
    assume (i_sq_write_addr[XLEN-1:7] == f_addr[XLEN-1:7] ||
            i_sq_write_addr[XLEN-1:7] == f_other_prefix);
    if (i_sq_write_zero)
      assume (absorb && i_sq_write_byte_en == 8'hff && i_sq_write_addr[5:0] == 6'd0);
    // The SQ samples pending and idle before registering a serial write.
    if (pass) assume (f_serial_q && !(i_sq_write_sc && i_sq_write_is_mmio));
  end
  if (i_check_capture_valid)
    assume (i_check_addr[XLEN-1:7] == f_addr[XLEN-1:7] || i_check_addr[XLEN-1:7] == f_other_prefix);
  if (i_rst_n) begin
    if (f_pass_q) assume (!i_sq_write_en);
    if (f_plain_q) assume (i_write_done);
    if (i_write_done) assume (f_plain_q || f_zero_pending_q || f_pass_q);
    if (i_write_error) assume (i_write_done && f_pass_q);
  end
end

always_ff @(posedge i_clk) begin
  if (!i_rst_n) begin
    f_serial_q <= 0;
    f_plain_q <= 0;
    f_pass_q <= 0;
    f_zero_pending_q <= 0;
    f_absorbed_q <= 0;
    f_zero_wait_q <= 0;
    f_pass_wait_q <= 0;
    f_drained_q <= 0;
    f_success_q <= 0;
    f_error_q <= 0;
  end else begin
    f_serial_q <= !o_sq_store_pending && !i_sq_write_en && !f_pass_q;
    f_plain_q <= o_drain_write && !o_write_zero;
    f_absorbed_q <= absorb;
    if (o_drain_write && o_write_zero) begin
      f_zero_pending_q <= 1;
      f_zero_wait_q <= 0;
      f_zero_head_q <= head_q;
    end else if (f_zero_pending_q) begin
      if (i_write_done) f_zero_pending_q <= 0;
      else f_zero_wait_q <= 1;
    end
    if (pass) begin
      f_pass_q <= 1;
      f_pass_wait_q <= 0;
      f_pass_mmio_q <= i_sq_write_is_mmio;
      f_pass_sc_q <= i_sq_write_sc;
    end else if (f_pass_q) begin
      if (i_write_done) f_pass_q <= 0;
      else f_pass_wait_q <= 1;
    end

    // Record the last drain, the next serial transaction and the first
    // absorb after it. An intervening SQ write breaks the sequence.
    if (i_write_done && (f_plain_q || f_zero_pending_q) && count_q == 1 && last_fifo_q[0])
      f_drained_q <= !i_sq_write_en;
    if (i_sq_write_en) begin
      f_success_q <= 0;
      f_error_q   <= 0;
      if (absorb) f_drained_q <= 0;
    end
    if (f_pass_q && i_write_done) begin
      f_drained_q <= 0;
      f_success_q <= f_drained_q && f_pass_wait_q && !i_write_error;
      f_error_q   <= f_drained_q && f_pass_wait_q && i_write_error;
    end

    p_one_response_owner : assert ($onehot0({f_plain_q, f_zero_pending_q, f_pass_q}));
    p_done_owner : assert (o_sq_write_done == (f_absorbed_q || (i_write_done && f_pass_q)));
    p_error_owner : assert (o_sq_write_error == (f_pass_q && i_write_done && i_write_error));
    p_pass_isolated : assert (!pass || (o_empty && !dr_en_q && !inflight_q));
    p_pass_accounted : assert (pt_inflight_q == 3'(f_pass_q));
    p_done_distinct : assert (!(f_absorbed_q && f_pass_q && i_write_done));
    if (f_zero_pending_q)
      p_zero_retained :
      assert (head_q == f_zero_head_q && v_q[head_q] && zero_q[head_q] &&
                                o_sq_store_pending && !dr_en_q);
    if (o_drain_write)
      p_drain_hash :
      assert (o_drain_index_lo == (o_write_addr[5:3] ^ o_write_addr[L0_HASH_LSB+:3]));

    c_delayed_zero : cover (f_zero_pending_q && f_zero_wait_q && i_write_done);
    c_pass_ok_absorb : cover (f_success_q && absorb);
    c_pass_error_absorb : cover (f_error_q && absorb);
    c_pass_sc : cover (f_pass_q && f_pass_sc_q && f_pass_wait_q && i_write_done);
    c_pass_mmio : cover (f_pass_q && f_pass_mmio_q && f_pass_wait_q && i_write_error);
    c_pass_uncached : cover (f_pass_q && !f_pass_mmio_q && !f_pass_sc_q && i_write_done);
    c_other_tag :
    cover (o_drain_write && i_check_capture_valid &&
        o_write_addr[6:0] == i_check_addr[6:0] &&
        o_write_addr[L0_HASH_LSB+:3] != i_check_addr[L0_HASH_LSB+:3]);
  end
end
