"""Convert between stored archive IDs and the IDs shown to users."""

import os
import re


BASE36_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
MAX_ARCHIVE_ID = (1 << 63) - 1  # BSON signed integer limit


def encode_post_id(post_id: int) -> str:
    if not isinstance(post_id, int) or isinstance(post_id, bool) or post_id < 1:
        raise ValueError("A post ID must be a positive integer.")

    digits = []
    while post_id:
        post_id, remainder = divmod(post_id, 36)
        digits.append(BASE36_DIGITS[remainder])
    return "".join(reversed(digits))


def decode_post_id(value: str) -> int:
    value = value.strip()
    if re.fullmatch(r"[1-9A-Za-z][0-9A-Za-z]{0,12}", value):
        post_id = int(value, 36)
        if post_id <= MAX_ARCHIVE_ID:
            return post_id
    raise ValueError("Invalid base-36 post ID.")


def post_website_url(post_id: int) -> str:
    base_url = os.getenv("WEBSITE_URL", "").strip() or "https://tmcc.dev"
    return f"{base_url.rstrip('/')}/designs/{encode_post_id(post_id)}/"
