"""Shared write discipline for episode metadata in the service process."""

import os
from pathlib import Path
from secrets import token_hex
import stat
from threading import RLock


# Hold across the entire read, merge and replace (or age check and unlink).
description_lock = RLock()


def replace_description(path, payload, *, modified=None):
    """Publish complete XML under the caller's description_lock."""
    path = Path(path)
    try:
        previous = path.stat()
    except FileNotFoundError:
        previous = None

    # Create beside the destination for atomic replacement, using the usual
    # umask for brand new feed entries. Scanners only look for *.desc.
    temporary = path.with_name(f".{path.name}.{token_hex(8)}.tmp")
    stream = temporary.open("xb")
    try:
        with stream:
            fd = stream.fileno()
            if previous is not None:
                os.fchown(fd, previous.st_uid, previous.st_gid)
                os.fchmod(fd, stat.S_IMODE(previous.st_mode))
            stream.write(payload)
            stream.flush()
            if modified is not None:
                os.utime(fd, (modified, modified))
            elif previous is not None:
                os.utime(fd, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            os.fsync(fd)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
