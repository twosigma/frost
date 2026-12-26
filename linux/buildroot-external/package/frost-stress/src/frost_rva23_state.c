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

/* Scalar process and policy scaffolding for the opt-in state matrix. */
#define _GNU_SOURCE
#include "frost_rva23_gate.h"
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/auxv.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <ucontext.h>
#include <unistd.h>

typedef unsigned long u64;
enum {
    VREGS = 32,
    MAX_VLENB = 64,
    DENIED_IMAGE_BYTES = 1024,
    FRAME_PREFIX_BYTES = 1152,
};
typedef struct {
    u64 csr[6], fp[32];
    unsigned char v[VREGS * MAX_VLENB];
} bank;
typedef struct {
    volatile u64 epoch;
    u64 start, end;
} stamp;
_Static_assert(offsetof(ucontext_t, uc_mcontext) == 176 && sizeof(mcontext_t) == 784 &&
                   _Alignof(mcontext_t) == 16,
               "RV64 context");
_Static_assert(offsetof(mcontext_t, __fpregs.__d) == 256, "D registers");
_Static_assert(offsetof(bank, v) == 304, "state_live and dump vector image offset");
extern u64 first_use(void *, u64 *, u64), policy_load(void *);
extern void policy_store(void *, u64);
extern char site_first_v[], state_wait[], state_end[];
extern void signal_entry(int, siginfo_t *, void *), fill_trash(bank *);
extern void state_live(bank *, bank *, stamp *, volatile u64 *, u64);
#define CHECK(x)                                                                                   \
    do {                                                                                           \
        if (!(x)) {                                                                                \
            dprintf(2, "state check %d errno %d\n", __LINE__, errno);                              \
            _exit(80);                                                                             \
        }                                                                                          \
    } while (0)
#define CTL(k, v) prctl(k, (unsigned long) (v), 0ul, 0ul, 0ul)
#define E(n) (((n) << 24) | 1)
static volatile u64 delivered;
static u64 sender, lo, hi, fault_site;
static volatile int sig, code;
static u64 address, saved, handler_sp, trampoline;
static unsigned char native[FRAME_PREFIX_BYTES + VREGS * MAX_VLENB];
static unsigned char alt[65536] __attribute__((aligned(16)));
static size_t native_size;
static bank trash;

static void bytes(const void *object, size_t n)
{
    const unsigned char *p = object;
    for (size_t i = 0; i < n; i++)
        printf("%02x", p[i]);
}

void receive_frame(int signo, siginfo_t *info, void *context, u64 sp, u64 ra)
{
    ucontext_t *uc = context;
    saved = uc->uc_mcontext.__gregs[0];
    address = (u64) info->si_addr;
    code = info->si_code;
    CHECK(!sig);
    sig = signo;
    if (signo == SIGSEGV) {
        CHECK(fault_site && fault_site == saved && code == SEGV_MAPERR);
        uc->uc_mcontext.__gregs[0] += 4;
        return;
    }
    if (signo == SIGILL) {
        const volatile unsigned char *mc = (const volatile unsigned char *) &uc->uc_mcontext;
        for (unsigned i = 772; i < 784; i++)
            CHECK(!mc[i]);
        CHECK(saved == (u64) site_first_v && saved == address && code == ILL_ILLOPC);
        uc->uc_mcontext.__gregs[0] += 4;
        return;
    }
    CHECK(signo == SIGUSR1 && code == SI_USER && (u64) info->si_pid == sender);
    CHECK(saved >= (u64) state_wait && saved < (u64) state_end);
    CHECK(!(sp & 15) && sp >= lo && sp <= hi - native_size && (u64) info == sp &&
          (u64) uc == sp + 128);
    handler_sp = sp;
    trampoline = ra;
    for (size_t i = 0; i < native_size; i++)
        native[i] = ((volatile unsigned char *) sp)[i];
    fill_trash(&trash);
    delivered = 1;
}

static void install(int onstack)
{
    struct sigaction sa = {.sa_sigaction = signal_entry,
                           .sa_flags = SA_SIGINFO | (onstack ? SA_ONSTACK : 0)};
    sigemptyset(&sa.sa_mask);
    CHECK(!sigaction(SIGILL, &sa, NULL) && !sigaction(SIGUSR1, &sa, NULL) &&
          !sigaction(SIGSEGV, &sa, NULL));
}

static void seed(bank *b, unsigned j, unsigned epoch, size_t vlenb)
{
    b->csr[0] = (u64[]){1, 72, 144}[j];
    b->csr[1] = (u64[]){1, 3, 2}[j];
    b->csr[2] = (u64[]){5, 9, 7}[j];
    b->csr[3] = 16 + (j == 1);
    size_t vlmax = (vlenb / 4) * (j == 1 ? 2 : 1);
    if (b->csr[2] > vlmax)
        b->csr[2] = vlmax;
    b->csr[4] = (u64[]){0, 3, 6}[j];
    b->csr[5] = vlenb;
    for (unsigned r = 0; r < VREGS; r++) {
        b->fp[r] = 0x3ff0000000000015ul | ((u64) j << 20) | (r << 8) | ((u64) epoch << 24);
        for (size_t i = 0; i < vlenb; i++)
            b->v[vlenb * r + i] = 81 * j + 17 * r + 5 * i + 11 + epoch;
    }
}

struct shared {
    volatile u64 turn, done, ack;
    stamp owners[3];
    bank got[3];
    u64 private[3];
};

static void owners(size_t vlenb)
{
    struct shared *s =
        mmap(NULL, sizeof(*s), PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    CHECK(s != MAP_FAILED);
    int pids[3];
    for (unsigned j = 0; j < 3; j++) {
        pids[j] = fork();
        CHECK(pids[j] >= 0);
        if (!pids[j]) {
            int mode = (int[]){0, E(7), E(16)}[j];
            CHECK(!CTL(55, mode) && CTL(56, 0) == mode);
            volatile u64 private = 0x1122334400000050ul + j;
            void *ptr = (void *) ((u64) &private | (j ? 1ul << 63 : 0));
            for (unsigned n = 1; n <= 64; n++) {
                unsigned k = (n - 1) % 3;
                if (j != k && j != (k + 1) % 3)
                    continue;
                bank pattern;
                seed(&pattern, j, n, vlenb);
                while (s->turn < n)
                    usleep(1000);
                s->private[j] = policy_load(ptr);
                CHECK(s->private[j] == private);
                if (j == k) {
                    state_live(
                        &pattern, &s->got[j], &s->owners[j], &s->owners[(j + 1) % 3].epoch, n);
                    __atomic_store_n(&s->ack, n, __ATOMIC_RELEASE);
                } else {
                    while (s->owners[k].epoch < n)
                        usleep(1000);
                    state_live(&pattern, &s->got[j], &s->owners[j], &s->ack, n);
                    __atomic_store_n(&s->done, n, __ATOMIC_RELEASE);
                }
            }
            _exit(0);
        }
    }
    for (unsigned n = 1; n <= 64; n++) {
        __atomic_store_n(&s->turn, n, __ATOMIC_RELEASE);
        while (__atomic_load_n(&s->done, __ATOMIC_ACQUIRE) != n)
            usleep(1000);
        for (unsigned a = 0; a < 2; a++) {
            unsigned j = (n - 1 + a) % 3;
            stamp t = s->owners[j];
            printf("owner %u %u %d %lu %lu %lu %lu ",
                   n,
                   j,
                   pids[j],
                   t.epoch,
                   t.start,
                   t.end,
                   s->private[j]);
            bytes(&s->got[j], offsetof(bank, v) + VREGS * vlenb);
            puts("");
        }
    }
    for (int j = 0; j < 3; j++) {
        int st;
        CHECK(waitpid(pids[j], &st, 0) == pids[j] && !st);
    }
}

static void signals(size_t vlenb)
{
    const size_t bank_size = offsetof(bank, v) + VREGS * vlenb;
    native_size = FRAME_PREFIX_BYTES + VREGS * vlenb;
    stamp *armed = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    CHECK(armed != MAP_FAILED);
    for (int trial = 0; trial < 6; trial++) {
        armed->epoch = 0;
        sig = delivered = 0;
        stack_t stack = {.ss_sp = alt, .ss_size = sizeof(alt)};
        CHECK(!sigaltstack(&stack, NULL));
        install(trial & 1);
        u64 sp;
        __asm__ volatile("mv %0,sp" : "=r"(sp));
        lo = trial & 1 ? (u64) alt : sp - 65536;
        hi = trial & 1 ? lo + sizeof(alt) : sp;
        bank pattern, got;
        seed(&pattern, trial / 2, 0, vlenb);
        sender = fork();
        if (!sender) {
            while (!armed->epoch)
                usleep(1000);
            _exit(kill(getppid(), SIGUSR1) != 0);
        }
        CHECK((long) sender > 0);
        state_live(&pattern, &got, armed, &delivered, 1);
        int st;
        CHECK(waitpid(sender, &st, 0) == (int) sender && !st && sig == SIGUSR1);
        printf("signal %d %lu %lu %lu %lu %lu %lu %lu ",
               trial,
               sender,
               handler_sp,
               trampoline,
               saved,
               (u64) state_wait,
               (u64) state_end,
               sp);
        bytes(native, native_size);
        putchar(' ');
        bytes(&trash, bank_size);
        putchar(' ');
        bytes(&got, bank_size);
        puts("");
    }
}

static int locked(void *unused)
{
    (void) unused;
    CHECK(CTL(56, 0) == E(16));
    CHECK(CTL(55, E(7)) == -1 && errno == EBUSY && CTL(56, 0) == E(16));
    CHECK(CTL(55, 16 << 24) == -1 && errno == EBUSY && CTL(56, 0) == E(16));
    return CTL(55, E(8)) || CTL(56, 0) != E(16);
}

static void tags(void)
{
    CHECK(!CTL(55, 0) && !CTL(56, 0));
    volatile u64 guard = 0x4312;
    void *bad_tag = (void *) ((u64) &guard | (1ul << 63));
    for (unsigned store = 0; store < 2; store++) {
        sig = 0;
        fault_site = store ? (u64) policy_store : (u64) policy_load;
        if (store)
            policy_store(bad_tag, 1);
        else
            (void) policy_load(bad_tag);
        CHECK(sig == SIGSEGV && address == (u64) bad_tag && guard == 0x4312);
        printf("fault %u %lu %lu %lu %lu\n", store, (u64) bad_tag, (u64) bad_tag, address, saved);
    }
    fault_site = 0;
    sig = 0;
    CHECK(!CTL(55, E(7)) && CTL(56, 0) == E(7));
    CHECK(!CTL(55, E(8)) && CTL(56, 0) == E(16));
    CHECK(!CTL(55, E(16)) && CTL(56, 0) == E(16));
    for (int i = 0; i < 3; i++) {
        int bad = (int[]){1, E(32), E(16) | 2}[i];
        CHECK(CTL(55, bad) == -1 && errno == EINVAL && CTL(56, 0) == E(16));
    }
    for (int enabled = 0; enabled < 2; enabled++) {
        CHECK(!CTL(55, (16 << 24) | enabled));
        int fds[2];
        CHECK(!pipe2(fds, O_NONBLOCK | O_CLOEXEC));
        volatile u64 x = 73;
        void *tag = (void *) ((u64) &x | (1ul << 63));
        CHECK(policy_load(tag) == 73);
        *(volatile u64 *) tag = 74;
        CHECK(x == 74);
        u64 plain = 0;
        CHECK(write(fds[1], (void *) &x, 8) == 8 && read(fds[0], &plain, 8) == 8 && plain == 74);
        long count = write(fds[1], tag, 8);
        if (enabled)
            CHECK(count == 8);
        else {
            CHECK(count == -1 && errno == EFAULT);
            CHECK(read(fds[0], (void *) &x, 8) == -1 && errno == EAGAIN);
            CHECK(write(fds[1], (void *) &x, 8) == 8);
        }
        x = 0;
        count = read(fds[0], tag, 8);
        if (enabled)
            CHECK(count == 8);
        else {
            CHECK(count == -1 && errno == EFAULT && !x);
            CHECK(read(fds[0], (void *) &x, 8) == 8);
        }
        CHECK(x == 74);
        close(fds[0]);
        close(fds[1]);
        printf("pipe %d %ld %lu\n", enabled, count, x);
    }
    int st;
    int pid = clone(locked, alt + sizeof(alt), CLONE_VM | SIGCHLD, NULL);
    CHECK(pid > 0 && waitpid(pid, &st, 0) == pid && !st);
    CHECK(!locked(NULL));
    pid = fork();
    if (!pid)
        _exit(CTL(56, 0) != E(16) || CTL(55, E(7)) || CTL(56, 0) != E(7));
    CHECK(pid > 0 && waitpid(pid, &st, 0) == pid && !st && CTL(56, 0) == E(16));
    puts("shared locked fork private");
}

int main(int argc, char **argv)
{
    CHECK((argc == 2 || argc == 3) && sched_getcpu() == 0);
    if (!strcmp(argv[1], "loader")) {
        if (argc == 3 && !strcmp(argv[2], "stop"))
            CHECK(!raise(SIGSTOP));
        return 0;
    }
    CHECK(argc == 3 && !CTL(56, 0));
    int fd = atoi(argv[2]);
    struct first_gate *gate = map_gate(fd);
    CHECK(gate != MAP_FAILED);
    if (!strcmp(argv[1], "again")) {
        gate->previous = CTL(70, 0);
        CHECK((gate->previous & 3) == 2);
        CHECK(!CTL(55, E(16)) && CTL(56, 0) == E(16));
        execl(argv[0], argv[0], "fresh", argv[2], (char *) NULL);
        _exit(126);
    }
    close(fd);
    install(0);
    struct {
        u64 left, len, second;
        unsigned char v[VREGS * MAX_VLENB];
        u64 right;
    } dump = {.left = 17, .right = 91};
    memset(dump.v, 0xa5, sizeof(dump.v));
    int control = CTL(70, 0);
    u64 caps = getauxval(AT_HWCAP);
    int denied = !strcmp(argv[1], "deny");
    gate->ready = time_sample();
    CHECK(!raise(SIGSTOP));
    if (!denied) {
        CHECK(!syscall(SYS_futex, &gate->wait, FUTEX_WAIT, 0, NULL, NULL, 0));
        gate->acquired = time_sample();
    }
    printf("pre %d %lu %d %lu\n", getpid(), caps, control, (u64) site_first_v);
    u64 vl = first_use(&dump.len, &gate->before, MAX_VLENB);
    CHECK(dump.left == 17 && dump.right == 91);
    CHECK(!dump.len || dump.len == 16 || dump.len == 32 || dump.len == 64);
    size_t vector_bytes = VREGS * dump.len;
    for (size_t i = vector_bytes; i < sizeof(dump.v); i++)
        CHECK(dump.v[i] == 0xa5);
    printf("first %lu %lu %lu %d %d %lu %lu %u ",
           vl,
           dump.len,
           dump.second,
           sig,
           code,
           saved,
           address,
           *(const uint32_t *) site_first_v);
    bytes(dump.v, vector_bytes ? vector_bytes : DENIED_IMAGE_BYTES);
    puts("");
    if (denied)
        return sig != SIGILL;
    CHECK(!sig && dump.len && vl == dump.len / 2 && dump.second == (dump.len == 16 ? 4 : 7));
    if (!strcmp(argv[1], "fresh"))
        return 0;
    CHECK(CTL(69, 1) == -1 && errno == EPERM && CTL(70, 0) == control);
    for (int i = 0; i < 3; i++) {
        int invalid = (int[]){3, 12, 32}[i];
        CHECK(CTL(69, invalid) == -1 && errno == EINVAL && CTL(70, 0) == control);
    }
    CHECK(!CTL(69, 8) && (CTL(70, 0) & 12) == 8 && getauxval(AT_HWCAP) == caps);
    CHECK(!CTL(69, 0) && getauxval(AT_HWCAP) == caps);
    owners(dump.len);
    signals(dump.len);
    tags();
    puts("complete");
    return 0;
}
