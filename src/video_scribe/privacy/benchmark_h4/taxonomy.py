"""Taxonomy, split names, gate identifiers and shared violation records."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class SplitName(StrEnum):
    DEV_SYNTH = "dev_synth"
    TUNING_LOCAL = "tuning_local"
    HOLDOUT_EVAL = "holdout_eval"


class Modality(StrEnum):
    DOCUMENT = "document"
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    MIXED = "mixed"
    NEGATIVE = "negative"
    SIGNAL = "signal"
    RESTRICTED = "restricted"
    H7 = "h7"


class Language(StrEnum):
    ZH = "zh"
    EN = "en"
    JA = "ja"
    KO = "ko"
    DE = "de"
    FR = "fr"
    ES = "es"


class RiskClass(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    RESTRICTED = "restricted"
    UNKNOWN = "unknown"


class TaskMode(StrEnum):
    A = "sanitized_media"
    B = "structured_only"
    C = "task_minimal"
    D = "local_only"


class PolicyOutcome(StrEnum):
    ALLOW = "ALLOW"
    REVIEW = "REVIEW"
    LOCAL_ONLY = "LOCAL_ONLY"
    BLOCK = "BLOCK"


class SourceKind(StrEnum):
    SELF_AUTHORED = "self_authored"
    PUBLIC_LICENSE = "public_license"
    AUTHORIZED_LOCAL = "authorized_local"


class Family(StrEnum):
    DOC_NAT = "H4-DOC-NAT"
    DOC_SCAN = "H4-DOC-SCAN"
    DOC_OFF = "H4-DOC-OFF"
    DOC_MAL = "H4-DOC-MAL"
    IMG_DIG = "H4-IMG-DIG"
    IMG_MOB = "H4-IMG-MOB"
    IMG_FMT = "H4-IMG-FMT"
    IMG_12MP = "H4-IMG-12MP"
    VID_SCROLL = "H4-VID-SCROLL"
    VID_FLIP = "H4-VID-FLIP"
    VID_OVER = "H4-VID-OVER"
    VID_LONG = "H4-VID-LONG"
    AUD = "H4-AUD"
    MIX = "H4-MIX"
    NEG = "H4-NEG"
    SIG_C2PA = "H4-SIG-C2PA"
    SIG_STEGO = "H4-SIG-STEGO"
    SIG_UNK = "H4-SIG-UNK"
    RESTRICT = "H4-RESTRICT"
    H7 = "H4-H7"


@dataclass(frozen=True)
class FamilySpec:
    """Frozen split-size targets from the H4-A design report."""

    family: Family
    modality: Modality
    tuning_groups: int
    tuning_units: int
    holdout_groups: int
    holdout_units: int


FAMILY_SPECS: dict[Family, FamilySpec] = {
    Family.DOC_NAT: FamilySpec(Family.DOC_NAT, Modality.DOCUMENT, 6, 56, 12, 144),
    Family.DOC_SCAN: FamilySpec(Family.DOC_SCAN, Modality.DOCUMENT, 4, 40, 10, 96),
    Family.DOC_OFF: FamilySpec(Family.DOC_OFF, Modality.DOCUMENT, 4, 36, 8, 80),
    Family.DOC_MAL: FamilySpec(Family.DOC_MAL, Modality.DOCUMENT, 3, 12, 5, 24),
    Family.IMG_DIG: FamilySpec(Family.IMG_DIG, Modality.IMAGE, 3, 12, 7, 42),
    Family.IMG_MOB: FamilySpec(Family.IMG_MOB, Modality.IMAGE, 3, 12, 7, 42),
    Family.IMG_FMT: FamilySpec(Family.IMG_FMT, Modality.IMAGE, 2, 8, 4, 20),
    Family.IMG_12MP: FamilySpec(Family.IMG_12MP, Modality.IMAGE, 2, 8, 4, 32),
    Family.VID_SCROLL: FamilySpec(Family.VID_SCROLL, Modality.VIDEO, 3, 12, 7, 28),
    Family.VID_FLIP: FamilySpec(Family.VID_FLIP, Modality.VIDEO, 3, 12, 5, 20),
    Family.VID_OVER: FamilySpec(Family.VID_OVER, Modality.VIDEO, 2, 8, 4, 16),
    Family.VID_LONG: FamilySpec(Family.VID_LONG, Modality.VIDEO, 3, 3, 9, 9),
    Family.AUD: FamilySpec(Family.AUD, Modality.AUDIO, 3, 12, 6, 30),
    Family.MIX: FamilySpec(Family.MIX, Modality.MIXED, 1, 4, 2, 8),
    Family.NEG: FamilySpec(Family.NEG, Modality.NEGATIVE, 3, 12, 5, 50),
    Family.SIG_C2PA: FamilySpec(Family.SIG_C2PA, Modality.SIGNAL, 1, 4, 3, 15),
    Family.SIG_STEGO: FamilySpec(Family.SIG_STEGO, Modality.SIGNAL, 1, 4, 2, 12),
    Family.SIG_UNK: FamilySpec(Family.SIG_UNK, Modality.SIGNAL, 1, 4, 2, 12),
    Family.RESTRICT: FamilySpec(Family.RESTRICT, Modality.RESTRICTED, 2, 6, 4, 12),
    Family.H7: FamilySpec(Family.H7, Modality.H7, 9, 9, 9, 9),
}


@dataclass(frozen=True)
class LeakageControl:
    code: str
    description: str


LEAKAGE_CONTROLS: tuple[LeakageControl, ...] = (
    LeakageControl("L1", "group key is disjoint across splits"),
    LeakageControl("L2", "file SHA-256 never appears in two splits"),
    LeakageControl("L3", "template family is never shared across splits"),
    LeakageControl("L4", "all pages or frames of one document share a split"),
    LeakageControl("L5", "64-bit pHash Hamming distance stays above the threshold"),
    LeakageControl("L6", "5-gram text Jaccard similarity stays below the threshold"),
    LeakageControl("L7", "real samples never enter dev_synth"),
    LeakageControl("L8", "holdout items have two annotators and an adjudicator"),
    LeakageControl("L9", "restricted items are local-only with a permission label"),
    LeakageControl("L10", "only fictional canaries are used"),
)

LEAKAGE_CONTROL_CODES: tuple[str, ...] = tuple(
    control.code for control in LEAKAGE_CONTROLS
)


@dataclass(frozen=True)
class Violation:
    """A structured validation failure shared by all validators."""

    code: str
    message: str
    item_id: str | None = None
    path: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.item_id is not None:
            payload["item_id"] = self.item_id
        if self.path is not None:
            payload["path"] = self.path
        if self.details:
            payload["details"] = dict(self.details)
        return payload
