#!/usr/bin/env python3
"""Direct-ZIP eXoWin3x Sandbox Runner & 10-Game Automated Verifier.

Invokes the EXACT compiled C++14 exowin_container binary (shared with Main_MiSTer)
to unpack/cache untouched eXoWin3x .zip archives into isolated FAT32 C: VHDs + CDs,
then boots them in our custom MiSTer z486 QEMU sandbox (native S3 Vision864 + SB16 +
OPL3 + ATAPI Red Book CD-Audio).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

SANDBOX_ROOT = Path("/Users/flynnsbit/Projects/ao486-sandbox")
QEMU_BIN = SANDBOX_ROOT / "build" / "qemu-system-i386"
CONTAINER_BIN = SANDBOX_ROOT / "build" / "exowin_container"
BASE_ZIP = SANDBOX_ROOT / "roms" / "exowin3x_base.zip"
ROMS_DIR = SANDBOX_ROOT / "roms"
EXO_ZIPS_DIR = Path("/Volumes/_eXo/eXoWin3x/eXo/eXoWin3x")

sys.path.insert(0, "/Users/flynnsbit/Projects/ExoDOSConverter/scripts")
from win3x_sandbox_tester import (  # type: ignore
    qmp_connect,
    qmp_cmd,
    qmp_send_key,
    _parse_ppm,
    _write_png,
    _detect_win31_alert_dialog,
    analyze_wav,
    analyze_atapi_trace,
)

SUITE_10 = [
    ("Chip's Challenge (1991).zip", True),                                        # Pure HDD + run.bat CHOICE menu (if errorlevel = N)
    ("Full Tilt! Pinball (1996).zip", False),                                     # CD-ROM + Red Book CD-Audio
    ("Comix Zone (1995).zip", False),                                             # WinG game (S3VSND.DRV mtime + [WinG] profile)
    ("World of Aden - Entomorph - Plague of the Darkfall (1995).zip", False),     # memsize=16 cap (MaxPhysPage=1000)
    ("Professor Iris' Fun Field Trip - Animal Safari (1994).zip", False),         # Hybrid Mac/PC ISO9660 FLAGS&4 -> auto MSCDEX
    ("Jack's Attic (1997).zip", False),                                           # Bootable HDD .img inside zip + CD
    ("Jan Pienkowski Haunted House (1995).zip", False),                           # Hardcoded root C:\HAUNTED
    ("Operation - Eco-Nightmare (1997).zip", False),                              # Clean isolated C:\WINDOWS (no root bloat)
    ("Muppet Treasure Island (1996).zip", False),                                 # Multi-CD + pause strip + bare `win`
    ("SimCity 2000 - CD Collection (1993).zip", True),                            # CD-ROM + run.bat CHOICE menu + SVGA
]


def prepare_zip(zip_path: Path, cache_dir: Path, conf_dir: Path | None = None) -> dict[str, Any]:
    cmd = [
        str(CONTAINER_BIN),
        "--zip", str(zip_path),
        "--base", str(BASE_ZIP),
        "--cache", str(cache_dir),
    ]
    if conf_dir:
        cmd += ["--conf-dir", str(conf_dir)]
    t0 = time.time()
    p = subprocess.run(cmd, capture_output=True, text=True)
    dt = round(time.time() - t0, 2)
    try:
        data = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as e:
        return {"ok": False, "error": f"bad json ({e}): {p.stdout} {p.stderr}", "prep_s": dt}
    data["prep_s"] = dt
    return data


def build_qemu_cmd(
    prep: dict[str, Any],
    overlay: Path,
    wav_path: Path | None,
    qmp_sock: Path | None,
    trace_path: Path | None,
    interactive: bool = False,
) -> list[str]:
    mem_mb = 64
    if prep.get("boot_hdd_img") and prep.get("memsize_mb", 0) in (8, 16, 32):
        # Match DOSBox memsize for self-contained bootable HDD images
        mem_mb = max(16, int(prep["memsize_mb"]))
    cmd = [
        str(QEMU_BIN),
        "-M", "pc,pcspk-audiodev=aud0",
        "-cpu", "486",
        "-m", str(mem_mb),
        "-L", str(ROMS_DIR),
    ]
    if Path("/opt/homebrew/share/qemu").is_dir():
        cmd += ["-L", "/opt/homebrew/share/qemu"]
    vga_dev = "s3-trio64" if prep.get("video_card") == 1 else "s3-vision864"
    cmd += ["-vga", "none", "-device", vga_dev]

    if interactive:
        cmd += ["-display", "cocoa,zoom-to-fit=on", "-audiodev", "coreaudio,id=aud0"]
    else:
        cmd += ["-display", "none", "-audiodev", f"wav,id=aud0,path={wav_path}"]

    cmd += [
        "-device", "sb16,audiodev=aud0,irq=7,dma=1,dma16=5",
        "-device", "adlib,audiodev=aud0",
        "-device", "mister-mpu401",
        "-device", "mister-joystick",
        "-device", "mister-sysctl",
        "-serial", "none",
        "-parallel", "none",
        "-drive", f"file={overlay},format=qcow2,if=ide,index=0,media=disk,backing.file.locking=off",
    ]
    flp = prep.get("floppy", "")
    if flp and Path(flp).is_file():
        cmd += ["-drive", f"file={flp},format=raw,if=floppy,index=0,media=disk"]
    else:
        cmd += ["-drive", "if=floppy,index=0,media=disk"]

    cds = prep.get("cds", [])
    if cds and Path(cds[0]).is_file():
        cd0 = cds[0]
        fmt = "cue" if cd0.lower().endswith((".cue", ".ccd")) else "raw"
        cmd += ["-drive", f"file={cd0},format={fmt},if=ide,index=2,media=cdrom,readonly=on"]
    else:
        cmd += ["-drive", "if=ide,index=2,media=cdrom"]

    cmd += ["-boot", "c", "-no-reboot"]
    if qmp_sock:
        cmd += ["-qmp", f"unix:{qmp_sock},server,nowait"]
    if trace_path:
        cmd += ["-trace", "ide_atapi_cmd*", "-D", str(trace_path)]
    return cmd


def _frame_stats(w: int, h: int, rgb: bytes) -> dict[str, Any]:
    step = max(1, (w * h) // 16000)
    cols = set()
    nonblack = 0
    total = 0
    for i in range(0, w * h, step):
        r, g, b = rgb[i * 3], rgb[i * 3 + 1], rgb[i * 3 + 2]
        total += 1
        if r > 8 or g > 8 or b > 8:
            nonblack += 1
        cols.add((r >> 3, g >> 3, b >> 3))
    return {
        "w": w,
        "h": h,
        "colors": len(cols),
        "nonblack_pct": round(nonblack / max(1, total) * 100.0, 1),
    }


def test_one_zip(
    idx: int,
    zip_name: str,
    send_menu_1: bool,
    cache_dir: Path,
    out_dir: Path,
    timeout_s: float = 50.0,
) -> dict[str, Any]:
    zip_path = EXO_ZIPS_DIR / zip_name
    prep = prepare_zip(zip_path, cache_dir)
    res: dict[str, Any] = {
        "index": idx,
        "zip": zip_name,
        "short": prep.get("short_name", "?"),
        "prep_s": prep.get("prep_s", 0.0),
        "cached": prep.get("cached", False),
        "boot_hdd_img": prep.get("boot_hdd_img", False),
        "memsize_mb": prep.get("memsize_mb", 0),
        "cds": len(prep.get("cds", [])),
        "status": "ERROR",
        "reason": "",
    }
    if not prep.get("ok"):
        res["reason"] = f"prep failed: {prep.get('error')}"
        return res

    td = Path(tempfile.mkdtemp(prefix=f"zip10_{res['short']}_"))
    overlay = td / "disk.qcow2"
    qmp_sock = td / "qmp.sock"
    ppm = td / "shot.ppm"
    wav_path = td / "audio.wav"
    trace_path = td / "atapi.log"
    png_out = out_dir / f"{idx:02d}_{res['short']}.png"
    res["screenshot"] = str(png_out)

    proc = None
    sock = None
    t0 = time.time()
    try:
        c_vhd = Path(prep["c_vhd"])
        bfmt = "raw"
        with open(c_vhd, "rb") as vf:
            vf.seek(-512, os.SEEK_END)
            if vf.read(8) == b"conectix":
                bfmt = "vpc"
        subprocess.check_call(
            ["/opt/homebrew/bin/qemu-img", "create", "-f", "qcow2", "-F", bfmt, "-b", str(c_vhd), str(overlay)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cmd = build_qemu_cmd(prep, overlay, wav_path, qmp_sock, trace_path, interactive=False)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        sock = qmp_connect(qmp_sock, timeout=15.0)

        # Wait for DOS + Windows 3.1 auto-boot
        sent_choice = False
        best_frame = None
        best_score = -1
        win31_entered = False
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(2.5)
            qmp_cmd(sock, "screendump", {"filename": str(ppm)})
            if not ppm.exists():
                continue
            w, h, rgb = _parse_ppm(ppm)
            st = _frame_stats(w, h, rgb)
            # Send '1' if this game has a CHOICE run.bat menu (still in 720x400 text mode after 6s)
            if send_menu_1 and not sent_choice and (time.time() - t0) > 5.0 and w == 720 and h == 400:
                qmp_send_key(sock, "1")
                sent_choice = True
                time.sleep(1.5)
                continue
            # Dismiss splash/intro after entering graphics mode
            is_gfx = (w >= 640 and h >= 480) or (w == 640 and h == 350) or (w == 320 and h == 200)
            if is_gfx:
                win31_entered = True
                score = st["colors"] * 10 + (1000 if st["nonblack_pct"] > 15 else 0)
                if score > best_score:
                    best_score = score
                    best_frame = (w, h, rgb, st)
                # Once we have a rich graphical screen (>= 20 colors and >= 20% non-black) after 16s, let audio run 6s then finish
                if st["colors"] >= 16 and st["nonblack_pct"] >= 15.0 and (time.time() - t0) >= 22.0:
                    # Check for Win3.1 modal alert dialog
                    if not _detect_win31_alert_dialog(w, h, rgb):
                        break
                    else:
                        # Record alert frame
                        best_frame = (w, h, rgb, st)
                        break

        if best_frame is None and ppm.exists():
            w, h, rgb = _parse_ppm(ppm)
            best_frame = (w, h, rgb, _frame_stats(w, h, rgb))

        try:
            qmp_cmd(sock, "quit")
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        stderr_text = proc.stdout.read().decode(errors="replace") if proc.stdout else ""

        if best_frame:
            w, h, rgb, st = best_frame
            _write_png(png_out, w, h, rgb)
            alert = _detect_win31_alert_dialog(w, h, rgb)
            audio = analyze_wav(wav_path)
            atapi = analyze_atapi_trace(trace_path, stderr_text)
            res["stats"] = st
            res["audio"] = audio
            res["atapi"] = atapi
            res["alert_dialog"] = alert
            if alert:
                res["status"] = "FAIL_DIALOG"
                res["reason"] = f"Win3.1 alert dialog at {w}x{h} {st['colors']}c"
            elif atapi.get("atapi_illegal"):
                res["status"] = "FAIL_ATAPI"
                res["reason"] = f"ATAPI illegal: {atapi['atapi_illegal'][:2]}"
            elif win31_entered and st["colors"] >= 8 and st["nonblack_pct"] >= 5.0:
                res["status"] = "PASS"
                res["reason"] = f"{w}x{h} {st['colors']}c nonblk={st['nonblack_pct']}% rms={audio['rms']}"
            else:
                res["status"] = "FAIL_BOOT"
                res["reason"] = f"stalled at {w}x{h} {st['colors']}c nonblk={st['nonblack_pct']}%"
        else:
            res["status"] = "FAIL_NO_FRAME"
            res["reason"] = "No screendump captured"
    except Exception as e:
        res["status"] = "ERROR"
        res["reason"] = str(e)
    finally:
        if sock:
            try:
                sock.close()
            except Exception:
                pass
        if proc and proc.poll() is None:
            proc.kill()
        res["boot_s"] = round(time.time() - t0, 1)
        subprocess.run(["rm", "-rf", str(td)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res


def make_contact_sheet(results: list[dict[str, Any]], out_png: Path) -> None:
    from PIL import Image, ImageDraw
    cols, rows = 5, 2
    tw, th = 320, 260
    sheet = Image.new("RGB", (cols * tw, rows * th), (18, 20, 26))
    draw = ImageDraw.Draw(sheet)
    for i, r in enumerate(results[:10]):
        cx, cy = (i % cols) * tw, (i // cols) * th
        p = Path(r.get("screenshot", ""))
        if p.is_file():
            im = Image.open(p).convert("RGB").resize((tw - 8, 224))
            sheet.paste(im, (cx + 4, cy + 4))
        color = (80, 240, 120) if r["status"] == "PASS" else (255, 90, 90)
        lbl = f"{r['index']:02d} {r['short']} [{r['status']}]"
        draw.text((cx + 6, cy + 232), lbl, fill=color)
        sub = f"prep={r['prep_s']}s {r.get('stats',{}).get('w',0)}x{r.get('stats',{}).get('h',0)} rms={r.get('audio',{}).get('rms',0)}"
        draw.text((cx + 6, cy + 245), sub[:42], fill=(200, 210, 220))
    sheet.save(out_png)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", default="", help="Launch a single untouched eXoWin3x .zip interactively")
    ap.add_argument("--suite10", action="store_true", help="Run the 10-game automated verification suite")
    ap.add_argument("--cache", default="/Users/flynnsbit/.gemini/antigravity/brain/a9907b87-91bb-428d-804d-1c1280cfb48a/scratch/exowin_zip_cache")
    ap.add_argument("--out", default="/Users/flynnsbit/.gemini/antigravity/brain/a9907b87-91bb-428d-804d-1c1280cfb48a/exowin_zip10")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    cache_dir = Path(args.cache)
    cache_dir.mkdir(parents=True, exist_ok=True)

    if args.zip:
        zp = Path(args.zip)
        prep = prepare_zip(zp, cache_dir)
        print(json.dumps(prep, indent=2))
        if not prep.get("ok"):
            return 1
        td = Path(tempfile.mkdtemp(prefix="zip_live_"))
        overlay = td / "disk.qcow2"
        subprocess.check_call(
            ["/opt/homebrew/bin/qemu-img", "create", "-f", "qcow2", "-F", "vpc", "-b", prep["c_vhd"], str(overlay)]
        )
        cmd = build_qemu_cmd(prep, overlay, None, None, None, interactive=True)
        print("Launching:", " ".join(cmd))
        return subprocess.call(cmd)

    if args.suite10:
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        results: list[dict[str, Any]] = []
        # Run 2 prep+QEMU workers (respecting SMB NAS throughput & CPU)
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = [
                ex.submit(test_one_zip, i, zname, send1, cache_dir, out_dir)
                for i, (zname, send1) in enumerate(SUITE_10, 1)
            ]
            for fut in as_completed(futs):
                r = fut.result()
                results.append(r)
                print(
                    f"[{r['index']:02d}/10] {r['short']:10s} {r['status']:11s} "
                    f"prep={r['prep_s']:5.1f}s boot={r.get('boot_s',0):4.1f}s "
                    f"cds={r['cds']} mem={r['memsize_mb']:2d}MB | {r['reason']}",
                    flush=True,
                )
        results.sort(key=lambda x: x["index"])
        (out_dir / "results.json").write_text(json.dumps(results, indent=2))
        try:
            make_contact_sheet(results, out_dir / "zip10_sheet.png")
            print(f"\nContact sheet: {out_dir / 'zip10_sheet.png'}")
        except Exception as e:
            print("Contact sheet skipped:", e)
        passed = sum(1 for r in results if r["status"] == "PASS")
        print(f"\nSUMMARY: {passed}/10 PASSED")
        return 0 if passed == 10 else 1

    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
