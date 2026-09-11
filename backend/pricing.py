"""
Live operator pricing sheet fetcher for the reseller tenants.

Reads a public Google Sheet (File > Share > Anyone with link) as CSV — no
API key/auth needed. One row, columns A-E = Robi, Airtel, Grameenphone,
Ryze, Banglalink, each cell a free-text block of that operator's current
offers. Cached briefly so a burst of comments/messages doesn't re-fetch
the sheet on every single reply.
"""
from __future__ import annotations

import csv
import io
import logging
import time

import requests

logger = logging.getLogger(__name__)

_CACHE_TTL = 300  # seconds
_cache: dict[str, tuple[float, dict]] = {}

_COLUMNS = ["robi", "airtel", "grameenphone", "ryze", "banglalink"]

# Bandwidth guard: the full 5-operator sheet is ~12-13KB of Bangla text.
# format_pricing_context() used to attach ALL of it to every single comment
# and inbox reply for the reseller tenants — including replies to comments
# that have nothing to do with pricing at all. These let the caller narrow
# it down: attach nothing when the message isn't pricing-related, and only
# the one operator's block when a specific operator is named (the common
# case), falling back to all 5 only when pricing-relevant but ambiguous.
_OPERATOR_TRIGGERS = {
    "grameenphone": ["gp", "gb", "গ্রামীণ", "grameen"],
    "banglalink": ["bl", "banglalink", "বাংলালিংক"],
    "robi": ["robi", "রবি"],
    "airtel": ["airtel", "এয়ারটেল"],
    "ryze": ["ryze", "রাইজ"],
}
_GENERIC_PRICING_WORDS = [
    "দাম", "price", "প্যাকেজ", "package", "অফার", "offer", "রিচার্জ",
    "recharge", "তালিকা", "list", "কত", "জিবি", "মিনিট", "mb", "min",
    "bkash", "বিকাশ", "নগদ", "nagad", "পেমেন্ট", "payment", "নাম্বার", "number",
]


def detect_operators(text: str) -> list[str]:
    """Which operator(s) a message names, if any. Cheap substring match —
    good enough to decide what to attach, not meant to replace the AI's own
    (more thorough) operator-recognition rules in the prompt itself."""
    if not text:
        return []
    t = text.lower()
    return [op for op, kws in _OPERATOR_TRIGGERS.items() if any(kw in t for kw in kws)]


def is_pricing_relevant(text: str) -> bool:
    if not text:
        return False
    t = text.lower()
    if detect_operators(text):
        return True
    return any(kw in t for kw in _GENERIC_PRICING_WORDS)


def _sheet_id(url: str) -> str:
    # https://docs.google.com/spreadsheets/d/<ID>/edit?...
    return url.split("/d/")[1].split("/")[0]


def fetch_pricing(sheet_url: str) -> dict:
    """Returns {operator: raw_text_block}. Cached for _CACHE_TTL seconds."""
    now = time.time()
    cached = _cache.get(sheet_url)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    csv_url = f"https://docs.google.com/spreadsheets/d/{_sheet_id(sheet_url)}/export?format=csv&gid=0"
    try:
        resp = requests.get(csv_url, timeout=15)
        resp.raise_for_status()
        resp.encoding = "utf-8"
        reader = csv.reader(io.StringIO(resp.text))
        row = next(reader)
        data = {col: row[i].strip() for i, col in enumerate(_COLUMNS) if i < len(row)}
    except Exception as e:
        logger.error("Pricing sheet fetch failed: %s", e)
        if cached:
            return cached[1]  # serve stale data rather than nothing
        return {}

    _cache[sheet_url] = (now, data)
    return data


def format_pricing_context(sheet_url: str, operators: list[str] | None = None) -> str:
    """Formats the live sheet into a system-message block for the AI.

    `operators`, when given, limits the block to just those operators —
    the common case is a customer naming one operator, so there's no
    reason to ship the other four's data on every reply. None/empty means
    include all five (generic pricing question, operator not identified).
    """
    data = fetch_pricing(sheet_url)
    if not data:
        return ""
    labels = {
        "robi": "Robi",
        "airtel": "Airtel",
        "grameenphone": "Grameenphone (GP)",
        "ryze": "Ryze",
        "banglalink": "Banglalink",
    }
    keys = operators if operators else labels.keys()
    parts = ["📋 আজকের লাইভ দামের তালিকা (শুধু এই তথ্য ব্যবহার করবে, নিজে থেকে দাম বানাবে না):"]
    for key in keys:
        text = data.get(key, "")
        if text:
            parts.append(f"\n--- {labels[key]} ---\n{text}")
    return "\n".join(parts)
