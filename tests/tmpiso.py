"""Shared tempdir isolation: point tempfile (tempfile.tempdir and TMPDIR, so child processes follow) at one fresh folder
and remove that folder at process exit, also when tests fail. One helper for pytest's session fixture and for test files
that run as plain scripts without pytest."""
import atexit
import os
import shutil
import tempfile


def isolate(prefix="swarm-t-", dir=None, remove=True):
    """One fresh folder under dir (default /tmp, short path for unix sockets); tempfile.tempdir and TMPDIR/TEMP/TMP point at it.
    Returns the folder path. With remove=True the folder is removed at process exit even when tests fail."""
    d = tempfile.mkdtemp(prefix=prefix, dir=dir)
    os.environ["TMPDIR"] = os.environ["TEMP"] = os.environ["TMP"] = d
    tempfile.tempdir = d
    if remove:
        atexit.register(shutil.rmtree, d, True)
    return str(d)
