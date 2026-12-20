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

/* One fixed-size pipe message per exec, also used by the signal handler. */
#ifndef FROST_RVA23_H
#define FROST_RVA23_H
#include <stdint.h>
#define ROWS 34
#define VERSION 1
struct report {
    int version, row, sig, code, policy, error;
    uint64_t address, fault_pc, site, raw, arg, other, checksum;
    uint64_t results[129];
    _Alignas(64) uint64_t blocks[24];
};
_Static_assert(sizeof(struct report) < 4096, "one atomic pipe write");
#endif
