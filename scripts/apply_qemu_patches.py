#!/usr/bin/env python3
"""
Idempotently apply the MiSTer AO486 hardware emulation patches to an upstream
QEMU 11.x source tree:
  1. Copy standalone `block/cue.c` (zero-copy .cue/.bin/.ccd/.img BlockDriver)
     and `hw/ide/mister_imgset.c` (ATA vendor command 0xFA matching MiSTer IMGSET.EXE).
  2. Wire `cue.c` into `block/meson.build` and `mister_imgset.c` into `hw/ide/meson.build`.
  3. Wire ATA 0xFA dispatch + `ide_is_pio_out` allowlist into `hw/ide/core.c`.
  4. Add one-shot ATAPI `UNIT_ATTENTION` (cdrom_changed 3->4->0) to `hw/ide/atapi.c`
     so DOS `XCDROM.SYS` (which omits REQUEST SENSE) handles hot CD swaps cleanly.
  5. Fix Miles AIL 2.x single-cycle DMA probe + DSP 0x80 IRQ status in `hw/audio/sb16.c`.
"""
from __future__ import annotations

import pathlib
import shutil
import sys


def patch_replace(path: pathlib.Path, marker: str, target: str, replacement: str) -> None:
    text = path.read_text(encoding="utf-8")
    if marker in text:
        print(f"  [ok] {path.name} already patched ({marker})")
        return
    if target not in text:
        raise RuntimeError(f"Expected anchor not found in {path}:\n{target[:200]}")
    path.write_text(text.replace(target, replacement, 1), encoding="utf-8")
    print(f"  [patched] {path}")


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: apply_qemu_patches.py <path-to-qemu-source-tree>", file=sys.stderr)
        return 2

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    qemu_dir = pathlib.Path(sys.argv[1]).resolve()
    if not (qemu_dir / "hw" / "ide" / "core.c").is_file():
        print(f"ERROR: Not a QEMU source tree: {qemu_dir}", file=sys.stderr)
        return 1

    # 1. Copy standalone C drivers
    for rel in ("block/cue.c", "hw/ide/mister_imgset.c"):
        src = repo_root / "qemu-src" / rel
        dst = qemu_dir / rel
        shutil.copy2(src, dst)
        print(f"  [copied] {rel}")

    # 2. block/meson.build
    patch_replace(
        qemu_dir / "block" / "meson.build",
        "'cue.c'",
        "  'crypto.c',\n",
        "  'crypto.c',\n  'cue.c',\n",
    )

    # 3. hw/ide/meson.build
    patch_replace(
        qemu_dir / "hw" / "ide" / "meson.build",
        "mister_imgset.c",
        "system_ss.add(when: 'CONFIG_IDE_CORE', if_true: files('core.c', 'atapi.c'))",
        "system_ss.add(when: 'CONFIG_IDE_CORE', if_true: files('core.c', 'atapi.c', 'mister_imgset.c'))",
    )

    # 4. hw/ide/core.c (extern decls + 0xFA command table + ide_is_pio_out)
    patch_replace(
        qemu_dir / "hw" / "ide" / "core.c",
        "cmd_mister_imgset",
        "#define SET_DSC (1u << 8)\n",
        "#define SET_DSC (1u << 8)\n\n"
        "/* MiSTer FPGA AO486 IMGSET vendor ATA command (0xFA) */\n"
        "extern bool cmd_mister_imgset(IDEState *s, uint8_t cmd);\n"
        "extern void mister_imgset_transfer_done(IDEState *s);\n",
    )
    patch_replace(
        qemu_dir / "hw" / "ide" / "core.c",
        "[0xFA]",
        "    [WIN_READ_NATIVE_MAX]         = { cmd_read_native_max, HD_CFA_OK | SET_DSC },\n};",
        "    [WIN_READ_NATIVE_MAX]         = { cmd_read_native_max, HD_CFA_OK | SET_DSC },\n"
        "    [0xFA]                        = { cmd_mister_imgset, ALL_OK },\n};",
    )
    patch_replace(
        qemu_dir / "hw" / "ide" / "core.c",
        "mister_imgset_transfer_done)",
        "    if (s->end_transfer_func == ide_sector_write ||\n"
        "        s->end_transfer_func == ide_atapi_cmd) {",
        "    if (s->end_transfer_func == ide_sector_write ||\n"
        "        s->end_transfer_func == ide_atapi_cmd ||\n"
        "        s->end_transfer_func == mister_imgset_transfer_done) {",
    )

    # 5. hw/ide/atapi.c (one-shot UNIT_ATTENTION + multi-track CUE TOC + MMC-2 format + CD-Audio)
    patch_replace(
        qemu_dir / "hw" / "ide" / "atapi.c",
        "s->cdrom_changed == 4",
        "    if (s->sense_key == UNIT_ATTENTION && !(cmd->flags & ALLOW_UA)) {",
        "    /* MiSTer AO486 one-shot media-change notification:\n"
        "     * cdrom_changed == 3: report UNIT_ATTENTION once (transition to 4).\n"
        "     * cdrom_changed == 4: if guest retries without REQUEST SENSE (like DOS\n"
        "     * XCDROM.SYS), clear sticky UNIT_ATTENTION so the retry succeeds cleanly. */\n"
        "    if (s->cdrom_changed == 4 && !(cmd->flags & ALLOW_UA)) {\n"
        "        s->sense_key = 0;\n"
        "        s->asc = 0;\n"
        "        s->cdrom_changed = 0;\n"
        "    }\n\n"
        "    if (s->sense_key == UNIT_ATTENTION && !(cmd->flags & ALLOW_UA)) {",
    )
    patch_replace(
        qemu_dir / "hw" / "ide" / "atapi.c",
        "s->cdrom_changed == 3",
        "        if (s->cdrom_changed == 1) {",
        "        if (s->cdrom_changed == 3) {\n"
        "            ide_atapi_cmd_error(s, UNIT_ATTENTION, ASC_MEDIUM_MAY_HAVE_CHANGED);\n"
        "            s->cdrom_changed = 4;\n"
        "        } else if (s->cdrom_changed == 1) {",
    )
    patch_replace(
        qemu_dir / "hw" / "ide" / "atapi.c",
        "bdrv_cue_read_toc",
        "static void cmd_read_toc_pma_atip(IDEState *s, uint8_t* buf)\n"
        "{\n"
        "    int format, msf, start_track, len;\n"
        "    int max_len;\n"
        "    uint64_t total_sectors = s->nb_sectors >> 2;\n\n"
        "    max_len = lduw_be_p(buf + 7);\n"
        "    format = buf[9] >> 6;\n"
        "    msf = (buf[1] >> 1) & 1;\n"
        "    start_track = buf[6];\n\n"
        "    switch(format) {\n"
        "    case 0:\n"
        "        len = cdrom_read_toc(total_sectors, buf, msf, start_track);\n"
        "        if (len < 0)\n"
        "            goto error_cmd;\n"
        "        ide_atapi_cmd_reply(s, len, max_len);\n"
        "        break;\n"
        "    case 1:\n"
        "        /* multi session : only a single session defined */\n"
        "        memset(buf, 0, 12);\n"
        "        buf[1] = 0x0a;\n"
        "        buf[2] = 0x01;\n"
        "        buf[3] = 0x01;\n"
        "        ide_atapi_cmd_reply(s, 12, max_len);\n"
        "        break;",
        "extern int bdrv_cue_read_toc(BlockDriverState *bs, uint8_t *buf, int msf, int start_track);\n\n"
        "static void cmd_read_sub_channel(IDEState *s, uint8_t *buf)\n"
        "{\n"
        "    int max_len = lduw_be_p(buf + 7);\n"
        "    int subq = (buf[2] >> 6) & 1;\n"
        "    uint8_t reply[16];\n"
        "    memset(reply, 0, sizeof(reply));\n"
        "    reply[1] = 0x15; /* No current audio status */\n"
        "    if (subq) {\n"
        "        reply[3] = 12;\n"
        "        reply[4] = 0x01; /* Current position */\n"
        "        reply[5] = 0x14;\n"
        "        reply[6] = 0x01;\n"
        "        reply[7] = 0x01;\n"
        "        memcpy(buf, reply, 16);\n"
        "        ide_atapi_cmd_reply(s, 16, max_len);\n"
        "    } else {\n"
        "        memcpy(buf, reply, 4);\n"
        "        ide_atapi_cmd_reply(s, 4, max_len);\n"
        "    }\n"
        "}\n\n"
        "static void cmd_play_audio_noop(IDEState *s, uint8_t *buf)\n"
        "{\n"
        "    (void)buf;\n"
        "    ide_atapi_cmd_ok(s);\n"
        "}\n\n"
        "static void cmd_read_toc_pma_atip(IDEState *s, uint8_t* buf)\n"
        "{\n"
        "    int format, msf, start_track, len;\n"
        "    int max_len;\n"
        "    uint64_t total_sectors = s->nb_sectors >> 2;\n\n"
        "    max_len = lduw_be_p(buf + 7);\n"
        "    format = (buf[2] & 0x0f) ? (buf[2] & 0x0f) : (buf[9] >> 6);\n"
        "    msf = (buf[1] >> 1) & 1;\n"
        "    start_track = buf[6];\n\n"
        "    switch(format) {\n"
        "    case 0:\n"
        "        len = bdrv_cue_read_toc(blk_bs(s->blk), buf, msf, start_track);\n"
        "        if (len < 0) {\n"
        "            len = cdrom_read_toc(total_sectors, buf, msf, start_track);\n"
        "        }\n"
        "        if (len < 0)\n"
        "            goto error_cmd;\n"
        "        ide_atapi_cmd_reply(s, len, max_len);\n"
        "        break;\n"
        "    case 1:\n"
        "        /* multi session : single session starting at Track 1 (DATA, LBA 0) */\n"
        "        memset(buf, 0, 12);\n"
        "        buf[1] = 0x0a;\n"
        "        buf[2] = 0x01;\n"
        "        buf[3] = 0x01;\n"
        "        buf[5] = 0x14;\n"
        "        buf[6] = 0x01;\n"
        "        ide_atapi_cmd_reply(s, 12, max_len);\n"
        "        break;",
    )
    patch_replace(
        qemu_dir / "hw" / "ide" / "atapi.c",
        "cmd_read_sub_channel,",
        "    [ 0x43 ] = { cmd_read_toc_pma_atip,             CHECK_READY },",
        "    [ 0x42 ] = { cmd_read_sub_channel,              CHECK_READY },\n"
        "    [ 0x43 ] = { cmd_read_toc_pma_atip,             CHECK_READY },\n"
        "    [ 0x45 ] = { cmd_play_audio_noop,               CHECK_READY },\n"
        "    [ 0x47 ] = { cmd_play_audio_noop,               CHECK_READY },\n"
        "    [ 0x4b ] = { cmd_play_audio_noop,               CHECK_READY },\n"
        "    [ 0x4e ] = { cmd_play_audio_noop,               CHECK_READY },",
    )

    # 6. hw/audio/sb16.c (Miles AIL 2.x / Sierra probe, DSP 0x80 IRQ status, DSP 0xE2 DMA ID)
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "int e2_pending;",
        "    int nzero;\n",
        "    int nzero;\n"
        "    int e2_value;\n"
        "    int e2_count;\n"
        "    int e2_pending;\n",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "s->dma_running && s->dma_auto == 0 && s->left_till_irq > 0 && s->left_till_irq <= 64",
        "static void aux_timer (void *opaque)\n"
        "{\n"
        "    SB16State *s = opaque;\n"
        "    s->can_write = 1;\n"
        "    qemu_irq_raise (s->pic);\n"
        "}",
        "static void aux_timer (void *opaque)\n"
        "{\n"
        "    SB16State *s = opaque;\n"
        "    s->can_write = 1;\n"
        "    if (s->dma_running && s->dma_auto == 0 && s->left_till_irq > 0 && s->left_till_irq <= 64) {\n"
        "        int dma = s->use_hdma ? s->hdma : s->dma;\n"
        "        IsaDma *isa_dma = s->use_hdma ? s->isa_hdma : s->isa_dma;\n"
        "        IsaDmaClass *k = ISADMA_GET_CLASS(isa_dma);\n"
        "        s->left_till_irq = s->block_size;\n"
        "        s->mixer_regs[0x82] |= (dma & 4) ? 2 : 1;\n"
        "        qemu_irq_raise (s->pic);\n"
        "        control (s, 0);\n"
        "        speaker (s, 0);\n"
        "        k->release_DREQ(isa_dma, dma);\n"
        "        return;\n"
        "    }\n"
        "    s->mixer_regs[0x82] |= 1;\n"
        "    qemu_irq_raise (s->pic);\n"
        "}",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "Schedule aux_ts in 3us",
        "    continue_dma8 (s);\n"
        "    speaker (s, 1);\n"
        "}",
        "    continue_dma8 (s);\n"
        "    speaker (s, 1);\n"
        "    /* Short single-cycle DMA probes (Sierra 1991 AUDBLAST.DRV, Miles AIL 2.x):\n"
        "     * Schedule aux_ts in 3us to land squarely inside the probe loop. */\n"
        "    if (!s->dma_auto && s->block_size > 0 && s->block_size <= 64 && s->aux_ts) {\n"
        "        timer_mod(s->aux_ts, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 3000);\n"
        "    }\n"
        "}",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "ticks < NANOSECONDS_PER_SECOND / 1024) {\n                    s->mixer_regs[0x82] |= 1;",
        "                if (ticks < NANOSECONDS_PER_SECOND / 1024) {\n"
        "                    qemu_irq_raise (s->pic);\n"
        "                }",
        "                if (ticks < NANOSECONDS_PER_SECOND / 1024) {\n"
        "                    s->mixer_regs[0x82] |= 1;\n"
        "                    qemu_irq_raise (s->pic);\n"
        "                }",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "e2_incr_table",
        "        case 0xe2:\n"
        "#if DEBUG\n"
        "            d0 = dsp_get_data (s);\n"
        "            printf (\"E2 = %#x\\n\", d0);\n"
        "#endif\n"
        "            break;",
        "        case 0xe2:\n"
        "            {\n"
        "                static const int e2_incr_table[4][9] = {\n"
        "                    {  0x01, -0x02, -0x04,  0x08, -0x10,  0x20,  0x40, -0x80, -106 },\n"
        "                    { -0x01,  0x02, -0x04,  0x08,  0x10, -0x20,  0x40, -0x80,  165 },\n"
        "                    { -0x01,  0x02,  0x04, -0x08,  0x10, -0x20, -0x40,  0x80, -151 },\n"
        "                    {  0x01, -0x02,  0x04, -0x08, -0x10,  0x20, -0x40,  0x80,   90 },\n"
        "                };\n"
        "                IsaDmaClass *k = ISADMA_GET_CLASS(s->isa_dma);\n"
        "                d0 = dsp_get_data (s);\n"
        "                for (int i = 0; i < 8; i++) {\n"
        "                    if ((d0 >> i) & 1) {\n"
        "                        s->e2_value += e2_incr_table[s->e2_count % 4][i];\n"
        "                    }\n"
        "                }\n"
        "                s->e2_value += e2_incr_table[s->e2_count % 4][8];\n"
        "                s->e2_count++;\n"
        "                s->e2_pending = 1;\n"
        "                k->hold_DREQ(s->isa_dma, s->dma);\n"
        "                k->schedule(s->isa_dma);\n"
        "            }\n"
        "            break;",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "s->e2_value = 0xaa;",
        "    s->cmd = -1;\n",
        "    s->cmd = -1;\n"
        "    s->e2_value = 0xaa;\n"
        "    s->e2_count = 0;\n"
        "    s->e2_pending = 0;\n",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "if (s->e2_pending && nchan == s->dma",
        "    SB16State *s = opaque;\n"
        "    int till, copy, written, free;\n\n"
        "    if (s->block_size <= 0) {",
        "    SB16State *s = opaque;\n"
        "    int till, copy, written, free;\n\n"
        "    if (s->e2_pending && nchan == s->dma && dma_len > 0) {\n"
        "        uint8_t b = (uint8_t)(s->e2_value & 0xff);\n"
        "        IsaDmaClass *k = ISADMA_GET_CLASS(s->isa_dma);\n"
        "        k->write_memory(s->isa_dma, nchan, &b, dma_pos, 1);\n"
        "        s->e2_pending = 0;\n"
        "        k->release_DREQ(s->isa_dma, s->dma);\n"
        "        return (dma_pos + 1) % dma_len;\n"
        "    }\n\n"
        "    if (s->block_size <= 0) {",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "s->left_till_irq <= 64 && dma_len > 0",
        "    if (s->voice) {\n"
        "        free = s->audio_free & ~s->align;\n"
        "        if ((free <= 0) || !dma_len) {\n"
        "            return dma_pos;\n"
        "        }\n"
        "    }",
        "    if (s->voice) {\n"
        "        free = s->audio_free & ~s->align;\n"
        "        if ((free <= 0) || !dma_len) {\n"
        "            /* Miles AIL 2.x (sbpdig.adv / a32sbpdg.dll) probes SB DMA/IRQ with\n"
        "             * a tiny single-cycle transfer and a tight CPU spinloop that times\n"
        "             * out before the 10ms host audio timer ticks under fast TCG. */\n"
        "            if (s->dma_auto == 0 && s->left_till_irq > 0 && s->left_till_irq <= 64 && dma_len > 0) {\n"
        "                free = s->left_till_irq;\n"
        "            } else {\n"
        "                return dma_pos;\n"
        "            }\n"
        "        }\n"
        "    }",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "if (written == 0 && s->dma_auto == 0",
        "    written = write_audio (s, nchan, dma_pos, dma_len, copy);\n"
        "    dma_pos = (dma_pos + written) % dma_len;",
        "    written = write_audio (s, nchan, dma_pos, dma_len, copy);\n"
        "    if (written == 0 && s->dma_auto == 0 && s->left_till_irq > 0 && s->left_till_irq <= 64) {\n"
        "        written = copy;\n"
        "    }\n"
        "    dma_pos = (dma_pos + written) % dma_len;",
    )

    # 7. hw/display/vga.c (precise retrace CR10, bounds safety, post_load refresh)
    patch_replace(
        qemu_dir / "hw" / "display" / "vga.c",
        "if (vtotal_lines > 0 && r->vstart >= vtotal_lines)",
        "    r->vstart = vretr_start_line;\n"
        "    r->vend = r->vstart + vretr_end_line + 1;",
        "    r->vstart = vretr_start_line;\n"
        "    if (vtotal_lines > 0 && r->vstart >= vtotal_lines) {\n"
        "        r->vstart = vtotal_lines > 4 ? vtotal_lines - 4 : 0;\n"
        "    }\n"
        "    r->vend = r->vstart + vretr_end_line + 1;\n"
        "    if (vtotal_lines > 0 && r->vend >= vtotal_lines) {\n"
        "        r->vend = vtotal_lines - 1;\n"
        "    }",
    )
    patch_replace(
        qemu_dir / "hw" / "display" / "vga.c",
        "case VGA_CRTC_V_SYNC_START:",
        "        case VGA_CRTC_V_TOTAL:\n"
        "        case VGA_CRTC_OVERFLOW:\n"
        "        case VGA_CRTC_V_SYNC_END:",
        "        case VGA_CRTC_V_TOTAL:\n"
        "        case VGA_CRTC_OVERFLOW:\n"
        "        case VGA_CRTC_V_SYNC_START:\n"
        "        case VGA_CRTC_V_SYNC_END:",
    )
    patch_replace(
        qemu_dir / "hw" / "display" / "vga.c",
        "if (s->update_retrace_info) {\n        s->update_retrace_info(s);",
        "    vbe_update_vgaregs(s);\n"
        "    vga_update_memory_access(s);\n"
        "    return 0;",
        "    vbe_update_vgaregs(s);\n"
        "    vga_update_memory_access(s);\n"
        "    if (s->update_retrace_info) {\n"
        "        s->update_retrace_info(s);\n"
        "    }\n"
        "    return 0;",
    )
    print("All MiSTer AO486 QEMU patches applied cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
