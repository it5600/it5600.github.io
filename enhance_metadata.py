#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""为 M3U 补齐 EPG 匹配元数据（社区最佳实践）：
1) tvg-name = 频道显示名（mytv-android issue #230 共识：name 优先匹配 display-name）
2) tvg-id   = 规范化频道名（第三顺位兜底，供严格按 id 匹配的播放器使用）
不改动 tvg-logo / group-title / response-time / 线路。
"""
import re
import sys

SRC = sys.argv[1] if len(sys.argv) > 1 else "iptv/live.m3u"
DST = sys.argv[2] if len(sys.argv) > 2 else SRC


def add_attr(line, key, value):
    """在 #EXTINF 行补属性；已存在则保留原值。"""
    if re.search(rf'\b{key}="[^"]*"', line):
        return line
    # 插入到 duration 之后、第一个属性之前
    if line.startswith("#EXTINF:"):
        m = re.match(r"(#EXTINF:-?\d+)", line)
        if m:
            return m.group(1) + f' {key}="{value}"' + line[m.end():]
    return line


def norm_id(name):
    """tvg-id 规范化：用于严格 id 匹配的兜底。"""
    s = name.strip()
    # CCTV1 -> CCTV1（保持）；去掉空格和特殊符号
    s = re.sub(r"\s+", "", s)
    return s


def main():
    lines = open(SRC, encoding="utf-8").read().splitlines()
    out, added_name = [], 0
    for ln in lines:
        if ln.startswith("#EXTINF"):
            name = ln.split(",", 1)[-1].strip()
            ln = add_attr(ln, "tvg-name", name)
            ln = add_attr(ln, "tvg-id", norm_id(name))
            if f'tvg-name="{name}"' in ln:
                added_name += 1
        out.append(ln)
    open(DST, "w", encoding="utf-8").write("\n".join(out) + "\n")
    print(f"输出: {DST} | 补 tvg-name/tvg-id 的 EXTINF 行: {added_name}")


if __name__ == "__main__":
    main()
