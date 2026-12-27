"""端到端触摸注入测试（真机可用，需要 root 与 /dev/uinput）。

在 NAS 上造一个虚拟 MT-B 触摸设备并注入点击/滑动，通过 Web API 观察
实际显示的页面变化，用以验证「触摸 -> 解析 -> 换页 -> 重绘」整条链路。

    sudo PYTHONPATH=/opt/r1screen/vendor python3 tests/inject_touch_e2e.py
"""
import os, struct, time, json, fcntl, subprocess, urllib.request

UI_SET_EVBIT   = 0x40045564
UI_SET_KEYBIT  = 0x40045565
UI_SET_ABSBIT  = 0x40045567
UI_DEV_CREATE  = 0x5501
UI_DEV_DESTROY = 0x5502
EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
ABS_X, ABS_Y, ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID = 0, 1, 0x2f, 0x35, 0x36, 0x39
BTN_TOUCH = 0x14a
W, H = 376, 960

def page():
    with urllib.request.urlopen("http://127.0.0.1:8686/api/status", timeout=3) as r:
        return json.load(r)["page"]

fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
for ev in (EV_SYN, EV_KEY, EV_ABS):
    fcntl.ioctl(fd, UI_SET_EVBIT, ev)
fcntl.ioctl(fd, UI_SET_KEYBIT, BTN_TOUCH)
for a in (ABS_X, ABS_Y, ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID):
    fcntl.ioctl(fd, UI_SET_ABSBIT, a)

dev = struct.pack("80sHHHHi", b"R1-E2E-TS", 0x18, 0x0911, 0x5288, 1, 0)
absmax = [0]*(64*4)
def setabs(arr, code, mx):
    arr[code] = mx
setabs(absmax, ABS_X, W); setabs(absmax, ABS_Y, H)
setabs(absmax, ABS_MT_POSITION_X, W); setabs(absmax, ABS_MT_POSITION_Y, H)
setabs(absmax, ABS_MT_TRACKING_ID, 65535); setabs(absmax, ABS_MT_SLOT, 4)
dev += struct.pack("<64i", *absmax[0:64])   # absmax
dev += struct.pack("<64i", *([0]*64))       # absmin
dev += struct.pack("<64i", *([0]*64))       # absfuzz
dev += struct.pack("<64i", *([0]*64))       # absflat
os.write(fd, dev)
fcntl.ioctl(fd, UI_DEV_CREATE)
print("虚拟触摸设备已创建")

def emit(etype, code, value):
    os.write(fd, struct.pack("<qqHHi", 0, 0, etype, code, value))
def syn():
    emit(EV_SYN, 0, 0)
def down(x, y):
    emit(EV_ABS, ABS_MT_SLOT, 0); emit(EV_ABS, ABS_MT_TRACKING_ID, 42)
    emit(EV_ABS, ABS_MT_POSITION_X, x); emit(EV_ABS, ABS_MT_POSITION_Y, y)
    emit(EV_KEY, BTN_TOUCH, 1); syn()
def up():
    emit(EV_ABS, ABS_MT_TRACKING_ID, -1); emit(EV_KEY, BTN_TOUCH, 0); syn()

time.sleep(0.5)
subprocess.run(["systemctl", "restart", "r1screen"], check=False)
time.sleep(4)
print("重启后 page =", page())

def wait_change(before, timeout=1.5):
    t0 = time.time()
    while time.time() - t0 < timeout:
        p = page()
        if p != before:
            return p, (time.time() - t0)
        time.sleep(0.02)
    return page(), None

# 1) 点击右 2/3 -> 下一页
b = page(); down(300, 500); time.sleep(0.03); up()
p, dt = wait_change(b)
print("点击(300,500): %d -> %d  耗时=%s" % (b, p, ("%.0f ms" % (dt*1000)) if dt else "无响应"))

# 2) 左滑：从 x=320 划到 x=120
b = page(); down(320, 480)
for x in (300, 260, 220, 180, 120):
    emit(EV_ABS, ABS_MT_POSITION_X, x); emit(EV_ABS, ABS_MT_POSITION_Y, 482); syn(); time.sleep(0.02)
up()
p, dt = wait_change(b)
print("左滑: %d -> %d  耗时=%s" % (b, p, ("%.0f ms" % (dt*1000)) if dt else "无响应"))

# 3) 右滑：从 x=80 划到 x=300
b = page(); down(80, 700)
for x in (110, 160, 220, 260, 300):
    emit(EV_ABS, ABS_MT_POSITION_X, x); emit(EV_ABS, ABS_MT_POSITION_Y, 705); syn(); time.sleep(0.02)
up()
p, dt = wait_change(b)
print("右滑: %d -> %d  耗时=%s" % (b, p, ("%.0f ms" % (dt*1000)) if dt else "无响应"))

# 4) 点击左 1/3 -> 上一页
b = page(); down(40, 400); time.sleep(0.03); up()
p, dt = wait_change(b)
print("点击(40,400): %d -> %d  耗时=%s" % (b, p, ("%.0f ms" % (dt*1000)) if dt else "无响应"))

fcntl.ioctl(fd, UI_DEV_DESTROY)
os.close(fd)
print("虚拟触摸设备已销毁")

