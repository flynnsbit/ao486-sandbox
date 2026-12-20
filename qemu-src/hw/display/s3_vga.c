/*
 * S3 Vision864 (86C864) / Trio64 (86C764) SVGA + 8514/A 2D Accelerator for QEMU
 *
 * Designed for 1:1 hardware parity with MiSTer FPGA z486_MiSTer (exodos-win3x-s3accel)
 * and DOSBox machine=svga_s3 (eXoWin3x S3VSND.DRV + VDDS3VSN.386 + fastmmio=on).
 *
 * Implements:
 *   - PCI S3 Trio64 (5333:8811, CR30=0xE1) and S3 Vision864 (5333:88C0, CR30=0xC0)
 *   - Authentic PCem S3 Trio64 / Vision864 VBIOS ROMs
 *   - S3 Extended CRTC (CR2D..CR6F) & Extended Sequencer (SR08..SR1F)
 *   - Linear Framebuffer (PCI BAR0 + dynamic CR58/CR59/CR5A) & 64KB banking (CR35/CR51/CR6A)
 *   - 8/15/16/24/32bpp SVGA scanout up to 1024x768+
 *   - S3 64x64 2bpp Hardware Cursor (CR45..CR4F)
 *   - 8514/A I/O ports (0x42E8..0xFEE8) + S3 MMIO (0xA0000..0xAFFFF, packed 0x8100..0x814E,
 *     PIX_TRANS 0x0000..0x7FFF / 0xE2E8) + New MMIO (BAR0 + 0x1000000)
 */

#include "qemu/osdep.h"
#include "hw/pci/pci_device.h"
#include "hw/core/qdev-properties.h"
#include "migration/vmstate.h"
#include "hw/display/vga.h"
#include "vga_int.h"
#include "vga_regs.h"
#include "ui/pixel_ops.h"
#include "ui/console.h"
#include "qemu/module.h"
#include "qom/object.h"

#define PCI_VENDOR_ID_S3       0x5333
#define PCI_DEVICE_ID_S3_TRIO64    0x8811
#define PCI_DEVICE_ID_S3_VISION864 0x88C0

#define S3_VRAM_SIZE_MB        4
#define S3_BAR0_SIZE           (64 * 1024 * 1024)

#define TYPE_S3_VGA_BASE       "s3-vga-base"
#define TYPE_S3_TRIO64         "s3-trio64"
#define TYPE_S3_VISION864      "s3-vision864"

OBJECT_DECLARE_SIMPLE_TYPE(S3VGAState, S3_VGA_BASE)

typedef struct S3AccelState {
    uint16_t advfunc_cntl;
    uint16_t curx, cury;
    uint16_t destx, desty;
    int16_t  err_term;
    uint16_t map_cnt;      /* MAJ_AXIS_PCNT (width - 1) */
    uint16_t mip_cnt;      /* MIN_AXIS_PCNT (height - 1) */
    uint16_t cur_cmd;
    uint32_t forecolor;
    uint32_t backcolor;
    uint32_t writemask;
    uint32_t readmask;
    uint32_t color_compare;
    uint16_t foremix;
    uint16_t backmix;
    uint16_t clip_x1, clip_y1;
    uint16_t clip_x2, clip_y2;
    uint16_t pix_cntl;
    uint16_t control1;     /* MULT_MISC (0xE000) */
    uint16_t control2;     /* MULT_MISC2 (0xD000) */
    uint8_t  read_sel;     /* READ_SEL (0xF000) */

    /* Active CPU<->screen PIX_TRANS state */
    bool     pt_active;
    bool     pt_is_read;
    uint8_t  pt_mode;      /* 0=RECT, 1=LINE, 2=BITBLT, 3=PATBLT */
    uint16_t pt_cmd;
    int32_t  pt_x, pt_y;
    int32_t  pt_x0;
    int32_t  pt_sx, pt_sy;
    int32_t  pt_sx0;
    int32_t  pt_xrem, pt_yrem;
    int32_t  pt_xstep, pt_ystep;
    bool     pt_line_radial;
    int32_t  pt_line_dx, pt_line_dy;
    bool     pt_line_ymaj;
    int32_t  pt_line_err, pt_line_axial, pt_line_diag;
    bool     pt_mono;
    bool     pt_half;
    uint16_t pt_lo16;
    uint8_t  subsys_stat;
} S3AccelState;

struct S3VGAState {
    PCIDevice dev;
    VGACommonState vga;

    bool     is_trio64;
    uint8_t  vse_46e8;

    /* S3 Extended Sequencer (SR08..SR1F) */
    uint8_t  sr_lock;
    uint8_t  sr_ext[32];

    /* S3 Extended CRTC (CR30..CR6F) */
    uint8_t  cr_lock1;     /* CR38: 0x48 unlocks CR31..CR3F */
    uint8_t  cr_lock2;     /* CR39: 0xA0/0xA5 unlocks CR40..CR6F */
    uint8_t  cr_ext[64];   /* index 0 = CR30 .. 63 = CR6F */
    uint8_t  s3_bank;      /* 7-bit 64KB bank number (CR6A[6:0], up to 8MB probe) */
    uint8_t  start_hi;     /* CR31[5:4] / CR51[1:0] / CR69[3:0] */
    uint8_t  offset_hi;    /* CR51[5:4] */

    /* Hardware Cursor (CR45..CR4F) */
    uint16_t hgc_orgx;
    uint16_t hgc_orgy;
    uint16_t hgc_startaddr;
    uint8_t  hgc_posx;
    uint8_t  hgc_posy;
    uint32_t hgc_fore;
    uint32_t hgc_back;
    uint8_t  hgc_fpos;
    uint8_t  hgc_bpos;
    uint16_t hgc_last_y;
    bool     hgc_last_en;
    bool     hgc_dirty;

    /* DAC PEL mask (0x3C6) + Vision864 SDAC command & PLL regs (CR55[1:0]=1 or 4 reads of 0x3C6) */
    uint8_t  dac_mask;
    uint8_t  dac_3c6_cnt;
    uint8_t  dac_cmd;
    uint8_t  sdac_ridx;
    uint8_t  sdac_widx;
    uint8_t  sdac_regs[32];

    /* Accelerator */
    S3AccelState acc;

    /* Memory & I/O regions */
    MemoryRegion bar0;
    MemoryRegion bar0_vram;
    MemoryRegion bar0_new_mmio;
    MemoryRegion legacy_mem;
    MemoryRegion vga_io;
    MemoryRegion io_46e8;
    MemoryRegion io_42e8;
    MemoryRegion io_4ae8;
    MemoryRegion io_8514[18];

    /* Optional dynamic LFB + New MMIO aliases if CR59/CR5A moves outside PCI BAR0 */
    MemoryRegion custom_lfb;
    bool         custom_lfb_mapped;
    hwaddr       custom_lfb_addr;
    MemoryRegion custom_new_mmio;
    bool         custom_new_mmio_mapped;
    hwaddr       custom_new_mmio_addr;
};

static inline bool s3_u1(const S3VGAState *s)
{
    return s->cr_lock1 == 0x48;
}

static inline bool s3_u2(const S3VGAState *s)
{
    return (s->cr_lock2 & 0xA0) == 0xA0;
}

static inline bool s3_mmio_en(const S3VGAState *s)
{
    return (s->cr_ext[0x53 - 0x30] & 0x10) != 0;
}

static inline bool s3_new_mmio_en(const S3VGAState *s)
{
    return (s->cr_ext[0x53 - 0x30] & 0x08) != 0;
}

/* Color depth: 0=8bpp, 1=15bpp, 2=16bpp, 3=32bpp, 4=24bpp */
static inline int s3_color_depth_code(const S3VGAState *s)
{
    uint8_t cr67 = s->cr_ext[0x67 - 0x30];
    uint8_t cr50 = s->cr_ext[0x50 - 0x30];
    uint8_t mode = (cr67 >> 4) & 0x0F;
    uint8_t cr50_bpp = (cr50 >> 4) & 3;

    if (mode == 0x02 || mode == 0x03) {
        return 1; /* 15bpp (5:5:5) */
    }
    if (mode == 0x04 || mode == 0x05) {
        return 2; /* 16bpp (5:6:5) */
    }
    if (mode == 0x0D) {
        return 3; /* 32bpp */
    }
    if (mode == 0x07) {
        /* Vision864 S3VSND.DRV uses CR67=0x70 with CR50[5:4]=2/3 for 32bpp,
         * while VBE 24bpp packed modes use CR67=0x70 with CR50[5:4]=0. */
        return (cr50_bpp >= 2) ? 3 : 4;
    }
    /* Vision864 SDAC command register (checked BEFORE CR50 so 15bpp 0x30 works) */
    if (!s->is_trio64) {
        uint8_t dm = (s->dac_cmd >> 4) & 0x0F;
        if (dm == 0x02 || dm == 0x03) {
            return 1;
        }
        if (dm == 0x04 || dm == 0x05) {
            return 2;
        }
        if (dm == 0x0D) {
            return 3;
        }
        if (dm == 0x07) {
            return (cr50_bpp >= 2) ? 3 : 4;
        }
    }
    /* CR50[5:4] GE pixel depth fallback when Enhanced Mode is active */
    if (s->acc.advfunc_cntl & 0x01) {
        if (cr50_bpp == 1) {
            return 2;
        }
        if (cr50_bpp >= 2) {
            return 3;
        }
    }
    return 0; /* 8bpp */
}

static inline bool s3_svga_active(const S3VGAState *s)
{
    const VGACommonState *v = &s->vga;
    /* Text mode (GR06 bit 0 == 0) is always standard VGA text */
    if (!(v->gr[VGA_GFX_MISC] & 0x01)) {
        return false;
    }
    uint8_t cr31 = s->cr_ext[0x31 - 0x30];
    uint8_t cr53 = s->cr_ext[0x53 - 0x30];
    uint8_t cr58 = s->cr_ext[0x58 - 0x30];
    uint8_t cr5d = s->cr_ext[0x5D - 0x30];
    uint8_t cr5e = s->cr_ext[0x5E - 0x30];
    int depth = s3_color_depth_code(s);

    /* Never hijack 4bpp planar VGA (e.g. Mode 12h 640x480x4) as linear 8bpp SVGA:
     * require S3 Enhanced Mode (CR31[3]), 256-color packed shift (GR05[6:5]==2),
     * Chain-4 (SR04[3]), or hi/true color. */
    bool packed_or_hicolor = ((cr31 & 0x08) != 0) ||
                             ((v->gr[VGA_GFX_MODE] & 0x60) == 0x40) ||
                             ((v->sr[VGA_SEQ_MEMORY_MODE] & VGA_SR04_CHN_4M) != 0) ||
                             (depth != 0);
    if (!packed_or_hicolor) {
        return false;
    }

    bool enh = (cr31 & 0x08) != 0 ||
               (cr58 & 0x10) != 0 ||
               (cr53 & 0x10) != 0 ||
               (s->acc.advfunc_cntl & 0x01) != 0 ||
               depth != 0;
    if (!enh) {
        return false;
    }
    int hde = v->cr[VGA_CRTC_H_DISP] | ((cr5d & 0x02) << 7);
    int vde = v->cr[VGA_CRTC_V_DISP_END] |
              ((v->cr[VGA_CRTC_OVERFLOW] & 0x02) << 7) |
              ((v->cr[VGA_CRTC_OVERFLOW] & 0x40) << 3) |
              ((cr5e & 0x02) << 9);
    return (hde >= 79) || (vde >= 399) || (depth != 0);
}

static inline int s3_bpp_bytes(const S3VGAState *s)
{
    switch (s3_color_depth_code(s)) {
    case 1:
    case 2:
        return 2;
    case 4:
        return 3;
    case 3:
        return 4;
    default:
        return 1;
    }
}

static inline int s3_sext12(uint16_t v)
{
    return (v & 0x0800) ? (int)(v | ~0x0FFFU) : (int)(v & 0x0FFF);
}

static inline int s3_accel_pitch_px(const S3VGAState *s)
{
    uint8_t cr50 = s->cr_ext[0x50 - 0x30];
    /* GE Screen Width = {CR50[7:6], CR50[0]} (matches S3 86C864/764 & z486 s3_accel.sv) */
    int sel = ((cr50 >> 5) & 6) | (cr50 & 1);
    switch (sel) {
    case 0: return 1024; /* 000 */
    case 1: return 1152; /* 001 */
    case 2: return 640;  /* 010 */
    case 4: return 800;  /* 100 */
    case 6: return 1280; /* 110 */
    case 7: return 1600; /* 111 */
    default: return 1024;
    }
}

/* ============================================================================
 * 8514/A + S3 MMIO 2D Hardware Accelerator Engine
 * ============================================================================ */

static inline uint32_t s3_vram_read_px(S3VGAState *s, int x, int y, int bpp)
{
    int pitch = s3_accel_pitch_px(s);
    uint32_t off = (uint32_t)((y * pitch + x) * bpp);
    uint32_t mask = s->vga.vram_size - 1;
    uint8_t *p = s->vga.vram_ptr;

    if (off + bpp > s->vga.vram_size) {
        off &= mask;
    }
    if (bpp == 1) {
        return p[off];
    } else if (bpp == 2) {
        return (uint32_t)p[off] | ((uint32_t)p[(off + 1) & mask] << 8);
    } else if (bpp == 3) {
        return (uint32_t)p[off] |
               ((uint32_t)p[(off + 1) & mask] << 8) |
               ((uint32_t)p[(off + 2) & mask] << 16);
    } else {
        return (uint32_t)p[off] |
               ((uint32_t)p[(off + 1) & mask] << 8) |
               ((uint32_t)p[(off + 2) & mask] << 16) |
               ((uint32_t)p[(off + 3) & mask] << 24);
    }
}

static inline void s3_vram_write_px(S3VGAState *s, int x, int y, int bpp, uint32_t val)
{
    int pitch = s3_accel_pitch_px(s);
    uint32_t off = (uint32_t)((y * pitch + x) * bpp);
    uint32_t mask = s->vga.vram_size - 1;
    uint8_t *p = s->vga.vram_ptr;

    if (off + bpp > s->vga.vram_size) {
        off &= mask;
    }
    if (bpp == 1) {
        p[off] = (uint8_t)val;
    } else if (bpp == 2) {
        p[off] = (uint8_t)val;
        p[(off + 1) & mask] = (uint8_t)(val >> 8);
    } else if (bpp == 3) {
        p[off] = (uint8_t)val;
        p[(off + 1) & mask] = (uint8_t)(val >> 8);
        p[(off + 2) & mask] = (uint8_t)(val >> 16);
    } else {
        p[off] = (uint8_t)val;
        p[(off + 1) & mask] = (uint8_t)(val >> 8);
        p[(off + 2) & mask] = (uint8_t)(val >> 16);
        p[(off + 3) & mask] = (uint8_t)(val >> 24);
    }
    memory_region_set_dirty(&s->vga.vram, off, bpp);
}

static inline uint32_t s3_apply_rop(uint8_t rop, uint32_t src, uint32_t dst)
{
    switch (rop & 0x0F) {
    case 0x0: return ~dst;
    case 0x1: return 0;
    case 0x2: return ~0U;
    case 0x3: return dst;
    case 0x4: return ~src;
    case 0x5: return src ^ dst;
    case 0x6: return ~(src ^ dst);
    case 0x7: return src;
    case 0x8: return ~(src & dst);
    case 0x9: return (~src) | dst;
    case 0xA: return src | (~dst);
    case 0xB: return src | dst;
    case 0xC: return src & dst;
    case 0xD: return src & (~dst);
    case 0xE: return (~src) & dst;
    case 0xF: return ~(src | dst);
    }
    return src;
}

static inline uint32_t s3_depth_mask(const S3VGAState *s)
{
    switch (s3_color_depth_code(s)) {
    case 0: return 0x000000FFU;
    case 1: return 0x00007FFFU;
    case 2: return 0x0000FFFFU;
    case 4: return 0x00FFFFFFU;
    default: return 0xFFFFFFFFU;
    }
}

static void s3_plot_pixel(S3VGAState *s, int x, int y, uint32_t cpu_px,
                          bool use_fore, bool has_src_px, uint32_t src_vram_px)
{
    S3AccelState *a = &s->acc;
    if (x < (int)a->clip_x1 || x > (int)a->clip_x2 ||
        y < (int)a->clip_y1 || y > (int)a->clip_y2 ||
        x < 0 || y < 0 || x >= 2048 || y >= 2048) {
        return;
    }

    int bpp = s3_bpp_bytes(s);
    uint32_t dmask = s3_depth_mask(s);
    uint16_t mix = use_fore ? a->foremix : a->backmix;
    uint8_t rop = mix & 0x0F;
    uint8_t src_sel = (mix >> 5) & 0x03;

    /* Leave-alone ROP fast path (transparent background) */
    if (rop == 0x03) {
        return;
    }

    uint32_t src;
    switch (src_sel) {
    case 0: src = a->backcolor; break;
    case 1: src = a->forecolor; break;
    case 2: src = cpu_px; break;
    case 3: src = has_src_px ? src_vram_px : a->forecolor; break;
    default: src = a->forecolor; break;
    }
    src &= dmask;

    /* Source Color Compare (MULT_MISC bit 8 enable, bit 7 mode:
     * 0 = suppress write when src == color_compare,
     * 1 = suppress write when src != color_compare; matches z486 s3_accel.sv) */
    if (a->control1 & 0x0100) {
        int cmp_mode = (a->control1 >> 7) & 1;
        bool eq = (src == (a->color_compare & dmask));
        if ((cmp_mode == 0 && eq) || (cmp_mode == 1 && !eq)) {
            return;
        }
    }

    uint32_t wmask = a->writemask & dmask;
    if (rop == 0x07 && wmask == dmask) {
        s3_vram_write_px(s, x, y, bpp, src);
        return;
    }

    uint32_t dst = s3_vram_read_px(s, x, y, bpp) & dmask;
    uint32_t res = s3_apply_rop(rop, src, dst) & dmask;
    uint32_t out = (dst & ~wmask) | (res & wmask);
    s3_vram_write_px(s, x, y, bpp, out);
}

static void s3_pt_emit_pixel(S3VGAState *s, uint32_t px, bool fore)
{
    S3AccelState *a = &s->acc;
    if (!a->pt_active) {
        return;
    }

    bool use_fore = fore;
    int mix_sel = (a->pix_cntl >> 6) & 3;
    if (mix_sel == 0) {
        use_fore = true;
    } else if (mix_sel == 2) {
        use_fore = fore;
    }

    bool do_draw = ((a->pt_cmd & 0x0010) != 0) && ((a->pt_cmd & 0x0001) != 0);

    if (a->pt_mode == 1) {
        /* CMD_LINE with wait_cpu=1 (styled / dashed / CPU-colored line) */
        if (do_draw) {
            s3_plot_pixel(s, a->pt_x, a->pt_y, px, use_fore, false, 0);
        }
        if (a->pt_line_radial) {
            a->pt_x += a->pt_line_dx;
            a->pt_y += a->pt_line_dy;
        } else {
            if (a->pt_line_err >= 0) {
                a->pt_line_err += a->pt_line_diag;
                a->pt_x += a->pt_xstep;
                a->pt_y += a->pt_ystep;
            } else {
                a->pt_line_err += a->pt_line_axial;
                if (a->pt_line_ymaj) {
                    a->pt_y += a->pt_ystep;
                } else {
                    a->pt_x += a->pt_xstep;
                }
            }
        }
        if (a->pt_xrem == 0) {
            a->pt_active = false;
            a->curx = a->pt_x & 0x0FFF;
            a->cury = a->pt_y & 0x0FFF;
            if (!a->pt_line_radial) {
                a->err_term = a->pt_line_err & 0x3FFF;
            }
        } else {
            a->pt_xrem--;
        }
        return;
    }

    if (do_draw) {
        if (a->pt_mode == 2 || a->pt_mode == 3) {
            /* CPU-masked CMD_BITBLT (2) or CMD_PATBLT (3) */
            int bpp = s3_bpp_bytes(s);
            uint32_t dmask = s3_depth_mask(s);
            int sx = (a->pt_mode == 2) ? a->pt_sx : (a->pt_sx0 + (a->pt_x & 7));
            int sy = (a->pt_mode == 2) ? a->pt_sy : (a->pt_sy + (a->pt_y & 7));
            uint32_t spx = s3_vram_read_px(s, sx & 0x7FF, sy & 0x7FF, bpp) & dmask;
            s3_plot_pixel(s, a->pt_x, a->pt_y, spx, use_fore, true, spx);
        } else {
            s3_plot_pixel(s, a->pt_x, a->pt_y, px, use_fore, false, 0);
        }
    }

    if (a->pt_xrem == 0) {
        a->pt_x = a->pt_x0;
        a->pt_xrem = a->map_cnt;
        a->pt_y += a->pt_ystep;
        if (a->pt_mode == 2) {
            a->pt_sx = a->pt_sx0;
            a->pt_sy += a->pt_ystep;
        }
        if (a->pt_yrem == 0) {
            a->pt_active = false;
            a->curx = a->pt_x0 & 0x0FFF;
            a->cury = a->pt_y & 0x0FFF;
        } else {
            a->pt_yrem--;
        }
    } else {
        a->pt_x += a->pt_xstep;
        if (a->pt_mode == 2) {
            a->pt_sx += a->pt_xstep;
        }
        a->pt_xrem--;
    }
}

static void s3_pix_trans_unit(S3VGAState *s, uint32_t uval, int unit)
{
    S3AccelState *a = &s->acc;
    if (!a->pt_active) {
        return;
    }

    int start_y = a->pt_y;
    bool byte_swap = (a->pt_cmd & 0x1000) != 0;

    if (a->pt_mono) {
        /* S3 monochrome CPU data:
         *   CMD[12]=1 (byte swap / x86 LE byte order): byte0, byte1[, byte2, byte3], MSB-first per byte
         *   CMD[12]=0 (big-endian byte order):         high byte first, MSB-first per byte */
        for (int bi = 0; bi < unit && a->pt_active; bi++) {
            int src_byte = byte_swap ? bi : (unit - 1 - bi);
            uint8_t b = (uval >> (src_byte * 8)) & 0xFF;
            for (int bit = 7; bit >= 0 && a->pt_active; bit--) {
                int on = (b >> bit) & 1;
                s3_pt_emit_pixel(s, on ? a->forecolor : a->backcolor, on != 0);
                /* End of scanline discards remaining padding bits in current transfer unit
                 * (not for pt_mode==1 line mode, which advances y per Bresenham step). */
                if (a->pt_mode != 1 && a->pt_y != start_y) {
                    return;
                }
            }
        }
    } else {
        int bpp = s3_bpp_bytes(s);
        if (bpp == 1) {
            for (int i = 0; i < unit && a->pt_active; i++) {
                s3_pt_emit_pixel(s, (uval >> (i * 8)) & 0xFF, true);
                if (a->pt_mode != 1 && a->pt_y != start_y) {
                    return;
                }
            }
        } else if (bpp == 2) {
            int count = (unit >= 4) ? 2 : 1;
            for (int i = 0; i < count && a->pt_active; i++) {
                s3_pt_emit_pixel(s, (uval >> (i * 16)) & 0xFFFF, true);
                if (a->pt_mode != 1 && a->pt_y != start_y) {
                    return;
                }
            }
        } else {
            if (unit == 2) {
                /* 32bpp over 16-bit I/O bus: combine low16 + high16 into one 32-bit pixel */
                if (!a->pt_half) {
                    a->pt_lo16 = (uint16_t)(uval & 0xFFFF);
                    a->pt_half = true;
                } else {
                    a->pt_half = false;
                    s3_pt_emit_pixel(s, ((uval & 0xFFFF) << 16) | a->pt_lo16, true);
                }
            } else {
                a->pt_half = false;
                s3_pt_emit_pixel(s, uval, true);
            }
        }
    }
}

static uint32_t s3_pt_read_next_px(S3VGAState *s, int bpp, bool *row_ended)
{
    S3AccelState *a = &s->acc;
    if (!a->pt_active || !a->pt_is_read) {
        return 0;
    }
    uint32_t dmask = s3_depth_mask(s);
    uint32_t px = s3_vram_read_px(s, a->pt_x & 0x7FF, a->pt_y & 0x7FF, bpp) &
                  a->readmask & dmask;
    if (a->pt_xrem == 0) {
        *row_ended = true;
        a->pt_x = a->pt_x0;
        a->pt_xrem = a->map_cnt;
        a->pt_y += a->pt_ystep;
        if (a->pt_yrem == 0) {
            a->pt_active = false;
            a->pt_is_read = false;
            a->curx = a->pt_x0 & 0x0FFF;
            a->cury = a->pt_y & 0x0FFF;
        } else {
            a->pt_yrem--;
        }
    } else {
        a->pt_x += a->pt_xstep;
        a->pt_xrem--;
    }
    return px;
}

static uint32_t s3_pix_trans_read(S3VGAState *s, int bytes)
{
    S3AccelState *a = &s->acc;
    /* Drain buffered high-16 bits of last 32bpp pixel even if pt_active already cleared */
    if (bytes == 2 && a->pt_half) {
        a->pt_half = false;
        return a->pt_lo16;
    }
    if (!a->pt_active || !a->pt_is_read) {
        return 0;
    }
    int bpp = s3_bpp_bytes(s);
    uint32_t out = 0;
    bool row_ended = false;
    if (bpp == 1) {
        for (int i = 0; i < bytes && a->pt_active && !row_ended; i++) {
            out |= (s3_pt_read_next_px(s, 1, &row_ended) & 0xFF) << (i * 8);
        }
    } else if (bpp == 2) {
        int count = (bytes >= 4) ? 2 : 1;
        for (int i = 0; i < count && a->pt_active && !row_ended; i++) {
            out |= (s3_pt_read_next_px(s, 2, &row_ended) & 0xFFFF) << (i * 16);
        }
    } else {
        if (bytes == 2) {
            uint32_t px = s3_pt_read_next_px(s, bpp, &row_ended);
            a->pt_lo16 = (uint16_t)(px >> 16);
            a->pt_half = true;
            out = px & 0xFFFF;
        } else {
            out = s3_pt_read_next_px(s, bpp, &row_ended);
        }
    }
    return out;
}

static void s3_pix_trans_write(S3VGAState *s, uint32_t val, int bytes)
{
    S3AccelState *a = &s->acc;
    if (!a->pt_active) {
        return;
    }

    int bus_size = (a->pt_cmd >> 9) & 3; /* 0=8bit, 1=16bit, 2=32bit */
    int unit;
    if (bus_size == 0) {
        unit = 1;
    } else if (bus_size == 1) {
        unit = (bytes >= 2) ? 2 : 1;
    } else {
        unit = bytes;
    }

    /* Split wider MMIO writes (e.g. 32-bit STOSD in 16-bit bus_size mode) into
     * sequential bus_size transfer units so scanline padding only discards the
     * remainder of each unit, never the next scanline's word. */
    for (int off = 0; off < bytes && a->pt_active; off += unit) {
        uint32_t mask = (unit >= 4) ? 0xFFFFFFFFU : ((1U << (unit * 8)) - 1U);
        s3_pix_trans_unit(s, (val >> (off * 8)) & mask, unit);
    }
}

static void s3_exec_line(S3VGAState *s, uint16_t cmd)
{
    S3AccelState *a = &s->acc;
    int x = (int16_t)(a->curx & 0x0FFF);
    int y = (int16_t)(a->cury & 0x0FFF);
    if (x & 0x800) x |= ~0xFFF;
    if (y & 0x800) y |= ~0xFFF;

    bool draw = ((cmd & 0x0010) != 0) && ((cmd & 0x0001) != 0);
    bool last_off = (cmd & 0x0004) != 0;
    int count = a->map_cnt + (last_off ? 0 : 1);

    if (cmd & 0x0008) {
        /* Radial line */
        int oct = (cmd >> 5) & 7;
        static const int dx_tbl[8] = {  1,  1,  0, -1, -1, -1,  0,  1 };
        static const int dy_tbl[8] = {  0, -1, -1, -1,  0,  1,  1,  1 };
        int dx = dx_tbl[oct], dy = dy_tbl[oct];
        for (int i = 0; i < count; i++) {
            if (draw) {
                s3_plot_pixel(s, x, y, a->forecolor, true, false, 0);
            }
            x += dx;
            y += dy;
        }
    } else {
        /* Bresenham line: 0x8AE8 = DESTY_AXSTP (axial), 0x8EE8 = DESTX_DIASTP (diagonal) */
        int incx = (cmd & 0x0020) ? 1 : -1;
        int incy = (cmd & 0x0080) ? 1 : -1;
        bool ymaj = (cmd & 0x0040) != 0;
        int err   = (int16_t)(a->err_term << 2) >> 2;
        int axial = (int16_t)(a->desty << 2) >> 2;
        int diag  = (int16_t)(a->destx << 2) >> 2;

        for (int i = 0; i < count; i++) {
            if (draw) {
                s3_plot_pixel(s, x, y, a->forecolor, true, false, 0);
            }
            if (err >= 0) {
                err += diag;
                x += incx;
                y += incy;
            } else {
                err += axial;
                if (ymaj) {
                    y += incy;
                } else {
                    x += incx;
                }
            }
        }
        a->err_term = err & 0x3FFF;
    }

    a->curx = x & 0x0FFF;
    a->cury = y & 0x0FFF;
}

static void s3_exec_ssv(S3VGAState *s, uint8_t ssv)
{
    S3AccelState *a = &s->acc;
    int len = ssv & 0x0F;
    bool draw = ((ssv & 0x10) != 0) && ((a->cur_cmd & 0x0001) != 0);
    int oct = (ssv >> 5) & 7;
    static const int dx_tbl[8] = {  1,  1,  0, -1, -1, -1,  0,  1 };
    static const int dy_tbl[8] = {  0, -1, -1, -1,  0,  1,  1,  1 };
    int x = s3_sext12(a->curx), y = s3_sext12(a->cury);
    for (int i = 0; i < len; i++) {
        if (draw) {
            s3_plot_pixel(s, x, y, a->forecolor, true, false, 0);
        }
        x += dx_tbl[oct];
        y += dy_tbl[oct];
    }
    a->curx = x & 0x0FFF;
    a->cury = y & 0x0FFF;
}

static void s3_exec_cmd(S3VGAState *s, uint16_t cmd)
{
    S3AccelState *a = &s->acc;
    a->cur_cmd = cmd;
    a->pt_active = false;
    a->pt_is_read = false;
    a->pt_half = false;
    a->pt_mode = 0;
    if (s3_color_depth_code(s) == 3 && !(a->control1 & 0x0200)) {
        a->control1 &= ~0x0010; /* Reset 32bpp low/high dual-write toggle (matches s3_accel.sv) */
    }

    int op = (cmd >> 13) & 7;
    int incx = (cmd & 0x0020) ? 1 : -1;
    int incy = (cmd & 0x0080) ? 1 : -1;
    int w = a->map_cnt + 1;
    int h = a->mip_cnt + 1;
    bool draw = ((cmd & 0x0010) != 0) && ((cmd & 0x0001) != 0);
    bool wait_cpu = (cmd & 0x0100) != 0;
    int mix_sel = (a->pix_cntl >> 6) & 3;
    int cx0 = s3_sext12(a->curx);
    int cy0 = s3_sext12(a->cury);
    int dx0 = s3_sext12(a->destx);
    int dy0 = s3_sext12(a->desty);

    switch (op) {
    case 1: /* CMD_LINE (0x2000) */
    case 5: /* CMD_LINEAF (0xA000, area-fill line) */
        if (wait_cpu) {
            int count = a->map_cnt + ((cmd & 0x0004) ? 0 : 1);
            if (count > 0) {
                static const int dx_tbl[8] = {  1,  1,  0, -1, -1, -1,  0,  1 };
                static const int dy_tbl[8] = {  0, -1, -1, -1,  0,  1,  1,  1 };
                int oct = (cmd >> 5) & 7;
                a->pt_active      = true;
                a->pt_is_read     = false;
                a->pt_mode        = 1;
                a->pt_cmd         = cmd;
                a->pt_x           = cx0;
                a->pt_y           = cy0;
                a->pt_x0          = cx0;
                a->pt_xrem        = count - 1;
                a->pt_yrem        = 0;
                a->pt_xstep       = incx;
                a->pt_ystep       = incy;
                a->pt_line_radial = (cmd & 0x0008) != 0;
                a->pt_line_dx     = dx_tbl[oct];
                a->pt_line_dy     = dy_tbl[oct];
                a->pt_line_ymaj   = (cmd & 0x0040) != 0;
                a->pt_line_err    = (int16_t)(a->err_term << 2) >> 2;
                a->pt_line_axial  = (int16_t)(a->desty << 2) >> 2;
                a->pt_line_diag   = (int16_t)(a->destx << 2) >> 2;
                a->pt_mono        = (mix_sel == 2);
            }
        } else {
            s3_exec_line(s, cmd);
        }
        break;

    case 2: /* CMD_RECT (0x4000) */
    case 4: /* CMD_RECTV2 (0x8000, Y-major rect fill) */
        if (wait_cpu) {
            a->pt_active  = true;
            a->pt_is_read = (cmd & 0x0001) == 0;
            a->pt_mode    = 0;
            a->pt_cmd     = cmd;
            a->pt_x0      = cx0;
            a->pt_x       = cx0;
            a->pt_y       = cy0;
            a->pt_xrem    = a->map_cnt;
            a->pt_yrem    = a->mip_cnt;
            a->pt_xstep   = incx;
            a->pt_ystep   = incy;
            a->pt_mono    = (mix_sel == 2);
            a->pt_half    = false;
        } else {
            /* Real 8514/A & S3: CMD[2] only applies to CMD_LINE, never CMD_RECT;
             * CUR_X remains at starting X, CUR_Y advances by h * incy. */
            int y = cy0;
            for (int r = 0; r < h; r++) {
                int x = cx0;
                for (int c = 0; c < w; c++) {
                    if (draw) {
                        s3_plot_pixel(s, x, y, a->forecolor, true, false, 0);
                    }
                    x += incx;
                }
                y += incy;
            }
            a->curx = cx0 & 0x0FFF;
            a->cury = y & 0x0FFF;
        }
        break;

    case 3: /* CMD_POLY (0x6000) — S3 Polygon / Trapezoid Solid Scanline Fill */
    {
        int x1 = cx0;
        int y1 = cy0;
        int x2 = dx0;
        int y2 = dy0;
        if (y1 <= y2) {
            int dy = y2 - y1;
            int xl = x1;
            for (int y = y1; y <= y2; y++) {
                int xr = (dy > 0) ? (x1 + ((x2 - x1) * (y - y1)) / dy) : x2;
                int lo = MIN(xl, xr);
                int hi = MAX(xl, xr);
                if (draw) {
                    for (int x = lo; x <= hi; x++) {
                        s3_plot_pixel(s, x, y, a->forecolor, true, false, 0);
                    }
                }
                xl = xr;
            }
            a->curx = x2 & 0x0FFF;
            a->cury = y2 & 0x0FFF;
        }
        break;
    }

    case 6: /* CMD_BITBLT (0xC000) */
        if (wait_cpu) {
            a->pt_active  = true;
            a->pt_is_read = false;
            a->pt_mode    = 2;
            a->pt_cmd     = cmd;
            a->pt_x0      = dx0;
            a->pt_x       = dx0;
            a->pt_y       = dy0;
            a->pt_sx0     = cx0;
            a->pt_sx      = cx0;
            a->pt_sy      = cy0;
            a->pt_xrem    = a->map_cnt;
            a->pt_yrem    = a->mip_cnt;
            a->pt_xstep   = incx;
            a->pt_ystep   = incy;
            a->pt_mono    = (mix_sel == 2);
            a->pt_half    = false;
        } else {
            int bpp = s3_bpp_bytes(s);
            uint32_t dmask = s3_depth_mask(s);
            int sy = cy0;
            int dy = dy0;
            for (int r = 0; r < h; r++) {
                int sx = cx0;
                int dx = dx0;
                for (int c = 0; c < w; c++) {
                    if (draw) {
                        uint32_t spx = s3_vram_read_px(s, sx & 0x7FF, sy & 0x7FF, bpp) & dmask;
                        if (mix_sel == 3) {
                            bool fore = ((spx & (a->readmask & dmask)) != 0);
                            s3_plot_pixel(s, dx, dy, spx, fore, true, spx);
                        } else {
                            s3_plot_pixel(s, dx, dy, spx, true, true, spx);
                        }
                    }
                    sx += incx;
                    dx += incx;
                }
                sy += incy;
                dy += incy;
            }
        }
        break;

    case 7: /* CMD_PATBLT (0xE000) */
        if (wait_cpu) {
            a->pt_active  = true;
            a->pt_is_read = false;
            a->pt_mode    = 3;
            a->pt_cmd     = cmd;
            a->pt_x0      = dx0;
            a->pt_x       = dx0;
            a->pt_y       = dy0;
            a->pt_sx0     = cx0;
            a->pt_sx      = cx0;
            a->pt_sy      = cy0;
            a->pt_xrem    = a->map_cnt;
            a->pt_yrem    = a->mip_cnt;
            a->pt_xstep   = incx;
            a->pt_ystep   = incy;
            a->pt_mono    = (mix_sel == 2);
            a->pt_half    = false;
        } else {
            int bpp = s3_bpp_bytes(s);
            uint32_t dmask = s3_depth_mask(s);
            int dy = dy0;
            for (int r = 0; r < h; r++) {
                int dx = dx0;
                int py = (cy0 + (dy & 7)) & 0x7FF;
                for (int c = 0; c < w; c++) {
                    if (draw) {
                        int px = (cx0 + (dx & 7)) & 0x7FF;
                        uint32_t spx = s3_vram_read_px(s, px, py, bpp) & dmask;
                        if (mix_sel == 3) {
                            bool fore = ((spx & (a->readmask & dmask)) != 0);
                            s3_plot_pixel(s, dx, dy, spx, fore, true, spx);
                        } else {
                            s3_plot_pixel(s, dx, dy, spx, true, true, spx);
                        }
                    }
                    dx += incx;
                }
                dy += incy;
            }
        }
        break;

    default:
        break;
    }
    a->subsys_stat |= 0x02; /* GE idle latch */
}

static uint32_t s3_set_dual_reg(S3VGAState *s, uint32_t cur, uint32_t val, int size)
{
    int depth = s3_color_depth_code(s);
    if (size == 4) {
        return val;
    }
    if (depth == 3 && !(s->acc.control1 & 0x0200)) {
        /* Trio64/Vision864 32bpp alternating low/high 16-bit write */
        if (s->acc.control1 & 0x0010) {
            cur = (cur & 0x0000FFFF) | ((val & 0xFFFF) << 16);
        } else {
            cur = (cur & 0xFFFF0000) | (val & 0xFFFF);
        }
        s->acc.control1 ^= 0x0010;
        return cur;
    }
    if (size == 1) {
        return (cur & ~0xFFU) | (val & 0xFF);
    }
    return (cur & ~0xFFFFU) | (val & 0xFFFF);
}

static inline uint32_t s3_write_u32_partial(uint32_t cur, uint16_t addr, uint32_t val, int size)
{
    if (size >= 4) {
        return val;
    }
    int shift = (addr & 3) * 8;
    uint32_t mask = (size == 2) ? 0xFFFFU : 0xFFU;
    return (cur & ~(mask << shift)) | ((val & mask) << shift);
}

static inline uint16_t s3_write_u16_partial(uint16_t cur, uint16_t addr, uint32_t val, int size, uint16_t reg_mask)
{
    if (size >= 2) {
        return (uint16_t)(val & reg_mask);
    }
    int shift = (addr & 1) * 8;
    uint16_t res = (uint16_t)((cur & ~(0xFFU << shift)) | ((val & 0xFFU) << shift));
    return res & reg_mask;
}

static uint32_t s3_accel_read(S3VGAState *s, uint16_t addr, int size, bool is_mmio)
{
    S3AccelState *a = &s->acc;

    /* Screen-to-CPU PIX_TRANS reads: 0x0000..0x7FFF (MMIO only!) or 0xE2E8/0xE2EA */
    if ((is_mmio && addr < 0x8000) || (addr & 0xFFFC) == 0xE2E8) {
        return s3_pix_trans_read(s, size);
    }

    uint16_t base = addr & 0xFFFC;
    uint32_t val = 0;

    switch (base) {
    case 0x42E8:
    case 0x8504:
        /* SUBSYS_STAT: bit0=VBL, bit1=GE idle, bit7=8-plane */
        if (s->vga.retrace && (s->vga.retrace(&s->vga) & 0x08)) {
            a->subsys_stat |= 0x01;
        }
        val = (a->subsys_stat & 0x0F) | 0x80;
        break;
    case 0x4AE8:
    case 0x850C: val = a->advfunc_cntl; break;
    case 0x8100: val = (uint32_t)a->cury | ((uint32_t)a->curx << 16); break;
    case 0x8108: val = (uint32_t)a->desty | ((uint32_t)a->destx << 16); break;
    case 0x8110: val = (uint16_t)a->err_term; break;
    case 0x8118:
    case 0x9AE8:
        /* GP_STAT: AE=1 (0x0400), DATA_AVAIL=bit8 (0x0100) during Screen-to-CPU PIX_TRANS readback */
        val = 0x0400 | (((a->pt_active && a->pt_is_read) || a->pt_half) ? 0x0100 : 0);
        break;
    case 0x8148: val = (uint32_t)a->mip_cnt | ((uint32_t)a->map_cnt << 16); break;
    case 0x81EC: val = 0x00007000; break;
    case 0x82E8: val = a->cury; break;
    case 0x86E8: val = a->curx; break;
    case 0x8AE8: val = a->desty; break;
    case 0x8EE8: val = a->destx; break;
    case 0x92E8: val = (uint16_t)a->err_term; break;
    case 0x96E8: val = a->map_cnt; break;
    case 0xBEE8:
        switch (a->read_sel & 0x0F) {
        case 0: val = a->mip_cnt; break;
        case 1: val = a->clip_y1; break;
        case 2: val = a->clip_x1; break;
        case 3: val = a->clip_y2; break;
        case 4: val = a->clip_x2; break;
        case 5: val = a->pix_cntl; break;
        case 6: val = a->control1; break;
        case 7: val = a->curx; break;
        case 8: val = a->cury; break;
        case 10: val = a->control2; break;
        default: val = 0; break;
        }
        a->read_sel = (a->read_sel + 1) & 0x0F;
        break;
    default:
        val = 0;
        break;
    }

    if ((addr & 3) != 0) {
        val >>= ((addr & 3) * 8);
    }
    return val;
}

static void s3_accel_write(S3VGAState *s, uint16_t addr, uint32_t val, int size, bool is_mmio)
{
    S3AccelState *a = &s->acc;

    /* PIX_TRANS: 0x0000..0x7FFF in MMIO only, or 0xE2E8/0xE2EA I/O & MMIO */
    if ((is_mmio && addr < 0x8000) || (addr & 0xFFFC) == 0xE2E8) {
        s3_pix_trans_write(s, val, size);
        return;
    }

    /* Packed MMIO (0x8100..0x814C) + New MMIO 0x8504/0x850C */
    switch (addr & 0xFFFC) {
    case 0x42E8:
    case 0x8504:
        a->subsys_stat &= ~(uint8_t)(val & 0x0F);
        if (val & 0x8000) {
            a->pt_active = false;
            a->pt_is_read = false;
            a->pt_half = false;
        }
        return;
    case 0x4AE8:
    case 0x850C:
        a->advfunc_cntl = s3_write_u16_partial(a->advfunc_cntl, addr, val, size, 0xFFFF);
        return;
    case 0x8100:
        if (size == 4) {
            a->cury = val & 0x0FFF;
            a->curx = (val >> 16) & 0x0FFF;
        } else if ((addr & 2) == 0) {
            a->cury = s3_write_u16_partial(a->cury, addr, val, size, 0x0FFF);
        } else {
            a->curx = s3_write_u16_partial(a->curx, addr, val, size, 0x0FFF);
        }
        return;
    case 0x8108:
        if (size == 4) {
            a->desty = val & 0x3FFF;
            a->destx = (val >> 16) & 0x3FFF;
        } else if ((addr & 2) == 0) {
            a->desty = s3_write_u16_partial(a->desty, addr, val, size, 0x3FFF);
        } else {
            a->destx = s3_write_u16_partial(a->destx, addr, val, size, 0x3FFF);
        }
        return;
    case 0x8110:
        a->err_term = s3_write_u16_partial((uint16_t)a->err_term, addr, val, size, 0x3FFF);
        return;
    case 0x8118:
        if (size == 1 && (addr & 1) == 0) {
            a->cur_cmd = (a->cur_cmd & 0xFF00) | (val & 0xFF);
        } else if (size == 1 && (addr & 1) == 1) {
            s3_exec_cmd(s, (a->cur_cmd & 0x00FF) | ((val & 0xFF) << 8));
        } else {
            s3_exec_cmd(s, val & 0xFFFF);
        }
        return;
    case 0x811C: /* Packed MMIO SHORT_STROKE */
        if (size >= 2) {
            if (a->cur_cmd & 0x1000) {
                s3_exec_ssv(s, val & 0xFF);
                s3_exec_ssv(s, (val >> 8) & 0xFF);
            } else {
                s3_exec_ssv(s, (val >> 8) & 0xFF);
                s3_exec_ssv(s, val & 0xFF);
            }
        } else {
            s3_exec_ssv(s, val & 0xFF);
        }
        return;
    case 0x8120: a->backcolor     = s3_write_u32_partial(a->backcolor, addr, val, size); return;
    case 0x8124: a->forecolor     = s3_write_u32_partial(a->forecolor, addr, val, size); return;
    case 0x8128: a->writemask     = s3_write_u32_partial(a->writemask, addr, val, size); return;
    case 0x812C: a->readmask      = s3_write_u32_partial(a->readmask, addr, val, size); return;
    case 0x8130: a->color_compare = s3_write_u32_partial(a->color_compare, addr, val, size); return;
    case 0x8134:
        if (size == 4) {
            a->backmix = val & 0xFFFF;
            a->foremix = (val >> 16) & 0xFFFF;
        } else if ((addr & 2) == 0) {
            a->backmix = s3_write_u16_partial(a->backmix, addr, val, size, 0xFFFF);
        } else {
            a->foremix = s3_write_u16_partial(a->foremix, addr, val, size, 0xFFFF);
        }
        return;
    case 0x8138:
        if (size == 4) {
            a->clip_y1 = val & 0x0FFF;
            a->clip_x1 = (val >> 16) & 0x0FFF;
        } else if ((addr & 2) == 0) {
            a->clip_y1 = s3_write_u16_partial(a->clip_y1, addr, val, size, 0x0FFF);
        } else {
            a->clip_x1 = s3_write_u16_partial(a->clip_x1, addr, val, size, 0x0FFF);
        }
        return;
    case 0x813C:
        if (size == 4) {
            a->clip_y2 = val & 0x0FFF;
            a->clip_x2 = (val >> 16) & 0x0FFF;
        } else if ((addr & 2) == 0) {
            a->clip_y2 = s3_write_u16_partial(a->clip_y2, addr, val, size, 0x0FFF);
        } else {
            a->clip_x2 = s3_write_u16_partial(a->clip_x2, addr, val, size, 0x0FFF);
        }
        return;
    case 0x8140:
        if (size == 4) {
            a->pix_cntl = val & 0x0FFF;
            a->control2 = (val >> 16) & 0x0FFF;
        } else if ((addr & 2) == 0) {
            a->pix_cntl = s3_write_u16_partial(a->pix_cntl, addr, val, size, 0x0FFF);
        } else {
            a->control2 = s3_write_u16_partial(a->control2, addr, val, size, 0x0FFF);
        }
        return;
    case 0x8144:
        if (size == 4) {
            a->control1 = val & 0x0FFF;
            a->read_sel = (val >> 16) & 0x0F;
        } else if ((addr & 2) == 0) {
            a->control1 = s3_write_u16_partial(a->control1, addr, val, size, 0x0FFF);
        } else {
            a->read_sel = val & 0x0F;
        }
        return;
    case 0x8148:
        if (size == 4) {
            a->mip_cnt = val & 0x0FFF;
            a->map_cnt = (val >> 16) & 0x0FFF;
        } else if ((addr & 2) == 0) {
            a->mip_cnt = s3_write_u16_partial(a->mip_cnt, addr, val, size, 0x0FFF);
        } else {
            a->map_cnt = s3_write_u16_partial(a->map_cnt, addr, val, size, 0x0FFF);
        }
        return;
    default:
        break;
    }

    /* Classic 8514/A ports & MMIO mirrors (0x82E8..0xBEE8) */
    switch (addr & 0xFFFC) {
    case 0x82E8: a->cury     = s3_write_u16_partial(a->cury, addr, val, size, 0x0FFF); break;
    case 0x86E8: a->curx     = s3_write_u16_partial(a->curx, addr, val, size, 0x0FFF); break;
    case 0x8AE8: a->desty    = s3_write_u16_partial(a->desty, addr, val, size, 0x3FFF); break;
    case 0x8EE8: a->destx    = s3_write_u16_partial(a->destx, addr, val, size, 0x3FFF); break;
    case 0x92E8: a->err_term = s3_write_u16_partial((uint16_t)a->err_term, addr, val, size, 0x3FFF); break;
    case 0x96E8: a->map_cnt  = s3_write_u16_partial(a->map_cnt, addr, val, size, 0x0FFF); break;
    case 0x9AE8:
        if (size == 1 && (addr & 1) == 0) {
            a->cur_cmd = (a->cur_cmd & 0xFF00) | (val & 0xFF);
        } else if (size == 1 && (addr & 1) == 1) {
            s3_exec_cmd(s, (a->cur_cmd & 0x00FF) | ((val & 0xFF) << 8));
        } else {
            s3_exec_cmd(s, val & 0xFFFF);
        }
        break;
    case 0x9EE8:
        if (size >= 2) {
            if (a->cur_cmd & 0x1000) {
                s3_exec_ssv(s, val & 0xFF);
                s3_exec_ssv(s, (val >> 8) & 0xFF);
            } else {
                s3_exec_ssv(s, (val >> 8) & 0xFF);
                s3_exec_ssv(s, val & 0xFF);
            }
        } else {
            s3_exec_ssv(s, val & 0xFF);
        }
        break;
    case 0xA2E8: a->backcolor     = s3_set_dual_reg(s, a->backcolor, val, size); break;
    case 0xA6E8: a->forecolor     = s3_set_dual_reg(s, a->forecolor, val, size); break;
    case 0xAAE8: a->writemask     = s3_set_dual_reg(s, a->writemask, val, size); break;
    case 0xAEE8: a->readmask      = s3_set_dual_reg(s, a->readmask, val, size); break;
    case 0xB2E8: a->color_compare = s3_set_dual_reg(s, a->color_compare, val, size); break;
    case 0xB6E8: a->backmix       = s3_write_u16_partial(a->backmix, addr, val, size, 0xFFFF); break;
    case 0xBAE8: a->foremix       = s3_write_u16_partial(a->foremix, addr, val, size, 0xFFFF); break;
    case 0xBEE8:
        switch ((val >> 12) & 0x0F) {
        case 0x0: a->mip_cnt  = val & 0x0FFF; break;
        case 0x1: a->clip_y1  = val & 0x0FFF; break;
        case 0x2: a->clip_x1  = val & 0x0FFF; break;
        case 0x3: a->clip_y2  = val & 0x0FFF; break;
        case 0x4: a->clip_x2  = val & 0x0FFF; break;
        case 0xA: a->pix_cntl = val & 0x0FFF; break;
        case 0xD: a->control2 = val & 0x0FFF; break;
        case 0xE: a->control1 = val & 0x0FFF; break;
        case 0xF: a->read_sel = val & 0x000F; break;
        default: break;
        }
        break;
    default:
        break;
    }
}

/* ============================================================================
 * LFB Dynamic Remapping (CR58/CR59/CR5A)
 * ============================================================================ */

static void s3_update_lfb_mapping(S3VGAState *s)
{
    uint8_t cr58 = s->cr_ext[0x58 - 0x30];
    uint8_t cr59 = s->cr_ext[0x59 - 0x30];
    uint8_t cr5a = s->cr_ext[0x5A - 0x30];
    bool en = (cr58 & 0x10) != 0;
    bool new_mmio = s3_new_mmio_en(s);
    hwaddr target = ((hwaddr)cr59 << 24) | ((hwaddr)(cr5a & 0xC0) << 16);
    hwaddr bar0_addr = pci_get_bar_addr(&s->dev, 0);

    /* Gate BAR0+16MB New MMIO on CR53[3] */
    memory_region_set_enabled(&s->bar0_new_mmio, new_mmio);

    /* Custom LFB alias if CR58[4]=1 moves LFB outside PCI BAR0 */
    bool need_custom_lfb = en && target >= 0x01000000 && target != bar0_addr;
    if (!need_custom_lfb) {
        if (s->custom_lfb_mapped) {
            memory_region_del_subregion(pci_address_space(&s->dev), &s->custom_lfb);
            s->custom_lfb_mapped = false;
        }
    } else if (!s->custom_lfb_mapped || s->custom_lfb_addr != target) {
        if (s->custom_lfb_mapped) {
            memory_region_del_subregion(pci_address_space(&s->dev), &s->custom_lfb);
            s->custom_lfb_mapped = false;
        }
        memory_region_add_subregion_overlap(pci_address_space(&s->dev), target,
                                            &s->custom_lfb, 1);
        s->custom_lfb_addr = target;
        s->custom_lfb_mapped = true;
    }

    /* Custom New MMIO alias at target + 16 MB (matching z486 main_memory.sv) */
    hwaddr mmio_target = target + 0x01000000;
    bool need_custom_mmio = new_mmio && need_custom_lfb;
    if (!need_custom_mmio) {
        if (s->custom_new_mmio_mapped) {
            memory_region_del_subregion(pci_address_space(&s->dev), &s->custom_new_mmio);
            s->custom_new_mmio_mapped = false;
        }
    } else if (!s->custom_new_mmio_mapped || s->custom_new_mmio_addr != mmio_target) {
        if (s->custom_new_mmio_mapped) {
            memory_region_del_subregion(pci_address_space(&s->dev), &s->custom_new_mmio);
            s->custom_new_mmio_mapped = false;
        }
        memory_region_add_subregion_overlap(pci_address_space(&s->dev), mmio_target,
                                            &s->custom_new_mmio, 1);
        s->custom_new_mmio_addr = mmio_target;
        s->custom_new_mmio_mapped = true;
    }
}

/* ============================================================================
 * S3 Extended VGA I/O (0x3B0..0x3DF)
 * ============================================================================ */

static uint32_t s3_crtc_read(S3VGAState *s, uint32_t port, uint8_t idx)
{
    VGACommonState *v = &s->vga;
    if (idx < 0x19) {
        return vga_ioport_read(v, port);
    }
    switch (idx) {
    case 0x24:
    case 0x26:
        return (v->ar_flip_flop ? 0x80 : 0x00) | (v->ar_index & 0x3F);
    case 0x2D: return 0x88;
    case 0x2E: return s->is_trio64 ? 0x11 : 0xC0;
    case 0x2F: return 0x00;
    case 0x30: return s->is_trio64 ? 0xE1 : 0xC0;
    case 0x31:
        return (s->cr_ext[0x31 - 0x30] & 0xCF) | ((s->start_hi & 0x03) << 4);
    case 0x35: return (s->cr_ext[0x35 - 0x30] & 0xF0) | (s->s3_bank & 0x0F);
    case 0x38: return s->cr_lock1;
    case 0x39: return s->cr_lock2;
    case 0x45:
        s->hgc_fpos = 0;
        s->hgc_bpos = 0;
        return s->cr_ext[0x45 - 0x30] | 0xA0;
    case 0x46: return (s->hgc_orgx >> 8) & 0x07;
    case 0x47: return s->hgc_orgx & 0xFF;
    case 0x48: return (s->hgc_orgy >> 8) & 0x07;
    case 0x49: return s->hgc_orgy & 0xFF;
    case 0x4A: {
        uint8_t out = (s->hgc_fore >> (s->hgc_fpos * 8)) & 0xFF;
        s->hgc_fpos = (s->hgc_fpos >= 2) ? 0 : (s->hgc_fpos + 1);
        return out;
    }
    case 0x4B: {
        uint8_t out = (s->hgc_back >> (s->hgc_bpos * 8)) & 0xFF;
        s->hgc_bpos = (s->hgc_bpos >= 2) ? 0 : (s->hgc_bpos + 1);
        return out;
    }
    case 0x4C: return (s->hgc_startaddr >> 8) & 0x0F;
    case 0x4D: return s->hgc_startaddr & 0xFF;
    case 0x4E: return s->hgc_posx & 0x3F;
    case 0x4F: return s->hgc_posy & 0x3F;
    case 0x51:
        return (s->cr_ext[0x51 - 0x30] & 0xC0) |
               ((s->offset_hi & 0x03) << 4) |
               ((s->s3_bank & 0x30) >> 2) |
               (s->start_hi & 0x03);
    case 0x69: return s->start_hi & 0x0F;
    case 0x6A: return s->s3_bank & 0x7F;
    default:
        if (idx >= 0x30 && idx <= 0x6F) {
            return s->cr_ext[idx - 0x30];
        }
        return 0;
    }
}

static void s3_update_retrace_freq(S3VGAState *s)
{
    VGACommonState *v = &s->vga;
    /* In SVGA modes, S3 uses its programmable PLL (40/50/65+ MHz) rather than
     * the 25/28 MHz VGA crystal table in vga_precise_update_retrace_info().
     * Lock precise VBlank cadence to 60 Hz in SVGA, and 0 (crystal-derived
     * 70 Hz) in standard VGA text / Mode 13h. */
    v->retrace_info.precise.freq = s3_svga_active(s) ? 60 : 0;
    if (v->update_retrace_info) {
        v->update_retrace_info(v);
    }
}

static void s3_crtc_write(S3VGAState *s, uint32_t port, uint8_t idx, uint8_t val)
{
    VGACommonState *v = &s->vga;
    if (idx < 0x19) {
        vga_ioport_write(v, port, val);
        return;
    }
    if (idx == 0x38) {
        s->cr_lock1 = val;
        return;
    }
    if (idx == 0x39) {
        s->cr_lock2 = val;
        return;
    }
    if (idx < 0x31 || idx > 0x6F) {
        return;
    }
    if (idx == 0x6A) {
        /* CR6A (Extended System Control 4 / 64KB bank select) is unlocked
         * unconditionally to match DOSBox svga_s3 fast bank switching. */
    } else if (idx <= 0x3F && !s3_u1(s)) {
        return;
    } else if (idx >= 0x40 && !s3_u2(s)) {
        return;
    }

    s->cr_ext[idx - 0x30] = val;

    switch (idx) {
    case 0x31:
        s->start_hi = (s->start_hi & 0x0C) | ((val >> 4) & 0x03);
        s3_update_retrace_freq(s);
        break;
    case 0x35:
        s->s3_bank = (s->s3_bank & 0x70) | (val & 0x0F);
        break;
    case 0x45:
        s->hgc_dirty = true;
        break;
    case 0x46:
        s->hgc_orgx = (s->hgc_orgx & 0x00FF) | ((val & 0x07) << 8);
        s->hgc_dirty = true;
        break;
    case 0x47:
        s->hgc_orgx = (s->hgc_orgx & 0x0700) | val;
        s->hgc_dirty = true;
        break;
    case 0x48:
        s->hgc_orgy = (s->hgc_orgy & 0x00FF) | ((val & 0x07) << 8);
        s->hgc_dirty = true;
        break;
    case 0x49:
        s->hgc_orgy = (s->hgc_orgy & 0x0700) | val;
        s->hgc_dirty = true;
        break;
    case 0x4A:
        if (s->hgc_fpos == 0)      s->hgc_fore = (s->hgc_fore & 0xFFFF00) | val;
        else if (s->hgc_fpos == 1) s->hgc_fore = (s->hgc_fore & 0xFF00FF) | ((uint32_t)val << 8);
        else                       s->hgc_fore = (s->hgc_fore & 0x00FFFF) | ((uint32_t)val << 16);
        s->hgc_fpos = (s->hgc_fpos >= 2) ? 0 : (s->hgc_fpos + 1);
        s->hgc_dirty = true;
        break;
    case 0x4B:
        if (s->hgc_bpos == 0)      s->hgc_back = (s->hgc_back & 0xFFFF00) | val;
        else if (s->hgc_bpos == 1) s->hgc_back = (s->hgc_back & 0xFF00FF) | ((uint32_t)val << 8);
        else                       s->hgc_back = (s->hgc_back & 0x00FFFF) | ((uint32_t)val << 16);
        s->hgc_bpos = (s->hgc_bpos >= 2) ? 0 : (s->hgc_bpos + 1);
        s->hgc_dirty = true;
        break;
    case 0x4C:
        s->hgc_startaddr = (s->hgc_startaddr & 0x00FF) | ((val & 0x0F) << 8);
        s->hgc_dirty = true;
        break;
    case 0x4D:
        s->hgc_startaddr = (s->hgc_startaddr & 0x0F00) | val;
        s->hgc_dirty = true;
        break;
    case 0x4E:
        s->hgc_posx = val & 0x3F;
        s->hgc_dirty = true;
        break;
    case 0x4F:
        s->hgc_posy = val & 0x3F;
        s->hgc_dirty = true;
        break;
    case 0x51:
        s->offset_hi = (val >> 4) & 0x03;
        s->s3_bank   = (s->s3_bank & 0x4F) | ((val & 0x0C) << 2);
        s->start_hi  = (s->start_hi & 0x0C) | (val & 0x03);
        break;
    case 0x53:
    case 0x58:
    case 0x59:
    case 0x5A:
        s3_update_lfb_mapping(s);
        break;
    case 0x55:
        s->hgc_dirty = true;
        break;
    case 0x5D:
    case 0x5E:
    case 0x67:
        s3_update_retrace_freq(s);
        break;
    case 0x69:
        s->start_hi = val & 0x0F;
        break;
    case 0x6A:
        s->s3_bank = val & 0x7F;
        break;
    default:
        break;
    }
}

static inline bool s3_crtc_port_valid(const VGACommonState *v, uint32_t port)
{
    bool is_color = (v->msr & VGA_MIS_COLOR) != 0;
    if (port == 0x3B4 || port == 0x3B5) {
        return !is_color;
    }
    if (port == 0x3D4 || port == 0x3D5) {
        return is_color;
    }
    return true;
}

static uint64_t s3_vga_ioport_read(void *opaque, hwaddr addr, unsigned size)
{
    S3VGAState *s = opaque;
    VGACommonState *v = &s->vga;
    uint32_t port = (uint32_t)(addr + 0x3B0);

    if (size == 2) {
        uint64_t lo = s3_vga_ioport_read(opaque, addr, 1);
        uint64_t hi = s3_vga_ioport_read(opaque, addr + 1, 1);
        return lo | (hi << 8);
    }

    if (!s3_crtc_port_valid(v, port)) {
        return 0xFF;
    }

    /* Vision864 SDAC RS2/RS3 mode (CR55[1:0] == 1): 0x3C6=cmd, 0x3C7/3C8/3C9=PLL */
    if (!s->is_trio64 && (s->cr_ext[0x55 - 0x30] & 0x03) == 1) {
        if (port == 0x3C6) {
            return s->dac_cmd;
        } else if (port == 0x3C7) {
            return s->sdac_ridx;
        } else if (port == 0x3C8) {
            return s->sdac_widx;
        } else if (port == 0x3C9) {
            uint8_t out = s->sdac_regs[s->sdac_ridx & 0x1F];
            s->sdac_ridx = (s->sdac_ridx + 1) & 0x1F;
            return out;
        }
    }

    if (port == 0x3C6) {
        if (!s->is_trio64 && s->dac_3c6_cnt >= 4) {
            return s->dac_cmd;
        }
        s->dac_3c6_cnt++;
        return s->dac_mask;
    } else if (port == 0x3C7 || port == 0x3C8 || port == 0x3C9) {
        s->dac_3c6_cnt = 0;
        return vga_ioport_read(v, port);
    }

    if (port == 0x3C5) {
        uint8_t idx = v->sr_index & 0x1F;
        if (idx == 0x08) {
            return s->sr_lock;
        }
        if (idx >= 0x09) {
            return ((s->sr_lock & 0x0F) == 0x06) ? s->sr_ext[idx] : 0;
        }
        return vga_ioport_read(v, port);
    }

    if (port == 0x3D5 || port == 0x3B5) {
        return s3_crtc_read(s, port, v->cr_index & 0x7F);
    }

    return vga_ioport_read(v, port);
}

static void s3_vga_ioport_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    S3VGAState *s = opaque;
    VGACommonState *v = &s->vga;
    uint32_t port = (uint32_t)(addr + 0x3B0);

    if (size == 2) {
        s3_vga_ioport_write(opaque, addr, val & 0xFF, 1);
        s3_vga_ioport_write(opaque, addr + 1, (val >> 8) & 0xFF, 1);
        return;
    }

    if (!s3_crtc_port_valid(v, port)) {
        return;
    }

    /* Vision864 SDAC RS2/RS3 mode (CR55[1:0] == 1): 0x3C6=cmd, 0x3C7/3C8/3C9=PLL */
    if (!s->is_trio64 && (s->cr_ext[0x55 - 0x30] & 0x03) == 1) {
        if (port == 0x3C6) {
            s->dac_cmd = (uint8_t)val;
            s3_update_retrace_freq(s);
            return;
        } else if (port == 0x3C7) {
            s->sdac_ridx = (uint8_t)(val & 0x1F);
            return;
        } else if (port == 0x3C8) {
            s->sdac_widx = (uint8_t)(val & 0x1F);
            return;
        } else if (port == 0x3C9) {
            s->sdac_regs[s->sdac_widx & 0x1F] = (uint8_t)val;
            s->sdac_widx = (s->sdac_widx + 1) & 0x1F;
            return;
        }
    }

    if (port == 0x3C6) {
        if (!s->is_trio64 && s->dac_3c6_cnt >= 4) {
            s->dac_cmd = (uint8_t)val;
            s->dac_3c6_cnt = 0;
            s3_update_retrace_freq(s);
            return;
        }
        s->dac_3c6_cnt = 0;
        s->dac_mask = (uint8_t)val;
        return;
    } else if (port == 0x3C7 || port == 0x3C8 || port == 0x3C9) {
        s->dac_3c6_cnt = 0;
        vga_ioport_write(v, port, (uint32_t)val);
        return;
    }

    if (port == 0x3C4) {
        v->sr_index = (uint8_t)(val & 0x1F);
        return;
    }
    if (port == 0x3C5) {
        uint8_t idx = v->sr_index & 0x1F;
        if (idx == 0x08) {
            s->sr_lock = (uint8_t)val;
            return;
        }
        if (idx >= 0x09) {
            if ((s->sr_lock & 0x0F) == 0x06) {
                s->sr_ext[idx] = (uint8_t)val;
            }
            return;
        }
        vga_ioport_write(v, port, (uint32_t)val);
        return;
    }

    if (port == 0x3D4 || port == 0x3B4) {
        v->cr_index = (uint8_t)(val & 0x7F);
        return;
    }
    if (port == 0x3D5 || port == 0x3B5) {
        s3_crtc_write(s, port, v->cr_index & 0x7F, (uint8_t)val);
        return;
    }

    vga_ioport_write(v, port, (uint32_t)val);
}

static const MemoryRegionOps s3_vga_io_ops = {
    .read = s3_vga_ioport_read,
    .write = s3_vga_ioport_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 2,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

/* 0x46E8 Video Subsystem Enable */
static uint64_t s3_46e8_read(void *opaque, hwaddr addr, unsigned size)
{
    S3VGAState *s = opaque;
    return s->vse_46e8;
}

static void s3_46e8_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    S3VGAState *s = opaque;
    s->vse_46e8 = (uint8_t)val;
}

static const MemoryRegionOps s3_46e8_ops = {
    .read = s3_46e8_read,
    .write = s3_46e8_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 2,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

/* 8514/A I/O port wrapper (each port maps to its exact 16-bit address) */
typedef struct S3PortOpaque {
    S3VGAState *s;
    uint16_t    base;
} S3PortOpaque;

static uint64_t s3_8514_io_read(void *opaque, hwaddr addr, unsigned size)
{
    S3PortOpaque *po = opaque;
    return s3_accel_read(po->s, po->base + (uint16_t)addr, (int)size, false);
}

static void s3_8514_io_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    S3PortOpaque *po = opaque;
    s3_accel_write(po->s, po->base + (uint16_t)addr, (uint32_t)val, (int)size, false);
}

static const MemoryRegionOps s3_8514_io_ops = {
    .read = s3_8514_io_read,
    .write = s3_8514_io_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 4,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

/* S3 New MMIO (BAR0 + 0x1000000, 64KB) */
static uint64_t s3_new_mmio_read(void *opaque, hwaddr addr, unsigned size)
{
    S3VGAState *s = opaque;
    return s3_accel_read(s, (uint16_t)addr, (int)size, true);
}

static void s3_new_mmio_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    S3VGAState *s = opaque;
    s3_accel_write(s, (uint16_t)addr, (uint32_t)val, (int)size, true);
}

static const MemoryRegionOps s3_new_mmio_ops = {
    .read = s3_new_mmio_read,
    .write = s3_new_mmio_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 4,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

static inline bool s3_banked_mem_active(const S3VGAState *s, bool is_write)
{
    const VGACommonState *v = &s->vga;
    if (!(v->gr[VGA_GFX_MISC] & 0x01)) {
        return false; /* text mode uses standard VGA plane 0/1/2 */
    }
    uint8_t cr31 = s->cr_ext[0x31 - 0x30];
    /* Non-zero S3 bank (CR35/CR51/CR6A), S3 Enhanced Mode Mapping (CR31[3]=1),
     * or hi/true-color modes always route 0xA0000 through S3 linear banking
     * (used by S3VSND.DRV for VRAM sizing and HGC cursor upload to top of VRAM).
     * Standard VGA Mode-X and Mode 12h never set s3_bank != 0 or CR31[3] != 0. */
    if (s->s3_bank != 0 || (cr31 & 0x08) != 0 || s3_color_depth_code(s) != 0) {
        return true;
    }
    /* Outside Enhanced Mode, keep Mode-X and 4bpp planar VGA on vga_mem_readb/writeb */
    if ((v->sr[VGA_SEQ_MEMORY_MODE] & VGA_SR04_CHN_4M) == 0) {
        return false;
    }
    if (is_write &&
        ((v->gr[VGA_GFX_MODE] & 0x03) != 0 ||
         v->sr[VGA_SEQ_PLANE_WRITE] != 0x0F ||
         v->gr[VGA_GFX_BIT_MASK] != 0xFF)) {
        return false;
    }
    return s3_svga_active(s) || s->s3_bank != 0 || ((cr31 & 0x01) != 0);
}

/* Legacy 0xA0000..0xBFFFF memory window (MMIO, S3 banked SVGA, or standard VGA) */
static uint64_t s3_legacy_mem_read(void *opaque, hwaddr addr, unsigned size)
{
    S3VGAState *s = opaque;
    VGACommonState *v = &s->vga;

    if (addr < 0x10000 && s3_mmio_en(s)) {
        return s3_accel_read(s, (uint16_t)addr, (int)size, true);
    }

    if (addr < 0x10000 && s3_banked_mem_active(s, false)) {
        uint32_t base = ((uint32_t)s->s3_bank << 16) + (uint32_t)addr;
        uint64_t ret = 0;
        for (unsigned i = 0; i < size; i++) {
            uint8_t b = (base + i < v->vram_size) ? v->vram_ptr[base + i] : 0xFF;
            ret |= (uint64_t)b << (i * 8);
        }
        return ret;
    }

    uint64_t ret = 0;
    for (unsigned i = 0; i < size; i++) {
        ret |= (uint64_t)vga_mem_readb(v, addr + i) << (i * 8);
    }
    return ret;
}

static void s3_legacy_mem_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    S3VGAState *s = opaque;
    VGACommonState *v = &s->vga;

    if (addr < 0x10000 && s3_mmio_en(s)) {
        s3_accel_write(s, (uint16_t)addr, (uint32_t)val, (int)size, true);
        return;
    }

    if (addr < 0x10000 && s3_banked_mem_active(s, true)) {
        uint32_t base = ((uint32_t)s->s3_bank << 16) + (uint32_t)addr;
        if (base < v->vram_size) {
            for (unsigned i = 0; i < size && base + i < v->vram_size; i++) {
                v->vram_ptr[base + i] = (uint8_t)(val >> (i * 8));
            }
            memory_region_set_dirty(&v->vram, base, size);
        }
        return;
    }

    for (unsigned i = 0; i < size; i++) {
        vga_mem_writeb(v, addr + i, (val >> (i * 8)) & 0xFF);
    }
}

static const MemoryRegionOps s3_legacy_mem_ops = {
    .read = s3_legacy_mem_read,
    .write = s3_legacy_mem_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 4,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

/* ============================================================================
 * VGACommonState SVGA & Hardware Cursor Hooks
 * ============================================================================ */

static int s3_vga_get_bpp(VGACommonState *v)
{
    S3VGAState *s = container_of(v, S3VGAState, vga);
    if (!s3_svga_active(s)) {
        return 0; /* Standard VGA */
    }
    switch (s3_color_depth_code(s)) {
    case 1: return 15;
    case 2: return 16;
    case 4: return 24;
    case 3: return 32;
    default: return 8;
    }
}

static void s3_vga_get_resolution(VGACommonState *v, int *pwidth, int *pheight)
{
    S3VGAState *s = container_of(v, S3VGAState, vga);
    if (!s3_svga_active(s)) {
        int width = (v->cr[VGA_CRTC_H_DISP] + 1) * 8;
        int height = v->cr[VGA_CRTC_V_DISP_END] |
                     ((v->cr[VGA_CRTC_OVERFLOW] & 0x02) << 7) |
                     ((v->cr[VGA_CRTC_OVERFLOW] & 0x40) << 3);
        height = (height + 1);
        *pwidth = width;
        *pheight = height;
        return;
    }

    uint8_t cr5d = s->cr_ext[0x5D - 0x30];
    uint8_t cr5e = s->cr_ext[0x5E - 0x30];
    int hde = v->cr[VGA_CRTC_H_DISP] | ((cr5d & 0x02) << 7);
    int h_bytes = (hde + 1) * 8;

    /* In S3 byte-clocked 15/16/32bpp modes (e.g. S3VSND.DRV CR67=0x30/0x50/0x70),
     * CR01+CR5D[1] counts 8-byte groups (1280 for 640x16, 1600 for 800x16,
     * 2560 for 640x32), matching CR13+CR51[5:4] byte stride. In pixel-clocked
     * modes (e.g. VBE), CR01 counts 8-pixel groups so h_bytes * bpp <= stride. */
    int bpp = s3_bpp_bytes(s);
    uint32_t off_words = v->cr[VGA_CRTC_OFFSET] | ((uint32_t)(s->offset_hi & 0x03) << 8);
    int line_bytes = off_words ? (int)(off_words << 3) : (s3_accel_pitch_px(s) * bpp);
    int width = h_bytes;
    if (bpp == 4 && h_bytes * 2 > line_bytes) {
        width = h_bytes / 4;
    } else if (bpp == 4 && h_bytes * 4 > line_bytes) {
        width = h_bytes / 2;
    } else if (bpp > 1 && h_bytes * bpp > line_bytes) {
        width = h_bytes / bpp;
    }

    int height = v->cr[VGA_CRTC_V_DISP_END] |
                 ((v->cr[VGA_CRTC_OVERFLOW] & 0x02) << 7) |
                 ((v->cr[VGA_CRTC_OVERFLOW] & 0x40) << 3) |
                 ((cr5e & 0x02) << 9);
    height = (height + 1);
    if (s->cr_ext[0x42 - 0x30] & 0x20) {
        height *= 2; /* interlaced */
    }

    if (width < 320 || width > 1600) {
        width = 640;
    }
    if (height < 200 || height > 1200) {
        height = 480;
    }
    *pwidth = width;
    *pheight = height;
}

static void s3_vga_get_params(VGACommonState *v, VGADisplayParams *params)
{
    S3VGAState *s = container_of(v, S3VGAState, vga);
    if (!s3_svga_active(s)) {
        params->line_offset = v->cr[VGA_CRTC_OFFSET] << 3;
        params->start_addr = v->cr[VGA_CRTC_START_LO] | (v->cr[VGA_CRTC_START_HI] << 8);
        params->line_compare = v->cr[VGA_CRTC_LINE_COMPARE] |
                               ((v->cr[VGA_CRTC_OVERFLOW] & 0x10) << 4) |
                               ((v->cr[VGA_CRTC_MAX_SCAN] & 0x40) << 3);
        params->hpel = v->ar[VGA_ATC_PEL];
        params->hpel_split = (v->ar[VGA_ATC_MODE] & 0x20) != 0;
        return;
    }

    uint32_t off_words = v->cr[VGA_CRTC_OFFSET] | ((uint32_t)(s->offset_hi & 0x03) << 8);
    if (off_words == 0) {
        off_words = (s3_accel_pitch_px(s) * s3_bpp_bytes(s)) >> 3;
    }
    params->line_offset = off_words << 3;
    params->start_addr  = v->cr[VGA_CRTC_START_LO] |
                          ((uint32_t)v->cr[VGA_CRTC_START_HI] << 8) |
                          ((uint32_t)(s->start_hi & 0x0F) << 16);
    params->line_compare = 65535;
    params->hpel = 0;
    params->hpel_split = false;
}

static void s3_cursor_invalidate(VGACommonState *v)
{
    S3VGAState *s = container_of(v, S3VGAState, vga);
    bool en = (s->cr_ext[0x45 - 0x30] & 0x01) != 0;

    /* Also detect VRAM updates to the 1 KB HGC bitmap itself */
    if (en && !s->hgc_dirty) {
        uint32_t hgoff = (uint32_t)s->hgc_startaddr << 10;
        if (hgoff + 1024 <= v->vram_size) {
            DirtyBitmapSnapshot *snap = memory_region_snapshot_and_clear_dirty(
                &v->vram, hgoff, 1024, DIRTY_MEMORY_VGA);
            if (memory_region_snapshot_get_dirty(&v->vram, snap, hgoff, 1024)) {
                s->hgc_dirty = true;
            }
            g_free(snap);
        }
    }

    if (!s->hgc_dirty && en == s->hgc_last_en && s->hgc_orgy == s->hgc_last_y) {
        return;
    }

    if (s->hgc_last_en) {
        vga_invalidate_scanlines(v, s->hgc_last_y, s->hgc_last_y + 64);
    }
    if (en) {
        vga_invalidate_scanlines(v, s->hgc_orgy, s->hgc_orgy + 64);
    }
    s->hgc_last_en = en;
    s->hgc_last_y = s->hgc_orgy;
    s->hgc_dirty = false;
}

static uint32_t s3_hgc_color_rgb(S3VGAState *s, uint32_t raw)
{
    VGACommonState *v = &s->vga;
    int depth = s3_color_depth_code(s);
    if (depth == 0) {
        uint8_t idx = raw & 0xFF;
        uint8_t r = c6_to_8(v->palette[idx * 3 + 0]);
        uint8_t g = c6_to_8(v->palette[idx * 3 + 1]);
        uint8_t b = c6_to_8(v->palette[idx * 3 + 2]);
        return rgb_to_pixel32(r, g, b);
    } else if (depth == 1) {
        uint8_t r5 = (raw >> 10) & 0x1F;
        uint8_t g5 = (raw >> 5)  & 0x1F;
        uint8_t b5 = raw & 0x1F;
        return rgb_to_pixel32((r5 << 3) | (r5 >> 2), (g5 << 3) | (g5 >> 2), (b5 << 3) | (b5 >> 2));
    } else if (depth == 2) {
        uint8_t r5 = (raw >> 11) & 0x1F;
        uint8_t g6 = (raw >> 5)  & 0x3F;
        uint8_t b5 = raw & 0x1F;
        return rgb_to_pixel32((r5 << 3) | (r5 >> 2), (g6 << 2) | (g6 >> 4), (b5 << 3) | (b5 >> 2));
    }
    return rgb_to_pixel32((raw >> 16) & 0xFF, (raw >> 8) & 0xFF, raw & 0xFF);
}

static void s3_cursor_draw_line(VGACommonState *v, uint8_t *d, int y)
{
    S3VGAState *s = container_of(v, S3VGAState, vga);
    if (!s3_svga_active(s) || !(s->cr_ext[0x45 - 0x30] & 0x01)) {
        return;
    }

    int cy = y - (int)s->hgc_orgy + (int)s->hgc_posy;
    if (y < (int)s->hgc_orgy || cy < 0 || cy >= 64) {
        return;
    }

    uint32_t row_off = ((uint32_t)s->hgc_startaddr << 10) + (uint32_t)cy * 16;
    if (row_off + 16 > v->vram_size) {
        return;
    }

    const uint8_t *row = v->vram_ptr + row_off;
    uint32_t *dst = (uint32_t *)d;
    int disp_w = v->last_scr_width;
    bool x11_mode = (s->cr_ext[0x55 - 0x30] & 0x10) != 0;
    uint32_t fg = s3_hgc_color_rgb(s, s->hgc_fore);
    uint32_t bg = s3_hgc_color_rgb(s, s->hgc_back);

    /* In 32bpp modes with CR45 bit 2 set (S3VSND.DRV CR45=0x05), CR46/47 holds 2*x */
    int orgx = (int)s->hgc_orgx;
    if (s3_color_depth_code(s) == 3 && (s->cr_ext[0x45 - 0x30] & 0x04)) {
        orgx >>= 1;
    }

    for (int cx = s->hgc_posx; cx < 64; cx++) {
        int sx = orgx + (cx - (int)s->hgc_posx);
        if (sx < 0 || sx >= disp_w) {
            continue;
        }
        /* S3 64x64 2bpp cursor format: 4 groups of 16px, each 4 bytes:
         * [AND_hi, AND_lo, XOR_hi, XOR_lo] (big-endian bit order within each byte) */
        int grp = cx >> 4;
        int sub = cx & 15;
        int byte_off = (sub < 8) ? 0 : 1;
        int bit = 7 - (sub & 7);
        uint8_t and_bit = (row[grp * 4 + byte_off] >> bit) & 1;
        uint8_t xor_bit = (row[grp * 4 + 2 + byte_off] >> bit) & 1;

        if (x11_mode) {
            if (xor_bit) {
                dst[sx] = and_bit ? fg : bg;
            }
        } else {
            /* MS-Windows cursor mode */
            if (and_bit == 0 && xor_bit == 0) {
                dst[sx] = bg;
            } else if (and_bit == 0 && xor_bit == 1) {
                dst[sx] = fg;
            } else if (and_bit == 1 && xor_bit == 1) {
                dst[sx] ^= 0x00FFFFFF;
            }
        }
    }
}

/* ============================================================================
 * PCI Config Write Sync (Keep CR59/CR5A aligned with PCI BAR0)
 * ============================================================================ */

static void s3_pci_write_config(PCIDevice *dev, uint32_t addr, uint32_t val, int len)
{
    S3VGAState *s = S3_VGA_BASE(dev);
    pci_default_write_config(dev, addr, val, len);
    hwaddr bar0 = pci_get_bar_addr(dev, 0);
    if (bar0 != PCI_BAR_UNMAPPED && bar0 >= 0x01000000) {
        s->cr_ext[0x59 - 0x30] = (bar0 >> 24) & 0xFF;
        s->cr_ext[0x5A - 0x30] = (bar0 >> 16) & 0xC0;
    }
    s3_update_lfb_mapping(s);
}

/* ============================================================================
 * Device Reset & Realize
 * ============================================================================ */

static void s3_vga_reset(DeviceState *dev)
{
    S3VGAState *s = S3_VGA_BASE(dev);
    vga_common_reset(&s->vga);

    s->vse_46e8 = 0x08;
    s->sr_lock = 0;
    memset(s->sr_ext, 0, sizeof(s->sr_ext));
    /* Realistic S3 Trio64/Vision864 PLL power-on defaults (MCLK/DCLK) */
    s->sr_ext[0x10] = 0x42;
    s->sr_ext[0x11] = 0x41;
    s->sr_ext[0x12] = 0x22;
    s->sr_ext[0x13] = 0x41;
    s->cr_lock1 = 0;
    s->cr_lock2 = 0;
    memset(s->cr_ext, 0, sizeof(s->cr_ext));

    /* CR36: 4MB DRAM (000), PCI bus (01), fast page/EDO */
    s->cr_ext[0x36 - 0x30] = 0x1A;
    s->cr_ext[0x37 - 0x30] = 0xFB;
    s->cr_ext[0x59 - 0x30] = 0xE0;
    s->cr_ext[0x5A - 0x30] = 0x00;
    s->s3_bank = 0;
    s->start_hi = 0;
    s->offset_hi = 0;

    s->hgc_orgx = 0;
    s->hgc_orgy = 0;
    s->hgc_startaddr = 0;
    s->hgc_posx = 0;
    s->hgc_posy = 0;
    s->hgc_fore = 0xFFFFFF;
    s->hgc_back = 0x000000;
    s->hgc_fpos = 0;
    s->hgc_bpos = 0;
    s->hgc_last_en = false;
    s->hgc_dirty = true;
    s->dac_mask = 0xFF;
    s->dac_3c6_cnt = 0;
    s->dac_cmd = 0;
    s->sdac_ridx = 0;
    s->sdac_widx = 0;
    memset(s->sdac_regs, 0, sizeof(s->sdac_regs));

    memset(&s->acc, 0, sizeof(s->acc));
    s->acc.foremix = 0x0027;
    s->acc.backmix = 0x0007;
    s->acc.writemask = 0xFFFFFFFFU;
    s->acc.readmask = 0xFFFFFFFFU;
    s->acc.clip_x2 = 2047;
    s->acc.clip_y2 = 2047;

    if (s->custom_lfb_mapped) {
        memory_region_del_subregion(pci_address_space(&s->dev), &s->custom_lfb);
        s->custom_lfb_mapped = false;
    }
    if (s->custom_new_mmio_mapped) {
        memory_region_del_subregion(pci_address_space(&s->dev), &s->custom_new_mmio);
        s->custom_new_mmio_mapped = false;
    }
    memory_region_set_enabled(&s->bar0_new_mmio, false);
}

static const uint16_t s3_8514_ports[18] = {
    0x42E8, 0x4AE8,
    0x82E8, 0x86E8, 0x8AE8, 0x8EE8,
    0x92E8, 0x96E8, 0x9AE8, 0x9EE8,
    0xA2E8, 0xA6E8, 0xAAE8, 0xAEE8,
    0xB2E8, 0xB6E8, 0xBAE8, 0xBEE8,
};

static void s3_vga_realize(PCIDevice *dev, Error **errp)
{
    S3VGAState *s = S3_VGA_BASE(dev);
    VGACommonState *v = &s->vga;
    PCIDeviceClass *pc = PCI_DEVICE_GET_CLASS(dev);

    s->is_trio64 = (pc->device_id == PCI_DEVICE_ID_S3_TRIO64);
    v->vram_size_mb = S3_VRAM_SIZE_MB;

    /* Enable precise hardware VBlank/HBlank retrace timing on 0x3DA so DOS/Win3.1
     * VSync-timed menus, animations, and video players match MiSTer z486 timing
     * instead of toggling on every IN AL, 0x3DA instruction (VGA_RETRACE_DUMB). */
    vga_retrace_method = VGA_RETRACE_PRECISE;

    if (!vga_common_init(v, OBJECT(dev), errp)) {
        return;
    }

    /* Override VGACommonState SVGA + Hardware Cursor hooks */
    v->get_bpp           = s3_vga_get_bpp;
    v->get_resolution    = s3_vga_get_resolution;
    v->get_params        = s3_vga_get_params;
    v->cursor_invalidate = s3_cursor_invalidate;
    v->cursor_draw_line  = s3_cursor_draw_line;

    /* Do NOT set v->legacy_address_space: vga_update_memory_access() would
     * otherwise install a priority-2 chain4_alias at 0xA0000 pointing to bank 0,
     * shadowing s->legacy_mem (S3 banking via CR6A/CR35/CR51 and 0xA0000 MMIO). */
    v->legacy_address_space = NULL;
    /* Force shadow surface so s3_cursor_draw_line() renders in all depths (8/15/16/32bpp). */
    v->force_shadow = true;
    v->con = qemu_graphic_console_create(DEVICE(dev), 0, v->hw_ops, v);

    /* Register legacy VGA I/O 0x3B0..0x3DF */
    memory_region_init_io(&s->vga_io, OBJECT(dev), &s3_vga_io_ops, s,
                          "s3-vga-io", 0x30);
    memory_region_add_subregion(pci_address_space_io(dev), 0x3B0, &s->vga_io);

    /* Register 0x46E8 Video Subsystem Enable */
    memory_region_init_io(&s->io_46e8, OBJECT(dev), &s3_46e8_ops, s,
                          "s3-vse-46e8", 2);
    memory_region_add_subregion(pci_address_space_io(dev), 0x46E8, &s->io_46e8);

    /* Register 8514/A I/O ports + PIX_TRANS (0xE2E8..0xE2EB) */
    for (int i = 0; i < 18; i++) {
        S3PortOpaque *po = g_new0(S3PortOpaque, 1);
        po->s = s;
        po->base = s3_8514_ports[i];
        g_autofree char *nm = g_strdup_printf("s3-8514-%04x", po->base);
        memory_region_init_io(&s->io_8514[i], OBJECT(dev), &s3_8514_io_ops, po, nm, 4);
        memory_region_add_subregion(pci_address_space_io(dev), po->base, &s->io_8514[i]);
    }
    {
        S3PortOpaque *po = g_new0(S3PortOpaque, 1);
        po->s = s;
        po->base = 0xE2E8;
        memory_region_init_io(&s->io_42e8, OBJECT(dev), &s3_8514_io_ops, po, "s3-pixtrans", 4);
        memory_region_add_subregion(pci_address_space_io(dev), 0xE2E8, &s->io_42e8);
    }

    /* Register legacy 0xA0000..0xBFFFF window */
    memory_region_init_io(&s->legacy_mem, OBJECT(dev), &s3_legacy_mem_ops, s,
                          "s3-legacy-mem", 0x20000);
    memory_region_add_subregion_overlap(pci_address_space(dev), 0x000A0000,
                                        &s->legacy_mem, 1);

    /* Setup PCI BAR0 (64 MB: 4 MB VRAM at +0, 64 KB New MMIO at +16 MB) */
    memory_region_init(&s->bar0, OBJECT(dev), "s3-bar0", S3_BAR0_SIZE);
    memory_region_init_alias(&s->bar0_vram, OBJECT(dev), "s3-bar0-vram",
                             &v->vram, 0, v->vram_size);
    memory_region_add_subregion(&s->bar0, 0, &s->bar0_vram);

    memory_region_init_io(&s->bar0_new_mmio, OBJECT(dev), &s3_new_mmio_ops, s,
                          "s3-new-mmio", 0x10000);
    memory_region_set_enabled(&s->bar0_new_mmio, false);
    memory_region_add_subregion(&s->bar0, 0x01000000, &s->bar0_new_mmio);

    /* Dynamic LFB + New MMIO aliases for custom CR59/CR5A placements */
    memory_region_init_alias(&s->custom_lfb, OBJECT(dev), "s3-custom-lfb",
                             &v->vram, 0, v->vram_size);
    memory_region_init_io(&s->custom_new_mmio, OBJECT(dev), &s3_new_mmio_ops, s,
                          "s3-custom-new-mmio", 0x10000);

    pci_register_bar(&s->dev, 0, PCI_BASE_ADDRESS_MEM_PREFETCH, &s->bar0);
}

static const VMStateDescription vmstate_s3_vga = {
    .name = "s3-vga",
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_PCI_DEVICE(dev, S3VGAState),
        VMSTATE_STRUCT(vga, S3VGAState, 0, vmstate_vga_common, VGACommonState),
        VMSTATE_END_OF_LIST()
    }
};

static void s3_vga_base_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->realize = s3_vga_realize;
    k->config_write = s3_pci_write_config;
    k->vendor_id = PCI_VENDOR_ID_S3;
    k->class_id = PCI_CLASS_DISPLAY_VGA;
    dc->vmsd = &vmstate_s3_vga;
    device_class_set_legacy_reset(dc, s3_vga_reset);
    dc->hotpluggable = false;
    set_bit(DEVICE_CATEGORY_DISPLAY, dc->categories);
}

static void s3_trio64_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->device_id = PCI_DEVICE_ID_S3_TRIO64;
    k->romfile = "s3-trio64.rom";
    dc->desc = "S3 Trio64 (86C764) SVGA + 8514/A 2D Accelerator";
}

static void s3_vision864_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->device_id = PCI_DEVICE_ID_S3_VISION864;
    k->romfile = "s3-vision864.rom";
    dc->desc = "S3 Vision864 (86C864) SVGA + 8514/A 2D Accelerator";
}

static const TypeInfo s3_vga_base_info = {
    .name          = TYPE_S3_VGA_BASE,
    .parent        = TYPE_PCI_DEVICE,
    .instance_size = sizeof(S3VGAState),
    .class_init    = s3_vga_base_class_init,
    .abstract      = true,
    .interfaces = (const InterfaceInfo[]) {
        { INTERFACE_CONVENTIONAL_PCI_DEVICE },
        { },
    },
};

static const TypeInfo s3_trio64_info = {
    .name          = TYPE_S3_TRIO64,
    .parent        = TYPE_S3_VGA_BASE,
    .class_init    = s3_trio64_class_init,
};

static const TypeInfo s3_vision864_info = {
    .name          = TYPE_S3_VISION864,
    .parent        = TYPE_S3_VGA_BASE,
    .class_init    = s3_vision864_class_init,
};

static void s3_vga_register_types(void)
{
    type_register_static(&s3_vga_base_info);
    type_register_static(&s3_trio64_info);
    type_register_static(&s3_vision864_info);
}

type_init(s3_vga_register_types)
