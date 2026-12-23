#!/usr/bin/env python3
"""Automated parallel QEMU Windows 3.1 sandbox tester for MiSTer eXoWin3x packs.

Tests games on our custom MiSTer z486/AO486 QEMU binary with full hardware parity:
  - Native S3 Vision864 PCI SVGA + 8514/A 2D accelerator + 64x64 HGC (default,
    testing the exact untouched MiSTer S3VSND.DRV + VDDS3VSN.386 VHD config!)
  - Sound Blaster 16 (A220 I7 D1 H5) + Dual-Bank OPL3 + MPU-401 (0x330) + PC Speaker
  - Native ATA 0xFA IMGSET CD-ROM hot-swap + Red Book CD-Audio PCM streaming
  - Live ATAPI packet trace (flags any unexpected ATAPI abort/retry/error)
  - Captured WAV audio verification (RMS / peak / active PCM %)
  - Windows 3.1 modal error dialog detector (catches Warning/Stop popups!)
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any
import zlib

SANDBOX_ROOT = Path(__file__).resolve().parent.parent
QEMU_BIN = SANDBOX_ROOT / "build" / "qemu-system-i386"
ROMS_DIR = SANDBOX_ROOT / "roms"
MTOOLS_BIN = Path("/opt/homebrew/bin")
QEMU_IMG = str(MTOOLS_BIN / "qemu-img")
MDIR = str(MTOOLS_BIN / "mdir")
MDEL = str(MTOOLS_BIN / "mdel")
MREN = str(MTOOLS_BIN / "mren")
MCOPY = str(MTOOLS_BIN / "mcopy")

sys.path.insert(0, str(SANDBOX_ROOT))
from ao486_sandbox import fix_fat32_fsinfo, _CHAR_TO_QKEY  # type: ignore


def qmp_connect(sock_path: Path, timeout: float = 10.0) -> socket.socket:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if sock_path.exists():
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(5.0)
                s.connect(str(sock_path))
                buf = b""
                while b"\n" not in buf:
                    buf += s.recv(4096)
                s.sendall(b'{"execute":"qmp_capabilities"}\n')
                buf = b""
                while b"\n" not in buf:
                    buf += s.recv(4096)
                return s
            except OSError:
                time.sleep(0.1)
        else:
            time.sleep(0.1)
    raise RuntimeError(f"QMP connect timed out: {sock_path}")


def qmp_cmd(sock: socket.socket, execute: str, arguments: dict | None = None) -> dict:
    payload: dict[str, Any] = {"execute": execute}
    if arguments:
        payload["arguments"] = arguments
    sock.sendall((json.dumps(payload) + "\n").encode())
    buf = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            msg = json.loads(line.decode(errors="replace"))
            if "return" in msg or "error" in msg:
                return msg
    return {}


def qmp_send_key(sock: socket.socket, qkey: str, shift: bool = False, alt: bool = False) -> None:
    keys = []
    if alt:
        keys.append({"type": "qcode", "data": "alt"})
    if shift:
        keys.append({"type": "qcode", "data": "shift"})
    keys.append({"type": "qcode", "data": qkey})
    qmp_cmd(sock, "send-key", {"keys": keys, "hold-time": 30})


def qmp_type(sock: socket.socket, text: str, delay: float = 0.09) -> None:
    for ch in text:
        if ch in _CHAR_TO_QKEY:
            qk, sh = _CHAR_TO_QKEY[ch]
        elif "a" <= ch <= "z":
            qk, sh = ch, False
        elif "A" <= ch <= "Z":
            qk, sh = ch.lower(), True
        elif "0" <= ch <= "9":
            qk, sh = ch, False
        else:
            continue
        qmp_send_key(sock, qk, sh)
        time.sleep(delay)


def _parse_ppm(ppm_path: Path) -> tuple[int, int, bytes]:
    raw = ppm_path.read_bytes()
    idx = 0
    tokens: list[bytes] = []
    n = len(raw)
    while len(tokens) < 4 and idx < n:
        while idx < n and raw[idx] in b" \t\r\n":
            idx += 1
        if idx < n and raw[idx] == ord("#"):
            while idx < n and raw[idx] != ord("\n"):
                idx += 1
            continue
        start = idx
        while idx < n and raw[idx] not in b" \t\r\n":
            idx += 1
        tokens.append(raw[start:idx])
    idx += 1
    w, h = int(tokens[1]), int(tokens[2])
    return w, h, raw[idx : idx + w * h * 3]


def _write_png(png_path: Path, w: int, h: int, rgb: bytes) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    stride = w * 3
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        rows.extend(rgb[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows), 4)) + chunk(b"IEND", b"")
    png_path.write_bytes(png)


def _detect_win31_alert_dialog(w: int, h: int, rgb: bytes) -> bool:
    """Detect classic Windows 3.1 MessageBox (Warning '!' / Stop 'X') near center.

    Win3.1 MessageBoxes have a centered solid pure-white (255,255,255) interior
    containing a bright yellow (255,255,0) exclamation circle OR bright red
    (255,0,0) stop sign icon on the left side, plus a solid gray/blue title bar
    directly above. Avoids false positives on regular white document windows by
    requiring BOTH the centered pure-white box AND the yellow/red icon cluster.
    """
    if w < 640 or h < 480:
        return False
    stride = w * 3
    # Search central 60% of the screen for a pure-white horizontal span >= 160px
    x0, x1 = int(w * 0.20), int(w * 0.80)
    y0, y1 = int(h * 0.25), int(h * 0.75)
    white_rows = 0
    yellow_icon_px = 0
    red_icon_px = 0
    for y in range(y0, y1, 2):
        base = y * stride
        run = 0
        max_run = 0
        for x in range(x0, x1, 2):
            off = base + x * 3
            r, g, b = rgb[off], rgb[off + 1], rgb[off + 2]
            if r >= 250 and g >= 250 and b >= 250:
                run += 1
                if run > max_run:
                    max_run = run
            else:
                run = 0
                if x < int(w * 0.50):
                    # Win3.1 MB_ICONEXCLAMATION yellow circle (255,255,0) inside white box
                    if r >= 240 and g >= 240 and b <= 20:
                        # Confirm adjacent white background within 24px right
                        off2 = base + min(w - 1, x + 24) * 3
                        if rgb[off2] >= 250 and rgb[off2 + 1] >= 250 and rgb[off2 + 2] >= 250:
                            yellow_icon_px += 1
                    # Win3.1 MB_ICONSTOP red circle (255,0,0) inside white box
                    elif r >= 240 and g <= 20 and b <= 20:
                        off2 = base + min(w - 1, x + 24) * 3
                        if rgb[off2] >= 250 and rgb[off2 + 1] >= 250 and rgb[off2 + 2] >= 250:
                            red_icon_px += 1
        if max_run >= 80:  # >= 160px pure white span (sampled every 2px)
            white_rows += 1
    # A Win3.1 alert box is ~70-160px tall (35-80 sampled rows) with ~60-200 yellow/red icon pixels
    return (25 <= white_rows <= 110) and (yellow_icon_px >= 35 or red_icon_px >= 35)


def _detect_wing_benchmark(w: int, h: int, rgb: bytes, top_rgb: tuple[int, int, int], unique_colors: int) -> bool:
    """Detect WinG's red-swirl calibration benchmark window on the Win3.1 grey desktop.

    The real WinG profiling box paints a multi-shade red gradient swirl (51/102/153/204/255,0,0)
    covering a large centered block on the grey desktop. Requiring >= 3 distinct pure-red
    gradient shades avoids false positives on flat 16-color red games (e.g. AlienTic).
    """
    if w < 640 or h < 480 or unique_colors > 28:
        return False
    # Win3.1 desktop grey is ~(160,160,164) or (192,192,192)
    if not (140 <= top_rgb[0] <= 205 and abs(top_rgb[0] - top_rgb[1]) <= 10 and abs(top_rgb[1] - top_rgb[2]) <= 12):
        return False
    stride = w * 3
    red_swirl = 0
    red_shades: set[int] = set()
    for y in range(int(h * 0.22), int(h * 0.62), 4):
        base = y * stride
        for x in range(int(w * 0.30), int(w * 0.70), 4):
            off = base + x * 3
            r, g, b = rgb[off], rgb[off + 1], rgb[off + 2]
            if r >= 100 and g <= 20 and b <= 20:
                red_swirl += 1
                red_shades.add(r // 25)
    return red_swirl >= 800 and len(red_shades) >= 3


def _detect_win31_boot_logo(w: int, h: int, rgb: bytes, top_rgb: tuple[int, int, int], unique_colors: int) -> bool:
    """Detect the 640x480 Windows 3.1 VGA boot logo (VGALOGO.RLE: black + cyan (63,160,199))."""
    if w != 640 or h != 480 or unique_colors > 18 or top_rgb != (0, 0, 0):
        return False
    stride = w * 3
    cyan_px = 0
    total = 0
    for y in range(0, h, 8):
        base = y * stride
        for x in range(0, w, 8):
            off = base + x * 3
            r, g, b = rgb[off], rgb[off + 1], rgb[off + 2]
            total += 1
            if 45 <= r <= 85 and 125 <= g <= 180 and 150 <= b <= 220:
                cyan_px += 1
    return (cyan_px / max(1, total)) >= 0.18


def qmp_screendump_png(sock: socket.socket, ppm_path: Path, png_path: Path) -> tuple[int, int, dict]:
    qmp_cmd(sock, "screendump", {"filename": str(ppm_path)})
    w, h, rgb = _parse_ppm(ppm_path)
    _write_png(png_path, w, h, rgb)
    step_x = max(1, w // 80)
    step_y = max(1, h // 60)
    counts: dict[tuple[int, int, int], int] = {}
    total_px = 0
    non_black = 0
    stride = w * 3
    for y in range(0, h, step_y):
        base = y * stride
        for x in range(0, w, step_x):
            off = base + x * 3
            c = (rgb[off], rgb[off + 1], rgb[off + 2])
            counts[c] = counts.get(c, 0) + 1
            total_px += 1
            if c[0] > 8 or c[1] > 8 or c[2] > 8:
                non_black += 1
    unique_colors = len(counts)
    top_rgb, top_cnt = max(counts.items(), key=lambda kv: kv[1]) if counts else ((0, 0, 0), total_px)
    dom_frac = top_cnt / max(1, total_px)
    alert_dialog = _detect_win31_alert_dialog(w, h, rgb)
    wing_bench = _detect_wing_benchmark(w, h, rgb, top_rgb, unique_colors)
    boot_logo = _detect_win31_boot_logo(w, h, rgb, top_rgb, unique_colors)
    stats = {
        "width": w,
        "height": h,
        "unique_colors": unique_colors,
        "dominant_frac": round(dom_frac, 4),
        "dominant_rgb": list(top_rgb),
        "non_black_frac": round(non_black / max(1, total_px), 4),
        "alert_dialog": alert_dialog,
        "wing_benchmark": wing_bench,
        "boot_logo": boot_logo,
    }
    return w, h, stats


def analyze_wav(wav_path: Path) -> dict[str, Any]:
    if not wav_path.exists():
        return {"bytes": 0, "rms": 0.0, "peak": 0, "active_pct": 0.0}
    data = wav_path.read_bytes()
    if len(data) <= 44:
        return {"bytes": len(data), "rms": 0.0, "peak": 0, "active_pct": 0.0}
    pcm = data[44:]
    n = (len(pcm) // 2) * 2
    if n == 0:
        return {"bytes": len(data), "rms": 0.0, "peak": 0, "active_pct": 0.0}
    # Sample every 4th int16 for speed on multi-MB WAVs
    samples = struct.unpack(f"<{n // 2}h", pcm[:n])[::4]
    peak = max(abs(x) for x in samples)
    rms = math.sqrt(sum(x * x for x in samples) / len(samples))
    active = sum(1 for x in samples if abs(x) > 80)
    return {
        "bytes": len(pcm),
        "rms": round(rms, 1),
        "peak": int(peak),
        "active_pct": round(active / len(samples) * 100.0, 2),
    }


def analyze_atapi_trace(trace_path: Path, stderr_text: str) -> dict[str, Any]:
    """Parse QEMU ide_atapi_cmd* trace & MISTER-IMGSET logs for any CD/ATAPI failures."""
    cdda_cmds: dict[str, int] = {}
    illegal_errors: list[str] = []
    retries_by_op: dict[str, int] = {}
    last_op = ""
    consec = 0
    seen_mounted = False

    for ln in stderr_text.splitlines():
        if "[MISTER-IMGSET]" in ln and "status=mounted" in ln:
            seen_mounted = True

    if trace_path.exists():
        for ln in trace_path.read_text(errors="replace").splitlines():
            m_cmd = re.search(r"ide_atapi_cmd .*cmd: (0x[0-9a-fA-F]+)", ln)
            if m_cmd:
                op = m_cmd.group(1).lower()
                if op in ("0x45", "0x47", "0x48", "0x4b", "0x4e", "0x55", "0xa5"):
                    cdda_cmds[op] = cdda_cmds.get(op, 0) + 1
                    if op == last_op:
                        consec += 1
                        if consec >= 3:
                            retries_by_op[op] = max(retries_by_op.get(op, 0), consec)
                    else:
                        last_op = op
                        consec = 1
                else:
                    last_op = op
                    consec = 1
            m_err = re.search(r"ide_atapi_cmd_error .*sense=(0x[0-9a-fA-F]+) asc=(0x[0-9a-fA-F]+)", ln)
            if m_err:
                sense = int(m_err.group(1), 16)
                asc = int(m_err.group(2), 16)
                # sense 0x02 asc 0x3a (MEDIUM NOT PRESENT before mount) & 0x06/0x28 (UNIT ATTENTION) are normal
                if sense == 0x05:  # ILLEGAL REQUEST
                    illegal_errors.append(f"op={last_op} sense=0x{sense:02x} asc=0x{asc:02x}")

    imgset_events = [ln for ln in stderr_text.splitlines() if "[MISTER-IMGSET]" in ln]
    imgset_errors = [ln for ln in imgset_events if "status=error" in ln]
    return {
        "mounted": seen_mounted,
        "cdda_cmds": cdda_cmds,
        "cdda_retries": retries_by_op,
        "atapi_illegal": illegal_errors,
        "imgset_errors": imgset_errors,
    }


def prepare_win3x_backing(
    vhd_path: Path, manifest: list[dict], work_root: Path, use_vbe: bool = False
) -> tuple[Path, dict[str, str]]:
    """Create APFS CoW clone with MyMenu bypassed and C:\\G001..G100.BAT stubs (native S3 by default!)."""
    clone = work_root / ("backing_win3x_vbe.vhd" if use_vbe else "backing_win3x_s3.vhd")
    if clone.exists():
        clone.unlink()
    r = subprocess.run(["cp", "-c", str(vhd_path), str(clone)], stderr=subprocess.DEVNULL)
    if r.returncode != 0:
        shutil.copy2(vhd_path, clone)

    img_spec = f"{clone}@@1048576"
    subprocess.run([MDEL, "-i", img_spec, "::RUNMENU.BAT"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run([MREN, "-i", img_spec, "::MYMENU/MYMENU.EXE", "MYMENU.OFF"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    if use_vbe:
        vbe_flg = work_root / "USE_VBE.FLG"
        vbe_flg.write_bytes(b"VBE\r\n")
        subprocess.check_call([MCOPY, "-i", img_spec, "-o", str(vbe_flg), "::/W3X/USE_VBE.FLG"], stdout=subprocess.DEVNULL)
    else:
        subprocess.run([MDEL, "-i", img_spec, "::/W3X/USE_VBE.FLG"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    go_dir = work_root / "go_stubs"
    go_dir.mkdir(parents=True, exist_ok=True)
    bat_files = []
    go_map: dict[str, str] = {}
    for item in manifest:
        idx = item["index"]
        s83 = item["short83"]
        p = go_dir / f"G{idx:03d}.BAT"
        p.write_bytes(f"@ECHO OFF\r\nC:\r\nCALL C:\\W3X\\{s83}\\START.BAT\r\n".encode("ascii"))
        bat_files.append(str(p))
        go_map[s83] = f"g{idx:03d}"

    subprocess.check_call([MCOPY, "-i", img_spec, "-o", *bat_files, "::/"], stdout=subprocess.DEVNULL)
    fix_fat32_fsinfo(clone)
    return clone, go_map


def test_one_game(
    item: dict,
    backing_vhd: Path,
    pack_dir: Path,
    go_cmd: str,
    out_dir: Path,
    timeout_s: float = 55.0,
    vga_mode: str = "s3-vision864",
    direct_clean_boot: bool = True,
) -> dict:
    short83 = item["short83"]
    title = item["title"]
    t0 = time.time()
    td = Path(tempfile.mkdtemp(prefix=f"w3x_{short83}_"))
    overlay = td / "disk.qcow2"
    qmp_sock = td / "qmp.sock"
    ppm = td / "shot.ppm"
    wav_path = td / "audio.wav"
    trace_path = td / "atapi.log"
    png_pad = 4 if item["index"] >= 1000 else 3
    png_out = out_dir / f"{item['index']:04d}_{short83}.png" if out_dir.name.endswith("_full") else out_dir / f"{item['index']:0{png_pad}d}_{short83}.png"
    png_early = td / "early.png"

    res: dict[str, Any] = {
        "index": item["index"],
        "short83": short83,
        "title": title,
        "year": item["year"],
        "genre": item["genre"],
        "discs": item["discs"],
        "status": "ERROR",
        "reason": "",
        "screenshot": str(png_out),
        "elapsed_s": 0.0,
        "stats": {},
        "audio": {},
        "atapi": {},
    }

    proc = None
    sock = None
    stderr_text = ""
    try:
        bfmt = "raw"
        with open(backing_vhd, "rb") as vf:
            vf.seek(-512, os.SEEK_END)
            if vf.read(8) == b"conectix":
                bfmt = "vpc"
        subprocess.check_call(
            [QEMU_IMG, "create", "-f", "qcow2", "-F", bfmt, "-b", str(backing_vhd), str(overlay)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        env = os.environ.copy()
        env["MISTER_AO486_HOME"] = str(pack_dir)
        cmd = [
            str(QEMU_BIN),
            "-M", "pc,pcspk-audiodev=aud0",
            "-cpu", "486",
            "-m", "64",
            "-L", str(ROMS_DIR),
        ]
        if Path("/opt/homebrew/share/qemu").is_dir():
            cmd += ["-L", "/opt/homebrew/share/qemu"]
        if vga_mode in ("s3-vision864", "s3-trio64", "et4000ax"):
            cmd += ["-vga", "none", "-device", vga_mode]
        else:
            cmd += ["-vga", vga_mode]
        cmd += [
            "-display", "none",
            "-audiodev", f"wav,id=aud0,path={wav_path}",
            "-device", "sb16,audiodev=aud0,irq=7,dma=1,dma16=5",
            "-device", "adlib,audiodev=aud0",
            "-device", "mister-mpu401",
            "-device", "mister-joystick",
            "-device", "mister-sysctl",
            "-serial", "none",
            "-parallel", "none",
            "-drive", f"file={overlay},format=qcow2,if=ide,index=0,media=disk,backing.file.locking=off",
            "-drive", "if=floppy,index=0,media=disk",
            "-drive", "if=ide,index=2,media=cdrom",
            "-boot", "c",
            "-qmp", f"unix:{qmp_sock},server,nowait",
            "-trace", "ide_atapi_cmd*",
            "-D", str(trace_path),
            "-no-reboot",
        ]
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        sock = qmp_connect(qmp_sock, timeout=15.0)

        if direct_clean_boot:
            # Select CONFIG.SYS option 3 (CLEAN: HIMEM + XCDROM + SHSUCDX + SBCTL I7 T6, drops straight to C:\>)
            for _ in range(14):
                time.sleep(0.25)
                qmp_send_key(sock, "3")
            time.sleep(0.25)
            qmp_send_key(sock, "ret")
            # Wait until MS-DOS 7.1 + XCDROM + SHSUCDX + COMMAND.COM settle at C:\>
            # (prevents overflowing the 15-char BIOS keyboard ring buffer when booting a large VHD over SMB!)
            time.sleep(4.0)
            prev_bytes = b""
            stable_cnt = 0
            for _ in range(16):
                qmp_cmd(sock, "screendump", {"filename": str(ppm)})
                cur_bytes = ppm.read_bytes() if ppm.exists() else b""
                if cur_bytes and cur_bytes == prev_bytes:
                    stable_cnt += 1
                    if stable_cnt >= 2:
                        break
                else:
                    stable_cnt = 0
                    prev_bytes = cur_bytes
                time.sleep(0.8)
            # Launch the game's pure-8.3 START.BAT (CTMOUSE is already loaded in CLEAN boot!)
            qmp_type(sock, f"C:\\W3X\\{short83}\\START.BAT\n", delay=0.10)
        else:
            time.sleep(2.5)
            qmp_send_key(sock, "ret")
            time.sleep(3.5)
            qmp_type(sock, go_cmd + "\n")
        time.sleep(2.5)

        w, h, st = qmp_screendump_png(sock, ppm, png_early)
        entered_win = False
        win_enter_t = 0.0
        best_stats = st
        best_score = -1.0
        deadline = time.time() + timeout_s
        dos_nudges = 0
        win_nudges = 0
        while time.time() < deadline:
            time.sleep(2.5)
            w, h, st = qmp_screendump_png(sock, ppm, png_early)
            is_gfx_mode = (
                (w >= 640 and h >= 480)
                or (w == 640 and h == 400 and st["unique_colors"] >= 6)
                or (w == 640 and h == 350 and st["unique_colors"] >= 6)
                or (w == 320 and h == 200 and st["unique_colors"] >= 8)
            )
            if is_gfx_mode:
                if st.get("boot_logo"):
                    # Still on Windows 3.1 VGA boot logo; wait for actual S3 desktop/game to appear
                    if best_score < 0:
                        best_score = 0.05
                        best_stats = st
                        shutil.copy2(png_early, png_out)
                    continue
                if not entered_win:
                    entered_win = True
                    win_enter_t = time.time()
                    time.sleep(6.0)
                    w, h, st = qmp_screendump_png(sock, ppm, png_early)
                    if st.get("boot_logo"):
                        entered_win = False
                        continue
                score = st["unique_colors"] * (1.0 - min(0.99, st["dominant_frac"]))
                if w >= 800:
                    score += 2.0  # Prefer higher-res S3 game screen over transitional 640x480 frame
                if score > best_score:
                    best_score = score
                    best_stats = st
                    shutil.copy2(png_early, png_out)
                if st["unique_colors"] >= 24 and st["dominant_frac"] < 0.90 and not st.get("wing_benchmark"):
                    time.sleep(4.0)
                    w2, h2, st2 = qmp_screendump_png(sock, ppm, png_early)
                    if ((w2 >= 640 and h2 >= 480) or (w2 == 640 and h2 == 400) or (w2 == 640 and h2 == 350) or (w2 == 320 and h2 == 200)) and not st2.get("boot_logo"):
                        score2 = st2["unique_colors"] * (1.0 - min(0.99, st2["dominant_frac"]))
                        if w2 >= 800:
                            score2 += 2.0
                        if score2 >= best_score * 0.8 or st2.get("alert_dialog") or st2.get("wing_benchmark"):
                            best_stats = st2
                            shutil.copy2(png_early, png_out)
                    break
                if win_nudges < 6 and time.time() > win_enter_t + 8.0 + win_nudges * 7.0:
                    if win_nudges in (1, 4):
                        qmp_send_key(sock, "y")
                    elif win_nudges == 2:
                        qmp_send_key(sock, "spc")
                    else:
                        qmp_send_key(sock, "ret")
                    win_nudges += 1
                    time.sleep(2.0)
            else:
                if not entered_win and dos_nudges < 10:
                    qmp_send_key(sock, "1" if dos_nudges < 2 else ("spc" if dos_nudges % 2 == 0 else "ret"))
                    dos_nudges += 1

        if not png_out.exists() and png_early.exists():
            shutil.copy2(png_early, png_out)
            best_stats = st

        # Clean quit so WAV + trace flush cleanly
        try:
            qmp_cmd(sock, "quit")
            sock.close()
            sock = None
        except Exception:
            pass
        if proc:
            out_b, _ = proc.communicate(timeout=5)
            stderr_text = out_b.decode(errors="replace")
            proc = None

        audio = analyze_wav(wav_path)
        atapi = analyze_atapi_trace(trace_path, stderr_text)
        res["stats"] = best_stats
        res["audio"] = audio
        res["atapi"] = atapi

        bw, bh = best_stats.get("width", 0), best_stats.get("height", 0)
        uc = best_stats.get("unique_colors", 0)
        df = best_stats.get("dominant_frac", 1.0)
        alert = bool(best_stats.get("alert_dialog"))
        wing_bench = bool(best_stats.get("wing_benchmark"))
        boot_logo = bool(best_stats.get("boot_logo"))
        nbf = best_stats.get("non_black_frac", 0.0)

        issues: list[str] = []
        if atapi["cdda_retries"]:
            issues.append(f"ATAPI_CDDA_RETRY:{atapi['cdda_retries']}")
        if atapi["atapi_illegal"]:
            issues.append(f"ATAPI_ILLEGAL:{len(atapi['atapi_illegal'])}")
        if atapi["imgset_errors"]:
            issues.append("IMGSET_ERR")
        if alert:
            issues.append("WIN31_ALERT_DIALOG")
        if wing_bench:
            issues.append("WIN31_WING_BENCHMARK")

        is_game_gfx = (
            (bw >= 640 and bh >= 480)
            or (bw == 640 and bh == 400)
            or (bw == 640 and bh == 350)
            or (bw == 320 and bh == 200)
        )
        passes_visual = (
            not boot_logo
            and is_game_gfx
            and (
                (uc >= 10 and df < 0.95)
                or (uc >= 5 and df < 0.92 and bw >= 640 and bh >= 480)  # Authentic 16-color Win3.1 classics
                or (uc >= 16 and nbf >= 0.008 and audio["rms"] >= 200.0)  # Dark-bg intro/FMV with live audio
            )
        )

        if issues:
            res["status"] = "FAIL_HW_OR_DIALOG"
            res["reason"] = f"{bw}x{bh} {uc}c rms={audio['rms']} | " + ", ".join(issues)
        elif passes_visual:
            res["status"] = "PASS_WIN3X"
            cdda_tag = f" CDDA={sum(atapi['cdda_cmds'].values())}" if atapi["cdda_cmds"] else ""
            res["reason"] = f"{bw}x{bh} {uc}c (dom {df:.2f}) rms={audio['rms']}{cdda_tag}"
        elif bw >= 640 and bh >= 480:
            res["status"] = "WARN_LOW_GFX"
            res["reason"] = f"Win3.1 {bw}x{bh} low diversity ({uc}c, dom {df:.2f}, logo={boot_logo}) rms={audio['rms']}"
        else:
            res["status"] = "FAIL_NO_WIN"
            res["reason"] = f"Stuck in {bw}x{bh} ({uc}c)"
    except Exception as exc:
        res["status"] = "ERROR"
        res["reason"] = str(exc)
    finally:
        if sock:
            try:
                qmp_cmd(sock, "quit")
                sock.close()
            except Exception:
                pass
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        shutil.rmtree(td, ignore_errors=True)
        res["elapsed_s"] = round(time.time() - t0, 1)
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack-dir", required=True)
    ap.add_argument("--vhd", required=True)
    ap.add_argument("--manifest", default="", help="Path to manifest/final_report JSON")
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=55.0)
    ap.add_argument("--filter", default="")
    ap.add_argument("--vga", default="s3-vision864", choices=["s3-vision864", "s3-trio64", "et4000ax", "std"])
    ap.add_argument("--resume", action="store_true", help="Resume from existing results.jsonl / report.json")
    args = ap.parse_args()

    pack_dir = Path(args.pack_dir)
    vhd_path = Path(args.vhd)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    man_path = Path(args.manifest) if args.manifest else (pack_dir / "manifest.json")
    manifest = json.loads(man_path.read_text())
    if args.filter:
        pat = re.compile(args.filter, re.I)
        manifest = [m for m in manifest if pat.search(m["title"]) or pat.search(m["short83"])]

    jsonl_path = out_dir / "results.jsonl"
    results_by_s83: dict[str, dict] = {}
    if args.resume:
        if (out_dir / "report.json").exists():
            for r in json.loads((out_dir / "report.json").read_text()):
                results_by_s83[r["short83"]] = r
        if jsonl_path.exists():
            for ln in jsonl_path.read_text(errors="replace").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    r = json.loads(ln)
                    results_by_s83[r["short83"]] = r
                except Exception:
                    pass
        if results_by_s83:
            print(f"Resuming sweep: {len(results_by_s83)}/{len(manifest)} games already tested.", flush=True)

    todo = [m for m in manifest if m["short83"] not in results_by_s83]

    use_vbe = args.vga == "std"
    direct_clean = not use_vbe
    work_root = out_dir / "_work"
    work_root.mkdir(parents=True, exist_ok=True)
    if direct_clean:
        print(f"Using zero-copy NATIVE S3 qcow2 overlays directly over {vhd_path.name} for {len(todo)} remaining games (of {len(manifest)})...", flush=True)
        backing = vhd_path
        go_map = {m["short83"]: "" for m in manifest}
    else:
        print(f"Preparing VBE test backing for {len(todo)} remaining games...", flush=True)
        backing, go_map = prepare_win3x_backing(vhd_path, manifest, work_root, use_vbe=True)

    done_count = len(manifest) - len(todo)
    with open(jsonl_path, "a", encoding="utf-8") as jf:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {
                ex.submit(test_one_game, item, backing, pack_dir, go_map[item["short83"]], out_dir, args.timeout, args.vga, direct_clean): item
                for item in todo
            }
            for fut in as_completed(futs):
                r = fut.result()
                results_by_s83[r["short83"]] = r
                done_count += 1
                jf.write(json.dumps(r) + "\n")
                jf.flush()
                print(f"  [{done_count:4d}/{len(manifest)}] {r['status']:17s} ({r['elapsed_s']:4.1f}s) {r['title']} — {r['reason']}", flush=True)

    results = [results_by_s83[m["short83"]] for m in manifest if m["short83"] in results_by_s83]
    results.sort(key=lambda x: x["index"])
    (out_dir / "report.json").write_text(json.dumps(results, indent=2))
    if not direct_clean:
        try:
            backing.unlink()
        except OSError:
            pass
    passed = sum(1 for r in results if r["status"] == "PASS_WIN3X")
    warned = sum(1 for r in results if r["status"] == "WARN_LOW_GFX")
    failed = len(results) - passed - warned
    print(f"\nSUMMARY: PASS={passed} WARN={warned} FAIL={failed} / {len(results)}", flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
