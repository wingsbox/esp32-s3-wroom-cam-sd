# boot.py -- MicroPython 上电首先执行。
#
# 保持最小：不做任何外设初始化，避免影响 REPL / 烧录连接。
# 真正的初始化在 main.py。需要进 REPL 调试时，把 main.py 的调用注释掉即可。

print("[boot] ESP32-S3-WROOM-CAM-SD ready")
