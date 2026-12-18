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
_drop_count = 0         # 诊断：背压超时丢弃块数（应为 0 或极小）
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

# ---- v2 irq 非阻塞播放 ----
# 根因：machine.I2S.write() 在 BLOCKING 模式按字节实时阻塞 ~100ms/块，且占死 GIL，
#       导致取数子线程饿死、队列空 -> 卡顿。v1.27 固件自带 irq 非阻塞模式：
#       AMP.irq(cb) 后 write() 立即返回(0ms)，DMA 后台搬运，搬完触发一次回调。
# 设计：回调只递增 _irq_ticks（单写，不取数/不 write/不拿锁，杜绝调度器死锁）；
#       播放线程轮询计数差，每看到一次 DMA 完成就补一块 -> 节拍由 DMA 真实消耗
#       驱动，既不 underrun 也不溢出。取数/队列操作全在普通线程，锁安全。
_irq_ticks = [0]        # 回调计数（调度器单写，播放线程单读）
_irq_on     = [False]    # 回调是否已安装
# 非阻塞 write 只存指针不复制：必须用固定 buffer 池，保证在飞 buffer 不被 GC/复用。
# 池大小 > DMA ring 可容纳的块数，且用回调计数确认复制完成后才轮转复用。
_pool       = []        # 预分配的 bytearray 列表（每块一个，播放前按块大小建）
_pool_n     = 16        # 池深度（ibuf=60000 / blk=4800 ≈ 12 块，留余量）
_wr_seq     = 0         # 本会话累计 write 次数（用于轮转槽位）


def _irq_cb(_i2s):
    """DMA 搬完一块的回调：只计数，绝不取队列/写 I2S/拿锁（否则调度器死锁）。"""
    _irq_ticks[0] += 1


def _irq_enable():
    """安装空回调，启用非阻塞 write。重复调用安全。"""
    if _irq_on[0]:
        return
    try:
        hw.AMP.irq(_irq_cb)
        _irq_on[0] = True
    except Exception as exc:
        hw.log("MUSIC irq enable failed: %s" % exc)


def _irq_disable():
    """清除回调，回到阻塞模式（停止/回环时）。"""
    if not _irq_on[0]:
        return
    try:
        hw.AMP.irq(None)
    except Exception:
        pass
    _irq_on[0] = False


def _pool_build(blk):
    """按块大小预分配 buffer 池。这些 bytearray 常驻全局，write 存指针后不会被回收。"""
    global _pool, _wr_seq
    _pool = [bytearray(blk) for _ in range(_pool_n)]
    _wr_seq = 0


def _pool_write(data):
    """把数据复制进常驻池 buffer 再非阻塞 write。

    关键：NON_BLOCKING write 只存指针，绝不能把临时 bytes 直接交给它——
    临时对象 write 后立即被 GC，内存被取数线程的新块复用，DMA 后台复制到垃圾 -> 破音。
    用池 + 在飞计数：未确认(in-flight)块数接近池深时先等回调，保证轮转到的槽位
    其上一次写入已被回调确认复制完成。
    """
    global _wr_seq
    # 等在飞的块数降下来：已 write 但未收到回调确认的数量。
    # _irq_ticks[0] 是调度器回调累计次数，每 write 一块恰好对应一次回调，
    # 故 (已write - 已回调) = 在飞数；回调每确认一块，该槽位的旧数据已复制完成，可安全复用。
    # 正常回调驱动节拍下在飞数恒为 1 左右，此等待几乎不触发；超时保护防回调停摆死锁。
    wait0 = time.ticks_ms()
    while (_wr_seq - _irq_ticks[0]) >= (_pool_n - 1):
        if time.ticks_diff(time.ticks_ms(), wait0) > 500:
            _irq_ticks[0] = _wr_seq          # 强制同步，放弃等待（极端兜底）
            break
        time.sleep_ms(1)
    slot = _wr_seq % _pool_n
    buf = _pool[slot]
    n = len(data)
    if n > len(buf):
        n = len(buf)
    buf[:n] = data[:n]                  # 复制进常驻池（切片赋值，不产生长命临时对象）
    hw.AMP.write(buf)                   # write 存的是池 buffer 指针，安全
    _wr_seq += 1


def _ensure_lock():
    global _q_lock
    if _q_lock is None:
        import _thread
        _q_lock = _thread.allocate_lock()
    return _q_lock


def _q_push(data):
    """生产者入队；满则背压等待播放消费，使取数速率匹配播放速率。

    v2 关键修复：非阻塞 write 解放 GIL 后，取数线程能全速狂奔(~34块/s)，
    远超播放(~10块/s)。若仍“丢最旧”，队列头部被反复冲掉，播放取到的块
    序号跳跃 -> 内容跳段 -> 听感像快进(音调正常,因每块采样率没变)。
    改为满时等待播放消费，取数速率自动收敛到播放速率,队列保持满且连续。

    旧的“丢最旧”是为防阻塞模式 GIL 死锁；v2 前提已不成立。
    保留两道保护：停止/切歌立即放弃；3 秒硬超时兜底，绝不永久卡死。"""
    global _push_count, _drop_count
    lk = _ensure_lock()
    t0 = time.ticks_ms()
    while True:
        with lk:
            if len(_q) < _QLEN:
                _q.append(data)
                _push_count += 1
                return True
        # 队列满：停止/切歌/模式切换时立即放弃，避免取数线程卡在等待
        if not _want or audio.get_mode() not in ("idle", "music"):
            return False
        if time.ticks_diff(time.ticks_ms(), t0) > 3000:
            _drop_count += 1            # 硬超时兜底：丢这一块，不永久死锁
            return False
        time.sleep_ms(5)                # 等播放线程消费（约 100ms/块）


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
    _irq_disable()                   # v2: 清除回调，停止 DMA 链条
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
            "mode": audio.get_mode(), "q": _q_len(),
            "push": _push_count, "drop": _drop_count,
            "irq": _irq_ticks[0]}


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


# ---------- 播放线程：回调节拍驱动 队列 -> I2S（v2 非阻塞） ----------

def music_thread():
    """v2 irq 非阻塞播放：DMA 回调计数做精准节拍，播放线程按节拍补块。

    核心：write() 设回调后立即返回(0ms)，不再占死 GIL -> 取数线程不再饿死。
    节拍来自回调（DMA 真实消耗速度），不靠 sleep 硬编码，杜绝漂移 underrun。
    """
    global _playing
    hw.log("music thread started (host=%s, q=%d, irq)" % (C.MUSIC_HOST, _QLEN))
    cfg_done = False
    empty_logged = False
    last_empty_log = 0              # 队列空日志限频
    silence = None                  # 播放块大小对应的静音（underrun 补缺用）
    seen = 0                        # 已消费的回调计数
    chain_alive = False             # DMA 回调链是否活着
    was_music = False               # 上一轮是否处于可播放态（用于断链重启）
    while True:
        if not _want:
            if cfg_done:                    # 停止时恢复 16k/mono 回环
                _irq_disable()
                hw.reconfig_amp(C.AUDIO_RATE, stereo=False)
                cfg_done = False
                chain_alive = False
            _playing = False
            time.sleep_ms(100)
            continue

        mode = audio.get_mode()
        if mode not in ("idle", "music"):
            # 录音/回放中：让出 I2S，回调链会因无 write 而自然停止
            if was_music:
                _irq_disable()
                chain_alive = False
                was_music = False
            _playing = False
            time.sleep_ms(20)
            continue

        if not cfg_done:                    # 播放前切采样率（大缓冲）
            ibuf = C.MUSIC_IBUF if hasattr(C, "MUSIC_IBUF") else 60000
            stereo = getattr(C, "MUSIC_CH", 2) >= 2
            if hw.reconfig_amp(C.MUSIC_SR, stereo=stereo, ibuf=ibuf):
                # 块大小：单声道 = chunk，立体声 = chunk*2
                blk = int(getattr(C, "MUSIC_CHUNK", 4800)) * (2 if stereo else 1)
                silence = bytes(blk)
                _pool_build(blk)            # 预分配常驻 buffer 池（防非阻塞 write 破音）
                _irq_ticks[0] = 0
                seen = 0
                _irq_enable()               # reconfig 后重装回调（init 路径句柄不变，保险起见）
                cfg_done = True
            else:
                hw.log("MUSIC: I2S reconfig failed, retry")
                time.sleep_ms(1000)
                continue

        audio.set_mode("music")
        _playing = True
        was_music = True

        # 断链重启：从录音/回放回来、或首次启动，链条未激活时灌一块启动回调
        if not chain_alive:
            _irq_enable()                       # 录音时清过回调，恢复播放必须重装
            _irq_ticks[0] = 0                   # 重新对齐：回调计数与 write 序号同起点
            _wr_seq = 0
            data = _q_pop()
            if data is None:
                data = silence
            if _CODEC == "ulaw":
                data = _ulaw_decode(data)
            try:
                _pool_write(volume.apply(data))  # 触发第一次 DMA 完成回调（走池，防破音）
                chain_alive = True
            except Exception as exc:
                hw.log("MUSIC irq start write error: %s" % exc)
                time.sleep_ms(20)
            continue

        # 按回调计数节拍补块：DMA 每搬完一块 -> 回调 +1 -> 这里补一块
        cur = _irq_ticks[0]
        if seen >= cur:
            time.sleep_ms(2)                # 等下一次 DMA 完成回调
            continue
        # 一次可能积压多块（调度延迟），全部补齐，保持队列->DMA 的流量守恒
        while seen < cur:
            seen += 1
            data = _q_pop()
            if data is None:
                now = time.ticks_ms()
                if not empty_logged and time.ticks_diff(now, last_empty_log) > 5000:
                    hw.log("MUSIC: queue empty (fetch lag)")
                    last_empty_log = now
                    empty_logged = True
                data = silence              # 灌静音保持回调链，避免断流
            else:
                empty_logged = False
            if _CODEC == "ulaw":
                data = _ulaw_decode(data)
            try:
                _pool_write(volume.apply(data))   # 非阻塞：走池防破音，立即返回
            except Exception as exc:
                hw.log("MUSIC amp write error: %s" % exc)
                time.sleep_ms(5)
