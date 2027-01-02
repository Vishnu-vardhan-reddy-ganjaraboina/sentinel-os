/*
 * Diagnostic-only loadable VFS registration probe.
 *
 * This copies the default VFS descriptor and registers a second name. It
 * deliberately delegates every operation to the default VFS. It proves that
 * an extension loaded through APSW can register a VFS in APSW's SQLite
 * runtime; it does NOT provide handle-bound I/O or path-race protection.
 */
#include <string.h>
#include "sqlite3ext.h"

SQLITE_EXTENSION_INIT1

static sqlite3_vfs sentinel_vfs;
static int sentinel_vfs_registered = 0;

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
    sqlite3_vfs *default_vfs;
    int rc;

    (void)db;
    (void)error_message;
    SQLITE_EXTENSION_INIT2(api);

    if (sentinel_vfs_registered) {
        return SQLITE_OK;
    }

    default_vfs = sqlite3_vfs_find(NULL);
    if (default_vfs == NULL) {
        return SQLITE_ERROR;
    }

    /* Keep the default VFS's file layout and callbacks unchanged. */
    memcpy(&sentinel_vfs, default_vfs, sizeof(sqlite3_vfs));
    sentinel_vfs.zName = "sentinel_handle_v1_probe";
    sentinel_vfs.pNext = NULL;

    rc = sqlite3_vfs_register(&sentinel_vfs, 0);
    if (rc == SQLITE_OK) {
        sentinel_vfs_registered = 1;
    }
    return rc;
}
