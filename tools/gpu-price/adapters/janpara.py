"""じゃんぱら Yahoo!ショッピング店アダプタ (商品検索API v3)。

規約確認 (2026-12-19): 楽天は価格キャッシュ24時間等の明示があり履歴蓄積と
相性が悪いため、Yahoo!ショッピング店 (seller_id=janpara) を使う。
  - 認証は Client ID (appid) のみ。環境変数 YAHOO_CLIENT_ID か
    tools/gpu-price/.env (git管理外) に書く。リポジトリに入れない
  - アフィリエイトは任意 (使わない)。クレジット表示が必須なので、
    生成ページ側で「Web Services by Yahoo! JAPAN」を出す
  - 商品説明に構造化テキスト (分類/チップ名/メモリ容量等) が入る前提で
    分類し、無ければ商品名から判定する。不良/ジャンクは除外
  - 利用制限は1クエリ/秒目安。間隔を空けて週1回だけ取得する
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

from adapters.pc_koubou import normalize_chip

SHOP = "janpara"
ENDPOINT = "https://shopping.yahooapis.jp/ShoppingWebService/V3/itemSearch"
SELLER_ID = "janpara"
QUERY = "ビデオボード"
REQUEST_INTERVAL_SEC = 1.1
RESULTS = 50
MAX_START = 1000

NG_WORDS = ["ジャンク", "不良", "映像が出ません", "動作不可", "動作しません",
            "通電不可", "部品取り", "現状渡し", "保証なし", "ノークレーム"]

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _load_env_file() -> None:
    if not _ENV_PATH.exists():
        return
    for line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def client_id() -> str:
    _load_env_file()
    cid = os.environ.get("YAHOO_CLIENT_ID", "")
    if not cid:
        raise SystemExit(
            "Yahoo Client ID が未設定。YAHOO_CLIENT_ID を環境変数か "
            "tools/gpu-price/.env に設定してほしい")
    return cid


def parse_description(description: str) -> dict:
    def field(label: str) -> str | None:
        m = re.search(rf"{label}[：:]\s*([^\n\r<]+)", description)
        return m.group(1).strip() if m else None
    vram = None
    mem = field("メモリ容量")
    if mem:
        m = re.search(r"(\d{1,2})\s*GB", mem, re.I)
        if m:
            vram = int(m.group(1))
    return {"category": field("分類"), "chip_text": field("チップ名"),
            "vram_gb": vram, "rank": field("ランク")}


def listing_from_item(item: dict, shop: str = SHOP) -> dict | None:
    name = item.get("name", "")
    description = item.get("description", "")
    text = f"{name}\n{description}"
    if any(w in text for w in NG_WORDS):
        logging.info("Yahoo店: 不良/ジャンクとして除外 %s", name[:60])
        return None
    info = parse_description(description)
    if info["category"] and "ビデオボード" not in info["category"]:
        return None
    chip = normalize_chip(info["chip_text"] or "") or normalize_chip(name)
    if chip is None:
        logging.info("Yahoo店: 対象外/チップ不明のため除外 %s", name[:60])
        return None
    vram = info["vram_gb"]
    if vram is None:
        m = re.search(r"(?<![0-9])(\d{1,2})\s*GB?(?![0-9A-Za-z])", name, re.I)
        vram = int(m.group(1)) if m else None
    if vram is None:
        logging.warning("Yahoo店: VRAM不明のため除外 %s", name[:60])
        return None
    return {"shop": shop, "chip": chip, "vram_gb": vram,
            "price": int(item["price"]), "rank": info["rank"] or "",
            "url": item.get("url", ""), "name": name}


def fetch_page(start: int, cid: str, seller_id: str = SELLER_ID,
               query: str = "ビデオボード") -> dict:
    params = {"appid": cid, "seller_id": seller_id, "query": query,
              "results": RESULTS, "start": start, "in_stock": "true",
              "condition": "used"}
    url = ENDPOINT + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as res:
        return json.loads(res.read().decode("utf-8"))


def fetch_listings(seller_id: str = SELLER_ID, shop: str = SHOP,
                   query: str = "ビデオボード") -> list[dict]:
    cid = client_id()
    listings: list[dict] = []
    seen: set[str] = set()
    start = 1
    while start <= MAX_START:
        data = fetch_page(start, cid, seller_id, query)
        hits = data.get("hits", [])
        for item in hits:
            code = item.get("code", "")
            if code in seen:
                continue
            seen.add(code)
            listing = listing_from_item(item, shop)
            if listing:
                listings.append(listing)
        total = int(data.get("totalResultsAvailable", 0))
        logging.info("%s Yahoo: start %d 取得 %d件 / 全%d件 (累計対象 %d件)",
                     shop, start, len(hits), total, len(listings))
        start += len(hits)
        if not hits or start > total:
            break
        time.sleep(REQUEST_INTERVAL_SEC)
    return listings
