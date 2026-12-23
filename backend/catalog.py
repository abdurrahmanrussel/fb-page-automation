"""
Product catalogue for AI replies.

Reads a public CSV (a Meta catalog export: id, title, description,
availability, condition, price, link, image_link, brand, inventory) and turns
it into a short product list the AI uses to answer price, stock and link
questions exactly. Only title, price, stock and link go in, so all ~100
products fit in one prompt; the AI points customers to the link for details.

Cached for CACHE_TTL. If a refresh fails, the last good copy is kept.
"""
from __future__ import annotations

import csv
import io
import logging
import re
import threading
import time

import requests

logger = logging.getLogger(__name__)

CACHE_TTL = 6 * 3600  # seconds
RETRY_AFTER = 300     # after a failed fetch, wait this long before trying again

_lock = threading.Lock()
_cache: dict[str, tuple[float, str]] = {}  # url -> (next refresh time, context text)


def _price(raw: str) -> str:
    """'142.00 BDT' -> '৳142'."""
    m = re.search(r"\d+(?:\.\d+)?", raw or "")
    if not m:
        return ""
    value = float(m.group())
    return f"৳{int(value) if value.is_integer() else value}"


def _in_stock(row: dict) -> bool:
    if (row.get("availability") or "").strip().lower() != "in stock":
        return False
    inventory = (row.get("inventory") or "").strip()
    return not inventory.isdigit() or int(inventory) > 0


def _format(csv_text: str) -> str:
    lines = []
    for row in csv.DictReader(io.StringIO(csv_text)):
        title = (row.get("title") or "").strip()
        if not title:
            continue
        stock = "স্টকে আছে" if _in_stock(row) else "স্টক নেই"
        parts = [title, _price(row.get("price", "")), stock, (row.get("link") or "").strip()]
        lines.append("- " + " | ".join(p for p in parts if p))
    if not lines:
        return ""
    return (
        "আমাদের পণ্যের তালিকা (নাম | দাম | স্টক | লিংক)। দাম, স্টক আর লিংক শুধু এই "
        "তালিকা থেকে দেবে, হুবহু। গ্রাহক বাংলায় নাম লিখলে (যেমন ধনেপাতা, টমেটো) "
        "তালিকার ইংরেজি নামের সাথে মিলিয়ে নেবে। যে পণ্য তালিকায় নেই, সেটা আছে বলবে "
        "না; বলবে এখন নেই, বিস্তারিত জানতে কল করুন। বিস্তারিত বা অর্ডারের জন্য "
        "পণ্যের লিংক দেবে।\n" + "\n".join(lines)
    )


def catalog_context(url: str) -> str:
    """The product list as AI context, or "" if there is none."""
    if not url:
        return ""
    now = time.time()
    with _lock:
        next_refresh, text = _cache.get(url, (0.0, ""))
        if now < next_refresh:
            return text
        # Claim the refresh so parallel replies don't all fetch at once.
        _cache[url] = (now + RETRY_AFTER, text)
    try:
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        resp.encoding = "utf-8-sig"
        fresh = _format(resp.text)
        if not fresh:
            raise ValueError("no products in the CSV")
        with _lock:
            _cache[url] = (now + CACHE_TTL, fresh)
        logger.info("Product catalogue loaded: %d products.", fresh.count("\n- "))
        return fresh
    except Exception as e:
        logger.warning("Product catalogue refresh failed (%s); keeping the last copy.", e)
        return text
