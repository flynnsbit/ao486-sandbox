/*
 * QEMU Proxy for OPL2/3 emulation by MAME team
 *
 * Copyright (c) 2004-2005 Vassili Karpov (malc)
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
#include "qapi/error.h"
#include "qemu/module.h"
#include "hw/audio/model.h"
#include "qemu/audio.h"
#include "hw/isa/isa.h"
#include "hw/core/qdev-properties.h"
#include "qemu/error-report.h"
#include "qom/object.h"

#define DEBUG 0

#define ADLIB_DESC "Yamaha YM3812 (OPL2)"

#include "qemu/timer.h"
#include "exec/icount.h"
extern int64_t mister_isa_pace_io(void);

#define ldebug(fmt, ...) do { \
        if (DEBUG) { \
            error_report("adlib: " fmt, ##__VA_ARGS__); \
        } \
    } while (0)

#include "fmopl.h"
#define SHIFT 2

#define TYPE_ADLIB "adlib"
OBJECT_DECLARE_SIMPLE_TYPE(AdlibState, ADLIB)

struct AdlibState {
    ISADevice parent_obj;

    AudioBackend *audio_be;
    uint32_t freq;
    uint32_t port;
    int ticking[2];
    int enabled;
    int active;
    int bufpos;
#if DEBUG
    int64_t exp[2];
#endif
    int16_t *mixbuf;
    int32_t *accum32;
    SWVoiceOut *voice;
    int left, pos, samples;
    FM_OPL *opl[2];
    uint8_t bank_addr[2];
    uint8_t conn4op;
    bool opl3_mode;
    uint8_t ch_a0[2][6];
    uint8_t ch_b0[2][6];
    int64_t timer_exp_ns[2];
    PortioList port_list;
};

/* CT1745 FM * Master 16-bit fixed-point gain (65536 = 0 dB unity, matches z486 sound.v) */
static uint32_t opl3_sb_gain_l = 65536;
static uint32_t opl3_sb_gain_r = 65536;

void mister_opl3_set_sb_vol(uint32_t gain_l, uint32_t gain_r);
void mister_opl3_set_sb_vol(uint32_t gain_l, uint32_t gain_r)
{
    opl3_sb_gain_l = gain_l;
    opl3_sb_gain_r = gain_r;
}

/* Real virtual-clock OPL3 timers (80 us Timer 1, 320 us Timer 2) */
static void adlib_check_timers (AdlibState *s)
{
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    for (size_t i = 0; i < 2; ++i) {
        if (s->ticking[i] && now >= s->timer_exp_ns[i]) {
            s->ticking[i] = 0;
            OPLTimerOver (s->opl[0], i);
        }
    }
}

static void adlib_sync_4op_pair(AdlibState *s, int b, int ch)
{
    bool on = s->opl3_mode && (((s->conn4op >> (b * 3)) & (1U << ch)) != 0);
    uint8_t a0 = on ? s->ch_a0[b][ch] : s->ch_a0[b][ch + 3];
    uint8_t b0 = on ? s->ch_b0[b][ch] : s->ch_b0[b][ch + 3];
    uint8_t saved = s->bank_addr[b];
    OPLWrite(s->opl[b], 0, 0xA0 + ch + 3);
    OPLWrite(s->opl[b], 1, a0);
    OPLWrite(s->opl[b], 0, 0xB0 + ch + 3);
    OPLWrite(s->opl[b], 1, b0);
    OPLWrite(s->opl[b], 0, saved);
}

static void adlib_write(void *opaque, uint32_t nport, uint32_t val)
{
    AdlibState *s = opaque;
    int bank = (nport & 2) ? 1 : 0;
    int a = nport & 1;

    int64_t isa_shortfall = mister_isa_pace_io();
    if (isa_shortfall > 0) {
        for (size_t i = 0; i < 2; ++i) {
            if (s->ticking[i]) {
                s->timer_exp_ns[i] -= isa_shortfall;
            }
        }
    }

    s->active = 1;
    audio_be_set_active_out(s->audio_be, s->voice, 1);

    adlib_check_timers (s);

    if (bank == 1) {
        if (a == 0) {
            s->bank_addr[1] = (uint8_t)val;
            if (s->opl3_mode) {
                OPLWrite(s->opl[1], 0, val);
            } else {
                s->bank_addr[0] = (uint8_t)val;
                OPLWrite(s->opl[0], 0, val);
            }
        } else if (s->bank_addr[1] == 0x05) {
            s->opl3_mode = (val & 1) != 0;
            s->opl[0]->opl3_mode = s->opl3_mode ? 1 : 0;
            s->opl[1]->opl3_mode = s->opl3_mode ? 1 : 0;
            for (int b = 0; b < 2; b++) {
                for (int ch = 0; ch < 3; ch++) {
                    adlib_sync_4op_pair(s, b, ch);
                }
            }
        } else if (!s->opl3_mode) {
            /* NEW=0: Bank 1 writes alias to Bank 0 (matches z486 host_if.sv:111-112) */
            OPLWrite(s->opl[0], 1, val);
        } else if (s->bank_addr[1] == 0x04) {
            s->conn4op = (uint8_t)(val & 0x3F);
            for (int b = 0; b < 2; b++) {
                for (int ch = 0; ch < 3; ch++) {
                    adlib_sync_4op_pair(s, b, ch);
                }
            }
        } else {
            uint8_t reg = s->bank_addr[1];
            if (reg == 0xBD) {
                return; /* 0xBD Rhythm/DAM/DVB exists on Bank 0 only */
            }
            if (reg >= 0xA0 && reg <= 0xA5) {
                s->ch_a0[1][reg - 0xA0] = (uint8_t)val;
                if (reg >= 0xA3 && ((s->conn4op >> 3) & (1U << (reg - 0xA3)))) {
                    return;
                }
            } else if (reg >= 0xB0 && reg <= 0xB5) {
                s->ch_b0[1][reg - 0xB0] = (uint8_t)val;
                if (reg >= 0xB3 && ((s->conn4op >> 3) & (1U << (reg - 0xB3)))) {
                    return;
                }
            }
            OPLWrite(s->opl[1], 1, val);
            if ((reg >= 0xA0 && reg <= 0xA2) || (reg >= 0xB0 && reg <= 0xB2)) {
                int ch = reg & 0x03;
                if ((s->conn4op >> 3) & (1U << ch)) {
                    adlib_sync_4op_pair(s, 1, ch);
                }
            }
        }
    } else {
        if (a == 0) {
            s->bank_addr[0] = (uint8_t)val;
            OPLWrite(s->opl[0], 0, val);
        } else {
            uint8_t reg = s->bank_addr[0];
            if (reg == 0xBD) {
                /* DAM/DVB (bits 7:6) are chip-global across both banks */
                OPLWrite(s->opl[1], 0, 0xBD);
                OPLWrite(s->opl[1], 1, val & 0xC0);
                OPLWrite(s->opl[1], 0, s->bank_addr[1]);
            } else if (reg >= 0xA0 && reg <= 0xA5) {
                s->ch_a0[0][reg - 0xA0] = (uint8_t)val;
                if (s->opl3_mode && reg >= 0xA3 && (s->conn4op & (1U << (reg - 0xA3)))) {
                    return;
                }
            } else if (reg >= 0xB0 && reg <= 0xB5) {
                s->ch_b0[0][reg - 0xB0] = (uint8_t)val;
                if (s->opl3_mode && reg >= 0xB3 && (s->conn4op & (1U << (reg - 0xB3)))) {
                    return;
                }
            }
            OPLWrite(s->opl[0], 1, val);
            if (s->opl3_mode && ((reg >= 0xA0 && reg <= 0xA2) || (reg >= 0xB0 && reg <= 0xB2))) {
                int ch = reg & 0x03;
                if (s->conn4op & (1U << ch)) {
                    adlib_sync_4op_pair(s, 0, ch);
                }
            }
        }
    }
}

static uint32_t adlib_read(void *opaque, uint32_t nport)
{
    AdlibState *s = opaque;

    /* 8 MHz ISA bus pacing (12 BCLKs = 1.5 us per OPL port access, matching
     * z486_MiSTer/src/iobus_adapter.sv OPL_ISA_BCLKS=12). */
    int64_t isa_shortfall = mister_isa_pace_io();
    if (isa_shortfall > 0) {
        for (size_t i = 0; i < 2; ++i) {
            if (s->ticking[i]) {
                s->timer_exp_ns[i] -= isa_shortfall;
            }
        }
    }
    adlib_check_timers (s);
    /* Only base status ports 0x388, 0x220, 0x228 return OPL3 status; A1:A0 != 00 returns 0xFF */
    if ((nport & 3) != 0) {
        return 0xFF;
    }
    return OPLRead(s->opl[0], 0);
}

static void timer_handler (void *opaque, int c, double interval_Sec)
{
    AdlibState *s = opaque;
    unsigned n = c & 1;

    if (interval_Sec == 0.0) {
        s->ticking[n] = 0;
        return;
    }

    s->ticking[n] = 1;
    /* Real hardware OPL3 Timer 1 = 80 us/tick, Timer 2 = 320 us/tick.
     * In unthrottled QEMU TCG (!icount_enabled()), CPU-only delay loops
     * (e.g. Sound Images 2 `mov cx, 0xBB8; loop $` in Llamatron/Speedball 2/Viz)
     * run ~8-10x faster than a real 486 / z486 FPGA, so scale sub-160us
     * detection timers to 10 us in unthrottled mode (still > 1.5 us ISA read
     * so immediate status reads return 0x00, while CPU delay loops trip 0xC0). */
    int64_t delay_ns = (int64_t)(interval_Sec * (double)NANOSECONDS_PER_SECOND);
    if (!icount_enabled() && n == 0 && delay_ns > 0 && delay_ns <= 160000) {
        delay_ns /= 8;
        if (delay_ns < 5000) {
            delay_ns = 5000;
        }
    }
    s->timer_exp_ns[n] = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + delay_ns;
}

static int write_audio (AdlibState *s, int samples)
{
    int net = 0;
    int pos = s->pos;

    while (samples) {
        int nbytes, wbytes, wsampl;

        nbytes = samples << SHIFT;
        wbytes = audio_be_write(
            s->audio_be,
            s->voice,
            s->mixbuf + (pos << (SHIFT - 1)),
            nbytes
            );

        if (wbytes) {
            wsampl = wbytes >> SHIFT;

            samples -= wsampl;
            pos = (pos + wsampl) % s->samples;

            net += wsampl;
        }
        else {
            break;
        }
    }

    return net;
}

static void adlib_callback (void *opaque, int free)
{
    AdlibState *s = opaque;
    int samples, to_play, written;

    samples = free >> SHIFT;
    if (!(s->active && s->enabled) || !samples) {
        return;
    }

    to_play = MIN (s->left, samples);
    while (to_play) {
        written = write_audio (s, to_play);

        if (written) {
            s->left -= written;
            samples -= written;
            to_play -= written;
            s->pos = (s->pos + written) % s->samples;
        }
        else {
            return;
        }
    }

    samples = MIN (samples, s->samples - s->pos);
    if (!samples) {
        return;
    }

    YM3812UpdateStereo32 (s->opl[0], s->accum32, samples, s->opl3_mode, s->conn4op & 0x07, false);
    if (s->opl3_mode && s->opl[1]) {
        YM3812UpdateStereo32 (s->opl[1], s->accum32, samples, true, (s->conn4op >> 3) & 0x07, true);
    }
    for (int i = 0; i < samples * 2; i++) {
        int32_t sum = s->accum32[i];
        uint32_t g = (i & 1) ? opl3_sb_gain_r : opl3_sb_gain_l;
        if (g < 65536U) {
            sum = (int32_t)(((int64_t)sum * (int64_t)g) >> 16);
        }
        if (sum > 32767) sum = 32767;
        else if (sum < -32768) sum = -32768;
        s->mixbuf[s->pos * 2 + i] = (int16_t)sum;
    }

    while (samples) {
        written = write_audio (s, samples);

        if (written) {
            samples -= written;
            s->pos = (s->pos + written) % s->samples;
        }
        else {
            s->left = samples;
            return;
        }
    }
}

static void Adlib_fini (AdlibState *s)
{
    for (int i = 0; i < 2; i++) {
        if (s->opl[i]) {
            OPLDestroy (s->opl[i]);
            s->opl[i] = NULL;
        }
    }

    g_free(s->mixbuf);
    g_free(s->accum32);

    s->active = 0;
    s->enabled = 0;
}

static MemoryRegionPortio adlib_portio_list[] = {
    { 0, 4, 1, .read = adlib_read, .write = adlib_write, },
    { 0, 2, 1, .read = adlib_read, .write = adlib_write, },
    { 0x388, 4, 1, .read = adlib_read, .write = adlib_write, },
    PORTIO_END_OF_LIST(),
};

static void adlib_realizefn (DeviceState *dev, Error **errp)
{
    AdlibState *s = ADLIB(dev);
    struct audsettings as;

    if (!audio_be_check(&s->audio_be, errp)) {
        return;
    }

    s->opl[0] = OPLCreate (3579545, s->freq);
    s->opl[1] = OPLCreate (3579545, s->freq);
    if (!s->opl[0] || !s->opl[1]) {
        Adlib_fini(s);
        error_setg (errp, "OPLCreate %d failed", s->freq);
        return;
    }
    OPLSetTimerHandler(s->opl[0], timer_handler, s);
    s->enabled = 1;

    as.freq = s->freq;
    as.nchannels = SHIFT;
    as.fmt = AUDIO_FORMAT_S16;
    as.big_endian = HOST_BIG_ENDIAN;

    s->voice = audio_be_open_out(
        s->audio_be,
        s->voice,
        "adlib",
        s,
        adlib_callback,
        &as
        );
    if (!s->voice) {
        Adlib_fini (s);
        error_setg (errp, "Initializing audio voice failed");
        return;
    }

    s->samples = audio_be_get_buffer_size_out(s->audio_be, s->voice) >> SHIFT;
    s->mixbuf = g_malloc0 (s->samples << SHIFT);
    s->accum32 = g_malloc0 (s->samples * 2 * sizeof(int32_t));

    adlib_portio_list[0].offset = s->port;
    adlib_portio_list[1].offset = s->port + 8;
    portio_list_init (&s->port_list, OBJECT(s), adlib_portio_list, s, "adlib");
    portio_list_add (&s->port_list, isa_address_space_io(&s->parent_obj), 0);
}

static const Property adlib_properties[] = {
    DEFINE_AUDIO_PROPERTIES(AdlibState, audio_be),
    DEFINE_PROP_UINT32 ("iobase",  AdlibState, port, 0x220),
    DEFINE_PROP_UINT32 ("freq",    AdlibState, freq,  44100),
};

static void adlib_class_initfn(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS (klass);

    dc->realize = adlib_realizefn;
    set_bit(DEVICE_CATEGORY_SOUND, dc->categories);
    dc->desc = ADLIB_DESC;
    device_class_set_props(dc, adlib_properties);
}

static const TypeInfo adlib_info = {
    .name          = TYPE_ADLIB,
    .parent        = TYPE_ISA_DEVICE,
    .instance_size = sizeof (AdlibState),
    .class_init    = adlib_class_initfn,
};

static void adlib_register_types (void)
{
    type_register_static (&adlib_info);
    audio_register_model("adlib", ADLIB_DESC, TYPE_ADLIB);
}

type_init (adlib_register_types)
