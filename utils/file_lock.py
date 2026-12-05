"""Exclusive process locks on sidecar files, released when the descriptor closes."""
import os

if os.name != 'nt':
    from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
else:
    import errno
    import msvcrt
    import time

    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    def flock(file, operation):
        if operation not in (LOCK_EX, LOCK_EX | LOCK_NB, LOCK_UN):
            raise ValueError('Unsupported file lock operation')
        fd = file if isinstance(file, int) else file.fileno()
        offset = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            # Windows permits locking beyond EOF, including on a new, empty file.
            os.lseek(fd, 0, os.SEEK_SET)
            if operation == LOCK_UN:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                return
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    return
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if operation & LOCK_NB:
                        raise BlockingIOError(errno.EWOULDBLOCK, 'File lock is held') from exc
                    time.sleep(0.1)
        finally:
            os.lseek(fd, offset, os.SEEK_SET)
