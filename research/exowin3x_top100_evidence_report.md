# eXoWin3x Top 100 — MiSTer z486 S3-Accelerated Pack Verification Report

> [!TIP]
> **100 / 100 games visually verified running live in Windows 3.1** across 9 iterative build/test rounds in our custom MiSTer `ao486-sandbox` QEMU harness (native ATA `0xFA` `IMGSET.EXE` CD mounting) + `S3VSND.DRV` / `fastmmio=on` spot-check in DOSBox Staging.

## Pack Summary
- **VHD Image:** `eXoWin3x_Top100.vhd` (4032.0 MB FAT32, MS-DOS 7.1 + 3-byte `W3XSTART` `IO.SYS` patch)
- **External CD Media:** `cd/` (33.87 GB across 70 CD-ROM titles; 30 HDD titles; **37.81 GB total**)
- **Interactive Visual Gallery:** [gallery.html](exowin3x_top100/gallery.html) (all 100 screenshots, filterable + click-to-zoom)
- **Contact Sheets (20 games each):** [sheet_1.png](exowin3x_top100/sheets/sheet_1.png) · [sheet_2.png](exowin3x_top100/sheets/sheet_2.png) · [sheet_3.png](exowin3x_top100/sheets/sheet_3.png) · [sheet_4.png](exowin3x_top100/sheets/sheet_4.png) · [sheet_5.png](exowin3x_top100/sheets/sheet_5.png)
- **Curation Source:** `/Volumes/_eXo/eXoWin3x/Data/Platforms/Windows 3x.xml` (83 eXo Favorites) + `Metadata/Metadata.xml` CommunityRating/Votes (1 substitution: `#066 The Day The World Broke` swapped for top-ranked `★5.0` backup **Harpoon Classic (1995)** after its 1998 hybrid-CD mTropolis player hung).
- **Default Video Driver (Untouched on VHD):** `S3VSND.DRV` + `VDDS3VSN.386` + `fastmmio=on` (paired with `/media/fat/_Computer/z486nv_win3x_s3accel_20261217.rbf`), plus `C:\SETVIDEO.BAT S3|VBE` helper for generic VESA/QEMU cores.
- **Audio:** Sound Blaster 16 (`A220 I7 D1 H5 P330 T6`) + OPL3 FM (`SB16SND.DRV` + `SB16FM.DRV`), with external Roland `rdmpu401.drv` stripped so no hardware popup blocks launch.
- **Launcher:** MyMenu with 80×25 CP437 ANSI box/title art (`README.ANS`) + metadata cards (`README2.ANS`), fullscreen mode + 2.0s quick-menu overlay.

## Systemic Win3.1 / MS-DOS 7.1 Fixes Engineered & Backported
1. **MS-DOS 7.1 `COPY /Y ... C:\WINDOWS` Trailing-Backslash Bug:** Removing the trailing backslash (`C:\WINDOWS\` → `C:\WINDOWS`) fixed silent copy failures that prevented per-game `WIN.INI`, `JMAN.INI`, `MARBLE.INI`, `MORDOR.INI`, and `WAVEMIX.INI` from reaching `C:\WINDOWS`.
2. **`RUNEXIT.EXE` Working-Directory Preservation:** Installing `RUNEXIT.EXE` in `C:\WINDOWS\RUNEXIT.EXE` and invoking `WIN.COM /3 RUNEXIT <exe>` (no `C:\` prefix) keeps the DOS current directory intact, resolving CWD-relative asset lookups across 15+ games (*Outpost*, *Out of This World*, *Dare to Dream 1–3*, *SimEarth*, *SimLife*, *YDKJ 1–3*, *EarthSiege 2*, *Marble Drop*).
3. **Pre-Calibrated `[WinG]` Profiles (S3 + VBE):** Populated `WIN.INI [WinG]` for `S3VSND.DRV` (8/16/32bpp) and `VBESVGA.DRV` (8/16/24bpp, including `(6,12)` 24-bit keys) across `640x480`, `800x600`, and `1024x768`, eliminating the 2-minute WinG red-swirl benchmark on all 26+ WinG titles.
4. **True 16-bit FreeDOS `CHOICE.EXE`:** Replaced `JChoice` (which only accepts `/c:#` menu-count syntax) with standard 16-bit FreeDOS `CHOICE.EXE`, fixing all 12 multi-option menu games.
5. **Mac/PC Hybrid ISO9660 CD Support (`MSCDEX.EXE`):** Auto-switches `SHSUCDX.COM /u` → `C:\DOS\MSCDEX.EXE /D:IDE-CD /L:D` for Mac/PC hybrid CDs with ISO9660 Associated Files (`FLAGS & 4`: *YDKJ Vol. 2*, *YDKJ Vol. 3*, *AweSome Animated Monster Maker*).
6. **Win32s 1.30c + OLE 2.03 Alignment:** Upgraded 7 unified `C:\WINDOWS\SYSTEM` OLE2 DLLs (`COMPOBJ`, `OLE2`, `OLE2DISP`, `OLE2NLS`, `OLE2PROX`, `STORAGE`, `TYPELIB`) to OLE 2.03 (`2.3.130.168`) to match Win32s `1.30.172.0` (*Creatures*), and enabled `Paging=On` + `PagingDrive=C:` in `SYSTEM.INI`.
7. **Preserved Color Depth & Resolution in `SYS_VBE.INI`:** Reads `color-format=16|24|32` and `screen-size=640|800|1024` from each game's original S3 `[DISPLAY]` section (*The Dark Eye* 16bpp, *SimCity 2000* / *SimTower* / *Full Tilt!* 1024×768).
8. **Game-Specific Fixes:** Baked `WarHammerFB` keys into `WINDOWS\REG.DAT` via `REGEDIT.EXE`; extracted `SCIDLL.DLL` + `SIERRA.ERR` and launched `D:\SIERRAW.EXE -o ...RESOURCE.WIN` for *KQ7* & *SQ6* (renamed `KQ7.cue` to strip apostrophe); preserved empty `LR_GAMES`/`MOVIES` directories; deduplicated `GADGET`'s conflicting QuickTime 1.1 DLLs; stopped extracting non-CD game `.BIN`/`.IMG` data files (*Pirates! Gold*, *Civ*, *Battle Beast*, *Timon & Pumbaa*); normalized non-ASCII display names (*Fury3*, *Deja Vu II*); and bypassed Sierra `AUTORUN.EXE` wrappers.

## Verified 100 / 100 Game Matrix

| # | Folder | Title | Year | Media | Res | Round | Screenshot |
|---:|---|---|---:|---|---|---:|---|
| 001 | `JOURPT` | The Journeyman Project: Turbo! | 1994 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/001_JOURPT.png) |
| 002 | `DSEED2` | Dark Seed II | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/002_DSEED2.png) |
| 003 | `CASWIND` | Castle of the Winds: A Question of Vengeance | 1989 | HDD | 800x600 | R3 | [PNG](exowin3x_top100/screenshots/003_CASWIND.png) |
| 004 | `MSARC` | Microsoft Arcade | 1993 | HDD | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/004_MSARC.png) |
| 005 | `101DALMA` | 101 Dalmatians: Escape From DeVil Manor | 1997 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/005_101DALMA.png) |
| 006 | `3DUP` | 3-D Ultra Pinball | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/006_3DUP.png) |
| 007 | `ARCADEAM` | Arcade America | 1996 | CD-ROM | 800x600 | R2 | [PNG](exowin3x_top100/screenshots/007_ARCADEAM.png) |
| 008 | `3DUPMG` | 3-D Ultra Minigolf | 1997 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/008_3DUPMG.png) |
| 009 | `OUTPOST` | Outpost | 1994 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/009_OUTPOST.png) |
| 010 | `3DUPCN` | 3-D Ultra Pinball: Creep Night | 1996 | CD-ROM | 800x600 | R3 | [PNG](exowin3x_top100/screenshots/010_3DUPCN.png) |
| 011 | `AWEMM` | AweSome Animated Monster Maker: Ultra Edition | 1997 | CD-ROM | 640x480 | R4 | [PNG](exowin3x_top100/screenshots/011_AWEMM.png) |
| 012 | `COSMOLOG` | Cosmology of Kyoto | 1995 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/012_COSMOLOG.png) |
| 013 | `TIM23X` | The Incredible Machine 3.0 | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/013_TIM23X.png) |
| 014 | `WARHAMME` | Warhammer: Shadow of the Horned Rat | 1996 | CD-ROM | 640x480 | R6 | [PNG](exowin3x_top100/screenshots/014_WARHAMME.png) |
| 015 | `EXILEES` | Exile: Escape from the Pit | 1995 | HDD | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/015_EXILEES.png) |
| 016 | `DAGGER3X` | The Dagger of Amon Ra | 1992 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/016_DAGGER3X.png) |
| 017 | `CHCH3X` | Chip's Challenge | 1991 | HDD | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/017_CHCH3X.png) |
| 018 | `SIMCI3X` | SimCity | 1992 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/018_SIMCI3X.png) |
| 019 | `FURY3` | Fury³ | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/019_FURY3.png) |
| 020 | `BATTLEBE` | Battle Beast | 1995 | CD-ROM | 800x600 | R2 | [PNG](exowin3x_top100/screenshots/020_BATTLEBE.png) |
| 021 | `9THELAS` | 9: The Last Resort | 1996 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/021_9THELAS.png) |
| 022 | `BCHSCD3X` | Battle Chess: Enhanced CD-ROM | 1991 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/022_BCHSCD3X.png) |
| 023 | `BERMUDAS` | Bermuda Syndrome | 1996 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/023_BERMUDAS.png) |
| 024 | `BURNCYC` | Burn:Cycle | 1995 | CD-ROM | 640x400 | R4 | [PNG](exowin3x_top100/screenshots/024_BURNCYC.png) |
| 025 | `CREATURS` | Creatures | 1997 | CD-ROM | 640x480 | R6 | [PNG](exowin3x_top100/screenshots/025_CREATURS.png) |
| 026 | `D2D1` | Dare to Dream Part One: In a Darkened Room | 1993 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/026_D2D1.png) |
| 027 | `D2D3` | Dare to Dream Part Three: Christian's Lair | 1994 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/027_D2D3.png) |
| 028 | `D2D2` | Dare to Dream Part Two: In Search of the Beast | 1994 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/028_D2D2.png) |
| 029 | `DEADLOCK` | Deadlock: Planetary Conquest | 1996 | CD-ROM | 640x480 | R4 | [PNG](exowin3x_top100/screenshots/029_DEADLOCK.png) |
| 030 | `TIMPUMB` | Disney's Timon & Pumbaa's Jungle Games | 1995 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/030_TIMPUMB.png) |
| 031 | `DUSTATA` | Dust: A Tale of the Wired West | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/031_DUSTATA.png) |
| 032 | `DEJAVUII` | Déjà Vu I & II: The Casebooks of Ace Harding | 1992 | HDD | 800x600 | R3 | [PNG](exowin3x_top100/screenshots/032_DEJAVUII.png) |
| 033 | `EARTHSIE` | EarthSiege 2 | 1996 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/033_EARTHSIE.png) |
| 034 | `FTILT2` | Full Tilt! 2 Pinball | 1996 | CD-ROM | 1024x768 | R2 | [PNG](exowin3x_top100/screenshots/034_FTILT2.png) |
| 035 | `FTILTP` | Full Tilt! Pinball | 1995 | CD-ROM | 1024x768 | R2 | [PNG](exowin3x_top100/screenshots/035_FTILTP.png) |
| 036 | `GK13X` | Gabriel Knight: Sins of the Fathers | 1993 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/036_GK13X.png) |
| 037 | `GADGETI` | Gadget: Invention, Travel & Adventure | 1993 | CD-ROM | 640x480 | R5 | [PNG](exowin3x_top100/screenshots/037_GADGETI.png) |
| 038 | `JEZZBALL` | JezzBall | 1992 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/038_JEZZBALL.png) |
| 039 | `KQ5WIN` | King's Quest V: Absence Makes the Heart Go Yonder! | 1992 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/039_KQ5WIN.png) |
| 040 | `KQ6CD3X` | King's Quest VI: Heir Today, Gone Tomorrow | 1993 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/040_KQ6CD3X.png) |
| 041 | `KQ73X` | King's Quest VII: The Princeless Bride | 1994 | CD-ROM | 640x480 | R8 | [PNG](exowin3x_top100/screenshots/041_KQ73X.png) |
| 042 | `LSL6WIN` | Leisure Suit Larry 6: Shape Up or Slip Out! | 1994 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/042_LSL6WIN.png) |
| 043 | `MARBLEDR` | Marble Drop | 1997 | CD-ROM | 800x600 | R3 | [PNG](exowin3x_top100/screenshots/043_MARBLEDR.png) |
| 044 | `MAUIMALL` | Maui Mallard in Cold Shadow | 1996 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/044_MAUIMALL.png) |
| 045 | `MSGOLF2` | Microsoft Golf 2.0 | 1995 | CD-ROM | 800x600 | R2 | [PNG](exowin3x_top100/screenshots/045_MSGOLF2.png) |
| 046 | `MPWASTE` | Monty Python's Complete Waste of Time | 1994 | CD-ROM | 800x600 | R2 | [PNG](exowin3x_top100/screenshots/046_MPWASTE.png) |
| 047 | `MORDORT` | Mordor: The Depths of Dejenol | 1995 | HDD | 800x600 | R3 | [PNG](exowin3x_top100/screenshots/047_MORDORT.png) |
| 048 | `MYST` | Myst | 1993 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/048_MYST.png) |
| 049 | `NITE3D3X` | Nitemare 3D | 1994 | HDD | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/049_NITE3D3X.png) |
| 050 | `OOTW3X` | Out of This World | 1995 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/050_OOTW3X.png) |
| 051 | `PGOLD3X` | Pirates! Gold | 1994 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/051_PGOLD3X.png) |
| 052 | `QFG43X` | Quest For Glory IV: Shadows of Darkness | 1993 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/052_QFG43X.png) |
| 053 | `SHADOWGA` | Shadowgate | 1993 | HDD | 800x600 | R2 | [PNG](exowin3x_top100/screenshots/053_SHADOWGA.png) |
| 054 | `SHIVERS` | Shivers | 1995 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/054_SHIVERS.png) |
| 055 | `CIV3X` | Sid Meier's Civilization | 1993 | HDD | 800x600 | R3 | [PNG](exowin3x_top100/screenshots/055_CIV3X.png) |
| 056 | `CIV2` | Sid Meier's Civilization II | 1996 | CD-ROM | 800x600 | R3 | [PNG](exowin3x_top100/screenshots/056_CIV2.png) |
| 057 | `SIMC23X` | SimCity 2000: CD Collection | 1996 | CD-ROM | 1024x768 | R3 | [PNG](exowin3x_top100/screenshots/057_SIMC23X.png) |
| 058 | `SIMEA3X` | SimEarth: The Living Planet | 1990 | CD-ROM | 1024x768 | R2 | [PNG](exowin3x_top100/screenshots/058_SIMEA3X.png) |
| 059 | `SIMLI3X` | SimLife | 1992 | CD-ROM | 1024x768 | R2 | [PNG](exowin3x_top100/screenshots/059_SIMLI3X.png) |
| 060 | `SLEEPCUB` | Sleeping Cubs Test of Courage | 1996 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/060_SLEEPCUB.png) |
| 061 | `SQ63X` | Space Quest 6: Roger Wilco in the Spinal Frontier | 1995 | CD-ROM | 640x480 | R8 | [PNG](exowin3x_top100/screenshots/061_SQ63X.png) |
| 062 | `SQ4CD3X` | Space Quest IV: Roger Wilco and the Time Rippers | 1992 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/062_SQ4CD3X.png) |
| 063 | `SPCHO3X` | Spaceward Ho! | 1992 | HDD | 800x600 | R2 | [PNG](exowin3x_top100/screenshots/063_SPCHO3X.png) |
| 064 | `THEBIZAR` | The Bizarre Adventures of Woodruff and the Schnibble | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/064_THEBIZAR.png) |
| 065 | `THEDARKE` | The Dark Eye | 1995 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/065_THEDARKE.png) |
| 066 | `HARPC95` | Harpoon Classic | 1995 | HDD | 640x480 | R9 | [PNG](exowin3x_top100/screenshots/066_HARPC95.png) |
| 067 | `TEMIM3X` | The Even More! Incredible Machine | 1993 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/067_TEMIM3X.png) |
| 068 | `TITM3X` | The Incredible Toon Machine | 1994 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/068_TITM3X.png) |
| 069 | `THERISER` | The Rise & Rule of Ancient Empires | 1996 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/069_THERISER.png) |
| 070 | `TORIN3X` | Torin's Passage | 1995 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/070_TORIN3X.png) |
| 071 | `UNINVI3X` | Uninvited | 1993 | HDD | 800x600 | R2 | [PNG](exowin3x_top100/screenshots/071_UNINVI3X.png) |
| 072 | `YDKJ` | You Don't Know Jack | 1995 | CD-ROM | 640x480 | R4 | [PNG](exowin3x_top100/screenshots/072_YDKJ.png) |
| 073 | `YDKJ2` | You Don't Know Jack: Volume 2 | 1996 | CD-ROM | 640x480 | R4 | [PNG](exowin3x_top100/screenshots/073_YDKJ2.png) |
| 074 | `YDKJ3` | You Don't Know Jack: Volume 3 | 1997 | CD-ROM | 640x480 | R4 | [PNG](exowin3x_top100/screenshots/074_YDKJ3.png) |
| 075 | `MSBHUMAN` | Scholastic's The Magic School Bus Explores the Human Body | 1994 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/075_MSBHUMAN.png) |
| 076 | `WHEREINT` | Where in the World is Carmen Sandiego? | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/076_WHEREINT.png) |
| 077 | `PSNNH` | Pajama Sam: No Need to Hide When It's Dark Outside | 1996 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/077_PSNNH.png) |
| 078 | `SFDRY` | Spy Fox in 'Dry Cereal' | 1997 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/078_SFDRY.png) |
| 079 | `THELOSTM` | The Lost Mind of Dr. Brain | 1995 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/079_THELOSTM.png) |
| 080 | `THEMANHO` | The Manhole: CD-ROM Masterpiece Edition | 1994 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/080_THEMANHO.png) |
| 081 | `OTRAIL3X` | The Oregon Trail | 1996 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/081_OTRAIL3X.png) |
| 082 | `THETIMEW` | The Time Warp Of Dr. Brain | 1996 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/082_THETIMEW.png) |
| 083 | `CSUSA` | Where in the USA is Carmen Sandiego? | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/083_CSUSA.png) |
| 084 | `CSTIME` | Where in Time is Carmen Sandiego? | 1997 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/084_CSTIME.png) |
| 085 | `SIMTOWER` | SimTower: The Vertical Empire | 1994 | CD-ROM | 1024x768 | R7 | [PNG](exowin3x_top100/screenshots/085_SIMTOWER.png) |
| 086 | `BACKBASE` | Backyard Baseball | 1997 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/086_BACKBASE.png) |
| 087 | `SKIFREE` | SkiFree | 1991 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/087_SKIFREE.png) |
| 088 | `ARCADEMA` | Arcade Mania | 1995 | HDD | 640x480 | R4 | [PNG](exowin3x_top100/screenshots/088_ARCADEMA.png) |
| 089 | `2600P2` | Activision's Atari 2600 Action Pack 2 | 1995 | HDD | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/089_2600P2.png) |
| 090 | `DISJB3X` | Disney's The Jungle Book | 1995 | HDD | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/090_DISJB3X.png) |
| 091 | `DRDITTO` | Dr. Ditto | 1995 | CD-ROM | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/091_DRDITTO.png) |
| 092 | `SGWORDP` | Smart Games Word Puzzles #1 | 1996 | HDD | 640x480 | R4 | [PNG](exowin3x_top100/screenshots/092_SGWORDP.png) |
| 093 | `ALIENTIC` | AlienTic | 1992 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/093_ALIENTIC.png) |
| 094 | `BATTHAM` | Battle Hamster | 1995 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/094_BATTHAM.png) |
| 095 | `DRDRAGOS` | Dr. Drago's Madcap Chase | 1995 | CD-ROM | 800x600 | R3 | [PNG](exowin3x_top100/screenshots/095_DRDRAGOS.png) |
| 096 | `ABRCM` | The Adventures of Batman & Robin Cartoon Maker | 1995 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/096_ABRCM.png) |
| 097 | `BACKYARD` | Backyard Soccer | 1998 | CD-ROM | 800x600 | R2 | [PNG](exowin3x_top100/screenshots/097_BACKYARD.png) |
| 098 | `LRLR3X` | Lode Runner: the Legend Returns | 1994 | CD-ROM | 640x480 | R3 | [PNG](exowin3x_top100/screenshots/098_LRLR3X.png) |
| 099 | `BANDA` | Bow & Arrow | 1992 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/099_BANDA.png) |
| 100 | `EMPIPE` | EmPipe | 1993 | HDD | 640x480 | R2 | [PNG](exowin3x_top100/screenshots/100_EMPIPE.png) |
