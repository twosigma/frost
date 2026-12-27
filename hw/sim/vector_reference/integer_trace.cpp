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
#include <cstring>
#include <riscv/mmu.h>
#include <riscv/processor.h>
#include <riscv/simif.h>
#include <riscv/trap.h>

#include <array>
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <map>
#include <string>

class ReferenceHost : public simif_t
{
  public:
    cfg_t cfg;
    std::map<size_t, processor_t *> harts;
    // The instruction stream is the only mapped page. No data accesses.
    static constexpr uint64_t base = 0x80000000;
    alignas(4096) std::array<char, 4096> page{};
    char *addr_to_mem(reg_t addr) override
    {
        return addr - base < page.size() ? page.data() + (addr - base) : nullptr;
    }
    bool mmio_load(reg_t, size_t, uint8_t *) override { return false; }
    bool mmio_store(reg_t, size_t, const uint8_t *) override { return false; }
    void proc_reset(unsigned) override {}
    const cfg_t &get_cfg() const override { return cfg; }
    const std::map<size_t, processor_t *> &get_harts() const override { return harts; }
    const char *get_symbol(uint64_t) override { return nullptr; }
};

// Exchange little-endian 64-bit words and blocks of 32 complete vector
// registers with the cocotb driver. No instruction uses memory.
int main(int argc, char **argv)
{
    if (argc != 2)
        return 2;
    auto width = std::stoul(argv[1]);
    if (width != 128 && width != 256 && width != 512)
        return 2;
    std::string isa = "rv64gcv_zvbb_zvbc_zvkg_zvkned_zvknhb_zvl" + std::to_string(width) + "b";
    ReferenceHost host;
    host.cfg.isa = isa.c_str();
    host.cfg.hartids = {0};
    processor_t cpu(isa.c_str(), "MSU", &host.cfg, &host, 0, false, nullptr, std::cerr);
    host.harts[0] = &cpu;
    cpu.put_csr(CSR_MSTATUS, MSTATUS_VS | MSTATUS_FS);
    // Like the legality comparator, allow arithmetic restart on the forms
    // that FROST executes with nonzero vstart.
    auto &vu = cpu.VU;
    vu.vstart_alu = true;
    if (cpu.get_csr(CSR_VLENB) != width / 8)
        return 2;
    const size_t bytes = width * 4;
    if (!std::cin.read(reinterpret_cast<char *>(vu.reg_file), bytes))
        return 2;
    std::array<uint64_t, 6> record;
    size_t index = 0;
    while (std::cin.read(reinterpret_cast<char *>(record.data()), sizeof(record))) {
        const auto &[word, scalar, type, vl, start, rm] = record;
        try {
            vu.set_vl(1, 1, vl, type);
            vu.vstart->write(start);
            cpu.put_csr(CSR_VXRM, rm);
            cpu.put_csr(CSR_VXSAT, 0);
            cpu.get_state()->XPR.write(5, scalar);
            // Reuse the instruction page on long traces. Invalidate
            // the decoded instructions before replacing the page.
            size_t offset = index * 4 % host.page.size();
            if (offset == 0) {
                cpu.get_state()->pc = host.base;
                cpu.get_mmu()->flush_icache();
            }
            auto pc = host.base + offset;
            std::memcpy(host.addr_to_mem(pc), &word, 4);
            cpu.step(1);
            if (cpu.get_state()->pc != pc + 4) {
                std::cerr << "Spike exception " << cpu.get_csr(CSR_MCAUSE) << " at instruction "
                          << index << " (0x" << std::hex << word << ")\n";
                return 1;
            }
        } catch (trap_t &trap) {
            std::cerr << "Spike trap " << trap.cause() << " at instruction " << index << " (0x"
                      << std::hex << word << ")\n";
            return 1;
        }
        const uint64_t status[] = {
            vu.vl->read(), vu.vtype->read(), vu.vstart->read(), cpu.get_csr(CSR_VXSAT)};
        std::cout.write(reinterpret_cast<const char *>(status), sizeof(status));
        std::cout.write(reinterpret_cast<const char *>(vu.reg_file), bytes);
        ++index;
    }
    return std::cin.eof() && std::cin.gcount() == 0 && std::cout ? 0 : 2;
}
