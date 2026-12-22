/*
 * MiSTer AO486 / z486 ATAPI Red Book CD-Audio (CD-DA) hardware emulation.
 *
 * Implements SFF-8020i / MMC ATAPI CD-Audio commands with real 44.1 kHz 16-bit
 * stereo PCM playback streamed directly from CUE/BIN Red Book audio tracks
 * through QEMU's audio backend (CoreAudio in interactive mode, silent rate-paced
 * sink under -audiodev none), matching MiSTer FPGA's cdda.v + HPS ATAPI engine:
 *   - 0x42 READ SUB-CHANNEL (SubQ header + accurate track & abs/rel MSF)
 *   - 0x45 PLAY AUDIO (10)
 *   - 0x47 PLAY AUDIO MSF
 *   - 0x48 PLAY AUDIO TRACK/INDEX
 *   - 0x4B PAUSE / RESUME
 *   - 0x4E STOP PLAY / SCAN
 *   - 0xA5 PLAY AUDIO (12)
 *   - 0x5A MODE SENSE (10) Page 0x0E (CD-ROM Audio Control)
 *   - 0x55 MODE SELECT (10) Page 0x0E (live L/R channel routing & volume)
 */
#include "qemu/osdep.h"
#include "qemu/audio.h"
#include "qemu/bswap.h"
#include "qemu/timer.h"
#include "qapi/error.h"
#include "scsi/constants.h"
#include "system/block-backend.h"
#include "hw/ide/ide-bus.h"
#include "ide-internal.h"

extern uint32_t bdrv_cue_get_leadout_lba(BlockDriverState *bs);
extern bool bdrv_cue_find_track(BlockDriverState *bs, uint32_t lba,
                                uint8_t *track_out, uint8_t *is_audio_out,
                                uint32_t *track_start_lba_out);
extern bool bdrv_cue_get_track_bounds(BlockDriverState *bs, uint8_t track_num,
                                      uint32_t *start_lba_out, uint32_t *end_lba_out);
extern ssize_t bdrv_cue_read_audio_sector(BlockDriverState *bs, uint32_t lba,
                                          uint8_t *buf_2352);

void mister_cdda_stop(IDEState *s);
void mister_cdda_seek(IDEState *s, uint32_t lba);
void mister_cdda_set_sb_vol(uint32_t gain_l, uint32_t gain_r);
int mister_cdda_read_sub_channel(IDEState *s, uint8_t *buf);
void mister_cdda_play_audio(IDEState *s, uint8_t *buf);
int mister_cdda_mode_sense_audio(IDEState *s, uint8_t *buf, int action);
void mister_cdda_mode_select(IDEState *s, uint8_t *buf);
void mister_cdda_mode_select_done(IDEState *s);

#define CDDA_SECTOR_BYTES 2352

typedef struct MisterCddaState {
    IDEState *ide;
    AudioBackend *audio_be;
    SWVoiceOut *voice;

    int status;             /* 0x11=playing, 0x12=paused, 0x13=completed, 0x15=no status */
    uint32_t start_lba;
    uint32_t cur_lba;
    uint32_t end_lba;
    uint32_t paused_lba;
    int64_t start_ns;       /* Fallback clock if no audio voice */
    uint32_t play_origin_lba;

    uint32_t sec_pos;       /* Byte offset [0..2352) in sec_buf */
    uint32_t cached_lba;    /* Sector loaded into raw_sec_buf, or UINT32_MAX */
    bool remix_dirty;       /* Re-apply volume/routing to raw_sec_buf without resetting sec_pos */
    uint8_t raw_sec_buf[CDDA_SECTOR_BYTES];
    uint8_t sec_buf[CDDA_SECTOR_BYTES];

    /* ATAPI Mode Page 0x0E (CD-ROM Audio Control) routing & volume */
    uint8_t port_sel[4];
    uint8_t port_vol[4];
    /* SB16 CT1745 Mixer CD gain (0..65536 fixed-point, exact logarithmic LUT) */
    uint32_t sb_gain_l;
    uint32_t sb_gain_r;
    int mode_select_len;
} MisterCddaState;

static MisterCddaState cdda = {
    .status = 0x15,
    .cached_lba = UINT32_MAX,
    .port_sel = { 0x01, 0x02, 0x00, 0x00 },
    .port_vol = { 0xff, 0xff, 0x00, 0x00 },
    .sb_gain_l = 65536U,
    .sb_gain_r = 65536U,
};

void mister_cdda_set_sb_vol(uint32_t gain_l, uint32_t gain_r)
{
    if (gain_l > 65536U) {
        gain_l = 65536U;
    }
    if (gain_r > 65536U) {
        gain_r = 65536U;
    }
    if (cdda.sb_gain_l != gain_l || cdda.sb_gain_r != gain_r) {
        cdda.sb_gain_l = gain_l;
        cdda.sb_gain_r = gain_r;
        /* Re-mix in place on next callback WITHOUT resetting sec_pos! */
        cdda.remix_dirty = true;
    }
}

static uint32_t cdda_msf_to_lba(uint8_t m, uint8_t s, uint8_t f)
{
    uint32_t total = (uint32_t)m * 60U * 75U + (uint32_t)s * 75U + (uint32_t)f;
    return total >= 150U ? total - 150U : 0U;
}

static void cdda_lba_to_abs_msf(uint32_t lba, uint8_t *m, uint8_t *s, uint8_t *f)
{
    uint32_t t = lba + 150U;
    *m = (uint8_t)(t / (60U * 75U));
    *s = (uint8_t)((t / 75U) % 60U);
    *f = (uint8_t)(t % 75U);
}

static void cdda_lba_to_rel_msf(uint32_t rel_lba, uint8_t *m, uint8_t *s, uint8_t *f)
{
    *m = (uint8_t)(rel_lba / (60U * 75U));
    *s = (uint8_t)((rel_lba / 75U) % 60U);
    *f = (uint8_t)(rel_lba % 75U);
}

static inline int16_t clamp_s16(int32_t v)
{
    if (v > 32767) {
        return 32767;
    }
    if (v < -32768) {
        return -32768;
    }
    return (int16_t)v;
}

static void mister_cdda_mix_sector(const uint8_t *raw_2352, uint8_t *out_2352)
{
    uint8_t sel_l = cdda.port_sel[0] & 0x03;
    uint8_t sel_r = cdda.port_sel[1] & 0x03;
    /* 16-bit fixed-point gain (0..65536), combining ATAPI Mode Page 0x0E & SB16 CT1745 LUT */
    uint32_t eff_l = (uint32_t)(((uint64_t)cdda.port_vol[0] * cdda.sb_gain_l) / 255ULL);
    uint32_t eff_r = (uint32_t)(((uint64_t)cdda.port_vol[1] * cdda.sb_gain_r) / 255ULL);

    /* Fast path: default stereo pass-through at full volume */
    if (sel_l == 0x01 && sel_r == 0x02 && eff_l >= 65536U && eff_r >= 65536U) {
        memcpy(out_2352, raw_2352, CDDA_SECTOR_BYTES);
        return;
    }

    const int16_t *in_s = (const int16_t *)raw_2352;
    int16_t *out_s = (int16_t *)out_2352;
    const int pairs = CDDA_SECTOR_BYTES / 4;
    for (int i = 0; i < pairs; i++) {
        int32_t in_l = (int16_t)le16_to_cpu((uint16_t)in_s[i * 2]);
        int32_t in_r = (int16_t)le16_to_cpu((uint16_t)in_s[i * 2 + 1]);

        int32_t out_l = 0;
        if (sel_l & 0x01) {
            out_l += in_l;
        }
        if (sel_l & 0x02) {
            out_l += in_r;
        }
        out_l = (int32_t)(((int64_t)out_l * (int64_t)eff_l) >> 16);

        int32_t out_r = 0;
        if (sel_r & 0x01) {
            out_r += in_l;
        }
        if (sel_r & 0x02) {
            out_r += in_r;
        }
        out_r = (int32_t)(((int64_t)out_r * (int64_t)eff_r) >> 16);

        out_s[i * 2]     = (int16_t)cpu_to_le16((uint16_t)clamp_s16(out_l));
        out_s[i * 2 + 1] = (int16_t)cpu_to_le16((uint16_t)clamp_s16(out_r));
    }
}

static void mister_cdda_audio_cb(void *opaque, int avail)
{
    MisterCddaState *st = opaque;

    while (st->status == 0x11 && avail >= 4) {
        if (st->cur_lba >= st->end_lba) {
            st->status = 0x13; /* Audio play operation completed */
            if (st->audio_be && st->voice) {
                audio_be_set_active_out(st->audio_be, st->voice, false);
            }
            return;
        }

        if (st->cached_lba != st->cur_lba) {
            if (!st->ide || !st->ide->blk || !blk_is_inserted(st->ide->blk)) {
                st->status = 0x15;
                if (st->audio_be && st->voice) {
                    audio_be_set_active_out(st->audio_be, st->voice, false);
                }
                return;
            }
            bdrv_cue_read_audio_sector(blk_bs(st->ide->blk), st->cur_lba, st->raw_sec_buf);
            mister_cdda_mix_sector(st->raw_sec_buf, st->sec_buf);
            st->cached_lba = st->cur_lba;
            st->remix_dirty = false;
            st->sec_pos = 0;
        } else if (st->remix_dirty) {
            /* Live volume / routing change: re-mix in place without resetting sec_pos! */
            mister_cdda_mix_sector(st->raw_sec_buf, st->sec_buf);
            st->remix_dirty = false;
        }

        int rem = CDDA_SECTOR_BYTES - (int)st->sec_pos;
        int chunk = MIN(avail & ~3, rem);
        if (chunk <= 0) {
            break;
        }

        size_t written = audio_be_write(st->audio_be, st->voice,
                                        st->sec_buf + st->sec_pos, (size_t)chunk);
        if (written == 0) {
            break;
        }

        st->sec_pos += (uint32_t)written;
        if (st->sec_pos >= CDDA_SECTOR_BYTES) {
            st->sec_pos = 0;
            st->cur_lba++;
        }
        avail -= (int)written;
    }

    if (st->status != 0x11 && st->audio_be && st->voice) {
        audio_be_set_active_out(st->audio_be, st->voice, false);
    }
}

static int mister_cdda_find_be_cb(Object *child, void *opaque)
{
    AudioBackend **out = opaque;
    if (*out) {
        return 0;
    }
    AudioBackend *be = (AudioBackend *)object_dynamic_cast(child, TYPE_AUDIO_BACKEND);
    if (be) {
        *out = be;
    }
    return 0;
}

static void mister_cdda_ensure_voice(void)
{
    if (cdda.voice) {
        return;
    }

    Error *err = NULL;
    cdda.audio_be = audio_be_by_name("snd0", &err);
    if (!cdda.audio_be) {
        if (err) {
            error_free(err);
            err = NULL;
        }
        Object *root = object_resolve_path("/audiodevs", NULL);
        if (root) {
            object_child_foreach(root, mister_cdda_find_be_cb, &cdda.audio_be);
        }
    }
    if (!cdda.audio_be) {
        cdda.audio_be = audio_get_default_audio_be(&err);
        if (err) {
            error_free(err);
            err = NULL;
        }
    }

    if (cdda.audio_be) {
        struct audsettings as = {
            .freq = 44100,
            .nchannels = 2,
            .fmt = AUDIO_FORMAT_S16,
            .big_endian = false,
        };
        cdda.voice = audio_be_open_out(cdda.audio_be, NULL, "atapi-cdda",
                                       &cdda, mister_cdda_audio_cb, &as);
    }
}

static void mister_cdda_set_voice_active(bool on)
{
    if (cdda.audio_be && cdda.voice) {
        audio_be_set_active_out(cdda.audio_be, cdda.voice, on);
    }
}

static uint32_t cdda_current_lba(void)
{
    if (cdda.status == 0x11) {
        if (cdda.voice) {
            if (cdda.cur_lba >= cdda.end_lba && cdda.end_lba > cdda.start_lba) {
                cdda.status = 0x13;
                mister_cdda_set_voice_active(false);
                return cdda.end_lba;
            }
            return cdda.cur_lba;
        }
        /* Fallback timer pacing if no QEMU audio backend is active */
        int64_t elapsed_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - cdda.start_ns;
        if (elapsed_ns < 0) {
            elapsed_ns = 0;
        }
        uint64_t frames = (uint64_t)elapsed_ns * 75ULL / NANOSECONDS_PER_SECOND;
        uint32_t cur = cdda.play_origin_lba + (uint32_t)frames;
        if (cdda.end_lba > cdda.play_origin_lba && cur >= cdda.end_lba) {
            cdda.status = 0x13;
            cdda.cur_lba = cdda.end_lba;
            return cdda.end_lba;
        }
        cdda.cur_lba = cur;
        return cur;
    }
    if (cdda.status == 0x12) {
        return cdda.paused_lba;
    }
    return cdda.cur_lba;
}

void mister_cdda_stop(IDEState *s)
{
    if (s && cdda.ide && cdda.ide != s) {
        return;
    }
    cdda.status = 0x15;
    cdda.sec_pos = 0;
    cdda.cached_lba = UINT32_MAX;
    cdda.remix_dirty = false;
    mister_cdda_set_voice_active(false);
}

void mister_cdda_seek(IDEState *s, uint32_t lba)
{
    mister_cdda_stop(s);
    cdda.ide = s;
    cdda.cur_lba = lba;
    cdda.start_lba = lba;
    cdda.paused_lba = lba;
}

static bool mister_cdda_start_range(IDEState *s, uint32_t start_lba, uint32_t end_lba)
{
    if (s && s->blk && blk_is_inserted(s->blk)) {
        BlockDriverState *bs = blk_bs(s->blk);
        uint32_t leadout = bdrv_cue_get_leadout_lba(bs);
        if (leadout > 0) {
            if (start_lba >= leadout) {
                ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_LOGICAL_BLOCK_OOR);
                return false;
            }
            if (end_lba > leadout) {
                end_lba = leadout;
            }
            uint8_t is_audio = 1;
            if (bdrv_cue_find_track(bs, start_lba, NULL, &is_audio, NULL) && !is_audio) {
                /* SFF-8020i: Playing a DATA track returns ILLEGAL MODE FOR THIS TRACK (0x64) */
                ide_atapi_cmd_error(s, ILLEGAL_REQUEST, 0x64);
                return false;
            }
        }
    }

    cdda.ide = s;
    cdda.start_lba = start_lba;
    cdda.play_origin_lba = start_lba;
    cdda.cur_lba = start_lba;
    cdda.end_lba = end_lba;
    cdda.sec_pos = 0;
    cdda.cached_lba = UINT32_MAX;
    cdda.remix_dirty = false;
    cdda.start_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);

    if (end_lba > start_lba) {
        mister_cdda_ensure_voice();
        cdda.status = 0x11;
        mister_cdda_set_voice_active(true);
    } else {
        cdda.status = 0x13;
        mister_cdda_set_voice_active(false);
    }
    return true;
}

int mister_cdda_read_sub_channel(IDEState *s, uint8_t *buf)
{
    int msf = (buf[1] >> 1) & 1;
    int subq = (buf[2] >> 6) & 1;
    uint8_t fmt = buf[3];
    uint32_t cur_lba = cdda_current_lba();

    uint8_t reply[48];
    memset(reply, 0, sizeof(reply));
    reply[1] = (uint8_t)cdda.status;
    /* SFF-8020i Table 78: 0x13 (Completed) is reported once, then clears to 0x15 */
    if (cdda.status == 0x13) {
        cdda.status = 0x15;
    }

    if (!subq) {
        memcpy(buf, reply, 4);
        return 4;
    }

    if (fmt == 0x00 || fmt == 0x01) {
        uint8_t trk_num = 1;
        uint8_t is_audio = (reply[1] == 0x11 || reply[1] == 0x12) ? 1 : 0;
        uint32_t trk_start = cdda.start_lba;

        if (s->blk && blk_is_inserted(s->blk)) {
            bdrv_cue_find_track(blk_bs(s->blk), cur_lba,
                                &trk_num, &is_audio, &trk_start);
        } else if (is_audio) {
            trk_num = 2;
        }

        uint32_t rel_lba = cur_lba >= trk_start ? cur_lba - trk_start : 0;
        int total_len = (fmt == 0x00) ? 48 : 16;

        reply[3] = (uint8_t)(total_len - 4);
        reply[4] = (fmt == 0x00) ? 0x00 : 0x01;
        reply[5] = is_audio ? 0x10 : 0x14; /* ADR=1, CTRL=audio(0)/data(4) */
        reply[6] = trk_num;
        reply[7] = 0x01; /* Index 1 */
        if (msf) {
            cdda_lba_to_abs_msf(cur_lba, &reply[9], &reply[10], &reply[11]);
            cdda_lba_to_rel_msf(rel_lba, &reply[13], &reply[14], &reply[15]);
        } else {
            stl_be_p(reply + 8, cur_lba);
            stl_be_p(reply + 12, rel_lba);
        }
        memcpy(buf, reply, total_len);
        return total_len;
    } else if (fmt == 0x02 || fmt == 0x03) {
        /* Media Catalog Number (UPC, fmt=0x02) or Track ISRC (fmt=0x03): 24 bytes, MCVAL/TCVAL=0 */
        reply[3] = 20;
        reply[4] = fmt;
        reply[6] = (fmt == 0x03) ? buf[6] : 0;
        reply[8] = 0x00; /* MCVAL/TCVAL = 0 (not valid) */
        memcpy(buf, reply, 24);
        return 24;
    }

    return -1;
}

void mister_cdda_play_audio(IDEState *s, uint8_t *buf)
{
    switch (buf[0]) {
    case 0x45: { /* PLAY AUDIO (10) - LBA */
        uint32_t start = ldl_be_p(buf + 2);
        uint32_t len = lduw_be_p(buf + 7);
        if (len == 0) {
            ide_atapi_cmd_ok(s);
            return;
        }
        if (!mister_cdda_start_range(s, start, start + len)) {
            return;
        }
        break;
    }
    case 0xa5: { /* PLAY AUDIO (12) - LBA */
        uint32_t start = ldl_be_p(buf + 2);
        uint32_t len = ldl_be_p(buf + 6);
        if (len == 0) {
            ide_atapi_cmd_ok(s);
            return;
        }
        if (!mister_cdda_start_range(s, start, start + len)) {
            return;
        }
        break;
    }
    case 0x47: { /* PLAY AUDIO MSF */
        uint32_t start;
        if (buf[3] == 0xff && buf[4] == 0xff && buf[5] == 0xff) {
            /* SFF-8020i §10.7.10: 0xFF:0xFF:0xFF starts from current head position */
            start = cdda_current_lba();
        } else {
            start = cdda_msf_to_lba(buf[3], buf[4], buf[5]);
        }
        uint32_t end = cdda_msf_to_lba(buf[6], buf[7], buf[8]);
        if (start == end) {
            ide_atapi_cmd_ok(s);
            return;
        }
        if (start > end) {
            ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_INV_FIELD_IN_CMD_PACKET);
            return;
        }
        if (!mister_cdda_start_range(s, start, end)) {
            return;
        }
        break;
    }
    case 0x48: { /* PLAY AUDIO TRACK/INDEX */
        uint8_t start_trk = buf[4];
        uint8_t end_trk = buf[7];
        uint32_t start = 0, end = 0;
        if (!s->blk || !blk_is_inserted(s->blk) ||
            !bdrv_cue_get_track_bounds(blk_bs(s->blk), start_trk, &start, NULL) ||
            !bdrv_cue_get_track_bounds(blk_bs(s->blk), end_trk, NULL, &end) ||
            start > end) {
            ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_INV_FIELD_IN_CMD_PACKET);
            return;
        }
        if (!mister_cdda_start_range(s, start, end)) {
            return;
        }
        break;
    }
    case 0x4b: { /* PAUSE / RESUME */
        if (buf[8] & 1) {
            if (cdda.status == 0x12) {
                cdda.ide = s;
                cdda.cur_lba = cdda.paused_lba;
                cdda.play_origin_lba = cdda.paused_lba;
                cdda.sec_pos = 0;
                cdda.cached_lba = UINT32_MAX;
                cdda.start_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
                mister_cdda_ensure_voice();
                cdda.status = 0x11;
                mister_cdda_set_voice_active(true);
            }
        } else {
            if (cdda.status == 0x11) {
                cdda.paused_lba = cdda_current_lba();
                cdda.status = 0x12;
                mister_cdda_set_voice_active(false);
            }
        }
        break;
    }
    case 0x4e: { /* STOP PLAY / SCAN */
        mister_cdda_stop(s);
        break;
    }
    default:
        ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_ILLEGAL_OPCODE);
        return;
    }

    ide_atapi_cmd_ok(s);
}

int mister_cdda_mode_sense_audio(IDEState *s, uint8_t *buf, int action)
{
    memset(buf, 0, 24);
    stw_be_p(&buf[0], 24 - 2);
    /* SFF-8020i Table 100 Medium Type: 0x71 open, 0x70 empty, 0x01 data, 0x03 mixed */
    if (s && s->tray_open) {
        buf[2] = 0x71;
    } else if (!s || !s->blk || !blk_is_inserted(s->blk)) {
        buf[2] = 0x70;
    } else {
        buf[2] = (bdrv_cue_get_leadout_lba(blk_bs(s->blk)) > 0) ? 0x03 : 0x01;
    }
    buf[8] = MODE_PAGE_AUDIO_CTL;
    buf[9] = 14;   /* Page length = 14 bytes (bytes 10..23) */
    if (action == 1) {
        /* Changeable values mask */
        buf[10] = 0x00;
        for (int i = 0; i < 4; i++) {
            buf[16 + i * 2] = 0x0f;
            buf[17 + i * 2] = 0xff;
        }
    } else if (action == 2) {
        /* Default values */
        buf[10] = 0x04;
        buf[14] = 0x00;
        buf[15] = 0x4b;
        buf[16] = 0x01; buf[17] = 0xff;
        buf[18] = 0x02; buf[19] = 0xff;
    } else {
        /* Current values */
        buf[10] = 0x04; /* IMMED=1, SOTC=0 */
        buf[14] = 0x00;
        buf[15] = 0x4b; /* 75 blocks/sec */
        for (int i = 0; i < 4; i++) {
            buf[16 + i * 2] = cdda.port_sel[i];
            buf[17 + i * 2] = cdda.port_vol[i];
        }
    }
    return 24;
}

void mister_cdda_mode_select_done(IDEState *s)
{
    int len = cdda.mode_select_len;
    const uint8_t *p = s->io_buffer;

    /* ATAPI Mode Parameter List (10): 8-byte header + block descriptors + mode pages */
    if (len >= 10) {
        int bd_len = lduw_be_p(p + 6);
        int off = 8 + bd_len;
        while (off + 2 <= len) {
            uint8_t page_code = p[off] & 0x3f;
            uint8_t page_len = p[off + 1];
            if (off + 2 + page_len > len) {
                break;
            }
            if (page_code == MODE_PAGE_AUDIO_CTL && page_len >= 14) {
                for (int i = 0; i < 4; i++) {
                    cdda.port_sel[i] = p[off + 8 + i * 2] & 0x0f;
                    cdda.port_vol[i] = p[off + 9 + i * 2];
                }
                /* Re-mix in place on next audio callback without resetting sec_pos */
                cdda.remix_dirty = true;
            }
            off += 2 + page_len;
        }
    }

    ide_atapi_cmd_ok(s);
}

void mister_cdda_mode_select(IDEState *s, uint8_t *buf)
{
    int param_len = lduw_be_p(buf + 7);
    if (param_len == 0) {
        ide_atapi_cmd_ok(s);
        return;
    }
    if (param_len > s->io_buffer_total_len) {
        ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_INV_FIELD_IN_CMD_PACKET);
        return;
    }
    if (s->lcyl == 0 && s->hcyl == 0 && !(s->feature & 1)) {
        ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_INV_FIELD_IN_CMD_PACKET);
        return;
    }

    cdda.mode_select_len = param_len;
    /* Host-to-device PIO transfer: CoD=0, IO=0 */
    s->nsector = s->nsector & ~7;
    s->lcyl = param_len & 0xff;
    s->hcyl = (param_len >> 8) & 0xff;
    s->status = READY_STAT | SEEK_STAT;
    ide_transfer_start(s, s->io_buffer, param_len, mister_cdda_mode_select_done);
    ide_bus_set_irq(s->bus);
}
