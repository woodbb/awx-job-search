"""A small, safer drop-in replacement for cachelib's FileSystemCache.

Flask-Session's filesystem backend (used for SESSION_TYPE="filesystem") is
backed by ``cachelib.file.FileSystemCache``. Its ``set()`` writes the new
session file, renames it into place, and then calls ``Path(filename).stat()``
on the target path just to report a byte count. Because
``SESSION_REFRESH_EACH_REQUEST`` is enabled (so an actively-polling user's
sliding session timeout keeps extending), *every* request re-saves the
session file, including concurrent requests for the same browser session
(e.g. the search-status polling loop firing while another tab logs out, or
several requests racing during a page load). If a concurrent request for the
same session deletes that file (logout) in the brief window between this
call's own rename and its follow-up ``stat()``, cachelib raises a
FileNotFoundError, logs a scary "Exception raised while handling cache file"
warning, and reports the write as failed -- even though the write itself
fully succeeded moments earlier.

SafeFileSystemCache avoids the problem entirely by getting the byte count
from the file handle *before* the rename (while we still know for certain it
was written successfully), instead of re-touching the filesystem afterward.
"""

import logging
import os
import struct
import tempfile

from cachelib.file import FileSystemCache


class SafeFileSystemCache(FileSystemCache):
    """FileSystemCache with a race-free ``set()``.

    Functionally identical to the upstream implementation, minus the
    TOCTOU-prone ``stat()`` call after the rename (see module docstring).
    """

    def set(self, key, value, timeout=None, mgmt_element=False):
        if mgmt_element:
            timeout = 0
        else:
            self._prune()

        timeout = self._normalize_timeout(timeout)
        filename = self._get_filename(key)
        overwrite = os.path.isfile(filename)

        try:
            fd, tmp = tempfile.mkstemp(suffix=self._fs_transaction_suffix, dir=self._path)
            with os.fdopen(fd, "wb") as f:
                f.write(struct.pack("I", timeout))
                self.serializer.dump(value, f)
                # Capture the size while the handle is still open, rather
                # than re-stat()-ing the renamed target afterward -- that's
                # one of the racy steps this override exists to remove.
                fsize = f.tell()

            self._run_safely(os.replace, tmp, filename)
            try:
                self._run_safely(os.chmod, filename, self._mode)
            except FileNotFoundError:
                # Another concurrent request for this same session key
                # (e.g. an overlapping logout) deleted the file in the
                # brief window between our rename and this chmod. Our
                # write already completed successfully -- whichever
                # operation "wins" from here is a legitimate outcome, not
                # an error, so there's nothing to warn about.
                pass
        except OSError:
            logging.warning(
                "Exception raised while handling cache file '%s'",
                filename,
                exc_info=True,
            )
            return False
        else:
            if not overwrite and not mgmt_element:
                self._update_count(delta=1)
            return fsize > 0
