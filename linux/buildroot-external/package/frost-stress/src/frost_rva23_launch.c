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

/* Opt-in scalar Linux observer. No profile object is linked here. */
#define _GNU_SOURCE
#include "frost_rva23.h"
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/auxv.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#if __has_include(<asm/hwprobe.h>)
#include <asm/hwprobe.h>
_Static_assert(RISCV_HWPROBE_KEY_IMA_EXT_0 == 4 && RISCV_HWPROBE_KEY_BASE_BEHAVIOR == 3,
               "hwprobe base");
#ifdef RISCV_HWPROBE_KEY_IMA_EXT_1
_Static_assert(RISCV_HWPROBE_KEY_IMA_EXT_1 == 16, "hwprobe second word");
#endif
#ifdef RISCV_HWPROBE_EXT_SUPM
_Static_assert(RISCV_HWPROBE_EXT_SUPM == (1ULL << 49), "Supm");
#endif
#ifdef RISCV_HWPROBE_EXT_ZICBOP
_Static_assert(RISCV_HWPROBE_EXT_ZICBOP == (1ULL << 60), "Zicbop");
#endif
#else
struct riscv_hwprobe {
    int64_t key;
    uint64_t value;
};
#endif
#ifndef __NR_riscv_hwprobe
#define __NR_riscv_hwprobe 258
#endif

#define CPU "/sys/devices/system/cpu/cpu0/of_node/"
static void hex(const void *data, size_t count)
{
    const unsigned char *bytes = data;
    putchar('"');
    for (size_t i = 0; i < count; i++)
        printf("%02x", bytes[i]);
    putchar('"');
}

static void file(const char *path)
{
    unsigned char data[16384];
    FILE *stream = fopen(path, "rb");
    if (!stream) {
        fputs("null", stdout);
        return;
    }
    size_t n = fread(data, 1, sizeof(data), stream);
    if (ferror(stream) || n == sizeof(data))
        exit(2);
    fclose(stream);
    hex(data, n);
}

static int hash_file_checked(const char *path, char value[65])
{
    int fds[2];
    if (pipe(fds))
        return -1;
    pid_t child = fork();
    if (child < 0) {
        close(fds[0]);
        close(fds[1]);
        return -1;
    }
    if (!child) {
        alarm(10);
        close(fds[0]);
        if (dup2(fds[1], STDOUT_FILENO) < 0)
            _exit(126);
        execlp("sha256sum", "sha256sum", "--", path, (char *) NULL);
        _exit(127);
    }
    close(fds[1]);
    value[64] = 0;
    size_t got = 0;
    while (got < 64) {
        ssize_t n = read(fds[0], value + got, 64 - got);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            break;
        got += (size_t) n;
    }
    close(fds[0]);
    int status = 0;
    pid_t waited;
    while ((waited = waitpid(child, &status, 0)) < 0 && errno == EINTR)
        ;
    return waited != child || status || got != 64 ? -1 : 0;
}

static void hash_file(const char *path, char value[65])
{
    if (hash_file_checked(path, value))
        exit(2);
}

static void digest(const char *path)
{
    char value[65];
    hash_file(path, value);
    printf("\"%s\"", value);
}

static int state_mode;
static void probe(const cpu_set_t *mask)
{
    struct riscv_hwprobe pairs[] = {{3, 0},
                                    {4, 0},
                                    {16, 0},
                                    {6, 0},
                                    {12, 0},
                                    {15, 0},
                                    {9, 0},
                                    {10, 0},
                                    {0x7fffffff, 0},
                                    {0, 0},
                                    {1, 0},
                                    {2, 0}};
    size_t n = sizeof(pairs) / sizeof(*pairs) - (state_mode ? 0 : 3);
    size_t bytes = mask ? sizeof(*mask) : 0;
    long rc = syscall(__NR_riscv_hwprobe, pairs, n, bytes, mask, 0);
    int err = rc < 0 ? errno : 0;
    printf("{\"rc\":%ld,\"errno\":%d,\"bytes\":%zu,\"pairs\":[", rc, err, bytes);
    for (size_t i = 0; i < n; i++)
        printf("%s[%lld,%llu]",
               i ? "," : "",
               (long long) pairs[i].key,
               (unsigned long long) pairs[i].value);
    fputs("]}", stdout);
}

static void discovery(const char *manifest)
{
    struct utsname u;
    if (uname(&u))
        exit(2);
    cpu_set_t set, actual;
    CPU_ZERO(&set);
    CPU_SET(0, &set);
    if (sched_setaffinity(0, sizeof(set), &set) || sched_getaffinity(0, sizeof(actual), &actual) ||
        !CPU_EQUAL(&actual, &set))
        exit(2);
    printf("{\"version\":%d,\"kind\":\"discovery\",\"manifest\":", state_mode ? 2 : VERSION);
    digest(manifest);
    fputs(",\"launcher\":", stdout);
    digest("./frost_rva23_launch");
    printf(",\"hart\":%d,\"online\":%ld,\"hwcap\":%lu,\"mask_bytes\":%zu,\"all\":",
           sched_getcpu(),
           sysconf(_SC_NPROCESSORS_ONLN),
           getauxval(AT_HWCAP),
           sizeof(set));
    probe(NULL);
    fputs(",\"pinned\":", stdout);
    probe(&actual);
    fputs(",\"kernel\":", stdout);
    hex(u.release, strlen(u.release));
    fputs(",\"root\":", stdout);
    file("/etc/os-release");
    fputs(",\"firmware\":", stdout);
    const char *firmware = getenv("FROST_RVA23_FIRMWARE");
    if (firmware)
        hex(firmware, strlen(firmware));
    else
        file("/sys/firmware/devicetree/base/chosen/bootloader-version");
    fputs(",\"cpuinfo\":", stdout);
    file("/proc/cpuinfo");
    fputs(",\"vector_policy\":", stdout);
    file("/proc/sys/abi/riscv_v_default_allow");
    if (state_mode) {
        fputs(",\"tag_policy\":", stdout);
        file("/proc/sys/abi/tagged_addr_disabled");
        fputs(",\"timebase\":", stdout);
        file("/sys/firmware/devicetree/base/cpus/timebase-frequency");
    }
    printf(",\"vector_control\":%d", prctl(70, 0ul, 0ul, 0ul, 0ul));
    fputs(",\"status\":", stdout);
    file(CPU "status");
    fputs(",\"isa\":", stdout);
    file(CPU "riscv,isa");
    fputs(",\"extensions\":", stdout);
    file(CPU "riscv,isa-extensions");
    fputs(",\"mmu\":", stdout);
    file(CPU "mmu-type");
    fputs(",\"blocks\":[", stdout);
    file(CPU "riscv,cboz-block-size");
    putchar(',');
    file(CPU "riscv,cbom-block-size");
    putchar(',');
    file(CPU "riscv,cbop-block-size");
    fputs("],\"config\":[", stdout);
    FILE *config = popen("if test -r /proc/config.gz; then gzip -dc /proc/config.gz; else cat "
                         "/boot/config-$(uname -r); fi",
                         "r");
    if (!config)
        exit(2);
    char line[512];
    int first = 1;
    while (fgets(line, sizeof(line), config)) {
        if (!strcmp(line, "CONFIG_RISCV_ISA_V=y\n") || !strcmp(line, "CONFIG_RISCV_ISA_SUPM=y\n")) {
            printf("%s\"%.*s\"", first ? "" : ",", (int) strlen(line) - 1, line);
            first = 0;
        }
    }
    pclose(config);
    fputs(state_mode ? "]}" : "]}\n", stdout);
}

/* Hash the actual executable mappings of each binary at its first stop.
 * A musl loader and libc can name the same backing file. */
static int libraries_checked(const char *maps)
{
    FILE *f = fopen(maps, "r");
    if (!f)
        return -1;
    char line[4096];
    int first = 1;
    fputs(",\"libraries\":[", stdout);
    while (fgets(line, sizeof(line), f)) {
        char *path = strchr(line, '/');
        if (!path || !strstr(line, " r-x") || !strstr(path, ".so"))
            continue;
        path[strcspn(path, "\n")] = 0;
        char value[65];
        if (hash_file_checked(path, value)) {
            fclose(f);
            return -1;
        }
        printf("%s[", first ? "" : ",");
        hex(path, strlen(path));
        printf(",\"%s\"]", value);
        first = 0;
    }
    int bad = ferror(f);
    if (fclose(f) || bad)
        return -1;
    putchar(']');
    return 0;
}

static void libraries(const char *maps)
{
    if (libraries_checked(maps))
        exit(2);
}

static void child(const char *name, int id)
{
    char arg[16], path[128];
    snprintf(arg, sizeof(arg), "%d", id);
    int channel[2];
    if (pipe(channel))
        exit(2);
    fflush(stdout);
    pid_t pid = fork();
    if (pid < 0)
        exit(2);
    if (!pid) {
        close(channel[0]);
        dup2(channel[1], STDOUT_FILENO);
        close(channel[1]);
        alarm(10);
        execl(name, name, arg, (char *) NULL);
        int error = errno;
        if (write(STDOUT_FILENO, &error, sizeof(error)) != sizeof(error))
            _exit(126);
        _exit(127);
    }
    close(channel[1]);
    printf("{\"version\":%d,\"kind\":\"child\",\"binary\":\"%s\",\"id\":%d,\"maps\":",
           VERSION,
           name,
           id);
    int status = 0, stopped = 0;
    for (int n = 0;; n++) {
        pid_t rc = waitpid(pid, &status, WUNTRACED | WNOHANG);
        if (rc < 0)
            exit(2);
        if (rc == pid) {
            if (!WIFSTOPPED(status))
                break;
            if (stopped || WSTOPSIG(status) != SIGSTOP)
                exit(2);
            snprintf(path, sizeof(path), "/proc/%d/maps", pid);
            file(path);
            if (id == 0)
                libraries(path);
            stopped = 1;
            kill(pid, SIGCONT);
        }
        if (n >= 1500) {
            kill(pid, SIGKILL);
            waitpid(pid, &status, 0);
            break;
        }
        usleep(10000);
    }
    if (!stopped)
        fputs("null", stdout);
    struct report r;
    ssize_t bytes = read(channel[0], &r, sizeof(r));
    close(channel[0]);
    printf(",\"status\":%d,\"bytes\":%zd", status, bytes);
    if (bytes == sizeof(int))
        printf(",\"exec_errno\":%d", r.version);
    if (bytes == sizeof(r) && r.row == id && r.version == VERSION) {
        printf(",\"signal\":%d,\"code\":%d,\"address\":%lu,\"fault_pc\":%lu,\"site\":%lu,"
               "\"raw\":%lu,\"arg\":%lu,\"other\":%lu,\"policy\":%d,\"error\":%d,"
               "\"checksum\":%lu,\"results\":",
               r.sig,
               r.code,
               r.address,
               r.fault_pc,
               r.site,
               r.raw,
               r.arg,
               r.other,
               r.policy,
               r.error,
               r.checksum);
        hex(r.results, sizeof(r.results));
        fputs(",\"blocks\":", stdout);
        hex(r.blocks, sizeof(r.blocks));
    }
    puts("}");
}

#include "frost_rva23_observer.h"

int main(int argc, char **argv)
{
    if (argc != 5 || strcmp(argv[1], "--suite") || strcmp(argv[3], "--manifest"))
        return 2;
    if (!strcmp(argv[2], "rva23_u_state"))
        return launch_state_v2(argv[4], getenv("FROST_RVA23_MODE"));
    if (strcmp(argv[2], "rva23_u_exec"))
        return 2;
    discovery(argv[4]);
    child("negative/missing", 0);
    for (int c = 0; c < 2; c++)
        for (int opt = 2; opt <= 3; opt++)
            for (int pie = 0; pie < 2; pie++) {
                char name[40];
                snprintf(name,
                         sizeof(name),
                         "%s-O%d-%s",
                         c ? "clang" : "gcc",
                         opt,
                         pie ? "pie" : "static");
                printf("{\"kind\":\"artifact\",\"version\":%d,\"binary\":\"%s\",\"digest\":",
                       VERSION,
                       name);
                digest(name);
                puts("}");
                for (int id = 0; id <= ROWS; id++)
                    child(name, id);
            }
    return ferror(stdout) ? 1 : 0;
}
