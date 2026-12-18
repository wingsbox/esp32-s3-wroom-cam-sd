# music.py -- 从 wav-server 流式拉 48kHz/双声道/16bit 裸 PCM，用 I2S1 直放。
#
# 服务：http://192.168.31.77:8123
#   GET /audio.pcm          取当前索引那首（48k/2ch/16bit 裸 PCM，无 WAV 头）
#   GET /control?cmd=next   推进索引（播完一首后调用，形成轮播）
#   （原有 /audio.opus 蓝牙链路与 /audio.wav 12k 链路不受影响）
#
# 【抗断续架构 v2】socket 读取与 I2S 写入解耦成两个线程 + 有界队列：
#   _fetch_thread : 只管 socket 读，按块塞进 _pcm_q（深度 12 块 ≈ 1.2 秒）
#   music_thread  : 只管从 _pcm_q 取块写 I2S，绝不碰 socket
# 实测：I2S.write 会被 DMA 节流到实时速度；socket 读 57.6KB 耗时 135~400ms
# 抖动很大。旧版"读一批写一批"串行时在 read 抖动期 DMA 播空 -> 高音断续。
# 队列作为抖动缓冲，写线程永远有数据可写，杜绝 underrun。
#
# 互斥（用户要求：播放时不录音，录音时不播放）：
#   - 播放中 mode="music"，mic/amp 回环线程让出，GPIO0 按键被忽略（不触发录音）
#   - 录音/回放 mode="record"/"playback" 时，写线程暂停写 I2S、读线程暂停拉流
#   - 录音/回放结束 mode 回 "idle" 后，若 _want 仍为真则自动恢复播放

import time
import usocket

import audio
import config as C
import hw
import q
import volume

_want       = False     # 用户是否希望播放
_skip       = None      # "next" / "prev" 切歌请求
_playing    = False
_track      = ""
_session    = 0         # 会话代次：stop/切歌时 +1，读线程据此丢弃旧流
_failed     = False     # 读线程拉流失败标志
_push_count = 0         # 诊断：累计入队块数
_rx_seq     = 0         # UDP：期望的下一个包序号
_transport  = "?"       # 诊断：当前传输后端
UDP_QMAX    = getattr(C, "UDP_JITTER_Q", 14)  # UDP 抖动缓冲深度（包数）

# μ-law 解码表：256 个 u8 -> i16，惰性构建（G.711 μ-law 标准公式）。
# 只在 /audio.ulaw 链路用到；表常量避免逐包重复算。
_ULAW_TAB = None
_CODEC = getattr(C, "MUSIC_CODEC", "pcm")  # "pcm"=裸16bit / "ulaw"=G.711 μ-law 8bit

def _ulaw_table():
    global _ULAW_TAB
    if _ULAW_TAB is None:
        t = [0] * 256
        for i in range(256):
            u = (~i) & 0xFF
            v = ((u & 0x0F) << 3) + 132
            v = v << ((u & 0x70) >> 4)
            t[i] = (132 - v) if (u & 0x80) else (v - 132)
        _ULAW_TAB = t
    return _ULAW_TAB

def _ulaw_decode(data):
    """4800B μ-law -> 9600B 16bit PCM。预分配 bytearray 按下标写，O(n)。"""
    tab = _ulaw_table()
    out = bytearray(len(data) * 2)
    j = 0
    for b in data:
        v = tab[b]
        out[j] = v & 0xFF
        out[j + 1] = (v >> 8) & 0xFF
        j += 2
    return out

# PCM 块队列：生产者=读线程，消费者=播放线程
# q.Queue 满时丢弃最旧——但对音频我们宁可阻塞读线程，故自己实现带计数的缓冲。
_q = []
_q_lock = None          # 在 _ensure_lock() 中初始化（线程模块加载顺序）
_QLEN = C.MUSIC_Q_CHUNKS if hasattr(C, "MUSIC_Q_CHUNKS") else 12


def _ensure_lock():
    global _q_lock
    if _q_lock is None:
        import _thread
        _q_lock = _thread.allocate_lock()
    return _q_lock


def _q_push(data):
    """生产者入队；满则丢弃最旧块（音频实时性优先，绝不阻塞读线程）。

    关键：旧版满时自旋等待，读线程占着 socket 不读 -> 服务端 TCP 发送窗口
    填满 -> 连接 FIN 卡死 -> 读线程 recv 永久阻塞 -> 无声。改为丢最旧块，
    读线程永远积极读 socket，服务端不会阻塞，根治卡死。"""
    global _push_count
    lk = _ensure_lock()
    with lk:
        if len(_q) >= _QLEN:
            _q.pop(0)                 # 丢最旧，腾出一格
        _q.append(data)
        _push_count += 1
        return True


def _q_pop():
    lk = _ensure_lock()
    with lk:
        if _q:
            return _q.pop(0)
    return None


def _q_clear():
    lk = _ensure_lock()
    with lk:
        _q.clear()


def _q_len():
    lk = _ensure_lock()
    with lk:
        return len(_q)


def request_play():
    global _want
    _want = True
    hw.log("MUSIC request play")


def request_stop():
    global _want, _playing, _track, _session
    _want = False
    _session += 1                    # 作废当前读线程的会话
    if audio.get_mode() == "music":
        audio.set_mode("idle")
    _playing = False
    _track = ""
    _q_clear()
    hw.log("MUSIC request stop")


def request_next():
    global _skip
    _skip = "next"


def request_prev():
    global _skip
    _skip = "prev"


def status():
    return {"want": _want, "playing": _playing, "track": _track,
            "mode": audio.get_mode(), "q": _q_len()}


# ---------- 轻量 HTTP 客户端（usocket，避免依赖 urequests） ----------

def _connect():
    addr = usocket.getaddrinfo(C.MUSIC_HOST, C.MUSIC_PORT)[0][4]
    s = usocket.socket()
    s.settimeout(C.MUSIC_SOCK_TO)
    s.connect(addr)
    return s


def _read_exact(s, n):
    """读满 n 字节；带总时长上限，防止半开连接上 recv 永久卡死。

    超时返回已读到的部分（可能为 b''）；调用方据此 break 并重连。"""
    out = bytearray()
    t0 = time.ticks_ms()
    limit = C.MUSIC_READ_LIMIT_MS if hasattr(C, "MUSIC_READ_LIMIT_MS") else 4000
    while len(out) < n:
        if time.ticks_diff(time.ticks_ms(), t0) > limit:
            break                        # 读超时：返回部分数据，让上层重连
        try:
            c = s.recv(min(n - len(out), 16384))
        except Exception:
            break
        if not c:
            break
        out += c
    return bytes(out)


def _request(path):
    """发一条 GET，返回 (socket, headers_dict)。body 未读，由调用方继续读。"""
    s = _connect()
    req = ("GET %s HTTP/1.0\r\nHost: %s:%d\r\nConnection: close\r\n\r\n"
           % (path, C.MUSIC_HOST, C.MUSIC_PORT))
    s.sendall(req.encode())
    headers = {}
    line = bytearray()
    while True:
        c = s.recv(1)
        if not c:
            break
        line += c
        if len(line) >= 2 and line[-2:] == b"\r\n":
            text = line[:-2].decode("latin-1")
            line = bytearray()
            if not text:
                break                       # 空行 = 头结束
            if ":" in text:
                k, v = text.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            continue
        if len(line) > 512:                  # 防跑飞
            break
    return s, headers


def _control(cmd):
    """调用 /control?cmd=...，读空响应后关闭。"""
    try:
        s, _hdr = _request("/control?cmd=" + cmd)
        try:
            while s.recv(256):
                pass
        finally:
            s.close()
        return True
    except Exception as exc:
        hw.log("MUSIC control %s failed: %s" % (cmd, exc))
        return False


def _decode_track(raw):
    """服务端用 utf8->latin1 传 X-Track，这里还原。"""
    if not raw:
        return ""
    try:
        return raw.encode("latin-1").decode("utf-8")
    except Exception:
        return raw


# ---------- 读线程：socket -> 队列 ----------

def _fetch_thread():
    """拉流线程入口：按 config.MUSIC_TRANSPORT 分发到 TCP 或 UDP 后端。"""
    global _transport
    _transport = getattr(C, "MUSIC_TRANSPORT", "tcp")
    hw.log("fetch thread started (transport=%s)" % _transport)
    if _transport == "udp":
        _udp_fetch_loop()
    else:
        _tcp_fetch_loop()


def _tcp_fetch_loop():
    """原 HTTP/TCP 拉流后端（保留作回退）。"""
    global _track, _failed, _session, _skip
    while True:
        if not _want:
            time.sleep_ms(100)
            continue
        if audio.get_mode() not in ("idle", "music"):
            time.sleep_ms(50)               # 录音/回放中，暂停拉流
            continue
        # 处理切歌：先推进服务端索引，再作废当前会话重新拉
        if _skip:
            cmd = _skip
            _skip = None
            _session += 1
            _q_clear()
            _control(cmd)
            continue

        sess = _session
        s = None
        _failed = False
        try:
            path = C.MUSIC_PATH + "?vol=%d" % volume.get()
            s, hdr = _request(path)
            status_code = hdr.get("", "")
            if status_code and "200" not in status_code:
                hw.log("MUSIC http status: %s" % status_code)
                time.sleep_ms(1000)
                continue
            name = _decode_track(hdr.get("x-track"))
            if sess == _session:
                _track = name
            try:
                remain = int(hdr.get("content-length", "0"))
            except ValueError:
                remain = 0
            hw.log("MUSIC fetch: %s (%d Hz / %dch, %d bytes)" %
                   (name, C.MUSIC_SR, C.MUSIC_CH, remain))

            chunk = C.MUSIC_CHUNK
            # 一次读 BATCH 块再切分入队：摊薄 recv/锁/超时判断开销。
            # 回到双声道验证过的 batch=4（19200*4=76800B @192KB/s=400ms，在 4s 超时内）。
            batch = chunk * 4
            while remain > 0:
                if sess != _session or not _want:
                    break
                if audio.get_mode() not in ("idle", "music"):
                    break
                want_n = min(batch, remain)
                if want_n & 1:
                    want_n -= 1
                buf = _read_exact(s, want_n)
                if not buf:
                    break
                remain -= len(buf)
                # 按 chunk 切分入队；尾部不足一帧补静音
                off = 0
                blen = len(buf)
                while off < blen:
                    piece = buf[off:off + chunk]
                    if len(piece) < chunk:
                        piece = piece + bytes(chunk - len(piece))
                    _q_push(piece)
                    off += chunk
            # 播完（或中止）后推进索引形成轮播；仅在会话仍有效且自然播完时
            if remain <= 0 and sess == _session and _want:
                _control("next")
        except Exception as exc:
            _failed = True
            hw.log("MUSIC fetch error: %s" % exc)
            time.sleep_ms(1000)
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass


def _udp_q_push(data):
    """UDP 专用入队：队列满时短暂等待而非丢最旧块（丢最旧会丢掉正确音频，
    UDP 丢包已在 seq 层补静音，队列这里只做抖动缓冲，绝不能再主动丢数据）。"""
    lk = _ensure_lock()
    while True:
        with lk:
            if len(_q) < UDP_QMAX:
                _q.append(data)
                return
        time.sleep_ms(2)


def _udp_fetch_loop():
    """UDP 拉流后端：注册 -> 收包 -> 按 seq 补丢包静音 -> 入队。

    UDP 无 TCP 重传停顿，彻底消除卡顿。偶发丢包只损失单个 100ms 块的时间轴，
    用静音补齐，听感上远好于几百 ms 的停顿。切歌/停止通过 _session 代次作废
    旧会话，重建 socket 重新注册，服务端从当前曲目开头重推。
    """
    global _track, _failed, _session, _skip, _rx_seq
    import struct
    payload = getattr(C, "UDP_PAYLOAD", 19200)
    hdr = getattr(C, "UDP_HDR", 4)
    sock_to = getattr(C, "UDP_SOCK_TO", 5)
    max_gap = getattr(C, "UDP_MAX_GAP", 6)
    reg_port = getattr(C, "UDP_REG_PORT", 8126)
    s = None
    while True:
        if not _want:
            time.sleep_ms(100)
            continue
        if audio.get_mode() not in ("idle", "music"):
            time.sleep_ms(50)               # 录音/回放中暂停拉流
            continue
        if _skip:
            cmd = _skip
            _skip = None
            _session += 1
            _q_clear()
            _control(cmd)                   # 推进服务端索引
            if s is not None:
                try: s.close()
                except Exception: pass
                s = None
            continue

        sess = _session
        _failed = False
        try:
            if s is None:
                s = usocket.socket(usocket.AF_INET, usocket.SOCK_DGRAM)
                s.settimeout(sock_to)
                reg = b"REG:%d" % volume.get()
                s.sendto(reg, (C.MUSIC_HOST, reg_port))
                _rx_seq = 0
                _q_clear()
                hw.log("UDP REG sent to %s:%d (vol=%d)" % (C.MUSIC_HOST, reg_port, volume.get()))

            # 收一个 UDP 包（序号头 + payload，多收一点防 trailer）
            pkt = s.recv(payload + hdr + 64)
            if len(pkt) < hdr:
                continue
            seq = struct.unpack(">I", pkt[:4])[0]
            body = pkt[hdr:]

            # 元数据包：曲目名。每首开头服务端发一次，seq 随之从 0 重启。
            if seq == 0xFFFFFFFF:
                if sess == _session:
                    _track = body.decode("utf-8", "replace")
                    _rx_seq = 0              # 新曲目 seq 从 0 开始，重置期望值
                    _q_clear()               # 清掉上一首残留音频
                    hw.log("UDP track: %s" % _track)
                continue

            # 会话作废（切歌/停止）：丢弃旧包，强制重建连接
            if sess != _session or not _want:
                try: s.close()
                except Exception: pass
                s = None
                continue

            # 序号处理：乱序/重包(seq < 期望)直接丢；跳号(seq > 期望)补静音。
            # 关键：丢包处必须按缺口补静音块，否则后续真实音频在时间轴上前移，
            # 听起来就是"打打响"的音频碎片。补静音虽有瞬间小停顿，但保持连续。
            if seq < _rx_seq:
                continue
            if seq > _rx_seq:
                gap = seq - _rx_seq
                fill = gap if gap <= max_gap else max_gap
                silence = bytes(payload)
                for _ in range(fill):
                    _udp_q_push(silence)
            _rx_seq = seq + 1
            _udp_q_push(body[:payload])
        except Exception as exc:
            _failed = True
            hw.log("UDP fetch error: %s" % exc)
            time.sleep_ms(600)
            if s is not None:
                try: s.close()
                except Exception: pass
                s = None


# ---------- 播放线程：队列 -> I2S ----------

def music_thread():
    """只从队列取块写 I2S，绝不碰 socket。队列空=真 underrun，记一次日志。"""
    global _playing
    hw.log("music thread started (host=%s, q=%d)" % (C.MUSIC_HOST, _QLEN))
    cfg_done = False
    empty_logged = False
    last_empty_log = 0              # 队列空日志限频：避免高频写 stdout 堵死 USB 写端
    while True:
        if not _want:
            if cfg_done:                    # 停止时恢复 16k/mono 回环
                hw.reconfig_amp(C.AUDIO_RATE, stereo=False)
                cfg_done = False
            _playing = False
            time.sleep_ms(100)
            continue
        if audio.get_mode() not in ("idle", "music"):
            time.sleep_ms(20)               # 录音/回放中，彻底让出 I2S
            continue
        if not cfg_done:                    # 播放前切 48k/stereo（大缓冲）
            ibuf = C.MUSIC_IBUF if hasattr(C, "MUSIC_IBUF") else 60000
            stereo = getattr(C, "MUSIC_CH", 2) >= 2
            if hw.reconfig_amp(C.MUSIC_SR, stereo=stereo, ibuf=ibuf):
                cfg_done = True
            else:
                hw.log("MUSIC: I2S reconfig failed, retry")
                time.sleep_ms(1000)
                continue
        audio.set_mode("music")
        _playing = True

        data = _q_pop()
        if data is None:
            now = time.ticks_ms()
            if not empty_logged and time.ticks_diff(now, last_empty_log) > 5000:
                hw.log("MUSIC: queue empty (fetch lag)")
                last_empty_log = now
                empty_logged = True
            time.sleep_ms(5)                # 队列空，短暂等待读线程填充
            continue
        empty_logged = False
        try:
            if _CODEC == "ulaw":
                data = _ulaw_decode(data)   # 4800B μ-law -> 9600B 16bit
            hw.AMP.write(volume.apply(data))
        except Exception as exc:
            hw.log("MUSIC amp write error: %s" % exc)
            time.sleep_ms(20)
