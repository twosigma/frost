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

#include <cstddef>
#include <cstdint>
#include <type_traits>

#include "verilated_save.h"

// Verilator 5.054 emits save and restore calls for queues, but provides no
// stream operators for them or for wide packed values inside containers.
// Its existing VlAssocArray serializer finds the VlWide overloads by ADL.
// Deduce the stream type so a future runtime overload with a concrete
// VerilatedSerialize or VerilatedDeserialize parameter takes precedence.
template <typename Stream, std::size_t Words>
std::enable_if_t<std::is_same_v<Stream, VerilatedSerialize>, Stream &>
operator<<(Stream &stream, const VlWide<Words> &value)
{
    return stream.write(value.data(), Words * sizeof(EData));
}

template <typename Stream, std::size_t Words>
std::enable_if_t<std::is_same_v<Stream, VerilatedDeserialize>, Stream &>
operator>>(Stream &stream, VlWide<Words> &value)
{
    return stream.read(value.data(), Words * sizeof(EData));
}

template <typename Stream, typename Value, std::size_t Bound>
std::enable_if_t<std::is_same_v<Stream, VerilatedSerialize>, Stream &>
operator<<(Stream &stream, const VlQueue<Value, Bound> &queue)
{
    stream << queue.atDefault() << static_cast<std::uint32_t>(queue.size());
    for (const Value &value : queue)
        stream << value;
    return stream;
}

template <typename Stream, typename Value, std::size_t Bound>
std::enable_if_t<std::is_same_v<Stream, VerilatedDeserialize>, Stream &>
operator>>(Stream &stream, VlQueue<Value, Bound> &queue)
{
    std::uint32_t count = 0;
    stream >> queue.atDefault() >> count;
    queue.clear();
    for (std::uint32_t i = 0; i < count; ++i) {
        Value value{};
        stream >> value;
        queue.push_back(value);
    }
    return stream;
}
