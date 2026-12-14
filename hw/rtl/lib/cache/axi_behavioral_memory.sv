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
 * Simulation-only AXI4 memory for single-beat line transactions. Reads and
 * writes each have NUM_SLOTS execution slots. LATENCY_JITTER adds deterministic
 * LFSR latency variation to expose completion-order races.
 *
 * With REORDER=0 each channel completes in issue order: the oldest pending
 * transaction responds first, even if a younger one's latency elapsed
 * earlier. With REORDER=1 the oldest transaction whose latency has elapsed
 * completes, and each gets an extra 0..7 cycles from the LFSR, so different
 * ids overtake each other, as a real controller may and the cache hierarchy
 * must tolerate. This is the FROST line profile: a single owner per id
 * across both directions, from AW or AR acceptance until B or R transfers.
 * Each transaction performs its memory access at completion.
 *
 * MEM_BYTES bounds the dense array and must contain whole lines. Speculative
 * reads beyond the array return zero and warn up to eight times. A strobed
 * write there fails simulation. Increase DDR_MODEL_BYTES at the frost top
 * for larger working sets. Both sparse modes use full-width word indices.
 *
 * Storage is word-granular, so $readmemh loads sw_ddr.mem directly: the same
 * objcopy -O verilog --verilog-data-width 4 format as sw.mem, emitted
 * region-relative (file offset 0 is the cached region base). AXI addresses
 * are region-relative too, because the bridge subtracts the base. Like DDR on
 * hardware, the array keeps its contents across CPU resets; the caches
 * invalidate on reset, so after a reset the CPU sees the array's contents
 * rather than stale lines.
 *
 * TestRIG builds (FROST_RVFI_DII, see hw/sim/frost_rvfi_dii.sv) instead keep
 * a sparse array that reads zero where nothing was written and clears on
 * reset, since every test starts from zeroed memory; they do not load an
 * image. FROST_WIDE_DDR_TEST enables the sparse array to check configured
 * DDR apertures without allocating an enormous simulation array. Wide tests
 * retain the normal image loading
 * and reset persistence unless FROST_RVFI_DII is also defined. Neither
 * sparse mode represents production DDR hardware.
 */
module axi_behavioral_memory #(
    parameter int unsigned LINE_BYTES = 32,
    parameter int unsigned AXI_ADDR_WIDTH = 32,
    parameter int unsigned MEM_BYTES = 64 * 1024 * 1024,
    parameter int unsigned ID_BITS = 4,
    parameter int unsigned LATENCY = 30,  // cycles from AR (or AW+W) to R (or B)
    // Add 0..LATENCY_JITTER cycles from the free-running LFSR, plus REORDER's
    // spread. The total latency is 16 bits; 0 disables this jitter term.
    parameter int unsigned LATENCY_JITTER = 0,
    // 1 = complete transactions out of issue order across ids (see header).
    parameter int unsigned REORDER = 0,
    parameter int unsigned NUM_SLOTS = 8,
    parameter bit [15:0] JITTER_SEED = 16'hACE1,
    parameter bit USE_INIT_FILE = 1'b0,
    parameter bit [8*64-1:0] INIT_FILE = "sw_ddr.mem"
) (
    input logic i_clk,
    input logic i_rst,

    // AXI4 slave (single-beat bursts only).
    input  logic                      i_axi_awvalid,
    output logic                      o_axi_awready,
    input  logic [       ID_BITS-1:0] i_axi_awid,
    input  logic [AXI_ADDR_WIDTH-1:0] i_axi_awaddr,
    input  logic [               7:0] i_axi_awlen,
    input  logic                      i_axi_wvalid,
    output logic                      o_axi_wready,
    input  logic [  LINE_BYTES*8-1:0] i_axi_wdata,
    input  logic [    LINE_BYTES-1:0] i_axi_wstrb,
    output logic                      o_axi_bvalid,
    input  logic                      i_axi_bready,
    output logic [       ID_BITS-1:0] o_axi_bid,
    output logic [               1:0] o_axi_bresp,
    input  logic                      i_axi_arvalid,
    output logic                      o_axi_arready,
    input  logic [       ID_BITS-1:0] i_axi_arid,
    input  logic [AXI_ADDR_WIDTH-1:0] i_axi_araddr,
    input  logic [               7:0] i_axi_arlen,
    output logic                      o_axi_rvalid,
    input  logic                      i_axi_rready,
    output logic [       ID_BITS-1:0] o_axi_rid,
    output logic [  LINE_BYTES*8-1:0] o_axi_rdata,
    output logic [               1:0] o_axi_rresp,
    output logic                      o_axi_rlast
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;

  initial begin
    if (LINE_BYTES < 4 || (LINE_BYTES & (LINE_BYTES - 1)) != 0)
      $fatal(1, "axi_behavioral_memory: LINE_BYTES must be a power of two >= 4");
    if (MEM_BYTES < LINE_BYTES || MEM_BYTES % LINE_BYTES != 0)
      $fatal(1, "axi_behavioral_memory: MEM_BYTES must contain a positive whole number of lines");
  end
`endif

  localparam int unsigned NumWords = MEM_BYTES / 4;
  localparam int unsigned WordsPerLine = LINE_BYTES / 4;
  localparam int unsigned SlotBits = (NUM_SLOTS > 1) ? $clog2(NUM_SLOTS) : 1;
  localparam int unsigned OrderBits = SlotBits + 1;  // issue sequence numbers

`ifdef FROST_RVFI_DII
  `define FROST_SPARSE_DDR_MEMORY
`endif
`ifdef FROST_WIDE_DDR_TEST
  `define FROST_SPARSE_DDR_MEMORY
`endif
`ifdef FROST_SPARSE_DDR_MEMORY
  bit [31:0] memory[longint unsigned];
  // A completing write is staged on the rising edge and applied on the
  // falling edge, so a read completing on the same rising edge still sees the
  // old data, as with the dense array's nonblocking write.
  logic dii_write_valid_q;
  logic [AXI_ADDR_WIDTH-1:0] dii_write_addr_q;
  logic [LINE_BYTES*8-1:0] dii_write_data_q;
  logic [LINE_BYTES-1:0] dii_write_strb_q;
`else
  localparam int unsigned WordIndexBits = (NumWords > 1) ? $clog2(NumWords) : 1;
  logic [31:0] memory[NumWords];

  // Check the entire line at the original width before indexing the array.
  function automatic logic in_range(input logic [AXI_ADDR_WIDTH-1:0] addr);
    in_range = 64'(addr) <= 64'(MEM_BYTES) - 64'(LINE_BYTES);
  endfunction
`endif

`ifndef YOSYS
`ifndef FROST_RVFI_DII
`ifndef SYNTHESIS
  logic sim_load_image = 1'b0;
  always @(posedge sim_load_image) if (USE_INIT_FILE) $readmemh(INIT_FILE, memory);
`endif
  // Image load, simulation only: Yosys cannot elaborate $fopen, and this
  // module is never instantiated in a synthesized configuration.
  initial begin
    if (USE_INIT_FILE) begin
      // Skip loading when the build supplies no DDR image.
      int init_fd;
      init_fd = $fopen(string'(INIT_FILE), "r");
      if (init_fd != 0) begin
        $fclose(init_fd);
        $readmemh(INIT_FILE, memory);
      end
    end
  end
`endif
`endif

  // Whole-system cocotb runs supply the job's DDR draw at process startup.
`ifdef FROST_RUNTIME_DDR
  // Keep simulator option parsing out of the memory's coverage report.
  /* verilator coverage_off */
  int unsigned latency = LATENCY;
  int unsigned latency_jitter = LATENCY_JITTER;
  int unsigned reorder = REORDER;
  initial begin
    void'($value$plusargs("DDR_MODEL_LATENCY=%d", latency));
    void'($value$plusargs("DDR_MODEL_LATENCY_JITTER=%d", latency_jitter));
    void'($value$plusargs("DDR_MODEL_REORDER=%d", reorder));
  end
  /* verilator coverage_on */
`define FROST_AXI_LATENCY latency
`define FROST_AXI_JITTER latency_jitter
`define FROST_AXI_REORDER reorder
`else
`define FROST_AXI_LATENCY LATENCY
`define FROST_AXI_JITTER LATENCY_JITTER
`define FROST_AXI_REORDER REORDER
`endif

  // ---- Latency jitter LFSR (free-running; see LATENCY_JITTER / REORDER) ------
  logic [15:0] jitter_lfsr_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      jitter_lfsr_q <= JITTER_SEED == 16'h0 ? 16'hACE1 : JITTER_SEED;
    end else begin
      jitter_lfsr_q <= {
        jitter_lfsr_q[14:0],
        jitter_lfsr_q[15] ^ jitter_lfsr_q[13] ^ jitter_lfsr_q[12] ^ jitter_lfsr_q[10]
      };
    end
  end
  // REORDER adds 0..7 cycles from the high LFSR bits. Start the countdown
  // one below the total, since selection first runs after slot allocation.
  logic [15:0] total_latency, new_latency;
  assign total_latency = 16'(`FROST_AXI_LATENCY) +
      16'(32'(jitter_lfsr_q) % (`FROST_AXI_JITTER + 1)) +
      ((`FROST_AXI_REORDER != 0) ? 16'(jitter_lfsr_q[15:13]) : 16'd0);
  assign new_latency = (total_latency == 16'd0) ? 16'd0 : total_latency - 16'd1;

  // ---- Pending-transaction slots ----------------------------------------------
  // Reads: allocated at AR. Writes: AW and W are paired in arrival order
  // (AXI keeps W beats in AW order for one master). Each slot counts its
  // latency down; a slot with count 0 is ready. Per-field arrays rather than
  // an array of structs: Yosys, which also parses this file, cannot index a
  // struct array with a variable.
  logic [NUM_SLOTS-1:0] rd_valid_q, wr_valid_q;
  logic [ID_BITS-1:0] rd_id_q[NUM_SLOTS], wr_id_q[NUM_SLOTS];
  logic [AXI_ADDR_WIDTH-1:0] rd_addr_q[NUM_SLOTS], wr_addr_q[NUM_SLOTS];
  logic [15:0] rd_lat_q[NUM_SLOTS], wr_lat_q[NUM_SLOTS];
  logic [OrderBits-1:0] rd_order_q[NUM_SLOTS], wr_order_q[NUM_SLOTS];
  logic [LINE_BYTES*8-1:0] wr_data_q[NUM_SLOTS];
  logic [  LINE_BYTES-1:0] wr_strb_q[NUM_SLOTS];

  // AW / W arrival queues (at most NUM_SLOTS each) paired into write slots.
  logic [NUM_SLOTS-1:0] aw_q_valid, w_q_valid;
  logic [ID_BITS-1:0] aw_q_id[NUM_SLOTS];
  logic [AXI_ADDR_WIDTH-1:0] aw_q_addr[NUM_SLOTS];
  logic [LINE_BYTES*8-1:0] w_q_data[NUM_SLOTS];
  logic [LINE_BYTES-1:0] w_q_strb[NUM_SLOTS];

  logic [OrderBits-1:0] rd_seq_q, wr_seq_q;  // next issue sequence numbers

  // Free-slot / queue bookkeeping (combinational scans; sim only).
  logic rd_free, wr_free;
  logic [SlotBits-1:0] rd_free_idx, wr_free_idx;
  logic aw_q_full, w_q_full;
  always_comb begin
    rd_free = 1'b0;
    rd_free_idx = '0;
    for (int s = int'(NUM_SLOTS) - 1; s >= 0; s--) begin
      if (!rd_valid_q[s]) begin
        rd_free = 1'b1;
        rd_free_idx = SlotBits'(s);
      end
    end
    wr_free = 1'b0;
    wr_free_idx = '0;
    for (int s = int'(NUM_SLOTS) - 1; s >= 0; s--) begin
      if (!wr_valid_q[s]) begin
        wr_free = 1'b1;
        wr_free_idx = SlotBits'(s);
      end
    end
    aw_q_full = &aw_q_valid;
    w_q_full  = &w_q_valid;
  end

  assign o_axi_arready = rd_free;
  assign o_axi_awready = !aw_q_full;
  assign o_axi_wready  = !w_q_full;

  // Completion selection. A slot's age is its sequence number minus the next
  // sequence number, wrapped to OrderBits, which is smallest for the oldest
  // pending slot. REORDER=0 completes only the oldest pending slot (once its
  // latency has elapsed); REORDER=1 completes the oldest slot whose latency
  // has elapsed, so a younger transaction overtakes a slower older one.
  function automatic logic [OrderBits-1:0] age_of(input logic [OrderBits-1:0] order,
                                                  input logic [OrderBits-1:0] next_seq);
    age_of = order - next_seq;
  endfunction

  logic rd_pick_valid, wr_pick_valid;
  logic [SlotBits-1:0] rd_pick, wr_pick;
  always_comb begin
    logic [OrderBits-1:0] best_age;
    logic [SlotBits-1:0] oldest;
    logic found;

    // Reads: the oldest pending slot, then the pick.
    found = 1'b0;
    best_age = '1;
    oldest = '0;
    for (int s = 0; s < int'(NUM_SLOTS); s++) begin
      if (rd_valid_q[s] && (!found || age_of(rd_order_q[s], rd_seq_q) < best_age)) begin
        found = 1'b1;
        best_age = age_of(rd_order_q[s], rd_seq_q);
        oldest = SlotBits'(s);
      end
    end
    rd_pick_valid = 1'b0;
    rd_pick = '0;
    if (`FROST_AXI_REORDER == 0) begin
      if (found && rd_lat_q[oldest] == 16'd0) begin
        rd_pick_valid = 1'b1;
        rd_pick = oldest;
      end
    end else begin
      found = 1'b0;
      best_age = '1;
      for (int s = 0; s < int'(NUM_SLOTS); s++) begin
        if (rd_valid_q[s] && rd_lat_q[s] == 16'd0 && (!found || age_of(
                rd_order_q[s], rd_seq_q
            ) < best_age)) begin
          found = 1'b1;
          best_age = age_of(rd_order_q[s], rd_seq_q);
          rd_pick = SlotBits'(s);
          rd_pick_valid = 1'b1;
        end
      end
    end

    // Writes: likewise.
    found = 1'b0;
    best_age = '1;
    oldest = '0;
    for (int s = 0; s < int'(NUM_SLOTS); s++) begin
      if (wr_valid_q[s] && (!found || age_of(wr_order_q[s], wr_seq_q) < best_age)) begin
        found = 1'b1;
        best_age = age_of(wr_order_q[s], wr_seq_q);
        oldest = SlotBits'(s);
      end
    end
    wr_pick_valid = 1'b0;
    wr_pick = '0;
    if (`FROST_AXI_REORDER == 0) begin
      if (found && wr_lat_q[oldest] == 16'd0) begin
        wr_pick_valid = 1'b1;
        wr_pick = oldest;
      end
    end else begin
      found = 1'b0;
      best_age = '1;
      for (int s = 0; s < int'(NUM_SLOTS); s++) begin
        if (wr_valid_q[s] && wr_lat_q[s] == 16'd0 && (!found || age_of(
                wr_order_q[s], wr_seq_q
            ) < best_age)) begin
          found = 1'b1;
          best_age = age_of(wr_order_q[s], wr_seq_q);
          wr_pick = SlotBits'(s);
          wr_pick_valid = 1'b1;
        end
      end
    end
  end

`ifdef FROST_SPARSE_DDR_MEMORY
  always @(negedge i_clk) begin
    if (i_rst) begin
`ifdef FROST_RVFI_DII
      memory.delete();
`endif
    end else if (dii_write_valid_q) begin
      for (int unsigned w = 0; w < WordsPerLine; w++) begin
        longint unsigned word_index;
        bit [31:0] word;
        word_index = (64'(dii_write_addr_q) >> 2) + 64'(w);
        word = memory.exists(word_index) ? memory[word_index] : '0;
        for (int unsigned b = 0; b < 4; b++) begin
          if (dii_write_strb_q[w*4+b]) word[b*8+:8] = dii_write_data_q[(w*32)+(b*8)+:8];
        end
        memory[word_index] = word;
      end
    end
  end
`endif

  // ---- Read channel -------------------------------------------------------------
  // Data is read at completion time (the cycle R is first presented) and held
  // while the master withholds rready.
  logic r_presenting_q;
  logic [SlotBits-1:0] r_slot_q;
  logic [LINE_BYTES*8-1:0] rdata_q;

  assign o_axi_rvalid = r_presenting_q;
  assign o_axi_rid    = rd_id_q[r_slot_q];
  assign o_axi_rdata  = rdata_q;
  assign o_axi_rlast  = 1'b1;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      rd_valid_q     <= '0;
      rd_seq_q       <= '0;
      r_presenting_q <= 1'b0;
    end else begin
      for (int s = 0; s < int'(NUM_SLOTS); s++) begin
        if (rd_valid_q[s] && rd_lat_q[s] != 16'd0) rd_lat_q[s] <= rd_lat_q[s] - 1'b1;
      end
      if (i_axi_arvalid && o_axi_arready) begin
        rd_valid_q[rd_free_idx] <= 1'b1;
        rd_id_q[rd_free_idx]    <= i_axi_arid;
        rd_addr_q[rd_free_idx]  <= i_axi_araddr;
        rd_lat_q[rd_free_idx]   <= new_latency;
        rd_order_q[rd_free_idx] <= rd_seq_q;
        rd_seq_q                <= rd_seq_q + 1'b1;
      end
      // Present / complete.
      if (r_presenting_q) begin
        if (i_axi_rready) begin
          rd_valid_q[r_slot_q] <= 1'b0;
          r_presenting_q       <= 1'b0;
        end
      end else if (rd_pick_valid) begin
        for (int unsigned w = 0; w < WordsPerLine; w++) begin
`ifdef FROST_SPARSE_DDR_MEMORY
          rdata_q[w*32+:32] <= memory[(64'(rd_addr_q[rd_pick])>>2)+64'(w)];
`else
          // A wrong-path read outside the dense array has no backing bytes.
          rdata_q[w*32+:32] <= in_range(rd_addr_q[rd_pick]) ?
              memory[WordIndexBits'((rd_addr_q[rd_pick] >> 2) + AXI_ADDR_WIDTH'(w))] : '0;
`endif
        end
        r_slot_q       <= rd_pick;
        r_presenting_q <= 1'b1;
      end
    end
  end

  // ---- Write channel ------------------------------------------------------------
  logic b_presenting_q;
  logic [SlotBits-1:0] b_slot_q;

  assign o_axi_bvalid = b_presenting_q;
  assign o_axi_bid    = wr_id_q[b_slot_q];

  // ---- Error injection ----------------------------------------------------------
  // For tests of the error path, +axi_rd_error_addr=<hex> and
  // +axi_wr_error_addr=<hex> make every read or write of the line holding
  // that region-relative address answer SLVERR. The access itself still
  // happens. Simulation only; elsewhere every response is OKAY.
  logic rd_error_line, wr_error_line;
`ifndef SYNTHESIS
`ifndef FORMAL
  bit rd_error_armed, wr_error_armed;
  logic [AXI_ADDR_WIDTH-1:0] rd_error_addr, wr_error_addr;
  initial begin
    rd_error_armed = $value$plusargs("axi_rd_error_addr=%h", rd_error_addr) != 0;
    wr_error_armed = $value$plusargs("axi_wr_error_addr=%h", wr_error_addr) != 0;
  end
  assign rd_error_line = rd_error_armed &&
      (rd_addr_q[r_slot_q] / AXI_ADDR_WIDTH'(LINE_BYTES) ==
       rd_error_addr / AXI_ADDR_WIDTH'(LINE_BYTES));
  assign wr_error_line = wr_error_armed &&
      (wr_addr_q[b_slot_q] / AXI_ADDR_WIDTH'(LINE_BYTES) ==
       wr_error_addr / AXI_ADDR_WIDTH'(LINE_BYTES));
`else
  assign rd_error_line = 1'b0;
  assign wr_error_line = 1'b0;
`endif
`else
  assign rd_error_line = 1'b0;
  assign wr_error_line = 1'b0;
`endif
  assign o_axi_rresp = rd_error_line ? 2'b10 : 2'b00;
  assign o_axi_bresp = wr_error_line ? 2'b10 : 2'b00;

  // Pairing: the oldest AW with the oldest W. Each side's head is the queue
  // head when the queue is non-empty, otherwise the beat arriving this cycle.
  // An AW and a W presented together therefore form their slot at once,
  // without a trip through the queues. A beat consumed as a head is not
  // queued.
  logic aw_head_valid, w_head_valid, aw_head_live, w_head_live;
  logic [ID_BITS-1:0] aw_head_id;
  logic [AXI_ADDR_WIDTH-1:0] aw_head_addr;
  logic [LINE_BYTES*8-1:0] w_head_data;
  logic [LINE_BYTES-1:0] w_head_strb;
  assign aw_head_live  = !aw_q_valid[0] && i_axi_awvalid && o_axi_awready;
  assign w_head_live   = !w_q_valid[0] && i_axi_wvalid && o_axi_wready;
  assign aw_head_valid = aw_q_valid[0] || aw_head_live;
  assign w_head_valid  = w_q_valid[0] || w_head_live;
  assign aw_head_id    = aw_q_valid[0] ? aw_q_id[0] : i_axi_awid;
  assign aw_head_addr  = aw_q_valid[0] ? aw_q_addr[0] : i_axi_awaddr;
  assign w_head_data   = w_q_valid[0] ? w_q_data[0] : i_axi_wdata;
  assign w_head_strb   = w_q_valid[0] ? w_q_strb[0] : i_axi_wstrb;
  logic pair_ready;
  assign pair_ready = aw_head_valid && w_head_valid && wr_free;
  // Queue pops happen only when the head came from the queue.
  logic aw_pop, w_pop, aw_push, w_push;
  assign aw_pop  = pair_ready && aw_q_valid[0];
  assign w_pop   = pair_ready && w_q_valid[0];
  assign aw_push = i_axi_awvalid && o_axi_awready && !(pair_ready && aw_head_live);
  assign w_push  = i_axi_wvalid && o_axi_wready && !(pair_ready && w_head_live);

  // Next queue occupancy and the push positions (first free index after the
  // pop; the queues are packed from index 0).
  logic [NUM_SLOTS-1:0] aw_q_valid_d, w_q_valid_d;
  logic [SlotBits-1:0] aw_push_idx, w_push_idx;
  always_comb begin
    logic [NUM_SLOTS-1:0] aw_v, w_v;
    aw_v = aw_pop ? (aw_q_valid >> 1) : aw_q_valid;
    w_v = w_pop ? (w_q_valid >> 1) : w_q_valid;
    aw_push_idx = '0;
    w_push_idx = '0;
    for (int k = int'(NUM_SLOTS) - 1; k >= 0; k--) begin
      if (!aw_v[k]) aw_push_idx = SlotBits'(k);
      if (!w_v[k]) w_push_idx = SlotBits'(k);
    end
    if (aw_push) aw_v[aw_push_idx] = 1'b1;
    if (w_push) w_v[w_push_idx] = 1'b1;
    aw_q_valid_d = aw_v;
    w_q_valid_d  = w_v;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      wr_valid_q     <= '0;
      aw_q_valid     <= '0;
      w_q_valid      <= '0;
      wr_seq_q       <= '0;
      b_presenting_q <= 1'b0;
`ifdef FROST_SPARSE_DDR_MEMORY
      dii_write_valid_q <= 1'b0;
`endif
    end else begin
`ifdef FROST_SPARSE_DDR_MEMORY
      dii_write_valid_q <= 1'b0;
`endif
      for (int s = 0; s < int'(NUM_SLOTS); s++) begin
        if (wr_valid_q[s] && wr_lat_q[s] != 16'd0) wr_lat_q[s] <= wr_lat_q[s] - 1'b1;
      end

      // AW / W queues: shift-register FIFOs, sim only, depth NUM_SLOTS. The
      // pop shifts the data down and the push lands at the post-pop free
      // position computed above, so the queues stay packed from index 0.
      if (aw_pop) begin
        for (int k = 0; k < int'(NUM_SLOTS) - 1; k++) begin
          aw_q_id[k]   <= aw_q_id[k+1];
          aw_q_addr[k] <= aw_q_addr[k+1];
        end
      end
      if (w_pop) begin
        for (int k = 0; k < int'(NUM_SLOTS) - 1; k++) begin
          w_q_data[k] <= w_q_data[k+1];
          w_q_strb[k] <= w_q_strb[k+1];
        end
      end
      if (aw_push) begin
        aw_q_id[aw_push_idx]   <= i_axi_awid;
        aw_q_addr[aw_push_idx] <= i_axi_awaddr;
      end
      if (w_push) begin
        w_q_data[w_push_idx] <= i_axi_wdata;
        w_q_strb[w_push_idx] <= i_axi_wstrb;
      end
      aw_q_valid <= aw_q_valid_d;
      w_q_valid  <= w_q_valid_d;

      // Form a write slot from the two heads.
      if (pair_ready) begin
        wr_valid_q[wr_free_idx] <= 1'b1;
        wr_id_q[wr_free_idx]    <= aw_head_id;
        wr_addr_q[wr_free_idx]  <= aw_head_addr;
        wr_data_q[wr_free_idx]  <= w_head_data;
        wr_strb_q[wr_free_idx]  <= w_head_strb;
        wr_lat_q[wr_free_idx]   <= new_latency;
        wr_order_q[wr_free_idx] <= wr_seq_q;
        wr_seq_q                <= wr_seq_q + 1'b1;
      end

      // Present / complete: perform the strobed write at completion time.
      if (b_presenting_q) begin
        if (i_axi_bready) begin
          wr_valid_q[b_slot_q] <= 1'b0;
          b_presenting_q       <= 1'b0;
        end
      end else if (wr_pick_valid) begin
`ifdef FROST_SPARSE_DDR_MEMORY
        dii_write_valid_q <= 1'b1;
        dii_write_addr_q  <= wr_addr_q[wr_pick];
        dii_write_data_q  <= wr_data_q[wr_pick];
        dii_write_strb_q  <= wr_strb_q[wr_pick];
`else
        for (int unsigned w = 0; w < WordsPerLine; w++) begin
          for (int unsigned b = 0; b < 4; b++) begin
            if (in_range(wr_addr_q[wr_pick]) && wr_strb_q[wr_pick][w*4+b]) begin
              memory[WordIndexBits'((wr_addr_q[wr_pick] >> 2) + AXI_ADDR_WIDTH'(w))][b*8+:8] <=
                  wr_data_q[wr_pick][(w*32)+(b*8)+:8];
            end
          end
        end
`endif
        b_slot_q       <= wr_pick;
        b_presenting_q <= 1'b1;
      end
    end
  end

`ifndef SYNTHESIS
  // Dump both channels if AR remains blocked for 1024 cycles.
  int unsigned ar_stall_cnt;
  always_ff @(posedge i_clk) begin
    if (!reset_seen_q || i_rst || !(i_axi_arvalid && !o_axi_arready)) begin
      ar_stall_cnt <= 0;
    end else begin
      ar_stall_cnt <= ar_stall_cnt + 1;
      if (ar_stall_cnt == 1024) begin
        $display("axi_behavioral_memory AR STALL: r_presenting=%0d rready=%0d rd_seq=%0d",
                 r_presenting_q, i_axi_rready, rd_seq_q);
        for (int s = 0; s < int'(NUM_SLOTS); s++)
        $display(
            "  rd[%0d]: v=%0d id=%0d addr=%h lat=%0d order=%0d",
            s,
            rd_valid_q[s],
            rd_id_q[s],
            rd_addr_q[s],
            rd_lat_q[s],
            rd_order_q[s]
        );
        for (int s = 0; s < int'(NUM_SLOTS); s++)
        $display(
            "  wr[%0d]: v=%0d id=%0d aw_q=%0d w_q=%0d",
            s,
            wr_valid_q[s],
            wr_id_q[s],
            aw_q_valid[s],
            w_q_valid[s]
        );
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("axi_behavioral_memory: AR stalled for 1024 cycles");
      end
    end
  end

  // The endpoint also checks the reduced bus when exercised standalone.
  // A live AW may be waiting for W, executing, or presenting a stalled B.
  // Refuse reuse even on the edge that retires the previous owner.
  logic [(1<<ID_BITS)-1:0] read_owners_q, write_owners_q;
  wire aw_fire = i_axi_awvalid && o_axi_awready;
  wire ar_fire = i_axi_arvalid && o_axi_arready;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      read_owners_q  <= '0;
      write_owners_q <= '0;
    end else if (reset_seen_q) begin
      if (aw_fire) begin
        if (write_owners_q[i_axi_awid] || read_owners_q[i_axi_awid] ||
            (ar_fire && i_axi_arid == i_axi_awid))
          $error("axi_behavioral_memory: AW reuses live id %0d", i_axi_awid);
        write_owners_q[i_axi_awid] <= 1'b1;
      end
      if (ar_fire) begin
        if (read_owners_q[i_axi_arid] || write_owners_q[i_axi_arid])
          $error("axi_behavioral_memory: AR reuses live id %0d", i_axi_arid);
        read_owners_q[i_axi_arid] <= 1'b1;
      end
      if (o_axi_bvalid && i_axi_bready) write_owners_q[o_axi_bid] <= 1'b0;
      if (o_axi_rvalid && i_axi_rready) read_owners_q[o_axi_rid] <= 1'b0;
    end
  end

`ifndef FROST_SPARSE_DDR_MEMORY
  // The warning limit applies only to speculative reads. Count writes at
  // AW/W pairing so either arrival order and a zero strobe work identically.
  // Neither count is cleared by a CPU reset.
  int unsigned oob_warnings = 0;
  longint unsigned oob_writes = 0;
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      if (ar_fire && !in_range(i_axi_araddr) && oob_warnings < 8) begin
        $display("WARNING: axi_behavioral_memory: read 0x%08x beyond modeled %0d bytes",
                 i_axi_araddr, MEM_BYTES);
        oob_warnings <= oob_warnings + 1;
      end
      if (pair_ready && |w_head_strb && !in_range(aw_head_addr)) begin
        oob_writes <= oob_writes + 1;
        $error("axi_behavioral_memory: strobed write 0x%08x beyond modeled %0d bytes (id %0d)",
               aw_head_addr, MEM_BYTES, aw_head_id);
      end
    end
  end
  final begin
    if (oob_writes != 0)
      $error("axi_behavioral_memory: %0d out-of-range strobed writes", oob_writes);
  end
`endif

  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      if (i_axi_awvalid && o_axi_awready && i_axi_awlen != 8'd0)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("axi_behavioral_memory: only single-beat write bursts supported");
      if (i_axi_arvalid && o_axi_arready && i_axi_arlen != 8'd0)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("axi_behavioral_memory: only single-beat read bursts supported");
      if (i_axi_awvalid && i_axi_awaddr % AXI_ADDR_WIDTH'(LINE_BYTES) != 0)
        $error("axi_behavioral_memory: unaligned AW 0x%h", i_axi_awaddr);
      if (i_axi_arvalid && i_axi_araddr % AXI_ADDR_WIDTH'(LINE_BYTES) != 0)
        $error("axi_behavioral_memory: unaligned AR 0x%h", i_axi_araddr);
      // Also check the execution slots independently of the bus history.
      if (i_axi_arvalid && o_axi_arready) begin
        for (int s = 0; s < int'(NUM_SLOTS); s++) begin
          if (rd_valid_q[s] && rd_id_q[s] == i_axi_arid)
`ifdef FROST_SIM_ASSERTIONS
            assert (1'b0) else
`endif
            $error("axi_behavioral_memory: duplicate read id %0d in flight", i_axi_arid);
        end
      end
      if (pair_ready) begin
        for (int s = 0; s < int'(NUM_SLOTS); s++) begin
          if (wr_valid_q[s] && wr_id_q[s] == aw_head_id)
`ifdef FROST_SIM_ASSERTIONS
            assert (1'b0) else
`endif
            $error("axi_behavioral_memory: duplicate write id %0d in flight", aw_head_id);
        end
      end
    end
  end
`endif

`undef FROST_AXI_LATENCY
`undef FROST_AXI_JITTER
`undef FROST_AXI_REORDER
endmodule : axi_behavioral_memory
`ifdef FROST_SPARSE_DDR_MEMORY
`undef FROST_SPARSE_DDR_MEMORY
`endif
