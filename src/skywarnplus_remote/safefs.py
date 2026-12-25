"""Descriptor-relative helpers that refuse to follow a symlink in the last path component."""

import errno
import os
import secrets

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_TEMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def open_dir(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> int:
    """Open a directory; fails with ELOOP/ENOTDIR when ``path`` is a symlink or not a directory."""
    return os.open(path, _DIR_FLAGS, dir_fd=dir_fd)


def is_refused_link(error: OSError) -> bool:
    """True when ``open`` failed because the last component was a symlink or not a directory."""
    return error.errno in (errno.ELOOP, errno.ENOTDIR)


def create_temp(dir_fd: int, prefix: str, mode: int = 0o600) -> tuple[int, str]:
    """Create a new, uniquely named file inside ``dir_fd``; returns ``(fd, name)``."""
    for _ in range(100):
        name = f"{prefix}{secrets.token_hex(8)}"
        try:
            return os.open(name, _TEMP_FLAGS, mode, dir_fd=dir_fd), name
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, "no unused temporary file name", prefix)


def unlink_quietly(name: str, dir_fd: int) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
