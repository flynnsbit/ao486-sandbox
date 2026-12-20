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
    for rel in (
        "block/cue.c",
        "hw/ide/mister_imgset.c",
        "hw/ide/mister_cdda.c",
        "hw/audio/mister_mpu401.c",
        "hw/input/mister_joystick.c",
        "hw/display/s3_vga.c",
    ):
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
    ide_meson = qemu_dir / "hw" / "ide" / "meson.build"
    if "mister_cdda.c" not in ide_meson.read_text(encoding="utf-8"):
        if "mister_imgset.c" in ide_meson.read_text(encoding="utf-8"):
            patch_replace(
                ide_meson,
                "mister_cdda.c",
                "files('core.c', 'atapi.c', 'mister_imgset.c')",
                "files('core.c', 'atapi.c', 'mister_imgset.c', 'mister_cdda.c')",
            )
        else:
            patch_replace(
                ide_meson,
                "mister_cdda.c",
                "system_ss.add(when: 'CONFIG_IDE_CORE', if_true: files('core.c', 'atapi.c'))",
                "system_ss.add(when: 'CONFIG_IDE_CORE', if_true: files('core.c', 'atapi.c', 'mister_imgset.c', 'mister_cdda.c'))",
            )
    else:
        print("  [ok] meson.build already patched (mister_cdda.c)")

    # 3b. hw/display/meson.build (S3 Vision864 / Trio64 SVGA + 8514/A 2D accelerator)
    patch_replace(
        qemu_dir / "hw" / "display" / "meson.build",
        "s3_vga.c",
        "system_ss.add(when: 'CONFIG_VGA_PCI', if_true: files('vga-pci.c'))",
        "system_ss.add(when: 'CONFIG_VGA_PCI', if_true: files('vga-pci.c', 's3_vga.c'))",
    )

    # 3c. hw/audio/meson.build (MiSTer z486 MPU-401 UART MIDI interface at 0x330-0x331)
    patch_replace(
        qemu_dir / "hw" / "audio" / "meson.build",
        "mister_mpu401.c",
        "system_ss.add(when: 'CONFIG_SB16', if_true: files('sb16.c'))",
        "system_ss.add(when: 'CONFIG_SB16', if_true: files('sb16.c', 'mister_mpu401.c'))",
    )

    # 3d. hw/input/meson.build (MiSTer z486 IBM PC Gameport Joystick at 0x201)
    patch_replace(
        qemu_dir / "hw" / "input" / "meson.build",
        "mister_joystick.c",
        "system_ss.add(when: 'CONFIG_PCKBD', if_true: files('pckbd.c'))",
        "system_ss.add(when: 'CONFIG_PCKBD', if_true: files('pckbd.c', 'mister_joystick.c'))",
    )

    # 4. hw/ide/core.c (extern decls + 0xFA command table + ide_is_pio_out)
    patch_replace(
        qemu_dir / "hw" / "ide" / "core.c",
        "cmd_mister_imgset",
        "#define SET_DSC (1u << 8)\n",
        "#define SET_DSC (1u << 8)\n\n"
        "/* MiSTer FPGA AO486 IMGSET vendor ATA command (0xFA) */\n"
        "extern bool cmd_mister_imgset(IDEState *s, uint8_t cmd);\n"
        "extern void mister_imgset_transfer_done(IDEState *s);\n"
        "extern void mister_cdda_mode_select_done(IDEState *s);\n",
    )
    patch_replace(
        qemu_dir / "hw" / "ide" / "core.c",
        "mister_cdda_mode_select_done",
        "extern void mister_imgset_transfer_done(IDEState *s);\n",
        "extern void mister_imgset_transfer_done(IDEState *s);\n"
        "extern void mister_cdda_mode_select_done(IDEState *s);\n",
    )
    patch_replace(
        qemu_dir / "hw" / "ide" / "core.c",
        "[0xFA]",
        "    [WIN_READ_NATIVE_MAX]         = { cmd_read_native_max, HD_CFA_OK | SET_DSC },\n};",
        "    [WIN_READ_NATIVE_MAX]         = { cmd_read_native_max, HD_CFA_OK | SET_DSC },\n"
        "    [0xFA]                        = { cmd_mister_imgset, ALL_OK },\n};",
    )
    ide_core_text = (qemu_dir / "hw" / "ide" / "core.c").read_text(encoding="utf-8")
    if "s->end_transfer_func == mister_cdda_mode_select_done" not in ide_core_text:
        if "s->end_transfer_func == mister_imgset_transfer_done)" in ide_core_text:
            patch_replace(
                qemu_dir / "hw" / "ide" / "core.c",
                "s->end_transfer_func == mister_cdda_mode_select_done",
                "        s->end_transfer_func == mister_imgset_transfer_done) {",
                "        s->end_transfer_func == mister_imgset_transfer_done ||\n"
                "        s->end_transfer_func == mister_cdda_mode_select_done) {",
            )
        else:
            patch_replace(
                qemu_dir / "hw" / "ide" / "core.c",
                "s->end_transfer_func == mister_cdda_mode_select_done",
                "    if (s->end_transfer_func == ide_sector_write ||\n"
                "        s->end_transfer_func == ide_atapi_cmd) {",
                "    if (s->end_transfer_func == ide_sector_write ||\n"
                "        s->end_transfer_func == ide_atapi_cmd ||\n"
                "        s->end_transfer_func == mister_imgset_transfer_done ||\n"
                "        s->end_transfer_func == mister_cdda_mode_select_done) {",
            )
    else:
        print("  [ok] core.c already patched (mister_cdda_mode_select_done)")

    # 5. hw/ide/atapi.c (one-shot UNIT_ATTENTION + multi-track CUE TOC + real Red Book CD-DA)
    atapi_path = qemu_dir / "hw" / "ide" / "atapi.c"
    patch_replace(
        atapi_path,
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
        atapi_path,
        "s->cdrom_changed == 3",
        "        if (s->cdrom_changed == 1) {",
        "        if (s->cdrom_changed == 3) {\n"
        "            ide_atapi_cmd_error(s, UNIT_ATTENTION, ASC_MEDIUM_MAY_HAVE_CHANGED);\n"
        "            s->cdrom_changed = 4;\n"
        "        } else if (s->cdrom_changed == 1) {",
    )
    # Remove legacy stub atapi_cdda block if upgrading an already-patched QEMU tree
    atapi_text = atapi_path.read_text(encoding="utf-8")
    if "static void cmd_play_audio_noop(" in atapi_text:
        idx_start = atapi_text.rindex("extern int bdrv_cue_read_toc(")
        idx_end = atapi_text.index("static void cmd_read_toc_pma_atip(")
        atapi_text = atapi_text[:idx_start] + atapi_text[idx_end:]
        atapi_path.write_text(atapi_text, encoding="utf-8")
        print(f"  [cleaned] removed legacy atapi_cdda stub from {atapi_path}")
    patch_replace(
        atapi_path,
        "extern int bdrv_cue_read_toc_raw(",
        "#include \"trace.h\"\n",
        "#include \"trace.h\"\n\n"
        "extern int bdrv_cue_read_toc(BlockDriverState *bs, uint8_t *buf, int msf, int start_track);\n"
        "extern int bdrv_cue_read_toc_raw(BlockDriverState *bs, uint8_t *buf, int msf, int session_num);\n"
        "extern int bdrv_cue_get_last_track(BlockDriverState *bs);\n"
        "extern uint32_t bdrv_cue_get_leadout_lba(BlockDriverState *bs);\n"
        "extern ssize_t bdrv_cue_read_raw_sector(BlockDriverState *bs, uint32_t lba, uint8_t *buf_2352);\n"
        "extern void mister_cdda_stop(IDEState *s);\n"
        "extern int mister_cdda_read_sub_channel(IDEState *s, uint8_t *buf);\n"
        "extern void mister_cdda_play_audio(IDEState *s, uint8_t *buf);\n"
        "extern int mister_cdda_mode_sense_audio(IDEState *s, uint8_t *buf, int action);\n"
        "extern void mister_cdda_mode_select(IDEState *s, uint8_t *buf);\n",
    )
    patch_replace(
        atapi_path,
        "ide_atapi_cmd_reply(s, mister_cdda_mode_sense_audio(s, buf, action), max_len);",
        "        case MODE_PAGE_AUDIO_CTL:\n"
        "            stw_be_p(&buf[0], 24 - 2);\n"
        "            buf[2] = 0x70;\n"
        "            buf[3] = 0;\n"
        "            buf[4] = 0;\n"
        "            buf[5] = 0;\n"
        "            buf[6] = 0;\n"
        "            buf[7] = 0;\n\n"
        "            buf[8] = MODE_PAGE_AUDIO_CTL;\n"
        "            buf[9] = 24 - 10;\n"
        "            /* Fill with CDROM audio volume */\n"
        "            buf[17] = 0;\n"
        "            buf[19] = 0;\n"
        "            buf[21] = 0;\n"
        "            buf[23] = 0;\n\n"
        "            ide_atapi_cmd_reply(s, 24, max_len);\n"
        "            break;",
        "        case MODE_PAGE_AUDIO_CTL:\n"
        "            ide_atapi_cmd_reply(s, mister_cdda_mode_sense_audio(s, buf, action), max_len);\n"
        "            break;",
    )
    patch_replace(
        atapi_path,
        "case 1: /* changeable values */\n        if (code == MODE_PAGE_AUDIO_CTL)",
        "    case 1: /* changeable values */\n"
        "        goto error_cmd;\n"
        "    case 2: /* default values */\n"
        "        goto error_cmd;",
        "    case 1: /* changeable values */\n"
        "        if (code == MODE_PAGE_AUDIO_CTL) {\n"
        "            ide_atapi_cmd_reply(s, mister_cdda_mode_sense_audio(s, buf, 1), max_len);\n"
        "            break;\n"
        "        }\n"
        "        goto error_cmd;\n"
        "    case 2: /* default values */\n"
        "        if (code == MODE_PAGE_AUDIO_CTL) {\n"
        "            ide_atapi_cmd_reply(s, mister_cdda_mode_sense_audio(s, buf, 2), max_len);\n"
        "            break;\n"
        "        }\n"
        "        goto error_cmd;",
    )
    patch_replace(
        atapi_path,
        "bdrv_cue_read_toc_raw(blk_bs(s->blk)",
        "    case 2:\n"
        "        len = cdrom_read_toc_raw(total_sectors, buf, msf, start_track);\n"
        "        if (len < 0)\n"
        "            goto error_cmd;\n"
        "        ide_atapi_cmd_reply(s, len, max_len);\n"
        "        break;",
        "    case 2:\n"
        "        len = bdrv_cue_read_toc_raw(blk_bs(s->blk), buf, msf, start_track);\n"
        "        if (len < 0) {\n"
        "            len = cdrom_read_toc_raw(total_sectors, buf, msf, start_track);\n"
        "        }\n"
        "        if (len < 0)\n"
        "            goto error_cmd;\n"
        "        ide_atapi_cmd_reply(s, len, max_len);\n"
        "        break;",
    )
    patch_replace(
        atapi_path,
        "bdrv_cue_get_last_track(blk_bs(s->blk))",
        "    buf[6] = 1;   /* last track of last session */",
        "    buf[6] = (uint8_t)bdrv_cue_get_last_track(blk_bs(s->blk)); /* last track of last session */",
    )
    patch_replace(
        atapi_path,
        "bdrv_cue_get_leadout_lba(blk_bs(s->blk))",
        "    lba = ldl_be_p(buf + 2);\n"
        "    if (lba >= total_sectors || nb_sectors > total_sectors - lba) {\n"
        "        ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_LOGICAL_BLOCK_OOR);\n"
        "        return;\n"
        "    }\n\n"
        "    transfer_request = buf[9] & 0xf8;\n"
        "    if (transfer_request == 0x00) {\n"
        "        /* nothing */\n"
        "        ide_atapi_cmd_ok(s);\n"
        "        return;\n"
        "    }\n\n"
        "    /* Check validity of BCL before transferring data */\n"
        "    if (!validate_bcl(s)) {\n"
        "        return;\n"
        "    }\n\n"
        "    switch (transfer_request) {\n"
        "    case 0x10:\n"
        "        /* normal read */\n"
        "        ide_atapi_cmd_read(s, lba, nb_sectors, 2048);\n"
        "        break;\n"
        "    case 0xf8:\n"
        "        /* read all data */\n"
        "        ide_atapi_cmd_read(s, lba, nb_sectors, 2352);\n"
        "        break;",
        "    lba = ldl_be_p(buf + 2);\n"
        "    transfer_request = buf[9] & 0xf8;\n"
        "    if (transfer_request == 0x00) {\n"
        "        ide_atapi_cmd_ok(s);\n"
        "        return;\n"
        "    }\n"
        "    uint32_t cue_leadout = bdrv_cue_get_leadout_lba(blk_bs(s->blk));\n"
        "    bool want_raw_cdda = (transfer_request == 0xf8) ||\n"
        "                         (transfer_request == 0x10 && (((buf[1] >> 2) & 7) == 1 || (cue_leadout > total_sectors && lba >= total_sectors)));\n"
        "    uint64_t max_lba = (want_raw_cdda && cue_leadout > total_sectors) ? cue_leadout : total_sectors;\n"
        "    if (lba >= max_lba || nb_sectors > max_lba - lba) {\n"
        "        ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_LOGICAL_BLOCK_OOR);\n"
        "        return;\n"
        "    }\n\n"
        "    /* Check validity of BCL before transferring data */\n"
        "    if (!validate_bcl(s)) {\n"
        "        return;\n"
        "    }\n\n"
        "    switch (transfer_request) {\n"
        "    case 0x10:\n"
        "        if (!want_raw_cdda) {\n"
        "            /* normal 2048-byte data read */\n"
        "            ide_atapi_cmd_read(s, lba, nb_sectors, 2048);\n"
        "            break;\n"
        "        }\n"
        "        /* fall through for MMC-2 CD-DA audio sector (2352B User Data) */\n"
        "    case 0xf8:\n"
        "        /* read raw 2352-byte data or Red Book audio sectors directly from BIN/CUE */\n"
        "        if (cue_leadout > 0 && nb_sectors * 2352U <= (unsigned int)s->io_buffer_total_len) {\n"
        "            bool raw_ok = true;\n"
        "            for (unsigned int i = 0; i < nb_sectors; i++) {\n"
        "                if (bdrv_cue_read_raw_sector(blk_bs(s->blk), lba + i, s->io_buffer + i * 2352U) != 2352) {\n"
        "                    raw_ok = false;\n"
        "                    break;\n"
        "                }\n"
        "            }\n"
        "            if (raw_ok) {\n"
        "                ide_atapi_cmd_reply(s, (int)(nb_sectors * 2352U), (int)(nb_sectors * 2352U));\n"
        "                break;\n"
        "            }\n"
        "        }\n"
        "        ide_atapi_cmd_read(s, lba, nb_sectors, 2352);\n"
        "        break;",
    )
    patch_replace(
        atapi_path,
        "static void cmd_read_sub_channel(IDEState *s, uint8_t *buf)",
        "static void cmd_read_toc_pma_atip(IDEState *s, uint8_t* buf)\n",
        "static void cmd_read_sub_channel(IDEState *s, uint8_t *buf)\n"
        "{\n"
        "    int max_len = lduw_be_p(buf + 7);\n"
        "    int len = mister_cdda_read_sub_channel(s, buf);\n"
        "    if (len < 0) {\n"
        "        ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_INV_FIELD_IN_CMD_PACKET);\n"
        "        return;\n"
        "    }\n"
        "    ide_atapi_cmd_reply(s, len, max_len);\n"
        "}\n\n"
        "static void cmd_read_toc_pma_atip(IDEState *s, uint8_t* buf)\n",
    )
    patch_replace(
        atapi_path,
        "buf[15] = 0x03;",
        "            buf[15] = 0x00; /* No volume & mute control, no changer */\n"
        "            stw_be_p(&buf[16], 704); /* 4x read speed */\n"
        "            buf[18] = 0; /* Two volume levels */\n"
        "            buf[19] = 2;",
        "            buf[15] = 0x03; /* Separate volume & mute per channel */\n"
        "            stw_be_p(&buf[16], 704); /* 4x read speed */\n"
        "            buf[18] = 1; /* 256 volume levels */\n"
        "            buf[19] = 0;",
    )
    patch_replace(
        atapi_path,
        "mister_cdda_stop(s);",
        "    if (loej) {\n",
        "    if (!start) {\n"
        "        mister_cdda_stop(s);\n"
        "    }\n\n"
        "    if (loej) {\n",
    )
    patch_replace(
        atapi_path,
        "bdrv_cue_read_toc(blk_bs(s->blk)",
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
    atapi_text = atapi_path.read_text(encoding="utf-8")
    if "[ 0x45 ] = { mister_cdda_play_audio" not in atapi_text:
        if "cmd_play_audio_noop" in atapi_text:
            patch_replace(
                atapi_path,
                "[ 0x45 ] = { mister_cdda_play_audio",
                "    [ 0x42 ] = { cmd_read_sub_channel,              CHECK_READY },\n"
                "    [ 0x43 ] = { cmd_read_toc_pma_atip,             CHECK_READY },\n"
                "    [ 0x45 ] = { cmd_play_audio_noop,               CHECK_READY },\n"
                "    [ 0x47 ] = { cmd_play_audio_noop,               CHECK_READY },\n"
                "    [ 0x4b ] = { cmd_play_audio_noop,               CHECK_READY },\n"
                "    [ 0x4e ] = { cmd_play_audio_noop,               CHECK_READY },",
                "    [ 0x42 ] = { cmd_read_sub_channel,              CHECK_READY },\n"
                "    [ 0x43 ] = { cmd_read_toc_pma_atip,             CHECK_READY },\n"
                "    [ 0x45 ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x47 ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x48 ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x4b ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x4e ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x55 ] = { mister_cdda_mode_select,           CONDDATA },\n"
                "    [ 0xa5 ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },",
            )
        else:
            patch_replace(
                atapi_path,
                "[ 0x45 ] = { mister_cdda_play_audio",
                "    [ 0x43 ] = { cmd_read_toc_pma_atip,             CHECK_READY },",
                "    [ 0x42 ] = { cmd_read_sub_channel,              CHECK_READY },\n"
                "    [ 0x43 ] = { cmd_read_toc_pma_atip,             CHECK_READY },\n"
                "    [ 0x45 ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x47 ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x48 ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x4b ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x4e ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },\n"
                "    [ 0x55 ] = { mister_cdda_mode_select,           CONDDATA },\n"
                "    [ 0xa5 ] = { mister_cdda_play_audio,            CHECK_READY | NONDATA },",
            )
    else:
        print("  [ok] atapi.c already patched (mister_cdda_play_audio table)")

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

    # 8c. hw/audio/sb16.c: preserve mixer[0x80] IRQ bits on MiSTer SBCTL.EXE 0xAD/0xAE writes,
    #     full CT1745/CT1345 mixer coupling + exact sound.v logarithmic gain LUT for Voice, FM, and CD-DA.
    sb16_c = qemu_dir / "hw" / "audio" / "sb16.c"
    patch_replace(
        sb16_c,
        "uint32_t voice_gain_l;",
        "    int mixer_nreg;\n"
        "    uint8_t mixer_regs[256];\n"
        "    PortioList portio_list;",
        "    int mixer_nreg;\n"
        "    uint8_t mixer_regs[256];\n"
        "    int sbp;\n"
        "    uint32_t voice_gain_l;\n"
        "    uint32_t voice_gain_r;\n"
        "    PortioList portio_list;",
    )
    patch_replace(
        sb16_c,
        "extern void mister_opl3_set_sb_vol(",
        "#include \"qemu/timer.h\"\n",
        "#include \"qemu/timer.h\"\n"
        "extern void mister_cdda_set_sb_vol(uint8_t vol_l, uint8_t vol_r);\n"
        "extern void mister_opl3_set_sb_vol(uint32_t gain_l, uint32_t gain_r);\n",
    )
    patch_replace(
        sb16_c,
        "static void sb16_sync_mixer_gains(",
        "static void SB_audio_callback (void *opaque, int free);\n",
        "static void SB_audio_callback (void *opaque, int free);\n\n"
        "/* Exact 2 dB / 4 dB gain tables from z486_MiSTer/src/soc/sound/sound.v:496-543 */\n"
        "static uint32_t sb16_vol5_to_gain(uint8_t vol5, int sbp)\n"
        "{\n"
        "    static const uint16_t sbp_lut[8] = {\n"
        "        0x0148, 0x0A31, 0x1456, 0x2893, 0x4827, 0x725A, 0xB53C, 0xFFFF\n"
        "    };\n"
        "    static const uint16_t sb16_lut[32] = {\n"
        "        0x0034, 0x0042, 0x0053, 0x0068, 0x0083, 0x00A5, 0x00CF, 0x0105,\n"
        "        0x0148, 0x019E, 0x0209, 0x028F, 0x0339, 0x040F, 0x051C, 0x066E,\n"
        "        0x0818, 0x0A31, 0x0CD5, 0x1027, 0x1456, 0x199A, 0x203A, 0x2893,\n"
        "        0x3314, 0x404E, 0x50F4, 0x65EA, 0x804E, 0xA186, 0xCB59, 0xFFFF\n"
        "    };\n"
        "    vol5 &= 0x1F;\n"
        "    if (vol5 == 31) {\n"
        "        return 65536U;\n"
        "    }\n"
        "    return sbp ? (uint32_t)sbp_lut[(vol5 >> 1) & 7] : (uint32_t)sb16_lut[vol5];\n"
        "}\n\n"
        "static void sb16_sync_mixer_gains(SB16State *s)\n"
        "{\n"
        "    uint32_t ml = sb16_vol5_to_gain(s->mixer_regs[0x30] >> 3, s->sbp);\n"
        "    uint32_t mr = sb16_vol5_to_gain(s->mixer_regs[0x31] >> 3, s->sbp);\n"
        "    uint32_t vl = sb16_vol5_to_gain(s->mixer_regs[0x32] >> 3, s->sbp);\n"
        "    uint32_t vr = sb16_vol5_to_gain(s->mixer_regs[0x33] >> 3, s->sbp);\n"
        "    uint32_t fl = sb16_vol5_to_gain(s->mixer_regs[0x34] >> 3, s->sbp);\n"
        "    uint32_t fr = sb16_vol5_to_gain(s->mixer_regs[0x35] >> 3, s->sbp);\n"
        "    uint8_t cd_en = s->mixer_regs[0x3c];\n"
        "    uint32_t cl = (cd_en & 0x04) ? sb16_vol5_to_gain(s->mixer_regs[0x36] >> 3, s->sbp) : 0U;\n"
        "    uint32_t cr = (cd_en & 0x02) ? sb16_vol5_to_gain(s->mixer_regs[0x37] >> 3, s->sbp) : 0U;\n\n"
        "    s->voice_gain_l = (uint32_t)(((uint64_t)vl * ml) >> 16);\n"
        "    s->voice_gain_r = (uint32_t)(((uint64_t)vr * mr) >> 16);\n"
        "    mister_opl3_set_sb_vol((uint32_t)(((uint64_t)fl * ml) >> 16),\n"
        "                           (uint32_t)(((uint64_t)fr * mr) >> 16));\n"
        "    uint32_t cdl = (uint32_t)(((uint64_t)cl * ml) >> 16);\n"
        "    uint32_t cdr = (uint32_t)(((uint64_t)cr * mr) >> 16);\n"
        "    mister_cdda_set_sb_vol((uint8_t)((cdl * 255U + 32768U) >> 16),\n"
        "                           (uint8_t)((cdr * 255U + 32768U) >> 16));\n"
        "}\n",
    )
    patch_replace(
        sb16_c,
        "s->mixer_regs[0x3c] = 0x1f; /* CT1745 default",
        "    for (i = 0x30; i < 0x48; i++) {\n"
        "        s->mixer_regs[i] = 0x20;\n"
        "    }\n"
        "}",
        "    for (i = 0x30; i < 0x48; i++) {\n"
        "        s->mixer_regs[i] = 0x20;\n"
        "    }\n"
        "    /* Real CT1745 power-on defaults (matches z486_MiSTer sound.v:339-345) */\n"
        "    s->mixer_regs[0x04] = 0xee;\n"
        "    s->mixer_regs[0x22] = 0xee;\n"
        "    s->mixer_regs[0x26] = 0xee;\n"
        "    s->mixer_regs[0x28] = 0xee;\n"
        "    s->mixer_regs[0x2e] = 0xee;\n"
        "    s->mixer_regs[0x30] = s->mixer_regs[0x31] = 0xe8;\n"
        "    s->mixer_regs[0x32] = s->mixer_regs[0x33] = 0xe8;\n"
        "    s->mixer_regs[0x34] = s->mixer_regs[0x35] = 0xe8;\n"
        "    s->mixer_regs[0x36] = s->mixer_regs[0x37] = 0xe8;\n"
        "    s->mixer_regs[0x38] = s->mixer_regs[0x39] = 0xe8;\n"
        "    s->mixer_regs[0x3b] = 0xc0;\n"
        "    s->mixer_regs[0x3c] = 0x1f; /* CT1745 default: Mic/CD/Line outputs enabled */\n"
        "    s->mixer_regs[0x44] = s->mixer_regs[0x45] = 0x80;\n"
        "    s->mixer_regs[0x46] = s->mixer_regs[0x47] = 0x80;\n"
        "    s->voice_gain_l = 65536U;\n"
        "    s->voice_gain_r = 65536U;\n"
        "    mister_opl3_set_sb_vol(65536U, 65536U);\n"
        "    mister_cdda_set_sb_vol(0xff, 0xff);\n"
        "}",
    )
    patch_replace(
        sb16_c,
        "sb16_sync_cdda_vol(s);",
        "    s->mixer_regs[s->mixer_nreg] = val;\n}",
        "    s->mixer_regs[s->mixer_nreg] = val;\n"
        "    /* CT1745 / CT1345 mixer coupling (matches z486_MiSTer sound.v:305-405) */\n"
        "    uint8_t mapped_l = s->sbp ? (uint8_t)(((0x10 | ((val >> 4) & 0x0E) | 0x01) << 3))\n"
        "                              : (uint8_t)((val & 0xf0) | 0x08);\n"
        "    uint8_t mapped_r = s->sbp ? (uint8_t)(((0x10 | (val & 0x0E) | 0x01) << 3))\n"
        "                              : (uint8_t)(((val & 0x0f) << 4) | 0x08);\n"
        "    switch (s->mixer_nreg) {\n"
        "    case 0x00:\n"
        "        reset_mixer(s);\n"
        "        return;\n"
        "    case 0x22:\n"
        "        s->mixer_regs[0x30] = mapped_l;\n"
        "        s->mixer_regs[0x31] = mapped_r;\n"
        "        break;\n"
        "    case 0x04:\n"
        "        s->mixer_regs[0x32] = mapped_l;\n"
        "        s->mixer_regs[0x33] = mapped_r;\n"
        "        break;\n"
        "    case 0x26:\n"
        "        s->mixer_regs[0x34] = mapped_l;\n"
        "        s->mixer_regs[0x35] = mapped_r;\n"
        "        break;\n"
        "    case 0x28:\n"
        "        s->mixer_regs[0x36] = mapped_l;\n"
        "        s->mixer_regs[0x37] = mapped_r;\n"
        "        break;\n"
        "    case 0x2e:\n"
        "        s->mixer_regs[0x38] = mapped_l;\n"
        "        s->mixer_regs[0x39] = mapped_r;\n"
        "        break;\n"
        "    case 0x30: case 0x31:\n"
        "        s->mixer_regs[0x22] = (s->mixer_regs[0x30] & 0xf0) | ((s->mixer_regs[0x31] >> 4) & 0x0f);\n"
        "        break;\n"
        "    case 0x32: case 0x33:\n"
        "        s->mixer_regs[0x04] = (s->mixer_regs[0x32] & 0xf0) | ((s->mixer_regs[0x33] >> 4) & 0x0f);\n"
        "        break;\n"
        "    case 0x34: case 0x35:\n"
        "        s->mixer_regs[0x26] = (s->mixer_regs[0x34] & 0xf0) | ((s->mixer_regs[0x35] >> 4) & 0x0f);\n"
        "        break;\n"
        "    case 0x36: case 0x37:\n"
        "        s->mixer_regs[0x28] = (s->mixer_regs[0x36] & 0xf0) | ((s->mixer_regs[0x37] >> 4) & 0x0f);\n"
        "        break;\n"
        "    case 0x38: case 0x39:\n"
        "        s->mixer_regs[0x2e] = (s->mixer_regs[0x38] & 0xf0) | ((s->mixer_regs[0x39] >> 4) & 0x0f);\n"
        "        break;\n"
        "    default:\n"
        "        break;\n"
        "    }\n"
        "    if (s->mixer_nreg == 0x04 || s->mixer_nreg == 0x22 || s->mixer_nreg == 0x26 ||\n"
        "        s->mixer_nreg == 0x28 || (s->mixer_nreg >= 0x30 && s->mixer_nreg <= 0x37) ||\n"
        "        s->mixer_nreg == 0x3c) {\n"
        "        /* sb16_sync_cdda_vol(s); — sync Voice, FM, and CD-DA via exact sound.v gain LUT */\n"
        "        sb16_sync_mixer_gains(s);\n"
        "    }\n"
        "}",
    )
    patch_replace(
        sb16_c,
        "s->voice_gain_l < 65536U",
        "        copied = k->read_memory(isa_dma, nchan, tmpbuf, dma_pos, to_copy);\n"
        "        copied = audio_be_write(s->audio_be, s->voice, tmpbuf, copied);",
        "        copied = k->read_memory(isa_dma, nchan, tmpbuf, dma_pos, to_copy);\n"
        "        if (copied > 0 && (s->voice_gain_l < 65536U || s->voice_gain_r < 65536U)) {\n"
        "            uint32_t gl = s->voice_gain_l;\n"
        "            uint32_t gr = s->fmt_stereo ? s->voice_gain_r : s->voice_gain_l;\n"
        "            if (s->fmt_bits == 16) {\n"
        "                int ns = copied >> 1;\n"
        "                if (s->fmt_signed) {\n"
        "                    int16_t *p = (int16_t *)tmpbuf;\n"
        "                    for (int i = 0; i < ns; i++) {\n"
        "                        uint32_t g = (s->fmt_stereo && (i & 1)) ? gr : gl;\n"
        "                        p[i] = (int16_t)(((int64_t)p[i] * g) >> 16);\n"
        "                    }\n"
        "                } else {\n"
        "                    uint16_t *p = (uint16_t *)tmpbuf;\n"
        "                    for (int i = 0; i < ns; i++) {\n"
        "                        uint32_t g = (s->fmt_stereo && (i & 1)) ? gr : gl;\n"
        "                        int32_t v = (int32_t)p[i] - 32768;\n"
        "                        p[i] = (uint16_t)((int32_t)(((int64_t)v * g) >> 16) + 32768);\n"
        "                    }\n"
        "                }\n"
        "            } else {\n"
        "                if (s->fmt_signed) {\n"
        "                    int8_t *p = (int8_t *)tmpbuf;\n"
        "                    for (int i = 0; i < copied; i++) {\n"
        "                        uint32_t g = (s->fmt_stereo && (i & 1)) ? gr : gl;\n"
        "                        p[i] = (int8_t)(((int32_t)p[i] * (int32_t)g) >> 16);\n"
        "                    }\n"
        "                } else {\n"
        "                    for (int i = 0; i < copied; i++) {\n"
        "                        uint32_t g = (s->fmt_stereo && (i & 1)) ? gr : gl;\n"
        "                        int32_t v = (int32_t)tmpbuf[i] - 128;\n"
        "                        tmpbuf[i] = (uint8_t)((((v * (int32_t)g) >> 16) + 128) & 0xFF);\n"
        "                    }\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "        copied = audio_be_write(s->audio_be, s->voice, tmpbuf, copied);",
    )
    patch_replace(
        sb16_c,
        "s->sbp = 1;",
        "    case 0x80:\n"
        "        {\n"
        "            int irq = irq_of_magic (val);\n"
        "            ldebug(\"setting irq to %d (val=0x%x)\", irq, val);\n"
        "            if (irq > 0) {\n"
        "                s->irq = irq;\n"
        "            }\n"
        "        }\n"
        "        break;",
        "    case 0x80:\n"
        "        {\n"
        "            /* MiSTer z486/AO486 SBCTL.EXE writes 0xAD (SBPro) / 0xAE (SB16) to 0x80;\n"
        "             * matching sound.v:280-282, switch sbp mode without clobbering IRQ bits. */\n"
        "            if (val == 0xad) {\n"
        "                s->sbp = 1;\n"
        "                sb16_sync_mixer_gains(s);\n"
        "                return;\n"
        "            }\n"
        "            if (val == 0xae) {\n"
        "                s->sbp = 0;\n"
        "                sb16_sync_mixer_gains(s);\n"
        "                return;\n"
        "            }\n"
        "            int irq = irq_of_magic (val);\n"
        "            ldebug(\"setting irq to %d (val=0x%x)\", irq, val);\n"
        "            if (irq > 0) {\n"
        "                s->irq = irq;\n"
        "            }\n"
        "        }\n"
        "        break;",
    )

    # 8d. hw/audio/fmopl.h + fmopl.c + adlib.c: True Stereo Dual-Bank OPL3
    #     (YMF262 waveforms 0..7 + per-channel 0xC0..0xC8 L/R stereo panning).
    fmopl_h = qemu_dir / "hw" / "audio" / "fmopl.h"
    fmopl_c = qemu_dir / "hw" / "audio" / "fmopl.c"
    patch_replace(
        fmopl_h,
        "uint8_t pan;",
        "\tuint8_t keyon;\t\t/* key on/off flag                     */\n} OPL_CH;",
        "\tuint8_t keyon;\t\t/* key on/off flag                     */\n"
        "\tuint8_t pan;\t\t/* OPL3 stereo pan: bit0=L, bit1=R     */\n} OPL_CH;",
    )
    patch_replace(
        fmopl_h,
        "YM3812UpdateStereo(",
        "void YM3812UpdateOne(FM_OPL *OPL, int16_t *buffer, int length);",
        "void YM3812UpdateOne(FM_OPL *OPL, int16_t *buffer, int length);\n"
        "void YM3812UpdateStereo(FM_OPL *OPL, int16_t *buffer_lr, int length, bool opl3_mode, uint8_t conn4op);",
    )
    patch_replace(
        fmopl_c,
        "SIN_ENT*8 *sizeof(int32_t *)",
        "\tif( (SIN_TABLE = malloc(SIN_ENT*4 *sizeof(int32_t *))) == NULL)",
        "\tif( (SIN_TABLE = malloc(SIN_ENT*8 *sizeof(int32_t *))) == NULL)",
    )
    patch_replace(
        fmopl_c,
        "SIN_TABLE[SIN_ENT*7+s]",
        "\t\tSIN_TABLE[SIN_ENT*3+s] = (s/(SIN_ENT/4))&1 ? &TL_TABLE[EG_ENT] : SIN_TABLE[SIN_ENT*2+s];\n\t}",
        "\t\tSIN_TABLE[SIN_ENT*3+s] = (s/(SIN_ENT/4))&1 ? &TL_TABLE[EG_ENT] : SIN_TABLE[SIN_ENT*2+s];\n"
        "\t\t/* YMF262 OPL3 waveforms 4..7 */\n"
        "\t\tSIN_TABLE[SIN_ENT*4+s] = s<(SIN_ENT/2) ? SIN_TABLE[(s*2) % SIN_ENT] : &TL_TABLE[EG_ENT];\n"
        "\t\tSIN_TABLE[SIN_ENT*5+s] = s<(SIN_ENT/2) ? SIN_TABLE[(s*2) % (SIN_ENT/2)] : &TL_TABLE[EG_ENT];\n"
        "\t\tSIN_TABLE[SIN_ENT*6+s] = s<(SIN_ENT/2) ? &TL_TABLE[0] : &TL_TABLE[TL_MAX];\n"
        "\t\tSIN_TABLE[SIN_ENT*7+s] = s<(SIN_ENT/2) ? &TL_TABLE[(s * (EG_ENT-1)) / (SIN_ENT/2)] : &TL_TABLE[TL_MAX + ((SIN_ENT - 1 - s) * (EG_ENT-1)) / (SIN_ENT/2)];\n"
        "\t}",
    )
    patch_replace(
        fmopl_c,
        "CH->pan = (v >> 4) & 0x03;",
        "\t\tCH->FB   = feedback ? (8+1) - feedback : 0;\n"
        "\t\tCH->CON = v&1;\n"
        "\t\tset_algorithm(CH);",
        "\t\tCH->FB   = feedback ? (8+1) - feedback : 0;\n"
        "\t\tCH->CON = v&1;\n"
        "\t\tCH->pan = (v >> 4) & 0x03;\n"
        "\t\tset_algorithm(CH);",
    )
    patch_replace(
        fmopl_c,
        "SIN_TABLE[(v&0x07)*SIN_ENT]",
        "\t\tif(OPL->wavesel)\n"
        "\t\t{\n"
        "\t\t\t/* LOG(LOG_INF,(\"OPL SLOT %d wave select %d\\n\",slot,v&3)); */\n"
        "\t\t\tCH->SLOT[slot&1].wavetable = &SIN_TABLE[(v&0x03)*SIN_ENT];\n"
        "\t\t}",
        "\t\tCH->SLOT[slot&1].wavetable = &SIN_TABLE[(v&0x07)*SIN_ENT];",
    )
    patch_replace(
        fmopl_c,
        "CH->pan = 0x03;",
        "\t\tOPL_CH *CH = &OPL->P_CH[c];\n"
        "\t\t/* OPL->P_CH[c].PAN = OPN_CENTER; */",
        "\t\tOPL_CH *CH = &OPL->P_CH[c];\n"
        "\t\tCH->pan = 0x03;",
    )
    patch_replace(
        fmopl_c,
        "void YM3812UpdateStereo(",
        "/* ---------- reset one of chip ---------- */",
        "static inline int32_t OPL_CALC_CH4(OPL_CH *CH_A, OPL_CH *CH_B)\n"
        "{\n"
        "\tint32_t op0 = 0, op1 = 0, op2 = 0, op3 = 0;\n"
        "\tuint32_t env;\n"
        "\tOPL_SLOT *s0 = &CH_A->SLOT[SLOT1];\n"
        "\tOPL_SLOT *s1 = &CH_A->SLOT[SLOT2];\n"
        "\tOPL_SLOT *s2 = &CH_B->SLOT[SLOT1];\n"
        "\tOPL_SLOT *s3 = &CH_B->SLOT[SLOT2];\n"
        "\tint alg = ((CH_A->CON & 1) << 1) | (CH_B->CON & 1);\n"
        "\tenv = OPL_CALC_SLOT(s0);\n"
        "\tif (env < EG_ENT - 1) {\n"
        "\t\ts0->Cnt += s0->vib ? (s0->Incr * vib / VIB_RATE) : s0->Incr;\n"
        "\t\tif (CH_A->FB) {\n"
        "\t\t\tint fb = (CH_A->op1_out[0] + CH_A->op1_out[1]) >> CH_A->FB;\n"
        "\t\t\tCH_A->op1_out[1] = CH_A->op1_out[0];\n"
        "\t\t\top0 = CH_A->op1_out[0] = OP_OUT(s0, env, fb);\n"
        "\t\t} else {\n"
        "\t\t\top0 = OP_OUT(s0, env, 0);\n"
        "\t\t}\n"
        "\t} else {\n"
        "\t\tCH_A->op1_out[1] = CH_A->op1_out[0];\n"
        "\t\tCH_A->op1_out[0] = 0;\n"
        "\t}\n"
        "\tenv = OPL_CALC_SLOT(s1);\n"
        "\tif (env < EG_ENT - 1) {\n"
        "\t\ts1->Cnt += s1->vib ? (s1->Incr * vib / VIB_RATE) : s1->Incr;\n"
        "\t\top1 = OP_OUT(s1, env, (alg == 0 || alg == 1) ? op0 : 0);\n"
        "\t}\n"
        "\tenv = OPL_CALC_SLOT(s2);\n"
        "\tif (env < EG_ENT - 1) {\n"
        "\t\ts2->Cnt += s2->vib ? (s2->Incr * vib / VIB_RATE) : s2->Incr;\n"
        "\t\top2 = OP_OUT(s2, env, (alg == 0 || alg == 2 || alg == 3) ? op1 : 0);\n"
        "\t}\n"
        "\tenv = OPL_CALC_SLOT(s3);\n"
        "\tif (env < EG_ENT - 1) {\n"
        "\t\ts3->Cnt += s3->vib ? (s3->Incr * vib / VIB_RATE) : s3->Incr;\n"
        "\t\top3 = OP_OUT(s3, env, (alg == 3) ? 0 : op2);\n"
        "\t}\n"
        "\tswitch (alg) {\n"
        "\tcase 0: return op3;\n"
        "\tcase 1: return op1 + op3;\n"
        "\tcase 2: return op0 + op3;\n"
        "\tdefault: return op0 + op2 + op3;\n"
        "\t}\n"
        "}\n\n"
        "void YM3812UpdateStereo(FM_OPL *OPL, int16_t *buffer_lr, int length, bool opl3_mode, uint8_t conn4op)\n"
        "{\n"
        "\tint i;\n"
        "\tuint32_t amsCnt = OPL->amsCnt;\n"
        "\tuint32_t vibCnt = OPL->vibCnt;\n"
        "\tuint8_t rhythm = OPL->rhythm & 0x20;\n"
        "\tint n_fm = rhythm ? 6 : 9;\n"
        "\tif ((void *)OPL != cur_chip) {\n"
        "\t\tcur_chip = (void *)OPL;\n"
        "\t\tS_CH = OPL->P_CH;\n"
        "\t\tE_CH = &S_CH[9];\n"
        "\t\tSLOT7_1 = &S_CH[7].SLOT[SLOT1];\n"
        "\t\tSLOT7_2 = &S_CH[7].SLOT[SLOT2];\n"
        "\t\tSLOT8_1 = &S_CH[8].SLOT[SLOT1];\n"
        "\t\tSLOT8_2 = &S_CH[8].SLOT[SLOT2];\n"
        "\t\tamsIncr = OPL->amsIncr;\n"
        "\t\tvibIncr = OPL->vibIncr;\n"
        "\t\tams_table = OPL->ams_table;\n"
        "\t\tvib_table = OPL->vib_table;\n"
        "\t}\n"
        "\tfor (i = 0; i < length; i++) {\n"
        "\t\tint32_t out_l = 0, out_r = 0;\n"
        "\t\tams = ams_table[(amsCnt += amsIncr) >> AMS_SHIFT];\n"
        "\t\tvib = vib_table[(vibCnt += vibIncr) >> VIB_SHIFT];\n"
        "\t\tfor (int c = 0; c < n_fm; c++) {\n"
        "\t\t\tOPL_CH *CH = &S_CH[c];\n"
        "\t\t\tif (opl3_mode && c >= 3 && c <= 5 && (conn4op & (1U << (c - 3)))) { continue; }\n"
        "\t\t\tint32_t ch_out;\n"
        "\t\t\tif (opl3_mode && c < 3 && (conn4op & (1U << c))) {\n"
        "\t\t\t\tch_out = OPL_CALC_CH4(CH, &S_CH[c + 3]);\n"
        "\t\t\t} else {\n"
        "\t\t\t\toutd[0] = 0;\n"
        "\t\t\t\tOPL_CALC_CH(CH);\n"
        "\t\t\t\tch_out = outd[0];\n"
        "\t\t\t}\n"
        "\t\t\tif (!opl3_mode || (CH->pan & 1)) { out_l += ch_out; }\n"
        "\t\t\tif (!opl3_mode || (CH->pan & 2)) { out_r += ch_out; }\n"
        "\t\t}\n"
        "\t\tif (rhythm) {\n"
        "\t\t\toutd[0] = 0;\n"
        "\t\t\tOPL_CALC_RH(S_CH);\n"
        "\t\t\tout_l += outd[0];\n"
        "\t\t\tout_r += outd[0];\n"
        "\t\t}\n"
        "\t\tbuffer_lr[i * 2 + 0] = (int16_t)(Limit(out_l, OPL_MAXOUT, OPL_MINOUT) >> OPL_OUTSB);\n"
        "\t\tbuffer_lr[i * 2 + 1] = (int16_t)(Limit(out_r, OPL_MAXOUT, OPL_MINOUT) >> OPL_OUTSB);\n"
        "\t}\n"
        "\tOPL->amsCnt = amsCnt;\n"
        "\tOPL->vibCnt = vibCnt;\n"
        "}\n\n"
        "/* ---------- reset one of chip ---------- */",
    )

    adlib_c = qemu_dir / "hw" / "audio" / "adlib.c"
    patch_replace(
        adlib_c,
        "#define SHIFT 2",
        "#define SHIFT 1",
        "#define SHIFT 2",
    )
    patch_replace(
        adlib_c,
        "FM_OPL *opl[2];",
        "    int16_t *mixbuf;\n"
        "    SWVoiceOut *voice;\n"
        "    int left, pos, samples;\n"
        "    FM_OPL *opl;\n"
        "    PortioList port_list;\n};",
        "    int16_t *mixbuf;\n"
        "    int16_t *mixbuf2;\n"
        "    SWVoiceOut *voice;\n"
        "    int left, pos, samples;\n"
        "    FM_OPL *opl[2];\n"
        "    uint8_t bank_addr[2];\n"
        "    uint8_t conn4op;\n"
        "    bool opl3_mode;\n"
        "    PortioList port_list;\n"
        "};\n\n"
        "static uint32_t opl3_sb_gain_l = 65536;\n"
        "static uint32_t opl3_sb_gain_r = 65536;\n"
        "void mister_opl3_set_sb_vol(uint32_t gain_l, uint32_t gain_r);\n"
        "void mister_opl3_set_sb_vol(uint32_t gain_l, uint32_t gain_r)\n"
        "{\n"
        "    opl3_sb_gain_l = gain_l;\n"
        "    opl3_sb_gain_r = gain_r;\n"
        "}",
    )
    patch_replace(
        adlib_c,
        "OPLTimerOver (s->opl[0], n);",
        "    OPLTimerOver (s->opl, n);",
        "    OPLTimerOver (s->opl[0], n);",
    )
    patch_replace(
        adlib_c,
        "int bank = (nport & 2) ? 1 : 0;",
        "static void adlib_write(void *opaque, uint32_t nport, uint32_t val)\n"
        "{\n"
        "    AdlibState *s = opaque;\n"
        "    int a = nport & 3;\n\n"
        "    s->active = 1;\n"
        "    audio_be_set_active_out(s->audio_be, s->voice, 1);\n\n"
        "    adlib_kill_timers (s);\n\n"
        "    OPLWrite (s->opl, a, val);\n"
        "}\n\n"
        "static uint32_t adlib_read(void *opaque, uint32_t nport)\n"
        "{\n"
        "    AdlibState *s = opaque;\n"
        "    int a = nport & 3;\n\n"
        "    adlib_kill_timers (s);\n"
        "    return OPLRead (s->opl, a);\n"
        "}",
        "static void adlib_write(void *opaque, uint32_t nport, uint32_t val)\n"
        "{\n"
        "    AdlibState *s = opaque;\n"
        "    int bank = (nport & 2) ? 1 : 0;\n"
        "    int a = nport & 1;\n\n"
        "    s->active = 1;\n"
        "    audio_be_set_active_out(s->audio_be, s->voice, 1);\n\n"
        "    adlib_kill_timers (s);\n\n"
        "    if (bank == 1) {\n"
        "        if (a == 0) {\n"
        "            s->bank_addr[1] = (uint8_t)val;\n"
        "            OPLWrite(s->opl[1], 0, val);\n"
        "        } else if (s->bank_addr[1] == 0x05) {\n"
        "            s->opl3_mode = (val & 1) != 0;\n"
        "        } else if (s->bank_addr[1] == 0x04) {\n"
        "            s->conn4op = (uint8_t)(val & 0x3F);\n"
        "        } else {\n"
        "            uint8_t reg = s->bank_addr[1];\n"
        "            OPLWrite(s->opl[1], 1, val);\n"
        "            if (s->opl3_mode && ((reg >= 0xA0 && reg <= 0xA2) || (reg >= 0xB0 && reg <= 0xB2))) {\n"
        "                int ch = reg & 0x03;\n"
        "                if ((s->conn4op >> 3) & (1U << ch)) {\n"
        "                    OPLWrite(s->opl[1], 0, reg + 3);\n"
        "                    OPLWrite(s->opl[1], 1, val);\n"
        "                    OPLWrite(s->opl[1], 0, reg);\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "    } else {\n"
        "        if (a == 0) {\n"
        "            s->bank_addr[0] = (uint8_t)val;\n"
        "            OPLWrite(s->opl[0], 0, val);\n"
        "        } else {\n"
        "            uint8_t reg = s->bank_addr[0];\n"
        "            OPLWrite(s->opl[0], 1, val);\n"
        "            if (s->opl3_mode && ((reg >= 0xA0 && reg <= 0xA2) || (reg >= 0xB0 && reg <= 0xB2))) {\n"
        "                int ch = reg & 0x03;\n"
        "                if (s->conn4op & (1U << ch)) {\n"
        "                    OPLWrite(s->opl[0], 0, reg + 3);\n"
        "                    OPLWrite(s->opl[0], 1, val);\n"
        "                    OPLWrite(s->opl[0], 0, reg);\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n\n"
        "static uint32_t adlib_read(void *opaque, uint32_t nport)\n"
        "{\n"
        "    AdlibState *s = opaque;\n"
        "    int a = nport & 1;\n\n"
        "    adlib_kill_timers (s);\n"
        "    return OPLRead(s->opl[0], a);\n"
        "}",
    )
    patch_replace(
        adlib_c,
        "YM3812UpdateStereo (s->opl[1],",
        "    YM3812UpdateOne (s->opl, s->mixbuf + s->pos, samples);",
        "    YM3812UpdateStereo (s->opl[0], s->mixbuf + (s->pos * 2), samples, s->opl3_mode, s->conn4op & 0x07);\n"
        "    if (s->opl[1] && s->mixbuf2) {\n"
        "        YM3812UpdateStereo (s->opl[1], s->mixbuf2, samples, s->opl3_mode, (s->conn4op >> 3) & 0x07);\n"
        "        for (int i = 0; i < samples * 2; i++) {\n"
        "            int32_t sum = (int32_t)s->mixbuf[s->pos * 2 + i] + (int32_t)s->mixbuf2[i];\n"
        "            uint32_t g = (i & 1) ? opl3_sb_gain_r : opl3_sb_gain_l;\n"
        "            if (g < 65536U) { sum = (int32_t)(((int64_t)sum * (int64_t)g) >> 16); }\n"
        "            if (sum > 32767) sum = 32767;\n"
        "            else if (sum < -32768) sum = -32768;\n"
        "            s->mixbuf[s->pos * 2 + i] = (int16_t)sum;\n"
        "        }\n"
        "    }",
    )
    patch_replace(
        adlib_c,
        "OPLDestroy (s->opl[i]);",
        "    if (s->opl) {\n"
        "        OPLDestroy (s->opl);\n"
        "        s->opl = NULL;\n"
        "    }\n\n"
        "    g_free(s->mixbuf);",
        "    for (int i = 0; i < 2; i++) {\n"
        "        if (s->opl[i]) {\n"
        "            OPLDestroy (s->opl[i]);\n"
        "            s->opl[i] = NULL;\n"
        "        }\n"
        "    }\n\n"
        "    g_free(s->mixbuf);\n"
        "    g_free(s->mixbuf2);",
    )
    patch_replace(
        adlib_c,
        "s->opl[1] = OPLCreate (3579545, s->freq);",
        "    s->opl = OPLCreate (3579545, s->freq);\n"
        "    if (!s->opl) {\n"
        "        error_setg (errp, \"OPLCreate %d failed\", s->freq);\n"
        "        return;\n"
        "    }\n"
        "    else {\n"
        "        OPLSetTimerHandler(s->opl, timer_handler, s);\n"
        "        s->enabled = 1;\n"
        "    }",
        "    s->opl[0] = OPLCreate (3579545, s->freq);\n"
        "    s->opl[1] = OPLCreate (3579545, s->freq);\n"
        "    if (!s->opl[0] || !s->opl[1]) {\n"
        "        Adlib_fini(s);\n"
        "        error_setg (errp, \"OPLCreate %d failed\", s->freq);\n"
        "        return;\n"
        "    }\n"
        "    OPLSetTimerHandler(s->opl[0], timer_handler, s);\n"
        "    s->enabled = 1;",
    )
    patch_replace(
        adlib_c,
        "s->mixbuf2 = g_malloc0 (s->samples << SHIFT);",
        "    s->mixbuf = g_malloc0 (s->samples << SHIFT);",
        "    s->mixbuf = g_malloc0 (s->samples << SHIFT);\n"
        "    s->mixbuf2 = g_malloc0 (s->samples << SHIFT);",
    )

    # 9. Patched VBE 2.0 VGABIOS ROM (4F0Ah PM stub + 28-mode cap)
    src_rom = qemu_dir / "pc-bios" / "vgabios-stdvga.bin"
    if src_rom.is_file():
        build_vgabios_ao486(src_rom, repo_root / "roms" / "vgabios-ao486.bin")

    print("All MiSTer AO486 QEMU patches applied cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
