"""Diagnostic helper to identify which process holds a file handle."""
import subprocess
import os
from pathlib import Path

try:
    import psutil
    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False


def who_locks_file(path: str) -> str:
    """Identify which process holds a handle to the given file."""
    info = []
    
    # A) Sysinternals handle64 (authoritative) - reduced timeout
    for exe in ("handle64.exe", "handle.exe", str(Path("tools/handle64.exe").resolve())):
        try:
            out = subprocess.run(
                [exe, "-nobanner", "-accepteula", path],
                capture_output=True, text=True, timeout=3,
            )
            if out.returncode == 0 or out.stdout:
                info.append(f"[handle] {exe}:\n{out.stdout.strip()}")
                break
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired as e:
            info.append(f"[handle] {exe} timed out")
    
    # B) psutil fallback: scan all processes' open files
    if _HAS_PSUTIL:
        target = os.path.normcase(os.path.abspath(path))
        holders = []
        for proc in psutil.process_iter(["name", "pid"]):
            try:
                for of in proc.open_files():
                    if os.path.normcase(os.path.abspath(of.path)) == target:
                        holders.append(f"{proc.info['name']}(pid={proc.info['pid']})")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        info.append(f"[psutil] holders: {holders or 'NONE FOUND'}")
        
        # C) Our own process
        me = psutil.Process()
        info.append(f"[self] current pid={os.getpid()}, name={me.name()}")
    else:
        info.append("[psutil] not available")
    
    return "\n".join(info)


def dump_our_open_handles(run_dir_marker: str = ".doc2ko_runs") -> list[str]:
    """Return list of files our process has open in the run directory."""
    if not _HAS_PSUTIL:
        return ["[psutil not available]"]
    try:
        me = psutil.Process()
        return [of.path for of in me.open_files() if run_dir_marker in of.path]
    except Exception as e:
        return [f"[error: {e}]"]
