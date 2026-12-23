#!/usr/bin/env python3
"""
MiSTer AO486 Sandbox Runner & Automated Game Tester.

Boots an unmodified MiSTer AO486 VHD inside our custom qemu-system-i386 binary
that natively emulates MiSTer's ATA 0xFA IMGSET.EXE hardware command (for ide10,
ide11, fdd0, fdd1) and mounts .cue/.bin, .ccd/.img, .iso, and floppy .img/.ima
directly from MISTER_AO486_HOME — with ZERO changes to the VHD or DOS scripts.

Usage:
  # Interactive GUI mode (Cocoa window + CoreAudio SB16/AdLib):
  ./ao486_sandbox.py --vhd /path/to/pack.vhd --interactive

  # Automated test of specific games:
  ./ao486_sandbox.py --vhd /path/to/pack.vhd --games "The 7th Guest (1993)" "DOOM (1993)"

  # Automated parallel test of ALL games in the VHD:
  ./ao486_sandbox.py --vhd /path/to/pack.vhd --all --workers 4 --out /tmp/ao486-report
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

SANDBOX_ROOT = pathlib.Path(__file__).resolve().parent
QEMU_BIN = SANDBOX_ROOT / "build" / "qemu-system-i386"
VGABIOS_ROM = SANDBOX_ROOT / "roms" / "vgabios-ao486.bin"
DEFAULT_CPU = "486,-vme,-pse"
DEFAULT_VGA = "std,retrace=precise"


def _find_tool(name: str, extra_paths: tuple[str, ...] = ()) -> pathlib.Path:
    found = shutil.which(name)
    if found:
        return pathlib.Path(found)
    for p in extra_paths:
        cand = pathlib.Path(p)
        if cand.is_file():
            return cand
    return pathlib.Path(name)


_MTOOLS_APP_FALLBACKS = (
    os.path.expanduser("~/Applications/eXoDOS Toolkit.app/Contents/Resources/runtime/bin"),
    os.path.expanduser("~/Applications/MisterDOSPack.app/Contents/Resources/runtime/bin"),
)
QEMU_IMG = _find_tool("qemu-img", ("/opt/homebrew/bin/qemu-img", "/usr/local/bin/qemu-img"))
MDIR_BIN = _find_tool("mdir", ("/opt/homebrew/bin/mdir", *(f"{p}/mdir" for p in _MTOOLS_APP_FALLBACKS)))
MDEL_BIN = _find_tool("mdel", ("/opt/homebrew/bin/mdel", *(f"{p}/mdel" for p in _MTOOLS_APP_FALLBACKS)))
MREN_BIN = _find_tool("mren", ("/opt/homebrew/bin/mren", *(f"{p}/mren" for p in _MTOOLS_APP_FALLBACKS)))
MMD_BIN = _find_tool("mmd", ("/opt/homebrew/bin/mmd", *(f"{p}/mmd" for p in _MTOOLS_APP_FALLBACKS)))
MCOPY_BIN = _find_tool("mcopy", ("/opt/homebrew/bin/mcopy", *(f"{p}/mcopy" for p in _MTOOLS_APP_FALLBACKS)))


def prepare_direct_dos_backing(
    vhd_path: pathlib.Path,
    work_root: pathlib.Path,
    games: list[str] | None = None,
) -> tuple[pathlib.Path, dict[str, str]]:
    """Create a disposable zero-copy APFS CoW clone of the VHD with MyMenu auto-launch
    temporarily bypassed so automated test workers boot straight into EMM386 + XCDROM
    + SHSUCDX + DOSLFNM + CTMOUSE at C:\\> with full 600+ KB conventional RAM.
    Also pre-stages short C:\\GO\\G001.BAT..G999.BAT launcher stubs so QMP only ever
    types 10 characters (zero BIOS 16-byte keyboard buffer overflows).
    The original VHD is NEVER modified.
    """
    clone = work_root / "backing_nomenu.vhd"
    if clone.exists():
        clone.unlink()
    # Try instant zero-copy APFS CoW clone first; fall back to normal copy if cross-FS
    r = subprocess.run(["cp", "-c", str(vhd_path), str(clone)], stderr=subprocess.DEVNULL)
    if r.returncode != 0:
        shutil.copy2(vhd_path, clone)
    img_spec = f"{clone}@@1048576"
    for target in ("::RUNMENU.BAT", "::MYMENU/MENU.BAT"):
        subprocess.run([str(MDEL_BIN), "-i", img_spec, target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(
        [str(MREN_BIN), "-i", img_spec, "::MYMENU/MYMENU.EXE", "MYMENU.OFF"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    go_map: dict[str, str] = {}
    if games:
        # Map long folder names to FAT 8.3 short names so Gnnn.BAT works even in CLEAN DOS (no DOSLFNM)
        short_map: dict[str, str] = {}
        try:
            mdir_out = subprocess.check_output([str(MDIR_BIN), "-i", img_spec, "::/GAMES"], text=True, errors="replace")
            for ln in mdir_out.splitlines():
                parts = ln.split()
                if len(parts) >= 5 and parts[1] == "<DIR>":
                    s83 = parts[0]
                    # Long name starts after H:MM or HH:MM column
                    m_long = re.search(r"\d{1,2}:\d{2}\s+(.+)$", ln)
                    long_nm = m_long.group(1).strip() if m_long else s83
                    short_map[long_nm.lower()] = s83
        except Exception:
            pass
        go_dir = work_root / "go_stubs"
        go_dir.mkdir(parents=True, exist_ok=True)
        bat_files: list[str] = []
        for idx, g in enumerate(games, 1):
            name = f"G{idx:03d}.BAT"
            p = go_dir / name
            target_dir = short_map.get(g.lower(), g)
            # Always CRLF for MS-DOS 7.1 COMMAND.COM
            p.write_bytes(
                f'@ECHO OFF\r\nC:\r\nCD "C:\\GAMES\\{target_dir}"\r\nCALL AUTORUN.BAT\r\n'.encode("cp437", errors="replace")
            )
            bat_files.append(str(p))
            go_map[g] = f"g{idx:03d}"
        # Batch-copy all launcher stubs into C:\ (already on PATH, so we only type 5 lowercase keys)
        subprocess.check_call(
            [str(MCOPY_BIN), "-i", img_spec, "-o", *bat_files, "::/"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    fix_fat32_fsinfo(clone)
    return clone, go_map


def fix_fat32_fsinfo(vhd_path: pathlib.Path, part_offset: int = 1048576) -> None:
    """Recompute valid FAT32 FSInfo free cluster count after mtools edits.
    mcopy/mdel invalidate FSInfo (0xFFFFFFFF), which forces MS-DOS 7.1 to scan all
    13,000+ FAT32 sectors on the first INT 21h AH=36h (GetDiskFreeSpace) call (~45s!).
    """
    try:
        with open(vhd_path, "r+b") as f:
            f.seek(part_offset)
            bpb = f.read(512)
            if len(bpb) < 512 or bpb[82:87] != b"FAT32":
                return
            bps = struct.unpack_from("<H", bpb, 11)[0]
            spc = bpb[13]
            rsvd = struct.unpack_from("<H", bpb, 14)[0]
            num_fats = bpb[16]
            tot_sec = struct.unpack_from("<I", bpb, 32)[0]
            fat_sz = struct.unpack_from("<I", bpb, 36)[0]
            fsinfo_sec = struct.unpack_from("<H", bpb, 48)[0]
            bk_boot = struct.unpack_from("<H", bpb, 50)[0]
            if bps != 512 or spc == 0 or fat_sz == 0:
                return
            count_clusters = (tot_sec - (rsvd + num_fats * fat_sz)) // spc
            f.seek(part_offset + rsvd * bps)
            fat = f.read(fat_sz * bps)
            total_entries = min(count_clusters + 2, len(fat) // 4)
            free_cnt = 0
            nxt_free = 0xFFFFFFFF
            # Fast unpack via memoryview
            words = memoryview(fat).cast("I")
            for clus in range(2, total_entries):
                if (words[clus] & 0x0FFFFFFF) == 0:
                    free_cnt += 1
                    if nxt_free == 0xFFFFFFFF:
                        nxt_free = clus
            for sec in (fsinfo_sec, bk_boot + fsinfo_sec if bk_boot else 0):
                if sec == 0:
                    continue
                off = part_offset + sec * bps
                f.seek(off)
                fsi = bytearray(f.read(512))
                if (
                    len(fsi) == 512
                    and struct.unpack_from("<I", fsi, 0)[0] == 0x41615252
                    and struct.unpack_from("<I", fsi, 484)[0] == 0x61417272
                ):
                    struct.pack_into("<I", fsi, 488, free_cnt)
                    struct.pack_into("<I", fsi, 492, nxt_free)
                    f.seek(off)
                    f.write(fsi)
    except Exception:
        pass

# QEMU QKeyCode mapping for typing DOS commands via QMP send-key
_CHAR_TO_QKEY: dict[str, tuple[str, bool]] = {
    " ": ("spc", False),
    "\n": ("ret", False),
    "-": ("minus", False),
    "_": ("minus", True),
    "=": ("equal", False),
    "+": ("equal", True),
    "[": ("bracket_left", False),
    "{": ("bracket_left", True),
    "]": ("bracket_right", False),
    "}": ("bracket_right", True),
    ";": ("semicolon", False),
    ":": ("semicolon", True),
    "'": ("apostrophe", False),
    '"': ("apostrophe", True),
    "`": ("grave_accent", False),
    "~": ("grave_accent", True),
    "\\": ("backslash", False),
    "|": ("backslash", True),
    ",": ("comma", False),
    "<": ("comma", True),
    ".": ("dot", False),
    ">": ("dot", True),
    "/": ("slash", False),
    "?": ("slash", True),
    "!": ("1", True),
    "@": ("2", True),
    "#": ("3", True),
    "$": ("4", True),
    "%": ("5", True),
    "^": ("6", True),
    "&": ("7", True),
    "*": ("8", True),
    "(": ("9", True),
    ")": ("0", True),
}
for _c in "abcdefghijklmnopqrstuvwxyz":
    _CHAR_TO_QKEY[_c] = (_c, False)
    _CHAR_TO_QKEY[_c.upper()] = (_c, True)
for _d in "0123456789":
    _CHAR_TO_QKEY[_d] = (_d, False)

DOS_ERROR_PATTERNS = [
    r"\bBad command or file name\b",
    r"\bInvalid directory\b",
    r"\bFile not found\b",
    r"\bPath not found\b",
    r"\bNot ready reading drive\b",
    r"\bDrive not ready\b",
    r"\bGeneral failure reading drive\b",
    r"\bInvalid drive specification\b",
    r"\bCDR101\b",
    r"\bCD-?ROM\s+(?:drive\s+)?not\s+(?:found|detected|ready)\b",
    r"\bPlease insert (?:the )?CD\b",
    r"\bInsert .* CD\b",
    r"\bNot enough (?:conventional |extended |expanded |free )?memory\b",
    r"\bInsufficient memory\b",
    r"\bOut of memory\b",
    r"\bDivide overflow\b",
    r"\bGeneral Protection Fault\b",
    r"\bRuntime error\s+\d+\b",
    r"\bDOS/4GW fatal error\b",
    r"\bUnable to initialize\b",
    r"\bUnable to open\b",
    r"\bCannot (?:find|open)\b",
    r"\bFatal error\b",
    r"\bNo mouse driver\b",
    r"\brequires a .*mouse\b",
    r"\bDigital sound hardware not found\b",
    r"\bcouldn't load the sound driver\b",
]
DOS_ERROR_RE = re.compile("|".join(DOS_ERROR_PATTERNS), re.IGNORECASE)

MENU_OPTION_RE = re.compile(
    r"(?:Press\s+([1-9])\s+(?:(?:for|to)\s+)?(.+)|^\s*\*?([1-9])\s*[\)\.\-:]\s*(.+))$",
    re.IGNORECASE,
)
PAUSE_PROMPT_RE = re.compile(
    r"(JChoice\s+V|Press\s+any\s+key|Press\s+a\s+key|Hit\s+any\s+key|Please\s+Choose\s*:|Press\s+Enter)",
    re.IGNORECASE,
)


def pick_menu_key(rows: list[str], prefer_floppy: bool = False) -> tuple[str | None, str]:
    """Inspect VGA text rows and return (qkey, reason) if a menu/pause is waiting."""
    options: list[tuple[float, str, str]] = []  # (score, digit, label)
    full_text = "\n".join(rows)

    if re.search(r"Do\s+you\s+wish\s+to\s+use\s+your\s+mouse|Do\s+you\s+want\s+color\s*\(Y/N\)", full_text, re.IGNORECASE):
        return "y", "yes_opt:y"
    if re.search(r"Continue\?\s*\(Y/N\)|Do\s+you\s+want\s+to\s+continue", full_text, re.IGNORECASE):
        return "y", "continue:y"
    if re.search(
        r"Press\s+RETURN\s+to\s+confirm|Press\s+ENTER\s+to\s+confirm|ENTER\s+to\s+validate"
        r"|Which\s+drive\s+would\s+you\s+like|Which\s+subdirectory\s+should\s+we\s+use"
        r"|PATH\s+OF\s+SYSTEM\s+FILES",
        full_text,
        re.IGNORECASE,
    ):
        return "ret", "confirm:ret"
    if re.search(
        r"Would\s+you\s+like\s+to\s+change\s+(?:these\s+options|this)\??|Activate\s+Christmas"
        r"|Do\s+you\s+want\s+to\s+transfer\s+a\s+character",
        full_text,
        re.IGNORECASE,
    ):
        return "n", "no_opt:n"
    # Inline EGA/VGA adapter & sound selectors (Neverwinter Nights, World Class Leader Board)
    m_ega = re.search(r"[\[\(]([1-9])[\]\)]\s*EGA(?:/VGA)?\b", full_text, re.IGNORECASE)
    if m_ega and "Press " not in full_text:
        return m_ega.group(1), f"ega_vga:{m_ega.group(1)}"
    if re.search(r"SOUND\s+TYPE.*\[1\]\s*PC|Music\s*\(\[1\]\s*On", full_text, re.IGNORECASE):
        return "1", "sound_pc:1"
    # Mega lo Mania control menu (M=Microsoft Mouse, then <CR> to start)
    if "AMSTRAD MOUSE" in full_text.upper() and "PLEASE CHOOSE" in full_text.upper():
        if "*M)" in full_text.upper():
            return "ret", "mlm_start:ret"
        return "m", "mouse:m"

    # Parse numbered menu options BEFORE checking generic "enable cheats" Y/N prompts
    # (e.g. Prince of Persia has "Press 4 to Enable Cheats" inside a 1-5 game menu).
    for raw in rows:
        ln = raw.strip().strip("\u2502\u2551\u2591\u2592\u2593\u2588\u258c\u2590\u2580\u2584| ").strip()
        if not ln:
            continue
        m = MENU_OPTION_RE.search(ln)
        if not m:
            # Also match box-drawn menus like "│ 1 │ Play MEAN STREETS │"
            bm = re.search(r"[\xB3|]\s*([1-9])\s*[\xB3|]\s*([^\xB3|\r\n]{3,})", ln)
            if not bm:
                continue
            digit = bm.group(1)
            label = bm.group(2).strip()
        else:
            digit = m.group(1) or m.group(3)
            label = (m.group(2) or m.group(4) or "").strip()
        low = label.lower()

        score: float = 0.0
        if any(
            k in low
            for k in (
                "quit", "exit", "return to prev", "return to dos", "return to main",
                "readme", "manual", "setup", "config", "transfer", "hacked",
                "information", "instructions", "about ", "printing", "hints",
                "update info", "hard disk install", "playing from floppy",
            )
        ):
            score -= 100
        if any(
            k in low
            for k in (
                "movie", "slideshow", "comic", "intro", "demo", "cheat",
                "fix save", "network", "multiplayer", "host", "join", "notes",
                "listing", "editor", "level editor",
            )
        ):
            score -= 40
        if "play the game" in low or low.startswith("play "):
            score += 35
        if "cd music" in low or "cd audio" in low:
            score += 22
        if any(k in low for k in ("soundblaster", "sound blaster", "sb16", "sb pro", "sbpro", "sb ", "adlib", "ad-lib")):
            score += 20
        if "cd" in re.findall(r"[a-z0-9]+", low) and "movie" not in low and "intro" not in low:
            score += (-6 if prefer_floppy else 4)
        if prefer_floppy and "floppy" in low:
            score += 10
        if "vga" in low or "svga" in low:
            score += 4
        if "ega" in low:
            score += 3
        if "cga" in low and "ega" not in low and "vga" not in low:
            score -= 5
        if "enhanced" in low:
            score += 2
        if any(
            k in low
            for k in (
                "mt-32", "mt32", "roland", "sound canvas", "sc-55", "sc55",
                "gravis", "gus", "tandy", "pc speaker", "game blaster", "cms",
                "disney", "covox", "no sound",
            )
        ):
            score -= 10
        # Slight tie-breaker preferring earlier options
        score -= int(digit) * 0.1
        options.append((score, digit, label))

    if options:
        options.sort(key=lambda t: t[0], reverse=True)
        best_score, best_digit, best_label = options[0]
        if best_score > -50:
            return best_digit, f"menu:{best_digit} ({best_label[:40]})"

    if re.search(r"enable\s+cheats", full_text, re.IGNORECASE):
        return "n", "no_cheats:n"

    if PAUSE_PROMPT_RE.search(full_text) or re.search(r"\bPLEASE\s+SELECT\b", full_text, re.IGNORECASE):
        # If there's a "Please Choose:" / "PLEASE SELECT" without matched lines, send '1'; otherwise Space
        if re.search(r"Please\s+(?:Choose|Select)\s*:?", full_text, re.IGNORECASE):
            return "1", "choose:1"
        return "spc", "pause:spc"

    return None, ""


def list_vhd_games(vhd_path: pathlib.Path) -> list[str]:
    """List game directory names under C:\\GAMES inside a MiSTer FAT32 VHD."""
    out = subprocess.check_output(
        [str(MDIR_BIN), "-b", "-i", f"{vhd_path}@@1048576", "::GAMES"],
        text=True,
        errors="replace",
    )
    games = []
    for ln in out.splitlines():
        s = ln.strip()
        if s.endswith("/"):
            name = s.rstrip("/").split("/")[-1]
            if name:
                games.append(name)
    return sorted(games, key=str.lower)


def read_png_info(path: pathlib.Path) -> dict[str, Any]:
    """Read PNG dimensions and non-black pixel ratio."""
    info: dict[str, Any] = {"width": 0, "height": 0, "nonblack_pct": 0.0, "unique_colors": 0}
    if not path.is_file():
        return info
    data = path.read_bytes()
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        info["width"] = int.from_bytes(data[16:20], "big")
        info["height"] = int.from_bytes(data[20:24], "big")
    try:
        from PIL import Image

        with Image.open(path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            info["width"] = w
            info["height"] = h
            resample = getattr(getattr(Image, "Resampling", Image), "NEAREST")
            small = rgb.resize((80, 50), resample=resample)
            if hasattr(small, "get_flattened_data"):
                px = list(small.get_flattened_data())
            else:
                px = list(small.getdata())
            nonblack = sum(1 for r, g, b in px if r > 12 or g > 12 or b > 12)
            info["nonblack_pct"] = round(100.0 * nonblack / max(1, len(px)), 1)
            info["unique_colors"] = len(set(px))
    except Exception:
        pass
    return info


class QmpVm:
    """Thin QMP controller over stdio for our custom qemu-system-i386 binary."""

    def __init__(
        self,
        vhd_path: pathlib.Path,
        pack_dir: pathlib.Path,
        work_dir: pathlib.Path,
        interactive: bool = False,
        cpu: str = DEFAULT_CPU,
        ram_mb: int = 64,
        icount: int | None = None,
        vga: str = DEFAULT_VGA,
        boot_profile: int = 1,
    ) -> None:
        self.vhd_path = vhd_path.resolve()
        self.pack_dir = pack_dir.resolve()
        self.work_dir = work_dir.resolve()
        self.interactive = interactive
        self.cpu = cpu
        self.ram_mb = ram_mb
        self.icount = icount
        self.vga = vga
        self.boot_profile = boot_profile
        self.overlay_path = self.work_dir / "overlay.qcow2"
        self.imgset_log_path = self.work_dir / "imgset.jsonl"
        self.stderr_log_path = self.work_dir / "qemu_stderr.log"
        self.stderr_fh: Any = None
        self.proc: subprocess.Popen[str] | None = None

    def start(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        for f in (self.overlay_path, self.imgset_log_path, self.stderr_log_path):
            if f.exists():
                f.unlink()

        # Detect VPC VHD footer vs raw disk image
        backing_fmt = "raw"
        try:
            with open(self.vhd_path, "rb") as _vf:
                _vf.seek(-512, os.SEEK_END)
                if _vf.read(8) == b"conectix":
                    backing_fmt = "vpc"
        except OSError:
            pass

        subprocess.check_call(
            [
                str(QEMU_IMG),
                "create",
                "-q",
                "-f",
                "qcow2",
                "-b",
                str(self.vhd_path),
                "-F",
                backing_fmt,
                str(self.overlay_path),
            ]
        )

        env = os.environ.copy()
        env["MISTER_AO486_HOME"] = str(self.pack_dir)
        env["MISTER_IMGSET_LOG"] = str(self.imgset_log_path)
        env.setdefault("HOME", str(self.work_dir))

        cmd = [
            str(QEMU_BIN),
            "-M",
            "pc,pcspk-audiodev=snd0",
            "-cpu",
            self.cpu,
            "-m",
            str(self.ram_mb),
            "-drive",
            f"file={self.overlay_path},format=qcow2,if=ide,index=0,media=disk,backing.file.locking=off",
            "-drive",
            "if=ide,index=2,media=cdrom",
            "-drive",
            "if=ide,index=3,media=cdrom",
            "-drive",
            "if=floppy,index=0",
            "-drive",
            "if=floppy,index=1",
            "-serial",
            "none",
            "-parallel",
            "none",
        ]
        if self.vga in ("s3", "s3-vision864", "s3-trio64", "et4000", "et4000ax"):
            if self.vga in ("et4000", "et4000ax"):
                vga_dev = "et4000ax"
            elif self.vga in ("s3", "s3-vision864"):
                vga_dev = "s3-vision864"
            else:
                vga_dev = "s3-trio64"
            cmd += ["-L", str(SANDBOX_ROOT / "roms")]
            if pathlib.Path("/opt/homebrew/share/qemu").is_dir():
                cmd += ["-L", "/opt/homebrew/share/qemu"]
            cmd += ["-vga", "none", "-device", vga_dev]
        else:
            cmd += ["-vga", self.vga]
            if self.vga.startswith("std") and VGABIOS_ROM.is_file():
                cmd += ["-global", f"VGA.romfile={VGABIOS_ROM}"]
        if self.icount is not None:
            cmd += ["-icount", f"shift={self.icount}"]
        if self.interactive:
            cmd += [
                "-audiodev",
                "coreaudio,id=snd0",
                "-device",
                "sb16,irq=7,dma=1,dma16=5,audiodev=snd0",
                "-device",
                "adlib,audiodev=snd0",
                "-device",
                "mister-mpu401",
                "-device",
                "mister-joystick",
                "-device",
                "mister-sysctl",
                "-display",
                "cocoa,zoom-to-fit=on",
            ]
            self.proc = subprocess.Popen(cmd, env=env)
            return

        cmd += [
            "-audiodev",
            "none,id=snd0",
            "-device",
            "sb16,irq=7,dma=1,dma16=5,audiodev=snd0",
            "-device",
            "adlib,audiodev=snd0",
            "-device",
            "mister-mpu401",
            "-device",
            "mister-joystick",
            "-device",
            "mister-sysctl",
            "-display",
            "none",
            "-qmp",
            "stdio",
        ]

        self.stderr_fh = open(self.stderr_log_path, "w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr_fh,
            text=True,
            bufsize=1,
        )
        greeting = self._recv()
        if not greeting or "QMP" not in greeting:
            raise RuntimeError(f"Unexpected QMP greeting: {greeting}")
        self.qmp("qmp_capabilities")

    def _recv(self) -> dict[str, Any] | None:
        assert self.proc and self.proc.stdout
        line = self.proc.stdout.readline()
        if not line:
            return None
        return json.loads(line)

    def qmp(self, execute: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self.proc and self.proc.stdin
        payload: dict[str, Any] = {"execute": execute}
        if arguments is not None:
            payload["arguments"] = arguments
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        while True:
            msg = self._recv()
            if msg is None:
                raise RuntimeError(f"QEMU closed QMP during {execute}")
            if "return" in msg:
                return msg["return"]
            if "error" in msg:
                raise RuntimeError(f"QMP error on {execute}: {msg['error']}")

    def hmp(self, command_line: str) -> str:
        return str(self.qmp("human-monitor-command", {"command-line": command_line}))

    def send_keys(self, keys: list[str], hold_ms: int = 35) -> None:
        key_objs = [{"type": "qcode", "data": k} for k in keys]
        self.qmp("send-key", {"keys": key_objs, "hold-time": hold_ms})

    def send_mouse_click(self) -> None:
        try:
            self.qmp("input-send-event", {"events": [{"type": "btn", "data": {"down": True, "button": "left"}}]})
            time.sleep(0.08)
            self.qmp("input-send-event", {"events": [{"type": "btn", "data": {"down": False, "button": "left"}}]})
        except Exception:
            pass

    def type_text(self, text: str, delay: float = 0.055) -> None:
        for ch in text:
            if ch not in _CHAR_TO_QKEY:
                continue
            qcode, shift = _CHAR_TO_QKEY[ch]
            keys = ["shift", qcode] if shift else [qcode]
            self.send_keys(keys, hold_ms=35)
            time.sleep(delay)

    def read_vga_text(self) -> list[str]:
        """Read the 80x25 VGA text buffer at physical address 0xB8000 (falling back to page 1 at 0xB9000)."""
        tmp_bin = self.work_dir / "vga_text.bin"
        for base in (0xB8000, 0xB9000, 0xB0000):
            self.qmp(
                "pmemsave",
                {"val": base, "size": 4000, "filename": str(tmp_bin)},
            )
            buf = tmp_bin.read_bytes()
            rows = []
            for row in range(25):
                chars = bytes(buf[row * 160 + col * 2] for col in range(80)).decode(
                    "cp437", errors="replace"
                )
                rows.append(chars.rstrip())
            if any(r.strip() for r in rows):
                return rows
        return [""] * 25

    def screendump(self, out_png: pathlib.Path) -> dict[str, Any]:
        self.qmp("screendump", {"filename": str(out_png), "format": "png"})
        return read_png_info(out_png)

    def read_imgset_events(self, start_line: int = 0) -> list[dict[str, Any]]:
        if not self.imgset_log_path.is_file():
            return []
        lines = self.imgset_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        out = []
        for ln in lines[start_line:]:
            ln = ln.strip()
            if not ln:
                continue
            try:
                out.append(json.loads(ln))
            except Exception:
                pass
        return out

    def count_imgset_lines(self) -> int:
        if not self.imgset_log_path.is_file():
            return 0
        return len(self.imgset_log_path.read_text(encoding="utf-8", errors="replace").splitlines())

    def boot_to_dos_prompt(self, timeout_s: float = 35.0) -> list[str]:
        """Boot MS-DOS 7.1 directly into default profile 1 (EMM386 + XCDROM + SHSUCDX + DOSLFNM + CTMOUSE) at C:\\>."""
        deadline = time.time() + timeout_s
        sent_enter = False

        while time.time() < deadline:
            rows = self.read_vga_text()
            text = "\n".join(rows)

            if not sent_enter and "EMM386:" in text and "Enter a choice:" in text:
                prof_key = str(self.boot_profile) if self.boot_profile in (1, 2, 3, 4) else "1"
                self.send_keys([prof_key], hold_ms=50)
                time.sleep(0.15)
                self.send_keys(["ret"], hold_ms=50)
                sent_enter = True
                time.sleep(2.5)
                continue

            if (
                "EMM386:" not in text
                and "Starting Windows 95" not in text
                and "bypassing your startup files" not in text
                and any(re.match(r"^[A-Z]:\\[^>]*>\s*$", r.strip()) for r in rows)
            ):
                # Wait briefly for prompt to settle; never leave stray input in the snapshot
                time.sleep(0.5)
                self.type_text("cls\n", delay=0.06)
                for _ in range(15):
                    time.sleep(0.2)
                    clean_rows = [r.strip() for r in self.read_vga_text() if r.strip()]
                    if clean_rows == ["C:\\>"]:
                        return self.read_vga_text()
                return self.read_vga_text()

            time.sleep(0.4)

        raise TimeoutError(
            "Timed out waiting for EMM386 DOS prompt:\n" + "\n".join(self.read_vga_text())
        )

    def save_snapshot(self, name: str = "dos_ready") -> None:
        out = self.hmp(f"savevm {name}")
        if "Error" in out:
            raise RuntimeError(f"savevm {name} failed: {out}")

    def load_snapshot(self, name: str = "dos_ready") -> None:
        # Eject any removable CD/floppy media first so writable floppies never block loadvm
        for dev in ("ide1-cd0", "ide1-cd1", "floppy0", "floppy1"):
            try:
                self.qmp("eject", {"device": dev, "force": True})
            except Exception:
                pass
        out = self.hmp(f"loadvm {name}")
        if "Error" in out:
            raise RuntimeError(f"loadvm {name} failed: {out}")
        time.sleep(0.45)

    def close(self) -> None:
        if self.stderr_fh:
            try:
                self.stderr_fh.close()
            except Exception:
                pass
            self.stderr_fh = None
        if not self.proc:
            return
        if self.interactive:
            self.proc.wait()
            self.proc = None
            return
        try:
            self.qmp("quit")
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        self.proc = None


def test_single_game(
    vm: QmpVm,
    game_folder: str,
    out_dir: pathlib.Path,
    launch_wait_s: float = 18.0,
    go_batch: str | None = None,
    prefer_floppy: bool = False,
) -> dict[str, Any]:
    """Restore clean DOS snapshot, run C:\\GAMES\\<game>\\AUTORUN.BAT, handle menus, capture live game screenshot."""
    vm.load_snapshot("dos_ready")
    start_evt_idx = vm.count_imgset_lines()
    t0 = time.time()

    # Step 1: Launch via short pre-staged C:\GO\Gnnn stub (11 chars -> zero PS/2 buffer overflow)
    if go_batch:
        vm.type_text(f"{go_batch}\n", delay=0.055)
        time.sleep(0.8)
        rows_chk = [r.strip() for r in vm.read_vga_text() if r.strip()]
        if rows_chk == ["C:\\>"]:
            raise RuntimeError("PS/2 keyboard did not echo after loadvm")
    else:
        cd_cmd = f'CD "C:\\GAMES\\{game_folder}"\n'
        vm.type_text(cd_cmd, delay=0.055)
        time.sleep(0.7)
        vm.type_text("CALL AUTORUN.BAT\n", delay=0.055)

    menu_actions: list[str] = []
    seen_errors: list[str] = []
    entered_graphics = False
    last_screen_info: dict[str, Any] = {}
    last_rows: list[str] = []
    last_menu_sig = ""
    gfx_since: float | None = None
    extended_slow_loader = False
    dark_taps = 0
    ansi_splash_tapped = False

    slug = re.sub(r"[^a-zA-Z0-9]+", "_", game_folder).strip("_")[:56]
    shot_path = out_dir / f"{slug}.png"

    deadline = time.time() + launch_wait_s
    while time.time() < deadline:
        time.sleep(1.0)
        last_screen_info = vm.screendump(shot_path)
        w, h = last_screen_info.get("width", 0), last_screen_info.get("height", 0)
        lit = last_screen_info.get("nonblack_pct", 0.0)
        ucol = last_screen_info.get("unique_colors", 0)

        # Standard VGA text mode 03h is 720x400; anything else (640x400, 320x200, 640x480, etc.) is graphics
        if (w, h) != (720, 400) and w > 0 and h > 0:
            if not entered_graphics:
                entered_graphics = True
                gfx_since = time.time()
                # Give intro/title/FMV up to 22s to load and fade in (e.g. TIM 2, The Horde)
                deadline = max(deadline, time.time() + 22.0)
            assert gfx_since is not None
            gfx_age = time.time() - gfx_since
            if gfx_age >= 3.0 and (
                (lit >= 3.0 and ucol >= 4)
                or (gfx_age >= 6.0 and lit >= 0.2 and ucol >= 8)
                or (gfx_age >= 6.0 and lit >= 60.0 and ucol >= 2)
            ):
                break
            # Let FMV / slow loaders fade in undisturbed first; for 2-color graphics prompts
            # (Boston Bomb Club / Storm Master 'F2'=VGA, 4x4 Offroad '3'=EGA, Below the Root 'k'=Keyboard,
            # Ween / Coktel Vision mouse click + 'esc'), nudge gently.
            if lit < 3.0 or ucol <= 2:
                if dark_taps == 0 and gfx_age >= 6.0:
                    if lit < 1.0 and ucol == 2:
                        vm.send_keys(["f2"], hold_ms=65)
                    else:
                        vm.send_mouse_click()
                        vm.send_keys(["esc"], hold_ms=55)
                    dark_taps = 1
                elif dark_taps == 1 and gfx_age >= 10.0:
                    vm.send_mouse_click()
                    vm.send_keys(["3" if lit >= 1.5 and ucol <= 2 else "spc"], hold_ms=55)
                    dark_taps = 2
                elif dark_taps == 2 and gfx_age >= 14.0:
                    vm.send_mouse_click()
                    vm.send_keys(["k" if lit >= 1.5 and ucol <= 2 else "ret"], hold_ms=55)
                    dark_taps = 3
                elif dark_taps == 3 and gfx_age >= 18.0:
                    vm.send_keys(["ret"], hold_ms=55)
                    dark_taps = 4
            if gfx_age >= 24.0:
                break
            continue

        last_rows = vm.read_vga_text()
        screen_txt = "\n".join(last_rows)

        # Give DOS/4GW protected-mode & heavy CD loaders (Descent, C&C, etc.) extra time
        if not extended_slow_loader and (
            "DOS/4GW" in screen_txt or (lit == 0.0 and time.time() - t0 >= 3.5)
        ):
            extended_slow_loader = True
            deadline = max(deadline, time.time() + 26.0)

        # Check for DOS / mount / memory errors
        for m in DOS_ERROR_RE.finditer(screen_txt):
            err = m.group(0)
            if err not in seen_errors:
                seen_errors.append(err)

        # Check if AUTORUN finished and returned to prompt (only after >= 5s and not on bare pre-command prompt)
        nonempty = [r.strip() for r in last_rows if r.strip()]
        if (
            time.time() - t0 >= 5.0
            and len(nonempty) >= 2
            and re.match(r"^[A-Z]:\\.*>$", nonempty[-1])
            and "CALL AUTORUN.BAT" not in nonempty[-1].upper()
            and not any(re.search(r"JChoice\s+V", r, re.I) for r in nonempty[-3:])
        ):
            break

        # Detect and answer sound / version / JChoice menus
        if len(menu_actions) < 10:
            qkey, reason = pick_menu_key(last_rows, prefer_floppy=prefer_floppy)
            # Strip live HH:MM:SS clock in JChoice V0.98 status bar so ticks don't spam keys
            stable_txt = re.sub(r"\b\d{2}:\d{2}:\d{2}\b", "00:00:00", screen_txt)
            sig = f"{qkey}:{hash(stable_txt)}"
            if qkey and sig != last_menu_sig:
                vm.send_keys([qkey], hold_ms=65)
                menu_actions.append(reason)
                last_menu_sig = sig
                deadline = max(deadline, time.time() + 14.0)
                continue

        # Advance past full-screen ANSI/text startup splashes (Commander Keen 4/5/6/Dreams, Jill 1/2/3)
        if (
            not ansi_splash_tapped
            and lit >= 50.0
            and time.time() - t0 >= 4.0
            and not re.search(r"JChoice\s+V", screen_txt, re.I)
            and not (nonempty and re.match(r"^[A-Z]:\\.*>$", nonempty[-1]))
        ):
            vm.send_keys(["spc"], hold_ms=55)
            time.sleep(0.25)
            vm.send_keys(["ret"], hold_ms=55)
            ansi_splash_tapped = True
            deadline = max(deadline, time.time() + 10.0)

    events = vm.read_imgset_events(start_evt_idx)
    mounted = [e for e in events if e.get("status") == "mounted"]
    imgset_errors = [e for e in events if e.get("status") in ("error", "no_device")]

    # Filter out benign pre-launch warnings (e.g. "del resource.cfg" -> File not found,
    # or pre-launch SAGA/UniVBE "Unable to ..." probe) when the game genuinely launched
    # into rich VGA graphics!
    benign_only = (
        entered_graphics
        and not imgset_errors
        and (
            (
                (last_screen_info.get("nonblack_pct", 0.0) >= 0.5 or last_screen_info.get("unique_colors", 0) >= 4)
                and all(e.lower() == "file not found" for e in seen_errors)
            )
            or (
                last_screen_info.get("nonblack_pct", 0.0) >= 10.0
                and last_screen_info.get("unique_colors", 0) >= 16
                and not any(
                    any(fatal in e.lower() for fatal in ("bad command", "invalid directory", "divide", "fatal", "protection", "runtime error", "out of memory", "insufficient", "not enough", "cd-rom", "insert"))
                    for e in seen_errors
                )
            )
        )
    )

    nonempty_tail = [r.strip() for r in last_rows if r.strip()][-6:]
    back_at_prompt = bool(nonempty_tail) and bool(re.match(r"^[A-Z]:\\.*>$", nonempty_tail[-1]))

    if imgset_errors or (seen_errors and not benign_only):
        verdict = "FAIL"
    elif entered_graphics:
        lit_final = last_screen_info.get("nonblack_pct", 0.0)
        ucol_final = last_screen_info.get("unique_colors", 0)
        if lit_final < 0.2 or (lit_final < 1.0 and ucol_final < 8):
            verdict = "FAIL_BLACK_SCREEN"
        elif ucol_final <= 2 and lit_final < 25.0:
            verdict = "FAIL_MONO_GFX_CRASH"
        else:
            verdict = "PASS_GFX"
    elif back_at_prompt:
        verdict = "FAIL_RETURNED_TO_PROMPT"
    elif last_screen_info.get("nonblack_pct", 0.0) < 1.0:
        full_txt_final = "\n".join(last_rows)
        if re.search(r"On page \d+ of the manual|manual.*paragraph titled|type the \d+(?:st|nd|rd|th) word", full_txt_final, re.I):
            verdict = "PASS_MANUAL_PROMPT"
        else:
            verdict = "FAIL_BLACK_SCREEN"
    else:
        full_txt_final = "\n".join(last_rows)
        if re.search(r"\b(?:Score:|Moves:|Infocom|West of House|Interactive Fiction|I beg your pardon)\b", full_txt_final, re.I):
            verdict = "PASS_TEXT"
        elif re.search(r"On page \d+ of the manual|manual.*paragraph titled|type the \d+(?:st|nd|rd|th) word", full_txt_final, re.I):
            verdict = "PASS_MANUAL_PROMPT"
        else:
            verdict = "FAIL_STUCK_TEXT"

    return {
        "game": game_folder,
        "verdict": verdict,
        "elapsed_s": round(time.time() - t0, 1),
        "entered_graphics": entered_graphics,
        "video_mode": f"{last_screen_info.get('width', 0)}x{last_screen_info.get('height', 0)}",
        "nonblack_pct": last_screen_info.get("nonblack_pct", 0.0),
        "unique_colors": last_screen_info.get("unique_colors", 0),
        "menu_actions": menu_actions,
        "imgset_events": events,
        "mounted_count": len(mounted),
        "dos_errors": [] if benign_only else seen_errors,
        "benign_warnings": seen_errors if benign_only else [],
        "screenshot": str(shot_path),
        "vga_text_tail": nonempty_tail,
        "hardware_profile": f"cpu={vm.cpu} vga={vm.vga} ram={vm.ram_mb}m boot={vm.boot_profile}" + (f" icount={vm.icount}" if vm.icount is not None else ""),
    }


def _worker_run(
    worker_id: int,
    vhd: pathlib.Path,
    pack_dir: pathlib.Path,
    out_dir: pathlib.Path,
    games_slice: list[tuple[int, str]],
    total_games: int,
    wait_s: float,
    print_lock: threading.Lock,
    go_map: dict[str, str] | None = None,
    icount: int | None = None,
    cpu: str = DEFAULT_CPU,
    vga: str = DEFAULT_VGA,
    ram_mb: int = 64,
    boot_profile: int = 1,
    prefer_floppy: bool = False,
) -> list[dict[str, Any]]:
    work_dir = pathlib.Path(tempfile.mkdtemp(prefix=f"ao486-w{worker_id}-"))
    vm = QmpVm(vhd, pack_dir, work_dir, interactive=False, cpu=cpu, ram_mb=ram_mb, icount=icount, vga=vga, boot_profile=boot_profile)
    results: list[dict[str, Any]] = []
    try:
        vm.start()
        vm.boot_to_dos_prompt(timeout_s=65.0 if icount is not None else 35.0)
        vm.save_snapshot("dos_ready")
        with print_lock:
            print(f"[worker {worker_id}] DOS snapshot ready (boot={boot_profile} icount={icount} vga={vga}); testing {len(games_slice)} game(s)...", flush=True)

        for idx, g in games_slice:
            go_batch = (go_map or {}).get(g)
            res = None
            for attempt in range(2):
                try:
                    res = test_single_game(vm, g, out_dir, launch_wait_s=wait_s, go_batch=go_batch, prefer_floppy=prefer_floppy)
                    break
                except Exception as exc:
                    # Restart VM cleanly if QEMU crashed or PS/2 keyboard wedged after loadvm
                    vm.close()
                    vm = QmpVm(vhd, pack_dir, work_dir, interactive=False, cpu=cpu, ram_mb=ram_mb, icount=icount, vga=vga, boot_profile=boot_profile)
                    vm.start()
                    vm.boot_to_dos_prompt(timeout_s=65.0 if icount is not None else 35.0)
                    vm.save_snapshot("dos_ready")
                    if attempt == 1:
                        res = {
                            "game": g,
                            "verdict": "FAIL_VM_ERROR",
                            "elapsed_s": 0.0,
                            "entered_graphics": False,
                            "video_mode": "0x0",
                            "nonblack_pct": 0.0,
                            "unique_colors": 0,
                            "menu_actions": [],
                            "imgset_events": [],
                            "mounted_count": 0,
                            "dos_errors": [str(exc)[:200]],
                            "benign_warnings": [],
                            "screenshot": "",
                            "vga_text_tail": [],
                        }
            assert res is not None

            results.append(res)
            m_str = ", ".join(
                f"{e['dev']}:{pathlib.Path(e['host']).name}({e['driver']})"
                for e in res["imgset_events"]
                if e.get("status") == "mounted"
            )
            with print_lock:
                print(
                    f"[{idx:3d}/{total_games}] {res['verdict']:<23} | {g} "
                    f"| {res['video_mode']} ({res['nonblack_pct']}%/{res['unique_colors']}c) "
                    f"| menus={len(res['menu_actions'])} | mounts=[{m_str}]"
                    + (f" | ERR={res['dos_errors']}" if res["dos_errors"] else ""),
                    flush=True,
                )
    finally:
        vm.close()
        shutil.rmtree(work_dir, ignore_errors=True)
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description="MiSTer AO486 QEMU Sandbox & Automated Game Tester")
    ap.add_argument("--vhd", required=True, help="Path to MiSTer AO486 .vhd")
    ap.add_argument(
        "--pack-dir",
        default="",
        help="AO486 home directory containing cd/ and floppy/ (defaults to VHD's parent dir)",
    )
    ap.add_argument("--interactive", action="store_true", help="Launch interactive Cocoa GUI window")
    ap.add_argument("--games", nargs="*", help="Specific C:\\GAMES folder name(s) to test")
    ap.add_argument("--all", action="store_true", help="Test all games inside the VHD")
    ap.add_argument("--workers", type=int, default=1, help="Number of parallel QEMU sandbox workers")
    ap.add_argument("--out", default="/tmp/ao486-sandbox-report", help="Output report & screenshots dir")
    ap.add_argument("--wait", type=float, default=15.0, help="Base seconds to wait per game launch")
    ap.add_argument("--icount", type=int, default=None, help="Optional QEMU -icount shift=N for 486-speed-sensitive games")
    ap.add_argument("--cpu", default=DEFAULT_CPU, help=f"QEMU CPU model (default: {DEFAULT_CPU})")
    ap.add_argument("--vga", default=DEFAULT_VGA, help=f"QEMU -vga option (default: {DEFAULT_VGA})")
    ap.add_argument("--ram", type=int, default=64, help="Guest RAM in MB (default: 64, matches z486 OSD)")
    ap.add_argument("--boot-profile", type=int, default=1, choices=[1, 2, 3, 4], help="CONFIG.SYS boot menu choice (1=EMM386, 2=EXTENDED/No-EMM386, 3=CLEAN, 4=QEMM)")
    ap.add_argument("--strict", action="store_true", help="Disable automatic hardware fallback retries (icount/CPUID/cirrus/no-emm386)")
    ap.add_argument("--verify-cd", default="", help="Quick IMGSET + CHKDRV + DIR D: check path")
    args = ap.parse_args()

    vhd = pathlib.Path(args.vhd).resolve()
    pack_dir = pathlib.Path(args.pack_dir).resolve() if args.pack_dir else vhd.parent
    out_dir = pathlib.Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if not QEMU_BIN.is_file():
        print(f"ERROR: Custom QEMU binary missing at {QEMU_BIN}", file=sys.stderr)
        return 1

    if args.interactive:
        work_dir = pathlib.Path(tempfile.mkdtemp(prefix="ao486-gui-"))
        vm = QmpVm(
            vhd,
            pack_dir,
            work_dir,
            interactive=True,
            cpu=args.cpu,
            ram_mb=args.ram,
            icount=args.icount,
            vga=args.vga,
        )
        try:
            vm.start()
            print(f"Interactive MiSTer AO486 sandbox running (MISTER_AO486_HOME={pack_dir})")
            vm.close()
            return 0
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    if args.verify_cd:
        work_dir = pathlib.Path(tempfile.mkdtemp(prefix="ao486-cd-"))
        vm = QmpVm(vhd, pack_dir, work_dir, interactive=False)
        try:
            vm.start()
            vm.boot_to_dos_prompt()
            idx = vm.count_imgset_lines()
            vm.type_text(f'C:\\DRIVERS\\IMGSET.EXE ide10 "{args.verify_cd}"\n')
            time.sleep(1.5)
            vm.type_text("C:\\DRIVERS\\CHKDRV.EXE D\nDIR D:\\ /W\n")
            time.sleep(2.5)
            print("=== IMGSET Events ===")
            for ev in vm.read_imgset_events(idx):
                print(" ", ev)
            print("=== DOS Screen ===")
            for r in vm.read_vga_text():
                if r.strip():
                    print(" ", r)
            return 0
        finally:
            vm.close()
            shutil.rmtree(work_dir, ignore_errors=True)

    games = list_vhd_games(vhd) if args.all else (args.games or [])
    if not games:
        print("No games specified. Pass --games ... or --all or --verify-cd ... or --interactive.")
        return 0

    t_start = time.time()
    # Create one disposable zero-copy APFS CoW backing clone (same filesystem as VHD!)
    # so all workers boot directly into EMM386 at C:\> without touching the real VHD.
    clone_dir = pathlib.Path(tempfile.mkdtemp(prefix=".ao486-cow-", dir=str(vhd.parent)))
    try:
        backing_vhd, go_map = prepare_direct_dos_backing(vhd, clone_dir, games=games)
        workers = max(1, min(args.workers, len(games)))
        indexed = list(enumerate(games, 1))
        slices: list[list[tuple[int, str]]] = [[] for _ in range(workers)]
        for pos, item in enumerate(indexed):
            slices[pos % workers].append(item)

        print_lock = threading.Lock()

        def _run_batch(batch_games: list[str], w_count: int, wait_s: float, icount: int | None, cpu: str, vga: str, ram_mb: int, boot_profile: int, base_wid: int = 0, prefer_floppy: bool = False) -> list[dict[str, Any]]:
            w = max(1, min(w_count, len(batch_games)))
            idxed = list(enumerate(batch_games, 1))
            sls: list[list[tuple[int, str]]] = [[] for _ in range(w)]
            for pos, item in enumerate(idxed):
                sls[pos % w].append(item)
            if w == 1:
                return _worker_run(base_wid, backing_vhd, pack_dir, out_dir, sls[0], len(batch_games), wait_s, print_lock, go_map, icount, cpu, vga, ram_mb, boot_profile, prefer_floppy)
            out_res: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=w) as pool:
                futs = [
                    pool.submit(_worker_run, base_wid + wid, backing_vhd, pack_dir, out_dir, sl, len(batch_games), wait_s, print_lock, go_map, icount, cpu, vga, ram_mb, boot_profile, prefer_floppy)
                    for wid, sl in enumerate(sls)
                ]
                for fut in as_completed(futs):
                    out_res.extend(fut.result())
            return out_res

        all_results: list[dict[str, Any]] = _run_batch(games, workers, args.wait, args.icount, args.cpu, args.vga, args.ram, args.boot_profile, base_wid=0)

        # Optional smart hardware fallback pass for speed-sensitive / CPUID / SVGA / No-EMM386 edge cases
        if not args.strict:
            by_game = {r["game"]: r for r in all_results}
            PASS_VERDICTS = ("PASS_GFX", "PASS_TEXT", "PASS_MANUAL_PROMPT")
            # 1) Speed-sensitive 486 games (Sierra SCI audio init, LucasArts, Divide overflow, Runtime error 200 -> 486DX-66 icount=4)
            speed_fails = [
                g for g, r in by_game.items()
                if r["verdict"] not in PASS_VERDICTS
                and (
                    r["verdict"] in ("FAIL_MONO_GFX_CRASH", "FAIL_BLACK_SCREEN", "FAIL_RETURNED_TO_PROMPT")
                    or any(
                        any(k in e.lower() for k in ("divide", "runtime error 200", "unable to initialize", "dsp detect"))
                        for e in r.get("dos_errors", [])
                    )
                    or any(
                        any(k in t.lower() for k in ("divide", "runtime error 200", "unable to initialize", "dsp detect"))
                        for t in r.get("vga_text_tail", [])
                    )
                )
            ]
            if speed_fails and args.icount is None:
                print(f"\n[auto-retry:icount4] Retrying {len(speed_fails)} speed-sensitive game(s) at 486-DX66 speed (--icount 4, workers={workers})...", flush=True)
                retry_res = _run_batch(speed_fails, workers, max(args.wait, 18.0), 4, args.cpu, args.vga, args.ram, args.boot_profile, base_wid=20)
                for r in retry_res:
                    if r["verdict"] in PASS_VERDICTS:
                        by_game[r["game"]] = r

            # 2) Remaining failures: try long-wait (32s for slow DOS-extender loaders like TTDLX),
            #    floppy-fallback (Coktel CD audio), No-EMM386, CLEAN, Cirrus, icount6/8, ram8, CPUID family=5, ram64.
            for pass_i, (label, r_cpu, r_vga, r_icount, r_boot, r_ram, r_workers, r_flop, r_wait) in enumerate([
                ("long-wait", args.cpu, args.vga, args.icount, args.boot_profile, args.ram, workers, False, max(args.wait, 32.0)),
                ("floppy-fallback", args.cpu, args.vga, args.icount, args.boot_profile, args.ram, workers, True, max(args.wait, 18.0)),
                ("no-emm386", args.cpu, args.vga, args.icount, 2, args.ram, workers, False, max(args.wait, 18.0)),
                ("clean-dos", args.cpu, args.vga, args.icount, 3, args.ram, workers, False, max(args.wait, 18.0)),
                ("vga-cirrus", args.cpu, "cirrus", args.icount, args.boot_profile, args.ram, workers, False, max(args.wait, 18.0)),
                ("icount6-386", args.cpu, args.vga, 6, args.boot_profile, args.ram, workers, False, max(args.wait, 18.0)),
                ("icount8-xt", args.cpu, args.vga, 8, args.boot_profile, args.ram, workers, False, max(args.wait, 18.0)),
                ("ram8-ems", args.cpu, args.vga, args.icount, 1, 8, workers, False, max(args.wait, 18.0)),
                ("cpuid-family5", "486,-vme,-pse,family=5,model=4,stepping=3", args.vga, args.icount, args.boot_profile, args.ram, workers, False, max(args.wait, 18.0)),
                ("ram64", args.cpu, args.vga, args.icount, args.boot_profile, 64, workers, False, max(args.wait, 18.0)),
            ]):
                if label == "no-emm386" and args.boot_profile == 2:
                    continue
                if label == "clean-dos" and args.boot_profile == 3:
                    continue
                if label == "ram64" and args.ram >= 64:
                    continue
                rem = [g for g, r in by_game.items() if r["verdict"] not in PASS_VERDICTS]
                if not rem:
                    break
                print(f"\n[auto-retry:{label}] Retrying {len(rem)} remaining game(s) (workers={r_workers})...", flush=True)
                retry_res = _run_batch(rem, r_workers, r_wait, r_icount, r_cpu, r_vga, r_ram, r_boot, base_wid=40 + pass_i * 10, prefer_floppy=r_flop)
                for r in retry_res:
                    if r["verdict"] in PASS_VERDICTS:
                        by_game[r["game"]] = r

            all_results = list(by_game.values())
    finally:
        shutil.rmtree(clone_dir, ignore_errors=True)

    # Sort back into alphabetical game order
    order_map = {g: i for i, g in enumerate(games)}
    all_results.sort(key=lambda r: order_map.get(r["game"], 999999))

    report_json = out_dir / "report.json"
    report_json.write_text(json.dumps(all_results, indent=2), encoding="utf-8")

    # Print summary
    counts: dict[str, int] = {}
    for r in all_results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    elapsed = round(time.time() - t_start, 1)
    print(f"\n=== Completed {len(all_results)} games in {elapsed}s ===")
    for k, v in sorted(counts.items()):
        print(f"  {k}: {v}")
    print(f"Report saved to: {report_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
