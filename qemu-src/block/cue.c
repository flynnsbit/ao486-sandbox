/*
 * Read-only CUE/BIN and CCD/IMG CD-ROM block driver for MiSTer AO486 sandbox.
 *
 * Translates 2048-byte ATAPI CD-ROM sector reads directly into raw 2352-byte
 * (MODE1/2352, MODE2/2352), 2336-byte (MODE2/2336), or 2048-byte (MODE1/2048)
 * sectors inside the backing .bin/.img file with zero temporary copies.
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "block/block-io.h"
#include "block/block_int.h"
#include "qemu/module.h"
#include "qemu/error-report.h"

#include <ctype.h>
#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>

typedef struct BDRVCueState {
    int bin_fd;
    uint32_t raw_sector_size;
    uint32_t data_offset;
    uint64_t start_lba;
    uint64_t data_sectors;
} BDRVCueState;

static char *cue_find_file_ci(const char *dir_path, const char *target_name)
{
    DIR *dp;
    struct dirent *de;
    char *direct;

    /* Strip any Windows or Unix leading path components from CUE FILE entry */
    const char *base = target_name;
    const char *s1 = strrchr(base, '\\');
    const char *s2 = strrchr(base, '/');
    if (s1 && (!s2 || s1 > s2)) {
        base = s1 + 1;
    } else if (s2) {
        base = s2 + 1;
    }

    direct = g_build_filename(dir_path, base, NULL);
    if (access(direct, R_OK) == 0) {
        return direct;
    }
    g_free(direct);

    dp = opendir(dir_path);
    if (!dp) {
        return NULL;
    }
    while ((de = readdir(dp)) != NULL) {
        if (g_ascii_strcasecmp(de->d_name, base) == 0) {
            char *found = g_build_filename(dir_path, de->d_name, NULL);
            closedir(dp);
            return found;
        }
    }
    closedir(dp);
    return NULL;
}

static bool cue_parse_msf(const char *s, uint64_t *lba_out)
{
    unsigned int mm = 0, ss = 0, ff = 0;
    if (sscanf(s, "%u:%u:%u", &mm, &ss, &ff) == 3) {
        *lba_out = ((uint64_t)mm * 60ULL + (uint64_t)ss) * 75ULL + (uint64_t)ff;
        return true;
    }
    return false;
}

static bool cue_probe_iso9660(int fd, uint32_t raw_sz, uint32_t data_off, uint64_t start_lba)
{
    uint8_t sig[5];
    off_t off = (off_t)((start_lba + 16ULL) * (uint64_t)raw_sz + (uint64_t)data_off + 1ULL);
    if (pread(fd, sig, 5, off) == 5 && memcmp(sig, "CD001", 5) == 0) {
        return true;
    }
    return false;
}

static int cue_probe(const uint8_t *buf, int buf_size, const char *filename)
{
    if (!filename) {
        return 0;
    }
    size_t len = strlen(filename);
    if (len >= 4 && (g_ascii_strcasecmp(filename + len - 4, ".cue") == 0 ||
                     g_ascii_strcasecmp(filename + len - 4, ".ccd") == 0)) {
        return 100;
    }
    return 0;
}

static int cue_open(BlockDriverState *bs, QDict *options, int flags, Error **errp)
{
    BDRVCueState *s = bs->opaque;
    int ret;
    char *cue_buf = NULL;
    char *dir_path = NULL;
    char *bin_path = NULL;
    char *first_file = NULL;
    uint32_t raw_sz = 2352;
    uint32_t data_off = 16;
    uint64_t start_lba = 0;
    uint64_t end_lba = 0;
    bool have_end_lba = false;
    struct stat st;

    GLOBAL_STATE_CODE();

    s->bin_fd = -1;

    bdrv_graph_rdlock_main_loop();
    ret = bdrv_apply_auto_read_only(bs, NULL, errp);
    bdrv_graph_rdunlock_main_loop();
    if (ret < 0) {
        return ret;
    }

    ret = bdrv_open_file_child(NULL, options, "file", bs, errp);
    if (ret < 0) {
        return ret;
    }

    GRAPH_RDLOCK_GUARD_MAINLOOP();

    const char *cue_filename = bs->file->bs->filename;
    dir_path = g_path_get_dirname(cue_filename);

    size_t fn_len = strlen(cue_filename);
    bool is_ccd = (fn_len >= 4 && g_ascii_strcasecmp(cue_filename + fn_len - 4, ".ccd") == 0);
    bool is_raw_bin = (fn_len >= 4 && (g_ascii_strcasecmp(cue_filename + fn_len - 4, ".img") == 0 ||
                                       g_ascii_strcasecmp(cue_filename + fn_len - 4, ".bin") == 0));

    if (is_raw_bin) {
        /* Raw 2352-byte CloneCD .img / .bin mounted directly without a .cue sheet */
        bin_path = g_strdup(cue_filename);
    } else if (is_ccd) {
        /* CloneCD .ccd -> sibling .img with same stem */
        char *base = g_path_get_basename(cue_filename);
        size_t blen = strlen(base);
        if (blen >= 4) {
            memcpy(base + blen - 4, ".img", 4);
        }
        bin_path = cue_find_file_ci(dir_path, base);
        g_free(base);
    } else {
        gsize cue_sz = 0;
        if (!g_file_get_contents(cue_filename, &cue_buf, &cue_sz, NULL) ||
            cue_sz == 0 || cue_sz > 262144) {
            error_setg(errp, "Failed to read CUE sheet %s", cue_filename);
            ret = -EINVAL;
            goto fail;
        }

        int file_count = 0;
        int cur_track = 0;
        char *saveptr = NULL;
        char *line = strtok_r(cue_buf, "\r\n", &saveptr);
        while (line) {
            while (*line && isspace((unsigned char)*line)) {
                line++;
            }
            if (g_ascii_strncasecmp(line, "FILE ", 5) == 0) {
                file_count++;
                if (!first_file) {
                    const char *p = line + 5;
                    while (*p && isspace((unsigned char)*p)) {
                        p++;
                    }
                    if (*p == '"') {
                        p++;
                        const char *q = strchr(p, '"');
                        if (q && q > p) {
                            first_file = g_strndup(p, (gsize)(q - p));
                        }
                    } else {
                        const char *q = p;
                        while (*q && !isspace((unsigned char)*q)) {
                            q++;
                        }
                        if (q > p) {
                            first_file = g_strndup(p, (gsize)(q - p));
                        }
                    }
                }
            } else if (g_ascii_strncasecmp(line, "TRACK ", 6) == 0) {
                int trk = 0;
                char mode[32] = {0};
                if (sscanf(line + 6, "%d %31s", &trk, mode) >= 1) {
                    cur_track = trk;
                    if (trk == 1 && file_count <= 1) {
                        if (g_ascii_strcasecmp(mode, "MODE1/2352") == 0) {
                            raw_sz = 2352;
                            data_off = 16;
                        } else if (g_ascii_strcasecmp(mode, "MODE2/2352") == 0) {
                            raw_sz = 2352;
                            data_off = 24;
                        } else if (g_ascii_strcasecmp(mode, "MODE1/2048") == 0) {
                            raw_sz = 2048;
                            data_off = 0;
                        } else if (g_ascii_strcasecmp(mode, "MODE2/2336") == 0) {
                            raw_sz = 2336;
                            data_off = 8;
                        }
                    }
                }
            } else if (g_ascii_strncasecmp(line, "INDEX ", 6) == 0) {
                int idx = -1;
                char msf[32] = {0};
                if (sscanf(line + 6, "%d %31s", &idx, msf) == 2) {
                    uint64_t lba = 0;
                    if (cue_parse_msf(msf, &lba)) {
                        if (cur_track == 1 && idx == 1 && file_count <= 1) {
                            start_lba = lba;
                        } else if (cur_track == 2 && file_count == 1 && !have_end_lba &&
                                   (idx == 0 || idx == 1)) {
                            end_lba = lba;
                            have_end_lba = true;
                        }
                    }
                }
            }
            line = strtok_r(NULL, "\r\n", &saveptr);
        }

        if (first_file) {
            bin_path = cue_find_file_ci(dir_path, first_file);
        }
        /* Fallback: same stem with .bin or .img */
        if (!bin_path) {
            const char *exts[2] = { ".bin", ".img" };
            for (int e = 0; e < 2 && !bin_path; e++) {
                char *base = g_path_get_basename(cue_filename);
                size_t blen = strlen(base);
                if (blen >= 4) {
                    memcpy(base + blen - 4, exts[e], 4);
                }
                bin_path = cue_find_file_ci(dir_path, base);
                g_free(base);
            }
        }
    }

    if (!bin_path) {
        error_setg(errp, "CUE/CCD backing image not found for %s (ref=%s)",
                   cue_filename, first_file ? first_file : "(none)");
        ret = -ENOENT;
        goto fail;
    }

    s->bin_fd = open(bin_path, O_RDONLY);
    if (s->bin_fd < 0) {
        ret = -errno;
        error_setg_errno(errp, errno, "Could not open backing CD image %s", bin_path);
        goto fail;
    }

    if (fstat(s->bin_fd, &st) < 0) {
        ret = -errno;
        error_setg_errno(errp, errno, "fstat failed on %s", bin_path);
        goto fail;
    }

    /* Verify or auto-detect sector layout via ISO9660 "CD001" magic at LBA 16 */
    if (!cue_probe_iso9660(s->bin_fd, raw_sz, data_off, start_lba)) {
        const uint32_t layouts[4][2] = {
            { 2352, 16 },
            { 2352, 24 },
            { 2048, 0  },
            { 2336, 8  },
        };
        for (int i = 0; i < 4; i++) {
            if (cue_probe_iso9660(s->bin_fd, layouts[i][0], layouts[i][1], start_lba)) {
                raw_sz = layouts[i][0];
                data_off = layouts[i][1];
                break;
            }
        }
    }

    uint64_t total_raw_sectors = (uint64_t)st.st_size / (uint64_t)raw_sz;
    uint64_t data_sectors = (total_raw_sectors > start_lba) ? (total_raw_sectors - start_lba) : 0;
    if (have_end_lba && end_lba > start_lba && (end_lba - start_lba) < data_sectors) {
        data_sectors = end_lba - start_lba;
    }

    s->raw_sector_size = raw_sz;
    s->data_offset = data_off;
    s->start_lba = start_lba;
    s->data_sectors = data_sectors;
    bs->total_sectors = (int64_t)(data_sectors * 4ULL); /* 2048 / 512 = 4 */

    g_free(cue_buf);
    g_free(first_file);
    g_free(bin_path);
    g_free(dir_path);
    return 0;

fail:
    if (s->bin_fd >= 0) {
        close(s->bin_fd);
        s->bin_fd = -1;
    }
    g_free(cue_buf);
    g_free(first_file);
    g_free(bin_path);
    g_free(dir_path);
    return ret;
}

static int64_t coroutine_fn cue_co_getlength(BlockDriverState *bs)
{
    BDRVCueState *s = bs->opaque;
    return (int64_t)(s->data_sectors * 2048ULL);
}

static void cue_refresh_limits(BlockDriverState *bs, Error **errp)
{
    bs->bl.request_alignment = BDRV_SECTOR_SIZE;
}

static int coroutine_fn GRAPH_RDLOCK
cue_co_preadv(BlockDriverState *bs, int64_t offset, int64_t bytes,
              QEMUIOVector *qiov, BdrvRequestFlags flags)
{
    BDRVCueState *s = bs->opaque;
    uint8_t sec_buf[2048];
    int64_t done = 0;

    while (done < bytes) {
        uint64_t pos = (uint64_t)(offset + done);
        uint64_t cd_lba = pos / 2048ULL;
        uint32_t in_sec = (uint32_t)(pos % 2048ULL);
        uint32_t chunk = (uint32_t)MIN((int64_t)(bytes - done), (int64_t)(2048U - in_sec));

        if (cd_lba >= s->data_sectors) {
            memset(sec_buf, 0, chunk);
        } else {
            off_t file_off = (off_t)((s->start_lba + cd_lba) * (uint64_t)s->raw_sector_size
                                     + (uint64_t)s->data_offset
                                     + (uint64_t)in_sec);
            ssize_t r = pread(s->bin_fd, sec_buf, chunk, file_off);
            if (r < 0) {
                return -errno;
            }
            if ((uint32_t)r < chunk) {
                memset(sec_buf + r, 0, chunk - (uint32_t)r);
            }
        }
        qemu_iovec_from_buf(qiov, done, sec_buf, chunk);
        done += chunk;
    }
    return 0;
}

static void cue_close(BlockDriverState *bs)
{
    BDRVCueState *s = bs->opaque;
    if (s->bin_fd >= 0) {
        close(s->bin_fd);
        s->bin_fd = -1;
    }
}

static BlockDriver bdrv_cue = {
    .format_name         = "cue",
    .instance_size       = sizeof(BDRVCueState),
    .bdrv_probe          = cue_probe,
    .bdrv_open           = cue_open,
    .bdrv_child_perm     = bdrv_default_perms,
    .bdrv_refresh_limits = cue_refresh_limits,
    .bdrv_co_getlength   = cue_co_getlength,
    .bdrv_co_preadv      = cue_co_preadv,
    .bdrv_close          = cue_close,
    .is_format           = true,
};

static void bdrv_cue_init(void)
{
    bdrv_register(&bdrv_cue);
}

block_init(bdrv_cue_init);
