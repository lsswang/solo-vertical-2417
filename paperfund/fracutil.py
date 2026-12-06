"""Exact rational helpers and JSON codec for the paper fund look-through desk."""
from __future__ import annotations

import json
import re
from fractions import Fraction
from typing import Any

_FRAC_RE = re.compile(r"^-?\d+/\d+$")


def F(value: Any = 0) -> Fraction:
    """Coerce int/str/Fraction/Decimal-like to an exact Fraction.

    Strings may be ``"1/3"`` or decimal literals such as ``"0.5"``.
    Float input is avoided by callers; if ever passed it is bounded exactly.
    """
    if value is None:
        return Fraction(0)
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, str):
        s = value.strip()
        if _FRAC_RE.match(s):
            num, den = s.split("/")
            return Fraction(int(num), int(den))
        return Fraction(s)  # decimal string / integer string
    if isinstance(value, float):
        return Fraction(value).limit_denominator(10 ** 12)
    raise TypeError(f"cannot coerce {type(value)!r} to Fraction")


def fstr(f: Fraction) -> str:
    """Canonical exact rendering: ``3`` or ``1/3``."""
    f = F(f)
    return str(f.numerator) if f.denominator == 1 else f"{f.numerator}/{f.denominator}"


def fnum(f: Fraction, digits: int = 6) -> str:
    """Exact fraction plus a fixed-decimal approximation for human reports."""
    f = F(f)
    if f.denominator == 1:
        return f"{f.numerator}"
    q = f.numerator / f.denominator
    return f"{f.numerator}/{f.denominator} (~{q:.{digits}f})"


def yuan(f: Fraction, digits: int = 4) -> str:
    """Render an absolute yuan amount exactly with a decimal hint."""
    f = F(f)
    exact = fstr(f)
    if f.denominator == 1:
        return f"{f.numerator} 元"
    return f"{exact} 元 (~{float(f):.{digits}f})"


class FractionCodec:
    """JSON codec that preserves Fraction exactly as ``{"__f__": "1/3"}``."""

    TAG = "__f__"

    @staticmethod
    def default(obj: Any) -> Any:
        if isinstance(obj, Fraction):
            return {FractionCodec.TAG: fstr(obj)}
        if hasattr(obj, "to_dict"):
            return obj.to_dict()
        raise TypeError(f"not JSON serializable: {type(obj)!r}")

    @staticmethod
    def hook(obj: dict[str, Any]) -> Any:
        if set(obj.keys()) == {FractionCodec.TAG}:
            return F(obj[FractionCodec.TAG])
        return obj

    @classmethod
    def dumps(cls, obj: Any, *, indent: int | None = 2, sort_keys: bool = False) -> str:
        return json.dumps(
            obj,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=False,
            default=cls.default,
        )

    @classmethod
    def loads(cls, text: str) -> Any:
        return json.loads(text, object_hook=cls.hook)

    @classmethod
    def canonical_bytes(cls, obj: Any) -> bytes:
        return json.dumps(
            obj,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=cls.default,
        ).encode("utf-8")
