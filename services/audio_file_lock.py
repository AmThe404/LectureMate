"""Cross-process exclusion for independently transcribed audio files."""

import errno
import os
from contextlib import contextmanager
from pathlib import Path
from threading import Event


@contextmanager
def audio_file_lock(path, *, blocking=True):
    # Keep this sidecar for the lifetime of the audio directory. Unlinking a
    # lock file while another process holds it would split the lock domain.
    target = Path(path)
    sidecar = target.with_name(f".{target.name}.cleanup.lock")
    if sidecar.is_symlink():
        raise OSError("音频锁路径无效")
    descriptor = os.open(sidecar, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            while True:
                try:
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not blocking:
                        break
                    Event().wait(0.05)
        else:
            import fcntl

            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                locked = True
            except BlockingIOError:
                if blocking:
                    raise
        yield locked
    finally:
        if locked:
            if os.name == "nt":
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
