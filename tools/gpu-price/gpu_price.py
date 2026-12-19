#!/usr/bin/env python3
"""中古GPU相場: 週次集計 -> Hugo md / data json 生成 -> (任意で) git commit & push.

sites-www リポジトリ直下にこの tools/gpu-price/ を置いて使う想定。
標準ライブラリのみで動く (自宅サーバに pip install なしで置ける)。

使い方:
  # 実地取得テスト: ドスパラの1モデル分だけ取得して要約を表示する。
  # ファイルには何も書かない (--repo 不要)
  python3 gpu_price.py --probe dospara --model rtx-4070-12gb

  # フィクスチャ (試行集計データ) で生成だけ試す。リポジトリには書かない
  python3 gpu_price.py --repo /path/to/sites-www --fixture fixtures/trial-2026-12-17.json --dry-run

  # 実運用 (アダプタ実装後): 生成してコミット&push
  python3 gpu_price.py --repo /path/to/sites-www --commit --push

安全策:
  - 合計件数が --min-total 未満なら何も書かずに異常終了する
  - 同じ週の履歴が既にあれば上書きせず異常終了する (--force で許可)
  - git は差分がある時だけコミットする。push 前に pull --rebase する
  - flock で二重実行を防ぐ
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import json
import logging
import re
import statistics
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

JST = timezone(timedelta(hours=9))
HERE = Path(__file__).resolve().parent

SHOPS = {
    "dospara": {"name": "ドスパラ中古", "warranty": "3ヶ月"},
    "sofmap": {"name": "ソフマップ中古専門ヤフー店", "warranty": "1ヶ月"},
    "pc-koubou": {"name": "パソコン工房中古", "warranty": "1ヶ月"},
    "janpara": {"name": "じゃんぱらYahoo!ショッピング店", "warranty": "1週間"},
    "all": {"name": "全店合計", "warranty": "-"},
}

HISTORY_FIELDS = ["week", "model_id", "slug", "chip", "vram_gb", "shop",
                  "count", "min_price", "median_price", "max_price"]


@dataclass(frozen=True)
class Model:
    id: str
    maker: str
    series: str
    chip: str
    vram_gb: int
    slug: str

    @property
    def label(self) -> str:
        return f"{self.chip} {self.vram_gb}GB"


@dataclass
class Aggregate:
    model: Model
    shop: str
    count: int
    min_price: int | None
    median_price: int | None
    max_price: int | None
    wow: float | None = None  # 中央値の前週比 (例: -0.028 = -2.8%)
    wow_min: float | None = None
    wow_max: float | None = None


def load_models(path: Path = HERE / "models.json") -> list[Model]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Model(id=d["id"], maker=d["maker"], series=d["series"],
                  chip=d["chip"], vram_gb=d["vram_gb"], slug=d["slug"])
            for d in data]


def sort_key(model: Model):
    """メーカー (NVIDIA->AMD) / 世代 (降順) / モデル名 (降順)。"""
    maker = 0 if model.maker == "NVIDIA" else 1
    num = int(re.search(r"(\d{4})", model.chip).group(1))
    gen = num // 1000
    if "Ti SUPER" in model.chip:
        bonus = 4
    elif "Ti" in model.chip or "XTX" in model.chip:
        bonus = 3
    elif "SUPER" in model.chip or "XT" in model.chip:
        bonus = 2
    elif "GRE" in model.chip:
        bonus = 1
    else:
        bonus = 0
    return (maker, -gen, -num, -bonus, -model.vram_gb)


def median_int(prices: list[int]) -> int:
    return int(round(statistics.median(prices)))


def aggregate_listings(listings: list[dict], models: list[Model]) -> list[Aggregate]:
    """掲載リスト [{chip, vram_gb, shop, price, ...}] をモデルx店舗で集計する。

    アダプタはこの形式で返す。ジャンク/訳あり/在庫なしはアダプタ側で除外済みとする。
    全店合計 (shop="all") は個体価格から厳密な中央値を計算する。
    """
    by_key = {(m.chip, m.vram_gb): m for m in models}
    known = []
    unknown = 0
    for item in listings:
        model = by_key.get((item["chip"], int(item["vram_gb"])))
        if model is None:
            unknown += 1
            continue
        known.append((model, item))
    if unknown:
        logging.warning("対象外モデルとして除外: %d件", unknown)
    buckets: dict[tuple[Model, str], list[int]] = defaultdict(list)
    for model, item in known:
        price = int(item["price"])
        buckets[(model, item["shop"])].append(price)
        buckets[(model, "all")].append(price)
    return [Aggregate(model=m, shop=s, count=len(p), min_price=min(p),
                      median_price=median_int(p), max_price=max(p))
            for (m, s), p in buckets.items()]


def aggregates_from_fixture(path: Path, models: list[Model]) -> list[Aggregate]:
    """集計済みフィクスチャ (試行集計など) を読み込む。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    by_key = {(m.chip, m.vram_gb): m for m in models}
    out = []
    for row in data["aggregates"]:
        model = by_key[(row["chip"], int(row["vram_gb"]))]
        out.append(Aggregate(model=model, shop=row["shop"], count=row["count"],
                             min_price=row["min_price"],
                             median_price=row["median_price"],
                             max_price=row["max_price"]))
    return out


# ---------- 履歴 (tools/gpu-price/history.csv) ----------

def read_history(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def previous_medians(history: list[dict], before_week: str) -> dict[str, dict]:
    """before_week より前の直近週の、全店 min/median/max を slug -> dict で返す。"""
    weeks = sorted({r["week"] for r in history if r["week"] < before_week})
    if not weeks:
        return {}
    prev = weeks[-1]
    out = {}
    for r in history:
        if r["week"] == prev and r["shop"] == "all":
            out[r["slug"]] = {
                k: int(r[f"{k}_price"]) if r[f"{k}_price"] else None
                for k in ("min", "median", "max")}
    return out


def apply_wow(aggregates: list[Aggregate], prev: dict[str, dict]) -> None:
    for agg in aggregates:
        if agg.shop != "all":
            continue
        p = prev.get(agg.model.slug)
        if not p:
            continue
        if agg.median_price and p["median"]:
            agg.wow = agg.median_price / p["median"] - 1
        if agg.min_price and p["min"]:
            agg.wow_min = agg.min_price / p["min"] - 1
        if agg.max_price and p["max"]:
            agg.wow_max = agg.max_price / p["max"] - 1


def append_history(path: Path, week: str, aggregates: list[Aggregate],
                   models: list[Model], force: bool = False) -> None:
    """今週分を追記する。在庫ゼロのモデルも count=0 で記録する (欠測扱い)。"""
    history = read_history(path)
    if any(r["week"] == week for r in history) and not force:
        raise SystemExit(f"history.csv に {week} 分が既にある。--force で上書き可")
    history = [r for r in history if r["week"] != week]
    have = {(a.model.slug, a.shop) for a in aggregates}
    rows = []
    for a in aggregates:
        rows.append({"week": week, "model_id": a.model.id, "slug": a.model.slug,
                     "chip": a.model.chip, "vram_gb": a.model.vram_gb,
                     "shop": a.shop, "count": a.count,
                     "min_price": a.min_price or "",
                     "median_price": a.median_price or "",
                     "max_price": a.max_price or ""})
    for m in models:
        if (m.slug, "all") not in have:
            rows.append({"week": week, "model_id": m.id, "slug": m.slug,
                         "chip": m.chip, "vram_gb": m.vram_gb, "shop": "all",
                         "count": 0, "min_price": "", "median_price": "",
                         "max_price": ""})
    history.extend(rows)
    history.sort(key=lambda r: (r["week"], r["slug"], r["shop"]))
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        w.writeheader()
        w.writerows(history)


# ---------- Hugo 出力 ----------

def wow_cell(wow: float | None) -> str:
    if wow is None:
        return "-"
    if abs(wow) < 0.0005:
        return "±0.0%"
    pct = f"{abs(wow) * 100:.1f}%"
    direction = "down" if wow < 0 else "up"  # 安くなったら青 (down)、高くなったら赤 (up)
    return '{{< wow dir="%s" pct="%s" >}}' % (direction, pct)


def yen(v: int | None) -> str:
    return f"{v:,}円" if v is not None else "-"


def front_matter(title: str, day: date, tags: list[str], draft: bool,
                 description: str = "", list_never: bool = False,
                 created: str | None = None,
                 modified: datetime | None = None) -> str:
    """date は作成日時 (既存ページは保持)、lastmod は生成日時。

    未来日時を入れると Hugo が未来記事として除外するので、
    生成日時は実際の現在時刻を使う。
    """
    now = modified or datetime.now(JST)
    created_text = created or now.isoformat(timespec="seconds")
    if created_text > now.isoformat(timespec="seconds"):
        # 未来の作成日時 (正午固定だった頃の生成分など) は現在時刻に丸める。
        # そのままだと Hugo が未来記事として除外してしまう
        created_text = now.isoformat(timespec="seconds")
    lines = ["+++", f'title = "{title}"',
             f"date = {created_text}",
             f"lastmod = {now.isoformat(timespec='seconds')}",
             f"draft = {'true' if draft else 'false'}",
             'categories = ["gpu"]',
             "tags = [" + ", ".join(f'"{t}"' for t in tags) + "]"]
    if description:
        lines.append(f'description = "{description}"')
    if list_never:
        lines.append("[build]")
        lines.append('list = "never"')
    lines.append("+++")
    return "\n".join(lines) + "\n"


def existing_created(path: Path) -> str | None:
    """既存mdの front matter から date (作成日時) を取り出す。"""
    if not path.exists():
        return None
    m = re.search(r"^date\s*=\s*(\S+)", path.read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else None


def wow_stack(a: Aggregate) -> str:
    """先週比を最高値/中央値/最安値の順に3段で表示する。"""
    parts = []
    for wow in (a.wow_max, a.wow, a.wow_min):
        if wow is None:
            parts += ['"none"', '"-"']
        elif abs(wow) < 0.0005:
            parts += ['"none"', '"±0.0%"']
        else:
            direction = "down" if wow < 0 else "up"
            parts += [f'"{direction}"', f'"{abs(wow) * 100:.1f}%"']
    return "{{< wow-stack " + " ".join(parts) + " >}}"


def shops_present(aggregates: list[Aggregate]) -> list[str]:
    """実際に集計した店舗 (allを除く) を表示順で返す。"""
    present = {a.shop for a in aggregates if a.shop != "all" and a.count > 0}
    return [shop for shop in ("dospara", "sofmap", "pc-koubou", "janpara") if shop in present]


def shop_names(aggregates: list[Aggregate]) -> str:
    names = "・".join(SHOPS[shop]["name"] for shop in shops_present(aggregates))
    return names or "中古販売店"


def warranty_text(aggregates: list[Aggregate]) -> str:
    parts = []
    for shop in shops_present(aggregates):
        name = SHOPS[shop]["name"].removesuffix("中古")
        warranty = SHOPS[shop]["warranty"]
        parts.append(f"{name}は確認範囲で明記なし" if warranty == "明記なし"
                     else f"{name}{warranty}")
    return "、".join(parts) or "店舗により異なります"

YAHOO_CREDIT = ('\n[Web Services by Yahoo! JAPAN]'
                '(https://developer.yahoo.co.jp/sitemap/)\n')


def yahoo_credit(aggregates: list[Aggregate]) -> str:
    return YAHOO_CREDIT if any(a.shop in ("janpara", "sofmap") for a in aggregates) else ""


def render_index(aggregates: list[Aggregate], models: list[Model],
                 day: date, draft: bool, created: str | None = None,
                 modified: datetime | None = None) -> str:
    all_agg = sorted([a for a in aggregates if a.shop == "all" and a.count > 0],
                     key=lambda a: sort_key(a.model))
    total = sum(a.count for a in all_agg)
    out = [front_matter("中古グラフィックボード相場", day,
                        ["中古GPU", "価格調査"], draft,
                        f"{shop_names(aggregates)}の中古グラフィックボード価格を、モデルごとに集計した相場一覧。",
                        created=created, modified=modified)]
    out.append("\n{{< gpu-table-style >}}")
    out.append(f"\n{shop_names(aggregates)}の掲載価格を全店まとめて、GPUモデルごとに集計しています。店舗別の内訳は各モデルページをご覧ください。\n")
    out.append(f"- 最終更新: {day.year}年{day.month}月{day.day}日")
    out.append(f"- 対象: GeForce RTX 20系以降、Radeon RX 5000系以降（在庫のあった{len(all_agg)}モデル / 全{len(models)}モデル、合計{total:,}点）")
    out.append("- 条件: 在庫あり、ジャンク・訳あり除外、税込価格")
    out.append("- 先週比は中央値の前週比です。安くなったら青、高くなったら赤で表示します\n")
    out.append('| モデル | VRAM | 件数 | {{< stack "最高値" "中央値" "最安値" >}} | 先週比 |')
    out.append("|---|---:|---:|---:|---:|")
    for a in all_agg:
        prices = (f'{{{{< stack "{yen(a.max_price)}" "{yen(a.median_price)}" '
                  f'"{yen(a.min_price)}" >}}}}')
        out.append(f'| [{a.model.chip}]({{{{< ref "gpu/{a.model.slug}.md" >}}}}) '
                   f"| {a.model.vram_gb}GB | {a.count} | {prices} "
                   f"| {wow_stack(a)} |")
    out.append(f"\n保証期間は{warranty_text(aggregates)}です。最安値の店舗はモデルページで確認できます。")
    return "\n".join(out) + "\n" + yahoo_credit(aggregates)


def render_model_page(model: Model, aggregates: list[Aggregate],
                      history: list[dict], day: date, draft: bool,
                      created: str | None = None,
                      modified: datetime | None = None) -> str:
    mine = {a.shop: a for a in aggregates if a.model.slug == model.slug}
    out = [front_matter(f"{model.label} 中古相場", day,
                        ["中古GPU", model.chip], draft, list_never=True,
                        created=created, modified=modified)]
    out.append("\n{{< gpu-table-style >}}")
    out.append(f"\n## 現在の相場（{day.year}年{day.month}月{day.day}日）\n")
    out.append("| 店舗 | 件数 | 最安値 | 中央値 | 保証 |")
    out.append("|---|---:|---:|---:|---|")
    for shop in ["dospara", "sofmap", "pc-koubou", "janpara", "all"]:
        a = mine.get(shop)
        if a is None:
            continue
        bold = "**" if shop == "all" else ""
        out.append(f"| {bold}{SHOPS[shop]['name']}{bold} | {a.count} "
                   f"| {yen(a.min_price)} | {yen(a.median_price)} "
                   f"| {SHOPS[shop]['warranty']} |")
    out.append("\n## 価格推移\n")
    out.append('{{< gpu-chart model="%s" >}}' % model.slug)
    out.append("\n3ヶ月／6ヶ月／1年で切り替えられます。\n")
    out.append("## 価格履歴\n")
    out.append("| 週 | 件数 | 最安値 | 中央値 | 最高値 |")
    out.append("|---|---:|---:|---:|---:|")
    rows = [r for r in history if r["slug"] == model.slug and r["shop"] == "all"]
    for r in sorted(rows, key=lambda r: r["week"], reverse=True)[:52]:
        if int(r["count"]) == 0:
            out.append(f"| {r['week']} | 0 | - | - | - |")
        else:
            # 欠測として空欄にした価格 (例: 誤った最高値を消した場合) は「-」表示
            def cell(v: str) -> str:
                return yen(int(v)) if v else "-"
            out.append(f"| {r['week']} | {r['count']} | {cell(r['min_price'])} "
                       f"| {cell(r['median_price'])} | {cell(r['max_price'])} |")
    return "\n".join(out) + "\n" + yahoo_credit(aggregates)


def render_report(aggregates: list[Aggregate], models: list[Model],
                  day: date, draft: bool, created: str | None = None,
                  modified: datetime | None = None) -> str:
    all_agg = [a for a in aggregates if a.shop == "all" and a.count > 0]
    total = sum(a.count for a in all_agg)
    with_wow = [a for a in all_agg if a.wow is not None]
    down = sorted(with_wow, key=lambda a: a.wow)[:5]
    up = sorted(with_wow, key=lambda a: -a.wow)[:5]
    top_count = sorted(all_agg, key=lambda a: -a.count)[:3]
    out = [front_matter(f"中古GPU相場 週次レポート {day.year}年{day.month}月{day.day}日",
                        day, ["中古GPU", "週次レポート"], draft,
                        created=created, modified=modified)]
    out.append("\n{{< gpu-table-style >}}")
    out.append('\n今週の中古グラフィックボード相場の動きをまとめます。最新の相場一覧は[相場一覧ページ]({{< ref "gpu/_index.md" >}})をご覧ください。\n')
    out.append("## 今週の概要\n")
    out.append(f"- 調査対象: {shop_names(aggregates)}、合計{total:,}点")
    out.append(f"- 在庫があったモデル: {len(all_agg)}モデル / 全{len(models)}モデル")
    out.append("- 件数が多かったモデル: " + "、".join(
        f"{a.model.label}（{a.count}点）" for a in top_count))
    for title, group in [("値下がりが大きかったモデル", down),
                         ("値上がりが大きかったモデル", up)]:
        if not group:
            continue
        out.append(f"\n## {title}\n")
        out.append("| モデル | VRAM | 中央値 | 先週比 | 件数 |")
        out.append("|---|---:|---:|---:|---:|")
        for a in group:
            out.append(f"| {a.model.chip} | {a.model.vram_gb}GB "
                       f"| {yen(a.median_price)} | {wow_cell(a.wow)} | {a.count} |")
    out.append("\n## 調査条件\n")
    out.append(f"在庫あり、ジャンク・訳あり除外、税込価格。保証期間は{warranty_text(aggregates)}です。")
    return "\n".join(out) + "\n" + yahoo_credit(aggregates)


def chart_data(model: Model, history: list[dict]) -> dict:
    weekly = []
    for r in sorted([r for r in history
                     if r["slug"] == model.slug and r["shop"] == "all"],
                    key=lambda r: r["week"]):
        if int(r["count"]) == 0:
            continue  # 在庫ゼロ週は欠測としてグラフから外す
        weekly.append({"date": r["week"], "median": int(r["median_price"]),
                       "min": int(r["min_price"]), "count": int(r["count"])})
    return {"model": model.label, "weekly": weekly[-52:]}


# ---------- git ----------

def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=check)


def commit_and_push(repo: Path, day: date, push: bool) -> bool:
    """生成物をコミットする。差分がなければ何もしない。"""
    git(repo, "add", "content/gpu", "data/gpu", "tools/gpu-price/history.csv")
    status = git(repo, "status", "--porcelain", "--",
                 "content/gpu", "data/gpu", "tools/gpu-price/history.csv")
    if not status.stdout.strip():
        logging.info("差分なし。コミットしない")
        return False
    git(repo, "commit", "-m", f"中古GPU相場を更新 ({day.isoformat()})")
    logging.info("コミットした")
    if push:
        git(repo, "pull", "--rebase")
        git(repo, "push")
        logging.info("pushした (Cloudflare Pagesがデプロイする)")
    return True


# ---------- 実地取得テスト (1モデルだけ) ----------

def find_model(models: list[Model], query: str) -> Model | None:
    """slug (rtx-4070-12gb) か表示名 (RTX 4070 12GB) でモデルを探す。"""
    q = query.strip().lower()
    for model in models:
        if q in (model.slug.lower(), model.label.lower()):
            return model
    return None


def format_probe(model: Model, shop_name: str, listings: list[dict],
                 url: str) -> str:
    """probe の結果を、試行集計と見比べやすい形に整える。"""
    lines = [f"{shop_name} / {model.label} ({model.slug})",
             f"取得URL: {url}"]
    if not listings:
        lines.append("件数: 0件")
        lines.append("在庫ゼロか、取得・パースに失敗している可能性がある。"
                     "上のURLをブラウザで開いて「全N件」の表示と見比べてほしい。")
        return "\n".join(lines)
    prices = sorted(int(item["price"]) for item in listings)
    ranks: dict[str, int] = defaultdict(int)
    for item in listings:
        ranks[item.get("rank") or "不明"] += 1
    rank_text = "、".join(f"{rank}:{ranks[rank]}件"
                           for rank in sorted(ranks))
    lines.append(f"件数: {len(prices)}件 (ランク内訳 {rank_text})")
    lines.append(f"最安値: {yen(prices[0])} / 中央値: {yen(median_int(prices))} "
                 f"/ 最高値: {yen(prices[-1])}")
    lines.append("最安5件:")
    for item in sorted(listings, key=lambda x: int(x["price"]))[:5]:
        rank = item.get("rank") or "不明"
        lines.append(f"  {yen(int(item['price']))} 状態{rank} {item['url']}")
    return "\n".join(lines)


def run_probe(shop: str, model_query: str) -> int:
    """1店舗・1モデル分だけ実際に取得して要約を表示する。何も書かない。"""
    models = load_models()
    model = find_model(models, model_query)
    if model is None:
        logging.error("モデルが見つからない: %s (slug例: rtx-4070-12gb)",
                      model_query)
        return 2
    if shop in ("pc-koubou", "janpara", "sofmap"):
        # パソコン工房は全件スクロール取得のため、全モデル分を取得して
        # 合計とモデル別件数を表示し、指定モデルの詳細も出す。何も書かない
        from adapters import janpara, pc_koubou, sofmap
        adapter = {"pc-koubou": pc_koubou, "janpara": janpara,
                   "sofmap": sofmap}[shop]
        listings = adapter.fetch_listings()
        counts: dict[str, int] = defaultdict(int)
        for item in listings:
            counts[f"{item['chip']} {item['vram_gb']}GB"] += 1
        print(f"{SHOPS[shop]['name']} / 対象モデル合計: {len(listings)}件 "
              f"({len(counts)}モデル)")
        for label, count in sorted(counts.items(), key=lambda kv: -kv[1]):
            print(f"  {label}: {count}件")
        mine = [item for item in listings
                if item["chip"] == model.chip
                and int(item["vram_gb"]) == model.vram_gb]
        print()
        print(format_probe(model, SHOPS[shop]["name"], mine,
                           getattr(adapter, "CATEGORY_URLS", [""])[0]
                           if shop == "pc-koubou" else
                           getattr(adapter, "STORE_URL",
                                   "https://store.shopping.yahoo.co.jp/janpara/")))
        return 0 if listings else 1
    from adapters import dospara
    url = dospara.build_url(model.chip, model.vram_gb)
    listings = dospara.fetch_model(model.chip, model.vram_gb)
    print(format_probe(model, SHOPS["dospara"]["name"], listings, url))
    return 0 if listings else 1



def recover_history(repo: Path, models: list[Model], day: date) -> int:
    """生成済みモデル別ページ+相場一覧から history.csv を復元する。

    店舗別の最高値はmdに残っていないため空欄になる (全店最高値は相場一覧から復元)。
    """
    shop_by_name = {v["name"]: k for k, v in SHOPS.items()}
    aggregates: list[Aggregate] = []
    # 相場一覧から全店最高値を拾う
    index_text = (repo / "content/gpu/_index.md").read_text(encoding="utf-8")
    max_by_slug: dict[str, int] = {}
    for m in re.finditer(r'ref "gpu/([a-z0-9-]+)\.md".*?stack "([\d,]+)円"',
                         index_text):
        max_by_slug[m.group(1)] = int(m.group(2).replace(",", ""))
    for m in re.finditer(r'ref "gpu/([a-z0-9-]+)\.md".*?\| ([\d,]+)円 \|\s*$',
                         index_text, re.M):
        max_by_slug[m.group(1)] = int(m.group(2).replace(",", ""))
    for model in models:
        page = repo / f"content/gpu/{model.slug}.md"
        if not page.exists():
            continue
        text = page.read_text(encoding="utf-8")
        for line in text.splitlines():
            m = re.match(r"\| \*{0,2}([^*|]+?)\*{0,2} \| (\d+) \| "
                         r"([\d,]+)円 \| ([\d,]+)円 \|", line)
            if not m or m.group(1).strip() not in shop_by_name:
                continue
            shop = shop_by_name[m.group(1).strip()]
            aggregates.append(Aggregate(
                model=model, shop=shop, count=int(m.group(2)),
                min_price=int(m.group(3).replace(",", "")),
                median_price=int(m.group(4).replace(",", "")),
                max_price=max_by_slug.get(model.slug) if shop == "all" else None))
    if not aggregates:
        logging.error("生成済みmdから復元できる行がなかった")
        return 1
    history_path = repo / "tools/gpu-price/history.csv"
    history_path.parent.mkdir(parents=True, exist_ok=True)
    if history_path.exists():
        history_path.rename(history_path.with_suffix(".csv.bak"))
    append_history(history_path, day.isoformat(), aggregates, models, force=True)
    total = sum(a.count for a in aggregates if a.shop == "all")
    logging.info("history.csv を復元した: %s 分、合計%d点 (店舗別最高値は空欄)",
                 day.isoformat(), total)
    return 0



def write_pages(repo: Path, aggregates: list[Aggregate], models: list[Model],
                history: list[dict], day: date, draft: bool) -> None:
    """全ページを書き出す。既存ページの作成日時 (date) は保持し、
    更新日時 (lastmod) だけ生成日時にする。"""
    gpu_dir = repo / "content/gpu"
    (gpu_dir / "report").mkdir(parents=True, exist_ok=True)
    (repo / "data/gpu").mkdir(parents=True, exist_ok=True)
    now = datetime.now(JST)
    index_path = gpu_dir / "_index.md"
    index_path.write_text(
        render_index(aggregates, models, day, draft,
                     created=existing_created(index_path), modified=now),
        encoding="utf-8")
    for model in models:
        page_path = gpu_dir / f"{model.slug}.md"
        page_path.write_text(
            render_model_page(model, aggregates, history, day, draft,
                              created=existing_created(page_path), modified=now),
            encoding="utf-8")
        (repo / f"data/gpu/{model.slug}.json").write_text(
            json.dumps(chart_data(model, history), ensure_ascii=False,
                       indent=2) + "\n", encoding="utf-8")
    report_path = gpu_dir / f"report/{day.isoformat()}.md"
    report_path.write_text(
        render_report(aggregates, models, day, draft,
                      created=existing_created(report_path), modified=now),
        encoding="utf-8")

# ---------- main ----------

def collect(args) -> list[Aggregate]:
    models = load_models()
    if args.fixture:
        return aggregates_from_fixture(Path(args.fixture), models)
    # 実運用: 店舗アダプタから掲載を集める (adapters/ 参照)
    from adapters import dospara, janpara, pc_koubou, sofmap
    adapters = {"dospara": dospara, "pc-koubou": pc_koubou,
                "janpara": janpara, "sofmap": sofmap}
    listings: list[dict] = []
    for shop in args.shops.split(","):
        shop = shop.strip()
        if shop not in adapters:
            raise SystemExit(f"未知の店舗: {shop} (dospara, pc-koubou, janpara, sofmap のいずれか)")
        listings.extend(adapters[shop].fetch_listings())
    return aggregate_listings(listings, models)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", help="sites-www のクローン先 (--probe 時は不要)")
    p.add_argument("--probe", choices=["dospara", "pc-koubou", "janpara", "sofmap"],
                   help="実地取得テスト: 指定店舗の1モデル分だけ取得して要約を表示する")
    p.add_argument("--model", default="rtx-4070-12gb",
                   help="--probe の対象モデル slug (既定: rtx-4070-12gb)")
    p.add_argument("--fixture", help="集計済みJSONフィクスチャを使う (試行集計など)")
    p.add_argument("--recover-history", action="store_true",
                   help="生成済みmdから history.csv を復元する (取得なし)")
    p.add_argument("--render-only", action="store_true",
                   help="取得せず history.csv の最新週からmdだけ再生成する")
    p.add_argument("--shops", default="dospara,pc-koubou,janpara,sofmap",
                   help="取得する店舗 (カンマ区切り。例: dospara のみ)")
    p.add_argument("--date", help="集計日 YYYY-MM-DD (既定: 今日 JST)")
    p.add_argument("--dry-run", action="store_true",
                   help="生成内容を標準出力に要約するだけで、ファイルに書かない")
    p.add_argument("--draft", action="store_true",
                   help="生成mdを draft = true にする (確認用)")
    p.add_argument("--commit", action="store_true", help="生成後にgitコミットする")
    p.add_argument("--push", action="store_true", help="コミット後にpushする")
    p.add_argument("--force", action="store_true",
                   help="同じ週の履歴があっても上書きする")
    p.add_argument("--min-total", type=int, default=100,
                   help="合計件数がこれ未満なら異常として中止 (既定100)")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.probe:
        return run_probe(args.probe, args.model)
    if not args.repo:
        p.error("--repo が必要 (--probe の時だけ省略できる)")

    repo = Path(args.repo).expanduser().resolve()
    day = date.fromisoformat(args.date) if args.date else datetime.now(JST).date()
    week = day.isoformat()
    models = load_models()

    lock_path = HERE / ".gpu-price.lock"
    lock_file = lock_path.open("w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logging.error("別の実行が走っているため中止")
        return 1

    if args.recover_history:
        return recover_history(repo, models, day)
    if args.render_only:
        history_path = repo / "tools/gpu-price/history.csv"
        history = read_history(history_path)
        if not history:
            logging.error("history.csv が空のため再生成できない")
            return 1
        week = max(r["week"] for r in history)
        day = date.fromisoformat(week)
        by_slug = {m.slug: m for m in models}
        aggregates = []
        for r in history:
            if r["week"] != week or int(r["count"]) == 0:
                continue
            aggregates.append(Aggregate(
                model=by_slug[r["slug"]], shop=r["shop"],
                count=int(r["count"]),
                min_price=int(r["min_price"]) if r["min_price"] else None,
                median_price=int(r["median_price"]) if r["median_price"] else None,
                max_price=int(r["max_price"]) if r["max_price"] else None))
        apply_wow(aggregates, previous_medians(history, week))
        write_pages(repo, aggregates, models, history, day, args.draft)
        logging.info("再生成完了 (取得なし): %s 分", week)
        return 0

    aggregates = collect(args)
    total = sum(a.count for a in aggregates if a.shop == "all")
    logging.info("集計: 合計%d点", total)
    if total < args.min_total:
        logging.error("合計%d点が下限%d点未満。取得失敗の疑いがあるため中止",
                      total, args.min_total)
        return 1

    history_path = repo / "tools/gpu-price/history.csv"
    if args.dry_run:
        # dry-run では同梱の履歴サンプルがあればそれで先週比を試算する
        sample = HERE / "history.csv"
        history = read_history(sample if sample.exists() else history_path)
    else:
        history = read_history(history_path)
    apply_wow(aggregates, previous_medians(history, week))

    if args.dry_run:
        print(render_index(aggregates, models, day, draft=True))
        print(f"# dry-run: 合計{total}点、ファイルには書いていない")
        return 0

    history_path.parent.mkdir(parents=True, exist_ok=True)
    append_history(history_path, week, aggregates, models, force=args.force)
    history = read_history(history_path)

    write_pages(repo, aggregates, models, history, day, args.draft)
    logging.info("生成完了: content/gpu/_index.md, モデル別%dページ, report/%s.md",
                 len(models), week)

    if args.commit or args.push:
        commit_and_push(repo, day, push=args.push)
    return 0


if __name__ == "__main__":
    sys.exit(main())
