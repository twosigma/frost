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
  The vector register file as a standalone block: DEPTH entries of WIDTH bits
  (one element group each, so DEPTH = registers x VLEN / WIDTH), NR read ports
  and NW write ports, each write with a byte enable per byte. Reads are
  registered: a read address taken on an edge returns the entry as it was
  before any write on that edge. When two write ports write the same byte of
  the same entry on one edge, the higher-numbered port wins.

  Each writer has one memory with NR read ports. A per-byte live-value table
  selects the last writer. With NW = 1 the table is left out. All reads of
  an unwritten byte see the same arbitrary initial value, even on different
  edges or when another byte of the entry has been written.
*/
module vec_vrf #(
    parameter int unsigned DEPTH = 32,
    parameter int unsigned WIDTH = 256,
    parameter int unsigned NR = 4,
    parameter int unsigned NW = 2,
    localparam int unsigned AddrBits = $clog2(DEPTH),
    localparam int unsigned Bytes = WIDTH / 8,
    localparam int unsigned PortBits = (NW > 1) ? $clog2(NW) : 1
) (
    input  logic                        i_clk,
    input  logic [NW-1:0]               i_we,
    input  logic [NW-1:0][AddrBits-1:0] i_waddr,
    input  logic [NW-1:0][   WIDTH-1:0] i_wdata,
    input  logic [NW-1:0][   Bytes-1:0] i_wbe,
    input  logic [NR-1:0][AddrBits-1:0] i_raddr,
    output logic [NR-1:0][   WIDTH-1:0] o_rdata
);

  // One image per writer keeps the initial contents independent of the
  // reader. Physical replicas must start alike and receive the same writes.
  logic [NW-1:0][NR-1:0][WIDTH-1:0] read_copy;
  for (genvar w = 0; w < NW; w++) begin : gen_w
    logic [WIDTH-1:0] mem[DEPTH];
    always_ff @(posedge i_clk) begin
      for (int b = 0; b < int'(Bytes); b++)
      if (i_we[w] && i_wbe[w][b]) mem[i_waddr[w]][8*b+:8] <= i_wdata[w][8*b+:8];
    end
    for (genvar r = 0; r < NR; r++) begin : gen_r
      logic [WIDTH-1:0] q;
      always_ff @(posedge i_clk) q <= mem[i_raddr[r]];
      assign read_copy[w][r] = q;
    end
  end

  // Each eight-byte bank factors one address bit into its byte enables.
  // Match the remaining bits once for each pair of rows. Rotate the bit
  // across banks so the same address leg need not reach every byte.
  if (NW > 1) begin : gen_lvt
    localparam int unsigned WriterCodes = 1 << PortBits;
    localparam int unsigned Banks = (Bytes + 7) / 8;
`ifdef FROST_XILINX_PRIMS
    (* keep = "true", dont_touch = "true" *)
`endif
    logic [DEPTH-1:0] wsel[Banks][NW];
    for (genvar bank = 0; bank < Banks; bank++) begin : gen_bank
      localparam logic [AddrBits-1:0] Mask = ~(AddrBits'(1) << (bank % AddrBits));
      for (genvar w = 0; w < NW; w++) begin : gen_writer
        for (genvar e = 0; e < DEPTH; e++) begin : gen_entry
          assign wsel[bank][w][e] = (i_waddr[w] & Mask) == (AddrBits'(e) & Mask);
        end
      end
    end

    for (genvar b = 0; b < Bytes; b++) begin : gen_b
      localparam int unsigned BitIndex = (b / 8) % AddrBits;
`ifdef FROST_XILINX_PRIMS
      (* keep = "true" *)
`endif
      logic [1:0] byte_write[NW];
      for (genvar w = 0; w < NW; w++) begin : gen_enable
        assign byte_write[w][0] = i_we[w] && i_wbe[w][b] && !i_waddr[w][BitIndex];
        assign byte_write[w][1] = i_we[w] && i_wbe[w][b] && i_waddr[w][BitIndex];
      end

      logic [PortBits-1:0] lvt[DEPTH];
      always_ff @(posedge i_clk) begin
        for (int e = 0; e < int'(DEPTH); e++)
        for (int w = 0; w < int'(NW); w++)
        if (wsel[b/8][w][e] && byte_write[w][e[BitIndex]]) lvt[e] <= PortBits'(w);
      end
      for (genvar r = 0; r < NR; r++) begin : gen_r
        logic [PortBits-1:0] sel_q;
        // A byte-local mux keeps the part-select offset small for native
        // Yosys. An unwritten table can hold an unused writer code when NW
        // is not a power of two. Map those codes to writer 0.
        logic [8*WriterCodes-1:0] byte_copy;
        always_ff @(posedge i_clk) sel_q <= lvt[i_raddr[r]];
        for (genvar w = 0; w < WriterCodes; w++) begin : gen_copy
          localparam int unsigned Writer = (w < NW) ? w : 0;
          assign byte_copy[8*w+:8] = read_copy[Writer][r][8*b+:8];
        end
        assign o_rdata[r][8*b+:8] = byte_copy[8*sel_q+:8];
      end
    end
  end else begin : gen_single
    always_comb for (int r = 0; r < int'(NR); r++) o_rdata[r] = read_copy[0][r];
  end

endmodule
