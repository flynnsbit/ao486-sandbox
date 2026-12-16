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

    # 5. hw/ide/atapi.c (one-shot UNIT_ATTENTION for DOS XCDROM.SYS)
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

    # 6. hw/audio/sb16.c (Miles AIL 2.x single-cycle DMA probe & DSP 0x80 IRQ status)
    patch_replace(
        qemu_dir / "hw" / "audio" / "sb16.c",
        "Miles AIL 2.x",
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
        "    s->mixer_regs[0x82] |= 1;\n"
        "    qemu_irq_raise (s->pic);\n"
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
    print("All MiSTer AO486 QEMU patches applied cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
