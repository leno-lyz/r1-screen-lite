"""TouchParser 单元测试：用合成 evdev 事件验证 tap / swipe 判定。

用法：python3 tests/test_touch.py    （无需真机，也无需 root）
"""
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "r1screen"))

import r1screen as R  # noqa: E402

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3


def ev(etype, code, value):
    return struct.pack("<qqHHi", 0, 0, etype, code, value)


def syn():
    return ev(EV_SYN, 0, 0)


def frame(slot, tracking, x, y):
    b = ev(EV_ABS, R.ABS_MT_SLOT, slot)
    b += ev(EV_ABS, R.ABS_MT_TRACKING_ID, tracking)
    if tracking >= 0:
        b += ev(EV_ABS, R.ABS_MT_POSITION_X, x)
        b += ev(EV_ABS, R.ABS_MT_POSITION_Y, y)
    return b + ev(EV_ABS, R.ABS_MT_SLOT, slot) + ev(EV_ABS, R.ABS_MT_SLOT, slot) + syn()


def move(x, y):
    return ev(EV_ABS, R.ABS_MT_POSITION_X, x) + ev(EV_ABS, R.ABS_MT_POSITION_Y, y) + syn()


def tap(x, y):
    p = R.TouchParser()
    return p.feed(frame(0, 11, x, y) + frame(0, -1, 0, 0))


def swipe(x0, y0, x1, y1):
    p = R.TouchParser()
    data = frame(0, 11, x0, y0)
    steps = 4
    for i in range(1, steps + 1):
        data += move(int(x0 + (x1 - x0) * i / steps), int(y0 + (y1 - y0) * i / steps))
    data += frame(0, -1, 0, 0)
    return p.feed(data)


def main():
    ok = True

    def check(name, got, want):
        nonlocal ok
        good = got == want
        ok = ok and good
        print("%-28s %s  got=%s" % (name, "PASS" if good else "FAIL", got))

    check("点击屏幕中部", tap(188, 480), [("tap", 188, 480)])
    check("点击左侧", tap(40, 300), [("tap", 40, 300)])
    check("左滑 300→180", swipe(300, 400, 180, 410), [("swipe", "left", -120, 10)])
    check("右滑 80→210", swipe(80, 500, 210, 505), [("swipe", "right", 130, 5)])
    check("上滑（竖直）", swipe(180, 700, 185, 500), [("swipe", "up", 5, -200)])
    check("轻微抖动仍算点击", swipe(200, 480, 206, 483), [("tap", 206, 483)])

    # 双指：两个 slot 各自抬起，互不干扰
    p = R.TouchParser()
    both = frame(0, 21, 100, 200) + frame(1, 22, 300, 600)
    both += frame(0, -1, 0, 0) + frame(1, -1, 0, 0)
    check("双指两指抬起", p.feed(both), [("tap", 100, 200), ("tap", 300, 600)])

    print("\n%s" % ("全部通过" if ok else "存在失败用例"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
