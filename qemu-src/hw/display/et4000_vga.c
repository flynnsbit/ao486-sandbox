/*
 * Tseng Labs ET4000AX SVGA ISA Emulator for QEMU
 *
 * Designed for 1:1 first-principles hardware parity with MiSTer FPGA z486_MiSTer
 * (src/soc/vga.v video_card_mode == 2'd0, src/memory/main_memory.sv, z486_mister.sv)
 * and authentic Tseng Laboratories V8.00N VBIOS (boot1.rom -> et4000ax.rom, 2 MB VRAM).
 *
 * Implements:
 *   - ISA VGA/SVGA device with 2 MB VRAM and real Tseng V8.00N VBIOS option ROM
 *   - 6845 Hercules Compatibility (0x3BF) + Display Mode Control KEY (0x3D8/0x3B8)
 *   - Dual-aperture Segment Select: 0x3CD (bits [3:0] rd/wr) + 0x3CB (bit 4 rd/wr for 2 MB;
 *     bit 5 unimplemented so W32/ET6000 detectors writing 0x33 read back 0x11 -> ET4000AX)
 *   - Extended Sequencer SR06..SR07 (3-bit index)
 *   - Extended CRTC CR31..CR37, CR3F (6-bit index; CR33 start/cursor [19:16], CR35 vertical
 *     overflow [10] gated by CR11[7] + interlace bit 7, CR3F horizontal/offset overflow [8])
 *   - Extended Attribute Controller AR16..AR17 (SVGA palette bypass & 16bpp decode)
 *   - HiColor RAMDAC at 0x3C6 (4-read unlock, STG1700 extended register protocol: idx 0x01
 *     presence probe + idx 0x03 15/16/24bpp, and AT&T 20C490 command register)
 *   - 0x46E8 Video Subsystem Enable
 *   - Independent read/write 64 KB banked 0xA0000 aperture (Chain-4 & Planar 4bpp SVGA)
 *   - Native 8 / 15 (5:5:5) / 16 (5:6:5) / 24 bpp SVGA scanout + precise VBlank timing
 */

#include "qemu/osdep.h"
#include "hw/isa/isa.h"
#include "hw/core/loader.h"
#include "hw/core/qdev-properties.h"
#include "migration/vmstate.h"
#include "hw/display/vga.h"
#include "vga_int.h"
#include "vga_regs.h"
#include "ui/console.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qom/object.h"

#define ET4000_VRAM_SIZE_MB 2

#define TYPE_ET4000AX "et4000ax"
OBJECT_DECLARE_SIMPLE_TYPE(ET4000VGAState, ET4000AX)

struct ET4000VGAState {
    ISADevice parent_obj;
    VGACommonState vga;

    char *romfile;

    /* 0x46E8 Video Subsystem Enable */
    uint8_t vse_46e8;

    /* 6845 / Tseng KEY (0x3BF + 0x3D8/0x3B8) */
    bool herc_window_enabled;
    bool herc_2nd_page_enabled;
    bool dmc_bit_5_key;
    bool dmc_bit_7_key;

    /* Dual-aperture 64 KB bank registers (5-bit = 0..31 for 2 MB VRAM) */
    uint8_t seg_rd;
    uint8_t seg_wr;

    /* Extended Sequencer SR06..SR07 */
    uint8_t sr06;
    uint8_t sr07;

    /* Extended CRTC CR31..CR37, CR3F */
    uint8_t cr31;
    uint8_t cr32;
    uint8_t cr33;
    uint8_t cr34;
    uint8_t cr35;
    uint8_t cr36;
    uint8_t cr37;
    uint8_t cr3f;

    /* Extended Attribute Controller AR16..AR17 */
    uint8_t ar16;
    uint8_t ar17;

    /* HiColor RAMDAC (STG1700 + AT&T 20C490 at 0x3C6) */
    uint8_t dac_mask;
    uint8_t hidac_cnt;     /* 0..3: PEL mask, 4: command reg, 5: STG1700 ext reg mode */
    uint8_t hidac_cmd;
    uint8_t hidac_phase;   /* in cnt==5: 0=idx_lo, 1=idx_hi, 2=ext data (auto-inc) */
    uint8_t hidac_idx;
    uint8_t hidac_ext3;

    /* Memory & I/O regions */
    MemoryRegion vga_io;
    MemoryRegion io_46e8;
    MemoryRegion legacy_mem;
};

static inline bool et4k_dac_565(const ET4000VGAState *s)
{
    /* Exact match to z486_MiSTer/src/soc/vga.v:1332 */
    return (s->hidac_cmd & 0x80) ? ((s->hidac_cmd & 0x40) != 0)
                                 : (s->hidac_ext3 == 0x03);
}

/* Color depth code matching z486_MiSTer/src/soc/vga.v:2725-2730 + z486_mister.sv:1565:
 *   0 = Standard VGA (text / planar 4bpp / Mode 13h)
 *   8 = SVGA 8bpp packed
 *  15 = SVGA 15bpp (5:5:5)
 *  16 = SVGA 16bpp (5:6:5)
 *  24 = SVGA 24bpp (BGR888)
 */
static inline int et4k_svga_bpp(const ET4000VGAState *s)
{
    const VGACommonState *v = &s->vga;

    if (!(v->gr[VGA_GFX_MISC] & 0x01) || !(v->ar[VGA_ATC_MODE] & 0x01)) {
        return 0; /* Text mode */
    }
    if (v->ar[VGA_ATC_MODE] & 0x40) {
        return 0; /* pelclock_div2 = Mode 13h standard 320x200x256 */
    }
    if (!(s->ar16 & 0x80)) {
        return 0; /* AR16[7]=0: internal palette active (Standard VGA / 4bpp planar SVGA) */
    }
    if (((s->ar16 >> 4) & 0x03) == 2) {
        return et4k_dac_565(s) ? 16 : 15;
    }
    if ((s->cr37 & 0xA0) == 0xA0) {
        return 24;
    }
    return 8;
}

static inline bool et4k_io_ignored(const VGACommonState *v, uint32_t port)
{
    /* 0x3BF (Hercules Compatibility) is always decoded per vga.v:353 */
    if (port == 0x3BF) {
        return false;
    }
    bool color = (v->msr & 0x01) != 0;
    if (color && port >= 0x3B0 && port <= 0x3BF) {
        return true;
    }
    if (!color && port >= 0x3D0 && port <= 0x3DF) {
        return true;
    }
    return false;
}

static void et4k_update_retrace_freq(ET4000VGAState *s)
{
    VGACommonState *v = &s->vga;
    /* Lock precise VBlank to 60 Hz in SVGA modes (36/65/75 MHz external clocks),
     * and crystal-derived (~70 Hz) in standard VGA text/Mode 13h. */
    bool svga = (et4k_svga_bpp(s) != 0) ||
                ((s->cr3f & 0x02) != 0) ||
                ((s->cr35 & 0x04) != 0) ||
                (((s->cr34 & 0x02) != 0) && (v->gr[VGA_GFX_MISC] & 0x01));
    v->retrace_info.precise.freq = svga ? 60 : 0;
    if (v->update_retrace_info) {
        v->update_retrace_info(v);
    }
}

/* ============================================================================
 * Extended CRTC (CR31..CR37, CR3F)
 * ============================================================================ */

static uint8_t et4k_crtc_read(ET4000VGAState *s, uint32_t port, uint8_t idx)
{
    VGACommonState *v = &s->vga;
    if (idx < 0x19) {
        return (uint8_t)vga_ioport_read(v, port);
    }
    switch (idx) {
    case 0x31: return s->cr31;
    case 0x32: return s->cr32;
    case 0x33: return s->cr33;
    case 0x34: return s->cr34;
    case 0x35: return s->cr35;
    case 0x36: return s->cr36;
    case 0x37: return s->cr37;
    case 0x3F: return s->cr3f;
    default:   return 0x00;
    }
}

static void et4k_crtc_write(ET4000VGAState *s, uint32_t port, uint8_t idx, uint8_t val)
{
    VGACommonState *v = &s->vga;
    if (idx < 0x19) {
        vga_ioport_write(v, port, val);
        return;
    }
    switch (idx) {
    case 0x31:
        s->cr31 = val;
        et4k_update_retrace_freq(s);
        break;
    case 0x32:
        s->cr32 = val;
        break;
    case 0x33:
        s->cr33 = val;
        break;
    case 0x34:
        s->cr34 = val;
        et4k_update_retrace_freq(s);
        break;
    case 0x35:
        /* Protected by CR11[7] except bits 7 (interlace) and 4 (line_compare[10]) (vga.v:638) */
        if (v->cr[VGA_CRTC_V_SYNC_END] & 0x80) {
            s->cr35 = (s->cr35 & 0x6F) | (val & 0x90);
        } else {
            s->cr35 = val;
        }
        et4k_update_retrace_freq(s);
        break;
    case 0x36:
        s->cr36 = val;
        break;
    case 0x37:
        s->cr37 = val;
        et4k_update_retrace_freq(s);
        break;
    case 0x3F:
        s->cr3f = val;
        et4k_update_retrace_freq(s);
        break;
    default:
        break;
    }
}

/* ============================================================================
 * Legacy VGA + ET4000AX Extended I/O (0x3B0..0x3DF, 0x46E8)
 * ============================================================================ */

static uint64_t et4k_vga_ioport_read(void *opaque, hwaddr addr, unsigned size)
{
    ET4000VGAState *s = opaque;
    VGACommonState *v = &s->vga;
    uint32_t port = (uint32_t)(addr + 0x3B0);

    if (size == 2) {
        uint64_t lo = et4k_vga_ioport_read(opaque, addr, 1);
        uint64_t hi = et4k_vga_ioport_read(opaque, addr + 1, 1);
        return lo | (hi << 8);
    }

    if (et4k_io_ignored(v, port)) {
        return 0xFF;
    }

    switch (port) {
    case 0x3B8:
    case 0x3D8:
        /* Display Mode Control readback (vga.v:1390) */
        return ((uint8_t)s->dmc_bit_7_key << 7) |
               ((uint8_t)s->herc_2nd_page_enabled << 6) |
               ((uint8_t)s->dmc_bit_5_key << 5);

    case 0x3C0:
        /* Attribute index readback regardless of flip-flop state (vga.v:1391) */
        return v->ar_index & 0x3F;

    case 0x3C1: {
        uint8_t idx = v->ar_index & 0x1F;
        if (idx == 0x16) {
            return s->ar16;
        }
        if (idx == 0x17) {
            return s->ar17;
        }
        return vga_ioport_read(v, port);
    }

    case 0x3C4:
        return v->sr_index & 0x07;

    case 0x3C5: {
        uint8_t idx = v->sr_index & 0x07;
        if (idx == 0x06) {
            return s->sr06;
        }
        if (idx == 0x07) {
            return s->sr07;
        }
        return vga_ioport_read(v, port);
    }

    case 0x3C6:
        /* HiColor RAMDAC (STG1700 + AT&T 20C490):
         *   Reads 1..4 (cnt 0..3): return PEL mask and increment cnt -> 4
         *   Read 5     (cnt == 4): return hidac_cmd; if hidac_cmd[4] set, enter STG1700 ext mode (cnt=5)
         *   Reads 6+   (cnt == 5): in phase 2, read ext reg [hidac_idx++] (0x01=present, 0x03=pixel mode) */
        if (s->hidac_cnt < 4) {
            s->hidac_cnt++;
            return s->dac_mask;
        }
        if (s->hidac_cnt == 4) {
            if (s->hidac_cmd & 0x10) {
                s->hidac_cnt = 5;
                s->hidac_phase = 0;
            }
            return s->hidac_cmd;
        }
        if (s->hidac_phase >= 2) {
            uint8_t idx = s->hidac_idx++;
            return (idx == 0x01) ? 0x01 : (idx == 0x03) ? s->hidac_ext3 : 0x00;
        }
        return s->hidac_cmd;

    case 0x3C7:
    case 0x3C8:
    case 0x3C9:
        s->hidac_cnt = 0;
        s->hidac_phase = 0;
        return vga_ioport_read(v, port);

    case 0x3CB:
        /* Segment Select 2: bit 4 of rd/wr (2 MB); bit 5 always 0 -> ET4000AX ID (vga.v:1406) */
        return (s->seg_rd & 0x10) | ((s->seg_wr >> 4) & 0x01);

    case 0x3CD:
        /* Segment Select: {seg_rd[3:0], seg_wr[3:0]} (vga.v:1407) */
        return ((s->seg_rd & 0x0F) << 4) | (s->seg_wr & 0x0F);

    case 0x3B4:
    case 0x3D4:
        return v->cr_index & 0x3F;

    case 0x3B5:
    case 0x3D5:
        return et4k_crtc_read(s, port, v->cr_index & 0x3F);

    default:
        return vga_ioport_read(v, port);
    }
}

static void et4k_vga_ioport_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    ET4000VGAState *s = opaque;
    VGACommonState *v = &s->vga;
    uint32_t port = (uint32_t)(addr + 0x3B0);

    if (size == 2) {
        et4k_vga_ioport_write(opaque, addr, val & 0xFF, 1);
        et4k_vga_ioport_write(opaque, addr + 1, (val >> 8) & 0xFF, 1);
        return;
    }

    if (et4k_io_ignored(v, port)) {
        return;
    }

    uint8_t b = (uint8_t)val;

    switch (port) {
    case 0x3BF:
        /* Hercules Compatibility (vga.v:382-383) */
        s->herc_window_enabled   = (b & 0x01) != 0;
        s->herc_2nd_page_enabled = (b & 0x02) != 0;
        return;

    case 0x3B8:
    case 0x3D8:
        /* Display Mode Control KEY (vga.v:385-386) */
        if (s->herc_window_enabled && s->herc_2nd_page_enabled) {
            s->dmc_bit_5_key = (b & 0x20) != 0;
            s->dmc_bit_7_key = (b & 0x80) != 0;
        }
        return;

    case 0x3C0:
        /* Intercept extended Attribute Controller AR16/AR17 writes (vga.v:1250-1251) */
        if (v->ar_flip_flop != 0) {
            uint8_t idx = v->ar_index & 0x1F;
            if (idx == 0x16) {
                s->ar16 = b;
                v->ar_flip_flop = 0;
                et4k_update_retrace_freq(s);
                return;
            }
            if (idx == 0x17) {
                s->ar17 = b;
                v->ar_flip_flop = 0;
                return;
            }
        }
        vga_ioport_write(v, port, b);
        return;

    case 0x3C4:
        /* ET4000AX sequencer index is 3-bit (vga.v:391) */
        v->sr_index = b & 0x07;
        return;

    case 0x3C5: {
        uint8_t idx = v->sr_index & 0x07;
        if (idx == 0x06) {
            s->sr06 = b;
            return;
        }
        if (idx == 0x07) {
            s->sr07 = b;
            return;
        }
        vga_ioport_write(v, port, b);
        return;
    }

    case 0x3C6:
        /* HiColor RAMDAC write state machine (STG1700 + AT&T 20C490):
         *   cnt < 4:  write PEL mask
         *   cnt == 4: write hidac_cmd (bit 4 arms STG1700 ext regs; bit 7 AT&T 20C490)
         *   cnt == 5: phase 0=idx_lo, phase 1=idx_hi, phase 2=write ext[idx++] */
        if (s->hidac_cnt < 4) {
            s->dac_mask = b;
            vga_ioport_write(v, port, b);
        } else if (s->hidac_cnt == 4) {
            s->hidac_cmd = b;
            s->hidac_phase = 0;
            et4k_update_retrace_freq(s);
        } else {
            switch (s->hidac_phase) {
            case 0:
                s->hidac_idx = b;
                s->hidac_phase = 1;
                break;
            case 1:
                s->hidac_phase = 2;
                break;
            default: {
                uint8_t idx = s->hidac_idx++;
                if (idx == 0x03) {
                    s->hidac_ext3 = b;
                    et4k_update_retrace_freq(s);
                }
                break;
            }
            }
        }
        return;

    case 0x3C7:
    case 0x3C8:
    case 0x3C9:
        s->hidac_cnt = 0;
        s->hidac_phase = 0;
        vga_ioport_write(v, port, b);
        return;

    case 0x3CB:
        /* Segment Select 2: bit 4 of rd/wr (2 MB), bit 5 ignored (vga.v:1103) */
        s->seg_rd = (s->seg_rd & 0x0F) | (b & 0x10);
        s->seg_wr = (s->seg_wr & 0x0F) | ((b & 0x01) << 4);
        return;

    case 0x3CD:
        /* Segment Select: bits [7:4]=rd[3:0], bits [3:0]=wr[3:0] (vga.v:1095) */
        s->seg_rd = (s->seg_rd & 0x10) | ((b >> 4) & 0x0F);
        s->seg_wr = (s->seg_wr & 0x10) | (b & 0x0F);
        return;

    case 0x3B4:
    case 0x3D4:
        /* ET4000AX CRTC index is 6-bit (vga.v:481) */
        v->cr_index = b & 0x3F;
        return;

    case 0x3B5:
    case 0x3D5:
        et4k_crtc_write(s, port, v->cr_index & 0x3F, b);
        return;

    default:
        vga_ioport_write(v, port, b);
        return;
    }
}

static const MemoryRegionOps et4k_vga_io_ops = {
    .read = et4k_vga_ioport_read,
    .write = et4k_vga_ioport_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 2,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

static uint64_t et4k_46e8_read(void *opaque, hwaddr addr, unsigned size)
{
    ET4000VGAState *s = opaque;
    return s->vse_46e8;
}

static void et4k_46e8_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    ET4000VGAState *s = opaque;
    s->vse_46e8 = (uint8_t)val;
}

static const MemoryRegionOps et4k_46e8_ops = {
    .read = et4k_46e8_read,
    .write = et4k_46e8_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 2,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

/* ============================================================================
 * 0xA0000..0xBFFFF Banked Memory Window (Chain-4 & Planar 4bpp SVGA)
 * ============================================================================ */

static inline bool et4k_chain4_linear_active(const ET4000VGAState *s, bool is_write)
{
    const VGACommonState *v = &s->vga;
    if (!(v->gr[VGA_GFX_MISC] & 0x01)) {
        return false; /* Text mode uses standard VGA planes 0/1/2 */
    }
    int mem_map = (v->gr[VGA_GFX_MISC] >> 2) & 3;
    if (mem_map > 1) {
        return false; /* B0000/B8000 windows */
    }
    if ((v->sr[VGA_SEQ_MEMORY_MODE] & VGA_SR04_CHN_4M) == 0) {
        return false; /* Planar mode (Mode-X or 4bpp SVGA) uses vga_mem with bank_offset */
    }
    /* In bank 0 with non-trivial VGA write mode / bitmask / ALU, preserve full VGA write ops */
    if (is_write && s->seg_wr == 0 &&
        ((v->gr[VGA_GFX_MODE] & 0x03) != 0 ||
         (v->gr[VGA_GFX_DATA_ROTATE] & 0x1F) != 0 ||
         v->gr[VGA_GFX_SR_ENABLE] != 0 ||
         v->gr[VGA_GFX_BIT_MASK] != 0xFF)) {
        return false;
    }
    return true;
}

static uint64_t et4k_legacy_mem_read(void *opaque, hwaddr addr, unsigned size)
{
    ET4000VGAState *s = opaque;
    VGACommonState *v = &s->vga;

    if (addr < 0x10000 && et4k_chain4_linear_active(s, false)) {
        uint32_t base = ((uint32_t)s->seg_rd << 16) + (uint32_t)addr;
        uint64_t ret = 0;
        for (unsigned i = 0; i < size; i++) {
            uint8_t b = (base + i < v->vram_size) ? v->vram_ptr[base + i] : 0xFF;
            ret |= (uint64_t)b << (i * 8);
        }
        return ret;
    }

    /* Planar SVGA banking (e.g. 800x600x16 / 1024x768x16) via VGACommonState bank_offset */
    bool planar_banked = (addr < 0x10000) && ((v->gr[VGA_GFX_MISC] & 0x01) != 0) &&
                         (((v->gr[VGA_GFX_MISC] >> 2) & 3) == 1);
    if (planar_banked) {
        v->bank_offset = (uint32_t)s->seg_rd << 16;
    }
    uint64_t ret = 0;
    for (unsigned i = 0; i < size; i++) {
        ret |= (uint64_t)vga_mem_readb(v, addr + i) << (i * 8);
    }
    v->bank_offset = 0;
    return ret;
}

static void et4k_legacy_mem_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    ET4000VGAState *s = opaque;
    VGACommonState *v = &s->vga;

    if (addr < 0x10000 && et4k_chain4_linear_active(s, true)) {
        uint32_t base = ((uint32_t)s->seg_wr << 16) + (uint32_t)addr;
        uint8_t plane_mask = v->sr[VGA_SEQ_PLANE_WRITE] & 0x0F;
        if (base < v->vram_size && plane_mask != 0) {
            for (unsigned i = 0; i < size && base + i < v->vram_size; i++) {
                if (plane_mask & (1U << ((base + i) & 3))) {
                    v->vram_ptr[base + i] = (uint8_t)(val >> (i * 8));
                }
            }
            memory_region_set_dirty(&v->vram, base, size);
        }
        return;
    }

    bool planar_banked = (addr < 0x10000) && ((v->gr[VGA_GFX_MISC] & 0x01) != 0) &&
                         (((v->gr[VGA_GFX_MISC] >> 2) & 3) == 1);
    if (planar_banked) {
        v->bank_offset = (uint32_t)s->seg_wr << 16;
    }
    for (unsigned i = 0; i < size; i++) {
        vga_mem_writeb(v, addr + i, (val >> (i * 8)) & 0xFF);
    }
    v->bank_offset = 0;
}

static const MemoryRegionOps et4k_legacy_mem_ops = {
    .read = et4k_legacy_mem_read,
    .write = et4k_legacy_mem_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 4,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

/* ============================================================================
 * VGACommonState SVGA Scanout Hooks (1:1 with vga.v:2705-2732 & z486_mister.sv)
 * ============================================================================ */

static int et4k_vga_get_bpp(VGACommonState *v)
{
    ET4000VGAState *s = container_of(v, ET4000VGAState, vga);
    return et4k_svga_bpp(s);
}

static void et4k_vga_get_resolution(VGACommonState *v, int *pwidth, int *pheight)
{
    ET4000VGAState *s = container_of(v, ET4000VGAState, vga);
    int bpp = et4k_svga_bpp(s);

    int hde = v->cr[VGA_CRTC_H_DISP] | ((s->cr3f & 0x02) << 7);
    int hbs = v->cr[VGA_CRTC_H_BLANK_START] | ((s->cr3f & 0x04) << 6);
    int h_vis = (hde <= hbs) ? (hde + 1) : (hbs + 1);

    int vde = v->cr[VGA_CRTC_V_DISP_END] |
              ((v->cr[VGA_CRTC_OVERFLOW] & 0x02) << 7) |
              ((v->cr[VGA_CRTC_OVERFLOW] & 0x40) << 3) |
              ((s->cr35 & 0x04) << 8);
    int vbs = v->cr[VGA_CRTC_V_BLANK_START] |
              ((v->cr[VGA_CRTC_OVERFLOW] & 0x08) << 5) |
              ((v->cr[VGA_CRTC_MAX_SCAN] & 0x20) << 4) |
              ((s->cr35 & 0x01) << 10);

    if (bpp == 0) {
        /* Standard VGA + 4bpp planar SVGA (e.g. 800x600x16, 1024x768x16) */
        int width = h_vis * 8;
        int height = vde + 1;
        if (s->cr35 & 0x80) {
            height *= 2; /* interlaced */
        }
        *pwidth = width;
        *pheight = height;
        return;
    }

    uint32_t off_words = v->cr[VGA_CRTC_OFFSET] | ((uint32_t)(s->cr3f & 0x80) << 1);
    int line_bytes = (int)(off_words << 3);
    int width;

    if (bpp == 24) {
        /* Exact match to z486_mister.sv:1567-1572: width_px = line_bytes / 3 */
        width = line_bytes ? (line_bytes / 3) : ((h_vis * 8) / 3);
    } else if (bpp == 15 || bpp == 16) {
        int h_px = h_vis * 8;
        if (line_bytes > 0 && h_px * 2 > line_bytes) {
            width = line_bytes / 2;
        } else {
            width = h_px;
        }
    } else {
        width = h_vis * 8;
    }

    int height = ((vde <= vbs) ? vde : vbs) + 1;
    if (s->cr35 & 0x80) {
        height *= 2; /* CR35[7] vertical interlace */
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

static void et4k_vga_get_params(VGACommonState *v, VGADisplayParams *params)
{
    ET4000VGAState *s = container_of(v, ET4000VGAState, vga);
    uint32_t off_words = v->cr[VGA_CRTC_OFFSET] | ((uint32_t)(s->cr3f & 0x80) << 1);
    params->line_offset = off_words << 3;
    params->start_addr = v->cr[VGA_CRTC_START_LO] |
                         ((uint32_t)v->cr[VGA_CRTC_START_HI] << 8) |
                         ((uint32_t)(s->cr33 & 0x0F) << 16);
    params->line_compare = v->cr[VGA_CRTC_LINE_COMPARE] |
                           ((v->cr[VGA_CRTC_OVERFLOW] & 0x10) << 4) |
                           ((v->cr[VGA_CRTC_MAX_SCAN] & 0x40) << 3) |
                           ((s->cr35 & 0x10) << 6);
    if (et4k_svga_bpp(s) != 0) {
        params->hpel = 0;
        params->hpel_split = false;
    } else {
        params->hpel = v->ar[VGA_ATC_PEL];
        params->hpel_split = (v->ar[VGA_ATC_MODE] & 0x20) != 0;
    }
}

/* ============================================================================
 * Device Reset & Realize
 * ============================================================================ */

static void et4k_vga_reset(DeviceState *dev)
{
    ET4000VGAState *s = ET4000AX(dev);
    vga_common_reset(&s->vga);

    s->vse_46e8 = 0x08;
    s->herc_window_enabled = false;
    s->herc_2nd_page_enabled = false;
    s->dmc_bit_5_key = false;
    s->dmc_bit_7_key = false;
    s->seg_rd = 0;
    s->seg_wr = 0;
    s->sr06 = 0;
    s->sr07 = 0;
    s->cr31 = 0;
    s->cr32 = 0;
    s->cr33 = 0;
    s->cr34 = 0;
    s->cr35 = 0;
    s->cr36 = 0;
    s->cr37 = 0;
    s->cr3f = 0;
    s->ar16 = 0;
    s->ar17 = 0;
    s->dac_mask = 0xFF;
    s->hidac_cnt = 0;
    s->hidac_cmd = 0;
    s->hidac_phase = 0;
    s->hidac_idx = 0;
    s->hidac_ext3 = 0;
}

static void et4k_vga_realize(DeviceState *dev, Error **errp)
{
    ISADevice *isadev = ISA_DEVICE(dev);
    ET4000VGAState *s = ET4000AX(dev);
    VGACommonState *v = &s->vga;

    v->vram_size_mb = ET4000_VRAM_SIZE_MB;
    vga_retrace_method = VGA_RETRACE_PRECISE;

    if (!vga_common_init(v, OBJECT(dev), errp)) {
        return;
    }

    v->get_bpp        = et4k_vga_get_bpp;
    v->get_resolution = et4k_vga_get_resolution;
    v->get_params     = et4k_vga_get_params;

    /* Do NOT set v->legacy_address_space: vga_update_memory_access() would
     * otherwise install a priority-2 chain4_alias at 0xA0000 pointing to bank 0,
     * shadowing s->legacy_mem (ET4000AX 0x3CD / 0x3CB banking). */
    v->legacy_address_space = NULL;
    v->con = qemu_graphic_console_create(dev, 0, v->hw_ops, v);

    /* Register VGA + ET4000AX I/O ports 0x3B0..0x3DF */
    memory_region_init_io(&s->vga_io, OBJECT(dev), &et4k_vga_io_ops, s,
                          "et4000-vga-io", 0x30);
    isa_register_ioport(isadev, &s->vga_io, 0x3B0);

    /* Register 0x46E8 Video Subsystem Enable */
    memory_region_init_io(&s->io_46e8, OBJECT(dev), &et4k_46e8_ops, s,
                          "et4000-vse-46e8", 2);
    isa_register_ioport(isadev, &s->io_46e8, 0x46E8);

    /* Register legacy 0xA0000..0xBFFFF banked VRAM window */
    memory_region_init_io(&s->legacy_mem, OBJECT(dev), &et4k_legacy_mem_ops, s,
                          "et4000-legacy-mem", 0x20000);
    memory_region_add_subregion_overlap(isa_address_space(isadev), 0x000A0000,
                                        &s->legacy_mem, 1);

    /* Load authentic Tseng ET4000AX V8.00N VBIOS (boot1.rom -> et4000ax.rom) */
    const char *rom = (s->romfile && s->romfile[0]) ? s->romfile : "et4000ax.rom";
    if (rom_add_vga(rom) < 0) {
        error_setg(errp, "et4000ax: failed to load VBIOS ROM '%s'", rom);
        return;
    }
}

static const VMStateDescription vmstate_et4000_vga = {
    .name = "et4000ax",
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_STRUCT(vga, ET4000VGAState, 0, vmstate_vga_common, VGACommonState),
        VMSTATE_UINT8(vse_46e8, ET4000VGAState),
        VMSTATE_BOOL(herc_window_enabled, ET4000VGAState),
        VMSTATE_BOOL(herc_2nd_page_enabled, ET4000VGAState),
        VMSTATE_BOOL(dmc_bit_5_key, ET4000VGAState),
        VMSTATE_BOOL(dmc_bit_7_key, ET4000VGAState),
        VMSTATE_UINT8(seg_rd, ET4000VGAState),
        VMSTATE_UINT8(seg_wr, ET4000VGAState),
        VMSTATE_UINT8(sr06, ET4000VGAState),
        VMSTATE_UINT8(sr07, ET4000VGAState),
        VMSTATE_UINT8(cr31, ET4000VGAState),
        VMSTATE_UINT8(cr32, ET4000VGAState),
        VMSTATE_UINT8(cr33, ET4000VGAState),
        VMSTATE_UINT8(cr34, ET4000VGAState),
        VMSTATE_UINT8(cr35, ET4000VGAState),
        VMSTATE_UINT8(cr36, ET4000VGAState),
        VMSTATE_UINT8(cr37, ET4000VGAState),
        VMSTATE_UINT8(cr3f, ET4000VGAState),
        VMSTATE_UINT8(ar16, ET4000VGAState),
        VMSTATE_UINT8(ar17, ET4000VGAState),
        VMSTATE_UINT8(dac_mask, ET4000VGAState),
        VMSTATE_UINT8(hidac_cnt, ET4000VGAState),
        VMSTATE_UINT8(hidac_cmd, ET4000VGAState),
        VMSTATE_UINT8(hidac_phase, ET4000VGAState),
        VMSTATE_UINT8(hidac_idx, ET4000VGAState),
        VMSTATE_UINT8(hidac_ext3, ET4000VGAState),
        VMSTATE_END_OF_LIST()
    }
};

static const Property et4000_vga_properties[] = {
    DEFINE_PROP_STRING("romfile", ET4000VGAState, romfile),
};

static void et4000_vga_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);

    dc->realize = et4k_vga_realize;
    device_class_set_legacy_reset(dc, et4k_vga_reset);
    dc->vmsd = &vmstate_et4000_vga;
    dc->desc = "Tseng Labs ET4000AX SVGA (z486_MiSTer 2MB + HiColor DAC)";
    device_class_set_props(dc, et4000_vga_properties);
    set_bit(DEVICE_CATEGORY_DISPLAY, dc->categories);
}

static const TypeInfo et4000_vga_info = {
    .name          = TYPE_ET4000AX,
    .parent        = TYPE_ISA_DEVICE,
    .instance_size = sizeof(ET4000VGAState),
    .class_init    = et4000_vga_class_init,
};

static void et4000_vga_register_types(void)
{
    type_register_static(&et4000_vga_info);
}

type_init(et4000_vga_register_types)
