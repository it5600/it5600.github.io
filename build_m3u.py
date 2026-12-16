#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
直播源聚合器 - 官方免费源为主
拉取 best-fan/iptv-sources (央视/卫视, 每日校验 + response-time)
  + akiralereal/iptv (4K 直连源)
按响应速度排序、每频道保留最快 N 条线路，去重后生成 M3U。
输出目录由 OUT_DIR 环境变量指定，默认 ./iptv
"""
import os
import re
import json
import urllib.request
from datetime import datetime, timezone, timedelta

SOURCES = {
    "cctv": "https://raw.githubusercontent.com/best-fan/iptv-sources/main/cn_cctv.m3u8",
    "province": "https://raw.githubusercontent.com/best-fan/iptv-sources/main/cn_province.m3u8",
    "all": "https://raw.githubusercontent.com/best-fan/iptv-sources/main/cn_all.m3u8",
    "pay": "https://raw.githubusercontent.com/best-fan/iptv-sources/main/cn_pay.m3u8",
    "akira": "https://raw.githubusercontent.com/akiralereal/iptv/main/IPTV.m3u",
    "akiraweb": "https://raw.githubusercontent.com/akiralereal/iptv/main/from-the-web/from-the-web.m3u",
    "akiraos": "https://raw.githubusercontent.com/akiralereal/iptv/main/IPTV-overseas.m3u",
}
OUT_DIR = os.environ.get("OUT_DIR", "iptv")
KEEP_PER_CHANNEL = int(os.environ.get("KEEP_PER_CHANNEL", "3"))
CST = timezone(timedelta(hours=8))

# 本地缓存优先（离线可构建）；GitHub Actions 无缓存时自动走联网
LOCAL_MAP = {
    "cctv": "best_cctv.m3u8",
    "province": "best_province.m3u8",
    "all": "best_all.m3u8",
    "pay": "best_pay.m3u8",
    "akira": "akira.m3u",
    "akiraweb": "akira_web.m3u",
    "akiraos": "akira_overseas.m3u",
}
CACHE_DIR = os.environ.get("CACHE_DIR", os.path.dirname(os.path.abspath(__file__)))

# 官方免费源白名单分组（best-fan）
ALLOW_GROUPS = {"央视频道", "卫视频道", "央视", "卫视", "CCTV", "General"}
# 4K 频道关键词（akira）
FOUR_K = re.compile(r"4K", re.I)

# 排除：付费/成人/博彩/测试
DENY_NAME = re.compile(r"成人|18\+|porn|赌|博彩|测试|^test", re.I)


def fetch(url, timeout=20):
    """拉取文本：raw 优先，失败则用 GitHub API contents 备用。"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:
        # 备用：转换为 API contents 路径
        m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)", url)
        if not m:
            raise
        owner, repo, branch, path = m.groups()
        api = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"
        req2 = urllib.request.Request(api, headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/vnd.github+json",
        })
        with urllib.request.urlopen(req2, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        import base64
        return base64.b64decode(data["content"]).decode("utf-8", "replace")


def parse_m3u(text, src_tag):
    """返回 [(name, group, logo, resp_ms, url, is4k)]"""
    out = []
    cur = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            # group-title="..." response-time="120ms",频道名
            group = re.search(r'group-title="([^"]*)"', line)
            logo = re.search(r'tvg-logo="([^"]*)"', line)
            resp = re.search(r'response-time="(\d+)ms"', line)
            resp_ms = int(resp.group(1)) if resp else 9999
            # 120ms 是 best-fan 的未测速占位值，降到 9000 让已测速线路优先
            if resp_ms == 120:
                resp_ms = 9000
            name = line.rsplit(",", 1)[-1].strip()
            cur = {
                "name": name,
                "group": group.group(1) if group else "",
                "logo": logo.group(1) if logo else "",
                "resp": resp_ms,
                "src": src_tag,
                "is4k": bool(FOUR_K.search(name)),
            }
        elif line and not line.startswith("#") and cur:
            if line.startswith("http://") or line.startswith("https://"):
                cur["url"] = line
                out.append(cur)
            cur = None
    return out


def normalize_name(name):
    # 统一频道名，去清晰度/空格差异，便于合并同台线路
    n = re.sub(r"[\s\-_]+", "", name)
    n = re.sub(r"\((720p|1080p|4k|2160p)\)", "", n, flags=re.I)
    return n.upper()


def main():
    now = datetime.now(CST)
    all_entries = []
    errors = []

    for tag, url in SOURCES.items():
        try:
            cache_path = os.path.join(CACHE_DIR, LOCAL_MAP.get(tag, ""))
            if cache_path and os.path.exists(cache_path):
                with open(cache_path, "r", encoding="utf-8", errors="replace") as cf:
                    txt = cf.read()
            else:
                txt = fetch(url)
            entries = parse_m3u(txt, tag)
            # 仅排除成人/博彩/测试类；官方免费 + 付费可看频道全纳入
            entries = [e for e in entries if not DENY_NAME.search(e["name"])]
            all_entries.extend(entries)
            print(f"[OK] {tag}: {len(entries)} 条")
        except Exception as ex:
            errors.append(f"{tag}: {ex}")
            print(f"[FAIL] {tag}: {ex}")

    # 按规范化频道名分组
    groups = {}
    for e in all_entries:
        key = normalize_name(e["name"])
        groups.setdefault(key, []).append(e)

    # 每组按 (resp, url) 排序，取前 N 条，URL 全局去重
    seen_urls = set()
    final = []
    for key, items in groups.items():
        items.sort(key=lambda x: (x["resp"], x["url"]))
        picked = []
        for e in items:
            if e["url"] in seen_urls:
                continue
            if len(picked) >= KEEP_PER_CHANNEL:
                break
            seen_urls.add(e["url"])
            picked.append(e)
        final.extend(picked)

    # 分频道数统计
    channel_count = len(groups)
    fourk_count = len({k for k, v in groups.items() if any(e["is4k"] for e in v)})

    # 生成主 m3u（按分组：4K 在前，央视，卫视，其他）
    def group_rank(e):
        if e["is4k"]:
            return 0
        if e["group"] in ("央视频道", "央视", "CCTV", "General"):
            return 1
        if e["group"] in ("卫视频道", "卫视"):
            return 2
        return 3
    final.sort(key=lambda e: (group_rank(e), normalize_name(e["name"]), e["resp"]))

    lines = [
        "#EXTM3U",
        f"# 生成时间: {now.strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)",
        f"# 频道数: {channel_count} | 4K频道: {fourk_count} | 线路数: {len(final)}",
        f"# 源: best-fan/iptv-sources + akiralereal/iptv | 每频道保留最快 {KEEP_PER_CHANNEL} 条",
        "# 官方免费源聚合，仅供个人学习使用",
        "",
    ]
    last_key = None
    for e in final:
        key = normalize_name(e["name"])
        if key != last_key:
            lines.append("")
            last_key = key
        attrs = f'-1 group-title="{e["group"] or "其他"}"'
        if e["logo"]:
            attrs += f' tvg-logo="{e["logo"]}"'
        if e["is4k"]:
            attrs += ' tvg-name="' + e["name"] + '"'
        lines.append(f"#EXTINF:{attrs},{e['name']}")
        lines.append(e["url"])

    os.makedirs(OUT_DIR, exist_ok=True)
    main_path = os.path.join(OUT_DIR, "live.m3u")
    with open(main_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    # 生成仅 4K 版
    f4k = [e for e in final if e["is4k"]]
    with open(os.path.join(OUT_DIR, "4k.m3u"), "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n# 4K 频道专版\n")
        for e in f4k:
            f.write(f'#EXTINF:-1 group-title="4K",{e["name"]}\n{e["url"]}\n')

    # 生成频道清单
    with open(os.path.join(OUT_DIR, "channels.txt"), "w", encoding="utf-8") as f:
        f.write(f"直播源频道清单  {now.strftime('%Y-%m-%d %H:%M')}\n")
        f.write(f"频道 {channel_count} | 4K {fourk_count} | 线路 {len(final)}\n\n")
        for key in sorted(groups.keys()):
            name = groups[key][0]["name"]
            best = min(e["resp"] for e in groups[key])
            tag4k = " [4K]" if any(e["is4k"] for e in groups[key]) else ""
            f.write(f"{name}{tag4k}  (最快{best}ms, {len(groups[key])}条源)\n")

    summary = {
        "generated_at": now.isoformat(),
        "channels": channel_count,
        "channels_4k": fourk_count,
        "streams": len(final),
        "errors": errors,
    }
    with open(os.path.join(OUT_DIR, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(f"\n[DONE] 频道 {channel_count} | 4K {fourk_count} | 线路 {len(final)}")
    print(f"[OUT] {main_path}")
    if errors:
        print("[WARN] 部分源失败:", "; ".join(errors))


if __name__ == "__main__":
    main()
