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

#include "coremark_report.h"

#include "Vtop.h"
#include "Vtop___024root.h"
#ifdef FROST_NATIVE_SPI_FLASH
#include "spi_flash_peer.h"
#endif
#include "verilated.h"
#ifdef FROST_NATIVE_SAVABLE
#include "checkpoint_build.h"
#include "verilated_save.h"
#include <openssl/evp.h>
#endif

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <climits>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <iterator>
#include <memory>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>
#include <type_traits>
#include <unistd.h>
#include <utility>
#include <vector>

namespace fs = std::filesystem;

extern "C" void frost_sim_assertions_enable();
extern "C" bool frost_sim_assertions_enabled();

namespace
{

#ifndef FROST_COMPILED_THREADS
#define FROST_COMPILED_THREADS 1
#endif

#ifdef FROST_NATIVE_ASSERTIONS
constexpr bool kAssertionsCompiled = true;
#else
constexpr bool kAssertionsCompiled = false;
#endif

#ifdef FROST_NATIVE_RANDOM_START
constexpr bool kRandomStartCompiled = true;
#else
constexpr bool kRandomStartCompiled = false;
#endif

constexpr uint64_t kCompiledThreads = FROST_COMPILED_THREADS;
constexpr uint64_t kMaxThreads = 256;
constexpr uint64_t kMaxRuns = 100;
constexpr uint64_t kResetCycles = 20;
// An RVY build first clears the tags of its 256 KiB on-chip memory: 256 rows,
// one per cycle. The core fetches only after that.
constexpr uint64_t kStartupSmokeCycles = 600;
// Watch for an immediate failure without moving the measured PASS endpoint.
constexpr uint64_t kVerdictCheckCycles = 32;
// CoreMark's formatted writes take longer. Require its full CRLF as well.
constexpr uint64_t kCoreMarkCheckCycles = 512;
constexpr uint64_t kArmCycle = 18;
#if defined(FROST_NATIVE_SAVABLE) && defined(FROST_NATIVE_RANDOM_START)
constexpr uint64_t kRandomStartMinCheckpointCycle = kArmCycle + 1;
#endif
constexpr uint64_t kPeriod = 3000;
constexpr uint64_t kFallingEdge = 1501;
// start_nic_mac_clocks uses a MAC period of 1.75 system periods.
constexpr uint64_t kMacHalfPeriod = 7 * kPeriod / 8;
constexpr const char *kImages[] = {"sw.mem", "sw64.mem", "sw_ddr.mem"};
constexpr char kPassMarker[] = "<<PASS>>";
constexpr std::string_view kStoreBanner = "=== store-stream benchmark ===";
constexpr char kHelloMarker[] = "Hello, world!";
static_assert(kCompiledThreads >= 1 && kCompiledThreads <= kMaxThreads,
              "FROST_COMPILED_THREADS must be between 1 and 256");

volatile std::sig_atomic_t g_interrupted = 0;

void handle_signal(int sig)
{
    g_interrupted = sig;
}

using SteadyClock = std::chrono::steady_clock;

double elapsed_seconds(SteadyClock::time_point start)
{
    return std::chrono::duration<double>(SteadyClock::now() - start).count();
}

std::string format_with_commas(uint64_t value)
{
    std::string digits = std::to_string(value);
    std::string result;
    result.reserve(digits.size() + digits.size() / 3);
    for (size_t i = 0; i < digits.size(); ++i) {
        if (i > 0 && (digits.size() - i) % 3 == 0) {
            result.push_back(',');
        }
        result.push_back(digits[i]);
    }
    return result;
}

bool parse_u64(const char *text, uint64_t *out)
{
    if (text == nullptr || *text == '\0') {
        return false;
    }
    for (const char *p = text; *p != '\0'; ++p) {
        if (*p < '0' || *p > '9') {
            return false;
        }
    }
    char *end = nullptr;
    errno = 0;
    unsigned long long val = std::strtoull(text, &end, 10);
    if (errno != 0 || end == text || *end != '\0') {
        return false;
    }
    *out = static_cast<uint64_t>(val);
    return true;
}

void print_usage(const char *prog)
{
    std::cerr
        << "Usage: " << prog << " [options] [+verilator+...]\n\n"
        << "Options:\n"
        << "  --mem-dir <dir>       Directory holding sw.mem, sw64.mem, sw_ddr.mem (default: .)\n"
        << "  --threads <N>         Simulation thread count (default: " << kCompiledThreads << ")\n"
        << "  --max-cycles <N>      Maximum simulated cycles, 0 for unlimited (default: 5000000)\n"
        << "  --runs <N>            Repeat workload across N boots with 20-cycle warm reset "
           "(1.."
        << kMaxRuns << ", default: 1)\n"
        << "  --startup-smoke       Run " << kStartupSmokeCycles
        << "-cycle post-reset random-start startup smoke check\n"
        << "  --startup-control <bridge|nic_reset|bridge-withheld>  Inject a startup smoke probe\n"
        << "  --stop <text>         Stop after UART emits <text> (default: " << kPassMarker
        << ", empty disables)\n"
        << "  --drain <N>           Extra cycles to run after --stop matches (default: 0)\n"
        << "  --expect <app>        Require hello_world or coremark output at completion\n"
        << "                        Use --stop '" << kHelloMarker << "' for hello_world and '"
        << kPassMarker << "' for coremark\n"
        << "  --uart-out <path>     Write cumulative CPU UART writes (before the TX FIFO)\n"
        << "  --summary-json <path> Write structured run summary JSON to <path>\n"
        << "  --retire-trace <path> Keep retirement trace and write it to <path>\n"
        << "  --no-assert           Keep runtime assertions off after reset in checked builds\n"
        << "  --numa-assign         Enable Verilator fixed CPU affinity for worker threads\n"
        << "  --quiet-summary       Omit human-readable summary block on stderr\n"
        << "  --save <path>         Save simulator checkpoint to <path> (requires SAVABLE=1)\n"
        << "  --save-at <cycle>     Checkpoint cycle (default: 0 saves at a clean stop)\n"
        << "  --restore <path>      Restore simulator checkpoint from <path> (requires SAVABLE=1)\n"
        << "                        Repeat binary, threads, assertion mode and plusargs. Optional\n"
        << "                        --mem-dir verifies the original images. Changing --stop or\n"
        << "                        --drain requires a match ending on a new UART byte.\n"
        << "  --stats <path>        Write core activity counters to <path> (see README.md)\n"
        << "  --stats-interval <N>  Cycles between --stats lines (default: 10000)\n"
        << "  --regions <path>      With --stats: also count one region of the run (README.md)\n"
#ifdef FROST_NATIVE_SPI_FLASH
        << "  --spi-flash <file>    Serve <file> (make_flash_image.py output) on the SPI pins\n"
        << "                        from 0x04000000, and report DDR calibrated and scrubbed\n"
#endif
        << "  -h, --help            Show this help message\n\n"
        << "Plusargs:\n"
        << "  +verilator+rand+reset+<0|1|2>  Verilator initial-value mode (RANDOM_START=1 defaults "
           "to 2)\n"
        << "  +verilator+seed+<N>            Verilator RNG seed (1..2147483647 for deterministic "
           "runs)\n"
        << "  +DDR_MODEL_*, +ddr_*           Runtime DDR timing/stress profile (requires "
           "RUNTIME_DDR=1)\n";
}

fs::path resolve_from(const fs::path &base, const fs::path &path)
{
    if (path.empty() || path.is_absolute()) {
        return path;
    }
    return base / path;
}

template <typename T> void clear_port_value(T &port)
{
    if constexpr (std::is_arithmetic_v<T>) {
        port = 0;
    } else {
        for (auto &word : port.m_storage) {
            word = 0;
        }
    }
}

#define FROST_DEFINE_OPTIONAL_PORT_CLEAR(member)                                                   \
    template <typename T>                                                                          \
    auto clear_opt_##member(T &t, int) -> decltype((void) (t.member), void())                      \
    {                                                                                              \
        clear_port_value(t.member);                                                                \
    }                                                                                              \
    template <typename T> void clear_opt_##member(T &, ...) {}

#define FROST_DEFINE_OPTIONAL_PORT_SET(member)                                                     \
    template <typename T, typename V>                                                              \
    auto set_opt_##member(T &t, V val, int) -> decltype((void) (t.member = val), void())           \
    {                                                                                              \
        t.member = val;                                                                            \
    }                                                                                              \
    template <typename T, typename V> void set_opt_##member(T &, V, ...) {}

FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_present)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_poll)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_ce_valid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_ce_count)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_ce_addr_valid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_ce_addr)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_ue_valid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_ue_addr_valid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ecc_ue_addr)

FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_dtm_bscan_tck)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_dtm_bscan_tdi)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_dtm_bscan_tlr)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_dtm_bscan_capture)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_dtm_bscan_shift)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_dtm_bscan_update)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_dtm_bscan_sel_dtmcs)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_dtm_bscan_sel_dmi)

FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_awready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_wready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_bvalid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_bid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_bresp)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_arready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_rvalid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_rid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_rdata)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_rresp)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ddr_axi_rlast)

FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_nic_1g_rx_raw_data)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_nic_1g_rx_raw_valid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_nic_1g_rx_signal_ok)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_nic_1g_phy_status)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_nic_1g_phy_diag)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_spi_miso)
FROST_DEFINE_OPTIONAL_PORT_SET(i_ddr_status)

FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awvalid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awaddr)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awlen)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awsize)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awburst)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awlock)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awcache)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awprot)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_awqos)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_wvalid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_wdata)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_wstrb)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_wlast)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_bready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arvalid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_araddr)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arlen)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arsize)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arburst)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arlock)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arcache)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arprot)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_arqos)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_dma_rready)

FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_tx_tready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_rx_tvalid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_rx_tdata)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_rx_tkeep)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_rx_tlast)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_ready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_link)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_raw_loopback_en)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_rx_fifo_limit_busy)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_mac_totals)

FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_axil_awready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_axil_wready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_axil_bvalid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_axil_bresp)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_axil_arready)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_axil_rvalid)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_axil_rdata)
FROST_DEFINE_OPTIONAL_PORT_CLEAR(i_ext_axil_rresp)

#undef FROST_DEFINE_OPTIONAL_PORT_CLEAR
#undef FROST_DEFINE_OPTIONAL_PORT_SET

#ifdef FROST_NATIVE_SPI_FLASH
// The flash sits on frost.sv's SPI pins. A minimal synthetic harness may lack
// them, and then --spi-flash is refused.
template <typename T, typename = void> struct HasSpiPins : std::false_type {};
template <typename T>
struct HasSpiPins<T,
                  std::void_t<decltype(std::declval<T &>().i_spi_miso),
                              decltype(std::declval<T &>().o_spi_cs_n),
                              decltype(std::declval<T &>().o_spi_sck),
                              decltype(std::declval<T &>().o_spi_mosi)>> : std::true_type {};

template <typename T> void start_spi_flash(T &top)
{
    if constexpr (HasSpiPins<T>::value) {
        top.i_spi_miso = 1;
        set_opt_i_ddr_status(top, 3, 0);
    }
}

template <typename T> void step_spi_flash(T &top, SpiFlashPeer &flash)
{
    if constexpr (HasSpiPins<T>::value) {
        top.i_spi_miso = flash.step(top.o_spi_cs_n, top.o_spi_sck, top.o_spi_mosi);
    } else {
        (void) flash;
    }
}
#endif

// Drive optional top-level ports that exist on frost.sv (but not necessarily on
// minimal synthetic test harnesses) so RANDOM_START=1 builds never sample random
// values on idle ECC, BSCAN, SPI, DDR-AXI, or optional external interface inputs.
template <typename Top> void init_optional_frost_inputs(Top &top)
{
    clear_opt_i_ecc_present(top, 0);
    clear_opt_i_ecc_poll(top, 0);
    clear_opt_i_ecc_ce_valid(top, 0);
    clear_opt_i_ecc_ce_count(top, 0);
    clear_opt_i_ecc_ce_addr_valid(top, 0);
    clear_opt_i_ecc_ce_addr(top, 0);
    clear_opt_i_ecc_ue_valid(top, 0);
    clear_opt_i_ecc_ue_addr_valid(top, 0);
    clear_opt_i_ecc_ue_addr(top, 0);

    clear_opt_i_dtm_bscan_tck(top, 0);
    clear_opt_i_dtm_bscan_tdi(top, 0);
    clear_opt_i_dtm_bscan_tlr(top, 0);
    clear_opt_i_dtm_bscan_capture(top, 0);
    clear_opt_i_dtm_bscan_shift(top, 0);
    clear_opt_i_dtm_bscan_update(top, 0);
    clear_opt_i_dtm_bscan_sel_dtmcs(top, 0);
    clear_opt_i_dtm_bscan_sel_dmi(top, 0);

    clear_opt_i_ddr_axi_awready(top, 0);
    clear_opt_i_ddr_axi_wready(top, 0);
    clear_opt_i_ddr_axi_bvalid(top, 0);
    clear_opt_i_ddr_axi_bid(top, 0);
    clear_opt_i_ddr_axi_bresp(top, 0);
    clear_opt_i_ddr_axi_arready(top, 0);
    clear_opt_i_ddr_axi_rvalid(top, 0);
    clear_opt_i_ddr_axi_rid(top, 0);
    clear_opt_i_ddr_axi_rdata(top, 0);
    clear_opt_i_ddr_axi_rresp(top, 0);
    clear_opt_i_ddr_axi_rlast(top, 0);

    clear_opt_i_nic_1g_rx_raw_data(top, 0);
    clear_opt_i_nic_1g_rx_raw_valid(top, 0);
    clear_opt_i_nic_1g_rx_signal_ok(top, 0);
    clear_opt_i_nic_1g_phy_status(top, 0);
    clear_opt_i_nic_1g_phy_diag(top, 0);
    clear_opt_i_spi_miso(top, 0);
    set_opt_i_ddr_status(top, 3, 0);

    clear_opt_i_ext_dma_awvalid(top, 0);
    clear_opt_i_ext_dma_awid(top, 0);
    clear_opt_i_ext_dma_awaddr(top, 0);
    clear_opt_i_ext_dma_awlen(top, 0);
    clear_opt_i_ext_dma_awsize(top, 0);
    clear_opt_i_ext_dma_awburst(top, 0);
    clear_opt_i_ext_dma_awlock(top, 0);
    clear_opt_i_ext_dma_awcache(top, 0);
    clear_opt_i_ext_dma_awprot(top, 0);
    clear_opt_i_ext_dma_awqos(top, 0);
    clear_opt_i_ext_dma_wvalid(top, 0);
    clear_opt_i_ext_dma_wdata(top, 0);
    clear_opt_i_ext_dma_wstrb(top, 0);
    clear_opt_i_ext_dma_wlast(top, 0);
    clear_opt_i_ext_dma_bready(top, 0);
    clear_opt_i_ext_dma_arvalid(top, 0);
    clear_opt_i_ext_dma_arid(top, 0);
    clear_opt_i_ext_dma_araddr(top, 0);
    clear_opt_i_ext_dma_arlen(top, 0);
    clear_opt_i_ext_dma_arsize(top, 0);
    clear_opt_i_ext_dma_arburst(top, 0);
    clear_opt_i_ext_dma_arlock(top, 0);
    clear_opt_i_ext_dma_arcache(top, 0);
    clear_opt_i_ext_dma_arprot(top, 0);
    clear_opt_i_ext_dma_arqos(top, 0);
    clear_opt_i_ext_dma_rready(top, 0);

    clear_opt_i_ext_mac_tx_tready(top, 0);
    clear_opt_i_ext_mac_rx_tvalid(top, 0);
    clear_opt_i_ext_mac_rx_tdata(top, 0);
    clear_opt_i_ext_mac_rx_tkeep(top, 0);
    clear_opt_i_ext_mac_rx_tlast(top, 0);
    clear_opt_i_ext_mac_ready(top, 0);
    clear_opt_i_ext_mac_link(top, 0);
    clear_opt_i_ext_mac_raw_loopback_en(top, 0);
    clear_opt_i_ext_mac_rx_fifo_limit_busy(top, 0);
    clear_opt_i_ext_mac_totals(top, 0);

    clear_opt_i_ext_axil_awready(top, 0);
    clear_opt_i_ext_axil_wready(top, 0);
    clear_opt_i_ext_axil_bvalid(top, 0);
    clear_opt_i_ext_axil_bresp(top, 0);
    clear_opt_i_ext_axil_arready(top, 0);
    clear_opt_i_ext_axil_rvalid(top, 0);
    clear_opt_i_ext_axil_rdata(top, 0);
    clear_opt_i_ext_axil_rresp(top, 0);
}

#ifdef FROST_NATIVE_RANDOM_START
template <typename Root>
auto set_data_mem_load(Root *r, uint8_t value, int)
    -> decltype((void) (r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__data_memory__DOT__sim_load_image =
                            value),
                void())
{
    r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__data_memory__DOT__sim_load_image =
        value;
}
template <typename Root> void set_data_mem_load(Root *, uint8_t, ...) {}

template <typename Root>
auto set_cached_ddr_load(Root *r, uint8_t value, int)
    -> decltype((void) (r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_cached_tier__DOT__gen_behavioral_ddr__DOT__ddr_model__DOT__sim_load_image =
                            value),
                void())
{
    r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_cached_tier__DOT__gen_behavioral_ddr__DOT__ddr_model__DOT__sim_load_image =
        value;
}
template <typename Root> void set_cached_ddr_load(Root *, uint8_t, ...) {}

template <typename Root>
auto set_direct_ddr_load(Root *r, uint8_t value, int)
    -> decltype((void) (r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_behavioral_ddr__DOT__ddr_model__DOT__sim_load_image =
                            value),
                void())
{
    r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_behavioral_ddr__DOT__ddr_model__DOT__sim_load_image =
        value;
}
template <typename Root> void set_direct_ddr_load(Root *, uint8_t, ...) {}

// Split a word like the pack functions of imem_predecode. The top lane of
// the compressed bank is zero without fetch metadata.
template <typename Cold, typename Narrow>
void store_instruction(uint32_t word, Cold &cold, Narrow &frontend_hot, Narrow &compressed)
{
    cold = ((word >> 16) << 12) | (((word >> 11) & 0xf) << 8) | (((word >> 8) & 0x3) << 6) |
           (word & 0x3f);
    frontend_hot = (((word >> 15) & 0x1) << 3) | (((word >> 10) & 0x1) << 2) | ((word >> 6) & 0x3);
    compressed = (((word >> 28) & 0x3) << 1) | (word >> 31);
}

// With --x-initial-edge the first evaluation clocks the staged programming
// write, whose registers start at random. It can store a wrong word in each
// parity. Copy every row again from the image that the RTL read.
void reload_instruction_memory(Vtop___024root *r)
{
    const auto &image =
        r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__instruction_memory__DOT__init_mem;
    auto &even_cold =
        r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__instruction_memory__DOT__u_even_cold__DOT__ram;
    auto &odd_cold =
        r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__instruction_memory__DOT__u_odd_cold__DOT__ram;
    auto &even_hot =
        r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__instruction_memory__DOT__u_even_frontend_hot__DOT__ram;
    auto &odd_hot =
        r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__instruction_memory__DOT__u_odd_frontend_hot__DOT__ram;
    auto &even_compressed =
        r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__instruction_memory__DOT__u_even_compressed__DOT__ram;
    auto &odd_compressed =
        r->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__instruction_memory__DOT__u_odd_compressed__DOT__ram;
    for (size_t row = 0; row < even_cold.size(); ++row) {
        store_instruction(image[2 * row], even_cold[row], even_hot[row], even_compressed[row]);
        store_instruction(image[2 * row + 1], odd_cold[row], odd_hot[row], odd_compressed[row]);
    }
}

template <typename Root> void set_cold_reset_image_load(Root *root, uint8_t value)
{
    if (value) {
        reload_instruction_memory(root);
    }
    set_data_mem_load(root, value, 0);
    set_cached_ddr_load(root, value, 0);
    set_direct_ddr_load(root, value, 0);
}
#endif

// Models without a cached tier have neither NIC probe. Reject a requested
// control on such a model instead of accepting a no-op reverse control.
template <typename Root>
auto inject_startup_probe(Root *root, bool bridge, int)
    -> decltype((void) root
                    ->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_cached_tier__DOT__nic__DOT__sim_assertion_probe,
                (void) root
                    ->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_cached_tier__DOT__nic__DOT__u_dma_axi__DOT__sim_assertion_probe,
                bool())
{
    auto &probe =
        bridge
            ? root->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_cached_tier__DOT__nic__DOT__u_dma_axi__DOT__sim_assertion_probe
            : root->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_cached_tier__DOT__nic__DOT__sim_assertion_probe;
    if (probe) {
        return false;
    }
    probe = 1;
    return true;
}
template <typename Root> bool inject_startup_probe(Root *, bool, ...)
{
    return false;
}

struct StagingGuard {
    fs::path original_cwd;
    fs::path temp_dir;

    ~StagingGuard()
    {
        std::error_code ec;
        if (!original_cwd.empty()) {
            fs::current_path(original_cwd, ec);
        }
        if (!temp_dir.empty()) {
            fs::remove_all(temp_dir, ec);
        }
    }
};

bool setup_image_staging(const fs::path &mem_dir,
                         bool snapshot_images,
                         bool restoring,
                         StagingGuard *guard,
                         std::string *error_message)
{
    std::error_code ec;
    guard->original_cwd = fs::current_path(ec);
    if (ec) {
        *error_message = "failed to determine working directory: " + ec.message();
        return false;
    }

    fs::path base_tmp = fs::temp_directory_path(ec);
    if (ec) {
        base_tmp = "/tmp";
    }
    std::string pattern = (base_tmp / "frost-native-XXXXXX").string();
    std::vector<char> mutable_pattern(pattern.begin(), pattern.end());
    mutable_pattern.push_back('\0');
    char *created = ::mkdtemp(mutable_pattern.data());
    if (created == nullptr) {
        *error_message = "mkdtemp failed while staging memory images";
        return false;
    }
    guard->temp_dir = fs::path(created);

    const char *dummy_words[] = {"00000000\n", "0000000000000000\n", "00000000\n"};

    fs::path abs_mem_dir = mem_dir.is_absolute() ? mem_dir : (guard->original_cwd / mem_dir);
    for (size_t i = 0; i < std::size(kImages); ++i) {
        fs::path src = abs_mem_dir / kImages[i];
        fs::path dst = guard->temp_dir / kImages[i];
        if (restoring) {
            // Only the serialized model supplies memory on restore, even
            // when the caller supplies images for identity checking.
            std::ofstream placeholder(dst, std::ios::binary);
            placeholder << dummy_words[i];
            placeholder.close();
            if (!placeholder) {
                *error_message = "failed to create placeholder " + dst.string();
                return false;
            }
        } else if (fs::is_regular_file(src, ec)) {
            if (snapshot_images) {
                // Hash and load the same bytes, even if stage-app runs again.
                fs::copy_file(src, dst, ec);
            } else {
                fs::create_symlink(src, dst, ec);
            }
            if (ec) {
                *error_message = "failed to stage " + src.string() + ": " + ec.message();
                return false;
            }
        } else {
            *error_message = "missing memory image: " + src.string();
            return false;
        }
    }

    fs::current_path(guard->temp_dir, ec);
    if (ec) {
        *error_message = "failed to enter staging directory: " + ec.message();
        return false;
    }
    return true;
}

// uart contains one boot, including any prefix restored from a checkpoint.
bool store_bench_restarted(std::string_view uart)
{
    const auto first = uart.find(kStoreBanner);
    return first != uart.npos && uart.find(kStoreBanner, first + kStoreBanner.size()) != uart.npos;
}

struct Stop {
    std::string marker = kPassMarker;
    uint64_t drain = 0;
    uint64_t edge = 0; // One-based end edge, or zero while waiting for a match.
    uint64_t end_byte = 0;
    uint64_t entries = 0; // Saturate at two, including during diagnostic captures.

    // Call only after appending a new byte. A prefix from a checkpoint
    // can participate in the match but cannot finish it.
    void observe(const std::string &uart, uint64_t cycle)
    {
        if (!edge && !marker.empty() && uart.size() >= marker.size() &&
            uart.compare(uart.size() - marker.size(), marker.size(), marker) == 0) {
            edge = cycle;
            end_byte = uart.size();
        }
    }

    bool complete(uint64_t cycles) const
    {
        return edge && cycles >= edge && cycles - edge >= drain;
    }

    void reset()
    {
        edge = 0;
        end_byte = 0;
        entries = 0;
    }
};

struct BootSummary {
    uint64_t run = 0;
    uint64_t cycles = 0;
    uint64_t marker_cycle = 0;
    uint64_t verdict_check_cycles = 0;
    size_t uart_bytes = 0;
    bool passed = false;
};

bool write_startup_smoke_summary(const fs::path &summary_json_path,
                                 const char *stop_reason,
                                 uint64_t cycles,
                                 double wall_seconds,
                                 uint64_t threads_u64,
                                 bool assertions_compiled,
                                 bool assertions_armed,
                                 uint64_t reset_synchronized,
                                 uint64_t total_retired,
                                 const std::vector<uint64_t> &retired_pcs,
                                 bool passed,
                                 bool failed)
{
    if (summary_json_path.empty()) {
        return true;
    }
    std::ofstream json_out(summary_json_path);
    if (!json_out) {
        std::cerr << "Error: cannot write --summary-json path " << summary_json_path << "\n";
        return false;
    }
    const double cycles_per_second =
        wall_seconds > 0.0 ? static_cast<double>(cycles) / wall_seconds : 0.0;
    json_out << "{\n"
             << "  \"stop_reason\": \"" << stop_reason << "\",\n"
             << "  \"reset_cycles\": " << kResetCycles << ",\n"
             << "  \"cycles\": " << cycles << ",\n"
             << std::fixed << std::setprecision(6) << "  \"wall_seconds\": " << wall_seconds
             << ",\n"
             << "  \"cycles_per_second\": " << cycles_per_second << ",\n"
             << "  \"threads\": " << threads_u64 << ",\n"
             << "  \"assertions_compiled\": " << (assertions_compiled ? "true" : "false") << ",\n"
             << "  \"assertions_armed\": " << (assertions_armed ? "true" : "false") << ",\n"
             << "  \"reset_synchronized\": " << reset_synchronized << ",\n"
             << "  \"total_retired\": " << total_retired << ",\n"
             << "  \"retired_pcs\": [";
    for (size_t i = 0; i < retired_pcs.size(); ++i) {
        if (i > 0) {
            json_out << ", ";
        }
        json_out << retired_pcs[i];
    }
    json_out << "],\n"
             << "  \"passed\": " << (passed ? "true" : "false") << ",\n"
             << "  \"failed\": " << (failed ? "true" : "false") << "\n"
             << "}\n";
    json_out.close();
    if (!json_out) {
        std::cerr << "Error: incomplete summary " << summary_json_path << "\n";
        return false;
    }
    return true;
}

bool write_run_outputs(const fs::path &uart_out_path,
                       const fs::path &summary_json_path,
                       const std::string &uart_output,
                       std::optional<uint64_t> coremark_ticks,
                       uint64_t cycles,
                       uint64_t total_cycles,
                       uint64_t start_cycle,
                       uint64_t runs_requested,
                       uint64_t runs_completed,
                       const std::vector<BootSummary> &boots,
                       const Stop &stop,
                       uint64_t verdict_check_cycles,
                       const char *stop_reason,
                       double wall_seconds,
                       uint64_t threads_u64,
                       bool assertions_compiled,
                       bool assertions_armed,
                       bool unchecked_prefix,
                       bool passed,
                       bool failed)
{
    if (!uart_out_path.empty()) {
        std::ofstream uart_out(uart_out_path, std::ios::binary);
        if (!uart_out) {
            std::cerr << "Error: cannot write --uart-out path " << uart_out_path << "\n";
            return false;
        }
        uart_out.write(uart_output.data(), static_cast<std::streamsize>(uart_output.size()));
        uart_out.close();
        if (!uart_out) {
            std::cerr << "Error: incomplete UART output " << uart_out_path << "\n";
            return false;
        }
    }

    if (!summary_json_path.empty()) {
        std::ofstream json_out(summary_json_path);
        if (!json_out) {
            std::cerr << "Error: cannot write --summary-json path " << summary_json_path << "\n";
            return false;
        }
        const uint64_t advanced_cycles = total_cycles - start_cycle;
        const double cycles_per_second =
            wall_seconds > 0.0 ? static_cast<double>(advanced_cycles) / wall_seconds : 0.0;
        json_out << "{\n"
                 << "  \"stop_reason\": \"" << stop_reason << "\",\n"
                 << "  \"reset_cycles\": " << kResetCycles << ",\n"
                 << "  \"verdict_check_cycles\": " << verdict_check_cycles << ",\n"
                 << "  \"cycles\": " << cycles << ",\n"
                 << "  \"advanced_cycles\": " << advanced_cycles << ",\n"
                 << "  \"marker_cycle\": ";
        if (stop.edge) {
            json_out << stop.edge;
        } else {
            json_out << "null";
        }
        json_out << ",\n"
                 << "  \"drain_cycles\": " << stop.drain << ",\n"
                 << "  \"uart_bytes\": " << uart_output.size() << ",\n"
                 << "  \"coremark_ticks\": ";
        if (coremark_ticks.has_value()) {
            json_out << *coremark_ticks;
        } else {
            json_out << "null";
        }
        json_out << ",\n"
                 << std::fixed << std::setprecision(6) << "  \"wall_seconds\": " << wall_seconds
                 << ",\n"
                 << "  \"cycles_per_second\": " << cycles_per_second << ",\n"
                 << "  \"threads\": " << threads_u64 << ",\n"
                 << "  \"assertions_compiled\": " << (assertions_compiled ? "true" : "false")
                 << ",\n"
                 << "  \"assertions_armed\": " << (assertions_armed ? "true" : "false") << ",\n"
                 << "  \"unchecked_prefix\": " << (unchecked_prefix ? "true" : "false") << ",\n"
                 << "  \"passed\": " << (passed ? "true" : "false") << ",\n"
                 << "  \"failed\": " << (failed ? "true" : "false") << ",\n"
                 << "  \"runs_requested\": " << runs_requested << ",\n"
                 << "  \"runs_completed\": " << runs_completed << ",\n"
                 << "  \"total_cycles\": " << total_cycles << ",\n"
                 << "  \"boots\": [";
        for (size_t i = 0; i < boots.size(); ++i) {
            const auto &boot = boots[i];
            if (i > 0) {
                json_out << ",";
            }
            json_out << "\n    {\"run\": " << boot.run << ", \"cycles\": " << boot.cycles
                     << ", \"marker_cycle\": ";
            if (boot.marker_cycle) {
                json_out << boot.marker_cycle;
            } else {
                json_out << "null";
            }
            json_out << ", \"verdict_check_cycles\": " << boot.verdict_check_cycles
                     << ", \"uart_bytes\": " << boot.uart_bytes
                     << ", \"passed\": " << (boot.passed ? "true" : "false") << "}";
        }
        if (!boots.empty()) {
            json_out << "\n  ";
        }
        json_out << "]\n"
                 << "}\n";
        json_out.close();
        if (!json_out) {
            std::cerr << "Error: incomplete summary " << summary_json_path << "\n";
            return false;
        }
    }
    return true;
}

#ifdef FROST_NATIVE_SAVABLE
using Digest = std::array<unsigned char, 32>;

Digest sha256(std::istream &input, uint64_t bytes)
{
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> ctx(EVP_MD_CTX_new(), EVP_MD_CTX_free);
    if (!ctx || !EVP_DigestInit_ex(ctx.get(), EVP_sha256(), nullptr)) {
        throw std::runtime_error("cannot initialize SHA-256");
    }
    char buf[65536];
    while (bytes) {
        const auto n = std::min<uint64_t>(bytes, sizeof(buf));
        if (!input.read(buf, n) || !EVP_DigestUpdate(ctx.get(), buf, n)) {
            throw std::runtime_error("incomplete input while computing SHA-256");
        }
        bytes -= n;
    }
    Digest result;
    if (!EVP_DigestFinal_ex(ctx.get(), result.data(), nullptr)) {
        throw std::runtime_error("cannot finish SHA-256");
    }
    return result;
}

Digest file_digest(const fs::path &path)
{
    std::ifstream file(path, std::ios::binary);
    if (!file || !fs::is_regular_file(path)) {
        throw std::runtime_error("cannot read checkpoint input " + path.string());
    }
    return sha256(file, fs::file_size(path));
}

// The file contains Verilator's stream, the stop text and raw UART prefix,
// this fixed-size record, then SHA-256 of everything preceding the digest.
// Read the record from the end so no Verilator internals need to be parsed.
// The format is local to one executable, including its ABI and byte order.
struct Checkpoint {
    char magic[8] = "FROST\r\n";
    uint32_t version = 2;
    uint8_t arm_after_reset = 0;
    uint8_t armed = 0;
    char source[65] = FROST_SOURCE_SHA256;
    char model[65] = FROST_MODEL_SHA256;
    Digest binary;
    Digest controls;
    std::array<Digest, std::size(kImages)> images;
    uint64_t entries = 0;
    uint64_t cycles = 0;
    uint64_t simtime = 0;
    uint64_t marker_edge = 0;
    uint64_t end_byte = 0;
    uint64_t drain = 0;
    uint64_t model_bytes = 0;
    uint64_t marker_bytes = 0;
    uint64_t uart_bytes = 0;
};
static_assert(std::is_trivially_copyable_v<Checkpoint> && sizeof(Checkpoint) == 376);

Digest runtime_digest(uint64_t threads, bool numa_assign, const std::vector<const char *> &args)
{
    // Include argument boundaries and order, excluding the executable's path.
    // Limits, stop requests and diagnostic output paths can change at a cut.
    std::ostringstream controls;
    controls << threads << '\0' << numa_assign << '\0';
    if (const char *strategy = std::getenv("VERILATOR_NUMA_STRATEGY")) {
        controls << strategy;
    }
    for (size_t i = 1; i < args.size(); ++i) {
        controls << '\0' << args[i];
    }
    std::istringstream input(controls.str());
    return sha256(input, controls.tellp());
}

struct CheckpointTempFile {
    std::string name;

    ~CheckpointTempFile()
    {
        if (!name.empty()) {
            ::unlink(name.c_str());
        }
    }

    void publish(const fs::path &path)
    {
        fs::rename(name, path);
        name.clear();
    }
};

void stage_checkpoint(CheckpointTempFile &file,
                      const fs::path &path,
                      Checkpoint saved,
                      uint64_t cycles,
                      const Stop &stop,
                      const std::string &uart,
                      Vtop &top)
{
#ifdef FROST_NATIVE_RANDOM_START
    if (cycles < kRandomStartMinCheckpointCycle) {
        throw std::runtime_error("RANDOM_START=1 checkpoints require cycle >= " +
                                 std::to_string(kRandomStartMinCheckpointCycle) +
                                 " (after cold-reset image reload)");
    }
#endif
    std::string tmp = (path.parent_path() / ".frost-checkpoint.XXXXXX").string();
    const int fd = ::mkstemp(tmp.data());
    if (fd < 0) {
        throw std::system_error(
            errno, std::generic_category(), "cannot create checkpoint " + path.string());
    }
    // VerilatedSave reopens the reserved file by name.
    ::close(fd);
    file.name = std::move(tmp);

    VerilatedSave out;
    out.open(file.name.c_str());
    if (!out.isOpen()) {
        throw std::runtime_error("cannot create checkpoint " + file.name);
    }
    out << top;
    out.close();

    saved.cycles = cycles;
    saved.simtime = top.contextp()->time();
    saved.armed = frost_sim_assertions_enabled();
    saved.entries = stop.entries;
    saved.marker_edge = stop.edge;
    saved.end_byte = stop.end_byte;
    saved.drain = stop.drain;
    saved.model_bytes = fs::file_size(file.name);
    saved.marker_bytes = stop.marker.size();
    saved.uart_bytes = uart.size();

    std::ofstream tail(file.name, std::ios::binary | std::ios::app);
    tail.exceptions(std::ios::badbit | std::ios::failbit);
    tail.write(stop.marker.data(), stop.marker.size());
    tail.write(uart.data(), uart.size());
    tail.write(reinterpret_cast<const char *>(&saved), sizeof(saved));
    tail.flush();
    const auto digest = file_digest(file.name);
    tail.write(reinterpret_cast<const char *>(digest.data()), digest.size());
    tail.close();
}

Checkpoint read_checkpoint(const fs::path &path,
                           const Checkpoint &expected,
                           bool verify_images,
                           Stop &stop,
                           std::string &uart)
{
    // Check the complete file before passing anything to VerilatedRestore,
    // which can zero-fill short reads and abort on incompatible input.
    std::ifstream file(path, std::ios::binary);
    const uint64_t size = fs::file_size(path);
    Checkpoint saved;
    Digest digest;
    if (size <= sizeof(saved) + digest.size()) {
        throw std::runtime_error("truncated checkpoint or unsupported version");
    }
    const uint64_t payload = size - digest.size() - sizeof(saved);
    file.seekg(payload);
    file.read(reinterpret_cast<char *>(&saved), sizeof(saved));
    file.read(reinterpret_cast<char *>(digest.data()), digest.size());
    if (!file || std::memcmp(saved.magic, expected.magic, sizeof(saved.magic)) != 0 ||
        saved.version != expected.version) {
        throw std::runtime_error("unsupported checkpoint version or truncated file");
    }
    file.seekg(0);
    if (digest != sha256(file, size - digest.size())) {
        throw std::runtime_error("checkpoint SHA-256 mismatch (corrupt or truncated file)");
    }
    if (std::memcmp(saved.source, expected.source, sizeof(saved.source)) != 0) {
        throw std::runtime_error("checkpoint source mismatch");
    }
    if (std::memcmp(saved.model, expected.model, sizeof(saved.model)) != 0) {
        throw std::runtime_error("checkpoint model configuration mismatch");
    }
    if (saved.binary != expected.binary) {
        throw std::runtime_error("checkpoint executable mismatch");
    }
    if (verify_images) {
        for (size_t i = 0; i < saved.images.size(); ++i) {
            if (saved.images[i] != expected.images[i]) {
                throw std::runtime_error(std::string("checkpoint image mismatch for ") +
                                         kImages[i]);
            }
        }
    }
    if (!saved.armed && saved.cycles >= kArmCycle && kAssertionsCompiled &&
        expected.arm_after_reset) {
        throw std::runtime_error(
            "checkpoint has an unchecked prefix, cannot resume with assertions");
    }
    if (saved.arm_after_reset != expected.arm_after_reset ||
        saved.armed !=
            (kAssertionsCompiled && saved.arm_after_reset && saved.cycles >= kArmCycle)) {
        throw std::runtime_error("checkpoint assertion policy or history mismatch");
    }
    if (saved.controls != expected.controls) {
        throw std::runtime_error(
            "checkpoint runtime controls mismatch (threads, NUMA or plusargs)");
    }
    if (saved.cycles == 0 || saved.cycles - 1 > (UINT64_MAX - kFallingEdge) / kPeriod ||
        saved.simtime != kFallingEdge + (saved.cycles - 1) * kPeriod) {
        throw std::runtime_error("checkpoint time inconsistent with completed cycles");
    }
#ifdef FROST_NATIVE_RANDOM_START
    if (saved.cycles < kRandomStartMinCheckpointCycle) {
        throw std::runtime_error("RANDOM_START=1 checkpoints require saved cycle >= " +
                                 std::to_string(kRandomStartMinCheckpointCycle) +
                                 " (after cold-reset image reload)");
    }
#endif
    if (!saved.model_bytes || saved.model_bytes > payload ||
        saved.marker_bytes > payload - saved.model_bytes ||
        saved.uart_bytes != payload - saved.model_bytes - saved.marker_bytes ||
        saved.uart_bytes > (saved.cycles > 20 ? saved.cycles - 20 : 0)) {
        throw std::runtime_error("invalid checkpoint payload lengths");
    }
    std::string marker(saved.marker_bytes, '\0');
    uart.resize(saved.uart_bytes);
    file.seekg(saved.model_bytes);
    file.read(marker.data(), marker.size());
    file.read(uart.data(), uart.size());
    if (!file) {
        throw std::runtime_error("truncated checkpoint UART or stop marker");
    }
    // At most one byte can arrive at each sampled edge. Even if the same
    // text occurs repeatedly, validate the exact occurrence that matched.
    if (!saved.marker_edge && saved.end_byte) {
        throw std::runtime_error("checkpoint stop byte has no end edge");
    }
    if (saved.marker_edge &&
        (saved.marker_edge <= 20 || saved.marker_edge > saved.cycles ||
         saved.cycles - saved.marker_edge > saved.drain || marker.empty() ||
         saved.end_byte < marker.size() || saved.end_byte > uart.size() ||
         saved.end_byte > saved.marker_edge - 20 ||
         uart.size() - saved.end_byte > saved.cycles - saved.marker_edge ||
         uart.compare(saved.end_byte - marker.size(), marker.size(), marker) != 0)) {
        throw std::runtime_error("invalid checkpoint stop marker or end edge");
    }
    if (saved.entries > 2) {
        throw std::runtime_error("invalid checkpoint reset PC count");
    }
    stop.entries = saved.entries;
    if (marker == stop.marker && saved.drain == stop.drain) {
        stop.edge = saved.marker_edge;
        stop.end_byte = saved.end_byte;
    }
    return saved;
}
#endif

// Core activity for --stats, accumulated once per i_clk cycle after reset
// releases. Every count starts at zero when the process starts, including
// after --restore.
struct ActivityCounters {
    uint64_t instructions = 0;
    uint64_t branches = 0;
    uint64_t mispredicts = 0;
    uint64_t rob_occupancy_sum = 0;
    uint64_t retire_cycles[3] = {0, 0, 0};
};

// --regions: counts over part of the run. The file holds lines
//   start <pc>        counting begins after the cycle in which this PC retires
//   end <pc>          counting ends with the cycle in which this PC retires
//   skip <lo> <hi>    cycles that end in the retirement of an instruction in
//                     [lo, hi) are left out (the stall before it is charged to it)
//   rob_depth <N>     the reorder buffer's size as built, echoed in --stats lines
// Every cycle belongs to the next instruction that retires: an idle cycle is
// held until then and counted or left out together with that cycle. The
// program is not touched and its timing does not change.
struct RegionSpec {
    bool enabled = false;
    bool has_start = false;
    uint64_t start_pc = 0;
    uint64_t end_pc = 0;
    std::vector<std::pair<uint64_t, uint64_t>> skips;
    uint64_t rob_depth = 0;
};

struct RegionTotals {
    uint64_t cycles = 0;
    uint64_t instructions = 0;
    uint64_t branches = 0;
    uint64_t mispredicts = 0;
    uint64_t rob_occupancy_sum = 0;
    uint64_t retire_cycles[3] = {0, 0, 0};
};

bool load_regions(const fs::path &path, RegionSpec *spec)
{
    std::ifstream in(path);
    if (!in) {
        return false;
    }
    std::string line;
    while (std::getline(in, line)) {
        std::istringstream words(line);
        std::string key, a, b;
        words >> key >> a >> b;
        if (key == "start") {
            spec->start_pc = std::strtoull(a.c_str(), nullptr, 0);
            spec->has_start = true;
        } else if (key == "end") {
            spec->end_pc = std::strtoull(a.c_str(), nullptr, 0);
        } else if (key == "skip") {
            spec->skips.emplace_back(std::strtoull(a.c_str(), nullptr, 0),
                                     std::strtoull(b.c_str(), nullptr, 0));
        } else if (key == "rob_depth") {
            spec->rob_depth = std::strtoull(a.c_str(), nullptr, 0);
        }
    }
    spec->enabled = spec->has_start && spec->end_pc != 0;
    return true;
}

bool region_skips(const RegionSpec &spec, uint64_t pc)
{
    for (const auto &range : spec.skips) {
        if (pc >= range.first && pc < range.second) {
            return true;
        }
    }
    return false;
}

void write_stats_line(std::FILE *out,
                      uint64_t cycles,
                      const ActivityCounters &c,
                      size_t uart_bytes,
                      bool final_line,
                      const RegionSpec &spec,
                      const RegionTotals &r)
{
    if (spec.enabled) {
        std::fprintf(out,
                     "region_cycles=%llu region_instructions=%llu region_branches=%llu "
                     "region_mispredicts=%llu region_rob_occupancy_sum=%llu "
                     "region_retired0=%llu region_retired1=%llu region_retired2=%llu ",
                     static_cast<unsigned long long>(r.cycles),
                     static_cast<unsigned long long>(r.instructions),
                     static_cast<unsigned long long>(r.branches),
                     static_cast<unsigned long long>(r.mispredicts),
                     static_cast<unsigned long long>(r.rob_occupancy_sum),
                     static_cast<unsigned long long>(r.retire_cycles[0]),
                     static_cast<unsigned long long>(r.retire_cycles[1]),
                     static_cast<unsigned long long>(r.retire_cycles[2]));
    }
    if (spec.rob_depth != 0) {
        std::fprintf(out, "rob_depth=%llu ", static_cast<unsigned long long>(spec.rob_depth));
    }
    std::fprintf(out,
                 "cycle=%llu instructions=%llu branches=%llu mispredicts=%llu "
                 "rob_occupancy_sum=%llu retired0=%llu retired1=%llu retired2=%llu "
                 "uart_bytes=%llu%s\n",
                 static_cast<unsigned long long>(cycles),
                 static_cast<unsigned long long>(c.instructions),
                 static_cast<unsigned long long>(c.branches),
                 static_cast<unsigned long long>(c.mispredicts),
                 static_cast<unsigned long long>(c.rob_occupancy_sum),
                 static_cast<unsigned long long>(c.retire_cycles[0]),
                 static_cast<unsigned long long>(c.retire_cycles[1]),
                 static_cast<unsigned long long>(c.retire_cycles[2]),
                 static_cast<unsigned long long>(uart_bytes),
                 final_line ? " final=1" : "");
    std::fflush(out);
}

} // namespace

int main(int argc, char **argv)
try {
    std::signal(SIGINT, handle_signal);
    std::signal(SIGTERM, handle_signal);

    fs::path mem_dir = ".";
    [[maybe_unused]] bool mem_dir_explicit = false;
    uint64_t threads_u64 = kCompiledThreads;
    uint64_t max_cycles = 5000000;
    uint64_t runs_requested = 1;
    bool startup_smoke = false;
    std::string startup_control;
    Stop stop;
    std::string expected_app;
    fs::path uart_out_path;
    fs::path summary_json_path;
    fs::path retire_trace_path;
    fs::path save_path;
    uint64_t save_at_cycle = 0;
    fs::path restore_path;
#ifdef FROST_NATIVE_SPI_FLASH
    fs::path spi_flash_path;
#endif
    bool arm_assertions_after_reset = true;
    bool numa_assign = false;
    bool quiet_summary = false;
    fs::path stats_path;
    uint64_t stats_interval = 10000;
    fs::path regions_path;

    std::vector<const char *> verilator_args;
    verilator_args.push_back(argv[0]);

    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        auto require_value = [&](const char *flag) -> const char * {
            if (i + 1 >= argc) {
                std::cerr << "Error: " << flag << " requires a value\n";
                std::exit(2);
            }
            return argv[++i];
        };

        if (arg == "-h" || arg == "--help") {
            print_usage(argv[0]);
            return 0;
        } else if (arg == "--mem-dir") {
            mem_dir = require_value("--mem-dir");
            mem_dir_explicit = true;
        } else if (arg == "--threads") {
            if (!parse_u64(require_value("--threads"), &threads_u64) || threads_u64 == 0 ||
                threads_u64 > kMaxThreads) {
                std::cerr << "Error: --threads must be between 1 and " << kMaxThreads << "\n";
                return 2;
            }
            if (threads_u64 < kCompiledThreads) {
                std::cerr << "Error: --threads (" << threads_u64
                          << ") cannot be less than compiled model partition count ("
                          << kCompiledThreads << ")\n";
                return 2;
            }
        } else if (arg == "--max-cycles") {
            if (!parse_u64(require_value("--max-cycles"), &max_cycles)) {
                std::cerr << "Error: --max-cycles must be a non-negative integer\n";
                return 2;
            }
        } else if (arg == "--runs") {
            if (!parse_u64(require_value("--runs"), &runs_requested) || runs_requested == 0 ||
                runs_requested > kMaxRuns) {
                std::cerr << "Error: --runs must be between 1 and " << kMaxRuns << "\n";
                return 2;
            }
        } else if (arg == "--startup-smoke") {
            startup_smoke = true;
        } else if (arg == "--startup-control") {
            const std::string value = require_value("--startup-control");
            if (!startup_control.empty() ||
                (value != "bridge" && value != "nic_reset" && value != "bridge-withheld")) {
                std::cerr << "Error: expected one startup control (bridge, nic_reset or "
                             "bridge-withheld)\n";
                return 2;
            }
            startup_control = value;
        } else if (arg == "--stop") {
            stop.marker = require_value("--stop");
        } else if (arg == "--expect") {
            expected_app = require_value("--expect");
            if (expected_app != "coremark" && expected_app != "hello_world") {
                std::cerr << "Error: --expect requires coremark or hello_world\n";
                return 2;
            }
        } else if (arg == "--drain") {
            if (!parse_u64(require_value("--drain"), &stop.drain)) {
                std::cerr << "Error: --drain must be a non-negative integer\n";
                return 2;
            }
        } else if (arg == "--uart-out") {
            uart_out_path = require_value("--uart-out");
        } else if (arg == "--summary-json") {
            summary_json_path = require_value("--summary-json");
        } else if (arg == "--retire-trace") {
            retire_trace_path = require_value("--retire-trace");
        } else if (arg == "--no-assert") {
            arm_assertions_after_reset = false;
        } else if (arg == "--numa-assign") {
            numa_assign = true;
        } else if (arg == "--quiet-summary") {
            quiet_summary = true;
        } else if (arg == "--save") {
            save_path = require_value("--save");
        } else if (arg == "--save-at") {
            if (!parse_u64(require_value("--save-at"), &save_at_cycle)) {
                std::cerr << "Error: --save-at must be a non-negative integer\n";
                return 2;
            }
        } else if (arg == "--restore") {
            restore_path = require_value("--restore");
        } else if (arg == "--stats") {
            stats_path = require_value("--stats");
        } else if (arg == "--regions") {
            regions_path = require_value("--regions");
        } else if (arg == "--stats-interval") {
            if (!parse_u64(require_value("--stats-interval"), &stats_interval) ||
                stats_interval == 0) {
                std::cerr << "Error: --stats-interval must be a positive integer\n";
                return 2;
            }
#ifdef FROST_NATIVE_SPI_FLASH
        } else if (arg == "--spi-flash") {
            spi_flash_path = require_value("--spi-flash");
#endif
        } else if (!arg.empty() && arg[0] == '+') {
            if (arg == "+verilator+noassert") {
                arm_assertions_after_reset = false;
            } else if (arg.rfind("+verilator+seed=", 0) == 0 ||
                       arg.rfind("+verilator+rand+reset=", 0) == 0) {
                std::cerr << "Error: Verilator random-start plusargs use '+' separators "
                             "(+verilator+rand+reset+<0|1|2>, +verilator+seed+<N>), not '='\n";
                return 2;
            } else if (arg.rfind("+verilator+seed+", 0) == 0) {
                uint64_t seed_u64 = 0;
                if (!parse_u64(arg.c_str() + 16, &seed_u64) ||
                    seed_u64 > static_cast<uint64_t>(INT_MAX)) {
                    std::cerr << "Error: +verilator+seed+<N> requires an integer in 0.." << INT_MAX
                              << "\n";
                    return 2;
                }
            } else if (arg.rfind("+verilator+rand+reset+", 0) == 0) {
                uint64_t mode_u64 = 0;
                if (!parse_u64(arg.c_str() + 22, &mode_u64) || mode_u64 > 2) {
                    std::cerr << "Error: +verilator+rand+reset+<mode> requires 0, 1, or 2\n";
                    return 2;
                }
            }
            verilator_args.push_back(argv[i]);
        } else {
            std::cerr << "Error: unrecognized argument '" << arg << "'\n";
            print_usage(argv[0]);
            return 2;
        }
    }

    if (!expected_app.empty()) {
        const char *required_stop = expected_app == "hello_world" ? kHelloMarker : kPassMarker;
        if (stop.marker != required_stop) {
            std::cerr << "Error: --expect " << expected_app << " requires --stop '" << required_stop
                      << "'\n";
            return 2;
        }
    }

    const bool withhold = startup_control == "bridge-withheld";
    if (!startup_control.empty()) {
        if (!startup_smoke) {
            std::cerr << "Error: --startup-control requires --startup-smoke\n";
            return 2;
        }
        for (const char *arg : verilator_args) {
            if (std::string_view(arg).find("+frost_startup_assertion_control=") == 0) {
                std::cerr << "Error: conflicting startup control plusarg\n";
                return 2;
            }
        }
        verilator_args.push_back(startup_control == "nic_reset"
                                     ? "+frost_startup_assertion_control=nic_reset"
                                     : "+frost_startup_assertion_control=bridge");
    }
    if (startup_smoke) {
        if (!kRandomStartCompiled || !kAssertionsCompiled) {
            std::cerr
                << "Error: --startup-smoke requires a build with RANDOM_START=1 and ASSERTIONS=1\n";
            return 2;
        }
        if (!arm_assertions_after_reset) {
            std::cerr << "Error: --startup-smoke cannot be combined with --no-assert or "
                         "+verilator+noassert\n";
            return 2;
        }
        if (runs_requested != 1) {
            std::cerr << "Error: --startup-smoke cannot be combined with --runs\n";
            return 2;
        }
        if (!save_path.empty() || save_at_cycle != 0 || !restore_path.empty()) {
            std::cerr << "Error: --startup-smoke cannot be combined with --save, --save-at, or "
                         "--restore\n";
            return 2;
        }
        if (!stats_path.empty() || !regions_path.empty() || !expected_app.empty() ||
            !retire_trace_path.empty()) {
            std::cerr << "Error: --startup-smoke cannot be combined with --stats, --regions, "
                         "--expect, or --retire-trace\n";
            return 2;
        }
    }

    if (runs_requested > 1) {
        if (!save_path.empty() || save_at_cycle != 0 || !restore_path.empty()) {
            std::cerr << "Error: --runs > 1 cannot be combined with --save, --save-at, or "
                         "--restore\n";
            return 2;
        }
        if (!stats_path.empty() || !regions_path.empty()) {
            std::cerr << "Error: --runs > 1 cannot be combined with --stats or --regions\n";
            return 2;
        }
        if (stop.marker.empty()) {
            std::cerr << "Error: --runs > 1 requires a non-empty --stop marker\n";
            return 2;
        }
    }

#ifndef FROST_NATIVE_SAVABLE
    if (!save_path.empty() || save_at_cycle != 0 || !restore_path.empty()) {
        std::cerr << "Error: checkpoint save/restore requires a build with SAVABLE=1\n";
        return 2;
    }
#else
    if (save_at_cycle != 0 && save_path.empty()) {
        std::cerr << "Error: --save-at requires --save <path>\n";
        return 2;
    }
#ifdef FROST_NATIVE_RANDOM_START
    if (save_at_cycle != 0 && save_at_cycle < kRandomStartMinCheckpointCycle) {
        std::cerr << "Error: --save-at requires cycle >= " << kRandomStartMinCheckpointCycle
                  << " in RANDOM_START=1 builds (after cold-reset image reload)\n";
        return 2;
    }
    if (!save_path.empty() && save_at_cycle == 0 && max_cycles != 0 &&
        max_cycles < kRandomStartMinCheckpointCycle) {
        std::cerr << "Error: --save requires --max-cycles >= " << kRandomStartMinCheckpointCycle
                  << " (or 0) in RANDOM_START=1 builds (after cold-reset image reload)\n";
        return 2;
    }
#endif
#endif

#ifdef FROST_NATIVE_SPI_FLASH
    // The boot lane's flash, read before any working-directory change.
    std::unique_ptr<SpiFlashPeer> spi_flash;
    if (!spi_flash_path.empty()) {
        if (!HasSpiPins<Vtop>::value) {
            std::cerr << "Error: this top has no SPI pins for --spi-flash\n";
            return 2;
        }
        std::ifstream in(spi_flash_path, std::ios::binary);
        if (!in) {
            std::cerr << "Error: cannot read --spi-flash file " << spi_flash_path << "\n";
            return 2;
        }
        std::vector<uint8_t> image((std::istreambuf_iterator<char>(in)),
                                   std::istreambuf_iterator<char>());
        std::cerr << "[spi-flash] " << spi_flash_path << ": " << image.size()
                  << " bytes at 0x04000000\n";
        spi_flash = std::make_unique<SpiFlashPeer>(std::move(image));
    }
#endif

    StagingGuard staging;
    std::string staging_error;
    if (!setup_image_staging(
            mem_dir, !save_path.empty(), !restore_path.empty(), &staging, &staging_error)) {
        std::cerr << "Error: " << staging_error << "\n";
        return 2;
    }

    // Resolve caller paths against the original working directory before any
    // cycle-18 cold-reset image reload keeps cwd inside staging.temp_dir.
    uart_out_path = resolve_from(staging.original_cwd, uart_out_path);
    summary_json_path = resolve_from(staging.original_cwd, summary_json_path);
    retire_trace_path = resolve_from(staging.original_cwd, retire_trace_path);
    save_path = resolve_from(staging.original_cwd, save_path);
    stats_path = resolve_from(staging.original_cwd, stats_path);
    regions_path = resolve_from(staging.original_cwd, regions_path);

    uint64_t cycles = 0;
    std::string uart_output;
    bool unchecked_prefix = false;
#ifdef FROST_NATIVE_SAVABLE
    Checkpoint checkpoint{};
    if (!restore_path.empty() || !save_path.empty()) {
        checkpoint.binary = file_digest("/proc/self/exe");
        checkpoint.controls = runtime_digest(threads_u64, numa_assign, verilator_args);
        checkpoint.arm_after_reset = arm_assertions_after_reset;
        if (restore_path.empty() || mem_dir_explicit) {
            const fs::path dir =
                restore_path.empty() ? staging.temp_dir : staging.original_cwd / mem_dir;
            for (size_t i = 0; i < checkpoint.images.size(); ++i) {
                checkpoint.images[i] = file_digest(dir / kImages[i]);
            }
        }
        if (!restore_path.empty()) {
            // Validate and deserialize the same private copy, even if a
            // concurrent save replaces the original path.
            fs::copy_file(staging.original_cwd / restore_path, "restore.ckpt");
            checkpoint =
                read_checkpoint("restore.ckpt", checkpoint, mem_dir_explicit, stop, uart_output);
            cycles = checkpoint.cycles;
            unchecked_prefix = cycles >= kArmCycle && !checkpoint.armed;
        }
    }
#endif

    auto ctx = std::make_unique<VerilatedContext>();
    ctx->fatalOnError(false);
    ctx->threads(static_cast<unsigned>(threads_u64));
    const char *numa_env = std::getenv("VERILATOR_NUMA_STRATEGY");
    if (!numa_assign && (numa_env == nullptr || std::strcmp(numa_env, "default") != 0)) {
        ctx->useNumaAssign(false);
    }
#ifdef FROST_NATIVE_RANDOM_START
    // Default RANDOM_START=1 builds to Verilator random-reset mode 2 (matching
    // +verilator+rand+reset+2 in tests/Makefile); explicit plusargs passed to
    // commandArgs below still override this default.
    ctx->randReset(2);
#endif
    ctx->commandArgs(static_cast<int>(verilator_args.size()), verilator_args.data());

    // Start every run with runtime assertions off before model construction and
    // time-zero evaluation, matching COCOTB_PLUSARGS += +verilator+noassert in
    // tests/Makefile. Checked builds arm them after cold reset through
    // frost_sim_assertions_enable() (hw/sim/sim_assertions.cpp).
    ctx->assertOn(false);
    if (frost_sim_assertions_enabled()) {
        std::cerr << "Error: simulation assertions remained enabled before reset\n";
        return 2;
    }

    bool assertions_armed_after_reset = false;
    bool assertions_ever_enabled = false;

    // Match cocotb's empty instance name. Verilator mixes the scope name into
    // random initialization, including predictor write controls at power-up.
    auto top = std::make_unique<Vtop>(ctx.get(), "");
    auto *root = top->rootp;

    // Match the idle port and reset-synchronizer setup of prepare_program_start
    // in verif/cocotb_tests/test_real_program.py.
    top->i_clk = 0;
    top->i_cpu_clk = 0;
    top->i_clk_div4 = 0;
    top->i_rst_n = 0;
    top->i_power_on_rst = 0;
    top->i_instr_mem_en = 0;
    top->i_instr_mem_we = 0;
    top->i_instr_mem_addr = 0;
    top->i_instr_mem_wrdata = 0;
    top->i_uart_rx = 1;
    top->i_external_interrupt = 0;
    top->i_jtag_tck = 0;
    top->i_jtag_tms = 0;
    top->i_jtag_tdi = 0;
    top->i_jtag_trst_n = 1;
    top->i_ddr_axi_rst_n = !startup_smoke;
    top->i_nic_tx_clk = 0;
    top->i_nic_rx_clk = 0;
    top->i_nic_tx_clk_ok = 0;
    top->i_nic_rx_clk_ok = 0;
    top->i_nic_phy_status = 15;
    top->i_nic_rx_raw_valid = 0;
    top->i_nic_rx_raw_data = 0;
    top->i_nic_rx_signal_ok = 0;
    top->i_nic_1g_tx_clk = 0;
    top->i_nic_1g_rx_clk = 0;
    top->i_nic_1g_tx_clk_ok = 0;
    top->i_nic_1g_rx_clk_ok = 0;
    init_optional_frost_inputs(*top);
#ifdef FROST_NATIVE_SPI_FLASH
    // A Verilated top's inputs start at 0, not at their port defaults. With a
    // flash the boot stages run, and they wait for the DDR controller's
    // calibrated and scrubbed bits (the port default of i_ddr_status).
    if (spi_flash) {
        start_spi_flash(*top);
    }
#endif
    root->frost__DOT__reset_synchronizer_shift_register = 7;
    root->frost__DOT__reset_synchronized = 1;
    root->frost__DOT__reset_div4_synchronizer_shift_register = 7;
#ifdef FROST_NATIVE_RANDOM_START
    set_cold_reset_image_load(root, 0);
#endif

    top->eval();
    assertions_ever_enabled = assertions_ever_enabled || frost_sim_assertions_enabled();

    auto &retire_fd =
        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__u_tomasulo__DOT__u_rob__DOT__retire_trace_fd;
    if (retire_fd != 0) {
        VL_FCLOSE_I(retire_fd);
        retire_fd = 0;
    }

#ifdef FROST_NATIVE_SAVABLE
    if (!restore_path.empty()) {
        VerilatedRestore in;
        in.open("restore.ckpt");
        if (!in.isOpen()) {
            throw std::runtime_error("cannot open staged checkpoint");
        }
        in >> *top;
        in.close();
        // Vtop serializes the context too. Do not repair inconsistent
        // evidence by setting time or re-arming assertions here.
        if (ctx->time() != checkpoint.simtime || top->i_clk != 0) {
            throw std::runtime_error("checkpoint model time or clock phase mismatch");
        }
        if (frost_sim_assertions_enabled() != checkpoint.armed) {
            throw std::runtime_error("checkpoint model assertion history mismatch");
        }
        assertions_armed_after_reset = checkpoint.armed;
        assertions_ever_enabled = assertions_ever_enabled || checkpoint.armed;
        // Never carry a serialized file descriptor integer across a restore.
        retire_fd = 0;
    }
#endif

    auto cleanup_staging = [&]() {
        if (!staging.original_cwd.empty()) {
            fs::current_path(staging.original_cwd);
            staging.original_cwd.clear();
        }
        if (!staging.temp_dir.empty()) {
            fs::remove_all(staging.temp_dir);
            staging.temp_dir.clear();
        }
    };

#ifdef FROST_NATIVE_RANDOM_START
    bool pending_image_reload = restore_path.empty();
    if (!pending_image_reload) {
        cleanup_staging();
    }
#else
    cleanup_staging();
#endif

    // Open --retire-trace after any checkpoint restore so VerilatedRestore
    // cannot overwrite retire_fd or leak an earlier descriptor.
    if (!retire_trace_path.empty()) {
        retire_fd = VL_FOPEN_NN(retire_trace_path.string(), "w");
        if (retire_fd == 0) {
            std::cerr << "Error: cannot open --retire-trace path " << retire_trace_path << "\n";
            return 2;
        }
    }

    // --stats samples the signals that frost_native.vlt exposes for it: the
    // retirement, branch and misprediction counts that feed the HPM counters
    // and the reorder buffer's occupancy.
    std::FILE *stats_file = nullptr;
    if (!stats_path.empty()) {
        stats_file = std::fopen(stats_path.c_str(), "w");
        if (stats_file == nullptr) {
            std::cerr << "Error: cannot open --stats path " << stats_path << "\n";
            return 2;
        }
    }
    ActivityCounters activity;
    RegionSpec region;
    RegionTotals region_totals;
    RegionTotals region_pending;
    int region_state = 0; // 0 before the start PC retires, 1 counting, 2 done
    uint64_t region_prev_pc1 = 0;
    uint64_t region_prev_pc2 = 0;
    if (!regions_path.empty() && !load_regions(regions_path, &region)) {
        std::cerr << "Error: cannot read --regions path " << regions_path << "\n";
        return 2;
    }
    const auto &stat_head_pc =
        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__u_tomasulo__DOT__u_rob__DOT__head_pc;
    const auto &stat_head_next_pc =
        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__u_tomasulo__DOT__u_rob__DOT__head_next_pc;
    const auto &stat_retired =
        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__instruction_retired_count;
    const auto &stat_branches =
        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__commit_branch_retired_count;
    const auto &stat_mispredicts =
        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__commit_branch_mispredict_count;
    const auto &stat_rob_count =
        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__u_tomasulo__DOT__u_rob__DOT__count;

    const uint64_t start_cycle = cycles;
    const bool pass_marker = stop.marker == kPassMarker;
    const bool hello_marker = stop.marker == kHelloMarker;
    uint64_t check_target = 0;
    uint64_t verdict_check_cycles = 0;
    bool uart_failed = uart_output.find("<<FAIL>>") != std::string::npos ||
                       uart_output.find("<<TRAP>>") != std::string::npos ||
                       (pass_marker && store_bench_restarted(uart_output));
    bool failed = ctx->gotError() || uart_failed;
    bool reached = stop.complete(cycles);
    if (!startup_smoke && !failed && reached) {
        std::cerr << "Error: checkpoint stop already complete, no cycles advanced\n";
    }
    bool saved_at_target = false;
#ifdef FROST_NATIVE_SAVABLE
    CheckpointTempFile implicit_save;
#endif

    const auto sim_start = SteadyClock::now();

    bool reset_failed = false;
#ifdef FROST_NATIVE_CACHED_START
    auto &reset_seen =
        root->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__gen_cached_tier__DOT__nic__DOT__u_front__DOT__reset_seen_q;
    if (cycles == 0) {
        // Discard settling edges on a fresh boot. Restored history belongs to the checkpoint.
        reset_seen = 0;
        if (!root->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__reset_request_soc) {
            std::cerr << "Error: NIC startup requires system reset\n";
            reset_failed = true;
        }
    }
#endif

    if (startup_smoke) {
        const uint64_t smoke_limit = kResetCycles + kStartupSmokeCycles;
        uint64_t smoke_total_retired = 0;
        std::vector<uint64_t> smoke_retired_pcs;
        smoke_retired_pcs.reserve(2);
        bool smoke_failed = ctx->gotError();
        bool smoke_trap = false;
        const auto &trap_taken =
            root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__dbg_trap_taken_q;
        top->i_nic_tx_clk_ok = 1;
        top->i_nic_rx_clk_ok = 1;
        uint64_t next_mac_edge = 1;
        // The loopback path needs both MAC edges in the same evaluation.
        // Include the system clock in that evaluation on coincident edges.
        auto drive_to_edge = [&](uint64_t time_ps, bool high) {
            while (next_mac_edge <= time_ps) {
                ctx->time(next_mac_edge);
                top->i_nic_tx_clk ^= 1;
                top->i_nic_rx_clk ^= 1;
                next_mac_edge += kMacHalfPeriod;
                if (ctx->time() == time_ps) {
                    break;
                }
                top->eval();
                if (ctx->gotError() || ctx->gotFinish()) {
                    return;
                }
            }
            ctx->time(time_ps);
            top->i_clk = high;
            top->eval();
        };

        for (uint64_t edge = 0; !reset_failed && !smoke_failed && !ctx->gotFinish() &&
                                !g_interrupted && edge < smoke_limit;
             ++edge) {
            drive_to_edge(1 + edge * kPeriod, true);
            if (ctx->gotError()) {
                smoke_failed = true;
                break;
            }
            if (ctx->gotFinish()) {
                break;
            }

            bool edge_changed = false;
            if ((edge & 1U) == 1U) {
                top->i_clk_div4 ^= 1;
                edge_changed = true;
            }
            if (edge == 0) {
                top->i_power_on_rst = 1;
                edge_changed = true;
            }
            if (edge == 7) {
                top->i_power_on_rst = 0;
                edge_changed = true;
            }
            if (edge == kResetCycles - 1) {
#ifdef FROST_NATIVE_CACHED_START
                if (!reset_seen) {
                    std::cerr << "Error: nic.u_front.reset_seen_q is low before reset release\n";
                    reset_failed = true;
                    break;
                }
#endif
                top->i_rst_n = 1;
                top->i_ddr_axi_rst_n = 1;
                edge_changed = true;
            }
            if (edge_changed) {
                top->eval();
                if (ctx->gotError()) {
                    smoke_failed = true;
                    break;
                }
                if (ctx->gotFinish()) {
                    break;
                }
            }

#ifdef FROST_NATIVE_RANDOM_START
            if (edge + 1 == kArmCycle && pending_image_reload) {
                set_cold_reset_image_load(root, 1);
                top->eval();
                cleanup_staging();
                pending_image_reload = false;
                if (ctx->gotError()) {
                    smoke_failed = true;
                    break;
                }
                if (ctx->gotFinish()) {
                    break;
                }
            }
#endif

#ifdef FROST_NATIVE_ASSERTIONS
            if (edge + 1 == kArmCycle && !withhold) {
                frost_sim_assertions_enable();
                if (!frost_sim_assertions_enabled()) {
                    std::cerr << "Error: simulation assertions failed to arm after reset\n";
                    return 2;
                }
                assertions_armed_after_reset = true;
            }
#endif
            assertions_ever_enabled = assertions_ever_enabled || frost_sim_assertions_enabled();

            if (!startup_control.empty() && edge + 1 == kResetCycles + 8) {
                if (frost_sim_assertions_enabled() == withhold ||
                    !inject_startup_probe(root, startup_control != "nic_reset", 0)) {
                    std::cerr << "Error: invalid assertion state or unavailable startup probe\n";
                    return 2;
                }
                std::cerr << "STARTUP_ASSERTION_CONTROL " << startup_control
                          << (withhold ? " withheld" : " armed") << "\n";
            }

            // A trap back to zero can separate two retirements at PC zero.
            if (edge >= kResetCycles && trap_taken) {
                smoke_trap = true;
            }
            if (edge >= kResetCycles && !root->frost__DOT__reset_synchronized) {
                const unsigned retired = static_cast<unsigned>(stat_retired) & 3U;
                const unsigned slots = retired > 2 ? 2U : retired;
                smoke_total_retired += slots;
                if (slots >= 1 && smoke_retired_pcs.size() < 2) {
                    smoke_retired_pcs.push_back(region_prev_pc1);
                }
                if (slots >= 2 && smoke_retired_pcs.size() < 2) {
                    smoke_retired_pcs.push_back(region_prev_pc2);
                }
            }
            region_prev_pc1 = stat_head_pc;
            region_prev_pc2 = stat_head_next_pc;

#ifdef FROST_NATIVE_SPI_FLASH
            if (spi_flash) {
                step_spi_flash(*top, *spi_flash);
            }
#endif
            drive_to_edge(kFallingEdge + edge * kPeriod, false);
            if (ctx->gotError()) {
                smoke_failed = true;
                break;
            }
            if (ctx->gotFinish()) {
                break;
            }
            ++cycles;
        }

        cleanup_staging();

        if (!smoke_failed && !g_interrupted && ctx->gotFinish()) {
            smoke_failed = true;
            std::cerr << "Error: startup smoke terminated early via HDL $finish at cycle "
                      << format_with_commas(cycles) << "\n";
        }
        assertions_ever_enabled = assertions_ever_enabled || frost_sim_assertions_enabled();
        const bool assertions_armed =
            kAssertionsCompiled && assertions_armed_after_reset && frost_sim_assertions_enabled();
        const uint64_t reset_synchronized =
            static_cast<uint64_t>(root->frost__DOT__reset_synchronized);
        const double wall_seconds = elapsed_seconds(sim_start);
        const char *smoke_reason = "startup_smoke";
        bool smoke_passed = false;

        if (reset_failed) {
            smoke_failed = true;
            smoke_reason = "startup_smoke_failed";
        } else if (smoke_failed) {
            smoke_reason = ctx->gotError() ? "hdl_error" : "hdl_finish";
        } else if (g_interrupted) {
            smoke_reason = "interrupted";
            smoke_failed = true;
        } else if (withhold ? assertions_ever_enabled : !assertions_armed) {
            smoke_reason = "startup_smoke_failed";
            smoke_failed = true;
            std::cerr << "Error: startup smoke failed: incorrect assertion state\n";
        } else if (!startup_control.empty() && !withhold) {
            smoke_reason = "startup_smoke_failed";
            smoke_failed = true;
            std::cerr << "Error: startup assertion did not fire\n";
        } else if (reset_synchronized != 0) {
            smoke_reason = "startup_smoke_failed";
            smoke_failed = true;
            std::cerr << "Error: startup smoke failed: core never left reset "
                         "(reset_synchronized="
                      << reset_synchronized << ")\n";
        } else if (smoke_trap) {
            smoke_reason = "startup_smoke_failed";
            smoke_failed = true;
            std::cerr << "Error: startup smoke failed: trap after reset\n";
        } else if (smoke_total_retired < 2 || smoke_retired_pcs.size() < 2 ||
                   smoke_retired_pcs[0] != 0 || smoke_retired_pcs[1] != 0) {
            smoke_reason = "startup_smoke_failed";
            smoke_failed = true;
            std::cerr << "Error: startup smoke failed: retired=" << smoke_total_retired << " pcs=[";
            for (size_t i = 0; i < smoke_retired_pcs.size(); ++i) {
                if (i > 0) {
                    std::cerr << ", ";
                }
                std::cerr << smoke_retired_pcs[i];
            }
            std::cerr << "]\n";
        } else {
            smoke_passed = true;
            if (withhold) {
                std::cout << "STARTUP_WITHHELD_ASSERTIONS_PASS\n";
            }
            std::cout << "STARTUP_SMOKE_PASS\n";
            std::cout.flush();
        }

        if (!write_startup_smoke_summary(summary_json_path,
                                         smoke_reason,
                                         cycles,
                                         wall_seconds,
                                         threads_u64,
                                         kAssertionsCompiled,
                                         assertions_armed,
                                         reset_synchronized,
                                         smoke_total_retired,
                                         smoke_retired_pcs,
                                         smoke_passed,
                                         smoke_failed)) {
            return 2;
        }
        if (!quiet_summary) {
            std::cerr << "--- FROST RTL startup smoke summary ---\n"
                      << "Stop reason      : " << smoke_reason << "\n"
                      << "Simulated cycles : " << format_with_commas(cycles) << "\n"
                      << "Total retired    : " << format_with_commas(smoke_total_retired) << "\n"
                      << std::fixed << std::setprecision(3) << "Wall time        : " << wall_seconds
                      << " s\n";
        }
        top->final();
        if (g_interrupted) {
            return 128 + static_cast<int>(g_interrupted);
        }
        return smoke_failed ? 1 : 0;
    }

    failed = failed || reset_failed;
    std::string uart_capture;
    uint64_t global_edge = cycles;
    uint64_t total_cycles = 0;
    uint64_t runs_completed = 0;
    std::vector<BootSummary> boots;
    boots.reserve(static_cast<size_t>(runs_requested));
    std::optional<uint64_t> coremark_ticks;
    const char *stop_reason = "timeout";
    bool passed = false;
    bool missed_save_target = false;

    for (uint64_t run_idx = 1; run_idx <= runs_requested; ++run_idx) {
        if (run_idx > 1) {
            uart_output.clear();
            stop.reset();
            cycles = 0;
            check_target = 0;
            verdict_check_cycles = 0;
            uart_failed = false;
            failed = false;
            reached = false;
            coremark_ticks.reset();
        }

        // Cocotb drives warm reset in the rising-edge callback after the
        // previous drain. The next 20 rises sample reset low. Cold reset
        // is already low before the first rise.
        const uint64_t reset_end = kResetCycles + (run_idx > 1);
        bool nic_access = false;
        bool restarted = !stop.marker.empty() && stop.entries > 1;
        if (restarted) {
            std::cerr << "Error: checkpoint includes a program restart without reset\n";
            failed = true;
        }
        const uint64_t boot_start_cycle = run_idx == 1 ? start_cycle : 0;

        while (!failed && !ctx->gotFinish() && !g_interrupted &&
               (max_cycles == 0 || cycles + verdict_check_cycles < max_cycles)) {
            if (reached) {
                if (cycles == boot_start_cycle || verdict_check_cycles == check_target) {
                    break;
                }
                // Freeze counters, checkpoints and traces at the measured endpoint.
                // Keep checking the actual RTL and collecting every CPU UART write.
                if (verdict_check_cycles == 0) {
#ifdef FROST_NATIVE_SAVABLE
                    if (!save_path.empty() && save_at_cycle == 0) {
                        stage_checkpoint(
                            implicit_save, save_path, checkpoint, cycles, stop, uart_output, *top);
                    }
#endif
                    if (retire_fd != 0) {
                        VL_FCLOSE_I(retire_fd);
                        retire_fd = 0;
                    }
                }
            }
            const uint64_t boot_edge = cycles + verdict_check_cycles;

            ctx->time(1 + global_edge * kPeriod);
            if (boot_edge >= reset_end && root->frost__DOT__uart_write_enable_from_cpu) {
                char ch = static_cast<char>(root->frost__DOT__uart_write_data_from_cpu);
                uart_output.push_back(ch);
                // Search across checkpoint and drain boundaries, including a
                // failure completed on the very last observation edge.
                const std::string_view uart(uart_output);
                if (uart.size() >= 8) {
                    const auto tail = uart.substr(uart.size() - 8);
                    uart_failed = tail == "<<FAIL>>" || tail == "<<TRAP>>";
                }
                std::fwrite(&ch, 1, 1, stdout);
                std::fflush(stdout);
                if (pass_marker && uart.size() >= kStoreBanner.size() &&
                    uart.substr(uart.size() - kStoreBanner.size()) == kStoreBanner &&
                    store_bench_restarted(uart)) {
                    std::cerr << "\nError: store_fill_bench restarted during boot " << run_idx
                              << " at cycle " << boot_edge + 1 << "\n";
                    uart_failed = true;
                }
                stop.observe(uart_output, boot_edge + 1);
            }

            // This is also asserted by software SYSRESET and debug reset.
            // It drives the common-clock CPU reset on this rising edge.
            const bool reset_requested =
                root->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__reset_request_soc;
            top->i_clk = 1;
            top->eval();
            // Both valid registered commit slots share
            // csr_priv. A trap or privilege return that
            // changes csr_priv sets flush_all on the same
            // edge and masks both valid bits. Count a zero
            // PC only in a valid slot.
            if (boot_edge >= reset_end) {
                if (reset_requested) {
                    stop.entries = 0;
                } else if (
                    stat_retired &&
                    root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__csr_priv ==
                        3) {
                    const bool first =
                        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__dbg_rob_commit_reg_valid &&
                        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__dbg_rob_commit_reg_pc ==
                            0;
                    const bool second =
                        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__dbg_rob_commit_2_reg_valid &&
                        root->frost__DOT__cpu_and_memory_subsystem__DOT__cpu__DOT__hart__DOT__cpu_inst__DOT__dbg_rob_commit_2_reg_pc ==
                            0;
                    stop.entries = std::min<uint64_t>(2, stop.entries + first + second);
                    if (stop.entries > 1 && !stop.marker.empty()) {
                        std::cerr << "Error: program restarted without reset at boot " << run_idx
                                  << " cycle " << boot_edge + 1 << " (PC 0)\n";
                        restarted = true;
                        failed = true;
                        break;
                    }
                }
            }
            // Program boots hold both MAC clocks low. The SoC registers
            // accesses on this edge and qualifies them with local reset.
            if (global_edge >= kResetCycles &&
                root->frost__DOT__cpu_and_memory_subsystem__DOT__soc__DOT__nic_access_q) {
                std::cerr << "Error: soc.nic_access_q asserted without NIC MAC clocks at boot "
                          << run_idx << " cycle " << boot_edge + 1
                          << ". Run cocotb with FROST_NIC_MAC_CLOCKS=1\n";
                nic_access = true;
                failed = true;
                break;
            }
            if (ctx->gotError()) {
                failed = true;
                break;
            }
            if (ctx->gotFinish()) {
                break;
            }

            bool edge_changed = false;
            if ((global_edge & 1U) == 1U) {
                top->i_clk_div4 ^= 1;
                edge_changed = true;
            }
            if (boot_edge == 0) {
                if (run_idx == 1) {
                    top->i_power_on_rst = 1;
                } else {
                    top->i_rst_n = 0;
                }
                edge_changed = true;
            }
            if (run_idx == 1 && boot_edge == 7) {
                top->i_power_on_rst = 0;
                edge_changed = true;
            }
            if (boot_edge + 1 == reset_end) {
#ifdef FROST_NATIVE_CACHED_START
                if (!reset_seen) {
                    std::cerr << "Error: nic.u_front.reset_seen_q is low before reset release\n";
                    reset_failed = true;
                    failed = true;
                    break;
                }
#endif
                top->i_rst_n = 1;
                edge_changed = true;
            }
            if (edge_changed) {
                top->eval();
                if (ctx->gotError()) {
                    failed = true;
                    break;
                }
                if (ctx->gotFinish()) {
                    break;
                }
            }

#ifdef FROST_NATIVE_RANDOM_START
            if (run_idx == 1 && boot_edge + 1 == kArmCycle && pending_image_reload) {
                // Reload the instruction memory, data BRAM and behavioral DDR after
                // cold-reset writes drain, matching load_program_images in
                // verif/cocotb_tests/test_real_program.py.
                set_cold_reset_image_load(root, 1);
                top->eval();
                cleanup_staging();
                pending_image_reload = false;
                if (ctx->gotError()) {
                    failed = true;
                    break;
                }
                if (ctx->gotFinish()) {
                    break;
                }
            }
#endif

#ifdef FROST_NATIVE_ASSERTIONS
            if (run_idx == 1 && boot_edge + 1 == kArmCycle && arm_assertions_after_reset) {
                frost_sim_assertions_enable();
                if (!frost_sim_assertions_enabled()) {
                    std::cerr << "Error: simulation assertions failed to arm after reset\n";
                    return 2;
                }
                assertions_armed_after_reset = true;
            }
#endif
            assertions_ever_enabled = assertions_ever_enabled || frost_sim_assertions_enabled();

            if (!reached && stats_file != nullptr && boot_edge >= kResetCycles) {
                const unsigned retired = static_cast<unsigned>(stat_retired) & 3U;
                activity.instructions += retired;
                activity.retire_cycles[retired > 2 ? 2 : retired] += 1;
                activity.branches += static_cast<unsigned>(stat_branches) & 3U;
                activity.mispredicts += static_cast<unsigned>(stat_mispredicts) & 3U;
                activity.rob_occupancy_sum += static_cast<unsigned>(stat_rob_count);
                if (region.enabled && region_state != 2) {
                    // This cycle's counts wait in region_pending until an instruction retires.
                    // The retirement count and the branch events are registered one clock after
                    // the commit enables and the head PCs, so the instructions that account for
                    // this clock's counts are the ones sampled in the previous clock.
                    const unsigned slots = retired > 2 ? 2U : retired;
                    region_pending.cycles += 1;
                    region_pending.rob_occupancy_sum += static_cast<unsigned>(stat_rob_count);
                    region_pending.retire_cycles[retired > 2 ? 2 : retired] += 1;
                    if (slots > 0) {
                        const uint64_t pc1 = region_prev_pc1;
                        const uint64_t pc2 = region_prev_pc2;
                        const bool two = slots > 1;
                        const bool start_hit =
                            pc1 == region.start_pc || (two && pc2 == region.start_pc);
                        const bool end_hit = pc1 == region.end_pc || (two && pc2 == region.end_pc);
                        if (region_state == 0) {
                            if (start_hit) {
                                // The cycle of the start PC is not counted; a start and an end that
                                // retire together bound an empty region.
                                region_state = end_hit ? 2 : 1;
                            }
                        } else {
                            const bool skip1 = region_skips(region, pc1);
                            const bool skip2 = two && region_skips(region, pc2);
                            // Branch events are counts, not tied to a slot. When the two
                            // instructions of a pair are on different sides of a skipped range,
                            // two events mean one in each; one event goes with the first.
                            const unsigned b = static_cast<unsigned>(stat_branches) & 3U;
                            const unsigned m = static_cast<unsigned>(stat_mispredicts) & 3U;
                            const bool straddles = two && skip1 != skip2;
                            region_totals.branches += straddles && b >= 2 ? 1U : (skip1 ? 0U : b);
                            region_totals.mispredicts +=
                                straddles && m >= 2 ? 1U : (skip1 ? 0U : m);
                            if (!skip1) {
                                region_totals.cycles += region_pending.cycles;
                                region_totals.rob_occupancy_sum += region_pending.rob_occupancy_sum;
                                for (int k = 0; k < 3; ++k) {
                                    region_totals.retire_cycles[k] +=
                                        region_pending.retire_cycles[k];
                                }
                            }
                            region_totals.instructions +=
                                (skip1 ? 0U : 1U) + (two && !skip2 ? 1U : 0U);
                            if (end_hit) {
                                region_state = 2; // the cycle of the end PC is the last counted
                            }
                        }
                        region_pending = RegionTotals();
                    }
                }
                // What retires in this clock is counted by the registered bus in the next one.
                region_prev_pc1 = stat_head_pc;
                region_prev_pc2 = stat_head_next_pc;
            }

#ifdef FROST_NATIVE_SPI_FLASH
            if (spi_flash) {
                step_spi_flash(*top, *spi_flash);
            }
#endif
            ctx->time(kFallingEdge + global_edge * kPeriod);
            top->i_clk = 0;
            top->eval();
            if (ctx->gotError()) {
                failed = true;
                break;
            }
            if (ctx->gotFinish()) {
                break;
            }

            ++global_edge;
            failed = uart_failed;
            if (reached) {
                ++verdict_check_cycles;
                continue;
            }
            ++cycles;

            if (stats_file != nullptr && cycles % stats_interval == 0) {
                write_stats_line(
                    stats_file, cycles, activity, uart_output.size(), false, region, region_totals);
            }

#ifdef FROST_NATIVE_SAVABLE
            if (!save_path.empty() && save_at_cycle != 0 && cycles == save_at_cycle) {
                CheckpointTempFile exact_save;
                stage_checkpoint(
                    exact_save, save_path, checkpoint, cycles, stop, uart_output, *top);
                exact_save.publish(save_path);
                saved_at_target = true;
            }
#endif
            reached = stop.complete(cycles);
            if (reached && pass_marker) {
                const bool coremark =
                    expected_app == "coremark" || frost_coremark::has_report(uart_output);
                const uint64_t window = coremark ? kCoreMarkCheckCycles : kVerdictCheckCycles;
                check_target = stop.drain < window ? window - stop.drain : 0;
            }
        }

        if (!failed && !g_interrupted && ctx->gotFinish()) {
            failed = true;
            if (!uart_failed) {
                std::cerr << "Error: simulation terminated early via HDL $finish at cycle "
                          << format_with_commas(cycles) << "\n";
            }
        }

        missed_save_target = save_at_cycle != 0 && !saved_at_target && !failed && !g_interrupted;
        const uint64_t boot_advanced_cycles = cycles - boot_start_cycle;
        const bool stopped_for_checkpoint =
            saved_at_target && save_at_cycle != 0 && max_cycles == save_at_cycle;
        passed = false;
        if (failed) {
            stop_reason = restarted         ? "program_restart"
                          : reset_failed    ? "nic_reset"
                          : nic_access      ? "nic_access"
                          : uart_failed     ? "uart_failure"
                          : ctx->gotError() ? "hdl_error"
                                            : "hdl_finish";
        } else if (g_interrupted) {
            stop_reason = "interrupted";
            failed = true;
        } else if (missed_save_target) {
            stop_reason = "missed_save";
            failed = true;
        } else if (boot_advanced_cycles == 0) {
            stop_reason = "no_progress";
            failed = !stop.marker.empty();
        } else if (!reached || verdict_check_cycles < check_target) {
            if (stopped_for_checkpoint) {
                stop_reason = "checkpoint";
            } else if (stop.marker.empty()) {
                stop_reason = "capture";
            } else {
                stop_reason = "timeout";
                failed = true;
                std::cerr << "Error: stop marker '" << stop.marker << "' "
                          << (reached     ? "verdict observation not completed within "
                              : stop.edge ? "drain not completed within "
                                          : "not reached within ")
                          << format_with_commas(cycles + verdict_check_cycles) << " cycles\n";
            }
        } else if (!pass_marker && !hello_marker) {
            stop_reason = "custom_marker";
        } else {
            stop_reason = "marker";
            if (hello_marker) {
                passed = uart_output == "[     0 s] Frost: Hello, world!\r\n";
            } else if (expected_app == "coremark" || frost_coremark::has_report(uart_output)) {
                constexpr std::string_view banner =
                    "\r\nBaremetal Coremark 1 iterations, assuming 10000 Hz FPGA clock.\r\n";
                const auto report = frost_coremark::parse_report(uart_output);
                passed =
                    report && report->ticks < cycles && report->iterations == 1 &&
                    uart_output.find(banner) == 0 &&
                    uart_output.find("Baremetal Coremark ", banner.size()) == std::string::npos;
                if (passed) {
                    coremark_ticks = report->ticks;
                } else {
                    std::cerr << "Error: CoreMark validation or reference CRC check failed\n";
                }
            } else {
                passed = frost_coremark::terminal_pass(uart_output) &&
                         uart_output.find("ERROR!") == std::string::npos;
            }
            if (!passed) {
                failed = true;
                stop_reason = "invalid_verdict";
                std::cerr << "Error: invalid or nonterminal workload verdict\n";
            }
        }

        assertions_ever_enabled = assertions_ever_enabled || frost_sim_assertions_enabled();
        if (runs_requested > 1 && !failed &&
            !(kAssertionsCompiled && assertions_armed_after_reset &&
              frost_sim_assertions_enabled())) {
            failed = true;
            passed = false;
            stop_reason = "assertions_not_armed";
            std::cerr << "Error: simulation assertions were not armed for boot " << run_idx << "\n";
        }

        boots.push_back(BootSummary{
            run_idx, cycles, stop.edge, verdict_check_cycles, uart_output.size(), passed});
        if (runs_requested > 1) {
            uart_capture.append(uart_output);
        }
        total_cycles += cycles;
        if (failed) {
            break;
        }
        ++runs_completed;
    }

    cleanup_staging();

    const double wall_seconds = elapsed_seconds(sim_start);
    const uint64_t advanced_cycles = total_cycles - start_cycle;
    const double cycles_per_second =
        wall_seconds > 0.0 ? static_cast<double>(advanced_cycles) / wall_seconds : 0.0;

    assertions_ever_enabled = assertions_ever_enabled || frost_sim_assertions_enabled();
    if ((!kAssertionsCompiled || !arm_assertions_after_reset) && assertions_ever_enabled) {
        std::cerr << "Error: simulation assertions were unexpectedly enabled\n";
        return 2;
    }
    const bool assertions_armed =
        kAssertionsCompiled && assertions_armed_after_reset && frost_sim_assertions_enabled();

#ifdef FROST_NATIVE_SAVABLE
    if (!save_path.empty() && save_at_cycle == 0 && !failed) {
        // Publish the measured endpoint only after the workload verdict passes
        // or the requested diagnostic stop completes.
        if (implicit_save.name.empty() && !g_interrupted) {
            stage_checkpoint(implicit_save, save_path, checkpoint, cycles, stop, uart_output, *top);
        }
        if (g_interrupted) {
            stop_reason = "interrupted";
            coremark_ticks.reset();
            passed = false;
            failed = true;
            if (!boots.empty()) {
                boots.back().passed = false;
            }
            if (runs_completed > 0) {
                --runs_completed;
            }
        } else {
            implicit_save.publish(save_path);
        }
    }
#endif
    if (!write_run_outputs(uart_out_path,
                           summary_json_path,
                           runs_requested > 1 ? uart_capture : uart_output,
                           coremark_ticks,
                           cycles,
                           total_cycles,
                           start_cycle,
                           runs_requested,
                           runs_completed,
                           boots,
                           stop,
                           verdict_check_cycles,
                           stop_reason,
                           wall_seconds,
                           threads_u64,
                           kAssertionsCompiled,
                           assertions_armed,
                           unchecked_prefix,
                           passed,
                           failed)) {
        return 2;
    }

    if (!quiet_summary) {
        if (!uart_output.empty() && uart_output.back() != '\n') {
            std::cerr << "\n";
        }
        const char *assertions_status = "disabled (not compiled)";
        if (kAssertionsCompiled) {
            if (assertions_armed) {
                assertions_status = "enabled after reset";
            } else if (!arm_assertions_after_reset) {
                assertions_status = "disabled";
            } else {
                assertions_status = "not yet armed (stopped in reset)";
            }
        }
        std::ostringstream rate_text;
        rate_text << format_with_commas(static_cast<uint64_t>(cycles_per_second + 0.5));
        std::cerr << "--- FROST RTL simulation summary ---\n";
        std::cerr << "Stop reason      : " << stop_reason << "\n";
        if (runs_requested > 1) {
            std::cerr << "Runs completed   : " << runs_completed << " / " << runs_requested << "\n";
        }
        if (verdict_check_cycles != 0) {
            std::cerr << "Verdict check    : " << verdict_check_cycles << " extra cycles\n";
        }
        std::cerr << "Simulated cycles : " << format_with_commas(cycles);
        if (runs_requested > 1) {
            std::cerr << " (total: " << format_with_commas(total_cycles) << ")";
        } else if (start_cycle != 0 && passed && stop.drain > 0) {
            std::cerr << " (" << format_with_commas(advanced_cycles) << " advanced; "
                      << format_with_commas(stop.edge) << " to stop marker + "
                      << format_with_commas(stop.drain) << " drain)";
        } else if (start_cycle != 0) {
            std::cerr << " (" << format_with_commas(advanced_cycles) << " advanced)";
        } else if (passed && stop.drain > 0) {
            std::cerr << " (" << format_with_commas(stop.edge) << " to stop marker + "
                      << format_with_commas(stop.drain) << " drain)";
        }
        std::cerr << "\n";
        if (coremark_ticks.has_value()) {
            std::cerr << "CoreMark ticks   : " << format_with_commas(*coremark_ticks) << "\n";
        }
        std::cerr << "RTL assertions   : " << assertions_status << "\n";
        if (unchecked_prefix) {
            std::cerr << "Checkpoint       : unchecked prefix\n";
        }
        std::cerr << std::fixed << std::setprecision(3) << "Wall time        : " << wall_seconds
                  << " s\n"
                  << "Simulation speed : " << rate_text.str()
                  << " cycles/s (threads: " << threads_u64 << ")\n";
    }

    if (retire_fd != 0) {
        VL_FCLOSE_I(retire_fd);
        retire_fd = 0;
    }

    if (stats_file != nullptr) {
        write_stats_line(
            stats_file, cycles, activity, uart_output.size(), true, region, region_totals);
        std::fclose(stats_file);
        stats_file = nullptr;
    }

    top->final();

    if (g_interrupted) {
        return 128 + static_cast<int>(g_interrupted);
    }
    if (missed_save_target) {
        std::cerr << "Error: --save-at cycle " << format_with_commas(save_at_cycle)
                  << " was not reached before simulation stopped at cycle "
                  << format_with_commas(cycles) << "\n";
        return 1;
    }
    return failed ? 1 : 0;
} catch (const std::exception &error) {
    std::cerr << "Error: " << error.what() << "\n";
    return 2;
}
