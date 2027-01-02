/*
 * Diagnostic-only native VFS registration probe.
 *
 * The wrapper delegates to the default VFS. It intentionally does not provide
 * handle-bound I/O, race resistance, or any production security guarantee.
 */
#include <string.h>
#include "sqlite3ext.h"

SQLITE_EXTENSION_INIT1

#define SENTINEL_VFS_NAME "sentinel_handle_v1_probe"

typedef struct SentinelProbeFile {
    sqlite3_file base;
    sqlite3_file *real_file;
} SentinelProbeFile;

static sqlite3_vfs sentinel_vfs;
static sqlite3_vfs *default_vfs;
static int sentinel_vfs_registered;

static int probe_close(sqlite3_file *file) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    int rc = wrapped->real_file->pMethods->xClose(wrapped->real_file);
    wrapped->base.pMethods = NULL;
    wrapped->real_file = NULL;
    return rc;
}

static int probe_read(
    sqlite3_file *file, void *buffer, int amount, sqlite3_int64 offset
) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xRead(
        wrapped->real_file, buffer, amount, offset
    );
}

static int probe_write(
    sqlite3_file *file, const void *buffer, int amount, sqlite3_int64 offset
) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xWrite(
        wrapped->real_file, buffer, amount, offset
    );
}

static int probe_truncate(sqlite3_file *file, sqlite3_int64 size) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xTruncate(wrapped->real_file, size);
}

static int probe_sync(sqlite3_file *file, int flags) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xSync(wrapped->real_file, flags);
}

static int probe_file_size(sqlite3_file *file, sqlite3_int64 *size) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xFileSize(wrapped->real_file, size);
}

static int probe_lock(sqlite3_file *file, int level) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xLock(wrapped->real_file, level);
}

static int probe_unlock(sqlite3_file *file, int level) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xUnlock(wrapped->real_file, level);
}

static int probe_check_reserved_lock(sqlite3_file *file, int *result) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xCheckReservedLock(
        wrapped->real_file, result
    );
}

static int probe_file_control(sqlite3_file *file, int op, void *arg) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xFileControl(
        wrapped->real_file, op, arg
    );
}

static int probe_sector_size(sqlite3_file *file) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xSectorSize(wrapped->real_file);
}

static int probe_device_characteristics(sqlite3_file *file) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    return wrapped->real_file->pMethods->xDeviceCharacteristics(
        wrapped->real_file
    );
}

static int probe_shm_map(
    sqlite3_file *file, int page, int page_size, int extend, void volatile **out
) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    if (wrapped->real_file->pMethods->iVersion < 2 ||
        wrapped->real_file->pMethods->xShmMap == NULL) {
        return SQLITE_IOERR_SHMMAP;
    }
    return wrapped->real_file->pMethods->xShmMap(
        wrapped->real_file, page, page_size, extend, out
    );
}

static int probe_shm_lock(sqlite3_file *file, int offset, int count, int flags) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    if (wrapped->real_file->pMethods->iVersion < 2 ||
        wrapped->real_file->pMethods->xShmLock == NULL) {
        return SQLITE_IOERR_SHMLOCK;
    }
    return wrapped->real_file->pMethods->xShmLock(
        wrapped->real_file, offset, count, flags
    );
}

static void probe_shm_barrier(sqlite3_file *file) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    if (wrapped->real_file->pMethods->iVersion >= 2 &&
        wrapped->real_file->pMethods->xShmBarrier != NULL) {
        wrapped->real_file->pMethods->xShmBarrier(wrapped->real_file);
    }
}

static int probe_shm_unmap(sqlite3_file *file, int delete_flag) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    if (wrapped->real_file->pMethods->iVersion < 2 ||
        wrapped->real_file->pMethods->xShmUnmap == NULL) {
        return SQLITE_OK;
    }
    return wrapped->real_file->pMethods->xShmUnmap(
        wrapped->real_file, delete_flag
    );
}

static int probe_fetch(
    sqlite3_file *file, sqlite3_int64 offset, int amount, void **out
) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    if (wrapped->real_file->pMethods->iVersion < 3 ||
        wrapped->real_file->pMethods->xFetch == NULL) {
        *out = NULL;
        return SQLITE_OK;
    }
    return wrapped->real_file->pMethods->xFetch(
        wrapped->real_file, offset, amount, out
    );
}

static int probe_unfetch(sqlite3_file *file, sqlite3_int64 offset, void *ptr) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    if (wrapped->real_file->pMethods->iVersion < 3 ||
        wrapped->real_file->pMethods->xUnfetch == NULL) {
        return SQLITE_OK;
    }
    return wrapped->real_file->pMethods->xUnfetch(
        wrapped->real_file, offset, ptr
    );
}

static const sqlite3_io_methods probe_io_methods = {
    3,
    probe_close,
    probe_read,
    probe_write,
    probe_truncate,
    probe_sync,
    probe_file_size,
    probe_lock,
    probe_unlock,
    probe_check_reserved_lock,
    probe_file_control,
    probe_sector_size,
    probe_device_characteristics,
    probe_shm_map,
    probe_shm_lock,
    probe_shm_barrier,
    probe_shm_unmap,
    probe_fetch,
    probe_unfetch
};

static int probe_open(
    sqlite3_vfs *vfs,
    const char *name,
    sqlite3_file *file,
    int flags,
    int *out_flags
) {
    SentinelProbeFile *wrapped = (SentinelProbeFile *)file;
    int rc;

    (void)vfs;
    memset(wrapped, 0, sizeof(*wrapped));
    wrapped->real_file = (sqlite3_file *)(
        (unsigned char *)file + sizeof(SentinelProbeFile)
    );
    memset(wrapped->real_file, 0, (size_t)default_vfs->szOsFile);

    rc = default_vfs->xOpen(
        default_vfs, name, wrapped->real_file, flags, out_flags
    );
    if (rc != SQLITE_OK) {
        wrapped->real_file = NULL;
        return rc;
    }

    wrapped->base.pMethods = &probe_io_methods;
    return SQLITE_OK;
}

#if defined(_WIN32)
#define SENTINEL_EXTENSION_EXPORT __declspec(dllexport)
#elif defined(__GNUC__) || defined(__clang__)
#define SENTINEL_EXTENSION_EXPORT __attribute__((visibility("default")))
#else
#define SENTINEL_EXTENSION_EXPORT
#endif

SENTINEL_EXTENSION_EXPORT
int sqlite3_sentinelvfs_init(
    sqlite3 *db,
    char **error_message,
    const sqlite3_api_routines *api
) {
    int rc;

    (void)db;
    (void)error_message;
    SQLITE_EXTENSION_INIT2(api);

    if (sentinel_vfs_registered) {
        return SQLITE_OK;
    }

    default_vfs = sqlite3_vfs_find(NULL);
    if (default_vfs == NULL ||
        default_vfs->szOsFile <= 0 ||
        default_vfs->xOpen == NULL) {
        return SQLITE_ERROR;
    }

    memset(&sentinel_vfs, 0, sizeof(sentinel_vfs));
    sentinel_vfs.iVersion = default_vfs->iVersion;
    sentinel_vfs.szOsFile = (int)(
        sizeof(SentinelProbeFile) + (size_t)default_vfs->szOsFile
    );
    sentinel_vfs.mxPathname = default_vfs->mxPathname;
    sentinel_vfs.zName = SENTINEL_VFS_NAME;
    sentinel_vfs.pAppData = default_vfs;
    sentinel_vfs.xOpen = probe_open;
    sentinel_vfs.xDelete = default_vfs->xDelete;
    sentinel_vfs.xAccess = default_vfs->xAccess;
    sentinel_vfs.xFullPathname = default_vfs->xFullPathname;
    sentinel_vfs.xDlOpen = default_vfs->xDlOpen;
    sentinel_vfs.xDlError = default_vfs->xDlError;
    sentinel_vfs.xDlSym = default_vfs->xDlSym;
    sentinel_vfs.xDlClose = default_vfs->xDlClose;
    sentinel_vfs.xRandomness = default_vfs->xRandomness;
    sentinel_vfs.xSleep = default_vfs->xSleep;
    sentinel_vfs.xCurrentTime = default_vfs->xCurrentTime;
    sentinel_vfs.xGetLastError = default_vfs->xGetLastError;
    if (default_vfs->iVersion >= 2) {
        sentinel_vfs.xCurrentTimeInt64 = default_vfs->xCurrentTimeInt64;
    }
    if (default_vfs->iVersion >= 3) {
        sentinel_vfs.xSetSystemCall = default_vfs->xSetSystemCall;
        sentinel_vfs.xGetSystemCall = default_vfs->xGetSystemCall;
        sentinel_vfs.xNextSystemCall = default_vfs->xNextSystemCall;
    }

    rc = sqlite3_vfs_register(&sentinel_vfs, 0);
    if (rc == SQLITE_OK) {
        sentinel_vfs_registered = 1;
    }
    return rc;
}
