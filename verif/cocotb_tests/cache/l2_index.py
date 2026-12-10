#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Independent address model for coherent L2 test fixtures."""


def l2_set(
    address: int,
    cache_bytes: int,
    ways: int = 4,
    line_bytes: int = 64,
    addr_width: int = 32,
) -> int:
    """Return the hashed set for physical test addresses."""
    off = line_bytes.bit_length() - 1
    wb = ways.bit_length() - 1
    sets = cache_bytes // (ways * line_bytes)
    bits = sets.bit_length() - 1
    index = (address >> off) & ((1 << bits) - 1)
    for bit in range(bits):
        high = off + bits + wb + bit
        if high < addr_width:
            index ^= ((address >> high) & 1) << (bits - 1 - bit)
    return index


def l2_alias(
    address: int,
    candidate: int,
    cache_bytes: int,
    ways: int = 4,
    line_bytes: int = 64,
    addr_width: int = 32,
) -> int:
    """Keep candidate's tag and offset while matching address's hashed set."""
    off = line_bytes.bit_length() - 1
    return candidate ^ (
        (
            l2_set(address, cache_bytes, ways, line_bytes, addr_width)
            ^ l2_set(candidate, cache_bytes, ways, line_bytes, addr_width)
        )
        << off
    )
