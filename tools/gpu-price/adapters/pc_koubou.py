"""パソコン工房中古アダプタ。

2026-12-17 の実地確認で分かった構造:
  - 入口: https://www.pc-koubou.jp/pc/used_videocard.php
    NVIDIA: used_nvidia_videocard.php / AMD: used_amd_videocard.php
  - 一覧はJavaScript描画+無限スクロール (初期30件、スクロールで30件ずつ追記)。
    ページング・価格帯絞り込み・並び替えのいずれもURLパラメータを持たない。
    初期HTMLをパースしても商品情報は取れない
  - 商品URL: /products/detail.php?product_id={7桁ID}。1商品につき
    画像リンクとテキストリンクの2つがあり、テキストリンク内に
    「メーカー名 商品名 保証表示 商品ランク：C チップ名タグ 価格」が並ぶ
  - 商品名は「〔中古〕GeForce RTX5080 VENTUS 3X OC PLUS 16GB(中古保証1ヶ月間)」形式。
    チップ表記は RTX5080 / RTX 5070Ti / RX9060XT のようにスペースの有無が不統一
  - 保証表記ゆれ: 中古保証1ヶ月間 / 中古1ヶ月保証 / 中古保証なし
  - ランク表示がない商品もある。カテゴリをまたいだ重複があるので商品IDで重複排除
  - robots.txt: Crawl-delay 15秒を厳守する

実装方針: Playwright (任意依存) でNVIDIA/AMDページを開き、スクロールして
描画後DOMからカードを抽出する。内部APIが特定できれば将来そちらに置き換える。
Playwright がない環境では、描画後HTMLを保存して parse_cards() に渡すこともできる。
"""
from __future__ import annotations

import html as html_lib
import json
import logging
import re
import time
from pathlib import Path

SHOP = "pc-koubou"
CATEGORY_URLS = [
    "https://www.pc-koubou.jp/pc/used_nvidia_videocard.php",
    "https://www.pc-koubou.jp/pc/used_amd_videocard.php",
]
REQUEST_INTERVAL_SEC = 15  # robots.txt の Crawl-delay
MAX_SCROLLS = 30

# 商品名の表記ゆれに対応する:
#   RTX5080 / RTX 5070Ti / RTX3060TiTWINFAN / RTX3060TiDUAL (Tiの後に空白なし)
#   GG-RTX2060SP-E8GB (SUPERの略記SP) / RX9060XT
_CHIP_RE = re.compile(
    r"(RTX|RX)\s?(\d{4})\s?(Ti\s?SUPER|SUPER|SP|Ti|XTX|XT|GRE)?", re.I)
# VRAM表記ゆれ: 12GB / 8G / E8GB / 8GLHR など。GDDR6 のような規格表記は拾わない
_VRAM_RE = re.compile(r"(?<![0-9])(\d{1,2})\s?GB?(?![0-9])", re.I)


def normalize_chip(name: str) -> str | None:
    """商品名からチップ表記を取り出す。例: 'RTX5080' -> 'RTX 5080'。"""
    m = _CHIP_RE.search(name)
    if not m:
        return None
    prefix, num, suffix = m.group(1).upper(), m.group(2), m.group(3)
    chip = f"{prefix} {num}"
    if suffix:
        s = re.sub(r"\s+", " ", suffix.strip().upper())
        if s == "SP":
            s = "SUPER"
        s = s.replace("TI", "Ti")
        chip += f" {s}"
    return chip


def _models_by_chip() -> dict[str, list[dict]]:
    path = Path(__file__).resolve().parent.parent / "models.json"
    models = json.loads(path.read_text(encoding="utf-8"))
    by_chip: dict[str, list[dict]] = {}
    for model in models:
        by_chip.setdefault(model["chip"], []).append(model)
    return by_chip


def listing_from_card(product_id: str, text: str,
                      by_chip: dict[str, list[dict]] | None = None) -> dict | None:
    """カードのテキストから掲載1件を作る。対象外・判定不能は None。"""
    listing, _pending = classify_card(product_id, text, by_chip)
    return listing


def classify_card(product_id: str, text: str,
                  by_chip: dict[str, list[dict]] | None = None
                  ) -> tuple[dict | None, str | None]:
    """(掲載, VRAM確認待ちのチップ名) を返す。

    チップは分かるがVRAM容量が複数候補あって商品名から決められない場合は
    掲載None・pending=チップ名を返し、呼び出し側が個別ページで確認する。
    """
    listing = _listing_from_card(product_id, text, by_chip)
    if listing is not None:
        return listing, None
    chip = normalize_chip(text)
    if chip is None or "ジャンク" in text:
        return None, None
    if by_chip is None:
        by_chip = _models_by_chip()
    candidates = by_chip.get(chip) or []
    if len(candidates) > 1:
        return None, chip
    return None, None


def _listing_from_card(product_id: str, text: str,
                       by_chip: dict[str, list[dict]] | None = None) -> dict | None:
    if "ジャンク" in text:
        return None
    price_matches = re.findall(r"([\d,]{4,})\s*円", text)
    if not price_matches:
        return None
    chip = normalize_chip(text)
    if chip is None:
        if re.search(r"GTX|Quadro|Radeon Pro|AI Pro|\bGT\s?\d", text, re.I):
            logging.info("パソコン工房: 対象外モデル id=%s", product_id)
        else:
            logging.warning("パソコン工房: チップ判定不能のため除外 id=%s text=%.60s",
                            product_id, text)
        return None
    if by_chip is None:
        by_chip = _models_by_chip()
    candidates = by_chip.get(chip)
    if not candidates:
        return None  # 対象外モデル (GTX系、ワークステーション等)
    valid_vrams = {c["vram_gb"] for c in candidates}
    found_vrams = [int(v) for v in _VRAM_RE.findall(text)
                   if int(v) in valid_vrams]
    if found_vrams:
        vram = found_vrams[0]
    elif len(candidates) == 1:
        vram = candidates[0]["vram_gb"]  # 単一容量モデルは補完
    else:
        logging.warning("パソコン工房: VRAM不明のため除外 id=%s %s",
                        product_id, chip)
        return None
    rank_m = re.search(r"商品ランク[:：]\s*([A-E])", text)
    return {
        "chip": chip, "vram_gb": vram, "shop": SHOP,
        "price": int(price_matches[-1].replace(",", "")),
        "url": f"https://www.pc-koubou.jp/products/detail.php?product_id={product_id}",
        "rank": rank_m.group(1) if rank_m else None,
        "shop_item_id": product_id,
        "warranty_none": "保証なし" in text,
    }


def listing_with_detail_vram(product_id: str, card_text: str, detail_text: str,
                             by_chip: dict[str, list[dict]] | None = None
                             ) -> dict | None:
    """VRAM不明カードを個別ページで確定する。

    価格とチップはカード側の値をそのまま使い、詳細ページからはVRAM容量
    だけを取る。詳細ページ全文をカードテキストに連結して再パースすると、
    価格がページ末尾の関連商品等の価格 (price_matches[-1]) に化けるため
    (2026-12-17公開分で3モデル最高値が349,980円になった原因)。
    """
    if by_chip is None:
        by_chip = _models_by_chip()
    chip = normalize_chip(card_text)
    if chip is None:
        return None
    candidates = by_chip.get(chip) or []
    valid_vrams = {c["vram_gb"] for c in candidates}
    # カード側で決まらない場合のみ詳細ページを見る。詳細ページでは
    # スペック表記が先に現れる想定で、最初に一致した有効容量を採用する
    found = [int(v) for v in _VRAM_RE.findall(detail_text)
             if int(v) in valid_vrams]
    if not found:
        return None
    price_matches = re.findall(r"([\d,]{4,})\s*円", card_text)
    if not price_matches:
        return None
    rank_m = re.search(r"商品ランク[:：]\s*([A-E])", card_text)
    return {
        "chip": chip, "vram_gb": found[0], "shop": SHOP,
        "price": int(price_matches[-1].replace(",", "")),
        "url": f"https://www.pc-koubou.jp/products/detail.php?product_id={product_id}",
        "rank": rank_m.group(1) if rank_m else None,
        "shop_item_id": product_id,
        "warranty_none": "保証なし" in card_text,
    }


def parse_cards(page_html: str) -> list[dict]:
    """描画後HTMLから掲載を取り出す (Playwrightなしの確認用)。"""
    by_chip = _models_by_chip()
    listings: dict[str, dict] = {}
    matches = list(re.finditer(
        r'href="[^"]*?/products/detail\.php\?product_id=(\d+)"', page_html))
    starts: list[tuple[str, int]] = []
    seen: set[str] = set()
    for m in matches:
        if m.group(1) not in seen:
            seen.add(m.group(1))
            starts.append((m.group(1), m.start()))
    for i, (pid, pos) in enumerate(starts):
        end = starts[i + 1][1] if i + 1 < len(starts) else len(page_html)
        segment = page_html[pos:end]
        text = re.sub(r"<[^>]+>", " ", segment)
        text = re.sub(r"\s+", " ", html_lib.unescape(text)).strip()
        # 画像altに商品名が入っている場合はそちらも材料にする
        alt = " ".join(re.findall(r'alt="([^"]*)"', segment))
        listing = listing_from_card(pid, f"{alt} {text}", by_chip)
        if listing:
            listings[pid] = listing
    return list(listings.values())


_EXTRACT_JS = """
() => {
  const cards = {};
  document.querySelectorAll('a[href*="/products/detail.php?product_id="]')
    .forEach(a => {
      const m = a.href.match(/product_id=(\\d+)/);
      if (!m) return;
      const text = (a.innerText || '').replace(/\\s+/g, ' ').trim();
      const img = a.querySelector('img');
      const alt = img ? (img.alt || '') : '';
      const prev = cards[m[1]] || '';
      const combined = (alt + ' ' + text).trim();
      if (combined.length > prev.length) cards[m[1]] = combined;
    });
  return cards;
}
"""


def fetch_listings() -> list[dict]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError(
            "パソコン工房の取得には Playwright が必要です "
            "(pip install playwright && playwright install chromium)。"
            "一覧がJavaScript描画のため、素のHTTP取得では商品情報が取れません") from e

    by_chip = _models_by_chip()
    listings: dict[str, dict] = {}
    pending: dict[str, str] = {}  # product_id -> カードテキスト (VRAM確認待ち)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        for url in CATEGORY_URLS:
            page.goto(url, wait_until="networkidle", timeout=60000)
            previous = 0
            for _ in range(MAX_SCROLLS):
                cards = page.evaluate(_EXTRACT_JS)
                if len(cards) == previous:
                    break
                previous = len(cards)
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                # Crawl-delay 15秒を守る (追加読み込みリクエスト間隔)
                time.sleep(REQUEST_INTERVAL_SEC)
                page.wait_for_load_state("networkidle", timeout=60000)
            cards = page.evaluate(_EXTRACT_JS)
            logging.info("パソコン工房 %s: カード%d件", url, len(cards))
            for pid, text in cards.items():
                listing, pending_chip = classify_card(pid, text, by_chip)
                if listing:
                    listings[pid] = listing
                elif pending_chip:
                    pending[pid] = text
            time.sleep(REQUEST_INTERVAL_SEC)
        # VRAM不明分だけ個別ページで確認する (通常は数件、Crawl-delay厳守)
        for pid, text in pending.items():
            url = ("https://www.pc-koubou.jp/products/detail.php"
                   f"?product_id={pid}")
            try:
                page.goto(url, wait_until="networkidle", timeout=60000)
                detail_text = page.evaluate(
                    "() => document.body.innerText.replace(/\\s+/g, ' ')")
            except Exception as e:
                logging.warning("パソコン工房: 個別ページ確認失敗 id=%s (%s)",
                                pid, e)
                continue
            listing = listing_with_detail_vram(pid, text, detail_text, by_chip)
            if listing:
                listings[pid] = listing
                logging.info("パソコン工房: 個別ページでVRAM確定 id=%s %s %dGB",
                             pid, listing["chip"], listing["vram_gb"])
            else:
                logging.warning("パソコン工房: 個別ページでもVRAM不明 id=%s", pid)
            time.sleep(REQUEST_INTERVAL_SEC)
        browser.close()
    logging.info("パソコン工房合計 (対象モデル): %d件", len(listings))
    return list(listings.values())
