#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集 DeepSeek Harness (dsh) 桌面端官方 CDN 直链，生成 links.json 与 README.md。

原理：
1. 从 GitHub Releases 拿到所有版本号；
2. 按官方 CDN 命名规律拼接候选地址（根目录 + stable/ 子目录）；
3. 读取官方更新 feed（stable.yml / nightly.yml）里出现的地址；
4. 读取已有 links.json 里的地址（用于复检旧链接）；
5. 对 GitHub 上存在但没找到安装包的版本，再穷举一遍带日期构建号的名字（如 x.y.z.20260924.1）；
6. 对全部候选地址做 HEAD 探测，只保留返回 200 的，写入 links.json 并生成 README.md。

只用标准库，无需安装依赖。可选环境变量 GITHUB_TOKEN 用来提高 GitHub API 配额。
"""

from __future__ import annotations

import datetime as dt
import email.utils
import json
import os
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINKS_JSON = ROOT / "links.json"
README = ROOT / "README.md"

CDN = "https://download.deepseek.com/"
RELEASES_API = "https://api.github.com/repos/deepseek-ai/deepseek-harness/releases?per_page=100"

# 官方更新 feed（拿不到就忽略）
FEEDS = [
    "dsh-desk/feeds/win-x64/stable.yml",
    "dsh-desk/feeds/win-x64/nightly.yml",
    "dsh-desk/feeds/mac-arm64/stable.yml",
    "dsh-desk/feeds/mac-x64/stable.yml",
]

# 平台 -> 文件名后缀 / 扩展名 / 探测目录
PLATFORMS = {
    "win-x64": {
        "label": "Windows x64",
        "ext": "exe",
        "dirs": ["dsh-desk/bin/win-x64/", "dsh-desk/bin/win-x64/stable/"],
    },
    "mac-arm64": {
        "label": "macOS Apple Silicon (arm64)",
        "ext": "dmg",
        "dirs": ["dsh-desk/bin/mac-arm64/", "dsh-desk/bin/mac-arm64/stable/"],
    },
    "mac-x64": {
        "label": "macOS Intel (x64)",
        "ext": "dmg",
        "dirs": ["dsh-desk/bin/mac-x64/", "dsh-desk/bin/mac-x64/stable/"],
    },
}

UA = "Mozilla/5.0 (compatible; dsh-desktop-history-collector/1.0)"
TIMEOUT = 25

# 手工确认过的特殊直链（文件名带日期构建号，规则拼不出来，靠社区线索发现）
# 每次运行同样会做 HEAD 复检，失效就自动消失
EXTRA_URLS = [
    "https://download.deepseek.com/dsh-desk/bin/win-x64/deepseek-harness-0.1.7-rc.1.20260924.1-win-x64.exe",
    "https://download.deepseek.com/dsh-desk/bin/mac-arm64/deepseek-harness-0.1.7-rc.1.20260924.1-mac-arm64.dmg",
]


# ---------------------------------------------------------------- 网络工具

def http_get_text(url: str, timeout: int = TIMEOUT) -> str | None:
    headers = {"User-Agent": UA}
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] GET {url}: {getattr(exc, 'code', exc)}", file=sys.stderr)
        return None


def http_head(url: str, timeout: int = TIMEOUT):
    """返回 (status, size, last_modified)；失败时 status 为 None。"""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            size = resp.headers.get("Content-Length")
            lastmod = resp.headers.get("Last-Modified")
            return resp.status, int(size) if size and size.isdigit() else None, lastmod
    except urllib.error.HTTPError as exc:
        return exc.code, None, None
    except Exception:  # noqa: BLE001
        return None, None, None


# ---------------------------------------------------------------- 版本解析

VER_RE = re.compile(
    r"^(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)\.(\d+))?(?:\.(\d{8})\.(\d+))?$"
)


def ver_key(v: str):
    """给版本号排序用的键。返回 (主版本, 阶段, 阶段序号, 构建日期, 构建序号)。"""
    m = VER_RE.match(v)
    if not m:
        return ((0, 0, 0), -1, 0, "", 0)
    major, minor, patch = (int(x) for x in m.group(1, 2, 3))
    pre, pren = m.group(4), m.group(5)
    stage = {"alpha": 0, "beta": 1, "rc": 2, None: 3}[pre]
    return ((major, minor, patch), stage, int(pren or 0), m.group(6) or "", int(m.group(7) or 0))


def fetch_releases():
    """返回 [(version, published_date)]，按 github 顺序（新 -> 旧）。"""
    text = http_get_text(RELEASES_API)
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    out = []
    for rel in data:
        tag = (rel.get("tag_name") or "").replace("dsh-v", "").strip()
        if not tag:
            continue
        published = (rel.get("published_at") or rel.get("created_at") or "")[:10]
        out.append((tag, published))
    return out


# ---------------------------------------------------------------- 候选地址

def url_for(version: str, platform: str, directory: str, extra: str = "") -> str:
    cfg = PLATFORMS[platform]
    return f"{CDN}{directory}deepseek-harness-{version}{extra}-{platform}.{cfg['ext']}"


def channel_of(url: str) -> str:
    return "stable" if "/stable/" in url else "root"


def collect_candidates(versions, releases_by_date, existing_urls):
    """返回 {url: {version, platform}}。"""
    cands: dict[str, dict] = {}

    def add(url: str, version: str, platform: str):
        cands.setdefault(url, {"version": version, "platform": platform})

    # 0) 手工确认过的特殊直链
    for url in EXTRA_URLS:
        m = re.search(r"deepseek-harness-(.+)-(win-x64|mac-arm64|mac-x64)\.(?:exe|dmg)$", url)
        if m:
            add(url, m.group(1), m.group(2))

    # 1) 官方 feed 里出现的地址
    for feed in FEEDS:
        text = http_get_text(CDN + feed)
        if not text:
            continue
        for url in re.findall(r"https://download\.deepseek\.com/\S+?\.(?:exe|dmg)", text):
            m = re.search(r"deepseek-harness-(.+)-(win-x64|mac-arm64|mac-x64)\.(?:exe|dmg)$", url)
            if m:
                add(url, m.group(1), m.group(2))

    # 2) 已有 links.json 里的地址（复检）
    for item in existing_urls:
        url = item.get("url", "")
        if url:
            add(url, item.get("version", ""), item.get("platform", "win-x64"))

    # 3) 按版本号拼常规地址
    for v in versions:
        for platform, cfg in PLATFORMS.items():
            for directory in cfg["dirs"]:
                add(url_for(v, platform, directory), v, platform)

    return cands


def probe_all(cands, max_workers: int = 12):
    """并发 HEAD 探测，返回 {url: (status, size, lastmod)}。"""
    urls = list(cands)

    def one(url):
        return url, http_head(url)

    result = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for url, res in pool.map(one, urls):
            result[url] = res
    return result


def brute_date_suffix(missing_versions, releases_by_date):
    """对没有安装包的版本，穷举带日期构建号的文件名（只在根目录试）。"""
    jobs = []
    for v in missing_versions:
        pub = releases_by_date.get(v)
        if not pub:
            continue
        try:
            day0 = dt.date.fromisoformat(pub)
        except ValueError:
            continue
        for delta in range(-2, 4):
            day = (day0 + dt.timedelta(days=delta)).strftime("%Y%m%d")
            for serial in range(1, 4):
                extra = f".{day}.{serial}"
                for platform in PLATFORMS:
                    directory = PLATFORMS[platform]["dirs"][0]
                    jobs.append((url_for(v, platform, directory, extra), v, platform))

    if not jobs:
        return {}

    def one(job):
        url, v, platform = job
        return url, v, platform, http_head(url)

    hits = {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        for url, v, platform, res in pool.map(one, jobs):
            if res[0] == 200:
                hits[url] = {"version": v, "platform": platform, "_probe": res}
    return hits


# ---------------------------------------------------------------- 主流程

def main():
    old_links = []
    if LINKS_JSON.exists():
        try:
            old_links = json.loads(LINKS_JSON.read_text(encoding="utf-8")).get("links", [])
        except Exception:  # noqa: BLE001
            old_links = []

    releases = fetch_releases()
    versions = [v for v, _ in releases]
    releases_by_date = {v: d for v, d in releases}
    print(f"[info] GitHub releases: {len(versions)}")

    cands = collect_candidates(versions, releases_by_date, old_links)
    print(f"[info] candidates: {len(cands)}")
    probes = probe_all(cands)

    ok_entries = []
    hit_versions = set()
    for url, meta in cands.items():
        status, size, lastmod = probes[url]
        if status != 200:
            continue
        ok_entries.append(
            {
                "version": meta["version"],
                "platform": meta["platform"],
                "channel": channel_of(url),
                "url": url,
                "size": size,
                "last_modified": lastmod,
            }
        )
        hit_versions.add(meta["version"])

    # 对没有命中的版本再试带日期构建号的名字
    missing = [v for v in versions if v not in hit_versions]
    print(f"[info] versions without link: {len(missing)}")
    if missing:
        hits = brute_date_suffix(missing, releases_by_date)
        for url, meta in hits.items():
            status, size, lastmod = meta["_probe"]
            ok_entries.append(
                {
                    "version": meta["version"],
                    "platform": meta["platform"],
                    "channel": channel_of(url),
                    "url": url,
                    "size": size,
                    "last_modified": lastmod,
                }
            )
            hit_versions.add(meta["version"])
        print(f"[info] date-suffix hits: {len(hits)}")

    ok_entries.sort(key=lambda e: e["url"])
    ok_entries.sort(key=lambda e: ver_key(e["version"]), reverse=True)

    link_versions = {e["version"] for e in ok_entries}
    not_found = [v for v in versions if v not in link_versions]

    data = {
        "source": RELEASES_API,
        "cdn_origin": CDN,
        "platforms": {k: {"label": v["label"], "ext": v["ext"], "dirs": v["dirs"]} for k, v in PLATFORMS.items()},
        "version_count": len(versions),
        "link_count": len(ok_entries),
        "links": ok_entries,
        "versions_not_on_cdn": not_found,
    }
    LINKS_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    README.write_text(render_readme(data), encoding="utf-8")
    print(f"[info] links: {len(ok_entries)}, written {LINKS_JSON.name} + {README.name}")


# ---------------------------------------------------------------- README 渲染

def human_size(n):
    if not n:
        return "-"
    mb = n / 1024 / 1024
    return f"{mb:.1f} MB"


def human_time(s):
    if not s:
        return "-"
    try:
        return email.utils.parsedate_to_datetime(s).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return s


def render_readme(data) -> str:
    links = data["links"]
    # 按平台分组
    by_platform = {}
    for e in links:
        by_platform.setdefault(e["platform"], []).append(e)

    out = []
    out.append("# dsh-desktop-history")
    out.append("")
    out.append("DeepSeek Harness (dsh) 桌面端历史版本官方 CDN 直链归档")
    out.append("")
    out.append("本仓库只做一件事：把 DeepSeek Harness 桌面端（dsh-desk）各个历史版本的**官方下载直链**整理成清单，方便找旧版本。")
    out.append("链接全部指向 `download.deepseek.com` 官方 CDN，逐一实测（HTTP 200）才收录，本仓库**不存储、不镜像任何安装包文件**。")
    out.append("")
    out.append(f"- 索引到的 GitHub 版本数：**{data['version_count']}**")
    out.append(f"- CDN 上可用的直链数：**{data['link_count']}**")
    out.append("")
    out.append("## 下载链接")
    out.append("")
    order = ["win-x64", "mac-arm64", "mac-x64"]
    for platform in order:
        entries = by_platform.get(platform)
        if not entries:
            continue
        out.append(f"### {PLATFORMS[platform]['label']}")
        out.append("")
        out.append("| 版本 | 渠道 | 大小 | 更新时间 | 下载 |")
        out.append("|---|---|---|---|---|")
        for e in entries:
            channel = "stable" if e["channel"] == "stable" else "旧版根目录"
            out.append(
                f"| {e['version']} | {channel} | {human_size(e['size'])} | {human_time(e['last_modified'])} "
                f"| [下载]({e['url']}) |"
            )
        out.append("")

    out.append("## 文件名规律")
    out.append("")
    out.append("```text")
    out.append("https://download.deepseek.com/dsh-desk/bin/<平台>/[stable/]deepseek-harness-<版本>-<平台>.<exe|dmg>")
    out.append("```")
    out.append("")
    out.append("- 平台：`win-x64`、`mac-arm64`、`mac-x64`")
    out.append("- 新版放在 `stable/` 子目录，旧版直接放在平台根目录")
    out.append("- 少数早期构建带日期构建号，如 `0.1.7-rc.1.20260924.1`")
    out.append("")

    if data["versions_not_on_cdn"]:
        out.append("## GitHub 有发布记录、但 CDN 上找不到安装包的版本")
        out.append("")
        out.append("这些版本号出现在 GitHub Release 里，但按各种命名规律探测均为 404（多为内部 alpha 构建，没有上传到公开 CDN）：")
        out.append("")
        out.append("> " + "、".join(data["versions_not_on_cdn"]))
        out.append("")

    out.append("## 自动更新")
    out.append("")
    out.append("`scripts/collect.py` 会：读取 GitHub Releases 拿版本号 → 读官方更新源 `dsh-desk/feeds/win-x64/stable.yml` → 拼出候选地址 → 逐个 HEAD 探测 → 只把返回 200 的写进 `links.json` 和本 README。")
    out.append("")
    out.append("GitHub Actions（`.github/workflows/update.yml`）每周一北京时间 10:23 自动跑一次，有变化就自动提交；也可以到 Actions 页面手动触发立即刷新。本地也可以跑：")
    out.append("")
    out.append("```bash")
    out.append("python3 scripts/collect.py")
    out.append("```")
    out.append("")
    out.append("## 数据文件")
    out.append("")
    out.append("- `links.json`：全部可用直链的结构化数据（版本、平台、渠道、大小、最后修改时间）")
    out.append("")
    out.append("## 免责声明")
    out.append("")
    out.append("本仓库仅索引官方公开的下载地址，不托管、不分发任何软件。DeepSeek Harness 及其安装包的版权归深度求索（DeepSeek）所有。")
    out.append("如果官方要求删除相关内容，会立即配合处理。")
    out.append("")
    return "\n".join(out)


if __name__ == "__main__":
    main()
