# -*- coding: utf-8 -*-
"""全局请求节流（v7.0.0 新增）。

为什么需要它
------------
v2.0.x 的取数层是「多线程 + 失败立刻换域名重试」：
  · 1000 个板块的首次建表会在几秒内打出上千个请求；
  · 每个线程各自重试，失败时还会同时向 3 个域名各打一遍；
  · 刷新失败后下一轮定时器照常按固定周期继续打。
对东方财富这种按 IP 做频控的接口来说，这就是最典型的「爬虫特征」，
也是本机 IP 被封的直接原因。

这一层做三件事（只加节流，不碰任何选股/资金算法）：
  1. 令牌桶：全进程共享一个速率上限，所有 HTTP 请求（含重试）都先取令牌；
  2. 重试退避：失败后的等待改成「指数增长 + 随机抖动」，避免整点齐射；
  3. 可调：速率可用环境变量 FLOWLIVE_RATE 覆盖，默认 10 次/秒。

注意：这是「客户端自律」，不是绕过风控。真正被封的 IP 换 UA/代理都没用，
     换网络与降低频率才是正解。
"""

from __future__ import annotations

import os
import random
import threading
import time

# 稳态速率（请求/秒）与允许的瞬时突发量。
# 10/s 下 1000 个板块的首次建表约 100 秒；日常增量每轮只有个位数请求，
# 突发额度即可覆盖，用户几乎无感。
RATE = float(os.environ.get("FLOWLIVE_RATE", "10") or 10)
BURST = float(os.environ.get("FLOWLIVE_BURST", "15") or 15)

_LOCK = threading.Lock()
_TOKENS = BURST            # 当前可用令牌数；启动时给满，允许一次突发
_LAST = time.monotonic()   # 上次补充令牌的时刻（单调时钟，不受系统改时间影响）


def pace() -> None:
    """取一个令牌；不够就阻塞到下一个令牌可用。

    线程安全，可被任意多个抓取线程同时调用。

    ★ 并发公平性：不保证 FIFO。多个线程同时等令牌时，谁先抢到锁谁走；
      这里只需要"总量不超"，不需要严格排队。
    """
    global _TOKENS, _LAST
    while True:
        with _LOCK:
            now = time.monotonic()
            elapsed = now - _LAST
            if elapsed > 0:
                # 按流逝时间线性补充，最多补到 BURST，避免长时间空闲后
                # 攒出一次巨大的突发（那也会被风控当成爬虫）。
                _TOKENS = min(BURST, _TOKENS + elapsed * RATE)
                _LAST = now
            if _TOKENS >= 1.0:
                _TOKENS -= 1.0
                return
            # 还差几个令牌 → 还要等多久。例：RATE=10、tokens=0.3，
            # 需要 0.07s 才能到 1.0。
            wait = (1.0 - _TOKENS) / RATE
        # 锁外睡，避免阻塞其他线程取令牌；单次最多睡 1s，醒来重算，
        # 防止某次计算出极端值后睡过头。
        time.sleep(max(0.005, min(wait, 1.0)))


def retry_sleep(attempt: int, base: float = 0.6, cap: float = 8.0) -> float:
    """第 attempt 次失败后的退避（attempt 从 0 开始），返回实际睡眠秒数。

    0.6s → 1.2s → 2.4s … 封顶 8s，再乘 0.75~1.35 的随机抖动。

    抖动的作用：多个线程同时失败时，如果都按 0.6/1.2/2.4 的整点重试，
    会在同一毫秒形成"齐射"；乘一个随机系数就能把重试打散。
    """
    delay = min(cap, base * (2 ** max(0, int(attempt))))
    delay *= random.uniform(0.75, 1.35)
    time.sleep(delay)
    return delay


def snapshot() -> dict:
    """当前令牌桶状态（日志/自检用，不消耗令牌）。"""
    with _LOCK:
        return {"rate": RATE, "burst": BURST, "tokens": round(_TOKENS, 2)}
