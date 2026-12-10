# -*- coding: utf-8 -*-
"""采集云快照：A 股全市场 + 行业/概念 + 指数 + 5 分钟异动。

只使用公开行情页接口，低频、串行、带重试；产物是 v7.0.1 离线读取的
`special/snapshot.json`。这不是实时推送，文件名与界面都会标注「云快照」。

    python tools/collect_snapshot.py --out special/snapshot.json
"""
from __future__ import annotations

import argparse
import json
import math
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}
SINA = "https://vip.stock.finance.sina.com.cn"
QUOTE = "https://hq.sinajs.cn"
KLINE = "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x=/CN_MarketDataService.getKLineData"

_last = [0.0]


def _pace(seconds: float = 0.12) -> None:
    wait = _last[0] + seconds - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.monotonic()


def _get(url: str, *, encoding: str = "utf-8", tries: int = 3, timeout: int = 30) -> str:
    last = None
    for attempt in range(tries):
        try:
            _pace()
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode(encoding, "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"GET failed: {url} ({last})")


def _f(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _rows(page: int, num: int = 100) -> list[dict]:
    url = (f"{SINA}/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
           f"?page={page}&num={num}&sort=symbol&asc=1&node=hs_a&symbol=&_s_r_a=page")
    raw = _get(url)
    try:
        return json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []


def fetch_all_stocks() -> tuple[list[dict], int, int]:
    out: list[dict] = []
    page = 1
    failed = 0
    while page <= 80:
        try:
            rows = _rows(page)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  page {page} failed: {e}")
            if failed >= 3:
                break
            page += 1
            continue
        if not rows:
            break
        out.extend(rows)
        if page % 10 == 0:
            print(f"  stocks {len(out)} (page {page})", flush=True)
        page += 1
    return out, page - 1, failed


BUCKET_WORDS = (
    "次新", "重仓", "预增", "预降", "解禁", "融资", "沪股通", "深股通", "MSCI",
    "标普", "富时", "昨日", "涨停", "连板", "首板", "炸板", "触板", "高换手",
    "高振幅", "新高", "破净", "破发", "超跌", "反转", "趋势", "摘帽", "微盘",
    "小盘", "大盘", "中盘", "价值", "成长", "红利", "权重", "低价", "百元",
    "高市净率", "低市净率", "茅指数", "宁组合", "行业龙头", "专精特新",
    "股权", "参股", "转债", "基金", "社保", "QFII", "机构", "北向", "举牌",
)


def is_bucket(name: str) -> bool:
    return any(w in (name or "") for w in BUCKET_WORDS)


def _parse_board_list(text: str) -> list[dict]:
    body = text.split("=", 1)[1].strip().rstrip(";") if "=" in text else "{}"
    try:
        raw = json.loads(body)
    except json.JSONDecodeError:
        return []
    out = []
    for _key, line in raw.items():
        p = str(line).split(",")
        if len(p) < 13:
            continue
        try:
            out.append({
                "code": p[0],
                "name": p[1],
                "count": int(float(p[2])),
                "pct": round(_f(p[5]), 3),
                "amount_yi": round(_f(p[7]) / 1e8, 2),
                "leader": p[12],
                "leader_pct": round(_f(p[9]), 2),
            })
        except (ValueError, IndexError):
            continue
    return out


def fetch_boards() -> tuple[list[dict], list[dict]]:
    ind_raw = _get(f"{SINA}/q/view/newSinaHy.php", encoding="gbk")
    con_raw = _get(f"{SINA}/q/view/newFLJK.php?param=class", encoding="gbk")
    inds = [b for b in _parse_board_list(ind_raw) if not is_bucket(b["name"])]
    cons = [b for b in _parse_board_list(con_raw) if not is_bucket(b["name"])]
    return inds, cons


def _rank(values: list[float]) -> list[float]:
    n = len(values)
    if n <= 1:
        return [0.5] * n
    order = sorted(range(n), key=lambda i: values[i])
    ranks = [0.0] * n
    for pos, idx in enumerate(order):
        ranks[idx] = pos / (n - 1)
    return ranks


def score_boards(boards: list[dict], keep: int = 80) -> list[dict]:
    if not boards:
        return []
    a = _rank([max(0.0, b["amount_yi"]) for b in boards])
    p = _rank([b["pct"] for b in boards])
    l = _rank([b["leader_pct"] for b in boards])
    for i, b in enumerate(boards):
        b["heat"] = round(100 * (0.50 * a[i] + 0.30 * p[i] + 0.20 * l[i]), 1)
    boards.sort(key=lambda x: x["heat"], reverse=True)
    for i, b in enumerate(boards, 1):
        b["rank"] = i
    return boards[:keep]


def limit_ratio(code: str, name: str) -> float:
    n = (name or "").upper()
    if "ST" in n:
        return 0.05
    if code.startswith(("688", "689")):
        return 0.20
    if code.startswith(("300", "301")):
        return 0.20
    if code.startswith(("4", "8", "920")):
        return 0.30
    return 0.10


def round2(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def classify(stocks: list[dict]) -> dict:
    up = down = flat = 0
    limit_up = limit_down = touched = broken = 0
    gt5 = gt8 = 0
    total_amount = 0.0
    pcts: list[float] = []
    limit_rows: list[dict] = []
    big_rows: list[dict] = []
    for s in stocks:
        code = str(s.get("code") or "")
        name = str(s.get("name") or "")
        prev = _f(s.get("settlement"))
        price = _f(s.get("trade"))
        high = _f(s.get("high"))
        pct = _f(s.get("changepercent"))
        amount = _f(s.get("amount"))
        if prev <= 0 or price <= 0:
            continue
        total_amount += amount
        pcts.append(pct)
        if pct > 0.001:
            up += 1
        elif pct < -0.001:
            down += 1
        else:
            flat += 1
        if pct >= 5:
            gt5 += 1
        if pct >= 8:
            gt8 += 1
        ratio = limit_ratio(code, name)
        up_limit = round2(prev * (1 + ratio))
        dn_limit = round2(prev * (1 - ratio))
        is_up = price >= up_limit - 0.005 and pct >= ratio * 100 - 0.5
        is_dn = price <= dn_limit + 0.005 and pct <= -ratio * 100 + 0.5
        has_touch = high >= up_limit - 0.005
        if is_up:
            limit_up += 1
        elif has_touch:
            touched += 1
            broken += 1
        if is_dn:
            limit_down += 1
        base = {
            "code": code, "symbol": s.get("symbol"), "name": name,
            "price": round(price, 3), "pct": round(pct, 2),
            "amount_yi": round(amount / 1e8, 2),
            "turnover": round(_f(s.get("turnoverratio")), 2),
            "high": round(high, 3), "prev": round(prev, 3),
            "limit_price": up_limit,
            "status": "封板" if is_up else ("炸板" if has_touch else ""),
        }
        if is_up or has_touch:
            limit_rows.append(base)
        if pct >= 8:
            big_rows.append(base)
    limit_rows.sort(key=lambda x: (x["status"] != "封板", -x["pct"], -x["amount_yi"]))
    big_rows.sort(key=lambda x: (-x["pct"], -x["amount_yi"]))
    pcts.sort()
    median = pcts[len(pcts) // 2] if pcts else 0.0
    return {
        "breadth": {
            "up": up, "down": down, "flat": flat,
            "limit_up": limit_up, "limit_down": limit_down,
            "touched": touched, "broken": broken,
            "gt5": gt5, "gt8": gt8,
            "total_amount_yi": round(total_amount / 1e8, 2),
            "median_pct": round(median, 2),
        },
        "limit_rows": limit_rows[:400],
        "big_rows": big_rows[:400],
    }


def fetch_indices() -> list[dict]:
    text = _get(f"{QUOTE}/list=sh000001,sz399001,sz399006,sh000688,bj899050", encoding="gbk")
    out = []
    for line in text.splitlines():
        m = re.match(r'var hq_str_(\w+)="(.*)";', line.strip())
        if not m or not m.group(2):
            continue
        code, body = m.group(1), m.group(2).split(",")
        if len(body) < 10:
            continue
        prev, cur = _f(body[2]), _f(body[3])
        if prev <= 0 or cur <= 0:
            continue
        name = {"sh000001": "上证指数", "sz399001": "深证成指", "sz399006": "创业板指",
                "sh000688": "科创50", "bj899050": "北证50"}.get(code, code)
        out.append({"code": code, "name": name, "last": round(cur, 2),
                    "pct": round((cur / prev - 1) * 100, 2),
                    "amount_yi": round(_f(body[9]) / 1e8, 1)})
    return out


def fetch_5m(symbols: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i, sym in enumerate(symbols, 1):
        if not sym:
            continue
        url = f"{KLINE}?symbol={sym}&scale=5&ma=no&datalen=3"
        try:
            raw = _get(url, tries=2, timeout=20)
        except Exception:
            continue
        m = re.search(r"var _x=\((\[.*?\])\);", raw, re.S)
        if not m:
            continue
        try:
            bars = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if len(bars) < 2:
            continue
        a, b = bars[-2], bars[-1]
        ac, bc = _f(a.get("close")), _f(b.get("close"))
        if ac <= 0 or bc <= 0:
            continue
        out[sym] = {
            "chg5": round((bc / ac - 1) * 100, 2),
            "amt5_yi": round(_f(b.get("amount")) / 1e8, 3),
            "amt5_delta_yi": round((_f(b.get("amount")) - _f(a.get("amount"))) / 1e8, 3),
            "bar": b.get("day", ""),
        }
        if i % 20 == 0:
            print(f"  5m {i}/{len(symbols)}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="special/snapshot.json")
    args = ap.parse_args()

    print("fetching industry / concept boards ...")
    industries, concepts = fetch_boards()
    print(f"  industries={len(industries)} concepts={len(concepts)}")

    print("fetching all A-share snapshot ...")
    stocks, pages, failed = fetch_all_stocks()
    print(f"  stocks={len(stocks)} pages={pages} failed={failed}")
    if len(stocks) < 1000:
        print("ERROR: stock coverage too low; refusing to write a misleading snapshot")
        return 2

    stats = classify(stocks)
    print(f"  breadth={stats['breadth']}")

    print("fetching indices ...")
    indices = fetch_indices()
    print(f"  indices={[(x['name'], x['pct']) for x in indices]}")

    # 5 分钟候选：涨停/炸板 + 大涨前 60 + 涨幅前 25 + 成交额前 25
    by_pct = sorted([s for s in stocks if _f(s.get("trade")) > 0],
                    key=lambda s: _f(s.get("changepercent")), reverse=True)[:25]
    by_amt = sorted([s for s in stocks if _f(s.get("trade")) > 0],
                    key=lambda s: _f(s.get("amount")), reverse=True)[:25]
    cand: dict[str, dict] = {}
    for s in stats["limit_rows"][:80] + stats["big_rows"][:60] + by_pct + by_amt:
        sym = str(s.get("symbol") or "")
        if sym:
            cand[sym] = s
    print(f"fetching 5m bars for {len(cand)} stocks ...")
    bars5 = fetch_5m(list(cand))

    surge = []
    for sym, b in bars5.items():
        s = cand[sym]
        px = _f(s.get("trade") if s.get("trade") is not None else s.get("price"))
        pct = _f(s.get("changepercent"))
        if px <= 0 or abs(pct) < 0.01 or abs(b["chg5"]) < 0.01:
            continue
        surge.append({
            "code": s.get("code"), "name": s.get("name"),
            "price": round(px, 3),
            "pct": round(pct, 2),
            "chg5": b["chg5"], "amt5_yi": b["amt5_yi"],
            "amt5_delta_yi": b["amt5_delta_yi"], "bar": b["bar"],
        })
    surge.sort(key=lambda x: x["chg5"], reverse=True)

    top_gain = sorted(stocks, key=lambda s: _f(s.get("changepercent")), reverse=True)[:40]
    top_amt = sorted(stocks, key=lambda s: _f(s.get("amount")), reverse=True)[:40]

    def slim(s: dict) -> dict:
        return {
            "code": s.get("code"), "name": s.get("name"),
            "price": round(_f(s.get("trade")), 3),
            "pct": round(_f(s.get("changepercent")), 2),
            "amount_yi": round(_f(s.get("amount")) / 1e8, 2),
            "turnover": round(_f(s.get("turnoverratio")), 2),
        }

    snapshot = {
        "schema": 1,
        "edition": "7.0.1-special",
        "generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
        "market_date": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d"),
        "source": "新浪财经公开行情（全市场快照 + 行业/概念板块 + 5分钟K线）",
        "coverage": {
            "stocks": len(stocks), "pages": pages, "failed_pages": failed,
            "industry_boards": len(industries), "concept_boards": len(concepts),
            "five_minute_stocks": len(bars5),
        },
        "limitations": [
            "云快照为收盘后采集，不是盘中实时推送；界面统一标注「云快照」。",
            "涨跌停按昨收与主板/创业板/科创板/北交所/ST 规则本地计算，未使用交易所封单字段。",
            "行业/概念热度为成交额、涨跌幅、领涨股涨幅的横截面分位加权，属估算指标。",
            "5分钟异动来自最近两根5分钟K线，只覆盖涨停/大涨/涨幅榜/成交额榜候选股。",
        ],
        "indices": indices,
        "breadth": stats["breadth"],
        "industries": score_boards(industries, keep=80),
        "concepts": score_boards(concepts, keep=80),
        "limit_up": stats["limit_rows"],
        "big_gain": stats["big_rows"],
        "top_gain": [slim(s) for s in top_gain],
        "top_amount": [slim(s) for s in top_amt],
        "surge5m": surge[:80],
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, ensure_ascii=False, indent=1)
    print(f"wrote {args.out} ({len(json.dumps(snapshot, ensure_ascii=False))} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
