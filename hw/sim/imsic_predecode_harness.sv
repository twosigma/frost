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

// Compare registered predecode with binary decode on the same file inputs.
// Index the outputs by 2 * level + predecoded, machine level first.
module imsic_predecode_harness (
    input logic i_clk,
    input logic i_rst,
    input logic [1:0][7:0] i_select,
    input logic [1:0] i_valid,
    input logic [1:0] i_write,
    input logic [1:0] i_claim,
    input logic [10:0] i_id,
    input logic [63:0] i_data,
    output logic [1:0][7:0] o_select,
    output logic [1:0][3:0] o_select_mask,
    output logic [1:0] o_valid,
    output logic [10:0] o_id,
    output logic [1:0][63:0] o_msi_mask,
    output logic [3:0][63:0] o_read,
    output logic [3:0][31:0] o_top,
    output logic [3:0] o_illegal,
    output logic [3:0] o_line
);
  always_ff @(posedge i_clk) begin
    o_select <= i_select;
    o_valid <= i_valid;
    o_id <= i_id;
    for (int level = 0; level < 2; level++) begin
      o_select_mask[level] <= {
        i_select[level] == 8'hc0,
        i_select[level] == 8'h80,
        i_select[level] == 8'h72,
        i_select[level] == 8'h70
      };
      o_msi_mask[level] <= i_valid[level] && i_id != 0 ? (64'd1 << i_id) : '0;
    end
  end

  for (genvar level = 0; level < 2; level++) begin : gen_level
    for (genvar p = 0; p < 2; p++) begin : gen_decode
      localparam int K = 2 * level + p;
      imsic_file #(
          .NUM_IDS(63),
          .PREDECODED_SELECT(p == 1),
          .PREDECODED_MSI(p == 1)
      ) file_inst (
          .i_clk,
          .i_rst,
          .i_msi_valid(o_valid[level]),
          .i_msi_id(o_id),
          .i_msi_onehot(o_msi_mask[level]),
          .i_iselect(o_select[level]),
          .i_select_onehot(o_select_mask[level]),
          .o_ireg(o_read[K]),
          .o_ireg_illegal(o_illegal[K]),
          .i_ireg_we(i_write[level]),
          .i_ireg_keep('0),
          .i_ireg_set(i_data),
          .o_topei(o_top[K]),
          .i_topei_claim(i_claim[level]),
          .i_aplic_eip(1'b0),
          .o_eip(o_line[K])
      );
    end
  end
endmodule
