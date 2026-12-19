"""ソフマップ中古専門ヤフー店アダプタ。

公式サイト (リコレ！は2026-11-02からメンテナンス中、ソフマップ・ドットコム
中古コーナーは403が出やすい) ではなく、Yahoo!ショッピング店
(seller_id=u-sofmap) を商品検索APIで取得する。じゃんぱらと共通実装。
保証は到着から1ヶ月 (店舗ガイドで確認)。
"""
from __future__ import annotations

from adapters import janpara as _yahoo

SHOP = "sofmap"
SELLER_ID = "u-sofmap"
STORE_URL = "https://store.shopping.yahoo.co.jp/u-sofmap/"


def fetch_listings() -> list[dict]:
    return _yahoo.fetch_listings(seller_id=SELLER_ID, shop=SHOP,
                                 query="グラフィックカード")
