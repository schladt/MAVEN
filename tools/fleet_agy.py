"""Native Antigravity profile used by Fleet leaders and plain workers."""
import os
from pathlib import Path
import stat

from .fleet_agy_runtime import require


def _native_dir(path):
    st = path.lstat()
    require(path.is_absolute() and stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and not st.st_mode & 0o022, 'Use owner-controlled native agy directories without symlinks.')


def native_home():
    """Use the signed-in native HOME, not the Fleet seat name or the MAVEN installation."""
    home = Path.home()
    require(home.resolve(strict=True) == home, 'Use the canonical native agy HOME.')
    for path in (home, home/'.gemini', home/'.gemini/antigravity-cli'):
        _native_dir(path)
    return home


