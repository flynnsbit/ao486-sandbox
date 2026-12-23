# MiSTer AO486 Sandbox (`qemu-system-i386` + Native `IMGSET` `0xFA` + Zero-Copy `.cue`/`.bin`)

A local macOS/Linux 486 emulator sandbox tuned to match **MiSTer FPGA `ao486_MiSTer`** hardware — replicating the exact `IMGSET.EXE` ATA vendor command (`0xFA`), multi-track `.cue`/`.bin` & Red Book CD-Audio, CT1741 Sound Blaster 16, ET4000/Bochs SVGA + VBE 2.0 `4F0Ah` protected-mode interface, and 486 CPUID — so **unmodified** MiSTer VHDs, `.bat` launch scripts, `IMGTRY.BAT`, `CHKDRV.EXE`, `XCDROM.SYS`, `SHSUCDX.COM`, and `MYMENU.EXE` can be verified automatically (100/100 visually verified on `eXoDOS_Favs_Top100_486.vhd`) before deploying to FPGA hardware.

## MiSTer FPGA `ao486_MiSTer` Hardware Fidelity Matrix

| Subsystem | Real MiSTer `ao486_MiSTer` | Patched QEMU 11.1.4 Sandbox |
|---|---|---|
| **CPU** | 80486 soft-core (~486DX-33 to DX2-90, `CPUID` without Pentium VME/PSE) | `-cpu 486,-vme,-pse` (auto-retries `--icount 4` on `Divide overflow`/`Runtime error 200`, and `family=5` for CPUID-buggy games like *FIFA*) |
| **RAM / Bus / LPT** | 32–256 MB SDRAM, ISA-only, no LPT1 IRQ 7 conflict | `-m 32 -parallel none` (frees IRQ 7 cleanly for SB16) |
| **VGA & Retrace** | ET4000/Bochs SVGA (active graphics mode not blanked when `ar_index` bit 5 = 0; real VBlank timing) | `-vga std,retrace=precise` + `hw/display/vga.c` (CR10 + bounds + `post_load` refresh + ET4000 PAS graphics fix for Dynamix `SX.OVL` titles like *TIM 1/2*) |
| **VBE 2.0 / VGABIOS** | Bochs-derived `boot1.rom` (~28 DOS SVGA modes, VBE 2.0 PM bank/palette) | `roms/vgabios-ao486.bin` (patched SeaVGABIOS with 32-bit VBE 2.0 `INT 10h AX=4F0Ah` `SetWindow`/`SetDisplayStart`/`SetPaletteData` + 28-mode classic DOS cap fixing *Warcraft II* & VBE 2.0 DOS/4GW games) |
| **ET4000AX SVGA (`z486` `20261222`)** | `z486_MiSTer` `video_card_mode=0` Tseng ET4000AX + 2 MB VRAM + STG1700/AT&T HiColor DAC + `boot1.rom` V8.00N | `--vga et4000ax` (`-vga none -device et4000ax`, `qemu-src/hw/display/et4000_vga.c`): real Tseng V8.00N VBIOS (`roms/et4000ax.rom`), `0x3BF`/`0x3D8` KEY, `0x3CD`/`0x3CB` dual-aperture 2 MB banking (`0x33->0x11` AX identity), `SR06..07`, `CR31..37/3F`, `AR16..17`, `0x3C6` 4-read HiColor DAC (15/16/24bpp), auto-selected by `machine=svga_et4000`/`svga_et3000` |
| **S3 Vision864 / Trio64 (`z486` Win3x/DOS)** | `z486_MiSTer` (`exodos-win3x-s3accel` / `exodos-native`) S3 Vision864/Trio64 + 8514/A 2D accelerator + 64×64 HGC | `--vga s3` (`-vga none -device s3-vision864` or `s3-trio64`, `qemu-src/hw/display/s3_vga.c`): full S3 CR2D..CR6F, SR08..SR1F, SDAC `0x3C6`, LFB + 64 KB banking (`CR35/CR51/CR6A`), 8514/A I/O + `0xA0000` MMIO + packed MMIO 2D engine (`RECT`/`BITBLT`/`PATBLT`/`LINE`/`SSV`/`PIX_TRANS`), and 64×64 2bpp HGC — runs untouched eXoWin3x `S3VSND.DRV` + `VDDS3VSN.386` + `fastmmio=on` natively |
| **Sound Blaster 16 / OPL3 / Gameport ISA Pacing** | CT1741 DSP v4.05 (`A220 I7 D1 H5`), Dual-Bank OPL3, IBM PC Gameport (`0x201`), 8 MHz ISA bus pacing (`12 BCLKs = 1.5 µs` on `0x388–38B`, `0x220–22F`, `0x201` in `iobus_adapter.sv`) | `-device sb16,irq=7,dma=1,dma16=5` + `-device adlib` + `-device mister-joystick` + `hw/misc/mister_sysctl.c` (`mister_isa_pace_io()` 1.5 µs 8 MHz ISA cycle pacing preventing timed-mode Gameport ~10× overflow & SB/OPL polling races, DSP `0xE2` DMA ID, CT1741 8-bit DMA fallback, Dual-Bank OPL3 4-op synthesis) |
| **CD-ROM & CD-DA** | ATAPI secondary master, multi-track ISO/BIN+CUE TOC, Red Book CD-Audio | `block/cue.c` + `hw/ide/atapi.c` (zero-copy `.cue`/`.bin`/`.ccd`/`.img`, one-shot `UNIT_ATTENTION` for `XCDROM.SYS`, multi-track CUE TOC + MMC-2 `format=1`, advancing 75 fps `atapi_cdda` `0x42/0x45/0x47/0x4B/0x4E`) |
| **MiSTer Image Swap** | ATA vendor cmd `0xFA` (`IMGSET.EXE` / `imgtry.bat`) | `hw/ide/mister_imgset.c` native ATA `0xFA` handler resolving paths under `MISTER_AO486_HOME` with JSONL telemetry |

### Known Remaining QEMU-vs-FPGA Differences
- **CPU Speed (TCG vs FPGA):** Unthrottled QEMU TCG runs much faster than a real 486DX2 (~500 MIPS vs ~20–30 MIPS) to keep batch tests fast (~15s/game). Speed-sensitive games (*Tyrian*, *Desert Strike*) automatically retry under `--icount 4` (~486DX-66 speed) unless `--strict` is passed.
- **No Hardware MPU-401 / MT-32 / GUS:** Matches a base MiSTer AO486 without `mt32-pi` attached; automated menu selection prefers Sound Blaster / CD Audio.
- **PCI vs Pure ISA:** QEMU `-M pc` exposes a PCI bridge (allowing Bochs VBE linear framebuffer); *I Have No Mouth, and I Must Scream* (SAGA engine) auto-retries on `-vga cirrus`.

## Architecture

1. **Native MiSTer `0xFA` IDE Hook (`qemu-src/hw/ide/mister_imgset.c` + `hw/ide/core.c` + `hw/ide/atapi.c`):**
   - Intercepts ATA command `0xFA` issued by `MiSTer-devel/ao486_MiSTer/sw/imgset/IMGSET.C` on ports `0x1F0` (`fdd0`, `fdd1`, `ide00`, `ide01`) and `0x170` (`ide10`, `ide11`).
   - Resolves 512-byte NUL-terminated paths case-insensitively under `MISTER_AO486_HOME` and hot-swaps ATAPI CD-ROM (`ide1-cd0`) or floppy (`floppy0`/`floppy1`), ejecting on missing files so `IMGTRY.BAT` + `CHKDRV.EXE` fallback behaves identically to FPGA hardware.
   - Implements one-shot ATAPI `UNIT_ATTENTION` (`cdrom_changed` `3 -> 4 -> 0`) for `XCDROM.SYS`, multi-track CUE TOC + MMC-2 `format=1`, and advancing 75 fps Red Book CD-Audio (`0x42/0x45/0x47/0x4B/0x4E`).
2. **Zero-Copy `.cue`/`.bin` & `.ccd`/`.img` Block Driver (`qemu-src/block/cue.c`):**
   - Parses `MODE1/2352`, `MODE2/2352`, `MODE1/2048`, and `MODE2/2336` sheets (plus direct raw 2352-byte CloneCD `.img`/`.bin` images) with zero temp copies and full multi-track TOC reporting.
3. **MiSTer-Matched SB16, VGA & VBE 2.0 Patches (`scripts/apply_qemu_patches.py`):**
   - `hw/audio/sb16.c`: DSP `0xE2` DMA ID, `50us` single-cycle probe timer (`dma_cmd8` & `dma_cmd`), `control()` voice activation order, CT1741 16-bit PCM fallback to 8-bit DMA when mixer `0x81` disables HDMA, and `fmt_bits==16` IRQ status bit.
   - `hw/display/vga.c`: precise retrace CR10 + bounds + `post_load` refresh, and ET4000/MiSTer PAS attribute behavior (never blank active graphics mode when `ar_index` bit 5 is 0).
   - `roms/vgabios-ao486.bin`: reproducibly patched from QEMU's `vgabios-stdvga.bin` with a 32-bit VBE 2.0 `INT 10h AX=4F0Ah` Protected-Mode Interface and a 28-mode classic DOS SVGA cap.
4. **Automated Parallel Test Harness & Interactive Launcher (`ao486_sandbox.py`):**
   - Always boots VHDs via a disposable zero-copy APFS CoW clone (with recomputed FAT32 `FSInfo`) + `qcow2` overlay so the original `.vhd` is never modified.
   - Uses warm `savevm`/`loadvm` DOS snapshots, nearest-neighbor PNG color verification (preventing false positives on monochrome crash dumps in graphics mode), auto-answers `JChoice` menus, and supports automatic hardware fallback retries (`--strict` to disable).

## Building Custom QEMU

Prerequisites:
- **macOS:** `brew install ninja meson pkg-config glib pixman qemu mtools`
- **Linux (Debian/Ubuntu):** `sudo apt install ninja-build meson pkg-config libglib2.0-dev libpixman-1-dev qemu-utils mtools`
- **Python 3.10+** with `Pillow` (`pip install pillow`) for PNG pixel analysis.

Build `build/qemu-system-i386` and `roms/vgabios-ao486.bin`:
```bash
./build_qemu.sh
```

## Usage

### Interactive GUI (Cocoa window + CoreAudio SB16/AdLib + live `IMGSET`)
```bash
# Standard MiSTer AO486 DOS pack (ET4000/Bochs SVGA)
python3 ao486_sandbox.py --vhd /path/to/MyPack.vhd --interactive

# Native Tseng ET4000AX (z486_MiSTer video_card_mode=0 — place boot1.rom into roms/et4000ax.rom)
python3 ao486_sandbox.py --vhd /path/to/MyPack.vhd --vga et4000ax --interactive

# Native S3 Vision864 / Trio64 (z486_MiSTer eXoWin3x / eXoDOS parity — runs untouched S3VSND.DRV + fastmmio=on)
# Place Phoenix S3 VBIOS ROMs from PCem-ROMs into roms/s3-vision864.rom (bahamas64.bin)
# and/or roms/s3-trio64.rom (86c764x1.bin).
python3 ao486_sandbox.py --vhd /path/to/eXoWin3x_Top100.vhd --vga s3 --interactive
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
  --games "Warcraft II - Tides of Darkness (1995)" "The Horde (1994)" "The Incredible Machine (1993)"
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
Pass `--strict` to disable automatic fallback retries (`--icount 4`, isolated 1-worker retry, `family=5`, `-vga cirrus`).

## Repo Layout

- `ao486_sandbox.py` — QMP controller, unified MiSTer AO486 profile, parallel batch test runner, and interactive launcher.
- `build_qemu.sh` — Downloads QEMU 11.1.4, applies MiSTer AO486 patches, and builds `build/qemu-system-i386` + `roms/vgabios-ao486.bin`.
- `scripts/apply_qemu_patches.py` — Idempotent patcher for upstream QEMU (`block/meson.build`, `hw/ide/*`, `hw/audio/sb16.c`, `hw/display/vga.c`, and `roms/vgabios-ao486.bin`).
- `qemu-src/hw/ide/mister_imgset.c` — ATA vendor command `0xFA` implementation matching `ao486_MiSTer/sw/imgset/IMGSET.C`.
- `qemu-src/block/cue.c` — Zero-copy `.cue`/`.bin` & `.ccd`/`.img` BlockDriver with multi-track TOC support.
- `roms/vgabios-ao486.bin` — Patched SeaVGABIOS with 32-bit VBE 2.0 `4F0Ah` PM interface + 28-mode classic DOS cap.
- `research/` — Technical write-ups, real MiSTer AO486/z486 hardware findings & binary fixes, and 100-game visual verification evidence:
  - [`research/real_hardware_findings.md`](research/real_hardware_findings.md) — Root causes & binary patches (*FIFA 94* `000Fh:000AC0E7h`, *TIM 1* `SX.OVL` IRQ 12 PS/2 mouse bug, *TIE Fighter* `C:\TIE.CD`), QEMU fidelity summary, MyMenu quick-menu engineering, and real MiSTer spot-check log.
  - [`research/ao486_100game_evidence_report.md`](research/ao486_100game_evidence_report.md) — Full 100/100 `PASS_GFX` verification report.
  - [`research/gallery.html`](research/gallery.html) — Self-contained HTML visual gallery (all 100 screenshots embedded).
  - [`research/final_report.json`](research/final_report.json) — Machine-readable 100-game test report JSON.
