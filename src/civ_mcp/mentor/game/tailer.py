"""Incremental reading of growing log files.

Each poll reads only the bytes appended since the last one and returns
complete lines. A file that shrinks or is recreated (``Lua.log`` is rewritten
on every game launch) is read again from the start.
"""

from __future__ import annotations

import os
from pathlib import Path

MAX_READ_BYTES = 4 * 1024 * 1024


class FileTailer:
    def __init__(
        self, path: Path, *, start_at_end: bool = False, encoding: str = "utf-8"
    ):
        self.path = Path(path)
        self.encoding = encoding
        self.start_at_end = start_at_end
        self._offset: int | None = None
        self._identity: tuple[int, int] | None = None
        self._partial = b""
        self.resets = 0
        self.last_size = 0

    def _reset(self, offset: int = 0) -> None:
        self._offset = offset
        self._partial = b""

    def poll(self) -> list[str]:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            if self._offset is not None:
                self.resets += 1
            self._offset = None
            self._identity = None
            self._partial = b""
            return []
        identity = (st.st_dev, st.st_ino)
        self.last_size = st.st_size
        if self._offset is None:
            self._identity = identity
            self._reset(st.st_size if self.start_at_end else 0)
        elif identity != self._identity or st.st_size < self._offset:
            # Recreated or truncated: start over.
            self._identity = identity
            self.resets += 1
            self._reset(0)
        assert self._offset is not None
        if st.st_size == self._offset:
            return []
        to_read = min(st.st_size - self._offset, MAX_READ_BYTES)
        with open(self.path, "rb") as fh:
            fh.seek(self._offset)
            data = fh.read(to_read)
        self._offset += len(data)
        data = self._partial + data
        parts = data.split(b"\n")
        self._partial = parts.pop()
        return [p.rstrip(b"\r").decode(self.encoding, errors="replace") for p in parts]

    @property
    def offset(self) -> int | None:
        return self._offset

    @property
    def caught_up(self) -> bool:
        """True once everything written so far has been read (or the file is absent)."""
        return self._offset is None or self._offset >= self.last_size
