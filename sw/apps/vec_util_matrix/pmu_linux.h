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

#ifndef VEC_UTIL_LINUX_H
#define VEC_UTIL_LINUX_H

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#ifndef MATRIX_LINUX
#define MATRIX_LINUX 1
#endif
#include "matrix_common.h"
#include <linux/perf_event.h>
#include <malloc.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>

#define PRINT printf
#define ENV bracket
static const char *bracket = "B2";

static unsigned long ticks(void)
{
    unsigned long t;
    __asm__ volatile("rdtime %0" : "=r"(t)::"memory");
    return t;
}

static int init(int argc, char **argv)
{
    const char *alloc = "malloc";
    for (int i = 1; i < argc; ++i) {
        const char *arg = argv[i];
        if (!strcmp(arg, "--oneshot")) {
            bracket = "B4";
            continue;
        }
        if (++i == argc)
            goto usage;
        const char *s = argv[i];
        if (!strcmp(arg, "--kernel"))
            only = s;
        else if (!strcmp(arg, "--mode")) {
            if (!strcmp(s, "persistent"))
                bracket = "B2";
            else if (!strcmp(s, "syscall"))
                bracket = "B3";
            else if (!strcmp(s, "oneshot"))
                bracket = "B4";
            else
                goto usage;
        } else if (!strcmp(arg, "--alloc"))
            alloc = s;
        else if (!strcmp(arg, "--pmu")) {
            if (!strcmp(s, "all"))
                passes = 7;
            else if (!strcmp(s, "none"))
                passes = 0;
            else if (!strcmp(s, "passA"))
                passes = 1;
            else if (!strcmp(s, "passB"))
                passes = 2;
            else if (!strcmp(s, "passC"))
                passes = 4;
            else
                goto usage;
        } else
            goto usage;
    }
    if (bracket[1] == '4' && !only)
        only = "int_alu_e32_m4";
    const size_t bytes = 2U << 20;
    void *buf = memalign(bytes, bytes);
    if (!buf) {
        perror("memalign");
        return 0;
    }
    data = buf;
    if (!strcmp(alloc, "thp")) {
        if (madvise(buf, bytes, MADV_HUGEPAGE)) {
            perror("madvise");
            return 0;
        }
    } else if (!strcmp(alloc, "mlock")) {
        if (mlockall(MCL_CURRENT | MCL_FUTURE)) {
            perror("mlockall");
            return 0;
        }
    } else if (strcmp(alloc, "malloc") != 0) {
        goto usage;
    }
    unsigned long bytes_per_reg;
    __asm__ volatile("csrr %0, vlenb" : "=r"(bytes_per_reg));
    if (bytes_per_reg != 32 && bytes_per_reg != 64) {
        fprintf(stderr, "Requires VLEN 256 or 512\n");
        free(data);
        return 0;
    }
    register_words = bytes_per_reg / sizeof(uint64_t);
    return 1;
usage:
    fprintf(stderr,
            "vec_util_matrix [--kernel NAME] [--mode persistent|oneshot|syscall] "
            "[--oneshot] [--alloc malloc|thp|mlock] [--pmu all|passA|passB|passC|none]\n");
    return 0;
}

// Always open constrained selectors before the flexible vector range.
static const unsigned order[] = {9, 10, 8, 7, 6, 5, 4, 3};

struct group_read {
    uint64_t nr, enabled, running;
    struct {
        uint64_t value, id;
    } pair[8];
};

static int decode_group(const struct group_read *group,
                        ssize_t n,
                        const uint64_t *ids,
                        const unsigned *events,
                        struct sample *out)
{
    unsigned seen = 0;
    if (n != sizeof *group || group->nr != 8 || !group->running || group->enabled != group->running)
        return 0;
    for (int i = 0; i < 8; ++i) {
        int j = 0;
        while (j < 8 && ids[j] != group->pair[i].id)
            ++j;
        if (j == 8 || (seen & (1U << j)))
            return 0;
        seen |= 1U << j;
        out->value[order[j]] = group->pair[i].value;
    }
    if (!out->value[CYCLES] || (events[3] == ACTIVE && !out->value[3]))
        return 0;
    return 1;
}

static int
measure(const unsigned *events, struct sample *out, const struct job *job, unsigned trips)
{
    struct group_read group;
    int fd[8], opened = 0, leader = -1, ok = 0;
    uint64_t ids[8];
    for (int i = 0; i < 8; ++i) {
        struct perf_event_attr attr = {
            .size = sizeof attr,
            .type = PERF_TYPE_RAW,
            .config = events[order[i]],
            .disabled = i == 0,
            .pinned = i == 0,
            .exclude_kernel = 1,
            .exclude_hv = 1,
            .read_format = PERF_FORMAT_GROUP | PERF_FORMAT_ID | PERF_FORMAT_TOTAL_TIME_ENABLED |
                           PERF_FORMAT_TOTAL_TIME_RUNNING,
        };
        fd[i] = syscall(SYS_perf_event_open, &attr, 0, -1, leader, PERF_FLAG_FD_CLOEXEC);
        if (fd[i] < 0)
            goto error;
        ++opened;
        if (!i)
            leader = fd[i];
        if (ioctl(fd[i], PERF_EVENT_IOC_ID, &ids[i]))
            goto error;
    }
    if (ioctl(leader, PERF_EVENT_IOC_RESET, PERF_IOC_FLAG_GROUP) ||
        ioctl(leader, PERF_EVENT_IOC_ENABLE, PERF_IOC_FLAG_GROUP))
        goto error;
    unsigned long start = ticks();
    invoke(job, trips);
    unsigned long elapsed = ticks() - start;
    if (ioctl(leader, PERF_EVENT_IOC_DISABLE, PERF_IOC_FLAG_GROUP))
        goto error;
    ssize_t n = read(leader, &group, sizeof group);
    if (n < 0)
        goto error;
    if (!decode_group(&group, n, ids, events, out))
        goto invalid;
    PRINT("VECUTIL_TIME,%s,%s,%u,%u,%lu,%lu\n",
          job->test->name,
          ENV,
          events[4],
          trips,
          elapsed,
          out->value[CYCLES]);
    ok = 1;
    goto done;
invalid:
    fprintf(stderr, "Incomplete, multiplexed or inactive PMU group\n");
    goto done;
error:
    perror("vector perf group");
done:
    while (opened)
        close(fd[--opened]);
    return ok;
}

// A paired wall-time control outside the PMU window. Each short call
// consumes its inputs and drains before the next possible discard.
static void stress(const struct job *job)
{
    for (int calls = 0; calls <= 1; ++calls) {
        unsigned long start = ticks();
        for (unsigned i = 0; i < iterations; ++i) {
            invoke(job, 1);
            if (calls)
                (void) syscall(SYS_getpid);
        }
        PRINT(
            "VECUTIL_SYSCALL,%s,%u,%d,%lu\n", job->test->name, iterations, calls, ticks() - start);
    }
}
#endif
