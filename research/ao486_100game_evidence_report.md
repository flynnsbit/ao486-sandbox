# MiSTer AO486 100-Game Sandbox Verification Report (**100 / 100 PASS_GFX**)

- **Target Pack:** `eXoDOS_Favs_Top100_486.vhd` (synced locally & on NAS `/Volumes/_Roms/games/z486/eXoDOS_Favs_Top100_486.vhd`)
- **Final Visually Verified Score:** **100 / 100 `PASS_GFX`** (0 failures — every single PNG visually inspected to confirm live title/intro/gameplay graphics!)
- **Visual Evidence Gallery (self-contained HTML):** [gallery.html](gallery.html)
- **Structured Results JSON:** [final_report.json](final_report.json)

---

## MiSTer FPGA `ao486_MiSTer` Hardware Fidelity Matrix

Before expanding to larger packs, QEMU 11.1.4 (`flynnsbit/ao486-sandbox`) was audited and patched at the hardware emulation layer to closely match real **MiSTer FPGA `ao486_MiSTer`** behavior so unmodified VHDs and scripts run under **one unified MiSTer AO486 profile**:

| Subsystem | Real MiSTer `ao486_MiSTer` | Patched QEMU 11.1.4 Sandbox (`ao486_sandbox.py`) | Games Unblocked |
|---|---|---|---|
| **CPU** | 486 soft-core (~486DX-33 to DX2-90, `CPUID` without Pentium VME/PSE) | `-cpu 486,-vme,-pse` (auto-retry `--icount 4` on `Divide overflow`/`Runtime error 200`, `family=5` for CPUID edge cases) | *Tyrian*, *Desert Strike*, *FIFA* |
| **VGA Attribute Controller** | ET4000/Bochs SVGA (does not blank active graphics when `ar_index` bit 5 = 0) | `hw/display/vga.c`: only enter `GMODE_BLANK` when `!graphics_mode` | *The Incredible Machine (1993)*, *The Incredible Machine 2 (1994)* |
| **VGA VBlank Timing** | Real 60/70 Hz VSync (`0x3DA`) | `-vga std,retrace=precise` + CR10/bounds/`post_load` refresh | All VSync-timed VGA titles |
| **VBE 2.0 / VGABIOS** | Bochs-derived `boot1.rom` (~28 DOS SVGA modes, VBE 2.0 PM interface) | `roms/vgabios-ao486.bin`: 32-bit VBE 2.0 `INT 10h AX=4F0Ah` (`SetWindow`/`SetDisplayStart`/`SetPaletteData`) + 28-mode classic DOS cap (`0x100..0x11B`) | *Warcraft II: Tides of Darkness (1995)* + VBE 2.0 DOS/4GW SVGA games |
| **Sound Blaster 16** | CT1741 DSP v4.05 (`A220 I7 D1 H5`), 16-bit PCM fallback to 8-bit DMA when mixer `0x81` clears HDMA bits | `hw/audio/sb16.c`: DSP `0xE2` DMA ID, `50µs` single-cycle probe timer, `control()` voice activation order, CT1741 8-bit DMA fallback + `fmt_bits==16` IRQ status bit | *The Horde (1994)*, *Descent*, *King's Quest V*, *QFG1 SCI*, *7th Guest*, *Panzer General*, *Dark Sun 1/2*, *Jagged Alliance* |
| **CD-ROM & CD-DA** | ATAPI secondary master, multi-track BIN+CUE TOC, Red Book CD-Audio | `block/cue.c` + `hw/ide/atapi.c`: zero-copy `.cue`/`.bin`/`.ccd`/`.img`, one-shot `UNIT_ATTENTION` for `XCDROM.SYS`, multi-track CUE TOC + MMC-2 `format=1`, 75 fps `atapi_cdda` (`0x42/0x45/0x47/0x4B/0x4E`) | *Lemmings*, *TIM 2*, *The Horde*, *Warcraft II*, all multi-track CD games |
| **MiSTer Image Swap** | ATA vendor cmd `0xFA` (`IMGSET.EXE` / `imgtry.bat`) | `hw/ide/mister_imgset.c`: native ATA `0xFA` handler (zero changes to `IMGSET.EXE` or VHD) | All 55+ CD/floppy games |

---

## Final 5 Root Causes Resolved (95/100 → 100/100)

1. **Star Wars - TIE Fighter (Collector's CD-ROM) (1995)** — *Converter fix (backported to `ExoDOSConverter`)*
   - `TIE.CD` is an 8-byte root path pointer file (`C:\GAMES\STARWA~2\TIECD`), not a directory. Added automatic `C:\TIE.CD` root staging in `dosforgevhd.py` and synced both local & NAS VHDs.
2. **The Incredible Machine (1993) & The Incredible Machine 2 (1994)** — *QEMU `vga.c` fix*
   - Dynamix `SX.OVL` writes VGA Attribute Controller palette registers `0x3C0` leaving PAS bit 5 (`ar_index & 0x20`) cleared while `GR6 & 1` graphics mode is active. Stock QEMU forced `GMODE_BLANK`, whereas real ET4000 / MiSTer `ao486` displays active graphics cleanly.
3. **Warcraft II: Tides of Darkness (1995)** — *QEMU SeaVGABIOS (`roms/vgabios-ao486.bin`) double fix*
   - Stock SeaVGABIOS reported VBE 3.0 (`0x0300`) while leaving `INT 10h AX=4F0Ah` unimplemented (`AX=0100`), causing `WAR2` to call a `NULL` `SetWindow` pointer (`0260:00000009`).
   - Stock SeaVGABIOS also returned 110 VBE modes (`0x100..0x199`), overflowing `WAR2`'s fixed mode array and overwriting pointers with `0xFFFF0199`. Implementing the 32-bit `4F0Ah` PM table and capping the mode list to 28 classic DOS modes (`0x100..0x11B`) fixed both faults cleanly.
4. **The Horde (1994)** — *QEMU `sb16.c` CT1741 fix*
   - `HORDE.EXE` disables 16-bit HDMA in SB16 Mixer `0x81` (`0x02`, channel 1 only) and sends `0xB6` (16-bit auto-init PCM) expecting CT1741's documented fallback to 8-bit DMA channel 1 with 16-bit IRQ status (`0x02`, acked via `0x22F`). Stock QEMU hardcoded `use_hdma = (cmd < 0xc0)` and starved `HORDE.EXE` of audio IRQs. With the CT1741 fallback + 50µs physical-rate probe timer, *The Horde* streams 157+ SB16 IRQs and plays full-color live-action FMV under `--strict`.

---

## Remaining Edge Cases to Watch on Real MiSTer FPGA

- **CPU-Speed-Sensitive Titles (`Tyrian`, `Desert Strike`):** Real MiSTer `ao486` runs near 486DX-33/DX2-66 speed (where `Tyrian` and `Desert Strike` run cleanly without `Runtime error 200` / `Divide overflow`), whereas unthrottled QEMU TCG runs much faster and uses automatic `--icount 4` retry.
- **CPUID `family=4` (`FIFA International Soccer`):** Runs in sandbox via automatic `family=5` retry; worth a quick spot-check on real MiSTer `ao486` (depending on the core's CPUID setting).
- **SAGA SVGA (`I Have No Mouth, and I Must Scream`):** Runs in sandbox via automatic `-vga cirrus` retry; worth a quick spot-check on real MiSTer `ao486` `boot1.rom`.
- **No `mt32-pi` in Sandbox:** Games with MIDI-only menus or MPU-401 probes (e.g., *TIM 2* CD Audio option) behave as a base MiSTer without `mt32-pi` attached.
