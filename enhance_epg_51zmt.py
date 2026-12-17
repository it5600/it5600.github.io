#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
恩山经验落地：修复失效 EPG + 用 51zmt 数字 channel id 精确匹配
- 当前源 x-tvg-url 指向 epg.112114.xyz / live.fanmingming.com，国内实测超时不可达
- 替换为恩山论坛推荐的 epg.51zmt.top:8000/e.xml.gz（实测 200 / 0.15s / 100KB）
- 央视/卫视 tvg-id 改为 51zmt 的数字 id（1-17=CCTV1-17，卫视见映射表），
  mytv-android 等播放器按 tvg-id 精确匹配 display-name，节目单命中率显著提升
用法: python enhance_epg_51zmt.py <input.m3u> [output.m3u]
"""
import re
import sys
import shutil
from pathlib import Path

# 恩山 epg.51zmt.top 实测 channel 映射（display-name -> 数字 id）
CHANNEL_ID = {
    "CCTV1": "1", "CCTV2": "2", "CCTV3": "3", "CCTV4": "4", "CCTV5": "5",
    "CCTV5+": "6", "CCTV6": "7", "CCTV7": "8", "CCTV8": "9", "CCTV9": "10",
    "CCTV10": "11", "CCTV11": "12", "CCTV12": "13", "CCTV13": "14",
    "CCTV14": "15", "CCTV15": "16", "CCTV17": "17",
    "海峡卫视": "21", "湖南卫视": "27", "浙江卫视": "28", "江苏卫视": "29",
    "北京卫视": "30", "东方卫视": "31", "安徽卫视": "32", "广东卫视": "33",
    "深圳卫视": "34", "辽宁卫视": "36", "旅游卫视": "37", "山东卫视": "38",
    "天津卫视": "39", "重庆卫视": "40", "东南卫视": "41", "甘肃卫视": "42",
    "广西卫视": "43", "贵州卫视": "44", "河北卫视": "45", "黑龙江卫视": "46",
    "河南卫视": "47", "湖北卫视": "48", "江西卫视": "50", "吉林卫视": "51",
    "内蒙古卫视": "52", "宁夏卫视": "53", "山西卫视": "54", "陕西卫视": "55",
    "四川卫视": "56",
}
EPG_URL = "http://epg.51zmt.top:8000/e.xml.gz"


def main():
    src = Path(sys.argv[1])
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else src
    text = src.read_text(encoding="utf-8")
    lines = text.splitlines()
    out = []
    changed_id = 0
    for ln in lines:
        if ln.startswith("#EXTM3U"):
            # 替换失效 EPG 源为恩山可用的 51zmt（保留其他属性）
            ln = re.sub(r'x-tvg-url="[^"]*"', f'x-tvg-url="{EPG_URL}"', ln)
        if ln.startswith("#EXTINF"):
            m_name = re.search(r'tvg-name="([^"]+)"', ln)
            if m_name:
                name = m_name.group(1)
                eid = CHANNEL_ID.get(name)
                if eid:
                    # 用 51zmt 数字 id 覆盖，播放器才能按 id 精确匹配节目单
                    if re.search(r'tvg-id="[^"]*"', ln):
                        ln = re.sub(r'tvg-id="[^"]*"', f'tvg-id="{eid}"', ln, count=1)
                    else:
                        ln = ln.replace("#EXTINF:", f'#EXTINF:-1 tvg-id="{eid}" ', 1)
                    changed_id += 1
        out.append(ln)
    result = "\n".join(out) + "\n"
    # 追加处理说明
    result = result.replace(
        "# 生成时间:",
        "# EPG源: 51zmt(恩山经验, 替换原失效的112114/fanmingming)\n# 生成时间:",
        1,
    )
    if dst != src:
        shutil.copy2(src, dst)
    dst.write_text(result, encoding="utf-8")
    print(f"EPG源替换为: {EPG_URL}")
    print(f"tvg-id 精确映射频道数: {changed_id}")
    print(f"输出: {dst}")


if __name__ == "__main__":
    main()
