"""Pagination for the Shift OS API.

DRF's CursorPagination defaults to ordering by "created", a field none of these
models has, so every list endpoint raised FieldError before this existed.
"""
from __future__ import annotations

from rest_framework.pagination import CursorPagination


class TimestampCursorPagination(CursorPagination):
    ordering = "-created_at"
    page_size_query_param = "page_size"
    max_page_size = 200
