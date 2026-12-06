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

"""Independent address model for four-way, 64-byte coherent L2 test fixtures."""


def l2_set(address: int, cache_bytes: int) -> int:
    """Return the hashed set for 32-bit physical test addresses."""
    bits = (cache_bytes // 256).bit_length() - 1
    index = (address >> 6) & ((1 << bits) - 1)
    for bit in range(bits):
        high = 6 + bits + 2 + bit
        if high < 32:
            index ^= ((address >> high) & 1) << (bits - 1 - bit)
    return index


def l2_alias(address: int, candidate: int, cache_bytes: int) -> int:
    """Keep candidate's tag and offset while matching address's hashed set."""
    return candidate ^ (
        (l2_set(address, cache_bytes) ^ l2_set(candidate, cache_bytes)) << 6
    )
