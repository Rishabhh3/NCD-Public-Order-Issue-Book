import re

PAN_PATTERN = r"^[A-Z]{5}[0-9]{4}[A-Z]$"
_PAN_RE = re.compile(PAN_PATTERN)


def is_valid_pan(pan: str) -> bool:
    return bool(_PAN_RE.match(pan))


def mask_pan(pan: str) -> str:
    """ABCDE1234F -> ABCXXXX34F (first 3 and last 3 kept)."""
    if len(pan) != 10:
        return "XXXXXXXXXX"
    return pan[:3] + "XXXX" + pan[-3:]
