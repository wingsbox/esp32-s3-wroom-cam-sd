# hw.py -- 硬件层：只负责初始化并暴露句柄，不含业务逻辑。
#
# 全部引脚来自 config.py，初始化前统一过 guard_all()。
# 摄像头/SD 若固件未编入驱动，降级为 None 并记日志，不阻断其它模块。

import machine
import os as uos
import time
import config as C

I2C_BUS   = None
SD_DEV    = None
CAM       = None
MIC       = None   # I2S0 RX
AMP       = None   # I2S1 TX
BUTTON    = None
SD_READY  = False
CAM_READY = False
MIC_READY = False
AMP_READY = False
_logs     = []
_log_hook = None


def set_log_hook(fn):
    """注册日志钩子（OLED 上屏用）。"""
    global _log_hook
    _log_hook = fn


def log(msg):
    text = str(msg)
    _logs.append(text)
    if len(_logs) > C.LOG_MAX:
        _logs.pop(0)
    print("[hw] " + text)
    if _log_hook is not None:
        try:
            _log_hook(text)
        except Exception:
            pass


def get_logs():
    return list(_logs)


def init_i2c():
    global I2C_BUS
    C.guard(C.PIN_I2C_SCL, "I2C SCL")
    C.guard(C.PIN_I2C_SDA, "I2C SDA")
    I2C_BUS = machine.I2C(C.I2C_ID,
                          scl=machine.Pin(C.PIN_I2C_SCL),
                          sda=machine.Pin(C.PIN_I2C_SDA),
                          freq=C.I2C_FREQ)
    found = I2C_BUS.scan()
    log("I2C ready, devices=%s" % [hex(a) for a in found])
    return I2C_BUS


def init_sd():
    """SDIO 1-bit：CMD=38 / CLK=39 / D0=40。失败降级，不阻断启动。"""
    global SD_DEV, SD_READY
    for pin, name in ((C.PIN_SD_CMD, "SD CMD"), (C.PIN_SD_CLK, "SD CLK"),
                      (C.PIN_SD_D0, "SD D0")):
        C.guard(pin, name)
    # 本机固件（同参考工程）用 machine.SDCard，MMC 1-bit
    try:
        SD_DEV = machine.SDCard(slot=0, width=1,
                                sck=C.PIN_SD_CLK, cmd=C.PIN_SD_CMD,
                                data=(C.PIN_SD_D0,), freq=C.SD_FREQ)
    except Exception as exc1:
        # 其它固件兼容：SDMMC / SD
        clk = machine.Pin(C.PIN_SD_CLK)
        cmd = machine.Pin(C.PIN_SD_CMD)
        d0 = machine.Pin(C.PIN_SD_D0)
        try:
            ctor = getattr(machine, "SDMMC", None)
            if ctor is None:
                raise AttributeError("no SDMMC")
            try:
                SD_DEV = ctor(slot=0, clk=clk, cmd=cmd, d0=d0, width=1)
            except TypeError:
                SD_DEV = ctor(0, clk, cmd, d0)
        except Exception as exc2:
            try:
                SD_DEV = machine.SD(0, clk, cmd, d0)
            except Exception as exc3:
                log("SD init failed: SDCard=%s / SDMMC=%s / SD=%s" %
                    (exc1, exc2, exc3))
                SD_DEV = None
                return False
    try:
        vfs = uos.VfsFat(SD_DEV)
        try:
            uos.mount(vfs, C.SD_MOUNT)
        except OSError:
            uos.umount(C.SD_MOUNT)
            uos.mount(vfs, C.SD_MOUNT)
        for d in C.SD_DIRS:
            try:
                uos.mkdir(d)
            except OSError:
                pass          # 目录已存在
        SD_READY = True
        log("SD ready at %s, dirs=%s" % (C.SD_MOUNT, [d.rsplit("/", 1)[-1] for d in C.SD_DIRS]))
        return True
    except Exception as exc:
        log("SD mount failed: %s" % exc)
        SD_DEV = None
        return False


def init_camera():
    """摄像头默认引脚映射，帧参数取 config。失败不致命。"""
    global CAM, CAM_READY
    for pin in C.CAM_PINS:
        C.guard(pin, "CAM")
    try:
        import camera
        CAM = camera
        # MicroPython 摄像头模块各版本常量名不一，取不到就用整数索引
        fmt = getattr(camera, "JPEG", 3)
        size = getattr(camera, "FRAMESIZE_SVGA", C.CAM_FRAME_IDX)
        # 该固件 camera.init 不接受位置参数，逐级降级
        try:
            camera.init(0, format=fmt, framesize=size)
        except TypeError:
            try:
                camera.init(format=fmt, framesize=size)
            except TypeError:
                camera.init()
        CAM_READY = True
        log("camera ready")
    except Exception as exc:
        CAM = None
        log("camera unavailable: %s" % exc)


def init_audio():
    """I2S0 = 麦克风 RX；I2S1 = 功放 TX，两根总线完全独立。"""
    global MIC, AMP, MIC_READY, AMP_READY
    C.guard(C.PIN_MIC_SCK, "MIC SCK")
    C.guard(C.PIN_MIC_WS, "MIC WS")
    C.guard(C.PIN_MIC_SD, "MIC SD")
    C.guard(C.PIN_AMP_BCLK, "AMP BCLK")
    C.guard(C.PIN_AMP_LRCLK, "AMP LRCLK")
    C.guard(C.PIN_AMP_DIN, "AMP DIN")
    try:
        MIC = machine.I2S(0,
                          sck=machine.Pin(C.PIN_MIC_SCK),
                          ws=machine.Pin(C.PIN_MIC_WS),
                          sd=machine.Pin(C.PIN_MIC_SD),
                          mode=machine.I2S.RX,
                          bits=C.AUDIO_BITS,
                          format=machine.I2S.MONO,
                          rate=C.AUDIO_RATE,
                          ibuf=C.AUDIO_IBUF)
        MIC_READY = True
        log("I2S0 mic ready")
    except Exception as exc:
        log("I2S0 mic failed: %s" % exc)

    # 上电防爆音：先把 BCLK/LRCLK/DIN 固化为稳定低电平，避免 I2S 接管瞬间
    # 引脚浮空被 D 类功放放大成"知啦"声；随后立即灌静音填满 DMA。
    try:
        for pin in (C.PIN_AMP_BCLK, C.PIN_AMP_LRCLK, C.PIN_AMP_DIN):
            machine.Pin(pin, machine.Pin.OUT).value(0)
        time.sleep_ms(20)
    except Exception:
        pass
    try:
        AMP = machine.I2S(1,
                          sck=machine.Pin(C.PIN_AMP_BCLK),
                          ws=machine.Pin(C.PIN_AMP_LRCLK),
                          sd=machine.Pin(C.PIN_AMP_DIN),
                          mode=machine.I2S.TX,
                          bits=C.AUDIO_BITS,
                          format=machine.I2S.MONO,
                          rate=C.AUDIO_RATE,
                          ibuf=C.AUDIO_IBUF)
        AMP_READY = True
        _silence_amp()
        log("I2S1 amp ready (silenced)")
    except Exception as exc:
        log("I2S1 amp failed: %s" % exc)


def _silence_amp(blocks=5):
    """灌静音填满 I2S1 DMA 缓冲，消除初始化/重配瞬间的随机噪声。
    blocks 越大静音越久；重配时用小块，避免明显延迟出声。"""
    if AMP is None:
        return
    try:
        mute = bytes(4096)
        for _ in range(blocks):
            AMP.write(mute)
    except Exception:
        pass


def reconfig_amp(rate, stereo=False, ibuf=None):
    """运行时重配 I2S1：音乐=48k/立体声，回环/回放=16k/单声道。
    ibuf: DMA 缓冲字节数；音乐传更大值（如 60000）以吸收 socket 抖动。
    先尝试对象 init()（保留句柄），失败则 deinit 后重建。返回是否成功。"""
    global AMP, AMP_READY
    if AMP is None:
        return False
    fmt = getattr(machine.I2S, "STEREO", 2) if stereo else machine.I2S.MONO
    if ibuf is None:
        ibuf = C.AUDIO_IBUF
    kw = dict(sck=machine.Pin(C.PIN_AMP_BCLK),
              ws=machine.Pin(C.PIN_AMP_LRCLK),
              sd=machine.Pin(C.PIN_AMP_DIN),
              mode=machine.I2S.TX,
              bits=C.AUDIO_BITS,
              format=fmt,
              rate=rate,
              ibuf=ibuf)
    # 优先原地 init()，避免句柄变化导致 mic/amp 线程引用失效
    try:
        AMP.init(**kw)
        _silence_amp(2)             # 短静音覆盖重配瞬间的 DMA 随机数据
        log("I2S1 reconfig: %dHz %s (init)" % (rate, "stereo" if stereo else "mono"))
        return True
    except Exception as exc1:
        log("I2S1 reconfig init failed: %s, try rebuild" % exc1)
    # 重建兜底
    try:
        try:
            AMP.deinit()
        except Exception:
            pass
        AMP = machine.I2S(1, **kw)
        AMP_READY = True
        _silence_amp(2)
        log("I2S1 reconfig: %dHz %s (rebuilt)" % (rate, "stereo" if stereo else "mono"))
        return True
    except Exception as exc2:
        log("I2S1 reconfig rebuild failed: %s" % exc2)
        return False


def init_oled():
    """OLED 初始化并显示一行就绪提示；日志不上屏。

    关闭日志上屏的原因：播放时 mfetch/music/主线程高频 hw.log，
    每次都经 OLED I2C 刷新；多线程竞争总线会拖慢线程、卡死 USB CDC
    写端（表现为 REPL 写入超时）。OLED 仅保留静态就绪画面。"""
    try:
        import oled_ui
        oled_ui.init(I2C_BUS, C.OLED_ADDR)   # 不注册 push 钩子：日志只走串口
    except Exception as exc:
        log("OLED skipped: %s" % exc)


def init_button():
    global BUTTON
    C.guard(C.PIN_BUTTON, "BUTTON")
    BUTTON = machine.Pin(C.PIN_BUTTON, machine.Pin.IN, machine.Pin.PULL_UP)
    log("button ready on GPIO%d" % C.PIN_BUTTON)


def init_all():
    used = C.guard_all()
    init_i2c()
    init_oled()
    log("pin guard passed: %d used pins" % len(used))
    init_button()
    init_sd()
    init_camera()
    init_audio()
    return True
