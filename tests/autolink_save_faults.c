/* Linux LD_PRELOAD fixture for module_names_smoke.py --save-faults. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int open(const char *path, int flags, ...)
{
    int (*real_open)(const char *, int, ...) = dlsym(RTLD_NEXT, "open");
    if ((flags & O_DIRECTORY) && access(".fail-directory-open", F_OK) == 0) {
        errno = EIO;
        return -1;
    }
    if ((flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE) {
        va_list args;
        va_start(args, flags);
        mode_t mode = va_arg(args, mode_t);
        va_end(args);
        return real_open(path, flags, mode);
    }
    return real_open(path, flags);
}

int fsync(int fd)
{
    int (*real_fsync)(int) = dlsym(RTLD_NEXT, "fsync");
    if (access(".external-edit", F_OK) == 0) {
        char proc[64], path[4096];
        snprintf(proc, sizeof(proc), "/proc/self/fd/%d", fd);
        ssize_t len = readlink(proc, path, sizeof(path) - 1);
        if (len >= 0) {
            path[len] = '\0';
            if (strstr(path, "/urfd.ini.backup.") && rename(".external-edit", "urfd.ini") != 0)
                return -1;
        }
    }
    struct stat st;
    if (fstat(fd, &st) == 0 &&
        ((S_ISDIR(st.st_mode) && access(".fail-directory-sync", F_OK) == 0) ||
         (S_ISREG(st.st_mode) && access(".fail-file-sync", F_OK) == 0))) {
        errno = EIO;
        return -1;
    }
    return real_fsync(fd);
}
