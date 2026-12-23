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
        "hw/audio/sb16.c",
        "hw/audio/adlib.c",
        "hw/audio/fmopl.c",
        "hw/audio/fmopl.h",
        "hw/input/mister_joystick.c",
        "hw/misc/mister_sysctl.c",
        "hw/display/s3_vga.c",
        "hw/display/et4000_vga.c",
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

    # 3b. hw/display/meson.build (S3 Vision864 / Trio64 + Tseng ET4000AX SVGA)
    patch_replace(
        qemu_dir / "hw" / "display" / "meson.build",
        "s3_vga.c",
        "system_ss.add(when: 'CONFIG_VGA_PCI', if_true: files('vga-pci.c'))",
        "system_ss.add(when: 'CONFIG_VGA_PCI', if_true: files('vga-pci.c', 's3_vga.c'))",
    )
    patch_replace(
        qemu_dir / "hw" / "display" / "meson.build",
        "et4000_vga.c",
        "system_ss.add(when: 'CONFIG_VGA_ISA', if_true: files('vga-isa.c'))",
        "system_ss.add(when: 'CONFIG_VGA_ISA', if_true: files('vga-isa.c', 'et4000_vga.c'))",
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

    # 3e. hw/misc/meson.build (MiSTer z486 SYSCTL at 0x8888..0x888F)
    patch_replace(
        qemu_dir / "hw" / "misc" / "meson.build",
        "mister_sysctl.c",
        "system_ss.add(when: 'CONFIG_LASI', if_true: files('lasi.c'))",
        "system_ss.add(when: 'CONFIG_LASI', if_true: files('lasi.c'))\n\n"
        "# MiSTer z486/AO486 SYSCTL ISA device\n"
        "system_ss.add(when: 'CONFIG_ISA_BUS', if_true: files('mister_sysctl.c'))",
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
        "transfer_request == 0xf0",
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
        "    bool want_raw_cdda = (transfer_request == 0xf8 || transfer_request == 0xf0 ||\n"
        "                          transfer_request == 0x58 || transfer_request == 0x78 ||\n"
        "                          transfer_request == 0xb8) ||\n"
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
        "    mister_cdda_stop(s);\n\n"
        "    switch (transfer_request) {\n"
        "    case 0x10:\n"
        "        if (!want_raw_cdda) {\n"
        "            /* normal 2048-byte data read */\n"
        "            ide_atapi_cmd_read(s, lba, nb_sectors, 2048);\n"
        "            break;\n"
        "        }\n"
        "        /* fall through for MMC-2 CD-DA audio sector (2352B User Data) */\n"
        "    case 0xf8:\n"
        "    case 0xf0:\n"
        "    case 0x58:\n"
        "    case 0x78:\n"
        "    case 0xb8: {\n"
        "        unsigned int sec_sz = (transfer_request == 0x58 || transfer_request == 0x78 ||\n"
        "                               transfer_request == 0xb8) ? 2336U : 2352U;\n"
        "        unsigned int sec_off = (sec_sz == 2336U) ? 16U : 0U;\n"
        "        if (cue_leadout > 0) {\n"
        "            if ((uint64_t)nb_sectors * sec_sz > (uint64_t)s->io_buffer_total_len) {\n"
        "                /* Avoid falling through to ide_atapi_cmd_read() assert() on audio LBAs */\n"
        "                if (lba >= total_sectors || lba + nb_sectors > total_sectors || sec_sz == 2336U) {\n"
        "                    ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_INV_FIELD_IN_CMD_PACKET);\n"
        "                    break;\n"
        "                }\n"
        "            } else {\n"
        "                bool raw_ok = true;\n"
        "                uint8_t tmp[2352];\n"
        "                for (unsigned int i = 0; i < nb_sectors; i++) {\n"
        "                    if (bdrv_cue_read_raw_sector(blk_bs(s->blk), lba + i, tmp) != 2352) {\n"
        "                        raw_ok = false;\n"
        "                        break;\n"
        "                    }\n"
        "                    memcpy(s->io_buffer + i * sec_sz, tmp + sec_off, sec_sz);\n"
        "                }\n"
        "                if (raw_ok) {\n"
        "                    ide_atapi_cmd_reply(s, (int)(nb_sectors * sec_sz), (int)(nb_sectors * sec_sz));\n"
        "                    break;\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "        if (lba >= total_sectors || nb_sectors > total_sectors - lba) {\n"
        "            ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_LOGICAL_BLOCK_OOR);\n"
        "            break;\n"
        "        }\n"
        "        ide_atapi_cmd_read(s, lba, nb_sectors, 2352);\n"
        "        break;\n"
        "    }",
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
        "    } else if (!start) {\n        mister_cdda_stop(s);\n    }",
        "        if (s->tray_open != !start) {\n"
        "            blk_eject(s->blk, !start);\n"
        "            s->tray_open = !start;\n"
        "        }\n"
        "    }",
        "        if (!start) {\n"
        "            mister_cdda_stop(s);\n"
        "        }\n\n"
        "        if (s->tray_open != !start) {\n"
        "            blk_eject(s->blk, !start);\n"
        "            s->tray_open = !start;\n"
        "        }\n"
        "    } else if (!start) {\n"
        "        mister_cdda_stop(s);\n"
        "    }",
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

    # 6. hw/audio/sb16.c + adlib.c + fmopl.c + fmopl.h are copied verbatim from qemu-src/hw/audio/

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
        "    case 2:\n    case 6:",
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
        "        if (s->irq_timer) {\n"
        "            out = ((d % s->count) == 0 && d != 0) ? 1 : 0;\n"
        "        } else {\n"
        "            out = ((d % s->count) == 0 && d != 0) ? 0 : 1;\n"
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

    # 8c/8d: sb16.c, adlib.c, fmopl.c, fmopl.h are copied verbatim from qemu-src/hw/audio/

    # 8e. Round 3 First-Principles Parity Upgrades (ATAPI SEEK/READ_CD/ModeSense/TOC1,
    #     PC Speaker 15.085us Port 0x61 refresh + SB16 0x3B gain, PIT GATE2=0, RTC Reg C PF)
    patch_replace(
        qemu_dir / "hw" / "ide" / "core.c",
        "extern void mister_cdda_stop(IDEState *s);",
        "static void ide_reset(IDEState *s)\n{\n    trace_ide_reset(s);",
        "extern void mister_cdda_stop(IDEState *s);\n\n"
        "static void ide_reset(IDEState *s)\n{\n    trace_ide_reset(s);\n"
        "    if (s->drive_kind == IDE_CD) {\n        mister_cdda_stop(s);\n    }",
    )
    patch_replace(
        atapi_path,
        "extern void mister_cdda_seek(IDEState *s, uint32_t lba);",
        "extern void mister_cdda_stop(IDEState *s);",
        "extern void mister_cdda_stop(IDEState *s);\n"
        "extern void mister_cdda_seek(IDEState *s, uint32_t lba);\n"
        "extern bool bdrv_cue_find_track(BlockDriverState *bs, uint32_t lba,\n"
        "                                uint8_t *track_out, uint8_t *is_audio_out,\n"
        "                                uint32_t *track_start_lba_out);",
    )
    patch_replace(
        atapi_path,
        "case 0x3f: /* All Mode Pages",
        "            ide_atapi_cmd_reply(s, 30, max_len);\n"
        "            break;\n"
        "        default:",
        "            ide_atapi_cmd_reply(s, 30, max_len);\n"
        "            break;\n"
        "        case 0x3f: /* All Mode Pages (0x01 + 0x0E + 0x2A) */\n"
        "        {\n"
        "            uint8_t p_audio[24];\n"
        "            mister_cdda_mode_sense_audio(s, p_audio, 0);\n"
        "            memset(buf, 0, 62);\n"
        "            stw_be_p(&buf[0], 62 - 2);\n"
        "            buf[2] = atapi_medium_type(s);\n"
        "            buf[8] = MODE_PAGE_R_W_ERROR; buf[9] = 10; buf[10] = 0x05; buf[11] = 0x03;\n"
        "            memcpy(&buf[20], &p_audio[8], 16);\n"
        "            buf[36] = MODE_PAGE_CAPABILITIES; buf[37] = 24; buf[38] = 0x3b; buf[40] = 0x71;\n"
        "            buf[41] = 3 << 5; buf[42] = (1 << 0) | (1 << 3) | (1 << 5) | (s->tray_locked ? (1 << 1) : 0);\n"
        "            buf[43] = 0x03; stw_be_p(&buf[44], 704); buf[46] = 1; stw_be_p(&buf[48], 512); stw_be_p(&buf[50], 704);\n"
        "            ide_atapi_cmd_reply(s, 62, max_len);\n"
        "            break;\n"
        "        }\n"
        "        default:",
    )
    patch_replace(
        atapi_path,
        "static uint8_t atapi_medium_type(IDEState *s)",
        "static void cmd_mode_sense(IDEState *s, uint8_t *buf)\n"
        "{\n"
        "    int action, code;\n"
        "    int max_len;\n\n"
        "    max_len = lduw_be_p(buf + 7);\n"
        "    action = buf[2] >> 6;\n"
        "    code = buf[2] & 0x3f;\n\n"
        "    switch(action) {\n"
        "    case 0: /* current values */\n"
        "        switch(code) {\n"
        "        case MODE_PAGE_R_W_ERROR: /* error recovery */\n"
        "            stw_be_p(&buf[0], 16 - 2);\n"
        "            buf[2] = 0x70;",
        "static uint8_t atapi_medium_type(IDEState *s)\n"
        "{\n"
        "    if (s->tray_open) return 0x71;\n"
        "    if (!media_present(s)) return 0x70;\n"
        "    if (s->blk && blk_bs(s->blk) && bdrv_cue_get_last_track(blk_bs(s->blk)) > 1) return 0x03;\n"
        "    return 0x01;\n"
        "}\n\n"
        "static void cmd_mode_sense(IDEState *s, uint8_t *buf)\n"
        "{\n"
        "    int action, code;\n"
        "    int max_len;\n"
        "    uint8_t med_type = atapi_medium_type(s);\n\n"
        "    max_len = lduw_be_p(buf + 7);\n"
        "    action = buf[2] >> 6;\n"
        "    code = buf[2] & 0x3f;\n\n"
        "    switch(action) {\n"
        "    case 0: /* current values */\n"
        "        switch(code) {\n"
        "        case MODE_PAGE_R_W_ERROR: /* error recovery */\n"
        "            stw_be_p(&buf[0], 16 - 2);\n"
        "            buf[2] = med_type;",
    )
    patch_replace(
        atapi_path,
        "        case MODE_PAGE_CAPABILITIES:\n            stw_be_p(&buf[0], 30 - 2);\n            buf[2] = med_type;",
        "        case MODE_PAGE_CAPABILITIES:\n"
        "            stw_be_p(&buf[0], 30 - 2);\n"
        "            buf[2] = 0x70;",
        "        case MODE_PAGE_CAPABILITIES:\n"
        "            stw_be_p(&buf[0], 30 - 2);\n"
        "            buf[2] = med_type;",
    )
    patch_replace(
        atapi_path,
        "    mister_cdda_stop(s);\n    ide_atapi_cmd_read(s, lba, nb_sectors, 2048);",
        "    ide_atapi_cmd_read(s, lba, nb_sectors, 2048);\n"
        "}\n\n"
        "static void cmd_read_cd(IDEState *s, uint8_t* buf)\n",
        "    mister_cdda_stop(s);\n"
        "    ide_atapi_cmd_read(s, lba, nb_sectors, 2048);\n"
        "}\n\n"
        "static void cmd_read_cd(IDEState *s, uint8_t* buf)\n",
    )
    patch_replace(
        atapi_path,
        "mister_cdda_seek(s, lba);",
        "static void cmd_seek(IDEState *s, uint8_t* buf)\n"
        "{\n"
        "    unsigned int lba;\n"
        "    uint64_t total_sectors = s->nb_sectors >> 2;\n\n"
        "    lba = ldl_be_p(buf + 2);\n"
        "    if (lba >= total_sectors) {\n"
        "        ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_LOGICAL_BLOCK_OOR);\n"
        "        return;\n"
        "    }\n\n"
        "    ide_atapi_cmd_ok(s);\n"
        "}",
        "static void cmd_seek(IDEState *s, uint8_t* buf)\n"
        "{\n"
        "    unsigned int lba;\n"
        "    uint64_t total_sectors = s->nb_sectors >> 2;\n"
        "    uint32_t cue_leadout = bdrv_cue_get_leadout_lba(blk_bs(s->blk));\n"
        "    uint64_t max_lba = (cue_leadout > total_sectors) ? cue_leadout : total_sectors;\n\n"
        "    lba = ldl_be_p(buf + 2);\n"
        "    if (lba >= max_lba) {\n"
        "        ide_atapi_cmd_error(s, ILLEGAL_REQUEST, ASC_LOGICAL_BLOCK_OOR);\n"
        "        return;\n"
        "    }\n\n"
        "    mister_cdda_seek(s, lba);\n"
        "    ide_atapi_cmd_ok(s);\n"
        "}",
    )
    patch_replace(
        atapi_path,
        "uint8_t t1_is_audio = 0;",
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
        "    case 1: {\n"
        "        uint8_t t1_is_audio = 0;\n"
        "        uint32_t t1_lba = 0;\n"
        "        bdrv_cue_find_track(blk_bs(s->blk), 0, NULL, &t1_is_audio, &t1_lba);\n"
        "        memset(buf, 0, 12);\n"
        "        buf[1] = 0x0a; buf[2] = 0x01; buf[3] = 0x01;\n"
        "        buf[5] = t1_is_audio ? 0x10 : 0x14; buf[6] = 0x01;\n"
        "        if (msf) {\n"
        "            uint32_t t = t1_lba + 150U;\n"
        "            buf[9] = (uint8_t)((t / 75U) / 60U); buf[10] = (uint8_t)((t / 75U) % 60U); buf[11] = (uint8_t)(t % 75U);\n"
        "        } else {\n"
        "            stl_be_p(buf + 8, t1_lba);\n"
        "        }\n"
        "        ide_atapi_cmd_reply(s, 12, max_len);\n"
        "        break;\n"
        "    }",
    )
    pcspk_c = qemu_dir / "hw" / "audio" / "pcspk.c"
    patch_replace(
        pcspk_c,
        "mister_pcspk_set_sb_vol",
        "#include \"hw/audio/pcspk.h\"",
        "#include \"qemu/timer.h\"\n#include \"hw/audio/pcspk.h\"\n\n"
        "static uint32_t pcspk_sb_gain = 65536U;\n"
        "void mister_pcspk_set_sb_vol(uint32_t gain);\n"
        "void mister_pcspk_set_sb_vol(uint32_t gain) { pcspk_sb_gain = (gain > 65536U) ? 65536U : gain; }",
    )
    patch_replace(
        pcspk_c,
        "if (pcspk_sb_gain < 65536U)",
        "    while (free > 0) {\n"
        "        n = MIN(s->samples - s->play_pos, (unsigned int)free);\n"
        "        n = audio_be_write(s->audio_be, s->voice, &s->sample_buf[s->play_pos], n);\n"
        "        if (!n)\n"
        "            break;\n"
        "        s->play_pos = (s->play_pos + n) % s->samples;\n"
        "        free -= n;\n"
        "    }",
        "    while (free > 0) {\n"
        "        uint8_t tmp[256];\n"
        "        n = MIN(s->samples - s->play_pos, (unsigned int)free);\n"
        "        if (pcspk_sb_gain < 65536U) {\n"
        "            n = MIN(n, (unsigned int)sizeof(tmp));\n"
        "            for (unsigned int i = 0; i < n; i++) {\n"
        "                int32_t v = (int32_t)s->sample_buf[s->play_pos + i] - 128;\n"
        "                tmp[i] = (uint8_t)((((v * (int32_t)pcspk_sb_gain) >> 16) + 128) & 0xFF);\n"
        "            }\n"
        "            n = audio_be_write(s->audio_be, s->voice, tmp, n);\n"
        "        } else {\n"
        "            n = audio_be_write(s->audio_be, s->voice, &s->sample_buf[s->play_pos], n);\n"
        "        }\n"
        "        if (!n)\n"
        "            break;\n"
        "        s->play_pos = (s->play_pos + n) % s->samples;\n"
        "        free -= n;\n"
        "    }",
    )
    patch_replace(
        pcspk_c,
        "uint64_t pit_ticks = muldiv64(",
        "    s->dummy_refresh_clock ^= (1 << 4);\n\n"
        "    val = ch.gate | (s->data_on << 1) | s->dummy_refresh_clock |\n"
        "       (ch.out << 5);",
        "    uint64_t pit_ticks = muldiv64(qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL), PIT_FREQ, NANOSECONDS_PER_SECOND);\n"
        "    uint8_t refresh = (uint8_t)(((pit_ticks / 18ULL) & 1ULL) << 4);\n"
        "    s->dummy_refresh_clock = refresh;\n\n"
        "    val = ch.gate | (s->data_on << 1) | refresh |\n"
        "       (ch.out << 5);",
    )
    patch_replace(
        qemu_dir / "hw" / "timer" / "i8254.c",
        "elapsed < 1000",
        "    d = muldiv64(qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - s->count_load_time, PIT_FREQ,\n"
        "                 NANOSECONDS_PER_SECOND);",
        "    if (!s->gate && (s->mode == 0 || s->mode == 2 || s->mode == 3 || s->mode == 4)) {\n"
        "        d = 0;\n"
        "    } else {\n"
        "        int64_t elapsed = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - s->count_load_time;\n"
        "        if (elapsed < 1000) {\n"
        "            elapsed = 1000;\n"
        "        }\n"
        "        d = muldiv64(elapsed, PIT_FREQ, NANOSECONDS_PER_SECOND);\n"
        "    }",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "gusemu_hal.c",
        "matches z486 gf1.v",
        "    /* case 0x300:                      */ /* MIDI (not implemented) */\n"
        "    /* case 0x301:                      */ /* MIDI (not implemented) */",
        "    case 0x300:                          /* MIDI UART 6850 control (matches z486 gf1.v) */\n"
        "        return 0x02;\n"
        "    case 0x301:                          /* MIDI data (matches z486 gf1.v) */\n"
        "        return 0x00;",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "gusemu_hal.c",
        "GUSreset readback",
        "        /* case 0x4c: return GUSregb(GUS4cReset);   */ /* GUSreset: write only*/",
        "        case 0x4c:\n"
        "            return GUSregb(GUS4cReset) & 0x07;      /* GUSreset readback (matches z486 gf1.v) */",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "gusemu_hal.c",
        "real GF1: reg 0x42 aligns byte offset to 16B boundary",
        "            case 0x42:         /* DramDMAmemPosReg */\n"
        "                GUSregw(GUS42DMAStart) = (GUSregw(GUS42DMAStart) & readmask) | writedata;\n"
        "                GUSregb(GUS50DMAHigh) &= 0xf; /* full accuracy not needed */\n"
        "                break;",
        "            case 0x42:         /* DramDMAmemPosReg */\n"
        "                GUSregw(GUS42DMAStart) = (GUSregw(GUS42DMAStart) & readmask) | writedata;\n"
        "                GUSregb(GUS50DMAHigh) = 0; /* real GF1: reg 0x42 aligns byte offset to 16B boundary */\n"
        "                break;",
    )
    patch_replace(
        qemu_dir / "hw" / "audio" / "gusemu_hal.c",
        "unsigned int new_off = (unsigned int)(GUSregb(GUS50DMAHigh) & 0xf) + count;",
        "    GUSregw(GUS42DMAStart) += (uint16_t) (count >> 4); /* ToDo: add carry? */\n"
        "    GUSregb(GUS50DMAHigh)   = (uint8_t) ((count + GUSregb(GUS50DMAHigh)) & 0xf);",
        "    {\n"
        "        unsigned int new_off = (unsigned int)(GUSregb(GUS50DMAHigh) & 0xf) + count;\n"
        "        GUSregw(GUS42DMAStart) += (uint16_t)(new_off >> 4);\n"
        "        GUSregb(GUS50DMAHigh)   = (uint8_t)(new_off & 0xf);\n"
        "    }",
    )
    patch_replace(
        qemu_dir / "hw" / "timer" / "i8254_common.c",
        "if (!s->gate) {",
        "int pit_get_out(PITChannelState *s, int64_t current_time)\n{\n    uint64_t d;\n    int out;",
        "int pit_get_out(PITChannelState *s, int64_t current_time)\n{\n    uint64_t d;\n    int out;\n\n"
        "    if (!s->gate) {\n"
        "        if (s->mode == 2 || s->mode == 3 || s->mode == 6 || s->mode == 7) return 1;\n"
        "        if (s->mode == 0 || s->mode == 4) return 0;\n"
        "    }",
    )
    patch_replace(
        qemu_dir / "hw" / "rtc" / "mc146818rtc.c",
        "if (!(s->cmos_data[RTC_REG_B] & REG_B_PIE)) {",
        "        case RTC_REG_C:\n"
        "            ret = s->cmos_data[s->cmos_index];\n"
        "            qemu_irq_lower(s->irq);",
        "        case RTC_REG_C:\n"
        "            ret = s->cmos_data[s->cmos_index];\n"
        "            if (!(s->cmos_data[RTC_REG_B] & REG_B_PIE)) {\n"
        "                int rs = s->cmos_data[RTC_REG_A] & 0x0f;\n"
        "                if (rs != 0) {\n"
        "                    int pc = (rs <= 2) ? (rs + 7) : rs;\n"
        "                    int64_t pns = muldiv64(1ULL << (pc - 1), NANOSECONDS_PER_SECOND, 32768);\n"
        "                    int64_t now = qemu_clock_get_ns(rtc_clock);\n"
        "                    if (s->next_periodic_time == 0 || now >= s->next_periodic_time) {\n"
        "                        ret |= REG_C_PF;\n"
        "                        s->next_periodic_time = now + pns;\n"
        "                    }\n"
        "                }\n"
        "            }\n"
        "            qemu_irq_lower(s->irq);",
    )
    # 9. Patched VBE 2.0 VGABIOS ROM (4F0Ah PM stub + 28-mode cap)
    src_rom = qemu_dir / "pc-bios" / "vgabios-stdvga.bin"
    if src_rom.is_file():
        build_vgabios_ao486(src_rom, repo_root / "roms" / "vgabios-ao486.bin")

    print("All MiSTer AO486 QEMU patches applied cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
