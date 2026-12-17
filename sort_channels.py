#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整理直播源：央视频道统一命名并按 CCTV1..CCTV17 数字排序；去掉无效/变体重复。

用法: python sort_channels.py [输入m3u] [输出m3u]
默认读写 iptv/live.m3u。
"""
import re
import sys

SRC = sys.argv[1] if len(sys.argv) > 1 else "iptv/live.m3u"
DST = sys.argv[2] if len(sys.argv) > 2 else SRC

GROUP_ORDER = ["4K", "央视", "卫视", "体育", "国际港澳台", "地方",
               "影视娱乐", "少儿卡通", "新闻财经", "其他"]


def cctv_num(name):
    """从央视频道名提取数字；非纯 CCTVn 返回 None。"""
    s = name.replace(" ", "").upper()
    m = re.fullmatch(r"CCTV[-]?(\d{1,2})", s)
    return int(m.group(1)) if m else None


def parse(path):
    lines = open(path, encoding="utf-8").read().splitlines()
    header, entries, cur = [], [], None
    for ln in lines:
        if ln.startswith("#EXTINF"):
            gm = re.search(r'group-title="([^"]+)"', ln)
            name = ln.split(",", 1)[-1].strip()
            cur = {"line": ln, "name": name, "group": gm.group(1) if gm else "其他", "url": None}
        elif ln.startswith("http") and cur:
            cur["url"] = ln.strip()
            entries.append(cur)
            cur = None
        elif ln.startswith("#") and not entries:
            # 头部注释（第一条 EXTINF 之前），跳过分组标记
            if not ln.startswith("# ==="):
                header.append(ln)
    return header, entries


def main():
    header, entries = parse(SRC)

    # 央视组：统一命名 + 去变体
    cleaned = []
    for e in entries:
        if e["group"] == "央视":
            n = cctv_num(e["name"])
            if n is None:
                # CCTV-14少儿 / CCTV-1综合 等变体：映射到数字频道
                m = re.search(r"(\d{1,2})", e["name"])
                if m:
                    n = int(m.group(1))
                else:
                    continue  # 无法识别的央视条目丢弃
            e["name"] = f"CCTV{n}"
            e["_num"] = n
            # 重写 EXTINF 名称部分
            e["line"] = e["line"].rsplit(",", 1)[0] + "," + e["name"]
        cleaned.append(e)

    # 排序键：分组顺序 -> 央视数字 -> 组内原名
    def key(e):
        gi = GROUP_ORDER.index(e["group"]) if e["group"] in GROUP_ORDER else 99
        if e["group"] == "央视":
            return (gi, e["_num"], e["name"])
        return (gi, e["name"])

    cleaned.sort(key=key)

    # 更新头部统计
    out = []
    for h in header:
        if h.startswith("# 频道 "):
            ch = len({(e["group"], e["name"]) for e in cleaned})
            k4 = len({e["name"] for e in cleaned if e["group"] == "4K"})
            out.append(f"# 频道 {ch} | 4K {k4} | 线路 {len(cleaned)} | 已按央视数字排序")
        elif h.startswith("# 测速:"):
            out.append("# 测速: 硬探测 + 央视按 CCTV1-17 数字排序")
        else:
            out.append(h)

    last_group = None
    for e in cleaned:
        if e["group"] != last_group:
            out.append(f"# === {e['group']} ===")
            last_group = e["group"]
        out.append(e["line"])
        out.append(e["url"])

    open(DST, "w", encoding="utf-8").write("\n".join(out) + "\n")

    # 报告
    cctv = [e for e in cleaned if e["group"] == "央视"]
    nums = sorted({e["_num"] for e in cctv})
    print(f"输出: {DST}")
    print(f"总条目 {len(cleaned)} | 频道 {len({(e['group'],e['name']) for e in cleaned})}")
    print(f"央视频道 {len({e['name'] for e in cctv})} 个: {', '.join('CCTV'+str(n) for n in nums)}")


if __name__ == "__main__":
    main()
