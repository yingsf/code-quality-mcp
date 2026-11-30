"""Windows Job Object 父子进程生命周期绑定工具

在 Windows 平台使用标准库 ctypes 将子进程 java.exe 绑定至带 KILL_ON_JOB_CLOSE 标志的内核作业对象，
确保父进程被强制结束时内核立即回收子进程并释放全部 .jar 文件锁；非 Windows 平台为空操作。
"""

from __future__ import annotations

import ctypes
import logging
import sys

logger = logging.getLogger(__name__)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


class WinJobBinding:
    """持有 Windows 内核 Job 句柄的生命周期包装器"""

    def __init__(self, job_handle: int | None = None) -> None:
        """初始化句柄包装器

        Args:
            job_handle: Win32 内核作业句柄；非 Windows 或未绑定时为 None。
        """
        self._handle = job_handle

    def close(self) -> None:
        """显式关闭持有的内核作业句柄"""
        if self._handle is None or sys.platform != "win32":
            self._handle = None
            return
        try:
            windll = getattr(ctypes, "windll", None)
            if windll is not None:
                windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
        except Exception:
            pass
        finally:
            self._handle = None


def bind_child_process_to_job(pid: int) -> WinJobBinding:
    """将指定子进程 PID 绑定至随父进程退出自动销毁的 Windows Job Object"""
    if sys.platform != "win32":
        return WinJobBinding(None)

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", ctypes.c_ulong),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_ulong),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_ulong),
            ("SchedulingClass", ctypes.c_ulong),
        ]

    class _ExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    try:
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return WinJobBinding(None)
        kernel32 = windll.kernel32
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return WinJobBinding(None)

        info = _ExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok_set = kernel32.SetInformationJobObject(
            ctypes.c_void_p(job),
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok_set:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return WinJobBinding(None)

        kernel32.OpenProcess.restype = ctypes.c_void_p
        proc_handle = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not proc_handle:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return WinJobBinding(None)

        try:
            assigned = kernel32.AssignProcessToJobObject(
                ctypes.c_void_p(job),
                ctypes.c_void_p(proc_handle),
            )
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(proc_handle))

        if not assigned:
            # 某些嵌套容器环境已有不可逃逸父 Job，忽略绑定失败回退常规信号清理
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return WinJobBinding(None)

        return WinJobBinding(int(job))
    except Exception as exc:
        logger.debug("绑定 Windows Job Object 跳过: %s", exc)
        return WinJobBinding(None)
