import os
import threading
import time

import psutil
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse


router = APIRouter()
_network_lock = threading.Lock()
_network_previous = None


def format_duration(seconds):
    seconds = max(0, int(seconds))
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60
    if days:
        return f"{days}天 {hours}小时"
    if hours:
        return f"{hours}小时 {minutes}分钟"
    return f"{minutes}分钟"


def format_bytes(num):
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} PB"


@router.get("/api/monitor")
def monitor(request: Request):
    if request.state.user["role"] != "admin":
        return JSONResponse({"detail": "Forbidden"}, status_code=403)

    cpu = psutil.cpu_percent(interval=None)
    memory = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    uptime = int(time.time() - psutil.boot_time())

    try:
        load1, load5, load15 = os.getloadavg()
    except Exception:
        load1 = load5 = load15 = 0

    global _network_previous
    with _network_lock:
        net = psutil.net_io_counters()
        now = time.monotonic()
        previous = _network_previous
        _network_previous = (now, net.bytes_sent, net.bytes_recv)
    if previous and now > previous[0]:
        elapsed = now - previous[0]
        upload = max(0, net.bytes_sent - previous[1]) / elapsed
        download = max(0, net.bytes_recv - previous[2]) / elapsed
    else:
        upload = download = 0

    return {
        "server": {
            "cpu_percent": round(cpu, 1),
            "memory_percent": round(memory.percent, 1),
            "memory_used": format_bytes(memory.used),
            "memory_total": format_bytes(memory.total),
            "swap_percent": round(swap.percent, 1),
            "swap_used": format_bytes(swap.used),
            "swap_total": format_bytes(swap.total),
            "disk_percent": round(disk.percent, 1),
            "disk_used": format_bytes(disk.used),
            "disk_total": format_bytes(disk.total),
            "uptime": format_duration(uptime),
            "load": {"1m": round(load1, 2), "5m": round(load5, 2), "15m": round(load15, 2)},
            "network": {
                "upload_speed": format_bytes(upload) + "/s",
                "download_speed": format_bytes(download) + "/s",
            },
        },
    }
