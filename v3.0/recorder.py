# recorder.py -- 按住 GPIO0 录音到 /sd/REC，松开后自动回放。
#
# 录音：I2S0 采集 -> 16bit/16k mono PCM -> 标准 WAV（44 字节头）
# 回放：I2S1 播放最后一次录音文件
# 录音/回放期间通过 audio.set_mode() 暂停回环线程，独占 I2S。

import time
import os as uos
import ustruct

import audio
import config as C
import hw
import music
import volume

_start_req = False
_stop_req = False
_play_req = False
_recording = False
_file = None
_path = None
_last_path = None
_data_len = 0
_seq = 0


def request_start():
    global _start_req
    _start_req = True


def request_stop():
    global _stop_req
    _stop_req = True


def request_toggle():
    """按键切换：录音中则停，否则开始。以 _recording 为真源，避免按键抖动重复触发。"""
    if _recording:
        request_stop()
    else:
        request_start()


def _header(n):
    """16-bit mono 16k PCM 的 44 字节 WAV 头。"""
    return (b"RIFF" + ustruct.pack("<I", 36 + n) + b"WAVEfmt " +
            ustruct.pack("<I", 16) +
            ustruct.pack("<HHIIHH", 1, 1, C.AUDIO_RATE,
                         C.AUDIO_RATE * 2, 2, C.AUDIO_BITS) +
            b"data" + ustruct.pack("<I", n))


def _do_start():
    global _recording, _file, _path, _data_len, _seq
    if _recording:
        return
    if not hw.MIC_READY or not hw.SD_READY:
        hw.log("REC unavailable: mic/sd not ready")
        return
    try:
        uos.mkdir(C.REC_DIR)
    except OSError:
        pass
    _seq += 1
    _path = "%s/rec_%06d.wav" % (C.REC_DIR, _seq)
    try:
        _file = open(_path, "wb")
        _file.write(_header(0))       # 占位，松开时回填真实长度
        _data_len = 0
        audio.set_mode("record")
        _recording = True
        hw.log("REC start: %s" % _path)
    except Exception as exc:
        hw.log("REC start failed: %s" % exc)
        _file = None


def _do_stop():
    global _recording, _file, _data_len, _last_path, _play_req
    if not _recording:
        return
    _recording = False
    try:
        _file.seek(0)
        _file.write(_header(_data_len))
        _file.close()
        _last_path = _path
        hw.log("REC saved: %s (%d bytes)" % (_last_path, _data_len))
    except Exception as exc:
        hw.log("REC close failed: %s" % exc)
    audio.set_mode("idle")
    _play_req = True                 # 松开即回放


def _do_play():
    """回放最后一次录音。"""
    if not _last_path or not hw.AMP_READY:
        hw.log("PLAY skipped: no file or amp")
        return
    hw.reconfig_amp(C.AUDIO_RATE, stereo=False)   # 回放需 16k/mono
    audio.set_mode("playback")
    hw.log("PLAY start: %s" % _last_path)
    try:
        with open(_last_path, "rb") as f:
            f.seek(44)                # 跳过 WAV 头
            while True:
                data = f.read(C.AUDIO_CHUNK)
                if not data:
                    break
                if len(data) < C.AUDIO_CHUNK:
                    data = data + bytes(C.AUDIO_CHUNK - len(data))
                hw.AMP.write(volume.apply(data))
        hw.log("PLAY done")
    except Exception as exc:
        hw.log("PLAY failed: %s" % exc)
    audio.set_mode("idle")
    if music.status()["want"]:                    # 音乐仍想要播放 -> 恢复 48k/stereo
        hw.reconfig_amp(C.MUSIC_SR, stereo=True)


def rec_thread():
    """录音/回放线程：消费按键设置的请求标志。"""
    global _start_req, _stop_req, _play_req, _data_len
    buf = bytearray(C.AUDIO_CHUNK)
    hw.log("recorder thread started")
    while True:
        if _start_req:
            _start_req = False
            _do_start()
        if _recording:
            if _stop_req:
                _stop_req = False
                _do_stop()
                continue
            try:
                n = hw.MIC.readinto(buf)
                if n and n > 0:
                    _file.write(buf[:n])
                    _data_len += n
            except Exception as exc:
                hw.log("REC write error: %s" % exc)
                _stop_req = True
        else:
            _stop_req = False
            if _play_req:
                _play_req = False
                _do_play()
            time.sleep_ms(10)
