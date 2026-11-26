# SPDX-License-Identifier: AGPL-3.0-only
"""Typed boundary to the reviewed TOTP primitive; no upstream device models."""

import base64
import re
from io import BytesIO
from typing import Protocol, cast
from urllib.parse import quote, urlencode

import segno
from django_otp.oath import TOTP  # type: ignore[import-untyped]


class ClockCode(Protocol):
    time: float

    def verify(self, token: int, tolerance: int, min_t: int) -> bool: ...
    def t(self) -> int: ...


def accepted_counter(secret: str, code: str, *, now: float, last: int) -> int | None:
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    clock = cast(ClockCode, TOTP(bytes.fromhex(secret), step=30, digits=6))
    clock.time = now
    return clock.t() if clock.verify(int(code), tolerance=1, min_t=last + 1) else None


def enrollment_uri(secret: str, *, organization: str, member_id: int) -> str:
    """The `otpauth://` address an authenticator app takes, from the QR code or
    from a link on the same phone."""
    key = base64.b32encode(bytes.fromhex(secret)).decode().rstrip("=")
    # No email or person's name in the authenticator account label.
    issuer = "RandiRandi · " + organization
    uri = "otpauth://totp/" + quote(f"{issuer}:administrator {member_id}", safe="")
    return (
        uri
        + "?"
        + urlencode({"secret": key, "issuer": issuer, "digits": 6, "period": 30})
    )


def enrollment(secret: str, *, organization: str, member_id: int) -> tuple[str, bytes]:
    """The setup key in groups of four, as a person types it, and the QR code."""
    key = base64.b32encode(bytes.fromhex(secret)).decode().rstrip("=")
    uri = enrollment_uri(secret, organization=organization, member_id=member_id)
    output = BytesIO()
    segno.make_qr(uri).save(
        output, kind="svg", scale=4, xmldecl=False, light="#ffffff", dark="#000000"
    )
    grouped = " ".join(key[start : start + 4] for start in range(0, len(key), 4))
    return grouped, output.getvalue()
