"""跨平台操作系统、真实硬件架构（穿透 Rosetta / WOW64）及物理内存自适应探测模块

支持 macOS（arm64 / x64）、Linux（x64 / arm64）与 Windows（x64 / arm64），
并在物理内存不超过 4GB 的设备上自动收敛默认 JVM 参数以降低内存开销。
"""

from __future__ import annotations

import ctypes
import os
import platform
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode

SMALL_RAM_THRESHOLD_MB = 4096
MEDIUM_RAM_THRESHOLD_MB = 16384
SMALL_RAM_JVM_OPTS: tuple[str, ...] = ("-Xmx384m", "-XX:+UseSerialGC")
MEDIUM_RAM_JVM_OPTS: tuple[str, ...] = ("-Xmx768m",)
LARGE_RAM_JVM_OPTS: tuple[str, ...] = ("-Xmx1024m",)


@dataclass(frozen=True, slots=True)
class PlatformInfo:
    """当前主机硬件架构、C 库环境与内存容量探测结果"""

    os_name: str
    arch: str
    platform_key: str
    total_ram_mb: int | None
    is_musl: bool = False

    def adaptive_jvm_opts(self) -> tuple[str, ...]:
        """根据物理内存容量返回自适应默认 JVM 堆与 GC 参数"""
        if self.total_ram_mb is not None and 0 < self.total_ram_mb <= SMALL_RAM_THRESHOLD_MB:
            return SMALL_RAM_JVM_OPTS
        if self.total_ram_mb is not None and self.total_ram_mb < MEDIUM_RAM_THRESHOLD_MB:
            return MEDIUM_RAM_JVM_OPTS
        return LARGE_RAM_JVM_OPTS


def _is_macos_arm64_under_rosetta() -> bool:
    try:
        completed = subprocess.run(
            ["sysctl", "-n", "hw.optional.arm64"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and completed.stdout.strip() == "1"


def _detect_linux_musl() -> bool:
    libc_name, _ = platform.libc_ver()
    if libc_name and "musl" in libc_name.lower():
        return True
    lib_dir = Path("/lib")
    if lib_dir.is_dir():
        try:
            return any(p.name.startswith("ld-musl-") for p in lib_dir.iterdir())
        except OSError:
            return False
    return False


def _detect_macos_ram_mb() -> int | None:
    try:
        res = subprocess.run(
            ["sysctl", "-n", "hw.memsize"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip().isdigit():
            return int(res.stdout.strip()) // (1024 * 1024)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return None


def _parse_proc_meminfo_mb(meminfo: Path) -> int | None:
    if not meminfo.is_file():
        return None
    try:
        lines = meminfo.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) // 1024
    return None


def _detect_linux_ram_mb() -> int | None:
    parsed = _parse_proc_meminfo_mb(Path("/proc/meminfo"))
    if parsed is not None:
        return parsed
    sysconf: Callable[[str], int] | None = getattr(os, "sysconf", None)
    if sysconf is None:
        return None
    try:
        pages = sysconf("SC_PHYS_PAGES")
        page_size = sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return (pages * page_size) // (1024 * 1024)
    except (ValueError, OSError):
        return None
    return None


def _detect_total_ram_mb(sys_platform: str) -> int | None:
    if sys_platform == "darwin":
        return _detect_macos_ram_mb()
    if sys_platform.startswith("linux"):
        return _detect_linux_ram_mb()
    if sys_platform == "win32":
        return _detect_windows_ram_mb()
    return None


def _detect_windows_ram_mb() -> int | None:
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    try:
        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        if windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullTotalPhys // (1024 * 1024))
    except Exception:
        return None
    return None


def _resolve_darwin_arch(raw_machine: str, rosetta_arm64_override: bool | None) -> str:
    if raw_machine in {"arm64", "aarch64"}:
        return "arm64"
    if raw_machine in {"x86_64", "amd64"}:
        is_rosetta = (
            rosetta_arm64_override
            if rosetta_arm64_override is not None
            else _is_macos_arm64_under_rosetta()
        )
        return "arm64" if is_rosetta else "x64"
    raise CodeQualityMcpError(
        ErrorCode.RUNTIME_UNSUPPORTED_PLATFORM,
        f"不受支持的 macOS CPU 架构: {raw_machine}",
    )


def _resolve_linux_arch(raw_machine: str) -> str:
    if raw_machine in {"armv7l", "armv6l", "armhf", "i386", "i686"}:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UNSUPPORTED_PLATFORM,
            f"SLOOP 需要 64 位操作系统与 Java 17+，当前检测到 32 位架构: {raw_machine}",
        )
    if raw_machine in {"x86_64", "amd64"}:
        return "x64"
    if raw_machine in {"aarch64", "arm64"}:
        return "arm64"
    raise CodeQualityMcpError(
        ErrorCode.RUNTIME_UNSUPPORTED_PLATFORM,
        f"不受支持的 Linux CPU 架构: {raw_machine}",
    )


def _resolve_windows_arch(raw_machine: str) -> str:
    if raw_machine in {"amd64", "x86_64"}:
        return "x64"
    if raw_machine in {"arm64", "aarch64"}:
        return "arm64"
    raise CodeQualityMcpError(
        ErrorCode.RUNTIME_UNSUPPORTED_PLATFORM,
        f"不受支持的 Windows CPU 架构: {raw_machine}",
    )


def _resolve_os_and_arch(
    raw_sys: str,
    raw_machine: str,
    rosetta_arm64_override: bool | None,
) -> tuple[str, str]:
    if raw_sys == "darwin":
        return "darwin", _resolve_darwin_arch(raw_machine, rosetta_arm64_override)
    if raw_sys.startswith("linux"):
        return "linux", _resolve_linux_arch(raw_machine)
    if raw_sys in {"win32", "cygwin", "msys"}:
        return "windows", _resolve_windows_arch(raw_machine)
    raise CodeQualityMcpError(
        ErrorCode.RUNTIME_UNSUPPORTED_PLATFORM,
        f"不受支持的操作系统平台: {raw_sys}",
    )


def detect_platform(
    *,
    sys_platform_override: str | None = None,
    machine_override: str | None = None,
    rosetta_arm64_override: bool | None = None,
    ram_mb_override: int | None = None,
) -> PlatformInfo:
    """识别当前操作系统、真实 CPU 架构与物理内存容量

    Args:
        sys_platform_override: 用于跨平台单元测试的系统名覆盖。
        machine_override: 用于跨平台单元测试的 CPU 架构名覆盖。
        rosetta_arm64_override: 用于测试 macOS Rosetta 2 穿透逻辑的布尔覆盖。
        ram_mb_override: 用于测试小内存自适应 JVM 参数的内存容量覆盖。

    Returns:
        标准化的平台与硬件信息对象。

    Raises:
        CodeQualityMcpError: 当运行在不受支持的 32 位 ARM 或未知操作系统/架构时抛出。
    """
    raw_sys = (sys_platform_override or sys.platform).lower()
    raw_machine = (machine_override or platform.machine()).strip().lower()

    if raw_sys == "win32" and machine_override is None:
        wow64_arch = os.environ.get("PROCESSOR_ARCHITEW6432", "").strip().lower()
        if wow64_arch:
            raw_machine = wow64_arch

    os_name, arch = _resolve_os_and_arch(raw_sys, raw_machine, rosetta_arm64_override)

    is_musl = (
        _detect_linux_musl() if os_name == "linux" and sys_platform_override is None else False
    )
    ram_mb = ram_mb_override if ram_mb_override is not None else _detect_total_ram_mb(raw_sys)
    return PlatformInfo(
        os_name=os_name,
        arch=arch,
        platform_key=f"{os_name}-{arch}",
        total_ram_mb=ram_mb,
        is_musl=is_musl,
    )
