"""Upload handlers that enforce EVIDENCE_MAX_BYTES regardless of Content-Length."""
from __future__ import annotations

from django.conf import settings
from django.core.files.uploadhandler import (
    MemoryFileUploadHandler,
    StopUpload,
    TemporaryFileUploadHandler,
)


def _max_bytes() -> int:
    return int(getattr(settings, "EVIDENCE_MAX_BYTES", 10 * 1024 * 1024)) + (1024 * 1024)


class SizeLimitedMemoryFileUploadHandler(MemoryFileUploadHandler):
    def receive_data_chunk(self, raw_data, start):
        if start + len(raw_data) > _max_bytes():
            raise StopUpload(connection_reset=True)
        return super().receive_data_chunk(raw_data, start)


class SizeLimitedTemporaryFileUploadHandler(TemporaryFileUploadHandler):
    def receive_data_chunk(self, raw_data, start):
        if start + len(raw_data) > _max_bytes():
            raise StopUpload(connection_reset=True)
        return super().receive_data_chunk(raw_data, start)
