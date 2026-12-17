# MiSTer AO486 / z486 Hardware Verification Findings & Solutions

This document records all root-cause findings, binary patches, emulator fidelity fixes, and launcher UX improvements discovered while verifying the **Top 100 eXoDOS 486 Favorites Pack** (`eXoDOS_Favs_Top100_486.vhd`) across both the patched QEMU 11.1.4 AO486 sandbox and real **MiSTer FPGA (`ao486` / `z486`)** hardware.

- **100-Game Sandbox Evidence Report:** [ao486_100game_evidence_report.md](ao486_100game_evidence_report.md)
- **Self-Contained Visual Evidence Gallery (100 screenshots):** [gallery.html](gallery.html)
- **Structured Machine-Readable Results:** [final_report.json](final_report.json)

---

## 1. Real MiSTer FPGA (`ao486` / `z486`) Hardware Spot-Check Log

| Game | Sandbox Result | Real MiSTer AO486/z486 Result | Root Cause & Fix |
|---|---|---|---|
| **FIFA International Soccer (1994)** | `PASS_GFX` | **PASS** *(after 7-byte patch)* | Phar Lap TNT SMC/CPUID stub fault (`000Fh:000AC0E7h`) — fixed via 7-byte `FIFA.EXE` patch (Section 2.1) |
| **The Incredible Machine (1993)** | `PASS_GFX` | **Fixed in sandbox (ready to re-verify on MiSTer)** | Dynamix `SX.OVL` IRQ probe masked slave PIC IRQ 12 (PS/2 mouse) — fixed via 35-byte `SX.OVL` patch (Section 2.2) |
| **The Incredible Machine 2 (1994)** | `PASS_GFX` | **PASS** | Worked cleanly on real MiSTer; sandbox unblocked by ET4000 `vga.c` PAS fix |
| **I Have No Mouth, and I Must Scream (1995)** | `PASS_GFX` | **PASS** | Worked cleanly on real MiSTer `boot1.rom` |
| **Tyrian (1995)** | `PASS_GFX` | **PASS** | Worked cleanly at MiSTer 486 speed |
| **Desert Strike: Return to the Gulf (1994)** | `PASS_GFX` | **PASS** | Worked cleanly at MiSTer 486 speed |
| **Star Wars: TIE Fighter (Collector's CD-ROM) (1995)** | `PASS_GFX` | **PASS** | `C:\TIE.CD` root pointer file fix backported to `ExoDOSConverter` (Section 2.3) |
| **Warcraft II: Tides of Darkness (1995)** | `PASS_GFX` | **PASS** | Worked cleanly on real MiSTer; sandbox unblocked by SeaVGABIOS VBE 2.0 `4F0Ah` + 28-mode cap |
| **The Horde (1994)** | `PASS_GFX` | **PASS** | Worked cleanly on real MiSTer; sandbox unblocked by SB16 CT1741 8-bit DMA fallback |

---

## 2. Game-Level Root Causes & Backported Fixes (`ExoDOSConverter`)

All fixes below are backported into `ExoDOSConverter/dosforgevhd.py` so future MiSTer packs include them automatically (preserving `.ORG` backups alongside any patched binary).

### 2.1 FIFA International Soccer (1994) — `CS:EIP = 000Fh:000AC0E7h` Memory Protection Fault
- **Symptom:** Crashes immediately on real MiSTer `ao486`/`z486` (and QEMU `-cpu 486`, AMD K6, Cyrix) with:
  `Abnormal program termination: Memory protection fault. CS:EIP = 000Fh:000AC0E7h`
- **Root Cause:** `FIFA.EXE` (Phar Lap TNT bound executable) derives its loader decryption key by writing `ECX` directly into the immediate operand of the immediately following `ADD EAX, 0A5A5A5A5h` instruction:
  - Authentic Intel 486s had already prefetched `0A5A5A5A5h` and did not observe the store.
  - Pentiums, MiSTer `ao486`/`z486`, and QEMU observe self-modifying writes coherently and execute `ADD EAX, ECX`.
  - `FIFA.EXE`'s `cpu_check` routine only compensates (`EAX = EAX - ECX + 0A5A5A5A5h`) when `CPUID` is present **and** reports `family != 4`. Because `ao486`/`z486` (and QEMU `-cpu 486`) identify as 486 while handling SMC coherently, `FIFA.EXE` skips the compensation, decrypts garbage at `000AC0D5..000AC0E8`, and faults at `000Fh:000AC0E7h`.
- **Universal Fix (7 bytes, same algebra as `TeleTubby666/FIFA-Fixer`):**
  - **Site A** (`0x0A08AF` in 856,244-byte CD build; always `Site B + 0x99`): `89 0D 8A BF 0A 00` → `90 90 90 90 90 90` (removes the self-modifying store so every CPU adds `0A5A5A5A5h`).
  - **Site B** (`0x0A0816`, inside `0F A2 80 E4 0F 80 FC 04 74 10`): `74 10` → `EB 10` (unconditionally skips the CPUID family compensation).
  - Works identically on 486, `ao486`, `z486`, Pentium, and AMD K6. Original backed up as `FIFA.ORG`.
- **Verified:** Confirmed live gameplay on real MiSTer hardware and under strict `-cpu 486,-vme,-pse` (`EMM386` and `EXTENDED`) in the AO486 sandbox.

### 2.2 The Incredible Machine (1993) — Dead PS/2 Mouse (Slave PIC IRQ 12 Masked)
- **Symptom:** Loads and cycles between the animated title screen and credits screen; moving/clicking a PS/2 mouse does nothing (even after switching between `CuteMouse 2.1`, `PhysTechSoft MOUSE.COM`, and `Microsoft MMOUSE.COM`). Keyboard `Space` enters Puzzle 1, `Arrows`/`Tab`/`Enter` work, while the mouse cursor remains frozen at `(10, 10)`.
- **Root Cause:** Caught via QEMU `info pic`:
  - At DOS prompt: `pic1: irr=00 imr=8e` (bit 4 = `0`, IRQ 12 PS/2 mouse **enabled**).
  - Inside TIM 1: `pic1: irr=90 imr=b0` (bit 4 = `1`, IRQ 12 PS/2 mouse **masked**, pending `IRR` bit 4 blocked!).
  - Disassembling unpacked `SX.OVL` (`4FD0:087C..08B5`, file offset `0x0AB68`) revealed a 1992 Dynamix bug in Sound Blaster IRQ probe cleanup:
    - `4FD0:087C`: Sets `CS:[0074h] = 0x00A1` (slave PIC IMR port) and restores IRQ 10 (`0x8E`).
    - `4FD0:0891` & `4FD0:089F`: Restores IRQ 7 and IRQ 5 using saved **master PIC (`0x21`)** masks (`0xB0`), **while `CS:[0074h]` is still `0x00A1`** — overwriting the slave PIC IMR with `0xB0` and masking IRQ 12 (PS/2 mouse)!
    - `4FD0:08AD`: Sets `CS:[0074h] = 0x0021` **two calls too late** (only before IRQ 3 & IRQ 2).
- **Surgical Fix (35 bytes reordered at file offset `0x0AB7D` in `SX.OVL`, zero size change):**
  - Move `2E C7 06 74 00 21 00` (`MOV WORD PTR CS:[0074h], 0021h`) ahead of the IRQ 7 & IRQ 5 restores, and adjust the two near `CALL` displacements by `-7` (`E8 57 FB` → `E8 50 FB`, `E8 49 FB` → `E8 42 FB`).
  - Original backed up as `SX.ORG`.
- **Verified:** In QEMU under default `EMM386` + `CuteMouse 2.1` + Sound Blaster, `pic1` remains `imr=8e` (IRQ 12 enabled), `pic0` is `imr=38` (IRQ 7 enabled), a single mouse click enters Puzzle 1 from the title screen, and the cursor moves smoothly across the UI.

### 2.3 Star Wars: TIE Fighter (Collector's CD-ROM) (1995) — `C:\TIE.CD` Root Pointer
- **Symptom:** Launching `TIE.EXE` redirected to `INSTALL.EXE` because `C:\TIE.CD` was missing from the VHD root (stranded inside `C:\GAMES\STARWA~2\TIE.CD` pointing to `C:\TIECD`).
- **Fix:** Added `_stageRootPointerFiles()` in `ExoDOSConverter/dosforgevhd.py` to detect `TIE.CD` inside staged games and write the exact 8.3 FAT short path (`C:\GAMES\<SHORT>\TIECD`) to `C:\TIE.CD`. Verified on both sandbox and real MiSTer.

---

## 3. QEMU 11.1.4 MiSTer AO486 Hardware Fidelity Fixes (`flynnsbit/ao486-sandbox`)

| File | Fix | Games Unblocked |
|---|---|---|
| `hw/display/vga.c` | Match ET4000/MiSTer `ao486`: only enter `GMODE_BLANK` on `ar_index & 0x20 == 0` when `!graphics_mode` | *The Incredible Machine 1 & 2* |
| `roms/vgabios-ao486.bin` | Implement 32-bit VBE 2.0 `INT 10h AX=4F0Ah` PM table + cap classic DOS VBE list to 28 modes (`0x100..0x11B`) | *Warcraft II* + DOS/4GW VBE 2.0 games |
| `hw/audio/sb16.c` | CT1741 16-bit PCM fallback to 8-bit DMA when mixer `0x81` clears HDMA bits + `fmt_bits==16` IRQ status + `50µs` single-cycle probe timer + DSP `0xE2` DMA ID | *The Horde*, *Descent*, *King's Quest V*, *QFG1 SCI*, *7th Guest*, *Panzer General*, *Dark Sun 1/2*, *Jagged Alliance* |
| `hw/ide/atapi.c` + `block/cue.c` | Zero-copy BIN/CUE/CCD/IMG + one-shot `UNIT_ATTENTION` (`XCDROM.SYS`) + multi-track TOC + 75 fps advancing Red Book CD-DA | *Lemmings*, *TIM 2*, *The Horde*, *Warcraft II*, all CD-DA games |
| `hw/ide/mister_imgset.c` | Native ATA vendor command `0xFA` matching `ao486_MiSTer/sw/imgset` (zero VHD/script changes) | All 55+ CD/floppy games |

---

## 4. MyMenu Fullscreen ANSI Quick-Menu Improvements (`flynnsbit/MyMenu`)

- **Zero-flicker offscreen rendering:** Added `bufOnly` to `FASTANSI.PAS` so fullscreen ANSI renders strictly to VGA Page 2 (`$B800:$1F40`).
- **Dirty-region blitting & incremental menu refresh:** `BlitAnsiAroundOverlay` blits only the strips outside the floating quick menu (`cols 1..38, rows 4..20`) and re-tints the drop shadow; `DrawFullscreenOverlay` leaves borders/shadow intact and updates only the header + the 2 changed list rows (or 15 inner rows when scrolling).
- **Artifact-free auto-hide:** `HideFullscreenOverlay` restores only the menu + shadow rectangle (`cols 1..40, rows 4..21`) from Page 2 → Page 0 without repainting surrounding art.
- **Bug fix:** Initialized `bVGAPreviewActive := FALSE` in `DrawMainWindow` (fullscreen branch) and `ResetVariables` (eliminating first-keypress `SetTextMode` screen wipe).
- **Layout & Navigation UX:**
  - `FS_OV_X = 1` (shifted 1 column left for cleaner clearance of col 41+ split-pane borders and artwork).
  - Default `OVERLAYDELAY = 2.0` seconds (`36` ticks).
  - Left/Right & PgUp/PgDn step by exactly `FS_OV_ROWS` (`15` visible rows).
  - `Tab` / `F7` / Joystick **Y (Button 4)** swaps between `README.ANS` and `README2.ANS`; `Space` / Joystick **X (Button 3)** toggles the quick menu overlay.

---

## 5. CPU / Speed Quirk Watchlist for Future Packs (AO486 / z486)

As packs expand beyond the initial Top 100, watch for these CPU-class patterns on fast `ao486` / `z486` (with FPU / Pentium-class speed):
1. **Phar Lap TNT SMC/CPUID stubs** (e.g. *FIFA International Soccer (1994)*) — auto-patched by `ExoDOSConverter` (`FIFA.ORG` backup).
2. **Dynamix `SX.OVL` SB IRQ probe bug** (e.g. *The Incredible Machine (1993)* and potentially other 1992–1993 Dynamix titles using the same `SX.OVL`) — auto-patched by `ExoDOSConverter` (`SX.ORG` backup).
3. **Borland Turbo Pascal `CRT` `Runtime Error 200` / `Divide overflow`** (e.g. *Tyrian*, *Desert Strike* on very fast CPUs) — clean at standard `ao486` speed; monitor on faster `z486` clock settings.
