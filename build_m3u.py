#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
直播源聚合器 v2 - 统一分组 + 主动测速测活 + 失效剔除
流程：拉取源 -> 规范化分组 -> 并发 HTTP 测活 -> 按真实响应排序 -> 剔除失效 -> 生成 M3U

环境变量：
  OUT_DIR          输出目录，默认 ./iptv
  KEEP_PER_CHANNEL 每频道保留线路数，默认 3
  CACHE_DIR        本地缓存目录，默认脚本所在目录
  HEALTH_FILE      健康状态缓存（跨次累积失败次数），默认 <CACHE_DIR>/.health.json
  PROBE_TIMEOUT    单次探测超时秒，默认 8
  PROBE_WORKERS    并发探测线程数，默认 24
  DISABLE_PROBE    设为 1 则跳过主动测活（仅用源站 response-time），便于离线构建
  SOFT_PROBE       设为 1 则测活仅用于排序/标注，绝不剔除线路（适合海外 Actions 防误杀）
  GH_MIRROR        开源镜像前缀，默认 https://gh-proxy.com/ （国内加速拉 raw 源）；设为空串则直连
  GH_MIRROR_FIRST  设为 1 则镜像优先、直连兜底；默认 0（直连优先、镜像兜底）
"""
import os
import re
import json
import base64
import urllib.request
import concurrent.futures
import time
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
LOCAL_MAP = {
    "cctv": "best_cctv.m3u8", "province": "best_province.m3u8",
    "all": "best_all.m3u8", "pay": "best_pay.m3u8",
    "akira": "akira.m3u", "akiraweb": "akira_web.m3u", "akiraos": "akira_overseas.m3u",
}
CACHE_DIR = os.environ.get("CACHE_DIR", os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.environ.get("OUT_DIR", "iptv")
HEALTH_FILE = os.environ.get("HEALTH_FILE", os.path.join(CACHE_DIR, ".health.json"))
KEEP_PER_CHANNEL = int(os.environ.get("KEEP_PER_CHANNEL", "3"))
PROBE_TIMEOUT = int(os.environ.get("PROBE_TIMEOUT", "8"))
PROBE_WORKERS = int(os.environ.get("PROBE_WORKERS", "24"))
DISABLE_PROBE = os.environ.get("DISABLE_PROBE", "0") == "1"
SOFT_PROBE = os.environ.get("SOFT_PROBE", "0") == "1"  # 测活但不剔除（海外环境防误杀）
# 开源镜像加速：国内网络直连 raw 常仅 1KB/s，走 gh-proxy 镜像可达实时且无缓存。
# 默认直连优先（海外 Actions 本就快），失败再走镜像；国内本地跑可设 GH_MIRROR_FIRST=1 镜像优先。
GH_MIRROR = os.environ.get("GH_MIRROR", "https://gh-proxy.com/").strip()
if GH_MIRROR and not GH_MIRROR.endswith("/"):
    GH_MIRROR += "/"
GH_MIRROR_FIRST = os.environ.get("GH_MIRROR_FIRST", "0") == "1"
MAX_FAIL_STRIKES = 3  # 连续失败 3 次才彻底剔除，避免单次网络抖动误杀
CST = timezone(timedelta(hours=8))

FOUR_K = re.compile(r"(^|[^a-z])4k|2160|uhd", re.I)
# 精确排除词：用词边界，避免误伤（如 "bet" 不误伤 "better"）
DENY_NAME = re.compile(r"(?:^|\W)(成人|18\+|porn|adult|色情|偷拍|博彩|赌博|casino|彩票)(?:\W|$)", re.I)

GROUP_ORDER = ["4K", "央视", "卫视", "体育", "国际港澳台", "地方", "影视娱乐", "少儿卡通", "新闻财经", "其他"]

# 国际/海外频道图标别名 -> myTVlogo 文件名（gitee 国内直连）
# 仅映射图标库中真实存在的文件，避免 404
ICON_ALIAS = {
    "Al Jazeera English": "Al Jazeera Eng", "Arirang": "ARIRANG", "CNA": "CNA",
    "Bloomberg TV Asia": "Bloomberg TV", "Bloomberg TV Europe": "Bloomberg TV",
    "Bloomberg TV US": "Bloomberg TV", "CGTN Documentary": "CGTN",
    "DW English": "DW德国之声", "CNN": "CNN", "France 24 English": "France24",
    "France 24 Español": "France24", "France 24 Français": "France24",
    "公視": "公视", "台視": "台视", "民視": "民视",
    "浙江卫视4K": "浙江卫视", "湖南卫视4K": "湖南卫视", "苏州4K": "苏州",
    # 把海外 CDN 图标换成本地可直连的 gitee 镜像
    "Astro 欢喜台": "Astro欢喜台",
}
# 标记：这些频道用 112114 图标服务（国内速度快，中文台覆盖全）
LOGO_112114 = re.compile(r"(卫视|综合|新闻综合|文旅|科教|生活资讯|电影娱乐|社会经济|新闻综合|电视台|频道)$")

def resolve_logo(name, existing, name_set):
    """补全频道图标：已有则保留 -> 别名映射 -> 112114 中文台兜底。"""
    if existing:
        return existing
    if name in ICON_ALIAS:
        want = ICON_ALIAS[name].upper()
        for n in name_set:
            if n.upper() == want:
                return f"https://gitee.com/mytv-android/myTVlogo/raw/main/img/{n}.png"
    base = re.sub(r"\s*4[Kk]$", "", name).strip()
    for n in name_set:
        if n.upper() == name.upper() or n.upper() == base.upper():
            return f"https://gitee.com/mytv-android/myTVlogo/raw/main/img/{n}.png"
    # 中文地方台/卫视用 112114（国内 EPG 官方图标服务）
    if LOGO_112114.search(name) and re.search(r"[\u4e00-\u9fa5]", name):
        import urllib.parse
        return "https://epg.112114.xyz/logo/" + urllib.parse.quote(name) + ".png"
    return ""

def map_group(name, raw_group):
    """把杂乱 group-title 统一到标准分类（v3：修体育误判 + 细化新闻财经）。"""
    g = (raw_group or "").strip()
    n = name
    if FOUR_K.search(n):
        return "4K"
    # 体育优先判定（含英文体育台）——必须在央视之前，避免 CCTV5 被央视截走
    if (re.search(r"体育|sport|nhl|nba|nfl|fifa|racing|poker|pac-?12|"
                  r"accdn|bein|outdoor|tennis|flo ?racing|fuel ?tv|mtrspt|"
                  r"world of freesports|trace sport|sky racing", n, re.I)
        or re.match(r"^CCTV5", n, re.I)):
        return "体育"
    # 明确的地方台名优先归"地方"（避免被新闻/财经关键词误拦）
    if re.search(r"(洛阳|苏州|西宁|海东|格尔木|德化|新闻综合|科教|文化生活|生活资讯|社会经济|电影娱乐)", n):
        return "地方"
    # 新闻财经
    if re.search(r"新闻|news|财经|bloomberg|金融|资讯台|cgtn|cna|dw|france ?24|"
                 r"al jazeera|trt world|阿联酋|半岛", n, re.I) and "卫视" not in n:
        return "新闻财经"
    # 央视：各种写法 + CCTV 开头 + 空分组里的 CCTV-x
    if g in ("央视频道", "央视", "CCTV", "General", "News") or re.match(r"^CCTV[\-\d]", n, re.I):
        return "央视"
    if g in ("卫视频道", "卫视台", "卫视", "其他频道"):
        return "卫视" if "卫视" in n or "凤凰" in n else "影视娱乐"
    if g in ("卡通频道", "少儿") or re.search(r"卡通|少儿|儿童|kartoon|cartoon", n, re.I):
        return "少儿卡通"
    if g in ("香港", "台湾", "国际", "马来西亚", "新加坡", "韩国") or g in ("文旅",):
        return "国际港澳台"
    if g in ("影视", "娱乐综艺", "娱乐时尚", "宠物"):
        return "影视娱乐"
    # 省级地方台：分组名是省份且频道名带该省地名
    if g in ("江苏", "河南", "青海", "福建", "湖南台"):
        return "地方"
    # 地名类地方台兜底
    if re.search(r"(洛阳|苏州|西宁|海东|格尔木|德化|新闻综合|科教|文化生活|生活资讯|社会经济|电影娱乐)", n):
        return "地方"
    if not g:
        return "央视" if re.match(r"^CCTV", n, re.I) else "其他"
    return "其他"


def _fetch_once(url, timeout):
    """单次 GET，带 UA。"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _fetch_via_api(url, timeout):
    """raw 直连/镜像都失败时的最后兜底：GitHub contents API（base64）。"""
    m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)", url)
    if not m:
        raise RuntimeError("no api fallback for " + url)
    owner, repo, branch, path = m.groups()
    api = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"
    req2 = urllib.request.Request(api, headers={
        "User-Agent": "Mozilla/5.0", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req2, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    return base64.b64decode(data["content"]).decode("utf-8", "replace")


def fetch(url, timeout=20):
    """拉取源：按配置在直连与开源镜像间切换，全程失败再走 contents API。
    - 海外 Actions：默认直连优先（本机 raw 本就快），失败走镜像。
    - 国内本地：设 GH_MIRROR_FIRST=1 镜像优先，显著提速。
    """
    is_raw = url.startswith("https://raw.githubusercontent.com/")
    mirror_url = (GH_MIRROR + url) if (GH_MIRROR and is_raw) else None

    def direct():
        return _fetch_once(url, timeout)

    def mirror():
        if not mirror_url:
            raise RuntimeError("mirror disabled")
        # 镜像给稍短超时，失败快速回落
        return _fetch_once(mirror_url, min(timeout, 15))

    order = [mirror, direct] if (GH_MIRROR_FIRST and mirror_url) else [direct, mirror]
    if not mirror_url:
        order = [direct]
    for fn in order:
        try:
            return fn()
        except Exception:
            continue
    return _fetch_via_api(url, timeout)


def load_icon_names():
    """加载 myTVlogo 图标库文件名集合（用于补全缺失图标）。"""
    p = os.path.join(CACHE_DIR, "mytvlogo_index.json")
    if not os.path.exists(p):
        return set()
    try:
        data = json.load(open(p, encoding="utf-8"))
        return {re.sub(r"\.(png|jpg|webp)$", "", x["name"], flags=re.I)
                for x in data if x["name"].lower().endswith((".png", ".jpg", ".webp"))}
    except Exception:
        return set()


ICON_NAMES = load_icon_names()

def parse_m3u(text, src_tag):
    out, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            group = re.search(r'group-title="([^"]*)"', line)
            logo = re.search(r'tvg-logo="([^"]*)"', line)
            resp = re.search(r'response-time="(\d+)ms"', line)
            src_ms = int(resp.group(1)) if resp else 9999
            if src_ms == 120:  # best-fan 的未测速占位值
                src_ms = 9000
            name = line.rsplit(",", 1)[-1].strip()
            raw_logo = logo.group(1) if logo else ""
            cur = {
                "name": name,
                "raw_group": group.group(1) if group else "",
                "group": map_group(name, group.group(1) if group else ""),
                "logo": resolve_logo(name, raw_logo, ICON_NAMES),
                "is4k": bool(FOUR_K.search(name)),
                "src_ms": src_ms,
            }
        elif line and not line.startswith("#") and cur:
            if line.startswith(("http://", "https://")):
                cur["url"] = line
                out.append(cur)
            cur = None
    return out


def normalize_name(name):
    n = re.sub(r"[\s\-_]+", "", name)
    n = re.sub(r"\((\d+p|4k|2160p)\)", "", n, flags=re.I)
    return n.upper()


def probe(url):
    """主动测活：GET 前若干字节，返回 (ok, elapsed_ms)。"""
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-1023"})
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
            data = r.read(512)
            status = getattr(r, "status", 200)
            ok = status < 400 and len(data) > 0
        return ok, int((time.monotonic() - t0) * 1000), ""
    except Exception as ex:
        return False, 99999, type(ex).__name__


def main():
    now = datetime.now(CST)
    all_entries, errors = [], []

    for tag, url in SOURCES.items():
        try:
            cache_path = os.path.join(CACHE_DIR, LOCAL_MAP.get(tag, ""))
            if cache_path and os.path.exists(cache_path):
                txt = open(cache_path, "r", encoding="utf-8", errors="replace").read()
            else:
                txt = fetch(url)
            entries = [e for e in parse_m3u(txt, tag) if not DENY_NAME.search(e["name"])]
            all_entries.extend(entries)
            print(f"[OK] {tag}: {len(entries)}", flush=True)
        except Exception as ex:
            errors.append(f"{tag}: {ex}")
            print(f"[FAIL] {tag}: {ex}", flush=True)

    # 读取历史健康状态
    health = {}
    if os.path.exists(HEALTH_FILE):
        try:
            health = json.load(open(HEALTH_FILE, encoding="utf-8"))
        except Exception:
            health = {}

    # URL 全局去重
    uniq = {}
    for e in all_entries:
        uniq.setdefault(e["url"], e)
    urls = list(uniq.keys())

    # 精简版模板：剔除国内硬探测已确认失效的线路（黑名单），云端软探测不再误留
    blacklist_file = os.environ.get("BLACKLIST_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "iptv", "blacklist.txt"))
    if os.path.exists(blacklist_file):
        with open(blacklist_file, "r", encoding="utf-8") as f:
            blacklist = {line.strip() for line in f if line.strip() and not line.startswith("#")}
        before = len(urls)
        urls = [u for u in urls if u not in blacklist]
        print(f"[BLACKLIST] 剔除国内探测失效线路 {before - len(urls)} 条，剩余 {len(urls)} 条", flush=True)
    else:
        print(f"[BLACKLIST] 未找到 {blacklist_file}，跳过过滤", flush=True)

    print(f"[PROBE] 待探测 {len(urls)} 条线路 (并发 {PROBE_WORKERS}, 超时 {PROBE_TIMEOUT}s)", flush=True)

    probe_ms = {}
    if not DISABLE_PROBE:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=PROBE_WORKERS) as ex:
            fut = {ex.submit(probe, u): u for u in urls}
            for f in concurrent.futures.as_completed(fut):
                u = fut[f]
                try:
                    ok, ms, err = f.result()
                except Exception:
                    ok, ms, err = False, 99999, "EXC"
                probe_ms[u] = (ok, ms, err)
                h = health.setdefault(u, {"fail": 0, "last_ok": None, "last_ms": None})
                if ok:
                    if not SOFT_PROBE:
                        h["fail"] = 0
                    h["last_ok"] = now.isoformat()
                    h["last_ms"] = ms
                elif not SOFT_PROBE:
                    h["fail"] = h.get("fail", 0) + 1
                done += 1
                if done % 50 == 0:
                    print(f"  probed {done}/{len(urls)}", flush=True)

    # 过滤：连续失败 >= 3 次的剔除；探测失败但历史失败<3 的保留为候选（降权）
    alive_urls = []
    for u in urls:
        h = health.get(u, {})
        p = probe_ms.get(u)
        if DISABLE_PROBE or SOFT_PROBE:
            alive_urls.append(u)  # 离线/软探测模式：全部保留
            continue
        if p and p[0]:
            alive_urls.append(u)
        elif h.get("fail", 0) < MAX_FAIL_STRIKES:
            alive_urls.append(u)  # 保留重试机会
    print(f"[ALIVE] 可用线路 {len(alive_urls)} / {len(urls)}", flush=True)

    # 按规范化频道名分组（仅保留存活线路）
    groups = {}
    for e in all_entries:
        if e["url"] not in alive_urls:
            continue
        key = normalize_name(e["name"])
        groups.setdefault(key, []).append(e)

    # 每组排序：探测延迟优先 -> 历史延迟 -> 兜底，取前 N 条
    seen_urls, final = set(), []
    for key, items in groups.items():
        def rank(e):
            p = probe_ms.get(e["url"])
            if p and p[0]:
                # 实测成功用实测延迟；软探测失败时回退源站延迟（最可信）
                return (0, p[1], e["url"])
            if DISABLE_PROBE or SOFT_PROBE:
                return (0, e["src_ms"], e["url"])  # 用源站 response-time 排序
            h = health.get(e["url"], {})
            last_ms = h.get("last_ms") or e["src_ms"]
            return (1, last_ms, e["url"])
        items.sort(key=rank)
        picked = []
        for e in items:
            if e["url"] in seen_urls:
                continue
            if len(picked) >= KEEP_PER_CHANNEL:
                break
            seen_urls.add(e["url"])
            picked.append(e)
        final.extend(picked)

    channel_count = len(groups)
    fourk_count = len({k for k, v in groups.items() if any(e["is4k"] for e in v)})

    # 排序输出：按分组顺序 -> 频道名
    final.sort(key=lambda e: (
        GROUP_ORDER.index(e["group"]) if e["group"] in GROUP_ORDER else 99,
        normalize_name(e["name"]),
        probe_ms.get(e["url"], (0, 99999))[1],
    ))

    alive_cnt = sum(1 for e in final if probe_ms.get(e["url"], (False,))[0])
    header = [
        '#EXTM3U x-tvg-url="http://epg.51zmt.top:8000/e.xml.gz"',  # 恩山经验: 112114/fanmingming 国内超时, 51zmt 实测可用
        f"# 生成时间: {now.strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)",
        f"# 频道 {channel_count} | 4K {fourk_count} | 线路 {len(final)} | 实测可用 {alive_cnt}",
        f"# 分组: {' / '.join(GROUP_ORDER)}",
        f"# 测速: {'关闭(离线)' if DISABLE_PROBE else ('软探测(排序标注,不剔除)' if SOFT_PROBE else '硬探测(超时' + str(PROBE_TIMEOUT) + 's,连续失败' + str(MAX_FAIL_STRIKES) + '次剔除)')}",
        "# 源: best-fan/iptv-sources + akiralereal/iptv | 仅供个人学习使用",
        "",
    ]
    lines = list(header)
    last_group = None
    for e in final:
        if e["group"] != last_group:
            lines.append(f"# === {e['group']} ===")
            last_group = e["group"]
        attrs = f'-1 group-title="{e["group"]}"'
        if e["logo"]:
            attrs += f' tvg-logo="{e["logo"]}"'
        p = probe_ms.get(e["url"])
        if p and p[0]:
            attrs += f' response-time="{p[1]}ms"'
        elif DISABLE_PROBE and e["src_ms"] < 9000:
            attrs += f' response-time="{e["src_ms"]}ms"'
        lines.append(f"#EXTINF:{attrs},{e['name']}")
        lines.append(e["url"])

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "live.m3u"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    # 4K 专版
    with open(os.path.join(OUT_DIR, "4k.m3u"), "w", encoding="utf-8") as f:
        f.write('#EXTM3U x-tvg-url="http://epg.51zmt.top:8000/e.xml.gz"\n# 4K 频道专版\n')
        for e in final:
            if e["is4k"]:
                p = probe_ms.get(e["url"])
                rt = f' response-time="{p[1]}ms"' if p and p[0] else ""
                lg = f' tvg-logo="{e["logo"]}"' if e["logo"] else ""
                f.write(f'#EXTINF:-1 group-title="4K"{lg}{rt},{e["name"]}\n{e["url"]}\n')

    # 分组版：每个分组单独一个 m3u，播放器可按组订阅
    for g in GROUP_ORDER:
        ge = [e for e in final if e["group"] == g]
        if not ge:
            continue
        safe = re.sub(r"[^\w\u4e00-\u9fa5]", "", g)
        with open(os.path.join(OUT_DIR, f"group_{safe}.m3u"), "w", encoding="utf-8") as f:
            f.write(f'#EXTM3U x-tvg-url="http://epg.51zmt.top:8000/e.xml.gz"\n# 分组: {g} ({len(ge)} 条)\n')
            for e in ge:
                p = probe_ms.get(e["url"])
                rt = f' response-time="{p[1]}ms"' if p and p[0] else ""
                lg = f' tvg-logo="{e["logo"]}"' if e["logo"] else ""
                f.write(f'#EXTINF:-1 group-title="{g}"{lg}{rt},{e["name"]}\n{e["url"]}\n')

    # 频道清单 + 测速报告
    with open(os.path.join(OUT_DIR, "channels.txt"), "w", encoding="utf-8") as f:
        f.write(f"直播源频道清单  {now.strftime('%Y-%m-%d %H:%M')}\n")
        f.write(f"频道 {channel_count} | 4K {fourk_count} | 线路 {len(final)} | 实测可用 {alive_cnt}\n\n")
        by_group = {}
        for e in final:
            by_group.setdefault(e["group"], set()).add(e["name"])
        for g in GROUP_ORDER:
            if g in by_group:
                f.write(f"【{g}】{len(by_group[g])} 频道\n")
                f.write("  " + " ".join(sorted(by_group[g])) + "\n\n")

    # 保存健康状态（跨次累积失败次数）
    with open(HEALTH_FILE, "w", encoding="utf-8") as f:
        json.dump(health, f, ensure_ascii=False)

    alive_times = [probe_ms[u][1] for u in alive_urls if probe_ms.get(u, (False,))[0]]
    summary = {
        "generated_at": now.isoformat(),
        "channels": channel_count, "channels_4k": fourk_count,
        "streams": len(final), "alive": alive_cnt,
        "avg_alive_ms": int(sum(alive_times) / len(alive_times)) if alive_times else None,
        "probe_enabled": not DISABLE_PROBE,
        "groups": {g: len({e["name"] for e in final if e["group"] == g}) for g in GROUP_ORDER},
        "errors": errors,
    }
    with open(os.path.join(OUT_DIR, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(f"\n[DONE] 频道 {channel_count} | 4K {fourk_count} | 线路 {len(final)} | 实测可用 {alive_cnt}", flush=True)
    print(f"[AVG] 平均响应 {summary['avg_alive_ms']}ms", flush=True)


if __name__ == "__main__":
    main()
