#!/usr/bin/env python3
r"""Direct-ZIP eXoDOS Native Sandbox Runner & 22-Game Automated Stress Verifier.

Uses the EXACT compiled C++14 exodos_container binary (shared with Main_MiSTer)
to prepare untouched eXoDOS v6 .zip archives into isolated FAT16/FAT32 VHDs,
on-the-fly FAT12 floppies / ISO9660 CDs, and Z:\ native DOSBox tools, then boots
them in custom MiSTer z486 QEMU 11.1.4 (S3 Trio64 + SB16/OPL3 + GUS GF1 +
MPU-401 + sysctl 8888h + PIT Mode 6/7 + Red Book CD-DA + @EXO: ATA 0xFA hypercalls).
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

SANDBOX_ROOT = Path(__file__).resolve().parent.parent
QEMU_BIN = SANDBOX_ROOT / "build" / "qemu-system-i386"
CONTAINER_BIN = SANDBOX_ROOT / "build" / "exodos_container"
BASE_ZIP = SANDBOX_ROOT / "roms" / "exodos_base.zip"
ROMS_DIR = SANDBOX_ROOT / "roms"
EXO_ZIPS_DIR = Path("/Volumes/exodos/eXoDOS/eXo/eXoDOS")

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

# (zip_name, category, menu_keys_sequence, use_conf)
# menu_keys_sequence: list of (delay_s, qmp_key) sent to navigate interactive run.bat CHOICE menus
SUITE_22: list[tuple[str, str, list[tuple[float, str]], bool]] = [
    ("DOOM (1993).zip", "GUS+DOS4GW+run.bat", [(6.0, "1"), (9.0, "ret")], True),
    ("Jazz Jackrabbit (1994).zip", "GUS+CONFIG_set", [(6.0, "2"), (9.0, "ret"), (12.0, "ret")], True),
    ("Lemmings 2 - The Tribes (1993).zip", "FAT16_INT25h+MountA", [(6.5, "2"), (14.0, "spc")], True),
    ("Wonderland (1990).zip", "Hardcoded_C+MountA", [(6.0, "1"), (10.0, "ret")], True),
    ("Commander Keen 6 - Aliens Ate My Baby Sitter! (1991).zip", "MultiFloppy_3xIMA", [(7.0, "ret"), (10.0, "spc")], True),
    ("Commander Keen 4 - Secret of the Oracle (1991).zip", "ZeroConfig_ZipOnly", [(7.0, "ret"), (10.0, "spc")], False),
    ("Digger (1983).zip", "8088_CYCLES_400", [(6.0, "1"), (9.0, "ret")], True),
    ("Might and Magic 2 - Gates to Another World (1988).zip", "BareMountC+LOADFIX", [(6.0, "ret"), (9.0, "ret")], True),
    ("Space Quest III - The Pirates of Pestulon (1989).zip", "MT32_SB_6way_Menu", [(6.0, "4"), (10.0, "ret")], True),
    ("Master of Orion (1993).zip", "EMS+SBPro2+CYCLES", [(6.0, "1"), (10.0, "ret")], True),
    ("Star Control II (1992).zip", "CD_dotdot+run.bat", [(6.0, "1"), (10.0, "ret")], True),
    ("Epic Pinball - The Complete Collection (1995).zip", "ISO_CD+GUS+CYCLES", [(6.0, "1"), (10.0, "ret")], True),
    ("Wing Commander (1990).zip", "CD_CUE+MT32+EMS", [(7.0, "n"), (10.0, "1"), (14.0, "ret")], True),
    ("Call of Cthulhu - Shadow of the Comet (1993).zip", "ISO_CD+HardcodedC", [(7.0, "1"), (12.0, "ret"), (16.0, "f1")], True),
    ("Alone in the Dark (1992).zip", "CD_CUE+2xFloppy+SBPro2", [(7.0, "1"), (11.0, "ret")], True),
    ("Gobliiins 1 (1991).zip", "SB_IRQ5+CD+2xFloppy", [(6.0, "2"), (11.0, "ret")], True),
    ("Flight Unlimited (1995).zip", "S3_VBE_UNIVBE_Untouched", [(9.0, "ret"), (13.0, "spc")], True),
    ("Transport Tycoon Deluxe (1995).zip", "PIT_Mode67+SBPro1+ISO", [(7.0, "1"), (11.0, "ret")], True),
    ("Day of the Tentacle (1993).zip", "NestedMountC+CD_CUE", [(7.0, "1"), (11.0, "ret")], True),
    ("Quake (1996).zip", "CDDA_CUE+DOS4GW+S3", [(7.0, "1"), (10.0, "1"), (14.0, "ret")], True),
    ("Duke Nukem 3D - Atomic Edition (1996).zip", "VESA_NoLFB+CD_CUE+GUS", [(7.0, "1"), (12.0, "ret")], True),
    ("Warcraft II - Tides of Darkness (1995).zip", "BareMountC+MultiCD_2xCUE", [(8.5, "ret"), (11.5, "ret"), (14.5, "1"), (22.0, "spc")], True),
    ("TetrOS (2004).zip", "PCBooter_Floppy_BootA", [(5.0, "ret"), (8.0, "spc")], True),
]


def prepare_zip(
    zip_path: Path,
    cache_dir: Path,
    conf_dir: Path | None = None,
) -> dict[str, Any]:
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


def _qesc(p: Any) -> str:
    """Escape commas for QEMU -drive file= option strings."""
    return str(p).replace(",", ",,")


def build_qemu_cmd(
    prep: dict[str, Any],
    overlay: Path | None,
    wav_path: Path | None,
    qmp_sock: Path | None,
    trace_path: Path | None,
    interactive: bool = False,
) -> list[str]:
    mem_mb = max(16, min(64, int(prep.get("memsize_mb") or 32)))
    if mem_mb == 63:
        mem_mb = 64

    cmd = [
        str(QEMU_BIN),
        "-M", "pc,pcspk-audiodev=aud0",
        "-cpu", "486",
        "-m", str(mem_mb),
        "-L", str(ROMS_DIR),
    ]
    if (SANDBOX_ROOT / "qemu-11.1.4" / "pc-bios").is_dir():
        cmd += ["-L", str(SANDBOX_ROOT / "qemu-11.1.4" / "pc-bios")]
    if Path("/opt/homebrew/share/qemu").is_dir():
        cmd += ["-L", "/opt/homebrew/share/qemu"]

    # Auto-select video card & matching VBIOS from dosbox.conf machine=
    # (1:1 parity with Main_MiSTer/support/x86/x86.cpp:460-463 and z486_MiSTer 20261222!)
    mach = (prep.get("machine") or "").lower().strip()
    if mach in ("svga_et4000", "svga_et3000"):
        cmd += ["-vga", "none", "-device", "et4000ax"]
    elif mach == "vgaonly":
        cmd += ["-vga", "std"]
        if (ROMS_DIR / "vgabios-ao486.bin").is_file():
            cmd += ["-global", f"VGA.romfile={ROMS_DIR / 'vgabios-ao486.bin'}"]
    else:
        cmd += ["-vga", "none", "-device", "s3-trio64"]

    if interactive:
        cmd += ["-display", "cocoa,zoom-to-fit=on", "-audiodev", "coreaudio,id=aud0"]
    else:
        cmd += ["-display", "none", "-audiodev", f"wav,id=aud0,path={wav_path}"]

    sb_irq = int(prep.get("sb_irq") or 7)
    sb_dma = int(prep.get("sb_dma") or 1)
    sb_hdma = int(prep.get("sb_hdma") or 5)
    if sb_hdma == 0:
        sb_hdma = 5
    cmd += [
        "-device", f"sb16,audiodev=aud0,irq={sb_irq},dma={sb_dma},dma16={sb_hdma}",
        "-device", "adlib,audiodev=aud0",
        "-device", "mister-mpu401",
        "-device", "mister-joystick",
        "-device", "mister-sysctl",
        "-serial", "none",
        "-parallel", "none",
        "-nic", "none",
    ]
    if prep.get("gus"):
        gus_irq = int(prep.get("gus_irq") or 5)
        cmd += ["-device", f"gus,audiodev=aud0,irq={gus_irq},dma=3,iobase=0x240"]

    if overlay:
        ov = _qesc(overlay)
        if str(overlay).lower().endswith(".qcow2"):
            cmd += ["-drive", f"file={ov},format=qcow2,if=ide,index=0,media=disk,backing.file.locking=off"]
        else:
            cmd += ["-drive", f"file={ov},format=vpc,snapshot=on,if=ide,index=0,media=disk"]

    flps = prep.get("floppies") or []
    if flps and Path(flps[0]).is_file():
        cmd += ["-drive", f"file={_qesc(flps[0])},format=raw,if=floppy,index=0,media=disk"]
    else:
        cmd += ["-drive", "if=floppy,index=0,media=disk"]

    cds = prep.get("cds") or []
    if cds and Path(cds[0]).is_file():
        cd0 = cds[0]
        fmt = "cue" if cd0.lower().endswith((".cue", ".ccd")) else "raw"
        cmd += ["-drive", f"file={_qesc(cd0)},format={fmt},if=ide,index=2,media=cdrom,readonly=on"]
    else:
        cmd += ["-drive", "if=ide,index=2,media=cdrom"]

    boot_order = "a" if prep.get("boot_floppy") else "c"
    cmd += ["-boot", f"order={boot_order}", "-no-reboot"]

    # Match z486 sysctl CPU throttling in QEMU when dosbox.conf specifies fixed numeric cycles
    # (prevents Borland TP7 Runtime Error 200 and 8088/286 speed bugs without patching games!)
    cyc_str = (prep.get("cycles") or "").lower().strip()
    if cyc_str and not cyc_str.startswith(("auto", "max")):
        import re as _re
        m_cyc = _re.search(r"\d+", cyc_str)
        if m_cyc:
            cyc_n = int(m_cyc.group(0))
            if 1 <= cyc_n <= 35000:
                shift = 3 if cyc_n >= 10000 else 4
                cmd += ["-icount", f"shift={shift},align=off"]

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


def _looks_like_text_mode(st: dict[str, Any]) -> bool:
    # 720x400 is VGA 9-dot text mode (80x25); 640x400 is CGA/EGA graphics (e.g. Digger, Keen 6)
    return st["w"] == 720 and st["h"] == 400 and st["colors"] <= 6


def test_one_zip(
    idx: int,
    zip_name: str,
    category: str,
    menu_keys: list[tuple[float, str]],
    use_conf: bool,
    cache_dir: Path,
    out_dir: Path,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    zip_path = EXO_ZIPS_DIR / zip_name
    # If testing zero-config mode, copy zip to isolated temp dir with no !dos/ sibling!
    tmp_zc: Path | None = None
    actual_zip = zip_path
    conf_dir: Path | None = EXO_ZIPS_DIR if use_conf else None
    if not use_conf:
        tmp_zc = Path(tempfile.mkdtemp(prefix="exodos_noconf_"))
        actual_zip = tmp_zc / zip_name
        os.symlink(zip_path, actual_zip)

    prep = prepare_zip(actual_zip, cache_dir, conf_dir=conf_dir)
    res: dict[str, Any] = {
        "index": idx,
        "zip": zip_name,
        "category": category,
        "short": prep.get("short_name", "?"),
        "prep_s": prep.get("prep_s", 0.0),
        "is_fat16": prep.get("is_fat16", False),
        "gus": prep.get("gus", False),
        "sb_irq": prep.get("sb_irq", 7),
        "cds": len(prep.get("cds") or []),
        "floppies": len(prep.get("floppies") or []),
        "status": "ERROR",
        "reason": "",
    }
    if not prep.get("ok"):
        res["reason"] = f"prep failed: {prep.get('error')}"
        return res

    td = Path(tempfile.mkdtemp(prefix=f"exodos_{res['short']}_"))
    overlay: Path | None = None
    if prep.get("c_vhd") and Path(prep["c_vhd"]).is_file():
        overlay = td / "overlay.qcow2"
        subprocess.run(
            ["qemu-img", "create", "-f", "qcow2", "-b", prep["c_vhd"], "-F", "vpc", str(overlay)],
            check=True,
            capture_output=True,
        )
    wav_path = td / "audio.wav"
    qmp_sock = td / "qmp.sock"
    trace_path = td / "atapi.trace"
    hyper_log = td / "hypercalls.jsonl"
    ppm_path = td / "shot.ppm"

    env = os.environ.copy()
    env["MISTER_EXO_CACHE_DIR"] = prep.get("game_cache_dir", "")
    env["MISTER_AO486_HOME"] = prep.get("game_cache_dir", "")
    env["MISTER_IMGSET_LOG"] = str(hyper_log)

    cmd = build_qemu_cmd(prep, overlay, wav_path, qmp_sock, trace_path, interactive=False)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
    best_stats: dict[str, Any] = {"w": 0, "h": 0, "colors": 0, "nonblack_pct": 0.0}
    best_rgb: tuple[int, int, bytes] | None = None
    sent_keys: set[int] = set()

    stderr_txt = ""
    try:
        sock = qmp_connect(qmp_sock, timeout=10.0)
        t0 = time.time()
        gfx_seen_at: float | None = None

        while time.time() - t0 < timeout_s:
            if proc.poll() is not None:
                break
            el = time.time() - t0
            for ki, (kdelay, kname) in enumerate(menu_keys):
                if ki not in sent_keys and el >= kdelay:
                    try:
                        qmp_send_key(sock, kname)
                    except Exception:
                        pass
                    sent_keys.add(ki)

            if el >= 4.0:
                try:
                    qmp_cmd(sock, "screendump", {"filename": str(ppm_path)})
                    w, h, rgb = _parse_ppm(ppm_path)
                    st = _frame_stats(w, h, rgb)
                    is_gfx = (not _looks_like_text_mode(st)) and st["colors"] >= 4 and st["nonblack_pct"] >= 3.0
                    # Prefer rich graphics frame over text mode
                    score_new = (10000 if is_gfx else 0) + st["colors"] * 10 + int(st["nonblack_pct"])
                    old_gfx = (not _looks_like_text_mode(best_stats)) and best_stats["colors"] >= 4 and best_stats["nonblack_pct"] >= 3.0
                    score_old = (10000 if old_gfx else 0) + best_stats["colors"] * 10 + int(best_stats["nonblack_pct"])
                    if score_new > score_old or (not old_gfx and not is_gfx and st["nonblack_pct"] >= 0.5):
                        best_stats = st
                        best_rgb = (w, h, rgb)
                    if is_gfx and gfx_seen_at is None:
                        gfx_seen_at = el
                    if gfx_seen_at is not None and (el - gfx_seen_at) >= 4.0 and st["colors"] >= 10:
                        break
                except Exception:
                    pass
            time.sleep(1.5)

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
        png_path = out_dir / f"{idx:02d}_{res['short']}.png"
        _write_png(png_path, best_rgb[0], best_rgb[1], best_rgb[2])
        res["png"] = str(png_path)

    res["frame"] = best_stats
    res["audio"] = analyze_wav(wav_path)
    res["atapi"] = analyze_atapi_trace(trace_path, stderr_txt)
    if hyper_log.is_file():
        res["hypercalls"] = [ln.strip() for ln in hyper_log.read_text().splitlines() if ln.strip()]
    else:
        res["hypercalls"] = []

    is_gfx = (not _looks_like_text_mode(best_stats)) and best_stats["colors"] >= 4 and best_stats["nonblack_pct"] >= 2.0
    if is_gfx:
        res["status"] = "PASS_GFX"
        res["reason"] = f"{best_stats['w']}x{best_stats['h']} {best_stats['colors']}c fill={best_stats['nonblack_pct']}%"
    elif best_stats["nonblack_pct"] >= 1.0:
        res["status"] = "PASS_TEXT"
        res["reason"] = f"text {best_stats['w']}x{best_stats['h']} {best_stats['colors']}c"
    else:
        res["status"] = "FAIL"
        res["reason"] = f"blank {best_stats['w']}x{best_stats['h']}"

    # Cleanup temp files
    for f in (overlay, wav_path, qmp_sock, trace_path, hyper_log, ppm_path):
        try:
            if f and f.exists():
                f.unlink()
        except Exception:
            pass
    try:
        td.rmdir()
    except Exception:
        pass
    if tmp_zc:
        try:
            actual_zip.unlink()
            tmp_zc.rmdir()
        except Exception:
            pass
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description="eXoDOS Direct-ZIP Sandbox Runner & Stress Suite")
    ap.add_argument("--suite", action="store_true", help="Run the full 22-game stress suite")
    ap.add_argument("--smoke", nargs="+", help="Run specific ShortNames or zip substrings from SUITE_22")
    ap.add_argument("--run", help="Launch a single untouched eXoDOS .zip interactively in QEMU Cocoa")
    ap.add_argument("--cache", default="/tmp/exodos_sandbox_cache", help="Persistent cache dir")
    ap.add_argument("--out", default="/tmp/exodos_stress_out", help="Output PNGs & report dir")
    ap.add_argument("--jobs", type=int, default=4, help="Parallel QEMU workers")
    ap.add_argument("--timeout", type=float, default=30.0, help="Seconds per game")
    args = ap.parse_args()

    cache_dir = Path(args.cache)
    out_dir = Path(args.out)

    if args.run:
        zp = Path(args.run)
        if not zp.is_file():
            zp = EXO_ZIPS_DIR / args.run
        prep = prepare_zip(zp, cache_dir, conf_dir=EXO_ZIPS_DIR)
        print(json.dumps(prep, indent=2))
        if not prep.get("ok"):
            return 1
        td = Path(tempfile.mkdtemp(prefix="exodos_run_"))
        overlay = None
        if prep.get("c_vhd") and Path(prep["c_vhd"]).is_file():
            overlay = td / "overlay.qcow2"
            subprocess.run(
                ["qemu-img", "create", "-f", "qcow2", "-b", prep["c_vhd"], "-F", "vpc", str(overlay)],
                check=True,
            )
        env = os.environ.copy()
        env["MISTER_EXO_CACHE_DIR"] = prep.get("game_cache_dir", "")
        env["MISTER_AO486_HOME"] = prep.get("game_cache_dir", "")
        cmd = build_qemu_cmd(prep, overlay, None, None, None, interactive=True)
        print("Launching:", " ".join(cmd))
        return subprocess.call(cmd, env=env)

    selected = []
    if args.smoke:
        for i, item in enumerate(SUITE_22, 1):
            if any(s.lower() in item[0].lower() or s.lower() in item[1].lower() for s in args.smoke):
                selected.append((i, *item))
    elif args.suite:
        selected = [(i, *item) for i, item in enumerate(SUITE_22, 1)]
    else:
        ap.print_help()
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        futs = [
            ex.submit(test_one_zip, idx, zname, cat, keys, uconf, cache_dir, out_dir, args.timeout)
            for idx, zname, cat, keys, uconf in selected
        ]
        for fut in as_completed(futs):
            r = fut.result()
            results.append(r)
            hc = len(r.get("hypercalls") or [])
            aud = r.get("audio", {})
            print(
                f"[{r['index']:02d}] {r['status']:9s} {r['short']:10s} "
                f"FAT16={int(r['is_fat16'])} GUS={int(r['gus'])} IRQ={r['sb_irq']} "
                f"CD={r['cds']} FDD={r['floppies']} HC={hc} "
                f"aud={aud.get('rms', 0):.0f} | {r['reason']} ({r['category']})",
                flush=True,
            )

    results.sort(key=lambda x: x["index"])
    (out_dir / "results.json").write_text(json.dumps(results, indent=2))
    passed = sum(1 for r in results if r["status"] == "PASS_GFX")
    print(f"\n=== SUMMARY: {passed}/{len(results)} PASS_GFX ===")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
