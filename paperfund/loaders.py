"""JSON file loaders for offline fixtures and operator inputs."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .model import IndustryMapping, Limits


def load_json(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_mapping(path: str | Path) -> IndustryMapping:
    d = load_json(path)
    return IndustryMapping(
        period=d["period"],
        version=d["version"],
        asset_category=dict(d["asset_category"]),
        category_name=dict(d.get("category_name", {})),
    )


def load_limits(path: str | Path) -> Limits:
    d = load_json(path)
    caps = {k: (None if v is None else str(v)) for k, v in d.get("caps", {}).items()}
    return Limits(caps=caps)


def load_package(path: str | Path) -> dict[str, Any]:
    return load_json(path)
