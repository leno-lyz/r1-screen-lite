#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
r1hw —— R1 Screen Lite 的特权硬件小助手（root 专用，最小权限）
=================================================================
职责只有两件事：把一帧像素写进 /dev/fb0，以及改背光亮度。
它不联网、不解析配置、不渲染、不监听 TCP，只在本机 Unix socket 上接收
固定格式的指令，因此即使被本地普通进程骚扰也无法执行任意操作。

指令（纯文本头 + 可选二进制体）：
    F <bytes>\\n<bytes 字节的 BGRX 整帧>      写一帧
    B <percent>\\n                            设置背光百分比（0 = 熄屏）
    Q\\n                                      退出

socket 文件权限 0660，属主 root、属组由 --group 指定（通常是应用的包用户组），
只有该组的进程（即应用本体）能连进来。

用法（仅由 cmd/main 以 root 启动）：
    python3 r1hw.py --socket /var/apps/<app>/var/run/hw.sock --group r1screen
"""

import argparse
import grp
import os
import socket
import struct
import sys
import time

FB_DEV = "/dev/fb0"
BACKLIGHT_DIR = "/sys/class/backlight"
BLANK_DEV = "/sys/class/graphics/fb0/blank"
MAX_FRAME = 4096 * 4096 * 4          # 上限保护，防止异常长度导致大量写入


def read_int(path, default=0):
    try:
        with open(path, "r") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return default


def write_int(path, value):
    try:
        with open(path, "w") as f:
            f.write(str(int(value)))
        return True
    except OSError:
        return False


def log(msg):
    sys.stdout.write("[hw] %s\n" % msg)
    sys.stdout.flush()


class Hardware(object):
    def __init__(self):
        self.fd = None
        self.frame_len = 0
        self.bl_path = None
        self.bl_max = 96000

    def open(self):
        if not os.path.exists(FB_DEV):
            log("警告：%s 不存在，硬件通道空转" % FB_DEV)
            return False
        base = "/sys/class/graphics/" + os.path.basename(FB_DEV)
        stride = read_int(base + "/stride", 0) or 1536
        height = read_int(base + "/virtual_size", 0)
        if not height:
            height = 960
        self.frame_len = stride * height
        try:
            self.fd = os.open(FB_DEV, os.O_RDWR)
        except OSError as exc:
            log("打开 %s 失败：%s" % (FB_DEV, exc))
            return False
        write_int("/sys/class/graphics/fbcon/cursor_blink", 0)
        if os.path.isdir(BACKLIGHT_DIR):
            for name in sorted(os.listdir(BACKLIGHT_DIR)):
                p = os.path.join(BACKLIGHT_DIR, name, "brightness")
                if os.path.exists(p):
                    self.bl_path = p
                    mx = read_int(os.path.dirname(p) + "/max_brightness", 0)
                    if mx > 0:
                        self.bl_max = mx
                    break
        log("帧缓冲 %s 就绪：每帧 %d 字节；背光 %s (max=%d)"
            % (FB_DEV, self.frame_len, self.bl_path or "未找到", self.bl_max))
        return True

    def show(self, payload):
        if self.fd is None:
            return False
        if len(payload) != self.frame_len:
            log("丢弃异常帧：收到 %d 字节，应为 %d 字节" % (len(payload), self.frame_len))
            return False
        try:
            os.pwrite(self.fd, payload, 0)
            return True
        except OSError as exc:
            log("写帧缓冲失败：%s" % exc)
            return False

    def bright(self, percent):
        percent = max(0, min(100, int(percent)))
        if not self.bl_path:
            return False
        value = int(round(self.bl_max * percent / 100.0))
        if value <= 0:
            write_int(BLANK_DEV, 1)
            return write_int(self.bl_path, 0)
        if os.path.exists(BLANK_DEV):
            write_int(BLANK_DEV, 0)
        return write_int(self.bl_path, value)


def handle(conn, hw):
    """一次连接内循环处理指令；断线即结束，助手继续等待下一次连接。"""
    conn.settimeout(60)
    f = conn.makefile("rb")
    try:
        while True:
            line = f.readline()
            if not line:
                return
            cmd = line.strip().decode("utf-8", "replace")
            if not cmd:
                continue
            kind = cmd[0].upper()
            if kind == "F":
                try:
                    want = int(cmd[1:].strip())
                except ValueError:
                    return
                if want <= 0 or want > MAX_FRAME:
                    return
                frame = f.read(want)
                if len(frame) != want:
                    return
                hw.show(frame)
            elif kind == "B":
                try:
                    hw.bright(int(cmd[1:].strip()))
                except ValueError:
                    pass
            elif kind == "Q":
                return
            else:
                return
    except (OSError, socket.timeout):
        pass
    finally:
        try:
            f.close()
        except OSError:
            pass


def serve(sock_path, group):
    hw = Hardware()
    hw.open()
    try:
        if os.path.exists(sock_path):
            os.unlink(sock_path)
    except OSError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    gid = None
    try:
        gid = int(group)  # --group 也可以直接给数字 gid
    except (TypeError, ValueError):
        try:
            gid = grp.getgrnam(group).gr_gid
        except (KeyError, OSError):
            gid = None
    try:
        if gid is not None:
            os.chown(sock_path, 0, gid)
    except OSError:
        pass
    os.chmod(sock_path, 0o660)
    srv.listen(4)
    log("监听 %s（权限 0660，属组 %s）" % (sock_path, group or "未指定"))

    while True:
        try:
            conn, _ = srv.accept()
        except OSError:
            break
        try:
            handle(conn, hw)
        finally:
            try:
                conn.close()
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser(description="R1 Screen Lite 特权硬件助手")
    ap.add_argument("--socket", required=True, help="Unix socket 路径")
    ap.add_argument("--group", default="", help="允许连接的属组（应用包用户组）")
    args = ap.parse_args()
    d = os.path.dirname(args.socket)
    if d:
        os.makedirs(d, exist_ok=True)
    try:
        serve(args.socket, args.group)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            os.unlink(args.socket)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
