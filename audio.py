# audio.py -- I2S0 麦克风采集线程 + I2S1 功放播放线程。
#
# 两线程通过有界块缓冲解耦，默认做「麦克风 -> 功放」回环，用于验证音频链路。
# 外部可调用 play(data) 注入 PCM 覆盖回环内容（如 ESP-NOW 收到的音频）。
# 回环在高增益下可能啸叫，调试时先调低功放音量。

import _thread
import time
import hw
import config as C
import volume

_buf = []                 # [bytes]，每项一个 AUDIO_CHUNK
_lock = _thread.allocate_lock()
_stats = {"rx": 0, "tx": 0, "rx_drop": 0, "tx_err": 0}

# idle=回环 / record=录音占用 I2S0 / playback=回放占用 I2S1
_mode = "idle"


def set_mode(mode):
    global _mode
    _mode = mode


def get_mode():
    return _mode


def _push(data):
    with _lock:
        if len(_buf) >= C.AUDIO_MAX_CHUNKS:
            _buf.pop(0)
            _stats["rx_drop"] += 1
        _buf.append(data)


def _pop():
    with _lock:
        if _buf:
            return _buf.pop(0)
    return None


def play(data):
    """外部注入音频数据（bytes）到播放队列。"""
    if data:
        _push(bytes(data))


def stats():
    with _lock:
        depth = len(_buf)
    d = dict(_stats)
    d["buf"] = depth
    return d


def mic_thread():
    """I2S0 RX：连续采集，写块缓冲。"""
    if not hw.MIC_READY:
        hw.log("mic thread: I2S0 not ready, exit")
        return
    buf = bytearray(C.AUDIO_CHUNK)
    hw.log("mic thread started")
    while True:
        if _mode != "idle":
            time.sleep_ms(20)        # 录音中：让出 I2S0
            continue
        try:
            n = hw.MIC.readinto(buf)
            if n and n > 0:
                _push(bytes(buf[:n]))
                _stats["rx"] += 1
            else:
                time.sleep_ms(1)
        except Exception as exc:
            _stats["tx_err"] += 1  # 复用错误计数，避免新键
            hw.log("mic read error: %s" % exc)
            time.sleep_ms(50)


def amp_thread():
    """I2S1 TX：取块缓冲播放，无数据时阻塞等待。"""
    if not hw.AMP_READY:
        hw.log("amp thread: I2S1 not ready, exit")
        return
    silence = bytes(C.AUDIO_CHUNK)
    hw.log("amp thread started")
    while True:
        if _mode != "idle":
            time.sleep_ms(20)        # 回放中：让出 I2S1
            continue
        data = _pop()
        if data is None:
            time.sleep_ms(5)
            continue
        # 不足一帧补静音，避免 I2S.write 长度报错
        if len(data) < C.AUDIO_CHUNK:
            data = data + silence[:C.AUDIO_CHUNK - len(data)]
        try:
            hw.AMP.write(volume.apply(data))
            _stats["tx"] += 1
        except Exception as exc:
            _stats["tx_err"] += 1
            hw.log("amp write error: %s" % exc)
            time.sleep_ms(20)
