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

/* Included by the scalar launcher only. Compare the entire canonical wire
 * manifest, including its keys and their order, against locally hashed files. */
#include "frost_rva23_gate.h"

static char manifest_hash[65], run_id[80];
static const char *mode;
static unsigned sequence;

static void checked_hash(const char *name, char hash[65])
{
    struct stat st;
    if (lstat(name, &st) || !S_ISREG(st.st_mode))
        exit(2);
    hash_file(name, hash);
}

static void cell_name(unsigned n, char *name)
{
    snprintf(name,
             40,
             "%s-O%d-%s",
             n < 4 ? "gcc" : "clang",
             2 + ((n / 2) % 2),
             n & 1 ? "pie" : "static");
}

static void stamp(const char *kind)
{
    printf("{\"stage\":\"%s\",\"seq\":%u,\"mode\":\"%s\",\"run\":\"%s\",\"manifest\":\"%s\",",
           kind,
           sequence++,
           mode,
           run_id,
           manifest_hash);
}

static unsigned long millis(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts))
        exit(2);
    return ts.tv_sec * 1000ul + ts.tv_nsec / 1000000;
}

#define TRACE "/sys/kernel/tracing/"
static int trace_set_checked(const char *leaf, const char *value)
{
    char path[128];
    int plen = snprintf(path, sizeof(path), TRACE "%s", leaf);
    if (plen <= 0 || (size_t) plen >= sizeof(path))
        return -1;
    int fd = open(path, O_WRONLY | O_TRUNC);
    if (fd < 0)
        return -1;
    /* A write to set_ftrace_filter takes one word, so write the rest until
     * the whole list is accepted. */
    for (size_t left = strlen(value); left;) {
        ssize_t n = write(fd, value, left);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0) {
            close(fd);
            return -1;
        }
        value += n;
        left -= (size_t) n;
    }
    return close(fd) ? -1 : 0;
}

static void trace_set(const char *leaf, const char *value)
{
    if (trace_set_checked(leaf, value))
        exit(2);
}

static void attachment(FILE *stream)
{
    unsigned char buf[2048];
    rewind(stream);
    putchar('"');
    size_t n;
    while ((n = fread(buf, 1, sizeof(buf), stream)))
        for (size_t i = 0; i < n; i++)
            printf("%02x", buf[i]);
    if (ferror(stream))
        exit(2);
    putchar('"');
}

static int observe(const char *name, const char *stage, int next, const char *arg)
{
    char hash[65], path[128];
    checked_hash(name, hash);
    FILE *buffer = tmpfile(), *shared = tmpfile();
    if (!shared || ftruncate(fileno(shared), 4096) || fcntl(fileno(shared), F_SETFD, 0))
        exit(2);
    struct first_gate *gate = map_gate(fileno(shared));
    if (gate == MAP_FAILED)
        exit(2);
    char fd[32];
    snprintf(fd, sizeof(fd), "%d", fileno(shared));
    int error[2];
    if (!buffer || pipe2(error, O_CLOEXEC))
        exit(2);
    fflush(stdout);
    unsigned long begin = millis(), released = 0;
    unsigned long sync_low = 0, sync_high = 0, ns = 0;
    int pid = fork();
    if (pid < 0)
        exit(2);
    if (!pid) {
        close(error[0]);
        if (dup2(fileno(buffer), 1) < 0 || (next && prctl(69, (unsigned long) next, 0ul, 0ul, 0ul)))
            _exit(126);
        execl(name, name, arg, fd, (char *) NULL);
        int why = errno;
        if (write(error[1], &why, sizeof(why)) != sizeof(why))
            _exit(126);
        _exit(127);
    }
    close(error[1]);
    stamp(stage);
    printf("\"cell\":\"%s\",\"elf\":\"%s\",\"pid\":%d,\"start\":%lu,\"maps\":",
           name,
           hash,
           pid,
           begin);
    int status = 0, expired = 0, why = 0, trace = strcmp(arg, "deny") != 0;
    for (;;) {
        int rc = waitpid(pid, &status, WUNTRACED | WNOHANG);
        if (rc < 0)
            exit(2);
        if (rc == pid) {
            if (!WIFSTOPPED(status))
                break;
            if (released || WSTOPSIG(status) != SIGSTOP)
                exit(2);
            snprintf(path, sizeof(path), "/proc/%d/maps", pid);
            file(path);
            libraries(path);
            snprintf(path, sizeof(path), "/proc/%d/exe", pid);
            fputs(",\"exe\":", stdout);
            digest(path);
            if (trace) {
                trace_set("tracing_on", "0");
                trace_set("current_tracer", "nop");
                trace_set("buffer_size_kb", "8192");
                trace_set("trace_clock", "mono");
                snprintf(path, sizeof(path), "%d", pid);
                trace_set("options/function-fork", "1");
                trace_set("options/event-fork", "1");
                trace_set("set_ftrace_pid", path);
                trace_set("set_event_pid", path);
                trace_set("set_ftrace_filter",
                          "riscv_v_first_use_handler\nriscv_timer_interrupt\n");
                trace_set("current_tracer", "function");
                trace_set("events/sched/sched_switch/enable", "1");
                trace_set("events/raw_syscalls/sys_enter/enable", "1");
                trace_set("trace", "\n");
                trace_set("tracing_on", "1");
                struct timespec mono;
                sync_low = time_sample();
                if (clock_gettime(CLOCK_MONOTONIC, &mono))
                    exit(2);
                sync_high = time_sample();
                ns = 1000000000ul * mono.tv_sec + mono.tv_nsec;
                gate->armed = time_sample();
            }
            if (millis() - begin > 180000) {
                expired = 1;
                kill(pid, SIGKILL);
                waitpid(pid, &status, 0);
                break;
            }
            released = millis();
            if (kill(pid, SIGCONT))
                exit(2);
            if (trace) {
                do {
                    gate->wake = time_sample();
                    long woken = syscall(SYS_futex, &gate->wait, FUTEX_WAKE, 1, NULL, NULL, 0);
                    if (woken == 1)
                        break;
                    if (woken < 0)
                        exit(2);
                    usleep(1000);
                } while (millis() - released < 25000);
            }
        }
        unsigned long limit =
            !released ? begin + 180000 : released + (strcmp(arg, "active") ? 25000 : 180000);
        if (millis() > limit) {
            expired = 1;
            kill(pid, SIGKILL);
            waitpid(pid, &status, 0);
            break;
        }
        usleep(10000);
    }
    if (!released)
        fputs("null", stdout);
    if (trace && released) {
        trace_set("tracing_on", "0");
        FILE *log = fopen(TRACE "trace", "r");
        if (!log)
            exit(2);
        fputs(",\"trace\":", stdout);
        attachment(log);
        fclose(log);
        trace_set("set_event_pid", "\n");
        trace_set("set_ftrace_pid", "\n");
        trace_set("options/function-fork", "0");
        trace_set("options/event-fork", "0");
    }
    printf(",\"previous\":%u,\"ticks\":[%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu]",
           gate->previous,
           gate->ready,
           gate->armed,
           gate->wake,
           gate->acquired,
           gate->before,
           gate->returned,
           gate->dumped,
           gate->second);
    printf(",\"mono\":[%lu,%lu,%lu]", sync_low, ns, sync_high);
    munmap(gate, 4096);
    fclose(shared);
    ssize_t count = read(error[0], &why, sizeof(why));
    close(error[0]);
    if (fseek(buffer, 0, SEEK_END))
        exit(2);
    long bytes = ftell(buffer);
    printf(",\"status\":%d,\"signal\":%d,\"errno\":%d,\"timeout\":%d,\"release\":%lu,\"end\":%lu,"
           "\"bytes\":%ld,\"payload\":",
           status,
           WIFSIGNALED(status) ? WTERMSIG(status) : 0,
           why,
           expired,
           released,
           millis(),
           bytes);
    attachment(buffer);
    fclose(buffer);
    puts("}");
    fflush(stdout);
    return status || count || expired || !released || bytes <= 0;
}

#include "frost_rva23_loader.h"

static int launch_state_v2(const char *manifest, const char *requested)
{
    state_mode = 1;
    mode = requested ? requested : "deployed";
    if (strcmp(mode, "deployed") && strcmp(mode, "qemu-on") && strcmp(mode, "qemu-off"))
        return 2;
    if (strcmp(manifest, "./build.json"))
        return 2;
    checked_hash(manifest, manifest_hash);
    char hash[65], audit[65], fixture[65], actual[2048], expected[2048], name[40], pair[33];
    FILE *f = fopen("pair", "r");
    if (!f || fscanf(f, "%32[0-9a-f]", pair) != 1 || strlen(pair) != 32 || fgetc(f) != EOF)
        return 2;
    fclose(f);
    snprintf(run_id, sizeof(run_id), "%s-%s", pair, mode);
    f = fopen(manifest, "r");
    if (!f)
        return 2;
    size_t n = fread(actual, 1, sizeof(actual), f);
    if (n == sizeof(actual) || ferror(f) || memchr(actual, 0, n))
        return 2;
    actual[n] = 0;
    fclose(f);
    checked_hash("frost_rva23_launch", hash);
    checked_hash("audit.json", audit);
    checked_hash("libstatefixture.so", fixture);
    int len = snprintf(expected,
                       sizeof(expected),
                       "{\"version\":2,\"suite\":\"rva23_u_state\",\"libc\":\"%s\",\"launcher\":\"%"
                       "s\",\"audit\":\"%s\",\"fixture\":\"%s\",\"cells\":{",
                       strstr(actual, "\"libc\":\"musl\"") ? "musl" : "glibc",
                       hash,
                       audit,
                       fixture);
    for (unsigned i = 0; i < 8; i++) {
        cell_name(i, name);
        checked_hash(name, hash);
        len += snprintf(
            expected + len, sizeof(expected) - len, "%s\"%s\":\"%s\"", i ? "," : "", name, hash);
    }
    if (strcmp(strcat(expected, "}}"), actual))
        return 2;
    stamp("discovery");
    fputs("\"platform\":", stdout);
    discovery(manifest);
    puts("}");
    int failed = 0;
    /* This policy control belongs only to the disposable single-user boot. */
    if (!strcmp(mode, "qemu-on")) {
        const char *sysctl = "/proc/sys/abi/tagged_addr_disabled";
        int fd = open(sysctl, O_WRONLY);
        if (fd < 0 || write(fd, "1", 1) != 1 || close(fd))
            return 2;
        int rc = prctl(55, (16ul << 24) | 1ul, 0ul, 0ul, 0ul);
        int why = errno;
        fd = open(sysctl, O_WRONLY);
        if (fd < 0 || write(fd, "0", 1) != 1 || close(fd))
            return 2;
        stamp("disabled");
        printf(
            "\"rc\":%d,\"errno\":%d,\"mode_after\":%d}\n", rc, why, prctl(56, 0ul, 0ul, 0ul, 0ul));
        failed |= rc != -1 || why != EINVAL;
    }
    for (unsigned i = 0; i < 8; i++) {
        cell_name(i, name);
        if (!strcmp(mode, "qemu-off"))
            failed |= observe(name, "off", 0, "deny");
        else {
            failed |= observe(name, "active", 8, "active");
            failed |= observe(name, "policy", 4, "deny");
            failed |= observe(name, "fresh", 8, "fresh");
            failed |= observe(name, "default", 8, "again");
            failed |= observe(name, "inherit", 24, "again");
        }
    }
    for (unsigned i = 1; i < 8; i += 2) {
        cell_name(i, name);
        failed |= loader_trials(i, name, strstr(actual, "musl") != NULL);
    }
    stamp("terminal");
    printf("\"failed\":%d}\n", failed);
    return failed || ferror(stdout);
}
