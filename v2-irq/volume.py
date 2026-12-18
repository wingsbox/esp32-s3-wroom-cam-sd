# volume.py -- 统一音量控制（0-100%），运行时可调。
#
# 功放 MAX98357A 等纯 I2S 模块无硬件音量脚，只能做数字增益。
#
# 【重要】增益在服务端做，不在设备端做：
#   实测设备端 MicroPython 逐采样查表处理一块 19200B 要 90.8 秒，
#   而这块音频仅 100ms —— 播放线程被彻底堵死，表现为"响一声停很久"。
#   本机固件既无 bytes.translate 也无扩展切片赋值，无法批量加速。
#   故改为：music 请求 URL 带 ?vol=N，服务端用 numpy 整块增益（毫秒级）。
#
# apply() 现在直通（音量由服务端施加），仅回环/回放走本机时也直通：
#   回环/回放音量如需调节，可后续在服务端提供等价端点；当前以音乐为主。
# 运行时调节：volume.set(0..100)、volume.step(±n)；ESP-NOW {"t":"vol","v":n 或 "step":±n}
# 音量变化对正在播的这首不生效，播完重新拉流时用新值（避免中途重建流）。

import config as C
import hw

_vol = C.VOLUME_DEFAULT     # 0-100


def set(vol):
    """设置音量百分比，返回实际值。0=静音，100=原样。"""
    global _vol
    try:
        v = int(vol)
    except Exception:
        v = _vol
    if v < 0:
        v = 0
    elif v > 100:
        v = 100
    _vol = v
    hw.log("VOLUME set to %d%%" % v)
    return v


def get():
    return _vol


def step(delta):
    """相对调节，返回实际值。"""
    return set(_vol + delta)


def apply(data):
    """直通：增益已在服务端施加。保留此接口供三条路径通用调用。"""
    return data
