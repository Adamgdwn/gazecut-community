from __future__ import annotations

import os
import time
from ctypes import Structure, WinDLL, byref, c_size_t, sizeof, wintypes

from gazecut.capture_optimization import CaptureResourceSample


class _MemoryStatusEx(Structure):
    _fields_ = [
        ("length", wintypes.DWORD),
        ("memory_load", wintypes.DWORD),
        ("total_physical", wintypes.ULARGE_INTEGER),
        ("available_physical", wintypes.ULARGE_INTEGER),
        ("total_page_file", wintypes.ULARGE_INTEGER),
        ("available_page_file", wintypes.ULARGE_INTEGER),
        ("total_virtual", wintypes.ULARGE_INTEGER),
        ("available_virtual", wintypes.ULARGE_INTEGER),
        ("available_extended_virtual", wintypes.ULARGE_INTEGER),
    ]


class _ProcessMemoryCounters(Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("page_fault_count", wintypes.DWORD),
        ("peak_working_set_size", c_size_t),
        ("working_set_size", c_size_t),
        ("quota_peak_paged_pool_usage", c_size_t),
        ("quota_paged_pool_usage", c_size_t),
        ("quota_peak_non_paged_pool_usage", c_size_t),
        ("quota_non_paged_pool_usage", c_size_t),
        ("pagefile_usage", c_size_t),
        ("peak_pagefile_usage", c_size_t),
    ]


def total_physical_memory_bytes() -> int:
    kernel32 = WinDLL("kernel32", use_last_error=True)
    status = _MemoryStatusEx()
    status.length = sizeof(status)
    kernel32.GlobalMemoryStatusEx.argtypes = [wintypes.LPVOID]
    kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    if not kernel32.GlobalMemoryStatusEx(byref(status)):
        return 0
    return int(status.total_physical)


def sample_capture_resources(ffmpeg_process_id: int) -> CaptureResourceSample:
    kernel32 = WinDLL("kernel32", use_last_error=True)
    psapi = WinDLL("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    process_handle = kernel32.OpenProcess(0x0400 | 0x0010, False, ffmpeg_process_id)
    if not process_handle:
        raise OSError("Windows could not open the owned FFmpeg process for sampling.")
    try:
        idle = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        kernel32.GetSystemTimes.argtypes = [wintypes.LPFILETIME] * 3
        kernel32.GetSystemTimes.restype = wintypes.BOOL
        if not kernel32.GetSystemTimes(byref(idle), byref(kernel), byref(user)):
            raise OSError("Windows could not sample aggregate processor time.")
        current_handle = kernel32.GetCurrentProcess()
        gazecut_cpu = _process_cpu_seconds(kernel32, current_handle)
        ffmpeg_cpu = _process_cpu_seconds(kernel32, process_handle)
        gazecut_memory = _process_working_set(psapi, current_handle)
        ffmpeg_memory = _process_working_set(psapi, process_handle)
        return CaptureResourceSample(
            captured_at_monotonic=time.monotonic(),
            logical_processors=os.cpu_count() or 1,
            system_total_cpu_seconds=(_filetime_value(kernel) + _filetime_value(user)) / 10**7,
            system_idle_cpu_seconds=_filetime_value(idle) / 10**7,
            gazecut_cpu_seconds=gazecut_cpu,
            ffmpeg_cpu_seconds=ffmpeg_cpu,
            gazecut_working_set_bytes=gazecut_memory,
            ffmpeg_working_set_bytes=ffmpeg_memory,
        )
    finally:
        kernel32.CloseHandle(process_handle)


def _process_cpu_seconds(kernel32, handle) -> float:
    created = wintypes.FILETIME()
    exited = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        wintypes.LPFILETIME,
        wintypes.LPFILETIME,
        wintypes.LPFILETIME,
        wintypes.LPFILETIME,
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    if not kernel32.GetProcessTimes(
        handle,
        byref(created),
        byref(exited),
        byref(kernel),
        byref(user),
    ):
        raise OSError("Windows could not sample process CPU time.")
    return (_filetime_value(kernel) + _filetime_value(user)) / 10**7


def _process_working_set(psapi, handle) -> int:
    counters = _ProcessMemoryCounters()
    counters.cb = sizeof(counters)
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    if not psapi.GetProcessMemoryInfo(handle, byref(counters), counters.cb):
        raise OSError("Windows could not sample process memory.")
    return int(counters.working_set_size)


def _filetime_value(value: wintypes.FILETIME) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
