#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把最新一份简报复制成 index.html，并在页面底部加上「往期归档」链接列表。
=================================================================
为什么不用 GitHub Pages 的 Jekyll：Jekyll 会自行处理 md 文件，容易把产物搞乱；
这里全程用纯静态 HTML，最简单也最不容易出岔子。
"""

import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
BRIEF_DIR = BASE_DIR / "briefings"
INDEX = BASE_DIR / "index.html"


def main() -> int:
    htmls = sorted(
        [f for f in BRIEF_DIR.glob("*科技简报*.html") if "千帆版" not in f.name],
        reverse=True,
    )
    if not htmls:
        print("没有找到任何 html 简报，跳过")
        return 1

    latest = htmls[0]
    html = latest.read_text(encoding="utf-8")

    # 往期归档：按日期倒序，最多列 60 期
    links = []
    for f in htmls[:60]:
        date = re.search(r"(20\d{2}-\d{2}-\d{2})", f.name)
        label = date.group(1) if date else f.stem
        links.append(f'      <li><a href="briefings/{f.name}">{label}</a></li>')

    archive = (
        '\n<section style="max-width:780px;margin:0 auto 80px;padding:0 32px;'
        'font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\',sans-serif">'
        '<hr style="border:none;height:1px;background:#e8e6e1;margin:48px 0">'
        '<h3 style="font-size:15px;color:#8b929b;font-weight:600;letter-spacing:.04em">往期归档</h3>'
        '<ul style="list-style:none;padding:0;font-size:14px;line-height:2">\n'
        + "\n".join(links)
        + "\n    </ul>\n  </section>\n"
    )
    # 归档链接用相对路径，GitHub Pages 上的目录结构与仓库保持一致
    html = html.replace("</body>", archive + "</body>") if "</body>" in html else html + archive
    INDEX.write_text(html, encoding="utf-8")
    print(f"已生成 index.html（来自 {latest.name}，归档 {len(links)} 期）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
