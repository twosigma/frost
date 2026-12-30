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


// Control induction plus a watched-byte composition with the production VRF.
// Read attempts are qualified by grants, as the three production producers do.
// No fairness assumption is needed: outstanding read capture wins arbitration.
module vec_vrf_read_arbiter_formal #(
    parameter int VLEN = 128,
    parameter bit CONTROL = 1'b0,
    parameter bit CHECK_COPIES = 1'b0
) (
    input logic i_clk
);
  logic past_q = 1'b0;
  wire  rst = !past_q;
  always_ff @(posedge i_clk) past_q <= 1'b1;
  (* anyseq *) logic [2:0] request, attempt;
  (* anyseq *) logic [2:0][4:0] addr;
  logic [2:0] grant;
  wire [2:0] read_fire = attempt & request & grant;
  vec_vrf_read_arbiter dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_request(request),
      .i_read(read_fire),
      .o_grant(grant)
  );
  if (CONTROL) begin : gen_equivalence
    // Compare the complete control recurrence with the original form.
    // Reads are arbitrary here, including ungranted and concurrent reads;
    // only the initial reset is shared. No owner qualification is assumed.
    logic [2:0] reference_q, reference_d, unrestricted_grant;
    always_comb begin
      reference_d = '0;
      if (request[2]) reference_d = 3'b100;
      else if (request[1]) reference_d = 3'b010;
      else if (request[0]) reference_d = 3'b001;
      if (|(attempt & reference_q)) reference_d = reference_q;
    end
    always_ff @(posedge i_clk) begin
      if (rst) reference_q <= '0;
      else reference_q <= reference_d;
      if (!rst) p_equivalent : assert (unrestricted_grant == reference_q);
    end
    vec_vrf_read_arbiter unrestricted (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_request(request),
        .i_read(attempt),
        .o_grant(unrestricted_grant)
    );
  end
  logic [2:0] read_q, priority_q;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      read_q <= '0;
      priority_q <= '0;
    end else begin
      read_q <= read_fire;
      priority_q <= request[2] ? 3'b100 : request[1] ? 3'b010 : request[0] ? 3'b001 : 3'b000;
    end
    if (!rst) begin
      p_one_owner : assert ($onehot0(grant));
      if (|read_q)
        p_capture_owner :
        assert (grant == read_q);
        else p_priority : assert (grant == priority_q);
      c_capture_contention : cover (read_q != 0 && request == 7);
      c_retired_store_priority : cover (grant == 4 && priority_q == 4 && read_q == 0);
    end
  end
  // Each byte has an independent live writer. Prove one complete byte with all five readers,
  // both writers, arbitrary addresses and unconstrained power-up contents.
  (* anyseq *) logic [4:0][4:0] raddr;
  (* anyseq *) logic [1:0] we;
  (* anyseq *) logic [1:0][4:0] waddr;
  (* anyseq *) logic [1:0][7:0] wdata;
  logic [4:0][4:0] raddr_q;
  logic [4:0][7:0] rdata;
  if (CHECK_COPIES) begin : gen_copies
    vec_vrf #(
        .WIDTH(8),
        .NR(5),
        .NW(2)
    ) rf (
        .i_clk(i_clk),
        .i_we(we),
        .i_waddr(waddr),
        .i_wdata(wdata),
        .i_wbe(2'b11),
        .i_raddr(raddr),
        .o_rdata(rdata)
    );
    always_ff @(posedge i_clk) raddr_q <= raddr;
    for (genvar r = 1; r < 5; r++) begin : gen_reader
      for (genvar p = 0; p < r; p++) begin : gen_pair
        always_ff @(posedge i_clk) begin
          if (past_q && raddr_q[r] == raddr_q[p]) assert (rdata[r] == rdata[p]);
        end
      end
    end

    // Two consecutive read addresses may name the same byte on any two
    // ports. Only a write on the first read edge can change the value.
    (* anyconst *) logic [2:0] first, second;
    wire [4:0] src = raddr[first];
    logic hold_q = 1'b0;
    logic check_q = 1'b0;
    logic [4:0] row_q;
    logic [7:0] previous_q;
    logic unwritten_q = 1'b1;
    always_ff @(posedge i_clk) begin
      hold_q <= first < 5 && !(we[0] && waddr[0] == src) && !(we[1] && waddr[1] == src);
      check_q <= hold_q;
      row_q <= raddr_q[first];
      previous_q <= rdata[first];
      if (check_q && second < 5 && row_q == raddr_q[second])
        p_byte_stable : assert (previous_q == rdata[second]);

      unwritten_q <= unwritten_q && !(|we);
      c_unwritten_alias :
      cover (check_q && unwritten_q && first == 1 && row_q == 0 && raddr_q == '0 &&
             previous_q != 0 && rdata == {5{previous_q}});
    end
  end

  if (!CONTROL) begin : gen_data
    localparam int Bytes = VLEN / 8;
    (* anyconst *) logic [$clog2(Bytes)-1:0] watched;
    (* anyseq *) logic write_en;
    (* anyseq *) logic [4:0] write_addr;
    (* anyseq *) logic [7:0] write_byte;
    wire [4:0] selected = grant[2] ? addr[2] : grant[1] ? addr[1] : addr[0];
    wire [VLEN-1:0] data;
    vec_vrf #(
        .WIDTH(VLEN),
        .NR(1),
        .NW(1)
    ) rf (
        .i_clk(i_clk),
        .i_we(write_en),
        .i_waddr(write_addr),
        .i_wdata({Bytes{write_byte}}),
        .i_wbe(Bytes'(1) << watched),
        .i_raddr(selected),
        .o_rdata(data)
    );
    (* anyconst *) logic [4:0] watched_reg;
    logic known_q;
    logic [7:0] reference_byte;
    logic expected_valid_q;
    logic [7:0] expected_q;
    always_ff @(posedge i_clk) begin
      if (rst) begin
        known_q <= 1'b0;
        expected_valid_q <= 1'b0;
      end else begin
        if (write_en && (write_addr == watched_reg)) known_q <= 1'b1;
        expected_valid_q <= (|read_fire) && (selected == watched_reg) && known_q;
      end
      if (write_en && (write_addr == watched_reg)) reference_byte <= write_byte;
      expected_q <= reference_byte;
      if (!rst && expected_valid_q) begin
        p_capture_byte : assert (data[8*watched+:8] == expected_q);
      end
    end
    logic [4:0] captured_reg_q;
    always_ff @(posedge i_clk) begin
      captured_reg_q <= selected;
      if (!rst && expected_valid_q && read_q[2]) begin
        c_consecutive_store_capture :
        cover ($past(read_q[2]) && captured_reg_q != $past(captured_reg_q));
      end
    end
    for (genvar p = 0; p < 3; p++) begin : gen_owner_cover
      always_ff @(posedge i_clk) if (!rst) cover (expected_valid_q && read_q[p]);
    end
  end
endmodule
