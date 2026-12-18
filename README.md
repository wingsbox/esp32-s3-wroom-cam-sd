# ESP32-S3 摄像头·SD·音频播放器 / ESP32-S3 Camera · SD · Audio Player

> 基于 MicroPython 的 ESP32-S3-WROOM-CAM-SD 多功能音频终端：摄像头抓拍存 SD 卡、I2S 麦克风录音、I2S 功放播放、OLED 状态显示、ESP-NOW 无线控制、HTTP 流式音乐播放。
>
> A MicroPython-based multifunction audio terminal on ESP32-S3-WROOM-CAM-SD: camera capture to SD card, I2S microphone recording, I2S amplifier playback, OLED status display, ESP-NOW wireless control, and HTTP streaming music playback.

---

## 目录结构 / Repository Structure

| 路径 / Path | 说明 / Description |
|---|---|
| `*.py` (根目录 / root) | 当前工作副本 = v3.0 / Current working copy (= v3.0) |
| `v1.0/` | v1.0 版本快照 / v1.0 snapshot |
| `v2-irq/` | v2 中断实验版快照 / v2 IRQ experiment snapshot |
| `v2.0/` | v2.0 稳定版快照 / v2.0 stable snapshot |
| `v3.0/` | **v3.0 最新版快照 / v3.0 latest snapshot** |

四个版本快照保留完整迭代历史，根目录为当前工作副本（与 v3.0 一致）。版本间主要差异：`v1.0` 与 `v2.0` 的 `music.py` 不同；`v2-irq` 与 `v2.0` 仅 `config.py` 不同；`v2.0` 与 `v3.0` 仅 `config.py` 不同。
Four snapshots preserve the full iteration history; root is the working copy (identical to v3.0). Key differences: `v1.0` vs `v2.0` differ in `music.py`; `v2-irq` vs `v2.0` differ only in `config.py`; `v2.0` vs `v3.0` differ only in `config.py`.

---

## 系统架构 / System Architecture

MicroPython 启动顺序 `boot.py → main.py`，采用 `_thread` 原生线程 + 有界队列通信。
Boot sequence `boot.py → main.py`, using `_thread` native threads with bounded queues.

| 线程 / Thread | 功能 / Function |
|---|---|
| button | GPIO0 按键（短按/长按）/ GPIO0 button (short/long press) |
| now_tx | ESP-NOW 发送队列 / ESP-NOW TX queue |
| now_poll | ESP-NOW 收包轮询 / ESP-NOW RX polling |
| now_rx | ESP-NOW 接收分发 / ESP-NOW RX dispatch |
| mic | I2S0 麦克风采集 / I2S0 microphone capture |
| amp | I2S1 功放播放（默认回环）/ I2S1 amplifier playback (loopback by default) |
| cam | 摄像头抓拍存 SD / Camera capture to SD |
| rec | GPIO0 录音 WAV 到 `/sd/REC`，松手回放 / Record WAV on GPIO0, playback on release |
| mfetch | HTTP 拉流 → PCM 队列（吸收网络抖动）/ HTTP stream → PCM queue (absorbs jitter) |
| music | PCM 队列 → I2S1 播放 `/audio.pcm`（48k 双声道）/ PCM queue → I2S1 playback (48k stereo) |
| 主线程 / main | 事件分发 + 心跳 + 喂狗 / Event dispatch + heartbeat + watchdog |

---

## 硬件接线 / Hardware Wiring

```
麦克风 MIC  : SCK->GPIO14   WS->GPIO21   SD->GPIO1        (I2S0)
功放 AMP    : BCLK->GPIO47  LRCLK->GPIO41 DIN->GPIO42     (I2S1)
I2C / OLED  : SCL->GPIO3    SDA->GPIO2    OLED 地址 0x3C
SD 卡       : CMD->GPIO38   CLK->GPIO39   D0->GPIO40      (SDIO 1-bit)
摄像头 CAM  : XCLK->15 PCLK->13 VSYNC->6 HREF->7 SIOD->4 SIOC->5
              D0->11 D1->9 D2->8 D3->10 D4->12 D5->18 D6->17 D7->16
按键 BUTTON : GPIO0 -> GND（低有效；上电/下载时勿按住）
电源 POWER  : VCC->5V  GND->GND  喇叭->右侧白色端子
```

**注意**：GPIO2 有板载 LED，会拖累 I2S 方波边沿导致破音，因此功放 DIN 用 GPIO42、I2C SDA 用 GPIO2（低速开漏可容忍）。禁用引脚详见 `config.py` 的 `FORBIDDEN_PINS`。
**Note**: GPIO2 has an onboard LED that degrades I2S square-wave edges (causing distortion), so amp DIN uses GPIO42 and I2C SDA uses GPIO2 (low-speed open-drain tolerates it). See `FORBIDDEN_PINS` in `config.py`.

---

## 配置 / Configuration

烧录前编辑 `config.py`（**上传版本已脱敏**）：
Edit `config.py` before flashing (**uploaded version is sanitized**):

```python
WIFI_SSID       = "YOUR_WIFI_SSID"        # 改成你的 WiFi 名称
WIFI_PASSWORD   = "YOUR_WIFI_PASSWORD"    # 改成你的 WiFi 密码
MUSIC_HOST      = "192.168.31.77"         # wav-server 的 IP 地址
```

音乐流由配套的 [wav-server V4.5](https://github.com/wingsbox/esp32-bt-audio-relay-v4.5) 提供 `/audio.pcm`（48kHz / 双声道 / 16bit 裸 PCM）。传输后端可在 `config.py` 选择 `udp`（UDP 推流，抗重传停顿）或 `tcp`（HTTP 拉流）。
Music stream is served by the companion [wav-server V4.5](https://github.com/wingsbox/esp32-bt-audio-relay-v4.5) at `/audio.pcm` (48kHz / stereo / 16-bit raw PCM). Transport backend: `udp` (UDP push, resistant to retransmission stalls) or `tcp` (HTTP pull), selectable in `config.py`.

---

## ESP-NOW 命令 / ESP-NOW Commands

| 命令 / Command | 功能 / Function |
|---|---|
| `snap` | 摄像头抓拍存 SD / Camera capture to SD |
| `ping` | 心跳测试 / Heartbeat test |
| `status` | 状态查询 / Status query |
| `music{a:play\|stop\|next\|prev}` | 音乐控制 / Music control |
| `vol{v:0-100 或 step:±n}` | 音量控制 / Volume control |

---

## 烧录 / Flashing

使用 Thonny 或 `ampy`/`rshell` 将 `boot.py` 及所有 `.py` 文件上传到 ESP32-S3 设备根目录，重启生效。
Use Thonny or `ampy`/`rshell` to upload `boot.py` and all `.py` files to the ESP32-S3 device root, then reboot.

```
# ampy 示例 / example
ampy --port COMx put boot.py
for f in *.py; do ampy --port COMx put "$f"; done
```

---

## 依赖 / Dependencies

- MicroPython（支持 ESP32-S3、I2S、SDIO/MMC、摄像头、ESP-NOW 的固件）
- 配套服务端 / Companion server: [wav-server V4.5](https://github.com/wingsbox/esp32-bt-audio-relay-v4.5)

---

## 修订 / Revision

2026-12-18
