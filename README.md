# 每日全球科技前沿简报生成器

一条命令跑完：抓 RSS → 本地去重清洗 → Gemini 低温编译 → 出带日期的 Markdown 简报。
核心设计是**不让模型自由发挥**：模型只允许改写抓到的素材，输出里的每个链接都会由代码回查白名单。

**本机现状（2026-11-27 已配好，可直接用）**

- Python 3.12.8 已装到 `/Library/Frameworks/Python.framework/Versions/3.12`（官方 pkg，`/usr/local/bin/python3.12` 可用）
- `.venv` 由 3.12 创建，依赖齐全
- `.env` 已写入 Gemini Key 和代理地址，权限 600
- 桌面已有 `今日科技简报.command`（双击出报）和 `科技简报归档`（历史归档文件夹的替身）
- 今天这份 `briefings/2026-11-27-科技简报.md` 是真实生成结果：16 条，16 个原文链接，0 条编造链接
- 备份 Key 现状：千帆（`bce-v3/ALTAK-…`）有效但**账户欠费**，403 全拒；混元（`sk-skOGW…`）**Key 无效**，401 全拒，已在 `.env` 注释停用。实际能跑的是 Gemini

## 目录结构

```
new-chat-1/
├── tech_brief.py                 # 主脚本（唯一需要关心的代码文件）
├── requirements.txt              # 依赖
├── .env                          # Key + 代理（已配好，权限 600，别外传）
├── .env.example                  # Key 模板
├── 打开今日简报.command            # 双击入口（桌面那份是它的副本）
├── run_daily.sh                  # 定时任务入口（launchd/cron 调用它）
├── com.guogong.techbrief.plist   # macOS launchd 定时任务模板
├── briefings/                    # 输出：每天 .md + .html 两份
├── data/                         # 输出：raw-2026-11-27.json（当天原始素材留档）
└── logs/                         # 运行日志
```

## 两份输出，为什么要两个文件

每次生成都会落两个同名文件：

- `2026-11-27-科技简报.md` —— 原始 Markdown，给归档、检索、未来推送到飞书/微信/邮箱用
- `2026-11-27-科技简报.html` —— 阅读版，**双击直接用浏览器打开**，自带排版（中文字体、行距、来源标签、深色模式自适应），不依赖任何第三方 App

HTML 是零依赖渲染，转换逻辑就在 `tech_brief.py` 的 `render_html()` 里（约 120 行，只用标准库）。不想用浏览器想用专用阅读器，见文末「Markdown 阅读器怎么选」。

## 三种用法

**① 双击桌面图标**（最省事）

双击后的行为分两种，**取决于今天有没有简报**，跟代理是否在线无关：

- **今天已有简报** → 直接浏览器打开 HTML。纯本地文件，**断网、关了 v2ray 都能看**，一秒打开。
- **今天还没有** → 先探 `127.0.0.1:1087` 端口，通了才去抓取+生成（1-2 分钟）；不通会立刻提示「v2ray 没在运行」，不会让你白等一分钟才失败，并告诉你最近一份已生成的简报在哪。

一句话记：**只有"生成"要代理，"打开"不要**。

**② 命令行**

```bash
cd "/Users/guogong/Doubao/chats/2026-11-27/new-chat-1"
./.venv/bin/python3.12 tech_brief.py                 # 正常生成
./.venv/bin/python3.12 tech_brief.py --dry-run       # 只抓素材，不调模型（0 成本）
./.venv/bin/python3.12 tech_brief.py --mock          # 假输出，验证排版链路
./.venv/bin/python3.12 tech_brief.py --hours 72      # 周一补周末的新闻
./.venv/bin/python3.12 tech_brief.py --provider dashscope   # 临时换备用模型
```

**③ 定时自动跑**（详见下文）

## 两个必须知道的坑

**坑一：必须写 `python3.12`，不能写 `python` 或 `python3`**

这台机器上，`python` / `python3` 会被环境拦到另一个解释器（3.14），只有显式写 `python3.12` 才指向真正的 3.12.8，那里才装好了依赖。脚本、`run_daily.sh`、桌面启动器里都已经写死成 `python3.12`，你自己敲命令时也照抄这个写法。

**坑二：Gemini 必须走代理**

`generativelanguage.googleapis.com` 在国内直连是超时的。`.env` 里已经写了：

```
TECH_BRIEF_PROXY=http://127.0.0.1:1087
```

这是本机 v2ray 的 HTTP 代理口（SOCKS5 是 1080）。**代理软件没开，简报就生成不了**——这不是脚本的 bug，脚本会在日志里明确写"未配置代理"或超时报错。换代理软件时改这一行即可。

注意：只有调用模型走代理，抓 RSS 走直连（多数外媒能直连，走代理反而慢）。想让抓取也走代理，把 `PROXY_FOR_FEEDS` 改成 `True`。

## 模型说明（和最初的方案有出入，得说清楚）

原计划用 `gemini-2.5-flash`，实测这个模型**已经对新的 Key 停止服务**，Google 直接返回 404 让你换 `gemini-3.8-flash`。而 3.8 目前持续 503 过载。

实测能稳定出活的是 `gemini-3.6-flash`，所以现在的配置是：

```python
GEMINI_MODEL = "gemini-3.6-flash"
GEMINI_MODEL_FALLBACKS = ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.1-flash-lite"]
```

模型链依次尝试，前一个 503 就换下一个，避免单个模型过载导致当天断更。**代价是慢**：一次完整生成实测约 1 分钟，其中 50 秒在等模型。

## 关键参数（都在 `tech_brief.py` 顶部配置区）

| 参数 | 默认 | 说明 |
|---|---|---|
| `TEMPERATURE` | 0.1 | 防幻觉核心参数，不建议调高 |
| `MAX_OUTPUT_TOKENS` | 32768 | 输出的 token 上限；8 个分类 + 防截断要留大余量 |
| `THINKING_BUDGET` | 0 | Gemini 3.x 思考预算，设 0 把配额全给正文（否则正文会被截断） |
| `URL_REPAIR_RATIO` | 0.86 | 近似链接（模型改写了一个词）自动纠正的相似度下限 |
| `TIME_WINDOW_HOURS` | 48 | 只收最近 48 小时 |
| `FREEWARE_WINDOW_HOURS` | 168 | 福利/降价/开源类放宽到 7 天 |
| `MAX_ITEMS_PER_SOURCE` | 5 | 单源上限，防止一家霸榜（源变多后收紧） |
| `MAX_TOTAL_ITEMS` | 60 | 喂给模型的总条数（80 条时 prompt 到 13K token，主模型容易卡死） |
| `BOARD_CAPS` | 见配置区 | 分板块配额，保证时政/创投/科研不被 AI 类挤掉 |
| `DEDUP_RATIO` | 0.82 | 标题相似度阈值 |
| `PROXY_FOR_FEEDS` | False | 抓 RSS 是否也走代理 |

## 防幻觉是三道闸，不是一句 Prompt

1. **抓取层**：素材带编号 `[1]..[N]` 和原文链接，模型拿到的是文本，不是"自由创作的空间"。
2. **Prompt 层**：`SYSTEM_PROMPT` 里 10 条铁律——只准用素材、链接原样复制、分类无内容写"今日暂无相关动态"、禁用 11 个套话短语、同事件只留一条。
3. **代码层（关键）**：生成后把输出里所有 URL 抽出来逐条回查白名单，不在素材里的判为疑似编造；连同套话命中、分类缺失一起写进文末"自动校验提示"。

今天这份简报的校验结果：16 条、16 个链接，全部命中白名单，只抓到一处套话（"全面升级"），已如实写在文末。**这就是对账的方式**：`data/raw-2026-11-27.json` 是抓到的，md 是模型写的，对不上号的会被点名。

## 换备用模型（国内平台）

全部走 OpenAI 兼容 `/chat/completions`，换平台只改 `PROVIDERS` 里三行：

| provider | base_url | 默认 model | 环境变量 |
|---|---|---|---|
| `hunyuan` | `https://api.hunyuan.cloud.tencent.com/v1` | `hunyuan-turbos-latest` | `HUNYUAN_API_KEY` |
| `dashscope` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | `DASHSCOPE_API_KEY` |
| `zhipu` | `https://open.bigmodel.cn/api/paas/v4` | `glm-4.6` | `ZHIPU_API_KEY` |
| `qianfan` | `https://qianfan.baidubce.com/v2` | `qwen3.5-397b-a17b` | `QIANFAN_API_KEY` |

好处是国内平台不用代理、速度快；填进 `.env` 就会进兜底链，Gemini 挂了自动顶上。模型名必须跟你账号实际授权的对齐。

**当前状态（2026-11-27 定稿）：只用 Gemini 一家。** 千帆和混元的 Key 都已在 `.env` 里注释停用（原因见下），实际生效的只有 `GEMINI_API_KEY` + `TECH_BRIEF_PROXY` 两项。想恢复任何一家，把对应行前面的 `#` 去掉再重跑即可，代码不用改。

**千帆这一家的坑（实测记录）**

这个 Key 是 `bce-v3/ALTAK-…` 的新版 IAM 密钥，可查到的模型 25 个，看起来很强：`qwen3.5-397b-a17b`、`deepseek-v4-pro`、`glm-5.3`、`ernie-5.5-flash-preview` 都在列。但：

- 账户**欠费**。第一次跑时 `qwen3.5-397b-a17b` 还能出结果，几分钟后连它也变成 403 `account_overdue`，`ernie` / `deepseek` 一开始就 403。**充值前这个 Key 等于不可用**，配置留着不影响运行（脚本会跳过它）。
- `glm-5.3` 在这个兼容接口上**返回空 content**（推理内容在别的字段），代码里会判空并跳到下一个模型，别把它当主模型。
- 查可用模型用 `GET /v2/models`（`/v2/model_list` 是 404）。换模型前先查一遍，比猜名字快。

**混元这一家的坑（实测记录）**

`sk-skOGW…` 这个 Key 在混元端点返回 401 `invalid_api_key`，不是模型名或网络问题。去掉多余的 `sk-` 前缀重试、以及拿到百炼 / DeepSeek / Moonshot / 智谱四个平台各试一遍，全部 401。已在 `.env` 里注释停用。

要点：混元的 Key 要从 `console.cloud.tencent.com/hunyuan/start` 的 **API Key** 页面新建；不要从腾讯云「API 密钥」页复制，那里给的是 SecretId（`AKID…`）+ SecretKey，走的是 TC3 签名，不是 `Bearer` 方式，填进这里必然 401。另外正常的混元 Key 只会有一个 `sk-` 前缀，出现 `sk-sk-` 双前缀基本说明复制时多带了一段。

## 每日定时（已启用：每天凌晨 1:00）

已经装进系统了，不用再手动操作：

```bash
launchctl list | grep techbrief                       # 看是否在册
launchctl print gui/$(id -u)/com.guogong.techbrief    # 看下次触发时间与配置
launchctl kickstart -k gui/$(id -u)/com.guogong.techbrief   # 立刻触发一次（会覆盖当天文件）
```

取消：`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.guogong.techbrief.plist`

几个已经踩明白的点：

- **凌晨 1:00 要求机器醒着且 v2ray 在线**。你夜里工作，这个前提通常成立；机器睡眠时 launchd 会在唤醒后补跑，完全关机的那次直接跳过，不会第二天补。
- `run_daily.sh` 里先探一次 `127.0.0.1:1087` 端口，不通就记日志退出（不干等、不硬跑），手动双击桌面图标可随时补跑。
- 判定用 `nc -z -G 3`，只探端口不耗流量，3 秒出结果。

## 实测情况（2026-11-28 扩版后）

- **29 个信源（其中 3 个已标记停用，实际跑 26 个），22 个出内容**；抓 298 条原始素材，去重后 60 条，成稿 36 条，8 个分类全部有货。
- 抓取耗时 32 秒；端到端生成 2 分半到 3 分半（取决于模型当天状态）。
- 新加的四类信源（2026-11-27 逐个实测过）：界面新闻、中国新闻网、CNBC、Politico、NPR World、创业邦、Tech.eu、Sifted、ScienceDaily、Quanta、Phys.org、Science News。
- 试过但用不了的：财新、澎湃、36氪、财联社、每日经济新闻、第一财经、华尔街见闻、证券时报、21财经（404 或无条目）、BBC 中文 / 纽约时报中文 / FT 中文 / Guardian / Al Jazeera / 路透 / AP（本机连接超时）、TechCrunch 主站与 Crunchbase（403 反爬）、Hugging Face（超时）、Nature（单次 50 秒，太慢已停用）、New Scientist（406）。

## 已知边界（别对它有过分期待）

1. **"免费额度"类新闻天然稀缺**。媒体很少写"某云厂商送 100 万 token"，所以脚本额外接了 OpenRouter 官方价格接口，筛 `prompt` 价格为 0 的模型作为这一栏的硬数据兜底。真实世界里这一栏经常只有 OpenRouter 那几条，不是 bug。
2. **RSS 摘要很短**，模型能写的细节上限就是摘要本身。要更细只能加正文抓取，会显著变慢且多数站点反爬。
3. **改一次 `.env` 里的代理，就等于换了一个运行环境**。代理挂了，Gemini 全链失败，只剩国内模型兜底（前提是你填了国内 Key）。
4. **去重只做到标题级**。同一事件两种措辞（"暂停出货"vs"停止发货"）代码拦不住，靠 Prompt 第 10 条让它合并——今天它确实在两处标注了"已合并相关报道"。
5. **监管/政治类条目只陈述事实**，不做价值判断，这是 Prompt 写死的。
6. 本机 `pip install cryptography` 在 3.14 环境会现场编译失败；现在用 3.12 + `--only-binary=:all:` 装，已绕开。重建环境时记得带这个参数。

## 下一步可扩展

- **推送**：md 是标准 Markdown，接飞书机器人把内容 POST 到 webhook 即可；邮箱用 `smtplib` 三行。
- **归档索引**：`briefings/` 已按日期命名，加脚本可生成周报/月报。
- **正文补抓**：`http_get()` 已留 `proxies` 入口，给正文链接加一层抓取即可，但要做好反爬与耗时预算。

## Markdown 阅读器怎么选（可选，不是必需品）

日常刷简报用 `.html` 就够了，这一步可以完全跳过。只有在你要**打开 `.md` 原件**（比如想把某条复制到别的工具、或者做编辑）时才有必要。

| 方案 | 价格 | 适合谁 | 说明 |
|---|---|---|---|
| 浏览器（已内置） | 免费 | 只想读 | 双击 `.html`，什么都不用装 |
| Typora | ¥89 一次性 | 想要最好的写作/阅读体验 | 所见即所得，中文排版最舒服，业界标杆 |
| MacDown | 免费开源 | 偶尔看/写 | 左侧源码右侧预览，够用，界面老派 |
| Obsidian | 免费（个人） | 要把每日简报攒成知识库 | 按 vault 目录管理，可打标签、双链、全文搜索；`briefings/` 直接指过去就行 |
| Marked 2 | 付费 | 已习惯 VS Code 写文的人 | 纯预览器，能和 VS Code 联动实时预览 |

**改掉"md 默认被 VS Code 打开"的方法**（不需要装任何东西）：

Finder 里选中任意一个 `.md` 文件 → 右键「显示简介」→ 展开「打开方式」→ 下拉选你要的程序 → 点「全部更改…」。之后所有 md 都归它。

顺带说一句：VS Code 之所以抢了 md，是因为装它的时候把 `.md` 注册成了自己的类型。这是 VS Code 的默认行为，不是系统坏了。

## 云端部署（GitHub Actions + Pages，可选）

不想每天等电脑开机的话，可以把这套流程搬到 GitHub：每天北京时间 **08:30** 由 GitHub 服务器自动跑，生成的简报提交回仓库，用 GitHub Pages 发布成一个固定网址，手机点开就是当天最新一期。

- 详细图文步骤见 **`云端部署指南.md`**（全程网页点鼠标，不用 Git 命令）
- 工作流配置：`.github/workflows/daily_news.yml`（cron `30 0 * * *` = UTC 00:30 = 北京 08:30）
- 首页生成器：`build_index.py`（把最新一份复制成 `index.html` 并在底部加往期归档）
- 推送模块：`notify_push.py`（`PUSHPLUS_TOKEN` / `FEISHU_WEBHOOK` / `PUBLIC_URL`，没配就静默跳过）

云端和本地可以同时存在：本地 launchd 那条（01:00）继续留着随时可用，云端这条负责兜底。

**已部署地址**

- 仓库：https://github.com/kevinhannnnn341-cloud/tech-brief
- 手机阅读（加到主屏当 App 用）：https://kevinhannnnn341-cloud.github.io/tech-brief/
- 每天北京时间 08:30 由 GitHub 服务器自动生成并提交，无需开机、无需 v2ray
