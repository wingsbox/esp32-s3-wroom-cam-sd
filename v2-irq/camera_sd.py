# camera_sd.py -- 摄像头抓拍线程，JPEG 落盘到 /sd/video。
#
# 由外部 request_snap() 置位请求，线程执行抓拍；完成后推 EV_CAM_DONE 事件。
# 抓拍是 C 层阻塞调用，会短暂占用 CPU，属于预期行为。

import time
import hw
import config as C

_req = False
_seq = 0


def request_snap():
    global _req
    _req = True


def snap_now():
    """同步抓拍一张，返回路径；失败返回 None。"""
    global _seq
    if not hw.CAM_READY:
        hw.log("snap: camera not ready")
        return None
    if not hw.SD_READY:
        hw.log("snap: SD not ready")
        return None
    try:
        buf = hw.CAM.capture()
        if not buf:
            hw.log("snap: empty frame")
            return None
        _seq += 1
        path = "%s/img_%06d.jpg" % (C.VIDEO_DIR, _seq)
        with open(path, "wb") as f:
            f.write(buf)
        hw.log("snap saved %s (%d bytes)" % (path, len(buf)))
        return path
    except Exception as exc:
        hw.log("snap failed: %s" % exc)
        return None


def snap_thread(evt_q):
    global _req
    hw.log("camera thread started")
    while True:
        if _req:
            _req = False
            path = snap_now()
            evt_q.put({"t": C.EV_CAM_DONE, "path": path})
        time.sleep_ms(20)
