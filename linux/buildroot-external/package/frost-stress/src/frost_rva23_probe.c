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

/* Built for rv64gc. The profile code runs only after handler installation. */
#define _GNU_SOURCE
#include "frost_rva23.h"
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <ucontext.h>
#include <unistd.h>

typedef void (*leaf)(uint64_t *, void *, uint64_t, uint64_t);
extern leaf const probes[];
extern const uint8_t *const sites[];
extern char __ehdr_start[];
extern uint64_t transform(uint64_t *data, size_t count);
static struct report result;
static _Thread_local volatile unsigned tls;
static uint64_t input[257];

static void submit(void)
{
    ssize_t written = write(STDOUT_FILENO, &result, sizeof(result));
    _exit(written == (ssize_t) sizeof(result) ? 0 : 125);
}

static void fault(int sig, siginfo_t *info, void *context)
{
    const ucontext_t *uc = context;
    result.sig = sig;
    result.code = info->si_code;
    result.address = (uintptr_t) info->si_addr;
    result.fault_pc = uc->uc_mcontext.__gregs[0] - (uintptr_t) __ehdr_start;
    submit();
}

static void denied(void)
{
    result.error = errno;
    submit();
}

static void tagged(unsigned length)
{
    if (prctl(55, 1ul | ((unsigned long) length << 24), 0ul, 0ul, 0ul) < 0)
        denied();
    result.policy = prctl(56, 0ul, 0ul, 0ul, 0ul);
    if (result.policy < 0)
        denied();
}

int main(int argc, char **argv)
{
    if (argc != 2)
        return 2;
    unsigned id = (unsigned) strtoul(argv[1], NULL, 10);
    if (id > ROWS)
        return 2;
    tls = id + 1;
    if (tls != id + 1 || ((uintptr_t) __builtin_frame_address(0) & 15))
        return 3;
    result.version = VERSION;
    result.row = id;
    struct sigaction sa = {.sa_sigaction = fault, .sa_flags = SA_SIGINFO};
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGILL, &sa, NULL) || sigaction(SIGBUS, &sa, NULL) ||
        sigaction(SIGSEGV, &sa, NULL) || sigaction(SIGFPE, &sa, NULL))
        return 4;
    /* The launcher captures mappings before permitting the first profile op. */
    if (raise(SIGSTOP))
        return 5;
    if (id == ROWS) {
        for (unsigned i = 0; i < 257; i++)
            input[i] = UINT64_C(0xfedcba9876543210) * i + 3;
        result.checksum = transform(input, 257);
        submit();
    }
    const uint8_t *site = sites[id];
    result.site = (uintptr_t) site - (uintptr_t) __ehdr_start;
    memcpy(&result.raw, site, (site[0] & 3) == 3 ? 4 : 2);
    memset(result.results, 0xa5, sizeof(result.results));
    for (unsigned i = 0; i < 24; i++)
        result.blocks[i] = UINT64_C(0x8877665544332211) + i;
    void *block = result.blocks + 8;
    if (id == 10) {
        /* Write and execute via separate mappings. The leaf asks the kernel
         * to publish each instruction before jumping through the RX view. */
        int fd = memfd_create("rva23", 0);
        if (fd < 0 || ftruncate(fd, 4096))
            denied();
        void *rw = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        block = mmap(NULL, 4096, PROT_READ | PROT_EXEC, MAP_SHARED, fd, 0);
        if (rw == MAP_FAILED || block == MAP_FAILED)
            denied();
        result.arg = (uintptr_t) rw;
    }
    if (id == 18) {
        void *p = mmap(NULL, 4096, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED)
            denied();
        result.arg = (uintptr_t) p;
    }
    if (id == 21 || id == 25)
        result.arg = 0x1234;
    if (id == 33) {
        tagged(7);
        result.arg = UINT64_C(1) << 63;
        result.other = UINT64_C(1) << 62;
    }
    probes[id](result.results, block, result.arg, result.other);
    if (id == 33) {
        if (((result.policy >> 24) & 127) != 7)
            return 6;
        tagged(8);
    }
    submit();
}
