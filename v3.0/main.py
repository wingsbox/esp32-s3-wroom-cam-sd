# main.py -- 上电入口（ESP32-S3-WROOM-CAM-SD）。
#
# MicroPython 启动顺序：boot.py -> main.py。
# 架构：_thread 原生线程，模块间通过有界队列通信。
#   线程1 button   : GPIO0 按键（短按/长按）
#   线程2 now_tx   : ESP-NOW 发送队列
#   线程3 now_poll : ESP-NOW 收包（无 on_recv 的固件走 recv 轮询）
#   线程4 now_rx   : ESP-NOW 接收分发（队列 -> 事件 -> 命令）
#   线程5 mic      : I2S0 麦克风采集
#   线程6 amp      : I2S1 功放播放（默认回环，录音/回放时让出）
#   线程7 cam      : 摄像头抓拍存 SD
#   线程8 rec      : GPIO0 录音 WAV 到 /sd/REC + 松手回放
#   线程9 mfetch   : HTTP 拉流 -> PCM 队列（只管 socket 读，吸收网络抖动）
#   线程10 music   : PCM 队列 -> I2S1 播放 wav-server /audio.pcm（48k/双声道）
#   主线程         : 事件分发 + 心跳 + 喂狗
#
# 接线（照着接即可）：
#   麦克风 SCK->14  WS->21  SD->1        (I2S0)
#   功放   BCLK->47 LRCLK->41 DIN->2      (I2S1)
#   I2C    SCL->3   SDA->42
#   SD     CMD->38  CLK->39  DATA->40
#   摄像头 XCLK->15 PCLK->13 VSYNC->6 HREF->7 SIOD->4 SIOC->5
#          D0->11 D1->9 D2->8 D3->10 D4->12 D5->18 D6->17 D7->16
#   按键   GPIO0 -> GND（低有效，上电勿按住）
#   电源   模块 VCC->5V  GND->GND  喇叭->右侧白色端子
#   禁用   19,20,22-48 中除上述外的所有脚（详见 config.py）
#
# 新增：OLED(0x3c) 实时显示启动过程；STA 连接 WiFi；
#       GPIO0 按一次录音、再按一次停止并回放；摄像头由 ESP-NOW "snap" 触发；
#       HTTP 流式音乐 /audio.pcm（48k/双声道）；统一软件音量（音乐/回放/回环）。
# ESP-NOW 命令：snap / ping / status / music{a:play|stop|next|prev} / vol{v:0-100 或 step:±n}
# 修订：2026-12-18

import _thread
import gc
import machine
import time
import ujson

import audio
import button
import camera_sd
import config as C
import espnow_link
import hw
import music
import q
import recorder
import volume
import wifi_link

_evt = q.Queue(C.EVENT_QUEUE_MAX)


def _safe(name, fn, args=()):
    """线程外壳：异常不杀死线程，记录后重试；函数正常返回则线程结束。"""
    def _run():
        while True:
            try:
                fn(*args)
                hw.log("thread %s exited" % name)
                return
            except Exception as exc:
                hw.log("thread %s error: %s" % (name, exc))
                time.sleep_ms(1000)
    _thread_start(name, _run)


def _thread_start(name, fn):
    _thread.start_new_thread(fn, ())
    hw.log("thread %s started" % name)


def _now_dispatch():
    """ESP-NOW 接收线程：解析 JSON，转事件，处理远程命令。"""
    while True:
        item = espnow_link.recv_pending()
        if item is None:
            time.sleep_ms(10)
            continue
        mac, msg = item
        try:
            obj = ujson.loads(msg.decode())
            if not isinstance(obj, dict):
                raise ValueError("not a dict")
        except Exception:
            obj = {"t": "raw", "raw": str(msg[:32])}
        _evt.put({"t": C.EV_NOW_RECV, "mac": espnow_link._mac_str(mac), "data": obj})

        t = obj.get("t")
        if t == "snap":
            camera_sd.request_snap()
        elif t == "ping":
            espnow_link.send_json({"t": "pong"})
        elif t == "status":
            espnow_link.send_json({"t": "status", "now": espnow_link.stats(),
                                   "audio": audio.stats(), "wifi": wifi_link.status(),
                                   "music": music.status(), "vol": volume.get(),
                                   "hw": hw.get_logs()[-5:]})
        elif t == "music":                 # ESP-NOW 远程控制音乐
            action = obj.get("a", "play")
            if action == "play":
                music.request_play()
            elif action == "stop":
                music.request_stop()
            elif action == "next":
                music.request_next()
            elif action == "prev":
                music.request_prev()
            hw.log("now music cmd: %s" % action)
        elif t == "vol":                   # ESP-NOW 音量控制：v=绝对值 / step=相对 / 无参=查询
            if "v" in obj:
                v = volume.set(obj["v"])
            elif "step" in obj:
                v = volume.step(obj["step"])
            else:
                v = volume.get()
            espnow_link.send_json({"t": "vol", "v": v})


def _handle(evt):
    """主线程事件分发。"""
    t = evt.get("t")
    if t == C.EV_CAM_DONE:
        espnow_link.send_json({"t": "snap.done", "path": evt.get("path")})
    elif t == C.EV_NOW_RECV:
        hw.log("now recv from %s: %s" % (evt.get("mac"), evt.get("data")))


def main():
    hw.init_all()
    volume.set(C.VOLUME_DEFAULT)   # 上电初始化统一音量（建查表）
    espnow_link.init()
    wifi_link.connect()

    _safe("btn", button.button_thread, (_evt,))
    _safe("now_tx", espnow_link.tx_thread)
    _safe("now_poll", espnow_link.rx_thread)
    _safe("now_rx", _now_dispatch)
    _safe("mic", audio.mic_thread)
    _safe("amp", audio.amp_thread)
    _safe("cam", camera_sd.snap_thread, (_evt,))
    _safe("rec", recorder.rec_thread)
    _safe("mfetch", music._fetch_thread)
    _safe("music", music.music_thread)

    if C.MUSIC_AUTOPLAY and wifi_link.status()["connected"]:
        music.request_play()

    wdt = None
    if C.WDT_ENABLE:
        try:
            wdt = machine.WDT(timeout=C.WDT_TIMEOUT_MS)
            hw.log("WDT enabled: %dms" % C.WDT_TIMEOUT_MS)
        except Exception as exc:
            hw.log("WDT init failed: %s" % exc)

    hw.log("system up: 9 threads + main")
    espnow_link.send_json({"t": "boot", "v": "1.0"})

    last_hb = 0
    while True:
        evt = _evt.get()
        if evt:
            try:
                _handle(evt)
            except Exception as exc:
                hw.log("event error: %s" % exc)

        now = time.ticks_ms()
        if time.ticks_diff(now, last_hb) >= C.HEARTBEAT_MS:
            last_hb = now
            gc.collect()
            hw.log("HB heap=%d now=%s audio=%s" %
                   (gc.mem_free(), espnow_link.stats(), audio.stats()))
        if wdt:
            wdt.feed()
        time.sleep_ms(10)


if __name__ == "__main__":
    main()
