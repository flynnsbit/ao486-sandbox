#!/usr/bin/env python3
"""MiSTer z486 / AO486 Hardware Parity Verification Suite.

Part 1 — Direct Bare-Metal/DOS Hardware Register & Audio Probe (HWPROBE.COM):
  Verifies every z486_MiSTer hardware subsystem directly from real MS-DOS inside QEMU:
    1. S3 Vision864 PCI + Extended CRTC (CR2D/CR2E/CR30 ID, 7-bit CR6A, 8514/A GP_STAT=0x0400)
    2. SB16 CT1741 DSP v4.05, Mixer 0x80 SBCTL.EXE (0xAD/0xAE) IRQ preservation, Mixer 0x81, IRQ7
    3. Dual-Bank OPL3 (0x388-0x38B): OPL3 status=0x00, timer overflow=0xC0, Bank 1 FM synthesis
    4. MPU-401 UART MIDI (0x330-0x331): Reset 0xFF -> 0xFE ACK, UART 0x3F -> 0xFE ACK, MIDI TX
    5. PC Speaker (PIT Ch2 + Port 0x61): audible 440 Hz tone in captured WAV
    6. ATAPI Red Book CD-DA + CUE (Full Tilt! 2 23-track + TIM 2 PREGAP 00:02:00):
       - 0x43 READ TOC format=0 & format=2 (Raw TOC)
       - 0x51 READ DISC INFO (actual last track = 23)
       - 0x5A MODE SENSE Page 0x0E (PC=0/1/2) + 0x55 MODE SELECT live volume write/readback
       - 0x47 PLAY AUDIO MSF with BCL=0 (NONDATA), 0x42 READ SUB-CHANNEL (SubQ=0 & SubQ=1:
         accurate track=9, rel_MSF starts at 00:00:xx, advancing), 0x4B PAUSE/RESUME, 0x4E STOP
       - Bit-exact Red Book PCM audio verified in captured WAV
       - PREGAP 00:02:00 CUE Track 02 MSF = 04:44:48 (file 04:40:48 + 2s pregap + 2s lead-in)
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

SANDBOX_ROOT = Path("/Users/flynnsbit/Projects/ao486-sandbox")
QEMU_BIN = SANDBOX_ROOT / "build" / "qemu-system-i386"
ROMS_DIR = SANDBOX_ROOT / "roms"
QEMU_IMG = "/opt/homebrew/bin/qemu-img"
MCOPY = "/opt/homebrew/bin/mcopy"
MFORMAT = "/opt/homebrew/bin/mformat"


class Asm16:
    """Minimal 16-bit real-mode x86 assembler for DOS .COM (origin 0x0100)."""

    def __init__(self, org: int = 0x0100) -> None:
        self.org = org
        self.buf = bytearray()
        self.labels: dict[str, int] = {}
        self.fixups: list[tuple[int, str, str]] = []  # (offset, label, kind)

    @property
    def pc(self) -> int:
        return self.org + len(self.buf)

    def label(self, name: str) -> None:
        self.labels[name] = self.pc

    def emit(self, *bs: int) -> None:
        self.buf.extend(bs)

    def emit_bytes(self, data: bytes) -> None:
        self.buf.extend(data)

    def dw(self, v: int) -> None:
        self.buf.extend(struct.pack("<H", v & 0xFFFF))

    def db_str(self, s: str) -> None:
        self.buf.extend(s.encode("ascii") + b"\x00")

    def call(self, lbl: str) -> None:
        self.emit(0xE8)
        self.fixups.append((len(self.buf), lbl, "rel16"))
        self.dw(0)

    def jmp(self, lbl: str) -> None:
        self.emit(0xE9)
        self.fixups.append((len(self.buf), lbl, "rel16"))
        self.dw(0)

    def jcc8(self, op: int, lbl: str) -> None:
        self.emit(op)
        self.fixups.append((len(self.buf), lbl, "rel8"))
        self.emit(0)

    def mov_si_lbl(self, lbl: str) -> None:
        self.emit(0xBE)
        self.fixups.append((len(self.buf), lbl, "abs16"))
        self.dw(0)

    def mov_di_lbl(self, lbl: str) -> None:
        self.emit(0xBF)
        self.fixups.append((len(self.buf), lbl, "abs16"))
        self.dw(0)

    def mov_ax(self, v: int) -> None:
        self.emit(0xB8); self.dw(v)

    def mov_bx(self, v: int) -> None:
        self.emit(0xBB); self.dw(v)

    def mov_cx(self, v: int) -> None:
        self.emit(0xB9); self.dw(v)

    def mov_dx(self, v: int) -> None:
        self.emit(0xBA); self.dw(v)

    def mov_al(self, v: int) -> None:
        self.emit(0xB0, v & 0xFF)

    def mov_ah(self, v: int) -> None:
        self.emit(0xB4, v & 0xFF)

    def out_dx_al(self) -> None:
        self.emit(0xEE)

    def in_al_dx(self) -> None:
        self.emit(0xEC)

    def out_dx_ax(self) -> None:
        self.emit(0xEF)

    def in_ax_dx(self) -> None:
        self.emit(0xED)

    def link(self) -> bytes:
        for pos, lbl, kind in self.fixups:
            if lbl not in self.labels:
                raise KeyError(f"Undefined label: {lbl}")
            target = self.labels[lbl]
            if kind == "abs16":
                struct.pack_into("<H", self.buf, pos, target & 0xFFFF)
            elif kind == "rel16":
                rel = target - (self.org + pos + 2)
                struct.pack_into("<h", self.buf, pos, rel)
            elif kind == "rel8":
                rel = target - (self.org + pos + 1)
                if not (-128 <= rel <= 127):
                    raise ValueError(f"rel8 out of range ({rel}) to {lbl}")
                self.buf[pos] = rel & 0xFF
        return bytes(self.buf)


def build_hwprobe_com() -> bytes:
    """Assemble HWPROBE.COM: exercises S3, SB16, OPL3 Bank 1, MPU-401, PCSPK, ATAPI CD-DA."""
    a = Asm16(0x0100)

    # Helper macros
    def ser_puts(lbl: str) -> None:
        a.mov_si_lbl(lbl)
        a.call("ser_puts")

    def ser_hex8_al() -> None:
        a.call("ser_hex8")

    def ser_hex16_ax() -> None:
        a.call("ser_hex16")

    def ser_nl() -> None:
        a.mov_al(10)
        a.call("ser_putc")

    def out8(port: int, val: int) -> None:
        a.mov_dx(port)
        a.mov_al(val)
        a.out_dx_al()

    def in8(port: int) -> None:
        a.mov_dx(port)
        a.in_al_dx()

    def crtc_wr(idx: int, val: int) -> None:
        out8(0x3D4, idx)
        out8(0x3D5, val)

    def crtc_rd(idx: int) -> None:
        out8(0x3D4, idx)
        in8(0x3D5)

    def opl_wr(port_base: int, reg: int, val: int) -> None:
        out8(port_base, reg)
        a.call("io_delay")
        out8(port_base + 1, val)
        a.call("io_delay")

    # Entry: initialize COM1 (0x3F8) 115200 8N1
    out8(0x3F9, 0x00)
    out8(0x3FB, 0x80)
    out8(0x3F8, 0x01)
    out8(0x3F9, 0x00)
    out8(0x3FB, 0x03)
    out8(0x3FA, 0x00)

    # --- TEST 1: S3 Vision864 Extended CRTC + 7-bit CR6A + 8514/A GP_STAT ---
    crtc_wr(0x38, 0x48)
    crtc_wr(0x39, 0xA5)
    ser_puts("s_s3_id")
    crtc_rd(0x2D); ser_hex8_al()
    crtc_rd(0x2E); ser_hex8_al()
    crtc_rd(0x30); ser_hex8_al()
    ser_nl()

    # 7-bit CR6A test: save, write 0x5F, readback, restore
    crtc_rd(0x6A)
    a.emit(0x50)  # push ax
    crtc_wr(0x6A, 0x5F)
    crtc_rd(0x6A)
    a.emit(0x50)  # push result
    ser_puts("s_s3_cr6a")
    a.emit(0x58)  # pop result
    ser_hex8_al()
    ser_nl()
    a.emit(0x58)  # pop saved CR6A
    a.mov_dx(0x3D5)
    a.emit(0x50)
    out8(0x3D4, 0x6A)
    a.emit(0x58)
    a.mov_dx(0x3D5)
    a.out_dx_al()

    # 8514/A ADVFUNC_CNTL (0x4AE8) = 1 -> readback 0x4AE8 + GP_STAT (0x9AE8)
    a.mov_dx(0x4AE8); a.mov_ax(0x0001); a.out_dx_ax()
    a.mov_dx(0x4AE8); a.in_ax_dx(); a.emit(0x50)
    ser_puts("s_s3_advfunc")
    a.emit(0x58); ser_hex16_ax(); ser_nl()

    a.mov_dx(0x9AE8); a.in_ax_dx()
    a.emit(0x50)
    ser_puts("s_s3_gpstat")
    a.emit(0x58)
    ser_hex16_ax()
    ser_nl()

    # 8514/A Solid Rect Fill (y=200, x=10..13, color=0x5A) + Screen-to-CPU PIX_TRANS (0xE2E8) Readback!
    a.mov_dx(0xBEE8); a.mov_ax(0x1000); a.out_dx_ax()  # clip_y1 = 0
    a.mov_dx(0xBEE8); a.mov_ax(0x2000); a.out_dx_ax()  # clip_x1 = 0
    a.mov_dx(0xBEE8); a.mov_ax(0x31DF); a.out_dx_ax()  # clip_y2 = 479
    a.mov_dx(0xBEE8); a.mov_ax(0x427F); a.out_dx_ax()  # clip_x2 = 639
    a.mov_dx(0xBEE8); a.mov_ax(0xA000); a.out_dx_ax()  # pix_cntl = 0 (FRGD_MIX)
    a.mov_dx(0xBAE8); a.mov_ax(0x0027); a.out_dx_ax()  # foremix = SRC_FRGD | REPLACE
    a.mov_dx(0xAAE8); a.mov_ax(0xFFFF); a.out_dx_ax()  # writemask = all
    a.mov_dx(0xA6E8); a.mov_ax(0x005A); a.out_dx_ax()  # forecolor = 0x5A
    a.mov_dx(0x86E8); a.mov_ax(10); a.out_dx_ax()      # curx = 10
    a.mov_dx(0x82E8); a.mov_ax(200); a.out_dx_ax()     # cury = 200
    a.mov_dx(0x96E8); a.mov_ax(3); a.out_dx_ax()       # map_cnt = 3 (width 4)
    a.mov_dx(0xBEE8); a.mov_ax(0x0001); a.out_dx_ax()  # mip_cnt = 1 (height 2)
    a.mov_dx(0x9AE8); a.mov_ax(0x40B3); a.out_dx_ax()  # CMD_RECT solid write
    # Now Screen-to-CPU PIX_TRANS read at (10, 200) width=4, height=1 (cmd=0x41B2: wait_cpu=1, bus16=1, rd=0)
    a.mov_dx(0x86E8); a.mov_ax(10); a.out_dx_ax()
    a.mov_dx(0x82E8); a.mov_ax(200); a.out_dx_ax()
    a.mov_dx(0x96E8); a.mov_ax(3); a.out_dx_ax()
    a.mov_dx(0xBEE8); a.mov_ax(0x0000); a.out_dx_ax()
    a.mov_dx(0x9AE8); a.mov_ax(0x41B2); a.out_dx_ax()
    # Check GP_STAT bit 8 (DATA_AVAIL = 0x0100) while PIX_TRANS readback is active!
    a.mov_dx(0x9AE8); a.in_ax_dx(); a.emit(0x50)
    ser_puts("s_s3_gpda")
    a.emit(0x58); ser_hex16_ax(); ser_nl()
    a.mov_dx(0xE2E8); a.in_ax_dx(); a.emit(0x50)       # word 0 (pixels 10,11 -> 0x5A5A)
    a.mov_dx(0xE2E8); a.in_ax_dx(); a.emit(0x50)       # word 1 (pixels 12,13 -> 0x5A5A)
    ser_puts("s_s3_ptrd")
    a.emit(0x5B); a.emit(0x58)  # ax=word0, bx=word1
    ser_hex16_ax()
    a.emit(0x89, 0xD8); ser_hex16_ax(); ser_nl()

    # S3 12-bit signed negative coordinate RECT fill: curx=-4 (0x0FFC), cury=230, w=8, h=1, color=0x77
    # Pixels 0..3 at y=230 must be 0x77, and CUR_X must remain 0x0FFC (not clobbered!)
    a.mov_dx(0xA6E8); a.mov_ax(0x0077); a.out_dx_ax()
    a.mov_dx(0x86E8); a.mov_ax(0x0FFC); a.out_dx_ax()  # curx = -4
    a.mov_dx(0x82E8); a.mov_ax(230); a.out_dx_ax()
    a.mov_dx(0x96E8); a.mov_ax(7); a.out_dx_ax()       # w = 8
    a.mov_dx(0xBEE8); a.mov_ax(0x0000); a.out_dx_ax()  # h = 1
    a.mov_dx(0x9AE8); a.mov_ax(0x40B7); a.out_dx_ax()  # CMD_RECT (with bit 2 set to verify ignored!)
    a.mov_dx(0x86E8); a.in_ax_dx(); a.emit(0x50)       # CUR_X preserved = 0x0FFC
    # Read pixel (0,230) and (1,230) via PIX_TRANS -> 0x7777!
    a.mov_dx(0x86E8); a.mov_ax(0); a.out_dx_ax()
    a.mov_dx(0x82E8); a.mov_ax(230); a.out_dx_ax()
    a.mov_dx(0x96E8); a.mov_ax(1); a.out_dx_ax()
    a.mov_dx(0xBEE8); a.mov_ax(0x0000); a.out_dx_ax()
    a.mov_dx(0x9AE8); a.mov_ax(0x41B2); a.out_dx_ax()
    a.mov_dx(0xE2E8); a.in_ax_dx(); a.emit(0x50)       # 0x7777
    ser_puts("s_s3_neg")
    a.emit(0x5B); a.emit(0x58)  # ax=curx(0FFC), bx=px(7777)
    ser_hex16_ax()
    a.emit(0x89, 0xD8); ser_hex16_ax(); ser_nl()

    # S3 0x3C6 DAC PEL mask default (0xFF) + CR4A HGC color stack read auto-increment (11,22,33)
    in8(0x3C6); a.emit(0x50)
    ser_puts("s_s3_dacm")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    crtc_rd(0x45)  # reset HGC stack pointers to 0
    crtc_wr(0x4A, 0x11); crtc_wr(0x4A, 0x22); crtc_wr(0x4A, 0x33)
    crtc_rd(0x45)  # reset to 0 for readback
    crtc_rd(0x4A); a.emit(0x50)
    crtc_rd(0x4A); a.emit(0x50)
    crtc_rd(0x4A); a.emit(0x50)
    ser_puts("s_s3_cr4a")
    a.emit(0x5B); a.emit(0x59); a.emit(0x58)  # al=11, cl=22, bl=33
    ser_hex8_al()
    a.emit(0x88, 0xC8); ser_hex8_al()
    a.emit(0x88, 0xD8); ser_hex8_al(); ser_nl()

    # 8514/A CMD_POLY (0x60B3) solid scanline fill from (20,210) to (26,214) color=0xA5 + readback at (22,212)
    a.mov_dx(0xA6E8); a.mov_ax(0x00A5); a.out_dx_ax()
    a.mov_dx(0x86E8); a.mov_ax(20); a.out_dx_ax()      # curx = 20
    a.mov_dx(0x82E8); a.mov_ax(210); a.out_dx_ax()     # cury = 210
    a.mov_dx(0x8EE8); a.mov_ax(26); a.out_dx_ax()      # destx = 26
    a.mov_dx(0x8AE8); a.mov_ax(214); a.out_dx_ax()     # desty = 214
    a.mov_dx(0x9AE8); a.mov_ax(0x60B3); a.out_dx_ax()  # CMD_POLY solid fill
    a.mov_dx(0x86E8); a.mov_ax(22); a.out_dx_ax()
    a.mov_dx(0x82E8); a.mov_ax(212); a.out_dx_ax()
    a.mov_dx(0x96E8); a.mov_ax(1); a.out_dx_ax()
    a.mov_dx(0xBEE8); a.mov_ax(0x0000); a.out_dx_ax()
    a.mov_dx(0x9AE8); a.mov_ax(0x41B2); a.out_dx_ax()
    a.mov_dx(0xE2E8); a.in_ax_dx(); a.emit(0x50)
    ser_puts("s_s3_poly")
    a.emit(0x58); ser_hex16_ax(); ser_nl()

    # 8514/A Bresenham line: (30,220) -> (34,222) (dx=4, dy=2 -> axstp=2*dy=4, diastp=2*(dy-dx)=-4, err=2*dy-dx=0)
    # Proves DESTY_AXSTP (0x8AE8) & DESTX_DIASTP (0x8EE8) are NOT swapped! Midpoint (32,221) must be 0x3C!
    a.mov_dx(0xA6E8); a.mov_ax(0x003C); a.out_dx_ax()
    a.mov_dx(0x86E8); a.mov_ax(30); a.out_dx_ax()      # curx = 30
    a.mov_dx(0x82E8); a.mov_ax(220); a.out_dx_ax()     # cury = 220
    a.mov_dx(0x8AE8); a.mov_ax(4); a.out_dx_ax()       # DESTY_AXSTP = +4
    a.mov_dx(0x8EE8); a.mov_ax(0x3FFC); a.out_dx_ax()  # DESTX_DIASTP = -4 (14-bit signed)
    a.mov_dx(0x92E8); a.mov_ax(0); a.out_dx_ax()       # ERR_TERM = 0
    a.mov_dx(0x96E8); a.mov_ax(4); a.out_dx_ax()       # MAP_CNT = 4
    a.mov_dx(0x9AE8); a.mov_ax(0x20B3); a.out_dx_ax()  # CMD_LINE Bresenham (+x, +y, x-major, draw, wr)
    # Read pixel at (32, 221) via PIX_TRANS -> must be 0x3C!
    a.mov_dx(0x86E8); a.mov_ax(32); a.out_dx_ax()
    a.mov_dx(0x82E8); a.mov_ax(221); a.out_dx_ax()
    a.mov_dx(0x96E8); a.mov_ax(0); a.out_dx_ax()
    a.mov_dx(0xBEE8); a.mov_ax(0x0000); a.out_dx_ax()
    a.mov_dx(0x9AE8); a.mov_ax(0x41B2); a.out_dx_ax()
    a.mov_dx(0xE2E8); a.in_ax_dx(); a.emit(0x50)
    ser_puts("s_s3_line")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # 8514/A 0xBEE8 read_sel auto-increment: select read_sel=3 (clip_y2=479=0x01DF), then read twice -> 0x01DF then clip_x2=639=0x027F!
    a.mov_dx(0xBEE8); a.mov_ax(0xF003); a.out_dx_ax()
    a.mov_dx(0xBEE8); a.in_ax_dx(); a.emit(0x50)       # clip_y2 (0x01DF)
    a.mov_dx(0xBEE8); a.in_ax_dx(); a.emit(0x50)       # clip_x2 (0x027F) via auto-increment!
    ser_puts("s_s3_autoinc")
    a.emit(0x5B); a.emit(0x58)
    ser_hex16_ax()
    a.emit(0x89, 0xD8); ser_hex16_ax(); ser_nl()

    a.mov_dx(0x4AE8); a.mov_ax(0x0000); a.out_dx_ax()

    # --- TEST 2: SB16 CT1741 DSP + Mixer 0x80 SBCTL (0xAD/0xAE) Parity ---
    # DSP Reset
    out8(0x226, 0x01)
    a.call("io_delay")
    out8(0x226, 0x00)
    a.call("sb_read")
    a.emit(0x50)
    ser_puts("s_sb_rst")
    a.emit(0x58)
    ser_hex8_al()
    ser_nl()

    # DSP Version (0xE1)
    a.mov_al(0xE1); a.call("sb_write")
    a.call("sb_read"); a.emit(0x88, 0xC4)  # mov ah, al
    a.emit(0x50)
    a.call("sb_read")
    a.emit(0x5B)  # pop bx (bh = major)
    a.emit(0x88, 0xFC)  # mov ah, bh
    a.emit(0x50)
    ser_puts("s_sb_ver")
    a.emit(0x58)
    ser_hex16_ax()
    ser_nl()

    # Mixer 0x80: check initial value (after AUTOEXEC SBCTL.EXE I7 T6!), then write 0xAE & 0xAD and re-read!
    out8(0x224, 0x80); in8(0x225); a.emit(0x50)
    ser_puts("s_sb_m80_init")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    out8(0x224, 0x80); out8(0x225, 0xAE)
    out8(0x224, 0x80); out8(0x225, 0xAD)
    out8(0x224, 0x80); in8(0x225); a.emit(0x50)
    ser_puts("s_sb_m80_after")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    out8(0x224, 0x81); in8(0x225); a.emit(0x50)
    ser_puts("s_sb_m81")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # Still in SBPro mode (0xAD): 0x22=0xAA -> 0x30/31=0xD8, 0x28=0xCC -> 0x36/37=0xE8 (sound.v:305!)
    out8(0x224, 0x22); out8(0x225, 0xAA)
    out8(0x224, 0x30); in8(0x225); a.emit(0x50)
    out8(0x224, 0x31); in8(0x225); a.emit(0x50)
    out8(0x224, 0x28); out8(0x225, 0xCC)
    out8(0x224, 0x36); in8(0x225); a.emit(0x50)
    out8(0x224, 0x37); in8(0x225); a.emit(0x50)
    ser_puts("s_sbp_couple")
    a.emit(0x5B); a.emit(0x59); a.emit(0x5A); a.emit(0x58)
    ser_hex8_al(); a.emit(0x88, 0xD0); ser_hex8_al()
    a.emit(0x88, 0xC8); ser_hex8_al(); a.emit(0x88, 0xD8); ser_hex8_al(); ser_nl()

    # Switch back to SB16 mode (0xAE): 0x22=0xAA -> 0x30/31=0xA8, 0x28=0xCC -> 0x36/37=0xC8 (sound.v:306!)
    out8(0x224, 0x80); out8(0x225, 0xAE)
    out8(0x224, 0x22); out8(0x225, 0xAA)
    out8(0x224, 0x30); in8(0x225); a.emit(0x50)
    out8(0x224, 0x31); in8(0x225); a.emit(0x50)
    out8(0x224, 0x28); out8(0x225, 0xCC)
    out8(0x224, 0x36); in8(0x225); a.emit(0x50)
    out8(0x224, 0x37); in8(0x225); a.emit(0x50)
    # Restore Master & CD to max (0xFF) so CD-DA WAV stays full-scale!
    out8(0x224, 0x22); out8(0x225, 0xFF)
    out8(0x224, 0x28); out8(0x225, 0xFF)
    ser_puts("s_sb_couple")
    a.emit(0x5B)  # bl = m37
    a.emit(0x59)  # cl = m36
    a.emit(0x5A)  # dl = m31
    a.emit(0x58)  # al = m30
    ser_hex8_al()
    a.emit(0x88, 0xD0); ser_hex8_al()
    a.emit(0x88, 0xC8); ser_hex8_al()
    a.emit(0x88, 0xD8); ser_hex8_al()
    ser_nl()

    # DSP 0xD8 speaker status (0xD1 -> FF, 0xD3 -> 00) & DSP 0x08 ASP probe (0x08, 0x04 -> FF)
    a.mov_al(0xD1); a.call("sb_write")
    a.mov_al(0xD8); a.call("sb_write"); a.call("sb_read"); a.emit(0x50)
    a.mov_al(0xD3); a.call("sb_write")
    a.mov_al(0xD8); a.call("sb_write"); a.call("sb_read"); a.emit(0x50)
    a.mov_al(0x08); a.call("sb_write"); a.mov_al(0x04); a.call("sb_write"); a.call("sb_read"); a.emit(0x50)
    ser_puts("s_sb_d808")
    a.emit(0x5B); a.emit(0x59); a.emit(0x58)  # al=FF(on), cl=00(off), bl=FF(asp)
    ser_hex8_al()
    a.emit(0x88, 0xC8); ser_hex8_al()
    a.emit(0x88, 0xD8); ser_hex8_al(); ser_nl()

    # DSP 0xF2 force 8-bit IRQ -> wait >=50us -> check mixer 0x82 bit 0 (0x21), then ack via 0x22E
    a.mov_al(0xF2); a.call("sb_write")
    a.mov_cx(1); a.call("wait_ticks")
    out8(0x224, 0x82); in8(0x225); a.emit(0x50)
    in8(0x22E)  # ack 8-bit IRQ
    ser_puts("s_sb_m82")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # Dynamic SB16 Mixer 0x80 IRQ rebinding (IRQ5=0x02 -> 0xF2, restore IRQ7=0x04 -> 0xF4)
    out8(0x224, 0x80); out8(0x225, 0x02)
    out8(0x224, 0x80); in8(0x225); a.emit(0x50)
    out8(0x224, 0x80); out8(0x225, 0x04)
    out8(0x224, 0x80); in8(0x225); a.emit(0x50)
    ser_puts("s_sb_irqdyn")
    a.emit(0x5B); a.emit(0x58)
    ser_hex8_al(); a.emit(0x88, 0xD8); ser_hex8_al(); ser_nl()

    # SB16 20261222 High-Speed DMA abort reset (tb_sound_dsp.sv: cmd 0x48 + 0x90, then 2x6h 1->0 -> 0xAA)
    a.mov_al(0x48); a.call("sb_write")
    a.mov_al(0x0F); a.call("sb_write")
    a.mov_al(0x00); a.call("sb_write")
    a.mov_al(0x90); a.call("sb_write")
    out8(0x226, 0x01); a.call("io_delay"); out8(0x226, 0x00)
    a.call("sb_read"); a.emit(0x50)
    ser_puts("s_sb_hsrst")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # SB16 8 MHz ISA Bus Pacing (12 BCLKs = 1.5 us per 0x22C read vs unpaced 0x80, measured via PIT Ch2)
    # Program PIT Ch2 Mode 2 count=0xFFFF with GATE2=1, speaker data=0 (silent)
    in8(0x61); a.emit(0x24, 0xFD, 0x0C, 0x01); a.out_dx_al()
    out8(0x43, 0xB4); out8(0x42, 0xFF); out8(0x42, 0xFF)
    # Measure 100x in(0x22C)
    out8(0x43, 0x80); in8(0x42); a.emit(0x88, 0xC3); in8(0x42); a.emit(0x88, 0xC7)  # bx = start
    a.mov_dx(0x22C); a.mov_cx(100)
    a.label("sb_pace_l"); a.in_al_dx(); a.emit(0xE2, 0xFD)
    out8(0x43, 0x80); in8(0x42); a.emit(0x88, 0xC1); in8(0x42); a.emit(0x88, 0xC5)  # cx = end
    a.emit(0x89, 0xD8, 0x29, 0xC8, 0x50)  # ax = bx - cx; push ax
    # Measure 100x in(0x80) unpaced
    out8(0x43, 0x80); in8(0x42); a.emit(0x88, 0xC3); in8(0x42); a.emit(0x88, 0xC7)  # bx = start
    a.mov_dx(0x0080); a.mov_cx(100)
    a.label("unp_pace_l"); a.in_al_dx(); a.emit(0xE2, 0xFD)
    out8(0x43, 0x80); in8(0x42); a.emit(0x88, 0xC1); in8(0x42); a.emit(0x88, 0xC5)  # cx = end
    a.emit(0x89, 0xD8, 0x29, 0xC8, 0x50)  # ax = bx - cx; push ax
    in8(0x61); a.emit(0x24, 0xFC); a.out_dx_al()
    ser_puts("s_sb_pace")
    a.emit(0x5B, 0x58)  # ax = sb_ticks, bx = unpaced_ticks
    ser_hex16_ax(); a.emit(0x89, 0xD8); ser_hex16_ax(); ser_nl()

    # --- TEST 3: Dual-Bank OPL3 (0x388-0x38B) ---
    # Status read before timers (OPL3 returns 0x00) + 0x38A bus float readback (0xFF)
    opl_wr(0x388, 0x04, 0x60)
    opl_wr(0x388, 0x04, 0x80)
    in8(0x388); a.emit(0x50)
    ser_puts("s_opl_st0")
    a.emit(0x58); ser_hex8_al(); ser_nl()
    in8(0x38A); a.emit(0x50)
    ser_puts("s_opl_38a")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # Real OPL3 Timer 1 check: immediate read right after start MUST be 0x00 (NOT instant overflow!),
    # then after 1 BIOS tick (~55 ms >> 80 us) MUST be 0xC0!
    opl_wr(0x388, 0x02, 0xFF)
    out8(0x388, 0x04); out8(0x389, 0x21)
    in8(0x388); a.emit(0x50)  # immediate (~1.5 us ISA read) -> 0x00!
    a.mov_cx(1); a.call("wait_ticks")
    in8(0x388); a.emit(0x50)  # after ~55 ms -> 0xC0
    opl_wr(0x388, 0x04, 0x60)
    opl_wr(0x388, 0x04, 0x80)
    ser_puts("s_opl_st1")
    a.emit(0x5B); a.emit(0x58)  # al=imm(00), bl=after(C0)
    ser_hex8_al(); a.emit(0x88, 0xD8); ser_hex8_al(); ser_nl()

    # Play audible FM tone strictly on OPL3 BANK 1 (0x38A/0x38B) so we verify Bank 1 synthesis!
    opl_wr(0x38A, 0x05, 0x01)  # Enable OPL3 mode
    opl_wr(0x38A, 0x20, 0x01)  # Mod mult=1
    opl_wr(0x38A, 0x40, 0x10)  # Mod level
    opl_wr(0x38A, 0x60, 0xF0)  # Mod AR=15 DR=0
    opl_wr(0x38A, 0x80, 0x77)  # Mod SL/RR
    opl_wr(0x38A, 0x23, 0x01)  # Car mult=1
    opl_wr(0x38A, 0x43, 0x00)  # Car full volume
    opl_wr(0x38A, 0x63, 0xF0)  # Car AR=15
    opl_wr(0x38A, 0x83, 0x77)
    opl_wr(0x38A, 0xC0, 0x30)  # L+R enabled, FM
    opl_wr(0x38A, 0xA0, 0x98)  # 440Hz F-num low
    opl_wr(0x38A, 0xB0, 0x31)  # Key-on, block 4
    a.mov_cx(9); a.call("wait_ticks")  # ~0.5s OPL3 Bank 1 tone
    opl_wr(0x38A, 0xB0, 0x11)  # Key-off

    # Play audible 4-OPERATOR OPL3 FM tone via SB16 base ports 0x220..0x223 (Bank 0 ch0+ch3, 0x104=0x01)!
    opl_wr(0x222, 0x05, 0x01)  # Enable OPL3 mode on 0x222/0x223
    opl_wr(0x222, 0x04, 0x01)  # Enable 4-op mode on Bank 0 ch0+ch3
    opl_wr(0x220, 0x20, 0x01); opl_wr(0x220, 0x40, 0x10); opl_wr(0x220, 0x60, 0xF0); opl_wr(0x220, 0x80, 0x77)
    opl_wr(0x220, 0x23, 0x01); opl_wr(0x220, 0x43, 0x10); opl_wr(0x220, 0x63, 0xF0); opl_wr(0x220, 0x83, 0x77)
    opl_wr(0x220, 0x28, 0x01); opl_wr(0x220, 0x48, 0x10); opl_wr(0x220, 0x68, 0xF0); opl_wr(0x220, 0x88, 0x77)
    opl_wr(0x220, 0x2B, 0x01); opl_wr(0x220, 0x4B, 0x00); opl_wr(0x220, 0x6B, 0xF0); opl_wr(0x220, 0x8B, 0x77)
    opl_wr(0x220, 0xC0, 0x30); opl_wr(0x220, 0xC3, 0x30)  # FM-FM 4-op stereo L+R
    opl_wr(0x220, 0xA0, 0x98); opl_wr(0x220, 0xB0, 0x31)  # Key-on primary ch0 (auto-mirrors to ch3!)
    a.mov_cx(5); a.call("wait_ticks")
    opl_wr(0x220, 0xB0, 0x11)  # Key-off
    opl_wr(0x222, 0x04, 0x00)  # Back to 2-op

    # --- TEST 5b: IBM PC Gameport Joystick (0x201) + 8 MHz ISA Timed-Mode Pacing ---
    out8(0x201, 0xFF)
    in8(0x201); a.emit(0x50)   # immediately after write: 0xFF (all 4 axes charging, 4 buttons unpressed)
    a.mov_cx(2); a.call("wait_ticks")  # wait ~110ms >> 576us RC decay
    in8(0x201); a.emit(0x50)   # after discharge: 0xF0 (all 4 axes discharged, 4 buttons unpressed)
    ser_puts("s_joy")
    a.emit(0x5B); a.emit(0x58)  # al=before, bl=after
    ser_hex8_al()
    a.emit(0x88, 0xD8); ser_hex8_al(); ser_nl()

    # Timed-mode tight polling loop at center (576.4 us / >=1.5 us per 0x201 read -> <= 420 iters, not ~5000+!)
    out8(0x201, 0xFF)
    a.mov_bx(0)
    a.mov_dx(0x201)
    a.label("jp_loop")
    a.in_al_dx()
    a.emit(0x43)                # inc bx
    a.emit(0xA8, 0x01)          # test al, 0x01
    a.jcc8(0x74, "jp_done")     # jz jp_done
    a.emit(0x81, 0xFB); a.dw(5000)  # cmp bx, 5000
    a.jcc8(0x72, "jp_loop")     # jb jp_loop
    a.label("jp_done")
    ser_puts("s_joy_poll")
    a.emit(0x89, 0xD8); ser_hex16_ax(); ser_nl()

    # --- TEST 4: MPU-401 UART MIDI (0x330-0x331) ---
    in8(0x331); a.emit(0x50)
    ser_puts("s_mpu_st0")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # Reset 0xFF -> check status 0x00 + SB16 mixer 0x82 bit2 (0x24) -> read data 0xFE -> check status 0x80 + mixer 0x82 (0x20)
    out8(0x331, 0xFF)
    in8(0x331); a.emit(0x50)
    out8(0x224, 0x82); in8(0x225); a.emit(0x50)  # mpu irq bit 2 = 0x24
    in8(0x330); a.emit(0x50)
    out8(0x224, 0x82); in8(0x225); a.emit(0x50)  # mpu irq cleared = 0x20
    in8(0x331); a.emit(0x50)
    ser_puts("s_mpu_rst")
    a.emit(0x5B)  # bl = st_after (80)
    a.emit(0x5A)  # dl = m82_after (20)
    a.emit(0x59)  # cl = data (FE)
    a.emit(0x5F)  # di_lo = m82_before (24)
    a.emit(0x58)  # al = st_ack (00)
    ser_hex8_al()
    a.emit(0x88, 0xC8); ser_hex8_al()  # cl = FE
    a.emit(0x88, 0xD8); ser_hex8_al()  # bl = 80
    ser_nl()
    ser_puts("s_mpu_irq")
    a.emit(0x89, 0xF8); ser_hex8_al()  # m82_before = 24
    a.emit(0x88, 0xD0); ser_hex8_al()  # m82_after = 20
    ser_nl()

    # Enter UART mode 0x3F -> ACK 0xFE -> send MIDI Note-On 90 3C 7F
    out8(0x331, 0x3F)
    in8(0x330); a.emit(0x50)
    out8(0x330, 0x90); out8(0x330, 0x3C); out8(0x330, 0x7F)
    ser_puts("s_mpu_uart")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # --- TEST 5: PC Speaker (PIT Ch2 + Port 0x61) ---
    out8(0x43, 0xB6)
    out8(0x42, 0x9B)
    out8(0x42, 0x0A)
    in8(0x61); a.emit(0x0C, 0x03); a.out_dx_al()
    a.mov_cx(5); a.call("wait_ticks")  # ~0.27s PC speaker beep
    in8(0x61); a.emit(0x24, 0xFC); a.out_dx_al()
    # Check PIT Ch2 GATE2=0 forces OUT2=1 (0x61 bit 5 == 1) in Mode 3!
    in8(0x61); a.emit(0x50)
    ser_puts("s_pit_g0")
    a.emit(0x58); ser_hex8_al(); ser_nl()
    ser_puts("s_pcspk_ok"); ser_nl()

    # --- TEST 5c: RTC Reg C PF sets with PIE=0 ---
    out8(0x70, 0x0B); in8(0x71); a.emit(0x24, 0xBF); a.emit(0x50)  # clear PIE (bit 6)
    out8(0x70, 0x0B); a.emit(0x58); a.mov_dx(0x71); a.out_dx_al()
    out8(0x70, 0x0C); in8(0x71)  # clear stale PF
    a.mov_cx(1); a.call("wait_ticks")  # wait ~55ms >> 976us (1024Hz default)
    out8(0x70, 0x0C); in8(0x71); a.emit(0x50)
    ser_puts("s_rtc_pf")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # --- TEST 5d: MiSTer SYSCTL (0x8888..0x888F) ---
    ser_puts("s_sysctl")
    in8(0x888A); ser_hex8_al()  # 'Z' (5A)
    in8(0x888B); ser_hex8_al()  # '4' (34)
    in8(0x888C); ser_hex8_al()  # '8' (38)
    in8(0x888D); ser_hex8_al()  # '6' (36)
    a.mov_dx(0x8888); a.mov_ax(0xA183); a.out_dx_ax()  # commit control=0x83
    in8(0x8888); ser_hex8_al()  # read back 0x83
    a.mov_dx(0x8888); a.mov_ax(0xA100); a.out_dx_ax()  # restore 0x00
    ser_nl()

    # --- TEST 6: Direct ATAPI CD-DA + CUE + PREGAP tests on Secondary Master (0x170) ---
    # 6.0 First verify one-shot UNIT ATTENTION on fresh IMGSET mount via TEST UNIT READY + REQUEST SENSE!
    a.mov_si_lbl("pkt_tur"); a.call("atapi_nondata"); a.emit(0x50)
    a.mov_si_lbl("pkt_sense"); a.mov_cx(18); a.call("atapi_in")
    ser_puts("s_atapi_ua")
    a.emit(0x58); ser_hex8_al()  # TUR status (bit 0 = ERR)
    a.mov_si_lbl("atapi_buf")
    a.emit(0x8A, 0x44, 0x02); ser_hex8_al()  # sense key (06)
    a.emit(0x8A, 0x44, 0x0C); ser_hex8_al()  # ASC (28)
    ser_nl()

    # 6a. READ TOC Format 0 (MSF, start_track=0x09, len=12) on Full Tilt! 2 (mounted by batch before HWPROBE!)
    a.mov_si_lbl("pkt_toc0_t9")
    a.mov_cx(12)
    a.call("atapi_in")
    ser_puts("s_toc0_t9")
    a.mov_si_lbl("atapi_buf"); a.mov_cx(12); a.call("ser_hex_buf"); ser_nl()

    # 6a2. READ TOC Format 1 (Multi-Session, MSF=1) -> must return 00:02:00 (00000200) + DATA ctrl 0x14!
    a.mov_si_lbl("pkt_toc1_msf")
    a.mov_cx(12)
    a.call("atapi_in")
    ser_puts("s_toc1_msf")
    a.mov_si_lbl("atapi_buf"); a.mov_cx(12); a.call("ser_hex_buf"); ser_nl()

    # 6a3. ATAPI 0x2B SEEK to Audio Track 09 LBA 96926 (0x017A9E) + 0x42 READ SUB-CHANNEL verify!
    a.mov_si_lbl("pkt_seek_t9"); a.call("atapi_nondata"); a.emit(0x50)
    a.mov_si_lbl("pkt_subq1"); a.mov_cx(16); a.call("atapi_in")
    ser_puts("s_seek_t9")
    a.emit(0x58); ser_hex8_al()  # status (no ERR!)
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x06); ser_hex8_al()  # track = 09!
    ser_nl()

    # 6a4. ATAPI 0x42 READ SUB-CHANNEL fmt=0x02 (UPC) -> 24B, fmt=02, MCVAL=00
    a.mov_si_lbl("pkt_subq_upc"); a.mov_cx(24); a.call("atapi_in")
    ser_puts("s_subq_upc")
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x03); ser_hex8_al()  # len=14 (20)
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x04); ser_hex8_al()  # fmt=02
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x08); ser_hex8_al()  # MCVAL=00
    ser_nl()

    # 6a5. ATAPI 0x5A MODE SENSE Page 0x3F (All Pages) -> total len = 60 (0x003C)
    a.mov_si_lbl("pkt_ms_all"); a.mov_cx(62); a.call("atapi_in")
    ser_puts("s_ms_all")
    a.mov_si_lbl("atapi_buf"); a.mov_cx(2); a.call("ser_hex_buf"); ser_nl()

    # 6a6. ATAPI 0x47 PLAY AUDIO MSF on DATA Track 1 (00:02:00 -> 00:05:00) MUST reject with sense 0x05 / ASC 0x64!
    a.mov_si_lbl("pkt_play_data"); a.call("atapi_nondata"); a.emit(0x50)
    a.mov_si_lbl("pkt_sense"); a.mov_cx(18); a.call("atapi_in")
    ser_puts("s_play_data")
    a.emit(0x58); ser_hex8_al()  # ERR bit 0 set
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x02); ser_hex8_al()  # sense=05
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x0C); ser_hex8_al()  # asc=64
    ser_nl()

    # 6b. READ TOC Format 2 (Raw TOC, len=48)
    a.mov_si_lbl("pkt_toc2")
    a.mov_cx(48)
    a.call("atapi_in")
    ser_puts("s_toc2")
    a.mov_si_lbl("atapi_buf"); a.mov_cx(36); a.call("ser_hex_buf"); ser_nl()

    # 6c. READ DISC INFO (0x51, len=34) -> byte 6 = last track (should be 0x17 = 23!)
    a.mov_si_lbl("pkt_discinfo")
    a.mov_cx(34)
    a.call("atapi_in")
    ser_puts("s_discinfo_last")
    a.mov_si_lbl("atapi_buf")
    a.emit(0x8A, 0x44, 0x06)  # mov al, [si+6]
    ser_hex8_al(); ser_nl()

    # 6d. MODE SENSE Page 0x0E PC=0 (current), PC=1 (changeable), PC=2 (default)
    for lbl_p, lbl_s in (("pkt_ms_p0", "s_ms_p0"), ("pkt_ms_p1", "s_ms_p1"), ("pkt_ms_p2", "s_ms_p2")):
        a.mov_si_lbl(lbl_p); a.mov_cx(24); a.call("atapi_in")
        ser_puts(lbl_s)
        a.mov_si_lbl("atapi_buf"); a.emit(0x83, 0xC6, 16)  # add si, 16
        a.mov_cx(8); a.call("ser_hex_buf"); ser_nl()

    # 6e. MODE SELECT (0x55) setting vol L/R = 0x80/0x40 -> MODE SENSE verify -> restore 0xFF/0xFF
    a.mov_si_lbl("pkt_msel")
    a.mov_di_lbl("msel_data_half")
    a.mov_cx(24)
    a.call("atapi_out")
    a.mov_si_lbl("pkt_ms_p0"); a.mov_cx(24); a.call("atapi_in")
    ser_puts("s_msel_chk")
    a.mov_si_lbl("atapi_buf"); a.emit(0x83, 0xC6, 16)
    a.mov_cx(4); a.call("ser_hex_buf"); ser_nl()
    # Restore full volume 0xFF/0xFF
    a.mov_si_lbl("pkt_msel")
    a.mov_di_lbl("msel_data_full")
    a.mov_cx(24)
    a.call("atapi_out")

    # 6f. PLAY AUDIO MSF (0x47) Track 09 (21:34:26 -> 23:34:33) with BCL=0 (NONDATA!)
    a.mov_si_lbl("pkt_play_t9")
    a.call("atapi_nondata")
    a.emit(0x50)
    ser_puts("s_play_st")
    a.emit(0x58); ser_hex8_al(); ser_nl()

    # Wait 1.6s (~30 BIOS ticks) so real Red Book PCM streams into WAV & sub-channel advances!
    a.mov_cx(30); a.call("wait_ticks")

    # READ SUB-CHANNEL SubQ=0 (4 bytes)
    a.mov_si_lbl("pkt_subq0"); a.mov_cx(4); a.call("atapi_in")
    ser_puts("s_subq0")
    a.mov_si_lbl("atapi_buf"); a.mov_cx(4); a.call("ser_hex_buf"); ser_nl()

    # READ SUB-CHANNEL SubQ=1 (16 bytes) -> track=0x09, rel_M=00, rel_S=01!
    a.mov_si_lbl("pkt_subq1"); a.mov_cx(16); a.call("atapi_in")
    ser_puts("s_subq1")
    a.mov_si_lbl("atapi_buf"); a.mov_cx(16); a.call("ser_hex_buf"); ser_nl()

    # PAUSE (0x4B BCL=0) -> check status=0x12
    a.mov_si_lbl("pkt_pause"); a.call("atapi_nondata")
    a.mov_si_lbl("pkt_subq0"); a.mov_cx(4); a.call("atapi_in")
    ser_puts("s_paused")
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x01); ser_hex8_al(); ser_nl()

    # RESUME (0x4B BCL=0) -> check status=0x11
    a.mov_si_lbl("pkt_resume"); a.call("atapi_nondata")
    a.mov_si_lbl("pkt_subq0"); a.mov_cx(4); a.call("atapi_in")
    ser_puts("s_resumed")
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x01); ser_hex8_al(); ser_nl()

    # STOP (0x4E BCL=0) -> check status=0x15
    a.mov_si_lbl("pkt_stop"); a.call("atapi_nondata")
    a.mov_si_lbl("pkt_subq0"); a.mov_cx(4); a.call("atapi_in")
    ser_puts("s_stopped")
    a.mov_si_lbl("atapi_buf"); a.emit(0x8A, 0x44, 0x01); ser_hex8_al(); ser_nl()

    # 6g. ATAPI 0xBE READ CD raw 2352-byte audio sector (Track 09 LBA 96926+75 = 97001 = 0x017AE9)
    a.mov_si_lbl("pkt_readcd")
    a.call("atapi_readcd_16")
    ser_puts("s_readcd")
    a.mov_si_lbl("atapi_buf"); a.mov_cx(16); a.call("ser_hex_buf"); ser_nl()

    ser_puts("s_done"); ser_nl()

    # Exit cleanly to DOS (INT 21h AH=4Ch)
    a.mov_ax(0x4C00)
    a.emit(0xCD, 0x21)

    # =================== SUBROUTINES ===================
    a.label("ser_putc")
    a.emit(0x50, 0x52)  # push ax, dx
    a.mov_dx(0x3FD)
    a.label("ser_wait")
    a.in_al_dx()
    a.emit(0xA8, 0x20)  # test al, 0x20
    a.jcc8(0x74, "ser_wait")
    a.emit(0x5A, 0x58)  # pop dx, ax
    a.emit(0x52)
    a.mov_dx(0x3F8)
    a.out_dx_al()
    a.emit(0x5A, 0xC3)  # pop dx, ret

    a.label("ser_puts")
    a.emit(0xAC)  # lodsb
    a.emit(0x08, 0xC0)  # or al, al
    a.jcc8(0x74, "ser_puts_done")
    a.call("ser_putc")
    a.jmp("ser_puts")
    a.label("ser_puts_done")
    a.emit(0xC3)

    a.label("ser_hex4")
    a.emit(0x24, 0x0F)
    a.emit(0x04, 0x30)
    a.emit(0x3C, 0x39)
    a.jcc8(0x76, "ser_h4_ok")
    a.emit(0x04, 0x07)
    a.label("ser_h4_ok")
    a.call("ser_putc")
    a.emit(0xC3)

    a.label("ser_hex8")
    a.emit(0x50, 0x51)  # push ax, cx
    a.emit(0xB1, 0x04, 0xD2, 0xE8)  # mov cl, 4; shr al, cl
    a.call("ser_hex4")
    a.emit(0x59, 0x58)  # pop cx, ax
    a.call("ser_hex4")
    a.emit(0xC3)

    a.label("ser_hex16")
    a.emit(0x50)
    a.emit(0x88, 0xE0)  # mov al, ah
    a.call("ser_hex8")
    a.emit(0x58)
    a.call("ser_hex8")
    a.emit(0xC3)

    a.label("ser_hex_buf")
    # SI=ptr, CX=len
    a.emit(0xE3, 0x09)  # jcxz +9
    a.label("shb_loop")
    a.emit(0xAC)
    a.call("ser_hex8")
    a.emit(0xE2, 0xFA)  # loop shb_loop
    a.emit(0xC3)

    a.label("io_delay")
    a.emit(0x51)
    a.mov_cx(0x0040)
    a.label("iod_l")
    a.emit(0xE4, 0x80)  # in al, 0x80
    a.emit(0xE2, 0xFC)
    a.emit(0x59, 0xC3)

    a.label("spin_cx")
    a.emit(0xE4, 0x80)
    a.emit(0xE2, 0xFC)
    a.emit(0xC3)

    a.label("wait_ticks")
    # Wait CX BIOS 18.2 Hz timer ticks (0040:006C)
    a.emit(0x1E, 0x50, 0x53)  # push ds, ax, bx
    a.mov_ax(0x0040); a.emit(0x8E, 0xD8)  # mov ds, ax
    a.label("wt_outer")
    a.emit(0xA1, 0x6C, 0x00)  # mov ax, [006Ch]
    a.label("wt_inner")
    a.emit(0x3B, 0x06, 0x6C, 0x00)  # cmp ax, [006Ch]
    a.jcc8(0x74, "wt_inner")
    a.emit(0xE2, 0xF5)  # loop wt_outer
    a.emit(0x5B, 0x58, 0x1F, 0xC3)  # pop bx, ax, ds, ret

    a.label("sb_write")
    a.emit(0x50, 0x52)
    a.mov_dx(0x22C)
    a.label("sbw_l")
    a.in_al_dx()
    a.emit(0xA8, 0x80)
    a.jcc8(0x75, "sbw_l")
    a.emit(0x5A, 0x58)
    a.emit(0x52); a.mov_dx(0x22C); a.out_dx_al(); a.emit(0x5A, 0xC3)

    a.label("sb_read")
    a.emit(0x52)
    a.mov_dx(0x22E)
    a.label("sbr_l")
    a.in_al_dx()
    a.emit(0xA8, 0x80)
    a.jcc8(0x74, "sbr_l")
    a.mov_dx(0x22A); a.in_al_dx()
    a.emit(0x5A, 0xC3)

    # ATAPI helpers on Secondary Master (0x170)
    # atapi_wait_not_bsy: returns AL=status
    a.label("atapi_wait_not_bsy")
    a.mov_dx(0x177)
    a.label("awnb_l")
    a.in_al_dx()
    a.emit(0xA8, 0x80)
    a.jcc8(0x75, "awnb_l")
    a.emit(0xC3)

    # atapi_send_pkt: SI=12-byte CDB, CX=BCL
    a.label("atapi_send_pkt")
    a.emit(0x50, 0x51, 0x52, 0x56)
    out8(0x176, 0xA0)
    a.call("atapi_wait_not_bsy")
    out8(0x171, 0x00)  # features = PIO
    a.mov_dx(0x174); a.emit(0x88, 0xC8); a.out_dx_al()  # lcyl = cl
    a.mov_dx(0x175); a.emit(0x88, 0xE8); a.out_dx_al()  # hcyl = ch
    out8(0x177, 0xA0)  # PACKET command
    a.call("atapi_wait_not_bsy")
    # Write 6 words from DS:SI to 0x170
    a.mov_dx(0x170)
    a.mov_cx(6)
    a.label("asp_l")
    a.emit(0xAD)  # lodsw
    a.out_dx_ax()
    a.emit(0xE2, 0xFC)
    a.call("atapi_wait_not_bsy")
    a.emit(0x5E, 0x5A, 0x59, 0x58, 0xC3)

    # atapi_nondata: SI=CDB -> sends with BCL=0, returns AL=status
    a.label("atapi_nondata")
    a.mov_cx(0)
    a.call("atapi_send_pkt")
    a.call("atapi_wait_not_bsy")
    a.emit(0xC3)

    # atapi_in: SI=CDB, CX=max_bytes -> reads into atapi_buf
    a.label("atapi_in")
    a.emit(0x51)  # save max_bytes
    # Zero atapi_buf (64 bytes)
    a.mov_di_lbl("atapi_buf"); a.mov_cx(32); a.mov_ax(0); a.emit(0xF3, 0xAB)
    a.emit(0x59)  # restore max_bytes
    a.call("atapi_send_pkt")
    a.call("atapi_wait_not_bsy")
    a.emit(0xA8, 0x08)  # DRQ?
    a.jcc8(0x74, "ain_done")
    # Read actual byte count from 0x174/0x175
    in8(0x175); a.emit(0x88, 0xC4)  # mov ah, al
    in8(0x174)                      # ax = byte count
    a.emit(0x40, 0xD1, 0xE8)        # inc ax; shr ax, 1 -> word count
    a.emit(0x89, 0xC1)              # mov cx, ax
    a.mov_di_lbl("atapi_buf")
    a.mov_dx(0x170)
    a.label("ain_l")
    a.in_ax_dx()
    a.emit(0xAB)  # stosw
    a.emit(0xE2, 0xFC)
    a.call("atapi_wait_not_bsy")
    a.label("ain_done")
    a.emit(0xC3)

    # atapi_out: SI=CDB, DI=data_ptr, CX=byte_len -> writes host->device
    a.label("atapi_out")
    a.emit(0x51, 0x57)  # save len, data_ptr
    a.call("atapi_send_pkt")
    a.call("atapi_wait_not_bsy")
    a.emit(0x5E, 0x59)  # si=data_ptr, cx=len
    a.emit(0xA8, 0x08)  # DRQ?
    a.jcc8(0x74, "aout_done")
    a.emit(0xD1, 0xE9)  # shr cx, 1 -> words
    a.mov_dx(0x170)
    a.label("aout_l")
    a.emit(0xAD)
    a.out_dx_ax()
    a.emit(0xE2, 0xFC)
    a.call("atapi_wait_not_bsy")
    a.label("aout_done")
    a.emit(0xC3)

    # atapi_readcd_16: SI=12-byte 0xBE READ CD CDB -> reads full 2352B sector, saves first 16B in atapi_buf
    a.label("atapi_readcd_16")
    a.mov_cx(2352)
    a.call("atapi_send_pkt")
    a.call("atapi_wait_not_bsy")
    a.emit(0xA8, 0x08)  # DRQ?
    a.jcc8(0x74, "arcd_done")
    a.mov_di_lbl("atapi_buf")
    a.mov_dx(0x170)
    a.mov_cx(8)  # save first 8 words (16 bytes)
    a.label("arcd_save")
    a.in_ax_dx(); a.emit(0xAB)
    a.emit(0xE2, 0xFC)
    a.mov_cx(1176 - 8)  # drain remaining 1168 words of the 2352-byte sector
    a.label("arcd_drain")
    a.in_ax_dx()
    a.emit(0xE2, 0xFD)
    a.call("atapi_wait_not_bsy")
    a.label("arcd_done")
    a.emit(0xC3)

    # =================== DATA ===================
    for lbl, txt in [
        ("s_s3_id", "S3_ID="),
        ("s_s3_cr6a", "S3_CR6A="),
        ("s_s3_advfunc", "S3_ADVFUNC="),
        ("s_s3_gpstat", "S3_GPSTAT="),
        ("s_s3_gpda", "S3_GPDA="),
        ("s_s3_ptrd", "S3_PTRD="),
        ("s_s3_neg", "S3_NEG="),
        ("s_s3_dacm", "S3_DACM="),
        ("s_s3_cr4a", "S3_CR4A="),
        ("s_s3_poly", "S3_POLY="),
        ("s_s3_line", "S3_LINE="),
        ("s_s3_autoinc", "S3_AUTOINC="),
        ("s_joy", "JOY_201="),
        ("s_joy_poll", "JOY_POLL="),
        ("s_sb_rst", "SB_RST="),
        ("s_sb_ver", "SB_VER="),
        ("s_sb_m80_init", "SB_M80_INIT="),
        ("s_sb_m80_after", "SB_M80_AFTER="),
        ("s_sb_m81", "SB_M81="),
        ("s_sbp_couple", "SBP_COUPLE="),
        ("s_sb_couple", "SB_COUPLE="),
        ("s_sb_d808", "SB_D808="),
        ("s_sb_m82", "SB_M82="),
        ("s_sb_irqdyn", "SB_IRQDYN="),
        ("s_sb_hsrst", "SB_HSRST="),
        ("s_sb_pace", "SB_PACE="),
        ("s_opl_st0", "OPL_ST0="),
        ("s_opl_38a", "OPL_38A="),
        ("s_opl_st1", "OPL_ST1="),
        ("s_mpu_st0", "MPU_ST0="),
        ("s_mpu_rst", "MPU_RST="),
        ("s_mpu_irq", "MPU_IRQ="),
        ("s_mpu_uart", "MPU_UART="),
        ("s_pit_g0", "PIT_G0="),
        ("s_pcspk_ok", "PCSPK=OK"),
        ("s_rtc_pf", "RTC_PF="),
        ("s_sysctl", "SYSCTL="),
        ("s_atapi_ua", "ATAPI_UA="),
        ("s_toc0_t9", "ATAPI_TOC0_T9="),
        ("s_toc1_msf", "ATAPI_TOC1_MSF="),
        ("s_seek_t9", "ATAPI_SEEK_T9="),
        ("s_subq_upc", "ATAPI_SUBQ_UPC="),
        ("s_ms_all", "ATAPI_MS_ALL="),
        ("s_play_data", "ATAPI_PLAY_DATA="),
        ("s_toc2", "ATAPI_TOC2="),
        ("s_discinfo_last", "ATAPI_DISCINFO_LAST="),
        ("s_ms_p0", "ATAPI_MS_P0="),
        ("s_ms_p1", "ATAPI_MS_P1="),
        ("s_ms_p2", "ATAPI_MS_P2="),
        ("s_msel_chk", "ATAPI_MSEL_CHK="),
        ("s_play_st", "ATAPI_PLAY_ST="),
        ("s_subq0", "ATAPI_SUBQ0="),
        ("s_subq1", "ATAPI_SUBQ1="),
        ("s_paused", "ATAPI_PAUSED="),
        ("s_resumed", "ATAPI_RESUMED="),
        ("s_stopped", "ATAPI_STOPPED="),
        ("s_readcd", "ATAPI_READCD="),
        ("s_done", "HWPROBE_DONE=1"),
    ]:
        a.label(lbl); a.db_str(txt)

    # ATAPI 12-byte CDB packets
    pkts = {
        "pkt_tur":      bytes([0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]),
        "pkt_sense":    bytes([0x03, 0x00, 0x00, 0x00, 18,   0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]),
        "pkt_toc0_t9":  bytes([0x43, 0x02, 0x00, 0x00, 0x00, 0x00, 0x09, 0x00, 0x0C, 0x00, 0x00, 0x00]),
        "pkt_toc1_msf": bytes([0x43, 0x02, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x00, 0x00, 0x00]),
        "pkt_seek_t9":  bytes([0x2B, 0x00, 0x00, 0x01, 0x7A, 0x9E, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]),
        "pkt_subq_upc": bytes([0x42, 0x02, 0x40, 0x02, 0x00, 0x00, 0x00, 0x00, 0x18, 0x00, 0x00, 0x00]),
        "pkt_ms_all":   bytes([0x5A, 0x00, 0x3F, 0x00, 0x00, 0x00, 0x00, 0x00, 0x3E, 0x00, 0x00, 0x00]),
        "pkt_play_data":bytes([0x47, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00, 0x05, 0x00, 0x00, 0x00, 0x00]),
        "pkt_toc2":     bytes([0x43, 0x02, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x30, 0x00, 0x00, 0x00]),
        "pkt_discinfo": bytes([0x51, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x22, 0x00, 0x00, 0x00]),
        "pkt_ms_p0":    bytes([0x5A, 0x00, 0x0E, 0x00, 0x00, 0x00, 0x00, 0x00, 0x18, 0x00, 0x00, 0x00]),
        "pkt_ms_p1":    bytes([0x5A, 0x00, 0x4E, 0x00, 0x00, 0x00, 0x00, 0x00, 0x18, 0x00, 0x00, 0x00]),
        "pkt_ms_p2":    bytes([0x5A, 0x00, 0x8E, 0x00, 0x00, 0x00, 0x00, 0x00, 0x18, 0x00, 0x00, 0x00]),
        "pkt_msel":     bytes([0x55, 0x10, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x18, 0x00, 0x00, 0x00]),
        "pkt_play_t9":  bytes([0x47, 0x00, 0x00, 21, 34, 26, 23, 34, 33, 0x00, 0x00, 0x00]),
        "pkt_subq0":    bytes([0x42, 0x02, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00]),
        "pkt_subq1":    bytes([0x42, 0x02, 0x40, 0x01, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00, 0x00, 0x00]),
        "pkt_pause":    bytes([0x4B, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]),
        "pkt_resume":   bytes([0x4B, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00]),
        "pkt_stop":     bytes([0x4E, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]),
        # 0xBE READ CD: LBA 97001 (0x00017AE9, Track 09 +1.0s), len=1, flags=0x10 (User Data = 2352B raw CD-DA)
        "pkt_readcd":   bytes([0xBE, 0x00, 0x00, 0x01, 0x7A, 0xE9, 0x00, 0x00, 0x01, 0x10, 0x00, 0x00]),
    }
    for lbl, data in pkts.items():
        a.label(lbl); a.emit_bytes(data)

    # MODE SELECT Page 0x0E parameter lists (8-byte header + 16-byte page 0x0E)
    a.label("msel_data_half")
    a.emit_bytes(bytes([
        0, 22, 0x70, 0, 0, 0, 0, 0,
        0x0E, 14, 0x04, 0, 0, 0, 0, 0x4B,
        0x01, 0x80, 0x02, 0x40, 0x00, 0x00, 0x00, 0x00,
    ]))
    a.label("msel_data_full")
    a.emit_bytes(bytes([
        0, 22, 0x70, 0, 0, 0, 0, 0,
        0x0E, 14, 0x04, 0, 0, 0, 0, 0x4B,
        0x01, 0xFF, 0x02, 0xFF, 0x00, 0x00, 0x00, 0x00,
    ]))

    a.label("atapi_buf")
    a.emit_bytes(bytes(128))
    return a.link()


def build_pregap_probe_com() -> bytes:
    """Tiny probe to read Track 02 TOC MSF on a PREGAP 00:02:00 CUE disc (with 1 UA retry)."""
    a = Asm16(0x0100)
    a.mov_bx(2)  # up to 2 attempts (clears one-shot UNIT_ATTENTION after disc swap)
    a.label("retry_toc")
    a.mov_si_lbl("pkt_toc0_t2")
    a.mov_dx(0x176); a.mov_al(0xA0); a.out_dx_al()
    a.call("wait_nb")
    a.mov_dx(0x171); a.mov_al(0x00); a.out_dx_al()
    a.mov_dx(0x174); a.mov_al(12); a.out_dx_al()
    a.mov_dx(0x175); a.mov_al(0); a.out_dx_al()
    a.mov_dx(0x177); a.mov_al(0xA0); a.out_dx_al()
    a.call("wait_nb")
    a.mov_dx(0x170); a.mov_cx(6)
    a.label("p_wr"); a.emit(0xAD); a.out_dx_ax(); a.emit(0xE2, 0xFC)
    a.call("wait_nb")
    a.emit(0xA8, 0x08)  # DRQ?
    a.jcc8(0x75, "have_drq")
    a.emit(0x4B)  # dec bx
    a.jcc8(0x75, "retry_toc")
    a.jmp("do_print")
    a.label("have_drq")
    a.mov_di_lbl("buf"); a.mov_dx(0x170); a.mov_cx(6)
    a.label("p_rd"); a.in_ax_dx(); a.emit(0xAB); a.emit(0xE2, 0xFC)
    a.call("wait_nb")
    a.label("do_print")
    # Print PREGAP_TOC_T2=<12 hex bytes>\n
    a.mov_si_lbl("s_hdr"); a.call("puts")
    a.mov_si_lbl("buf"); a.mov_cx(12)
    a.label("p_hex"); a.emit(0xAC); a.call("hex8"); a.emit(0xE2, 0xFA)
    a.mov_al(10); a.call("putc")
    a.mov_ax(0x4C00); a.emit(0xCD, 0x21)

    a.label("wait_nb")
    a.mov_dx(0x177)
    a.label("wnb_l"); a.in_al_dx(); a.emit(0xA8, 0x80); a.jcc8(0x75, "wnb_l"); a.emit(0xC3)
    a.label("putc")
    a.emit(0x50, 0x52); a.mov_dx(0x3FD)
    a.label("pw"); a.in_al_dx(); a.emit(0xA8, 0x20); a.jcc8(0x74, "pw")
    a.emit(0x5A, 0x58, 0x52); a.mov_dx(0x3F8); a.out_dx_al(); a.emit(0x5A, 0xC3)
    a.label("puts")
    a.emit(0xAC, 0x08, 0xC0); a.jcc8(0x74, "pd"); a.call("putc"); a.jmp("puts")
    a.label("pd"); a.emit(0xC3)
    a.label("hex4")
    a.emit(0x24, 0x0F, 0x04, 0x30, 0x3C, 0x39); a.jcc8(0x76, "h4o"); a.emit(0x04, 0x07)
    a.label("h4o"); a.call("putc"); a.emit(0xC3)
    a.label("hex8")
    a.emit(0x50, 0x51, 0xB1, 0x04, 0xD2, 0xE8); a.call("hex4"); a.emit(0x59, 0x58); a.call("hex4"); a.emit(0xC3)

    a.label("s_hdr"); a.db_str("PREGAP_TOC_T2=")
    a.label("pkt_toc0_t2"); a.emit_bytes(bytes([0x43, 0x02, 0x00, 0x00, 0x00, 0x00, 0x02, 0x00, 0x0C, 0x00, 0x00, 0x00]))
    a.label("buf"); a.emit_bytes(bytes(32))
    return a.link()


def run_hw_probe(vhd_path: Path, pack_dir: Path) -> tuple[bool, list[str]]:
    tmp = Path(tempfile.mkdtemp(prefix="z486_hwprobe_"))
    ovl = tmp / "ovl.qcow2"
    floppy = tmp / "probe.img"
    mon_sock = tmp / "mon.sock"
    ser_log = tmp / "serial.log"
    wav_file = tmp / "probe.wav"
    atapi_log = tmp / "atapi.log"
    report_lines: list[str] = []

    try:
        # Build 1.44MB FAT12 floppy with HWPROBE.COM, PGPROBE.COM, and RUNPROBE.BAT
        floppy.write_bytes(bytes(1474560))
        subprocess.run([MFORMAT, "-i", str(floppy), "-f", "1440", "::"], check=True)
        (tmp / "HWPROBE.COM").write_bytes(build_hwprobe_com())
        (tmp / "PGPROBE.COM").write_bytes(build_pregap_probe_com())
        (tmp / "RUNPROBE.BAT").write_bytes(
            b"@ECHO OFF\r\n"
            b"CALL imgtry ide10 D \"/cd/ftilt2/Full Tilt! 2 Pinball (USA).cue\"\r\n"
            b"A:\\HWPROBE.COM\r\n"
            b"CALL imgtry ide10 D \"/cd/TIncM2/tim2.cue\"\r\n"
            b"A:\\PGPROBE.COM\r\n"
        )
        subprocess.run(
            [MCOPY, "-i", str(floppy), str(tmp / "HWPROBE.COM"), str(tmp / "PGPROBE.COM"), str(tmp / "RUNPROBE.BAT"), "::/"],
            check=True,
        )

        with open(vhd_path, "rb") as vf:
            vf.seek(-512, os.SEEK_END)
            bfmt = "vpc" if vf.read(8) == b"conectix" else "raw"
        subprocess.run([QEMU_IMG, "create", "-q", "-f", "qcow2", "-b", str(vhd_path), "-F", bfmt, str(ovl)], check=True)

        env = os.environ.copy()
        env["MISTER_AO486_HOME"] = str(pack_dir)
        cmd = [
            str(QEMU_BIN),
            "-M", "pc,pcspk-audiodev=snd0",
            "-cpu", "486",
            "-m", "64",
            "-L", str(ROMS_DIR),
            "-L", "/opt/homebrew/share/qemu",
            "-vga", "none",
            "-device", "s3-vision864",
            "-drive", f"file={ovl},format=qcow2,if=ide,index=0,media=disk,backing.file.locking=off",
            "-drive", "if=ide,index=2,media=cdrom",
            "-drive", f"file={floppy},if=floppy,index=0,format=raw",
            "-audiodev", f"wav,id=snd0,path={wav_file}",
            "-device", "sb16,irq=7,dma=1,dma16=5,audiodev=snd0",
            "-device", "adlib,audiodev=snd0",
            "-device", "mister-mpu401",
            "-device", "mister-joystick",
            "-device", "mister-sysctl",
            "-serial", f"file:{ser_log}",
            "-display", "none",
            "-monitor", f"unix:{mon_sock},server,nowait",
            "-trace", "ide_atapi_cmd*",
            "-D", str(atapi_log),
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        time.sleep(0.6)

        def hmp(c: str) -> None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(str(mon_sock))
            s.settimeout(2.0)
            try: s.recv(4096)
            except Exception: pass
            s.sendall((c + "\n").encode())
            time.sleep(0.05)
            try: s.recv(4096)
            except Exception: pass
            s.close()

        def send_str(text: str) -> None:
            kmap = {' ': 'spc', '\n': 'ret', '.': 'dot', '\\': 'backslash', ':': 'shift-semicolon'}
            for ch in text:
                k = kmap.get(ch, ('shift-' + ch.lower()) if ch.isupper() else ch)
                hmp(f"sendkey {k}")
                time.sleep(0.03)

        # Boot option 3 (CLEAN: HIMEM + XCDROM + SHSUCDX + SBCTL I7 T6, lands at C:\>)
        for _ in range(14):
            time.sleep(0.25)
            hmp("sendkey 3")
        time.sleep(0.2)
        hmp("sendkey ret")
        time.sleep(3.5)

        send_str("A:\\RUNPROBE.BAT\n")
        deadline = time.time() + 25.0
        while time.time() < deadline:
            if ser_log.exists() and "PREGAP_TOC_T2=" in ser_log.read_text(errors="replace"):
                time.sleep(0.5)
                break
            time.sleep(0.4)

        hmp("quit")
        proc.communicate(timeout=5)

        kv: dict[str, str] = {}
        if ser_log.exists():
            for ln in ser_log.read_text(errors="replace").splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    kv[k.strip()] = v.strip()

        # Verify every hardware assertion
        checks: list[tuple[str, bool, str]] = []
        def chk(name: str, ok: bool, detail: str) -> None:
            checks.append((name, ok, detail))

        chk("S3 Vision864 Chip ID (CR2D/2E/30)", kv.get("S3_ID") == "88C0C0", f"got={kv.get('S3_ID')}")
        chk("S3 7-bit CR6A (non-masked 0x5F)", kv.get("S3_CR6A") == "5F", f"got={kv.get('S3_CR6A')}")
        chk("S3 8514/A ADVFUNC_CNTL 0x4AE8 I/O R/W (0x0001)", kv.get("S3_ADVFUNC") == "0001", f"got={kv.get('S3_ADVFUNC')}")
        chk("S3 8514/A GP_STAT Idle (0x0400)", kv.get("S3_GPSTAT") == "0400", f"got={kv.get('S3_GPSTAT')}")
        chk("S3 8514/A GP_STAT[8] DATA_AVAIL during PIX_TRANS read (0x0500)", kv.get("S3_GPDA") == "0500", f"got={kv.get('S3_GPDA')}")
        chk("S3 8514/A Screen-to-CPU PIX_TRANS readback (5A5A5A5A)", kv.get("S3_PTRD") == "5A5A5A5A", f"got={kv.get('S3_PTRD')}")
        chk("S3 12-bit signed negative RECT + CUR_X preserved (0FFC7777)", kv.get("S3_NEG") == "0FFC7777", f"got={kv.get('S3_NEG')}")
        chk("S3 0x3C6 DAC PEL Mask default (0xFF)", kv.get("S3_DACM") == "FF", f"got={kv.get('S3_DACM')}")
        chk("S3 CR4A HGC color stack read auto-increment (112233)", kv.get("S3_CR4A") == "112233", f"got={kv.get('S3_CR4A')}")
        chk("S3 8514/A CMD_POLY solid scanline fill (A5A5)", kv.get("S3_POLY") == "A5A5", f"got={kv.get('S3_POLY')}")
        chk("S3 8514/A Bresenham line DESTY_AXSTP/DESTX_DIASTP (3C)", kv.get("S3_LINE") == "3C", f"got={kv.get('S3_LINE')}")
        chk("S3 8514/A 0xBEE8 read_sel auto-increment (01DF027F)", kv.get("S3_AUTOINC") == "01DF027F", f"got={kv.get('S3_AUTOINC')}")
        chk("IBM PC Gameport 0x201 RC one-shot (FF -> F0)", kv.get("JOY_201") == "FFF0", f"got={kv.get('JOY_201')}")
        jp = int(kv.get("JOY_POLL", "FFFF"), 16)
        chk("IBM PC Gameport 0x201 8 MHz ISA pacing (<=450 polls at center 576us)", 100 <= jp <= 450, f"polls={jp}")
        chk("SB16 DSP Reset (0xAA)", kv.get("SB_RST") == "AA", f"got={kv.get('SB_RST')}")
        chk("SB16 High-Speed DMA Abort Reset (0x90 -> 2x6h 1->0 -> 0xAA)", kv.get("SB_HSRST") == "AA", f"got={kv.get('SB_HSRST')}")
        sbp_hex = kv.get("SB_PACE", "0000FFFF")
        sb_ticks = int(sbp_hex[:4], 16) if len(sbp_hex) == 8 else 0
        unp_ticks = int(sbp_hex[4:8], 16) if len(sbp_hex) == 8 else 0xFFFF
        chk("SB16 0x22C 8 MHz ISA pacing (100x reads >= 150 PIT ticks vs 0x80)", sb_ticks >= 150 and sb_ticks > unp_ticks * 2, f"sb={sb_ticks} unpaced={unp_ticks}")
        chk("SB16 DSP Version (4.05)", kv.get("SB_VER") == "0405", f"got={kv.get('SB_VER')}")
        chk("SB16 Mixer 0x80 CT1745 IRQ7 (0xF4)", kv.get("SB_M80_INIT") == "F4", f"got={kv.get('SB_M80_INIT')}")
        chk("SB16 Mixer 0x80 preserves IRQ7 on 0xAE/0xAD (0xF4)", kv.get("SB_M80_AFTER") == "F4", f"got={kv.get('SB_M80_AFTER')}")
        chk("SB16 Mixer 0x81 (DMA1 + HDMA5 = 0x22)", kv.get("SB_M81") == "22", f"got={kv.get('SB_M81')}")
        chk("SBPro 0xAD CT1345 3-bit Mixer coupling (D8D8E8E8)", kv.get("SBP_COUPLE") == "D8D8E8E8", f"got={kv.get('SBP_COUPLE')}")
        chk("SB16 0xAE CT1745 4-bit Mixer coupling (A8A8C8C8)", kv.get("SB_COUPLE") == "A8A8C8C8", f"got={kv.get('SB_COUPLE')}")
        chk("SB16 DSP 0xD8 speaker status + 0x08 ASP probe (FF00FF)", kv.get("SB_D808") == "FF00FF", f"got={kv.get('SB_D808')}")
        chk("SB16 8-bit IRQ7 status (0x82 = 0x21)", kv.get("SB_M82") == "21", f"got={kv.get('SB_M82')}")
        chk("SB16 Mixer 0x80 dynamic IRQ rebinding (F2 -> F4)", kv.get("SB_IRQDYN") == "F2F4", f"got={kv.get('SB_IRQDYN')}")
        chk("OPL3 Status signature (bits 1..2 == 0)", (int(kv.get("OPL_ST0", "FF"), 16) & 0xE6) == 0x00, f"got={kv.get('OPL_ST0')}")
        chk("OPL3 0x38A bus float readback (0xFF)", kv.get("OPL_38A") == "FF", f"got={kv.get('OPL_38A')}")
        chk("OPL3 Real 80us Timer 1 (00 at 0us -> C0 after wait)", kv.get("OPL_ST1") == "00C0", f"got={kv.get('OPL_ST1')}")
        chk("MPU-401 Initial status (0x80)", kv.get("MPU_ST0") == "80", f"got={kv.get('MPU_ST0')}")
        chk("MPU-401 Reset 0xFF -> st=00 data=FE st=80", kv.get("MPU_RST") == "00FE80", f"got={kv.get('MPU_RST')}")
        chk("MPU-401 Shared SB16 Mixer 0x82 bit2 IRQ (24 -> 20)", kv.get("MPU_IRQ") == "2420", f"got={kv.get('MPU_IRQ')}")
        chk("MPU-401 UART 0x3F -> ACK=FE", kv.get("MPU_UART") == "FE", f"got={kv.get('MPU_UART')}")
        chk("PIT Ch2 GATE2=0 forces OUT2=1 (0x61 bit5)", (int(kv.get("PIT_G0", "0"), 16) & 0x20) == 0x20, f"got={kv.get('PIT_G0')}")
        chk("PC Speaker PIT Ch2 executed", kv.get("PCSPK") == "OK", f"got={kv.get('PCSPK')}")
        chk("RTC Reg C PF sets with PIE=0 (bit6=1)", (int(kv.get("RTC_PF", "0"), 16) & 0x40) == 0x40, f"got={kv.get('RTC_PF')}")
        chk("MiSTer SYSCTL 0x8888..0x888F (Z486 + commit 0x83)", kv.get("SYSCTL") == "5A34383683", f"got={kv.get('SYSCTL')}")

        # ATAPI checks
        ua = kv.get("ATAPI_UA", "")
        chk("ATAPI IMGSET one-shot UNIT ATTENTION (ERR + 06/28)", len(ua) == 6 and (int(ua[:2], 16) & 1) == 1 and ua[2:6] == "0628", f"got={ua}")
        toc0 = kv.get("ATAPI_TOC0_T9", "")
        # bytes: [lenH lenL first=01 last=17] [00 ctrl=10 trk=09 00] [00 M=15 S=22 F=1A]
        chk("ATAPI READ TOC fmt=0 Track 09 MSF=21:34:26", toc0[4:8] == "0117" and toc0[10:24] == "1009000015221A", f"got={toc0}")
        toc1 = kv.get("ATAPI_TOC1_MSF", "")
        chk("ATAPI READ TOC fmt=1 Multi-Session MSF=00:02:00", toc1[10:14] == "1401" and toc1[16:24] == "00000200", f"got={toc1}")
        seek_t9 = kv.get("ATAPI_SEEK_T9", "")
        chk("ATAPI 0x2B SEEK to Audio Track 09 + SubQ head pos", len(seek_t9) == 4 and (int(seek_t9[:2], 16) & 1) == 0 and seek_t9[2:4] == "09", f"got={seek_t9}")
        chk("ATAPI 0x42 READ SUB-CHANNEL fmt=0x02 UPC (140200)", kv.get("ATAPI_SUBQ_UPC") == "140200", f"got={kv.get('ATAPI_SUBQ_UPC')}")
        chk("ATAPI 0x5A MODE SENSE Page 0x3F All Pages (003C)", kv.get("ATAPI_MS_ALL") == "003C", f"got={kv.get('ATAPI_MS_ALL')}")
        pd = kv.get("ATAPI_PLAY_DATA", "")
        chk("ATAPI 0x47 PLAY AUDIO on DATA Track rejected (05/64)", len(pd) == 6 and (int(pd[:2], 16) & 1) == 1 and pd[2:6] == "0564", f"got={pd}")
        toc2 = kv.get("ATAPI_TOC2", "")
        # Raw TOC: A0 first=01 at byte 12 (hex 24), A1 last=17 at byte 23 (hex 46)
        chk("ATAPI READ TOC fmt=2 Raw TOC (A0=01, A1=17)", toc2[14:16] == "A0" and toc2[24:26] == "01" and toc2[36:38] == "A1" and toc2[46:48] == "17", f"got={toc2[:52]}")
        chk("ATAPI READ DISC INFO last_track=23 (0x17)", kv.get("ATAPI_DISCINFO_LAST") == "17", f"got={kv.get('ATAPI_DISCINFO_LAST')}")
        chk("ATAPI MODE SENSE 0x0E PC=0 (01FF02FF)", kv.get("ATAPI_MS_P0", "").startswith("01FF02FF"), f"got={kv.get('ATAPI_MS_P0')}")
        chk("ATAPI MODE SENSE 0x0E PC=1 changeable (0FFF0FFF)", kv.get("ATAPI_MS_P1", "").startswith("0FFF0FFF"), f"got={kv.get('ATAPI_MS_P1')}")
        chk("ATAPI MODE SENSE 0x0E PC=2 default (01FF02FF)", kv.get("ATAPI_MS_P2", "").startswith("01FF02FF"), f"got={kv.get('ATAPI_MS_P2')}")
        chk("ATAPI MODE SELECT 0x55 live volume (01800240)", kv.get("ATAPI_MSEL_CHK") == "01800240", f"got={kv.get('ATAPI_MSEL_CHK')}")
        play_st = int(kv.get("ATAPI_PLAY_ST", "FF"), 16)
        chk("ATAPI PLAY AUDIO MSF (0x47 BCL=0) no ERR", (play_st & 0x01) == 0, f"status=0x{play_st:02X}")
        chk("ATAPI READ SUB-CHANNEL SubQ=0 (status=0x11, len=0)", kv.get("ATAPI_SUBQ0") == "00110000", f"got={kv.get('ATAPI_SUBQ0')}")
        subq1 = kv.get("ATAPI_SUBQ1", "")
        # bytes: 00 11 00 0C 01 10 09 01 [abs 00 15 22+s F] [rel 00 00 01..02 F]
        rel_m = int(subq1[26:28], 16) if len(subq1) >= 32 else 99
        rel_s = int(subq1[28:30], 16) if len(subq1) >= 32 else 99
        chk("ATAPI READ SUB-CHANNEL SubQ=1 (trk=09, rel_MSF=00:01..02)", subq1[2:4] == "11" and subq1[10:14] == "1009" and rel_m == 0 and 1 <= rel_s <= 3, f"got={subq1}")
        chk("ATAPI PAUSE (0x4B BCL=0) -> 0x12", kv.get("ATAPI_PAUSED") == "12", f"got={kv.get('ATAPI_PAUSED')}")
        chk("ATAPI RESUME (0x4B BCL=0) -> 0x11", kv.get("ATAPI_RESUMED") == "11", f"got={kv.get('ATAPI_RESUMED')}")
        chk("ATAPI STOP (0x4E BCL=0) -> 0x15", kv.get("ATAPI_STOPPED") == "15", f"got={kv.get('ATAPI_STOPPED')}")

        # PREGAP 00:02:00 check on TIM 2 (file 04:40:48 + 2s pregap + 2s lead-in = 04:44:48 = 04 2C 30)
        pg_toc = kv.get("PREGAP_TOC_T2", "")
        chk("CUE PREGAP 00:02:00 TIM2 Track 02 MSF=04:44:48", pg_toc[10:24] == "10020000042C30", f"got={pg_toc}")

        # Audio waveform checks (OPL3 Bank 1 + PC Speaker + Bit-exact Track 09 Red Book PCM!)
        wav_bytes = wav_file.read_bytes()[44:] if wav_file.exists() and wav_file.stat().st_size > 44 else b""
        n = (len(wav_bytes) // 2) * 2
        samples = struct.unpack(f"<{n // 2}h", wav_bytes[:n])[::4] if n else ()
        rms = math.sqrt(sum(x * x for x in samples) / len(samples)) if samples else 0.0
        peak = max((abs(x) for x in samples), default=0)
        chk("Audio WAV captured (OPL3 Bank1 + PCSPK + CD-DA)", rms > 500.0 and peak > 5000, f"bytes={len(wav_bytes)} rms={rms:.1f} peak={peak}")

        # Bit-exact check of Track 09 LBA 96926+75 (1.0s into Track 09) in BOTH captured WAV and ATAPI 0xBE READ CD!
        ft2_bin = pack_dir / "cd" / "ftilt2" / "Full Tilt! 2 Pinball (USA).bin"
        if ft2_bin.exists():
            with open(ft2_bin, "rb") as bf:
                bf.seek((96926 + 75) * 2352)
                needle = bf.read(128)
            found_off = wav_bytes.find(needle)
            chk("Bit-exact Red Book PCM (Track 09 LBA 97001)", found_off >= 0, f"offset={found_off}")
            exp16 = needle[:16].hex().upper()
            chk("ATAPI 0xBE READ CD raw 2352B sector bit-exact", kv.get("ATAPI_READCD") == exp16, f"got={kv.get('ATAPI_READCD')} exp={exp16}")

        all_ok = all(c[1] for c in checks)
        for name, ok, detail in checks:
            tag = "PASS" if ok else "FAIL"
            line = f"  [{tag}] {name} ({detail})"
            report_lines.append(line)
            print(line, flush=True)
        passed = sum(1 for c in checks if c[1])
        summary = f"HARDWARE PROBE SUMMARY: {passed}/{len(checks)} PASSED"
        report_lines.append(summary)
        print(f"\n{summary}\n", flush=True)
        return all_ok, report_lines
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def build_et4000_probe_com() -> bytes:
    """Assemble ET4KPROB.COM: exercises native Tseng ET4000AX (et4000ax.rom V8.00N),
    0x3BF/0x3D8 KEY, SR06/SR07, CR33/CR35 (CR11[7] protect)/CR3F, 0x3CB AX ID,
    0x3CD/0x3CB independent dual-aperture 2MB banking, 0x3C6 STG1700 HiColor DAC,
    and real VBE 101h (8bpp) / 111h (16bpp 5:6:5) / 112h (24bpp) scanout.
    """
    a = Asm16(0x0100)

    def out8(port: int, val: int) -> None:
        a.mov_dx(port); a.mov_al(val); a.out_dx_al()

    def in8(port: int) -> None:
        a.mov_dx(port); a.in_al_dx()

    def cr_wr(idx: int, val: int) -> None:
        a.mov_dx(0x3D4); a.mov_ax((val << 8) | idx); a.out_dx_ax()

    def cr_rd(idx: int) -> None:
        out8(0x3D4, idx); in8(0x3D5)

    def sr_wr(idx: int, val: int) -> None:
        a.mov_dx(0x3C4); a.mov_ax((val << 8) | idx); a.out_dx_ax()

    def sr_rd(idx: int) -> None:
        out8(0x3C4, idx); in8(0x3C5)

    def ser_puts(lbl: str) -> None:
        a.mov_si_lbl(lbl); a.call("puts")

    # 1. VBE INT 10h AX=4F00h (Get VBE Controller Info -> "VESA" + TotalMemory in 64KB blocks)
    # ES = CS = DS in .COM
    a.mov_ax(0x4F00)
    a.mov_di_lbl("vbe_buf")
    a.emit(0xCD, 0x10)  # int 10h
    a.emit(0x50)        # push ax (status = 004F)
    ser_puts("s_vbe")
    a.emit(0x58); a.call("hex16")
    a.mov_si_lbl("vbe_buf"); a.mov_cx(4)
    a.label("vbe_sig_l"); a.emit(0xAC); a.call("hex8"); a.emit(0xE2, 0xFA)
    a.mov_si_lbl("vbe_buf"); a.emit(0x8B, 0x44, 0x12)  # mov ax, [si+18] (TotalMemory)
    a.call("hex16")
    a.mov_al(10); a.call("putc")

    # 2. 6845 / Tseng KEY (0x3BF + 0x3D8):
    #    3BF=03, 3D8=A0 -> read 3D8 == E0 (dmc7=1, herc2nd=1, dmc5=1)
    #    3BF=01, 3D8=00 -> read 3D8 == A0 (window closed -> dmc7/dmc5 preserved, herc2nd=0)
    out8(0x3BF, 0x03); out8(0x3D8, 0xA0); in8(0x3D8); a.emit(0x50)
    out8(0x3BF, 0x01); out8(0x3D8, 0x00); in8(0x3D8); a.emit(0x50)
    out8(0x3BF, 0x03); out8(0x3D8, 0xA0)  # re-open KEY cleanly
    ser_puts("s_key")
    a.emit(0x5B, 0x58)  # al = E0, bl = A0
    a.call("hex8"); a.emit(0x88, 0xD8); a.call("hex8"); a.mov_al(10); a.call("putc")

    # 3. Extended Sequencer SR06 / SR07 R/W
    sr_wr(0x06, 0x5A); sr_wr(0x07, 0xA5)
    sr_rd(0x06); a.emit(0x50)
    sr_rd(0x07); a.emit(0x50)
    sr_wr(0x06, 0x00); sr_wr(0x07, 0x00)
    ser_puts("s_sr67")
    a.emit(0x5B, 0x58)
    a.call("hex8"); a.emit(0x88, 0xD8); a.call("hex8"); a.mov_al(10); a.call("putc")

    # 4. Extended CRTC CR35 protection via CR11[7] + CR33/CR3F R/W
    cr_rd(0x11); a.emit(0x50)           # save original CR11
    a.emit(0x24, 0x7F)                  # clear CR11[7]
    a.mov_dx(0x3D5); a.out_dx_al()
    cr_wr(0x35, 0x0F); cr_rd(0x35); a.emit(0x50)  # unprotected -> 0F
    cr_rd(0x11); a.emit(0x0C, 0x80); a.mov_dx(0x3D5); a.out_dx_al()  # set CR11[7] protect
    cr_wr(0x35, 0x90); cr_rd(0x35); a.emit(0x50)  # protected -> 9F (bits 7 & 4 changed, [6:5,3:0] kept)
    # Restore CR11 and clear CR35
    cr_rd(0x11); a.emit(0x24, 0x7F); a.mov_dx(0x3D5); a.out_dx_al()
    cr_wr(0x35, 0x00)
    ser_puts("s_cr35")
    a.emit(0x5B, 0x58)  # al=0F, bl=9F
    a.call("hex8"); a.emit(0x88, 0xD8); a.call("hex8")
    a.emit(0x58)        # pop saved CR11
    a.emit(0x50); out8(0x3D4, 0x11); a.emit(0x58); a.mov_dx(0x3D5); a.out_dx_al()
    a.mov_al(10); a.call("putc")

    # 5. Extended Segment Select 0x3CB W32-vs-AX Identity (write 0x33 -> read 0x11)
    out8(0x3CB, 0x33); in8(0x3CB); a.emit(0x50)
    out8(0x3CB, 0x00); out8(0x3CD, 0x00)
    ser_puts("s_3cb")
    a.emit(0x58); a.call("hex8"); a.mov_al(10); a.call("putc")

    # 6. HiColor RAMDAC 0x3C6: exact STG1700 protocol (matches boot1.rom 0x7A8C/0x7B29):
    #    set cmd bit 4 (0x10), reset 3C8, 4 reads 3C6, 5th read 3C6 -> ext mode, write 01, 00, read 3C6 -> 0x01!
    in8(0x3C8)
    in8(0x3C6); in8(0x3C6); in8(0x3C6); in8(0x3C6)
    out8(0x3C6, 0x10)
    in8(0x3C8)
    in8(0x3C6); in8(0x3C6); in8(0x3C6); in8(0x3C6)
    in8(0x3C6)         # 5th read: enters STG1700 ext mode
    out8(0x3C6, 0x01)  # index 0x01 (DAC ID)
    out8(0x3C6, 0x00)  # zero high byte
    in8(0x3C6); a.emit(0x50)  # expect 0x01!
    # Disarm STG1700 ext mode (write 0x00 to hidac_cmd, reset 3C8)
    in8(0x3C8)
    in8(0x3C6); in8(0x3C6); in8(0x3C6); in8(0x3C6)
    out8(0x3C6, 0x00)
    in8(0x3C8)
    ser_puts("s_hidac")
    a.emit(0x58); a.call("hex8"); a.mov_al(10); a.call("putc")

    # 7. Dual-Aperture Independent Read/Write 2 MB Banking in VBE 0x101 (640x480x8bpp)
    a.mov_ax(0x4F02); a.mov_bx(0x0101); a.emit(0xCD, 0x10)
    a.emit(0x06)  # push es
    a.mov_ax(0xA000); a.emit(0x8E, 0xC0)  # mov es, 0xA000
    # Bank 0: write 0x5A
    out8(0x3CB, 0x00); out8(0x3CD, 0x00)
    a.emit(0x26, 0xC6, 0x06, 0x00, 0x00, 0x5A)  # mov byte es:[0], 0x5A
    # Bank 17 (1 MB + 64 KB: 3CB=0x11, 3CD=0x11): write 0xA5
    out8(0x3CB, 0x11); out8(0x3CD, 0x11)
    a.emit(0x26, 0xC6, 0x06, 0x00, 0x00, 0xA5)
    # Bank 31 (top of 2 MB: 3CB=0x11, 3CD=0xFF): write 0x3C
    out8(0x3CB, 0x11); out8(0x3CD, 0xFF)
    a.emit(0x26, 0xC6, 0x06, 0x00, 0x00, 0x3C)
    # Dual aperture: seg_rd=17, seg_wr=0 (3CB=0x10, 3CD=0x10)
    out8(0x3CB, 0x10); out8(0x3CD, 0x10)
    a.emit(0x26, 0xA0, 0x00, 0x00)  # mov al, es:[0] -> must read bank 17 (0xA5)!
    a.emit(0x50)
    a.emit(0x26, 0xC6, 0x06, 0x00, 0x00, 0x77)  # write 0x77 -> bank 0 only!
    # Verify bank 0 == 77, bank 17 == A5, bank 31 == 3C
    out8(0x3CB, 0x00); out8(0x3CD, 0x00); a.emit(0x26, 0xA0, 0x00, 0x00); a.emit(0x50)
    out8(0x3CB, 0x11); out8(0x3CD, 0x11); a.emit(0x26, 0xA0, 0x00, 0x00); a.emit(0x50)
    out8(0x3CB, 0x11); out8(0x3CD, 0xFF); a.emit(0x26, 0xA0, 0x00, 0x00); a.emit(0x50)
    # Pop the 4 banked read bytes BEFORE restoring saved ES!
    a.emit(0x5B, 0x59, 0x5A, 0x58)  # al=A5, dl=77, cl=A5, bl=3C
    a.emit(0x07)  # pop es
    a.emit(0x50, 0x52, 0x51, 0x53)
    ser_puts("s_bank2m")
    a.emit(0x5B, 0x59, 0x5A, 0x58)
    a.call("hex8")
    a.emit(0x88, 0xD0); a.call("hex8")
    a.emit(0x88, 0xC8); a.call("hex8")
    a.emit(0x88, 0xD8); a.call("hex8")
    a.mov_al(10); a.call("putc")

    # 8. Real VBE 0x111 (640x480x16bpp 5:6:5): fill banks 0..4 RED (0xF800), banks 5..9 GREEN (0x07E0)
    a.mov_ax(0x4F02); a.mov_bx(0x0111); a.emit(0xCD, 0x10)
    a.emit(0x06)
    a.mov_ax(0xA000); a.emit(0x8E, 0xC0)
    out8(0x3CB, 0x00)
    a.mov_bx(0)
    a.label("f16_loop")
    a.mov_dx(0x3CD); a.emit(0x88, 0xD8); a.out_dx_al()  # wr_bank = bl
    a.emit(0x31, 0xFF)          # xor di, di
    a.mov_cx(0x8000)            # 32768 words = 64 KB
    a.mov_ax(0xF800)            # RED 5:6:5
    a.emit(0x80, 0xFB, 0x05)    # cmp bl, 5
    a.jcc8(0x72, "f16_fill")    # jb f16_fill
    a.mov_ax(0x07E0)            # GREEN 5:6:5
    a.label("f16_fill")
    a.emit(0xF3, 0xAB)          # rep stosw
    a.emit(0xFE, 0xC3)          # inc bl
    a.emit(0x80, 0xFB, 0x0A)    # cmp bl, 10
    a.jcc8(0x72, "f16_loop")
    a.emit(0x07)
    ser_puts("s_16bpp"); a.mov_al(10); a.call("putc")
    # Wait for keystroke from host after screendump
    a.mov_ax(0x0000); a.emit(0xCD, 0x16)

    # 9. Real VBE 0x112 (640x480x24bpp TrueColor): fill banks 0..14 with BGR=(0xFF, 0x80, 0x10) -> RGB=(16,128,255)
    a.mov_ax(0x4F02); a.mov_bx(0x0112); a.emit(0xCD, 0x10)
    a.emit(0x06)
    a.mov_ax(0xA000); a.emit(0x8E, 0xC0)
    out8(0x3CB, 0x00)
    # 640*480*3 = 921,600 bytes = 14 banks + 4096 bytes. Write aligned 3-byte pixels across banks 0..14!
    # Byte index mod 3 shifts by 65536 % 3 = 1 per bank! Use SI as phase (0=B:FF, 1=G:80, 2=R:10).
    a.mov_bx(0)
    a.emit(0x31, 0xF6)          # xor si, si
    a.label("f24_bank")
    a.mov_dx(0x3CD); a.emit(0x88, 0xD8); a.out_dx_al()
    a.emit(0x31, 0xFF)          # xor di, di
    a.mov_cx(0x0000)            # 65536 bytes
    a.label("f24_px")
    a.mov_al(0xFF)              # B = 255
    a.emit(0x83, 0xFE, 0x00)    # cmp si, 0
    a.jcc8(0x74, "f24_st")
    a.mov_al(0x80)              # G = 128
    a.emit(0x83, 0xFE, 0x01)    # cmp si, 1
    a.jcc8(0x74, "f24_st")
    a.mov_al(0x10)              # R = 16
    a.label("f24_st")
    a.emit(0xAA)                # stosb
    a.emit(0x46)                # inc si
    a.emit(0x83, 0xFE, 0x03)    # cmp si, 3
    a.jcc8(0x72, "f24_next")
    a.emit(0x31, 0xF6)          # xor si, si
    a.label("f24_next")
    a.emit(0x49)                # dec cx
    a.jcc8(0x75, "f24_px")      # jnz f24_px
    a.emit(0xFE, 0xC3)
    a.emit(0x80, 0xFB, 0x0F)    # 15 banks = 983,040 bytes >= 921,600
    a.jcc8(0x72, "f24_bank")
    a.emit(0x07)
    ser_puts("s_24bpp"); a.mov_al(10); a.call("putc")
    a.mov_ax(0x0000); a.emit(0xCD, 0x16)

    # Restore text mode 03h and exit
    a.mov_ax(0x0003); a.emit(0xCD, 0x10)
    a.mov_ax(0x4C00); a.emit(0xCD, 0x21)

    # Helpers
    a.label("putc")
    a.emit(0x50, 0x52); a.mov_dx(0x3FD)
    a.label("pw"); a.in_al_dx(); a.emit(0xA8, 0x20); a.jcc8(0x74, "pw")
    a.emit(0x5A, 0x58, 0x52); a.mov_dx(0x3F8); a.out_dx_al(); a.emit(0x5A, 0xC3)
    a.label("puts")
    a.emit(0xAC, 0x08, 0xC0); a.jcc8(0x74, "pd"); a.call("putc"); a.jmp("puts")
    a.label("pd"); a.emit(0xC3)
    a.label("hex4")
    a.emit(0x24, 0x0F, 0x04, 0x30, 0x3C, 0x39); a.jcc8(0x76, "h4o"); a.emit(0x04, 0x07)
    a.label("h4o"); a.call("putc"); a.emit(0xC3)
    a.label("hex8")
    a.emit(0x50, 0x51, 0xB1, 0x04, 0xD2, 0xE8); a.call("hex4"); a.emit(0x59, 0x58); a.call("hex4"); a.emit(0xC3)
    a.label("hex16")
    a.emit(0x50, 0x88, 0xE0); a.call("hex8"); a.emit(0x58); a.call("hex8"); a.emit(0xC3)

    for lbl, txt in [
        ("s_vbe", "ET4K_VBE="),
        ("s_key", "ET4K_KEY="),
        ("s_sr67", "ET4K_SR67="),
        ("s_cr35", "ET4K_CR35="),
        ("s_3cb", "ET4K_3CB="),
        ("s_hidac", "ET4K_HIDAC="),
        ("s_bank2m", "ET4K_BANK2M="),
        ("s_16bpp", "ET4K_16BPP=READY"),
        ("s_24bpp", "ET4K_24BPP=READY"),
    ]:
        a.label(lbl); a.db_str(txt)
    a.label("vbe_buf"); a.emit_bytes(bytes(512))
    return a.link()


def _read_ppm_pixel(ppm_path: Path, x: int, y: int) -> tuple[int, int, tuple[int, int, int]]:
    data = ppm_path.read_bytes()
    assert data[:2] == b"P6"
    idx = 2
    tokens: list[bytes] = []
    while len(tokens) < 3:
        while idx < len(data) and data[idx] in b" \t\r\n":
            idx += 1
        if data[idx] == ord("#"):
            while idx < len(data) and data[idx] != ord("\n"):
                idx += 1
            continue
        start = idx
        while idx < len(data) and data[idx] not in b" \t\r\n":
            idx += 1
        tokens.append(data[start:idx])
    w, h, _ = int(tokens[0]), int(tokens[1]), int(tokens[2])
    rgb = data[idx + 1 :]
    off = (y * w + x) * 3
    return w, h, (rgb[off], rgb[off + 1], rgb[off + 2])


def run_et4000_probe(vhd_path: Path, pack_dir: Path) -> tuple[bool, list[str]]:
    tmp = Path(tempfile.mkdtemp(prefix="z486_et4kprobe_"))
    ovl = tmp / "ovl.qcow2"
    floppy = tmp / "probe.img"
    mon_sock = tmp / "mon.sock"
    ser_log = tmp / "serial.log"
    ppm16 = tmp / "et4k_16bpp.ppm"
    ppm24 = tmp / "et4k_24bpp.ppm"
    report_lines: list[str] = []

    try:
        floppy.write_bytes(bytes(1474560))
        subprocess.run([MFORMAT, "-i", str(floppy), "-f", "1440", "::"], check=True)
        (tmp / "ET4KPROB.COM").write_bytes(build_et4000_probe_com())
        subprocess.run([MCOPY, "-i", str(floppy), str(tmp / "ET4KPROB.COM"), "::/"], check=True)

        with open(vhd_path, "rb") as vf:
            vf.seek(-512, os.SEEK_END)
            bfmt = "vpc" if vf.read(8) == b"conectix" else "raw"
        subprocess.run([QEMU_IMG, "create", "-q", "-f", "qcow2", "-b", str(vhd_path), "-F", bfmt, str(ovl)], check=True)

        env = os.environ.copy()
        env["MISTER_AO486_HOME"] = str(pack_dir)
        cmd = [
            str(QEMU_BIN),
            "-M", "pc",
            "-cpu", "486",
            "-m", "32",
            "-L", str(ROMS_DIR),
            "-L", str(SANDBOX_ROOT / "qemu-11.1.4" / "pc-bios"),
            "-L", "/opt/homebrew/share/qemu",
            "-vga", "none",
            "-device", "et4000ax",
            "-drive", f"file={ovl},format=qcow2,if=ide,index=0,media=disk,backing.file.locking=off",
            "-drive", f"file={floppy},if=floppy,index=0,format=raw",
            "-serial", f"file:{ser_log}",
            "-display", "none",
            "-monitor", f"unix:{mon_sock},server,nowait",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        time.sleep(0.6)

        def hmp(c: str) -> None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(str(mon_sock))
            s.settimeout(2.0)
            try: s.recv(4096)
            except Exception: pass
            s.sendall((c + "\n").encode())
            time.sleep(0.06)
            try: s.recv(4096)
            except Exception: pass
            s.close()

        def send_str(text: str) -> None:
            kmap = {' ': 'spc', '\n': 'ret', '.': 'dot', '\\': 'backslash', ':': 'shift-semicolon'}
            for ch in text:
                k = kmap.get(ch, ('shift-' + ch.lower()) if ch.isupper() else ch)
                hmp(f"sendkey {k}")
                time.sleep(0.03)

        for _ in range(14):
            time.sleep(0.25)
            hmp("sendkey 3")
        time.sleep(0.2)
        hmp("sendkey ret")
        time.sleep(3.5)

        send_str("A:\\ET4KPROB.COM\n")
        deadline = time.time() + 20.0
        got16 = False
        got24 = False
        while time.time() < deadline:
            txt = ser_log.read_text(errors="replace") if ser_log.exists() else ""
            if not got16 and "ET4K_16BPP=READY" in txt:
                time.sleep(0.4)
                hmp(f"screendump {ppm16}")
                time.sleep(0.2)
                got16 = True
                hmp("sendkey spc")
            if got16 and not got24 and "ET4K_24BPP=READY" in txt:
                time.sleep(0.4)
                hmp(f"screendump {ppm24}")
                time.sleep(0.2)
                got24 = True
                hmp("sendkey spc")
                time.sleep(0.3)
                break
            time.sleep(0.25)

        hmp("quit")
        proc.communicate(timeout=5)

        kv: dict[str, str] = {}
        if ser_log.exists():
            for ln in ser_log.read_text(errors="replace").splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    kv[k.strip()] = v.strip()

        checks: list[tuple[str, bool, str]] = []
        def chk(name: str, ok: bool, detail: str) -> None:
            checks.append((name, ok, detail))

        # VBE 4F00h: status=004F, sig="VESA"=56455341, TotalMemory=0020 (32 * 64KB = 2 MB!)
        chk("ET4000AX V8.00N VBE 4F00h (004F + VESA + 2MB=0020)", kv.get("ET4K_VBE") == "004F564553410020", f"got={kv.get('ET4K_VBE')}")
        chk("ET4000AX 0x3BF/0x3D8 Tseng KEY gating (E0 -> A0)", kv.get("ET4K_KEY") == "E0A0", f"got={kv.get('ET4K_KEY')}")
        chk("ET4000AX Extended Sequencer SR06/SR07 R/W (5AA5)", kv.get("ET4K_SR67") == "5AA5", f"got={kv.get('ET4K_SR67')}")
        chk("ET4000AX CR35 Overflow + CR11[7] protection (0F -> 9F)", kv.get("ET4K_CR35") == "0F9F", f"got={kv.get('ET4K_CR35')}")
        chk("ET4000AX 0x3CB W32-vs-AX Identity (write 33 -> read 11)", kv.get("ET4K_3CB") == "11", f"got={kv.get('ET4K_3CB')}")
        chk("ET4000AX 0x3C6 STG1700 HiColor DAC 4-read probe (01)", kv.get("ET4K_HIDAC") == "01", f"got={kv.get('ET4K_HIDAC')}")
        chk("ET4000AX Dual-Aperture 2MB Banking (0x3CD+0x3CB: A577A53C)", kv.get("ET4K_BANK2M") == "A577A53C", f"got={kv.get('ET4K_BANK2M')}")

        if ppm16.is_file():
            w16, h16, top_rgb = _read_ppm_pixel(ppm16, 100, 50)
            _, _, bot_rgb = _read_ppm_pixel(ppm16, 100, 400)
            ok16 = (w16 == 640 and h16 == 480 and top_rgb[0] >= 248 and top_rgb[1] == 0 and top_rgb[2] == 0
                    and bot_rgb[0] == 0 and bot_rgb[1] >= 252 and bot_rgb[2] == 0)
            chk("ET4000AX VBE 111h 640x480x16bpp (5:6:5) pixel-exact scanout", ok16, f"{w16}x{h16} top={top_rgb} bot={bot_rgb}")
        else:
            chk("ET4000AX VBE 111h 640x480x16bpp (5:6:5) pixel-exact scanout", False, "no ppm16 captured")

        if ppm24.is_file():
            w24, h24, mid_rgb = _read_ppm_pixel(ppm24, 320, 240)
            ok24 = (w24 == 640 and h24 == 480 and mid_rgb == (16, 128, 255))
            chk("ET4000AX VBE 112h 640x480x24bpp TrueColor pixel-exact scanout", ok24, f"{w24}x{h24} mid={mid_rgb}")
        else:
            chk("ET4000AX VBE 112h 640x480x24bpp TrueColor pixel-exact scanout", False, "no ppm24 captured")

        all_ok = all(c[1] for c in checks)
        for name, ok, detail in checks:
            tag = "PASS" if ok else "FAIL"
            line = f"  [{tag}] {name} ({detail})"
            report_lines.append(line)
            print(line, flush=True)
        passed = sum(1 for c in checks if c[1])
        summary = f"ET4000AX PROBE SUMMARY: {passed}/{len(checks)} PASSED"
        report_lines.append(summary)
        print(f"\n{summary}\n", flush=True)
        return all_ok, report_lines
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    default_pack = "/Volumes/games/Z486" if Path("/Volumes/games/Z486/eXoWin3x_Top100.vhd").exists() else "/Volumes/_Roms/games/Z486"
    ap = argparse.ArgumentParser()
    ap.add_argument("--vhd", default=f"{default_pack}/eXoWin3x_Top100.vhd")
    ap.add_argument("--pack-dir", default=default_pack)
    args = ap.parse_args()
    ok1, _ = run_hw_probe(Path(args.vhd), Path(args.pack_dir))
    ok2, _ = run_et4000_probe(Path(args.vhd), Path(args.pack_dir))
    return 0 if (ok1 and ok2) else 1


if __name__ == "__main__":
    raise SystemExit(main())
