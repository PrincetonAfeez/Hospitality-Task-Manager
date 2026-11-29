"""Curated checklist packs for self-serve activation.

Picked at signup so a trial reaches a working first closeout without building
checklists from scratch.
"""
from __future__ import annotations

from .enums import EvidenceKind, TaskPhase

INDUSTRY_PACKS = {
    "full_service": {
        "label": "Full-service restaurant",
        "shift_name": "Dinner Service",
        "items": [
            (TaskPhase.OPENING, "Turn on equipment", 0, [], False),
            (TaskPhase.OPENING, "Stock the bar", 10, [], True),
            (TaskPhase.OPENING, "Temperature-check coolers", 15, [EvidenceKind.TEMPERATURE], True),
            (TaskPhase.OPENING, "Brief the floor on 86s", 20, [EvidenceKind.TEXT], False),
            (TaskPhase.CLOSING, "Count the drawer", 420, [EvidenceKind.TEXT], True),
            (TaskPhase.CLOSING, "Sanitise cutting boards", 430, [EvidenceKind.PHOTO], True),
            (TaskPhase.CLOSING, "Lock up", 450, [], True),
        ],
    },
    "bar": {
        "label": "Bar / nightlife",
        "shift_name": "Service",
        "items": [
            (TaskPhase.OPENING, "Ice wells filled", 0, [], True),
            (TaskPhase.OPENING, "Garnish mise ready", 10, [EvidenceKind.PHOTO], False),
            (TaskPhase.OPENING, "Cooler temps logged", 15, [EvidenceKind.TEMPERATURE], True),
            (TaskPhase.OPENING, "POS float counted", 20, [EvidenceKind.TEXT], True),
            (TaskPhase.CLOSING, "Spill mats pulled & cleaned", 400, [EvidenceKind.PHOTO], True),
            (TaskPhase.CLOSING, "Bottle inventory spot-check", 420, [EvidenceKind.TEXT], False),
            (TaskPhase.CLOSING, "Safe drop + lock", 440, [EvidenceKind.TEXT], True),
        ],
    },
    "qsr": {
        "label": "QSR / fast casual",
        "shift_name": "Peak Service",
        "items": [
            (TaskPhase.OPENING, "Fryer oil check", 0, [EvidenceKind.TEMPERATURE], True),
            (TaskPhase.OPENING, "Line set / mise", 10, [EvidenceKind.PHOTO], True),
            (TaskPhase.OPENING, "Restrooms stocked", 15, [], False),
            (TaskPhase.CLOSING, "Hood filters wiped", 400, [EvidenceKind.PHOTO], True),
            (TaskPhase.CLOSING, "Cash reconciliation", 420, [EvidenceKind.TEXT], True),
            (TaskPhase.CLOSING, "Alarm armed", 440, [], True),
        ],
    },
    "cafe": {
        "label": "Café / coffee",
        "shift_name": "Daypart",
        "items": [
            (TaskPhase.OPENING, "Espresso dial-in", 0, [EvidenceKind.TEXT], True),
            (TaskPhase.OPENING, "Pastry case set", 10, [EvidenceKind.PHOTO], False),
            (TaskPhase.OPENING, "Milk fridge temp", 15, [EvidenceKind.TEMPERATURE], True),
            (TaskPhase.CLOSING, "Machine backflush", 400, [], True),
            (TaskPhase.CLOSING, "Close till", 420, [EvidenceKind.TEXT], True),
        ],
    },
    "default": {
        "label": "General hospitality",
        "shift_name": "Dinner Service",
        "items": [
            (TaskPhase.OPENING, "Turn on equipment", 0, [], False),
            (TaskPhase.OPENING, "Stock the bar", 10, [], True),
            (TaskPhase.OPENING, "Temperature-check coolers", 15, [EvidenceKind.TEMPERATURE], True),
            (TaskPhase.CLOSING, "Count the drawer", 420, [EvidenceKind.TEXT], True),
            (TaskPhase.CLOSING, "Lock up", 450, [], True),
        ],
    },
}


def pack_choices():
    return [(key, pack["label"]) for key, pack in INDUSTRY_PACKS.items() if key != "default"]


def resolve_pack(pack_id: str | None) -> dict:
    key = (pack_id or "default").strip().lower()
    return INDUSTRY_PACKS.get(key) or INDUSTRY_PACKS["default"]
