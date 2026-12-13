"""Pluggable channel decoder registry."""

from __future__ import annotations

from typing import Dict, Tuple, Type

from .am import AMDecoder
from .base import BaseDecoder, DecoderContext
from .ble_decoder import BLEDecoder
from .cw import CWDecoder
from .dsb import DSBDecoder
from .drm import DRMDecoder
from .navtex import NAVTEXDecoder
from .nfm import NFMDecoder
from .psk import BpskDemodulator, normalize_constellation, rrc_taps
from .psk31 import PSK31Decoder
from .raw import RAWDecoder
from .rds import RdsDecoder
from .rtty import RTTYDecoder
from .sam import SAMDecoder
from .ssb import SSBDecoder
from .wfm import WFMDecoder
from .wifi_decoder import WiFiDecoder
from .wwv import WWVDecoder

DECODERS: Dict[str, Type[BaseDecoder]] = {}
MODES_LIST = []


def register_decoder(cls: Type[BaseDecoder]) -> Type[BaseDecoder]:
    for mode in cls.modes:
        key = mode.upper()
        DECODERS[key] = cls
        if key not in MODES_LIST:
            MODES_LIST.append(key)
    return cls


for _cls in (
    AMDecoder,
    SAMDecoder,
    DSBDecoder,
    SSBDecoder,
    CWDecoder,
    NFMDecoder,
    WFMDecoder,
    RAWDecoder,
    PSK31Decoder,
    RTTYDecoder,
    NAVTEXDecoder,
    WWVDecoder,
    DRMDecoder,
    BLEDecoder,
    WiFiDecoder,
):
    register_decoder(_cls)

MODES: Tuple[str, ...] = tuple(MODES_LIST)


def get_decoder_class(mode: str) -> Type[BaseDecoder]:
    key = (mode or "AM").upper()
    return DECODERS.get(key, AMDecoder)


def create_decoder(ctx: DecoderContext) -> BaseDecoder:
    cls = get_decoder_class(ctx.mode)
    return cls(ctx)


__all__ = [
    "AMDecoder",
    "BLEDecoder",
    "BaseDecoder",
    "BpskDemodulator",
    "CWDecoder",
    "DECODERS",
    "DRMDecoder",
    "DSBDecoder",
    "DecoderContext",
    "MODES",
    "NAVTEXDecoder",
    "NFMDecoder",
    "PSK31Decoder",
    "RAWDecoder",
    "RTTYDecoder",
    "RdsDecoder",
    "SAMDecoder",
    "SSBDecoder",
    "WFMDecoder",
    "WiFiDecoder",
    "WWVDecoder",
    "create_decoder",
    "get_decoder_class",
    "normalize_constellation",
    "register_decoder",
    "rrc_taps",
]
