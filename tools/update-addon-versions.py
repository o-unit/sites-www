#!/usr/bin/env python3
"""bdspackman の出力をもとに Hugo ページのアドオンバージョンを更新する。

- ページ駆動: Markdown 内の「バージョン表記のあるリスト項目」だけを対象にする
- 照合はパックの name フィールドとの完全一致トークンのみ（タイポは吸収しない）
- 既定は dry-run。--write でファイルに反映する

--game-root は itzg/docker-minecraft-bedrock-server の標準レイアウト
（compose の `./data:/data`）を既定値にしてある。判定はフラグではなく構造で行う:
`<game-root>/server.properties` があれば単一、なければ配下のディレクトリを走査する。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import unified_diff
from pathlib import Path

JST = timezone(timedelta(hours=9))

# itzg/docker-minecraft-bedrock-server の compose 例は volumes: ./data:/data
DEFAULT_GAME_ROOT = Path("./data")
DEFAULT_CONTENT_ROOT = Path(__file__).resolve().parent.parent / "content" / "minecraft"

# Bedrock Dedicated Server のディレクトリと判定するための痕跡
BEDROCK_MARKERS = ("worlds", "behavior_packs", "valid_known_packs.json")

# name から取り除く装飾語（BP/RP の別や定型句）
STOPWORDS = {
    "bp", "rp", "behavior", "behaviour", "resource", "pack", "packs",
    "do", "not", "translate", "addon", "edition",
    "compatibility", "with", "achievements", "and",
}

ENTRY_RE = re.compile(
    r"^- \[(?P<name>[^\]]+)\]\((?P<url>[^)]+)\)\s+v(?P<ver>\d+(?:\.\d+)*)\s*$"
)
LASTMOD_RE = re.compile(r"^(?P<pre>lastmod\s*=\s*')(?P<val>[^']*)(?P<post>'.*)$")
DATE_NOTE_RE = re.compile(r"(※バージョンは)(\d{2}/\d{2}/\d{2})(時点の情報です。)")
LINE_END_RE = re.compile(r"(\r\n|\n|\r)$")
VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)*$")

EXIT_OK = 0
EXIT_UPDATED = 10
EXIT_REVIEW = 2
EXIT_ERROR = 1


# --------------------------------------------------------------------------
# データ構造
# --------------------------------------------------------------------------

@dataclass
class Pack:
    type: str
    version: str
    dir_name: str
    name: str


@dataclass
class Entry:
    index: int          # 0 始まりの行番号
    name: str
    url: str
    version: str
    verdict: str = ""   # 更新 / 変更なし / 要確認
    new_version: str = ""
    detail: str = ""


@dataclass
class PageResult:
    path: Path
    instance: str
    level_name: str
    entries: list[Entry] = field(default_factory=list)
    unmatched: list[list[Pack]] = field(default_factory=list)  # サーバのみ
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    diff: list[str] = field(default_factory=list)
    updated: bool = False


# --------------------------------------------------------------------------
# 正規化と照合
# --------------------------------------------------------------------------

def normalize(text: str) -> list[str]:
    """パック名・ページ表記を比較可能なトークン列に変換する。"""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"§.", "", text)                      # カラーコード
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)    # [BP] (Compatibility...)
    text = text.lower()
    text = re.sub(r"['\u2018\u2019\u02bc]", "", text)    # アポストロフィは消す
    text = re.sub(r"\bv?\d+(?:\.\d+)+\b", " ", text)     # バージョン表記
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return [t for t in text.split() if t and t not in STOPWORDS]


def f1_score(page_tokens: list[str], pack_tokens: list[str]) -> float:
    if not page_tokens or not pack_tokens:
        return 0.0
    recall = sum(1 for t in page_tokens if t in pack_tokens) / len(page_tokens)
    precision = sum(1 for p in pack_tokens if p in page_tokens) / len(pack_tokens)
    if recall == 0.0 or precision == 0.0:
        return 0.0
    return 2 * recall * precision / (recall + precision)


def match_score(page_tokens: list[str], pack_tokens: list[str]) -> tuple[float, str]:
    """先頭語（作者名など）を1つだけ無視する再試行を含めてスコアを返す。"""
    score = f1_score(page_tokens, pack_tokens)
    if score < 1.0 and len(page_tokens) >= 3:
        dropped = f1_score(page_tokens[1:], pack_tokens)
        if dropped > score:
            return dropped, "先頭語を無視"
    return score, ""


def group_packs(packs: list[Pack]) -> dict[str, list[Pack]]:
    """同一 name（= BP/RP ペア）を1グループにまとめる。"""
    groups: dict[str, list[Pack]] = {}
    for pack in packs:
        key = " ".join(normalize(pack.name)) or pack.dir_name
        groups.setdefault(key, []).append(pack)
    return groups


def group_version(packs: list[Pack]) -> str:
    return max((p.version for p in packs), key=semver_key)


def strip_colors(text: str) -> str:
    return re.sub(r"§.", "", text).strip()


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def semver_key(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in version.split("."))


def resolve_entry(entry: Entry, groups: dict[str, list[Pack]]) -> tuple[list[Pack] | None, str]:
    """ページ項目に対応するパックのグループを返す。(グループ, 理由)"""
    page_tokens = normalize(entry.name)
    scored: list[tuple[float, str, list[Pack], str]] = []
    for key, packs in groups.items():
        score, note = match_score(page_tokens, key.split())
        scored.append((score, note, packs, key))
    scored.sort(key=lambda x: (-x[0], x[3]))

    best = scored[0] if scored else None
    if best is None or best[0] < 1.0:
        return None, "サーバ内に該当パックなし"
    if len(scored) > 1 and scored[1][0] >= 1.0:
        return None, "複数のパックに一致（曖昧）"
    if best[1]:
        entry.detail = best[1]
    return best[2], ""


# --------------------------------------------------------------------------
# bdspackman / server.properties
# --------------------------------------------------------------------------

def read_level_name(props_path: Path) -> str | None:
    for line in props_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("level-name="):
            value = line.split("=", 1)[1].strip()
            return value or None
    return None


@dataclass
class Instance:
    label: str       # 表示用
    cwd: Path        # bdspackman の作業ディレクトリ
    serverdir: str   # bdspackman -serverdir に渡す値


def looks_like_bedrock(path: Path) -> bool:
    if any((path / marker).exists() for marker in BEDROCK_MARKERS):
        return True
    return any(path.glob("bedrock_server*"))


def discover_instances(game_root: Path) -> tuple[list[Instance], list[str], str]:
    """構造から単一／複数モードを判定してインスタンスを返す。

    戻り値: (インスタンス一覧, スキップ理由の一覧, 補足メッセージ)
    """
    root = game_root.expanduser().resolve()
    skipped: list[str] = []

    if (root / "server.properties").is_file():
        note = f"{game_root} に server.properties があるため単一モードで処理します"
        nested = [
            p.parent.name for p in root.glob("*/server.properties")
            if not p.parent.name.startswith(".")
        ]
        if nested:
            note += f"（配下の {len(nested)} ディレクトリは対象外）"
        return [Instance(label=str(game_root), cwd=root.parent, serverdir=root.name)], skipped, note

    found: list[Instance] = []
    for props in sorted(root.glob("*/server.properties")):
        name = props.parent.name
        if name.startswith("."):
            skipped.append(f"{name}: 隠しディレクトリのためスキップ")
            continue
        if not looks_like_bedrock(props.parent):
            skipped.append(f"{name}: Bedrock のデータと判定できないためスキップ")
            continue
        found.append(Instance(label=name, cwd=root, serverdir=name))
    return found, skipped, ""


def fetch_packs(binary: str, game_root: Path, instance: str) -> list[Pack]:
    proc = subprocess.run(
        [binary, "-serverdir", instance, "-dirname", "-lang", "en_US", "-format", "json"],
        cwd=game_root, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"bdspackman が異常終了しました (exit={proc.returncode}): {proc.stderr.strip()}"
        )
    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"bdspackman の出力を JSON として解釈できません: {exc}") from exc
    if not isinstance(raw, list):
        raise RuntimeError("bdspackman の出力が配列ではありません")

    packs: list[Pack] = []
    for item in raw:
        if item.get("status") != "ON":
            continue
        version = str(item.get("version", ""))
        if not VERSION_RE.match(version):
            continue
        packs.append(Pack(
            type=str(item.get("type", "")),
            version=version,
            dir_name=str(item.get("dirName", "")),
            name=str(item.get("name", "")),
        ))
    return packs


# --------------------------------------------------------------------------
# Markdown 処理
# --------------------------------------------------------------------------

def parse_entries(lines: list[str]) -> list[Entry]:
    entries: list[Entry] = []
    for index, raw in enumerate(lines):
        body = LINE_END_RE.sub("", raw)
        m = ENTRY_RE.match(body)
        if m:
            entries.append(Entry(index=index, name=m.group("name"),
                                 url=m.group("url"), version=m.group("ver")))
    return entries


def replace_line_version(raw: str, new_version: str) -> str:
    body = LINE_END_RE.sub("", raw)
    ending = raw[len(body):]
    m = ENTRY_RE.match(body)
    assert m is not None
    body = f"{body[:m.start('ver')]}{new_version}{body[m.end('ver'):]}"
    return body + ending


def update_metadata(lines: list[str], now: datetime) -> list[str]:
    """lastmod とバージョン情報の日付を更新する（該当行がある時だけ）。"""
    lastmod_value = now.strftime("%Y-%m-%dT%H:%M:%S+09:00")
    date_note = now.strftime("%y/%m/%d")
    result: list[str] = []
    for raw in lines:
        body = LINE_END_RE.sub("", raw)
        ending = raw[len(body):]
        m = LASTMOD_RE.match(body)
        if m:
            result.append(f"{m.group('pre')}{lastmod_value}{m.group('post')}{ending}")
            continue
        if DATE_NOTE_RE.search(body):
            result.append(DATE_NOTE_RE.sub(rf"\g<1>{date_note}\g<3>", body) + ending)
            continue
        result.append(raw)
    return result


def process_page(path: Path, instance: str, level_name: str,
                 packs: list[Pack], now: datetime, write: bool) -> PageResult:
    result = PageResult(path=path, instance=instance, level_name=level_name)

    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    entries = parse_entries(lines)
    if not entries:
        return result
    result.entries = entries

    groups = group_packs(packs)
    matched_keys: set[str] = set()

    for entry in entries:
        resolved, reason = resolve_entry(entry, groups)
        if resolved is None:
            entry.verdict = "要確認"
            entry.detail = reason
            result.warnings.append(f"{entry.name}: {reason}")
            continue

        matched_keys.add(" ".join(normalize(resolved[0].name)) or resolved[0].dir_name)
        versions = {p.version for p in resolved}
        if len(versions) > 1:
            result.warnings.append(
                f"{entry.name}: BP/RP でバージョンが不一致 {sorted(versions, key=semver_key)}"
            )
        new_version = group_version(resolved)
        entry.new_version = new_version
        if new_version == entry.version:
            entry.verdict = "変更なし"
        elif semver_key(new_version) < semver_key(entry.version):
            entry.verdict = "要確認"
            entry.detail = f"ダウングレード v{entry.version} -> v{new_version}"
            result.warnings.append(f"{entry.name}: {entry.detail}")
        else:
            entry.verdict = "更新"

    # JSON にしか無いパック（ページ未記載）
    result.unmatched = [packs for key, packs in groups.items() if key not in matched_keys]

    updates = [e for e in entries if e.verdict == "更新"]
    if updates:
        new_lines = list(lines)
        for entry in updates:
            new_lines[entry.index] = replace_line_version(new_lines[entry.index],
                                                          entry.new_version)
        new_lines = update_metadata(new_lines, now)
        new_text = "".join(new_lines)
        if new_text != text:
            result.updated = True
            if write:
                path.write_text(new_text, encoding="utf-8")
            result.diff = list(unified_diff(
                text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{path.name}", tofile=f"b/{path.name}",
            ))
    return result


# --------------------------------------------------------------------------
# レポート
# --------------------------------------------------------------------------

def report(result: PageResult, write: bool) -> None:
    rel = f"{result.instance} -> {result.path.name}"
    if not result.entries:
        print(f"\n=== {rel} ===\n  バージョン記載なし: 対象外")
        return

    print(f"\n=== {rel} ===")
    for entry in result.entries:
        if entry.verdict == "更新":
            detail = f"v{entry.version} -> v{entry.new_version}"
        elif entry.verdict == "変更なし":
            detail = f"v{entry.version}"
        else:
            detail = f"v{entry.version} ({entry.detail})"
        note = f"  [{entry.detail}]" if entry.detail and entry.verdict == "更新" else ""
        print(f"  {pad(entry.verdict, 8)} {pad(entry.name, 30)} {detail}{note}")

    if result.unmatched:
        print("  -- サーバのみ（ページ未記載） --")
        for packs in result.unmatched:
            types = "/".join(sorted({p.type for p in packs}))
            print(f"     {types:<5} {group_version(packs):<8} {strip_colors(packs[0].name)}")

    if result.diff:
        print()
        sys.stdout.writelines(result.diff)
        if write:
            print("  (書き換え済み)")
        else:
            print("  (dry-run: 書き換えていません)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="ファイルに反映する")
    parser.add_argument("--game-root", type=Path, default=DEFAULT_GAME_ROOT,
                        help="サーバのデータディレクトリ、またはインスタンスを並べた親ディレクトリ"
                             " (既定: ./data)")
    parser.add_argument("--content-root", type=Path, default=DEFAULT_CONTENT_ROOT)
    parser.add_argument("--bdspackman", default="bdspackman")
    args = parser.parse_args(argv)

    now = datetime.now(JST)
    results: list[PageResult] = []
    errors: list[str] = []

    instances, skipped, note = discover_instances(args.game_root)
    if note:
        print(f"※ {note}")
    if skipped:
        print("--- スキップ ---")
        for reason in skipped:
            print(f"  {reason}")
    if not instances:
        print(
            f"サーバが見つかりません: {args.game_root}\n"
            "  server.properties があるディレクトリ（例: compose の ./data）か、"
            "その親ディレクトリを --game-root で指定してください。",
            file=sys.stderr,
        )
        return EXIT_ERROR

    for inst in instances:
        props = inst.cwd / inst.serverdir / "server.properties"
        level_name = read_level_name(props)
        if not level_name:
            errors.append(f"{inst.label}: server.properties に level-name がありません")
            continue
        page = args.content_root / f"{level_name.lower()}.md"
        if not page.exists():
            print(f"\n=== {inst.label} -> {page.name} ===\n  ページがありません: 対象外")
            continue
        try:
            packs = fetch_packs(args.bdspackman, inst.cwd, inst.serverdir)
        except (RuntimeError, OSError) as exc:
            errors.append(f"{inst.label}: {exc}")
            continue
        result = process_page(page, inst.label, level_name, packs, now, args.write)
        results.append(result)
        report(result, args.write)

    updated = [r for r in results if r.updated]
    warned = [r for r in results if r.warnings]

    print("\n--- まとめ ---")
    print(f"  更新: {len(updated)} ファイル / 要確認: {sum(len(r.warnings) for r in results)} 件"
          f" / エラー: {len(errors)} 件")
    for err in errors:
        print(f"  ERROR {err}", file=sys.stderr)
    if updated and not args.write:
        print("  反映するには --write を付けて再実行してください。")

    if errors:
        return EXIT_ERROR
    if warned:
        return EXIT_REVIEW
    if updated:
        return EXIT_UPDATED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
