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

#ifndef VEC_UTIL_COMMON_H
#define VEC_UTIL_COMMON_H

#include <stdint.h>

enum event {
    ACTIVE = 0x20,
    GRP,
    MUL,
    DOT,
    FP,
    CRYPTO,
    LD,
    ST,
    FE,
    RAW,
    PORT,
    DESC,
    WAIT,
    ITER,
    BOTH,
    CONFIG
};
enum { CYCLES = 9, INSTRET = 10, NCOUNTERS = 11 };
enum { A, B, C };
enum pattern { I, D, ALT, WI, HI, F, WF, IX, RED_E8 };
typedef void (*kernel)(unsigned, void *, void *, uint64_t, uint64_t, uint64_t);
struct test {
    const char *name, *tier;
    kernel run;
    unsigned event, width, groups, unroll;
    unsigned beats[2], divisor[2];
    enum pattern input;
};
struct job {
    const struct test *test;
    uint64_t x, y, mask;
};
struct sample {
    uint64_t value[NCOUNTERS];
};
#ifdef MATRIX_SIM
enum { iterations = 8 };
#else
enum { iterations = 256 };
#endif

#define CASE(name, ...) extern void name(unsigned, void *, void *, uint64_t, uint64_t, uint64_t);
#include "matrix.def"
#undef CASE

enum { RESULT_REGS = 8, MAX_REGISTER_WORDS = 8 };
static _Alignas(64) uint64_t result[RESULT_REGS * MAX_REGISTER_WORDS];
static unsigned register_words;
#ifndef MATRIX_LINUX
// Keep identical data addresses across the three supervisor builds even
// when their page tables occupy different amounts of BSS.
#if defined(MATRIX_SIM) && defined(MATRIX_SMODE)
static _Alignas(65536) uint64_t data[512];
#elif defined(MATRIX_SIM)
static _Alignas(64) uint64_t data[512];
#else
static _Alignas(65536) uint64_t data[(2U << 20) / sizeof(uint64_t)];
#endif
#else
static uint64_t *data;
#endif
static unsigned passes = 7;
static const char *only;

static void invoke(const struct job *job, unsigned trips)
{
    job->test->run(trips, data, result, job->x, job->y, job->mask);
}

#endif
