# button.py -- GPIO0 按键线程（切换式）。
#
# 第 1 次按下 -> 开始录音（建 /sd/rec 目录，写 WAV）
# 第 2 次按下 -> 停止录音并自动回放最后一次录音
# 松开不触发动作。低有效（内部上拉）。
# 互斥：音乐播放中按键不触发录音（播放时不录音）。
# 注意：GPIO0 是 strapping 脚，上电瞬间请勿按住。

import time

import audio
import hw
import recorder
import config as C


def button_thread(evt_q=None):
    btn = hw.BUTTON
    if btn is None:
        hw.log("button thread: no pin, exit")
        return

    last = btn.value()          # 1=松开, 0=按下
    hw.log("button thread started (press=REC, press again=STOP)")

    while True:
        v = btn.value()
        if v != last:
            time.sleep_ms(C.BTN_DEBOUNCE_MS)   # 消抖期间释放 GIL
            v = btn.value()
            if v == last:
                continue
            if v == 0:                          # 只在「按下沿」翻转录音状态
                if audio.get_mode() == "music":
                    hw.log("BTN press ignored: music playing")   # 播放时不录音
                else:
                    hw.log("BTN press -> toggle REC")
                    recorder.request_toggle()
            # 松开不动作
            last = v
        time.sleep_ms(5)
