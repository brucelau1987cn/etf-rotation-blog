# 交易所 ETF 份额研究归档

`scripts/collect_etf_exchange_shares.py`（Python 3.11 标准库）独立维护份额版本。迁移 `0025_etf_exchange_share_observations.sql` 仅新增研究表、索引和视图；没有策略、网页或调度接线。

## 范围和日期

- 每次用冻结的上海日期调用 `scripts.formal_etf_pool` 的 `LEGACY_MEMBERS` + `active_new_members()`；扩池暂停保持原样。排除深市 LOF `162411`、`164824`。用户清单中 `512980`、`159227` 已属正式池，`159663`、`159723`、`515170`、`563230` 独立标为 `observation`。当前分母 **93 = 89 正式 ETF + 4 观察**：沪 **59（57+2）**、深 **34（32+2）**。历史回补仍使用采集时现行范围，缺少当时未上线的基金会明确报覆盖失败。
- 从公开 `CN_A` 交易日历验证连续逐日记录。默认 `expected_date` 为最近一个已经到达次一开市日 09:10（Asia/Shanghai）的交易日；周末和节假日由日历决定。建议正式获批后安排在开市日 **10:25**。例如北京时间 2026-12-02 21:41，目标仍为 12-01；实测上交所 12-02 当时为 0 行，12-01 为 939 行，11-23 为 936 行。
- 沪市发送 `STAT_DATE=目标日`，完整 `result` 须与 `pageHelp.total` 相等且每行 `STAT_DATE` 精确匹配。`actual_date` / `report_date` 均保存该报表的 `STAT_DATE`；上交所此接口没有独立的报表生成日期。可用 `--date YYYY-MM-DD --sse-only` 精确历史回补。
- 深市按 `1000_lf` / `tab1` / `selectJjlb=ETF` 全表顺序取页。用 `metadata.cols.dqgm` 尾部括号内的份额日作为 `actual_date`；`metadata.subname` 单独作为 `report_date`。12-02 的页面实际份额日为 12-01。默认允许当日或较新的尚未到窗口的份额日期与沪市不同；`actual_date < expected_date` 是过期故障。指定 `--date` 后，两所都须精确匹配目标，深市列表当前日期不同即 FAIL。深市 `fund_jjgm` 历史明细已有日期核对证据，本版不抓取历史明细。
- `daily_published` 代表上交所披露日表。深市官方字段提示“该字段T日晚间更新的T日规模仅供参考，以T+1日早间更新的T日规模为准”；每页验证该提示，且按日历计算的次一开市日 09:10 已到，才标 `next_session_window_elapsed`。09:10 是采集判断阈值；该状态表示窗口已过，交易所未提供逐行确认标志。其他情况，包括 T+0、提示缺失或日历尚未覆盖下一开市日，标 `provisional`。归档另存 `notice_verified`、`confirmation_window`、页面日期和采集时间。

## 使用

以下为独立命令示例，本候选没有执行外部采集或写入。默认执行 dry-run，只访问公开数据；`--replay` 的默认 dry-run 完全离线。

```bash
python3.11 -m scripts.collect_etf_exchange_shares --dry-run
python3.11 -m scripts.collect_etf_exchange_shares --date 2026-12-01 --dry-run
python3.11 -m scripts.collect_etf_exchange_shares --date 2026-12-01 --sse-only --dry-run

# 建在 Git 外的私有目录中。记录不会覆盖。
scratch=$(mktemp -d /root/.hermes/cache/scratch/etf-shares-run-XXXXXX)
timeout -k 3s 175s python3.11 -m scripts.collect_etf_exchange_shares --save-batch "$scratch/batch.json"
python3.11 -m scripts.collect_etf_exchange_shares --replay "$scratch/batch.json"
```

获批并由单独流程应用迁移后，给采集或重放命令显式加 `--apply` 才会访问 D1。建议总是先用 `--save-batch` 固定原包；也可在同一命令同时指定 `--apply --save-batch`，程序先冻结再尝试提交。外层 `timeout -k 3s 175s` 覆盖系统 DNS、持续慢响应和本地阻塞；脚本内所有 HTTP 调用共享 165 秒 monotonic 截止时间，每次 I/O 超时上限 12 秒。深市最多 80 页，通常 40 页。关闭代理继承、拒绝重定向，对最终响应 URL 核对端点和全部查询参数。

`--apply` 从 `wrangler.toml` 的 `DB` / `etf-compass-auth` 取数据库 ID；账户 ID 优先读 `--account-id`、`CLOUDFLARE_ACCOUNT_ID`，最后读受保护的 `/root/.hermes/credentials/cloudflare-pages.env`。`/root/.hermes/credentials/cloudflare-global.env` 仅读 `CLOUDFLARE_EMAIL`、`CLOUDFLARE_API_KEY`，用于 `api.cloudflare.com` 的 D1 REST 请求。凭据文件只读，不执行 shell 内容；公开请求没有凭据，状态报告也不包含认证或远端错误正文。

## 批次、回读和失败

- 两所独立校验全表分页、日期、唯一代码、精确覆盖。`万份` 经 `Decimal * 10000` 转为可精确往返 REST JSON 的整数份。缺行、日期不符、解析失败不补零。源故障时允许另一源全量入库，进程总体仍 `FAIL`（退出 1）；两源失败或日历失败时无写入。查看 JSON 中 `expected_date`、各源 `actual_date` / `report_date`、分母、状态和写入结果。
- 归档 ID 是批次时间、目标及范围模式、排序后的观测与完整原包清单计算出的 SHA-256。每行保存其响应页编号和 SHA；每批排序首行的 `evidence_json` 放一次完整清单（含日历和所有成功源页 URL、页号、SHA，包括未命中目标范围的页）。本地冻结文件另存原始响应字节。重放校验 SHA，按原时间和同版范围重新走解析与覆盖检查，再核对批 ID；保留失败源，不联网补采。使用同一代码版本重放，避免正式池规则变更导致校验拒绝。冻结文件限私有目录、0600、新路径；这是一份本地完整性证据，不是交易所签名。
- 所有成功源验证完后使用一条参数化 `INSERT … SELECT … FROM json_each(?)`；特定主键冲突 `DO NOTHING`。限制请求体低于 100 KB；以批 ID 分页严格回读所有字段，包括类型、清单、基数及空尾页。`write=unverified` 表示提交或回读结果未知；修复原因后重放同一冻结批，避免把新的采集版本当作重试。新采集时间产生新版本。`etf_exchange_share_latest` 每个 `(source, code, actual_date)` 选一条，状态优先、采集时间其次；同一日的较晚 `provisional` 不覆盖已过窗口的版本。基础表保留所有版本。

## 离线验证

```bash
unshare -n python3.11 -m unittest discover -s tests -p 'test_etf_exchange_shares.py' -v
```

HTTP 注入合成响应，D1 SQL 用内存 SQLite 验证。真实原包仅在授权 scratch 目录内作离线解析；Git 不含真实原包、凭据或生产数据。
