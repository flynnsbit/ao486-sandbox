#!/usr/bin/env python3
"""End-to-end live DOS unit test for all Z:\\ native DOSBox tools & @EXO: hypercalls.

Builds a tiny synthetic eXoDOS .zip containing a test CD ISO and a test FAT12 floppy,
boots into real MS-DOS 7.1 on FAT16 in QEMU, runs every Z:\\ tool live at runtime
(including hot-mounting D: via Z:\\IMGMOUNT and A: via Z:\\MOUNT, verifying DIR D:\\
and DIR A:\\ actually read the hot-mounted files!), and writes results to C:\\ZTEST.LOG
and MISTER_IMGSET_LOG.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import zipfile

SANDBOX_ROOT = Path("/Users/flynnsbit/Projects/ao486-sandbox")
QEMU_BIN = SANDBOX_ROOT / "build" / "qemu-system-i386"
CONTAINER_BIN = SANDBOX_ROOT / "build" / "exodos_container"
BASE_ZIP = SANDBOX_ROOT / "roms" / "exodos_base.zip"
ROMS_DIR = SANDBOX_ROOT / "roms"


def main() -> int:
    td = Path(tempfile.mkdtemp(prefix="ztools_unit_"))
    try:
        # 1. Build a tiny ISO9660 + FAT12 test directory using exodos_container's real flow!
        # Put a marker file in ZT/cd_src/HELLO_CD.TXT and ZT/fdd_src/HELLO_FD.TXT
        zip_path = td / "ZToolTest.zip"
        conf_root = td / "!dos" / "ZT"
        conf_root.mkdir(parents=True)

        # dosbox.conf pre-stages mount_a.img & mount_d.iso via mount a / mount d,
        # AND we also test LIVE Z:\IMGMOUNT and Z:\MOUNT after booting!
        (conf_root / "dosbox.conf").write_text(
            "[dosbox]\n"
            "machine=svga_s3\n"
            "memsize=32\n"
            "[cpu]\n"
            "cycles=auto\n"
            "[sblaster]\n"
            "sbtype=sb16\n"
            "irq=7\n"
            "dma=1\n"
            "hdma=5\n"
            "[gus]\n"
            "gus=true\n"
            "[dos]\n"
            "xms=true\n"
            "ems=true\n"
            "umb=true\n"
            "[autoexec]\n"
            "mount c .\\eXoDOS\\ZT\n"
            "mount a .\\eXoDOS\\ZT\\fdd_src -t floppy\n"
            "mount d .\\eXoDOS\\ZT\\cd_src -t cdrom -label ZTESTCD\n"
            "c:\n"
            "call ztest.bat\n"
        )

        ztest_bat = (
            "@echo off\r\n"
            "echo === ZTEST START === > C:\\ZTEST.LOG\r\n"
            "Z:\\VER.COM SET 5 0\r\n"
            "IF NOT ERRORLEVEL 1 echo VER_RC=0 >> C:\\ZTEST.LOG\r\n"
            "Z:\\CYCLES.COM 3000\r\n"
            "IF NOT ERRORLEVEL 1 echo CYCLES_RC=0 >> C:\\ZTEST.LOG\r\n"
            "Z:\\CONFIG.COM -set \"mididevice=mt32\"\r\n"
            "IF NOT ERRORLEVEL 1 echo CONFIG_RC=0 >> C:\\ZTEST.LOG\r\n"
            "Z:\\MIXER.COM MASTER 85:85 SB 100:100\r\n"
            "IF NOT ERRORLEVEL 1 echo MIXER_RC=0 >> C:\\ZTEST.LOG\r\n"
            "Z:\\LOADFIX.COM\r\n"
            "IF NOT ERRORLEVEL 1 echo LOADFIX_TSR_RC=0 >> C:\\ZTEST.LOG\r\n"
            "Z:\\LOADFIX.COM -f\r\n"
            "IF NOT ERRORLEVEL 1 echo LOADFIX_FREE_RC=0 >> C:\\ZTEST.LOG\r\n"
            "Z:\\KEYB.COM us\r\n"
            "Z:\\IPXNET.COM\r\n"
            "Z:\\RESCAN.COM\r\n"
            "echo --- CD TEST --- >> C:\\ZTEST.LOG\r\n"
            "Z:\\IMGMOUNT.COM D mount_d.iso -t cdrom\r\n"
            "IF NOT ERRORLEVEL 1 echo IMGMOUNT_CD_RC=0 >> C:\\ZTEST.LOG\r\n"
            "IF EXIST D:\\HELLO_CD.TXT echo CD_FILE_OK >> C:\\ZTEST.LOG\r\n"
            "echo --- FLOPPY TEST --- >> C:\\ZTEST.LOG\r\n"
            "Z:\\MOUNT.COM A fdd_src -t floppy\r\n"
            "IF NOT ERRORLEVEL 1 echo MOUNT_FDD_RC=0 >> C:\\ZTEST.LOG\r\n"
            "IF EXIST A:\\HELLO_FD.TXT echo FDD_FILE_OK >> C:\\ZTEST.LOG\r\n"
            "Z:\\EXOEXIT.COM\r\n"
            "echo === ZTEST DONE === >> C:\\ZTEST.LOG\r\n"
        )

        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("ZT/ztest.bat", ztest_bat)
            zf.writestr("ZT/cd_src/HELLO_CD.TXT", "Hello from on-the-fly ISO9660!\r\n")
            zf.writestr("ZT/fdd_src/HELLO_FD.TXT", "Hello from on-the-fly FAT12!\r\n")

        cache_dir = td / "cache"
        p = subprocess.run(
            [
                str(CONTAINER_BIN),
                "--zip", str(zip_path),
                "--base", str(BASE_ZIP),
                "--cache", str(cache_dir),
                "--conf-dir", str(td),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        prep = json.loads(p.stdout.strip().splitlines()[-1])
        assert prep["ok"], prep
        assert prep["is_fat16"], "Expected FAT16 VHD"
        assert len(prep["cds"]) == 1 and prep["cds"][0].endswith("mount_d.iso"), prep
        assert len(prep["floppies"]) == 1 and prep["floppies"][0].endswith("mount_a.img"), prep

        # Boot QEMU with EMPTY CD & EMPTY FLOPPY initially to PROVE live hot-mount via Z:\IMGMOUNT & Z:\MOUNT!
        hyper_log = td / "hc.jsonl"
        env = os.environ.copy()
        env["MISTER_EXO_CACHE_DIR"] = prep["game_cache_dir"]
        env["MISTER_AO486_HOME"] = prep["game_cache_dir"]
        env["MISTER_IMGSET_LOG"] = str(hyper_log)

        cmd = [
            str(QEMU_BIN),
            "-M", "pc",
            "-cpu", "486",
            "-m", "32",
            "-L", str(ROMS_DIR),
        ]
        if Path("/opt/homebrew/share/qemu").is_dir():
            cmd += ["-L", "/opt/homebrew/share/qemu"]
        cmd += [
            "-vga", "none", "-device", "s3-trio64",
            "-display", "none",
            "-audiodev", "none,id=aud0",
            "-device", "sb16,audiodev=aud0,irq=7,dma=1,dma16=5",
            "-device", "gus,audiodev=aud0,irq=5,dma=3,iobase=0x240",
            "-device", "mister-mpu401",
            "-device", "mister-sysctl",
            "-drive", f"file={prep['c_vhd']},format=vpc,if=ide,index=0,media=disk",
            "-drive", "if=floppy,index=0,media=disk",
            "-drive", "if=ide,index=2,media=cdrom",
            "-boot", "order=c",
            "-no-reboot",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
        # Poll hyper_log until EXIT arrives (up to 20s)
        t0 = time.time()
        while time.time() - t0 < 20.0:
            if hyper_log.is_file() and '"EXIT"' in hyper_log.read_text():
                time.sleep(1.0)
                break
            time.sleep(0.5)
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except Exception:
            proc.kill()

        # Read C:\ZTEST.LOG straight back from the FAT16 VHD!
        zlog = subprocess.check_output(
            ["mtype", "-i", f"{prep['c_vhd']}@@32256", "::/ZTEST.LOG"],
            text=True,
        )
        hcs = [json.loads(ln) for ln in hyper_log.read_text().splitlines() if ln.strip()] if hyper_log.is_file() else []
        print("=== C:\\ZTEST.LOG ===")
        print(zlog)
        print(f"=== HYPERCALLS ({len(hcs)}) ===")
        for h in hcs:
            print(" ", h["dev"], h["status"], h["req"])

        checks = [
            ("ZTEST DONE", "=== ZTEST DONE ===" in zlog),
            ("CD_FILE_OK (live hot-mounted ISO9660 readable via D:\\!)", "CD_FILE_OK" in zlog),
            ("FDD_FILE_OK (live hot-mounted FAT12 readable via A:\\!)", "FDD_FILE_OK" in zlog),
            ("IMGMOUNT_CD_RC=0", "IMGMOUNT_CD_RC=0" in zlog),
            ("MOUNT_FDD_RC=0", "MOUNT_FDD_RC=0" in zlog),
            ("LOADFIX_TSR_RC=0", "LOADFIX_TSR_RC=0" in zlog),
            ("LOADFIX_FREE_RC=0", "LOADFIX_FREE_RC=0" in zlog),
            ("CYCLES hypercall logged", any(h["dev"] == "CYCLES" for h in hcs)),
            ("CONFIG hypercall logged", any(h["dev"] == "CONFIG" for h in hcs)),
            ("MIXER hypercall logged", any(h["dev"] == "MIXER" for h in hcs)),
            ("IMGMOUNT mounted logged", any(h["dev"] == "@EXO:IMGMOUNT" and h["status"] == "mounted" for h in hcs)),
            ("MOUNT mounted logged", any(h["dev"] == "@EXO:MOUNT" and h["status"] == "mounted" for h in hcs)),
            ("EXIT hypercall logged", any(h["dev"] == "EXIT" for h in hcs)),
        ]
        failed = [name for name, ok in checks if not ok]
        print("\n=== UNIT TEST ASSERTIONS ===")
        for name, ok in checks:
            print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        return 0 if not failed else 1
    finally:
        subprocess.run(["rm", "-rf", str(td)], check=False)


if __name__ == "__main__":
    raise SystemExit(main())
