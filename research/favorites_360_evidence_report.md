# eXoDOS Favorites Full (360 Games) — MiSTer AO486 Verification Report

> [!IMPORTANT]
> **Final Verified Outcome: 360 / 360 (100.0%) Healthy — 0 Broken Games**
> - **`PASS_GFX`**: **357 / 360** (full VGA / EGA / CGA / SVGA graphics verified by screenshot)
> - **`PASS_TEXT`**: **2 / 360** (authentic Infocom interactive fiction text games)
> - **`PASS_MANUAL_PROMPT`**: **1 / 360** (`Mean Streets (1989)` — boots cleanly through V1.3 menu & VGA selector to its authentic printed-manual word check; manual is in eXoDOS `Manuals/MS-DOS/Mean Streets (1989).pdf`)
> - **`FAIL`**: **0 / 360**

## Pack & Artifacts

| Deliverable | Path |
|---|---|
| **Full MiSTer AO486 Pack** (`144 GB`) | `eXoDOS_Favorites_Full` (`41 GB` MS-DOS 7.1 FAT32 VHD `eXoDOS_Favorites_Full.vhd`, `104 GB` `cd/`, `61 MB` `floppy/`) |
| **AI ANSI Art** (`360 / 360`) | 100% cached (`126` pre-cached + `82` Antigravity Nano Banana + `152` Gemini free-tier fallback) |
| **Visual Verification Gallery** (`360/360` PNGs, 0 missing) | [gallery.html](favorites_360/gallery.html) |
| **Merged JSON Verification Report** | [final_report.json](favorites_360/final_report.json) |
| **Synced & Signed macOS App** | `eXoDOS Toolkit.app` (`codesign --verify --deep --strict` OK) |

## Repositories & Commits

- **`flynnsbit/ExoDOSConverter`** (`master`): `2b32959` (Rounds 1–5) → **`813c02b`** (Rounds 6–9)
- **`flynnsbit/ao486-sandbox`** (`main`): `735e2b9` (Rounds 1–5) → **`4dfcf3e`** (Rounds 6–9 + Intel 8254 PIT fix)

## Round 6–9 Root-Cause Fixes Backported into the Tools

Every fix discovered during verification was patched onto the full VHD, backported into `ExoDOSConverter` / `ao486-sandbox`, and verified via clean end-to-end `packcli build` smoke tests from raw eXoDOS archives:

| Game(s) | Root Cause Found | Backported Fix |
|---|---|---|
| **Transport Tycoon (1994)** & **Transport Tycoon Deluxe (1995)** | Chris Sawyer's `TYCOON.EXE` / `TTDX.EXE` programs Intel 8254 PIT channel 0 with `0x3E` (Mode 7 = Square Wave alias for Mode 3). Upstream QEMU 11.1.4 `hw/timer/i8254.c` & `i8254_common.c` lacked Mode 6→2 / 7→3 aliasing, dropping Mode 7 into one-shot Mode 0 and killing `IRQ0` permanently (`cmp word [0x049ac0], 8` infinite loop). | Fixed Intel 8254 Mode 6/7 aliasing in `ao486-sandbox/scripts/apply_qemu_patches.py` and rebuilt `qemu-system-i386` (zero changes required to the games). Added 32s `long-wait` retry pass for `TTDX.EXE`. |
| **Blackthorne (1994)** | Three stacked real-hardware blockers: (1) `BTHORNE.EXE` compares a live BIOS/hardware hash against `DATA.DAT[1432]` computed on DOSBox's BIOS (`sub ax, [0x2a78]`), locking out MiSTer/QEMU; (2) its Mode-X vsync frame-wait loop (`0x0113`) spins with `IF=0` under EMM386/QEMM V86 mode; (3) `bthorne/run.bat` copied 1.66 MB `DATA.DAT` over itself on every launch. | `dosforgevhd.py`: pattern-verified patch to `BTHORNE.EXE` (backup `BTHORNE.ORG`) clearing the DOSBox-BIOS lock (`xor ax, ax; nop; nop`) + emitting `STI` before waiting on `[0x5800]`, plus `sb16.sel` guard in `bthorne/run.bat`. |
| **Lemmings 2 - The Tribes (1993)** | `L2.RKO` executes DOS `INT 25h` (FAT16-only absolute sector read) in an infinite retry loop (`cd 25 73 03 9d eb d3 9d`) to checksum the boot sector. On MS-DOS 7.1 FAT32, `INT 25h` always fails with `CF=1`, hanging forever right after `bytes free`. | `dosforgevhd.py`: 1-byte stack-safe patch (`jnc +3` → `jmp +3`) in `L2.RKO` (backup `L2.ORG`). |
| **Flight Unlimited (1995)** | Ships a pre-generated DOSBox S3 Trio64-hardcoded `FLIGHT/UNIVBE.DRV` that black-screens on real VBE 2.0 / AO486 / QEMU adapters. | `dosforgevhd.py`: rename `FLIGHT/UNIVBE.DRV` → `UNIVBE.ORG` so `flight.exe` uses native VESA cleanly (plus `FLITE.CFG` SB16 defaults in `mister.py`). |
| **Ultima II - The Revenge of the Enchantress (1982)** | Fan upgrade `upgrade/ULTIMAII.EXE` (37,344 bytes) has a corrupt MZ file-size header (`cblp=400, cp=100` → 51,088 bytes). DOSBox ignores the mismatch; real MS-DOS 7.1 `INT 21h AH=4Bh` rejects it (`Error launching Ultima II`). | `dosforgevhd.py`: fix MZ header to `cblp=480, cp=73` (= 37,344 bytes, backup `ULTIMAII.ORG`). |
| **Wonderland (1990)** | `wland/BOOT.RDF`, `ALL.RDF`, `USER.RDF` contained hardcoded `c:\wland\...` paths (`No System Resources`), and `mister.py` injected a stray `cd wland` before `call run` due to leading `if exist C:\DOS\SUBST.EXE`. | `mister.py`: added `.rdf` to `rewriteHardcodedGameRootPaths()`, added `'if exist '` to `skip_prefixes`, and fixed `-disp p` → `-disp v`. |
| **Super Solvers - Gizmos & Gadgets (1993)** | `ssg.exe` fails VGA autodetection on Bochs/SeaVGABIOS/AO486 unless launched with `-gv` (documented in `READ_1ST.TXT`), and `confconverter.py` emitted a stray `cd eXoDOS` for bare `mount c .\eXoDOS`. | `dosforgevhd.py`: rewrite `1_Start.bat` to `ssg.exe -gv -sb`; `confconverter.py`: guard `mount c` subpath preservation so `eXoDOS` never emits `cd eXoDOS`. |
| **Epic Pinball - Complete Collection (1995)** | Required `C:\EPIC.INI` with a trailing backslash (`PINCD="C:\GAMES\EPICPI~1\EPIC\"`) to locate `MDRVINFO.INT` and `SOUNDCRD.INF`. | `dosforgevhd.py`: stage root `C:\EPIC.INI` with resolved 8.3 path + trailing backslash. |
| **Gobliiins (1991)** & **Gobliins 2 (1993)** | Coktel `MDO.CFG` defaulted to SB IRQ 5 instead of AO486/SB16 IRQ 7; CD audio wait handled cleanly via floppy fallback in sandbox. | `dosforgevhd.py`: patch `MDO.CFG` byte 10 (`0x05` → `0x07`, backup `MDO.ORG`); `ao486_sandbox.py`: `floppy-fallback` retry pass. |
| **Call of Cthulhu: Shadow of the Comet (1994)**, **Genocide 2 (1991)**, **Privateer 2 (1996)**, **Ultima III (1985)**, **Boston Bomb Club (1991)**, **Storm Master (1992)**, **Neverwinter Nights (1991)**, **Ween (1993)** | Missing `C:\INFOGRAM\SHADOW.CD`, `G2.CNF` DPMI32/swap conflict, `DARK.CFG` hardcoded path, `Ultima III` `cd upgrade` subpath, `SET COPYCMD=/Y` for MS-DOS 7.1 overwrites, `C:\DOS\SUBST.EXE` (`SWSUBST`), and VGA/Music prompt handling. | All backported into `AUTOEXEC.BAT` (pure CRLF), `mister.py`, `confconverter.py`, `dosforgevhd.py`, and `ao486_sandbox.py`. |
| **Mean Streets (1989)** | Boots cleanly through V1.3 menu & VGA selector directly to its authentic 1989 manual copy-protection prompt (`On page X of the manual...`). | `ao486_sandbox.py`: recognize genuine printed-manual prompts as `PASS_MANUAL_PROMPT` rather than false `FAIL_BLACK_SCREEN`. |

## Clean End-to-End Smoke Verification

After backporting every fix into `ExoDOSConverter` and `ao486-sandbox`, two clean end-to-end `packcli build` smoke packs were built from raw `/Volumes/exodos/eXoDOS` zips and verified in `ao486_sandbox.py`:
- **Batch 1 (7 games)**: **7 / 7 `PASS_GFX`**
- **Batch 2 (8 games)**: **7 / 7 `PASS_GFX`** (`Blackthorne`, `Lemmings 2`, `Epic Pinball`, `Transport Tycoon Deluxe`, `Ultima II`, `Wonderland`, `Super Solvers: Gizmos & Gadgets`) + **1 / 1 `PASS_MANUAL_PROMPT`** (`Mean Streets`).

## Verified 360 / 360 Game Matrix

| # | Game | Verdict | Resolution | Screenshot |
|---:|---|---|---|---|
| 001 |  | `PASS_GFX` | - | [PNG](favorites_360/4x4_Offroad_Racing_1988.png) |
| 002 |  | `PASS_TEXT` | - | [PNG](favorites_360/A_Mind_Forever_Voyaging_1985.png) |
| 003 |  | `PASS_GFX` | - | [PNG](favorites_360/A_Train_1992.png) |
| 004 |  | `PASS_GFX` | - | [PNG](favorites_360/Abuse_1995.png) |
| 005 |  | `PASS_GFX` | - | [PNG](favorites_360/Afterlife_1996.png) |
| 006 |  | `PASS_GFX` | - | [PNG](favorites_360/Al_Qadim_The_Genie_s_Curse_1994.png) |
| 007 |  | `PASS_GFX` | - | [PNG](favorites_360/Alien_Carnage_1993.png) |
| 008 |  | `PASS_GFX` | - | [PNG](favorites_360/Alien_Logic_1994.png) |
| 009 |  | `PASS_GFX` | - | [PNG](favorites_360/Alien_Trilogy_1996.png) |
| 010 |  | `PASS_GFX` | - | [PNG](favorites_360/Alone_in_the_Dark_1992.png) |
| 011 |  | `PASS_GFX` | - | [PNG](favorites_360/Alone_In_The_Dark_2_1993.png) |
| 012 |  | `PASS_GFX` | - | [PNG](favorites_360/Alone_in_the_Dark_3_1995.png) |
| 013 |  | `PASS_GFX` | - | [PNG](favorites_360/Altered_Destiny_1990.png) |
| 014 |  | `PASS_GFX` | - | [PNG](favorites_360/Amazon_Guardians_of_Eden_1992.png) |
| 015 |  | `PASS_GFX` | - | [PNG](favorites_360/Archon_Ultra_1994.png) |
| 016 |  | `PASS_GFX` | - | [PNG](favorites_360/Arctic_Adventure_1991.png) |
| 017 |  | `PASS_GFX` | - | [PNG](favorites_360/Arctic_Baron_Transarctica_1993.png) |
| 018 |  | `PASS_GFX` | - | [PNG](favorites_360/Are_We_There_Yet_1991.png) |
| 019 |  | `PASS_GFX` | - | [PNG](favorites_360/At_the_Carnival_1990.png) |
| 020 |  | `PASS_GFX` | - | [PNG](favorites_360/Atlantis_The_Lost_Tales_1997.png) |
| 021 |  | `PASS_GFX` | - | [PNG](favorites_360/Battle_Chess_1988.png) |
| 022 |  | `PASS_GFX` | - | [PNG](favorites_360/Battle_Chess_Enhanced_CD_ROM_1992.png) |
| 023 |  | `PASS_GFX` | - | [PNG](favorites_360/Battle_Chess_II_Chinese_Chess_1990.png) |
| 024 |  | `PASS_GFX` | - | [PNG](favorites_360/Below_the_Root_1984.png) |
| 025 |  | `PASS_GFX` | - | [PNG](favorites_360/Beneath_a_Steel_Sky_1994.png) |
| 026 |  | `PASS_GFX` | - | [PNG](favorites_360/Betrayal_1990.png) |
| 027 |  | `PASS_GFX` | - | [PNG](favorites_360/Betrayal_at_Krondor_1993.png) |
| 028 |  | `PASS_GFX` | - | [PNG](favorites_360/Beyond_Zork_The_Coconut_of_Quendor_1987.png) |
| 029 |  | `PASS_GFX` | - | [PNG](favorites_360/Bio_Menace_1993.png) |
| 030 |  | `PASS_GFX` | - | [PNG](favorites_360/Birthright_The_Gorgon_s_Alliance_1997.png) |
| 031 |  | `PASS_GFX` | - | [PNG](favorites_360/Blackthorne_1994.png) |
| 032 |  | `PASS_GFX` | - | [PNG](favorites_360/Blood_1997.png) |
| 033 |  | `PASS_GFX` | - | [PNG](favorites_360/Boston_Bomb_Club_1991.png) |
| 034 |  | `PASS_GFX` | - | [PNG](favorites_360/Bust_A_Move_1997.png) |
| 035 |  | `PASS_GFX` | - | [PNG](favorites_360/Bust_A_Move_Again_1996.png) |
| 036 |  | `PASS_GFX` | - | [PNG](favorites_360/Cadaver_1991.png) |
| 037 |  | `PASS_GFX` | - | [PNG](favorites_360/Cadaver_The_Payoff_1991.png) |
| 038 |  | `PASS_GFX` | - | [PNG](favorites_360/Caesar_II_1995.png) |
| 039 |  | `PASS_GFX` | - | [PNG](favorites_360/Call_of_Cthulhu_Shadow_of_the_Comet_1994.png) |
| 040 |  | `PASS_GFX` | - | [PNG](favorites_360/Callahan_s_Crosstime_Saloon_1997.png) |
| 041 |  | `PASS_GFX` | - | [PNG](favorites_360/Cannon_Fodder_1993.png) |
| 042 |  | `PASS_GFX` | - | [PNG](favorites_360/Cannon_Fodder_2_1994.png) |
| 043 |  | `PASS_GFX` | - | [PNG](favorites_360/Capitalism_Plus_1996.png) |
| 044 |  | `PASS_GFX` | - | [PNG](favorites_360/Carmageddon_Max_Pack_1998.png) |
| 045 |  | `PASS_GFX` | - | [PNG](favorites_360/Castle_of_Dr_Brain_1991.png) |
| 046 |  | `PASS_GFX` | - | [PNG](favorites_360/Castles_1991.png) |
| 047 |  | `PASS_GFX` | - | [PNG](favorites_360/Castles_The_Northern_Campaign_1991.png) |
| 048 |  | `PASS_GFX` | - | [PNG](favorites_360/Castles_II_Siege_Conquest_1992.png) |
| 049 |  | `PASS_GFX` | - | [PNG](favorites_360/Circle_of_Blood_1996.png) |
| 050 |  | `PASS_GFX` | - | [PNG](favorites_360/Comanche_3_1997.png) |
| 051 |  | `PASS_GFX` | - | [PNG](favorites_360/Command_Conquer_1995.png) |
| 052 |  | `PASS_GFX` | - | [PNG](favorites_360/Command_Conquer_Red_Alert_1996.png) |
| 053 |  | `PASS_GFX` | - | [PNG](favorites_360/Commander_Keen_Keen_Dreams_1991.png) |
| 054 |  | `PASS_GFX` | - | [PNG](favorites_360/Commander_Keen_1_Marooned_on_Mars_1990.png) |
| 055 |  | `PASS_GFX` | - | [PNG](favorites_360/Commander_Keen_2_The_Earth_Explodes_1990.png) |
| 056 |  | `PASS_GFX` | - | [PNG](favorites_360/Commander_Keen_3_Keen_Must_Die_1990.png) |
| 057 |  | `PASS_GFX` | - | [PNG](favorites_360/Commander_Keen_4_Secret_of_the_Oracle_1991.png) |
| 058 |  | `PASS_GFX` | - | [PNG](favorites_360/Commander_Keen_5_The_Armageddon_Machine_1991.png) |
| 059 |  | `PASS_GFX` | - | [PNG](favorites_360/Commander_Keen_6_Aliens_Ate_My_Baby_Sitter_1991.png) |
| 060 |  | `PASS_GFX` | - | [PNG](favorites_360/Conquest_of_the_New_World_Deluxe_Edition_1996.png) |
| 061 |  | `PASS_GFX` | - | [PNG](favorites_360/Conquests_of_Camelot_The_Search_for_the_Grail_1990.png) |
| 062 |  | `PASS_GFX` | - | [PNG](favorites_360/Conquests_of_the_Longbow_The_Legend_of_Robin_Hood_1991.png) |
| 063 |  | `PASS_GFX` | - | [PNG](favorites_360/Constructor_1997.png) |
| 064 |  | `PASS_GFX` | - | [PNG](favorites_360/Contraption_Zack_1992.png) |
| 065 |  | `PASS_GFX` | - | [PNG](favorites_360/Dangerous_Dave_in_the_Haunted_Mansion_1991.png) |
| 066 |  | `PASS_GFX` | - | [PNG](favorites_360/Dark_Legions_1994.png) |
| 067 |  | `PASS_GFX` | - | [PNG](favorites_360/Dark_Seed_1992.png) |
| 068 |  | `PASS_GFX` | - | [PNG](favorites_360/Dark_Sun_Shattered_Lands_1993.png) |
| 069 |  | `PASS_GFX` | - | [PNG](favorites_360/Dark_Sun_II_Wake_of_the_Ravager_1994.png) |
| 070 |  | `PASS_GFX` | - | [PNG](favorites_360/Death_Rally_1996.png) |
| 071 |  | `PASS_GFX` | - | [PNG](favorites_360/Descent_1995.png) |
| 072 |  | `PASS_GFX` | - | [PNG](favorites_360/Descent_Anniversary_Edition_1996.png) |
| 073 |  | `PASS_GFX` | - | [PNG](favorites_360/Descent_II_Vertigo_Series_1996.png) |
| 074 |  | `PASS_GFX` | - | [PNG](favorites_360/Desert_Strike_Return_to_the_Gulf_1994.png) |
| 075 |  | `PASS_GFX` | - | [PNG](favorites_360/Destruction_Derby_1996.png) |
| 076 |  | `PASS_GFX` | - | [PNG](favorites_360/Destruction_Derby_2_1996.png) |
| 077 |  | `PASS_GFX` | - | [PNG](favorites_360/Discworld_1995.png) |
| 078 |  | `PASS_GFX` | - | [PNG](favorites_360/Discworld_II_Mortality_Bytes_1996.png) |
| 079 |  | `PASS_GFX` | - | [PNG](favorites_360/Disney_s_Aladdin_1994.png) |
| 080 |  | `PASS_GFX` | - | [PNG](favorites_360/DOOM_1993.png) |
| 081 |  | `PASS_GFX` | - | [PNG](favorites_360/DOOM_II_Hell_on_Earth_1994.png) |
| 082 |  | `PASS_GFX` | - | [PNG](favorites_360/Dragon_s_Lair_CD_ROM_1993.png) |
| 083 |  | `PASS_GFX` | - | [PNG](favorites_360/Duke_Nukem_3D_1996.png) |
| 084 |  | `PASS_GFX` | - | [PNG](favorites_360/Duke_Nukem_3D_Atomic_Edition_1996.png) |
| 085 |  | `PASS_GFX` | - | [PNG](favorites_360/Duke_Nukem_II_1993.png) |
| 086 |  | `PASS_GFX` | - | [PNG](favorites_360/Dune_II_The_Building_of_a_Dynasty_1992.png) |
| 087 |  | `PASS_GFX` | - | [PNG](favorites_360/Dungeon_Keeper_1997.png) |
| 088 |  | `PASS_GFX` | - | [PNG](favorites_360/Earthworm_Jim_1995.png) |
| 089 |  | `PASS_GFX` | - | [PNG](favorites_360/Earthworm_Jim_2_1996.png) |
| 090 |  | `PASS_GFX` | - | [PNG](favorites_360/Epic_Pinball_The_Complete_Collection_1995.png) |
| 091 |  | `PASS_GFX` | - | [PNG](favorites_360/Extreme_Pinball_1995.png) |
| 092 |  | `PASS_GFX` | - | [PNG](favorites_360/Eye_of_the_Beholder_1991.png) |
| 093 |  | `PASS_GFX` | - | [PNG](favorites_360/Eye_of_the_Beholder_II_The_Legend_of_Darkmoon_1991.png) |
| 094 |  | `PASS_GFX` | - | [PNG](favorites_360/Eye_of_The_Beholder_III_Assault_on_Myth_Drannor_1993.png) |
| 095 |  | `PASS_GFX` | - | [PNG](favorites_360/Fable_1996.png) |
| 096 |  | `PASS_GFX` | - | [PNG](favorites_360/Falcon_3_0_1991.png) |
| 097 |  | `PASS_GFX` | - | [PNG](favorites_360/Fallout_1997_1997.png) |
| 098 |  | `PASS_GFX` | - | [PNG](favorites_360/Fantasy_General_1996.png) |
| 099 |  | `PASS_GFX` | - | [PNG](favorites_360/FIFA_International_Soccer_1994.png) |
| 100 |  | `PASS_GFX` | - | [PNG](favorites_360/Final_DOOM_1996.png) |
| 101 |  | `PASS_GFX` | - | [PNG](favorites_360/Fish_1988.png) |
| 102 |  | `PASS_GFX` | - | [PNG](favorites_360/Flashback_The_Quest_for_Identity_1993.png) |
| 103 |  | `PASS_GFX` | - | [PNG](favorites_360/Flight_Unlimited_1995.png) |
| 104 |  | `PASS_GFX` | - | [PNG](favorites_360/Freddy_Pharkas_Frontier_Pharmacist_1993.png) |
| 105 |  | `PASS_GFX` | - | [PNG](favorites_360/Frederik_Pohl_s_Gateway_1992.png) |
| 106 |  | `PASS_GFX` | - | [PNG](favorites_360/Full_Throttle_1995.png) |
| 107 |  | `PASS_GFX` | - | [PNG](favorites_360/Gabriel_Knight_Sins_of_the_Fathers_1993.png) |
| 108 |  | `PASS_GFX` | - | [PNG](favorites_360/Gateway_II_Homeworld_1993.png) |
| 109 |  | `PASS_GFX` | - | [PNG](favorites_360/Genewars_1996.png) |
| 110 |  | `PASS_GFX` | - | [PNG](favorites_360/Genocide_2_Master_of_the_Dark_Communion_1991.png) |
| 111 |  | `PASS_GFX` | - | [PNG](favorites_360/Gobliiins_1991.png) |
| 112 |  | `PASS_GFX` | - | [PNG](favorites_360/Gobliins_2_The_Prince_Buffoon_1993.png) |
| 113 |  | `PASS_GFX` | - | [PNG](favorites_360/Goblins_Quest_3_1994.png) |
| 114 |  | `PASS_GFX` | - | [PNG](favorites_360/Gold_Rush_1988.png) |
| 115 |  | `PASS_GFX` | - | [PNG](favorites_360/Grand_Theft_Auto_GTA_London_1997.png) |
| 116 |  | `PASS_GFX` | - | [PNG](favorites_360/Harvester_1996.png) |
| 117 |  | `PASS_GFX` | - | [PNG](favorites_360/Heart_of_China_1991.png) |
| 118 |  | `PASS_GFX` | - | [PNG](favorites_360/Hell_A_Cyberpunk_Thriller_1994.png) |
| 119 |  | `PASS_GFX` | - | [PNG](favorites_360/Heretic_1994.png) |
| 120 |  | `PASS_GFX` | - | [PNG](favorites_360/Heretic_Shadow_of_the_Serpent_Riders_1996.png) |
| 121 |  | `PASS_GFX` | - | [PNG](favorites_360/HeroQuest_1991.png) |
| 122 |  | `PASS_GFX` | - | [PNG](favorites_360/Hexen_Beyond_Heretic_1995.png) |
| 123 |  | `PASS_GFX` | - | [PNG](favorites_360/Hexen_Deathkings_of_the_Dark_Citadel_1996.png) |
| 124 |  | `PASS_GFX` | - | [PNG](favorites_360/Hi_Octane_1995.png) |
| 125 |  | `PASS_GFX` | - | [PNG](favorites_360/I_Have_No_Mouth_and_I_Must_Scream_1995.png) |
| 126 |  | `PASS_GFX` | - | [PNG](favorites_360/Imperium_Galactica_1997.png) |
| 127 |  | `PASS_GFX` | - | [PNG](favorites_360/Ishar_Legend_of_the_Fortress_1992.png) |
| 128 |  | `PASS_GFX` | - | [PNG](favorites_360/Ishar_2_Messengers_of_Doom_1993.png) |
| 129 |  | `PASS_GFX` | - | [PNG](favorites_360/Ishar_3_The_Seven_Gates_of_Infinity_1994.png) |
| 130 |  | `PASS_GFX` | - | [PNG](favorites_360/Ivan_Ironman_Stewart_s_Super_Off_Road_1990.png) |
| 131 |  | `PASS_GFX` | - | [PNG](favorites_360/J_R_R_Tolkien_s_The_Lord_of_the_Rings_Vol_I_1990.png) |
| 132 |  | `PASS_GFX` | - | [PNG](favorites_360/J_R_R_Tolkien_s_The_Lord_of_the_Rings_Vol_II_The_Two_Tow.png) |
| 133 |  | `PASS_GFX` | - | [PNG](favorites_360/Jagged_Alliance_1995.png) |
| 134 |  | `PASS_GFX` | - | [PNG](favorites_360/Jazz_Jackrabbit_CD_ROM_1994.png) |
| 135 |  | `PASS_GFX` | - | [PNG](favorites_360/Jill_of_the_Jungle_1992.png) |
| 136 |  | `PASS_GFX` | - | [PNG](favorites_360/Jill_of_the_Jungle_Jill_Goes_Underground_1992.png) |
| 137 |  | `PASS_GFX` | - | [PNG](favorites_360/Jill_of_the_Jungle_Jill_Saves_the_Prince_1992.png) |
| 138 |  | `PASS_GFX` | - | [PNG](favorites_360/Jones_in_the_Fast_Lane_Enhanced_CD_ROM_1992.png) |
| 139 |  | `PASS_GFX` | - | [PNG](favorites_360/Jungle_Strike_1995.png) |
| 140 |  | `PASS_GFX` | - | [PNG](favorites_360/King_s_Quest_I_Quest_for_the_Crown_SCI_Remake_1990.png) |
| 141 |  | `PASS_GFX` | - | [PNG](favorites_360/King_s_Quest_II_Romancing_the_Throne_1987.png) |
| 142 |  | `PASS_GFX` | - | [PNG](favorites_360/King_s_Quest_III_To_Heir_is_Human_1986.png) |
| 143 |  | `PASS_GFX` | - | [PNG](favorites_360/King_s_Quest_IV_The_Perils_of_Rosella_1988.png) |
| 144 |  | `PASS_GFX` | - | [PNG](favorites_360/King_s_Quest_V_Absence_Makes_the_Heart_Go_Yonder_1990.png) |
| 145 |  | `PASS_GFX` | - | [PNG](favorites_360/King_s_Quest_VI_Heir_Today_Gone_Tomorrow_1992.png) |
| 146 |  | `PASS_GFX` | - | [PNG](favorites_360/King_s_Quest_VII_The_Princeless_Bride_1994.png) |
| 147 |  | `PASS_GFX` | - | [PNG](favorites_360/Lands_of_Lore_Guardians_of_Destiny_1997.png) |
| 148 |  | `PASS_GFX` | - | [PNG](favorites_360/Lands_of_Lore_The_Throne_of_Chaos_1993.png) |
| 149 |  | `PASS_GFX` | - | [PNG](favorites_360/Laura_Bow_1_The_Colonel_s_Bequest_1989.png) |
| 150 |  | `PASS_GFX` | - | [PNG](favorites_360/Laura_Bow_2_The_Dagger_of_Amon_Ra_1992.png) |
| 151 |  | `PASS_GFX` | - | [PNG](favorites_360/Leisure_Suit_Larry_In_the_Land_of_the_Lounge_Lizards_SCI.png) |
| 152 |  | `PASS_GFX` | - | [PNG](favorites_360/Leisure_Suit_Larry_3_Passionate_Patti_in_Pursuit_of_the_.png) |
| 153 |  | `PASS_GFX` | - | [PNG](favorites_360/Leisure_Suit_Larry_5_Passionate_Patti_Does_a_Little_Unde.png) |
| 154 |  | `PASS_GFX` | - | [PNG](favorites_360/Leisure_Suit_Larry_6_Shape_Up_or_Slip_Out_1993.png) |
| 155 |  | `PASS_GFX` | - | [PNG](favorites_360/Leisure_Suit_Larry_7_Love_for_Sail_1996.png) |
| 156 |  | `PASS_GFX` | - | [PNG](favorites_360/Leisure_Suit_Larry_Goes_Looking_for_Love_in_Several_Wron.png) |
| 157 |  | `PASS_GFX` | - | [PNG](favorites_360/Lemmings_1991.png) |
| 158 |  | `PASS_GFX` | - | [PNG](favorites_360/Lemmings_2_The_Tribes_1993.png) |
| 159 |  | `PASS_GFX` | - | [PNG](favorites_360/Life_Death_1988.png) |
| 160 |  | `PASS_GFX` | - | [PNG](favorites_360/Lighthouse_The_Dark_Being_1996.png) |
| 161 |  | `PASS_GFX` | - | [PNG](favorites_360/Lode_Runner_1983.png) |
| 162 |  | `PASS_GFX` | - | [PNG](favorites_360/Lode_Runner_The_Legend_Returns_1994.png) |
| 163 |  | `PASS_GFX` | - | [PNG](favorites_360/Loom_1990.png) |
| 164 |  | `PASS_GFX` | - | [PNG](favorites_360/Lords_of_the_Realm_1994.png) |
| 165 |  | `PASS_GFX` | - | [PNG](favorites_360/Lords_of_the_Realm_II_1996.png) |
| 166 |  | `PASS_GFX` | - | [PNG](favorites_360/Magic_Carpet_2_The_Netherworlds_1995.png) |
| 167 |  | `PASS_GFX` | - | [PNG](favorites_360/Magic_Carpet_Plus_1995.png) |
| 168 |  | `PASS_GFX` | - | [PNG](favorites_360/Major_Stryker_1993.png) |
| 169 |  | `PASS_GFX` | - | [PNG](favorites_360/Maniac_Mansion_Enhanced_Version_1989.png) |
| 170 |  | `PASS_GFX` | - | [PNG](favorites_360/Maniac_Mansion_Day_of_the_Tentacle_1993.png) |
| 171 |  | `PASS_GFX` | - | [PNG](favorites_360/Martian_Memorandum_1991.png) |
| 172 |  | `PASS_GFX` | - | [PNG](favorites_360/Master_of_Orion_1993.png) |
| 173 |  | `PASS_GFX` | - | [PNG](favorites_360/Master_of_Orion_II_Battle_at_Antares_1996.png) |
| 174 |  | `PASS_GFX` | - | [PNG](favorites_360/MDK_1997.png) |
| 175 |  | `PASS_MANUAL_PROMPT` | - | [PNG](favorites_360/Mean_Streets_1989.png) |
| 176 |  | `PASS_GFX` | - | [PNG](favorites_360/MechWarrior_1989.png) |
| 177 |  | `PASS_GFX` | - | [PNG](favorites_360/MechWarrior_2_Limited_Edition_1996.png) |
| 178 |  | `PASS_GFX` | - | [PNG](favorites_360/Mega_lo_Mania_1992.png) |
| 179 |  | `PASS_GFX` | - | [PNG](favorites_360/MegaRace_1994.png) |
| 180 |  | `PASS_GFX` | - | [PNG](favorites_360/Microsoft_Flight_Simulator_v5_1_1995.png) |
| 181 |  | `PASS_GFX` | - | [PNG](favorites_360/Might_and_Magic_Swords_of_Xeen_1995.png) |
| 182 |  | `PASS_GFX` | - | [PNG](favorites_360/Might_and_Magic_World_of_Xeen_1994.png) |
| 183 |  | `PASS_GFX` | - | [PNG](favorites_360/Might_and_Magic_Book_One_The_Secret_of_the_Inner_Sanctum.png) |
| 184 |  | `PASS_GFX` | - | [PNG](favorites_360/Might_and_Magic_II_Gates_to_Another_World_1988.png) |
| 185 |  | `PASS_GFX` | - | [PNG](favorites_360/Might_and_Magic_III_Isles_of_Terra_1991.png) |
| 186 |  | `PASS_GFX` | - | [PNG](favorites_360/Might_and_Magic_IV_Clouds_of_Xeen_1992.png) |
| 187 |  | `PASS_GFX` | - | [PNG](favorites_360/Might_and_Magic_V_Darkside_of_Xeen_1993.png) |
| 188 |  | `PASS_GFX` | - | [PNG](favorites_360/Monkey_Island_2_LeChuck_s_Revenge_1991.png) |
| 189 |  | `PASS_GFX` | - | [PNG](favorites_360/Monopoly_Deluxe_1992.png) |
| 190 |  | `PASS_GFX` | - | [PNG](favorites_360/Monuments_of_Mars_1991.png) |
| 191 |  | `PASS_GFX` | - | [PNG](favorites_360/Moonstone_A_Hard_Days_Knight_1992.png) |
| 192 |  | `PASS_GFX` | - | [PNG](favorites_360/Mortal_Kombat_1994.png) |
| 193 |  | `PASS_GFX` | - | [PNG](favorites_360/Mortal_Kombat_II_1994.png) |
| 194 |  | `PASS_GFX` | - | [PNG](favorites_360/Neverwinter_Nights_1991.png) |
| 195 |  | `PASS_GFX` | - | [PNG](favorites_360/Night_Where_Good_Things_Are_Bound_to_Happen_A_1998.png) |
| 196 |  | `PASS_GFX` | - | [PNG](favorites_360/Noctropolis_1994.png) |
| 197 |  | `PASS_GFX` | - | [PNG](favorites_360/Norse_by_Norse_West_The_Return_of_the_Lost_Vikings_1997.png) |
| 198 |  | `PASS_GFX` | - | [PNG](favorites_360/Oddworld_Abe_s_Oddysee_1997.png) |
| 199 |  | `PASS_GFX` | - | [PNG](favorites_360/Oh_No_More_Lemmings_1991.png) |
| 200 |  | `PASS_GFX` | - | [PNG](favorites_360/Out_of_this_World_1991.png) |
| 201 |  | `PASS_GFX` | - | [PNG](favorites_360/Pacific_Strike_1994.png) |
| 202 |  | `PASS_GFX` | - | [PNG](favorites_360/Paganitzu_1991.png) |
| 203 |  | `PASS_GFX` | - | [PNG](favorites_360/Panzer_General_1994.png) |
| 204 |  | `PASS_GFX` | - | [PNG](favorites_360/Phantasmagoria_1995.png) |
| 205 |  | `PASS_GFX` | - | [PNG](favorites_360/Phantasmagoria_2_A_Puzzle_of_Flesh_1996.png) |
| 206 |  | `PASS_GFX` | - | [PNG](favorites_360/Pharaoh_s_Tomb_1990.png) |
| 207 |  | `PASS_GFX` | - | [PNG](favorites_360/Pinball_Dreams_II_1994.png) |
| 208 |  | `PASS_GFX` | - | [PNG](favorites_360/Pinball_Fantasies_1994.png) |
| 209 |  | `PASS_GFX` | - | [PNG](favorites_360/Pipe_Dream_1989.png) |
| 210 |  | `PASS_GFX` | - | [PNG](favorites_360/Pirates_Gold_1993.png) |
| 211 |  | `PASS_GFX` | - | [PNG](favorites_360/Police_Quest_In_Pursuit_of_the_Death_Angel_SCI_Remake_19.png) |
| 212 |  | `PASS_GFX` | - | [PNG](favorites_360/Police_Quest_2_The_Vengeance_1988.png) |
| 213 |  | `PASS_GFX` | - | [PNG](favorites_360/Police_Quest_3_The_Kindred_1991.png) |
| 214 |  | `PASS_GFX` | - | [PNG](favorites_360/Police_Quest_4_Open_Season_1993.png) |
| 215 |  | `PASS_GFX` | - | [PNG](favorites_360/Populous_1989.png) |
| 216 |  | `PASS_GFX` | - | [PNG](favorites_360/Populous_II_Trials_of_the_Olympian_Gods_1991.png) |
| 217 |  | `PASS_GFX` | - | [PNG](favorites_360/PowerMonger_1992.png) |
| 218 |  | `PASS_GFX` | - | [PNG](favorites_360/Prince_of_Persia_1990.png) |
| 219 |  | `PASS_GFX` | - | [PNG](favorites_360/Prince_of_Persia_2_The_Shadow_The_Flame_1993.png) |
| 220 |  | `PASS_GFX` | - | [PNG](favorites_360/Privateer_2_The_Darkening_1996.png) |
| 221 |  | `PASS_GFX` | - | [PNG](favorites_360/Quake_1996.png) |
| 222 |  | `PASS_GFX` | - | [PNG](favorites_360/Quarantine_1994.png) |
| 223 |  | `PASS_GFX` | - | [PNG](favorites_360/Quest_for_Glory_I_So_You_Want_To_Be_A_Hero_SCI_Remake_19.png) |
| 224 |  | `PASS_GFX` | - | [PNG](favorites_360/Quest_For_Glory_II_Trial_By_Fire_1990.png) |
| 225 |  | `PASS_GFX` | - | [PNG](favorites_360/Quest_For_Glory_III_Wages_of_War_1992.png) |
| 226 |  | `PASS_GFX` | - | [PNG](favorites_360/Quest_For_Glory_IV_Shadows_of_Darkness_1993.png) |
| 227 |  | `PASS_GFX` | - | [PNG](favorites_360/Raptor_Call_of_the_Shadows_1994.png) |
| 228 |  | `PASS_GFX` | - | [PNG](favorites_360/Rayman_1996.png) |
| 229 |  | `PASS_GFX` | - | [PNG](favorites_360/Realms_of_Arkania_III_Shadows_over_Riva_1996.png) |
| 230 |  | `PASS_GFX` | - | [PNG](favorites_360/Realms_of_Chaos_1995.png) |
| 231 |  | `PASS_GFX` | - | [PNG](favorites_360/Red_Baron_1990.png) |
| 232 |  | `PASS_GFX` | - | [PNG](favorites_360/Retro_City_Rampage_486_2015.png) |
| 233 |  | `PASS_GFX` | - | [PNG](favorites_360/Return_of_the_Phantom_1993.png) |
| 234 |  | `PASS_GFX` | - | [PNG](favorites_360/Rise_of_the_Triad_Dark_War_1995.png) |
| 235 |  | `PASS_GFX` | - | [PNG](favorites_360/Rise_of_the_Triad_The_HUNT_Begins_Deluxe_Edition_1995.png) |
| 236 |  | `PASS_GFX` | - | [PNG](favorites_360/Sam_Max_Hit_the_Road_1993.png) |
| 237 |  | `PASS_GFX` | - | [PNG](favorites_360/Serf_City_Life_is_Feudal_1994.png) |
| 238 |  | `PASS_GFX` | - | [PNG](favorites_360/Shadow_Warrior_1997.png) |
| 239 |  | `PASS_GFX` | - | [PNG](favorites_360/Shanghai_II_Dragon_s_Eye_1990.png) |
| 240 |  | `PASS_GFX` | - | [PNG](favorites_360/Sid_Al_s_Incredible_Toons_1993.png) |
| 241 |  | `PASS_GFX` | - | [PNG](favorites_360/Sid_Meier_s_Civilization_1991.png) |
| 242 |  | `PASS_GFX` | - | [PNG](favorites_360/Sid_Meier_s_Colonization_1994.png) |
| 243 |  | `PASS_GFX` | - | [PNG](favorites_360/Sim_Earth_The_Living_Planet_1990.png) |
| 244 |  | `PASS_GFX` | - | [PNG](favorites_360/SimCity_1989.png) |
| 245 |  | `PASS_GFX` | - | [PNG](favorites_360/SimCity_2000_CD_Collection_1995.png) |
| 246 |  | `PASS_GFX` | - | [PNG](favorites_360/SimCity_Classic_1994.png) |
| 247 |  | `PASS_GFX` | - | [PNG](favorites_360/SimCity_Enhanced_CD_ROM_1993.png) |
| 248 |  | `PASS_GFX` | - | [PNG](favorites_360/SimIsle_Missions_in_the_Rainforest_1995.png) |
| 249 |  | `PASS_GFX` | - | [PNG](favorites_360/Simon_the_Sorcerer_1993.png) |
| 250 |  | `PASS_GFX` | - | [PNG](favorites_360/Simon_the_Sorcerer_II_The_Lion_the_Wizard_and_the_Wardro.png) |
| 251 |  | `PASS_GFX` | - | [PNG](favorites_360/Solitaire_s_Journey_1992.png) |
| 252 |  | `PASS_GFX` | - | [PNG](favorites_360/Space_Quest_I_Roger_Wilco_in_the_Sarien_Encounter_SCI_Re.png) |
| 253 |  | `PASS_GFX` | - | [PNG](favorites_360/Space_Quest_II_Vohaul_s_Revenge_1987.png) |
| 254 |  | `PASS_GFX` | - | [PNG](favorites_360/Space_Quest_III_The_Pirates_of_Pestulon_1989.png) |
| 255 |  | `PASS_GFX` | - | [PNG](favorites_360/Space_Quest_IV_Roger_Wilco_and_the_Time_Rippers_1991.png) |
| 256 |  | `PASS_GFX` | - | [PNG](favorites_360/Space_Quest_V_Roger_Wilco_The_Next_Mutation_1993.png) |
| 257 |  | `PASS_GFX` | - | [PNG](favorites_360/Space_Quest_VI_Roger_Wilco_in_the_Spinal_Frontier_1995.png) |
| 258 |  | `PASS_GFX` | - | [PNG](favorites_360/Spaceward_Ho_1992.png) |
| 259 |  | `PASS_GFX` | - | [PNG](favorites_360/Spectre_1992.png) |
| 260 |  | `PASS_GFX` | - | [PNG](favorites_360/Spellcasting_101_Sorcerers_Get_All_The_Girls_1990.png) |
| 261 |  | `PASS_GFX` | - | [PNG](favorites_360/Spellcasting_201_The_Sorcerer_s_Appliance_1991.png) |
| 262 |  | `PASS_GFX` | - | [PNG](favorites_360/Spellcasting_301_Spring_Break_1992.png) |
| 263 |  | `PASS_GFX` | - | [PNG](favorites_360/Star_Control_1990.png) |
| 264 |  | `PASS_GFX` | - | [PNG](favorites_360/Star_Control_3_1996.png) |
| 265 |  | `PASS_GFX` | - | [PNG](favorites_360/Star_Control_II_1992.png) |
| 266 |  | `PASS_GFX` | - | [PNG](favorites_360/Star_General_1996.png) |
| 267 |  | `PASS_GFX` | - | [PNG](favorites_360/Star_Trek_Judgment_Rites_Limited_CD_ROM_Collector_s_Edit.png) |
| 268 |  | `PASS_GFX` | - | [PNG](favorites_360/Star_Wars_Dark_Forces_1995.png) |
| 269 |  | `PASS_GFX` | - | [PNG](favorites_360/Star_Wars_TIE_Fighter_Collector_s_CD_ROM_1995.png) |
| 270 |  | `PASS_GFX` | - | [PNG](favorites_360/Star_Wars_X_Wing_Collector_s_CD_ROM_1994.png) |
| 271 |  | `PASS_GFX` | - | [PNG](favorites_360/Steel_Panthers_II_Modern_Battles_1996.png) |
| 272 |  | `PASS_GFX` | - | [PNG](favorites_360/Steel_Panthers_III_Brigade_Command_1939_1999_1997.png) |
| 273 |  | `PASS_GFX` | - | [PNG](favorites_360/Storm_Master_1992.png) |
| 274 |  | `PASS_GFX` | - | [PNG](favorites_360/Street_Rod_1989.png) |
| 275 |  | `PASS_GFX` | - | [PNG](favorites_360/Strife_1996.png) |
| 276 |  | `PASS_GFX` | - | [PNG](favorites_360/Stunt_Island_1992.png) |
| 277 |  | `PASS_GFX` | - | [PNG](favorites_360/Stunt_Track_Racer_1989.png) |
| 278 |  | `PASS_GFX` | - | [PNG](favorites_360/Supaplex_1991.png) |
| 279 |  | `PASS_GFX` | - | [PNG](favorites_360/Super_Solvers_Gizmos_Gadgets_1993.png) |
| 280 |  | `PASS_GFX` | - | [PNG](favorites_360/Super_Solvers_Midnight_Rescue_1989.png) |
| 281 |  | `PASS_GFX` | - | [PNG](favorites_360/Super_Street_Fighter_II_Turbo_1995.png) |
| 282 |  | `PASS_GFX` | - | [PNG](favorites_360/Super_Tetris_1991.png) |
| 283 |  | `PASS_GFX` | - | [PNG](favorites_360/Syndicate_Plus_1994.png) |
| 284 |  | `PASS_GFX` | - | [PNG](favorites_360/System_Shock_1994.png) |
| 285 |  | `PASS_GFX` | - | [PNG](favorites_360/Test_Drive_III_The_Passion_1990.png) |
| 286 |  | `PASS_GFX` | - | [PNG](favorites_360/Tetris_Gold_1993.png) |
| 287 |  | `PASS_GFX` | - | [PNG](favorites_360/The_11th_Hour_1995.png) |
| 288 |  | `PASS_GFX` | - | [PNG](favorites_360/The_7th_Guest_1993.png) |
| 289 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Bard_s_Tale_Tales_of_the_Unknown_1985.png) |
| 290 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Bard_s_Tale_II_The_Destiny_Knight_1988.png) |
| 291 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Bard_s_Tale_III_Thief_of_Fate_1988.png) |
| 292 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Beast_Within_A_Gabriel_Knight_Mystery_1995.png) |
| 293 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Catacomb_Abyss_1992.png) |
| 294 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Dig_1995.png) |
| 295 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Elder_Scrolls_Daggerfall_1996.png) |
| 296 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Even_More_Incredible_Machine_1993.png) |
| 297 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Fool_s_Errand_1989.png) |
| 298 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Horde_1994.png) |
| 299 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Humans_1992.png) |
| 300 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Incredible_Machine_1993.png) |
| 301 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Incredible_Machine_2_1994.png) |
| 302 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Island_of_Dr_Brain_1992.png) |
| 303 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Last_Express_1997.png) |
| 304 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Legacy_Realm_of_Terror_1993.png) |
| 305 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Legend_of_Kyrandia_Book_One_1992.png) |
| 306 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Legend_of_Kyrandia_Book_Three_Malcolm_s_Revenge_1994.png) |
| 307 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Legend_of_Kyrandia_Book_Two_The_Hand_of_Fate_1994.png) |
| 308 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Lion_King_1994.png) |
| 309 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Lost_Vikings_1993.png) |
| 310 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Need_for_Speed_Special_Edition_1996.png) |
| 311 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Oregon_Trail_1990.png) |
| 312 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Secret_of_Monkey_Island_1990.png) |
| 313 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Settlers_II_Gold_Edition_1997.png) |
| 314 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Software_Toolworks_Star_Wars_Chess_1993.png) |
| 315 |  | `PASS_GFX` | - | [PNG](favorites_360/The_Ultimate_DOOM_1995.png) |
| 316 |  | `PASS_GFX` | - | [PNG](favorites_360/Theme_Hospital_1997.png) |
| 317 |  | `PASS_GFX` | - | [PNG](favorites_360/Theme_Park_1994.png) |
| 318 |  | `PASS_GFX` | - | [PNG](favorites_360/Timequest_1991.png) |
| 319 |  | `PASS_GFX` | - | [PNG](favorites_360/Toonstruck_1996.png) |
| 320 |  | `PASS_GFX` | - | [PNG](favorites_360/Torin_s_Passage_1995.png) |
| 321 |  | `PASS_GFX` | - | [PNG](favorites_360/Transport_Tycoon_1994.png) |
| 322 |  | `PASS_GFX` | - | [PNG](favorites_360/Transport_Tycoon_Deluxe_1995.png) |
| 323 |  | `PASS_GFX` | - | [PNG](favorites_360/Tyrian_1995.png) |
| 324 |  | `PASS_GFX` | - | [PNG](favorites_360/Tyrian_2000_1999.png) |
| 325 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_I_The_First_Age_of_Darkness_1987.png) |
| 326 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_II_The_Revenge_of_the_Enchantress_1982.png) |
| 327 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_III_Exodus_1985.png) |
| 328 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_IV_Quest_of_the_Avatar_1987.png) |
| 329 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_V_Warriors_of_Destiny_1988.png) |
| 330 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_VI_The_False_Prophet_1990.png) |
| 331 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_VII_Part_Two_Serpent_Isle_The_Silver_Seed_1993.png) |
| 332 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_VII_The_Black_Gate_Forge_of_Virtue_1992.png) |
| 333 |  | `PASS_GFX` | - | [PNG](favorites_360/Ultima_VIII_Pagan_1994.png) |
| 334 |  | `PASS_GFX` | - | [PNG](favorites_360/Vroom_1994.png) |
| 335 |  | `PASS_GFX` | - | [PNG](favorites_360/Wacky_Wheels_1994.png) |
| 336 |  | `PASS_GFX` | - | [PNG](favorites_360/Warcraft_Orcs_Humans_1994.png) |
| 337 |  | `PASS_GFX` | - | [PNG](favorites_360/Warcraft_II_Tides_of_Darkness_1995.png) |
| 338 |  | `PASS_GFX` | - | [PNG](favorites_360/Warlords_II_Deluxe_1995.png) |
| 339 |  | `PASS_GFX` | - | [PNG](favorites_360/Wasteland_1988.png) |
| 340 |  | `PASS_GFX` | - | [PNG](favorites_360/WaxWorks_1992.png) |
| 341 |  | `PASS_GFX` | - | [PNG](favorites_360/Ween_The_Prophecy_1993.png) |
| 342 |  | `PASS_GFX` | - | [PNG](favorites_360/Where_in_Europe_Is_Carmen_Sandiego_1988.png) |
| 343 |  | `PASS_GFX` | - | [PNG](favorites_360/Where_in_Space_Is_Carmen_Sandiego_1993.png) |
| 344 |  | `PASS_GFX` | - | [PNG](favorites_360/Where_in_the_U_S_A_Is_Carmen_Sandiego_Deluxe_1992.png) |
| 345 |  | `PASS_GFX` | - | [PNG](favorites_360/Where_in_the_World_is_Carmen_Sandiego_Enhanced_1989.png) |
| 346 |  | `PASS_GFX` | - | [PNG](favorites_360/Where_in_Time_Is_Carmen_Sandiego_1989.png) |
| 347 |  | `PASS_GFX` | - | [PNG](favorites_360/Wing_Commander_III_Heart_of_the_Tiger_1994.png) |
| 348 |  | `PASS_GFX` | - | [PNG](favorites_360/Wing_Commander_IV_The_Price_of_Freedom_1996.png) |
| 349 |  | `PASS_GFX` | - | [PNG](favorites_360/Wing_Commander_Privateer_CD_ROM_1994.png) |
| 350 |  | `PASS_GFX` | - | [PNG](favorites_360/WipEout_1995_1995.png) |
| 351 |  | `PASS_GFX` | - | [PNG](favorites_360/Wolfenstein_3D_1992.png) |
| 352 |  | `PASS_GFX` | - | [PNG](favorites_360/Wonderland_1990.png) |
| 353 |  | `PASS_GFX` | - | [PNG](favorites_360/World_Class_Leader_Board_1988.png) |
| 354 |  | `PASS_GFX` | - | [PNG](favorites_360/Worms_United_1996.png) |
| 355 |  | `PASS_GFX` | - | [PNG](favorites_360/X_COM_Apocalypse_1997.png) |
| 356 |  | `PASS_GFX` | - | [PNG](favorites_360/X_COM_Terror_from_the_Deep_1995.png) |
| 357 |  | `PASS_GFX` | - | [PNG](favorites_360/X_COM_UFO_Defense_1994.png) |
| 358 |  | `PASS_GFX` | - | [PNG](favorites_360/Ys_The_Vanished_Omens_1989.png) |
| 359 |  | `PASS_GFX` | - | [PNG](favorites_360/Zak_McKracken_and_the_Alien_Mindbenders_Enhanced_1988.png) |
| 360 |  | `PASS_TEXT` | - | [PNG](favorites_360/Zork_I_The_Great_Underground_Empire_1982.png) |
