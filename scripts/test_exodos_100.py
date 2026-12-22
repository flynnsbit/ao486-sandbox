#!/usr/bin/env python3
r"""100-Game Untouched eXoDOS v6 Direct-ZIP Sandbox Verifier & Diagnostic Harness.

Uses the EXACT compiled C++14 `exodos_container` binary (shared with Main_MiSTer)
to unpack untouched eXoDOS v6 .zip archives + !dos/<short>/dosbox.conf, boots each
game in custom MiSTer z486 QEMU 11.1.4, reads the live 80x25 VGA text buffer at
0xB8000 via QMP pmemsave to:
  1. Automatically navigate interactive `run.bat` / sound / play menus like a human
     (without modifying any game file or archive).
  2. Capture exact DOS error messages / dropped prompts whenever anything fails.
  3. Capture PNG screenshots, audio stats, ATAPI traces, and hypercall logs.
  4. Immediately clean each game's extracted cache dir to keep SSD usage < 3 GB.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import zlib

SANDBOX_ROOT = Path(__file__).resolve().parent.parent
QEMU_BIN = SANDBOX_ROOT / "build" / "qemu-system-i386"
CONTAINER_BIN = SANDBOX_ROOT / "build" / "exodos_container"
BASE_ZIP = SANDBOX_ROOT / "roms" / "exodos_base.zip"
ROMS_DIR = SANDBOX_ROOT / "roms"
EXO_ZIPS_DIR = Path("/Volumes/exodos/eXoDOS/eXo/eXoDOS")
DEFAULT_SUITE = Path(
    "/Users/flynnsbit/.gemini/antigravity/brain/a9907b87-91bb-428d-804d-1c1280cfb48a/scratch/exodos_suite100.json"
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
if Path("/Users/flynnsbit/Projects/ExoDOSConverter/scripts").is_dir():
    sys.path.insert(0, "/Users/flynnsbit/Projects/ExoDOSConverter/scripts")
from win3x_sandbox_tester import (  # type: ignore
    qmp_connect,
    qmp_cmd,
    qmp_send_key,
    _parse_ppm,
    _write_png,
    analyze_wav,
    analyze_atapi_trace,
)

sys.path.insert(0, str(SANDBOX_ROOT / "scripts"))
from test_exodos_zip import prepare_zip, build_qemu_cmd, _frame_stats, _looks_like_text_mode  # type: ignore


def read_vga_text(sock: Any, tmp_bin: Path, addr: int = 0xB8000) -> list[str]:
    """Dump 80x25 VGA/MDA text memory at active display page (BDA 0x044E) via QMP pmemsave."""
    try:
        actual_addr = addr
        if addr == 0xB8000:
            # Check BIOS Data Area 0x044E (2-byte active VGA video page offset, e.g. 0x1000 for Page 1)
            try:
                qmp_cmd(sock, "pmemsave", {"val": 0x044E, "size": 2, "filename": str(tmp_bin)})
                b = tmp_bin.read_bytes()
                if len(b) == 2:
                    page_off = struct.unpack("<H", b)[0]
                    if 0 < page_off <= 0x7000:
                        actual_addr = 0xB8000 + page_off
            except Exception:
                pass
        qmp_cmd(sock, "pmemsave", {"val": actual_addr, "size": 4000, "filename": str(tmp_bin)})
        raw = tmp_bin.read_bytes()
        if len(raw) < 4000:
            return []
        lines: list[str] = []
        non_ascii_glyphs = 0
        for r in range(25):
            chars = []
            base = r * 160
            for c in range(80):
                ch = raw[base + c * 2]
                if 32 <= ch < 127:
                    chars.append(chr(ch))
                elif ch in (0, 9, 255):
                    chars.append(" ")
                else:
                    non_ascii_glyphs += 1
                    chars.append("#")
            lines.append("".join(chars).rstrip())
        # If active page was empty and we checked a non-zero page, fall back to Page 0
        if actual_addr != addr and not _nonempty_lines(lines):
            qmp_cmd(sock, "pmemsave", {"val": addr, "size": 4000, "filename": str(tmp_bin)})
            raw = tmp_bin.read_bytes()
            if len(raw) >= 4000:
                lines = []
                for r in range(25):
                    chars = []
                    base = r * 160
                    for c in range(80):
                        ch = raw[base + c * 2]
                        chars.append(chr(ch) if 32 <= ch < 127 else (" " if ch in (0, 9, 255) else "#"))
                    lines.append("".join(chars).rstrip())
        return lines
    except Exception:
        return []


def _nonempty_lines(lines: list[str]) -> list[str]:
    return [ln.strip() for ln in lines if ln.strip()]


BOOT_INDICATORS = (
    "starting ms-dos",
    "himem is testing",
    "emm386",
    "shsucdx",
    "cutemouse",
    "ultrasound",
    "ultrinit",
    "sound blaster",
    "dos/4gw protected mode",
    "dos/32a",
    "pmode/w",
    "causeway",
    "loading",
    "initializing",
    "decompressing",
    "unpacking",
    "please wait",
    "building",
    "checking",
)

ERROR_PATTERNS = [
    r"runtime error \d+",
    r"out of memory",
    r"insufficient memory",
    r"not enough .*memory",
    r"insufficient .*ems",
    r"bad command or file name",
    r"file not found",
    r"invalid drive specification",
    r"abort, retry, fail",
    r"general failure",
    r"divide overflow",
    r"cannot execute",
    r"cannot load command",
    r"packed file is corrupt",
    r"cd-rom.*not found",
    r"no cd-rom",
    r"insert.*cd",
    r"please insert",
    r"unable to open",
    r"fatal error",
    r"error \d+:",
    r"dos/4gw.*error",
    r"stub exec failed",
    r"unhandled exception",
    r"exception 0[0-9a-f]",
    r"requires ems",
    r"requires expanded memory",
    r"requires extended memory",
    r"requires dpmi",
    r"requires vesa",
    r"no vesa",
    r"no mouse",
    r"not enough conventional",
    r"memory allocation error",
]
ERROR_RE = re.compile("|".join(ERROR_PATTERNS), re.I)

DOS_PROMPT_RE = re.compile(r"^[A-Z]:\\[^>]*>\s*$")

# Known pure text adventures / text-UI titles (80x25 text mode IS genuine gameplay)
PURE_TEXT_SHORTS = {"HGG", "Fout91", "Zork1", "Zork2", "Zork3", "BZork", "Planetfa", "Trinity"}


def is_dos_prompt_stopped(lines: list[str]) -> bool:
    ne = _nonempty_lines(lines)
    if not ne:
        return False
    last = ne[-1]
    if DOS_PROMPT_RE.match(last):
        # Ignore transient autoexec lines right at start (e.g., before anything ran)
        return True
    return False


def detect_error_text(lines: list[str]) -> str:
    txt = "\n".join(_nonempty_lines(lines))
    m = ERROR_RE.search(txt)
    if m:
        # Return the matching line
        for ln in _nonempty_lines(lines):
            if ERROR_RE.search(ln):
                return ln[:100]
        return m.group(0)
    return ""


def _qmp_key_for_char(ch: str) -> str:
    ch = ch.lower()
    if ch == "\n":
        return "ret"
    if ch == " ":
        return "spc"
    if ch.isalnum():
        return ch
    return "ret"


def score_menu_option(desc: str, prep: dict[str, Any]) -> int:
    d = desc.lower()
    score = 0
    # Strong positives
    if re.search(r"\b(sound\s*blaster|sb\s*16|sb16|sb\s*pro|sbpro|soundblaster)\b", d):
        score += 90
    if re.search(r"\b(gravis|ultrasound|gus)\b", d):
        score += 95 if prep.get("gus") else 45
    if re.search(r"\b(adlib|opl|fm)\b", d):
        score += 55
    if re.search(r"\b(play|start|launch|run\b|begin|continue|original|classic|standard|normal|default)\b", d):
        score += 65
    if re.search(r"\b(vga|svga|256|cd\b|cd-rom|talkie|speech|enhanced|full)\b", d):
        score += 35
    if re.search(r"\b(english|single|1\s*player|solo|campaign|episode\s*1)\b", d):
        score += 25
    if re.search(r"\b(keyboard|mouse)\b", d):
        score += 20
    # Strong negatives
    if re.search(r"\b(quit|exit|return to dos|back|abort|cancel)\b", d):
        score -= 200
    if re.search(r"\b(setup|config|configure|install|reinstall|change|select sound)\b", d):
        score -= 90
    if re.search(r"\b(manual|readme|docs|documentation|hint|credits|help|info|notes|extras|map)\b", d):
        score -= 120
    if re.search(r"\b(editor|level edit|maker|builder|demo|trailer|preview|intro only|fix\s*save|repair|save\s*game|patch\s*notes|listing|uninstall)\b", d):
        score -= 120
    if re.search(r"\b(network|modem|ipx|serial|null|multiplayer|multi-player|netplay|deathmatch|2\s*player)\b", d):
        score -= 110
    if re.search(r"\b(mt-?32|roland|lapc|cm-?32|sc-?55|sound\s*canvas|general\s*midi|midi|mpu)\b", d):
        score -= 40
    if re.search(r"\b(pc\s*speaker|internal\s*speaker|no\s*sound|nosound|silence|none|disable)\b", d):
        score -= 30
    if re.search(r"\b(hercules|monochrome|mono)\b", d):
        score -= 40
    elif re.search(r"\b(cga|ega)\b", d):
        score -= 15
    if re.search(r"\b(tandy|pcjr)\b", d):
        if (prep.get("machine") or "").lower() in ("tandy", "pcjr"):
            score += 60
        else:
            score -= 35
    return score


def choose_menu_key(lines: list[str], prep: dict[str, Any], same_count: int) -> tuple[str, str] | None:
    """Analyze live 80x25 VGA text screen and return (qmp_key, reason) or None."""
    ne = _nonempty_lines(lines)
    if not ne or is_dos_prompt_stopped(lines):
        return None
    full = "\n".join(ne)
    low = full.lower()

    # Don't interrupt active DOS boot / loading unless stuck for >= 3 polls
    if same_count < 2:
        if any(b in low for b in ("himem is testing", "starting ms-dos", "starting windows 95", "shsucdx", "mscdex", "ultrinit")):
            return None

    # 0. BASIC/DOS line-buffered prompt where a digit was already typed (e.g. "Your choice? (1-4) => 1")
    tail_line = ne[-1].lower()
    if re.search(r"(=>|selection\s*:|choice\s*[:?])\s*[1-9a-z]+\s*$", tail_line):
        return ("ret", "submit_input")

    # 0b. Explicit single-letter video / speed / start setup prompts
    if re.search(r"\(c\)olor\b.*\(m\)onochrome", low):
        return ("c", "video_color:c")
    if re.search(r"\b(?:type\s*[:-]*\s*c\s*,\s*e\s*(?:or|,)\s*v|\bvga\s*[-:=]+\s*(?:press\s+)?v\b)", low):
        return ("v", "video_vga:v")
    if re.search(r"\bega\s*[-:=]+\s*(?:press\s+)?e\b", low):
        return ("e", "video_ega:e")
    if re.search(r"\bcga\s*[-:=]+\s*(?:press\s+)?c\b", low):
        return ("c", "video_cga:c")
    if re.search(r"one\s+or\s+two\s+players\s*\(1/2\)", low):
        return ("1", "players_1")
    if re.search(r'["\']f["\']\s+if\s+you\s+have\s+a\s+fast', low):
        return ("f", "speed_fast:f")
    if re.search(r"press\s+y\s+to\s+start", low):
        return ("y", "press_y_start")
    if re.search(r"press\s+([a-z])\s+to\s+begin", low):
        m_beg = re.search(r"press\s+([a-z])\s+to\s+begin", low)
        assert m_beg is not None
        return (m_beg.group(1), f"press_{m_beg.group(1)}_begin")

    # 1. Explicit "Press any key" / "Hit any key" / "Press ENTER" / "Press SPACE"
    if re.search(r"(press|hit)\s+(any\s+key|a\s+key|enter|return|space)", low):
        if "space" in low and "enter" not in low:
            return ("spc", "press_space")
        return ("ret", "press_any_key")

    # 1b. Active Yes/No question on the last line (even if earlier numbered menus are still visible above it, e.g. eob1)
    if re.search(r"(do you wish|do you want|would you like|do you have|are you using|use your mouse|use a mouse|use mouse)\b.*\?\s*$", tail_line):
        if re.search(r"\b(quit|exit|abort|cancel|mt-?32|roland|joystick|setup|config|reconfig|install|load an old|instructions)\b", tail_line):
            return ("n", "tail_yn:n")
        return ("y", "tail_yn:y")

    # 2. Parse numbered / lettered menu options!
    # Match:
    #   "Press 1 for Doom w/ SoundBlaster", "Press 2 to Quit", "Press A for ..."
    #   "1. Sound Blaster", "1) VGA (256 color)", "*4. VGA", "[1] Sound Blaster", "(1) Play", "1 - Play"
    # If an already-answered prompt line like "Mode?4" or "Sound?1" appears, reset options so we only
    # consider the CURRENT active menu below the answered prompt!
    options: list[tuple[str, str]] = []
    for ln in ne:
        if re.search(r"\?\s*[1-9a-z]\s*$", ln, re.I):
            options.clear()
            continue
        m_press = re.match(r"^\s*(?:press|hit|type|enter)\s+[\[\(]?([1-9a-z])[\]\)]?\s+(?:for|to|-|:)\s+(.+)$", ln, re.I)
        if m_press:
            k = m_press.group(1).lower()
            desc = m_press.group(2).strip()
            if not any(ok == k for ok, _ in options):
                options.append((k, desc))
            continue
        # Full-line single numbered option ("1) VGA", "*4. VGA", "1-HERCULES", "2...C G A")
        m_line = re.match(r"^\s*\*?[\[\(]?([1-9])(?:[\]\)\.\-:]\s+|\.{2,}|-(?=[A-Za-z]))(.{2,65})$", ln)
        if m_line and not re.search(r"\s{3,}\*?[\[\(]?[1-9][\]\)\.\-:]\s+", m_line.group(2)):
            k = m_line.group(1)
            desc = m_line.group(2).strip()
            if not (re.match(r"^\d", desc) and len(desc) < 5):
                if not any(ok == k for ok, _ in options):
                    options.append((k, desc))
                continue
        # Multi-column numbered options on one line
        for m in re.finditer(r"(?:^|\s{2,})\*?[\[\(]?([1-9])[\]\)\.\-:]\s+(.{2,45}?)(?=\s{2,}\*?[\[\(]?[1-9][\]\)\.\-:]|$)", ln):
            k = m.group(1)
            desc = m.group(2).strip()
            if re.match(r"^\d", desc) and len(desc) < 5:
                continue
            if not any(ok == k for ok, _ in options):
                options.append((k, desc))

    # Also check bracketed prompt choices like "[1,2,3,4]?" or "(1-4)"
    prompt_keys: list[str] = []
    pm = re.search(r"\[([1-9a-z](?:,[1-9a-z])+)\]\??", low)
    if pm:
        prompt_keys = [x.strip() for x in pm.group(1).split(",")]

    if len(options) >= 2:
        # Filter to prompt_keys if explicit CHOICE prompt lists allowed keys
        cand = options
        if prompt_keys:
            filtered = [(k, d) for k, d in options if k.lower() in prompt_keys]
            if filtered:
                cand = filtered
        # Score options; tie-break by earliest option (usually #1)
        best_k, best_d = max(cand, key=lambda kv: (score_menu_option(kv[1], prep), -int(kv[0]) if kv[0].isdigit() else 0))
        return (_qmp_key_for_char(best_k), f"menu:{best_k}={best_d[:28]}")

    # 3. Single numbered option or explicit letter options (A/B/C)
    if prompt_keys and set(prompt_keys) != {"y", "n"}:
        # Check for letter descriptions like "S) Sound Blaster" or "(P) Play"
        lopts: list[tuple[str, str]] = []
        for ln in ne:
            for pk in prompt_keys:
                m = re.search(rf"(?:^|\s)[\[\(]?{re.escape(pk)}[\]\)\.\-:]\s+(.{{2,40}})", ln, re.I)
                if m:
                    lopts.append((pk, m.group(1).strip()))
                    break
        if lopts:
            best_k, best_d = max(lopts, key=lambda kv: score_menu_option(kv[1], prep))
            return (_qmp_key_for_char(best_k), f"lmenu:{best_k}={best_d[:24]}")
        # Prefer '1' if present, else first key
        k = "1" if "1" in prompt_keys else prompt_keys[0]
        return (_qmp_key_for_char(k), f"prompt:{k}")

    # 4. Yes/No prompt: [Y,N], (Y/N), (Y or N), (Y)es or (N)o, [Y]es or [N]o
    if re.search(r"(\[y[,/]n\]|\(y[/,]n\)|\(y\s+or\s+n\)|[\[\(]y[\]\)]es\s+or\s+[\[\(]n[\]\)]o|\by/n\b|\byes/no\b)", low):
        last_lines = " ".join(ne[-5:]).lower()
        if re.search(r"\b(mt-?32|roland|general\s*midi|setup|config|reconfig|install|reinstall|manual|quit|exit|modem|network|joystick|gravis|tandy|cga|aspect|shader|debug|edit|cheat|transfer|ultima\s*iv|sure)\b", last_lines):
            return ("n", "yn:n")
        return ("y", "yn:y")

    # 5. Game-specific text splash / title waiting on Enter/Space (if stagnant for >= 3 polls)
    if same_count >= 2:
        if any(w in low for w in ("enter", "space", "continue", "select", "choose", "option", "choice", "menu", "sound", "version", "press")):
            if same_count == 2:
                return ("ret", "stagnant_enter")
            elif same_count == 4:
                return ("1", "stagnant_1")
            elif same_count == 6:
                return ("spc", "stagnant_spc")
        elif same_count == 3 and not is_dos_prompt_stopped(lines):
            return ("ret", "idle_enter")
        elif same_count == 5 and not is_dos_prompt_stopped(lines):
            return ("spc", "idle_spc")

    return None


def test_one_game(
    idx: int,
    item: dict[str, Any],
    cache_root: Path,
    out_dir: Path,
    timeout_s: float = 42.0,
    keep_cache_on_fail: bool = False,
) -> dict[str, Any]:
    zip_name = item["zip"]
    short = item["short"]
    zip_path = EXO_ZIPS_DIR / zip_name

    # Per-game isolated cache root so parallel workers never collide or evict each other
    game_cache_root = cache_root / f"g_{idx:03d}_{short}"
    game_cache_root.mkdir(parents=True, exist_ok=True)

    prep = prepare_zip(zip_path, game_cache_root, conf_dir=EXO_ZIPS_DIR)
    res: dict[str, Any] = {
        "index": idx,
        "rank": item.get("rank", 99999),
        "short": short,
        "title": item.get("title", zip_name),
        "zip": zip_name,
        "tag": item.get("tag", ""),
        "size_mb": item.get("size_mb", 0.0),
        "prep_s": prep.get("prep_s", 0.0),
        "machine": prep.get("machine", ""),
        "is_fat16": prep.get("is_fat16", False),
        "gus": prep.get("gus", False),
        "sb_irq": prep.get("sb_irq", 7),
        "ems": prep.get("ems", True),
        "xms": prep.get("xms", True),
        "cds": len(prep.get("cds") or []),
        "floppies": len(prep.get("floppies") or []),
        "boot_floppy": prep.get("boot_floppy", False),
        "boot_hdd": prep.get("boot_hdd", False),
        "status": "ERROR",
        "reason": "",
        "keys_sent": [],
        "error_line": "",
        "last_text": [],
    }

    if not prep.get("ok"):
        res["status"] = "FAIL_PREP"
        res["reason"] = f"prep failed: {prep.get('error')}"
        if not keep_cache_on_fail:
            shutil.rmtree(game_cache_root, ignore_errors=True)
        return res

    td = Path(tempfile.mkdtemp(prefix=f"exo100_{short}_"))
    overlay: Path | None = None
    if prep.get("c_vhd") and Path(prep["c_vhd"]).is_file():
        # Ephemeral cache per test: mount c.vhd directly with QEMU snapshot=on (zero qemu-img dependency!)
        overlay = Path(prep["c_vhd"])
    wav_path = td / "audio.wav"
    qmp_sock = td / "qmp.sock"
    trace_path = td / "atapi.trace"
    hyper_log = td / "hypercalls.jsonl"
    ppm_path = td / "shot.ppm"
    vram_bin = td / "b8000.bin"

    env = os.environ.copy()
    env["MISTER_EXO_CACHE_DIR"] = prep.get("game_cache_dir", "")
    env["MISTER_AO486_HOME"] = prep.get("game_cache_dir", "")
    env["MISTER_IMGSET_LOG"] = str(hyper_log)

    cmd = build_qemu_cmd(prep, overlay, wav_path, qmp_sock, trace_path, interactive=False)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)

    best_stats: dict[str, Any] = {"w": 0, "h": 0, "colors": 0, "nonblack_pct": 0.0}
    best_rgb: tuple[int, int, bytes] | None = None
    last_text: list[str] = []
    prev_text_sig = ""
    same_text_polls = 0
    prompt_polls = 0
    keys_sent: list[str] = []
    last_key_time = 0.0
    last_key_sig = ""
    saw_error = ""
    ever_gfx = False
    gfx_seen_at: float | None = None
    final_is_prompt = False
    stderr_txt = ""

    try:
        sock = qmp_connect(qmp_sock, timeout=12.0)
        t0 = time.time()

        while time.time() - t0 < timeout_s:
            if proc.poll() is not None:
                break
            el = time.time() - t0

            if el >= 3.5:
                try:
                    qmp_cmd(sock, "screendump", {"filename": str(ppm_path)})
                    w, h, rgb = _parse_ppm(ppm_path)
                    st = _frame_stats(w, h, rgb)
                    in_text_mode = (w == 720 and h == 400) or _looks_like_text_mode(st)
                    # VGA 720x400 is ALWAYS 9-dot 80x25 text mode (never graphics — e.g. Heretic/Keen6 loader bars)
                    is_gfx = (not in_text_mode) and st["colors"] >= 4 and st["nonblack_pct"] >= 2.0

                    # Score frames: prefer rich non-text graphics!
                    score_new = (10000 if is_gfx else 0) + st["colors"] * 10 + int(st["nonblack_pct"])
                    old_in_text = (best_stats["w"] == 720 and best_stats["h"] == 400) or _looks_like_text_mode(best_stats)
                    old_gfx = (not old_in_text) and best_stats["colors"] >= 4 and best_stats["nonblack_pct"] >= 2.0
                    score_old = (10000 if old_gfx else 0) + best_stats["colors"] * 10 + int(best_stats["nonblack_pct"])
                    if score_new > score_old or (not old_gfx and not is_gfx and st["nonblack_pct"] >= 0.5):
                        best_stats = st
                        best_rgb = (w, h, rgb)

                    if is_gfx:
                        ever_gfx = True
                        prompt_polls = 0
                        if gfx_seen_at is None:
                            gfx_seen_at = el
                        # Wait 4.5s after first graphics frame to catch immediate crash-back-to-DOS or intro transition
                        if (el - gfx_seen_at) >= 4.5 and st["colors"] >= 8:
                            break
                        # If we've been in a simple 4-color CGA/EGA graphics frame for 6s, also done
                        if (el - gfx_seen_at) >= 6.5:
                            break
                    elif in_text_mode:
                        # Read exact 80x25 VGA text memory (fallback to 0xB0000 MDA/Mono for Mode 7 e.g. Frotz -d 0!)
                        txt_lines = read_vga_text(sock, vram_bin, 0xB8000)
                        if not _nonempty_lines(txt_lines):
                            mono_lines = read_vga_text(sock, vram_bin, 0xB0000)
                            if _nonempty_lines(mono_lines):
                                txt_lines = mono_lines
                        if txt_lines:
                            last_text = txt_lines
                            sig = "\n".join(_nonempty_lines(txt_lines))
                            if sig == prev_text_sig:
                                same_text_polls += 1
                            else:
                                prev_text_sig = sig
                                same_text_polls = 0

                            err_now = detect_error_text(txt_lines)
                            if err_now and not saw_error:
                                saw_error = err_now

                            # Check if dropped back to dead DOS prompt
                            if el >= 7.0 and is_dos_prompt_stopped(txt_lines):
                                prompt_polls += 1
                                if prompt_polls >= 3:
                                    final_is_prompt = True
                                    # Save the failure text screenshot too if we never saw graphics
                                    if not ever_gfx:
                                        best_stats = st
                                        best_rgb = (w, h, rgb)
                                    break
                            else:
                                prompt_polls = 0

                            # Auto-navigate interactive run.bat / sound / launcher menus
                            if el >= 4.5 and len(keys_sent) < 10 and (el - last_key_time) >= 2.0:
                                action = choose_menu_key(txt_lines, prep, same_text_polls)
                                if action:
                                    kname, why = action
                                    # If same screen didn't respond to digit/letter, try Enter once!
                                    if sig == last_key_sig and kname not in ("ret", "spc") and same_text_polls >= 2:
                                        kname, why = "ret", "confirm_enter"
                                    if sig != last_key_sig or same_text_polls in (2, 4, 6):
                                        try:
                                            qmp_send_key(sock, kname)
                                            keys_sent.append(f"{el:.1f}s:{kname}({why})")
                                            last_key_time = el
                                            last_key_sig = sig
                                        except Exception:
                                            pass
                except Exception:
                    pass
            time.sleep(1.25)

        try:
            qmp_cmd(sock, "quit")
        except Exception:
            pass
        sock.close()
    except Exception as e:
        res["reason"] = f"QMP/boot error: {e}"
    finally:
        try:
            _, err_b = proc.communicate(timeout=3.0)
            stderr_txt = (err_b or b"").decode("utf-8", errors="replace")
        except Exception:
            proc.kill()
            _, err_b = proc.communicate()
            stderr_txt = (err_b or b"").decode("utf-8", errors="replace")

    if best_rgb:
        out_dir.mkdir(parents=True, exist_ok=True)
        png_path = out_dir / f"{idx:03d}_{short}.png"
        _write_png(png_path, best_rgb[0], best_rgb[1], best_rgb[2])
        res["png"] = str(png_path)

    res["frame"] = best_stats
    res["audio"] = analyze_wav(wav_path)
    res["atapi"] = analyze_atapi_trace(trace_path, stderr_txt)
    res["keys_sent"] = keys_sent
    res["error_line"] = saw_error
    res["last_text"] = _nonempty_lines(last_text)[-15:]
    if hyper_log.is_file():
        res["hypercalls"] = [ln.strip() for ln in hyper_log.read_text().splitlines() if ln.strip()]
    else:
        res["hypercalls"] = []

    last_text_low = "\n".join(res["last_text"]).lower()
    looks_like_menu = ("please choose" in last_text_low) or bool(re.search(r"press\s+[1-9]\s+(for|to)\b", last_text_low))

    is_gfx = (not (best_stats["w"] == 720 and best_stats["h"] == 400)) and (not _looks_like_text_mode(best_stats)) and best_stats["colors"] >= 4 and best_stats["nonblack_pct"] >= 2.0
    if is_gfx and not final_is_prompt:
        res["status"] = "PASS_GFX"
        res["reason"] = f"{best_stats['w']}x{best_stats['h']} {best_stats['colors']}c fill={best_stats['nonblack_pct']}%"
    elif short in PURE_TEXT_SHORTS and not final_is_prompt and not saw_error and not looks_like_menu and len(_nonempty_lines(last_text)) >= 3:
        res["status"] = "PASS_TEXT_GAME"
        res["reason"] = f"text-game {best_stats['w']}x{best_stats['h']} lines={len(_nonempty_lines(last_text))}"
    elif saw_error:
        res["status"] = "FAIL_ERROR"
        res["reason"] = f"DOS error: {saw_error}"
    elif final_is_prompt:
        res["status"] = "FAIL_PROMPT"
        tail = res["last_text"][-3:] if res["last_text"] else []
        res["reason"] = f"dropped to DOS prompt: {' | '.join(tail)}"
    elif best_stats["nonblack_pct"] >= 1.0:
        res["status"] = "FAIL_TEXT_STUCK"
        tail = res["last_text"][-3:] if res["last_text"] else []
        res["reason"] = f"stuck in text {best_stats['w']}x{best_stats['h']}: {' | '.join(tail)}"
    else:
        res["status"] = "FAIL_BLANK"
        res["reason"] = f"blank {best_stats['w']}x{best_stats['h']}"

    # Cleanup temp files and extracted cache dir!
    shutil.rmtree(td, ignore_errors=True)
    if res["status"].startswith("PASS") or not keep_cache_on_fail:
        shutil.rmtree(game_cache_root, ignore_errors=True)
    return res


def _read_png_rgb(path: Path) -> tuple[int, int, bytes]:
    data = path.read_bytes()
    pos = 8
    idat = bytearray()
    w = h = ct = 0
    while pos < len(data):
        ln, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if ctype == b"IHDR":
            w, h, _, ct, _, _, _ = struct.unpack(">IIBBBBB", chunk)
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    raw = zlib.decompress(bytes(idat))
    bpp = 3 if ct == 2 else 4
    stride = w * bpp
    out = bytearray(w * h * 3)
    prev = bytearray(stride)
    idx = 0
    for y in range(h):
        ft = raw[idx]; idx += 1
        cur = bytearray(raw[idx:idx + stride]); idx += stride
        for i in range(stride):
            a = cur[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ft == 1: cur[i] = (cur[i] + a) & 0xFF
            elif ft == 2: cur[i] = (cur[i] + b) & 0xFF
            elif ft == 3: cur[i] = (cur[i] + ((a + b) >> 1)) & 0xFF
            elif ft == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[i] = (cur[i] + pr) & 0xFF
        prev = cur
        if bpp == 3:
            out[y * w * 3:(y + 1) * w * 3] = cur
        else:
            row_o = y * w * 3
            for x in range(w):
                out[row_o + x * 3:row_o + x * 3 + 3] = cur[x * 4:x * 4 + 3]
    return w, h, bytes(out)


def build_contact_sheet(results: list[dict[str, Any]], out_png: Path, cols: int = 10, tw: int = 160, th: int = 120) -> None:
    """Pure-Python contact sheet PNG stitcher (no PIL required)."""
    items = sorted(results, key=lambda r: r["index"])
    n = len(items)
    rows = (n + cols - 1) // cols
    pad = 4
    cw = cols * (tw + pad) + pad
    ch = rows * (th + pad) + pad
    canvas = bytearray(cw * ch * 3)
    # Dark charcoal background
    for i in range(0, len(canvas), 3):
        canvas[i] = 20; canvas[i + 1] = 22; canvas[i + 2] = 28

    for pos_i, r in enumerate(items):
        gr = pos_i // cols
        gc = pos_i % cols
        ox = pad + gc * (tw + pad)
        oy = pad + gr * (th + pad)
        png_s = r.get("png")
        border = (40, 200, 90) if r["status"].startswith("PASS") else (230, 50, 50)
        # Draw 1px status border
        for x in range(max(0, ox - 1), min(cw, ox + tw + 1)):
            for y in (oy - 1, oy + th):
                if 0 <= y < ch:
                    o = (y * cw + x) * 3
                    canvas[o:o + 3] = bytes(border)
        for y in range(max(0, oy - 1), min(ch, oy + th + 1)):
            for x in (ox - 1, ox + tw):
                if 0 <= x < cw:
                    o = (y * cw + x) * 3
                    canvas[o:o + 3] = bytes(border)
        if not png_s or not Path(png_s).is_file():
            continue
        try:
            sw, sh, srgb = _read_png_rgb(Path(png_s))
            for y in range(th):
                sy = (y * sh) // th
                srow = sy * sw * 3
                drow = ((oy + y) * cw + ox) * 3
                for x in range(tw):
                    sx = (x * sw) // tw
                    canvas[drow + x * 3:drow + x * 3 + 3] = srgb[srow + sx * 3:srow + sx * 3 + 3]
        except Exception:
            pass
    _write_png(out_png, cw, ch, bytes(canvas))


def main() -> int:
    ap = argparse.ArgumentParser(description="100-Game eXoDOS Direct-ZIP Sandbox Verifier")
    ap.add_argument("--suite", default=str(DEFAULT_SUITE), help="Suite JSON path")
    ap.add_argument("--out", default="/tmp/exodos100_out", help="Output PNGs & results dir")
    ap.add_argument("--cache", default="/tmp/exodos100_cache", help="Temp per-game cache root")
    ap.add_argument("--jobs", type=int, default=4, help="Parallel workers")
    ap.add_argument("--timeout", type=float, default=42.0, help="Seconds per game")
    ap.add_argument("--only", nargs="+", help="Run only specific short names or 1-based indices")
    ap.add_argument("--resume", action="store_true", help="Skip games already PASS in results.json")
    ap.add_argument("--failed-only", action="store_true", help="Re-run only games that did not PASS in results.json")
    ap.add_argument("--gallery-only", action="store_true", help="Only regenerate contact sheet from results.json")
    args = ap.parse_args()

    suite = json.loads(Path(args.suite).read_text())
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_root = Path(args.cache)
    cache_root.mkdir(parents=True, exist_ok=True)
    res_file = out_dir / "results.json"

    existing: dict[str, dict[str, Any]] = {}
    if res_file.is_file():
        try:
            for r in json.loads(res_file.read_text()):
                existing[r["short"]] = r
        except Exception:
            pass

    if args.gallery_only:
        all_r = list(existing.values())
        build_contact_sheet(all_r, out_dir / "exodos100_sheet.png")
        print(f"Wrote gallery {out_dir / 'exodos100_sheet.png'} ({len(all_r)} tiles)")
        return 0

    work: list[tuple[int, dict[str, Any]]] = []
    for i, item in enumerate(suite, 1):
        s = item["short"]
        if args.only:
            low_only = {x.lower() for x in args.only}
            if s.lower() not in low_only and str(i) not in low_only:
                continue
        if args.resume and s in existing and existing[s].get("status", "").startswith("PASS"):
            continue
        if args.failed_only and s in existing and existing[s].get("status", "").startswith("PASS"):
            continue
        work.append((i, item))

    print(f"Running {len(work)}/{len(suite)} eXoDOS v6 games (jobs={args.jobs}, timeout={args.timeout}s, out={out_dir})", flush=True)
    lock = threading.Lock()
    done_n = 0
    t_start = time.time()

    def save_results() -> None:
        ordered = sorted(existing.values(), key=lambda r: r["index"])
        res_file.write_text(json.dumps(ordered, indent=2))

    with ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = {
            ex.submit(test_one_game, idx, item, cache_root, out_dir, args.timeout): (idx, item)
            for idx, item in work
        }
        for fut in as_completed(futs):
            idx, item = futs[fut]
            try:
                r = fut.result()
            except Exception as e:
                r = {
                    "index": idx,
                    "short": item["short"],
                    "title": item["title"],
                    "zip": item["zip"],
                    "status": "FAIL_EXC",
                    "reason": str(e),
                }
            with lock:
                existing[r["short"]] = r
                done_n += 1
                save_results()
                aud = r.get("audio", {}).get("rms", 0) if isinstance(r.get("audio"), dict) else 0
                ks = ",".join(r.get("keys_sent") or [])
                print(
                    f"[{done_n:3d}/{len(work):3d}] #{r['index']:03d} {r['short']:8s} | {r['status']:15s} | "
                    f"prep={r.get('prep_s',0):4.1f}s aud={aud:5.0f} | {r.get('reason','')[:70]}"
                    + (f" | keys=[{ks[:45]}]" if ks else ""),
                    flush=True,
                )

    all_r = sorted(existing.values(), key=lambda r: r["index"])
    passed = [r for r in all_r if r.get("status", "").startswith("PASS")]
    failed = [r for r in all_r if not r.get("status", "").startswith("PASS")]
    print(f"\n=== SUMMARY ({time.time() - t_start:.1f}s): {len(passed)}/{len(all_r)} PASS, {len(failed)} FAIL ===", flush=True)
    if failed:
        print("FAILURES:", flush=True)
        for r in failed:
            print(f"  #{r['index']:03d} {r['short']:8s} ({r.get('title','')[:35]}): {r['status']} — {r.get('reason','')}", flush=True)

    build_contact_sheet(all_r, out_dir / "exodos100_sheet.png")
    print(f"Contact sheet saved to {out_dir / 'exodos100_sheet.png'}", flush=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
