from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path

from axora.extensions.environment.models import SystemProfile


def find_axora_root(start: Path | None = None) -> Path | None:
    """Return the nearest ancestor directory containing compose.yaml and Dockerfile."""
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "compose.yaml").is_file() and (candidate / "Dockerfile").is_file():
            return candidate
    return None


def _read_os_release() -> tuple[str, str]:
    try:
        release = platform.freedesktop_os_release()
        return release.get("NAME", platform.system()), release.get("VERSION_ID", "")
    except (OSError, AttributeError):
        return platform.system(), platform.release()


def _memory_mb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _is_containerized() -> bool:
    if os.path.exists("/.dockerenv"):
        return True
    if os.environ.get("container") in {"docker", "podman", "containerd"}:
        return True
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
        return any(
            marker in cgroup
            for marker in ("docker", "containerd", "kubepods", "libpod")
        )
    except OSError:
        return False


def detect_system(project_root: Path | None = None) -> SystemProfile:
    """Collect read-only facts about the host OS, resources and execution context."""
    root = project_root or find_axora_root()
    disk_path = root if root is not None else Path.cwd()
    try:
        disk_free_mb = shutil.disk_usage(disk_path).free // (1024 * 1024)
    except OSError:
        disk_free_mb = None

    os_name, os_version = _read_os_release()
    return SystemProfile(
        os_name=os_name,
        os_version=os_version,
        architecture=platform.machine(),
        cpu_count=os.cpu_count() or 0,
        memory_mb=_memory_mb(),
        disk_free_mb=disk_free_mb,
        containerized=_is_containerized(),
        project_root=root,
    )
