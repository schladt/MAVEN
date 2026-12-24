"""Native process identity for Herdr observers."""
import ctypes
import os
import subprocess
import sys


def require(ok, message='Cannot verify the native process. Inspect its terminal without replaying the launch.'):
    if not ok:
        raise ValueError(message)


def _fields(pid, names):
    require(type(pid) is int and pid > 1)
    # POSIX permits a comma inside a custom heading. GNU and BSD ps can
    # therefore parse one comma-separated -o differently; give each its own.
    fields = [part for name in names.split(',') for part in ('-o', name)]
    result = subprocess.run(['ps', '-p', str(pid), *fields], capture_output=True, text=True,
                            env={'PATH': os.defpath, 'LC_ALL': 'C'}, timeout=2)
    require(not result.returncode and result.stdout.strip())
    return result.stdout.strip()


def parent(pid):
    return int(_fields(pid, 'ppid='))


def executable(pid):
    if sys.platform == 'darwin':
        path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
        require(ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidpath(pid, path, len(path)) > 0)
        return os.fsdecode(path.value)
    if sys.platform.startswith('linux'):
        link = f'/proc/{pid}/exe'
        path = os.readlink(link)
        # An atomic replacement unlinks the running image. Linux annotates
        # that path; don't strip a lookalike suffix from an actual filename.
        if path.endswith(' (deleted)') and os.stat(link).st_nlink == 0:
            return path.removesuffix(' (deleted)')
        return path
    raise ValueError('agy process proof requires macOS or Linux.')
