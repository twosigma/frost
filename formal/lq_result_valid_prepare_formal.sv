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

// i_valid is the buffered result bitmap. The parent separately checks the
// response owner and suppresses acceptance of dropped and flushed reads.
module lq_result_valid_prepare_formal;
  localparam int unsigned Depth = riscv_pkg::LqDepth;
  localparam int unsigned Idx   = $clog2(Depth);

  (* anyseq *) logic i_flush_all, i_flush_en, i_cdb_valid, i_result_accepted;
  (* anyseq *) logic i_issue_cdb_found, i_misaligned, i_forward, i_hit_eligible;
  (* anyseq *) logic i_response_error, i_issued_amo, i_amo_done;
  (* anyseq *) logic [Idx-1:0] i_check_idx, i_issued_idx, i_amo_idx;
  (* anyseq *) logic [Depth-1:0] i_valid, first_room, second_room;
  (* anyseq *) logic response, hit, accept, alloc, alloc_2;

  logic [3:0][Depth-1:0] o_choices;
  logic [1:0][Depth-1:0] o_response_eligible;
  lq_result_valid_prepare #(.DEPTH(Depth)) dut (.*);

  // Build sets of destinations that must wait in RAM. The response choice
  // means a bypass candidate, independently of a beat's actual acceptance.
  wire [Depth-1:0] checked_row = Depth'(1) << i_check_idx;
  wire [Depth-1:0] issued_row = Depth'(1) << i_issued_idx;
  wire [Depth-1:0] written = i_amo_done ? Depth'(1) << i_amo_idx : '0;
  wire occupied = i_issue_cdb_found || (i_cdb_valid && !i_result_accepted);
  wire paused = occupied || i_flush_en;
  wire [3:0][Depth-1:0] choices;
  wire [1:0][Depth-1:0] eligible;
  for (genvar r = 0; r < 2; r++) begin : gen_bypass
    // A queued result, response or address fault precedes a forward. Hit
    // eligibility already excludes faults and flushes in the parent. Check
    // the raw hit pin independently, even outside that input contract.
    wire wait_forward = i_forward && (paused || r != 0 || i_misaligned);
    wire wait_hit = i_hit_eligible && (occupied || r != 0);
    wire wait_read = i_response_error || (!i_issued_amo && (r == 0 || paused));
    assign choices[2*r] = i_flush_all ? '0 : i_valid | written | (wait_forward ? checked_row : '0);
    assign choices[2*r+1] = choices[2*r] | (wait_hit ? checked_row : '0);
    assign eligible[r] = wait_read && !i_flush_all ? issued_row : '0;
  end
  always_comb begin
    assert (o_choices == choices);
    assert (o_response_eligible == eligible);
  end

  // Follow the portable data path through the allocation check. A new generation
  // must start empty even when a completion names the allocated row.
  wire [Depth-1:0] local_done, reply_done, next_valid;
  wire [Depth-1:0] completed = local_done | reply_done;
  for (genvar i = 0; i < Depth; i++) begin : gen_entry
    lq_result_valid_select select_dut (
        .i_choices({o_choices[3][i], o_choices[2][i], o_choices[1][i], o_choices[0][i]}),
        .i_hit(hit),
        .i_response(response),
        .o_completed(local_done[i])
    );
    lq_result_valid_response response_dut (
        .i_local(1'b0),
        .i_eligible({o_response_eligible[1][i], o_response_eligible[0][i]}),
        .i_response(response),
        .i_accept(accept),
        .o_completed(reply_done[i])
    );
    lq_result_valid_allocate allocate_dut (
        .i_completed(completed[i]),
        .i_first_room(first_room[i]),
        .i_second_room(second_room[i]),
        .i_alloc(alloc),
        .i_alloc_2(alloc_2),
        .o_valid(next_valid[i])
    );
  end
  wire [Depth-1:0] buffered = choices[{response, hit}] | (accept ? eligible[response] : '0);
  wire [Depth-1:0] allocated = alloc && alloc_2 ? first_room | second_room :
      alloc || alloc_2 ? first_room : '0;
  always_comb begin
    assert (reply_done == (accept ? eligible[response] : '0));
    assert (completed == buffered);
    assert (next_valid == (buffered & ~allocated));
  end

  wire empty = !i_flush_all && !i_flush_en && i_valid == 0 && !i_amo_done && !i_forward &&
      !i_misaligned && !i_issue_cdb_found && !alloc && !alloc_2;
  wire read_beat = response && !i_issued_amo && !i_response_error;
  always_comb begin
    cover (empty && read_beat && accept && occupied && next_valid == issued_row);
    cover (empty && read_beat && accept && i_cdb_valid && i_result_accepted &&
           hit && i_hit_eligible && i_check_idx != i_issued_idx && next_valid == checked_row);
    cover (empty && read_beat && !accept && occupied && !hit && next_valid == 0);
    cover (empty && !response && accept && i_response_error && i_issued_amo &&
           !hit && next_valid == issued_row);
    cover (empty && !response && accept && !i_response_error && i_issued_amo &&
           !hit && next_valid == 0);
    cover (i_flush_en && !i_flush_all && read_beat && accept && !occupied &&
           !hit && i_valid == 0 && !i_amo_done && !i_forward && next_valid == issued_row);
    cover (i_flush_all && &i_valid && !hit && next_valid == 0);
    cover (i_forward && !i_flush_all && !i_flush_en && occupied && !hit &&
           !accept && !i_amo_done && i_valid == 0 && next_valid == checked_row);
    cover (i_amo_done && !hit && !accept && !i_forward && i_valid == 0 &&
           next_valid == (Depth'(1) << i_amo_idx));
    cover (alloc && alloc_2 && first_room == 1 && second_room == 2 && i_valid == 3 &&
           completed == 3 && next_valid == 0);
  end
endmodule
