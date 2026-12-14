#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* Inject a non-cooperating writer after the candidate is synced, before final checks. */
int fsync(int fd)
{
    int (*real_fsync)(int) = dlsym(RTLD_NEXT, "fsync");
    int result = real_fsync(fd);
    const char *mode = getenv("URF_PEER_TEST_CONFLICT");
    char proc[64], path[PATH_MAX];
    snprintf(proc, sizeof proc, "/proc/self/fd/%d", fd);
    ssize_t size = readlink(proc, path, sizeof path - 1);
    if (result || !mode || size < 0)
        return result;
    path[size] = '\0';
    if (!strstr(path, ".urfd-tmp-"))
        return result;
    if (!strcmp(mode, "retarget")) {
        if (rename("new-link", "urfd.interlink"))
            abort();
    } else {
        static const char external[] = "# external edit\n";
        int out = open("urfd.interlink", O_WRONLY | O_TRUNC);
        if (out < 0 || write(out, external, sizeof external - 1) != sizeof external - 1 || close(out))
            abort();
    }
    return result;
}
