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

/* The transform takes external data and uses unsigned wrap throughout. */
#include <stddef.h>
#include <stdint.h>

#ifdef __clang__
const char payload_clang[] = __clang_version__;
#else
const char payload_gcc[] = __VERSION__;
#endif

uint64_t transform(uint64_t *values, size_t count)
{
    uint64_t total = 0;
    for (size_t i = 0; i < count; ++i) {
        uint64_t x = values[i];
        values[i] = ((x << 13) | (x >> 51)) ^ (x * 37 + 17);
        total += values[i];
    }
    return total;
}
