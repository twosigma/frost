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

  Every (write port, read port) pair has its own copy of the storage, written
  only by its write port, and a live-value table holds, for every byte of
  every entry, which write port wrote it last; each read port selects each
  byte from the writer the table names. With NW = 1 the table is left out.
  Reads of the same entry on one edge share the lowest numbered reader's
  copy, including bytes whose independent copies have never been written.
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

  // Storage copies: copy (w, r) holds what write port w wrote, for read port r.
  logic [NW-1:0][NR-1:0][WIDTH-1:0] copy_q;
  for (genvar w = 0; w < NW; w++) begin : gen_w
    for (genvar r = 0; r < NR; r++) begin : gen_r
      logic [WIDTH-1:0] mem[DEPTH];
      logic [WIDTH-1:0] q;
      always_ff @(posedge i_clk) begin
        for (int b = 0; b < int'(Bytes); b++)
        if (i_we[w] && i_wbe[w][b]) mem[i_waddr[w]][8*b+:8] <= i_wdata[w][8*b+:8];
        q <= mem[i_raddr[r]];
      end
      assign copy_q[w][r] = q;
    end
  end

  // Compare addresses on the memory read edge. Choose a reader within each
  // writer before selecting bytes, since equal addresses have the same live
  // writer. This lets the two-source case use one match bit and one writer
  // bit to select among four data bits.
  logic [NW-1:0][NR-1:0][WIDTH-1:0] read_copy;
  for (genvar w = 0; w < NW; w++) begin : gen_first
    assign read_copy[w][0] = copy_q[w][0];
  end
  for (genvar r = 1; r < NR; r++) begin : gen_alias
    logic [r-1:0] same_q;
    for (genvar p = 0; p < r; p++) begin : gen_pair
      always_ff @(posedge i_clk) same_q[p] <= i_raddr[r] == i_raddr[p];
    end
    for (genvar w = 0; w < NW; w++) begin : gen_writer
      always_comb begin
        read_copy[w][r] = copy_q[w][r];
        for (int p = int'(r) - 1; p >= 0; p--) if (same_q[p]) read_copy[w][r] = copy_q[w][p];
      end
    end
  end

  // Per-byte live-value tables: one shared write-address decode feeds each
  // byte's DEPTH-entry table of last writers and registered read selectors
  // (used only with NW > 1).
  if (NW > 1) begin : gen_lvt
    localparam int unsigned WriterCodes = 1 << PortBits;
    logic [DEPTH-1:0] wsel[NW];
    always_comb begin
      for (int w = 0; w < int'(NW); w++)
      for (int e = 0; e < int'(DEPTH); e++) wsel[w][e] = i_we[w] && (i_waddr[w] == AddrBits'(e));
    end

    for (genvar b = 0; b < Bytes; b++) begin : gen_b
      logic [PortBits-1:0] lvt[DEPTH];
      always_ff @(posedge i_clk) begin
        for (int e = 0; e < int'(DEPTH); e++)
        for (int w = 0; w < int'(NW); w++) if (wsel[w][e] && i_wbe[w][b]) lvt[e] <= PortBits'(w);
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
