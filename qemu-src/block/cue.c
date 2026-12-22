/*
 * Read-only CUE/BIN and CCD/IMG CD-ROM block driver for MiSTer AO486 sandbox.
 *
 * Translates 2048-byte ATAPI CD-ROM sector reads directly into raw 2352-byte
 * (MODE1/2352, MODE2/2352), 2336-byte (MODE2/2336), or 2048-byte (MODE1/2048)
 * sectors inside the backing .bin/.img file with zero temporary copies, and
 * provides full multi-track TOC + raw 2352-byte Red Book CD-Audio sector reads
 * for both single-file and multi-file BIN/CUE discs.
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "block/block-io.h"
#include "block/block_int.h"
#include "qemu/bswap.h"
#include "qemu/module.h"
#include "qemu/error-report.h"

#include <ctype.h>
#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>

typedef struct CueTocTrack {
    uint8_t track_num;
    uint8_t is_audio;
    uint32_t start_lba;       /* Disc-wide LBA of INDEX 01 */
    uint32_t pregap_lba;      /* Virtual PREGAP/POSTGAP silence preceding this track */
    uint32_t data_end_lba;    /* Exclusive end LBA of actual file data for this track */
    uint32_t file_offset_lba; /* Sector offset within backing file for INDEX 01 */
    uint64_t file_byte_offset;/* Optional byte offset in backing file (e.g. WAV data chunk) */
    bool own_file;            /* True when track belongs to a secondary FILE entry */
    int bin_fd;               /* Separate fd for multi-file CUE, or -1 (uses s->bin_fd if !own_file) */
    uint32_t raw_sector_size; /* 2352 for AUDIO / MODE1_2352 / MODE2_2352 */
} CueTocTrack;

typedef struct BDRVCueState {
    int bin_fd;
    uint32_t raw_sector_size;
    uint32_t data_offset;
    uint64_t start_lba;
    uint64_t data_sectors;
    CueTocTrack tracks[99];
    int num_tracks;
    uint32_t leadout_lba;
} BDRVCueState;

int bdrv_cue_read_toc(BlockDriverState *bs, uint8_t *buf, int msf, int start_track);
int bdrv_cue_read_toc_raw(BlockDriverState *bs, uint8_t *buf, int msf, int session_num);
int bdrv_cue_get_last_track(BlockDriverState *bs);
uint32_t bdrv_cue_get_leadout_lba(BlockDriverState *bs);
bool bdrv_cue_find_track(BlockDriverState *bs, uint32_t lba,
                         uint8_t *track_out, uint8_t *is_audio_out,
                         uint32_t *track_start_lba_out);
bool bdrv_cue_get_track_bounds(BlockDriverState *bs, uint8_t track_num,
                               uint32_t *start_lba_out, uint32_t *end_lba_out);
ssize_t bdrv_cue_read_audio_sector(BlockDriverState *bs, uint32_t lba,
                                   uint8_t *buf_2352);
ssize_t bdrv_cue_read_raw_sector(BlockDriverState *bs, uint32_t lba,
                                 uint8_t *buf_2352);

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

static bool cue_parse_wav_data(int fd, uint64_t file_size,
                               uint64_t *data_off_out, uint64_t *data_size_out)
{
    uint8_t hdr[12];
    if (file_size < 44 || pread(fd, hdr, 12, 0) != 12) {
        return false;
    }
    if (memcmp(hdr, "RIFF", 4) != 0 || memcmp(hdr + 8, "WAVE", 4) != 0) {
        return false;
    }
    uint64_t pos = 12;
    while (pos + 8 <= file_size) {
        uint8_t ch[8];
        if (pread(fd, ch, 8, (off_t)pos) != 8) {
            return false;
        }
        uint32_t csz = ldl_le_p(ch + 4);
        pos += 8;
        if (memcmp(ch, "data", 4) == 0) {
            uint64_t avail = (pos < file_size) ? (file_size - pos) : 0;
            *data_off_out = pos;
            *data_size_out = MIN((uint64_t)csz, avail);
            return *data_size_out >= 2352;
        }
        pos += (uint64_t)csz + (csz & 1U);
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

static void cue_close_track_fds(BDRVCueState *s)
{
    for (int i = 0; i < s->num_tracks; i++) {
        int fd = s->tracks[i].bin_fd;
        if (fd >= 0) {
            close(fd);
            /* Clear any duplicate references to the same fd */
            for (int j = i; j < s->num_tracks; j++) {
                if (s->tracks[j].bin_fd == fd) {
                    s->tracks[j].bin_fd = -1;
                }
            }
        }
    }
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
    bool multi_file = false;
    uint64_t total_multi_lba = 0;
    uint64_t pregap_total = 0;
    uint64_t ccd_leadout_lba = 0;
    uint64_t first_file_bytes = 0;
    uint32_t first_file_raw_sz_assumed = 2352;
    struct stat st;

    GLOBAL_STATE_CODE();

    s->bin_fd = -1;
    s->num_tracks = 0;
    for (int i = 0; i < 99; i++) {
        s->tracks[i].bin_fd = -1;
    }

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
        /* CloneCD .ccd: parse full [Entry N] multi-track TOC + sibling .img */
        char *base = g_path_get_basename(cue_filename);
        size_t blen = strlen(base);
        if (blen >= 4) {
            memcpy(base + blen - 4, ".img", 4);
        }
        bin_path = cue_find_file_ci(dir_path, base);
        g_free(base);

        gsize ccd_sz = 0;
        if (g_file_get_contents(cue_filename, &cue_buf, &ccd_sz, NULL) &&
            ccd_sz > 0 && ccd_sz <= 262144) {
            bool in_entry = false;
            int e_point = -1, e_ctrl = 0;
            int64_t e_plba = -1;
            char *saveptr = NULL;
            char *line = strtok_r(cue_buf, "\r\n", &saveptr);
            while (true) {
                bool is_hdr = (!line || (line[0] == '['));
                if (in_entry && is_hdr) {
                    if (e_point == 0xa2 && e_plba > 0) {
                        ccd_leadout_lba = (uint64_t)e_plba;
                    } else if (e_point >= 1 && e_point <= 99 && e_plba >= 0 && s->num_tracks < 99) {
                        int ti = s->num_tracks++;
                        s->tracks[ti].track_num = (uint8_t)e_point;
                        s->tracks[ti].is_audio = ((e_ctrl & 0x04) == 0) ? 1 : 0;
                        s->tracks[ti].start_lba = (uint32_t)e_plba;
                        s->tracks[ti].pregap_lba = 0;
                        s->tracks[ti].data_end_lba = 0;
                        s->tracks[ti].file_offset_lba = (uint32_t)e_plba;
                        s->tracks[ti].file_byte_offset = 0;
                        s->tracks[ti].own_file = false;
                        s->tracks[ti].bin_fd = -1;
                        s->tracks[ti].raw_sector_size = 2352;
                        if (e_point == 1) {
                            start_lba = (uint64_t)e_plba;
                        } else if (e_point >= 2 && s->tracks[ti].is_audio && !have_end_lba) {
                            end_lba = (uint64_t)e_plba;
                            have_end_lba = true;
                        }
                    }
                    in_entry = false;
                }
                if (!line) {
                    break;
                }
                while (*line && isspace((unsigned char)*line)) {
                    line++;
                }
                if (g_ascii_strncasecmp(line, "[Entry ", 7) == 0) {
                    in_entry = true;
                    e_point = -1;
                    e_ctrl = 0;
                    e_plba = -1;
                } else if (in_entry) {
                    unsigned int uval = 0;
                    long long sval = 0;
                    if (g_ascii_strncasecmp(line, "Point=", 6) == 0) {
                        if (sscanf(line + 6, "0x%x", &uval) == 1 ||
                            sscanf(line + 6, "%u", &uval) == 1) {
                            e_point = (int)uval;
                        }
                    } else if (g_ascii_strncasecmp(line, "Control=", 8) == 0) {
                        if (sscanf(line + 8, "0x%x", &uval) == 1 ||
                            sscanf(line + 8, "%u", &uval) == 1) {
                            e_ctrl = (int)uval;
                        }
                    } else if (g_ascii_strncasecmp(line, "PLBA=", 5) == 0) {
                        if (sscanf(line + 5, "%lld", &sval) == 1) {
                            e_plba = sval;
                        }
                    }
                }
                line = strtok_r(NULL, "\r\n", &saveptr);
            }
        }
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
        int cur_track_idx = -1;
        int cur_file_fd = -1;
        uint64_t cur_file_byte_off = 0;
        uint64_t cur_file_base_lba = 0;
        uint64_t next_file_base_lba = 0;
        uint64_t pending_postgap = 0;
        char *saveptr = NULL;
        char *line = strtok_r(cue_buf, "\r\n", &saveptr);
        while (line) {
            while (*line && isspace((unsigned char)*line)) {
                line++;
            }
            if (g_ascii_strncasecmp(line, "FILE ", 5) == 0) {
                file_count++;
                char *entry_name = NULL;
                const char *p = line + 5;
                while (*p && isspace((unsigned char)*p)) {
                    p++;
                }
                if (*p == '"') {
                    p++;
                    const char *q = strchr(p, '"');
                    if (q && q > p) {
                        entry_name = g_strndup(p, (gsize)(q - p));
                    }
                } else {
                    const char *q = p;
                    while (*q && !isspace((unsigned char)*q)) {
                        q++;
                    }
                    if (q > p) {
                        entry_name = g_strndup(p, (gsize)(q - p));
                    }
                }
                if (!first_file) {
                    first_file = entry_name;
                    cur_file_base_lba = 0;
                    cur_file_fd = -1;
                    cur_file_byte_off = 0;
                    /* Pre-compute first file sector length in case CUE has multiple FILE blocks */
                    char *first_path = first_file ? cue_find_file_ci(dir_path, first_file) : NULL;
                    if (first_path) {
                        struct stat fst;
                        if (stat(first_path, &fst) == 0 && fst.st_size > 0) {
                            first_file_bytes = (uint64_t)fst.st_size;
                            next_file_base_lba = first_file_bytes / 2352ULL;
                            first_file_raw_sz_assumed = 2352;
                        }
                        g_free(first_path);
                    }
                    if (next_file_base_lba == 0) {
                        next_file_base_lba = 4500;
                    }
                } else {
                    multi_file = true;
                    cur_file_base_lba = next_file_base_lba;
                    cur_file_fd = -1;
                    cur_file_byte_off = 0;
                    uint64_t file_secs = 4500;
                    if (entry_name) {
                        char *tpath = cue_find_file_ci(dir_path, entry_name);
                        if (tpath) {
                            struct stat tst;
                            int tfd = open(tpath, O_RDONLY);
                            if (tfd >= 0 && fstat(tfd, &tst) == 0 && tst.st_size >= 2352) {
                                size_t tlen = strlen(tpath);
                                bool is_raw_pcm = (tlen >= 4 &&
                                                   (g_ascii_strcasecmp(tpath + tlen - 4, ".bin") == 0 ||
                                                    g_ascii_strcasecmp(tpath + tlen - 4, ".raw") == 0 ||
                                                    g_ascii_strcasecmp(tpath + tlen - 4, ".img") == 0));
                                uint64_t wav_off = 0, wav_sz = 0;
                                if (is_raw_pcm) {
                                    cur_file_fd = tfd;
                                    cur_file_byte_off = 0;
                                    file_secs = (uint64_t)tst.st_size / 2352ULL;
                                } else if (cue_parse_wav_data(tfd, (uint64_t)tst.st_size, &wav_off, &wav_sz)) {
                                    cur_file_fd = tfd;
                                    cur_file_byte_off = wav_off;
                                    file_secs = wav_sz / 2352ULL;
                                } else {
                                    close(tfd);
                                }
                            } else if (tfd >= 0) {
                                close(tfd);
                            }
                            g_free(tpath);
                        }
                        g_free(entry_name);
                    }
                    next_file_base_lba = cur_file_base_lba + file_secs;
                    total_multi_lba = next_file_base_lba;
                }
            } else if (g_ascii_strncasecmp(line, "TRACK ", 6) == 0) {
                int trk = 0;
                char mode[32] = {0};
                if (sscanf(line + 6, "%d %31s", &trk, mode) >= 1) {
                    cur_track = trk;
                    cur_track_idx = -1;
                    uint32_t trk_raw_sz = 2352;
                    if (g_ascii_strcasecmp(mode, "MODE1/2048") == 0) {
                        trk_raw_sz = 2048;
                    } else if (g_ascii_strcasecmp(mode, "MODE2/2336") == 0) {
                        trk_raw_sz = 2336;
                    }
                    if (s->num_tracks < 99 && trk >= 1 && trk <= 99) {
                        cur_track_idx = s->num_tracks++;
                        s->tracks[cur_track_idx].track_num = (uint8_t)trk;
                        s->tracks[cur_track_idx].is_audio =
                            (g_ascii_strcasecmp(mode, "AUDIO") == 0) ? 1 : 0;
                        s->tracks[cur_track_idx].start_lba = (uint32_t)(cur_file_base_lba + pregap_total);
                        s->tracks[cur_track_idx].pregap_lba = (uint32_t)pending_postgap;
                        s->tracks[cur_track_idx].data_end_lba = 0;
                        s->tracks[cur_track_idx].file_offset_lba = 0;
                        s->tracks[cur_track_idx].file_byte_offset = (file_count > 1) ? cur_file_byte_off : 0;
                        s->tracks[cur_track_idx].own_file = (file_count > 1);
                        s->tracks[cur_track_idx].bin_fd = (file_count > 1) ? cur_file_fd : -1;
                        s->tracks[cur_track_idx].raw_sector_size = trk_raw_sz;
                        pending_postgap = 0;
                    }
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
                        if (first_file && raw_sz != 2352 && first_file_bytes > 0) {
                            next_file_base_lba = first_file_bytes / (uint64_t)raw_sz;
                            first_file_raw_sz_assumed = raw_sz;
                        }
                    }
                }
            } else if (g_ascii_strncasecmp(line, "PREGAP ", 7) == 0) {
                char msf[32] = {0};
                if (sscanf(line + 7, "%31s", msf) == 1) {
                    uint64_t pg = 0;
                    if (cue_parse_msf(msf, &pg)) {
                        pregap_total += pg;
                        if (cur_track_idx >= 0) {
                            s->tracks[cur_track_idx].pregap_lba += (uint32_t)pg;
                        }
                    }
                }
            } else if (g_ascii_strncasecmp(line, "POSTGAP ", 8) == 0) {
                char msf[32] = {0};
                if (sscanf(line + 8, "%31s", msf) == 1) {
                    uint64_t pg = 0;
                    if (cue_parse_msf(msf, &pg)) {
                        pregap_total += pg;
                        pending_postgap += pg;
                    }
                }
            } else if (g_ascii_strncasecmp(line, "INDEX ", 6) == 0) {
                int idx = -1;
                char msf[32] = {0};
                if (sscanf(line + 6, "%d %31s", &idx, msf) == 2) {
                    uint64_t lba = 0;
                    if (cue_parse_msf(msf, &lba)) {
                        if (cur_track_idx >= 0 && idx == 1) {
                            s->tracks[cur_track_idx].file_offset_lba = (uint32_t)lba;
                            if (cur_track == 1 && file_count <= 1) {
                                /* Keep disc LBA 0 aligned to Track 1 INDEX 01 (avoid double-offset in preadv) */
                                s->tracks[cur_track_idx].start_lba = 0;
                            } else {
                                uint64_t disc_lba = (file_count == 1 ? lba : (cur_file_base_lba + lba)) + pregap_total;
                                if (file_count == 1 && disc_lba >= start_lba) {
                                    disc_lba -= start_lba;
                                }
                                s->tracks[cur_track_idx].start_lba = (uint32_t)disc_lba;
                            }
                        }
                        if (cur_track == 1 && idx == 1 && file_count <= 1) {
                            start_lba = lba;
                        } else if (cur_track >= 2 && cur_track_idx >= 0 &&
                                   s->tracks[cur_track_idx].is_audio &&
                                   file_count == 1 && !have_end_lba &&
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

    /* Adjust multi-file secondary track LBAs if ISO9660 auto-probe changed first file raw_sz */
    if (multi_file && first_file_bytes > 0 && raw_sz != first_file_raw_sz_assumed) {
        int64_t old_secs = (int64_t)(first_file_bytes / (uint64_t)first_file_raw_sz_assumed);
        int64_t new_secs = (int64_t)(first_file_bytes / (uint64_t)raw_sz);
        int64_t delta = new_secs - old_secs;
        for (int i = 0; i < s->num_tracks; i++) {
            if (s->tracks[i].own_file) {
                s->tracks[i].start_lba = (uint32_t)((int64_t)s->tracks[i].start_lba + delta);
            }
        }
        total_multi_lba = (uint64_t)((int64_t)total_multi_lba + delta);
    }

    uint64_t total_raw_sectors = (uint64_t)st.st_size / (uint64_t)raw_sz;
    /* Handle single-file mixed-sector CUEs (e.g. Track 1 MODE1/2048 + Track 2+ AUDIO 2352) */
    if (!multi_file && s->num_tracks > 1 && raw_sz != 2352 && have_end_lba && end_lba > start_lba) {
        uint64_t t1_bytes = end_lba * (uint64_t)raw_sz;
        uint64_t audio_bytes = ((uint64_t)st.st_size > t1_bytes) ? ((uint64_t)st.st_size - t1_bytes) : 0;
        total_raw_sectors = end_lba + (audio_bytes / 2352ULL);
        for (int i = 1; i < s->num_tracks; i++) {
            if (!s->tracks[i].own_file && s->tracks[i].raw_sector_size == 2352 &&
                s->tracks[i].file_offset_lba >= end_lba) {
                s->tracks[i].file_byte_offset = t1_bytes +
                    (uint64_t)(s->tracks[i].file_offset_lba - end_lba) * 2352ULL;
                s->tracks[i].file_offset_lba = 0;
            }
        }
    }

    uint64_t data_sectors = (total_raw_sectors > start_lba) ? (total_raw_sectors - start_lba) : 0;
    if (have_end_lba && end_lba > start_lba && (end_lba - start_lba) < data_sectors) {
        data_sectors = end_lba - start_lba;
    }

    s->raw_sector_size = raw_sz;
    s->data_offset = data_off;
    s->start_lba = start_lba;
    s->data_sectors = data_sectors;
    if (ccd_leadout_lba > 0) {
        s->leadout_lba = (uint32_t)ccd_leadout_lba;
    } else {
        uint64_t base_lo = multi_file ? total_multi_lba : (total_raw_sectors > start_lba ? total_raw_sectors - start_lba : total_raw_sectors);
        s->leadout_lba = (uint32_t)(base_lo + pregap_total);
    }
    if (s->num_tracks > 0) {
        uint32_t last_start = s->tracks[s->num_tracks - 1].start_lba;
        if (s->leadout_lba <= last_start) {
            s->leadout_lba = last_start + 4500;
        }
        /* Compute exclusive file-data end LBA per track so PREGAP/POSTGAP reads silence */
        for (int i = 0; i < s->num_tracks; i++) {
            uint32_t next_start = (i + 1 < s->num_tracks) ? s->tracks[i + 1].start_lba : s->leadout_lba;
            uint32_t next_pg = (i + 1 < s->num_tracks) ? s->tracks[i + 1].pregap_lba : 0;
            if (next_start > s->tracks[i].start_lba + next_pg) {
                s->tracks[i].data_end_lba = next_start - next_pg;
            } else {
                s->tracks[i].data_end_lba = next_start;
            }
        }
    }
    bs->total_sectors = (int64_t)(data_sectors * 4ULL); /* 2048 / 512 = 4 */

    g_free(cue_buf);
    g_free(first_file);
    g_free(bin_path);
    g_free(dir_path);
    return 0;

fail:
    cue_close_track_fds(s);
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
    cue_close_track_fds(s);
    if (s->bin_fd >= 0) {
        close(s->bin_fd);
        s->bin_fd = -1;
    }
}

static BDRVCueState *cue_get_state(BlockDriverState *bs)
{
    if (!bs || !bs->drv || !bs->drv->format_name ||
        strcmp(bs->drv->format_name, "cue") != 0) {
        return NULL;
    }
    return bs->opaque;
}

static void cue_lba_to_msf(uint8_t *buf, uint32_t lba)
{
    lba += 150; /* 2-second Red Book pregap */
    buf[0] = 0;
    buf[1] = (uint8_t)((lba / 75) / 60);
    buf[2] = (uint8_t)((lba / 75) % 60);
    buf[3] = (uint8_t)(lba % 75);
}

int bdrv_cue_read_toc(BlockDriverState *bs, uint8_t *buf, int msf, int start_track)
{
    BDRVCueState *s = cue_get_state(bs);
    if (!s || s->num_tracks <= 0) {
        return -1;
    }
    if (start_track > s->tracks[s->num_tracks - 1].track_num && start_track != 0xaa) {
        return -1;
    }

    uint8_t *q = buf + 2;
    *q++ = s->tracks[0].track_num;
    *q++ = s->tracks[s->num_tracks - 1].track_num;

    for (int i = 0; i < s->num_tracks; i++) {
        if (start_track != 0xaa && s->tracks[i].track_num < start_track) {
            continue;
        }
        if (start_track == 0xaa) {
            break;
        }
        *q++ = 0;
        *q++ = s->tracks[i].is_audio ? 0x10 : 0x14; /* ADR=1, CTRL=audio/data */
        *q++ = s->tracks[i].track_num;
        *q++ = 0;
        if (msf) {
            cue_lba_to_msf(q, s->tracks[i].start_lba);
            q += 4;
        } else {
            stl_be_p(q, s->tracks[i].start_lba);
            q += 4;
        }
    }

    /* Lead-out track 0xAA */
    *q++ = 0;
    *q++ = s->tracks[s->num_tracks - 1].is_audio ? 0x10 : 0x14;
    *q++ = 0xaa;
    *q++ = 0;
    if (msf) {
        cue_lba_to_msf(q, s->leadout_lba);
        q += 4;
    } else {
        stl_be_p(q, s->leadout_lba);
        q += 4;
    }

    int len = (int)(q - buf);
    stw_be_p(buf, len - 2);
    return len;
}

int bdrv_cue_read_toc_raw(BlockDriverState *bs, uint8_t *buf, int msf, int session_num)
{
    BDRVCueState *s = cue_get_state(bs);
    if (!s || s->num_tracks <= 0 || session_num > 1) {
        return -1;
    }

    uint8_t *q = buf + 2;
    *q++ = 1; /* first session */
    *q++ = 1; /* last session */

    /* A0: First track number */
    *q++ = 1;
    *q++ = s->tracks[0].is_audio ? 0x10 : 0x14;
    *q++ = 0;
    *q++ = 0xa0;
    *q++ = 0; *q++ = 0; *q++ = 0; *q++ = 0;
    *q++ = s->tracks[0].track_num;
    *q++ = 0x00; /* CD-DA / CD-ROM */
    *q++ = 0x00;

    /* A1: Last track number */
    *q++ = 1;
    *q++ = s->tracks[s->num_tracks - 1].is_audio ? 0x10 : 0x14;
    *q++ = 0;
    *q++ = 0xa1;
    *q++ = 0; *q++ = 0; *q++ = 0; *q++ = 0;
    *q++ = s->tracks[s->num_tracks - 1].track_num;
    *q++ = 0; *q++ = 0;

    /* A2: Lead-out */
    uint8_t lo[4];
    cue_lba_to_msf(lo, s->leadout_lba);
    *q++ = 1;
    *q++ = s->tracks[s->num_tracks - 1].is_audio ? 0x10 : 0x14;
    *q++ = 0;
    *q++ = 0xa2;
    *q++ = 0; *q++ = 0; *q++ = 0; *q++ = 0;
    *q++ = lo[1]; *q++ = lo[2]; *q++ = lo[3];

    /* Track descriptors 1..N */
    for (int i = 0; i < s->num_tracks; i++) {
        uint8_t tm[4];
        cue_lba_to_msf(tm, s->tracks[i].start_lba);
        *q++ = 1;
        *q++ = s->tracks[i].is_audio ? 0x10 : 0x14;
        *q++ = 0;
        *q++ = s->tracks[i].track_num;
        *q++ = 0; *q++ = 0; *q++ = 0; *q++ = 0;
        *q++ = tm[1]; *q++ = tm[2]; *q++ = tm[3];
    }

    int len = (int)(q - buf);
    stw_be_p(buf, len - 2);
    return len;
}

int bdrv_cue_get_last_track(BlockDriverState *bs)
{
    BDRVCueState *s = cue_get_state(bs);
    if (!s || s->num_tracks <= 0) {
        return 1;
    }
    return s->tracks[s->num_tracks - 1].track_num;
}

uint32_t bdrv_cue_get_leadout_lba(BlockDriverState *bs)
{
    BDRVCueState *s = cue_get_state(bs);
    if (!s) {
        return 0;
    }
    return s->leadout_lba;
}

ssize_t bdrv_cue_read_raw_sector(BlockDriverState *bs, uint32_t lba,
                                 uint8_t *buf_2352)
{
    BDRVCueState *s = cue_get_state(bs);
    if (!s || lba >= s->leadout_lba) {
        return -1;
    }

    int found = -1;
    for (int i = 0; i < s->num_tracks; i++) {
        if (s->tracks[i].start_lba <= lba) {
            found = i;
        } else {
            break;
        }
    }
    if (found < 0) {
        memset(buf_2352, 0, 2352);
        return 2352;
    }

    const CueTocTrack *tr = &s->tracks[found];
    if (tr->data_end_lba > 0 && lba >= tr->data_end_lba) {
        memset(buf_2352, 0, 2352);
        return 2352;
    }
    int fd = tr->own_file ? tr->bin_fd : ((tr->bin_fd >= 0) ? tr->bin_fd : s->bin_fd);
    if (fd < 0 || tr->raw_sector_size != 2352) {
        if (tr->own_file) {
            memset(buf_2352, 0, 2352);
            return 2352;
        }
        return -1;
    }

    uint64_t rel_sec = (uint64_t)(lba - tr->start_lba);
    uint64_t file_sec = (uint64_t)tr->file_offset_lba + rel_sec;
    off_t off = (off_t)(tr->file_byte_offset + file_sec * 2352ULL);
    ssize_t r = pread(fd, buf_2352, 2352, off);
    if (r < 0) {
        return -errno;
    }
    if (r < 2352) {
        memset(buf_2352 + r, 0, (size_t)(2352 - r));
    }
    return 2352;
}

bool bdrv_cue_find_track(BlockDriverState *bs, uint32_t lba,
                         uint8_t *track_out, uint8_t *is_audio_out,
                         uint32_t *track_start_lba_out)
{
    BDRVCueState *s = cue_get_state(bs);
    if (!s || s->num_tracks <= 0) {
        return false;
    }
    int found = 0;
    for (int i = 0; i < s->num_tracks; i++) {
        if (s->tracks[i].start_lba <= lba) {
            found = i;
        } else {
            break;
        }
    }
    if (track_out) {
        *track_out = s->tracks[found].track_num;
    }
    if (is_audio_out) {
        *is_audio_out = s->tracks[found].is_audio;
    }
    if (track_start_lba_out) {
        *track_start_lba_out = s->tracks[found].start_lba;
    }
    return true;
}

bool bdrv_cue_get_track_bounds(BlockDriverState *bs, uint8_t track_num,
                               uint32_t *start_lba_out, uint32_t *end_lba_out)
{
    BDRVCueState *s = cue_get_state(bs);
    if (!s || s->num_tracks <= 0) {
        return false;
    }
    for (int i = 0; i < s->num_tracks; i++) {
        if (s->tracks[i].track_num == track_num) {
            if (start_lba_out) {
                *start_lba_out = s->tracks[i].start_lba;
            }
            if (end_lba_out) {
                *end_lba_out = (i + 1 < s->num_tracks)
                    ? s->tracks[i + 1].start_lba
                    : s->leadout_lba;
            }
            return true;
        }
    }
    return false;
}

ssize_t bdrv_cue_read_audio_sector(BlockDriverState *bs, uint32_t lba,
                                   uint8_t *buf_2352)
{
    memset(buf_2352, 0, 2352);
    BDRVCueState *s = cue_get_state(bs);
    if (!s || s->num_tracks <= 0 || lba >= s->leadout_lba) {
        return 0;
    }

    int found = -1;
    for (int i = 0; i < s->num_tracks; i++) {
        if (s->tracks[i].start_lba <= lba) {
            found = i;
        } else {
            break;
        }
    }
    if (found < 0 || !s->tracks[found].is_audio) {
        return 0;
    }

    const CueTocTrack *tr = &s->tracks[found];
    if (tr->data_end_lba > 0 && lba >= tr->data_end_lba) {
        return 0; /* Silence during PREGAP/POSTGAP */
    }
    int fd = tr->own_file ? tr->bin_fd : ((tr->bin_fd >= 0) ? tr->bin_fd : s->bin_fd);
    if (fd < 0) {
        return 0;
    }

    uint64_t rel_sec = (uint64_t)(lba - tr->start_lba);
    uint64_t file_sec = (uint64_t)tr->file_offset_lba + rel_sec;
    off_t off = (off_t)(tr->file_byte_offset + file_sec * 2352ULL);
    ssize_t r = pread(fd, buf_2352, 2352, off);
    if (r < 0) {
        memset(buf_2352, 0, 2352);
        return 0;
    }
    if (r < 2352) {
        memset(buf_2352 + r, 0, (size_t)(2352 - r));
    }
    return r;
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
