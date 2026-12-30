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

#include "bench.h"

/* Access the large DDR arrays through addresses stored with the code.
 * A PC-relative reference from low BRAM can be out of range. */
#define DDR __attribute__((section(".ddr_bss"), aligned(64)))

static float rows[4 * CAPACITY] DDR;
static uint8_t output[136 * (CAPACITY / 32) + 2 * GUARD] DDR;
static uint8_t expected[136 * (CAPACITY / 32) + 2 * GUARD] DDR;

float *const input = rows;
uint8_t *const buffer = output;
uint8_t *const reference = expected;
