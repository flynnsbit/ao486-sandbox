/*
 * QEMU Soundblaster 16 emulation
 *
 * Copyright (c) 2003-2005 Vassili Karpov (malc)
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in
 * all copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
 * THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
 * THE SOFTWARE.
 */

#include "qemu/osdep.h"
#include "hw/audio/model.h"
#include "qemu/audio.h"
#include "hw/core/irq.h"
#include "hw/isa/isa.h"
#include "hw/core/qdev-properties.h"
#include "migration/vmstate.h"
#include "qemu/timer.h"
extern void mister_cdda_set_sb_vol(uint32_t gain_l, uint32_t gain_r);
extern void mister_opl3_set_sb_vol(uint32_t gain_l, uint32_t gain_r);
extern void mister_pcspk_set_sb_vol(uint32_t gain);
extern int64_t mister_isa_pace_io(void);
void mister_sb16_set_mpu_irq(bool level);
#include "qemu/error-report.h"
#include "qemu/host-utils.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "qapi/error.h"
#include "qom/object.h"

#define DEBUG 0
/* #define DEBUG_SB16_MOST */

#define ldebug(fmt, ...) do { \
        if (DEBUG) { \
            error_report("sb16: " fmt, ##__VA_ARGS__); \
        } \
    } while (0)

static const char e3[] = "COPYRIGHT (C) CREATIVE TECHNOLOGY LTD, 1992.";

#define TYPE_SB16 "sb16"
OBJECT_DECLARE_SIMPLE_TYPE(SB16State, SB16)

struct SB16State {
    ISADevice parent_obj;

    AudioBackend *audio_be;
    qemu_irq pic;
    uint32_t irq;
    uint32_t dma;
    uint32_t hdma;
    uint32_t port;
    uint32_t ver;
    IsaDma *isa_dma;
    IsaDma *isa_hdma;

    int in_index;
    int out_data_len;
    int fmt_stereo;
    int fmt_signed;
    int fmt_bits;
    AudioFormat fmt;
    int dma_auto;
    int block_size;
    int fifo;
    int freq;
    int time_const;
    int speaker;
    int needed_bytes;
    int cmd;
    int use_hdma;
    int highspeed;
    int can_write;

    int v2x6;

    uint8_t csp_param;
    uint8_t csp_value;
    uint8_t csp_mode;
    uint8_t csp_regs[256];
    uint8_t csp_index;
    uint8_t csp_reg83[4];
    int csp_reg83r;
    int csp_reg83w;

    uint8_t in2_data[10];
    uint8_t out_data[50];
    uint8_t test_reg;
    uint8_t last_read_byte;
    int nzero;
    int e2_value;
    int e2_count;
    int e2_pending;
    int adc_remaining;
    uint8_t irq_delay_mask;
    int64_t irq_delay_exp_ns;

    int left_till_irq;

    int dma_running;
    int bytes_per_second;
    int align;
    int audio_free;
    SWVoiceOut *voice;

    QEMUTimer *aux_ts;
    QEMUTimer *irq_delay_ts;
    /* mixer state */
    int mixer_nreg;
    uint8_t mixer_regs[256];
    int sbp;
    uint32_t voice_gain_l;
    uint32_t voice_gain_r;
    PortioList portio_list;
};

#define SAMPLE_RATE_MIN 5000
#define SAMPLE_RATE_MAX 45000

static void SB_audio_callback (void *opaque, int free);
static inline int restrict_sampling_rate(int freq);

static SB16State *g_mister_sb16;

static void sb16_update_irq_line(SB16State *s)
{
    if (!s || !s->pic) {
        return;
    }
    if (s->mixer_regs[0x82] & 0x07) {
        qemu_irq_raise(s->pic);
    } else {
        qemu_irq_lower(s->pic);
    }
}

void mister_sb16_set_mpu_irq(bool level)
{
    if (!g_mister_sb16) {
        return;
    }
    if (level) {
        g_mister_sb16->mixer_regs[0x82] |= 0x04;
    } else {
        g_mister_sb16->mixer_regs[0x82] &= ~0x04;
    }
    sb16_update_irq_line(g_mister_sb16);
}

/* Exact 2 dB / 4 dB gain tables from z486_MiSTer/src/soc/sound/sound.v:496-543 */
static uint32_t sb16_vol5_to_gain(uint8_t vol5, int sbp)
{
    static const uint16_t sbp_lut[8] = {
        0x0148, 0x0A31, 0x1456, 0x2893, 0x4827, 0x725A, 0xB53C, 0xFFFF
    };
    static const uint16_t sb16_lut[32] = {
        0x0034, 0x0042, 0x0053, 0x0068, 0x0083, 0x00A5, 0x00CF, 0x0105,
        0x0148, 0x019E, 0x0209, 0x028F, 0x0339, 0x040F, 0x051C, 0x066E,
        0x0818, 0x0A31, 0x0CD5, 0x1027, 0x1456, 0x199A, 0x203A, 0x2893,
        0x3314, 0x404E, 0x50F4, 0x65EA, 0x804E, 0xA186, 0xCB59, 0xFFFF
    };
    vol5 &= 0x1F;
    if (vol5 == 31) {
        return 65536U;
    }
    return sbp ? (uint32_t)sbp_lut[(vol5 >> 1) & 7] : (uint32_t)sb16_lut[vol5];
}

static void sb16_sync_mixer_gains(SB16State *s)
{
    uint32_t ml = sb16_vol5_to_gain(s->mixer_regs[0x30] >> 3, s->sbp);
    uint32_t mr = sb16_vol5_to_gain(s->mixer_regs[0x31] >> 3, s->sbp);
    uint32_t vl = sb16_vol5_to_gain(s->mixer_regs[0x32] >> 3, s->sbp);
    uint32_t vr = sb16_vol5_to_gain(s->mixer_regs[0x33] >> 3, s->sbp);
    uint32_t fl = sb16_vol5_to_gain(s->mixer_regs[0x34] >> 3, s->sbp);
    uint32_t fr = sb16_vol5_to_gain(s->mixer_regs[0x35] >> 3, s->sbp);
    uint8_t cd_en = s->mixer_regs[0x3c];
    uint32_t cl = (cd_en & 0x04) ? sb16_vol5_to_gain(s->mixer_regs[0x36] >> 3, s->sbp) : 0U;
    uint32_t cr = (cd_en & 0x02) ? sb16_vol5_to_gain(s->mixer_regs[0x37] >> 3, s->sbp) : 0U;

    s->voice_gain_l = (uint32_t)(((uint64_t)vl * ml) >> 16);
    s->voice_gain_r = (uint32_t)(((uint64_t)vr * mr) >> 16);
    mister_opl3_set_sb_vol((uint32_t)(((uint64_t)fl * ml) >> 16),
                           (uint32_t)(((uint64_t)fr * mr) >> 16));
    uint32_t cdl = (uint32_t)(((uint64_t)cl * ml) >> 16);
    uint32_t cdr = (uint32_t)(((uint64_t)cr * mr) >> 16);
    mister_cdda_set_sb_vol(cdl, cdr);
    /* PC Speaker 2-bit vol (0x3B bits 7:6): 0=-18dB, 1=-12dB, 2=-6dB, 3=0dB (matches z486 sound.v) */
    static const uint32_t spk_lut[4] = { 8251U, 16462U, 32846U, 65536U };
    uint32_t spk = spk_lut[(s->mixer_regs[0x3b] >> 6) & 3];
    uint32_t spk_eff = (uint32_t)(((uint64_t)spk * ((ml + mr) >> 1)) >> 16);
    mister_pcspk_set_sb_vol(spk_eff);
}

static int magic_of_irq (int irq)
{
    switch (irq) {
    case 5:
        return 2;
    case 7:
        return 4;
    case 9:
        return 1;
    case 10:
        return 8;
    default:
        qemu_log_mask(LOG_GUEST_ERROR, "bad irq %d\n", irq);
        return 2;
    }
}

static int irq_of_magic (int magic)
{
    switch (magic) {
    case 1:
        return 9;
    case 2:
        return 5;
    case 4:
        return 7;
    case 8:
        return 10;
    default:
        qemu_log_mask(LOG_GUEST_ERROR, "bad irq magic %d\n", magic);
        return -1;
    }
}

#if 0
static void log_dsp (SB16State *dsp)
{
    ldebug("%s:%s:%d:%s:dmasize=%d:freq=%d:const=%d:speaker=%d",
            dsp->fmt_stereo ? "Stereo" : "Mono",
            dsp->fmt_signed ? "Signed" : "Unsigned",
            dsp->fmt_bits,
            dsp->dma_auto ? "Auto" : "Single",
            dsp->block_size,
            dsp->freq,
            dsp->time_const,
            dsp->speaker);
}
#endif

static void speaker (SB16State *s, int on)
{
    s->speaker = on;
    /* audio_be_enable (s->voice, on); */
}

static void control (SB16State *s, int hold)
{
    int dma = s->use_hdma ? s->hdma : s->dma;
    IsaDma *isa_dma = s->use_hdma ? s->isa_hdma : s->isa_dma;
    IsaDmaClass *k = ISADMA_GET_CLASS(isa_dma);
    s->dma_running = hold;

    ldebug("hold %d high %d dma %d", hold, s->use_hdma, dma);

    if (hold) {
        audio_be_set_active_out(s->audio_be, s->voice, 1);
        k->hold_DREQ(isa_dma, dma);
    }
    else {
        k->release_DREQ(isa_dma, dma);
        audio_be_set_active_out(s->audio_be, s->voice, 0);
    }
}

static void sb16_irq_delay_cb (void *opaque)
{
    SB16State *s = opaque;
    if (s->irq_delay_mask) {
        s->mixer_regs[0x82] |= s->irq_delay_mask;
        s->irq_delay_mask = 0;
        s->irq_delay_exp_ns = 0;
        sb16_update_irq_line(s);
    }
}

static inline void sb16_check_irq_delay(SB16State *s)
{
    if (s->irq_delay_mask && s->irq_delay_exp_ns > 0 &&
        qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) >= s->irq_delay_exp_ns) {
        if (s->irq_delay_ts) {
            timer_del(s->irq_delay_ts);
        }
        sb16_irq_delay_cb(s);
    }
}

static void aux_timer (void *opaque)
{
    SB16State *s = opaque;
    s->can_write = 1;
    if (s->dma_running && s->dma_auto == 0 && s->left_till_irq > 0 && s->left_till_irq <= 64) {
        int dma = s->use_hdma ? s->hdma : s->dma;
        IsaDma *isa_dma = s->use_hdma ? s->isa_hdma : s->isa_dma;
        IsaDmaClass *k = ISADMA_GET_CLASS(isa_dma);
        /* Advance real 8237 DMA controller so DMA count/TC updates authentically */
        s->audio_free = s->left_till_irq;
        k->schedule(isa_dma);
        if (s->dma_running) {
            s->left_till_irq = s->block_size;
            s->mixer_regs[0x82] |= (s->fmt_bits == 16) ? 2 : 1;
            sb16_update_irq_line(s);
            control (s, 0);
            k->release_DREQ(isa_dma, dma);
        }
        return;
    }
    s->mixer_regs[0x82] |= 1;
    sb16_update_irq_line(s);
}

#define DMA8_AUTO 1
#define DMA8_HIGH 2

static void continue_dma8 (SB16State *s)
{
    if (s->freq <= 0 && s->time_const != -1) {
        int tmp = 256 - s->time_const;
        s->freq = restrict_sampling_rate(((1000000 + (tmp / 2)) / tmp) >> s->fmt_stereo);
    }
    if (s->freq > 0) {
        struct audsettings as;

        s->audio_free = 0;

        as.freq = s->freq;
        as.nchannels = 1 << s->fmt_stereo;
        as.fmt = s->fmt;
        as.big_endian = false;

        s->voice = audio_be_open_out(
            s->audio_be,
            s->voice,
            "sb16",
            s,
            SB_audio_callback,
            &as
            );
    }

    control (s, 1);
}

static inline int restrict_sampling_rate(int freq)
{
    if (freq < SAMPLE_RATE_MIN) {
        qemu_log_mask(LOG_GUEST_ERROR,
                      "sampling range too low: %d, increasing to %u\n",
                      freq, SAMPLE_RATE_MIN);
        return SAMPLE_RATE_MIN;
    } else if (freq > SAMPLE_RATE_MAX) {
        qemu_log_mask(LOG_GUEST_ERROR,
                      "sampling range too high: %d, decreasing to %u\n",
                      freq, SAMPLE_RATE_MAX);
        return SAMPLE_RATE_MAX;
    } else {
        return freq;
    }
}

static void dma_cmd8 (SB16State *s, int mask, int dma_len)
{
    s->fmt = AUDIO_FORMAT_U8;
    s->use_hdma = 0;
    s->fmt_bits = 8;
    s->fmt_signed = 0;
    s->fmt_stereo = (s->mixer_regs[0x0e] & 2) != 0;
    if (-1 == s->time_const) {
        if (s->freq <= 0)
            s->freq = 11025;
        s->freq = restrict_sampling_rate(s->freq);
    }
    else {
        int tmp = (256 - s->time_const);
        s->freq = ((1000000 + (tmp / 2)) / tmp) >> s->fmt_stereo;
        s->freq = restrict_sampling_rate(s->freq);
    }

    if (dma_len != -1) {
        s->block_size = dma_len << s->fmt_stereo;
    }
    else {
        /* This is apparently the only way to make both Act1/PL
           and SecondReality/FC work

           Act1 sets block size via command 0x48 and it's an odd number
           SR does the same with even number
           Both use stereo, and Creatives own documentation states that
           0x48 sets block size in bytes less one.. go figure */
        s->block_size &= ~s->fmt_stereo;
    }

    s->left_till_irq = s->block_size;
    s->bytes_per_second = (s->freq << s->fmt_stereo);
    /* s->highspeed = (mask & DMA8_HIGH) != 0; */
    s->dma_auto = (mask & DMA8_AUTO) != 0;
    s->align = (1 << s->fmt_stereo) - 1;

    if (s->block_size & s->align) {
        qemu_log_mask(LOG_GUEST_ERROR, "warning: misaligned block size %d,"
                      " alignment %d\n", s->block_size, s->align + 1);
    }

    ldebug("freq %d, stereo %d, sign %d, bits %d, "
            "dma %d, auto %d, fifo %d, high %d",
            s->freq, s->fmt_stereo, s->fmt_signed, s->fmt_bits,
            s->block_size, s->dma_auto, s->fifo, s->highspeed);

    continue_dma8 (s);
    if (!s->dma_auto && s->block_size > 0 && s->block_size <= 64 && s->aux_ts) {
        int64_t delay_ns = (s->block_size <= 4) ? 1000 : 10000;
        timer_mod(s->aux_ts, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + delay_ns);
    }
}

static void dma_cmd (SB16State *s, uint8_t cmd, uint8_t d0, int dma_len)
{
    /* On real SB16 (CT1741), 16-bit commands (0xB0..0xBF) fall back to the
     * 8-bit DMA channel when mixer reg 0x81 has no 16-bit DMA bits (5..7) set. */
    s->use_hdma = (cmd < 0xc0) && ((s->mixer_regs[0x81] & 0xe0) != 0);
    s->fifo = (cmd >> 1) & 1;
    s->dma_auto = (cmd >> 2) & 1;
    s->fmt_signed = (d0 >> 4) & 1;
    s->fmt_stereo = (d0 >> 5) & 1;

    switch (cmd >> 4) {
    case 11:
        s->fmt_bits = 16;
        break;

    case 12:
        s->fmt_bits = 8;
        break;
    }

    if (-1 != s->time_const) {
        int tmp = 256 - s->time_const;
        s->freq = restrict_sampling_rate(((1000000 + (tmp / 2)) / tmp) >> s->fmt_stereo);
    }

    /* Real CT1741 & z486 sound_dsp.v: Length+1 is ALWAYS total samples (both single & auto) */
    s->block_size = dma_len + 1;
    s->block_size <<= (s->fmt_bits == 16);

    ldebug("freq %d, stereo %d, sign %d, bits %d, "
            "dma %d, auto %d, fifo %d, high %d",
            s->freq, s->fmt_stereo, s->fmt_signed, s->fmt_bits,
            s->block_size, s->dma_auto, s->fifo, s->highspeed);

    if (16 == s->fmt_bits) {
        if (s->fmt_signed) {
            s->fmt = AUDIO_FORMAT_S16;
        }
        else {
            s->fmt = AUDIO_FORMAT_U16;
        }
    }
    else {
        if (s->fmt_signed) {
            s->fmt = AUDIO_FORMAT_S8;
        }
        else {
            s->fmt = AUDIO_FORMAT_U8;
        }
    }

    s->left_till_irq = s->block_size;

    s->bytes_per_second = (s->freq << s->fmt_stereo) << (s->fmt_bits == 16);
    s->highspeed = 0;
    s->align = (1 << (s->fmt_stereo + (s->fmt_bits == 16))) - 1;
    if (s->block_size & s->align) {
        qemu_log_mask(LOG_GUEST_ERROR, "warning: misaligned block size %d,"
                      " alignment %d\n", s->block_size, s->align + 1);
    }

    if (s->freq) {
        struct audsettings as;

        s->audio_free = 0;

        as.freq = s->freq;
        as.nchannels = 1 << s->fmt_stereo;
        as.fmt = s->fmt;
        as.big_endian = false;

        s->voice = audio_be_open_out(
            s->audio_be,
            s->voice,
            "sb16",
            s,
            SB_audio_callback,
            &as
            );
    }

    control (s, 1);
    if (!s->dma_auto && s->block_size > 0 && s->block_size <= 64 && s->aux_ts) {
        int64_t delay_ns = (s->block_size <= 4) ? 1000 : 10000;
        timer_mod(s->aux_ts, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + delay_ns);
    }
}

static inline void dsp_out_data (SB16State *s, uint8_t val)
{
    ldebug("outdata 0x%x", val);
    if ((size_t) s->out_data_len < sizeof (s->out_data)) {
        s->out_data[s->out_data_len++] = val;
    }
}

static inline uint8_t dsp_get_data (SB16State *s)
{
    if (s->in_index) {
        return s->in2_data[--s->in_index];
    }
    else {
        warn_report("sb16: buffer underflow");
        return 0;
    }
}

static void command (SB16State *s, uint8_t cmd)
{
    ldebug("command 0x%x", cmd);

    if (cmd > 0xaf && cmd < 0xd0) {
        if (cmd & 8) {
            qemu_log_mask(LOG_UNIMP, "ADC not yet supported (command 0x%x)\n",
                          cmd);
        }

        switch (cmd >> 4) {
        case 11:
        case 12:
            break;
        default:
            qemu_log_mask(LOG_GUEST_ERROR, "0x%x wrong bits\n", cmd);
        }
        s->needed_bytes = 3;
    }
    else {
        s->needed_bytes = 0;

        switch (cmd) {
        case 0x03:
            dsp_out_data (s, 0x10); /* s->csp_param); */
            goto warn;

        case 0x04:
            s->needed_bytes = 1;
            goto warn;

        case 0x05:
            s->needed_bytes = 2;
            goto warn;

        case 0x08:              /* ASP/CSP Get Version (1 param -> 0xFF no ASP, matches sound_dsp.v) */
            s->needed_bytes = 1;
            break;

        case 0x0e:
            s->needed_bytes = 2;
            goto warn;

        case 0x09:
            dsp_out_data (s, 0xf8);
            goto warn;

        case 0x0f:
            s->needed_bytes = 1;
            goto warn;

        case 0x10:
            s->needed_bytes = 1;
            goto warn;

        case 0x14:
            s->needed_bytes = 2;
            s->block_size = 0;
            break;

        case 0x1c:              /* Auto-Initialize DMA DAC, 8-bit */
            dma_cmd8 (s, DMA8_AUTO, -1);
            break;

        case 0x20:              /* Direct ADC, Juice/PL */
            dsp_out_data (s, 0xff);
            goto warn;

        case 0x24:              /* Single-cycle 8-bit DMA ADC (matches z486 sound_dsp.v) */
            s->needed_bytes = 2;
            break;

        case 0x35:
            qemu_log_mask(LOG_UNIMP, "0x35 - MIDI command not implemented\n");
            break;

        case 0x40:
            s->freq = -1;
            s->time_const = -1;
            s->needed_bytes = 1;
            break;

        case 0x41:
            s->freq = -1;
            s->time_const = -1;
            s->needed_bytes = 2;
            break;

        case 0x42:
            s->freq = -1;
            s->time_const = -1;
            s->needed_bytes = 2;
            goto warn;

        case 0x45:              /* Continue Auto-Initialize DMA 8-bit */
        case 0x47:              /* Continue Auto-Initialize DMA 16-bit */
            s->dma_auto = 1;
            break;

        case 0x48:
            s->needed_bytes = 2;
            break;

        case 0x74:
            s->needed_bytes = 2; /* DMA DAC, 4-bit ADPCM */
            qemu_log_mask(LOG_UNIMP, "0x75 - DMA DAC, 4-bit ADPCM not"
                          " implemented\n");
            break;

        case 0x75:              /* DMA DAC, 4-bit ADPCM Reference */
            s->needed_bytes = 2;
            qemu_log_mask(LOG_UNIMP, "0x74 - DMA DAC, 4-bit ADPCM Reference not"
                          " implemented\n");
            break;

        case 0x76:              /* DMA DAC, 2.6-bit ADPCM */
            s->needed_bytes = 2;
            qemu_log_mask(LOG_UNIMP, "0x74 - DMA DAC, 2.6-bit ADPCM not"
                          " implemented\n");
            break;

        case 0x77:              /* DMA DAC, 2.6-bit ADPCM Reference */
            s->needed_bytes = 2;
            qemu_log_mask(LOG_UNIMP, "0x74 - DMA DAC, 2.6-bit ADPCM Reference"
                          " not implemented\n");
            break;

        case 0x7d:
            qemu_log_mask(LOG_UNIMP, "0x7d - Autio-Initialize DMA DAC, 4-bit"
                          " ADPCM Reference\n");
            qemu_log_mask(LOG_UNIMP, "not implemented\n");
            break;

        case 0x7f:
            qemu_log_mask(LOG_UNIMP, "0x7d - Autio-Initialize DMA DAC, 2.6-bit"
                          " ADPCM Reference\n");
            qemu_log_mask(LOG_UNIMP, "not implemented\n");
            break;

        case 0x80:
            s->needed_bytes = 2;
            break;

        case 0x90:
        case 0x91:
            dma_cmd8 (s, ((cmd & 1) == 0) | DMA8_HIGH, -1);
            break;

        case 0xd0:              /* halt DMA operation. 8bit */
            control (s, 0);
            break;

        case 0xd1:              /* speaker on */
            speaker (s, 1);
            break;

        case 0xd3:              /* speaker off */
            speaker (s, 0);
            break;

        case 0xd4:              /* continue DMA operation. 8bit */
            /* KQ6 (or maybe Sierras audblst.drv in general) resets
               the frequency between halt/continue */
            continue_dma8 (s);
            break;

        case 0xd5:              /* halt DMA operation. 16bit */
            control (s, 0);
            break;

        case 0xd6:              /* continue DMA operation. 16bit */
            control (s, 1);
            break;

        case 0xd8:              /* get speaker status (matches z486 sound_dsp.v:276,369) */
            s->out_data_len = 0;
            dsp_out_data (s, s->speaker ? 0xff : 0x00);
            break;

        case 0xd9:              /* exit auto-init DMA after this block. 16bit */
            s->dma_auto = 0;
            break;

        case 0xda:              /* exit auto-init DMA after this block. 8bit */
            s->dma_auto = 0;
            break;

        case 0xe0:              /* DSP identification */
            s->needed_bytes = 1;
            break;

        case 0xe1:
            s->out_data_len = 0;
            if (s->sbp) {
                dsp_out_data (s, 0x02);
                dsp_out_data (s, 0x03);
            } else {
                dsp_out_data (s, s->ver & 0xff);
                dsp_out_data (s, s->ver >> 8);
            }
            break;

        case 0xe2:
            s->needed_bytes = 1;
            goto warn;

        case 0xe3:
            {
                int i;
                s->out_data_len = 0;
                for (i = sizeof (e3) - 1; i >= 0; --i)
                    dsp_out_data (s, e3[i]);
            }
            break;

        case 0xe4:              /* write test reg */
            s->needed_bytes = 1;
            break;

        case 0xe7:
            qemu_log_mask(LOG_UNIMP, "Attempt to probe for ESS (0xe7)?\n");
            break;

        case 0xe8:              /* read test reg */
            s->out_data_len = 0;
            dsp_out_data (s, s->test_reg);
            break;

        case 0xf2:
        case 0xf3:
            /* Real CT1741 & z486 sound_dsp.v (trg_irq8 delay): no reply byte on 0x22A,
             * and delay IRQ assertion ~50 us so games that unmask PIC / clear their IRQ
             * flag right after sending 0xF2 (e.g. Sound Images 2: Llamatron, Speedball 2)
             * always observe the IRQ cleanly. */
            s->irq_delay_mask |= (cmd == 0xf2) ? 1 : 2;
            if (s->irq_delay_ts) {
                s->irq_delay_exp_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 50000;
                timer_mod(s->irq_delay_ts, s->irq_delay_exp_ns);
            } else {
                s->mixer_regs[0x82] |= s->irq_delay_mask;
                s->irq_delay_mask = 0;
                sb16_update_irq_line(s);
            }
            break;

        case 0xf9:
            s->needed_bytes = 1;
            goto warn;

        case 0xfa:
            dsp_out_data (s, 0);
            goto warn;

        case 0xfc:              /* FIXME */
            dsp_out_data (s, 0);
            goto warn;

        default:
            qemu_log_mask(LOG_UNIMP, "Unrecognized command 0x%x\n", cmd);
            break;
        }
    }

    if (!s->needed_bytes) {
        ldebug("!needed_bytes");
    }

 exit:
    if (!s->needed_bytes) {
        s->cmd = -1;
    }
    else {
        s->cmd = cmd;
    }
    return;

 warn:
    qemu_log_mask(LOG_UNIMP, "warning: command 0x%x,%d is not truly understood"
                  " yet\n", cmd, s->needed_bytes);
    goto exit;

}

static uint16_t dsp_get_lohi (SB16State *s)
{
    uint8_t hi = dsp_get_data (s);
    uint8_t lo = dsp_get_data (s);
    return (hi << 8) | lo;
}

static uint16_t dsp_get_hilo (SB16State *s)
{
    uint8_t lo = dsp_get_data (s);
    uint8_t hi = dsp_get_data (s);
    return (hi << 8) | lo;
}

static void complete (SB16State *s)
{
    int d0, d1, d2;
    ldebug("complete command 0x%x, in_index %d, needed_bytes %d",
            s->cmd, s->in_index, s->needed_bytes);

    if (s->cmd > 0xaf && s->cmd < 0xd0) {
        d2 = dsp_get_data (s);
        d1 = dsp_get_data (s);
        d0 = dsp_get_data (s);

        if (s->cmd & 8) {
            /* Dummy-silence DMA ADC recording (prevents SB16SND.DRV waveIn probes from hanging) */
            s->mixer_regs[0x82] |= (s->cmd < 0xc0) ? 2 : 1;
            sb16_update_irq_line(s);
        }
        else {
            ldebug("cmd = 0x%x d0 = %d, d1 = %d, d2 = %d",
                    s->cmd, d0, d1, d2);
            dma_cmd (s, s->cmd, d0, d1 + (d2 << 8));
        }
    }
    else {
        switch (s->cmd) {
        case 0x08:
            (void)dsp_get_data(s);
            s->out_data_len = 0;
            dsp_out_data(s, 0xff);
            break;
        case 0x04:
            s->csp_mode = dsp_get_data (s);
            s->csp_reg83r = 0;
            s->csp_reg83w = 0;
            ldebug("CSP command 0x04: mode=0x%x", s->csp_mode);
            break;

        case 0x05:
            s->csp_param = dsp_get_data (s);
            s->csp_value = dsp_get_data (s);
            ldebug("CSP command 0x05: param=0x%x value=0x%x",
                    s->csp_param,
                    s->csp_value);
            break;

        case 0x0e:
            d0 = dsp_get_data (s);
            d1 = dsp_get_data (s);
            ldebug("write CSP register %d <- 0x%x", d1, d0);
            if (d1 == 0x83) {
                ldebug("0x83[%d] <- 0x%x", s->csp_reg83r, d0);
                s->csp_reg83[s->csp_reg83r % 4] = d0;
                s->csp_reg83r += 1;
            }
            else {
                s->csp_regs[d1] = d0;
            }
            break;

        case 0x0f:
            d0 = dsp_get_data (s);
            ldebug("read CSP register 0x%x -> 0x%x, mode=0x%x",
                    d0, s->csp_regs[d0], s->csp_mode);
            if (d0 == 0x83) {
                ldebug("0x83[%d] -> 0x%x",
                        s->csp_reg83w,
                        s->csp_reg83[s->csp_reg83w % 4]);
                dsp_out_data (s, s->csp_reg83[s->csp_reg83w % 4]);
                s->csp_reg83w += 1;
            }
            else {
                dsp_out_data (s, s->csp_regs[d0]);
            }
            break;

        case 0x10:
            d0 = dsp_get_data (s);
            warn_report("sb16: cmd 0x10 d0=0x%x", d0);
            break;

        case 0x14:
            dma_cmd8 (s, 0, dsp_get_lohi (s) + 1);
            break;

        case 0x24:
            {
                IsaDmaClass *k = ISADMA_GET_CLASS(s->isa_dma);
                s->adc_remaining = dsp_get_lohi (s) + 1;
                k->hold_DREQ(s->isa_dma, s->dma);
                k->schedule(s->isa_dma);
            }
            break;

        case 0x40:
            s->time_const = dsp_get_data (s);
            ldebug("set time const %d", s->time_const);
            break;

        case 0x41:
        case 0x42:
            /*
             * 0x41 is documented as setting the output sample rate,
             * and 0x42 the input sample rate, but in fact SB16 hardware
             * seems to have only a single sample rate under the hood,
             * and FT2 sets output freq with this (go figure).  Compare:
             * http://homepages.cae.wisc.edu/~brodskye/sb16doc/sb16doc.html#SamplingRate
             */
            s->freq = restrict_sampling_rate(dsp_get_hilo(s));
            ldebug("set freq %d", s->freq);
            break;

        case 0x48:
            s->block_size = dsp_get_lohi (s) + 1;
            ldebug("set dma block len %d", s->block_size);
            break;

        case 0x74:
        case 0x75:
        case 0x76:
        case 0x77:
            /* ADPCM stuff, ignore */
            break;

        case 0x80:
            {
                int freq, samples;
                int64_t ticks;

                if (s->time_const != -1) {
                    int tmp = 256 - s->time_const;
                    freq = (1000000 + (tmp / 2)) / tmp;
                } else {
                    freq = s->freq > 0 ? s->freq : 11025;
                }
                if (freq < 4000) {
                    freq = 4000;
                }
                samples = dsp_get_lohi (s) + 1;
                ticks = muldiv64(samples, NANOSECONDS_PER_SECOND, freq);
                if (ticks < NANOSECONDS_PER_SECOND / 1024) {
                    s->mixer_regs[0x82] |= 1;
                    sb16_update_irq_line(s);
                }
                else {
                    if (s->aux_ts) {
                        timer_mod (
                            s->aux_ts,
                            qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + ticks
                            );
                    }
                }
                ldebug("mix silence %d %" PRId64, samples, ticks);
            }
            break;

        case 0xe0:
            d0 = dsp_get_data (s);
            s->out_data_len = 0;
            ldebug("E0 data = 0x%x", d0);
            dsp_out_data (s, ~d0);
            break;

        case 0xe2:
            {
                static const int e2_incr_table[4][9] = {
                    {  0x01, -0x02, -0x04,  0x08, -0x10,  0x20,  0x40, -0x80, -106 },
                    { -0x01,  0x02, -0x04,  0x08,  0x10, -0x20,  0x40, -0x80,  165 },
                    { -0x01,  0x02,  0x04, -0x08,  0x10, -0x20, -0x40,  0x80, -151 },
                    {  0x01, -0x02,  0x04, -0x08, -0x10,  0x20, -0x40,  0x80,   90 },
                };
                IsaDmaClass *k = ISADMA_GET_CLASS(s->isa_dma);
                d0 = dsp_get_data (s);
                for (int i = 0; i < 8; i++) {
                    if ((d0 >> i) & 1) {
                        s->e2_value += e2_incr_table[s->e2_count % 4][i];
                    }
                }
                s->e2_value += e2_incr_table[s->e2_count % 4][8];
                s->e2_count++;
                s->e2_pending = 1;
                k->hold_DREQ(s->isa_dma, s->dma);
                k->schedule(s->isa_dma);
            }
            break;

        case 0xe4:
            s->test_reg = dsp_get_data (s);
            break;

        case 0xf9:
            d0 = dsp_get_data (s);
            ldebug("command 0xf9 with 0x%x", d0);
            switch (d0) {
            case 0x0e:
                dsp_out_data (s, 0xff);
                break;

            case 0x0f:
                dsp_out_data (s, 0x07);
                break;

            case 0x37:
                dsp_out_data (s, 0x38);
                break;

            default:
                dsp_out_data (s, 0x00);
                break;
            }
            break;

        default:
            qemu_log_mask(LOG_UNIMP, "complete: unrecognized command 0x%x\n",
                          s->cmd);
            return;
        }
    }

    ldebug("");
    s->cmd = -1;
}

static void legacy_reset (SB16State *s)
{
    struct audsettings as;

    s->freq = 11025;
    s->fmt_signed = 0;
    s->fmt_bits = 8;
    s->fmt_stereo = 0;

    as.freq = s->freq;
    as.nchannels = 1;
    as.fmt = AUDIO_FORMAT_U8;
    as.big_endian = false;

    s->voice = audio_be_open_out(
        s->audio_be,
        s->voice,
        "sb16",
        s,
        SB_audio_callback,
        &as
        );

    /* Not sure about that... */
    /* audio_be_set_active_out (s->voice, 1); */
}

static void reset (SB16State *s)
{
    qemu_irq_lower (s->pic);
    if (s->dma_auto) {
        qemu_irq_raise (s->pic);
        qemu_irq_lower (s->pic);
    }

    s->mixer_regs[0x82] = (s->mixer_regs[0x82] & ~0x07) | 0x20;
    sb16_update_irq_line(s);
    s->dma_auto = 0;
    s->in_index = 0;
    s->out_data_len = 0;
    s->left_till_irq = 0;
    s->needed_bytes = 0;
    s->block_size = -1;
    s->nzero = 0;
    s->highspeed = 0;
    s->v2x6 = 0;
    s->cmd = -1;
    s->e2_value = 0xaa;
    s->e2_count = 0;
    s->e2_pending = 0;
    s->adc_remaining = 0;
    s->irq_delay_mask = 0;
    s->irq_delay_exp_ns = 0;
    if (s->irq_delay_ts) {
        timer_del(s->irq_delay_ts);
    }

    dsp_out_data (s, 0xaa);
    speaker (s, 0);
    control (s, 0);
    legacy_reset (s);
}

static void dsp_write(void *opaque, uint32_t nport, uint32_t val)
{
    SB16State *s = opaque;
    int iport;

    (void)mister_isa_pace_io();
    sb16_check_irq_delay(s);
    iport = nport - s->port;

    ldebug("write 0x%x <- 0x%x", nport, val);
    switch (iport) {
    case 0x06:
        switch (val) {
        case 0x00:
            if (s->v2x6 == 1) {
                reset (s);
            }
            s->v2x6 = 0;
            break;

        case 0x01:
        case 0x03:              /* FreeBSD kludge */
            s->v2x6 = 1;
            break;

        case 0xc6:
            s->v2x6 = 0;        /* Prince of Persia, csp.sys, diagnose.exe */
            break;

        case 0xb8:              /* Panic */
            reset (s);
            break;

        case 0x39:
            dsp_out_data (s, 0x38);
            reset (s);
            s->v2x6 = 0x39;
            break;

        default:
            s->v2x6 = val;
            break;
        }
        break;

    case 0x0c:                  /* write data or command | write status */
/*         if (s->highspeed) */
/*             break; */

        if (s->needed_bytes == 0) {
            command (s, val);
#if 0
            if (0 == s->needed_bytes) {
                log_dsp (s);
            }
#endif
        }
        else {
            if (s->in_index == sizeof (s->in2_data)) {
                warn_report("sb16: in data overrun");
            }
            else {
                s->in2_data[s->in_index++] = val;
                if (s->in_index == s->needed_bytes) {
                    s->needed_bytes = 0;
                    complete (s);
#if 0
                    log_dsp (s);
#endif
                }
            }
        }
        break;

    default:
        ldebug("(nport=0x%x, val=0x%x)", nport, val);
        break;
    }
}

static uint32_t dsp_read(void *opaque, uint32_t nport)
{
    SB16State *s = opaque;
    int iport, retval, ack = 0;

    (void)mister_isa_pace_io();
    sb16_check_irq_delay(s);
    iport = nport - s->port;

    switch (iport) {
    case 0x06:                  /* reset */
        retval = 0xff;
        break;

    case 0x0a:                  /* read data */
        if (s->out_data_len) {
            retval = s->out_data[--s->out_data_len];
            s->last_read_byte = retval;
        }
        else {
            if (s->cmd != -1) {
                warn_report("sb16: empty output buffer for command 0x%x",
                       s->cmd);
            }
            retval = s->last_read_byte;
            /* goto error; */
        }
        break;

    case 0x0c:                  /* 0 can write */
        retval = s->can_write ? 0 : 0x80;
        break;

    case 0x0d:                  /* timer interrupt clear */
        /* warn_report("sb16: timer interrupt clear"); */
        retval = 0;
        break;

    case 0x0e:                  /* data available status | irq 8 ack */
        retval = (!s->out_data_len || s->highspeed) ? 0 : 0x80;
        if (s->mixer_regs[0x82] & 1) {
            ack = 1;
            s->mixer_regs[0x82] &= ~1;
            s->irq_delay_mask &= ~1;
            sb16_update_irq_line(s);
        }
        break;

    case 0x0f:                  /* irq 16 ack */
        retval = 0xff;
        if (s->mixer_regs[0x82] & 2) {
            ack = 1;
            s->mixer_regs[0x82] &= ~2;
            s->irq_delay_mask &= ~2;
            sb16_update_irq_line(s);
        }
        break;

    default:
        goto error;
    }

    if (!ack) {
        ldebug("read 0x%x -> 0x%x", nport, retval);
    }

    return retval;

 error:
    warn_report("sb16: dsp_read 0x%x error", nport);
    return 0xff;
}

static void reset_mixer (SB16State *s)
{
    int i;

    memset (s->mixer_regs, 0xff, 0x7f);
    memset (s->mixer_regs + 0x83, 0xff, sizeof (s->mixer_regs) - 0x83);

    s->mixer_regs[0x02] = 4;    /* master volume 3bits */
    s->mixer_regs[0x06] = 4;    /* MIDI volume 3bits */
    s->mixer_regs[0x08] = 0;    /* CD volume 3bits */
    s->mixer_regs[0x0a] = 0;    /* voice volume 2bits */

    /* d5=input filt, d3=lowpass filt, d1,d2=input source */
    s->mixer_regs[0x0c] = 0;

    /* d5=output filt, d1=stereo switch */
    s->mixer_regs[0x0e] = 0;

    /* voice volume L d5,d7, R d1,d3 */
    s->mixer_regs[0x04] = (4 << 5) | (4 << 1);
    /* master ... */
    s->mixer_regs[0x22] = (4 << 5) | (4 << 1);
    /* MIDI ... */
    s->mixer_regs[0x26] = (4 << 5) | (4 << 1);

    for (i = 0x30; i < 0x48; i++) {
        s->mixer_regs[i] = 0x00;
    }
    /* Real CT1745 power-on defaults (matches z486_MiSTer sound.v:339-345) */
    s->mixer_regs[0x04] = 0xee;
    s->mixer_regs[0x0a] = 0x00;
    s->mixer_regs[0x22] = 0xee;
    s->mixer_regs[0x26] = 0xee;
    s->mixer_regs[0x28] = 0xee;
    s->mixer_regs[0x2e] = 0xee;
    s->mixer_regs[0x30] = s->mixer_regs[0x31] = 0xe8;
    s->mixer_regs[0x32] = s->mixer_regs[0x33] = 0xe8;
    s->mixer_regs[0x34] = s->mixer_regs[0x35] = 0xe8;
    s->mixer_regs[0x36] = s->mixer_regs[0x37] = 0xe8;
    s->mixer_regs[0x38] = s->mixer_regs[0x39] = 0xe8;
    s->mixer_regs[0x3a] = 0x00;
    s->mixer_regs[0x3b] = 0xc0;
    s->mixer_regs[0x3c] = 0x1f; /* CT1745 default: Mic/CD/Line outputs enabled */
    s->mixer_regs[0x3d] = 0x15;
    s->mixer_regs[0x3e] = 0x0b;
    s->mixer_regs[0x44] = s->mixer_regs[0x45] = 0x80;
    s->mixer_regs[0x46] = s->mixer_regs[0x47] = 0x80;
    sb16_sync_mixer_gains(s);
}

static void mixer_write_indexb(void *opaque, uint32_t nport, uint32_t val)
{
    SB16State *s = opaque;
    (void) nport;
    (void)mister_isa_pace_io();
    s->mixer_nreg = val;
}

static void mixer_write_datab(void *opaque, uint32_t nport, uint32_t val)
{
    SB16State *s = opaque;

    (void) nport;
    (void)mister_isa_pace_io();
    ldebug("mixer_write [0x%x] <- 0x%x", s->mixer_nreg, val);

    switch (s->mixer_nreg) {
    case 0x00:
        reset_mixer (s);
        break;

    case 0x80:
        {
            /* MiSTer z486/AO486 SBCTL.EXE writes 0xAD (SBPro) / 0xAE (SB16) to 0x80;
             * matching sound.v:280-282, switch sbp mode without clobbering IRQ bits. */
            if (val == 0xad) {
                s->sbp = 1;
                sb16_sync_mixer_gains(s);
                return;
            }
            if (val == 0xae) {
                s->sbp = 0;
                sb16_sync_mixer_gains(s);
                return;
            }
            int irq = irq_of_magic (val & 0x0f);
            ldebug("setting irq to %d (val=0x%x)", irq, val);
            if (irq > 0) {
                if (irq != s->irq) {
                    qemu_irq_lower(s->pic);
                    s->irq = irq;
                    s->pic = isa_bus_get_irq(isa_bus_from_device(ISA_DEVICE(s)), irq);
                    sb16_update_irq_line(s);
                }
                s->mixer_regs[0x80] = 0xf0 | (uint8_t)magic_of_irq(s->irq);
            }
            return;
        }
        break;

    case 0x81:
        {
            int dma, hdma;

            dma = ctz32 (val & 0xf);
            hdma = ctz32 (val & 0xf0);
            if (dma != s->dma || hdma != s->hdma) {
                qemu_log_mask(LOG_GUEST_ERROR, "attempt to change DMA 8bit"
                              " %d(%d), 16bit %d(%d) (val=0x%x)\n", dma, s->dma,
                              hdma, s->hdma, val);
            }
#if 0
            s->dma = dma;
            s->hdma = hdma;
#endif
        }
        break;

    case 0x82:
        qemu_log_mask(LOG_GUEST_ERROR, "attempt to write into IRQ status"
                      " register (val=0x%x)\n", val);
        return;

    default:
        if (s->mixer_nreg >= 0x80) {
            ldebug("attempt to write mixer[0x%x] <- 0x%x", s->mixer_nreg, val);
        }
        break;
    }

    /* Mask reserved lower bits of CT1745 regs (matches z486 sound.v:305-405) */
    uint8_t masked_val = (uint8_t)val;
    if (s->mixer_nreg >= 0x30 && s->mixer_nreg <= 0x3a) {
        masked_val &= 0xf8;
    } else if (s->mixer_nreg == 0x3b || (s->mixer_nreg >= 0x3f && s->mixer_nreg <= 0x42)) {
        masked_val &= 0xc0;
    } else if (s->mixer_nreg == 0x3c) {
        masked_val &= 0x1f;
    } else if (s->mixer_nreg >= 0x44 && s->mixer_nreg <= 0x47) {
        masked_val &= 0xf0;
    }
    s->mixer_regs[s->mixer_nreg] = masked_val;
    /* CT1745 / CT1345 mixer coupling (matches z486_MiSTer sound.v:305-405) */
    uint8_t mapped_l = s->sbp ? (uint8_t)(((0x10 | ((val >> 4) & 0x0E) | 0x01) << 3))
                              : (uint8_t)((val & 0xf0) | 0x08);
    uint8_t mapped_r = s->sbp ? (uint8_t)(((0x10 | (val & 0x0E) | 0x01) << 3))
                              : (uint8_t)(((val & 0x0f) << 4) | 0x08);
    switch (s->mixer_nreg) {
    case 0x00:
        reset_mixer(s);
        return;
    case 0x0a:
        s->mixer_regs[0x3a] = (uint8_t)(((val & 0x06) << 5) | 0x18);
        break;
    case 0x22:
        s->mixer_regs[0x30] = mapped_l;
        s->mixer_regs[0x31] = mapped_r;
        break;
    case 0x04:
        s->mixer_regs[0x32] = mapped_l;
        s->mixer_regs[0x33] = mapped_r;
        break;
    case 0x26:
        s->mixer_regs[0x34] = mapped_l;
        s->mixer_regs[0x35] = mapped_r;
        break;
    case 0x28:
        s->mixer_regs[0x36] = mapped_l;
        s->mixer_regs[0x37] = mapped_r;
        break;
    case 0x2e:
        s->mixer_regs[0x38] = mapped_l;
        s->mixer_regs[0x39] = mapped_r;
        break;
    case 0x30: case 0x31:
        s->mixer_regs[0x22] = (s->mixer_regs[0x30] & 0xf0) | ((s->mixer_regs[0x31] >> 4) & 0x0f);
        break;
    case 0x32: case 0x33:
        s->mixer_regs[0x04] = (s->mixer_regs[0x32] & 0xf0) | ((s->mixer_regs[0x33] >> 4) & 0x0f);
        break;
    case 0x34: case 0x35:
        s->mixer_regs[0x26] = (s->mixer_regs[0x34] & 0xf0) | ((s->mixer_regs[0x35] >> 4) & 0x0f);
        break;
    case 0x36: case 0x37:
        s->mixer_regs[0x28] = (s->mixer_regs[0x36] & 0xf0) | ((s->mixer_regs[0x37] >> 4) & 0x0f);
        break;
    case 0x38: case 0x39:
        s->mixer_regs[0x2e] = (s->mixer_regs[0x38] & 0xf0) | ((s->mixer_regs[0x39] >> 4) & 0x0f);
        break;
    case 0x3a:
        s->mixer_regs[0x0a] = (s->mixer_regs[0x3a] >> 5) & 0x06;
        break;
    default:
        break;
    }
    if (s->mixer_nreg == 0x04 || s->mixer_nreg == 0x22 || s->mixer_nreg == 0x26 ||
        s->mixer_nreg == 0x28 || (s->mixer_nreg >= 0x30 && s->mixer_nreg <= 0x37) ||
        s->mixer_nreg == 0x3b || s->mixer_nreg == 0x3c) {
        sb16_sync_mixer_gains(s);
    }
}

static uint32_t mixer_read(void *opaque, uint32_t nport)
{
    SB16State *s = opaque;

    (void) nport;
    (void)mister_isa_pace_io();
    sb16_check_irq_delay(s);
    if (s->mixer_nreg == 0x82) {
        return 0x20 | (s->mixer_regs[0x82] & 0x07);
    }
    if (s->sbp && (s->mixer_nreg == 0x04 || s->mixer_nreg == 0x22 ||
                   s->mixer_nreg == 0x26 || s->mixer_nreg == 0x28 ||
                   s->mixer_nreg == 0x2e)) {
        return s->mixer_regs[s->mixer_nreg] | 0x11;
    }
    return s->mixer_regs[s->mixer_nreg];
}

static int write_audio (SB16State *s, int nchan, int dma_pos,
                        int dma_len, int len)
{
    IsaDma *isa_dma = nchan == s->dma ? s->isa_dma : s->isa_hdma;
    IsaDmaClass *k = ISADMA_GET_CLASS(isa_dma);
    int temp, net;
    QEMU_UNINITIALIZED uint8_t tmpbuf[4096];

    temp = len;
    net = 0;

    while (temp) {
        int left = dma_len - dma_pos;
        int copied;
        size_t to_copy;

        to_copy = MIN (temp, left);
        if (to_copy > sizeof (tmpbuf)) {
            to_copy = sizeof (tmpbuf);
        }

        copied = k->read_memory(isa_dma, nchan, tmpbuf, dma_pos, to_copy);
        if (copied > 0 && (s->voice_gain_l < 65536U || s->voice_gain_r < 65536U)) {
            uint32_t mono_g = (s->voice_gain_l + s->voice_gain_r) >> 1;
            uint32_t gl = s->fmt_stereo ? s->voice_gain_l : mono_g;
            uint32_t gr = s->fmt_stereo ? s->voice_gain_r : mono_g;
            if (s->fmt_bits == 16) {
                int ns = copied >> 1;
                if (s->fmt_signed) {
                    int16_t *p = (int16_t *)tmpbuf;
                    for (int i = 0; i < ns; i++) {
                        uint32_t g = (s->fmt_stereo && (i & 1)) ? gr : gl;
                        p[i] = (int16_t)(((int64_t)p[i] * g) >> 16);
                    }
                } else {
                    uint16_t *p = (uint16_t *)tmpbuf;
                    for (int i = 0; i < ns; i++) {
                        uint32_t g = (s->fmt_stereo && (i & 1)) ? gr : gl;
                        int32_t v = (int32_t)p[i] - 32768;
                        p[i] = (uint16_t)((int32_t)(((int64_t)v * g) >> 16) + 32768);
                    }
                }
            } else {
                if (s->fmt_signed) {
                    int8_t *p = (int8_t *)tmpbuf;
                    for (int i = 0; i < copied; i++) {
                        uint32_t g = (s->fmt_stereo && (i & 1)) ? gr : gl;
                        p[i] = (int8_t)(((int32_t)p[i] * (int32_t)g) >> 16);
                    }
                } else {
                    for (int i = 0; i < copied; i++) {
                        uint32_t g = (s->fmt_stereo && (i & 1)) ? gr : gl;
                        int32_t v = (int32_t)tmpbuf[i] - 128;
                        tmpbuf[i] = (uint8_t)((((v * (int32_t)g) >> 16) + 128) & 0xFF);
                    }
                }
            }
        }
        copied = audio_be_write(s->audio_be, s->voice, tmpbuf, copied);

        temp -= copied;
        dma_pos = (dma_pos + copied) % dma_len;
        net += copied;

        if (!copied) {
            break;
        }
    }

    return net;
}

static int SB_read_DMA (void *opaque, int nchan, int dma_pos, int dma_len)
{
    SB16State *s = opaque;
    int till, copy, written, free;

    if (s->e2_pending && nchan == s->dma && dma_len > 0) {
        uint8_t b = (uint8_t)(s->e2_value & 0xff);
        IsaDmaClass *k = ISADMA_GET_CLASS(s->isa_dma);
        k->write_memory(s->isa_dma, nchan, &b, dma_pos, 1);
        s->e2_pending = 0;
        k->release_DREQ(s->isa_dma, s->dma);
        return (dma_pos + 1) % dma_len;
    }

    if (s->adc_remaining > 0 && nchan == s->dma && dma_len > 0) {
        uint8_t silence[256];
        IsaDmaClass *k = ISADMA_GET_CLASS(s->isa_dma);
        int avail = dma_len - dma_pos;
        int chunk = MIN(s->adc_remaining, MIN(avail, (int)sizeof(silence)));
        memset(silence, 0x80, chunk);
        k->write_memory(s->isa_dma, nchan, silence, dma_pos, chunk);
        s->adc_remaining -= chunk;
        if (s->adc_remaining <= 0) {
            s->adc_remaining = 0;
            k->release_DREQ(s->isa_dma, s->dma);
            s->mixer_regs[0x82] |= 1;
            sb16_update_irq_line(s);
        }
        return (dma_pos + chunk) % dma_len;
    }

    if (s->block_size <= 0) {
        qemu_log_mask(LOG_GUEST_ERROR, "invalid block size=%d nchan=%d"
                      " dma_pos=%d dma_len=%d\n", s->block_size, nchan,
                      dma_pos, dma_len);
        return dma_pos;
    }

    if (s->left_till_irq < 0) {
        s->left_till_irq = s->block_size;
    }

    if (s->voice) {
        free = s->audio_free & ~s->align;
        if ((free <= 0) || !dma_len) {
            return dma_pos;
        }
    }
    else {
        free = dma_len;
    }

    copy = free;
    till = s->left_till_irq;

#ifdef DEBUG_SB16_MOST
    warn_report("sb16: pos:%06d %d till:%d len:%d",
           dma_pos, free, till, dma_len);
#endif

    if (till <= copy) {
        if (s->dma_auto == 0) {
            copy = till;
        }
    }

    written = write_audio (s, nchan, dma_pos, dma_len, copy);
    dma_pos = (dma_pos + written) % dma_len;
    s->left_till_irq -= written;

    if (s->left_till_irq <= 0) {
        s->mixer_regs[0x82] |= (s->fmt_bits == 16) ? 2 : 1;
        sb16_update_irq_line(s);
        if (s->dma_auto == 0) {
            control (s, 0);
        }
    }

#ifdef DEBUG_SB16_MOST
    ldebug("pos %5d free %5d size %5d till % 5d copy %5d written %5d size %5d",
            dma_pos, free, dma_len, s->left_till_irq, copy, written,
            s->block_size);
#endif

    while (s->left_till_irq <= 0) {
        s->left_till_irq = s->block_size + s->left_till_irq;
    }

    return dma_pos;
}

static void SB_audio_callback (void *opaque, int free)
{
    SB16State *s = opaque;
    s->audio_free = free;
}

static int sb16_post_load (void *opaque, int version_id)
{
    SB16State *s = opaque;


    if (s->in_index < 0 || s->in_index > (int)sizeof(s->in2_data)) {
        return -1;
    }
    if (s->out_data_len < 0 || s->out_data_len > (int)sizeof(s->out_data)) {
        return -1;
    }
    if (s->voice) {
        audio_be_close_out(s->audio_be, s->voice);
        s->voice = NULL;
    }

    if (s->dma_running) {
        if (s->freq) {
            struct audsettings as;

            s->audio_free = 0;

            as.freq = s->freq;
            as.nchannels = 1 << s->fmt_stereo;
            as.fmt = s->fmt;
            as.big_endian = false;

            s->voice = audio_be_open_out(
                s->audio_be,
                s->voice,
                "sb16",
                s,
                SB_audio_callback,
                &as
                );
        }

        control (s, 1);
        speaker (s, s->speaker);
    }
    return 0;
}

static const VMStateDescription vmstate_sb16 = {
    .name = "sb16",
    .version_id = 1,
    .minimum_version_id = 1,
    .post_load = sb16_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UNUSED(  4 /* irq */
                       + 4 /* dma */
                       + 4 /* hdma */
                       + 4 /* port */
                       + 4 /* ver */),
        VMSTATE_INT32 (in_index, SB16State),
        VMSTATE_INT32 (out_data_len, SB16State),
        VMSTATE_INT32 (fmt_stereo, SB16State),
        VMSTATE_INT32 (fmt_signed, SB16State),
        VMSTATE_INT32 (fmt_bits, SB16State),
        VMSTATE_UINT32 (fmt, SB16State),
        VMSTATE_INT32 (dma_auto, SB16State),
        VMSTATE_INT32 (block_size, SB16State),
        VMSTATE_INT32 (fifo, SB16State),
        VMSTATE_INT32 (freq, SB16State),
        VMSTATE_INT32 (time_const, SB16State),
        VMSTATE_INT32 (speaker, SB16State),
        VMSTATE_INT32 (needed_bytes, SB16State),
        VMSTATE_INT32 (cmd, SB16State),
        VMSTATE_INT32 (use_hdma, SB16State),
        VMSTATE_INT32 (highspeed, SB16State),
        VMSTATE_INT32 (can_write, SB16State),
        VMSTATE_INT32 (v2x6, SB16State),

        VMSTATE_UINT8 (csp_param, SB16State),
        VMSTATE_UINT8 (csp_value, SB16State),
        VMSTATE_UINT8 (csp_mode, SB16State),
        VMSTATE_UINT8 (csp_param, SB16State),
        VMSTATE_BUFFER (csp_regs, SB16State),
        VMSTATE_UINT8 (csp_index, SB16State),
        VMSTATE_BUFFER (csp_reg83, SB16State),
        VMSTATE_INT32 (csp_reg83r, SB16State),
        VMSTATE_INT32 (csp_reg83w, SB16State),

        VMSTATE_BUFFER (in2_data, SB16State),
        VMSTATE_BUFFER (out_data, SB16State),
        VMSTATE_UINT8 (test_reg, SB16State),
        VMSTATE_UINT8 (last_read_byte, SB16State),

        VMSTATE_INT32 (nzero, SB16State),
        VMSTATE_INT32 (left_till_irq, SB16State),
        VMSTATE_INT32 (dma_running, SB16State),
        VMSTATE_INT32 (bytes_per_second, SB16State),
        VMSTATE_INT32 (align, SB16State),

        VMSTATE_INT32 (mixer_nreg, SB16State),
        VMSTATE_BUFFER (mixer_regs, SB16State),

        VMSTATE_END_OF_LIST ()
    }
};

static const MemoryRegionPortio sb16_ioport_list[] = {
    {  4, 1, 1, .write = mixer_write_indexb },
    {  5, 1, 1, .read = mixer_read, .write = mixer_write_datab },
    {  6, 1, 1, .read = dsp_read, .write = dsp_write },
    { 10, 1, 1, .read = dsp_read },
    { 12, 1, 1, .write = dsp_write },
    { 12, 4, 1, .read = dsp_read },
    PORTIO_END_OF_LIST (),
};


static void sb16_initfn (Object *obj)
{
    SB16State *s = SB16 (obj);

    s->cmd = -1;
}

static void sb16_realizefn (DeviceState *dev, Error **errp)
{
    ISADevice *isadev = ISA_DEVICE (dev);
    ISABus *bus = isa_bus_from_device(isadev);
    SB16State *s = SB16 (dev);
    IsaDmaClass *k;

    if (!audio_be_check(&s->audio_be, errp)) {
        return;
    }

    s->isa_hdma = isa_bus_get_dma(bus, s->hdma);
    s->isa_dma = isa_bus_get_dma(bus, s->dma);
    if (!s->isa_dma || !s->isa_hdma) {
        error_setg(errp, "ISA controller does not support DMA");
        return;
    }

    s->pic = isa_bus_get_irq(bus, s->irq);
    g_mister_sb16 = s;

    s->mixer_regs[0x80] = 0xf0 | (uint8_t)magic_of_irq (s->irq);
    s->mixer_regs[0x81] = (1 << s->dma) | (1 << s->hdma);
    s->mixer_regs[0x82] = 0x20;

    s->csp_regs[5] = 1;
    s->csp_regs[9] = 0xf8;

    reset_mixer (s);
    s->aux_ts = timer_new_ns(QEMU_CLOCK_VIRTUAL, aux_timer, s);
    if (!s->aux_ts) {
        error_setg(errp, "warning: Could not create auxiliary timer");
    }
    s->irq_delay_ts = timer_new_ns(QEMU_CLOCK_VIRTUAL, sb16_irq_delay_cb, s);

    isa_register_portio_list(isadev, &s->portio_list, s->port,
                             sb16_ioport_list, s, "sb16");

    k = ISADMA_GET_CLASS(s->isa_hdma);
    k->register_channel(s->isa_hdma, s->hdma, SB_read_DMA, s);

    k = ISADMA_GET_CLASS(s->isa_dma);
    k->register_channel(s->isa_dma, s->dma, SB_read_DMA, s);

    s->can_write = 1;
}

static const Property sb16_properties[] = {
    DEFINE_AUDIO_PROPERTIES(SB16State, audio_be),
    DEFINE_PROP_UINT32 ("version", SB16State, ver,  0x0405), /* 4.5 */
    DEFINE_PROP_UINT32 ("iobase",  SB16State, port, 0x220),
    DEFINE_PROP_UINT32 ("irq",     SB16State, irq,  5),
    DEFINE_PROP_UINT32 ("dma",     SB16State, dma,  1),
    DEFINE_PROP_UINT32 ("dma16",   SB16State, hdma, 5),
};

static void sb16_class_initfn(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS (klass);

    dc->realize = sb16_realizefn;
    set_bit(DEVICE_CATEGORY_SOUND, dc->categories);
    dc->desc = "Creative Sound Blaster 16";
    dc->vmsd = &vmstate_sb16;
    device_class_set_props(dc, sb16_properties);
}

static const TypeInfo sb16_info = {
    .name          = TYPE_SB16,
    .parent        = TYPE_ISA_DEVICE,
    .instance_size = sizeof (SB16State),
    .instance_init = sb16_initfn,
    .class_init    = sb16_class_initfn,
};

static void sb16_register_types (void)
{
    type_register_static (&sb16_info);
    audio_register_model("sb16", "Creative Sound Blaster 16", TYPE_SB16);
}

type_init (sb16_register_types)
