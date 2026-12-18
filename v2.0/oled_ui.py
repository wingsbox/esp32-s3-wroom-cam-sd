# oled_ui.py -- SSD1306 状态屏：显示启动过程与运行日志。
#
# 128x64 / 8x8 字体：首行固定标题，下面 6 行滚动显示最近日志。
# 所有绘制都在锁内完成，避免多线程同时写 I2C。
# 【熔断】播放时多线程高频 hw.log 会触发 OLED I2C 刷新；一旦 I2C ETIMEDOUT，
# 连续失败后暂停刷新，避免持锁等待 I2C 超时拖死所有线程（含 REPL）。

import _thread
import time

import config as C

_disp = None
_lines = []
_lock = _thread.allocate_lock()
_MAX_LINES = 6
_TITLE = "CAM-SD BOOT"
_fail_count = 0          # 连续 I2C 失败次数
_MUTE_UNTIL = 0          # 熔断静默截止时间（ticks_ms）
_RETRY_MS = 10000        # 熔断后 10s 再试一次


def init(i2c, addr=None):
    """初始化屏幕。成功返回 True；失败只打串口日志，不影响启动。"""
    global _disp
    if i2c is None:
        return False
    if addr is None:
        addr = C.OLED_ADDR
    try:
        import ssd1306
        _disp = ssd1306.SSD1306_I2C(128, 64, i2c, addr)
        push("OLED ready @0x%02x" % addr)
        return True
    except Exception as exc:
        print("[oled] init failed: %s" % exc)
        _disp = None
        return False


def _ascii(s):
    return "".join(ch if ord(ch) < 128 else "?" for ch in s)


def _draw():
    """在 _lock 内调用。I2C 异常时计数熔断，避免反复超时拖死线程。"""
    global _fail_count, _MUTE_UNTIL, _disp
    if _disp is None:
        return
    now = time.ticks_ms()
    if _MUTE_UNTIL and time.ticks_diff(now, _MUTE_UNTIL) < 0:
        return                               # 熔断静默期，跳过 I2C
    try:
        _disp.fill(0)
        _disp.text(_TITLE, 0, 0)
        _disp.hline(0, 9, 128, 1)
        y = 12
        for line in _lines:
            _disp.text(_ascii(line)[:16], 0, y)
            y += 8
            if y > 56:
                break
        _disp.show()
        if _fail_count:                      # 成功一次，清零熔断
            _fail_count = 0
            _MUTE_UNTIL = 0
    except Exception as exc:
        _fail_count += 1
        if _fail_count >= 3:                 # 连续失败 -> 静默一段时间
            _MUTE_UNTIL = time.ticks_add(now, _RETRY_MS)
            print("[oled] i2c muted %dms after %d fails" % (_RETRY_MS, _fail_count))
        else:
            print("[oled] draw error: %s" % exc)


def push(msg):
    """追加一行日志并立即刷新屏幕（线程安全）。"""
    global _lines
    with _lock:
        _lines.append(str(msg))
        if len(_lines) > _MAX_LINES:
            _lines.pop(0)
        _draw()


def clear():
    global _lines
    with _lock:
        _lines = []
        _draw()


def banner(title):
    """显示一屏独立提示（清屏，只保留标题和一行内容）。"""
    with _lock:
        _disp.fill(0)
        _disp.text(_ascii(title)[:16], 0, 8)
        _disp.hline(0, 18, 128, 1)
        _disp.show()
