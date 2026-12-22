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
    "standard": 18000,          # Base "Mini 5 Pro" kit (฿25,690 usual) -> 0 means skip
    "fmc_rcn3": 27000,      # Fly More Combo (RC-N3)
    "fmc_rc2": 31000,       # Fly More Combo (RC 2 screen remote)
    "fmc_plus_rc2": 36000,  # Fly More Combo Plus (RC 2)
    "unknown": 19000,           # Skip if scraper cannot identify the combo
}

MIN_PRICE_THB = float(os.getenv("MIN_PRICE_THB", "10000"))
MIN_DROP_TO_REALERT_THB = float(os.getenv("MIN_DROP_TO_REALERT_THB", "200"))

# How long to wait for Apify before checking partial results and aborting (seconds).
# 480s = 8 minutes, leaving ~2 minutes inside GitHub Actions' 10-minute job timeout.
MAX_WAIT_SECS = int(os.getenv("APIFY_MAX_WAIT_SECS", "480"))
APIFY_RUN_TIMEOUT_SECS = int(os.getenv("APIFY_RUN_TIMEOUT_SECS", "510"))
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
TARGET_STORE_URL = f"https://shopee.co.th/{TARGET_SHOP_SLUG}"

STATE_FILE = Path("seen_deals.json")

ALWAYS_EXCLUDE_TERMS = (
    "battery only",
    "controller only",
    "remote only",
    "rc-n3 remote",
    "rc 2 remote",
    "box only",
    "กล่องเปล่า",
    "deposit",
    "มัดจำ",
    "rent",
    "rental",
    "เช่า",
)

OFFICIAL_ACCESSORY_TERMS = (
    "intelligent flight battery",
    "battery", "แบต", "แบตเตอรี่",
    "nd filter", "filter", "ฟิล์ม",
    "two-way charging hub", "charging hub", "hub", "แท่นชาร์จ",
    "propeller", "ใบพัด",
    "bag", "case", "กระเป๋า", "เคส",
)


def get_required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing or empty GitHub Secret: {name}")
    return value


def parse_price_thb(raw_price: Any) -> float | None:
    if raw_price is None or raw_price == "" or isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, (int, float)):
        value = float(raw_price)
    elif isinstance(raw_price, str):
        match = re.search(r"\d+(?:\.\d+)?", raw_price.replace(",", ""))
        if not match:
            return None
        value = float(match.group(0))
    else:
        return None

    if value <= 0:
        return None
    # Shopee's raw internal API returns prices scaled by 100,000
    if value >= 10_000_000:
        value = value / 100_000.0
    return round(value, 2)


def first_valid_price(*values: Any) -> float | None:
    for raw in values:
        parsed = parse_price_thb(raw)
        if parsed is not None:
            return parsed
    return None


def _match_combo_text(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text.lower()).strip()
    has_fly_more = bool(re.search(r"(fly\s*more|\bfmc\b)", normalized))
    has_plus = bool(re.search(r"\bplus\b", normalized))
    has_rc2 = bool(re.search(r"\brc\s*-?\s*2\b", normalized))
    has_rcn3 = bool(re.search(r"\brc\s*-?\s*n\s*3\b", normalized))
    has_standard = bool(re.search(r"(standard|รุ่นมาตรฐาน)", normalized))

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
    # DJI Official Store labels the base Standard kit button simply "Mini 5 Pro"
    if re.fullmatch(r"(?:dji\s+)?mini\s*5\s*pro", normalized):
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
    data = raw.get("data")
    nested = (
        data.get("data")
        if isinstance(data, dict) and isinstance(data.get("data"), dict)
        else None
    )
    core = (
        nested.get("item")
        if isinstance(nested, dict) and isinstance(nested.get("item"), dict)
        else raw
    )
    shop_detailed = (
        nested.get("shop_detailed")
        if isinstance(nested, dict) and isinstance(nested.get("shop_detailed"), dict)
        else {}
    )
    item_basic = core.get("item_basic") if isinstance(core.get("item_basic"), dict) else {}

    shop_id = str(
        raw.get("shopId")
        or core.get("shopid")
        or core.get("shop_id")
        or shop_detailed.get("shopid")
        or item_basic.get("shopid")
        or ""
    ).strip()

    item_id = str(
        raw.get("itemId")
        or core.get("itemid")
        or core.get("item_id")
        or core.get("id")
        or item_basic.get("itemid")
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
        url = f"https://shopee.co.th/product/{shop_id}/{item_id}"

    return core, shop_id, item_id, shop_username, url


def _extract_model_candidates(
    models: list[Any], title: str, item_id: str, url: str
) -> tuple[list[dict[str, Any]], bool]:
    candidates: list[dict[str, Any]] = []
    saw_null = False

    for idx, model in enumerate(models):
        if not isinstance(model, dict):
            continue
        variant_name = str(
            model.get("name")
            or model.get("variant")
            or model.get("label")
            or f"Option {idx + 1}"
        ).strip()
        variant_price = first_valid_price(
            model.get("price"),
            model.get("current_price"),
            model.get("currentPrice"),
            model.get("discounted_price"),
            model.get("final_price"),
        )
        if variant_price is None:
            saw_null = True
            continue

        stock = model.get("stock")
        stock_display = str(model.get("stock_display") or stock or "").lower()
        if (
            isinstance(stock, int) and not isinstance(stock, bool) and stock <= 0
        ) or ("out of stock" in stock_display):
            continue

        model_id = str(
            model.get("modelid") or model.get("modelId") or model.get("id") or idx
        )
        candidates.append({
            "key": f"{TARGET_SHOP_ID}:{item_id}:{model_id}",
            "title": title,
            "variant": variant_name,
            "combo_key": classify_combo(title, variant_name),
            "price_thb": variant_price,
            "url": url,
        })

    return candidates, saw_null


def expand_item_candidates(raw: dict[str, Any]) -> list[dict[str, Any]]:
    if raw.get("_mock") is True:
        print("WARNING: Skipping mock/sample record returned by Apify Actor.", flush=True)
        return []

    core, shop_id, item_id, shop_username, url = unwrap_item_payload(raw)
    item_basic = core.get("item_basic") if isinstance(core.get("item_basic"), dict) else {}

    title = str(
        core.get("name")
        or core.get("title")
        or core.get("item_name")
        or item_basic.get("name")
        or ""
    ).strip()
    if not title or not is_dji_official_store(shop_id, shop_username, url):
        return []

    models = (
        core.get("models")
        or core.get("variations")
        or core.get("variants")
        or item_basic.get("models")
        or []
    )
    if isinstance(models, list):
        candidates, saw_null = _extract_model_candidates(models, title, item_id, url)
    else:
        candidates, saw_null = [], False

    if candidates:
        return candidates

    if saw_null:
        print(
            f"NOTE: '{title}' returned option buttons with null prices.",
            flush=True,
        )

    price = first_valid_price(
        core.get("price"),
        core.get("price_min"),
        core.get("priceMin"),
        core.get("current_price"),
        core.get("currentPrice"),
        core.get("final_price"),
        item_basic.get("price"),
    )
    if price is None:
        return []

    combo_key = classify_combo(title, "")
    return [{
        "key": f"{shop_id or TARGET_SHOP_ID}:{item_id or title}:{combo_key}",
        "title": title,
        "variant": "",
        "combo_key": combo_key,
        "price_thb": price,
        "url": url,
    }]


def abort_apify_run(run_id: str, headers: dict[str, str]) -> None:
    try:
        abort_resp = requests.post(
            f"https://api.apify.com/v2/actor-runs/{run_id}/abort",
            headers=headers,
            timeout=30,
        )
        if abort_resp.ok:
            print(f"Aborted stuck Apify run: {run_id}", flush=True)
        else:
            print(
                f"WARNING: Could not abort Apify run {run_id} (HTTP {abort_resp.status_code}).",
                flush=True,
            )
    except requests.RequestException as exc:
        print(f"WARNING: Error aborting Apify run {run_id}: {exc}", flush=True)


def fetch_dataset_items(dataset_id: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    items_resp = requests.get(
        f"https://api.apify.com/v2/datasets/{dataset_id}/items?clean=true&limit=200",
        headers=headers,
        timeout=45,
    )
    if not items_resp.ok:
        raise RuntimeError(
            f"Apify dataset fetch failed (HTTP {items_resp.status_code}): {items_resp.text[:300]}"
        )
    raw_items = items_resp.json()
    if not isinstance(raw_items, list):
        raise RuntimeError(
            f"Unexpected Apify dataset format: {type(raw_items).__name__}"
        )
    return raw_items


def fetch_official_store_items(
    apify_token: str, apify_actor_id: str, apify_input_json: str
) -> list[dict[str, Any]]:
    try:
        actor_input = json.loads(apify_input_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Invalid JSON in GitHub Secret APIFY_INPUT_JSON: {exc}"
        ) from exc

    headers = {
        "Authorization": f"Bearer {apify_token}",
        "Content-Type": "application/json",
    }

    start_time = time.time()
    deadline = start_time + MAX_WAIT_SECS
    initial_wait = max(1, min(60, MAX_WAIT_SECS))

    resp = requests.post(
        f"https://api.apify.com/v2/acts/{apify_actor_id}/runs"
        f"?waitForFinish={initial_wait}&timeout={APIFY_RUN_TIMEOUT_SECS}",
        headers=headers,
        json=actor_input,
        timeout=90,
    )
    if not resp.ok:
        raise RuntimeError(
            f"Apify start failed (HTTP {resp.status_code}): {resp.text[:300]}"
        )
    run_data = resp.json()["data"]
    run_id = run_data["id"]
    status = run_data["status"]
    dataset_id = run_data["defaultDatasetId"]
    print(f"Apify run started: {run_id} (status: {status})", flush=True)

    while status in ("READY", "RUNNING"):
        remaining = int(deadline - time.time())
        if remaining <= 0:
            break
        wait_secs = max(1, min(60, remaining))
        poll_resp = requests.get(
            f"https://api.apify.com/v2/actor-runs/{run_id}?waitForFinish={wait_secs}",
            headers=headers,
            timeout=wait_secs + 30,
        )
        if not poll_resp.ok:
            abort_apify_run(run_id, headers)
            raise RuntimeError(
                f"Apify poll failed (HTTP {poll_resp.status_code}): {poll_resp.text[:300]}"
            )
        status = poll_resp.json()["data"]["status"]
        elapsed = int(time.time() - start_time)
        print(f"Apify run status: {status} ({elapsed}s elapsed)", flush=True)

    raw_items: list[dict[str, Any]] = []
    if status == "SUCCEEDED":
        raw_items = fetch_dataset_items(dataset_id, headers)
    else:
        # Before giving up on a timed-out run, check if results were already written
        if status in ("READY", "RUNNING"):
            try:
                raw_items = fetch_dataset_items(dataset_id, headers)
            except RuntimeError:
                raw_items = []
            abort_apify_run(run_id, headers)
        if not raw_items:
            raise RuntimeError(
                f"Apify run {run_id} did not finish within {MAX_WAIT_SECS}s "
                f"(last status: {status})."
            )
        print(
            f"Recovered {len(raw_items)} dataset record(s) written before timeout.",
            flush=True,
        )

    print(f"Raw records returned by Apify: {len(raw_items)}", flush=True)
    return [
        candidate
        for raw in raw_items
        if isinstance(raw, dict)
        for candidate in expand_item_candidates(raw)
    ]


def is_matching_combo_deal(candidate: dict[str, Any]) -> bool:
    title_lower = candidate["title"].lower()
    variant_lower = candidate["variant"].lower()
    combined = f"{title_lower} {variant_lower}"
    price = candidate["price_thb"]
    combo_key = candidate["combo_key"]

    if not re.search(r"\bmini\s*5\b", title_lower) or not re.search(r"\bpro\b", title_lower):
        return False
    if any(term in combined for term in ALWAYS_EXCLUDE_TERMS):
        return False

    is_clear_drone = bool(
        re.search(r"(fly\s*more|\bfmc\b|camera\s*drone|ขึ้นทะเบียนโดรน)", combined)
    )
    if not is_clear_drone and any(term in combined for term in OFFICIAL_ACCESSORY_TERMS):
        return False

    max_for_combo = COMBO_LIMITS_THB.get(combo_key, 0)
    if max_for_combo <= 0:
        return False

    return MIN_PRICE_THB <= price < max_for_combo


def load_seen_state() -> dict[str, float]:
    if not STATE_FILE.exists():
        return {}
    content = STATE_FILE.read_text(encoding="utf-8").strip()
    if not content:
        return {}
    return json.loads(content)


def save_seen_state(state: dict[str, float]) -> None:
    STATE_FILE.write_text(
        json.dumps(state, indent=2, sort_keys=True), encoding="utf-8"
    )


def send_telegram_alert(
    deal: dict[str, Any],
    telegram_bot_token: str,
    telegram_chat_id: str,
    previous_price: float | None = None,
) -> None:
    combo_label = COMBO_LABELS.get(deal["combo_key"], deal["combo_key"])
    title_safe = html.escape(deal["title"])
    variant_line = (
        f"\nButton: {html.escape(deal['variant'])}" if deal["variant"] else ""
    )
    price_str = f"฿{deal['price_thb']:,.0f}"
    drop_note = (
        f"\nDown from ฿{previous_price:,.0f}"
        if previous_price is not None
        else ""
    )
    link_url = deal["url"] or TARGET_STORE_URL

    text = (
        f"<b>DJI Official Store Alert: {html.escape(combo_label)}</b>\n"
        f"{title_safe}{variant_line}\n"
        f"<b>{price_str}</b>{drop_note}\n"
        f'Store: <a href="{html.escape(TARGET_STORE_URL)}">DJI Official Store (Shopee TH)</a>\n'
        f'<a href="{html.escape(link_url)}">Open Listing</a>'
    )

    resp = requests.post(
        f"https://api.telegram.org/bot{telegram_bot_token}/sendMessage",
        json={
            "chat_id": telegram_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(
            f"Telegram send failed (HTTP {resp.status_code}): {resp.text[:300]}"
        )


def main() -> None:
    print("Starting DJI Official Store check...", flush=True)
    apify_token = get_required_env("APIFY_TOKEN")
    apify_actor_id = get_required_env("APIFY_ACTOR_ID").replace("/", "~")
    apify_input_json = get_required_env("APIFY_INPUT_JSON")
    telegram_bot_token = get_required_env("TELEGRAM_BOT_TOKEN")
    telegram_chat_id = get_required_env("TELEGRAM_CHAT_ID")

    print(f"Using Apify actor: {apify_actor_id}", flush=True)
    candidates = fetch_official_store_items(
        apify_token, apify_actor_id, apify_input_json
    )
    print(f"Checked {len(candidates)} official DJI store entries.", flush=True)

    seen = load_seen_state()
    changed = False
    alerts_sent = 0

    for item in candidates:
        combo_key = item["combo_key"]
        label = item["variant"] or item["title"]
        print(
            f"  - [{combo_key}] ฿{item['price_thb']:,.0f} | {label}",
            flush=True,
        )
        if not is_matching_combo_deal(item):
            continue

        key = item["key"]
        price = item["price_thb"]
        prev = seen.get(key)
        if prev is None or (prev - price) >= MIN_DROP_TO_REALERT_THB:
            send_telegram_alert(
                item,
                telegram_bot_token=telegram_bot_token,
                telegram_chat_id=telegram_chat_id,
                previous_price=prev,
            )
            seen[key] = price
            changed = True
            alerts_sent += 1
            print(
                f"    -> ALERT sent for {combo_key} at ฿{price:,.0f}",
                flush=True,
            )

    if changed:
        save_seen_state(seen)
    print(f"Done. Alerts sent: {alerts_sent}", flush=True)


if __name__ == "__main__":
    main()
