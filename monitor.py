import html
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import requests

# ==========================================================
# EDIT ONLY THIS BOX (set 0 to ignore a combo completely)
# ==========================================================
COMBO_LIMITS_THB = {
    "standard": 26000,          # Drone + RC-N3 (no Fly More) -> 0 means skip
    "fmc_rcn3": 29000,      # Fly More Combo (RC-N3)
    "fmc_rc2": 36000,       # Fly More Combo (RC 2 screen remote)
    "fmc_plus_rc2": 40000,  # Fly More Combo Plus (RC 2)
    "unknown": 0,           # Skip if scraper cannot identify the combo
}

MIN_PRICE_THB = float(os.getenv("MIN_PRICE_THB", "10000"))
MIN_DROP_TO_REALERT_THB = float(os.getenv("MIN_DROP_TO_REALERT_THB", "200"))
# ==========================================================

COMBO_LABELS = {
    "standard": "Standard (RC-N3)",
    "fmc_rcn3": "Fly More Combo (RC-N3)",
    "fmc_rc2": "Fly More Combo (RC 2)",
    "fmc_plus_rc2": "Fly More Combo Plus (RC 2)",
    "unknown": "Unknown Mini 5 Pro Variant",
}

TARGET_SHOP_ID = "397148795"
TARGET_SHOP_SLUG = "dji_official_store"
TARGET_STORE_URL = f"[https://shopee.co.th/](https://shopee.co.th/){TARGET_SHOP_SLUG}"

APIFY_TOKEN = os.environ["APIFY_TOKEN"]
APIFY_ACTOR_ID = os.environ["APIFY_ACTOR_ID"]
APIFY_INPUT_JSON = os.environ["APIFY_INPUT_JSON"]

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

STATE_FILE = Path("seen_deals.json")

OFFICIAL_ACCESSORY_TERMS = (
    "intelligent flight battery",
    "battery", "แบต", "แบตเตอรี่",
    "nd filter", "filter", "ฟิล์ม",
    "two-way charging hub", "charging hub", "hub", "แท่นชาร์จ",
    "propeller", "ใบพัด",
    "bag", "case", "กระเป๋า", "เคส",
    "rc-n3 remote", "rc 2 remote", "controller only",
)


def parse_price_thb(raw_price: Any) -> float | None:
    if raw_price is None or raw_price == "":
        return None
    if isinstance(raw_price, (int, float)):
        value = float(raw_price)
    elif isinstance(raw_price, str):
        cleaned = re.sub(r"[^\d.]", "", raw_price.replace(",", ""))
        if not cleaned:
            return None
        value = float(cleaned)
    else:
        return None

    if value <= 0:
        return None
    if value >= 10_000_000:
        value = value / 100_000.0
    return round(value, 2)


def _match_combo_text(text: str) -> str:
    has_fly_more = bool(re.search(r"(fly\s*more|\bfmc\b)", text))
    has_plus = bool(re.search(r"\bplus\b", text))
    has_rc2 = bool(re.search(r"\brc\s*-?\s*2\b", text))
    has_rcn3 = bool(re.search(r"\brc\s*-?\s*n\s*3\b", text))
    has_standard = bool(re.search(r"(standard|รุ่นมาตรฐาน)", text))

    if has_fly_more and has_plus:
        return "fmc_plus_rc2"
    if has_fly_more and has_rc2:
        return "fmc_rc2"
    if has_fly_more and has_rcn3:
        return "fmc_rcn3"
    if has_standard and not has_fly_more:
        return "standard"
    if has_rcn3 and not has_fly_more:
        return "standard"
    return "unknown"


def classify_combo(title: str, variant: str) -> str:
    variant_lower = variant.lower().strip()
    title_lower = title.lower().strip()

    if variant_lower:
        direct = _match_combo_text(variant_lower)
        if direct != "unknown":
            return direct
        return _match_combo_text(f"{variant_lower} {title_lower}")

    return _match_combo_text(title_lower)


def is_dji_official_store(shop_id: str, shop_username: str, url: str) -> bool:
    url_lower = url.lower()
    user_lower = shop_username.lower()
    return (
        shop_id == TARGET_SHOP_ID
        or f"i.{TARGET_SHOP_ID}." in url_lower
        or f"/product/{TARGET_SHOP_ID}/" in url_lower
        or TARGET_SHOP_SLUG in url_lower
        or user_lower == TARGET_SHOP_SLUG
    )


def unwrap_item_payload(raw: dict[str, Any]) -> tuple[dict[str, Any], str, str, str, str]:
    nested = raw.get("data", {}).get("data") if isinstance(raw.get("data"), dict) else None
    core = nested.get("item") if isinstance(nested, dict) and isinstance(nested.get("item"), dict) else raw
    shop_detailed = nested.get("shop_detailed", {}) if isinstance(nested, dict) else {}

    shop_id = str(
        raw.get("shopId")
        or core.get("shopid")
        or core.get("shop_id")
        or shop_detailed.get("shopid")
        or core.get("item_basic", {}).get("shopid")
        or ""
    ).strip()

    item_id = str(
        raw.get("itemId")
        or core.get("itemid")
        or core.get("item_id")
        or core.get("id")
        or core.get("item_basic", {}).get("itemid")
        or ""
    ).strip()

    shop_username = str(
        core.get("shop_username")
        or core.get("shopUsername")
        or shop_detailed.get("username")
        or core.get("shop_name")
        or core.get("shopName")
        or ""
    ).strip()

    url = str(
        raw.get("canonicalUrl")
        or raw.get("url")
        or core.get("url")
        or core.get("link")
        or core.get("product_url")
        or core.get("productUrl")
        or ""
    ).strip()

    if not url and shop_id and item_id:
        url = f"[https://shopee.co.th/product/](https://shopee.co.th/product/){shop_id}/{item_id}"

    return core, shop_id, item_id, shop_username, url


def expand_item_candidates(raw: dict[str, Any]) -> list[dict[str, Any]]:
    if raw.get("_mock") is True:
        print("WARNING: Skipping mock/sample record returned by Apify Actor.")
        return []

    core, shop_id, item_id, shop_username, url = unwrap_item_payload(raw)
    title = str(
        core.get("name")
        or core.get("title")
        or core.get("item_name")
        or core.get("item_basic", {}).get("name")
        or ""
    ).strip()
    if not title:
        return []

    if not is_dji_official_store(shop_id, shop_username, url):
        return []

    models = (
        core.get("models")
        or core.get("variations")
        or core.get("variants")
        or core.get("item_basic", {}).get("models")
        or []
    )
    candidates: list[dict[str, Any]] = []
    saw_null_model_price
