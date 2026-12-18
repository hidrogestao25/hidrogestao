"""Amostragem de recursos do host e processos Windows ou psutil."""
import ctypes
from ctypes import wintypes
import os
import shutil
import time

try:
    import psutil
except ImportError:
    psutil = None


class Memory(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
        (key, ctypes.c_uint64) for key in (
            "total", "available", "swap_total", "swap_available", "virtual", "virtual_free", "extended"
        )
    ]


class Counters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
        (key, ctypes.c_size_t) for key in (
            "peak", "rss", "quota_peak", "quota", "nonpaged_peak", "nonpaged", "page", "page_peak", "private"
        )
    ]


def value(filetime):
    return (filetime.dwHighDateTime << 32) | filetime.dwLowDateTime


class Monitor:
    def __init__(self):
        self.cpu_previous = {}
        self.system_previous = None
        self.system_counts = None
        self.time_previous = None
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
        if self.kernel:
            self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            self.kernel.OpenProcess.restype = wintypes.HANDLE
            self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            self.kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            self.kernel.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_uint64 * 6)]
            self.process_memory = ctypes.WinDLL("psapi").GetProcessMemoryInfo
            self.process_memory.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]

    def system(self):
        if psutil is not None:
            memory = psutil.virtual_memory()
            disk = psutil.disk_io_counters()
            swap = psutil.swap_memory()
            return {"cpu_pct": psutil.cpu_percent(), "ram_total_bytes": memory.total,
                    "ram_available_bytes": memory.available, "swap_used_bytes": swap.used,
                    "host_read_bytes": disk.read_bytes if disk else None,
                    "host_write_bytes": disk.write_bytes if disk else None}
        if self.kernel is None:
            return {}
        idle, kernel, user = [wintypes.FILETIME() for _ in range(3)]
        cpu = None
        if self.kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            current = value(idle), value(kernel) + value(user)
            if self.system_previous is not None:
                idle_delta, all_delta = [a - b for a, b in zip(current, self.system_previous)]
                if all_delta > 0:
                    cpu = 100 * (1 - idle_delta / all_delta)
            self.system_previous = current
        memory = Memory()
        memory.length = ctypes.sizeof(memory)
        if self.kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
            return {"cpu_pct": cpu, "ram_total_bytes": memory.total,
                    "ram_available_bytes": memory.available,
                    "commit_used_bytes": memory.swap_total - memory.swap_available}
        return {"cpu_pct": cpu}

    def process(self, pid):
        if psutil is not None:
            try:
                proc = psutil.Process(pid)
                cpu = proc.cpu_times()
                io = proc.io_counters()
                mem = proc.memory_info()
                return {"cpu_s": cpu.user + cpu.system, "rss_bytes": mem.rss, "threads": proc.num_threads(),
                        "read_bytes": io.read_bytes, "write_bytes": io.write_bytes}
            except psutil.Error:
                return {}
        if self.kernel is None:
            return {}
        handle = self.kernel.OpenProcess(0x1000 | 0x0010, False, pid)
        if not handle:
            return {}
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            result = {}
            if self.kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                result["cpu_s"] = sum(value(x) for x in times[-2:]) / 1e7
            mem = Counters()
            mem.cb = ctypes.sizeof(mem)
            if self.process_memory(handle, ctypes.byref(mem), mem.cb):
                result.update(rss_bytes=mem.rss, peak_rss_bytes=mem.peak, page_faults=mem.faults)
            io = (ctypes.c_uint64 * 6)()
            if self.kernel.GetProcessIoCounters(handle, ctypes.byref(io)):
                result.update(read_bytes=io[3], write_bytes=io[4])
            return result
        finally:
            self.kernel.CloseHandle(handle)

    def sample(self, processes, database):
        now = time.perf_counter()
        elapsed = now - self.time_previous if self.time_previous is not None else None
        data = self.system()
        workers = {}
        for name, pid in processes.items():
            item = self.process(pid)
            current = item.get("cpu_s")
            previous = self.cpu_previous.get(name)
            if elapsed and previous is not None and current is not None:
                item["cpu_pct_one_core"] = 100 * (current - previous) / elapsed
            self.cpu_previous[name] = current
            workers[name] = item
        self.time_previous = now
        data["processes"] = workers
        data["available_disk_bytes"] = shutil.disk_usage(database.parent).free
        data["db_bytes"] = database.stat().st_size
        data["sidecars_bytes"] = sum(p.stat().st_size for p in database.parent.glob(database.name+"-*") if p.is_file())
        return data
