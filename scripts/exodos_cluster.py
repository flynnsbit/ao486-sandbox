#!/usr/bin/env python3
"""
Distributed eXoDOS v6 Full-Library Verification Cluster (Mac + Linux Workers).

Uses the EXACT compiled C++14 `exodos_container` binary (shared with Main_MiSTer)
and custom MiSTer-parity `qemu-system-i386` across all workers (`node-worker1`,
`node-worker2`, and local macOS). Untouched eXoDOS `.zip` archives and `!dos/`
configs are never modified.

Modes:
  --mode coordinator : Serves work queue, streams zips/configs over LAN, logs
                       append-only JSONL results + screenshots, tracks live ETA.
  --mode worker      : Pulls tasks from coordinator, runs `exodos_container` +
                       `qemu-system-i386` in parallel, uploads results & PNGs.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import test_exodos_zip as ez  # noqa: E402
import test_exodos_100 as t100  # noqa: E402

# Text-mode game indicators (distinguishes genuine 80x25 text/ASCII games from
# stuck run.bat menus or DOS errors, without hardcoding game titles).
TEXT_GAME_UI_RE = re.compile(
    r"(score\s*[:=\d]|scoring|moves\s*[:=]|moves\s+left|turns?\s*[:=]|lives\s*[:=\d]|level\s*[:=\d]|"
    r"points\s*[:=\d]|balls\s*[:=\d]|hi\s*[:=]\s*\d|round\s+\d+|"
    r"high\s*score|copyright|all\s+rights\s+reserved|hit\s+points|gold\s*[:=]|"
    r"north|south|east|west|inventory|you\s+are\s+(in|at|standing|on)|you\s+won\b|"
    r"command\s*[-=]*>|what\s+do\s+you\s+want\s+to\s+do|what\s+next\s*\??|"
    r"how\s+many\s+players|enter\s+your\s+name|please\s+enter\s+your\s+name|your\s+3\s+letter\s+initials|"
    r"players?\s+turn|play\s+again|standard\s+life|elucidate|"
    r"press\s+any\s+key\s+to\s+(begin|start|play|continue)|"
    r"game\s+controls|total\s+games|velocity\s*[:=?]|enter\s+your\s+move|start\s+the\s+mission|"
    r"new\s+game|load\s+game|restore\s+game|instructions|story|chapter|"
    r"player\s*1|1\s*player|difficulty|beginner|intermediate|advanced)",
    re.I,
)
RUNBAT_MENU_RE = re.compile(
    r"(please\s+choose\s*:|press\s+1\s+for\s+|press\s+\d+\s+to\s+quit|"
    r"choice\s+/c:|starting\s+windows\s+95|booting\s+from\s+hard\s+disk|"
    r"himem\s+is\s+testing|shsucdx|vide-cdd|cd-rom\s+drive\s+#0|ultrinit|sbsetup|ctmouse|"
    r"what\s+type\s+of\s+screen|color\s+graphics\s+or\s+\(?m\)?onochrome|"
    r"no\s+systemdisk|please\s+insert)",
    re.I,
)


def _encode_png(rgb_tuple: tuple[int, int, bytes] | None, full_res: bool) -> str:
    if not rgb_tuple:
        return ""
    w, h, rgb = rgb_tuple
    if Image is not None:
        im = Image.frombytes("RGB", (w, h), rgb)
        if not full_res and (w > 320 or h > 240):
            im = im.resize((320, 200), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    # Pure-stdlib fallback (zero PIL dependency!)
    import struct, zlib
    if not full_res and w >= 640 and h >= 400:
        # Fast 2x downsample (640x400 -> 320x200)
        nw, nh = w // 2, h // 2
        rows = bytearray()
        for y in range(nh):
            rows.append(0)
            src_row = (y * 2) * w * 3
            for x in range(nw):
                p = src_row + (x * 2) * 3
                rows.extend(rgb[p : p + 3])
        w, h = nw, nh
    else:
        rows = bytearray()
        stride = w * 3
        for y in range(h):
            rows.append(0)
            rows.extend(rgb[y * stride : (y + 1) * stride])
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + _chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + _chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


def run_single_game_worker(
    item: dict[str, Any],
    zip_path: Path,
    conf_root: Path,
    cache_dir: Path,
    timeout_s: float = 36.0,
) -> tuple[dict[str, Any], str]:
    """Run one game completely isolated and return (result_dict, png_b64)."""
    short = item["short"]
    idx = int(item["index"])
    game_cache = cache_dir / f"g_{idx:05d}_{short}"
    game_cache.mkdir(parents=True, exist_ok=True)

    prep = ez.prepare_zip(zip_path, game_cache, conf_dir=conf_root)
    res: dict[str, Any] = {
        "index": idx,
        "short": short,
        "zip": item["zip"],
        "size_mb": item.get("size_mb", 0.0),
        "prep_s": prep.get("prep_s", 0.0),
        "machine": prep.get("machine", item.get("machine", "")),
        "is_fat16": prep.get("is_fat16", True),
        "gus": bool(prep.get("gus", False)),
        "sb_irq": prep.get("sb_irq", 7),
        "ems": bool(prep.get("ems", True)),
        "xms": bool(prep.get("xms", True)),
        "cds": len(prep.get("cds") or []),
        "floppies": len(prep.get("floppies") or []),
        "boot_floppy": bool(prep.get("boot_floppy", False)),
        "boot_hdd": bool(prep.get("boot_hdd", False)),
        "status": "ERROR",
        "reason": "",
        "keys_sent": [],
        "error_line": "",
        "last_text": [],
        "frame": {"w": 0, "h": 0, "colors": 0, "nonblack_pct": 0.0},
        "audio": {"bytes": 0, "rms": 0.0, "peak": 0, "active_pct": 0.0},
        "hypercalls": [],
        "atapi_illegal": [],
    }
    if not prep.get("ok"):
        res["status"] = "FAIL_PREP"
        res["reason"] = f"prep failed: {prep.get('error', 'unknown')}"
        shutil.rmtree(game_cache, ignore_errors=True)
        return res, ""

    td = Path(tempfile.mkdtemp(prefix=f"exo_{short}_", dir=str(cache_dir)))
    overlay: Path | None = None
    if prep.get("c_vhd") and Path(prep["c_vhd"]).is_file():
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

    cmd = ez.build_qemu_cmd(prep, overlay, wav_path, qmp_sock, trace_path, interactive=False)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )

    best_stats: dict[str, Any] = {"w": 0, "h": 0, "colors": 0, "nonblack_pct": 0.0}
    best_rgb: tuple[int, int, bytes] | None = None
    last_text: list[str] = []
    prev_text_sig = ""
    same_text_polls = 0
    prompt_polls = 0
    gfx_frames_seen = 0
    saw_bios_text = False
    gfx_entered_at: float | None = None
    last_key_at = 0.0
    keys_sent: list[str] = []
    early_error = ""
    qmp: Any = None

    try:
        t_start = time.time()
        while time.time() - t_start < 12.0:
            if proc.poll() is not None:
                break
            if qmp_sock.exists():
                try:
                    qmp = ez.qmp_connect(qmp_sock, timeout=4.0)
                    break
                except Exception:
                    pass
            time.sleep(0.1)

        if qmp is None:
            stderr_txt = ""
            if proc.poll() is not None and proc.stderr:
                stderr_txt = proc.stderr.read().decode("latin-1", errors="ignore")[:300]
            res["status"] = "FAIL_QEMU"
            res["reason"] = f"QMP connect failed (rc={proc.poll()}): {stderr_txt}"
            return res, ""

        t0 = time.time()
        last_poll = 0.0
        while time.time() - t0 < timeout_s:
            if proc.poll() is not None:
                break
            now = time.time()
            elapsed = now - t0
            if now - last_poll < 1.25:
                time.sleep(0.12)
                continue
            last_poll = now

            try:
                ez.qmp_cmd(qmp, "screendump", {"filename": str(ppm_path)})
            except Exception:
                break
            if not ppm_path.is_file():
                continue
            try:
                w, h, rgb = ez._parse_ppm(ppm_path)
            except Exception:
                continue
            st = ez._frame_stats(w, h, rgb)
            is_text_mode = (w == 720 and h == 400) or (w in (320, 360) and h == 400 and st["nonblack_pct"] < 0.2)
            if w == 720 and h == 400:
                saw_bios_text = True
            # Only treat sparse 640x480 as SeaBIOS pre-boot splash BEFORE BIOS text has ever appeared
            # (after BIOS text, 640x480 2c is genuine VGA Mode 11h/12h wireframe/mono graphics, e.g. DigiCube!)
            is_placeholder = (not saw_bios_text) and (w == 640 and h == 480 and st["colors"] <= 2 and st["nonblack_pct"] <= 0.5)
            is_gfx = (not is_text_mode) and (not is_placeholder) and w >= 320 and h >= 200 and st["nonblack_pct"] >= 0.2

            if is_gfx:
                gfx_frames_seen += 1
                if gfx_entered_at is None:
                    gfx_entered_at = elapsed
                if (
                    st["colors"] > best_stats["colors"]
                    or (st["colors"] == best_stats["colors"] and st["nonblack_pct"] > best_stats["nonblack_pct"])
                    or (best_stats["w"] == 720 and best_stats["h"] == 400)
                ):
                    best_stats = st
                    best_rgb = (w, h, rgb)
                if gfx_frames_seen == 1 and elapsed < timeout_s - 4.0:
                    try:
                        ez.qmp_send_key(qmp, "ret")
                    except Exception:
                        pass
                elif gfx_frames_seen >= 3 and (elapsed - gfx_entered_at) >= 3.8 and best_stats["nonblack_pct"] >= 2.0:
                    break
                continue

            # Text mode inspection (0xB8000 color VGA, fallback to 0xB0000 monochrome MDA)
            lines = t100.read_vga_text(qmp, vram_bin, 0xB8000)
            ne = t100._nonempty_lines(lines)
            if not ne:
                lines_mda = t100.read_vga_text(qmp, vram_bin, 0xB0000)
                ne_mda = t100._nonempty_lines(lines_mda)
                if ne_mda:
                    lines, ne = lines_mda, ne_mda
            if ne:
                last_text = ne[-15:]
            if (
                best_rgb is None
                or best_stats["nonblack_pct"] < 1.0
                or (best_stats["w"] == 720 and st["nonblack_pct"] >= best_stats["nonblack_pct"])
                or (best_stats["w"] == 720 and st["colors"] > best_stats["colors"])
            ):
                best_stats = st
                best_rgb = (w, h, rgb)

            err_ln = t100.detect_error_text(lines)
            if err_ln and not early_error:
                early_error = err_ln

            if t100.is_dos_prompt_stopped(lines) and elapsed >= 3.5:
                prompt_polls += 1
                if prompt_polls >= 2:
                    break
            else:
                prompt_polls = 0

            sig = "\n".join(ne[-10:])
            if sig == prev_text_sig:
                same_text_polls += 1
            else:
                prev_text_sig = sig
                same_text_polls = 0

            if elapsed >= 4.0 and (now - last_key_at) >= 2.2 and not t100.is_dos_prompt_stopped(lines):
                choice = t100.choose_menu_key(lines, prep, same_text_polls)
                if choice:
                    qk, reason = choice
                    try:
                        ez.qmp_send_key(qmp, qk)
                        keys_sent.append(f"{elapsed:.1f}s:{qk}({reason})")
                        last_key_at = now
                    except Exception:
                        pass

        # Check exit/hypercalls/audio
        if hyper_log.is_file():
            for ln in hyper_log.read_text(encoding="latin-1", errors="ignore").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    res["hypercalls"].append(json.loads(ln))
                except Exception:
                    pass

        stderr_txt = ""
        if proc.poll() is None:
            try:
                ez.qmp_cmd(qmp, "quit")
            except Exception:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                proc.wait(timeout=2.0)
        if proc.stderr:
            try:
                stderr_txt = proc.stderr.read().decode("latin-1", errors="ignore")
            except Exception:
                pass

        res["keys_sent"] = keys_sent
        res["last_text"] = last_text
        res["frame"] = best_stats
        res["error_line"] = early_error
        atapi_info = ez.analyze_atapi_trace(trace_path, stderr_txt)
        res["atapi_illegal"] = atapi_info.get("atapi_illegal", [])[:10]
        res["audio"] = ez.analyze_wav(wav_path)

        # Classification
        if gfx_frames_seen >= 1 and best_stats["w"] > 0 and not (best_stats["w"] == 720 and best_stats["h"] == 400):
            res["status"] = "PASS_GFX"
            res["reason"] = f"{best_stats['w']}x{best_stats['h']} {best_stats['colors']}c fill={best_stats['nonblack_pct']}%"
        elif early_error:
            res["status"] = "FAIL_ERROR"
            res["reason"] = early_error
        elif prompt_polls >= 2 or t100.is_dos_prompt_stopped(last_text):
            res["status"] = "FAIL_PROMPT"
            res["reason"] = "dropped to DOS prompt: " + " | ".join(last_text[-3:])
        else:
            joined_txt = "\n".join(last_text)
            if short in t100.PURE_TEXT_SHORTS and len(last_text) >= 2:
                res["status"] = "PASS_TEXT_GAME"
                res["reason"] = f"text-game {best_stats['w']}x{best_stats['h']} lines={len(last_text)}"
            elif (
                (len(last_text) >= 3 or best_stats["nonblack_pct"] >= 2.5)
                and not RUNBAT_MENU_RE.search(joined_txt)
                and (best_stats["colors"] >= 3 or TEXT_GAME_UI_RE.search(joined_txt))
            ):
                res["status"] = "PASS_TEXT_UI"
                res["reason"] = f"text-ui {best_stats['w']}x{best_stats['h']} {best_stats['colors']}c lines={len(last_text)}"
            elif best_stats["w"] == 720 and best_stats["h"] == 400:
                res["status"] = "FAIL_TEXT_STUCK"
                res["reason"] = "stuck in text 720x400: " + " | ".join(last_text[-3:])
            elif best_stats["nonblack_pct"] < 0.4:
                res["status"] = "FAIL_BLANK"
                res["reason"] = f"blank screen {best_stats['w']}x{best_stats['h']} fill={best_stats['nonblack_pct']}%"
            else:
                res["status"] = "FAIL_OTHER"
                res["reason"] = f"unclassified {best_stats}"

        full_res = not res["status"].startswith("PASS")
        png_b64 = _encode_png(best_rgb, full_res=full_res)
        return res, png_b64
    finally:
        if qmp:
            try:
                qmp.close()
            except Exception:
                pass
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                proc.wait(timeout=2.0)
            except Exception:
                pass
        shutil.rmtree(td, ignore_errors=True)
        shutil.rmtree(game_cache, ignore_errors=True)


# =============================================================================
# Coordinator Server (runs on Mac with /Volumes/exodos mounted)
# =============================================================================
class ClusterState:
    def __init__(
        self,
        catalog_path: Path,
        zips_root: Path,
        out_dir: Path,
        failed_only: bool = False,
        only_shorts: set[str] | None = None,
        max_big_inflight: int = 2,
    ):
        self.zips_root = zips_root
        self.out_dir = out_dir
        self.shots_dir = out_dir / "shots"
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = out_dir / "results.jsonl"
        self.lock = threading.Lock()
        self.max_big_inflight = max_big_inflight
        self.t_start = time.time()
        self.session_done = 0

        raw_cat = json.loads(catalog_path.read_text(encoding="utf-8"))
        # Assign stable 1-based indices
        self.all_items: dict[str, dict[str, Any]] = {}
        for i, item in enumerate(raw_cat, 1):
            item["index"] = i
            self.all_items[item["short"]] = item

        # Load existing results (latest wins per short name)
        self.results: dict[str, dict[str, Any]] = {}
        if self.jsonl_path.is_file():
            for ln in self.jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    row = json.loads(ln)
                    self.results[row["short"]] = row
                except Exception:
                    pass

        # Build pending queue (small/medium first, big > 400 MB interleaved safely)
        pending: list[dict[str, Any]] = []
        for i, item in enumerate(raw_cat, 1):
            s = item["short"]
            if only_shorts and s not in only_shorts:
                continue
            prev = self.results.get(s)
            if failed_only:
                if prev and prev.get("status", "").startswith("PASS"):
                    continue
            else:
                if prev and prev.get("status", "").startswith("PASS"):
                    continue
                if prev and not failed_only and not only_shorts:
                    # Skip already tested games when resuming an interrupted sweep
                    continue
            pending.append(item)

        # Sort smallest -> largest so rapid progress happens immediately and big CD games
        # never cause early bottlenecks
        pending.sort(key=lambda x: (x.get("size_mb", 0.0), x["index"]))
        self.pending: list[dict[str, Any]] = pending
        self.inflight: dict[str, tuple[str, float, float]] = {}  # short -> (worker, claimed_at, size_mb)
        self.total_target = len(raw_cat) if not only_shorts else len(only_shorts)
        print(
            f"[COORD] Loaded {len(raw_cat)} games | already recorded: {len(self.results)} | "
            f"pending queue: {len(self.pending)}",
            flush=True,
        )

    def _reclaim_expired(self) -> None:
        now = time.time()
        expired = [s for s, (_, ts, sz) in self.inflight.items() if now - ts > (420.0 if sz > 400 else 180.0)]
        for s in expired:
            w, _, _ = self.inflight.pop(s)
            print(f"[COORD] Reclaiming expired lease for {s} (from {w})", flush=True)
            self.pending.insert(0, self.all_items[s])

    def claim(self, worker: str, max_mb: float = 999999.0, prefer_big: bool = False) -> dict[str, Any] | None:
        with self.lock:
            self._reclaim_expired()
            if not self.pending:
                return None
            big_active = sum(1 for _, _, sz in self.inflight.values() if sz > 400.0)
            chosen_idx = None
            indices = range(len(self.pending) - 1, -1, -1) if prefer_big else range(len(self.pending))
            for idx in indices:
                item = self.pending[idx]
                sz = float(item.get("size_mb", 0.0))
                if sz > max_mb:
                    continue
                if sz > 400.0 and big_active >= self.max_big_inflight:
                    continue
                chosen_idx = idx
                break
            if chosen_idx is None:
                # If remaining items exceed this worker's max_mb, let it finish cleanly if nothing smaller remains
                has_smaller = any(float(x.get("size_mb", 0.0)) <= max_mb for x in self.pending)
                if not has_smaller and not any(sz <= max_mb for _, _, sz in self.inflight.values()):
                    return None
                return {"wait": True}
            item = self.pending.pop(chosen_idx)
            self.inflight[item["short"]] = (worker, time.time(), float(item.get("size_mb", 0.0)))

        # Read dosbox.conf outside lock
        conf_p = self.zips_root / "!dos" / item["short"] / "dosbox.conf"
        conf_b64 = ""
        if conf_p.is_file():
            try:
                conf_b64 = base64.b64encode(conf_p.read_bytes()).decode("ascii")
            except Exception:
                pass
        return {
            "index": item["index"],
            "short": item["short"],
            "zip": item["zip"],
            "size_mb": item.get("size_mb", 0.0),
            "machine": item.get("machine", "svga_s3"),
            "conf_b64": conf_b64,
        }

    def report(self, worker: str, result: dict[str, Any], png_b64: str) -> None:
        short = result["short"]
        idx = int(result["index"])
        result["worker"] = worker
        if png_b64:
            try:
                png_path = self.shots_dir / f"{idx:05d}_{short}.png"
                png_path.write_bytes(base64.b64decode(png_b64))
                result["png"] = str(png_path)
            except Exception:
                pass
        with self.lock:
            self.inflight.pop(short, None)
            self.results[short] = result
            self.session_done += 1
            with self.jsonl_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(result) + "\n")
            if self.session_done % 50 == 0 or not self.pending:
                self._print_progress()

    def _print_progress(self) -> None:
        elapsed = max(1.0, time.time() - self.t_start)
        rate = self.session_done / (elapsed / 60.0)
        rem = len(self.pending) + len(self.inflight)
        eta = rem / rate if rate > 0.1 else 0.0
        counts = Counter(r.get("status", "?") for r in self.results.values())
        passed = sum(v for k, v in counts.items() if k.startswith("PASS"))
        failed = len(self.results) - passed
        print(
            f"[PROGRESS] {len(self.results)}/{self.total_target} done "
            f"(PASS={passed} FAIL={failed} inflight={len(self.inflight)} pending={len(self.pending)}) | "
            f"{rate:.1f} games/min | ETA={eta:.1f} min | {dict(counts.most_common(6))}",
            flush=True,
        )

    def status_summary(self) -> dict[str, Any]:
        with self.lock:
            self._reclaim_expired()
            elapsed = max(1.0, time.time() - self.t_start)
            rate = self.session_done / (elapsed / 60.0)
            rem = len(self.pending) + len(self.inflight)
            counts = Counter(r.get("status", "?") for r in self.results.values())
            passed = sum(v for k, v in counts.items() if k.startswith("PASS"))
            workers = Counter(w.split("-")[0] for w, _, _ in self.inflight.values())
            return {
                "recorded": len(self.results),
                "total": self.total_target,
                "passed": passed,
                "failed": len(self.results) - passed,
                "pending": len(self.pending),
                "inflight": len(self.inflight),
                "active_hosts": dict(workers),
                "session_done": self.session_done,
                "rate_per_min": round(rate, 2),
                "eta_min": round(rem / rate, 1) if rate > 0.1 else None,
                "counts": dict(counts.most_common()),
                "done": len(self.pending) == 0 and len(self.inflight) == 0,
            }


def run_coordinator(args: argparse.Namespace) -> int:
    only_set = set(args.only) if args.only else None
    state = ClusterState(
        catalog_path=Path(args.catalog),
        zips_root=Path(args.zips_root),
        out_dir=Path(args.out),
        failed_only=args.failed_only,
        only_shorts=only_set,
        max_big_inflight=args.max_big,
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *a: Any) -> None:
            return

        def _send_json(self, code: int, obj: Any) -> None:
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/status":
                self._send_json(200, state.status_summary())
                return
            if self.path.startswith("/zip/"):
                name = urllib.parse.unquote(self.path[5:])
                if "/" in name or "\\" in name or name in (".", "..") or name.startswith("/"):
                    self.send_error(403)
                    return
                zp = state.zips_root / name
                if not zp.is_file():
                    self.send_error(404)
                    return
                sz = zp.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(sz))
                self.end_headers()
                try:
                    with zp.open("rb") as f:
                        while True:
                            chunk = f.read(1024 * 1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except BrokenPipeError:
                    pass
                return
            self.send_error(404)

        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(ln) if ln > 0 else b"{}"
            try:
                req = json.loads(body.decode("utf-8"))
            except Exception:
                self.send_error(400)
                return
            if self.path == "/claim":
                max_mb = float(req.get("max_mb", 999999.0))
                prefer_big = bool(req.get("prefer_big", False))
                item = state.claim(req.get("worker", "unknown"), max_mb=max_mb, prefer_big=prefer_big)
                if item is None:
                    self._send_json(200, {"done": True})
                else:
                    self._send_json(200, item)
                return
            if self.path == "/report":
                state.report(req.get("worker", "unknown"), req["result"], req.get("png_b64", ""))
                self._send_json(200, {"ok": True})
                return
            self.send_error(404)

    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    srv.daemon_threads = True
    print(f"[COORD] Listening on 0.0.0.0:{args.port} (out={args.out})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


# =============================================================================
# Worker Node (runs on node-worker1, node-worker2, and Mac)
# =============================================================================
def _http_post_json(url: str, payload: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_zip(coord: str, zip_name: str, dst: Path) -> None:
    url = f"{coord}/zip/{urllib.parse.quote(zip_name)}"
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=600.0) as resp:
                exp_len = int(resp.headers.get("Content-Length") or 0)
                with dst.open("wb") as out:
                    shutil.copyfileobj(resp, out, length=1024 * 1024)
            got_len = dst.stat().st_size
            if exp_len > 0 and got_len != exp_len:
                raise IOError(f"truncated download for {zip_name}: got {got_len} != expected {exp_len}")
            return
        except Exception as e:
            last_err = e
            try:
                dst.unlink(missing_ok=True)
            except Exception:
                pass
            time.sleep(1.5 * (attempt + 1))
    assert last_err is not None
    raise last_err


def run_worker(args: argparse.Namespace) -> int:
    host = args.name or socket.gethostname().split(".")[0]
    coord = args.coord.rstrip("/")
    cache_dir = Path(args.cache_dir)
    big_dir = Path(args.big_cache_dir) if args.big_cache_dir else cache_dir
    local_zips = Path(args.local_zips) if args.local_zips else None
    cache_dir.mkdir(parents=True, exist_ok=True)
    big_dir.mkdir(parents=True, exist_ok=True)

    stop_ev = threading.Event()
    done_cnt = [0]
    cnt_lock = threading.Lock()

    def thread_loop(tid: int) -> None:
        wname = f"{host}-{tid:02d}"
        while not stop_ev.is_set():
            try:
                job = _http_post_json(
                    f"{coord}/claim",
                    {"worker": wname, "max_mb": args.max_mb, "prefer_big": args.prefer_big},
                )
            except Exception as e:
                print(f"[{wname}] claim error: {e}", flush=True)
                time.sleep(3.0)
                continue
            if job.get("done"):
                return
            if job.get("wait"):
                time.sleep(2.0)
                continue

            short = job["short"]
            sz = float(job.get("size_mb", 0.0))
            w_root = (big_dir if sz > 500.0 else cache_dir) / f"w_{tid:02d}_{short}"
            shutil.rmtree(w_root, ignore_errors=True)
            w_root.mkdir(parents=True, exist_ok=True)
            try:
                # Stage dosbox.conf
                conf_root = w_root / "conf_root"
                conf_dir = conf_root / "!dos" / short
                conf_dir.mkdir(parents=True, exist_ok=True)
                if job.get("conf_b64"):
                    (conf_dir / "dosbox.conf").write_bytes(base64.b64decode(job["conf_b64"]))

                # Locate or download zip
                if local_zips and (local_zips / job["zip"]).is_file():
                    zpath = local_zips / job["zip"]
                else:
                    zpath = w_root / job["zip"]
                    _download_zip(coord, job["zip"], zpath)

                res, png_b64 = run_single_game_worker(
                    job,
                    zpath,
                    conf_root,
                    w_root,
                    timeout_s=args.timeout,
                )
            except Exception as e:
                res = {
                    "index": job["index"],
                    "short": short,
                    "zip": job["zip"],
                    "size_mb": sz,
                    "status": "FAIL_WORKER_EXC",
                    "reason": str(e)[:300],
                }
                png_b64 = ""
            finally:
                shutil.rmtree(w_root, ignore_errors=True)

            # Report back with retries
            for attempt in range(5):
                try:
                    _http_post_json(
                        f"{coord}/report",
                        {"worker": wname, "result": res, "png_b64": png_b64},
                        timeout=60.0,
                    )
                    break
                except Exception as e:
                    print(f"[{wname}] report retry {attempt+1} for {short}: {e}", flush=True)
                    time.sleep(2.0)

            with cnt_lock:
                done_cnt[0] += 1
                if done_cnt[0] % 25 == 0:
                    print(f"[{host}] completed {done_cnt[0]} games (last: {short} -> {res.get('status')})", flush=True)

    threads = [threading.Thread(target=thread_loop, args=(i + 1,), daemon=True) for i in range(args.jobs)]
    for t in threads:
        t.start()
    try:
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        stop_ev.set()
    print(f"[{host}] Worker finished ({done_cnt[0]} games processed).", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Distributed eXoDOS v6 Verification Cluster")
    ap.add_argument("--mode", choices=["coordinator", "worker"], required=True)
    # Coordinator args
    ap.add_argument("--catalog", default="/Users/flynnsbit/.gemini/antigravity/brain/a9907b87-91bb-428d-804d-1c1280cfb48a/scratch/exodos_full_catalog.json")
    ap.add_argument("--zips-root", default="/Volumes/exodos/eXoDOS/eXo/eXoDOS")
    ap.add_argument("--out", default="/Users/flynnsbit/.gemini/antigravity/brain/a9907b87-91bb-428d-804d-1c1280cfb48a/exodos_7666")
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--max-big", type=int, default=2, help="Max concurrent >400MB games cluster-wide")
    ap.add_argument("--failed-only", action="store_true")
    ap.add_argument("--only", nargs="+", default=None)
    # Worker args
    ap.add_argument("--coord", default="http://192.168.1.126:18765")
    ap.add_argument("--name", default="")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=36.0)
    ap.add_argument("--cache-dir", default="/tmp/exo_worker_cache")
    ap.add_argument("--big-cache-dir", default="")
    ap.add_argument("--local-zips", default="")
    ap.add_argument("--max-mb", type=float, default=999999.0, help="Max zip size in MB this worker will claim")
    ap.add_argument("--prefer-big", action="store_true", help="Prefer largest zips first (ideal for local SMB host)")
    args = ap.parse_args()

    if args.mode == "coordinator":
        return run_coordinator(args)
    return run_worker(args)


if __name__ == "__main__":
    raise SystemExit(main())
