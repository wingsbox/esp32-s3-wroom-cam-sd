# wifi_link.py -- WiFi STA 连接管理。
#
# 凭据取自 config.py（改那里即可换网络）。连接结果经 hw.log 上屏。
# ESP-NOW 与 WiFi 共用 STA 接口，两者可同时 active；注意信道需一致。

import network
import time

import config as C
import hw

_sta = None
_ip = ""


def _sta_if():
    """跨 MicroPython 版本返回 STA 接口。"""
    global _sta
    if _sta is None:
        constant = getattr(network, "STA_IF", None)
        if constant is None:
            constant = network.WLAN.IF_STA
        _sta = network.WLAN(constant)
    return _sta


def connect(timeout_ms=None):
    """连接配置的 WiFi，返回是否成功。同步阻塞，最长 timeout_ms。"""
    global _ip
    if not C.WIFI_ENABLED or not C.WIFI_SSID:
        hw.log("WiFi disabled by config")
        return False
    sta = _sta_if()
    sta.active(True)
    if sta.isconnected():
        _ip = sta.ifconfig()[0]
        hw.log("WiFi already connected: %s" % _ip)
        return True
    timeout = timeout_ms if timeout_ms is not None else C.WIFI_TIMEOUT_MS
    # 先断开并等状态机稳定，否则连续重连会报 Wifi Internal State Error
    try:
        sta.disconnect()
    except Exception:
        pass
    time.sleep_ms(150)
    hw.log("WiFi connecting %s..." % C.WIFI_SSID)
    try:
        sta.connect(C.WIFI_SSID, C.WIFI_PASSWORD)
    except Exception as exc:
        hw.log("WiFi connect error: %s" % exc)
        return False
    start = time.ticks_ms()
    while not sta.isconnected():
        if time.ticks_diff(time.ticks_ms(), start) >= timeout:
            hw.log("WiFi timeout %dms" % timeout)
            return False
        time.sleep_ms(100)
    _ip = sta.ifconfig()[0]
    hw.log("WiFi connected: %s" % _ip)
    return True


def status():
    sta = _sta_if()
    return {"connected": bool(sta.isconnected()), "ip": _ip}
