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
 * LFSR latency variation to expose completion-order races. In seeded stress
 * mode the first possible transfer is max(1, total delay) edges after slot
 * allocation. Legacy timing adds one edge and a bubble between responses.
 * AR allocates on acceptance. A write allocates when both FIFO heads and
 * a slot are available. Arbitration and backpressure can delay service.
 *
 * With REORDER=0 each channel completes in issue order: the oldest pending
 * transaction responds first, even if a younger one's latency elapsed
 * earlier. With REORDER=1 the oldest transaction whose latency has elapsed
 * completes, and each gets an extra 0..7 cycles from the LFSR, so different
 * ids overtake each other, as a real controller may and the cache hierarchy
 * must tolerate. AXI forbids reordering within one id; the model checks that
 * the bridge never has two transactions of one ID live across the two channels.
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
 * image. FROST_WIDE_DDR_TEST enables that sparse array with full-width
 * address keys to check configured DDR apertures without allocating an
 * enormous simulation array. Wide tests retain the normal image loading
 * and reset persistence unless FROST_RVFI_DII is also defined. Neither
 * sparse mode represents production DDR hardware.
 *
 * With RVY the model also keeps one capability tag for each 16-byte granule,
 * carried on WUSER and RUSER, bit g for the granule at byte 16g of the line
 * that holds the transaction's address. A write gives each granule it writes
 * any byte of the WUSER bit of that granule's place in its line, and leaves
 * the tags of the other granules (the cache_tag_merge rule), so a master
 * that drives WUSER zero clears the tags of what it writes. A read returns
 * the tags of its line, also with an error response: the master, not this
 * model, withholds them then. Tags read zero where nothing was written and
 * are all cleared by i_rst, unlike the data, because a tag that outlived a
 * reset of the caches could describe data it was never stored with.
 */
module axi_behavioral_memory #(
    parameter int unsigned LINE_BYTES = 32,
    parameter int unsigned AXI_ADDR_WIDTH = 32,
    parameter int unsigned MEM_BYTES = 64 * 1024 * 1024,
    parameter int unsigned ID_BITS = 4,
    parameter int unsigned LATENCY = 30,  // base delay from slot allocation
    // Add 0..LATENCY_JITTER cycles from the free-running LFSR, plus REORDER's
    // spread. The total latency is 16 bits; 0 disables this jitter term.
    parameter int unsigned LATENCY_JITTER = 0,
    // 1 = complete transactions out of issue order across ids (see header).
    parameter int unsigned REORDER = 0,
    parameter int unsigned NUM_SLOTS = 8,
    parameter bit [15:0] JITTER_SEED = 16'hACE1,
    parameter bit USE_INIT_FILE = 1'b0,
    parameter bit [8*64-1:0] INIT_FILE = "sw_ddr.mem",
    // RVY: keep capability tags (see the header). 0 builds no tag store.
    parameter bit RVY = 1'b0,
    localparam int unsigned Granules = LINE_BYTES >= 16 ? LINE_BYTES / 16 : 1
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
    output logic                      o_axi_rlast,
    // RVY: the tags of a written line and of a read line.
    input  logic [      Granules-1:0] i_axi_wuser = '0,
    output logic [      Granules-1:0] o_axi_ruser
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

  localparam bit [15:0] DefaultSeed = JITTER_SEED == 0 ? 16'hACE1 : JITTER_SEED;
  // Runtime fields remain visible to the direct cocotb bench. Validate before
  // narrowing, including the maximum simultaneous jitter and reorder spread.
  /* verilator coverage_off */
  longint unsigned latency = 64'(LATENCY);
  longint unsigned latency_jitter = 64'(LATENCY_JITTER);
  longint unsigned reorder = 64'(REORDER);
  int unsigned stress = 0, max_stall = 0, watchdog = 1024;
  int unsigned rd_seed = 32'(DefaultSeed), wr_seed = 32'(DefaultSeed);
  int unsigned ar_seed = 1, aw_seed = 2, w_seed = 3;
`ifndef SYNTHESIS
  initial begin
`ifdef FROST_RUNTIME_DDR
    logic [159:0] expected;
    void'($value$plusargs("DDR_MODEL_LATENCY=%d", latency));
    void'($value$plusargs("DDR_MODEL_LATENCY_JITTER=%d", latency_jitter));
    void'($value$plusargs("DDR_MODEL_REORDER=%d", reorder));
    void'($value$plusargs("ddr_stress=%d", stress));
    void'($value$plusargs("ddr_max_stall=%d", max_stall));
    void'($value$plusargs("ddr_watchdog=%d", watchdog));
    void'($value$plusargs("ddr_rd_seed=%d", rd_seed));
    void'($value$plusargs("ddr_wr_seed=%d", wr_seed));
    void'($value$plusargs("ddr_ar_seed=%d", ar_seed));
    void'($value$plusargs("ddr_aw_seed=%d", aw_seed));
    void'($value$plusargs("ddr_w_seed=%d", w_seed));
    if (stress > 1 || max_stall > 65535 || rd_seed == 0 || wr_seed == 0 ||
        ar_seed == 0 || aw_seed == 0 || w_seed == 0 ||
        (rd_seed | wr_seed | ar_seed | aw_seed | w_seed) > 65535)
      $fatal(1, "Invalid DDR stress settings");
    $display("DDR latency=%0d jitter=%0d reorder=%0d stress=%0d max_stall=%0d watchdog=%0d",
             latency, latency_jitter, reorder, stress, max_stall, watchdog);
    $display("DDR seeds (R B AR AW W)=%0d %0d %0d %0d %0d",
             rd_seed, wr_seed, ar_seed, aw_seed, w_seed);
    if ($value$plusargs("ddr_expect=%h", expected) &&
        expected != {16'(latency), 16'(latency_jitter), 16'(reorder), 16'(stress),
                     16'(max_stall), 16'(rd_seed), 16'(wr_seed), 16'(ar_seed),
                     16'(aw_seed), 16'(w_seed)})
      $fatal(1, "DDR startup profile differs from runner");
`endif
    if (reorder > 1 || latency > 65535 || latency_jitter > 65535 ||
        latency + latency_jitter + (reorder != 0 ? 7 : 0) > 65535)
      $fatal(1, "Invalid DDR timing: reorder must be 0 or 1 and total delay must fit 16 bits");
  end
`endif
  /* verilator coverage_on */

  function automatic logic [15:0] advance(input logic [15:0] state);
    advance = {state[14:0], state[15] ^ state[13] ^ state[12] ^ state[10]};
  endfunction

  logic [15:0] rd_lfsr_q, wr_lfsr_q, ar_lfsr_q, aw_lfsr_q, w_lfsr_q;
  logic [15:0] ar_wait_q, aw_wait_q, w_wait_q;
  logic stall_ar, stall_aw, stall_w;
  assign stall_ar = ar_wait_q != 16'(max_stall) && ar_lfsr_q[1:0] == 0;
  assign stall_aw = aw_wait_q != 16'(max_stall) && aw_lfsr_q[1:0] == 0;
  assign stall_w = w_wait_q != 16'(max_stall) && w_lfsr_q[1:0] == 0;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      rd_lfsr_q <= 16'(rd_seed);
      wr_lfsr_q <= 16'(wr_seed);
      ar_lfsr_q <= 16'(ar_seed);
      aw_lfsr_q <= 16'(aw_seed);
      w_lfsr_q <= 16'(w_seed);
      ar_wait_q <= '0;
      aw_wait_q <= '0;
      w_wait_q <= '0;
    end else begin
      rd_lfsr_q <= advance(rd_lfsr_q);
      wr_lfsr_q <= advance(wr_lfsr_q);
      ar_lfsr_q <= advance(ar_lfsr_q);
      aw_lfsr_q <= advance(aw_lfsr_q);
      w_lfsr_q <= advance(w_lfsr_q);
      ar_wait_q <= stall_ar ? ar_wait_q + 1'b1 : '0;
      aw_wait_q <= stall_aw ? aw_wait_q + 1'b1 : '0;
      w_wait_q <= stall_w ? w_wait_q + 1'b1 : '0;
    end
  end

  function automatic logic [15:0] delay_for(input logic [15:0] state);
    delay_for = 16'(latency) + 16'(32'(state) % (32'(latency_jitter) + 1)) +
                ((reorder != 0) ? 16'(state[15:13]) : 16'd0);
  endfunction

  // A registered response is visible one edge after selection. Stress mode
  // can select a new slot immediately. Otherwise selection starts at n+1.
  function automatic logic [15:0] countdown(input logic [15:0] delay_cycles);
    logic [15:0] offset;
    offset = stress != 0 ? 16'd2 : 16'd1;
    countdown = delay_cycles > offset ? delay_cycles - offset : '0;
  endfunction
  logic [15:0] rd_delay, wr_delay;
  assign rd_delay = delay_for(rd_lfsr_q);
  assign wr_delay = delay_for(wr_lfsr_q);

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
  logic [SlotBits-1:0] rd_order_q[NUM_SLOTS], wr_order_q[NUM_SLOTS];
  logic [LINE_BYTES*8-1:0] wr_data_q[NUM_SLOTS];
  logic [  LINE_BYTES-1:0] wr_strb_q[NUM_SLOTS];

  // AW / W arrival queues (at most NUM_SLOTS each) paired into write slots.
  logic [NUM_SLOTS-1:0] aw_q_valid, w_q_valid;
  logic [ID_BITS-1:0] aw_q_id[NUM_SLOTS];
  logic [AXI_ADDR_WIDTH-1:0] aw_q_addr[NUM_SLOTS];
  logic [LINE_BYTES*8-1:0] w_q_data[NUM_SLOTS];
  logic [LINE_BYTES-1:0] w_q_strb[NUM_SLOTS];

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

  assign o_axi_arready = rd_free && !stall_ar;
  assign o_axi_awready = !aw_q_full && !stall_aw;
  assign o_axi_wready  = !w_q_full && !stall_w;

  logic r_presenting_q, b_presenting_q;
  logic [SlotBits-1:0] r_slot_q, b_slot_q;
  logic pair_ready;
  logic rd_retire, wr_retire, rd_alloc;
  assign rd_retire = r_presenting_q && i_axi_rready;
  assign wr_retire = b_presenting_q && i_axi_bready;
  assign rd_alloc = i_axi_arvalid && o_axi_arready;

  // Rank counts older live slots. Compact on retirement, so recycling a
  // younger slot any number of times cannot change the relative order.
  // Skip the presentation (it is still live for capacity and ID checks).
  // Without reordering a waiting oldest slot blocks even a ready newcomer.
  logic rd_pick_valid, wr_pick_valid, rd_bypass, wr_bypass;
  logic [SlotBits-1:0] rd_pick, wr_pick;
  always_comb begin
    logic rd_found, wr_found;
    rd_found = 1'b0;
    wr_found = 1'b0;
    rd_pick = '0;
    wr_pick = '0;
    for (int s = 0; s < int'(NUM_SLOTS); s++) begin
      if (rd_valid_q[s] && !(r_presenting_q && r_slot_q == SlotBits'(s)) &&
          (reorder == 0 || rd_lat_q[s] == 0) &&
          (!rd_found || rd_order_q[s] < rd_order_q[rd_pick])) begin
        rd_found = 1'b1;
        rd_pick = SlotBits'(s);
      end
      if (wr_valid_q[s] && !(b_presenting_q && b_slot_q == SlotBits'(s)) &&
          (reorder == 0 || wr_lat_q[s] == 0) &&
          (!wr_found || wr_order_q[s] < wr_order_q[wr_pick])) begin
        wr_found = 1'b1;
        wr_pick = SlotBits'(s);
      end
    end
    rd_bypass = !rd_found && stress != 0 && rd_alloc && rd_delay <= 1;
    wr_bypass = !wr_found && stress != 0 && pair_ready && wr_delay <= 1;
    rd_pick_valid = (!r_presenting_q || (stress != 0 && rd_retire)) &&
                    (rd_bypass || (rd_found && rd_lat_q[rd_pick] == 0));
    wr_pick_valid = (!b_presenting_q || (stress != 0 && wr_retire)) &&
                    (wr_bypass || (wr_found && wr_lat_q[wr_pick] == 0));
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
  logic [AXI_ADDR_WIDTH-1:0] read_addr;
  assign read_addr = rd_bypass ? i_axi_araddr : rd_addr_q[rd_pick];
  logic [LINE_BYTES*8-1:0] rdata_q;

  assign o_axi_rvalid = r_presenting_q;
  assign o_axi_rid    = rd_id_q[r_slot_q];
  assign o_axi_rdata  = rdata_q;
  assign o_axi_rlast  = 1'b1;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      rd_valid_q     <= '0;
      r_presenting_q <= 1'b0;
    end else begin
      for (int s = 0; s < int'(NUM_SLOTS); s++) begin
        if (rd_valid_q[s] && rd_lat_q[s] != 16'd0) rd_lat_q[s] <= rd_lat_q[s] - 1'b1;
        if (rd_retire && rd_valid_q[s] && rd_order_q[s] > rd_order_q[r_slot_q])
          rd_order_q[s] <= rd_order_q[s] - 1'b1;
      end
      if (rd_alloc) begin
        rd_valid_q[rd_free_idx] <= 1'b1;
        rd_id_q[rd_free_idx]    <= i_axi_arid;
        rd_addr_q[rd_free_idx]  <= i_axi_araddr;
        rd_lat_q[rd_free_idx] <= countdown(rd_delay);
        rd_order_q[rd_free_idx] <= SlotBits'($countones(rd_valid_q) - 32'(rd_retire));
      end
      if (rd_retire) begin
        rd_valid_q[r_slot_q] <= 1'b0;
        r_presenting_q <= 1'b0;
      end
      if (rd_pick_valid) begin
        for (int unsigned w = 0; w < WordsPerLine; w++) begin
`ifdef FROST_SPARSE_DDR_MEMORY
          rdata_q[w*32+:32] <= memory[(64'(read_addr) >> 2) + 64'(w)];
`else
          rdata_q[w*32+:32] <= in_range(read_addr) ?
              memory[WordIndexBits'((read_addr >> 2) + AXI_ADDR_WIDTH'(w))] : '0;
`endif
        end
        r_slot_q <= rd_bypass ? rd_free_idx : rd_pick;
        r_presenting_q <= 1'b1;
      end
    end
  end

  // ---- Write channel ------------------------------------------------------------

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
  assign pair_ready = aw_head_valid && w_head_valid && wr_free;
  // On immediate selection the FIFO heads have not reached the slot yet.
  logic [AXI_ADDR_WIDTH-1:0] write_addr;
  logic [LINE_BYTES*8-1:0] write_data;
  logic [LINE_BYTES-1:0] write_strb;
  assign write_addr = wr_bypass ? aw_head_addr : wr_addr_q[wr_pick];
  assign write_data = wr_bypass ? w_head_data : wr_data_q[wr_pick];
  assign write_strb = wr_bypass ? w_head_strb : wr_strb_q[wr_pick];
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
        if (wr_retire && wr_valid_q[s] && wr_order_q[s] > wr_order_q[b_slot_q])
          wr_order_q[s] <= wr_order_q[s] - 1'b1;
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
        wr_lat_q[wr_free_idx] <= countdown(wr_delay);
        wr_order_q[wr_free_idx] <= SlotBits'($countones(wr_valid_q) - 32'(wr_retire));
      end
      if (wr_retire) begin
        wr_valid_q[b_slot_q] <= 1'b0;
        b_presenting_q <= 1'b0;
      end
      if (wr_pick_valid) begin
`ifdef FROST_SPARSE_DDR_MEMORY
        dii_write_valid_q <= 1'b1;
        dii_write_addr_q  <= write_addr;
        dii_write_data_q  <= write_data;
        dii_write_strb_q  <= write_strb;
`else
        for (int unsigned w = 0; w < WordsPerLine; w++) begin
          for (int unsigned b = 0; b < 4; b++) begin
            if (in_range(write_addr) && write_strb[w*4+b]) begin
              memory[WordIndexBits'((write_addr >> 2) + AXI_ADDR_WIDTH'(w))][b*8+:8] <=
                  write_data[(w*32)+(b*8)+:8];
            end
          end
        end
`endif
        b_slot_q <= wr_bypass ? wr_free_idx : wr_pick;
        b_presenting_q <= 1'b1;
      end
    end
  end

`ifndef SYNTHESIS
  // Count only unexplained lack of progress. Neither a deliberate stall,
  // a running service timer nor master backpressure is a deadlock.
  int unsigned ar_stall_cnt;
  logic rd_counting;
  always_comb begin
    rd_counting = 1'b0;
    for (int s = 0; s < int'(NUM_SLOTS); s++)
      if (rd_valid_q[s] && rd_lat_q[s] != 0) rd_counting = 1'b1;
  end
  always_ff @(posedge i_clk) begin
    if (!reset_seen_q || i_rst || !i_axi_arvalid || o_axi_arready || stall_ar ||
        rd_counting || rd_pick_valid || r_presenting_q || watchdog == 0) begin
      ar_stall_cnt <= 0;
    end else begin
      ar_stall_cnt <= ar_stall_cnt + 1;
      if (ar_stall_cnt + 1 == watchdog) begin
        $display("axi_behavioral_memory AR STALL: r_presenting=%0d rready=%0d",
                 r_presenting_q, i_axi_rready);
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
        $error("axi_behavioral_memory: no AR progress for %0d cycles", watchdog);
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

`ifndef YOSYS
  if (RVY) begin : gen_ctag
    // One entry of Granules bits for each line that was written, keyed by
    // the line's number. The WUSER bits follow their W beat through the W
    // queue and the write slots, mirroring the data's moves. A completing
    // write is staged on the rising edge and applied on the falling edge, as
    // the sparse data array's is, so a read completing on the same rising
    // edge sees the old tags.
    bit [Granules-1:0] tag_memory[longint unsigned];
    logic [Granules-1:0] w_q_user[NUM_SLOTS];
    logic [Granules-1:0] wr_user_q[NUM_SLOTS];
    logic [Granules-1:0] ruser_q;
    logic tag_write_valid_q;
    longint unsigned tag_write_line_q;
    // The staged write in a frame of two lines: its bytes start at the
    // address's offset in its line and can run into the next line, as the
    // data's do. Each line's WUSER lanes are its own.
    logic [2*LINE_BYTES-1:0] tag_write_strb_q;
    logic [2*Granules-1:0] tag_write_old_q, tag_write_user_q;
    logic [2*Granules-1:0] tag_touched, tag_merged;

    function automatic longint unsigned tag_line(input logic [AXI_ADDR_WIDTH-1:0] addr);
`ifdef FROST_WIDE_DDR_TEST
      return 64'(addr) / 64'(LINE_BYTES);
`else
      return (64'(addr) & 64'(AXI_ADDR_WIDTH'(MEM_BYTES - 1))) / 64'(LINE_BYTES);
`endif
    endfunction
    function automatic logic [Granules-1:0] tag_read(input longint unsigned line);
      return tag_memory.exists(line) ? tag_memory[line] : '0;
    endfunction

    cache_tag_merge #(
        .LINE_BYTES(2 * LINE_BYTES)
    ) tag_merge (
        .i_old(tag_write_old_q),
        .i_wtag(tag_write_user_q),
        .i_wstrb(tag_write_strb_q),
        .o_touched(tag_touched),
        .o_merged(tag_merged)
    );

    wire [Granules-1:0] w_head_user = w_q_valid[0] ? w_q_user[0] : i_axi_wuser;
    // The write's tags, beside write_addr and write_strb (a bypassing write
    // takes the W head's).
    wire [Granules-1:0] write_user = wr_bypass ? w_head_user : wr_user_q[wr_pick];
    // A read beyond the dense array returns zero data, and zero tags with it.
`ifdef FROST_SPARSE_DDR_MEMORY
    wire read_in_range = 1'b1;
`else
    wire read_in_range = in_range(read_addr);
`endif
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        tag_write_valid_q <= 1'b0;
        ruser_q <= '0;
      end else begin
        tag_write_valid_q <= 1'b0;
        if (w_pop) begin
          for (int k = 0; k < int'(NUM_SLOTS) - 1; k++) w_q_user[k] <= w_q_user[k+1];
        end
        if (w_push) w_q_user[w_push_idx] <= i_axi_wuser;
        if (pair_ready) wr_user_q[wr_free_idx] <= w_head_user;
        // With the data: a write slot is applied and a read captured on the
        // edge that picks it (wr_pick_valid, rd_pick_valid).
        if (wr_pick_valid) begin
          tag_write_valid_q <= 1'b1;
          tag_write_line_q <= tag_line(write_addr);
          tag_write_strb_q <= (2 * LINE_BYTES)'(write_strb) <<
              (write_addr & AXI_ADDR_WIDTH'(LINE_BYTES - 1));
          tag_write_user_q <= {2{write_user}};
          tag_write_old_q <= {tag_read(tag_line(write_addr) + 1), tag_read(tag_line(write_addr))};
        end
        if (rd_pick_valid) ruser_q <= read_in_range ? tag_read(tag_line(read_addr)) : '0;
      end
    end
    always @(negedge i_clk) begin
      if (i_rst) begin
        tag_memory.delete();
      end else if (tag_write_valid_q) begin
        if (|tag_touched[Granules-1:0]) tag_memory[tag_write_line_q] = tag_merged[Granules-1:0];
        if (|tag_touched[2*Granules-1:Granules])
          tag_memory[tag_write_line_q+1] = tag_merged[2*Granules-1:Granules];
      end
    end
    assign o_axi_ruser = ruser_q;
  end else begin : gen_no_ctag
    assign o_axi_ruser = '0;
  end
`else
  assign o_axi_ruser = '0;
`endif

`undef FROST_AXI_LATENCY
`undef FROST_AXI_JITTER
`undef FROST_AXI_REORDER
endmodule : axi_behavioral_memory
`ifdef FROST_SPARSE_DDR_MEMORY
`undef FROST_SPARSE_DDR_MEMORY
`endif
