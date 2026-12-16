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

// Two dependent mask operations sharing one VRF. Issue again at first idle.

// A port keeps each cycle of stimulus visible to the BTOR witness replay.
module vec_int_exec_mask_pair_formal #(
    localparam int unsigned VLEN = 256,
    localparam int unsigned CaseBits = 3 + 4 * 5 + 2 + 3 + 2 * 16 + 32 * VLEN
) (
    input logic i_clk,
    input logic [CaseBits-1:0] case_inputs
);
  localparam int VB = VLEN / 8, Deadline = 7 + VLEN / 64;
  logic [2:0] operation;
  logic [4:0] vd, vs1, vs2, watched_reg;
  logic [1:0] sew;
  logic [2:0] lmul;
  logic [15:0] vl, vstart;
  logic [VLEN-1:0] initial_regs[32];
  logic [VLEN-1:0] vrf[32];
  logic [3:0][4:0] raddr;
  logic [3:0][VLEN-1:0] read_pipe, rdata;
  logic idle, sat, we;
  logic [4:0] waddr;
  logic [VLEN-1:0] wdata, expected, write_mask;
  logic [VB-1:0] wbe;
  logic [15:0] vlmax;
  logic [3:0] truth;
  logic [2:0] writes, expected_writes;
  logic [4:0] cycle = 0;
  wire rst = (cycle == 0);
  logic second, first_changed;
  logic [2:0] first_op, first_writes;
  logic [15:0] first_vl, first_start;
  wire again = !second && cycle >= 2 && idle;
  wire issue = cycle == 1 || again;
  wire [2:0] op2 = case_inputs[2:0];
  wire [4:0] d2 = case_inputs[7:3];
  wire [4:0] s2 = case_inputs[12:8];
  wire [15:0] len2 = case_inputs[28:13];
  wire body = vstart < vl;
  wire finished = again || (second && cycle >= Deadline && idle);
  wire pair_done = second && finished && first_start == 0 &&
                   operation != first_op && vl != first_vl;

  // These are ISA truth tables indexed by {vs2[i], vs1[i]}, rather than
  // another implementation of the packed 64-bit Boolean expressions.
  always_comb begin
    case (operation)
      3'd0: truth = 4'b0100;  // vmandn.mm
      3'd1: truth = 4'b1000;  // vmand.mm / vmmv.m
      3'd2: truth = 4'b1110;  // vmor.mm
      3'd3: truth = 4'b0110;  // vmxor.mm / vmclr.m
      3'd4: truth = 4'b1101;  // vmorn.mm
      3'd5: truth = 4'b0111;  // vmnand.mm / vmnot.m
      3'd6: truth = 4'b0001;  // vmnor.mm
      default: truth = 4'b1001;  // vmxnor.mm / vmset.m
    endcase
    expected = initial_regs[vd];
    for (int bit_idx = 0; bit_idx < VLEN; bit_idx++) begin
      if ((bit_idx >= int'(vstart)) && (bit_idx < int'(vl)))
        expected[bit_idx] = truth[{initial_regs[vs2][bit_idx], initial_regs[vs1][bit_idx]}];
    end
    for (int byte_idx = 0; byte_idx < VLEN / 8; byte_idx++) begin
      write_mask[8*byte_idx+:8] = {8{wbe[byte_idx]}};
    end
    vlmax = lmul[2] ? (16'(VB) >> (4'(sew) + (4'd8 - 4'(lmul)))) : ((16'(VB) << lmul) >> sew);
    expected_writes = !body ? 0 : 3'(1 + ((int'(vl) - 1) / 64) - (int'(vstart) / 64));
  end

  vec_int_exec #(
      .VLEN(VLEN)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_valid(issue),
      .i_insn(again ? {3'b011,op2,1'b1,s2,vd,3'b010,d2,7'h57} :
                      {3'b011,operation,1'b1,vs2,vs1,3'b010,vd,7'h57}),
      .i_sew(again ? 2'd0 : sew),
      .i_lmul(again ? 3'd3 : lmul),
      .i_vl(again ? len2 : vl),
      .i_vstart(again ? 16'd0 : vstart),
      .i_scalar(case_inputs[92:29]),
      .i_vxrm(case_inputs[94:93]),

      .o_stream_ready(),
      .o_final_read(),
      .o_finishing(),
      .o_idle(idle),
      .o_sat(sat),
      .o_raddr(raddr),
      .i_rdata(rdata),
      .o_we(we),
      .o_waddr(waddr),
      .o_wdata(wdata),
      .o_wbe(wbe)
  );

  always_ff @(posedge i_clk) begin
    if (cycle != 4'd15) cycle <= cycle + 4'd1;
    for (int port_idx = 0; port_idx < 4; port_idx++) begin
      read_pipe[port_idx] <= vrf[raddr[port_idx]];
      rdata[port_idx] <= read_pipe[port_idx];
    end
    if (rst) begin
      second <= 0;

      {operation, vd, vs1, vs2, watched_reg, sew, lmul, vl, vstart} <=
          case_inputs[CaseBits-1:32*VLEN];
      for (int reg_idx = 0; reg_idx < 32; reg_idx++) begin
        initial_regs[reg_idx] <= case_inputs[VLEN*reg_idx+:VLEN];
        vrf[reg_idx] <= case_inputs[VLEN*reg_idx+:VLEN];
      end
      writes <= 0;
    end else begin
      // Legal geometry for each sampled operation.

      a_lmul : assume (lmul != 3'd4);
      a_fractional_sew : assume (!lmul[2] || (4'(sew) <= (4'(lmul) - 4'd5)));
      a_vl : assume (vl <= vlmax);
      p_no_saturation : assert (!sat);
      if (issue) begin
        p_accept : assert (idle);
      end
      if (we) begin
        p_write_count : assert (writes < expected_writes);
        p_write_destination : assert (waddr == vd);
        p_write_busy : assert (!idle);
        p_write_bytes : assert (wbe == (VB'(8'hff) << (8 * ((int'(vstart) / 64) + int'(writes)))));
        p_write_value : assert ((wdata & write_mask) == (expected & write_mask));
        writes <= writes + 2'd1;
        for (int byte_idx = 0; byte_idx < VLEN / 8; byte_idx++) begin
          if (wbe[byte_idx]) vrf[waddr][8*byte_idx+:8] <= wdata[8*byte_idx+:8];
        end
      end
      if (cycle >= Deadline || again || (second && idle)) begin
        p_complete : assert (idle);
        p_complete_writes : assert (writes == expected_writes);
        p_destination : assert (vrf[vd] == expected);
        p_other_registers :
        assert (vrf[watched_reg] == ((watched_reg == vd) ? expected : initial_regs[watched_reg]));
      end
      if (again) begin
        first_op <= operation;
        first_writes <= writes;
        first_vl <= vl;
        first_start <= vstart;
        first_changed <= expected[0] != initial_regs[vd][0];
        second <= 1;
        cycle <= 2;
        writes <= 0;
        for (int k = 0; k < 32; k++) initial_regs[k] <= vrf[k];
        {operation, vd, vs1, vs2, sew, lmul, vl, vstart} <= {
          op2, d2, vd, s2, 2'd0, 3'd3, len2, 16'd0
        };
      end
      cover (pair_done && first_writes == 2 && vl == 0 && writes == 0);
      cover (pair_done && first_vl == 0 && first_writes == 0 && writes == 2);
      cover (pair_done && first_changed && first_writes == 4 && operation == 3 &&
             vs1 != vs2 && writes == 2);
    end

    c_vmmv : cover (finished && body && operation == 1 && vs1 == vs2);
    c_vmclr : cover (finished && body && operation == 3 && vs1 == vd && vs2 == vd);
    c_vmset : cover (finished && body && operation == 7 && vs1 == vd && vs2 == vd);
    c_vmnot : cover (finished && body && operation == 5 && vs1 == vs2);
    c_restart : cover (finished && body && vstart > 0);
    c_partial_beat : cover (finished && body && vl > 64 && vl < 128);
    c_zero_vl : cover (finished && vl == 0);
    c_no_body : cover (finished && vl > 0 && vstart >= vl);
    c_overlap_vs1 : cover (finished && body && vd == vs1 && vd != vs2);
    c_overlap_vs2 : cover (finished && body && vd == vs2 && vd != vs1);
    c_overlap_all : cover (finished && body && vd == vs1 && vd == vs2);
    c_disjoint : cover (finished && body && vd != vs1 && vd != vs2 && vs1 != vs2);
    c_v0_destination : cover (finished && body && vd == 0);
    c_full_vl : cover (finished && body && vl == 128 && writes == 2);
    c_restart_boundary : cover (finished && vstart == 64 && vl == 65);
    c_cross_boundary : cover (finished && vstart == 63 && vl == 65 && writes == 2);
  end
  for (genvar op_idx = 0; op_idx < 8; op_idx++) begin : gen_op_cover
    always_ff @(posedge i_clk) begin
      c_operation : cover (finished && body && operation == 3'(op_idx));
    end
  end
endmodule
