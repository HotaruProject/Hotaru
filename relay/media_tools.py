"""Resolve the FFmpeg tools made available to Linux module sandboxes."""

import os
import shutil
import stat
from pathlib import Path

MEDIA_BIN = "/opt/hotaru-media"
_NAMES = ("ffmpeg", "ffprobe")


def media_tools() -> dict[str, str]:
    system = {
        name: path
        for name in _NAMES
        if (path := shutil.which(name, path="/usr/bin:/bin"))
    }
    if len(system) == len(_NAMES):
        return {f"/usr/bin/{name}": path for name, path in system.items()}

    directory = Path(MEDIA_BIN)
    paths = [directory / name for name in _NAMES]
    try:
        for directory_entry in (directory, *directory.parents):
            info = directory_entry.lstat()
            if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
                return {}
        for path in paths:
            info = path.lstat()
            if (info.st_uid != 0 or info.st_mode & 0o7022
                    or not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK)):
                return {}
    except OSError:
        return {}
    return {str(path): str(path) for path in paths}
