"""ドスパラ中古アダプタ。

2026-12-17 の実地確認で分かった構造:
  - カテゴリ: https://www.dospara.co.jp/SBR1522
  - 絞り込みは prefnN/prefvN ペア。チップセット=txChipsetFilter、
    メモリ容量=txMemoryFilter、状態ランク=txRank (同一項目の複数選択は | 区切りOR)
  - includeNotInventory=false で在庫切れを除外できる
  - ページングは start (オフセット) と sz (件数、100まで確認済み) が効く
  - 商品URL: /SBR1522/IC{数字}.html。一意キーはIC番号
  - カードに状態ランク (状態：C:並品)、価格、メーカー名、チップセットが出る。
    メモリ容量はカードに独立項目がないので、絞り込み条件で確定させる
  - チップセットのファセット値は表示文字列そのまま
    (例: "NVIDIA Geforce RTX 4070" は Geforce の f が小文字。
     "NVIDIA GeForce GTX 4070 Ti" のような誤記も混ざる)
  - robots.txt に当該カテゴリの Disallow はないが、免責事項の著作権条項があるため
    定期取得は店舗への確認が無難。週1回・低頻度を前提とする

実装方針: モデルごとに「チップセット+メモリ容量+ランクS/A/B/C」で絞り込んで取得する。
69モデルで週69リクエスト+ページング分。分類は絞り込み条件で確定するので、
商品名のパースは不要 (価格とランクとIC番号だけカードから取る)。
"""
from __future__ import annotations

import html as html_lib
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

SHOP = "dospara"
CATEGORY_URL = "https://www.dospara.co.jp/SBR1522"
REQUEST_INTERVAL_SEC = 5
PAGE_SIZE = 100
USER_AGENT = "gpu-price-survey/0.1 (weekly price survey; contact: site owner)"

# ファセット値の上書き。モデル名から機械生成した値と実際のファセット文字列が
# 違うものはここに書く (誤記含む)。キーは chip 表記 ("RTX 4070 Ti" など)。
CHIPSET_FACET_OVERRIDES = {
    # 2026-12-17 実測の例外表記
    "RTX 4070": "NVIDIA Geforce RTX 4070",      # Geforce の f が小文字
    "RTX 4070 Ti": "NVIDIA GeForce GTX 4070 Ti",  # GTX と誤記されている
}

RANK_FILTER = "S:新品同様|A:美品|B:良品|C:並品"  # D:訳あり品 / E:ジャンク品 を除外


def chipset_facet(chip: str) -> str:
    if chip in CHIPSET_FACET_OVERRIDES:
        return CHIPSET_FACET_OVERRIDES[chip]
    if chip.startswith("RTX "):
        return f"NVIDIA GeForce {chip}"
    if chip.startswith("RX "):
        return f"AMD Radeon {chip}"
    return chip


def build_url(chip: str, vram_gb: int, start: int = 0) -> str:
    params = [
        ("prefn1", "txChipsetFilter"), ("prefv1", chipset_facet(chip)),
        ("prefn2", "txMemoryFilter"), ("prefv2", f"{vram_gb}GB"),
        ("prefn3", "txRank"), ("prefv3", RANK_FILTER),
        ("srule", "03"),  # 価格の安い順
        ("includeNotInventory", "false"),
        ("start", str(start)), ("sz", str(PAGE_SIZE)),
    ]
    return CATEGORY_URL + "?" + urllib.parse.urlencode(params)


def _strip_tags(fragment: str) -> str:
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", fragment,
                  flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html_lib.unescape(text)).strip()


def parse_cards(page_html: str, chip: str, vram_gb: int) -> list[dict]:
    """一覧HTMLから掲載を取り出す。chip/vram は絞り込み条件で確定済みとして付ける。"""
    listings: dict[str, dict] = {}
    matches = list(re.finditer(r'href="[^"]*?/IC(\d+)\.html"', page_html))
    # 同一カード内に同じICへのリンクが複数あるので、ICごとに最初の出現位置から
    # 次の異なるICの出現位置までを1カード分とする
    starts: list[tuple[str, int]] = []
    seen: set[str] = set()
    for m in matches:
        if m.group(1) not in seen:
            seen.add(m.group(1))
            starts.append((m.group(1), m.start()))
    for i, (ic, pos) in enumerate(starts):
        end = starts[i + 1][1] if i + 1 < len(starts) else len(page_html)
        segment = page_html[pos:end]
        text = _strip_tags(segment)
        if "在庫なし" in text:
            continue
        price_m = re.search(r"([\d,]{4,})\s*円", text)
        if not price_m:
            continue
        rank_m = re.search(r"状態[:：]\s*([A-E])", text)
        rank = rank_m.group(1) if rank_m else None
        if rank in ("D", "E"):
            continue
        listings[ic] = {
            "chip": chip, "vram_gb": vram_gb, "shop": SHOP,
            "price": int(price_m.group(1).replace(",", "")),
            "url": f"{CATEGORY_URL}/IC{ic}.html",
            "rank": rank, "shop_item_id": ic,
        }
    return list(listings.values())


def total_count(page_html: str) -> int | None:
    text = _strip_tags(page_html)
    m = re.search(r"全\s*([\d,]+)\s*件", text)
    return int(m.group(1).replace(",", "")) if m else None


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def fetch_model(chip: str, vram_gb: int, fetch=_fetch,
                sleep=time.sleep) -> list[dict]:
    listings: list[dict] = []
    start = 0
    while True:
        url = build_url(chip, vram_gb, start=start)
        try:
            page = fetch(url)
        except Exception as e:  # 在庫ゼロのモデルは404ページになることがある
            logging.warning("ドスパラ %s %dGB: 取得失敗 (%s)。在庫ゼロとして扱う",
                            chip, vram_gb, e)
            break
        cards = parse_cards(page, chip, vram_gb)
        listings.extend(cards)
        total = total_count(page)
        logging.info("ドスパラ %s %dGB: start=%d で%d件 (総件数表示: %s)",
                     chip, vram_gb, start, len(cards), total)
        if len(cards) < PAGE_SIZE or (total is not None and len(listings) >= total):
            break
        start += PAGE_SIZE
        sleep(REQUEST_INTERVAL_SEC)
    return list({item["shop_item_id"]: item for item in listings}.values())


def fetch_listings(models: list[dict] | None = None) -> list[dict]:
    if models is None:
        models_path = Path(__file__).resolve().parent.parent / "models.json"
        models = json.loads(models_path.read_text(encoding="utf-8"))
    listings: list[dict] = []
    for i, model in enumerate(models):
        if i:
            time.sleep(REQUEST_INTERVAL_SEC)
        listings.extend(fetch_model(model["chip"], model["vram_gb"]))
    logging.info("ドスパラ合計: %d件", len(listings))
    return listings
