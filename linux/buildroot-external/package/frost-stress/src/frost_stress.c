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

/*
 * FROST userspace boot stress for the OpenSBI + Sv39 kernel.
 *
 * The test inittab runs it after rcS and before getty; hardware regression
 * invokes it from the Debian shell. The summary and result token are:
 *
 *   FROST_USERSPACE_STRESS: forks=.. pages=.. ticks=.. execs=.. futex=..
 *       atomics=.. cycles=.. instret=.. time=.. ipc_x1000=.. verdict=..
 *   FROST_USERSPACE_STRESS_PASS   (or _FAIL)
 *
 * Read cycle and instret through the SBI PMU with perf_event_open; the kernel
 * disables userspace rdcycle. Read time with rdtime. Unreadable counters produce
 * ``counters=unavailable`` (phase 5).
 *
 * ``--counters`` measures a child from exec to exit, like ``perf stat``:
 *
 *   FROST_COUNTERS: scope=exec-child cycles=.. instret=.. time=.. ipc_x1000=.. verdict=PASS
 *   FROST_COUNTERS: scope=exec-child counters=unavailable verdict=FAIL
 *
 * Exit code 0 means PASS. Failures print verdict=FAIL(reason) and exit nonzero;
 * inittab ignores the status, so consumers must check the token.
 */

#include <errno.h>
#include <fcntl.h>
#include <linux/perf_event.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define SHM_PATH "/frost_stress.shm"
#define TICK_TARGET 60
#define EXEC_CHILDREN 12
#define FUTEX_ROUNDS 64
#define ATOMIC_INCS 20000u
#define COUNTER_WORK_ITERS 200000u

/* Shared page layout (a MAP_SHARED mapping of the file SHM_PATH). */
struct shared {
    volatile uint32_t futex_word; /* ping-pong turn: 0 = parent, 1 = child */
    volatile uint32_t rounds_child;
    volatile uint32_t counter;    /* atomic-add contention target         */
    volatile uint32_t child_done; /* child's atomics phase complete       */
    volatile uint32_t go;         /* barrier: parent releases the child   */
};

static volatile sig_atomic_t g_ticks;

static void alarm_handler(int sig)
{
    (void) sig;
    g_ticks++;
}

/* ---- The time CSR (phase 5 and --counters) ---- */

/* Numeric addresses under a zicsr arch push make these independent of -march.
 * .option arch needs binutils 2.38 or newer. */
#define RD_CSR(num)                                                                                \
    ({                                                                                             \
        unsigned long __v;                                                                         \
        __asm__ volatile(".option push\n"                                                          \
                         ".option arch, +zicsr\n"                                                  \
                         "csrr %0, " #num "\n"                                                     \
                         ".option pop"                                                             \
                         : "=r"(__v));                                                             \
        __v;                                                                                       \
    })

/* The 64-bit time CSR. Userspace can read it: the kernel leaves
 * scounteren.TM set. */
static uint64_t read_time64(void)
{
    return RD_CSR(0xc01);
}

/* The volatile sink requires the final store. The instret floor depends on
 * the emitted loop, checked in tests/test_linux_stress.py. */
static volatile uint32_t g_work_sink;

static void counter_workload(void)
{
    uint32_t x = 0x1234567u;
    for (uint32_t i = 0; i < COUNTER_WORK_ITERS; i++)
        x = x * 1664525u + 1013904223u;
    g_work_sink = x;
}

/* Both processes use timed futex waits. */
static long futex(volatile uint32_t *addr, int op, uint32_t val)
{
    return syscall(SYS_futex, addr, op, val, NULL, NULL, 0);
}
#define FUTEX_WAIT_OP 0
#define FUTEX_WAKE_OP 1
#define PEER_WAIT_SLICE_NS (50L * 1000L * 1000L)
#ifndef PEER_WAIT_TIMEOUT_S
#define PEER_WAIT_TIMEOUT_S 30
#endif
#ifndef SYS_pidfd_open
#define SYS_pidfd_open 434
#endif

static long futex_wait_timeout(volatile uint32_t *addr, uint32_t val, const struct timespec *ts)
{
    return syscall(SYS_futex, addr, FUTEX_WAIT_OP, val, ts, NULL, 0);
}

static int monotonic_ns(uint64_t *out)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0)
        return 0;
    *out = (uint64_t) ts.tv_sec * 1000000000ULL + (uint64_t) ts.tv_nsec;
    return 1;
}

/* Bound one shared-word wait while checking for peer exit. */
static int wait_peer_word(volatile uint32_t *addr,
                          uint32_t blocked_val,
                          pid_t peer,
                          int *peer_reaped,
                          int *peer_status,
                          const char **fail_reason)
{
    uint64_t start_ns = 0;
    if (!monotonic_ns(&start_ns)) {
        *fail_reason = "peer-clock";
        return 0;
    }
    uint64_t limit_ns = (uint64_t) PEER_WAIT_TIMEOUT_S * 1000000000ULL;
    while (__atomic_load_n(addr, __ATOMIC_ACQUIRE) == blocked_val) {
        if (peer > 0 && !*peer_reaped) {
            int st = 0;
            pid_t r = waitpid(peer, &st, WNOHANG);
            if (r == peer) {
                *peer_reaped = 1;
                *peer_status = st;
                if (__atomic_load_n(addr, __ATOMIC_ACQUIRE) != blocked_val)
                    break;
                *fail_reason = "peer-exit";
                return 0;
            }
            if (r < 0 && errno != EINTR) {
                if (errno == ECHILD)
                    *peer_reaped = 1;
                *fail_reason = "peer-wait";
                return 0;
            }
        } else if (peer > 0) {
            *fail_reason = "peer-exit";
            return 0;
        }
        uint64_t now_ns = 0;
        if (!monotonic_ns(&now_ns)) {
            *fail_reason = "peer-clock";
            return 0;
        }
        uint64_t elapsed_ns = (now_ns >= start_ns) ? (now_ns - start_ns) : 0;
        if (elapsed_ns >= limit_ns) {
            if (__atomic_load_n(addr, __ATOMIC_ACQUIRE) != blocked_val)
                break;
            *fail_reason = "peer-timeout";
            return 0;
        }
        uint64_t rem_ns = limit_ns - elapsed_ns;
        uint64_t wait_ns =
            (rem_ns < (uint64_t) PEER_WAIT_SLICE_NS) ? rem_ns : (uint64_t) PEER_WAIT_SLICE_NS;
        struct timespec slice = {0, (long) wait_ns};
        if (futex_wait_timeout(addr, blocked_val, &slice) < 0 && errno != EAGAIN &&
            errno != EINTR && errno != ETIMEDOUT) {
            *fail_reason = "peer-futex";
            return 0;
        }
    }
    if (__atomic_load_n(addr, __ATOMIC_ACQUIRE) == (blocked_val ^ 1u))
        return 1;
    *fail_reason = "peer-word";
    return 0;
}

/* Poll for final peer exit with a fresh monotonic deadline. */
static int wait_peer_exit(pid_t peer, int *peer_reaped, int *peer_status, const char **fail_reason)
{
    if (*peer_reaped)
        return 1;
    uint64_t start_ns = 0;
    if (!monotonic_ns(&start_ns)) {
        *fail_reason = "peer-clock";
        return 0;
    }
    uint64_t limit_ns = (uint64_t) PEER_WAIT_TIMEOUT_S * 1000000000ULL;
    for (;;) {
        int st = 0;
        pid_t r = waitpid(peer, &st, WNOHANG);
        if (r == peer) {
            *peer_reaped = 1;
            *peer_status = st;
            return 1;
        }
        if (r < 0 && errno != EINTR) {
            if (errno == ECHILD)
                *peer_reaped = 1;
            *fail_reason = "peer-wait";
            return 0;
        }
        uint64_t now_ns = 0;
        if (!monotonic_ns(&now_ns)) {
            *fail_reason = "peer-clock";
            return 0;
        }
        uint64_t elapsed_ns = (now_ns >= start_ns) ? (now_ns - start_ns) : 0;
        if (elapsed_ns >= limit_ns) {
            r = waitpid(peer, &st, WNOHANG);
            if (r == peer) {
                *peer_reaped = 1;
                *peer_status = st;
                return 1;
            }
            if (r < 0 && errno == ECHILD) {
                *peer_reaped = 1;
                *fail_reason = "peer-wait";
                return 0;
            }
            *fail_reason = "peer-timeout";
            return 0;
        }
        uint64_t rem_ns = limit_ns - elapsed_ns;
        uint64_t wait_ns =
            (rem_ns < (uint64_t) PEER_WAIT_SLICE_NS) ? rem_ns : (uint64_t) PEER_WAIT_SLICE_NS;
        struct timespec slice = {0, (long) wait_ns};
        nanosleep(&slice, NULL);
    }
}

static void cleanup_peer(struct shared *sh, pid_t peer, int peer_reaped)
{
    if (!peer_reaped && peer > 0) {
        int st = 0;
        const char *why;
        kill(peer, SIGKILL);
        (void) wait_peer_exit(peer, &peer_reaped, &st, &why);
    }
    if (sh) {
        munmap((void *) sh, 4096);
        unlink(SHM_PATH);
    }
}

static int readable(int fd)
{
    struct pollfd p = {fd, POLLIN, 0};
    return poll(&p, 1, PEER_WAIT_TIMEOUT_S * 1000) == 1 && (p.revents & POLLIN);
}

static int wait_child(pid_t pid, int *st)
{
    int fd = (int) syscall(SYS_pidfd_open, pid, 0);
    if (fd < 0) {
        int done = 0;
        const char *why;
        if (wait_peer_exit(pid, &done, st, &why))
            return 1;
        cleanup_peer(NULL, pid, done);
        return 0;
    }
    (void) readable(fd);
    close(fd);
    pid_t r = waitpid(pid, st, WNOHANG);
    if (!r)
        cleanup_peer(NULL, pid, 0);
    return r == pid;
}

static struct shared *map_shared(int create)
{
    int flags = create ? (O_RDWR | O_CREAT | O_TRUNC) : O_RDWR;
    int fd = open(SHM_PATH, flags, 0600);
    if (fd < 0)
        return NULL;
    if (create && ftruncate(fd, 4096) != 0) {
        close(fd);
        unlink(SHM_PATH);
        return NULL;
    }
    void *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (create && p == MAP_FAILED)
        unlink(SHM_PATH);
    return (p == MAP_FAILED) ? NULL : (struct shared *) p;
}

/* ---- child mode: --child <n> does brief work and exits with a code ---- */
static int run_exec_child(const char *arg)
{
    unsigned n = (unsigned) atoi(arg);
    volatile unsigned acc = n;
    for (unsigned i = 0; i < 5000; i++)
        acc = acc * 1664525u + 1013904223u;
    struct timespec ts = {0, 1000000}; /* 1 ms: bounce through the scheduler */
    nanosleep(&ts, NULL);
    return (int) ((n + (acc & 0)) % 64); /* deterministic per-child status */
}

/* ---- child mode: --stress-child runs the futex + atomics peer ---- */
static int run_stress_child(void)
{
    struct shared *sh = map_shared(0);
    if (!sh)
        return 97;

    /* Futex ping-pong: child waits for turn 1, flips to 0, wakes parent. */
    const char *why;
    for (int r = 0; r < FUTEX_ROUNDS; r++) {
        if (!wait_peer_word(&sh->futex_word, 0, 0, NULL, NULL, &why))
            return 98;
        sh->rounds_child++;
        __atomic_store_n(&sh->futex_word, 0, __ATOMIC_RELEASE);
        if (futex(&sh->futex_word, FUTEX_WAKE_OP, 1) < 0)
            return 100;
    }

    /* Barrier, then atomic-add contention. */
    if (!wait_peer_word(&sh->go, 0, 0, NULL, NULL, &why))
        return 99;
    for (uint32_t i = 0; i < ATOMIC_INCS; i++)
        __atomic_fetch_add(&sh->counter, 1, __ATOMIC_RELAXED);
    __atomic_store_n(&sh->child_done, 1, __ATOMIC_RELEASE);
    if (futex(&sh->child_done, FUTEX_WAKE_OP, 1) < 0)
        return 100;
    return 0;
}

static const char *g_self; /* executable path for child re-exec */

static const char *resolve_self(const char *fallback)
{
    /* Use /proc/self/exe directly when accessible so re-exec keeps working
     * from any directory and even if the binary is renamed after starting. */
    if (access("/proc/self/exe", X_OK) == 0)
        return "/proc/self/exe";
    return fallback;
}

static pid_t spawn(const char *mode, const char *arg)
{
    pid_t pid = fork();
    if (pid == 0) {
        char *argv[4];
        argv[0] = (char *) g_self;
        argv[1] = (char *) mode;
        argv[2] = (char *) arg;
        argv[3] = NULL;
        execv(g_self, argv);
        _exit(126);
    }
    return pid;
}

/* ---- Copy-on-write, demand paging, perf counters ---- */

#define COW_BYTES (64 * 1024)
#define ANON_PAGES 256

/* fork() without exec: the child rewrites a heap buffer through a volatile
 * pointer, rereads it to verify its own stores, and exits with a nonzero
 * checksum; the parent's copy must stay untouched. Returns 2 on success, 0 on
 * any failure. */
static int cow_phase(void)
{
    uint8_t *buf = malloc(COW_BYTES);
    if (!buf)
        return 0;
    volatile uint8_t *vbuf = buf;
    for (int i = 0; i < COW_BYTES; i++)
        vbuf[i] = (uint8_t) (i * 7);
    int forks = 0;
    for (int round = 0; round < 2; round++) {
        uint8_t mask = (uint8_t) (0x5au + (unsigned) round);
        pid_t pid = fork();
        if (pid < 0) {
            free(buf);
            return 0;
        }
        if (pid == 0) {
            for (int i = 0; i < COW_BYTES; i++)
                vbuf[i] = (uint8_t) (((uint8_t) (i * 7)) ^ mask);
            unsigned hash = 0x1357u ^ (unsigned) round;
            for (int i = 0; i < COW_BYTES; i++) {
                uint8_t got = vbuf[i];
                uint8_t exp = (uint8_t) (((uint8_t) (i * 7)) ^ mask);
                if (got != exp)
                    _exit(64);
                hash = ((hash << 5) ^ (hash >> 3) ^ (unsigned) got) & 0xffffu;
            }
            _exit(1 + (int) (hash % 63u));
        }
        int st = 0;
        if (!wait_child(pid, &st) || !WIFEXITED(st)) {
            free(buf);
            return 0;
        }
        unsigned want = 0x1357u ^ (unsigned) round;
        for (int i = 0; i < COW_BYTES; i++) {
            uint8_t exp = (uint8_t) (((uint8_t) (i * 7)) ^ mask);
            want = ((want << 5) ^ (want >> 3) ^ (unsigned) exp) & 0xffffu;
        }
        if (WEXITSTATUS(st) != 1 + (int) (want % 63u)) {
            free(buf);
            return 0;
        }
        for (int i = 0; i < COW_BYTES; i++) {
            if (vbuf[i] != (uint8_t) (i * 7)) {
                free(buf);
                return 0; /* the child's writes leaked into the parent */
            }
        }
        forks++;
    }
    free(buf);
    return forks;
}

/* Anonymous mapping walked page by page: each first touch is a demand fault
 * through the page-table walker, each write a store fault (Svade). Returns
 * the page count on success, 0 on failure. */
static int anon_phase(void)
{
    size_t len = (size_t) ANON_PAGES * 4096;
    uint8_t *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED)
        return 0;
    for (int i = 0; i < ANON_PAGES; i++) {
        if (p[(size_t) i * 4096] != 0) /* fresh anonymous pages read as zero */
            return 0;
        p[(size_t) i * 4096 + 17] = (uint8_t) i;
    }
    for (int i = 0; i < ANON_PAGES; i++)
        if (p[(size_t) i * 4096 + 17] != (uint8_t) i)
            return 0;
    if (munmap(p, len) != 0)
        return 0;
    return ANON_PAGES;
}

static int perf_open(uint32_t config)
{
    struct perf_event_attr attr;
    memset(&attr, 0, sizeof(attr));
    attr.type = PERF_TYPE_HARDWARE;
    attr.size = sizeof(attr);
    attr.config = config;
    attr.disabled = 1;
    /* No :u/:k filtering: the SBI PMU without Sscofpmf advertises none. */
    return (int) syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0);
}

/* Count another task from exec, including descendants, as perf stat does. */
static int perf_open_child(uint32_t config, pid_t pid)
{
    struct perf_event_attr attr;
    memset(&attr, 0, sizeof(attr));
    attr.type = PERF_TYPE_HARDWARE;
    attr.size = sizeof(attr);
    attr.config = config;
    attr.disabled = 1;
    attr.inherit = 1;        /* count the task's descendants too */
    attr.enable_on_exec = 1; /* start counting when it execs, not before */
    return (int) syscall(SYS_perf_event_open, &attr, pid, -1, -1, 0);
}

static int perf_read(int fd, uint64_t *value)
{
    return read(fd, value, sizeof(*value)) == (ssize_t) sizeof(*value) ? 0 : -1;
}

/* Phase 5: cycle, instret and time deltas around counter_workload(). Returns 1
 * with the three deltas written, or 0 when the counters cannot be read. */
static int counter_deltas(uint64_t *cycles, uint64_t *instret, uint64_t *time)
{
    *cycles = 0;
    *instret = 0;
    *time = 0;
    int ok = 0;
    int fd_cycles = perf_open(PERF_COUNT_HW_CPU_CYCLES);
    int fd_instr = perf_open(PERF_COUNT_HW_INSTRUCTIONS);
    if (fd_cycles >= 0 && fd_instr >= 0) {
        uint64_t c1 = 0, i1 = 0;
        ioctl(fd_cycles, PERF_EVENT_IOC_RESET, 0);
        ioctl(fd_instr, PERF_EVENT_IOC_RESET, 0);
        ioctl(fd_cycles, PERF_EVENT_IOC_ENABLE, 0);
        ioctl(fd_instr, PERF_EVENT_IOC_ENABLE, 0);
        uint64_t t0 = read_time64();
        counter_workload();
        uint64_t t1 = read_time64();
        ioctl(fd_cycles, PERF_EVENT_IOC_DISABLE, 0);
        ioctl(fd_instr, PERF_EVENT_IOC_DISABLE, 0);
        if (perf_read(fd_cycles, &c1) == 0 && perf_read(fd_instr, &i1) == 0) {
            *cycles = c1;
            *instret = i1;
            *time = t1 - t0;
            ok = 1;
        }
    }
    if (fd_cycles >= 0)
        close(fd_cycles);
    if (fd_instr >= 0)
        close(fd_instr);
    return ok;
}

/* Cycles and instructions retired by a child, counted from its exec to its
 * exit. Returns 1 with the counts and the elapsed time written, 0 on any
 * failure.
 *
 * Two pipes make the child wait until the parent opens its events before exec.
 * enable_on_exec excludes fork and the handshake; inherit includes descendants.
 * Reading after exit checks that the kernel retains the dead task's counts. */
static int child_counter_deltas(uint64_t *cycles, uint64_t *instret, uint64_t *time)
{
    int ready[2], go[2];
    if (pipe(ready) != 0)
        return 0;
    if (pipe(go) != 0) {
        close(ready[0]);
        close(ready[1]);
        return 0;
    }
    pid_t pid = fork();
    if (pid < 0) {
        close(ready[0]);
        close(ready[1]);
        close(go[0]);
        close(go[1]);
        return 0;
    }
    if (pid == 0) {
        char byte = 0;
        close(ready[0]);
        close(go[1]);
        if (write(ready[1], &byte, 1) != 1 || !readable(go[0]) || read(go[0], &byte, 1) != 1)
            _exit(126);
        close(ready[1]);
        close(go[0]);
        /* execvp searches PATH if executable lookup falls back to a bare name.
         * --child does a fixed loop and a 1 ms sleep. */
        char *argv[4];
        argv[0] = (char *) g_self;
        argv[1] = (char *) "--child";
        argv[2] = (char *) "7";
        argv[3] = NULL;
        execvp(g_self, argv);
        _exit(127);
    }

    int ok = 0;
    char byte = 0;
    close(ready[1]);
    close(go[0]);
    int fd_cycles = -1, fd_instr = -1;
    if (readable(ready[0]) && read(ready[0], &byte, 1) == 1) {
        fd_cycles = perf_open_child(PERF_COUNT_HW_CPU_CYCLES, pid);
        fd_instr = perf_open_child(PERF_COUNT_HW_INSTRUCTIONS, pid);
    }
    uint64_t t0 = read_time64();
    /* Release the child whether or not the events opened: it must not be left
     * blocked on the pipe. A closed write end ends its read with 0. */
    int released = signal(SIGPIPE, SIG_IGN) != SIG_ERR && write(go[1], &byte, 1) == 1;
    close(go[1]);
    int status = 0;
    int reaped = wait_child(pid, &status);
    if (reaped) {
#ifdef __riscv
        /* Unambiguous RV64I marker carrying waitpid status for the observer. */
        __asm__ volatile("andi zero, %0, 127" : : "r"(status));
#endif
    }
    if (reaped && WIFEXITED(status) && WEXITSTATUS(status) == 7 && released && fd_cycles >= 0 &&
        fd_instr >= 0) {
        uint64_t c = 0, i = 0;
        uint64_t t1 = read_time64();
        /* Disable first: the counts of an exited child are already folded in,
         * and this stops anything else being added while they are read. */
        ioctl(fd_cycles, PERF_EVENT_IOC_DISABLE, 0);
        ioctl(fd_instr, PERF_EVENT_IOC_DISABLE, 0);
        if (perf_read(fd_cycles, &c) == 0 && perf_read(fd_instr, &i) == 0) {
            *cycles = c;
            *instret = i;
            *time = t1 - t0;
            ok = 1;
        }
    }
    if (fd_cycles >= 0)
        close(fd_cycles);
    if (fd_instr >= 0)
        close(fd_instr);
    close(ready[0]);
    return ok;
}

/* Measure a child through exec (child_counter_deltas). A separate token keeps
 * these counts distinct from the boot summary in hardware regression. */
static int run_counters(void)
{
    uint64_t cycles = 0, instret = 0, time = 0;
    int ok = child_counter_deltas(&cycles, &instret, &time);
    if (!ok || cycles == 0 || instret == 0 || time == 0) {
        printf("FROST_COUNTERS: scope=exec-child counters=unavailable verdict=FAIL\n");
        fflush(stdout);
        return 1;
    }
    printf("FROST_COUNTERS: scope=exec-child cycles=%llu instret=%llu time=%llu "
           "ipc_x1000=%u verdict=PASS\n",
           (unsigned long long) cycles,
           (unsigned long long) instret,
           (unsigned long long) time,
           (unsigned) (instret * 1000u / cycles));
    fflush(stdout);
    return 0;
}

static int fail(const char *reason)
{
    printf("FROST_USERSPACE_STRESS: verdict=FAIL(%s)\n", reason);
    printf("FROST_USERSPACE_STRESS_FAIL\n");
    fflush(stdout);
    return 1;
}

int main(int argc, char **argv)
{
    g_self = resolve_self(argv[0]);
    if (argc >= 3 && strcmp(argv[1], "--child") == 0)
        return run_exec_child(argv[2]);
    if (argc >= 2 && strcmp(argv[1], "--stress-child") == 0)
        return run_stress_child();
    if (argc >= 2 && strcmp(argv[1], "--counters") == 0)
        return run_counters();

    printf("FROST_USERSPACE_STRESS: starting\n");
    fflush(stdout);

    /* ---- Phase 1: timer storm + signal delivery ---- */
    sigset_t m;
    sigemptyset(&m);
    sigaddset(&m, SIGALRM);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = alarm_handler;
    if (sigaction(SIGALRM, &sa, NULL) != 0)
        return fail("sigaction");
    if (sigprocmask(SIG_UNBLOCK, &m, NULL))
        return fail("sigprocmask");
    g_ticks = 0;
    struct itimerval itv = {{0, 5000}, {0, 5000}}; /* 5 ms period */
    if (setitimer(ITIMER_REAL, &itv, NULL) != 0)
        return fail("setitimer");
    struct timespec ts = {0, 2000000};
    /* Bounded wait: 5 ms x TICK_TARGET plus generous slack. */
    for (int spins = 0; g_ticks < TICK_TARGET && spins < 4000; spins++)
        nanosleep(&ts, NULL); /* EINTR on each tick is expected */
    memset(&itv, 0, sizeof(itv));
    setitimer(ITIMER_REAL, &itv, NULL);
    int ticks = g_ticks;
    if (ticks < TICK_TARGET)
        return fail("timer-ticks");

    /* ---- Phase 2: copy-on-write, demand paging, fork/exec ---- */
    int forks = cow_phase();
    if (forks != 2)
        return fail("cow");
    int pages = anon_phase();
    if (pages != ANON_PAGES)
        return fail("mmap-anon");
    int execs = 0;
    for (int i = 0; i < EXEC_CHILDREN; i++) {
        char nbuf[8];
        snprintf(nbuf, sizeof(nbuf), "%d", i);
        pid_t pid = spawn("--child", nbuf);
        if (pid < 0)
            return fail("fork");
        int st = 0;
        if (!wait_child(pid, &st) || !WIFEXITED(st))
            return fail("waitpid");
        if (WEXITSTATUS(st) != i % 64)
            return fail("child-status");
        execs++;
    }

    /* ---- Phases 3+4: shared-memory peer (futex, then atomic adds) ----
     * Both processes increment the counter; its final count must be exact. */
    struct shared *sh = map_shared(1);
    if (!sh)
        return fail("mmap-shared");
    memset((void *) sh, 0, sizeof(*sh));
    pid_t peer = spawn("--stress-child", "0");
    if (peer < 0) {
        cleanup_peer(sh, -1, 1);
        return fail("fork-peer");
    }

    int peer_reaped = 0;
    int peer_status = 0;
    const char *peer_err = "peer-exit";
    int futex_rounds = 0;
    for (int r = 0; r < FUTEX_ROUNDS; r++) {
        __atomic_store_n(&sh->futex_word, 1, __ATOMIC_RELEASE);
        if (futex(&sh->futex_word, FUTEX_WAKE_OP, 1) < 0) {
            cleanup_peer(sh, peer, peer_reaped);
            return fail("peer-futex");
        }
        if (!wait_peer_word(&sh->futex_word, 1, peer, &peer_reaped, &peer_status, &peer_err)) {
            cleanup_peer(sh, peer, peer_reaped);
            return fail(peer_err);
        }
        futex_rounds++;
    }
    if (sh->rounds_child != FUTEX_ROUNDS) {
        cleanup_peer(sh, peer, peer_reaped);
        return fail("futex-rounds");
    }

    __atomic_store_n(&sh->go, 1, __ATOMIC_RELEASE);
    if (futex(&sh->go, FUTEX_WAKE_OP, 1) < 0) {
        cleanup_peer(sh, peer, peer_reaped);
        return fail("peer-futex");
    }
    for (uint32_t i = 0; i < ATOMIC_INCS; i++)
        __atomic_fetch_add(&sh->counter, 1, __ATOMIC_RELAXED);
    if (!wait_peer_word(&sh->child_done, 0, peer, &peer_reaped, &peer_status, &peer_err)) {
        cleanup_peer(sh, peer, peer_reaped);
        return fail(peer_err);
    }

    if (!wait_peer_exit(peer, &peer_reaped, &peer_status, &peer_err)) {
        cleanup_peer(sh, peer, peer_reaped);
        return fail(peer_err);
    }
    if (!WIFEXITED(peer_status) || WEXITSTATUS(peer_status) != 0) {
        cleanup_peer(sh, peer, peer_reaped);
        return fail("peer-exit");
    }
    uint32_t total = __atomic_load_n(&sh->counter, __ATOMIC_ACQUIRE);
    cleanup_peer(sh, peer, peer_reaped);
    if (total != 2u * ATOMIC_INCS)
        return fail("atomic-count");

    /* ---- Phase 5: counter deltas around a fixed workload ---- */
    /* Measure after disarming the timer and reaping children. */
    uint64_t dc = 0, dt = 0, di = 0;
    int counters_ok = counter_deltas(&dc, &di, &dt);
    if (counters_ok) {
        /* Readable counters require sane deltas. */
        if (dc == 0)
            return fail("counter-cycle-delta");
        if (dt == 0)
            return fail("counter-time-delta");
        if (di < COUNTER_WORK_ITERS)
            return fail("counter-instret-delta");
    }

    printf("FROST_USERSPACE_STRESS: forks=%d pages=%d ", forks, pages);
    if (counters_ok) {
        printf("ticks=%d execs=%d futex=%d atomics=%u "
               "cycles=%llu instret=%llu time=%llu ipc_x1000=%u verdict=PASS\n",
               ticks,
               execs,
               futex_rounds,
               total,
               (unsigned long long) dc,
               (unsigned long long) di,
               (unsigned long long) dt,
               (unsigned) (di * 1000u / dc));
    } else {
        printf("ticks=%d execs=%d futex=%d atomics=%u "
               "counters=unavailable verdict=PASS\n",
               ticks,
               execs,
               futex_rounds,
               total);
    }
    printf("FROST_USERSPACE_STRESS_PASS\n");
    fflush(stdout);
    return 0;
}
