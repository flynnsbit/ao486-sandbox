#!/usr/bin/env python3
"""
Idempotently apply the MiSTer AO486 hardware emulation patches to an upstream
QEMU 11.x source tree:
  1. Copy standalone `block/cue.c` (zero-copy .cue/.bin/.ccd/.img BlockDriver)
     and `hw/ide/mister_imgset.c` (ATA vendor command 0xFA matching MiSTer IMGSET.EXE).
  2. Wire `cue.c` into `block/meson.build` and `mister_imgset.c` into `hw/ide/meson.build`.
  3. Wire ATA 0xFA dispatch + `ide_is_pio_out` allowlist into `hw/ide/core.c`.
  4. Patch `hw/ide/atapi.c`: one-shot ATAPI `UNIT_ATTENTION` (XCDROM.SYS), multi-track
     CUE TOC + MMC-2 format=1, and advancing 75 fps Red Book CD-Audio (`0x42/45/47/4B/4E`).
  5. Patch `hw/audio/sb16.c`: DSP `0xE2` DMA ID, `10us` virtual-clock single-cycle probe
     timer (`dma_cmd8` & `dma_cmd`), `control()` voice activation order, CT1741 16-bit PCM
     8-bit DMA fallback when mixer `0x81` disables HDMA, and `fmt_bits == 16` IRQ bit.
  6. Patch `hw/display/vga.c`: precise retrace CR10 + bounds + `post_load`, and ET4000 /
     MiSTer AO486 PAS attribute behavior (do not blank active graphics mode when `ar_index`
     bit 5 is 0).
  7. Generate `roms/vgabios-ao486.bin` from `pc-bios/vgabios-stdvga.bin` with a 32-bit
     VBE 2.0 `INT 10h AX=4F0Ah` Protected-Mode Interface (`SetWindow`/`SetDisplayStart`/
     `SetPaletteData`) and a 28-mode classic DOS SVGA cap.
"""
from __future__ import annotations

import pathlib
import shutil
import struct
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


def build_vgabios_ao486(src_rom: pathlib.Path, out_rom: pathlib.Path) -> None:
    """Patch SeaVGABIOS with VBE 2.0 4F0Ah 32-bit PM interface + 28-mode cap."""
    rom = bytearray(src_rom.read_bytes())
    rom_len = rom[2] * 512

    # Verify exact SeaVGABIOS v1.16/1.17 anchors in qemu-11.1.4 pc-bios/vgabios-stdvga.bin
    if (
        rom[0x3e66:0x3e6f] != bytes.fromhex("67807def0a0f84ea08")
        or rom[0x4842:0x484f] != bytes.fromhex("67668b45f067c7401c4f01eb20")
        or rom[0x486f:0x487d] != bytes.fromhex("8d66f4665b665e665f665dc20200")
        or rom[0x3f70:0x3f77] != bytes.fromhex("6681c2fe000000")
    ):
        print("  [skip] vgabios-stdvga.bin layout differs from QEMU 11.1.4 SeaVGABIOS; skipping ROM patch")
        return

    HANDLER_ADDR = 0x9930
    TABLE_ADDR = 0x9960

    # 1) 32-bit SetWindow: BH=0, BL=win, DX=bank -> Bochs VBE 0x01CE index 5 / 0x01CF
    pm_setwin = bytes.fromhex(
        "50"            # push eax
        "52"            # push edx
        "89d0"          # mov eax, edx
        "66bace01"      # mov dx, 0x01ce
        "50"            # push eax
        "66b80500"      # mov ax, 5 (VBE_DISPI_INDEX_BANK)
        "66ef"          # out dx, ax
        "58"            # pop eax
        "42"            # inc edx (0x01cf)
        "66ef"          # out dx, ax
        "5a"            # pop edx
        "58"            # pop eax
        "c3"            # ret
    )

    # 2) 32-bit SetDisplayStart: write VGA CRTC 0x0C/0x0D
    pm_setdisp = bytes.fromhex(
        "50"            # push eax
        "52"            # push edx
        "66bad403"      # mov dx, 0x03d4
        "b00c"          # mov al, 0x0c
        "88ec"          # mov ah, ch
        "66ef"          # out dx, ax
        "b00d"          # mov al, 0x0d
        "88cc"          # mov ah, cl
        "66ef"          # out dx, ax
        "5a"            # pop edx
        "58"            # pop eax
        "c3"            # ret
    )

    # 3) 32-bit SetPaletteData: BL=0/80h, CX=count, DX=start, ES:EDI=[B,G,R,pad]*count
    wait_blk = bytes.fromhex(
        "66bada03"      # mov dx, 0x03da
        "ec"            # .w1: in al, dx
        "a808"          # test al, 0x08
        "74fb"          # jz .w1 (-5)
        "8b542404"      # mov edx, [esp+4]
    )
    loop_body = bytes.fromhex(
        "268a4702"      # es mov al, [edi+2] (R)
        "ee"            # out dx, al
        "268a4701"      # es mov al, [edi+1] (G)
        "ee"            # out dx, al
        "268a07"        # es mov al, [edi]   (B)
        "ee"            # out dx, al
        "83c704"        # add edi, 4
        "49"            # dec ecx
    )
    loop_blk = loop_body + bytes([0x75, (-len(loop_body) - 2) & 0xFF])
    pm_setpal = (
        bytes.fromhex("50515257")
        + bytes.fromhex("f6c380")
        + bytes([0x74, len(wait_blk)])
        + wait_blk
        + bytes.fromhex("88d066bac803ee420fb7c9")
        + bytes([0xE3, len(loop_blk)])
        + loop_blk
        + bytes.fromhex("5f5a5958c3")
    )

    off_win = 8
    off_disp = off_win + len(pm_setwin)
    off_pal = off_disp + len(pm_setdisp)
    pm_table = struct.pack("<HHHH", off_win, off_disp, off_pal, 0) + pm_setwin + pm_setdisp + pm_setpal
    assert TABLE_ADDR + len(pm_table) < rom_len - 1

    # 16-bit SeaVGABIOS handler for INT 10h AX=4F0Ah at 0x9930
    h = bytearray()
    h += bytes.fromhex("67668b45f0")                                   # mov eax, [ebp-0x10] (regs)
    h += bytes.fromhex("6780781000")                                   # cmp byte ptr [eax+0x10], 0 (bl==0)
    jne_pos = len(h)
    h += bytes.fromhex("0f850000")                                     # jne 0x4842 (fail 0x014f)
    h += bytes.fromhex("8cc9")                                         # mov cx, cs
    h += bytes.fromhex("67894802")                                     # regs->es = cs
    h += bytes.fromhex("67c74004") + struct.pack("<H", TABLE_ADDR)     # regs->di = TABLE_ADDR
    h += bytes.fromhex("67c74018") + struct.pack("<H", len(pm_table))  # regs->cx = len(pm_table)
    h += bytes.fromhex("67c7401c4f00")                                 # regs->ax = 0x004f
    jmp_pos = len(h)
    h += bytes.fromhex("e90000")                                       # jmp 0x486f (epilogue)

    struct.pack_into("<H", h, jne_pos + 2, (0x4842 - (HANDLER_ADDR + jne_pos + 4)) & 0xFFFF)
    struct.pack_into("<H", h, jmp_pos + 1, (0x486F - (HANDLER_ADDR + jmp_pos + 3)) & 0xFFFF)
    assert HANDLER_ADDR + len(h) <= TABLE_ADDR

    # Wire case 0x0a -> 0x9930, cap VBE mode list to 28 classic DOS modes (0x22..0x5a)
    struct.pack_into("<H", rom, 0x3E6D, (HANDLER_ADDR - 0x3E6F) & 0xFFFF)
    rom[0x3F73] = 0x5A
    rom[HANDLER_ADDR : HANDLER_ADDR + len(h)] = h
    rom[TABLE_ADDR : TABLE_ADDR + len(pm_table)] = pm_table

    # Recompute Option ROM checksum
    rom[rom_len - 1] = (rom[rom_len - 1] - (sum(rom[:rom_len]) & 0xFF)) & 0xFF
    assert (sum(rom[:rom_len]) & 0xFF) == 0

    out_rom.parent.mkdir(parents=True, exist_ok=True)
    out_rom.write_bytes(rom)
    print(f"  [generated] {out_rom} (VBE 2.0 4F0Ah PM stub + 28-mode cap, checksum=0)")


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
    for rel in ("block/cue.c", "hw/ide/mister_imgset.c", "hw/display/s3_vga.c"):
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

    # 3b. hw/display/meson.build (S3 Vision864 / Trio64 SVGA + 8514/A 2D accelerator)
    patch_replace(
        qemu_dir / "hw" / "display" / "meson.build",
        "s3_vga.c",
        "system_ss.add(when: 'CONFIG_VGA_PCI', if_true: files('vga-pci.c'))",
        "system_ss.add(when: 'CONFIG_VGA_PCI', if_true: files('vga-pci.c', 's3_vga.c'))",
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

    # 5. hw/ide/atapi.c (one-shot UNIT_ATTENTION + multi-track CUE TOC + MMC-2 + 75fps CD-Audio)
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
        "atapi_cdda",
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
        "/* Simulated ATAPI Red Book CD-Audio playback state (matches MiSTer AO486 CD-DA) */\n"
        "static struct {\n"
        "    int status;          /* 0x11=playing, 0x12=paused, 0x13=completed, 0x15=no status */\n"
        "    uint32_t start_lba;\n"
        "    uint32_t end_lba;\n"
        "    int64_t start_ns;\n"
        "    uint32_t paused_lba;\n"
        "} atapi_cdda = { 0x15, 0, 0, 0, 0 };\n\n"
        "static uint32_t cdda_msf_to_lba(uint8_t m, uint8_t s, uint8_t f)\n"
        "{\n"
        "    uint32_t total = (uint32_t)m * 60 * 75 + (uint32_t)s * 75 + f;\n"
        "    return total >= 150 ? total - 150 : 0;\n"
        "}\n\n"
        "static void cdda_lba_to_msf(uint32_t lba, uint8_t *m, uint8_t *s, uint8_t *f)\n"
        "{\n"
        "    uint32_t t = lba + 150;\n"
        "    *m = (uint8_t)(t / (60 * 75));\n"
        "    *s = (uint8_t)((t / 75) % 60);\n"
        "    *f = (uint8_t)(t % 75);\n"
        "}\n\n"
        "static uint32_t cdda_current_lba(void)\n"
        "{\n"
        "    if (atapi_cdda.status == 0x11) {\n"
        "        int64_t elapsed_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - atapi_cdda.start_ns;\n"
        "        if (elapsed_ns < 0) {\n"
        "            elapsed_ns = 0;\n"
        "        }\n"
        "        uint64_t frames = (uint64_t)elapsed_ns * 75 / NANOSECONDS_PER_SECOND;\n"
        "        uint32_t cur = atapi_cdda.start_lba + (uint32_t)frames;\n"
        "        if (atapi_cdda.end_lba > atapi_cdda.start_lba && cur >= atapi_cdda.end_lba) {\n"
        "            atapi_cdda.status = 0x13;\n"
        "            return atapi_cdda.end_lba;\n"
        "        }\n"
        "        return cur;\n"
        "    }\n"
        "    if (atapi_cdda.status == 0x12) {\n"
        "        return atapi_cdda.paused_lba;\n"
        "    }\n"
        "    return atapi_cdda.end_lba;\n"
        "}\n\n"
        "static void cmd_read_sub_channel(IDEState *s, uint8_t *buf)\n"
        "{\n"
        "    int max_len = lduw_be_p(buf + 7);\n"
        "    int msf = (buf[1] >> 1) & 1;\n"
        "    int subq = (buf[2] >> 6) & 1;\n"
        "    uint32_t cur_lba = cdda_current_lba();\n"
        "    uint32_t rel_lba = cur_lba >= atapi_cdda.start_lba ? cur_lba - atapi_cdda.start_lba : 0;\n"
        "    uint8_t reply[16];\n"
        "    memset(reply, 0, sizeof(reply));\n"
        "    reply[1] = (uint8_t)atapi_cdda.status;\n"
        "    if (subq || buf[3] == 0x01) {\n"
        "        reply[3] = 12;\n"
        "        reply[4] = 0x01;\n"
        "        reply[5] = (atapi_cdda.status == 0x11 || atapi_cdda.status == 0x12) ? 0x10 : 0x14;\n"
        "        reply[6] = (atapi_cdda.status == 0x11 || atapi_cdda.status == 0x12) ? 0x02 : 0x01;\n"
        "        reply[7] = 0x01;\n"
        "        if (msf) {\n"
        "            cdda_lba_to_msf(cur_lba, &reply[9], &reply[10], &reply[11]);\n"
        "            cdda_lba_to_msf(rel_lba, &reply[13], &reply[14], &reply[15]);\n"
        "        } else {\n"
        "            stl_be_p(reply + 8, cur_lba);\n"
        "            stl_be_p(reply + 12, rel_lba);\n"
        "        }\n"
        "        memcpy(buf, reply, 16);\n"
        "        ide_atapi_cmd_reply(s, 16, max_len);\n"
        "    } else {\n"
        "        memcpy(buf, reply, 4);\n"
        "        ide_atapi_cmd_reply(s, 4, max_len);\n"
        "    }\n"
        "}\n\n"
        "static void cmd_play_audio_noop(IDEState *s, uint8_t *buf)\n"
        "{\n"
        "    switch (buf[0]) {\n"
        "    case 0x45:\n"
        "        atapi_cdda.start_lba = ldl_be_p(buf + 2);\n"
        "        atapi_cdda.end_lba = atapi_cdda.start_lba + lduw_be_p(buf + 7);\n"
        "        atapi_cdda.start_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);\n"
        "        atapi_cdda.status = (atapi_cdda.end_lba > atapi_cdda.start_lba) ? 0x11 : 0x13;\n"
        "        break;\n"
        "    case 0x47:\n"
        "        atapi_cdda.start_lba = cdda_msf_to_lba(buf[3], buf[4], buf[5]);\n"
        "        atapi_cdda.end_lba = cdda_msf_to_lba(buf[6], buf[7], buf[8]);\n"
        "        atapi_cdda.start_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);\n"
        "        atapi_cdda.status = (atapi_cdda.end_lba > atapi_cdda.start_lba) ? 0x11 : 0x13;\n"
        "        break;\n"
        "    case 0x4b:\n"
        "        if (buf[8] & 1) {\n"
        "            if (atapi_cdda.status == 0x12) {\n"
        "                atapi_cdda.start_lba = atapi_cdda.paused_lba;\n"
        "                atapi_cdda.start_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);\n"
        "                atapi_cdda.status = 0x11;\n"
        "            }\n"
        "        } else if (atapi_cdda.status == 0x11) {\n"
        "            atapi_cdda.paused_lba = cdda_current_lba();\n"
        "            atapi_cdda.status = 0x12;\n"
        "        }\n"
        "        break;\n"
        "    case 0x4e:\n"
        "        atapi_cdda.status = 0x15;\n"
        "        break;\n"
        "    default:\n"
        "        break;\n"
        "    }\n"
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

    # 6. hw/audio/sb16.c (DSP 0xE2, 10us probe timer, CT1741 8-bit DMA fallback, voice order)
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
        "audio_be_set_active_out(s->audio_be, s->voice, 1);\n        k->hold_DREQ",
        "    if (hold) {\n"
        "        k->hold_DREQ(isa_dma, dma);\n"
        "        audio_be_set_active_out(s->audio_be, s->voice, 1);\n"
        "    }",
        "    if (hold) {\n"
        "        audio_be_set_active_out(s->audio_be, s->voice, 1);\n"
        "        k->hold_DREQ(isa_dma, dma);\n"
        "    }",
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
        "        s->mixer_regs[0x82] |= (s->fmt_bits == 16) ? 2 : 1;\n"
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
        "QEMU_CLOCK_VIRTUAL) + 50000",
        "    continue_dma8 (s);\n"
        "    speaker (s, 1);\n"
        "}",
        "    continue_dma8 (s);\n"
        "    speaker (s, 1);\n"
        "    if (!s->dma_auto && s->block_size > 0 && s->block_size <= 64 && s->aux_ts) {\n"
        "        timer_mod(s->aux_ts, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 50000);\n"
        "    }\n"
        "}",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "(s->mixer_regs[0x81] & 0xe0) != 0",
        "static void dma_cmd (SB16State *s, uint8_t cmd, uint8_t d0, int dma_len)\n"
        "{\n"
        "    s->use_hdma = cmd < 0xc0;",
        "static void dma_cmd (SB16State *s, uint8_t cmd, uint8_t d0, int dma_len)\n"
        "{\n"
        "    /* On real SB16 (CT1741), 16-bit commands (0xB0..0xBF) fall back to the\n"
        "     * 8-bit DMA channel when mixer reg 0x81 has no 16-bit DMA bits (5..7) set. */\n"
        "    s->use_hdma = (cmd < 0xc0) && ((s->mixer_regs[0x81] & 0xe0) != 0);",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "control (s, 1);\n    speaker (s, 1);\n    if (!s->dma_auto",
        "    control (s, 1);\n"
        "    speaker (s, 1);\n"
        "}",
        "    control (s, 1);\n"
        "    speaker (s, 1);\n"
        "    if (!s->dma_auto && s->block_size > 0 && s->block_size <= 64 && s->aux_ts) {\n"
        "        timer_mod(s->aux_ts, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 50000);\n"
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
        "s->mixer_regs[0x82] |= (s->fmt_bits == 16) ? 2 : 1;\n        qemu_irq_raise (s->pic);\n        if (s->dma_auto == 0)",
        "        s->mixer_regs[0x82] |= (nchan & 4) ? 2 : 1;\n"
        "        qemu_irq_raise (s->pic);\n"
        "        if (s->dma_auto == 0)",
        "        s->mixer_regs[0x82] |= (s->fmt_bits == 16) ? 2 : 1;\n"
        "        qemu_irq_raise (s->pic);\n"
        "        if (s->dma_auto == 0)",
    )

    # 7. hw/display/vga.c (precise retrace CR10, bounds, post_load, and PAS graphics fix)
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
        "!(s->gr[VGA_GFX_MISC] & VGA_GR06_GRAPHICS_MODE)",
        "        if (!(s->ar_index & 0x20)) {\n"
        "            graphic_mode = GMODE_BLANK;",
        "        if (!(s->ar_index & 0x20) && !(s->gr[VGA_GFX_MISC] & VGA_GR06_GRAPHICS_MODE)) {\n"
        "            graphic_mode = GMODE_BLANK;",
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

    # 8. hw/timer/i8254.c + i8254_common.c: Intel 8254 PIT Mode 6/7 aliasing
    # (M2 is don't-care for modes 2 & 3; Chris Sawyer's Transport Tycoon & TTDLX
    # write 0x3E = Mode 7 to port 0x43, which upstream QEMU drops into one-shot mode 0).
    patch_replace(
        qemu_dir / "hw" / "timer" / "i8254.c",
        "if (s->mode >= 6) {",
        "                s->mode = (val >> 1) & 7;\n"
        "                s->bcd = val & 1;",
        "                s->mode = (val >> 1) & 7;\n"
        "                /* Intel 8254 datasheet: M2 is don't-care for modes 2 & 3 (6->2, 7->3) */\n"
        "                if (s->mode >= 6) {\n"
        "                    s->mode -= 4;\n"
        "                }\n"
        "                s->bcd = val & 1;",
    )
    patch_replace(
        qemu_dir / "hw" / "timer" / "i8254_common.c",
        "    case 2:\n    case 6:\n        if ((d % s->count)",
        "    case 2:\n"
        "        if ((d % s->count) == 0 && d != 0) {\n"
        "            out = 1;\n"
        "        } else {\n"
        "            out = 0;\n"
        "        }\n"
        "        break;\n"
        "    case 3:\n"
        "        out = (d % s->count) < ((s->count + 1) >> 1);\n"
        "        break;",
        "    case 2:\n"
        "    case 6:\n"
        "        if ((d % s->count) == 0 && d != 0) {\n"
        "            out = 1;\n"
        "        } else {\n"
        "            out = 0;\n"
        "        }\n"
        "        break;\n"
        "    case 3:\n"
        "    case 7:\n"
        "        out = (d % s->count) < ((s->count + 1) >> 1);\n"
        "        break;",
    )
    patch_replace(
        qemu_dir / "hw" / "timer" / "i8254_common.c",
        "    case 2:\n    case 6:\n        base = QEMU_ALIGN_DOWN",
        "    case 2:\n"
        "        base = QEMU_ALIGN_DOWN(d, s->count);\n"
        "        if ((d - base) == 0 && d != 0) {\n"
        "            next_time = base + s->count;\n"
        "        } else {\n"
        "            next_time = base + s->count + 1;\n"
        "        }\n"
        "        break;\n"
        "    case 3:\n"
        "        base = QEMU_ALIGN_DOWN(d, s->count);\n"
        "        period2 = ((s->count + 1) >> 1);\n"
        "        if ((d - base) < period2) {\n"
        "            next_time = base + period2;\n"
        "        } else {\n"
        "            next_time = base + s->count;\n"
        "        }\n"
        "        break;",
        "    case 2:\n"
        "    case 6:\n"
        "        base = QEMU_ALIGN_DOWN(d, s->count);\n"
        "        if ((d - base) == 0 && d != 0) {\n"
        "            next_time = base + s->count;\n"
        "        } else {\n"
        "            next_time = base + s->count + 1;\n"
        "        }\n"
        "        break;\n"
        "    case 3:\n"
        "    case 7:\n"
        "        base = QEMU_ALIGN_DOWN(d, s->count);\n"
        "        period2 = ((s->count + 1) >> 1);\n"
        "        if ((d - base) < period2) {\n"
        "            next_time = base + period2;\n"
        "        } else {\n"
        "            next_time = base + s->count;\n"
        "        }\n"
        "        break;",
    )

    patch_replace(
        qemu_dir / "hw" / "display" / "vga.c",
        "if (depth == 0 && shift_control == 0)",
        "    if (shift_control == 0) {\n"
        "        full_update |= update_palette16(s);\n"
        "        if (sr(s, VGA_SEQ_CLOCK_MODE) & 8) {\n"
        "            disp_width <<= 1;\n"
        "            v = VGA_DRAW_LINE4D2;\n"
        "        } else {\n"
        "            v = VGA_DRAW_LINE4;\n"
        "        }\n"
        "        bits = 4;\n\n"
        "    } else if (shift_control == 1) {",
        "    if (depth == 0 && shift_control == 0) {\n"
        "        full_update |= update_palette16(s);\n"
        "        if (sr(s, VGA_SEQ_CLOCK_MODE) & 8) {\n"
        "            disp_width <<= 1;\n"
        "            v = VGA_DRAW_LINE4D2;\n"
        "        } else {\n"
        "            v = VGA_DRAW_LINE4;\n"
        "        }\n"
        "        bits = 4;\n\n"
        "    } else if (depth == 0 && shift_control == 1) {",
    )

    # 8b. ui/cocoa.m: draw full CGImage with Quartz clipping to prevent sub-pixel
    #     dirty-rect jitter on scaled zoom-to-fit macOS Cocoa windows
    cocoa_m = qemu_dir / "ui" / "cocoa.m"
    if cocoa_m.is_file():
        patch_replace(
            cocoa_m,
            "CGContextDrawImage(viewContextRef, CGRectMake(0, 0, w, h), imageRef);",
            "        // selective drawing code (draws only dirty rectangles) (OS X >= 10.4)\n"
            "        const NSRect *rectList;\n"
            "        NSInteger rectCount;\n"
            "        int i;\n"
            "        CGImageRef clipImageRef;\n"
            "        CGRect clipRect;\n\n"
            "        [self getRectsBeingDrawn:&rectList count:&rectCount];\n"
            "        for (i = 0; i < rectCount; i++) {\n"
            "            clipRect = rectList[i];\n"
            "            clipRect.origin.y = (float)h - (clipRect.origin.y + clipRect.size.height);\n"
            "            clipImageRef = CGImageCreateWithImageInRect(\n"
            "                                                        imageRef,\n"
            "                                                        clipRect\n"
            "                                                        );\n"
            "            CGContextDrawImage (viewContextRef, cgrect(rectList[i]), clipImageRef);\n"
            "            CGImageRelease (clipImageRef);\n"
            "        }\n"
            "        CGImageRelease (imageRef);",
            "        // Draw the full image directly and let CoreGraphics clip to the dirty\n"
            "        // region with one consistent whole-frame scale transform. Slicing via\n"
            "        // CGImageCreateWithImageInRect() with fractional scaled rectList rects\n"
            "        // causes integer-rounding sub-pixel jitter on zoom-to-fit windows.\n"
            "        CGContextDrawImage(viewContextRef, CGRectMake(0, 0, w, h), imageRef);\n"
            "        CGImageRelease (imageRef);",
        )
        patch_replace(
            cocoa_m,
            "NSInsetRect(rect, -1, -1)",
            "        NSRect rect = NSMakeRect(x, [cocoaView gscreen].height - y - h, w, h);\n"
            "        [cocoaView setNeedsDisplayInRect:rect];",
            "        NSRect rect = NSMakeRect(x, [cocoaView gscreen].height - y - h, w, h);\n"
            "        [cocoaView setNeedsDisplayInRect:NSInsetRect(rect, -1, -1)];",
        )

    # 9. Patched VBE 2.0 VGABIOS ROM (4F0Ah PM stub + 28-mode cap)
    src_rom = qemu_dir / "pc-bios" / "vgabios-stdvga.bin"
    if src_rom.is_file():
        build_vgabios_ao486(src_rom, repo_root / "roms" / "vgabios-ao486.bin")

    print("All MiSTer AO486 QEMU patches applied cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
