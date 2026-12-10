# -*- coding: utf-8 -*-
"""v7.0.1 特殊版：读取云端行情快照。

设计边界：
  * 只读本地 `special/snapshot.json`，**不发任何网络请求**；
  * v7.0.0 原有 12 页不依赖本模块，快照缺失时新页显示「未导入」，
    原功能照常运行；
  * 所有数字都带采集时间与来源，界面统一标注「云快照」，不冒充盘中实时。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

SCHEMA = 1


def _candidates(base: str) -> list[str]:
    out = [os.path.join(base, "special", "snapshot.json")]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        out.append(os.path.join(meipass, "special", "snapshot.json"))
    return out


def load(base: str) -> dict:
    """读取快照；不存在或损坏时返回空字典，不抛异常打断启动。"""
    for path in _candidates(base):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and data.get("schema") == SCHEMA:
                data["_path"] = path
                return data
        except (OSError, ValueError):
            continue
    return {}


def generated_text(snap: dict) -> str:
    raw = str(snap.get("generated_at") or "")
    if not raw:
        return "时间未知"
    try:
        return datetime.fromisoformat(raw).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return raw[:16]


def coverage_text(snap: dict) -> str:
    c = snap.get("coverage") or {}
    return (f"{c.get('stocks', 0)} 只个股 · {c.get('industry_boards', 0)} 个行业 · "
            f"{c.get('concept_boards', 0)} 个概念 · 5分钟覆盖 {c.get('five_minute_stocks', 0)} 只")


def banner(snap: dict) -> str:
    if not snap:
        return "未找到云快照 · 原有 12 页功能不受影响 · 新页暂不显示数据"
    return (f"云快照 {generated_text(snap)}（收盘后采集，非盘中实时） · "
            f"{coverage_text(snap)} · 来源：{snap.get('source', '公开行情')}")
