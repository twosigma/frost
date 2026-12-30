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

/* Shared measurement contract for the paired workload suite. */
#ifndef VEC_PERF_BENCH_H
#define VEC_PERF_BENCH_H
#include <stddef.h>
#include <stdint.h>
typedef void (*bench_fn)(void);
#ifdef VPERF_STABLE_LAYOUT
/* The m8 word-loop comparison covers one line in 8-byte steps. */
#define COPY_PLACEMENTS 8
extern const bench_fn copy_word_placements[COPY_PLACEMENTS];
extern const bench_fn copy_m8_placements[COPY_PLACEMENTS];
void bench_copy_pair(const char *name,
                     const bench_fn *scalar,
                     const bench_fn *vector,
                     void *output,
                     size_t bytes,
                     float tolerance);
#endif

void bench_pair(const char *name,
                bench_fn scalar,
                bench_fn vector,
                void *output,
                size_t bytes,
                float tolerance);
void bench_variant(const char *name,
                   bench_fn scalar,
                   bench_fn vector,
                   void *output,
                   size_t bytes,
                   float tolerance);
unsigned bench_workloads(void);
unsigned bench_crypto(void);
unsigned bench_failures(void);
#endif
