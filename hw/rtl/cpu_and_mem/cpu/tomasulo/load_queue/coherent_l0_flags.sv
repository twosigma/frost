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

// Fill and store choices include word, line and block invalidations. A fill
// changes only its own entry's choice, so its write and late kill gate each
// 8-entry group separately (a store's choice does not depend on the fill).
module coherent_l0_flags #(
    parameter int unsigned DEPTH = 256,
    parameter int unsigned TAG_WIDTH = 22,
    localparam int unsigned IndexWidth = $clog2(DEPTH)
) (
    input logic i_clk,
    input logic [DEPTH-1:0] i_valid,
    // The fill is i_fill_write && !i_fill_kill.
    input logic i_fill_write,
    input logic i_fill_kill,
    input logic [IndexWidth-1:0] i_fill_index,
    input logic [TAG_WIDTH-1:0] i_fill_tag,
    input logic i_store_update,
    input logic i_inv,
    input logic [IndexWidth-1:0] i_inv_index,
    input logic [TAG_WIDTH-1:0] i_inv_tag,
    input logic i_inv_tag_match,
    input logic i_inv2,
    input logic [IndexWidth-1:0] i_inv2_index,
    input logic [TAG_WIDTH-1:0] i_inv2_tag,
    input logic i_inv2_tag_match,
    input logic i_line,
    input logic [IndexWidth-3:0] i_line_index,
    // Clear the eight dword entries of a 64-byte block, tag-blind.
    input logic i_block = 1'b0,
    input logic [IndexWidth-1:0] i_block_index = '0,
    output logic [DEPTH-1:0] o_next
);
  localparam int unsigned Groups = (DEPTH + 7) / 8;
  // Each group's fill: the late kill meets the early group decode here, so it
  // drives Groups gates rather than every entry's select.
  (* keep = "true" *) logic [Groups-1:0] fill_group;
  for (genvar group = 0; group < Groups; group++) begin : gen_fill_group
    assign fill_group[group] = i_fill_write && !i_fill_kill &&
        (32'(i_fill_index) >> 3) == group;
  end
  // A word invalidation at the write index compares with the incoming
  // tag. At every other index it sees the old word. A store uses the
  // first invalidation's address and tag, leaving only the second probe.
  (* keep = "true" *) wire clear_first;
  assign clear_first = i_inv && i_inv_tag_match;
  // The second port's tag match follows an asynchronous tag lookup.
  // Qualify each group by enable and high index before this match.
  (* keep = "true" *) wire [Groups-1:0] clear_second;
  for (genvar g = 0; g < Groups; g++) begin : gen_second_group
    (* keep = "true" *) wire at_group;
    assign at_group = i_inv2 && (32'(i_inv2_index) >> 3) == g;
    assign clear_second[g] = at_group && i_inv2_tag_match;
  end
  wire fill_survives = !(i_inv && i_fill_index == i_inv_index && i_fill_tag == i_inv_tag) &&
      !(i_inv2 && i_fill_index == i_inv2_index && i_fill_tag == i_inv2_tag);
  wire store_survives = !(i_inv2 && i_inv_index == i_inv2_index && i_inv_tag == i_inv2_tag);
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_next
    localparam logic [IndexWidth-1:0] Index = IndexWidth'(entry);
    wire line_clear = i_line && i_line_index == Index[IndexWidth-1:2];
    wire block_clear = i_block && (i_block_index >> 3) == (Index >> 3);
    wire keep_line = !line_clear && !block_clear;
    wire at_store = i_inv_index == Index;
    wire old_before_second = i_valid[entry] && keep_line && !(clear_first && at_store);
    (* keep = "true" *) wire old_valid;
    wire at_second = i_inv2_index[2:0] == Index[2:0];
    assign old_valid = old_before_second && !(clear_second[entry/8] && at_second);
    // The group gate checks the high bits of the fill index.
    wire at_fill = i_fill_index[2:0] == Index[2:0];
    (* keep = "true" *) wire store_choice;
    (* keep = "true" *) wire fill_choice;
    assign store_choice = at_store ? store_survives && keep_line : old_valid;
    assign fill_choice = at_fill ? fill_survives && keep_line : old_valid;
    assign o_next[entry] = i_store_update ? store_choice :
        fill_group[entry/8] ? fill_choice : old_valid;
  end
`ifndef SYNTHESIS
  wire i_fill = i_fill_write && !i_fill_kill;
  logic [DEPTH-1:0] reference;
  logic [IndexWidth-1:0] reference_probe;
  wire write_valid = i_store_update || i_fill;
  wire [IndexWidth-1:0] write_index = i_store_update ? i_inv_index : i_fill_index;
  wire [TAG_WIDTH-1:0] write_tag = i_store_update ? i_inv_tag : i_fill_tag;
  wire inv_fill = i_inv && !i_store_update && write_valid &&
      write_index == i_inv_index && write_tag == i_inv_tag;
  wire inv_old = i_inv && !i_store_update && i_valid[i_inv_index] && i_inv_tag_match &&
      !(write_valid && write_index == i_inv_index && write_tag != i_inv_tag);
  wire inv2_fill = i_inv2 && write_valid && write_index == i_inv2_index &&
      write_tag == i_inv2_tag;
  wire inv2_old = i_inv2 && i_valid[i_inv2_index] && i_inv2_tag_match &&
      !(write_valid && write_index == i_inv2_index && write_tag != i_inv2_tag);
  always_comb begin
    reference_probe = '0;
    reference = i_valid;
    if (write_valid) reference[write_index] = 1'b1;
    if (inv_fill || inv_old) reference[i_inv_index] = 1'b0;
    if (inv2_fill || inv2_old) reference[i_inv2_index] = 1'b0;
    if (i_line)
      for (int k = 0; k < 4; k++) reference[{i_line_index, 2'(k)}] = 1'b0;
    if (i_block)
      for (int entry = 0; entry < DEPTH; entry++) begin
        reference_probe = IndexWidth'(entry);
        if ((reference_probe >> 3) == (i_block_index >> 3))
          reference[entry] = 1'b0;
      end
  end
`ifdef FORMAL
  always_comb
`else
  always @(posedge i_clk)
`endif
  begin
    p_valid_exact : assert (o_next == reference);
  end
`endif
endmodule
