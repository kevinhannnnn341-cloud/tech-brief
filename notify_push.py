#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
推送模块：把当天简报的核心看点推到手机（微信 / 飞书）。
=================================================================
设计原则：
  1. 全部靠环境变量，Key 不进代码、不进仓库。
      - PUSHPLUS_TOKEN  → 微信推送（https://www.pushplus.plus，扫码登录免费拿 token）
      - FEISHU_WEBHOOK  → 飞书群机器人（群设置 → 添加机器人 → 自定义机器人 → 复制 webhook 地址）
      - PUBLIC_URL      → 简报的在线地址（GitHub Pages 地址，用来让人点进去看全文）
  2. 一个都没配 → 静默跳过，不影响主流程。
  3. 推送失败 → 只记日志，不让整个任务失败（日报生成本身才是主角）。

本地不联网也能验：python3 -c "import notify_push; print(notify_push.build_digest('### 标题一'))"
"""

import logging
import os
import re
from typing import List, Optional, Tuple

import requests

PUSHPLUS_URL = "https://www.pushplus.plus/send"
MAX_ITEMS_IN_PUSH = 8          # 八个分类各取头条，正好一条一屏
TIMEOUT = 15


def build_digest(md_text: str, max_items: int = MAX_ITEMS_IN_PUSH) -> Tuple[str, List[str]]:
    """从简报里抽出「日期」和「各分类的头条」，用于手机端速览。

    注意：不能按顺序取前 6 条——那样全是第一类（AI）的内容。
    这里按分类轮流取，保证推文里能看到时政、创投、科研各一条。
    """
    date = ""
    m = re.search(r"# .*?(20\d{2}-\d{2}-\d{2})", md_text)
    if m:
        date = m.group(1)

    sections: List[Tuple[str, List[str]]] = []
    current: Optional[Tuple[str, List[str]]] = None
    for line in md_text.splitlines():
        line = line.strip()
        if line.startswith("## ") and not line.startswith("## 附"):
            current = (line[3:].strip(), [])
            sections.append(current)
        elif line.startswith("### ") and current is not None:
            title = re.sub(r"^\d+\.\s*", "", line[4:].strip())
            current[1].append(title)

    items: List[str] = []
    for round_idx in range(3):                      # 每类最多取 3 条
        for name, titles in sections:
            if round_idx < len(titles):
                short = name.split("、")[0]         # “一、大模型…”只留序号，省手机屏幕宽度
                items.append(f"{short}｜{titles[round_idx]}")
                if len(items) >= max_items:
                    return date, items
    return date, items


def push_pushplus(title: str, content: str, token: str) -> bool:
    """PushPlus：微信扫码登录后在「一对一推送」页拿 token，发给自己的微信。"""
    try:
        resp = requests.post(
            PUSHPLUS_URL,
            json={"token": token, "title": title, "content": content, "template": "markdown"},
            timeout=TIMEOUT,
        )
        ok = resp.status_code == 200 and '"code":200' in resp.text.replace(" ", "")
        logging.info("PushPlus 推送%s：%s", "成功" if ok else "失败", resp.text[:120])
        return ok
    except Exception as exc:
        logging.warning("PushPlus 推送异常：%s", exc)
        return False


def push_feishu(title: str, content: str, webhook: str) -> bool:
    """飞书自定义机器人：群里加一个机器人，复制它给的 webhook 地址即可。"""
    try:
        resp = requests.post(
            webhook,
            json={"msg_type": "text", "content": {"text": f"{title}\n\n{content}"}},
            timeout=TIMEOUT,
        )
        body = resp.text or ""
        ok = resp.status_code == 200 and ('"code":0' in body.replace(" ", "") or "success" in body.lower())
        logging.info("飞书推送%s：%s", "成功" if ok else "失败", body[:120])
        return ok
    except Exception as exc:
        logging.warning("飞书推送异常：%s", exc)
        return False


def notify_all(md_path, public_url: str = "") -> None:
    """读简报 → 拼速览 → 按配置推送到微信/飞书。全部失败也不抛异常。"""
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    public_url = (public_url or os.environ.get("PUBLIC_URL", "")).strip()

    if not token and not webhook:
        logging.info("未配置 PUSHPLUS_TOKEN / FEISHU_WEBHOOK，跳过推送")
        return

    try:
        md_text = md_path.read_text(encoding="utf-8")
    except Exception as exc:
        logging.warning("读不到简报，跳过推送：%s", exc)
        return

    date, items = build_digest(md_text)
    title = f"科技简报 {date or ''}".strip()
    lines = ["**今日看点**", ""]
    lines += [f"- {x}" for x in items]
    if public_url:
        lines += ["", f"[点这里看全文]({public_url})"]
    content = "\n".join(lines)

    if token:
        push_pushplus(title, content, token)
    if webhook:
        push_feishu(title, content, webhook)
