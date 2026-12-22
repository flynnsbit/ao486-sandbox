/*
 * MiSTer FPGA AO486 IMGSET (ATA vendor command 0xFA) hardware emulation.
 *
 * Replicates MiSTer-devel/ao486_MiSTer/sw/imgset/IMGSET.C protocol verbatim:
 *   port = 0x1F0 (bus_id 0) or 0x170 (bus_id 1)
 *   port+6 = (drv << 4) | head
 *     bus 0, drv 0, head 1 -> fdd0  (QEMU "floppy0")
 *     bus 0, drv 0, head 2 -> fdd1  (QEMU "floppy1")
 *     bus 0, drv 0, head 0 -> ide00 (QEMU "ide0-hd0", pending)
 *     bus 0, drv 1, head 0 -> ide01 (QEMU "ide0-hd1", pending)
 *     bus 1, drv 0, head 0 -> ide10 (QEMU "ide1-cd0")
 *     bus 1, drv 1, head 0 -> ide11 (QEMU "ide1-cd1")
 *   port+7 = 0xFA
 *   guest polls BSY clear, writes 256 words (512-byte NUL-terminated path),
 *   guest polls BSY clear while host resolves & swaps media.
 *
 * Host base path comes from environment variable MISTER_AO486_HOME.
 * Optional JSONL trace file comes from MISTER_IMGSET_LOG.
 */
#include "qemu/osdep.h"
#include "qemu/main-loop.h"
#include "qemu/error-report.h"
#include "qapi/error.h"
#include "qapi/qapi-commands-block.h"
#include "qobject/qdict.h"
#include "qobject/qjson.h"
#include "system/block-backend.h"
#include "system/runstate.h"
#include "hw/ide/ide-bus.h"
#include "ide-internal.h"

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>

typedef struct MisterImgsetReq {
    IDEState *s;
    int bus_id;
    uint8_t unit;
    uint8_t head;
    char req_path[512];
} MisterImgsetReq;

bool cmd_mister_imgset(IDEState *s, uint8_t cmd);
void mister_imgset_transfer_done(IDEState *s);
extern void mister_cdda_stop(IDEState *s);

static void mister_log_event(const char *dev, const char *req_path,
                             const char *host_path, const char *fmt,
                             const char *status, const char *detail)
{
    const char *log_file = getenv("MISTER_IMGSET_LOG");
    fprintf(stderr, "[MISTER-IMGSET] dev=%s req=\"%s\" status=%s host=\"%s\"%s%s\n",
            dev, req_path, status, host_path ? host_path : "",
            detail && detail[0] ? " detail=" : "",
            detail && detail[0] ? detail : "");
    fflush(stderr);

    if (log_file && log_file[0]) {
        FILE *fp = fopen(log_file, "a");
        if (fp) {
            /* Minimal JSON escaping for quotes and backslashes */
            g_autofree char *e_req = g_strescape(req_path ? req_path : "", NULL);
            g_autofree char *e_host = g_strescape(host_path ? host_path : "", NULL);
            g_autofree char *e_det = g_strescape(detail ? detail : "", NULL);
            fprintf(fp,
                    "{\"dev\":\"%s\",\"req\":\"%s\",\"host\":\"%s\","
                    "\"driver\":\"%s\",\"status\":\"%s\",\"detail\":\"%s\"}\n",
                    dev, e_req, e_host, fmt ? fmt : "", status, e_det);
            fclose(fp);
        }
    }
}

/* Case-insensitive path resolution under MISTER_AO486_HOME, blocking ".." */
static char *mister_resolve_path(const char *home, const char *req)
{
    if (!home || !home[0] || !req || !req[0]) {
        return NULL;
    }

    g_autofree char *norm = g_strdup(req);
    for (char *p = norm; *p; p++) {
        if (*p == '\\') {
            *p = '/';
        }
    }

    const char *cur_in = norm;
    while (*cur_in == '/') {
        cur_in++;
    }
    if (!*cur_in) {
        return NULL;
    }

    char *acc = g_strdup(home);
    g_auto(GStrv) parts = g_strsplit(cur_in, "/", -1);
    for (int i = 0; parts && parts[i]; i++) {
        const char *seg = parts[i];
        if (!seg[0] || strcmp(seg, ".") == 0) {
            continue;
        }
        if (strcmp(seg, "..") == 0) {
            g_free(acc);
            return NULL;
        }

        char *direct = g_build_filename(acc, seg, NULL);
        if (access(direct, F_OK) == 0) {
            g_free(acc);
            acc = direct;
            continue;
        }
        g_free(direct);

        DIR *dp = opendir(acc);
        if (!dp) {
            g_free(acc);
            return NULL;
        }
        char *matched = NULL;
        struct dirent *de;
        while ((de = readdir(dp)) != NULL) {
            if (g_ascii_strcasecmp(de->d_name, seg) == 0) {
                matched = g_build_filename(acc, de->d_name, NULL);
                break;
            }
        }
        closedir(dp);
        g_free(acc);
        if (!matched) {
            return NULL;
        }
        acc = matched;
    }

    struct stat st;
    if (stat(acc, &st) != 0 || !S_ISREG(st.st_mode)) {
        g_free(acc);
        return NULL;
    }
    return acc;
}

static bool is_raw_cd_2352(const char *path)
{
    int fd = open(path, O_RDONLY);
    if (fd < 0) {
        return false;
    }
    uint8_t sig[5];
    bool hit = false;
    const off_t offsets[3] = {
        (off_t)(16ULL * 2352ULL + 16ULL + 1ULL), /* MODE1/2352 */
        (off_t)(16ULL * 2352ULL + 24ULL + 1ULL), /* MODE2/2352 */
        (off_t)(16ULL * 2336ULL +  8ULL + 1ULL), /* MODE2/2336 */
    };
    for (int i = 0; i < 3; i++) {
        if (pread(fd, sig, 5, offsets[i]) == 5 && memcmp(sig, "CD001", 5) == 0) {
            hit = true;
            break;
        }
    }
    close(fd);
    return hit;
}

static bool has_ext_ci(const char *path, const char *ext)
{
    size_t plen = strlen(path);
    size_t elen = strlen(ext);
    return plen >= elen && g_ascii_strcasecmp(path + plen - elen, ext) == 0;
}

static IDEState *exo_find_ide_state(const char *qemu_dev)
{
    BlockBackend *blk = qemu_dev ? blk_by_name(qemu_dev) : NULL;
    if (!blk) {
        return NULL;
    }
    DeviceState *dev = blk_get_attached_dev(blk);
    if (!dev || !object_dynamic_cast(OBJECT(dev), TYPE_IDE_DEVICE)) {
        return NULL;
    }
    IDEDevice *idev = IDE_DEVICE(dev);
    IDEBus *bus = IDE_BUS(qdev_get_parent_bus(dev));
    if (!bus || idev->unit > 1) {
        return NULL;
    }
    return &bus->ifs[idev->unit];
}

static bool exo_mount_medium(IDEState *s, const char *qemu_dev, const char *mister_dev,
                             const char *req_str, const char *host_path, bool is_cd)
{
    if (!qemu_dev || !blk_by_name(qemu_dev)) {
        mister_log_event(mister_dev, req_str, host_path, NULL, "no_device", qemu_dev);
        return false;
    }
    IDEState *cd_s = is_cd ? exo_find_ide_state(qemu_dev) : NULL;
    if (!host_path || !host_path[0]) {
        if (cd_s) {
            mister_cdda_stop(cd_s);
        }
        Error *err = NULL;
        qmp_eject(qemu_dev, NULL, true, true, &err);
        if (err) {
            error_free(err);
        }
        mister_log_event(mister_dev, req_str, NULL, NULL, "ejected", NULL);
        return true;
    }

    const char *fmt = "raw";
    if (is_cd && (has_ext_ci(host_path, ".cue") || has_ext_ci(host_path, ".ccd"))) {
        fmt = "cue";
    } else if (is_cd && (has_ext_ci(host_path, ".img") || has_ext_ci(host_path, ".bin")) &&
               is_raw_cd_2352(host_path)) {
        fmt = "cue";
    }

    if (cd_s) {
        mister_cdda_stop(cd_s);
    }
    Error *err = NULL;
    BlockdevChangeReadOnlyMode ro_mode = is_cd
        ? BLOCKDEV_CHANGE_READ_ONLY_MODE_READ_ONLY
        : BLOCKDEV_CHANGE_READ_ONLY_MODE_RETAIN;

    QDict *file_opts = qdict_new();
    qdict_put_str(file_opts, "driver", "file");
    qdict_put_str(file_opts, "filename", host_path);
    qdict_put_str(file_opts, "locking", "off");

    QDict *top_opts = qdict_new();
    qdict_put_str(top_opts, "driver", fmt);
    qdict_put_obj(top_opts, "file", QOBJECT(file_opts));

    GString *json_body = qobject_to_json(QOBJECT(top_opts));
    qobject_unref(top_opts);
    char *json_uri = g_strdup_printf("json:%s", json_body->str);
    g_string_free(json_body, true);

    qmp_blockdev_change_medium(qemu_dev, NULL, json_uri, NULL,
                               true, true, true, ro_mode, &err);
    g_free(json_uri);
    if (err) {
        const char *emsg = error_get_pretty(err);
        mister_log_event(mister_dev, req_str, host_path, fmt, "error", emsg);
        error_free(err);
        return false;
    }
    if (cd_s) {
        /* Set one-shot UNIT_ATTENTION on the ACTUAL target CD IDEState (ide1-cd0/cd1),
         * NOT on ide0-hd0! Prevents DOS/SHSUCDX from hitting NOT_READY on hot-mount. */
        cd_s->sense_key = 0;
        cd_s->asc = 0;
        cd_s->cdrom_changed = 3;
    }
    (void)s;
    mister_log_event(mister_dev, req_str, host_path, fmt, "mounted", NULL);
    return true;
}

static char *exo_resolve_in_cache(const char *cache_dir, const char *req_token, bool prefer_fdd)
{
    if (!cache_dir || !cache_dir[0] || !req_token || !req_token[0]) {
        return NULL;
    }
    /* Extract basename after last / or \ */
    const char *base = req_token;
    for (const char *p = req_token; *p; p++) {
        if (*p == '/' || *p == '\\') {
            base = p + 1;
        }
    }
    if (!base[0]) {
        return NULL;
    }
    const char *subdirs[3] = {
        prefer_fdd ? "floppy" : "cd",
        prefer_fdd ? "cd" : "floppy",
        NULL
    };
    for (int i = 0; i < 3; i++) {
        g_autofree char *dir = subdirs[i]
            ? g_build_filename(cache_dir, subdirs[i], NULL)
            : g_strdup(cache_dir);
        char *hit = mister_resolve_path(dir, base);
        if (hit) {
            return hit;
        }
    }
    return NULL;
}

/* Parse quoted tokens from @EXO: command string */
static GPtrArray *exo_split_quoted(const char *s)
{
    GPtrArray *arr = g_ptr_array_new_with_free_func(g_free);
    GString *cur = g_string_new(NULL);
    bool in_q = false;
    for (const char *p = s; *p; p++) {
        if (*p == '"') {
            in_q = !in_q;
        } else if (!in_q && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) {
            if (cur->len > 0) {
                g_ptr_array_add(arr, g_strdup(cur->str));
                g_string_truncate(cur, 0);
            }
        } else {
            g_string_append_c(cur, *p);
        }
    }
    if (cur->len > 0) {
        g_ptr_array_add(arr, g_strdup(cur->str));
    }
    g_string_free(cur, true);
    return arr;
}

static bool mister_handle_exo_hypercall(IDEState *s, const char *pkt)
{
    const char *cache_dir = getenv("MISTER_EXO_CACHE_DIR");
    if (!cache_dir || !cache_dir[0]) {
        cache_dir = getenv("MISTER_AO486_HOME");
    }

    g_autoptr(GPtrArray) args = exo_split_quoted(pkt + 5);
    if (!args || args->len == 0) {
        return true;
    }
    const char *verb = g_ptr_array_index(args, 0);

    if (g_ascii_strcasecmp(verb, "IMGMOUNT") == 0 && args->len >= 3) {
        const char *drv = g_ptr_array_index(args, 1);
        const char *mtype = "";
        const char *first_file = NULL;
        for (guint i = 2; i < args->len; i++) {
            const char *tok = g_ptr_array_index(args, i);
            if (tok[0] == '-') {
                if (g_ascii_strcasecmp(tok, "-t") == 0 && i + 1 < args->len) {
                    mtype = g_ptr_array_index(args, ++i);
                } else if (g_ascii_strcasecmp(tok, "-fs") == 0 ||
                           g_ascii_strcasecmp(tok, "-ide") == 0 ||
                           g_ascii_strcasecmp(tok, "-size") == 0) {
                    if (i + 1 < args->len) {
                        i++;
                    }
                }
                continue;
            }
            if (!first_file) {
                first_file = tok;
            }
        }
        bool is_fdd = (g_ascii_strcasecmp(drv, "a") == 0 || g_ascii_strcasecmp(drv, "b") == 0 ||
                       g_ascii_strcasecmp(mtype, "floppy") == 0);
        const char *qdev = is_fdd
            ? (g_ascii_strcasecmp(drv, "b") == 0 ? "floppy1" : "floppy0")
            : (g_ascii_strcasecmp(drv, "e") == 0 ? "ide1-cd1" : "ide1-cd0");
        g_autofree char *host = exo_resolve_in_cache(cache_dir, first_file, is_fdd);
        if (!host) {
            mister_log_event("@EXO:IMGMOUNT", pkt, NULL, NULL, "not_found", first_file);
            return false;
        }
        return exo_mount_medium(s, qdev, "@EXO:IMGMOUNT", pkt, host, !is_fdd);
    }

    if (g_ascii_strcasecmp(verb, "MOUNT") == 0 && args->len >= 2) {
        const char *arg1 = g_ptr_array_index(args, 1);
        if (g_ascii_strcasecmp(arg1, "-u") == 0 && args->len >= 3) {
            const char *drv = g_ptr_array_index(args, 2);
            bool is_fdd = (g_ascii_strcasecmp(drv, "a") == 0 || g_ascii_strcasecmp(drv, "b") == 0);
            const char *qdev = is_fdd ? "floppy0" : "ide1-cd0";
            return exo_mount_medium(s, qdev, "@EXO:MOUNT", pkt, "", !is_fdd);
        }
        bool is_fdd = (g_ascii_strcasecmp(arg1, "a") == 0 || g_ascii_strcasecmp(arg1, "b") == 0);
        const char *pre_name = is_fdd ? "mount_a.img" : "mount_d.iso";
        g_autofree char *host = exo_resolve_in_cache(cache_dir, pre_name, is_fdd);
        if (host) {
            return exo_mount_medium(s, is_fdd ? "floppy0" : "ide1-cd0",
                                    "@EXO:MOUNT", pkt, host, !is_fdd);
        }
        mister_log_event("@EXO:MOUNT", pkt, NULL, NULL, "ok", "handled");
        return true;
    }

    if (g_ascii_strcasecmp(verb, "BOOT") == 0) {
        bool boot_fdd = true;
        const char *img = NULL;
        for (guint i = 1; i < args->len; i++) {
            const char *tok = g_ptr_array_index(args, i);
            if (g_ascii_strcasecmp(tok, "-l") == 0 && i + 1 < args->len) {
                const char *d = g_ptr_array_index(args, ++i);
                boot_fdd = (d[0] == 'a' || d[0] == 'A');
            } else if (tok[0] != '-' && !img) {
                img = tok;
            }
        }
        if (img) {
            g_autofree char *host = exo_resolve_in_cache(cache_dir, img, boot_fdd);
            if (host && boot_fdd) {
                exo_mount_medium(s, "floppy0", "@EXO:BOOT", pkt, host, false);
            }
        }
        mister_log_event("@EXO:BOOT", pkt, NULL, NULL, "reset_requested", boot_fdd ? "floppy" : "hdd");
        qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
        return true;
    }

    /* CONFIG, CYCLES, MIXER, EXIT */
    mister_log_event(verb, pkt, NULL, NULL, "ok", NULL);
    return true;
}

static void mister_imgset_bh(void *opaque)
{
    MisterImgsetReq *req = opaque;
    IDEState *s = req->s;
    if (strncmp(req->req_path, "@EXO:", 5) == 0) {
        bool ok = mister_handle_exo_hypercall(s, req->req_path);
        s->error = ok ? 0 : ABRT_ERR;
        s->status = READY_STAT | SEEK_STAT | (ok ? 0 : ERR_STAT);
        g_free(req);
        return;
    }
    const char *home = getenv("MISTER_AO486_HOME");
    const char *mister_dev = "unknown";
    const char *qemu_dev = NULL;
    bool is_cd = false;
    bool is_hdd = false;
    g_autofree char *resolved = NULL;

    if (req->bus_id == 0) {
        if (req->unit == 0 && req->head == 1) {
            mister_dev = "fdd0";
            qemu_dev = "floppy0";
        } else if (req->unit == 0 && req->head == 2) {
            mister_dev = "fdd1";
            qemu_dev = "floppy1";
        } else if (req->unit == 0) {
            mister_dev = "ide00";
            qemu_dev = "ide0-hd0";
            is_hdd = true;
        } else {
            mister_dev = "ide01";
            qemu_dev = "ide0-hd1";
            is_hdd = true;
        }
    } else {
        is_cd = true;
        if (req->unit == 0) {
            mister_dev = "ide10";
            qemu_dev = "ide1-cd0";
        } else {
            mister_dev = "ide11";
            qemu_dev = "ide1-cd1";
        }
    }

    if (!home || !home[0]) {
        mister_log_event(mister_dev, req->req_path, NULL, NULL,
                         "disabled", "MISTER_AO486_HOME not set");
        goto done;
    }

    if (is_hdd) {
        resolved = mister_resolve_path(home, req->req_path);
        mister_log_event(mister_dev, req->req_path, resolved, "vpc",
                         resolved ? "hdd_pending" : "not_found",
                         "HDD swap recorded (takes effect on reboot)");
        goto done;
    }

    if (!blk_by_name(qemu_dev)) {
        mister_log_event(mister_dev, req->req_path, NULL, NULL,
                         "no_device", qemu_dev);
        goto done;
    }

    resolved = mister_resolve_path(home, req->req_path);
    if (!resolved) {
        /* Eject current medium so CHKDRV.EXE sees empty drive and IMGTRY falls back */
        if (is_cd) {
            mister_cdda_stop(s);
        }
        Error *err = NULL;
        qmp_eject(qemu_dev, NULL, true, true, &err);
        if (err) {
            error_free(err);
        }
        mister_log_event(mister_dev, req->req_path, NULL, NULL,
                         "not_found_ejected", NULL);
        goto done;
    }

    const char *fmt = "raw";
    if (is_cd && (has_ext_ci(resolved, ".cue") || has_ext_ci(resolved, ".ccd"))) {
        fmt = "cue";
    } else if (is_cd && (has_ext_ci(resolved, ".img") || has_ext_ci(resolved, ".bin")) &&
               is_raw_cd_2352(resolved)) {
        fmt = "cue";
    } else if (is_cd && has_ext_ci(resolved, ".chd")) {
        /* CHD is not natively mounted here; eject so IMGTRY.BAT falls back to .cue/.iso */
        Error *err = NULL;
        qmp_eject(qemu_dev, NULL, true, true, &err);
        if (err) {
            error_free(err);
        }
        mister_log_event(mister_dev, req->req_path, resolved, "chd",
                         "unsupported_ejected", "chd fallback to cue/iso");
        goto done;
    }

    if (is_cd) {
        mister_cdda_stop(s);
    }
    Error *err = NULL;
    BlockdevChangeReadOnlyMode ro_mode = is_cd
        ? BLOCKDEV_CHANGE_READ_ONLY_MODE_READ_ONLY
        : BLOCKDEV_CHANGE_READ_ONLY_MODE_RETAIN;

    /* Disable POSIX byte-range file locking so SMB/NFS mounts on macOS/Linux
     * (which reject fcntl F_SETLK with ENOTSUP) mount CD/floppy images cleanly. */
    {
        QDict *file_opts = qdict_new();
        qdict_put_str(file_opts, "driver", "file");
        qdict_put_str(file_opts, "filename", resolved);
        qdict_put_str(file_opts, "locking", "off");

        QDict *top_opts = qdict_new();
        qdict_put_str(top_opts, "driver", fmt);
        qdict_put_obj(top_opts, "file", QOBJECT(file_opts));

        GString *json_body = qobject_to_json(QOBJECT(top_opts));
        qobject_unref(top_opts);
        char *json_uri = g_strdup_printf("json:%s", json_body->str);
        g_string_free(json_body, true);

        qmp_blockdev_change_medium(qemu_dev, NULL, json_uri, NULL,
                                   true, /*force=*/true,
                                   true, ro_mode, &err);
        g_free(json_uri);
    }
    if (err) {
        const char *emsg = error_get_pretty(err);
        mister_log_event(mister_dev, req->req_path, resolved, fmt, "error", emsg);
        error_free(err);
    } else {
        /* Always use one-shot UNIT_ATTENTION (cdrom_changed=3) on CD mount so
         * VIDE-CDD.SYS / MSCDEX / SHSUCDX flush cached disc/empty-drive state
         * without getting stuck (atapi.c auto-clears 3 -> 4 -> 0). */
        if (is_cd) {
            s->sense_key = 0;
            s->asc = 0;
            s->cdrom_changed = 3;
        }
        mister_log_event(mister_dev, req->req_path, resolved, fmt, "mounted", NULL);
    }

done:
    s->status = READY_STAT | SEEK_STAT;
    g_free(req);
}

void mister_imgset_transfer_done(IDEState *s)
{
    MisterImgsetReq *req = g_new0(MisterImgsetReq, 1);
    req->s = s;
    req->bus_id = s->bus->bus_id;
    req->unit = s->bus->unit;
    req->head = s->select & 0x0f;
    memcpy(req->req_path, s->io_buffer, 511);
    req->req_path[511] = '\0';

    /* Stop PIO transfer, then hold BSY until main-loop BH finishes media swap */
    ide_transfer_stop(s);
    s->status = READY_STAT | BUSY_STAT;
    aio_bh_schedule_oneshot(qemu_get_aio_context(), mister_imgset_bh, req);
}

bool cmd_mister_imgset(IDEState *s, uint8_t cmd)
{
    /* Clear BSY and assert DRQ so IMGSET.EXE can PIO-write the 512-byte path */
    s->status = READY_STAT | SEEK_STAT;
    ide_transfer_start(s, s->io_buffer, 512, mister_imgset_transfer_done);
    return false;
}
