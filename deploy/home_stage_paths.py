"""Track exclusive staging entries through publication or cleanup."""

import os
import stat

from .home_evidence import checked, require


def remember(path, owned, info=None):
    if info is None:
        info = path.lstat()
    owned[path] = (info.st_dev, info.st_ino, info.st_mode)


def verify_owned(owned):
    device = next(iter(owned.values()))[0]
    for path, key in owned.items():
        info = path.lstat()
        require(
            (info.st_dev, info.st_ino, info.st_mode) == key and info.st_dev == device
        )
        directory = stat.S_ISDIR(info.st_mode)
        checked(path, directory)
        if os.name == "posix":
            require(info.st_uid == os.getuid())
            require(stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600))
        if directory:
            require(all(child in owned for child in path.iterdir()))


def cleanup(owned):
    verify_owned(owned)
    for path, (_, _, mode) in reversed(owned.items()):
        if stat.S_ISDIR(mode):
            path.rmdir()
        else:
            path.unlink()
