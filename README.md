# MiSTer AO486 Sandbox (`qemu-system-i386` + Native `IMGSET` `0xFA` + Zero-Copy `.cue`/`.bin`)

A local macOS/Linux 486 emulator sandbox that replicates MiSTer FPGA AO486's exact hardware CD/floppy mounting protocol (`IMGSET.EXE` ATA vendor command `0xFA`) so **unmodified** MiSTer VHDs, `.bat` launch scripts, `IMGTRY.BAT`, `CHKDRV.EXE`, `XCDROM.SYS`, `SHSUCDX.COM`, and `MYMENU.EXE` can be tested automatically or interactively with **zero changes to the VHD or DOS utilities**.

## Architecture

1. **Native MiSTer `0xFA` IDE Hook (`qemu-src/hw/ide/mister_imgset.c` + `hw/ide/core.c` + `hw/ide/atapi.c`):**
   - Intercepts the exact ATA command `0xFA` issued by `MiSTer-devel/ao486_MiSTer/sw/imgset/IMGSET.C` on ports `0x1F0` (`fdd0`, `fdd1`, `ide00`, `ide01`) and `0x170` (`ide10`, `ide11`).
   - Reads the 512-byte NUL-terminated path via IDE PIO (`outpw`), resolves it case-insensitively under `MISTER_AO486_HOME` (the pack folder containing `cd/` and `floppy/`), and hot-swaps QEMU's ATAPI CD-ROM (`ide1-cd0`) or floppy (`floppy0`/`floppy1`).
   - Ejects the drive when a requested file does not exist (e.g., `IMGTRY.BAT` probing `.chd` before falling back to `.cue`/`.iso`) so unmodified `CHKDRV.EXE` sees empty media and triggers fallback identically to real AO486 FPGA hardware.
   - Implements one-shot ATAPI `UNIT_ATTENTION` (`cdrom_changed` `3 -> 4 -> 0`) so DOS `XCDROM.SYS` (which omits `REQUEST SENSE 0x03`) handles hot disc swaps cleanly without stalling on `NOT_READY`.
   - Emits structured JSONL mount telemetry to `MISTER_IMGSET_LOG` and stderr (`[MISTER-IMGSET]`).
2. **Zero-Copy `.cue`/`.bin` & `.ccd`/`.img` Block Driver (`qemu-src/block/cue.c`):**
   - Parses `MODE1/2352`, `MODE2/2352`, `MODE1/2048`, and `MODE2/2336` sheets (plus direct raw 2352-byte CloneCD `.img`/`.bin` images detected via ISO9660 `CD001` at LBA 16) and translates 2048-byte ATAPI reads directly into the backing file with zero temp copies.
3. **Miles AIL 2.x SB16 Single-Cycle DMA Probe Fix (`scripts/apply_qemu_patches.py` → `hw/audio/sb16.c`):**
   - Sets `mixer_regs[0x82] |= 1` on DSP `0x80` silence interrupts and completes tiny (`<= 64` byte) single-cycle DMA probes immediately so Miles AIL 2.x/3.x drivers (`sbpdig.adv`, `a32sbpdg.dll`, `sb16.dig` in *The 7th Guest*, *Panzer General*, *Dark Sun 1 & 2*, *Jagged Alliance*) detect SB16 cleanly under fast TCG emulation.
4. **Automated Parallel Test Harness & Interactive Launcher (`ao486_sandbox.py`):**
   - Always boots VHDs via a disposable zero-copy CoW clone + `qcow2` overlay (original `.vhd` is never modified).
   - Pre-stages 5-character lowercase `g001`..`g999` launchers on the disposable CoW clone (eliminating BIOS 16-byte keyboard buffer overflows), restores warm `savevm`/`loadvm` DOS snapshots (`~0.1s` per game), inspects VGA text memory (`0xB8000`) for DOS/CD/memory errors, auto-answers `JChoice` sound/setup menus (preferring Sound Blaster), verifies VGA/SVGA graphics mode switches, and captures PNG screenshots + `report.json`.

## Building Custom QEMU

Prerequisites:
- **macOS:** `brew install ninja meson pkg-config glib pixman qemu mtools`
- **Linux (Debian/Ubuntu):** `sudo apt install ninja-build meson pkg-config libglib2.0-dev libpixman-1-dev qemu-utils mtools`
- **Python 3.10+** with `Pillow` (`pip install pillow`) for PNG pixel analysis.

Build `build/qemu-system-i386`:
```bash
./build_qemu.sh
```

## Usage

### Interactive GUI (Cocoa window + CoreAudio SB16/AdLib + live `IMGSET`)
```bash
python3 ao486_sandbox.py --vhd /path/to/MyPack.vhd --interactive
```

### Quick `IMGSET` + `CHKDRV` + `DIR D:` Verification
```bash
python3 ao486_sandbox.py --vhd /path/to/MyPack.vhd --verify-cd "/cd/7thguest/t7g1.cue"
```

### Automated Test of Specific Games
```bash
python3 ao486_sandbox.py \
  --vhd /path/to/MyPack.vhd \
  --out /tmp/ao486-report \
  --games "DOOM (1993)" "Command & Conquer (1995)" "The 7th Guest (1993)"
```

### Automated Parallel Test of Every Game in a VHD
```bash
python3 ao486_sandbox.py \
  --vhd /path/to/MyPack.vhd \
  --all \
  --workers 4 \
  --wait 18 \
  --out /tmp/ao486-full-report
```

## Repo Layout

- `ao486_sandbox.py` — QMP controller, parallel batch test runner, and interactive launcher.
- `build_qemu.sh` — Downloads QEMU 11.1.4, applies MiSTer AO486 patches, and builds `build/qemu-system-i386`.
- `scripts/apply_qemu_patches.py` — Idempotent patcher for upstream QEMU `block/meson.build`, `hw/ide/*`, and `hw/audio/sb16.c`.
- `qemu-src/hw/ide/mister_imgset.c` — ATA vendor command `0xFA` implementation matching `ao486_MiSTer/sw/imgset/IMGSET.C`.
- `qemu-src/block/cue.c` — Zero-copy `.cue`/`.bin` & `.ccd`/`.img` BlockDriver.
