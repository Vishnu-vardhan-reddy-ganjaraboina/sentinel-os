#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <sys/types.h>

#if !defined(F_OFD_SETLK)
#error "This platform headers do not expose Linux OFD locks"
#endif

/*
 * Small research-only bridge. The struct flock layout comes from the
 * compiler's target system headers, not from a Python ctypes declaration.
 *
 * Returns 1 when acquired, 0 on lock contention, and -1 on other errors
 * (with errno set). This is not a SQLite VFS.
 */
int sentinel_ofd_try_lock(int fd, int64_t start, int64_t length, int exclusive) {
    struct flock lock = {0};

    if ((exclusive != 0 && exclusive != 1) || start < 0 || length < 0 ||
        (int64_t)(off_t)start != start ||
        (int64_t)(off_t)length != length) {
        errno = EINVAL;
        return -1;
    }

    lock.l_type = exclusive ? F_WRLCK : F_RDLCK;
    lock.l_whence = SEEK_SET;
    lock.l_start = (off_t)start;
    lock.l_len = (off_t)length;
    lock.l_pid = 0;

    if (fcntl(fd, F_OFD_SETLK, &lock) == 0) {
        return 1;
    }
    if (errno == EACCES || errno == EAGAIN) {
        return 0;
    }
    return -1;
}

int sentinel_ofd_unlock(int fd, int64_t start, int64_t length) {
    struct flock lock = {0};

    if (start < 0 || length < 0 || (int64_t)(off_t)start != start ||
        (int64_t)(off_t)length != length) {
        errno = EINVAL;
        return -1;
    }

    lock.l_type = F_UNLCK;
    lock.l_whence = SEEK_SET;
    lock.l_start = (off_t)start;
    lock.l_len = (off_t)length;
    lock.l_pid = 0;

    return fcntl(fd, F_OFD_SETLK, &lock);
}
