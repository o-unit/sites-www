#!/usr/bin/env python3
"""bdspackman / プラグイン jar の情報をもとに Hugo ページのアドオンバージョンを更新する。

- ページ駆動: Markdown 内の「バージョン表記のあるリスト項目」だけを対象にする
- 照合はパック名（Bedrock は name、Java は plugin.yml の name）との完全一致トークンのみ
- 既定は dry-run。--write でファイルに反映する
- 対象範囲をコメント行で囲んで指定できる（履歴セクションなどを外に置く）:
  `<!-- update-addon-versions: target-start -->` ～ `<!-- update-addon-versions: target-end -->`
  Hugo コメント `{{/* ... */}}` でも可。マーカーが無いページは従来どおり全行を対象にする。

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
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import unified_diff
from pathlib import Path

JST = timezone(timedelta(hours=9))

# itzg/docker-minecraft-bedrock-server の compose 例は volumes: ./data:/data
DEFAULT_GAME_ROOT = Path("./data")
DEFAULT_CONTENT_ROOT = Path(__file__).resolve().parent.parent / "content" / "minecraft"

# サーバの種類を判定するための痕跡
BEDROCK_MARKERS = ("worlds", "behavior_packs", "valid_known_packs.json")
JAVA_MARKERS = ("plugins", "mods")

# Java の実装判定と、収集処理を差し替えるための区分
JAVA_PLATFORM_LABELS = {
    "purpur": "Purpur (Paper系)",
    "paper": "Paper",
    "spigot": "Spigot/Bukkit系",
    "fabric": "Fabric",
    "forge": "Forge",
    "neoforge": "NeoForge",
    "vanilla": "Mojang公式 (Vanilla)",
    "unknown": "Java（実装不明）",
}
PLUGIN_PLATFORMS = {"purpur", "paper", "spigot"}
# 今後 Fabric / Forge / NeoForge / Vanilla の Collector を追加する
SUPPORTED_JAVA_PLATFORMS = PLUGIN_PLATFORMS

# name から取り除く装飾語（BP/RP の別や定型句）
STOPWORDS = {
    "bp", "rp", "behavior", "behaviour", "resource", "pack", "packs",
    "do", "not", "translate", "addon", "edition",
    "compatibility", "with", "achievements", "and",
}

# Java のプラグイン情報が入っているファイル（優先順）
PLUGIN_METADATA = ("plugin.yml", "paper-plugin.yml", "bungee.yml", "velocity-plugin.json")

BEDROCK_ENTRY_RE = re.compile(
    r"^- \[(?P<name>[^\]]+)\]\((?P<url>[^)]+)\)\s+v(?P<ver>\d+(?:\.\d+)*)\s*$"
)
JAVA_ENTRY_RE = re.compile(
    r"^- \[(?P<name>[^\]]+)\]\((?P<url>[^)]+)\)\s+(?P<ver>\S.*?)\s*$"
)
SERVER_ENTRY_RE = re.compile(
    r"^- \[(?P<name>[^\]]+)\]\((?P<url>[^)]+)\)\s+version\s+(?P<mc>\S+)\s+build\s+(?P<build>\d+)\s*$"
)
TAIL_RE = re.compile(r"^(?P<head>- \[[^\]]+\]\([^)]+\)\s+)(?P<tail>.*)$")
LASTMOD_RE = re.compile(r"^(?P<pre>lastmod\s*=\s*')(?P<val>[^']*)(?P<post>'.*)$")
DATE_NOTE_RE = re.compile(r"(※バージョンは)(\d{2}/\d{2}/\d{2})(時点の情報です。)")
# 自動更新の対象範囲を示すマーカー（Hugo / HTML コメント両対応）
#   <!-- update-addon-versions: target-start -->
#   <!-- update-addon-versions: target-end -->
# マーカーがあれば、その範囲内だけを解析対象にする（外側は履歴など自由に書ける）。
# マーカーが無ければ従来どおり全行が対象。target-end を省略すると末尾までが対象。
TARGET_START_RE = re.compile(
    r"^\s*(?:\{\{/\*|<!--)\s*update-addon-versions:\s*target-start\s*(?:\*/}}|-->)\s*$",
    re.I,
)
TARGET_END_RE = re.compile(
    r"^\s*(?:\{\{/\*|<!--)\s*update-addon-versions:\s*target-end\s*(?:\*/}}|-->)\s*$",
    re.I,
)
LINE_END_RE = re.compile(r"(\r\n|\n|\r)$")
VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)*$")
NUMERIC_PREFIX_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)")

EXIT_OK = 0
EXIT_UPDATED = 10
EXIT_REVIEW = 2
EXIT_ERROR = 1


# --------------------------------------------------------------------------
# データ構造
# --------------------------------------------------------------------------

@dataclass
class Pack:
    type: str          # BP / RP / PLUGIN
    version: str
    name: str
    source: str = ""   # dirName や jar ファイル名


@dataclass
class ServerSoftware:
    name: str          # 例: Purpur
    mc: str            # 例: 26.2
    build: str         # 例: 2633


@dataclass
class Instance:
    path: Path
    label: str
    edition: str       # bedrock / java
    platform: str = ""  # java: purpur / paper / fabric / forge / vanilla など


@dataclass
class Entry:
    index: int          # 0 始まりの行番号
    name: str
    url: str
    version: str        # ページに書かれているバージョン表記（そのまま）
    kind: str = "plugin"  # plugin / server
    verdict: str = ""   # 更新 / 変更なし / 要確認
    new_version: str = ""
    detail: str = ""


@dataclass
class PageResult:
    path: Path
    instance: str
    level_name: str
    edition: str
    platform: str = ""
    entries: list[Entry] = field(default_factory=list)
    unmatched: list[list[Pack]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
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
    """同一 name（Bedrock の BP/RP ペアなど）を1グループにまとめる。"""
    groups: dict[str, list[Pack]] = {}
    for pack in packs:
        key = " ".join(normalize(pack.name)) or pack.source
        groups.setdefault(key, []).append(pack)
    return groups


def version_key(version: str) -> tuple[int, ...]:
    """比較用の数値キー。'1.5.2 [build 141]' や 'V1.0' にも耐える。"""
    m = NUMERIC_PREFIX_RE.match(version.strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else (0,)


def group_version(packs: list[Pack]) -> str:
    return max((p.version for p in packs), key=version_key)


def strip_colors(text: str) -> str:
    return re.sub(r"§.", "", text).strip()


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def resolve_entry(entry: Entry, groups: dict[str, list[Pack]],
                  edition: str) -> tuple[list[Pack] | None, str]:
    """ページ項目に対応するパックのグループを返す。(グループ, 理由)"""
    page_tokens = normalize(entry.name)
    scored: list[tuple[float, str, list[Pack], str]] = []
    for key, packs in groups.items():
        score, note = match_score(page_tokens, key.split())
        scored.append((score, note, packs, key))
    scored.sort(key=lambda x: (-x[0], x[3]))

    if not scored or scored[0][0] < 1.0:
        return None, "サーバ内に該当パックなし"
    if len(scored) > 1 and scored[1][0] >= 1.0:
        return None, "複数のパックに一致（曖昧）"

    best_score, note, packs, _ = scored[0]
    if edition == "java" and len(packs) > 1:
        files = ", ".join(p.source for p in packs)
        return None, f"jarが複数あります（{files}）"
    if note:
        entry.detail = note
    return packs, ""


# --------------------------------------------------------------------------
# サーバの検出
# --------------------------------------------------------------------------

def read_level_name(props_path: Path) -> str | None:
    for line in props_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("level-name="):
            value = line.split("=", 1)[1].strip()
            return value or None
    return None


def looks_like_bedrock(path: Path) -> bool:
    if any((path / marker).exists() for marker in BEDROCK_MARKERS):
        return True
    return any(path.glob("bedrock_server*"))


def looks_like_java(path: Path) -> bool:
    if any((path / marker).is_dir() for marker in JAVA_MARKERS):
        return True
    return any(path.glob("*.jar"))


def classify(path: Path) -> str | None:
    if looks_like_bedrock(path):
        return "bedrock"
    if looks_like_java(path):
        return "java"
    return None


def read_version_history_current(path: Path) -> str:
    """version_history.json の currentVersion を小文字で返す（無ければ空文字）。"""
    history = path / "version_history.json"
    if not history.is_file():
        return ""
    try:
        data = json.loads(history.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return ""
    return str(data.get("currentVersion", "")).lower()


def detect_java_platform(path: Path) -> str:
    """Java サーバの実装をディレクトリ構造と jar 名から判定する。

    Fabric / Forge / Vanilla は Collector 未実装でも、ここで事前に判定しておく。
    """
    jars = sorted(p.name.lower() for p in path.glob("*.jar") if p.is_file())

    def has_jar(*prefixes: str) -> bool:
        return any(name.startswith(prefixes) for name in jars)

    # ランチャー系を先に判定する（server.jar を同梱していても区別するため）
    if ((path / "libraries" / "net" / "neoforged" / "neoforge").is_dir()
            or has_jar("neoforge-")):
        return "neoforge"
    if ((path / "libraries" / "net" / "minecraftforge" / "forge").is_dir()
            or has_jar("forge-")):
        return "forge"
    if ((path / ".fabric").is_dir()
            or (path / "fabric-server-launch.properties").is_file()
            or (path / "libraries" / "net" / "fabricmc").is_dir()
            or has_jar("fabric-server", "fabric-loader")):
        return "fabric"

    if has_jar("purpur-") or (path / "purpur.yml").is_file():
        return "purpur"
    if (has_jar("paper-", "paperclip-")
            or (path / "config" / "paper-global.yml").is_file()
            or (path / "config" / "paper-world-defaults.yml").is_file()):
        return "paper"
    if has_jar("spigot-", "craftbukkit-") or (path / "spigot.yml").is_file():
        return "spigot"

    current = read_version_history_current(path)
    for name in ("purpur", "paper", "neoforge", "forge", "fabric", "spigot"):
        if name in current:
            return name

    if (path / "mods").is_dir():
        return "unknown"
    if any(name == "server.jar" or name.startswith("minecraft_server") for name in jars):
        return "vanilla"
    return "unknown"


def describe_platform(edition: str, platform: str) -> str:
    if edition == "bedrock":
        return "bedrock"
    label = JAVA_PLATFORM_LABELS.get(platform, platform or "unknown")
    return f"java/{platform or 'unknown'}: {label}"


def make_instance(path: Path, label: str, edition: str) -> Instance:
    platform = "bedrock" if edition == "bedrock" else detect_java_platform(path)
    return Instance(path=path, label=label, edition=edition, platform=platform)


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
        edition = classify(root)
        if edition is None:
            return [], [f"{game_root}: Bedrock / Java のデータと判定できないためスキップ"], note
        return [make_instance(root, str(game_root), edition)], skipped, note

    found: list[Instance] = []
    for props in sorted(root.glob("*/server.properties")):
        name = props.parent.name
        if name.startswith("."):
            skipped.append(f"{name}: 隠しディレクトリのためスキップ")
            continue
        edition = classify(props.parent)
        if edition is None:
            skipped.append(f"{name}: Bedrock / Java のデータと判定できないためスキップ")
            continue
        found.append(make_instance(props.parent, name, edition))
    return found, skipped, ""


# --------------------------------------------------------------------------
# パック情報の取得
# --------------------------------------------------------------------------

def fetch_bedrock_packs(instance: Instance, binary: str) -> list[Pack]:
    proc = subprocess.run(
        [binary, "-serverdir", instance.path.name, "-dirname",
         "-lang", "en_US", "-format", "json"],
        cwd=instance.path.parent, capture_output=True, text=True,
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
            name=str(item.get("name", "")),
            source=str(item.get("dirName", "")),
        ))
    return packs


def read_plugin_metadata(jar: Path) -> tuple[str | None, str | None]:
    """jar から plugin.yml 等を読み、(name, version) を返す。"""
    try:
        with zipfile.ZipFile(jar) as archive:
            names = archive.namelist()
            for candidate in PLUGIN_METADATA:
                if candidate not in names:
                    continue
                text = archive.read(candidate).decode("utf-8", "replace")
                name = re.search(r"^name:\s*[\"']?(.+?)[\"']?\s*$", text, re.M)
                version = re.search(r"^version:\s*[\"']?(.+?)[\"']?\s*$", text, re.M)
                return (name.group(1) if name else None), (version.group(1) if version else None)
    except (zipfile.BadZipFile, OSError):
        return None, None
    return None, None


def fetch_java_packs(instance: Instance, warnings: list[str]) -> list[Pack]:
    """Java サーバの実装に応じてアドオン情報を収集する（拡張ポイント）。"""
    if instance.platform in PLUGIN_PLATFORMS:
        return fetch_plugin_packs(instance, warnings)
    # Fabric / Forge / NeoForge / Vanilla の Collector は今後ここに追加する
    warnings.append(
        f"{instance.label}: {describe_platform(instance.edition, instance.platform)} は未対応です"
    )
    return []


def fetch_plugin_packs(instance: Instance, warnings: list[str]) -> list[Pack]:
    plugins = instance.path / "plugins"
    if not plugins.is_dir():
        return []

    packs: list[Pack] = []
    for jar in sorted(plugins.glob("*.jar")):
        name, version = read_plugin_metadata(jar)
        if name is None:
            warnings.append(f"{instance.label}: {jar.name} からプラグイン情報を読めません")
            continue
        if not version or "${" in version:
            m = re.search(r"-(\d+(?:\.\d+)+)", jar.stem)
            if not m:
                warnings.append(
                    f"{instance.label}: {jar.name} のバージョンを特定できません"
                    f"（plugin.yml: {version!r}）"
                )
                continue
            warnings.append(
                f"{instance.label}: {jar.name} のバージョンを jar 名から補完しました"
                f"（{m.group(1)}）"
            )
            version = m.group(1)
        packs.append(Pack(type="PLUGIN", version=version, name=name, source=jar.name))
    return packs


def fetch_server_software(instance: Instance) -> ServerSoftware | None:
    """サーバ本体（Purpur / Paper など）のバージョンを推定する。"""
    current = read_version_history_current(instance.path)
    mc_match = re.search(r"mc:\s*([^)]+)\)", current)

    if instance.platform == "purpur":
        # 例: "1.21.11-2568-f57bd86 (MC: 1.21.11)"
        build = re.search(r"-(\d+)-", current)
        if build and mc_match:
            return ServerSoftware(name="Purpur", mc=mc_match.group(1).strip(),
                                  build=build.group(1))
        # 例: purpur-26.2-2633.jar
        for jar in sorted(instance.path.glob("purpur-*.jar")):
            m = re.match(r"purpur-(.+)-(\d+)\.jar$", jar.name, re.I)
            if m:
                return ServerSoftware(name="Purpur", mc=m.group(1), build=m.group(2))
    elif instance.platform == "paper":
        # 例: "git-Paper-196 (MC: 1.21.11)"
        build = re.search(r"git-paper-(\d+)", current)
        if build and mc_match:
            return ServerSoftware(name="Paper", mc=mc_match.group(1).strip(),
                                  build=build.group(1))
        for jar in sorted(instance.path.glob("paper-*.jar")):
            m = re.match(r"paper-(.+)-(\d+)\.jar$", jar.name, re.I)
            if m:
                return ServerSoftware(name="Paper", mc=m.group(1), build=m.group(2))
    return None


# --------------------------------------------------------------------------
# Markdown 処理
# --------------------------------------------------------------------------

def parse_entries(lines: list[str], edition: str) -> list[Entry]:
    entries: list[Entry] = []
    has_markers = any(
        TARGET_START_RE.match(LINE_END_RE.sub("", raw))
        or TARGET_END_RE.match(LINE_END_RE.sub("", raw))
        for raw in lines
    )
    in_target = not has_markers
    for index, raw in enumerate(lines):
        body = LINE_END_RE.sub("", raw)
        if TARGET_START_RE.match(body):
            in_target = True
            continue
        if TARGET_END_RE.match(body):
            in_target = False
            continue
        if not in_target:
            continue
        if edition == "java":
            m = SERVER_ENTRY_RE.match(body)
            if m:
                entries.append(Entry(index=index, name=m.group("name"), url=m.group("url"),
                                     version=f"version {m.group('mc')} build {m.group('build')}",
                                     kind="server"))
                continue
            m = JAVA_ENTRY_RE.match(body)
        else:
            m = BEDROCK_ENTRY_RE.match(body)
        if m:
            entries.append(Entry(index=index, name=m.group("name"),
                                 url=m.group("url"), version=m.group("ver")))
    return entries


def replace_line_tail(raw: str, new_tail: str) -> str:
    body = LINE_END_RE.sub("", raw)
    ending = raw[len(body):]
    m = TAIL_RE.match(body)
    assert m is not None
    return f"{m.group('head')}{new_tail}{ending}"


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


def process_page(instance: Instance, page: Path, level_name: str,
                 packs: list[Pack], software: ServerSoftware | None,
                 now: datetime, write: bool) -> PageResult:
    result = PageResult(path=page, instance=instance.label, level_name=level_name,
                        edition=instance.edition, platform=instance.platform)

    text = page.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    entries = parse_entries(lines, instance.edition)
    if not entries:
        return result
    result.entries = entries

    groups = group_packs(packs)
    matched_keys: set[str] = set()

    for entry in entries:
        if entry.kind == "server":
            if software is None:
                entry.verdict = "要確認"
                entry.detail = "サーバ本体のバージョンを取得できません"
                result.warnings.append(f"{entry.name}: {entry.detail}")
                continue
            if normalize(entry.name) != normalize(software.name):
                entry.verdict = "要確認"
                entry.detail = f"サーバ本体は {software.name} です"
                result.warnings.append(f"{entry.name}: {entry.detail}")
                continue
            entry.new_version = f"version {software.mc} build {software.build}"
            entry.verdict = "変更なし" if entry.new_version == entry.version else "更新"
            continue

        resolved, reason = resolve_entry(entry, groups, instance.edition)
        if resolved is None:
            entry.verdict = "要確認"
            entry.detail = reason
            result.warnings.append(f"{entry.name}: {reason}")
            continue

        matched_keys.add(" ".join(normalize(resolved[0].name)) or resolved[0].source)
        versions = {p.version for p in resolved}
        if len(versions) > 1:
            result.warnings.append(
                f"{entry.name}: 複数のバージョンが混在 {sorted(versions, key=version_key)}"
            )
        new_version = group_version(resolved)
        entry.new_version = new_version
        if new_version == entry.version:
            entry.verdict = "変更なし"
        elif version_key(new_version) < version_key(entry.version):
            entry.verdict = "要確認"
            entry.detail = f"ダウングレード {entry.version} -> {new_version}"
            result.warnings.append(f"{entry.name}: {entry.detail}")
        else:
            entry.verdict = "更新"

    result.unmatched = [packs for key, packs in groups.items() if key not in matched_keys]

    updates = [e for e in entries if e.verdict == "更新"]
    if updates:
        new_lines = list(lines)
        for entry in updates:
            tail = f"v{entry.new_version}" if instance.edition == "bedrock" else entry.new_version
            new_lines[entry.index] = replace_line_tail(new_lines[entry.index], tail)
        new_lines = update_metadata(new_lines, now)
        new_text = "".join(new_lines)
        if new_text != text:
            result.updated = True
            if write:
                page.write_text(new_text, encoding="utf-8")
            result.diff = list(unified_diff(
                text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{page.name}", tofile=f"b/{page.name}",
            ))
    return result


# --------------------------------------------------------------------------
# レポート
# --------------------------------------------------------------------------

def report(result: PageResult, write: bool) -> None:
    rel = f"{result.instance} -> {result.path.name} ({describe_platform(result.edition, result.platform)})"
    if not result.entries:
        print(f"\n=== {rel} ===\n  バージョン記載なし: 対象外")
        return

    print(f"\n=== {rel} ===")
    for entry in result.entries:
        if entry.verdict == "更新":
            detail = f"{entry.version} -> {entry.new_version}"
        elif entry.verdict == "変更なし":
            detail = entry.version
        else:
            detail = f"{entry.version} ({entry.detail})"
        note = f"  [{entry.detail}]" if entry.detail and entry.verdict == "更新" else ""
        print(f"  {pad(entry.verdict, 8)} {pad(entry.name, 30)} {detail}{note}")

    if result.unmatched:
        print("  -- サーバのみ（ページ未記載） --")
        for packs in result.unmatched:
            types = "/".join(sorted({p.type for p in packs}))
            print(f"     {types:<6} {group_version(packs):<24} {strip_colors(packs[0].name)}")

    if result.diff:
        print()
        sys.stdout.writelines(result.diff)
        print("  (書き換え済み)" if write else "  (dry-run: 書き換えていません)")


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
    extra_warnings: list[str] = []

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
        props = inst.path / "server.properties"
        level_name = read_level_name(props)
        if not level_name:
            errors.append(f"{inst.label}: server.properties に level-name がありません")
            continue

        page = args.content_root / f"{level_name.lower()}.md"
        if not page.exists():
            page = args.content_root / f"{inst.path.name.lower()}.md"
        if not page.exists():
            print(f"\n=== {inst.label} -> (ページなし) ===\n  ページがありません: 対象外")
            continue

        if inst.edition == "java" and inst.platform not in SUPPORTED_JAVA_PLATFORMS:
            plat = describe_platform(inst.edition, inst.platform)
            msg = f"{inst.label}: {plat} は Collector 未対応のため対象外です"
            extra_warnings.append(msg)
            print(f"\n=== {inst.label} -> {page.name} ({plat}) ===\n  {msg}")
            continue

        warnings: list[str] = []
        software: ServerSoftware | None = None
        try:
            if inst.edition == "bedrock":
                packs = fetch_bedrock_packs(inst, args.bdspackman)
            else:
                packs = fetch_java_packs(inst, warnings)
                software = fetch_server_software(inst)
        except (RuntimeError, OSError) as exc:
            errors.append(f"{inst.label}: {exc}")
            continue

        result = process_page(inst, page, level_name, packs, software, now, args.write)
        result.warnings = warnings + result.warnings
        results.append(result)
        report(result, args.write)

    updated = [r for r in results if r.updated]
    all_warnings = [w for r in results for w in r.warnings] + extra_warnings
    warned = bool(all_warnings)

    print("\n--- まとめ ---")
    print(f"  更新: {len(updated)} ファイル / 要確認: {len(all_warnings)} 件"
          f" / エラー: {len(errors)} 件")
    for warning in all_warnings:
        print(f"  WARN {warning}", file=sys.stderr)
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
