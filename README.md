# ETF罗盘

[![在线网站](https://img.shields.io/badge/在线网站-etf.peekabo.cc-111827?style=flat-square)](https://etf.peekabo.cc/)
[![Astro](https://img.shields.io/badge/Astro-7-BC52EE?style=flat-square&logo=astro&logoColor=white)](https://astro.build/)
[![Cloudflare Pages](https://img.shields.io/badge/Cloudflare-Pages%20%2B%20D1-F38020?style=flat-square&logo=cloudflare&logoColor=white)](https://pages.cloudflare.com/)
[![Build](https://img.shields.io/github/actions/workflow/status/brucelau1987cn/etf-rotation-blog/validate.yml?branch=main&style=flat-square&label=build)](https://github.com/brucelau1987cn/etf-rotation-blog/actions/workflows/validate.yml)

面向 A股、港股、美股与商品期货的研究/交易决策仪表盘：实时行情、滚动多空信号、ETF 轮动、宏观约束、历史验证与研究审计。前端 Astro，生产环境 Cloudflare Pages + Functions + D1。

**在线访问：[https://etf.peekabo.cc/](https://etf.peekabo.cc/)**

快速入口：
[A股罗盘](https://etf.peekabo.cc/a-compass/) ·
[滚动罗盘](https://etf.peekabo.cc/rolling/) ·
[低筹码股](https://etf.peekabo.cc/rolling/low-chip/) ·
[期货滚动](https://etf.peekabo.cc/rolling/futures/) ·
[美股罗盘](https://etf.peekabo.cc/us-compass/) ·
[期货罗盘](https://etf.peekabo.cc/futures-compass/) ·
[宏观数据](https://etf.peekabo.cc/futures-compass/jin10/) ·
[金银持仓](https://etf.peekabo.cc/futures-compass/holdings/)

> 本项目提供研究与教育信息，不构成投资建议。影子模型仅用于研究和审计，不改变正式动作、权重、关键位或模拟执行规则。

## 主要页面

### A股 / 美股罗盘
- `/a-compass/`：A 股 ETF 罗盘与正式动作摘要（08:30 / 11:30 / 14:30 / 22:00 四窗）
- `/a-compass/opening/`：上证指数与中证1000开盘八法，09:45 初判（3根5分钟）、10:00 确认（3根10分钟）、11:00 终判（3根30分钟），15:00另行结算。行情快照、历史回算与 D1 前瞻台账分区展示；规则版本选择器独立查看 v2 三阶段与 v1 旧版记录、命中率和覆盖率。
- `/a-momentum/`：A 股 ETF 动量与全池
- `/a-macro/`：A 股中观与风险约束
- `/us-compass/`、`/us-momentum/`、`/us-macro/`：美股 ETF 对应页面

### 滚动罗盘（一级导航）
二级固定顺序：**A股 → 期货 → 港股 → 美股**
- `/rolling/`：A 股滚动多空能量传导
- `/rolling/futures/`：期货/现货滚动（当前白银现货 `SI=F` / `hf_XAG`）
- `/rolling/hk/`、`/rolling/us/`：港股 / 美股滚动
- `/rolling/low-chip/`：低筹码股内部模型观察列表（横条双行）
- `/rolling/low-chip/tracking/`：低筹码 10 日追踪（收盘历史 + 30 秒盘中批量行情、临时明细与实时统计）
- `/rolling/insights/`：滚动详细解读（盘后日更）

### 期货罗盘
- `/futures-compass/`：期货看板与简报（akshare 数据源，显示名与数据源名可不同：铜/铝/猪肉 → 沪铜/沪铝/生猪）
- `/futures-compass/jin10/`：宏观数据（金十日历；原 `/calendar/` 301 到此）
- `/futures-compass/holdings/`：金银 ETF 日频持仓（含 `change=0` 日）
- 同页库存/利率：`/data/precious-inventory.json`（SHFE / LBMA / CME / TIPS 实际利率 / **隐含租赁利率**）
- 隐含租赁利率在线接口：`GET /api/public/v1/implied-lease-rate`（COMEX 期货 + 美债自算，edge 缓存 10 分钟；前端优先 API，失败回退静态 JSON）

### 其他
- `/login/`：管理员、VIP账号与订阅密码统一登录
- `/register/?code=...`：限时邀请码自助注册永久VIP账号；邀请码仅存哈希，名额通过D1原子批处理控制
- `/account/`：会员身份、有效期、设备名额与密码管理
- `/admin/`：管理员授权账号管理

- `/lab/`：只读研究与影子模型
- `/research-framework/`：研究框架与证据层

## 核心能力

- **实时在线人数**：全站页头通过服务端签名匿名身份与 D1 心跳展示最近 2 分钟的活跃浏览器数；同源新身份限流抑制刷量。
- **多市场决策罗盘**：A股 / 港股 / 美股 / 商品期货统一导航与状态呈现。
- **实时行情**：Edge Quote（腾讯 → 新浪 → 雪球等降级），批量报价 + 短缓存。
- **A 股筹码 V2**：滚动卡片展示获利盘、90% 集中度、平均成本和同口径昨日变化；支持不复权 / QFQ / HFQ 与最近 90 日序列。
- **滚动多空信号**：
  - TradingView Webhook → D1 日锁（first-write-wins）
  - 信号点股价服务端 1m close 入库，前端不扇出 kline
  - 能量矩阵列按 `triggered_at` **时间序**排列；后出现的多方落在更早空方右侧
  - 多方/空方各最多展示最新 4 个正式窗口
  - 每行右侧提供 TradingView 技术分析；A股/美股/期货使用紧凑组件，港股显示 TradingView 4位代码及4小时/1天/1周抓取评级；港股交易时段每60秒刷新，休市与后台标签页暂停；窄屏整行展开，分页始终只加载当前 3 只
- **金银持仓**：金十 ETF 报告代理，`attr_id=1|2&all=1` 保留 0 变动日；D1 缓存 ≤2 天热读
- **低筹码股**：内部模型观察结果 + 日归档历史查询；追踪页保留 10 日研究窗口，交易时段叠加批量实时价格
- **交易时段控制**：D1 多市场日历；休市停轮询、连续品种（金银油美元）24H 独立刷新
- **风险与研究隔离**：正式动作、影子模型与历史审计边界清晰
- **数据契约与构建门禁**：Schema、批次一致性、敏感字段与静态产物校验

## 技术架构

```text
Astro 静态页面 (dist/)
  ├─ Cloudflare Pages（主站 etf.peekabo.cc）
  ├─ Pages Functions
  │    quote / kline / market-calendar / presence
  │    rolling-signals（D1 日板 + LKG）
  │    jin10-calendar / jin10-mcp-calendar
  │    jin10-etf-reports
  │    TradingView webhook / auth / invite registration
  ├─ Cloudflare D1 (etf-compass-auth)
  │    rolling_signals · jin10_calendar_items · jin10_etf_holdings
  │    market_calendar · presence_sessions · auth/session · invite_codes
  ├─ Edge Quote：腾讯 → 新浪 → 雪球
  └─ JSON 契约：public/data + public/schemas + catalog
```

生产主路径为 push 到 `main` 后由 Cloudflare Pages Git 集成构建部署；核验部署来源 SHA 与线上产物后完成验收。`wrangler pages deploy dist` 保留为候选绑定的备用发布路径。

### 开盘预测台账

- `GET /api/public/v1/a-index-opening-predictions` 默认返回 `opening-momentum-v2` 的最近交易日记录与全量累计统计；`?date=YYYY-MM-DD` 查询指定日期，`?latest=1` 只返回最新日期的记录（页面首屏使用，`dates` 与 `summary` 不变），`?version=opening-momentum-v1` 独立读取旧版。日期与版本可组合；`latest` 不与 `date` 或 `version` 同用；各版本历史分开累计。
- `opening-momentum-v2` 自 2026-11-30 起生效：以09:30为锚，09:45 `initial` 为3根5分钟线，10:00 `confirm` 为3根10分钟线，11:00 `final` 为3根30分钟线，分别要求连续完整的 3 / 6 / 18 根原始5分钟线。周期OHLC取首开、最高、最低、末收；形态按对应三根聚合线计算，各阶段证据严格截断至本阶段。
- 各阶段截点收盘相对昨收，高于 +0.20% 为涨，低于 −0.20% 为跌，闭区间 ±0.20% 为平。这是固定开盘动量启发式，八法盘型作为旁证。行情卡片分别展示三阶段形态、截点价和待补原因；90分钟图保留真实结束时间。原09:50–10:30突破区间作为辅助观察。
- `opening-momentum-v1` 保留09:45初判与旧版10:30修正；原表、原始四条历史回算与证据保留。页面通过旧版选择器读取两阶段台账，旧版回算置于独立折叠区。
- POST 仅持有已部署 `LOW_CHIP_SYNC_TOKEN` 的调度器调用，参数仅 `{ "phase": "initial" | "confirm" | "final" | "settle" }`。服务器校验北京时间窄窗与 D1 交易日历，首条冻结和结算结果永久保留。v2冻结窗为09:46–09:49前、10:01–10:04前、11:01–11:04前；15:00实际收盘于15:08–15:15前另行结算。
- 上线前显式应用旧版 `migrations/0023_a_index_opening_predictions.sql` 与新增隔离表 `migrations/0024_a_index_opening_predictions_v2.sql`。`scripts/etf_index_opening_predictions_cron.mjs` 负责调用、读回和通知；新调度对应09:47 / 10:02 / 11:02 / 15:09，生产启用由发布流程核验。
- 结算任务以精确 POST / GET 读回核验六组合法记录和实际收盘为成功条件；已结算的历史缺失显示 `MISSING（未按时冻结）` 与历史覆盖警示，保留未计分及原始覆盖率。缺少阶段记录、实际收盘或证据校验失败仍返回失败；初判、确认、终判到期缺失继续告警，未来阶段显示待冻结。
- 2026-11-30 v2六条历史回算静态展示于台账上方，档案为 `src/data/opening-replays/2026-11-30-v2.json`；旧版四条保留于 `src/data/opening-replays/2026-11-30.json`。展示规则版本、计算时间、行情时间、三根周期证据、截点价格、昨收与证据哈希；历史回算保持 `include_in_accuracy:false`，正式缺失记录与分母保留。
- v2 台账和历史回算把盘面短评放在各阶段的模型方向上方。短评仅从各自冻结的截点前 OHLC 生成，给出剩余时段的主判断、关键价位与转向条件；冻结前缀有修订时明确说明。盘面短评与收盘相对昨收的模型计分、收盘结果分开呈现，量能与校准概率暂不展示。
- v2 六组（两指数 × 三阶段）、v1 四组（两指数 × 两阶段）按规则版本独立统计：准确率＝命中／已结算有效预测；覆盖率＝冻结／应有。缺失、待结算及来源证据分别披露。

## 滚动信号（D1 日锁）

```text
TradingView POST /api/v1/tradingview
  → 解析 trigger 分钟价（payload 或 Edge kline?at=）
  → D1 INSERT OR IGNORE
       PK (trade_date, symbol, cycle_code, signal)
  → 当日同节点只锁首次；可选 WxPusher / Telegram

GET /api/public/v1/rolling-signals?symbol=  （单标） / ?symbols=a,b,c  （批量 boards[]）
  → 静态 LKG + 当日 D1 合并
  → storage=d1 表示走了日板
```

前端：`public/js/a-rolling-app.js` + `ARollingEnergyMatrix.astro`  
正式多方窗：`2h…8h`（观察 `1.75h/105m`）  
正式空方窗：`15m…240m`（观察 `10m`；`240m` 展示「停止验证 240m」）

## 金银持仓

- 页面：`/futures-compass/holdings/`
- API：`GET /api/public/v1/jin10-etf-reports?attr_id=1|2&limit=15`
  - `attr_id=1` 黄金 ETF，`attr_id=2` 白银 ETF
  - 日频默认；`unit=week` 为周聚合
  - 上游日频必须带 **`all=1`**，否则 `change=0` 日被过滤
- 缓存：D1 `jin10_etf_holdings` 优先（行数够且最新 ≤2 天）；否则拉上游并 `waitUntil` 落库
- 浏览器：`public/js/jin10-holdings-app.js`（打开即拉，无独立 cron）

## 金十宏观数据

- 页面：`/futures-compass/jin10/`（`/calendar/` → 301）
- 直连：`GET /api/public/v1/jin10-calendar?date=YYYY-MM-DD`
- MCP：`GET /api/public/v1/jin10-mcp-calendar`（当前自然周 + `affect_txt`）
- 独立可复用代理：[`brucelau1987cn/jin10-mcp-proxy`](https://github.com/brucelau1987cn/jin10-mcp-proxy)

## 实时行情契约

- Edge API：`GET /api/public/v1/quote?symbols=600021.SH,hf_XAG,SI=F`
- 响应：`{ status: "ok", source, count, quotes: { [code]: { price, change_percent, ... } } }`
- 客户端适配：`src/lib/normalizeQuotePayload.mjs` + `/js/normalize-quote-payload.js`（`window.EtfQuote`）

## A股估值影子指标

```bash
python3 scripts/a_share_fundamental_shadow.py --workers 4        # 只读探针/本地审计
python3 scripts/a_share_fundamental_shadow.py --workers 4 --write # 64/64门禁通过后写D1
```

- 数据源：BaoStock 未复权日线估值字段 + 季报已披露 `totalShare`；`total_mv=close×total_share`。
- 覆盖契约：`expected/succeeded/empty/failed/coverage/publishable`；任何 empty/failed 返回 `STAGING BLOCKER`，D1保持不变。
- 运行边界：最多4个独立进程；每进程独立持久BaoStock会话，会话失效仅做一次有界重登录。
- 时间边界：首个可靠股本披露日前 `total_share/total_mv=null`；增量收益率必须携带前一交易日K线。
- 影子观察：第1—9个交易日 `IMMATURE`，第10—19日 `ACCUMULATING`，第20日起 `OBSERVED`；全程 `audit_only`，正式权重、信号和动作保持不变。

## 统一历史K线接口

- `GET /api/public/v1/market-data/bars`、`/ths/*`、`/subscription/status`、`/jin10-indicator-history` 已下线（410 Gone）
- 数据源：A股日/周/月优先 Pages BaoStock；`adjustment=none` 时 BaoStock 故障可回退 Yahoo；全球及分钟周期使用 Yahoo Finance；`source=tradingview` 当前明确返回 `503 UNAVAILABLE`，等待 Cloudflare 边缘 WebSocket 独立探针通过后再接入。
- 周期支持 `period=1m|5m|15m|30m|1h|day|week|month`。BaoStock 支持 `adjustment=none|qfq|hfq`；Yahoo 仅支持 `adjustment=none`。返回统一 `items[{timestamp,open,high,low,close,volume}]`。
- `source=auto|baostock|yahoo|tradingview` 可用于确定性诊断；失败返回 `503`、`code=UNAVAILABLE`，不静默估算。
- 可见性轮询：`/js/etf-live-poll.js`（`window.EtfLivePoll`）
- 源仓：[`brucelau1987cn/edge-quote-api`](https://github.com/brucelau1987cn/edge-quote-api)  
  - `npm run sync:quote` / `npm run sync:adapter`
- 部署/缓存探针：[`docs/deploy-cache-probe-contract.md`](docs/deploy-cache-probe-contract.md)

## A 股筹码 V2 契约

- Pages 主接口：`GET https://etf.peekabo.cc/api/public/v1/chip?symbol=600021&adjust=qfq&limit=90`
- Worker 容灾接口：`GET https://edge-quote-api.brucelau1987.workers.dev/api/public/v1/chip?symbol=600021&adjust=qfq&limit=90`
- 两个入口由 [`edge-quote-api`](https://github.com/brucelau1987cn/edge-quote-api) 的 `src/index.js` 与 `src/chip.js` 生成，响应契约保持同构。
- 返回 `series`、`latest`、`previous`、`profit_ratio_change_pp`，页面“较昨日获利盘”直接使用同算法相邻交易日结果。
- `limit` 只控制 `series` 长度；`limit=1` 仍会返回昨日点和变化值。
- 更新公开滚动数据：`python3 scripts/update_a_rolling_chip.py`。脚本过滤港股、美股等未支持市场，保留成功标的并在 `failures` 中记录失败代码。

### 同步与发布

```bash
# 1. 在 edge-quote-api 完成修改和测试
npm test

# 2. 在本仓同步 Pages 路由
npm run sync:quote

# 3. 验证生成模块与 Cloudflare Functions 构建
node --test tests/pages_chip_import.test.mjs
npx wrangler pages functions build functions --outdir /tmp/etf-pages-functions-build

# 4. 刷新滚动筹码数据并构建
python3 scripts/update_a_rolling_chip.py
npm run build
```

### 注意事项

- `functions/api/public/v1/quote.js`、`chip.js`、`_chip.js`、`_baostock.js` 是同步产物；行情和筹码逻辑统一在 `edge-quote-api` 修改，再执行 `npm run sync:quote`。
- 同步脚本需要同时替换 `./chip.js` 的 import 与 re-export。遗漏 re-export 会造成 Pages Functions 循环导入并阻断部署。
- 同步后必须保留 `SI=F` / `GC=F` / `CL=F` 别名，并与 `kline.js` 保持一致。
- 腾讯主源的历史换手率采用当前流通股本近似；腾讯失败后 Cloudflare 直接连接 BaoStock TCP，并使用 BaoStock 每日真实换手率。生产无需本地代理。
- `refresh=1` 绕过已完成缓存且响应 `no-store`，相同并发刷新仍会合并在途计算。
- Worker 与 Pages 分别部署。发布后应使用相同 `symbol`、`adjust`、`limit`、`refresh` 请求比较两个入口。
- Cloudflare Global API Key、API Token、账户邮箱等凭据只存本机凭据文件或 CI Secret，禁止写入仓库、日志和公开 JSON。

## 定时链路（摘要）

| 时段 | 作用 |
|------|------|
| 08:30 / 11:40 / 14:30 | A 股罗盘阶段内容 + 原子发布 |
| 17:00 | 低筹码股日更 |
| 18:00 | 滚动详细解读日更 |
| 21:00 / 21:50 / 22:00 / 22:30 | A 股 qfq 缓存 → prepare 门禁 → 夜间内容 → 确定性发布 |
| 美股 06:30 等 | 美股收盘罗盘 / 影子扫描 |
| 期货 08:30 / 15:20 / 23:10 | 期货罗盘 preopen / day-close / night |

多 publisher 共享 worktree：外脏路径会硬拦（`korea-tech-factor-shadow.json` / `us-selector-shadow.json` 豁免）。夜间 `base_commit` 漂移需重跑 prepare。

## 开发

要求 Node.js 22.12+ 与 Python 3.12（3.11 亦可）。包管理 **npm**（`package-lock.json`）。

```sh
npm ci
python3 -m pip install -r requirements-ci.txt
npm run dev
```

## 验证与构建

```sh
npm run test
npm run build
npm run audit
git diff --check
```

`npm run build` 门禁顺序：

1. 启动 build Python / 期货快照新鲜度
2. 跨文件批次一致性（A 股 + 美股）
3. 生成浏览器精简看板与公开目录
4. Schema / 目录 / 字段安全
5. Astro 静态构建 + JS 版本注入 + 完整建议 JSON 压缩打包

A 股建议的源文件保留完整历史和原始字节。构建把 `dist/data/garden-recommendations.json` 打包为 `garden-recommendations.payload.gz`，原 URL 由 Pages Function 解压返回相同 JSON 字节；目录哈希继续对应原始 JSON。压缩资产超过 Pages 25 MiB 或源文件缺失时构建失败，历史证据全部保留。解压在返回响应前完成，内存随完整载荷及并发增长。

页面样式调整且数据 JSON 保持原样时，可跳过跨市场生成链：

```sh
python3 scripts/build_site.py --no-contract-chain --clean-dist
```

## 生产发布（Cloudflare Pages）

```sh
# 1) 构建
npm run build   # 或页面-only: npx astro build + inject

# 2) 凭证
set -a; . ~/.hermes/credentials/cloudflare-pages.env; set +a

# 3) 部署（shadow 脏树需 --commit-dirty=true；固定 wrangler 版本，避免 npm 镜像滞后导致 miniflare notarget）
npx --yes wrangler@4.153.0 pages deploy dist --project-name etf-rotation-blog --commit-dirty=true

# 4) 探针
npm run verify:pages
```

或：

```sh
npm run release:pages
npm run release:dual    # Pages + edge Worker
```

凭证（本机，不入库）：

- Pages：`~/.hermes/credentials/cloudflare-pages.env`
- D1/Workers 全局：`~/.hermes/credentials/cloudflare-global.env`

## 项目结构

```text
public/data/          公开 JSON 快照与目录
public/js/            浏览器脚本（行情适配 / 轮询 / 滚动 / 持仓 / 罗盘）
public/schemas/       JSON Schema
functions/            Pages Functions
  api/public/v1/      quote · kline · rolling-signals · jin10-*
  _lib/               D1 helpers
migrations/           D1 迁移（auth / calendar / rolling / jin10 holdings）
scripts/              数据生成、门禁、发布器、Pages 探针
src/pages/            路由
  rolling/            滚动子页（futures / hk / us / low-chip / insights）
  futures-compass/    期货罗盘 / 宏观数据 / 金银持仓
src/components/       布局与看板组件（能量矩阵、摘要条等）
src/content/blog/     A 股日更与研究文章
tests/                Python + Node 回归
docs/                 契约与运维文档
```

## 数据原则

- 正式输出、影子研究、历史记录、运行快照角色分离。
- `null` / 缺数 **不等于零**；未知必须披露。
- 页面数据先生成、再编目、再校验；失败时构建关闭。
- 公开契约不发布凭据、私有路径或内部实现细节。

## 近期维护要点（2026-08）

| 项 | 说明 |
|----|------|
| 滚动能量矩阵时间序 | 买卖共享列按触发时间左→右；后多方接在前空方后（`84e8a6e`） |
| 金银持仓 `all=1` | 日频保留 `change=0`（如白银 08-03 +0.00t）（`5811ef8`） |
| 低筹码股 | 仅股票页 `/rolling/low-chip/`，内部模型结果 + 日归档 |
| 滚动解读 | `/rolling/insights/` 全市场日更，禁单股页 |
| 期货二级导航 | 期货罗盘 · 宏观数据 · 金银持仓 |
| 期货数据源·显示名 | akshare 名 ≠ 显示名（铜/铝/猪肉 → 沪铜/沪铝/生猪）；仓单 GFEX+SHFE 可用，DCE 反爬拦截，INE 未适配 |
| cron 模型跟随默认 | 全部定时任务跟随 config 默认模型/provider，不再 per-job pin（避免单 provider 配额 429 阻断全链路） |
| 发布耦合 | 多 cron 共享 worktree；dirty / `base_commit` / 批次校验会互锁 |
| 公开文本净化 | 构建期剔除公开 JSON 中的 HTML 分隔符（`<`/`>`）与私有路径 |

## 相关文档

- [`docs/data-contracts.md`](docs/data-contracts.md) — 公开数据契约
- [`docs/deploy-cache-probe-contract.md`](docs/deploy-cache-probe-contract.md) — 部署与缓存探针
- [`docs/investment-research-layer.md`](docs/investment-research-layer.md) — 研究层与写入边界
- [`docs/nightly-github-trigger.md`](docs/nightly-github-trigger.md) — 夜间 GH 触发
