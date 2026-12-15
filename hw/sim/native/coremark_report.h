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

#pragma once

#include <array>
#include <charconv>
#include <cstdint>
#include <optional>
#include <string_view>
#include <system_error>

namespace frost_coremark
{
struct Report {
    uint64_t ticks;
    uint64_t iterations;
    bool performance;
};

inline bool has_report(std::string_view uart)
{
    return uart.find("Baremetal Coremark ") != uart.npos || uart.find("CoreMark Size") != uart.npos;
}

inline std::string_view next_line(std::string_view &uart)
{
    const size_t end = uart.find('\n');
    std::string_view line = uart.substr(0, end);
    uart.remove_prefix(end == uart.npos ? uart.size() : end + 1);
    if (!line.empty() && line.back() == '\r') {
        line.remove_suffix(1);
    }
    return line;
}

inline unsigned count_line(std::string_view uart, std::string_view expected)
{
    unsigned count = 0;
    while (!uart.empty()) {
        count += next_line(uart) == expected;
    }
    return count;
}

inline std::string_view field(std::string_view uart, std::string_view label)
{
    std::string_view value;
    while (!uart.empty()) {
        const auto line = next_line(uart);
        const size_t colon = line.find(':');
        if (colon == line.npos || colon < label.size() || line.substr(0, label.size()) != label ||
            line.substr(label.size(), colon - label.size()).find_first_not_of(" \t") != line.npos) {
            continue;
        }
        const size_t first = line.find_first_not_of(" \t", colon + 1);
        if (first == line.npos || !value.empty()) {
            return {};
        }
        value = line.substr(first, line.find_last_not_of(" \t") - first + 1);
    }
    return value;
}

inline std::optional<uint64_t> number(std::string_view text, int base = 10)
{
    if (text.empty()) {
        return std::nullopt;
    }
    uint64_t value = 0;
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value, base);
    if (result.ec != std::errc{} || result.ptr != text.data() + text.size()) {
        return std::nullopt;
    }
    return value;
}

inline std::optional<uint64_t> crc(std::string_view uart, std::string_view label)
{
    const auto value = field(uart, label);
    if (value.size() != 6 || value.substr(0, 2) != "0x") {
        return std::nullopt;
    }
    return number(value.substr(2), 16);
}

// A verdict starts on its own line. Only its UART terminator can follow.
inline bool terminal_pass(std::string_view uart)
{
    constexpr std::string_view marker = "<<PASS>>";
    const size_t pos = uart.find(marker);
    if (pos == uart.npos || (pos != 0 && uart[pos - 1] != '\n')) {
        return false;
    }
    auto tail = uart.substr(pos + marker.size());
    // The UART can insert a second CR before LF. Observation may end before LF arrives.
    if (!tail.empty() && tail.back() == '\n') {
        tail.remove_suffix(1);
    }
    return tail.size() <= 2 && tail.find_first_not_of('\r') == tail.npos;
}

inline std::optional<Report> parse_report(std::string_view uart)
{
    constexpr std::string_view success =
        "Correct operation validated. See README.md for run and reporting rules.";
    constexpr std::string_view ending = "\r\n<<PASS>>\r\n";
    for (const auto failure :
         {"<<FAIL>>", "<<TRAP>>", "ERROR", "Errors detected", "Cannot validate operation"}) {
        if (uart.find(failure) != uart.npos) {
            return std::nullopt;
        }
    }
    if (uart.size() < ending.size() || uart.substr(uart.size() - ending.size()) != ending ||
        !terminal_pass(uart) || count_line(uart, success) != 1 ||
        number(field(uart, "CoreMark Size")) != 666) {
        return std::nullopt;
    }
    const auto seed_crc = crc(uart, "seedcrc");
    const bool performance = seed_crc == 0xe9f5;
    constexpr std::array<uint64_t, 3> performance_crcs{0xe714, 0x1fd7, 0x8e3a};
    constexpr std::array<uint64_t, 3> validation_crcs{0xe3c1, 0x0747, 0x8d84};
    const auto &expected = performance ? performance_crcs : validation_crcs;
    const auto banner = performance ? "2K performance run parameters for coremark."
                                    : "2K validation run parameters for coremark.";
    if ((!performance && seed_crc != 0x18f2) || count_line(uart, banner) != 1 ||
        crc(uart, "[0]crclist") != expected[0] || crc(uart, "[0]crcmatrix") != expected[1] ||
        crc(uart, "[0]crcstate") != expected[2]) {
        return std::nullopt;
    }
    const auto ticks = number(field(uart, "Total 64-bit ticks"));
    const auto iterations = number(field(uart, "Iterations"));
    const auto final_crc = crc(uart, "[0]crcfinal");
    if (!ticks || *ticks == 0 || ticks != number(field(uart, "Total ticks")) || !iterations ||
        *iterations == 0 || !final_crc || (*iterations == 1 && final_crc != expected[0])) {
        return std::nullopt;
    }
    return Report{*ticks, *iterations, performance};
}
} // namespace frost_coremark
