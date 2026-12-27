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

// Watch both allocation lanes at their source. The downstream station
// router can suppress each valid, and SQ allocation needs a valid station
// request. A partial flush reserves the following edge to rebuild the tail.
module tomasulo_pullback_formal (
    input logic i_clk,
    i_rst,
    flush_en,
    flush_all,
    input logic restore,
    save,
    input logic early,
    committed,
    redirect,
    offer,
    first,
    second
);
  logic seen = 0;
  logic after;
  logic recovering;
  wire  quiet = !first && !second;
  always_ff @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1;
    if (i_rst || flush_en || flush_all) recovering <= 0;
    else if (after) recovering <= 1;
    after <= !i_rst && flush_en && !flush_all;
    // A new full flush can arrive on the edge that clears the pending
    // bit. It does not release the pre-edge allocation exclusion.
    if (seen && after) p_rebuild : assert (quiet);
    if (seen && !i_rst) begin
      if (restore) p_restore : assert (!save && quiet && !flush_all);
      if (flush_all) p_full : assert (!save && !restore);
      c_restore : cover (restore && committed);
      c_fresh : cover (!flush_en && !flush_all && save);
      if (flush_en && !flush_all) p_cut : assert (quiet);
      if (committed) p_kill : assert (redirect);
      c_early : cover (after && !flush_all && $past(early && !committed));
      c_commit : cover (after && !flush_all && $past(offer && committed));
      c_pair : cover (!flush_all && !flush_en && first && second);
      c_return : cover (recovering && !flush_en && !flush_all && (first || second));
    end
  end
endmodule

bind cpu_ooo tomasulo_pullback_formal pullback (
    .i_clk,
    .i_rst,
    .flush_en,
    .flush_all,
    .restore(checkpoint_restore),
    .save(checkpoint_save),
    .early(early_backend_recovery_pending),
    .committed(mispredict_recovery_pending),
    .redirect(dispatch_flush),
    .offer(id_valid_preflush),
    .first(mem_rs_dispatch.valid),
    .second(mem_rs_dispatch_2.valid)
);
