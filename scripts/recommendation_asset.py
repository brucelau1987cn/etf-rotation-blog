#!/usr/bin/env python3
"""Package full recommendation bytes below the Pages asset limit."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

NAME = 'garden-recommendations.json'
PACKED_NAME = 'garden-recommendations.payload.gz'
MAX_ASSET_BYTES = 25 * 1024 * 1024


def package_recommendations(dist: Path, source: bytes | None = None) -> None:
    target = dist / 'data' / NAME
    if source is None:
        source = target.read_bytes()
    if not isinstance(json.loads(source), dict):
        raise ValueError('recommendations must be a JSON object')
    packed = gzip.compress(source, compresslevel=9, mtime=0)
    if len(packed) > MAX_ASSET_BYTES:
        raise ValueError('compressed recommendations exceed Pages asset limit')
    output = target.with_name(PACKED_NAME)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix('.tmp')
    try:
        temporary.write_bytes(packed)
        if gzip.decompress(temporary.read_bytes()) != source:
            raise ValueError('recommendation compression roundtrip differs')
        temporary.replace(output)
        target.unlink(missing_ok=True)
    finally:
        temporary.unlink(missing_ok=True)
