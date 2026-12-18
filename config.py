# config.py -- ESP32-S3-WROOM-CAM-SD 引脚与参数唯一真源。
#
# 引脚严格对应 GPIO 全表 0-48。任何模块如需用脚，先过 guard()。
# GPIO0 表格原标为 Strapping 禁用，但本项目按需求复用作按键：
#   运行时完全可用；注意上电/下载瞬间不要按住，否则进下载模式。
#
# 修订：2026-12-18

# ===== 手动接线占用（8 个）=====
PIN_BUTTON    = 0    # GPIO0 按键，低有效（内部上拉）
PIN_MIC_SD    = 1    # I2S0 麦克风数据
PIN_I2C_SCL   = 3    # I2C SCL（strapping，外部上拉高安全）
PIN_MIC_SCK   = 14   # I2S0 位时钟
PIN_MIC_WS    = 21   # I2S0 声道时钟
PIN_AMP_LRCLK = 41   # I2S1 声道时钟
PIN_AMP_BCLK  = 47   # I2S1 位时钟
# GPIO2 板载 LED：I2S 方波被 LED 负载拖累边沿 -> 断续/破音，功放 DIN 必须离开。
# I2C 是低速开漏、能容忍 LED 负载，故把 SDA 挪到 GPIO2，DIN 用干净的 GPIO42。
PIN_AMP_DIN   = 42   # I2S1 功放数据（原 GPIO2，因 LED 干扰换到 42）
PIN_I2C_SDA   = 2    # I2C SDA（原 GPIO42，与功放 DIN 对调；GPIO2 有板载 LED）

# ===== 摄像头（ESP32-S3 默认映射，占用 13 个）=====
CAM_XCLK  = 15
CAM_PCLK  = 13
CAM_VSYNC = 6
CAM_HREF  = 7
CAM_SIOD  = 4    # SDA
CAM_SIOC  = 5    # SCL
CAM_D0    = 11   # Y2
CAM_D1    = 9    # Y3
CAM_D2    = 8    # Y4
CAM_D3    = 10   # Y5
CAM_D4    = 12   # Y6
CAM_D5    = 18   # Y7
CAM_D6    = 17   # Y8
CAM_D7    = 16   # Y9

CAM_PINS = (CAM_XCLK, CAM_PCLK, CAM_VSYNC, CAM_HREF, CAM_SIOD, CAM_SIOC,
            CAM_D0, CAM_D1, CAM_D2, CAM_D3, CAM_D4, CAM_D5, CAM_D6, CAM_D7)

# ===== SD 卡（SDIO/MMC 1-bit，占用 3 个）=====
PIN_SD_CMD = 38
PIN_SD_CLK = 39
PIN_SD_D0  = 40

# ===== 禁用 / 芯片不存在 / 内部占用 =====
# 19,20 = USB D-/D+；22-25 = 芯片不存在；26-32 = SPI Flash；
# 33-37 = 八线 PSRAM；43,44 = UART0；45,46 = Strapping；48 = 板载 RGB
FORBIDDEN_PINS = (19, 20, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32,
                  33, 34, 35, 36, 37, 43, 44, 45, 46, 48)


def guard(pin, label):
    """用脚前校验：命中禁用脚直接抛错，避免误配置烧硬件。"""
    if pin in FORBIDDEN_PINS:
        raise ValueError("GPIO%d (%s) is forbidden" % (pin, label))
    return pin


def guard_all():
    """启动自检：把所有已用脚过一遍。返回已用脚元组。"""
    used = (PIN_BUTTON, PIN_MIC_SD, PIN_AMP_DIN, PIN_I2C_SCL, PIN_MIC_SCK,
            PIN_MIC_WS, PIN_AMP_LRCLK, PIN_I2C_SDA, PIN_AMP_BCLK,
            PIN_SD_CMD, PIN_SD_CLK, PIN_SD_D0) + CAM_PINS
    for p in used:
        guard(p, "assigned")
    return used


# ===== I2C 参数 =====
I2C_ID   = 0
I2C_FREQ = 400000

# ===== OLED（挂在上面这条 I2C 总线，地址 0x3c）=====
OLED_ADDR = 0x3c

# ===== I2S 参数（I2S0 麦克风 / I2S1 功放，各自独立）=====
AUDIO_RATE       = 16000
AUDIO_BITS       = 16
AUDIO_CHUNK      = 3200   # 100ms @ 16k/16bit/mono
AUDIO_MAX_CHUNKS = 8      # 缓冲上限，超出丢弃最旧块
AUDIO_IBUF       = 20000

# ===== SD / 摄像头 =====
SD_MOUNT      = "/sd"
SD_FREQ       = 20000000

# 启动挂载 /sd 后确保存在的目录
VIDEO_DIR     = "/sd/video"   # 摄像头抓拍/录像
REC_DIR       = "/sd/rec"     # 麦克风录音 WAV
TALK_DIR      = "/sd/talk"    # 语音对讲缓存
MSG_DIR       = "/sd/msg"     # 文本/消息记录
SD_DIRS       = (VIDEO_DIR, REC_DIR, TALK_DIR, MSG_DIR)

CAM_FRAME_IDX = 9         # esp32-camera 枚举 FRAMESIZE_SVGA=9（800x600）
CAM_JPEG_Q    = 12

# ===== 按键 =====
BTN_DEBOUNCE_MS = 50
BTN_LONG_MS     = 800

# ===== ESP-NOW =====
# None = 广播；也可设为 b'\xaa\xbb\xcc\xdd\xee\xff' 指定对端
ESPNOW_PEER_MAC      = None
ESPNOW_TX_QUEUE_MAX  = 32
ESPNOW_RX_QUEUE_MAX  = 32
ESPNOW_RETRY         = 2
ESPNOW_RETRY_GAP_MS  = 30

# ===== WiFi =====
# 改成你自己的网络；enabled=false 可完全跳过连接
WIFI_ENABLED    = True
WIFI_SSID       = "YOUR_WIFI_SSID"
WIFI_PASSWORD   = "YOUR_WIFI_PASSWORD"
WIFI_TIMEOUT_MS = 10000

# ===== 音乐流（wav-server，见 D:\0.ESP32-WROOM-32D\wav-server）=====
# 服务端 /audio.pcm 输出 48kHz/双声道/16bit 裸 PCM（ffmpeg 预转）。
# 功放 I2S1 在播放时切到 48kHz/STEREO，直接流式写，无需解码/重采样。
# 注意：录音/回环仍用 16kHz/MONO，切歌/播放前会重建 I2S1。
MUSIC_HOST      = "192.168.31.77"
MUSIC_PORT      = 8123
MUSIC_PATH      = "/audio.mono"     # 48k/单声道/16bit 裸 PCM（v2 非阻塞抗卡顿，96KB/s）
MUSIC_CODEC     = "pcm"             # "pcm"=裸16bit直通（零解码）/ "ulaw"=设备端查表解码（占GIL拖垮播放，已弃用）
MUSIC_SR        = 48000             # 服务端 PCM 采样率（I2S 重配成 48k mono）
MUSIC_CH        = 1                 # 单声道
MUSIC_BITS      = 16
MUSIC_CHUNK     = 9600              # 每块 16bit 字节数（48k*1ch*2B=96KB/s，100ms=9600B，直接灌 I2S 无需解码）
MUSIC_Q_CHUNKS  = 20                # PCM 队列深度：20 块≈2 秒抖动缓冲
MUSIC_IBUF      = 60000             # 音乐模式 I2S DMA 缓冲（≈300ms）。实测 96000 可用、
                                    # 192000 会 ENOMEM；60000 稳妥且缓冲充足。
MUSIC_SOCK_TO   = 10                # socket 超时（秒）
MUSIC_READ_LIMIT_MS = 4000          # 单块读取总时长上限（ms）；防半开连接 recv 永久卡死，超时重连
MUSIC_AUTOPLAY  = True              # True=WiFi 连上后自动开始循环播放（免 USB 触发，避开 USB+I2S 竞争卡死）

# 传输后端：udp = UDP 推流（抗 TCP 重传停顿卡顿，推荐）；tcp = 原 HTTP 拉流（回退）
MUSIC_TRANSPORT = "tcp"
UDP_REG_PORT    = 8126              # 服务端 UDP48 注册端口
# 包大小权衡：4096B 拆 3 个 IP 片局域网可控，47pps 设备 recv 无压力。
UDP_PAYLOAD     = 4096              # 每包裸 PCM 字节数（21.3ms @48k/2ch/16bit），须与服务端一致
UDP_HDR         = 4                 # 序号头字节数（大端 u32）
UDP_JITTER_Q    = 40                # 抖动缓冲深度（包数），40*21.3ms≈0.85s
UDP_SOCK_TO     = 3                 # UDP 收包超时（秒）；超时视为断流重连
UDP_MAX_GAP     = 8                 # 单次最多补几个丢包静音块，防序号跑飞灌满静音
MUSIC_VOLUME    = 100               # 兼容旧引用；统一音量见下方 VOLUME_DEFAULT
VOLUME_DEFAULT  = 35               # 开机默认音量 0-100（音源接近满幅 + MAX98357A 硬件增益偏高，
                                    # 70% 时功放过驱破音；45% 留足头部空间）
VOLUME_HI       = None              # 运行时保留（查表在 volume.py 内）

# 音乐优先于回环；录音/回放会临时让音乐暂停，结束后恢复。
EV_MUSIC_STATE  = "music.state"     # 播放状态变化事件

# ===== 运行时 =====
EVENT_QUEUE_MAX = 32
HEARTBEAT_MS    = 5000
LOG_MAX         = 60
WDT_ENABLE      = False   # 打开后主线程每 1s 喂狗
WDT_TIMEOUT_MS  = 60000

# 事件类型常量
EV_BTN_CLICK  = "btn.click"
EV_BTN_LONG   = "btn.long"
EV_NOW_RECV   = "now.recv"
EV_CAM_SNAP   = "cam.snap"
EV_CAM_DONE   = "cam.done"
EV_MUSIC      = "music.cmd"        # ESP-NOW 下发音乐控制命令
