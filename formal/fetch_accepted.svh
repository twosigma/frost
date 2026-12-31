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

// Score the port, independently of the engine's idea of its own occupancy.
// An invalidate can also discard an *unsent* request, so fenced implies
// discard in only one direction.
wire accepted = o_line_req_valid && i_line_req_ready;
wire [LineAddrBits-1:0] offered_line = o_line_req_addr >> OffsetBits;
wire [LineAddrBits-1:0] demand_line = i_pa0 >> OffsetBits;
logic [1:0] owed, fenced;
logic [1:0][LineAddrBits-1:0] accepted_line;
wire [1:0] take, returned;
// An accepted ID leaves the external scoreboard on receipt. A Normal
// direct engine still cannot be reused until its packet drains.
logic [1:0] received_q;
always_ff @(posedge i_clk) begin
  if (i_rst) received_q <= 0;
  else received_q <= returned;
end
wire [1:0] completing = RegisterReturn ? received_q : returned;
wire [1:0] occupied = RegisterReturn ? (owed | received_q) : owed;
for (genvar p = 0; p < 2; p++) begin : gen_accepted
  assign take[p] = accepted && o_line_req_id == LINE_ID_BITS'(p);
  assign returned[p] = i_line_resp_valid && i_line_resp_id == LINE_ID_BITS'(p);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      owed[p]   <= 0;
      fenced[p] <= 0;
    end else begin
      if (returned[p]) assume (owed[p]);
      if (take[p]) assert (!occupied[p]);
      assert (fill_sent_q[p] == occupied[p]);
      if (occupied[p]) begin
        assert (fill_busy_q[p] && fill_line_q[p] == accepted_line[p]);
        if (fenced[p]) assert (fill_discard_q[p]);
      end
      if (completing[p] && (fenced[p] || i_invalidate)) begin
        assert (!(|grp_install[p]));
        if (DIRECT_LOOKUP) assert (!(|direct_install) && !(|direct_err_slot_we));
      end
      owed[p]   <= (owed[p] && !returned[p]) || take[p];
      fenced[p] <= !completing[p] && (fenced[p] || (i_invalidate && (owed[p] || take[p])));
      if (take[p]) accepted_line[p] <= offered_line;
    end
  end
end
wire [LineAddrBits-1:0] returning = accepted_line[resp_slot];
wire clean_window = i_pa_valid && !i_fault0 && !i_fault1 && i_need_word1 && !i_pipeline_stall;
wire good_pair = o_instr_valid && o_instr_word1_ready &&
                 o_served_word == i_pc[riscv_pkg::XLEN-1:2] &&
                 !o_served_fault0 && !o_served_fault1;
always_ff @(posedge i_clk) begin
  if (!i_rst) begin
    if (accepted) assert (o_line_req_id <= LINE_ID_BITS'(1));
    c_port_fence : cover (i_line_resp_valid && fenced[input_slot]);
  end
end

`ifdef FETCH_ERROR_OWNERSHIP_PROOF
`ifdef FETCH_WINDOW_CONTRACT
// frost_hart connects both provider addresses to the IMMU. These are the
// same wiring constraints as FETCH_PAIR_PROOF. Keep PC movement free.
always_ff @(posedge i_clk) begin
  assume (i_pa0[11:0] == i_pc[11:0]);
  assume (i_pa1[11:2] == 10'(i_pa0[11:2] + 1'b1));
  if (!(&i_pa0[11:2]))
    assume (i_pa1[riscv_pkg::PhysAddrBits-1:12] == i_pa0[riscv_pkg::PhysAddrBits-1:12]);
end
`endif

// Both IDs in flight, fence, B returns, C reuses B's engine, then late A.
logic [3:0] order_q;
logic a_id;
logic [LineAddrBits-1:0] a_line, b_line, c_line;
logic [riscv_pkg::XLEN-1:0] c_pc;
logic [63:0] b64, c64;
wire aligned_demand = clean_window && !i_line_after_ok && i_pa0[OffsetBits-1:0] == 0 &&
                      i_pc[OffsetBits-1:0] == 0 && i_pa1 == i_pa0 + 4;
wire holding_c = aligned_demand && !i_retarget && demand_line == c_line && i_pc == c_pc;
always_ff @(posedge i_clk) begin
  if (i_rst) order_q <= 0;
  else if ((i_invalidate && order_q != 3) || (order_q >= 4 && order_q <= 9 && !holding_c))
    order_q <= 0;
  else
    case (order_q)
      0:
      if (accepted && !i_line_resp_valid && owed == 0) begin
        a_id <= o_line_req_id[0];
        a_line <= offered_line;
        order_q <= 1;
      end
      1:
      if (i_line_resp_valid) order_q <= 0;
      else if (accepted && take[!a_id] && offered_line != a_line) begin
        b_line  <= offered_line;
        order_q <= 2;
      end
      2:
      if (i_line_resp_valid) order_q <= 0;
      else if (i_retarget && (&owed) && aligned_demand && demand_line[0] == b_line[0] &&
                demand_line != b_line && demand_line != a_line && demand_line + 1'b1 !=
                    a_line) begin
        c_line <= demand_line;
        c_pc <= i_pc;
        order_q <= 3;
      end
      3:
      if (i_line_resp_valid || !holding_c) order_q <= 0;
      else if (i_invalidate && (&owed)) order_q <= 4;
      4:
      if (i_line_resp_valid) begin
        b64 <= i_line_resp_rdata[63:0];
        order_q <= returned[!a_id] && !i_line_resp_error ? 5 : 0;
      end
      5:
      if (i_line_resp_valid) order_q <= 0;
      else if (accepted) order_q <= take[!a_id] && offered_line == c_line ? 6 : 0;
      6:
      if (i_line_resp_valid) begin
        c64 <= i_line_resp_rdata[63:0];
        order_q <= returned[!a_id] && !i_line_resp_error && i_line_resp_rdata[63:0] != b64 ? 7 : 0;
      end
      7: order_q <= i_line_resp_valid || accepted ? 0 : 8;
      8: begin
        p_clean_c : assert (good_pair && o_instr == c64);
        order_q <= i_line_resp_valid || accepted ? 0 : 9;
      end
      9:
      if (i_line_resp_valid) begin
        c_late_a0 : cover (!a_id && returned[a_id] && i_line_resp_error);
        c_late_a1 : cover (a_id && returned[a_id] && i_line_resp_error);
        order_q <= returned[a_id] && i_line_resp_error && !accepted ? 10 : 0;
      end else if (accepted) order_q <= 0;
      10:
      if (accepted) order_q <= 0;
      else if (i_retarget && aligned_demand && demand_line == a_line) order_q <= 11;
      11:
      if (i_retarget || !aligned_demand || demand_line != a_line) order_q <= 0;
      else if (accepted) begin
        c_refill_a0 : cover (!a_id && take[0] && offered_line == a_line);
        c_refill_a1 : cover (a_id && take[1] && offered_line == a_line);
        order_q <= 0;
      end
      default: order_q <= 0;
    endcase
end

// A return is identified by its original PA, even in the borrowed engine.
wire redirect_error = i_pa_valid && i_retarget && i_line_resp_valid && i_line_resp_error &&
                      !i_invalidate && !fill_discard_q[resp_slot];
// Sample a continuous reference, as in the parent error proof. A function's
// temporary in a conditional process is undefined outside that branch.
wire returning_owned = f_error_owner(returning[0], returning);
wire [LineAddrBits-1:0] redirect_other = (&i_pa0[OffsetBits-1:2]) ?
    i_pa1[OffsetBits+:LineAddrBits] : demand_line + 1'b1;
logic [LineAddrBits-1:0] redirect_line_q;
logic retry_q;
logic [LineAddrBits-1:0] retry_line;
wire [1:0] leaving = slot_valid_q & slot_error_q & ~f_slot_owned;
always_ff @(posedge i_clk) begin
  if (i_rst || i_invalidate) retry_q <= 0;
  else if (accepted_prev_q && ask_load && !retarget_now && |leaving) begin
    retry_line <= slot_line_q[!leaving[0]];
    retry_q <= 1;
  end else if (retry_q && accepted && offered_line == retry_line) begin
    c_advance_retry : cover (1'b1);
    retry_q <= 0;
  end
  if (redirect_error) redirect_line_q <= returning;
  if (f_error_past_valid && !i_rst && !$past(i_rst) && $past(redirect_error)) begin
    p_redirect_owner :
    assert ((slot_valid_q[redirect_line_q[0]] && slot_error_q[redirect_line_q[0]] &&
        slot_line_q[redirect_line_q[0]] == redirect_line_q) == $past(
        returning_owned
    ));
    c_redirect_self : cover ($past(demand_line == returning));
    c_redirect_away : cover ($past(demand_line != returning && redirect_other != returning));
  end
end

if (DIRECT_LOOKUP) begin : gen_borrow_history
`ifdef FETCH_WINDOW_CONTRACT
  localparam bit CheckWindow = 1'b1;
`else
  localparam bit CheckWindow = 1'b0;
`endif
  logic [3:0] phase;
  logic engine, fault;
  logic [LineAddrBits-1:0] prefetch, target;
  wire owner_fault = slot_valid_q[target[0]] && slot_error_q[target[0]] &&
                     slot_line_q[target[0]] == target;
  // The live PC can move before a request reaches the port. Remember the
  // reason for allocation and keep the held-window witnesses separate from
  // the checks that allow a PC change with the same physical line.
  logic [1:0] was_prefetch;
  logic held;
  logic [riscv_pkg::XLEN-1:0] held_pc;
`ifdef FETCH_WINDOW_CONTRACT
  // A second redirect expires the borrowed fault even at the same PA.
  // It can precede the clean prefetch reply or coincide with it.
  wire abandon = phase == 6 && fault && !accepted && i_pa_valid && demand_line == target &&
                 retarget_now && (!i_line_resp_valid || (returned[engine] && !i_line_resp_error));
  wire moved_pc = !i_retarget && !accepted_prev_q && !i_fetch_replay_consume && i_pc != pc_prev_q;
  always_ff @(posedge i_clk) begin
    if (f_error_past_valid && !i_rst && $past(!i_rst && !i_invalidate && abandon)) begin
      p_retarget_expires : assert (!owner_fault);
      c_moved_pc_expires :
      cover ($past(moved_pc && owner_fault && returned[engine]) && !owner_fault);
    end
  end
`endif
  wire same_window = aligned_demand && i_pc == held_pc && !retarget_now;
  for (genvar p = 0; p < 2; p++) begin : gen_prefetch_origin
    always_ff @(posedge i_clk) begin
      if (i_rst || i_invalidate) was_prefetch[p] <= 0;
      else if (!fill_busy_q[p] && want_fill[p])
        was_prefetch[p] <= !cand_is_line0[p] && !fill_straddle && !borrow_demand;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst || i_invalidate) held <= 0;
    else if (phase == 0 && accepted) held <= was_prefetch[o_line_req_id[0]];
    else if ((phase == 2 || phase == 8) && i_retarget) held_pc <= i_pc;
    else if ((phase >= 3 && phase <= 6) || (phase == 7 && !i_retarget) || phase >= 9)
      held <= held && same_window;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst || i_invalidate) phase <= 0;
    else if (phase >= 3 && phase <= 6 && (i_retarget || !i_pa_valid || demand_line != target))
      phase <= 0;
    else
      case (phase)
        0:
        if (accepted && offered_line != demand_line && i_pa_valid && i_line_after_ok &&
             !i_line_resp_valid && !fill_discard_q[o_line_req_id[0]]) begin
          prefetch <= offered_line;
          engine <= o_line_req_id[0];
          phase <= 1;
        end
        1:
        if (returned[engine]) phase <= 0;
        else if (published_xret) phase <= 2;
        2:
        if (returned[engine]) phase <= 0;
        else if (i_retarget && i_xret_retarget && aligned_demand && demand_line != prefetch &&
                  demand_line[0] == prefetch[0]) begin
          target <= demand_line;
          phase  <= 3;
        end
        3:
        if (returned[engine] || accepted) phase <= 0;
        else if (borrow_demand) begin
          c_borrow : cover (1'b1);
          c_prefetch_borrow : cover (held && same_window);
          phase <= 4;
        end
        4:
        if (i_line_resp_valid) phase <= 0;
        else if (accepted) begin
          c_opposite : cover (take[!engine] && offered_line == target);
          phase <= take[!engine] && offered_line == target ? 5 : 0;
        end
        5:
        if (i_line_resp_valid) begin
          fault <= i_line_resp_error;
          phase <= returned[!engine] ? 6 : 0;
        end
        6: begin
          if (fault) p_borrow_fault : assert (owner_fault);
          if (accepted || (CheckWindow && retarget_now && !returned[engine])) phase <= 0;
          else if (returned[engine]) begin
            c_abandoned_error : cover (!fault && i_line_resp_error);
            c_held_fault : cover (fault && !i_line_resp_error);
            c_prefetch_error : cover (held && same_window && !fault && i_line_resp_error);
`ifdef FETCH_WINDOW_CONTRACT
            phase <= fault && !i_line_resp_error && !retarget_now ? 7 : 0;
`else
            phase <= fault && !i_line_resp_error ? 7 : 0;
`endif
          end
        end
        7: begin
          if (held) begin
            p_prefetch_kept_fault : assert (owner_fault);
            c_prefetch_kept_fault : cover (owner_fault);
          end
          if (i_retarget && i_pa_valid && demand_line != target && !f_error_owner(
                  target[0], target
              ))
            phase <= 8;
          else if (CheckWindow && (retarget_now || (ask_load && !f_error_owner(target[0], target))))
            phase <= 0;
          else if (accepted || demand_line != target) phase <= 0;
          else assert (owner_fault);
        end
        8:
        if (accepted && offered_line == target) phase <= 0;
        else if (i_retarget && aligned_demand && demand_line == target) phase <= 9;
        9:
        if (i_retarget || !i_pa_valid || demand_line != target) phase <= 0;
        else begin
          p_retry_clean : assert (!owner_fault);
          if (accepted && offered_line == target) begin
            engine <= o_line_req_id[0];
            phase  <= 10;
          end
        end
        10:
        if (i_retarget || !i_pa_valid || demand_line != target) phase <= 0;
        else if (returned[engine]) begin
          c_borrow_retry : cover (!i_line_resp_error);
          c_prefetch_retry : cover (held && same_window && !i_line_resp_error);
          phase <= 0;
        end
        default: phase <= 0;
      endcase
  end
end
`endif

`ifdef FETCH_PAIR_PROOF
if (CACHED_PROVIDER) begin : gen_cross_page
  logic [2:0] phase;
  logic [31:0] lo, hi;
  logic [riscv_pkg::XLEN-1:0] pc;
  logic [riscv_pkg::PhysAddrBits-1:0] pa0, pa1;
  wire keep_pair = clean_window && !i_retarget && !i_invalidate;
  always_ff @(posedge i_clk) begin
    if (i_rst || !keep_pair || (phase != 0 && (i_pc != pc || pa0 != i_pa0 || pa1 != i_pa1)))
      phase <= 0;
    else
      case (phase)
        0:
        if (i_pc[11:0] == 12'hffc && i_pa0[11:0] == 12'hffc && i_pa1[11:0] == 0 &&
             i_pa0 + 4 != i_pa1 && i_pa0[31] && i_pa1[31] && owed == 0 &&
             !accepted && $past(
                i_rst
            )) begin
          pc <= i_pc;
          pa0 <= i_pa0;
          pa1 <= i_pa1;
          phase <= 1;
        end
        1: if (accepted) phase <= offered_line == (pa0 >> OffsetBits) ? 2 : 0;
        2:
        if (i_line_resp_valid) phase <= 0;
        else if (accepted) phase <= offered_line == (pa1 >> OffsetBits) ? 3 : 0;
        3:
        if (i_line_resp_valid) begin
          hi <= i_line_resp_rdata[31:0];
          phase <= !i_line_resp_error && returning == (pa1 >> OffsetBits) ? 4 : 0;
        end
        4:
        if (i_line_resp_valid) begin
          lo <= i_line_resp_rdata[LineBits-1-:32];
          phase <= !i_line_resp_error && returning == (pa0 >> OffsetBits) ? 5 : 0;
        end
        5: phase <= 6;
        6: begin
          p_cross_page : assert (good_pair && o_instr == {hi, lo});
          c_reverse_pair : cover (hi != lo);
          phase <= 0;
        end
        default: phase <= 0;
      endcase
  end
end
`endif
