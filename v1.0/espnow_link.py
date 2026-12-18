# espnow_link.py -- ESP-NOW 双向通用框架。
#
# 发送：业务侧调用 send_json()，入队；tx_thread 独立线程出队并重试。
# 接收：on_recv 回调只做入队（轻上下文），rx_dispatch 线程取队列转事件。
# 载荷统一为 JSON bytes：{"t": "...", ...}，t 是消息类型。

import _thread
import time
import ujson
import espnow
from network import WLAN, STA_IF

import config as C

_esp       = None
_peer      = None
_tx_q      = []
_rx_q      = []
_tx_lock   = _thread.allocate_lock()
_rx_lock   = _thread.allocate_lock()
_peer_lock = _thread.allocate_lock()
_peers     = []
_poll_rx   = False   # True = 固件无 on_recv，改用 recv() 轮询线程
_stats     = {"tx_ok": 0, "tx_fail": 0, "rx": 0, "last_err": ""}


def _bcast_mac():
    return b"\xff\xff\xff\xff\xff\xff"


def init():
    """初始化 STA + ESP-NOW，注册收发。返回 True/False。"""
    global _esp, _peer, _poll_rx
    sta = WLAN(STA_IF)
    sta.active(True)
    # ESP-NOW 要求 WLAN 处于 STA 模式，不连 AP
    try:
        sta.disconnect()
    except Exception:
        pass
    _esp = espnow.ESPNow()
    _esp.active(True)

    _peer = C.ESPNOW_PEER_MAC if C.ESPNOW_PEER_MAC else _bcast_mac()
    try:
        _esp.add_peer(_peer)
    except Exception as exc:
        # 已存在 peer 时部分固件会抛错，忽略
        _stats["last_err"] = "add_peer: %s" % exc

    # 固件有 on_recv 就用回调；没有则用 recv() 轮询线程（本机固件属此类）
    if hasattr(_esp, "on_recv"):
        _esp.on_recv(_on_recv)
        _poll_rx = False
    else:
        _poll_rx = True
    add_peer(_peer)
    print("[now] ready, peer=%s, rx_mode=%s" %
          (_mac_str(_peer), "poll" if _poll_rx else "callback"))
    return True


def _mac_str(mac):
    try:
        return ":".join("%02x" % b for b in mac)
    except Exception:
        return str(mac)


def add_peer(mac):
    """运行期添加对端，重复添加不报错。"""
    with _peer_lock:
        if mac in _peers:
            return True
        try:
            _esp.add_peer(mac)
        except Exception:
            pass
        _peers.append(mac)
        return True


def _on_recv(mac, msg):
    """回调上下文：只入队，不做 JSON 解析等耗时动作。"""
    _stats["rx"] += 1
    with _rx_lock:
        if len(_rx_q) >= C.ESPNOW_RX_QUEUE_MAX:
            _rx_q.pop(0)          # 满则丢最旧，避免无界增长
        _rx_q.append((bytes(mac), bytes(msg)))


def send_json(obj, peer=None):
    """业务发送入口：序列化后入队，由 tx_thread 实际发出。"""
    try:
        payload = ujson.dumps(obj).encode()
    except Exception as exc:
        _stats["last_err"] = "dumps: %s" % exc
        return False
    with _tx_lock:
        if len(_tx_q) >= C.ESPNOW_TX_QUEUE_MAX:
            _tx_q.pop(0)
        _tx_q.append((peer, payload))
    return True


def send_now(obj, peer=None):
    """同步直发（小消息、非周期场景）。返回是否成功。"""
    if _esp is None:
        return False
    try:
        payload = ujson.dumps(obj).encode()
    except Exception:
        return False
    target = peer if peer else _peer
    for i in range(C.ESPNOW_RETRY + 1):
        try:
            _esp.send(target, payload)
            _stats["tx_ok"] += 1
            return True
        except Exception as exc:
            _stats["last_err"] = "send: %s" % exc
            time.sleep_ms(C.ESPNOW_RETRY_GAP_MS)
    _stats["tx_fail"] += 1
    return False


def rx_thread():
    """接收线程：固件无回调时，用 recv() 轮询并转交 _on_recv 入队。"""
    if not _poll_rx:
        return                      # 走回调，无需轮询线程
    print("[now] rx poll thread started")
    while True:
        try:
            result = _esp.recv(100)  # 超时 100ms，避免长期占 GIL
        except TypeError:
            try:
                result = _esp.recv()
            except Exception as exc:
                _stats["last_err"] = "recv: %s" % exc
                time.sleep_ms(100)
                continue
        except Exception as exc:
            _stats["last_err"] = "recv: %s" % exc
            time.sleep_ms(100)
            continue
        if result is None:
            continue
        try:
            mac, msg = result
        except (TypeError, ValueError):
            continue
        if mac is None or msg is None:
            continue
        _on_recv(mac, msg)


def recv_pending():
    """取一条待处理接收帧，无数据返回 None。"""
    with _rx_lock:
        if not _rx_q:
            return None
        return _rx_q.pop(0)


def stats():
    d = dict(_stats)
    d["tx_q"] = len(_tx_q)
    d["rx_q"] = len(_rx_q)
    return d


def tx_thread():
    """发送线程：消费 _tx_q。"""
    while True:
        item = None
        with _tx_lock:
            if _tx_q:
                item = _tx_q.pop(0)
        if item is None:
            time.sleep_ms(10)
            continue
        peer, payload = item
        target = peer if peer else _peer
        ok = False
        for i in range(C.ESPNOW_RETRY + 1):
            try:
                _esp.send(target, payload)
                ok = True
                break
            except Exception as exc:
                _stats["last_err"] = "send: %s" % exc
                time.sleep_ms(C.ESPNOW_RETRY_GAP_MS)
        if ok:
            _stats["tx_ok"] += 1
        else:
            _stats["tx_fail"] += 1
