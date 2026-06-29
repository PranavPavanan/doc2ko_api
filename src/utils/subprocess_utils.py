"""
Utility functions for subprocess calls with console window hiding on Windows.
Prevents CMD windows from flashing when calling external tools.
"""
import subprocess
import sys


def get_subprocess_startup_info():
    """
    Get STARTUPINFO for Windows to hide console windows.
    Returns None on non-Windows platforms.
    """
    if sys.platform == "win32":
        try:
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            return startupinfo
        except Exception:
            # Fallback if STARTUPINFO fails on some Windows versions
            return None
    return None


def get_subprocess_creation_flags():
    """
    Get creation flags for subprocess on Windows to prevent console windows.
    Returns 0 on non-Windows platforms.
    """
    if sys.platform == "win32":
        # Use CREATE_NO_WINDOW flag (available in Python 3.7+)
        return subprocess.CREATE_NO_WINDOW if hasattr(subprocess, 'CREATE_NO_WINDOW') else 0x08000000
    return 0


def run_hidden(*args, **kwargs):
    """
    Wrapper for subprocess.run that automatically hides console windows on Windows.
    
    Usage:
        run_hidden(['ffmpeg', '-i', 'input.mp4', 'output.mp4'], check=True)
    """
    if sys.platform == "win32":
        try:
            # Add startupinfo and creationflags if not already specified
            if 'startupinfo' not in kwargs:
                kwargs['startupinfo'] = get_subprocess_startup_info()
            if 'creationflags' not in kwargs:
                kwargs['creationflags'] = get_subprocess_creation_flags()
        except Exception:
            # Silently fall back to normal subprocess.run on error
            pass
    
    return subprocess.run(*args, **kwargs)


def Popen_hidden(*args, **kwargs):
    """
    Wrapper for subprocess.Popen that automatically hides console windows on Windows.
    
    Usage:
        proc = Popen_hidden(['mmdc', '-i', 'input.mmd', '-o', 'output.png'])
    """
    if sys.platform == "win32":
        try:
            # Add startupinfo and creationflags if not already specified
            if 'startupinfo' not in kwargs:
                kwargs['startupinfo'] = get_subprocess_startup_info()
            if 'creationflags' not in kwargs:
                # Preserve existing creationflags if any (like CREATE_NEW_PROCESS_GROUP)
                existing_flags = kwargs.get('creationflags', 0)
                kwargs['creationflags'] = existing_flags | get_subprocess_creation_flags()
        except Exception:
            # Silently fall back to normal subprocess.Popen on error
            pass
    
    return subprocess.Popen(*args, **kwargs)
