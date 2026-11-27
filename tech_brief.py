#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
全自动每日全球科技前沿资讯简报生成器
=========================================================
工作流：
  1) Python 抓取多源 RSS（国外科技媒体 + 国内 AI 媒体）+ OpenRouter 实时免费模型清单
  2) 本地清洗去噪：时间窗过滤、标题去重、单源限流、HTML 剥离、字数截断
  3) 调用大模型（默认 Gemini 2.5 Flash，temperature=0.1）做翻译/分类/结构化排版
  4) 输出带日期的 Markdown 简报，并做「链接白名单校验」防幻觉

设计原则（防幻觉铁律）：
  - 大模型的唯一事实来源 = 本次抓取到的素材清单（编号 [1]..[N]）
  - 素材里没有的分类，直接写“今日暂无相关动态”，不允许凑数
  - 生成后由代码做二次校验：输出里的每个 URL 必须能在素材白名单里找到

用法：
  python tech_brief.py                # 正常跑，生成今天的简报
  python tech_brief.py --dry-run      # 只抓取+打印素材，不调模型（0 成本调试）
  python tech_brief.py --mock         # 用假模型占位输出，验证排版与校验逻辑
  python tech_brief.py --hours 72     # 放宽时间窗到 72 小时
  python tech_brief.py --provider hunyuan   # 临时切换备用模型
"""

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import unicodedata
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests
import feedparser

html_escape = html.escape

# ============================================================
# 一、全局配置区（日常只需要改这里）
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

# 简报输出目录（.md 文件按日期命名，例如 2026-11-27-科技简报.md）
OUTPUT_DIR = BASE_DIR / "briefings"
# 原始素材留档目录（每天一份 JSON，方便事后核查“模型有没有编”）
RAW_DIR = BASE_DIR / "data"
# 日志目录
LOG_DIR = BASE_DIR / "logs"

# ---- 大模型配置 ----
# 主用：Google Gemini。Key 优先从环境变量 / .env 读取，其次读下面的常量
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")   # ← 也可以直接把这行引号里填上你的 Key
GEMINI_MODEL = "gemini-3.6-flash"
# Gemini 模型链：主模型 503（过载）时自动换下一个。实测本机通过代理可用的是 3.6 / 3.5 / 3.1-lite
GEMINI_MODEL_FALLBACKS = ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.1-flash-lite"]
TEMPERATURE = 0.1          # 低温，压住模型自由发挥的冲动
URL_REPAIR_RATIO = 0.86     # 近似链接自动纠正的相似度下限（低于它就当编造，如实报警）
MAX_OUTPUT_TOKENS = 32768  # 输出的 token 上限；8 个分类约需 4-6K token，留大余量防截断
THINKING_BUDGET = 0        # Gemini 3.x 的思考预算：0 = 不思考，把配额全给正文（实测必须关，否则正文被截断）

# ---- 代理（国内环境的必需项）----
# generativelanguage.googleapis.com 在国内直连不通，必须走本地代理。
# 配置写在 .env 的 TECH_BRIEF_PROXY（例如 http://127.0.0.1:1087），留空则不走代理。
# 注意：这里只放开关，实际读取放在 get_proxy_url() 里，因为 .env 是在 main() 里才加载的。
# 抓 RSS 是否也走代理：False 时只在调模型时挂代理，抓取走直连（更快，多数外媒可直连）
PROXY_FOR_FEEDS = False

# 备用模型：全部走 OpenAI 兼容接口（/v1/chat/completions），换平台只改 base_url/model
# 注意：这里的 api_key 都从环境变量读，不要把 Key 硬编码进代码里
PROVIDERS: Dict[str, Dict[str, Any]] = {
    "gemini": {
        "kind": "gemini",
        "model": GEMINI_MODEL,
        "api_key_env": "GEMINI_API_KEY",
    },
    # 腾讯混元（OpenAI 兼容模式，控制台里开通后拿 Key）
    "hunyuan": {
        "kind": "openai_compat",
        "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "model": "hunyuan-turbos-latest",
        "api_key_env": "HUNYUAN_API_KEY",
    },
    # 阿里云百炼（DashScope 兼容模式，qwen 系列）
    "dashscope": {
        "kind": "openai_compat",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "api_key_env": "DASHSCOPE_API_KEY",
    },
    # 智谱 AI（GLM 系列）
    "zhipu": {
        "kind": "openai_compat",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4.6",
        "api_key_env": "ZHIPU_API_KEY",
    },
    # 百度千帆（v2 版本已提供 OpenAI 兼容入口）
    # 实测（2026-11-27）：该账号处于欠费状态，ernie 系与 deepseek 系返回 403 account_overdue，
    # 只有 qwen3.5-397b-a17b 还能用，所以把它放主位；账户充值后前面的模型会自动接上。
    "qianfan": {
        "kind": "openai_compat",
        "base_url": "https://qianfan.baidubce.com/v2",
        "model": "qwen3.5-397b-a17b",
        "model_fallbacks": ["ernie-5.5-flash-preview", "deepseek-v4-pro"],
        "api_key_env": "QIANFAN_API_KEY",
    },
}

# 主模型失败时，按顺序尝试的兜底链（Key 没配的会自动跳过）
FALLBACK_ORDER = ["gemini", "hunyuan", "dashscope", "zhipu", "qianfan"]

# ---- 抓取参数 ----
TIME_WINDOW_HOURS = 48          # 只保留最近 48 小时内的新闻
FREEWARE_WINDOW_HOURS = 168     # “免费额度/降价/开源福利”太稀有，单独放宽到 7 天
MAX_ITEMS_PER_SOURCE = 5        # 单个源最多取几条，防止某一家刷屏（源变多后收紧）
MAX_TOTAL_ITEMS = 60            # 喂给模型的总条目上限；实测 80 条会让 prompt 到 13K token，主模型容易卡死
SUMMARY_MAX_CHARS = 240         # 单条摘要截断长度
HTTP_TIMEOUT = 20               # 单次请求超时（秒）
HTTP_RETRIES = 2                # 失败重试次数（指数退避）
DEDUP_RATIO = 0.82              # 标题相似度阈值，超过即视为同一事件

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# ---- 信源清单（下列 URL 均已实测可抓取；priority 数字越小越靠前）----
# hint 只是给模型的“软提示”，最终分类仍以正文内容为准
FEEDS: List[Dict[str, Any]] = [
    # ---------- 国外：综合科技 + AI ----------
    {"name": "TechCrunch AI", "url": "https://techcrunch.com/category/artificial-intelligence/feed/", "priority": 1, "hint": "AI/融资/产品"},
    {"name": "The Verge AI", "url": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "priority": 1, "hint": "AI/消费科技"},
    {"name": "Ars Technica", "url": "https://feeds.arstechnica.com/arstechnica/index", "priority": 2, "hint": "硬科技/政策"},
    {"name": "Techmeme", "url": "https://www.techmeme.com/feed.xml", "priority": 2, "hint": "行业聚合/头部动态"},
    {"name": "The Decoder", "url": "https://the-decoder.com/feed/", "priority": 3, "hint": "AI 深度"},
    {"name": "Hacker News (100+ pts)", "url": "https://hnrss.org/newest?points=100", "priority": 3, "hint": "极客/开源/开发者"},
    {"name": "MIT Tech Review", "url": "https://www.technologyreview.com/feed/", "priority": 4, "hint": "前沿科技"},
    # VentureBeat：2026-11 实测 feed 内容滞后到 8 月，且每次超时重试耗 40 秒，暂时停用
    {"name": "VentureBeat AI", "url": "https://venturebeat.com/category/ai/feed/", "priority": 5, "hint": "企业级 AI", "enabled": False},
    {"name": "IEEE Spectrum AI", "url": "https://spectrum.ieee.org/feeds/topic/artificial-intelligence.rss", "priority": 5, "hint": "硬件/工程"},
    # ---------- 国外：厂商一手博客（模型发布第一现场）----------
    {"name": "OpenAI News", "url": "https://openai.com/news/rss.xml", "priority": 1, "hint": "模型/产品发布"},
    {"name": "Google AI Blog", "url": "https://blog.google/technology/ai/rss/", "priority": 1, "hint": "Gemini/模型发布"},
    {"name": "Google DeepMind", "url": "https://deepmind.google/blog/rss.xml", "priority": 2, "hint": "研究/模型"},
    # Hugging Face：本机直连不通（超时），每次白等 40 秒；要它就得先挂代理，故停用
    {"name": "Hugging Face Blog", "url": "https://huggingface.co/blog/feed.xml", "priority": 3, "hint": "开源权重/模型卡", "enabled": False},
    # ---------- 国内：前沿 AI 动态 ----------
    {"name": "量子位", "url": "https://www.qbitai.com/feed", "priority": 2, "hint": "国内 AI/大模型"},
    {"name": "InfoQ 中文", "url": "https://www.infoq.cn/feed", "priority": 4, "hint": "开发者/工程实践"},
    {"name": "少数派", "url": "https://sspai.com/feed", "priority": 6, "hint": "工具/效率"},
    # ---------- 国内时政与财经（2026-11-27 实测可用）----------
    {"name": "界面新闻", "url": "https://a.jiemian.com/index.php?m=article&a=rss", "priority": 4, "hint": "国内财经/商业", "board": "国内时政财经"},
    {"name": "中国新闻网", "url": "https://www.chinanews.com.cn/rss/scroll-news.xml", "priority": 4, "hint": "国内时政/要闻", "board": "国内时政财经"},
    # ---------- 国际时政与财经（2026-11-27 实测可用）----------
    {"name": "CNBC", "url": "https://www.cnbc.com/id/100003114/device/rss/rss.html", "priority": 3, "hint": "全球市场/财经", "board": "国际时政财经"},
    {"name": "Politico", "url": "https://rss.politico.com/politics-news.xml", "priority": 5, "hint": "美国政治", "board": "国际时政财经"},
    {"name": "NPR World", "url": "https://feeds.npr.org/1004/rss.xml", "priority": 4, "hint": "国际要闻", "board": "国际时政财经"},
    # ---------- 创投与融资风向（2026-11-27 实测可用）----------
    {"name": "创业邦", "url": "https://www.cyzone.cn/rss/", "priority": 4, "hint": "国内创投", "board": "创投风向"},
    {"name": "Tech.eu", "url": "https://tech.eu/feed/", "priority": 4, "hint": "欧洲创业/融资", "board": "创投风向"},
    {"name": "Sifted", "url": "https://sifted.eu/feed", "priority": 4, "hint": "欧洲 VC/初创", "board": "创投风向"},
    # ---------- 其他科技创新（非 AI）----------
    # Nature 的 feed 单次要 50 秒（内容不错但太慢），先停用；要改用把 enabled 改 True
    {"name": "Nature News", "url": "https://www.nature.com/nature.rss", "priority": 3, "hint": "基础科研", "board": "其他科技创新", "timeout": 45, "retries": 0, "enabled": False},
    {"name": "ScienceDaily", "url": "https://www.sciencedaily.com/rss/all.xml", "priority": 4, "hint": "科研综合", "board": "其他科技创新"},
    {"name": "Quanta", "url": "https://www.quantamagazine.org/feed/", "priority": 3, "hint": "数学/物理深度", "board": "其他科技创新"},
    {"name": "Phys.org", "url": "https://phys.org/rss-feed/", "priority": 5, "hint": "物理/材料/太空", "board": "其他科技创新"},
    {"name": "Science News", "url": "https://www.science.org/rss/news_current.xml", "priority": 4, "hint": "科研前沿", "board": "其他科技创新"},
]

# 分板块配额：保证每个板块都有货，不被 AI 类挤占（空字符串 = 原有的人工智能/科技源）
BOARD_CAPS = {
    "": 26,
    "其他科技创新": 9,
    "创投风向": 9,
    "国内时政财经": 8,
    "国际时政财经": 8,
}
BOARD_CAP_DEFAULT = 6

# “开发者福利”关键词：命中后进入 7 天时间窗，并在素材里打上标记提醒模型归入该类
FREEWARE_KEYWORDS = [
    "free tier", "free trial", "free credits", "free token", "free tokens",
    "open weights", "open-source", "open source", "price cut", "price drop",
    "discount", "giveaway", "no cost", "zero cost", "credits", "coupon",
    "免费", "限免", "降价", "开源", "白嫖", "赠送", "额度", "优惠",
]

# 相关性关键词：用于给素材打分，压掉“科技媒体附带的购物/礼品/活动报名”噪音
RELEVANCE_KEYWORDS = [
    "ai", "a.i.", "artificial intelligence", "llm", "large language model", "model",
    "gpt", "claude", "gemini", "llama", "qwen", "deepseek", "mistral", "grok",
    "openai", "anthropic", "deepmind", "nvidia", "tpu", "gpu", "chip", "semiconductor",
    "data center", "agent", "agentic", "autonomous", "robot", "embodied",
    "open source", "open-source", "hugging face", "vllm", "inference", "fine-tune",
    "benchmark", "token", "api", "cursor", "copilot", "coding",
    "funding", "raises", "valuation", "series a", "series b", "acquires", "ipo",
    "大模型", "智能体", "多模态", "开源", "算力", "芯片", "机器人", "具身",
    "模型", "发布", "融资", "降价", "免费", "推理", "训练", "开发者",
]


# OpenRouter 免费模型清单（结构化 API，比“靠新闻描述免费额度”可靠得多）
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_MAX_FREE = 6

# 空泛套话黑名单（仅用于生成后检测并写日志，不修改正文）
BANNED_PHRASES = [
    "头部厂商持续优化", "迎来新范式", "赋能千行百业", "生态闭环",
    "全面升级", "引领行业", "深度融合", "持续发力", "重塑格局",
    "随着人工智能的快速发展", "在当今数字化时代", "值得一提的是",
]


# ============================================================
# 二、基础设施：日志 / .env / 时间工具
# ============================================================

def setup_logging(date_str: str) -> None:
    """同时输出到控制台和 logs/ 目录，方便定时任务跑完后回溯。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"tech_brief-{date_str}.log"
    # 每次运行覆盖当天日志（同一天重跑不至于无限膨胀）
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.FileHandler(log_file, mode="w", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def load_dotenv_if_exists() -> None:
    """极简 .env 读取（不额外依赖 python-dotenv）。
    只支持 KEY=VALUE 和 # 注释，够用；已存在的环境变量优先，不被覆盖。"""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def now_local() -> datetime:
    return datetime.now().astimezone()


def get_proxy_url() -> str:
    """运行时读代理地址。
    不能在模块顶层读：.env 是在 main() 里才注入 os.environ 的，
    顶层读会拿到空值，导致“明明配了代理却仍直连失败”。
    优先级：TECH_BRIEF_PROXY（本项目专用） > 系统 HTTPS_PROXY。"""
    for name in ("TECH_BRIEF_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def entry_datetime(entry: Any) -> Optional[datetime]:
    """从 feedparser 条目里取发布时间，统一转成带时区的 UTC datetime。
    很多源用 published，也有用 updated 的，两个都试；都取不到就返回 None。"""
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        struct = getattr(entry, key, None) or entry.get(key)
        if struct:
            try:
                return datetime(*struct[:6], tzinfo=timezone.utc)
            except Exception:
                continue
    return None


def strip_html(raw: str) -> str:
    """去掉 HTML 标签、压缩空白，得到纯文本摘要。"""
    if not raw:
        return ""
    text = re.sub(r"<script.*?</script>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&#\d+;", " ", text)
    text = re.sub(r"&[a-zA-Z]+;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_title(title: str) -> str:
    """标题归一化：小写 + 去标点 + 去重音 + 去掉尾部的 (记者/媒体名)，用于跨源去重。"""
    t = unicodedata.normalize("NFKD", title).lower()
    # Techmeme 这类聚合源的标题常以 “(Ben Jiang/South China Morning Post)” 结尾
    t = re.sub(r"[\(（][^\)）]{2,60}[\)）]\s*$", " ", t)
    t = re.sub(r"[^\w\u4e00-\u9fff ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# ============================================================
# 三、抓取层
# ============================================================

def http_get(url: str, timeout: int = HTTP_TIMEOUT, retries: int = HTTP_RETRIES) -> Optional[requests.Response]:
    """带 UA、超时与指数退避重试的 GET。失败返回 None，绝不抛异常中断整轮抓取。"""
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    proxies = None
    if PROXY_FOR_FEEDS:
        proxy = get_proxy_url()
        if proxy:
            proxies = {"http": proxy, "https": proxy}
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout, proxies=proxies)
            if resp.status_code == 200 and resp.content:
                return resp
            logging.warning("HTTP %s <- %s", resp.status_code, url)
        except requests.RequestException as exc:
            logging.warning("请求失败(%s) %s: %s", type(exc).__name__, url, exc)
        if attempt < HTTP_RETRIES:
            time.sleep(2 ** attempt)  # 1s, 2s 退避
    return None


def fetch_one_feed(src: Dict[str, Any], cutoff: datetime, freeware_cutoff: datetime) -> List[Dict[str, Any]]:
    """抓取单个 RSS 源并就地清洗。任何异常都吞掉，保证单源失败不影响全局。"""
    resp = http_get(src["url"],
                    timeout=int(src.get("timeout", HTTP_TIMEOUT)),
                    retries=int(src.get("retries", HTTP_RETRIES)))
    if resp is None:
        logging.warning("× 抓取失败，跳过：%s", src["name"])
        return []

    feed = feedparser.parse(resp.content)
    if not feed.entries:
        logging.warning("× 无条目（可能是不提供 RSS 的站点）：%s", src["name"])
        return []

    items: List[Dict[str, Any]] = []
    for entry in feed.entries:
        title = strip_html(entry.get("title", "")).strip()
        link = (entry.get("link") or "").strip()
        if not title or not link:
            continue

        # 摘要：summary 优先，其次 content
        raw_summary = entry.get("summary", "") or ""
        if not raw_summary and entry.get("content"):
            try:
                raw_summary = entry["content"][0].get("value", "")
            except Exception:
                raw_summary = ""
        summary = strip_html(raw_summary)[:SUMMARY_MAX_CHARS]

        published = entry_datetime(entry)

        # 时区纠偏：部分源把北京时间当 GMT 写进 RSS，会解析出“未来时间”。超过 1 小时就回退 8 小时
        if published is not None and published > datetime.now(timezone.utc) + timedelta(hours=1):
            published = published - timedelta(hours=8)

        # 判断是否命中“福利类”关键词（标题+摘要都查）
        blob = f"{title} {summary}".lower()
        is_freeware = any(kw.lower() in blob for kw in FREEWARE_KEYWORDS)

        # 时间窗过滤：无日期的条目也保留（标为未知），但只给福利类和官方源放宽
        if published is not None:
            limit = freeware_cutoff if is_freeware else cutoff
            if published < limit:
                continue

        items.append({
            "source": src["name"],
            "priority": src["priority"],
            "title": title,
            "link": link,
            "summary": summary,
            "published": published.isoformat() if published else "",
            "date_text": published.astimezone().strftime("%Y-%m-%d %H:%M") if published else "时间未知",
            "freeware_hit": is_freeware,
            "board": src.get("board", ""),
        })

    logging.info("√ %-22s 抓到 %2d 条（时间窗内 %d 条）", src["name"], len(feed.entries), len(items))
    return items


def fetch_openrouter_free_models() -> List[Dict[str, Any]]:
    """查询 OpenRouter 实时模型价格表，取出 prompt 价格为 0 的免费模型。
    这是“免费 Token/限时免费模型”最硬的证据来源：数字直接来自官方接口。"""
    resp = http_get(OPENROUTER_MODELS_URL, timeout=25)
    if resp is None:
        return []
    try:
        payload = resp.json()
    except ValueError:
        logging.warning("× OpenRouter 返回非 JSON，跳过")
        return []

    free_models: List[Dict[str, Any]] = []
    for m in payload.get("data", []):
        pricing = m.get("pricing") or {}
        try:
            prompt_price = float(pricing.get("prompt", "1"))
        except (TypeError, ValueError):
            continue
        if prompt_price != 0.0:
            continue
        mid = m.get("id", "")
        if not mid or ":free" not in mid:
            continue
        free_models.append({
            "id": mid,
            "name": m.get("name", mid),
            "context": m.get("context_length"),
            "link": f"https://openrouter.ai/{mid.split(':')[0]}",
        })

    # 取上下文最长的几个（通常也是能力最强的），最多 6 条
    free_models.sort(key=lambda x: -(x.get("context") or 0))
    logging.info("√ OpenRouter 免费模型 %d 个（取前 %d）", len(free_models), OPENROUTER_MAX_FREE)
    return free_models[:OPENROUTER_MAX_FREE]


def collect_materials(hours: int) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """并发抓取所有源（用线程池，8 个并发足够），返回去重排序后的素材列表。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=hours)
    freeware_cutoff = now_utc - timedelta(hours=max(hours, FREEWARE_WINDOW_HOURS))

    raw_items: List[Dict[str, Any]] = []
    ok_sources = 0

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch_one_feed, src, cutoff, freeware_cutoff): src
                   for src in FEEDS if src.get("enabled", True)}
        for fut in as_completed(futures):
            src = futures[fut]
            try:
                got = fut.result()
            except Exception as exc:  # 双保险，理论上 fetch_one_feed 已吞异常
                logging.warning("× %s 线程异常：%s", src["name"], exc)
                got = []
            if got:
                ok_sources += 1
                raw_items.extend(got)

    # --- 跨源去重：同一事件常被 3 家媒体同时报道，只留优先级最高的一家 ---
    raw_items.sort(key=lambda x: (x["priority"], -_ts(x["published"])))
    kept: List[Dict[str, Any]] = []
    kept_norm: List[str] = []
    for item in raw_items:
        norm = normalize_title(item["title"])
        if not norm:
            continue
        is_dup = False
        for prev in kept_norm:
            # ① 相似度阈值；② 一方是另一方的子串（Techmeme 标题常带原文前缀）
            if SequenceMatcher(None, norm, prev).ratio() > DEDUP_RATIO:
                is_dup = True
                break
            if min(len(norm), len(prev)) >= 20 and (norm in prev or prev in norm):
                is_dup = True
                break
        if is_dup:
            continue
        kept.append(item)
        kept_norm.append(norm)

    # --- 单源限流：防止某一家媒体霸榜 ---
    per_source_count: Dict[str, int] = {}
    limited: List[Dict[str, Any]] = []
    for item in kept:
        if per_source_count.get(item["source"], 0) >= MAX_ITEMS_PER_SOURCE:
            continue
        per_source_count[item["source"]] = per_source_count.get(item["source"], 0) + 1
        item["score"] = relevance_score(item)
        limited.append(item)

    # --- 分板块配额 + 板块内按相关性排序 ---
    # 为什么要配额：源变多以后，AI 类条数天然压倒时政/创投，不设帽子就会把别的板块挤没，
    # 结果就是模型只能说“今日暂无相关动态”。
    by_board: Dict[str, List[Dict[str, Any]]] = {}
    for item in limited:
        item["score"] = relevance_score(item)
        by_board.setdefault(item.get("board", ""), []).append(item)

    selected: List[Dict[str, Any]] = []
    for board, cap in BOARD_CAPS.items():
        group = by_board.get(board, [])
        # 板块内：先按相关性得分，同分再按时间新→旧
        group.sort(key=lambda x: (-x["score"], -_ts(x["published"])))
        selected.extend(group[:cap])

    for board, group in by_board.items():
        if board in BOARD_CAPS:
            continue
        group.sort(key=lambda x: (-x["score"], -_ts(x["published"])))
        selected.extend(group[:BOARD_CAP_DEFAULT])

    final_items = selected[:MAX_TOTAL_ITEMS]

    # 最终按时间倒序呈现，方便模型判断“今日最新”
    final_items.sort(key=lambda x: -_ts(x["published"]))

    stats = {
        "sources_total": len(FEEDS),
        "sources_ok": ok_sources,
        "raw_count": len(raw_items),
        "after_dedup": len(kept),
        "final_count": len(final_items),
    }
    return final_items, stats


def relevance_score(item: Dict[str, Any]) -> int:
    """给单条素材打相关性分：标题命中权重 2，摘要命中权重 1，福利类额外 +2。
    目的不是精确排序，而是把“礼品清单/活动报名”这类明显跑题的条目压到队尾。"""
    title = item["title"].lower()
    body = item.get("summary", "").lower()
    title_hits = sum(1 for kw in RELEVANCE_KEYWORDS if kw in title)
    body_hits = sum(1 for kw in RELEVANCE_KEYWORDS if kw in body)
    base = 3 if item.get("board") else 0   # 时政/创投/科研不靠 AI 关键词判断，给基准分
    return title_hits * 2 + body_hits + (2 if item.get("freeware_hit") else 0) + base


def _ts(iso: str) -> float:
    """把 ISO 时间串转成可比较的时间戳；空串排最后。"""
    if not iso:
        return 0.0
    try:
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return 0.0


# ============================================================
# 四、素材打包（喂给模型的就是这一份，编号即引用凭证）
# ============================================================

def build_material_text(items: List[Dict[str, Any]], free_models: List[Dict[str, Any]]) -> str:
    """把素材渲染成带编号的纯文本清单。
    编号 [1]..[N] 是模型唯一被允许引用的事实基础。"""
    lines: List[str] = []
    for idx, it in enumerate(items, start=1):
        tag = "｜★疑似福利/降价/开源" if it["freeware_hit"] else ""
        board = it.get("board", "")
        board_txt = f"｜板块：{board}" if board else ""
        lines.append(f"[{idx}] 来源：{it['source']}｜时间：{it['date_text']}{board_txt}{tag}")
        lines.append(f"     标题：{it['title']}")
        if it["summary"]:
            lines.append(f"     摘要：{it['summary']}")
        lines.append(f"     链接：{it['link']}")

    if free_models:
        lines.append("")
        lines.append("【附加素材：OpenRouter 官方 API 实时统计的免费模型（prompt 价格为 0）】")
        for m in free_models:
            ctx = f"{m['context'] / 1000:.0f}K" if m.get("context") else "未标注"
            lines.append(f"· {m['id']}（{m['name']}，上下文 {ctx}）｜链接：{m['link']}")

    return "\n".join(lines)


def build_allowed_sets(items: List[Dict[str, Any]], free_models: List[Dict[str, Any]]):
    """构造链接白名单与来源白名单，供生成后校验使用。"""
    def norm(url: str) -> str:
        url = url.strip().rstrip(").,，。、）】\"'")
        url = re.sub(r"[?&](utm_[^&]*|ref=[^&]*)", "", url)
        return url.rstrip("/").lower()

    url_map: Dict[str, str] = {}
    for it in items:
        url_map.setdefault(norm(it["link"]), it["link"])
    for m in free_models:
        url_map.setdefault(norm(m["link"]), m["link"])
    url_map.setdefault(norm("https://openrouter.ai/"), "https://openrouter.ai/")
    allowed_urls = set(url_map)
    allowed_sources = {it["source"] for it in items} | {"OpenRouter"}
    return allowed_urls, allowed_sources, norm, url_map


# ============================================================
# 五、Prompt（防幻觉铁律全部写进 System Prompt）
# ============================================================

SYSTEM_PROMPT = """你是一名资深科技情报编译，服务于一位关注 AI 前沿的中国开发者。
你的任务是把给定的英文/中文 RSS 素材，编译成一份中文科技简报。

【绝对铁律 —— 违反任何一条都算任务失败】
1. 唯一事实来源是用户消息里的编号素材清单 [1]..[N]。素材没有的公司、模型、数字、日期、链接，一律不许出现。
2. 每个条目必须同时包含三要素：具体公司/项目名 + 具体动作（发布/上线/涨价/开源/融资/被诉等）+ 信源原文链接。
3. 链接只能原样复制素材中的链接，禁止自己拼接、猜测、缩写或改写 URL。
4. 严禁任何空泛套话。以下表达一律禁止使用：
   “头部厂商持续优化”“迎来新范式”“赋能千行百业”“生态闭环”“全面升级”
   “引领行业”“深度融合”“持续发力”“重塑格局”“随着人工智能的快速发展”。
5. 某一类别素材不足时，直接写“今日暂无相关动态”，不许凑数、不许把旧闻改写成新闻、不许拿行业趋势当新闻。
6. 素材里的时间是唯一可信时间。摘要里没写清楚的事实（比如具体参数量、具体价格），就不要写。
7. 保留英文专有名词原文（模型名、公司名、开源项目名、技术术语），例如 GPT-5.2、Claude、vLLM、CUDA，不要强行翻译成人话。
8. 涉及监管、诉讼、地缘政治的条目，只陈述素材里的事实，不做价值判断，不评论政治人物。
9. 不提供投资建议，不做股价预测。
10. 素材里若有多条讲的是同一件事（例如两家媒体分别报道 Nvidia 暂停出货），只保留一条，
    优先采用官方博客/一线媒体，并注明只保留单一信源，不要重复写两条。
11. 时政类（第七、八类）只做中性事实陈述：谁 + 什么时间 + 做了什么决定或发生了什么。
    不评价政策好坏，不推测动机，不给任何国家的政治人物加形容词，不补充素材之外的背景知识。
12. 创投类只写素材里出现的金额、轮次、投资方、估值、并购对象。
    素材没写金额就只写“完成融资”并注明未披露金额，禁止用“数千万”“数亿”这类模糊猜测。

【输出格式 —— 严格照此排版，不要额外加前言、不要加总结段】
# 只输出下面这种结构，第一个字符就是 “##”：

## 一、大模型与人工智能
### 1. 中文标题（保留英文专名）
- **做了什么**：一句话，谁 + 具体动作 + 关键数字/版本号
- **为什么重要**：一句话，基于素材的事实性影响（不要空话）
- 原文：[TechCrunch AI](https://原始链接)

（同类条目继续 ### 2. ### 3. …… 建议 5-8 条，只挑最重要的）

## 二、AI 智能体与自动化
（智能体框架、Agent 工作流、AI 编程工具如 Cursor/Cline、具身智能；建议 3-5 条，格式同上）

## 三、开发者福利与免费资源
（免费 token 额度、限时免费模型、API 降价、高星开源项目。可引用附加素材里 OpenRouter 的免费模型清单，
写清模型 id、上下文长度与官方链接；建议 2-4 条。若确无内容，写“今日暂无相关福利动态”。）

## 四、前沿硬科技
（算力芯片、机器人、重大科技投融资；建议 3-5 条，格式同上）

## 五、其他科技创新
（素材里标了“板块：其他科技创新”的条目：生物医药、物理、材料、航天、能源等非 AI 的科研突破，
建议 3-5 条。只写素材里给出的发现/数据，不补背景、不写“有望改变未来”。）

## 六、创投与融资风向
（素材里标了“板块：创投风向”的条目：谁融了多少钱、哪一轮、谁投的、哪个赛道在收紧或升温。
建议 3-5 条。金额、轮次、投资方必须与素材完全一致。）

## 七、国际时政与财经要闻
（素材里标了“板块：国际时政财经”的条目：政策、监管、央行与市场、地缘事件。
建议 3-5 条，中性陈述，不评论、不推测。素材不足时写“今日暂无相关动态”。）

## 八、国内时政与财经要闻
（素材里标了“板块：国内时政财经”的条目：国内政策发布、经济数据、产业与监管动向。
建议 3-5 条，中性陈述，只写素材里的事实。素材不足时写“今日暂无相关动态”。）

【写作语气】
中文、克制、信息密度高。每条的“做了什么”与“为什么重要”两行都必须写，缺一行算格式错误
（“为什么重要”只能写素材里能推出的事实性影响，写不出来就写“影响尚不明确”，不要凑）。
不要写“编者按”“综上所述”。八个分类都要出现标题，即使某类只有一条或写“今日暂无相关动态”。
"""


def build_user_prompt(material_text: str, date_str: str, stats: Dict[str, int]) -> str:
    return f"""今天是 {date_str}（北京时间）。下面是从 {stats['sources_ok']} 个 RSS 源抓取、
经去重后保留的 {stats['final_count']} 条素材（最近 48 小时，福利类放宽到 7 天）：

{material_text}

请严格按 System Prompt 的格式与铁律，编译今天的科技简报。
再次强调：链接只能从上面素材里原样复制，素材没有的分类就写“今日暂无相关动态”。"""


# ============================================================
# 六、模型调用层（Gemini 原生 + OpenAI 兼容，统一入口）
# ============================================================

class ProviderError(RuntimeError):
    pass


def _build_gen_config(types_mod, system_prompt: str):
    """构造 GenerateContentConfig：优先关掉思考预算，老 SDK 不认这个字段就退回最简配置。"""
    base = dict(
        system_instruction=system_prompt,
        temperature=TEMPERATURE,
        max_output_tokens=MAX_OUTPUT_TOKENS,
    )
    if THINKING_BUDGET is not None:
        try:
            return types_mod.GenerateContentConfig(
                **base, thinking_config=types_mod.ThinkingConfig(thinking_budget=THINKING_BUDGET))
        except Exception:
            pass  # SDK 版本太老，没有 thinking_config
    return types_mod.GenerateContentConfig(**base)


def _log_finish_reason(resp) -> None:
    """把 finish_reason 记进日志：MAX_TOKENS 就说明正文被截断，这是最常见的隐性失败。"""
    try:
        fr = str(resp.candidates[0].finish_reason)
        um = getattr(resp, "usage_metadata", None)
        logging.info("Gemini finish_reason=%s 用量=%s", fr, um)
        if "MAX_TOKENS" in fr:
            logging.warning("⚠ 输出被 token 上限截断（finish_reason=MAX_TOKENS）")
    except Exception:
        pass


def call_gemini(system_prompt: str, user_prompt: str, api_key: str, model: str) -> Tuple[str, str]:
    """返回 (正文, 实际用上的模型名)。之所以要带上模型名，是因为有降级链，
    头部元信息必须写真实生效的那个，不能写配置里的默认值。"""
    """通过 google-genai SDK 调 Gemini。temperature=0.1 是防幻觉的关键参数之一。
    国内必须走代理：SDK 底层的 httpx 默认读环境变量里的 HTTPS_PROXY，
    所以在构造 client 之前先把代理写进环境变量。"""
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise ProviderError(
            "未安装 google-genai，请执行：pip install google-genai"
        ) from exc

    proxy = get_proxy_url()
    if proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ.setdefault(key, proxy)
        os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
        logging.info("Gemini 走代理：%s", proxy)
    else:
        logging.info("未配置代理，Gemini 将直连（国内大概率超时）")

    last_error = ""
    # 模型链：主模型 503/不可用时自动换下一个，避免因为单个模型过载导致当天断更
    models = [model] + [m for m in GEMINI_MODEL_FALLBACKS if m != model]

    client_kwargs: Dict[str, Any] = {"api_key": api_key}
    try:
        # 单次请求最长 150 秒：实测给 300 秒时主模型会挂满 5 分钟才放弃，
        # 缩短后能更快切到下一个候选模型，整体反而更稳
        client_kwargs["http_options"] = types.HttpOptions(timeout=150_000)
    except Exception:
        pass  # 老版本 SDK 没有这个参数，退化成默认超时

    for idx, model_name in enumerate(models):
        try:
            client = genai.Client(**client_kwargs)
            logging.info("Gemini 请求：%s（第 %d/%d 个候选模型）", model_name, idx + 1, len(models))
            resp = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config=_build_gen_config(types, system_prompt),
            )
            text = getattr(resp, "text", None)
            _log_finish_reason(resp)
            if text and text.strip():
                logging.info("Gemini 成功：%s，输出 %d 字符", model_name, len(text))
                return text, model_name
            last_error = f"{model_name} 返回空文本（可能被安全策略拦截或输出被截断）"
        except Exception as exc:  # 网络超时、429、503、Key 无效等都归到这里
            last_error = f"{model_name}: {type(exc).__name__}: {str(exc)[:200]}"
            # 429/503 值得等一下再换模型；其它错误直接下一个
            if "503" in str(exc) or "429" in str(exc):
                time.sleep(5)
        logging.warning("模型 %s 失败：%s", model_name, last_error)

    raise ProviderError(f"Gemini 全部候选模型均失败。最后一次：{last_error}")


def call_openai_compat(system_prompt: str, user_prompt: str, cfg: Dict[str, Any], api_key: str) -> Tuple[str, str]:
    """腾讯混元 / 阿里百炼 / 智谱 / 千帆 / DeepSeek 等，全部走 /chat/completions。"""
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    payload = {
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": TEMPERATURE,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    # 模型链：cfg 里可以配 model_fallbacks，某个模型没权限/下线就换下一个。
    # 千帆实测：glm-5.3 在这个兼容接口返回空内容，所以默认只用 ernie / deepseek。
    models = [cfg["model"]] + list(cfg.get("model_fallbacks", []))
    last_error = ""

    for model in models:
        payload["model"] = model
        for attempt in range(3):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=180)
            except requests.RequestException as exc:
                last_error = f"{model}: {type(exc).__name__}: {exc}"
                logging.warning("请求异常，重试：%s", last_error)
                time.sleep(2 ** attempt)
                continue

            if resp.status_code == 200:
                data = resp.json()
                try:
                    content = data["choices"][0]["message"]["content"]
                except (KeyError, IndexError) as exc:
                    last_error = f"{model}: 响应结构异常 {str(data)[:150]}"
                    break  # 换下一个模型
                if content and content.strip():
                    logging.info("模型成功：%s（%d 字符）", model, len(content))
                    return content, model
                # 有的模型（如 glm-5.3）只返回推理字段、content 为空，直接换下一个
                last_error = f"{model}: 返回空内容"
                break

            # 429/5xx 值得重试；4xx 多半是模型名或权限问题，直接换模型
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                wait = 2 ** (attempt + 1)
                logging.warning("接口 %s，%ds 后重试（%s）", resp.status_code, wait, model)
                time.sleep(wait)
                continue
            last_error = f"{model} HTTP {resp.status_code}: {resp.text[:200]}"
            break

        logging.warning("模型 %s 未成功：%s", model, last_error)

    raise ProviderError(f"国内兼容接口全部候选模型均失败。最后一次：{last_error}")


def generate_with_chain(provider_name: str, system_prompt: str, user_prompt: str,
                        api_key_override: str = "") -> Tuple[str, str, str]:
    """按 provider_name 优先、其余按 FALLBACK_ORDER 兜底的顺序调用模型。
    返回 (正文, 实际使用的 provider 名)。"""
    order = [provider_name] + [p for p in FALLBACK_ORDER if p != provider_name]
    last_error = ""
    key_count = 0

    for name in order:
        cfg = PROVIDERS.get(name)
        if not cfg:
            continue
        api_key = api_key_override if (name == "gemini" and api_key_override) else os.getenv(cfg["api_key_env"], "")
        # 没配 Key 的 provider 直接跳过；混元的 Key 也可能叫 HUNYUAN_API_KEY，允许通用备用名
        if not api_key:
            continue
        key_count += 1

        logging.info("→ 调用模型：%s (%s, T=%.1f)", name, cfg["model"], TEMPERATURE)
        try:
            if cfg["kind"] == "gemini":
                text, used_model = call_gemini(system_prompt, user_prompt, api_key, cfg["model"])
            else:
                text, used_model = call_openai_compat(system_prompt, user_prompt, cfg, api_key)
            if text and text.strip():
                return text.strip(), name, used_model
            last_error = "空返回"
        except ProviderError as exc:
            last_error = str(exc)
            logging.warning("× %s 失败：%s", name, exc)
        except Exception as exc:  # SDK 内部异常、网络异常等
            last_error = f"{type(exc).__name__}: {exc}"
            logging.warning("× %s 异常：%s", name, last_error)

    if key_count == 0:
        raise ProviderError(
            "未检测到任何可用 API Key。请任选一种方式配置：\n"
            "   ① 在项目目录建 .env 文件写一行 GEMINI_API_KEY=你的Key\n"
            "   ② export GEMINI_API_KEY=你的Key 后再运行\n"
            "   ③ 运行脚本时加 --api-key 你的Key"
        )

    raise ProviderError(f"所有可用模型均失败。最后一次错误：{last_error}")


# ============================================================
# 七、生成后校验（防幻觉的第二道闸门，代码层强制）
# ============================================================

URL_RE = re.compile(r"https?://[^\s\)\]】>\"'，。]+")


def trim_incomplete_tail(text: str) -> Tuple[str, bool]:
    """模型偶尔会在最后一条写到一半就自己停（结尾是 "- **" 这种半截）。
    这种残条既没有链接也读不通，直接删掉，并在日志里说明，别让它混进日报。"""
    lines = text.rstrip().splitlines()
    last_heading = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("### "):
            last_heading = i
            break
    if last_heading is None:
        return text, False
    tail = "\n".join(lines[last_heading:])
    if "- 原文：" in tail or "今日暂无" in tail:
        return text, False          # 最后一条是完整的
    return "\n".join(lines[:last_heading]).rstrip(), True


def validate_output(text: str, allowed_urls: set, allowed_sources: set, norm,
                    url_map: Optional[Dict[str, str]] = None) -> Tuple[str, List[str]]:
    """校验模型输出：
    1) 抽出的每个 URL 是否在素材白名单内（不在=疑似编造）
    2) 是否出现套话黑名单
    3) 是否有分类缺失
    返回 (可能被追加了校验备注的正文, 问题列表)
    """
    problems: List[str] = []

    text, had_tail_bug = trim_incomplete_tail(text)
    if had_tail_bug:
        logging.warning("尾部有一条写到一半的残条，已剔除")

    found_urls = URL_RE.findall(text)

    # 先试着修：模型常把 URL 里的某个词漏掉或改写一个词（如 as-it-merges → as-merge），
    # 这种只差一点点的链接，如果能高置信度匹配到白名单里的某条，就原地替换成正确链接，
    # 而不是留一条坏链让读者点空。
    repaired: List[str] = []
    if url_map:
        for u in sorted({x for x in found_urls if norm(x) not in allowed_urls}):
            best_key, best_ratio = "", 0.0
            host_u = urlsplit(u).netloc.lower()
            for key in url_map:
                if urlsplit(key).netloc.lower() != host_u:
                    continue
                ratio = SequenceMatcher(None, norm(u), key).ratio()
                if ratio > best_ratio:
                    best_key, best_ratio = key, ratio
            if best_ratio >= URL_REPAIR_RATIO and best_key:
                text = text.replace(u, url_map[best_key])
                repaired.append(f"{u} → {url_map[best_key]}")

    if repaired:
        logging.info("已自动纠正 %d 个近似链接", len(repaired))

    found_urls = URL_RE.findall(text)
    unknown = sorted({u for u in found_urls if norm(u) not in allowed_urls})
    if unknown:
        problems.append(f"发现 {len(unknown)} 个不在素材中的链接（疑似编造）：" + "；".join(unknown[:5]))

    if not found_urls:
        problems.append("输出中没有任何原文链接，不符合格式要求")

    hits = [p for p in BANNED_PHRASES if p in text]
    if hits:
        problems.append("命中空泛套话：" + "、".join(hits))

    # 校验来源名是否真实存在于本次抓取的源里（防止模型虚构媒体）
    for name in set(re.findall(r"\[([A-Za-z0-9 \.\-\u4e00-\u9fff]+)\]\(http", text)):
        clean = name.strip()
        # OpenRouter 会出现在“OpenRouter 统计”“OpenRouter 免费模型”之类的变体里，前缀匹配即可
        if clean.startswith("OpenRouter"):
            continue
        # 这几个是模型爱用的通用标签（如 [链接](url)），不是媒体名，放过
        if clean in {"链接", "原文", "来源", "官方链接", "网址", "更多", "详见", "此处"}:
            continue
        if clean not in allowed_sources and clean not in {
            "TechCrunch AI", "The Verge AI", "Ars Technica", "Techmeme", "The Decoder",
            "Hacker News (100+ pts)", "MIT Tech Review", "VentureBeat AI", "IEEE Spectrum AI",
            "OpenAI News", "Google AI Blog", "Google DeepMind", "Hugging Face Blog",
            "量子位", "InfoQ 中文", "少数派",
            "界面新闻", "中国新闻网", "CNBC", "Politico", "NPR World",
            "创业邦", "Tech.eu", "Sifted", "Nature News", "Phys.org", "Science News",
            "ScienceDaily", "Quanta",
        }:
            problems.append(f"出现未抓取的来源名：{name}")

    required_sections = ["## 一、", "## 二、", "## 三、", "## 四、",
                         "## 五、", "## 六、", "## 七、", "## 八、"]
    for sec in required_sections:
        if sec not in text:
            problems.append(f"缺少分类小节：{sec}")

    for p in problems:
        logging.warning("校验提示：%s", p)

    if problems:
        text += "\n\n---\n\n> ⚠️ 自动校验提示（由脚本生成，非模型输出）：\n" + "\n".join(f"> - {p}" for p in problems)

    return text, problems


def mock_output(items: List[Dict[str, Any]], free_models: List[Dict[str, Any]], date_str: str) -> str:
    """--mock 模式用的占位输出：只用真实素材拼一份，验证排版与校验链路，不花钱。"""
    def block(i: int, it: Dict[str, Any]) -> str:
        return (f"### {i}. {it['title'][:60]}\n"
                f"- **做了什么**：[测试模式占位] 本条来自 {it['source']} 的原始标题，未调用任何模型。\n"
                f"- **为什么重要**：用于验证脚本的抓取、编号、链接校验与排版是否正常。\n"
                f"- 原文：[{it['source']}]({it['link']})\n")

    parts = ["## 一、大模型与人工智能"]
    for i, it in enumerate(items[:5], start=1):
        parts.append(block(i, it))

    parts.append("\n## 二、AI 智能体与自动化")
    for i, it in enumerate(items[5:8], start=1):
        parts.append(block(i, it))

    parts.append("\n## 三、开发者福利与免费资源")
    if free_models:
        parts.append(f"- **OpenRouter 当前有 {len(free_models)} 个 0 价模型**：[测试模式占位] "
                     f"例如 `{free_models[0]['id']}`，上下文 "
                     f"{(free_models[0].get('context') or 0) // 1000}K。"
                     f" 官方页：[OpenRouter]({free_models[0]['link']})")
    else:
        parts.append("今日暂无相关福利动态")

    parts.append("\n## 四、前沿硬科技")
    for i, it in enumerate(items[8:10] if len(items) > 8 else items[:1], start=1):
        parts.append(block(i, it))
    return "\n".join(parts)


# ============================================================
# 八、输出层
# ============================================================

def build_header(date_str: str, stats: Dict[str, int], provider_label: str, item_count: int) -> str:
    """简报头部（由代码生成，属于确定性的元信息，不经模型）。"""
    gen_time = now_local().strftime("%Y-%m-%d %H:%M")
    return (
        f"# 科技前沿简报 · {date_str}\n\n"
        f"> 生成时间：{gen_time}（北京时间）　｜　"
        f"信源：{stats['sources_ok']}/{stats['sources_total']} 个可用　｜　"
        f"素材：原始 {stats['raw_count']} 条 → 去重后 {item_count} 条　｜　"
        f"编译模型：{provider_label}　｜　Temperature {TEMPERATURE}\n"
    )


def build_footer(items: List[Dict[str, Any]], free_models: List[Dict[str, Any]], stats: Dict[str, int]) -> str:
    """页脚：本次实际用到的信源与条数，方便核查“有没有瞎编”。"""
    by_source: Dict[str, int] = {}
    for it in items:
        by_source[it["source"]] = by_source.get(it["source"], 0) + 1
    rows = "\n".join(f"- {name}：{cnt} 条" for name, cnt in sorted(by_source.items(), key=lambda x: -x[1]))
    extra = f"\n- OpenRouter 免费模型：{len(free_models)} 个（实时价格接口）" if free_models else ""
    return (
        "\n---\n\n## 附：本次素材来源统计\n\n"
        f"{rows}{extra}\n\n"
        f"> 抓取窗口：最近 {TIME_WINDOW_HOURS} 小时（福利类 {FREEWARE_WINDOW_HOURS} 小时）｜"
        f" 去重阈值 {DEDUP_RATIO}｜ 单源上限 {MAX_ITEMS_PER_SOURCE} 条｜ 总量上限 {MAX_TOTAL_ITEMS} 条\n"
        f"> 原始素材留档：`data/raw-{datetime.now().strftime('%Y-%m-%d')}.json`\n"
    )


def save_raw(date_str: str, items: List[Dict[str, Any]], free_models: List[Dict[str, Any]], stats: Dict[str, int]) -> Path:
    """把当天抓到的原始素材存一份 JSON，作为“模型有没有编造”的事后审计凭证。"""
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"raw-{date_str}.json"
    path.write_text(json.dumps({
        "date": date_str,
        "generated_at": now_local().isoformat(),
        "stats": stats,
        "items": items,
        "openrouter_free_models": free_models,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_brief(date_str: str, body: str, items, free_models, stats, provider_label, out_path: Path) -> Path:
    header = build_header(date_str, stats, provider_label, len(items))
    footer = build_footer(items, free_models, stats)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(f"{header}\n{body.strip()}\n{footer}", encoding="utf-8")
    return out_path


# ============================================================
# 八·五、Markdown → HTML 渲染（零依赖，只为好看地读）
# ============================================================

HTML_CSS = """
:root{
  --ink:#15181d; --ink-soft:#4a5158; --ink-faint:#8b929b;
  --bg:#fdfcfa; --card:#ffffff; --line:#e8e6e1; --accent:#0f69c4;
  --quote-bg:#f5f3ef; --chip-bg:#f0eee9; --mark:#fff3c4;
}
@media (prefers-color-scheme: dark){
  :root{
    --ink:#e8eaed; --ink-soft:#b0b6bd; --ink-faint:#7b8189;
    --bg:#14161a; --card:#1b1e23; --line:#2b2f36; --accent:#63a8ff;
    --quote-bg:#1e2228; --chip-bg:#242830; --mark:#4a3d10;
  }
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{
  margin:0; background:var(--bg); color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",system-ui,sans-serif;
  font-size:17px; line-height:1.95; letter-spacing:.01em;
  text-rendering:optimizeLegibility; -webkit-font-smoothing:antialiased;
}
.wrap{max-width:780px; margin:0 auto; padding:64px 32px 120px}
h1{
  font-size:30px; line-height:1.35; margin:0 0 26px; letter-spacing:-.01em;
  font-weight:700; padding-bottom:22px; border-bottom:2px solid var(--ink);
}
h2{
  font-size:22px; line-height:1.4; margin:64px 0 22px; font-weight:700;
  padding-left:15px; border-left:4px solid var(--accent); letter-spacing:.01em;
}
h3{
  font-size:18px; line-height:1.55; margin:34px 0 8px; font-weight:650;
  color:var(--ink);
}
p{margin:10px 0; text-align:justify}
ul{list-style:none; margin:8px 0 4px; padding:0}
li{
  position:relative; margin:9px 0; padding-left:20px;
  text-align:justify; color:var(--ink-soft);
}
li::before{
  content:""; position:absolute; left:2px; top:.72em;
  width:7px; height:2px; background:var(--ink-faint); border-radius:2px;
}
li strong{color:var(--ink); font-weight:650}
.src{
  margin:9px 0 0; font-size:14px; color:var(--ink-faint); text-align:left;
}
.src a{
  display:inline-block; margin-left:2px; padding:2px 11px;
  background:var(--chip-bg); border-radius:999px;
  color:var(--ink-soft); text-decoration:none; font-size:13.5px;
  transition:background .15s ease,color .15s ease;
}
.src a:hover{background:var(--accent); color:#fff}
blockquote{
  margin:26px 0; padding:15px 18px; background:var(--quote-bg);
  border-radius:8px; font-size:14.5px; line-height:1.8; color:var(--ink-soft);
}
blockquote p{margin:3px 0; text-align:left}
blockquote strong{color:var(--ink-soft)}
hr{border:none; height:1px; background:var(--line); margin:52px 0}
a{color:var(--accent); text-decoration:none; border-bottom:1px solid transparent}
a:hover{border-bottom-color:var(--accent)}
code{
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:.88em;
  background:var(--chip-bg); padding:1.5px 6px; border-radius:4px;
}
strong{font-weight:650}
@media (max-width:640px){
  .wrap{padding:36px 20px 80px}
  body{font-size:16.5px; line-height:1.9}
  h1{font-size:25px} h2{font-size:20px; margin-top:44px}
}
""".strip()


def _inline(text: str) -> str:
    """行内标记：粗体 / 行内代码 / 链接。先转义再套标签。"""
    s = html_escape(text)
    s = re.sub(r"`([^`]+)`", lambda m: f"<code>{m.group(1)}</code>", s)
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        lambda m: f'<a href="{m.group(2)}" target="_blank" rel="noopener noreferrer">{m.group(1)}</a>',
        s,
    )
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    return s


def render_html(md_text: str, page_title: str) -> str:
    """把本脚本产出的固定版式 Markdown 转成一份适合长文阅读的 HTML。"""
    lines = md_text.splitlines()
    out: List[str] = []
    para: List[str] = []
    quote: List[str] = []
    in_list = False

    def flush_para():
        if para:
            out.append(f"  <p>{_inline(' '.join(para))}</p>")
            para.clear()

    def flush_list():
        nonlocal in_list
        if in_list:
            out.append("  </ul>")
            in_list = False

    def flush_quote():
        if quote:
            body = "".join(f"<p>{_inline(q)}</p>" for q in quote)
            out.append(f"  <blockquote>{body}</blockquote>")
            quote.clear()

    def flush_all():
        flush_para()
        flush_list()
        flush_quote()

    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()

        if not stripped:
            flush_all()
            continue

        # 分隔线
        if re.fullmatch(r"(-{3,}|\*{3,})", stripped):
            flush_all()
            out.append("  <hr>")
            continue

        # 标题
        if stripped.startswith("### "):
            flush_all()
            out.append(f"  <h3>{_inline(stripped[4:])}</h3>")
            continue
        if stripped.startswith("## "):
            flush_all()
            out.append(f"  <h2>{_inline(stripped[3:])}</h2>")
            continue
        if stripped.startswith("# "):
            flush_all()
            out.append(f"  <h1>{_inline(stripped[2:])}</h1>")
            continue

        # 原文链接行：做成来源小标签
        if stripped.startswith("- 原文："):
            flush_para()
            flush_list()
            out.append(f'  <p class="src">{_inline(stripped[2:])}</p>')
            continue

        # 引用块
        if stripped.startswith(">"):
            flush_para()
            flush_list()
            quote.append(stripped.lstrip(">").strip())
            continue

        # 列表
        if stripped.startswith("- "):
            flush_para()
            flush_quote()
            if not in_list:
                out.append("  <ul>")
                in_list = True
            out.append(f"    <li>{_inline(stripped[2:])}</li>")
            continue

        flush_list()
        flush_quote()
        para.append(stripped)

    flush_all()

    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html_escape(page_title)}</title>\n"
        f"<style>{HTML_CSS}</style>\n"
        "</head>\n<body>\n<div class=\"wrap\">\n"
        + "\n".join(out)
        + "\n</div>\n</body>\n</html>\n"
    )


def write_html(md_path: Path) -> Path:
    """在 Markdown 旁边落一份同名 HTML，双击即可在浏览器里读。"""
    md_text = md_path.read_text(encoding="utf-8")
    first_line = next((l.lstrip("# ").strip() for l in md_text.splitlines() if l.startswith("# ")),
                      md_path.stem)
    html_path = md_path.with_suffix(".html")
    html_path.write_text(render_html(md_text, first_line), encoding="utf-8")
    return html_path


# ============================================================
# 九、主流程
# ============================================================

def main() -> int:
    parser = argparse.ArgumentParser(description="每日全球科技前沿简报生成器")
    parser.add_argument("--dry-run", action="store_true", help="只抓取并打印素材，不调用模型")
    parser.add_argument("--mock", action="store_true", help="用占位输出验证排版与校验链路（不调用模型）")
    parser.add_argument("--hours", type=int, default=TIME_WINDOW_HOURS, help="抓取时间窗（小时）")
    parser.add_argument("--provider", default="gemini", choices=list(PROVIDERS.keys()), help="首选模型 provider")
    parser.add_argument("--api-key", default="", help="临时传入 Gemini Key（优先级高于环境变量）")
    parser.add_argument("--out", default="", help="自定义输出文件名（默认按日期命名）")
    parser.add_argument("--notify", action="store_true",
                        help="生成后把核心看点推送到微信/飞书（需配 PUSHPLUS_TOKEN 或 FEISHU_WEBHOOK）")
    args = parser.parse_args()

    date_str = datetime.now().strftime("%Y-%m-%d")
    setup_logging(date_str)
    load_dotenv_if_exists()

    logging.info("=" * 60)
    logging.info("开始生成 %s 科技简报（时间窗 %dh，provider=%s）", date_str, args.hours, args.provider)

    # 1) 抓取
    items, stats = collect_materials(args.hours)
    free_models = fetch_openrouter_free_models()
    logging.info("素材汇总：%s，OpenRouter 免费模型 %d 个", stats, len(free_models))

    if stats["final_count"] == 0:
        logging.error("× 没有抓到任何素材，可能全部源都无法访问。请检查网络或代理设置。")
        return 2

    save_raw(date_str, items, free_models, stats)

    material_text = build_material_text(items, free_models)
    allowed_urls, allowed_sources, norm, url_map = build_allowed_sets(items, free_models)

    out_path = OUTPUT_DIR / (args.out or f"{date_str}-科技简报.md")

    # 2) 调试模式：只打印素材
    if args.dry_run:
        print("\n" + "=" * 60)
        print(f"【DRY-RUN】本次素材 {len(items)} 条（未调用模型）\n")
        print(material_text[:6000])
        print(f"\n素材总长 {len(material_text)} 字符；补全后会写入 {out_path}")
        return 0

    # Key 体检：云端最常见的翻车就是忘填 Secret，这里提前说清楚
    if not args.mock and not args.dry_run:
        if args.provider == "gemini" and not (args.api_key or GEMINI_API_KEY or os.getenv("GEMINI_API_KEY")):
            logging.error("× 没有拿到 GEMINI_API_KEY。云端请在仓库 Settings → Secrets 里配置它。")
            return 1

    # 3) 调用模型
    if args.mock:
        body = mock_output(items, free_models, date_str)
        provider_label = f"mock（测试模式，未调用模型）"
        problems = []
    else:
        user_prompt = build_user_prompt(material_text, date_str, stats)
        try:
            body, used_provider, used_model = generate_with_chain(
                args.provider, SYSTEM_PROMPT, user_prompt, args.api_key)
            provider_label = f"{used_provider} / {used_model}"
        except ProviderError as exc:
            logging.error("× 生成失败：%s", exc)
            logging.error("   提示：--dry-run 可先验证抓取链路；--mock 可验证排版链路。")
            return 1

        body, problems = validate_output(body, allowed_urls, allowed_sources, norm, url_map)

    path = write_brief(date_str, body, items, free_models, stats, provider_label, out_path)
    logging.info("√ 简报已生成：%s（%d 字符）", path, len(path.read_text(encoding='utf-8')))
    html_path = write_html(path)
    logging.info("√ 阅读版已生成：%s", html_path)
    if problems:
        logging.warning("本次校验发现 %d 个问题，已附在文末", len(problems))
    print(f"\n完成：{path}")
    print(f"阅读版：{html_path}（双击用浏览器打开）")

    if args.notify:
        try:
            import notify_push
            notify_push.notify_all(path)
        except Exception as exc:  # 推送绝不能拖垮主流程
            logging.warning("推送环节出错（不影响简报）：%s", exc)

    return 0


if __name__ == "__main__":
    sys.exit(main())
