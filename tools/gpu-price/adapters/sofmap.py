"""ソフマップ中古アダプタ (骨格・MVPでは後回し)。

試行集計 (2026-12-17) で確認した構造:
  - リコレ！ (used.sofmap.com) は2026-11-02からシステムメンテナンス中
  - 同じ在庫がソフマップ・ドットコム中古コーナーで売られている
    https://www.sofmap.com/product_list_sp.aspx?product_type=USED&gid=001030060010
  - 対象在庫は72点と薄く、単独では中央値が安定しない
  - 短時間に検索を繰り返すと403のアクセス制限が出た (2回)。低頻度+キャッシュ前提、
    403が出たらその週はスキップする
  - 1カードに複数個体が束ねられ、一覧価格は最安値+「〜」表示
"""
SHOP = "sofmap"
CATEGORY_URL = "https://www.sofmap.com/product_list_sp.aspx?product_type=USED&gid=001030060010"
REQUEST_INTERVAL_SEC = 10


def fetch_listings() -> list[dict]:
    raise NotImplementedError("TODO: リコレ！再開後に実装を検討する")
