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
