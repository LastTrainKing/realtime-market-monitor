# -*- coding: utf-8 -*-
"""opensnap.py —— 开盘检测快照（v2.0.4 新增，任务一/二的数据层）

在开盘后 5 / 10 / 15 分钟三个节点（09:36 / 09:41 / 09:46 触发，
取该时刻已收盘的最近一分钟），对全市场做一次**全量快照**：

  · 板块（行业 m:90+t:2 + 概念 m:90+t:3）
      f5  成交量（手，开盘以来累计）
      f6  成交额（元，开盘以来累计）
      f62 主力净流入（元，开盘以来累计）
  · 个股（沪深京全 A）
      f5 成交量 / f6 成交额 / f10 量比 / f62 主力净流入 / f3 涨跌幅

★ 为什么必须"定点快照"而不能事后补算：
    clist 接口返回的是**当时**的全市场状态（累计值）。
    板块主力净流入虽可用分钟面板事后累加，但成交量面板里没有；
    个股的历史分钟数据更不可能逐只回取。
    所以：程序在节点运行 → 有数据；没在节点运行 → 诚实标注缺失，
    绝不用收盘数据冒充 09:36 的数据。

落盘 `opensnap_{tag}.json`（与 panel_/watchlist_ 同目录、同一套命名习惯），
UI 两页（开盘检测 / 个股异动）都从 build_payload() 取数。
"""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import flowdata

# ---------------------------------------------------------------- 节点定义
# (分钟数, 触发时刻 HH:MM, 展示标签, 存储键)
SNAP_NODES = (
    (5,  "09:36", "开盘后5分钟",  "m5"),
    (10, "09:41", "开盘后10分钟", "m10"),
    (15, "09:46", "开盘后15分钟", "m15"),
)
NODE_KEYS = tuple(k for _, _, _, k in SNAP_NODES)
NODE_LABEL = {k: lab for _, _, lab, k in SNAP_NODES}

_FS_SECTOR_INDU = "m:90+t:2"
_FS_SECTOR_CONC = "m:90+t:3"
# 沪深主板 + 创业板 + 科创板 + 北交所（东财全 A 通用 fs，与行情列表一致）
_FS_STOCKS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"

_PAGE = 100                    # clist 单页硬上限（实测 pz>100 也只回 100）
_LOCK = threading.Lock()


def snap_path(tag, data_dir=None):
    d = data_dir or flowdata.DATA
    return os.path.join(d, "opensnap_%s.json" % tag)


def load_snap(tag, data_dir=None):
    """读取当天快照；无文件返回 {"nodes": {}}。损坏按无数据处理。"""
    try:
        with open(snap_path(tag, data_dir), encoding="utf-8") as f:
            j = json.load(f)
        if isinstance(j, dict) and isinstance(j.get("nodes"), dict):
            return j
    except Exception:                                    # noqa: BLE001
        pass
    return {"nodes": {}}


def save_snap(tag, nodes, data_dir=None):
    """nodes: {node_key: node_dict}，整体覆盖写（先写临时文件再替换，防半截）。"""
    d = data_dir or flowdata.DATA
    os.makedirs(d, exist_ok=True)
    p = snap_path(tag, d)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"nodes": nodes}, f, ensure_ascii=False)
    os.replace(tmp, p)


# ---------------------------------------------------------------- 抓取
def _fetch_list(fs, fields, workers=6):
    """分页抓完一个 clist 列表（pz=100 硬上限，并发翻页）。"""
    url0 = ("https://push2.eastmoney.com/api/qt/clist/get?pn={pn}&pz=%d"
            "&po=1&np=1&fltt=2&invt=2&fid=f62&fs=%s&fields=%s&ut=%s"
            % (_PAGE, fs, fields, flowdata.UT))

    def _page(pn):
        j = flowdata._get(url0.format(pn=pn), tries=2, timeout=10)
        d = (j or {}).get("data") or {}
        return d.get("total") or 0, d.get("diff") or []

    total, first = _page(1)
    rows = list(first)
    if total <= _PAGE:
        return rows
    pages = min((total + _PAGE - 1) // _PAGE, 80)        # 80 页兜底，防异常 total
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for _, diff in ex.map(_page, range(2, pages + 1)):
            rows.extend(diff)
    return rows


def _num(x):
    return float(x) if isinstance(x, (int, float)) else 0.0


def capture_node(minutes):
    """抓一个节点的全市场快照。返回 node dict（见模块头注释的字段说明）。

    ~70 页请求、6 并发，实测 2~4 秒；失败抛异常由调用方记日志。
    """
    f_sectors = "f12,f14,f5,f6,f62"
    f_stocks = "f12,f14,f2,f3,f5,f6,f10,f62"
    with ThreadPoolExecutor(max_workers=3) as ex:
        fu = ex.submit(_fetch_list, _FS_SECTOR_INDU, f_sectors)
        fc = ex.submit(_fetch_list, _FS_SECTOR_CONC, f_sectors)
        fs = ex.submit(_fetch_list, _FS_STOCKS, f_stocks)
        ind, con, stk = fu.result(), fc.result(), fs.result()

    sectors = []
    for d in ind + con:
        if not d.get("f12"):
            continue
        sectors.append({"c": str(d["f12"]), "n": str(d.get("f14") or ""),
                        "v": _num(d.get("f5")), "a": _num(d.get("f6")),
                        "net": _num(d.get("f62"))})
    stocks = []
    for d in stk:
        if not d.get("f12"):
            continue
        stocks.append({"c": str(d["f12"]), "n": str(d.get("f14") or ""),
                       "v": _num(d.get("f5")), "a": _num(d.get("f6")),
                       "lb": _num(d.get("f10")), "net": _num(d.get("f62")),
                       "pct": _num(d.get("f3"))})
    return {"minutes": int(minutes),
            "label": NODE_LABEL.get({5: "m5", 10: "m10", 15: "m15"}[minutes], ""),
            "captured_at": datetime.now().strftime("%H:%M:%S"),
            "sectors": sectors, "stocks": stocks}


# ---------------------------------------------------------------- 触发判定
GRACE_SEC = 60                  # 触发时刻后的宽限窗：错过即当天缺失，绝不晚采
# ★ 为什么不允许"启动晚了再补采"：clist 返回的是**当下**的累计值，
#   10:00 抓出来的数贴上「开盘后5分钟」的标签就是造假。
#   宁可当天该节点显示「未采集」，也不能给假数据。


def due_nodes(tag, now=None, data_dir=None):
    """返回现在**应当触发**但还没采到的节点 [(minutes, key, trigger)]。

    应当触发 = 今天已到触发时刻、且仍在宽限窗内（trigger ~ trigger+GRACE_SEC）、
    且当天快照里还没有这个节点。
    """
    now = now or datetime.now()
    snap = load_snap(tag, data_dir)
    out = []
    for minutes, trigger, _lab, key in SNAP_NODES:
        if key in snap["nodes"]:
            continue
        h, m = trigger.split(":")
        t0 = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
        if t0 <= now <= t0 + timedelta(seconds=GRACE_SEC):
            out.append((minutes, key, trigger))
    return out


# ---------------------------------------------------------------- 聚合
def _sector_rows(node, key, topn):
    rows = sorted(node.get("sectors") or [], key=lambda r: -r.get(key, 0.0))[:topn]
    return [{"rank": i + 1, "code": r["c"], "name": r["n"],
             "vol_wan": r.get("v", 0.0) / 1e4,          # 成交量（万手）
             "amt_yi": r.get("a", 0.0) / 1e8,           # 成交额（亿）
             "net_yi": r.get("net", 0.0) / 1e8}         # 主力净流入（亿）
            for i, r in enumerate(rows)]


def _stock_rows(node, key, topn):
    rows = sorted(node.get("stocks") or [], key=lambda r: -r.get(key, 0.0))[:topn]
    return [{"rank": i + 1, "code": r["c"], "name": r["n"],
             "lb": r.get("lb", 0.0),
             "vol_wan": r.get("v", 0.0) / 1e4,
             "net_yi": r.get("net", 0.0) / 1e8,
             "pct": r.get("pct", 0.0)}
            for i, r in enumerate(rows)]


def build_payload(tag, data_dir=None, topn_stock=10):
    """把当天快照聚合成 UI 直接可用的 payload（「开盘检测」+「个股异动」两页共用）。

    返回：
      nodes: {key: {"label","captured_at","sector_vol_top5","sector_net_top5",
                    "stock_lb_top10","stock_vol_top10","stock_net_top10"}}
             缺失节点 → {"missing": True, "label": ...}
      select: 个股精选榜 [{rank,code,name,count,lists,net_yi,all9}]
    """
    snap = load_snap(tag, data_dir)
    nodes = {}
    counter = {}                       # code -> {"count":n, "lists":[...], "stock":row}
    for minutes, _trigger, _lab, key in SNAP_NODES:
        node = snap["nodes"].get(key)
        if not node:
            nodes[key] = {"missing": True, "label": NODE_LABEL[key]}
            continue
        sv = _sector_rows(node, "v", 5)
        sn = _sector_rows(node, "net", 5)
        sl = _stock_rows(node, "lb", topn_stock)
        svv = _stock_rows(node, "v", topn_stock)
        snn = _stock_rows(node, "net", topn_stock)
        nodes[key] = {"missing": False, "label": NODE_LABEL[key],
                      "captured_at": node.get("captured_at", ""),
                      "sector_vol_top5": sv, "sector_net_top5": sn,
                      "stock_lb_top10": sl, "stock_vol_top10": svv,
                      "stock_net_top10": snn}
        # ---- 九个榜单的出现次数统计（任务二的「个股精选」）----
        for li, lst in enumerate((sl, svv, snn)):
            metric = ("量比", "成交量", "净流入")[li]
            for r in lst:
                ent = counter.setdefault(
                    r["code"], {"code": r["code"], "name": r["name"],
                                "count": 0, "lists": [], "net_yi": r["net_yi"]})
                ent["count"] += 1
                ent["lists"].append("%s%s" % (NODE_LABEL[key], metric))
                ent["net_yi"] = r["net_yi"]
    sel = sorted(counter.values(),
                 key=lambda e: (-e["count"], -e["net_yi"]))
    select = [{"rank": i + 1, "code": e["code"], "name": e["name"],
               "count": e["count"], "lists": e["lists"],
               "net_yi": e["net_yi"], "all9": e["count"] >= 9}
              for i, e in enumerate(sel)]
    return {"nodes": nodes, "select": select}
