# CHANGELOG · v7.0.1（特殊版）

基线：v7.0.0。**只追加，不改原 12 页**。

## 新增

- 页签 13「热点驾驶舱」：5 大指数、涨跌家数、涨停/跌停、成交额、>5%/>8%；涨幅榜、成交额榜、行业/概念热度 Top 12。
- 页签 14「涨停 / 大涨」：封板 66 条、炸板/触板未封 40 条分表；涨幅 ≥8% 93 条。
- 页签 15「板块热度」：行业 Top 30、概念 Top 30，热度 = 成交额 50% + 涨幅 30% + 领涨股涨幅 20% 的横截面分位。
- 页签 16「5分钟异动」：最近两根 5 分钟 K 线的涨速、成交额、环比增量；覆盖 120 只候选，成功 40 条。
- `special.py`：只读 `special/snapshot.json`，快照缺失时新页降级显示，不影响原 12 页。
- `special/snapshot.json`：2026-12-10 收盘快照，5,582 只个股 / 48 行业 / 157 概念 / 5 指数。
- `tools/collect_snapshot.py`：新浪公开接口采集脚本，串行限速；不依赖东财 push2。

## 修改

- `VERSION` 7.0.0 → 7.0.1；窗口标题、spec 脚本名同步。
- `PAGE_NAMES` 末尾追加 4 个页签，原 12 页索引 0–11 不变。
- `apply_theme()` 追加 `fill_special()`，切主题时新页同步重填。

## 修复

- `Worker.run()`：前置步骤失败后补 `return`，不再继续执行 `_gather()`；`_gather()` 纳入 try/except，避免后台未捕获异常导致界面永久停在「计算特征与辨识度…」。
- `on_fail()`：实时加载失败且本地有历史面板时，自动切到最近一个本地交易日（历史回看），只回退一次；无本地数据时才弹错误框。

## 未改

- `on_data()`、`fill_all()`、原有 12 页的布局/图表/表格/刷新/退避/限速逻辑。
- `core/`、`core2/` 算法层。

## 数据质量

- 行业/概念过滤 `次新股`、`社保重仓`、`业绩预降`、`本月解禁` 等统计桶。
- 5 分钟列表过滤停牌/零价格/零涨速行。
- 涨跌停按昨收与主板/创业板/科创板/北交所/ST 规则本地计算；封板与炸板/触板分开计数。

---

# CHANGELOG · v7.0.0

基线：v2.0.6（复原源码）。版本号直接跳到 7.0.0，表示“在复原版之上的一次结构性优化”，不是从 2.0.6 平滑升级。

## 删除

- 移除「开盘检测」页签及其 3×2 表格（`t_open`、`_build_ui` 对应块、`fill_open_pages` 中的填表循环）。
- 快照采集与「个股异动」页保持不变（`OpenSnapWorker`、`snap_timer`、`t_stock`、`t_select` 全部保留）。

## 网络与刷新

- `AUTO_MS_OPTIONS` 改为 30s / 60s / 3min / 5min，默认 60s。
- 自动刷新定时器改为单次触发，`_arm_auto()` 统一排程；每轮 ±18% 抖动。
- 新增连续失败计数 `_fail_streak`：失败按 2ⁿ 退避，封顶 10 分钟；`on_data` 成功复位。
- `REFRESH_MIN_GAP_SEC` 3.0 → 5.0。
- 自动龙头分析增加 `LEADER_MIN_GAP_SEC = 180` 限频；手动「重新分析」仍可随时跑。
- 新增 `core/netguard.py`：全进程令牌桶（10 req/s，burst 15）+ 指数退避抖动。
- `core/flowdata.py`、`core/server.py` 的每次真实请求接入 `netguard.pace()`；重试 sleep 改为 `netguard.retry_sleep()`。
- 可用 `FLOWLIVE_RATE` / `FLOWLIVE_BURST` 环境变量调整速率。

## 不变

- 所有算法模块（`salience`、`leader`、`opensnap`、`archive`、`backfill`、`watchlist`、`universe`、`store`）零改动。
- 12 个保留页面的布局、文案、图表、表格与 v2.0.6 完全一致（已做像素级比对）。
- 打包方式仍为 PyInstaller onedir，spec 仅改脚本名。
