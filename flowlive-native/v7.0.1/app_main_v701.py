'''资金流向 · 纯原生桌面版

★ 本程序不含任何浏览器内核 / WebView / HTML / CSS / JS。
  窗口、菜单、工具栏、表格全部是 Qt 原生控件；
  图表是 matplotlib 在 Qt 画布上原生绘制（AGG 光栅化），不是网页 canvas。

数据层与算法层复用既有 Python 实现（core/ 目录）：
  server.py    实时抓取（零第三方依赖）
  flowdata.py  全量分钟数据抓取 + 本地缓存
  salience.py  辨识度打分 / 事件检测 / 题材聚类 / 时间轴
  universe.py  统计桶剔除
'''

# ============================================================================
# v7.0.0 改造批注（基线：v2.0.6 复原源码）
# ----------------------------------------------------------------------------
# 这一版只做两件事：**删一个页**、**把请求密度降下来**。算法层零改动。
#
# 一、删页
#   PAGE_NAMES 去掉 '开盘检测'，13 → 12；
#   _build_ui 里 t_open 的 3×2 表格整块删除；
#   fill_open_pages 只保留「个股异动」的 3×3 表格 + 精选表。
#   ★ 快照采集链路（OpenSnapWorker / snap_timer / _snap_tick）必须保留：
#     「个股异动」页的九个榜单读的就是同一份 opensnap 快照，删了会整页变空。
#
# 二、刷新与取数
#   自动刷新：默认 60s，档位 30s/60s/3min/5min，每轮 ±18% 抖动；
#             连续失败 2^n 退避，封顶 10 分钟，成功一次复位。
#   自动龙头：原来每次刷新都算一轮，现在最短 180s 一次（手动菜单不限）。
#   全局节流：core/netguard.py 令牌桶 10 请求/秒、突发 15；
#             flowdata / server 的每一次真实 HTTP 请求都先取令牌。
#
# 三、代码阅读顺序（改之前先看这四处）
#   1. 常量区 AUTO_MS_OPTIONS / AUTO_JITTER / AUTO_BACKOFF_MAX_MS；
#   2. toggle_auto → _start_auto → _arm_auto → _auto_tick 的排程闭环；
#   3. on_fail / on_data 里的 _fail_streak 增减；
#   4. core/netguard.py 的 pace()，以及 flowdata._get 的重试退避。
#
# 四、不改的东西
#   所有图表、表格、文案、排序、截断、配色均沿用 v2.0.6；
#   12 个保留页面已与 v2.0.6 做像素级比对（页签栏以下 0 差异）。
# ============================================================================

import os
import sys
import time
import json
import traceback
import threading
import random
from datetime import datetime
BASE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.join(BASE, 'core')
CORE2 = os.path.join(BASE, 'core2')
if os.path.isdir(CORE):
    sys.path.insert(0, CORE)
if os.path.isdir(CORE2):
    sys.path.insert(0, CORE2)
from PySide6.QtCore import (Qt, QThread, Signal, QTimer, QSize)
from PySide6.QtGui import (QAction, QIcon, QFont, QColor, QPalette)
import special
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QTabWidget, QTableWidget, QTableWidgetItem, QHeaderView, QLabel, QStatusBar, QToolBar, QSplitter, QProgressBar, QMessageBox, QFrame, QSizePolicy, QAbstractItemView, QTextBrowser, QComboBox, QDialog, QPushButton, QScrollArea)
matplotlib = None
Figure = None
FigureCanvasQTAgg = None
Bbox = None
_MPL_LOCK = threading.Lock()
_MPL_DONE = False

def ensure_mpl():
    '''加载 matplotlib 并定义全部图表类（v2.0.3 启动延迟优化核心）。

★ 实测（2026-09-22，native_env，暖缓存）：
    PySide6.QtWidgets import ≈ 160ms
    matplotlib import        ≈ 1028ms   ← 启动大头
    numpy import             ≈ 0ms（matplotlib 已连带）
    6 张画布创建              ≈ 3ms
  结论：「双击 → 窗口出现」的 ~1.9s 里，一半以上是 matplotlib 的
  import。把它从模块 import 挪到窗口显示之后，窗口即刻可见；
  图表画布在 _materialize_charts() 里补建（数据本来就要 1~5s 才到，
  用户无感）。

★ 线程模型：Worker.run() 启动时也会先调一次 ensure_mpl()（在**后台
  线程**里做 import），与 UI 线程的窗口构建并行 —— 谁先到谁执行，
  另一方在锁上等一小会儿即可；双重检查 + _MPL_LOCK 保证只做一次。

★ 幂等：可任意次调用；已完成时 O(1) 返回。
'''

    global matplotlib, Figure, FigureCanvasQTAgg, Bbox, _MPL_DONE
    if _MPL_DONE:
        return
    with _MPL_LOCK:
        if _MPL_DONE:
            return
        import matplotlib as _mpl
        _mpl.use('QtAgg')
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as _FC
        from matplotlib.figure import Figure as _Fig
        from matplotlib.transforms import Bbox as _Bbox
        _mpl.rcParams['font.sans-serif'] = ['Microsoft YaHei', 'SimHei']
        _mpl.rcParams['axes.unicode_minus'] = False
        matplotlib, Figure, FigureCanvasQTAgg, Bbox = _mpl, _Fig, _FC, _Bbox
        _MC, _Fan, _Idx, _Thm, _Ld, _Stg, _Flw = _define_chart_classes()
        g = globals()
        g['MplCanvas'], g['FanChart'], g['IndexChart'] = _MC, _Fan, _Idx
        g['ThemeBoard'], g['LeaderGrid'] = _Thm, _Ld
        g['StageGrid'], g['FlowBarChart'] = _Stg, _Flw
        _MPL_DONE = True

VERSION = '7.0.1'
T_BOOT = time.perf_counter()

# ---------------------------------------------------------------- 网络节流配置（v7.0.0）
# 目的：把「刷新频率」从各页定时器收口到一处，并加入抖动与失败退避，
# 避免固定周期的高频请求触发数据源风控。改这里即可整体调档。
#
# 选 60s 而不是继续用 30s：v2.0.6 的增量刷新一轮约 0.3s，30s 周期对界面
# 足够快；但东财按 IP 计频，长期 30s 一次的固定节拍仍然显眼。60s 是
# 「盘中够用」与「请求量减半」的折中。网络特别稳时可临时切 30s 档。
AUTO_MS_OPTIONS = [
    ('30 秒（激进 · 仅网络稳定时）', 30000),
    ('60 秒（推荐）', 60000),
    ('3 分钟（稳健）', 180000),
    ('5 分钟（省流量）', 300000),
]
AUTO_MS_DEFAULT = 60000
AUTO_JITTER = 0.18                 # 每轮在 0.82~1.18 倍之间随机，打散固定节拍
AUTO_BACKOFF_MAX_MS = 600000       # 连续失败最长退到 10 分钟，避免失败时越打越急
LEADER_MIN_GAP_SEC = 180           # 自动龙头分析最短间隔（原为每次刷新都跑）
REFRESH_MIN_GAP_SEC = 5.0          # 两次真正联网取数的最小间隔（原 3s）
PAD_PAGE = (8, 6, 8, 8)
GAP_PAGE = 8
GAP_CARD = 7
SEQ_COL_W = 54

def portable_root():
    '''便携模式根目录：exe（或脚本）所在的那个目录。

★ v1.2.6 新增（v2.0.1 沿用）。为什么需要它：
  本程序默认把数据写到 %LOCALAPPDATA%\\FlowLiveNative\\ —— 装在本机时没问题，
  但用户要求"整个文件夹搬到 D 盘后，历史数据要跟着走、新数据也要写到 D 盘"。
  硬编码 %LOCALAPPDATA% 做不到这一点（搬到哪都写回原位置）。

★ 判定依据：**必须存在一个"有内容的 data 目录"**。

  为什么不用更宽松的条件（如"存在 data 或 logs 或 shots 任一"）：
    构建目录下天然有 shots/（自检截图）和空的 data/，
    开发期跑一次测试就会生成空 data/ —— 用"目录存在"判会把**构建目录**
    也当成便携部署，于是开发机上的数据被写进源码树，非常难排查。
    （实测：第一版判据就在这里误判了。）

  为什么不用"加一个 flag 文件"：
    flag 需要用户理解并手工创建，一旦漏建就静默写回 C 盘 ——
    与本需求"迁移后必须写 D 盘"直接冲突。

  "data 目录里有文件" 是**客观事实**：迁移时数据一并拷过去即自动生效，
  空目录不算（既避开构建目录误判，也保证首次运行仍走原位置）。
'''

    if getattr(sys, 'frozen', False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    d = os.path.join(base, 'data')
    try:
        if os.path.isdir(d) and any(os.scandir(d)):
            return base
    except OSError:
        pass

def app_home():
    '''应用主目录（数据 / 日志 / 截图 / 锁文件都挂在这里）。

★ v1.2.6：便携部署时 = exe 同级目录；否则回落 %LOCALAPPDATA%\\FlowLiveNative。
  把 data/logs/shots/app.lock 全部收口到这一个函数下，
  才能做到"整个文件夹搬到哪、数据就跟到哪"。
'''

    pr = portable_root()
    if pr:
        os.makedirs(pr, exist_ok=True)
        return pr
    base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    p = os.path.join(base, 'FlowLiveNative')
    os.makedirs(p, exist_ok=True)
    return p

def app_data_dir():
    '''用户可写数据目录。

★ onefile 打包后 core/ 被解压到只读的 _MEIPASS 临时目录，
  而且每次启动路径都会变，绝不能把缓存写在那里。

★ v1.2.6：改为挂在 app_home() 下 —— 便携部署时即为 exe 同级 data/。
'''

    p = os.path.join(app_home(), 'data')
    os.makedirs(p, exist_ok=True)
    return p

def current_data_dir():
    '''当前生效的数据目录 —— **所有** 面板/归档读写都应走这里。

★ 为什么不让各处直接调 app_data_dir()（v1.1.5 修）：
  面板的读写路径由 flowdata.DATA 决定（启动时设为 app_data_dir()，
  但归档、回看下拉、窗口清理曾各自直接算 app_data_dir()）——
  生产环境两者恰好相等所以看不出问题，可一旦数据目录被改写
  （测试注入、或将来支持自定义路径），"面板存在这里、索引却读那里"
  就会表现为"明明有数据，回看列表却是空的"。
  统一到一个函数，谁改都只改一处。
'''

    import flowdata
    d = getattr(flowdata, 'DATA', None)
    return d or app_data_dir()

def ensure_user_data_dir():
    '''确保 flowdata.DATA 落在用户可写目录 —— 但**不覆盖**已显式指定的路径。

★ 为什么需要这个函数（v1.1.5 修）：
  onefile 打包后 flowdata 自带的 DATA 指向 _MEIPASS 下的只读目录，
  后台线程启动时必须改到 %LOCALAPPDATA%\\FlowLiveNative\\data。
  但旧写法是**无条件** `flowdata.DATA = app_data_dir()` ——
  谁在这个线程之后想用别的目录（测试注入、将来支持自定义数据路径），
  都会被它悄悄改回默认值，症状就是"数据明明在那儿却读不到"。
  现在只在 DATA 仍是模块默认值时才重定向。
'''

    import flowdata
    cur = getattr(flowdata, 'DATA', '') or ''
    default = os.path.join(getattr(flowdata, 'ROOT', '') or '', 'data')
    try:
        same = os.path.normcase(os.path.abspath(cur)) == os.path.normcase(os.path.abspath(default))
    except Exception:
        same = True
    if not cur or same:
        flowdata.DATA = app_data_dir()
    try:
        import salience
        setattr(salience, 'DATA', flowdata.DATA)
    except Exception:
        pass
    return flowdata.DATA

def shots_dir():
    '''自检截图目录。

注意：运行时 __file__ 指向 _MEIPASS 临时目录（随时被删），
所以截图绝不能写在 BASE 下。

★ v1.2.6：跟随 app_home() —— 便携部署时截图也落在 D 盘，不污染 C 盘。
  仍保留 FLOWLIVE_SHOTS 环境变量作为显式覆盖（自检/比对时钉死输出位置）。
'''

    p = os.environ.get('FLOWLIVE_SHOTS') or os.path.join(app_home(), 'shots')
    os.makedirs(p, exist_ok=True)
    return p

def app_log_path():
    '''日志路径。★ v1.2.6：跟随 app_home()，便携部署时日志写 D 盘。'''

    d = os.path.join(app_home(), 'logs')
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f'app_{datetime.now():%Y%m%d}.log')

APP_ICON_NAME = 'app.ico'

def app_icon_path():
    '''定位 app.ico；找不到返回 None（调用方降级为不设图标，不抛异常）。'''

    cands = []
    if getattr(sys, 'frozen', False):
        meipass = getattr(sys, '_MEIPASS', '') or ''
        if meipass:
            cands.append(os.path.join(meipass, APP_ICON_NAME))
        try:
            cands.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), APP_ICON_NAME))
        except Exception:
            pass
    cands.append(os.path.join(BASE, APP_ICON_NAME))
    for p in cands:
        try:
            if p and os.path.exists(p):
                return p
        except Exception:
            continue

def app_icon():
    '''返回应用 QIcon。取不到文件时返回空 QIcon（Qt 会退回默认图标，不崩）。'''

    try:
        p = app_icon_path()
        if p:
            return QIcon(p)
    except Exception as e:
        log_line(f'app icon load failed: {e}')
    return QIcon()

def _set_app_user_model_id(appid='Abu.FlowLive.Native'):
    '''声明本进程的 AppUserModelID（Windows 任务栏图标归属）。

    不声明的话，任务栏会把进程并到 python.exe / 默认分组下，
    于是"设置了窗口图标却还是显示别的图标"。失败不影响使用 ——
    非 Windows 平台或受限环境直接跳过。
    '''

    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(appid)
        return True
    except Exception:
        return False

def log_line(msg):
    '''写一行运行日志。

★★ v2.0.1：主日志写不进去时**降级到备用文件名**，不再静默丢弃。

【为什么改】本版实测到一个真实场景（便携部署目录被整体替换后）：
  旧的 `app_YYYYMMDD.log` 处于"新进程无法追加"的状态 ——
  **exe** 打开它报 `PermissionError: [Errno 13]`，
  而同一个文件用普通 Python 追加却完全正常（属性也只有 ARCHIVE，
  重命名/删除都能做）。把该文件删掉后，exe 立刻就能新建并正常写入。
  也就是说：**文件本身处于一种让 frozen 程序无法写入的状态**。

【旧行为的后果有多严重】原实现是 `try: ... except Exception: pass` ——
  于是一旦命中这个状态，**整台机器的运行日志全部消失**：
  preflight、加载结果、失败原因、性能数据，一条都没有。
  排查时表现为"程序在跑，但日志是空的"，比报错更难定位
  （本轮就是靠比截图文件大小才发现的）。

【现行为】主路径失败 → 依次尝试 `app_YYYYMMDD.<n>.log`（最多 3 个）。
  宁可日志文件名字不规整，也绝不让日志消失。
  全部失败才放弃（此时已无计可施，但至少不会掩盖问题）。
'''

    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f'[{ts}] {msg}\n'
    base = app_log_path()
    for p in [base] + [base[:-4] + f'.{i}.log' for i in (1, 2, 3)]:
        try:
            with open(p, 'a', encoding='utf-8') as f:
                f.write(line)
        except Exception:
            continue
        return

THEMES = {'light': dict(bg='#ffffff', fg='#16181d', sub='#6b7280', muted='#9aa1ae', grid='#e9ecf1', card='#f7f8fb', card_alt='#eef1f6', border='#dfe3ea', hover='#eef2f8', sel_bg='#e3ebfa', header='#f3f5f9', up='#e0393e', up_soft='#fdecec', dn='#12a05c', dn_soft='#e8f7ef', accent='#2f6fe4', accent_soft='#e8f0fe', axis='#c7ccd6'), 'dark': dict(bg='#17191e', fg='#e9ecf1', sub='#a3aab6', muted='#7c838f', grid='#2a2e36', card='#1f2229', card_alt='#252932', border='#31363f', hover='#272c35', sel_bg='#2b3648', header='#22262e', up='#ff5f63', up_soft='#3a2226', dn='#3ecf8e', dn_soft='#1d3329', accent='#6f9bff', accent_soft='#232e45', axis='#434a56')}

def coloring(th):
    '''统一「涨跌取色」入口 —— 返回 th 本身（红涨绿跌，A 股约定）。

调用方拿到的 th["up"] 表示「涨」的颜色、th["dn"] 表示「跌」的颜色。
若日后要恢复方向切换，在此处按开关交换：
    out = dict(th)
    out["up"], out["dn"] = th["dn"], th["up"]
    out["up_soft"], out["dn_soft"] = th["dn_soft"], th["up_soft"]
'''

    return th

def build_qss(th):
    '''全局样式表。

    Qt 原生的 Fusion 风格相当素，这里统一给菜单栏/工具栏/标签页/表格/
    滚动条/状态栏上样式，让整体看起来更像现代桌面软件。
    ★ 只影响外观，不改任何控件行为。
    '''

    return ''.join(['\n    QMainWindow, QWidget#pageRoot { background: ', f'{th['bg']}', '; }\n    QWidget { color: ', f'{th['fg']}', '; font-family: "Microsoft YaHei", "Segoe UI", sans-serif; }\n\n    /* ---------------- 菜单栏 ---------------- */\n    QMenuBar {\n        background: ', f'{th['card']}', ';\n        border-bottom: 1px solid ', f'{th['border']}', ';\n        padding: 2px 6px;\n    }\n    QMenuBar::item { padding: 5px 11px; border-radius: 5px; background: transparent; }\n    QMenuBar::item:selected { background: ', f'{th['hover']}', '; }\n    QMenuBar::item:disabled { color: ', f'{th['muted']}', '; }\n    QMenu {\n        background: ', f'{th['bg']}', ';\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 8px;\n        padding: 5px;\n    }\n    QMenu::item { padding: 6px 26px 6px 14px; border-radius: 5px; }\n    QMenu::item:selected { background: ', f'{th['accent_soft']}', '; color: ', f'{th['accent']}', '; }\n    QMenu::item:disabled { color: ', f'{th['muted']}', '; }\n    QMenu::separator { height: 1px; background: ', f'{th['border']}', '; margin: 5px 8px; }\n\n    /* ---------------- 工具栏 ---------------- */\n    QToolBar {\n        background: ', f'{th['card']}', ';\n        border-bottom: 1px solid ', f'{th['border']}', ';\n        padding: 5px 8px;\n        spacing: 6px;\n    }\n    QToolBar QToolButton {\n        padding: 5px 13px;\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 6px;\n        background: ', f'{th['bg']}', ';\n        color: ', f'{th['fg']}', ';\n    }\n    QToolBar QToolButton:hover {\n        background: ', f'{th['accent_soft']}', ';\n        border-color: ', f'{th['accent']}', ';\n        color: ', f'{th['accent']}', ';\n    }\n    QToolBar QToolButton:pressed { background: ', f'{th['sel_bg']}', '; }\n    QToolBar QToolButton:disabled {\n        color: ', f'{th['muted']}', '; background: ', f'{th['card']}', ';\n        border-color: ', f'{th['border']}', ';\n    }\n    /* ★ 可勾选按钮的选中态（v1.1.6 补）：\n       原来只有 :hover / :pressed，**没有 :checked** —— 工具栏那个\n       「绿涨红跌」开关（checkable QAction 渲染成 QToolButton）勾上之后\n       外观毫无变化，用户无法从界面判断当前到底是哪个配色方向。\n       现在选中态用强调色实底 + 白字，与标签页选中态同一套视觉语言。 */\n    QToolBar QToolButton:checked {\n        background: ', f'{th['accent']}', ';\n        border-color: ', f'{th['accent']}', ';\n        color: #ffffff;\n        font-weight: 600;\n    }\n    QToolBar QToolButton:checked:hover {\n        background: ', f'{th['accent']}', ';\n        border-color: ', f'{th['accent']}', ';\n        color: #ffffff;\n    }\n\n    /* ---------------- 下拉框（回看日期）---------------- */\n    /* ★ v1.1.6 补：此前 QComboBox 完全没样式，用的是 Fusion 默认外观，\n       在自定义主题里显得"外来户"——边框、圆角、内边距都与旁边的\n       工具按钮与卡片对不上。 */\n    QComboBox {\n        background: ', f'{th['bg']}', ';\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 6px;\n        padding: 4px 9px;\n        min-height: 20px;\n        color: ', f'{th['fg']}', ';\n    }\n    QComboBox:hover { border-color: ', f'{th['accent']}', '; }\n    QComboBox:focus { border-color: ', f'{th['accent']}', '; }\n    QComboBox:disabled {\n        color: ', f'{th['muted']}', '; background: ', f'{th['card']}', ';\n        border-color: ', f'{th['border']}', ';\n    }\n    QComboBox::drop-down {\n        subcontrol-origin: padding;\n        subcontrol-position: center right;\n        width: 20px;\n        border: none;\n        background: transparent;\n    }\n    QComboBox::down-arrow {\n        /* 纯 CSS 画三角，避免依赖图标资源（打包后图标路径易丢） */\n        width: 0; height: 0;\n        border-left: 4px solid transparent;\n        border-right: 4px solid transparent;\n        border-top: 5px solid ', f'{th['sub']}', ';\n        margin-right: 6px;\n    }\n    QComboBox::down-arrow:disabled { border-top-color: ', f'{th['muted']}', '; }\n    QComboBox QAbstractItemView {\n        background: ', f'{th['bg']}', ';\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 6px;\n        padding: 4px;\n        outline: none;\n        selection-background-color: ', f'{th['accent_soft']}', ';\n        selection-color: ', f'{th['accent']}', ';\n    }\n\n    /* ---------------- 复选框（菜单里的开关）---------------- */\n    QCheckBox { color: ', f'{th['fg']}', '; spacing: 7px; padding: 3px 2px; }\n    QCheckBox::indicator {\n        width: 15px; height: 15px;\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 4px;\n        background: ', f'{th['bg']}', ';\n    }\n    QCheckBox::indicator:hover { border-color: ', f'{th['accent']}', '; }\n    /* 选中态用"底色填充"表达，不引图标资源 */\n    QCheckBox::indicator:checked {\n        background: ', f'{th['accent']}', ';\n        border-color: ', f'{th['accent']}', ';\n    }\n    QCheckBox::indicator:disabled {\n        background: ', f'{th['card']}', '; border-color: ', f'{th['border']}', ';\n    }\n\n    /* ---------------- 焦点可见性（键盘导航）---------------- */\n    /* ★ v1.1.6 补：此前全局没有 :focus 样式，用 Tab 键走一遍界面\n       完全看不出焦点落在哪个控件上（纯鼠标用户不受影响，\n       但这是可访问性的硬缺口）。\n       这里只给"需要键盘操作"的控件加焦点环，避免给每个 QLabel\n       也描边导致界面花掉。 */\n    QPushButton:focus, QToolButton:focus, QComboBox:focus,\n    QTableWidget:focus, QTextBrowser:focus {\n        border: 1px solid ', f'{th['accent']}', ';\n    }\n    QTableWidget:focus { outline: none; }\n\n    /* ---------------- 标签页 ---------------- */\n    QTabWidget::pane {\n        border: none;\n        background: ', f'{th['bg']}', ';\n    }\n    QTabBar { qproperty-drawBase: 0; }\n    QTabBar::tab {\n        background: transparent;\n        color: ', f'{th['sub']}', ';\n        padding: 8px 17px;\n        margin: 5px 3px 0 0;\n        border-radius: 7px;\n        font-size: 12.5px;\n    }\n    QTabBar::tab:hover { background: ', f'{th['hover']}', '; color: ', f'{th['fg']}', '; }\n    QTabBar::tab:selected {\n        background: ', f'{th['accent']}', ';\n        color: #ffffff;\n        font-weight: 600;\n    }\n\n    /* ---------------- 卡片容器 ---------------- */\n    QFrame#card {\n        background: ', f'{th['bg']}', ';\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 10px;\n    }\n    QFrame#kpi {\n        background: ', f'{th['card']}', ';\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 10px;\n    }\n    QLabel#cardTitle {\n        color: ', f'{th['fg']}', ';\n        font-size: 12.5px;\n        font-weight: 600;\n        padding: 0px;\n    }\n    QLabel#cardHint { color: ', f'{th['muted']}', '; font-size: 11px; }\n    QLabel#sectionTitle {\n        color: ', f'{th['fg']}', ';\n        font-size: 13px;\n        font-weight: 700;\n    }\n    QLabel#kpiTitle { color: ', f'{th['sub']}', '; font-size: 11.5px; }\n    QLabel#kpiValue { font-size: 21px; font-weight: 700; }\n    QLabel#kpiSub { color: ', f'{th['muted']}', '; font-size: 10.5px; }\n\n    /* ---------------- 表格 ---------------- */\n    QTableWidget {\n        background: ', f'{th['bg']}', ';\n        alternate-background-color: ', f'{th['card']}', ';\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 8px;\n        gridline-color: transparent;\n        selection-background-color: ', f'{th['sel_bg']}', ';\n        selection-color: ', f'{th['fg']}', ';\n        outline: none;\n    }\n    QTableWidget::item { padding: 3px 7px; border: none; }\n    QTableWidget::item:selected { background: ', f'{th['sel_bg']}', '; color: ', f'{th['fg']}', '; }\n    QHeaderView { background: transparent; }\n    QHeaderView::section {\n        background: ', f'{th['header']}', ';\n        color: ', f'{th['sub']}', ';\n        padding: 5px 7px;\n        border: none;\n        border-bottom: 1px solid ', f'{th['border']}', ';\n        font-weight: 600;\n        font-size: 11.5px;\n    }\n    QHeaderView::section:first { border-top-left-radius: 7px; }\n    QHeaderView::section:last { border-top-right-radius: 7px; }\n    QTableCornerButton::section { background: ', f'{th['header']}', '; border: none; }\n    /* ★ 行悬浮反馈（v1.1.6 补）：30 行的榜单表，鼠标划过时没有高亮，\n       很容易看串行。选中态已由 selection-background-color 处理，\n       这里补 hover —— 比选中态更浅一档，两者叠加不冲突。 */\n    QTableWidget::item:hover { background: ', f'{th['hover']}', '; }\n\n    /* ---------------- 滚动条 ---------------- */\n    QScrollBar:vertical {\n        background: transparent; width: 11px; margin: 2px;\n    }\n    QScrollBar::handle:vertical {\n        background: ', f'{th['axis']}', '; border-radius: 5px; min-height: 32px;\n    }\n    QScrollBar::handle:vertical:hover { background: ', f'{th['sub']}', '; }\n    QScrollBar:horizontal {\n        background: transparent; height: 11px; margin: 2px;\n    }\n    QScrollBar::handle:horizontal {\n        background: ', f'{th['axis']}', '; border-radius: 5px; min-width: 32px;\n    }\n    QScrollBar::handle:horizontal:hover { background: ', f'{th['sub']}', '; }\n    QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }\n    QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }\n\n    /* ---------------- 状态栏 ---------------- */\n    QStatusBar {\n        background: ', f'{th['card']}', ';\n        border-top: 1px solid ', f'{th['border']}', ';\n        color: ', f'{th['sub']}', ';\n        padding: 3px 8px;\n        /* ★ 固定最小高度（v1.1.6 补）：进度条显示/隐藏会改变状态栏的\n           内容高度，导致整个窗口内容区上下抖动 2~3px。\n           钉死高度后，加载开始/结束时布局不再跳。 */\n        min-height: 18px;\n    }\n    QStatusBar::item { border: none; }\n    QProgressBar {\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 5px;\n        background: ', f'{th['bg']}', ';\n        height: 9px;\n        text-align: center;\n        color: transparent;\n    }\n    QProgressBar::chunk { background: ', f'{th['accent']}', '; border-radius: 4px; }\n\n    /* ---------------- 其他 ---------------- */\n    QTextBrowser {\n        background: ', f'{th['bg']}', ';\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 8px;\n        padding: 10px;\n    }\n    QSplitter::handle { background: ', f'{th['grid']}', '; }\n    QMessageBox { background: ', f'{th['card']}', '; }\n    QToolTip {\n        background: ', f'{th['card_alt']}', ';\n        color: ', f'{th['fg']}', ';\n        border: 1px solid ', f'{th['border']}', ';\n        border-radius: 6px;\n        padding: 4px 7px;\n    }\n    '])

def _pretty_date(tag):
    '''"20260919" -> "2026-09-19"；非日期格式原样返回。'''

    s = str(tag or '')
    if len(s) == 8 and s.isdigit():
        return f'{s[:4]}-{s[4:6]}-{s[6:]}'
    return s

def _env_render_all():
    '''首屏是否强制绘制**全部**图表（诊断开关）。

★ v2.0.1：默认关（按页延迟绘制，首屏最快，见 CHART_PAGE 注释）。
  设环境变量 FLOWLIVE_RENDER_ALL=1 → 恢复"一次性全画"的旧行为。

保留这个开关的用途有两个，都不是"给用户用的"：
  · A/B 对照测量（首屏到底省了多少，必须能一键切回旧行为才量得准）；
  · 排查"某页的图没出来"时，用它排除"延迟绘制没触发"这一种可能。
'''

    return str(os.environ.get('FLOWLIVE_RENDER_ALL', '')).strip() == '1'

def _fnum(x, default=0.0):
    '''安全的 float()：解析失败返回默认值而不是抛异常。'''

    try:
        return float(x)
    except (TypeError, ValueError):
        return default

class Worker(QThread):
    '''所有网络与计算都在这里做，绝不阻塞 UI 线程'''

    progress = Signal(str)
    done = Signal(dict)
    failed = Signal(str)
    early = Signal(dict)
    def __init__(self, tag=None, force=False, local_only=False, incremental=False):
        super().__init__()
        self.tag = tag or datetime.now().strftime('%Y%m%d')
        self.force = force
        self.local_only = local_only
        self.incremental = incremental
        self._cal_days, self._cal_approx = [], False

    def _archive_by_data_date(self, data_dir):
        '''把刚抓到的面板按**真实数据日期**归档（v1.1.0 行为，v1.2.3 抽成方法）。

        周末/节假日抓取时，接口返回的是前一交易日的数据，
        文件必须归到那一天名下 —— 否则存储里会多出「周六」这种
        非交易日面板，污染 30 日窗口与回看列表。
        '''

        try:
            with open(os.path.join(data_dir, f'panel_{self.tag}.json'), encoding='utf-8') as fmeta:
                dd = (json.load(fmeta).get('data_date') or '').strip()
            if dd:
                if dd != self.tag:
                    if len(dd) == 8:
                        for ext in ('npy', 'json'):
                            os.replace(os.path.join(data_dir, f'panel_{self.tag}.{ext}'), os.path.join(data_dir, f'panel_{dd}.{ext}'))
                        idx_src = os.path.join(data_dir, f'index_{self.tag}.json')
                        if os.path.exists(idx_src):
                            os.replace(idx_src, os.path.join(data_dir, f'index_{dd}.json'))
                        iall_src = os.path.join(data_dir, f'index_all_{self.tag}.json')
                        if os.path.exists(iall_src):
                            os.replace(iall_src, os.path.join(data_dir, f'index_all_{dd}.json'))
                        log_line(f'data date is {dd}, archived under it (fetched on {self.tag})')
                        self.tag = dd
                        return
                    return
                return
        except Exception as e:
            log_line(f'data_date archive skipped: {e}')

    def _panel_age_sec(self, data_dir):
        '''本地面板距现在多少秒（按文件 mtime）。取不到返回 None。'''

        try:
            p = os.path.join(data_dir, f'panel_{self.tag}.npy')
            return max(0.0, time.time() - os.path.getmtime(p))
        except Exception:
            return

    def _panel_gap_min(self, data_dir):
        '''本地面板**时间轴**落后当前几分钟。取不到返回 None。

★★ 与 _panel_age_sec 的区别（v1.2.4 关键）：
  `_panel_age_sec` 看的是**文件 mtime**，回答"这个文件多久没写了"；
  本方法看的是**面板最后一分钟距现在几格**，回答"数据本身落后多少"。
  两者会在同一个场景下给出相反答案：程序开着不关、自动刷新每 30 秒
  都在写文件（mtime 永远新鲜），但若数据源那几分钟恰好没返回新分钟，
  mtime 是新的、时间轴却停在原地 —— 此时该补数据，而不是"文件很新就别管"。
  反过来，午休/盘后 mtime 会一直变旧，但时间轴并没有"落后"
  （休市本就无新数据）—— 故缺口口径里把休市时段夹到边界
  （见 flowdata.spot_gap_minutes）。
'''

        try:
            import flowdata
            p = os.path.join(data_dir, f'panel_{self.tag}.json')
            with open(p, encoding='utf-8') as f:
                times = json.load(f).get('times') or []
        except Exception:
            return
        return flowdata.spot_gap_minutes(times)

    @staticmethod
    def _latest_local_panel(data_dir):
        '''本地已有的最新一个**交易日**面板 tag（YYYYMMDD）；没有则 None。

★★ v2.0.2 新增。用途：今天抓不到数据时，把本地最近一天摆出来 ——
  这是"断网也该能看到上周五/这周一"的落点。
只认 panel_YYYYMMDD.npy 这种严格日期名；panel_today.* 这类
历史命名不参与（它们由 _migrate_legacy_cache 处理）。
'''

        best = None
        try:
            for f in os.listdir(data_dir):
                if not (f.startswith('panel_') and f.endswith('.npy')):
                    continue
                tag = f[len('panel_'):-len('.npy')]
                if len(tag) != 8 or not tag.isdigit():
                    continue
                if best is None or tag > best:
                    best = tag
        except Exception:
            return
        return best

    def _plan_fetch(self, data_dir, panel_path):
        '''决定本次刷新走哪条通道 —— 返回 `(plan, why)`。

plan ∈ {"full", "spot", "cache"}：
  full  → 全量重抓（约 1000 次请求 / 2~10 秒）
  spot  → 批量快照增量刷新（5~6 次请求 / 约 0.35 秒）
  cache → 直接读本地已有的面板文件（不联网）

★★ v2.0.1：把这段判定从 run() 里抽出来单独成方法，因为它现在是
  "点刷新就能看到最新"这个用户承诺的**唯一实现点**，必须能被
  单独测试（见 tools/verify_v201.py 的问题二断言）。
  原先它散在 if/elif/else 三个分支里，既测不了、也看不出全貌。

判定顺序（自上而下，命中即止）：
  ① 没有底表            → full（增量只能续在已有面板尾部）
  ② force               → full（内部"重建"语义；界面入口已移除）
  ③ 非交易时段          → cache（盘中无新数据，白抓一次没意义）
  ④ 缓存刚更新过(<3s)   → cache（吸收连点，避免重复请求）
  ⑤ 时间轴缺口 > 阈值   → full（增量补不回中间断掉的分钟）
  ⑥ 其余                → spot（取最新）
'''

        try:
            import flowdata
        except Exception:
            flowdata = None
        if not os.path.exists(panel_path):
            fb = self._latest_local_panel(data_dir)
            if fb and fb != self.tag and not self._in_trading_hours():
                return 'local', f'今天无数据，复用本地最近数据 {fb}'
            return ('full', '无本地底表（首次建表）')
        if self.force:
            return ('full', 'force 指定全量重建')
        if not self._in_trading_hours():
            return ('cache', '非交易时段，读本地数据')
        age = self._panel_age_sec(data_dir)
        if age is not None and age < REFRESH_MIN_GAP_SEC:
            return 'cache', f'缓存 {age:.1f}s 前刚更新'
        gap = self._panel_gap_min(data_dir)
        limit = getattr(flowdata, 'SPOT_MAX_GAP_MIN', 6) if flowdata else 6
        if gap is not None and gap > limit:
            return 'full', f'时间轴缺口 {gap} 分钟'
        return ('spot', '增量刷新取最新')

    @staticmethod
    def _in_trading_hours():
        '''是否处于 A 股交易时段（含集合竞价与收盘缓冲）。'''

        now = datetime.now()
        if now.weekday() >= 5:
            return False
        hm = now.hour * 100 + now.minute
        return 915 <= hm <= 1505

    def _migrate_legacy_cache(self, data_dir):
        '''把旧版固定名缓存（panel_today.*）迁移为今天的日期名，仅限今天抓的。'''

        p = os.path.join(data_dir, f'panel_{self.tag}.npy')
        if os.path.exists(p):
            return
        legacy_npy = os.path.join(data_dir, 'panel_today.npy')
        if not os.path.exists(legacy_npy):
            return
        try:
            same_day = datetime.fromtimestamp(os.path.getmtime(legacy_npy)).date() == datetime.now().date()
        except Exception:
            same_day = False
        if not same_day:
            return
        for a, b in (legacy_npy, p), (os.path.join(data_dir, 'panel_today.json'), os.path.join(data_dir, f'panel_{self.tag}.json')), (os.path.join(data_dir, 'index_today.json'), os.path.join(data_dir, f'index_{self.tag}.json')):
            if os.path.exists(a):
                try:
                    os.replace(a, b)
                except Exception:
                    continue

    @staticmethod
    def _purge_old_cache(data_dir, keep_days=10):
        '''删除 keep_days 天前的旧日缓存（每天约 2~3 MB，不清理会无限累积）。'''

        try:
            cutoff = time.time() - keep_days * 86400
            for f in os.listdir(data_dir):
                if not f.startswith(('panel_', 'index_')):
                    continue
                if f.endswith(('.npy', '.json')):
                    fp = os.path.join(data_dir, f)
                    try:
                        if os.path.getmtime(fp) < cutoff:
                            os.remove(fp)
                    except Exception:
                        pass
                    continue
        except Exception:
            return

    def _gather(self, data_dir, grow_pool=True):
        '''从当前面板文件构建整套界面 payload（v2.0.3 自 run() 抽出）。

抽出来的原因：两段式首屏需要**同一套构建逻辑跑两遍** ——
  · 先行版（全量补抓开始前）：grow_pool=False，读现有面板出图；
  · 最终版（补抓完成后）：grow_pool=True，正常生长榜单池。
只把「特征计算 → 榜单 → 事件 → 时间轴 → 叙述」整条纯计算链放这里；
网络抓取与缓存维护仍留在 run()（它们只该发生一次）。

grow_pool=False 时榜单池**只读不写**：pool.update()/flush() 都不调，
否则 early/final 两轮会把 rounds 虚增一轮、is_new 高亮被提前消耗。
'''

        import salience
        import flowdata
        self.progress.emit('计算特征与辨识度…')
        F = salience.build_features(self.tag)
        last = len(F.times) - 1
        out = {'F': F, 'last': last, 'times': list(F.times), 'date_tag': self.tag, 'view_mode': 'history' if self.local_only else 'live'}
        try:
            import store
            out['source'] = store.panel_source(self.tag, data_dir) or 'live'
        except Exception:
            out['source'] = 'live'
        out['calendar_days'] = self._cal_days
        out['calendar_approx'] = self._cal_approx
        try:
            out['index_all'] = flowdata.load_index_all(self.tag)
        except Exception:
            out['index_all'] = []
        self.progress.emit('生成榜单…')
        out['board'] = salience.score_table(F, last, topn=30)
        out['board_out'] = salience.score_table(F, last, topn=30, direction='out')
        try:
            import watchlist as _wl
            pool = _wl.Pool(self.tag, data_dir)
            n_new = 0
            if self.local_only:
                out['pool_note'] = '历史日 · 读取当日收盘快照' if pool.rows else '历史日 · 当日无榜单存档'
            elif not grow_pool:
                out['pool_note'] = '正在补齐缺失分钟，榜单稍后更新…'
            else:
                self.progress.emit(f'更新实时榜单（{'开盘入榜' if not pool.rows else '检测异动'}）…')
                n_new, n_all = pool.update(F, last, salience_mod=salience, top_n=WATCH_TOP_N, kind='concept')
                out['pool_note'] = f'本轮新增 {n_new} 个 · 累计 {n_all} 个（第 {pool.rounds} 轮）'
                log_line(f'watchlist {self.tag}: +{n_new} -> {n_all} round={pool.rounds}')
            out['watch'] = pool.view()
            out['watch_stats'] = pool.stats()
            out['watch_rounds'] = pool.rounds
            out['watch_updated'] = pool.updated
            out['watch_new_n'] = int(n_new) if not self.local_only else 0
            if not self.local_only:
                if grow_pool:
                    pool.flush()
            out['watch_base_in'] = salience.score_table(F, last, topn=WATCH_BASE_N, kind='concept', direction='in')
            out['watch_base_out'] = salience.score_table(F, last, topn=WATCH_BASE_N, kind='concept', direction='out')
            out['watch_d5_in'] = salience.velocity_table(F, last, topn=WATCH_BASE_N, kind='concept', direction='in')
            out['watch_d5_out'] = salience.velocity_table(F, last, topn=WATCH_BASE_N, kind='concept', direction='out')
            out['radar_in'] = salience.anomaly_radar(F, last, topn=RADAR_N, direction='in')
            out['radar_out'] = salience.anomaly_radar(F, last, topn=RADAR_N, direction='out')
        except Exception as e:
            out['watch'] = []
            out['watch_stats'] = (0, 0, 0, 0)
            out['watch_err'] = f'{type(e).__name__}: {e}'
            log_line(f'watchlist failed: {e}')
        out['industry'] = salience.industry_overview(F, last, topn=31)
        try:
            out['spot_leaders'] = flowdata.load_spot_leaders(self.tag)
        except Exception as e:
            out['spot_leaders'] = {}
            log_line(f'spot leaders load skipped: {e}')
        self.progress.emit('汇总全市场资金…')
        try:
            out['market'] = _market_stats(F, salience, last)
        except Exception as e:
            out['market'] = {}
            out['market_err'] = str(e)
        self.progress.emit('检测事件…')
        out['events'] = _event_stream(F, salience)
        self.progress.emit('聚合题材簇…')
        try:
            th = salience.cluster_themes(F, last, topn=8)
            out['themes'] = th
            out['n_theme_in'] = sum((1 for c in th if float(c.get('total_yi', 0) or 0) > 0))
            out['n_theme_out'] = len(th) - out['n_theme_in']
        except Exception as e:
            out['themes'] = []
            out['themes_err'] = str(e)
        self.progress.emit('生成时间轴…')
        out['timeline'] = salience.timeline_summary(F)
        self.progress.emit('计算主角更替与阶段对比…')
        out['leaders'] = _leader_timeline(F, salience)
        out['stages'] = _stage_snapshot(F, salience)
        self.progress.emit('生成文字叙述…')
        try:
            out['narrate'] = salience.narrate(F, last)
        except Exception:
            out['narrate'] = ''
        try:
            out['session'] = salience.session_report(F)
        except Exception:
            out['session'] = ''
        out['n_sectors'] = len(F.codes)
        out['n_minutes'] = len(F.times)
        return out

    def run(self):
        try:
            ensure_mpl()
            import numpy as np
            import salience
            import flowdata
            ensure_user_data_dir()
            data_dir = flowdata.DATA
            p = os.path.join(data_dir, f'panel_{self.tag}.npy')
            if self.local_only:
                if not os.path.exists(p):
                    raise RuntimeError(f'{self.tag} 的本地数据不存在：可能尚未补全，或已被 30 日窗口自动清理。')
                self.progress.emit('读取本地历史数据…')
            else:
                self._migrate_legacy_cache(data_dir)
            try:
                import tradecal
                import store
                days, approx = tradecal.get_trading_days(refresh=self._in_trading_hours())
                self._cal_days, self._cal_approx = days, approx
                cal = tradecal.last_trusted()
                if approx:
                    log_line('calendar approx (weekday fallback); purge skipped')
            except Exception as e:
                log_line(f'calendar/purge skipped: {e}')
        except Exception as e:
            self.failed.emit(f'{type(e).__name__}: {e}\n{traceback.format_exc()[-600:]}')
            return
        # ★ v7.0.1 修复：_gather 原来在 try 之外。前置步骤失败（如今日面板
        #   不存在）时只发 failed 不返回，线程仍会继续跑 _gather，最终在后台
        #   抛未捕获异常；界面永远停在「计算特征与辨识度…」。现在失败即返回，
        #   并把 _gather 也纳入捕获，保证 failed/done 必有一个到达界面。
        try:
            out = self._gather(data_dir, grow_pool=True)
        except Exception as e:
            self.failed.emit(f'{type(e).__name__}: {e}\n{traceback.format_exc()[-600:]}')
            return
        self.done.emit(out)


class OpenSnapWorker(QThread):
    '''定点快照采集线程（v2.0.4；v7.0.0 起仅供「个股异动」页）。

    抓一个节点的全市场快照（~70 页请求 / 6 并发 / 实测 2~4 秒），
    网络密集，与 LeaderWorker 同理必须独立线程。
    done(key, tag, node) 由 MainWindow 落盘并刷新两页。
    '''

    progress = Signal(str)
    done = Signal(str, str, dict)
    failed = Signal(str, str)
    def __init__(self, minutes, key, tag):
        super().__init__()
        self.minutes = minutes
        self.key = key
        self.tag = tag

    def run(self):
        try:
            import opensnap
            node = opensnap.capture_node(self.minutes)
            if not (node.get('sectors') or node.get('stocks')):
                self.failed.emit(self.key, '快照为空（接口无响应或被限流）')
                return
            self.done.emit(self.key, self.tag, node)
            return
        except Exception as e:
            self.failed.emit(self.key, f'{type(e).__name__}: {e}')


class LeaderWorker(QThread):
    '''龙头领先反应分析（v1.1.5）：抓成分股 + 个股分钟资金流 → 打分。

单独线程的原因同 BackfillWorker：这是**网络密集**任务
（每板块 8~16 只候选 × 多个板块，即使限速也要十几秒），
绝不能卡住界面；关窗时也需要被 closeEvent 正确等待。

★ 只在**实盘日**有意义：个股分钟资金流接口同样只服务最近交易日，
  历史合成日的分钟曲线本就是合成的，拿它算"龙头谁先动手"没有意义。
  所以调用方只在 source == "live" 且未回看时触发。
'''

    progress = Signal(str)
    done = Signal(list)
    failed = Signal(str)
    def __init__(self, payload):
        super().__init__()
        self.payload = payload

    def run(self):
        try:
            import flowdata
            import leader
            ensure_user_data_dir()
            p = self.payload
            rows = leader.analyze_boards(p['times'], p['codes'], p['names'], p['V'], p['boards'], on_progress=self.progress.emit)
            self.done.emit(rows)
            return
        except Exception as e:
            self.failed.emit(f'{type(e).__name__}: {e}\n{traceback.format_exc()[-400:]}')


class BackfillWorker(QThread):
    '''历史数据补全（v1.1.0）：日级真实总额 + 分钟形态合成。

    与 Worker 分离的原因：补全是分钟级耗时的后台任务（约 1000 个板块的
    日级数据 + 限流退避），绝不能阻塞实盘加载；且补全中途关窗也要能
    被 closeEvent 正确等待。
    '''

    progress = Signal(str)
    done = Signal(dict)
    failed = Signal(str)
    def __init__(self, days):
        super().__init__()
        self.days = list(days)

    def run(self):
        try:
            import flowdata
            import backfill
            ensure_user_data_dir()
            stats = backfill.run_backfill(self.days, data_dir=flowdata.DATA, on_progress=self.progress.emit)
            self.done.emit(stats)
            return
        except Exception as e:
            self.failed.emit(f'{type(e).__name__}: {e}\n{traceback.format_exc()[-400:]}')


def _event_stream(F, salience, step=3, per_slot=2, top_n=140):
    '''全天事件流 —— 「实时事件」页的取数来源。

★ 为什么不用 salience.detect_events(F, last)：
  那是「只看收盘那一刻」的事件快照，实测全天只剩 4 条（且全是排名跃迁），
  表格下面空出 60% 的高度。
★ 为什么不用 salience.timeline_summary：
  它每个时点只保留 strength 最大的 1 条，79 条里 56 条是
  「排名跃迁」，信息太单一。
  这里扫描全天、每个时点最多保留 per_slot 条（按强度取），
  既填满了表格，事件类型也丰富得多。

★★ v2.0.1：排序口径改为「时间**降序**（晚→早）」。
  用户明确要求：「将实时事件模块排序改为从晚到早（如 9:50 采集的事件
  显示在 10:20 采集的事件下方）」。

  改动要点（不只是把 sort 取反，否则会丢掉全天的时序覆盖）：
    · 排序键：`(时间降序, 强度降序)` 两层。同一时刻内仍然是"越劲爆越靠前"，
      所以读取顺序是"先看最新、再看最新的哪件最要紧"。
    · 数量控制：**原先按强度取前 60 条**，直接配合降序会得到
      "强度前 60 名里再按时间倒着排"—— 早盘的强事件被挤出榜单，
      用户往前滚动时会发现早上那块凭空消失了。
      现在改为**按密度控制**：每个时点最多 per_slot 条，
      于是全天每个时段都在表里、条数上限只作安全阀。
      实测全天约 75~95 条，表格一屏滚得完，又不至于单调。
    · 时间解析失败的行（脏数据）沉底，不会被当成"最早的"挤到最上面。
'''

    out = []
    T = len(F.times)
    win = getattr(salience, 'VEL_WIN', 3)
    tk = getattr(salience, 'time_key', None)
    for i in range(win, T, step):
        try:
            evs = salience.detect_events(F, i)
        except Exception:
            continue
        picked = [e for e in evs if isinstance(e, dict)]
        picked.sort(key=(lambda e: -float(e.get('strength', 0) or 0)))
        chosen, seen_t = [], set()
        for e in picked:
            t = e.get('type')
            if t in seen_t:
                continue
            chosen.append(e)
            seen_t.add(t)
            if len(chosen) >= max(1, per_slot):
                break
        if not chosen and picked:
            chosen = picked[:1]
        for e in chosen:
            out.append({'time': F.times[i], 'idx': i, **e})
    def _k(r):
        '''时间降序（晚→早）→ 同刻强度降序 → 行序降序（稳定全序）。'''

        t = tk(r.get('time')) if callable(tk) else None
        s = -float(r.get('strength', 0) or 0)
        ix = -int(r.get('idx', 0) or 0)
        if t is None:
            return 1, 0, ix, s
        return 0, -t, ix, s

    out.sort(key=_k)
    return out[:top_n]

def _fan_pick(ranked, total, dynamic=None):
    '''为「主力资金累积曲线」选线 —— 兼顾**体量**与**当下动向**。

★★ v2.0.1 新增（问题九：「优化选择算法，确保能清楚展示主力动向与情绪动向」）。

【原来怎么选】`ins[:10]` —— 单纯按当日累计净额取前 10。
  问题在于累计净额是**存量**指标：最强的那几个上午就定型了。
  收盘时图上十条线里常有三四条"上午冲高、之后横着不动" ——
  它们能回答"今天谁最强"，但完全看不出"**现在**钱在往哪流"。
  而用户要的"主力动向 / 情绪动向"恰恰是后者。

【现在怎么选】每个方向 k 条 = 体量线 + 动向线：
  · 体量线（k − dynamic 条）：按累计净额取 —— 回答"谁在维持强势"；
  · 动向线（dynamic 条）：按 |近 5 分钟增量| 取、且**与体量线不重复** ——
    回答"刚刚谁开始动"。
  不重复是关键：重复选等于白白少一条线、图上少一档信息。
  实测同一天里两类名单经常完全不重叠（收盘时点：累计榜是"华为概念/央国企改革"
  这类老面孔，5 分钟榜是另一批），合并后图上才同时有"存量"和"增量"两种形状。

【为什么不做加权综合分（如 0.5×体量 + 0.5×速度）】
  综合分看着更"科学"，但选出来的线**无法解释** ——
  看图的人会问"这条线凭什么在图里"。分成明确两类之后，
  一眼就能区分"这几条是体量龙头、那几条是新动向"，信息分层比混在一起更有用。

`ranked` 需已按方向排好序（流入按净额降序、流出按升序）；
每项需含 `code`、`d5`（近 5 分钟增量）。
'''

    k = max(2, int(total) // 2)
    dyn = max(1, int(dynamic)) if dynamic is not None else max(2, k * 3 // 10)
    dyn = min(dyn, k - 1)
    base = list(ranked[:k - dyn])
    taken = {r.get('code') for r in base}
    pool = [r for r in ranked if r.get('code') not in taken]
    pool.sort(key=(lambda r: -abs(_fnum(r.get('d5'), 0.0))))
    return base + pool[:dyn]

def _market_stats(F, salience, i):
    '''全市场资金汇总 —— 总览 KPI 与流入/流出对比图的取数入口。

返回字段：
  n_in / n_out        净流入 / 净流出的板块个数
  sum_in / sum_out    流入合计 / 流出合计（亿）
  net_total           全市场净额（亿）＝ sum_in + sum_out
  top_in / top_out    最强流入 / 最强流出（含名称与金额），供 KPI 卡用
  in_list / out_list  资金曲线用的选线（含分钟序列与 5 分钟增量）
  index_pct           上证指数当日涨跌幅 %
'''

    import numpy as np
    vals = np.asarray(F.V[i], dtype=float)
    mask = np.asarray(F.concept_mask, dtype=bool)
    idxs = np.where(mask)[0]
    if len(idxs) == 0:
        idxs = np.arange(len(vals))
    d5row = np.asarray(F.dV5[i], dtype=float)
    rows = []
    for j in idxs:
        code = F.codes[j]
        series = [float(x) for x in F.V[:, j]]
        rows.append({'code': code, 'name': F.names.get(code, code), 'kind': F.kinds.get(code, ''), 'net': float(vals[j]), 'd5': float(d5row[j]) if j < len(d5row) else 0.0, 'series': series})
    ins = sorted([r for r in rows if r['net'] > 0], key=(lambda r: -r['net']))
    outs = sorted([r for r in rows if r['net'] < 0], key=(lambda r: r['net']))
    sum_in = sum((r['net'] for r in ins))
    sum_out = sum((r['net'] for r in outs))
    index_pct = None
    try:
        if F.index:
            p = min(len(F.index) - 1, i)
            base = float(F.index[0][1])
            cur = float(F.index[p][1])
            if base:
                index_pct = (cur - base) / base * 100
    except Exception:
        index_pct = None
    return {'n_in': len(ins), 'n_out': len(outs), 'sum_in': round(sum_in, 2), 'sum_out': round(sum_out, 2), 'net_total': round(sum_in + sum_out, 2), 'top_in': ins[:10], 'top_out': outs[:10], 'in_list': _fan_pick(ins, FAN_TOP_N), 'out_list': _fan_pick(outs, FAN_TOP_N), 'index_pct': index_pct, 'n_total': len(rows)}

def _leader_timeline(F, salience, rows=16):
    '''每个时间片取辨识度前三，构成「主角更替」序列。

★ 取样必须**均匀覆盖全天**，不能顺次取到上限就停。
  旧实现是 `for i in range(5, T, 6)`，配合 rows=12 的上限，
  取满 12 行就 break —— 12 行 × 6 分钟只够到 10:42，
  于是「主角更替」的时间永远停在十点多。这是本次修的根因。
  现在改成在 [开盘后 5 分钟, 收盘] 区间上**等距**取样 rows 个点，
  最后一个点必定落在收盘时刻，全天都被覆盖到。
'''

    T = len(F.times)
    if T < 3:
        return []
    start = min(5, T - 1)
    if rows <= 1:
        idxs = [T - 1]
    else:
        span = T - 1 - start
        idxs = sorted({start + round(span * k / (rows - 1)) for k in range(rows)})
    out = []
    for i in idxs:
        top = salience.score_table(F, i, topn=3)
        if len(top) < 3:
            continue
        out.append({'time': F.times[i], 'top': [{'name': r['name'], 'net': r['net_yi']} for r in top[:3]]})
    return out

STAGE_MARKS = ['09:45', '10:30', '11:30', '13:30', '14:15', '15:00']

def _stage_snapshot(F, salience, marks=None, k=6):
    '''一天切六个时点，每格给出该时点的**流入 Top k + 流出 Top k**。

★ 旧实现每格只取单边 top8（全是流入），而且画图时只有文字没有量柱，
  一条 8 行的文字塞进半屏高的格子里 —— 既看不到流出，也留下大片空白。
  现在补成双向 + 带量柱，格子自然被填满。
'''

    marks = marks or STAGE_MARKS
    out = []
    for m in marks:
        if m not in F.times:
            continue
        i = F.times.index(m)
        r_in = salience.score_table(F, i, topn=k)
        r_out = salience.score_table(F, i, topn=k, direction='out')
        out.append({'time': m, 'rows': [{'name': r['name'], 'net': r['net_yi']} for r in r_in], 'outs': [{'name': r['name'], 'net': r['net_yi']} for r in r_out]})
    return out

_CHART_CLASS_NAMES = ('MplCanvas', 'FanChart', 'IndexChart', 'ThemeBoard', 'LeaderGrid', 'StageGrid', 'FlowBarChart')

def _define_chart_classes():
    '''定义全部 matplotlib 图表类并返回（仅供 ensure_mpl() 调用）。'''

    class MplCanvas(FigureCanvasQTAgg):
        def __init__(self, h=3.6, w=8.0):
            self.fig = Figure(figsize=(w, h), dpi=100, facecolor=THEMES['light']['bg'])
            super().__init__(self.fig)
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            self.th = coloring(THEMES['light'])

        def apply_theme(self, th):
            '''切换配色。

★ v1.2.2：悬停竖线也必须跟着换色。
  它的颜色是在**创建那一刻**从 self.th["accent"] 固化的，
  切到深色主题后仍留着浅色主题的蓝（实测 #2f6fe4 不变，
  而 dark 主题的 accent 是 #6f9bff）—— 深色底上一条暗蓝竖线几乎看不见。
  这里统一补一次重新着色（只有 FanChart 有竖线，用 getattr 兜底）。
'''

            self.th = th
            self.fig.set_facecolor(th['bg'])
            vl = getattr(self, '_vline', None)
            if vl is not None:
                try:
                    vl.set_color(th['accent'])
                except Exception:
                    pass
            self.draw()

        def _style(self, ax):
            th = self.th
            ax.set_facecolor(th['bg'])
            for s in ('top', 'right'):
                ax.spines[s].set_visible(False)
            for s in ('left', 'bottom'):
                ax.spines[s].set_color(th.get('axis', th['grid']))
            ax.tick_params(colors=th['sub'], labelsize=8)
            ax.grid(True, color=th['grid'], linewidth=0.8, axis='y', alpha=0.9)
            return th

        def blank(self, msg='暂无数据'):
            self.fig.clear()
            ax = self.fig.add_subplot(111)
            ax.set_axis_off()
            ax.text(0.5, 0.5, msg, ha='center', va='center', color=self.th['sub'], fontsize=12, transform=ax.transAxes)
            self.draw()


    class FanChart(MplCanvas):
        '''主力资金累计曲线 —— 20 条（流入前 10 + 流出后 10）+ 悬停联动。

★ v1.1.5 三项改造（用户需求）：
  1) 标的数：从 8 条提到 **20 条**（前 10 流入 + 后 10 流出），
     与 HTML 版 buildFan 的 topn=20 口径一致；
  2) 横轴：固定为 **9:30–15:00 完整交易时段**，刻度等距
     （09:30/10:00/…/15:00 共 11 个整点），不再随"数据到了几点"伸缩 ——
     盘中看图时曲线该长多长一眼就有数，不同时刻截图的横轴也一致；
  3) 悬停联动：鼠标移到横轴某一分钟，**左侧数据面板切换到该时点**，
     并在图上画一条竖线标记（见 MainWindow.on_fan_hover）。

★ v1.1.7 三项改造（用户需求）：
  1) 流出曲线由**虚线改连续实线** —— 两侧一律实线，方向改用颜色族区分
     （暖=流入 / 冷=流出，与图例文字着色同源）；
  2) 跳点 / 空值 / 缺失分钟做**衔接填充**（见 _fill_gaps），
     曲线全程连贯、不出现断裂或空白段；
  3) 纵轴量程**自适应**（见 _fan_ylim）：按当前已加载数据算 min/max +
     8% 余量 + 最小跨度保护，早盘（数据少、跨度小）与尾盘（跨度上千亿）
     都能完整合理展示，不再靠 matplotlib 的固定百分比边距。

★ v1.1.6 图例改造：图例从绘图区**内部**移到**轴下方**的独立图例带。
  旧写法两块 ax.legend 各占绘图区高 39%，20 条曲线铺满时找不到空位，
  实测 4800 个数据点里有 790 个（16.5%）被图例压住。
  现在由 _legend_outside（二分定列数）+ _reserve_bottom（实测高度留白）
  协作，把曲线与图例彻底分开（见两个方法的 docstring）。

配色：参考 HTML 版，同向多条线按 UP_SEQ / DN_SEQ 取不同色相，
  而不是全部同一个红/绿（20 条同色必然糊成一团）。

★★ v2.0.5 标注改造（用户需求）：**彻底废弃底部图例**，改为每条曲线
  在最右端终点处直接标注「板块名 收盘金额（XX.X 亿）」，文字颜色与
  曲线一致 —— 参考实时盯盘软件的通行做法，省掉来回对照颜色的动作。
  标签钉在绘图区右侧的**独立标签带**里（位置稳定、永不遮挡曲线），
  末端值接近时用最小间距收敛防止叠字，被推离的标签用细引线接回终点
  （见 _end_labels 的 docstring）。v1.1.6 的图例带/列数二分整套机制
  （_legend_outside / _reserve_bottom / _make_legend / FAN_LEG_*）
  随之全部移除。
'''

        hover_cb = None
        def __init__(self, h=3.6, w=8.0):
            super().__init__(h, w)
            self._vline = None
            self._hover_px = None
            self._n = 0
            self._times = []
            self._xpos = []
            self._x_mapped = False
            self._plot_x0 = 0.0
            self._plot_x1 = 1.0
            self._blit_bg = None
            self._blit_bbox = None
            self._label_texts = []
            self._label_bg = None
            self._label_bbox = None
            self.mpl_connect('motion_notify_event', self._on_motion)
            self.mpl_connect('axes_leave_event', self._on_leave)
            self.setMouseTracking(True)

        BLIT_PAD = 2.0
        def draw(self):
            '''整幅重绘。

★ v1.2.2 覆写：**任何整幅重绘之后，背景快照必然失效**。
  这是唯一可靠的作废点 —— plot() 换数据、apply_theme() 换配色、
  窗口 resize（Qt 后端内部会 draw_idle → draw），三者的共同下游都是这里。
  漏掉任何一条，都会拿"旧数据的背景"去贴竖线，
  表现为竖线周围一圈陈旧像素（幽灵残影）。
'''

            super().draw()
            self._invalidate_blit()

        def _invalidate_blit(self):
            '''作废背景快照（下次悬停时惰性重建）。'''

            self._blit_bg = None
            self._blit_bbox = None
            self._label_bg = None
            self._label_bbox = None

        def _bg_bbox_key(self, ax):
            '''背景快照的几何指纹：绘图区四边 + 控件像素尺寸。

★ 必须带控件尺寸：窗口缩放后 Agg 缓冲整体重建，
  旧的 region 拷贝与新缓冲尺寸不一致，restore 会错位。
'''

            bb = ax.bbox
            return round(bb.x0, 1), round(bb.y0, 1), round(bb.x1, 1), round(bb.y1, 1), self.width(), self.height()

        def _blit_frame(self, ax):
            '''背景快照 / 局部重绘所用的取景框：轴框外扩 BLIT_PAD px，并夹在画布内。

★★ 为什么必须外扩（v1.2.2 逐像素验证抓到的残影根因）★★★★★★★★★★
  `copy_from_bbox` 会把边界**取整**。而线宽 1px 的竖线是以中心线为轴
  左右各 0.5px 落笔、再经抗锯齿铺开，它的**最上一行像素会落到
  取整后的保存区域之外**：
      轴顶 display y = 333.53  →  缓冲行 367-333.53 = 33.47
      copy_from_bbox 取整 → 从**第 34 行**开始保存
      而竖线在第 33 行仍留下 3 个抗锯齿像素（实测颜色 96,144,232）
  这一行既然没被 save，`restore_region` 自然也不会去擦它 ——
  于是鼠标每划过一列，就在顶部留下一个小点；
  连续划 40 列后连成一条断断续续的横虚线（实测差异 117 px）。
  × 表面看像"抗锯齿问题"，实为**取景框少了一行**。
  ✔ 外扩 2px 把所有"贴边溢出"的像素一并纳入，残影彻底消失。
  代价：每次多拷贝约 1.7% 的像素，实测仍在 0.2 ms 量级。
'''

            b = ax.bbox
            fw = self.fig.bbox.width
            fh = self.fig.bbox.height
            return Bbox.from_extents(max(0.0, b.x0 - self.BLIT_PAD), max(0.0, b.y0 - self.BLIT_PAD), min(fw, b.x1 + self.BLIT_PAD), min(fh, b.y1 + self.BLIT_PAD))

        def _ensure_blit_bg(self, ax):
            '''取（必要时重建）不含竖线的绘图区背景快照；不支持 blit 时返回 None。

★ 重建只需**一次**整幅 draw（实测约 120 ms），此后每次鼠标移动
  都是纯 blit（约 0.16 ms）。所以这一次开销摊到整段悬停操作里可忽略。
★ 快照必须在**竖线不可见**时抓 —— 否则竖线会被"烤"进背景，
  之后每次 restore 都把它贴回来，永远擦不掉。
★ 为什么不给竖线设 `animated=True`（matplotlib Cursor 的做法）：
  animated 的 artist 在**整幅 draw 时会被跳过**。一旦 blit 路径因故
  退回 `draw_idle()`，竖线就会整条消失 —— 静默失败，比"慢"严重得多。
  本实现用「抓快照前显式 set_visible(False)」达到同样的干净背景，
  且退回路径能正常画出竖线，少一个会悄悄坏掉的开关。
'''

            key = self._bg_bbox_key(ax)
            if getattr(self, '_blit_bg', None) is not None and getattr(self, '_blit_bbox', None) == key:
                return self._blit_bg
            if not self.supports_blit:
                return
            vl = self._vline
            try:
                if vl is not None:
                    vl.set_visible(False)
                self.draw()
                self._blit_bg = self.copy_from_bbox(self._blit_frame(ax))
                self._blit_bbox = key
            except Exception:
                self._invalidate_blit()
                if vl is not None:
                    vl.set_visible(True)
                    return
                return
            finally:
                if vl is not None:
                    vl.set_visible(True)
            return self._blit_bg

        def _row_at_x(self, xdata):
            '''鼠标所在横坐标（分钟序号）→ **数据行号**（0..n-1）。

★★ v1.2.4：曲线改按分钟序号落点后，这个换算必须跟着改。
  旧实现直接 `int(round(ev.xdata))` —— 那是在"x=下标"时才成立；
  现在 x 是分钟序号，两者在有缺口时会差出几十格（实测 11:17 的那次
  差 66）。不换算的话，鼠标停在 11:17 那一列、左侧面板却显示 10:11
  的数据 —— 图与表对不上，是最难被发现的错位。

映射失败（退回下标模式）时降级为恒等映射，与旧行为逐点一致。
'''

            if not self._xpos or not self._x_mapped:
                return int(round(xdata))
            import bisect
            i = bisect.bisect_left(self._xpos, xdata)
            if i <= 0:
                return 0
            if i >= len(self._xpos):
                return len(self._xpos) - 1
            lo, hi = self._xpos[i - 1], self._xpos[i]
            if xdata - lo <= hi - xdata:
                return i - 1
            return i

        def _on_motion(self, ev):
            if self._n <= 1 or ev.inaxes is None or ev.xdata is None:
                self._on_leave(ev)
                return
            k = self._row_at_x(ev.xdata)
            if k < 0 or k >= self._n:
                self._on_leave(ev)
                return
            if k == self._hover_px:
                return
            self._hover_px = k
            self._mark(k)
            try:
                self._apply_hover_labels(k)
                _ax = self.fig.axes[0] if self.fig.axes else None
                if _ax is not None:
                    self._labels_blit(_ax)
            except Exception:
                self.draw_idle()
            if callable(self.hover_cb):
                try:
                    self.hover_cb(k, self._times[k] if k < len(self._times) else '')
                    return
                except Exception:
                    pass

        def _on_leave(self, _ev=None):
            '''鼠标离开绘图区 → 擦掉竖线。

★ v1.2.2：旧写法直接 `draw_idle()`（整幅重绘，实测 120 ms）。
  鼠标沿绘图区边缘滑动时，`_on_motion` 在 inaxes=None 分支会反复调它，
  每次都是 120 ms —— 又一个卡顿源。
  现在改为：**把不含竖线的背景快照贴回去**（0.16 ms）即可擦干净。
  快照不可用（或几何已变）时才退回 `draw_idle()`。
'''

            if self._hover_px is None:
                return
            self._hover_px = None
            try:
                self._apply_hover_labels(None)
                _ax = self.fig.axes[0] if self.fig.axes else None
                if _ax is not None:
                    self._labels_blit(_ax)
            except Exception:
                self.draw_idle()
            vl, self._vline = self._vline, None
            if vl is None:
                return
            ax = self.fig.axes[0] if self.fig.axes else None
            bg = getattr(self, '_blit_bg', None)
            if ax is not None and bg is not None and self.supports_blit and getattr(self, '_blit_bbox', None) == self._bg_bbox_key(ax):
                try:
                    self.restore_region(bg)
                    self.blit(self._blit_frame(ax))
                except Exception:
                    self._invalidate_blit()
                try:
                    try:
                        vl.remove()
                    except Exception:
                        return
                except Exception:
                    self._invalidate_blit()
                return
            try:
                vl.remove()
            except Exception:
                pass
            self.draw_idle()

        def _mark(self, k):
            '''在指定分钟画竖线标记。

★★ v1.2.2 光标跟随延迟修复（核心改动）★★★★★★★★★★★★★★★★★★★★
【问题】旧实现每移动到一个新分钟就 `self.draw_idle()`，触发**整幅画布重绘**。
        实测（本机 1002×315 画布、20 条曲线 + 20 条图例）：
             draw() 全量重绘 ......... 120.66 ms
             ├ 图例 legend.draw() ....  80.37 ms  ← 独占 2/3
             └ 其余（20 条曲线+坐标轴）  40.29 ms
        而鼠标滑动时事件间隔约 8 ms → 队列以 **15.4×** 速度堆积，
        表现为「光标越划越滞后、松手后才追上」，即用户反馈的"不跟手"。
        端到端实测：平均每事件 122.90 ms 同步工作 = 7.4× 的 60Hz 预算。

【方案】改用 matplotlib 官方的 **blit 局部重绘**（与 widgets.Cursor 同源）：
            ① 抓一张**不含竖线**的绘图区背景快照（copy_from_bbox）
            ② 每次移动：restore_region(背景) → draw_artist(竖线) → blit(bbox)
        实测这一步 **0.16 ms**，比全量重绘快 **约 750×**，
        彻底进入 60Hz 预算（16.7 ms）以内。

【为什么快这么多】blit 只把竖线所在的那一条像素重新画进 Agg 缓冲，
再让 Qt 重绘该矩形；图例那 80 ms 的文本布局完全绕过了。

【失效处理】见 draw() 覆写 —— 换数据/换主题/改窗口尺寸都会作废快照，
下次悬停惰性重建（仅一次全量 draw，可忽略）。
★ 快照失效判断用**几何指纹**（轴四边 + 控件尺寸），而不是靠标志位轮询：
  漏一次就会拿错位背景去贴，屏幕上表现为竖线旁一串陈旧像素。
'''

            ax = self.fig.axes[0] if self.fig.axes else None
            if ax is None:
                return
            xk = k if self._xpos else self._xpos[k] if 0 <= k < len(self._xpos) else k
            if self._vline is None:
                self._vline = ax.axvline(xk, color=self.th['accent'], linewidth=1.0, alpha=0.75, zorder=3)
            else:
                self._vline.set_xdata([xk, xk])
            bg = self._ensure_blit_bg(ax)
            if bg is None:
                self.draw_idle()
                return
            try:
                frame = self._blit_frame(ax)
                self.restore_region(bg)
                ax.draw_artist(self._vline)
                self.blit(frame)
                return
            except Exception:
                self._invalidate_blit()
                self.draw_idle()

        def plot(self, data):
            '''data: [{name, series:[...], net, direction, times:[...]}]'''

            self.fig.clear()
            self._vline = None
            self._hover_px = None
            self._label_texts = []
            self._label_bg = None
            self._label_bbox = None
            ax = self.fig.add_subplot(111)
            th = self._style(ax)
            if not data:
                self._n = 0
                self.blank()
                return
            ins = [d for d in data if d.get('direction', 'in') == 'in']
            outs = [d for d in data if d.get('direction', 'in') == 'out']
            times = data[0].get('times') or [] if data else []
            n = max((len(d['series']) for d in data), default=0)
            xpos, x_mapped = _x_positions(times, n)
            self._n = n
            self._times = list(times)
            self._xpos = list(xpos)
            self._x_mapped = x_mapped
            def _draw(rows, is_up):
                handles = []
                seq = seq_for(is_up)
                for seq_i, d in enumerate(rows):
                    s = _fill_gaps(d['series'])
                    xs = xpos[:len(s)] if len(xpos) >= len(s) else range(len(s))
                    c = seq[seq_i % len(seq)]
                    (ln,) = ax.plot(xs, s, color=c, linewidth=1.7 if is_up else 1.5, linestyle='-', alpha=0.93, label=d['name'])
                    handles.append(ln)
                    if not s:
                        continue
                    if len(list(xs)):
                        ends.append({'x': float(list(xs)[-1]), 'y': float(s[-1]), 'name': d['name'], 'color': c, 's': s})
                return handles

            ends = []
            h_in = _draw(ins, True)
            h_out = _draw(outs, False)
            ax.axhline(0, color=th['sub'], linewidth=0.9, linestyle='--', alpha=0.6)
            ax.set_ylabel('累计主力净额（亿元）', fontsize=9, color=th['sub'])
            ax.set_xlim(0, TRADING_MINUTES - 1)
            tick_pos, tick_lab = [], []
            for lab in TRADING_TICKS:
                pos = _minute_index(lab)
                if pos is None:
                    pos = 0
                tick_pos.append(pos)
                tick_lab.append(lab)
            ax.set_xticks(tick_pos)
            ax.set_xticklabels(tick_lab, fontsize=7.6)
            ax.set_xlim(0, TRADING_MINUTES - 1)
            ax.grid(True, color=th['grid'], linewidth=0.8, axis='x', alpha=0.55)
            _ylim = _fan_ylim([ln.get_ydata() for ln in h_in + h_out])
            if _ylim is not None:
                ax.set_ylim(*_ylim)
            ax.axvline(119.5, color=th['sub'], linewidth=0.9, linestyle=':', alpha=0.5)
            ax.text(119.5, ax.get_ylim()[0], ' 午休', fontsize=6.8, color=th['sub'], alpha=0.75, va='bottom', ha='left')
            self.fig.tight_layout(pad=0.45)
            self._end_labels(ends, ax, th)
            self.draw()
            self._ensure_blit_bg(ax)

        def _end_labels(self, ends, ax, th):
            '''每条曲线右端终点处直接标注「板块名 收盘金额（XX.X 亿）」，
彻底替代底部图例（v2.0.5，用户需求）。

参考实时盯盘软件（同花顺 / 东财分时盘口右侧）的通行做法：
  · 标签钉在**绘图区右侧的独立标签带**里 —— 位置稳定、不随曲线抖动、
    与曲线区物理隔离，永不遮挡曲线；
  · 文字颜色与曲线一致（流入暖色族 / 流出冷色族），终点值一眼对应，
    不用再来回对照颜色认线；
  · 20 条曲线的收盘金额经常挤在一起，直接按终点值摆必然叠字 ——
    用**最小间距收敛**：按终点值升序自下而上推开（相邻至少隔一行
    字高），整体超出轴顶再下压、再推一次保下限 —— 任意时刻互不重叠；
  · 被推离原位的标签画一条细引线接回曲线终点，归属一眼可辨。

★ 右侧标签带：tight_layout 之后把 ax 宽度压缩 22%（只动 right 边），
  标签画在轴外（clip_on=False），带宽 ≈ 22% 画布 ≈ 200px，
  「板块名 +XX.X 亿」约 100px，余量充足。
★ 与 blit 悬停的关系：标签是 ax 的**静态** artist，位于 blit 取景框
  （轴框 + 2px）之外 —— restore_region 不会碰它们，
  背景快照里也没有它们，竖线悬停与标签互不干扰。
★ y 定位用「轴内分数」（0=轴底 1=轴顶）而不是数据坐标：
  盯的是**屏幕上的间距**（像素稳定），与量程数值大小无关；
  终点值 → 轴内分数按当时 ylim 折算，量程变化时自然跟随。
'''

            if not ends:
                return
            p0 = ax.get_position()
            ax.set_position([p0.x0, p0.y0, p0.width * 0.78, p0.height])
            fig_h_px = max(60.0, self.fig.get_figheight() * self.fig.dpi)
            ax_h_px = max(60.0, p0.height * fig_h_px)
            gap_frac = 12.5 / ax_h_px
            pad_top, pad_bot = gap_frac * 0.6, gap_frac * 0.3
            y0, y1 = ax.get_ylim()
            span = y1 - y0 or 1.0
            x0, x1 = ax.get_xlim()
            xspan = x1 - x0 or 1.0
            items = sorted(({'fx': (min(max(e['y'], y0), y1) - y0) / span, 'gx': (e['x'] - x0) / xspan, **e} for e in ends), key=(lambda d: d['fx']))
            if not items:
                return
            pos = [d['fx'] for d in items]
            for i in range(1, len(pos)):
                pos[i] = max(pos[i], pos[i - 1] + gap_frac)
            over = pos[-1] - (1.0 - pad_top)
            if over > 0:
                pos = [q - over for q in pos]
            pos[0] = max(pos[0], pad_bot)
            for i in range(1, len(pos)):
                pos[i] = max(pos[i], pos[i - 1] + gap_frac)
            self._label_texts = []
            for d, q in zip(items, pos):
                displaced = abs(q - d['fx']) > gap_frac * 0.35
                if displaced:
                    ax.plot([d['gx'], 1.004], [d['fx'], q], transform=ax.transAxes, color=d['color'], linewidth=0.7, alpha=0.55, clip_on=False, zorder=3)
                t = ax.text(1.012, q, f'{d['name']} {d['y']:.1f}亿', transform=ax.transAxes, color=d['color'], fontsize=7.9, va='center', ha='left', clip_on=False, zorder=3)
                t._fan_series = d.get('s') or []
                t._fan_end = d['y']
                t._fan_name = d['name']
                self._label_texts.append(t)

        def _label_frame(self, ax):
            '''标签带的取景框：轴右缘 → 画布右缘、整幅高（左缘重叠 2px 防接缝）。'''

            b = ax.bbox
            fw = self.fig.bbox.width
            fh = self.fig.bbox.height
            return Bbox.from_extents(max(0.0, b.x1 - self.BLIT_PAD), 0.0, fw, fh)

        def _ensure_label_bg(self, ax):
            '''取（必要时重建）标签带背景快照 —— **不含文字**的干净底。

★ 重建需一次整幅 draw：先把文字 set_visible(False) 再光栅化，
  快照里就只有引线/底色 —— 之后 restore 后重画的就是"新文字"，
  旧文字不会残影（与 _ensure_blit_bg 藏竖线是同一手法）。
'''

            key = ('label',) + self._bg_bbox_key(ax)
            if getattr(self, '_label_bg', None) is not None and getattr(self, '_label_bbox', None) == key:
                return self._label_bg
            if not self.supports_blit:
                return
            try:
                for t in self._label_texts:
                    t.set_visible(False)
                self.fig.canvas.draw()
                self._label_bg = self.copy_from_bbox(self._label_frame(ax))
                for t in self._label_texts:
                    t.set_visible(True)
                self._label_bbox = key
            except Exception:
                for t in self._label_texts:
                    t.set_visible(True)
                self._label_bg = None
            return self._label_bg

        def _labels_blit(self, ax):
            '''把当前文字状态重画进标签带（restore → draw_artist → blit）。'''

            bg = self._ensure_label_bg(ax)
            if bg is None:
                self.draw_idle()
                return
            try:
                frame = self._label_frame(ax)
                self.restore_region(bg)
                for t in self._label_texts:
                    ax.draw_artist(t)
                self.blit(frame)
                return
            except Exception:
                self._label_bg = None
                self.draw_idle()

        def _apply_hover_labels(self, k):
            '''悬停联动主体（v2.0.6）：把右端标签切换为第 k 分钟的数值。

            k = 数据行号（_on_motion 已算好）；k=None 表示鼠标移出 →
            恢复各曲线终点时刻的收盘值。文字变更后由调用方 _labels_blit 局部重绘，
            **不走整幅 draw** —— 悬停流畅性是 v1.2.2 就立下的规矩。
            '''

            if not self._label_texts:
                return
            for t in self._label_texts:
                s = t._fan_series
                if k is not None and s:
                    if 0 <= k < len(s):
                        v = s[k]
                    else:
                        v = t._fan_end
                t.set_text(f'{t._fan_name} {v:.1f}亿')


    class IndexChart(MplCanvas):
        '''指数分时（v1.1.5：上证 + 东财全A 双线）。

★ 参考 HTML 版顶栏「上证指数 + 东财全A」的做法：
  上证代表上交所，全A（secid 47.800000）覆盖沪深全市场 —— 两个一起看，
  才能区分「是上交所权重在动，还是全市场都在动」。
  两条线各有自己的基准价（各自开盘价），都以涨跌幅 % 呈现，
  这样不同点位量级的指数可以同框比较。
'''

        def plot(self, idx, idx_all=None):
            '''idx / idx_all: [(HH:MM, 点位)]；idx_all 为空则只画上证。'''

            self.fig.clear()
            ax = self.fig.add_subplot(111)
            th = self._style(ax)
            if not idx and not idx_all:
                self.blank()
                return
            def _series(rows):
                '''转成涨跌幅序列，返回 (times, chg)。'''

                if not rows:
                    return [], []
                t = [x[0] for x in rows]
                v = [x[1] for x in rows]
                base = v[0]
                return t, [(x - base) / base * 100 if base else 0.0 for x in v]

            t1, c1 = _series(idx)
            t2, c2 = _series(idx_all)
            if c1:
                ax.plot(range(len(c1)), c1, color=th['accent'], linewidth=1.8, label='上证指数')
                ax.fill_between(range(len(c1)), c1, 0, color=th['accent'], alpha=0.08)
            if c2:
                ax.plot(range(len(c2)), c2, color='#f0932b', linewidth=1.6, linestyle=(0, (5, 2.2)), label='东财全A')
            ax.axhline(0, color=th['sub'], linewidth=0.9, linestyle='--', alpha=0.7)
            times = t1 or t2
            if times:
                k = max(1, len(times) // 8)
                ax.set_xticks(list(range(0, len(times), k)))
                ax.set_xticklabels(times[::k], fontsize=8)
            ax.set_ylabel('涨跌幅 %', fontsize=9, color=th['sub'])
            if c1 and c2:
                ax.legend(fontsize=8, frameon=False, loc='upper left', ncol=2, labelcolor=th['fg'])
            self.fig.tight_layout(pad=0.45)
            self.draw()


    class ThemeBoard(MplCanvas):
        '''主线簇总览图：**左流出 / 右流入** 双面板，两栏柱条一律**从左往右**长。

★ 版式演进（三次，别走回头路）：

  v1.0.4 —— 共用零轴的蝴蝶图（左流出向左伸 / 右流入向右伸），左右独立刻度。
    问题：量级差 6~15 倍时，共用刻度下流出柱不到 14px，等于看不见。

  v1.1.8 —— 改成「红 8 绿 8 对称」：两侧同条数、共用一把刻度、
    柱长加最小可见长度（保序映射）。
    问题：共用刻度下流入最大 1828 亿 是流出最大 116 亿 的 15.8 倍，
    流出柱被压得极短；用户反馈「太不协调了」。

  v1.2.0（当前）—— 用户三条明确要求：
    ① **相对长度**：两侧**各自按本侧最大值归一**，每侧最长柱都铺满
       （各占网格比例 = 本侧 value / 本侧 max）。两侧量级差异改由
       **面板标题**里的「最长 xxx 亿」说明，不靠柱长体现。
       → 版式好看、两侧都撑得开；代价是**两侧柱长不能横向比金额**，
         所以标题必须写清楚各自的最长值，避免误读。
    ② **流出柱也向右伸**：两栏都是「左边起点 → 向右长」，
       x 轴不再有零轴"脊"，两栏并排、方向一致。
    ③ **名称贴左侧、金额贴柱尾右侧**（用户选定）—— 排版在两栏之间对齐。
'''

        def plot(self, data, topn=8):
            '''data: 簇列表；topn: **每侧固定画几条**（红 8 / 绿 8 对称）。

★ 用户需求链（别丢）：
  ①「题材簇也改成红 8 绿 8 对称好看」→ 两侧同条数、行高一致；
  ②「大小太不协调了，相对长度就行」→ 两侧各自按本侧最大值归一；
  ③「净流出那一栏的条柱也往右」→ 流出柱改为向右伸，两栏同向。

★ 两侧凑满 topn 条：不足的一侧从**同方向**未入选的簇里补
  （按净额绝对值最小优先）。补位**不跨方向借** —— 正净额的簇画到
  "流出"面板上，柱子语义自相矛盾，那种"对称"是假的。
  真凑不满就两侧一起收缩到较短的那侧（宁可两边都少，不要一多一少），
  并在标题里标注「含 N 条补位」。
'''

            self.fig.clear()
            if not data:
                self.blank()
                return
            rows = []
            for i, c in enumerate(data):
                if not isinstance(c, dict):
                    continue
                try:
                    tot = float(c.get('total_yi', 0) or 0)
                except Exception:
                    tot = 0.0
                mem = c.get('members') or []
                lead = ''
                if mem and isinstance(mem[0], dict):
                    lead = str(mem[0].get('name', ''))
                rows.append({'name': str(c.get('seed') or c.get('core') or f'簇{i + 1}'), 'n': c.get('n_members', len(mem) if isinstance(mem, list) else 0), 'tot': tot, 'lead': lead})
                continue
            if not rows:
                self.blank()
                return
            pool_in = sorted([r for r in rows if r['tot'] > 0], key=(lambda r: -r['tot']))
            pool_out = sorted([r for r in rows if r['tot'] <= 0], key=(lambda r: r['tot']))
            ins = pool_in[:topn]
            outs = pool_out[:topn]
            used = {id(r) for r in ins} | {id(r) for r in outs}
            def _fill(pool, got, k):
                '''从同侧剩余里补到 k 条（不跨向）。返回补位条数。'''

                if len(got) >= k:
                    return 0
                n = 0
                for r in pool[len(got):]:
                    if len(got) >= k:
                        break
                    if id(r) in used:
                        continue
                    got.append(r)
                    used.add(id(r))
                    n += 1
                return n

            n_fill_in = _fill(pool_in, ins, topn)
            n_fill_out = _fill(pool_out, outs, topn)
            n_row = min(len(ins), len(outs))
            if n_row:
                ins, outs = ins[:n_row], outs[:n_row]
            ins.sort(key=(lambda r: -r['tot']))
            outs.sort(key=(lambda r: r['tot']))
            th = self.th
            ax1 = self.fig.add_subplot(1, 2, 1)
            ax2 = self.fig.add_subplot(1, 2, 2)
            for a in ax1, ax2:
                self._style(a)
                a.set_yticks([])
                a.set_xticks([])
                a.grid(False)
                for s in ('left', 'bottom', 'right'):
                    a.spines[s].set_visible(False)
            MIN_FRAC = 0.1
            def _norm_of(rs):
                '''返回该侧 (真实值 → 归一化长度 [MIN_FRAC, 1]) 的**保序**映射。

★ 保序是硬约束：变换后的大小关系必须与真实值一致。
  记侧内绝对值区间 [lo, hi]，映射到 [MIN_FRAC, 1.0]：
      k = (1 - MIN_FRAC) / (hi - lo)     ← 恒正，不会反转
      f(v) = MIN_FRAC + (|v| - lo) * k
  边界：hi == lo（单条 / 全等值）→ 一律画满格 1.0；
        hi <= 0（无有效值）→ 返回 0。
  符号在调用处处理（两侧都是向右伸，不需要负长度）。
'''

                if not rs:
                    return lambda v: 0.0
                absv = [abs(r['tot']) for r in rs]
                lo, hi = min(absv), max(absv)
                if hi <= 0:
                    return lambda v: 0.0
                if hi <= lo:
                    return lambda v: 1.0
                k = (1.0 - MIN_FRAC) / (hi - lo)
                def _f(v):
                    a = MIN_FRAC + (abs(v) - lo) * k
                    return max(0.0, min(1.0, a))

                return _f

            _norm_fn = {'in': _norm_of(ins), 'out': _norm_of(outs)}
            X0 = 0.3
            BAR_W = 0.44
            X_NAME = X0 - 0.02
            def _draw(ax, rs, color, fills, title):
                '''两栏统一：**柱条一律从 x=X0 向右伸**（用户 v1.2.0 要求）。

★ v1.1.8 时左栏是向左伸的（蝴蝶图对称），用户明确改成
  「净流出那一栏的条柱也往右」—— 两栏同向，x 轴不再有零轴"脊"。
'''

                if not rs:
                    ax.set_axis_off()
                    ax.text(0.5, 0.5, '当日无该方向主线', ha='center', va='center', color=th['sub'], fontsize=10, transform=ax.transAxes)
                    return
                _f = _norm_fn['in' if '流入' in title else 'out']
                mx = max((abs(r['tot']) for r in rs), default=1.0) or 1.0
                for k, r in enumerate(rs):
                    v = r['tot']
                    w = _f(v) * BAR_W
                    ax.barh(k, w, left=X0, height=0.62, color=color, alpha=0.9, zorder=3)
                    nm = r['name'] if len(r['name']) <= 8 else r['name'][:8] + '…'
                    ax.text(X_NAME, k, nm, va='center', ha='right', fontsize=8.4, color=th['fg'], zorder=4)
                    ax.text(X0 + w + 0.02, k, f'{r['n']}只  {v:+.1f}亿', va='center', ha='left', fontsize=8.2, color=color, zorder=4)
                ax.set_xlim(0.0, 1.0)
                ax.set_ylim(len(rs) - 0.5, -0.5)
                total = sum((r['tot'] for r in rs))
                got = len(rs) - fills
                note = f' · 含 {fills} 条补位' if fills else ''
                ax.set_title(f'{title}主线 {got} 条{note} · 合计 {total:+.0f} 亿 · 最长 {mx:.0f} 亿', fontsize=8.6, color=color, pad=5)
                ax.axvline(X0, color=th['sub'], linewidth=0.8, alpha=0.45, zorder=2)

            _draw(ax1, outs, th['dn'], n_fill_out, '流出')
            _draw(ax2, ins, th['up'], n_fill_in, '流入')
            ax1.text(0.5, -0.085, '左绿 = 流出 / 右红 = 流入，两栏柱条均向右；柱长按各栏最大值归一（两侧不可横向比较金额，真实金额见柱尾标签）', transform=ax1.transAxes, ha='center', va='top', fontsize=7.0, color=th['sub'], alpha=0.85)
            self.fig.subplots_adjust(left=0.045, right=0.985, top=0.92, bottom=0.12, wspace=0.22)
            self.draw()


    class LeaderGrid(MplCanvas):
        '''每个时间片一行，行内三个色块（辨识度前三）+ 一个信息列。

★ 色块高度收紧到 y+0.06 起、占 0.88 行高，行与行之间几乎无缝，
  不再在一屏里留出大片横向空白。
★ 右侧新增「三强合计 / 环比」信息列：
    Σ 净额  —— 该时刻三个主角的净额之和，衡量主线整体吸金强度
    环比    —— 与上一时刻相比的增减，能看出主线是在变强还是熄火
  这是原版没有、但一眼有用的信息，正好把右侧的空白利用起来。
'''

        def plot(self, data):
            self.fig.clear()
            if not data:
                self.blank()
                return
            th = self.th
            ax = self.fig.add_subplot(111)
            ax.set_facecolor(th['bg'])
            ax.set_axis_off()
            rows = len(data)
            ax.set_xlim(-0.3, 3.62)
            ax.set_ylim(0, rows)
            prev_sum = None
            for r, item in enumerate(data):
                y = rows - 1 - r
                top = item['top']
                tot = sum((c['net'] for c in top))
                for c, cell in enumerate(top):
                    v = cell['net']
                    color = th['up'] if v >= 0 else th['dn']
                    ax.add_patch(matplotlib.patches.FancyBboxPatch((c + 0.015, y + 0.06), 0.97, 0.88, boxstyle='round,pad=0.006,rounding_size=0.05', linewidth=0, facecolor=color, alpha=0.93))
                    nm = cell['name']
                    if len(nm) > 6:
                        nm = nm[:6] + '…'
                    ax.text(c + 0.5, y + 0.62, nm, ha='center', va='center', color='white', fontsize=8.4, fontweight='bold')
                    ax.text(c + 0.5, y + 0.28, f'{v:+.2f}', ha='center', va='center', color='white', fontsize=7.4, alpha=0.92)
                ax.text(-0.05, y + 0.5, item['time'], ha='right', va='center', color=th['sub'], fontsize=8.2)
                ax.text(3.12, y + 0.62, f'Σ {tot:+.1f}', ha='center', va='center', color=th['up'] if tot >= 0 else th['dn'], fontsize=8.2, fontweight='bold')
                if prev_sum is None:
                    d_txt, d_col = '—', th['muted']
                else:
                    diff = tot - prev_sum
                    d_txt = f'{diff:+.1f}'
                    d_col = th['up'] if diff >= 0 else th['dn']
                ax.text(3.12, y + 0.28, f'环比 {d_txt}', ha='center', va='center', color=d_col, fontsize=7.2, alpha=0.92)
                prev_sum = tot
                continue
            self.fig.tight_layout(pad=0.3)
            self.draw()


    class StageGrid(MplCanvas):
        '''一天 n 个时点，每格列出该时点的流入 Top{k} + 流出 Top{k}。

★ 量柱是这一格的主角：名称右对齐贴柱尾、柱子长度正比于金额、
  数值右对齐在格末。三个元素对齐在同一条竖线上，扫一眼就能比出
  哪个时点资金最集中、哪个时点开始撤。
'''

        NAME_R = 0.34
        VAL_R = 0.17
        PADL_R = 0.03
        def _one(self, ax, cx, cy, cell_w, item, k):
            '''画一格。cx/cy 是格左下角，cell_w 是格宽（高固定 1.0）'''

            th = self.th
            ins = item.get('rows') or []
            outs = item.get('outs') or []
            rows = ins + outs
            if not rows:
                return
            mx = max([abs(r['net']) for r in rows] + [0.01])
            pad_l = cell_w * self.PADL_R
            name_w = cell_w * self.NAME_R
            area_x = cx + pad_l + name_w
            area_w = max(0.01, cell_w * (1 - self.PADL_R - self.NAME_R - self.VAL_R))
            ax.text(cx + pad_l, cy + 0.965, item['time'], fontsize=10, color=th['fg'], fontweight='bold', va='center')
            tot = sum((r['net'] for r in ins))
            ax.text(cx + cell_w * 0.3, cy + 0.965, f'流入合计 {tot:+.0f} 亿', fontsize=8.2, color=th['up'], va='center')
            span = 0.87 / max(1, len(rows))
            bh = span * 0.6
            n_in = len(ins)
            for j, r in enumerate(rows):
                yy = cy + 0.91 - (j + 0.5) * span
                v = r['net']
                if j == n_in and n_in and len(outs):
                    sep = cy + 0.91 - j * span
                    ax.plot([cx + pad_l, cx + cell_w - pad_l], [sep, sep], color=th['axis'], linewidth=0.8, alpha=0.9, zorder=2)
                col = th['up'] if v >= 0 else th['dn']
                nm = r['name']
                if len(nm) > 6:
                    nm = nm[:6] + '…'
                ax.text(cx + pad_l + name_w, yy, nm, fontsize=7.6, color=th['fg'], ha='right', va='center')
                bw = max(0.002, abs(v) / mx * area_w)
                ax.add_patch(matplotlib.patches.Rectangle((area_x, yy - bh / 2), bw, bh, linewidth=0, facecolor=col, alpha=0.9))
                ax.text(cx + cell_w - pad_l, yy, f'{v:+.1f}', fontsize=7.6, color=col, ha='right', va='center')
                continue

        def plot(self, data, k=6):
            self.fig.clear()
            if not data:
                self.blank()
                return
            th = self.th
            ax = self.fig.add_subplot(111)
            ax.set_facecolor(th['bg'])
            ax.set_axis_off()
            cols = 3 if len(data) > 2 else len(data)
            rows = (len(data) + cols - 1) // cols
            cell_w = 1.0 / cols
            ax.set_xlim(0, 1.0)
            ax.set_ylim(0, rows)
            for t in range(1, cols):
                ax.axvline(t * cell_w, color=th['grid'], linewidth=0.9, alpha=0.85)
            for t in range(1, rows):
                ax.axhline(t, color=th['grid'], linewidth=0.9, alpha=0.85)
            for idx, item in enumerate(data):
                cx = idx % cols * cell_w
                cy = rows - 1 - idx // cols
                self._one(ax, cx, cy, cell_w, item, k)
            self.fig.tight_layout(pad=0.35)
            self.draw()


    class FlowBarChart(MplCanvas):
        '''中心对称双向条形图：右侧红=净流入 TopN，左侧绿=净流出 TopN。

★ 这是总览补齐"只看涨、看不到跌"的核心图。
  左右共用一条零轴，一眼就能比较「流入最强」与「流出最猛」的量级。

标注策略：名称+数值合并成一个标签，贴在**条形外侧端**。
  （曾试过"名称靠中轴、数值在端点"，结果流入的名称画到了左侧流出区，
    两侧互相串位 —— 所以名称必须跟着自己那根条形走。）
横轴范围固定为 ±2.1×maxabs：文本宽度（磅）与数据量纲无关，但这个比例
  能保证最长的名称也放得下，且与 maxabs 的大小无关。
'''

        def plot(self, data_in, data_out, topn=10):
            self.fig.clear()
            ax = self.fig.add_subplot(111)
            th = self._style(ax)
            ax.grid(False)
            din = [d for d in data_in or [] if d.get('net', 0) > 0][:topn]
            dout = [d for d in data_out or [] if d.get('net', 0) < 0][:topn]
            if not din and not dout:
                self.blank()
                return
            n = max(len(din), len(dout))
            maxabs = max([abs(d['net']) for d in din + dout] + [0.01])
            off = maxabs * 0.022
            def _name(x):
                x = str(x)
                if len(x) <= 7:
                    return x
                return x[:7] + '…'

            def _draw(rows, sign):
                for k, d in enumerate(rows):
                    v = d['net']
                    if sign > 0:
                        ax.barh(k, v, height=0.62, color=th['up'], alpha=0.92, zorder=3)
                        ax.text(v + off, k, f'{_name(d['name'])} {v:+.1f}', va='center', ha='left', fontsize=7.8, color=th['up'], zorder=4)
                    else:
                        ax.barh(k, v, height=0.62, color=th['dn'], alpha=0.92, zorder=3)
                        ax.text(v - off, k, f'{_name(d['name'])} {v:+.1f}', va='center', ha='right', fontsize=7.8, color=th['dn'], zorder=4)

            _draw(din, 1)
            _draw(dout, -1)
            ax.axvline(0, color=th['axis'], linewidth=1.1, zorder=5)
            ax.set_xlim(-maxabs * 2.1, maxabs * 2.1)
            ax.set_ylim(n - 0.4, -0.6)
            ax.set_yticks([])
            tick_v = maxabs * 0.5
            ax.set_xticks([-tick_v, 0, tick_v])
            ax.set_xticklabels([f'{-tick_v:.0f}', '0', f'{tick_v:.0f}'], fontsize=7.5)
            for s in ('left', 'bottom'):
                ax.spines[s].set_visible(False)
            ax.tick_params(axis='x', colors=th['sub'], length=0)
            ax.set_title('← 净流出（亿）        净流入（亿）→', fontsize=9, color=th['sub'], pad=6)
            self.fig.tight_layout(pad=0.38)
            self.draw()


    return MplCanvas, FanChart, IndexChart, ThemeBoard, LeaderGrid, StageGrid, FlowBarChart

UP_SEQ = ['#ff4d5e', '#ff7a45', '#f7b731', '#d94f8a', '#c0392b', '#e8590c', '#f06595', '#ffa94d', '#e64980', '#ff8787']
DN_SEQ = ['#22c39a', '#2f8fd8', '#5b6dd8', '#0fa3a3', '#1f9d6a', '#3fa9a0', '#2b8a8a', '#4c6ef5', '#186d78', '#12b886']

def seq_for(is_up):
    '''取该给「净流入 / 净流出」曲线用的色序（暖色族=涨，冷色族=跌）。

is_up=True  → 净流入那条线用暖色族
is_up=False → 净流出那条线用冷色族

★ 配色方向固定为红涨绿跌（v1.2.1 起无方向开关），因此这里不再对调。
  如果将来恢复了方向切换，**必须**同时在这里对调 warm/cool ——
  实测踩过：只换 th["up"]/th["dn"] 而不换曲线色序，
  会得到"表格红了、曲线还绿着"的半截效果（逐像素比对 0_总览页才发现）。
'''

    if is_up:
        return UP_SEQ
    return DN_SEQ

FAN_TOP_N = 20
WATCH_TOP_N = 15
WATCH_BASE_N = 15
RADAR_N = 24
# ★ v7.0.0：13 → 12，'开盘检测' 已移除。
# ★ v7.0.1（特殊版）：在末尾**追加** 4 个云快照页，原 12 页索引 0–11 不变：
#   热点驾驶舱 / 涨停·大涨 / 板块热度 / 5分钟异动。
#   这个列表是页签顺序的**唯一来源**：QTabWidget 的页序、PAGE_INDEX、
#   菜单「视图」里的 Ctrl+1..N 全部由它生成，因此增删页只需要改这一行，
#   不要再在别处写死索引（旧代码里曾用 tabs.count()-1 跳页，已废弃）。
PAGE_NAMES = ['总览', '市场全景', '个股异动', '异动雷达', '辨识度榜', '行业概况', '实时事件', '题材簇', '主角更替', '阶段对比', '关键节点', '实时榜单', '热点驾驶舱', '涨停 / 大涨', '板块热度', '5分钟异动']
PAGE_INDEX = {nm: i for i, nm in enumerate(PAGE_NAMES)}
CHART_PAGE = (('ch_fan', '总览'), ('ch_index', '市场全景'), ('ch_flow', '市场全景'), ('ch_theme', '题材簇'), ('ch_lead', '主角更替'), ('ch_stage', '阶段对比'))
TRADING_MINUTES = 240
TRADING_TICKS = ['09:30', '10:00', '10:30', '11:00', '11:30', '13:30', '14:00', '14:30', '15:00']

def _minute_index(hm):
    """'HH:MM' → 全天第几分钟（0..239，A股连续竞价 240 分钟）。

    09:31 = 0 … 11:30 = 119，13:01 = 120 … 15:00 = 239。
    午间休市（11:30–13:00）不占位次，这样横轴刻度才能等距。
    """

    try:
        h, m = str(hm).split(':')[:2]
        t = int(h) * 60 + int(m)
    except Exception:
        pass
    else:
        if 571 <= t:
            if t <= 690:
                return t - 571
        if 781 <= t <= 900:
            return 120 + (t - 781)
        if t == 570:
            return 0

def _minute_index_clamped(hm):
    '''同 `_minute_index`，但把**休市时段的钟点**夹到最近的交易分钟。

★ v1.2.4：用于消化"脏刻度"。旧版本曾把午休/盘后的本地时刻
  （11:31~12:59、15:00 之后）直接当标签写进面板时间轴
  （实测末尾出现过 11:43），这些标签 `_minute_index` 认不出、
  横坐标无处安放。它们**语义上**等于"上午收盘 / 全天收盘那一刻的快照"，
  因此夹到边界才是准确的落位：
    11:31~12:59 → 119（11:30）；15:00 之后 → 239（15:00）；
    09:31 之前  → 0（开盘）。
  真正的"认不出"（空串、非时间文本）仍返回 None，交由调用方退回下标口径。
'''

    v = _minute_index(hm)
    if v is not None:
        return v
    try:
        h, m = str(hm).split(':')[:2]
        t = int(h) * 60 + int(m)
    except Exception:
        return
    if t < 571:
        return 0
    if t < 781:
        return 119
    return TRADING_MINUTES - 1

def _x_positions(times, n):
    '''把 times 换算成横轴坐标「分钟序号」（0..239），供曲线定位。

★★ v1.2.4 核心修复：**曲线必须按分钟序号定位，不能按数组下标** ★★
────────────────────────────────────────────────────────────────
【问题】曲线原先写 `ax.plot(range(len(s)), s)` —— x 用的是**数组下标**；
  而横轴刻度是 `_minute_index()` 算出来的**分钟序号**。两套坐标系只有
  在「面板一分钟都不缺」时才恰好相等。而盘中面板必然有缺口：
    · 增量刷新每次只追加「当前这一分钟」（中间没开程序就永久缺）；
    · 个别分钟接口返回空行（fetch_sector_kline 里 `continue`）。
  实测 2026-09-21 11:17 的面板：41 个点覆盖 09:31~11:17（真实跨度
  **106 分钟**），最后一点却画在下标 **40** —— 横轴上读出来是 **10:11**，
  于是「曲线只画到十点多、追不上最新数据」。
  缺得越多，曲线被压缩得越靠左，偏差是**累积**的，不是固定偏移。

【修法】按每个时间点自己的分钟序号落点：数据到几点，曲线就画到几点。

返回 (xpos, mapped)：
  xpos   —— 长度 n 的横坐标列表，**严格单调递增**（保证不画成折返线）
  mapped —— True 表示按分钟序号定位；False 表示后退回数组下标

★ 退化规则（保证既有行为与测试不变）：
  · n <= 0、times 为空、times 全部无法解析（例如测试用的 [""]×T）→
    返回 `list(range(n)), False`，与旧实现逐点一致。
★ 单调化三招（缺一不可，否则缺分钟的 panel 会画出锯齿）：
  ① 首点之前若缺（理论上不该有：面板首分钟恒为 09:31），用
     「首个已知序号 − 距离」倒推，而不是写 0（写 0 会让开头挤成一坨）；
  ② 中间的空洞用「上一个 + 1」前向填充（宁可略微外推，也不留同值）；
  ③ 遇到 ≤ 上一个的点强制 +1 —— 面板里混进重复标签、或旧版本写入过
     非交易分钟（11:35、12:05 这类）时，保证 x 仍然严格递增。
'''

    if n <= 0:
        return [], False
    if not times:
        return list(range(n)), False
    raw = [_minute_index_clamped(t) for t in times[:n]]
    if len(raw) < n:
        raw = raw + [None] * (n - len(raw))
    if not any((v is not None for v in raw)):
        return list(range(n)), False
    k0 = next((i for i, v in enumerate(raw) if v is not None))
    base = raw[k0]
    for i in range(k0 - 1, -1, -1):
        base = max(0, base - 1)
        raw[i] = base
    out = []
    prev = None
    for v in raw:
        if v is None:
            v = prev + 1 if prev is not None else 0
        elif prev is not None and v <= prev:
            v = prev + 1
        out.append(int(v))
        prev = v
    return out, True

def _fill_gaps(series):
    '''把一条曲线的跳点 / 空值 / 缺失分钟衔接成**连续不间断**的序列。

★ v1.1.7 用户需求：「遇到跳点、空值或数据缺失区间时，曲线需保持连贯
  不断开，不得出现断裂或空白段。」

为什么原样画会断：
  matplotlib 对 NaN 的行为是**跳过并在断点两侧留空**。面板数据里有三类
  非数值来源，任一出现就会在图上撕开一道口子：
    ① 板块晚于全市场首个分钟才有数据（开盘头几分钟）；
    ② 数据源个别分钟返回空行（fetch_sector_kline 会 `continue`）；
    ③ JSON 里存成 null / 字符串（`float()` 失败）。
  `flowdata.build_panel` 只在**落盘时**做了前向填充，但 `_market_stats`
  取的 `series` 直接来自 `F.V[:, j]`（numpy 数组，中间列仍可能是 NaN），
  而且 `None` 从 JSON 读回来也不会被自动补。

衔接策略（三段式，逐段回退，保证「一定画得出来」）：
  1. **前向填充**：用上一分钟的值顶上 —— 语义是「这一分钟没有新成交，
     累计净额不变」，这是资金累计口径下最自然、也是建面板时的同一口径；
  2. **前向回填**：序列**开头**若仍缺（板块晚于全市场首分钟才露面），
     用后一个已知值补 —— 注意这里刻意用「后一个已知值」而不是硬写 0：
     若该板块首个真实值本就是 -3.2 亿，写 0 会在图上凭空造出一段
     从 0 下滑的假走势；
  3. **整体兜底**：整条全空（极端情况）→ 补 0，画一条贴零轴的平线，
     而不是留一段空白。

★ 返回值长度**必须与入参一致**（x 轴是按分钟序号排的 range(len)），
  长度一旦变了整条曲线会横向错位到别的时刻上。
'''

    import numpy as np
    try:
        arr = np.asarray(series, dtype=float)
    except Exception:
        return [0.0] * len(series or [])
    if arr.size == 0:
        return []
    bad = ~np.isfinite(arr)
    if not bad.any():
        return [float(x) for x in arr]
    idx = np.arange(arr.size, dtype=float)
    good = np.isfinite(arr)
    if good.any():
        arr = np.interp(idx, idx[good], arr[good])
    else:
        arr = np.zeros(arr.size, dtype=float)
    return [float(x) for x in arr]

def _fan_ylim(curves):
    '''累计曲线的 Y 轴量程 —— 按**当前已加载数据**动态算（v1.1.7 用户需求）。

★ 原实现完全没有 set_ylim，全靠 matplotlib 自动量程。这有两个问题：
   ① 自动量程的边距是「数据跨度的固定百分比」，早盘跨度只有几十亿时
      曲线会被撑满整幅图上下、看着像剧烈震荡；
      尾盘跨度上千亿时又贴边，最上面那条线的标签容易被轴顶切掉；
   ② 「午休」标注取 `ax.get_ylim()[0]` 定位 —— 量程是渲染时才算出来的，
      必须在 set_ylim **之后**再取，否则拿到的是上一轮的旧量程。

设计口径：
  · 全部曲线（流入 + 流出）一起取 min/max，**共用一套量程** ——
    两侧都是净额（亿元），同一把尺子才可比；
  · 上留 8%、下留 8% 的余量，保证峰谷都不顶到轴框；
  · 强制量程**至少跨 M**（M = max(2.0, 数据跨度 × 15%)）：数据极度平坦
    （开盘头一分钟全员净额都是 0）时若按绝对值给 0±0.1，会把「全是 0」
    画成一条满幅横线，看着像异常放量。给个最小跨度，平淡就是平淡；
  · 0 轴必须落在量程内（下方可能全是流入、上方可能全是流出），
    否则 `axhline(0)` 那条参考线会被裁掉、看不见。
'''

    import numpy as np
    vals = []
    for c in curves or []:
        try:
            a = np.asarray(c, dtype=float)
        except Exception:
            continue
        a = a[np.isfinite(a)]
        if a.size:
            vals.append((float(a.min()), float(a.max())))
    if not vals:
        return
    lo = min((v[0] for v in vals))
    hi = max((v[1] for v in vals))
    lo = min(lo, 0.0)
    hi = max(hi, 0.0)
    span = hi - lo
    min_span = max(2.0, span * 0.15)
    if span < min_span:
        mid = (lo + hi) / 2.0
        lo, hi = mid - min_span / 2.0, mid + min_span / 2.0
        span = hi - lo
    pad = span * 0.08 + 0.02
    return lo - pad, hi + pad

_theme_ref = {'th': coloring(THEMES['light'])}

def make_table(headers, stretch_col=1, align=None, widths=None):
    """align: {col: 'l'|'r'|'c'}；未指定的列数字右对齐、文本左对齐。
widths: {col: 固定像素宽}，用于给「排名」这类窄列定宽，避免 Stretch 抢走空间。

★ 列对齐是「序号与题材名间距过大」的根因所在：
  原来 fill_table 对 c>0 的列一律右对齐，而题材列又是 Stretch（实测 685px），
  于是题材名被推到列的**最右侧**，序号和题材名之间空出一大片。
  现在文本列统一左对齐并紧贴序号，数字列右对齐。
"""

    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().setVisible(False)
    t.setAlternatingRowColors(True)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setWordWrap(False)
    t.setShowGrid(False)
    hh = t.horizontalHeader()
    hh.setStretchLastSection(False)
    if stretch_col is not None:
        hh.setSectionResizeMode(stretch_col, QHeaderView.Stretch)
    for c in range(len(headers)):
        if c != stretch_col:
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
    t._align_map = align or {}
    t._widths = widths or {}
    for c, w in (widths or {}).items():
        hh.setSectionResizeMode(c, QHeaderView.Fixed)
        t.setColumnWidth(c, w)
    vh = t.verticalHeader()
    vh.setDefaultSectionSize(24)
    vh.setMinimumSectionSize(20)
    hh.setFixedHeight(28)
    return t

def fill_table(t, rows, colors=None):
    '''rows: [[cell,...]]；colors: {col: callable(value)->QColor}

对齐规则：align_map 指定的优先；否则第 0 列居中（序号），
其余列按「能否解析成数字」自动判定 —— 数字右对齐、文本左对齐。

★ 空数据时给出一行居中的「暂无数据」提示（v1.0.5）：
  原先空表是一片纯空白，用户分不清「没加载到」还是「本来就没有」。
  注意 setSpan 必须在每次填充前 clearSpans，否则从提示态切回
  多行数据时合并单元格会残留。

★★ v1.2.2：**已定宽的表自动转为 Fixed 列宽**（悬停卡顿的第 3 个根因）
【问题】`make_table` 给非 Stretch 列设的是 `ResizeToContents`。
        该模式下**每次 setItem 都会重新测量全部单元格的文本宽度**
        来重算列宽 —— 代价与"改了几个单元格"无关。
        实测（悬停面板 5 列 × 14 行，真实可见）：
            原样 fill_table ................ 12.73 ms
            列宽改 Fixed 后 fill_table .....  0.64 ms   ← 快 20×
        悬停时鼠标每换一个分钟就重建整表，这 12.7 ms 直接叠进手势延迟里，
        是"不跟手"的第三大来源（前两个是整幅重绘与标签驱动布局）。
【修法】第一次填完（列宽已按内容算准）就把这些列**锁成 Fixed**，
        并把当时的宽度原样记下来。之后每次填充只是 setItem，
        不再触发测量；列宽**逐像素不变**（实测与原方案完全一致）。
【★ 为什么必须 opt-in】锁宽之后，列不再随内容变长而自适应。
        悬停面板（`_freeze_widths=True`）每帧重建、内容始终是"榜单前 7+7"，
        长度稳定，锁宽只赚不亏；
        而**榜单类表格**要跨数据刷新承接不同长度的题材名 ——
        若首次填的是短名就锁死，之后长名会被省略号截断，属于真实功能退化。
        所以只给明确标记的表启用（opt-in），不全局生效。
'''

    align = getattr(t, '_align_map', {}) or {}
    t.clearSpans()
    if not rows:
        t.setRowCount(1)
        it = QTableWidgetItem('（暂无数据）')
        it.setTextAlignment(Qt.AlignCenter)
        it.setForeground(QColor(_theme_ref['th']['muted']))
        t.setSpan(0, 0, 1, t.columnCount())
        t.setItem(0, 0, it)
        return
    t.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for c, txt in enumerate(row):
            it = QTableWidgetItem(str(txt))
            a = align.get(c)
            if a is None:
                a = 'c' if c == 0 else None
            if a is None:
                s = str(txt).strip()
                try:
                    float(s.replace(',', '').replace('+', ''))
                    a = 'r'
                except ValueError:
                    a = 'l'
            flag = {'l': Qt.AlignLeft, 'r': Qt.AlignRight}.get(a, Qt.AlignHCenter)
            it.setTextAlignment(flag | Qt.AlignVCenter)
            if colors and c in colors:
                col = colors[c](row)
                if col:
                    it.setForeground(col)
            t.setItem(i, c, it)
            continue
        continue
    if getattr(t, '_freeze_widths', False):
        _freeze_widths(t)

def _freeze_widths(t):
    '''把 ResizeToContents 的列锁成 Fixed（宽度取当前值），仅做一次。

★ 只在**已经算准**之后锁：调用点在 fill_table 末尾，
  此时 Qt 已按本次内容更新过列宽，直接读 columnWidth 即可，不会估偏。
★ 用属性打标记，避免每次填表都重复遍历表头。
★ 加 `_freeze_widths` 开关（opt-in）：默认不动列宽策略，
  只有明确需要"高频重填且内容长度稳定"的表才启用 —— 见 fill_table 的说明。
'''

    if getattr(t, '_widths_frozen', False):
        return
    try:
        hh = t.horizontalHeader()
        frozen = {}
        for c in range(t.columnCount()):
            if hh.sectionResizeMode(c) == QHeaderView.ResizeToContents:
                frozen[c] = t.columnWidth(c)
        for c, w in frozen.items():
            hh.setSectionResizeMode(c, QHeaderView.Fixed)
            t.setColumnWidth(c, w)
    except Exception:
        pass
    t._widths_frozen = True

class KpiCard(QFrame):
    '''指标卡：标题 + 大号数值 + 副标题。

用于总览顶部一排关键数字，比纯表格直观得多。

★★ v2.0.1：修复「大号数值被上下白边裁掉」的问题。
  【症状】用户反馈总览顶部那排卡片里，中间的大字（如「+0.78%」「246 个」）
    上下被卡片边缘切掉一块，看着像被"白边"压住了。

  【根因】卡片的 minimumHeight 被写死成 68px，而内容实际需要更多：
         标题 11.5px + 数值 21px(粗) + 副标题 10.5px 三行，
         加上行距与上下内边距，实测约 80~84px。
      QVBoxLayout 在纵向空间紧张时（小屏笔记本、或总览页下面的图变高之后）
      会按 minimumHeight 压缩控件 —— 68 < 84，于是三行文字的**首尾各被削掉几像素**。
      这不是"白边遮挡"，是**卡片被压扁后文本溢出被裁**；
      之所以看起来像白边，是因为卡片底色（card）比页面底色（bg）浅一档。

  【修法】把高度从"写死的 68"改成"按当前字体的实际行高算出来"：
    · `sizeHint()` 返回 三行 fontMetrics 高度之和 + 行距 + 上下内边距；
    · 垂直策略设为 `Fixed` —— Fixed 控件的 minimumSize == sizeHint，
      布局**不会**再把它压到内容装不下；
    · 只留 2px 余量，不做"加高到很宽松"的处理 ——
      留白太大会把下面的图表挤小，用户明确要求过"也不能留白太大"。
    这样字体、DPI、缩放比例怎么变都自适应，不会再出现写死尺寸那一类问题。
'''

    def __init__(self, title, value='—', sub='', accent=None):
        super().__init__()
        self.setObjectName('kpi')
        self._raw_title = str(title or '')
        self._raw_value = str(value or '')
        self._raw_sub = str(sub or '')
        v = QVBoxLayout(self)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(2)
        self.lb_title = QLabel(title)
        self.lb_title.setObjectName('kpiTitle')
        self.lb_value = QLabel(value)
        self.lb_value.setObjectName('kpiValue')
        if accent:
            self.lb_value.setStyleSheet(f'color:{accent};')
        self.lb_sub = QLabel(sub)
        self.lb_sub.setObjectName('kpiSub')
        for _lb in self.lb_title, self.lb_value, self.lb_sub:
            _lb.setWordWrap(False)
            _lb.setMinimumWidth(0)
            _lb.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        v.addWidget(self.lb_title)
        v.addWidget(self.lb_value)
        v.addWidget(self.lb_sub)
        self.ensurePolished()
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self._recalibrate_height()

    def _recalibrate_height(self):
        '''按当前（已 polish 的）字体重算并锁定高度。

★ 除了 __init__，showEvent 里还会再调一次：不同平台上 QSS 生效的
  确切时刻略有差异（有的要等窗口真正显示）。两处都算一遍，
  代价可忽略，换来的是"任何 DPI / 字体 / Qt 版本下都不会裁字"。
'''

        h = self._natural_height()
        if h != self.maximumHeight():
            self.setMinimumHeight(h)
            self.setMaximumHeight(h)
            self.updateGeometry()

    def showEvent(self, ev):
        super().showEvent(ev)
        self._recalibrate_height()

    def _natural_height(self):
        '''三行文字实际所需高度（含行距与内边距），最少 74px。'''

        try:
            lay = self.layout()
            m = lay.contentsMargins()
            fms = self.lb_title.fontMetrics(), self.lb_value.fontMetrics(), self.lb_sub.fontMetrics()
            inner = sum((fm.height() for fm in fms)) + 2 * lay.spacing()
            return max(74, inner + m.top() + m.bottom() + 2)
        except Exception:
            return 80

    def sizeHint(self):
        return QSize(super().sizeHint().width(), self._natural_height())

    def minimumSizeHint(self):
        return QSize(60, self._natural_height())

    def set_value(self, value, sub=None, color=None):
        '''更新数值（及副标题、颜色）。

★ color 必须**无条件**写入（v1.1.6 修复）：
  旧写法 `if color: setStyleSheet(...)` 在 color 为 None 时直接跳过，
  于是 styleSheet 里**残留上一次的颜色** ——
     · 数据从"有涨跌幅"变成"—"（无数据）时，"—"还是红的/绿的；
     · 切换配色方向时，靠 fill_kpi 重新着色的卡片若走到无 color 分支，
       会停在旧方向的红绿上（"字变了底没变"的变体）。
  实测：先 set_value(color='#e0393e') 再 set_value(color=None)，
  styleSheet() 仍是 'color:#e0393e;' —— 确认是缺陷。
  改为每次显式设置：有 color 用之，无 color 则清空（回到 QSS 默认色）。
'''

        self._raw_value = str(value)
        if sub is not None:
            self._raw_sub = str(sub)
        self.lb_value.setStyleSheet(f'color:{color};' if color else '')
        self._apply_elide()

    def _apply_elide(self):
        '''按当前宽度给三行文字打省略号（v1.1.6）。

★ 为什么需要：窗口缩到最小尺寸时 6 张 KPI 卡并排，每张只有 ~160px。
  副标题「上证 +1.23% · 全A +1.00%」这种长文本会被 QLabel 硬裁 ——
  显示成半截字且看不出后面还有内容，比省略号更难读。
  这里保留原始文本，按控件实际宽度重新计算省略形式；
  完整文本仍可通过 tooltip 查看。
'''

        try:
            fm_v = self.lb_value.fontMetrics()
            fm_s = self.lb_sub.fontMetrics()
            fm_t = self.lb_title.fontMetrics()
            avail = max(20, self.width() - 24)
            self.lb_value.setText(fm_v.elidedText(self._raw_value, Qt.ElideRight, avail))
            self.lb_sub.setText(fm_s.elidedText(self._raw_sub, Qt.ElideRight, avail))
            self.lb_title.setText(fm_t.elidedText(self._raw_title, Qt.ElideRight, avail))
            if self._raw_value:
                self.lb_value.setToolTip(self._raw_value)
            if self._raw_sub:
                self.lb_sub.setToolTip(self._raw_sub)
                return
        except Exception:
            self.lb_value.setText(self._raw_value)
            self.lb_sub.setText(self._raw_sub)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._apply_elide()


def make_card(title=None, hint=None, body_layout=None):
    '''带标题栏的圆角卡片容器。返回 (外框, 内容区布局)。

用法：
    card, body = make_card("主力净流入榜")
    body.addWidget(table)

★ 边距刻意收紧（8/6/8/8）：卡片原先上下留 10~12px，一屏里两三层卡片
  叠加就是几十像素的纯空白。压到 6~8px 后视觉上仍然透气，但信息密度明显提升。
'''

    frame = QFrame()
    frame.setObjectName('card')
    outer = QVBoxLayout(frame)
    outer.setContentsMargins(9, 7, 9, 9)
    outer.setSpacing(5)
    if title:
        head = QHBoxLayout()
        head.setSpacing(7)
        head.setContentsMargins(0, 0, 0, 0)
        lb = QLabel(title)
        lb.setObjectName('cardTitle')
        head.addWidget(lb)
        if hint:
            lb2 = QLabel(hint)
            lb2.setObjectName('cardHint')
            lb2.setWordWrap(True)
            lb2.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            head.addWidget(lb2, 1)
        head.addStretch(1)
        outer.addLayout(head)
    body = body_layout if body_layout is not None else QVBoxLayout()
    body.setContentsMargins(0, 0, 0, 0)
    body.setSpacing(0)
    outer.addLayout(body, 1)
    return frame, body

def make_labeled_table(title, headers, hint=None, stretch_col=1, align=None, widths=None):
    '''标题 + 表格的卡片，返回 (卡片, 表格)'''

    card, body = make_card(title, hint)
    t = make_table(headers, stretch_col=stretch_col, align=align, widths=widths)
    body.addWidget(t)
    return card, t

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f'资金流向 · 原生版 v{VERSION}')
        try:
            _ic = app_icon()
            if not _ic.isNull():
                self.setWindowIcon(_ic)
        except Exception:
            pass
        if '--shot' in sys.argv:
            self.resize(1480, 940)
        else:
            self._fit_initial_size()
        self.data = {}
        self._chart_slots = []
        self.theme_name = 'light'
        self.worker = None
        self.timer_auto = None
        self._auto_ms = AUTO_MS_DEFAULT
        self._auto_on = False
        self._fail_streak = 0            # v7.0.0：连续失败次数（自动刷新退避用）
        self._fallback_tried = False     # v7.0.1：实时失败后是否已尝试切本地历史
        self._auto_next_s = 0.0          # 下一轮自动刷新的间隔（秒，日志/状态栏用）
        self._leader_last_ts = 0.0       # v7.0.0：上次自动龙头分析时间（限频）
        self.backfiller = None
        self.calendar_days = []
        self.calendar_approx = False
        self.live_tag = datetime.now().strftime('%Y%m%d')
        self._auto_backfill_done = False
        self._review_locked = '--date' in sys.argv
        self._pending_tag = None
        self._archive_warn = ''
        self.status_text = ''
        self.leader_worker = None
        self.leader_rows = []
        self.leader_key = None
        self._leader_tag = None
        self.timer_leader = None
        self._hover_key = None
        self._hover_cache = {}
        self._charts_dirty = set()
        self.snap = special.load(BASE)
        self._build_ui()

    def _fit_initial_size(self):
        '''★ 初始尺寸自适应屏幕（v1.0.5 修复）：
        旧版固定 1480x940，在 1366x768 这类小屏笔记本上直接超出屏幕。
        现在按可用区域（扣掉任务栏）收缩，并给出可读的最小尺寸下限，
        窄窗口下布局不会挤成一团。'''

        self.setMinimumSize(1020, 660)
        try:
            scr = QApplication.primaryScreen()
            av = scr.availableGeometry()
            w = min(1480, int(av.width() * 0.96))
            h = min(940, int(av.height() * 0.96))
        except Exception:
            w, h = 1480, 940
        self.resize(w, h)

    def closeEvent(self, ev):
        '''★ 退出前必须等后台线程结束（v1.0.5 修复）：
        抓取进行中直接关窗口，QThread 会在运行中被销毁 —— 控制台报
        "QThread: Destroyed while thread is still running"，进程可能直接崩溃。
        先停自动刷新定时器，再限时等待 worker；超时才强制 terminate
        （此时进程马上退出，泄漏的 socket 无所谓）。'''

        if self.timer_auto is not None:
            self.timer_auto.stop()
        if getattr(self, 'snap_timer', None) is not None:
            self.snap_timer.stop()
        if getattr(self, 'snap_worker', None) is not None and self.snap_worker.isRunning():
            try:
                if not self.snap_worker.wait(3000):
                    self.snap_worker.terminate()
                    self.snap_worker.wait(1000)
            except Exception:
                pass
        if self.worker is not None and self.worker.isRunning():
            try:
                if not self.worker.wait(3000):
                    self.worker.terminate()
                    self.worker.wait(1000)
            except Exception:
                pass
        if self.backfiller is not None and self.backfiller.isRunning():
            try:
                if not self.backfiller.wait(3000):
                    self.backfiller.terminate()
                    self.backfiller.wait(1000)
            except Exception:
                pass
        if self.leader_worker is not None and self.leader_worker.isRunning():
            try:
                if not self.leader_worker.wait(3000):
                    self.leader_worker.terminate()
                    self.leader_worker.wait(1000)
            except Exception:
                pass
        ev.accept()

    def _build_ui(self):
        self._build_menu()
        self._build_toolbar()
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        page = QWidget()
        page.setObjectName('pageRoot')
        v = QVBoxLayout(page)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(GAP_CARD)
        self.kpi_index = KpiCard('上证指数', '—', '')
        self.kpi_in = KpiCard('主力净流入板块', '—', '', accent=None)
        self.kpi_out = KpiCard('主力净流出板块', '—', '', accent=None)
        self.kpi_net = KpiCard('全市场净额', '—', '')
        self.kpi_top_in = KpiCard('最强流入', '—', '')
        self.kpi_top_out = KpiCard('最强流出', '—', '')
        self.kpi_cards = [self.kpi_index, self.kpi_in, self.kpi_out, self.kpi_net, self.kpi_top_in, self.kpi_top_out]
        for c in self.kpi_cards:
            kpi_row.addWidget(c, 1)
        v.addLayout(kpi_row)
        self.ch_fan = None
        card_fan, body_fan = make_card('主力资金累计曲线', f'流入 Top{FAN_TOP_N // 2}（暖色）· 流出 Top{FAN_TOP_N // 2}（冷色）均为实线 · 纵轴量程自适应 · 横轴固定 9:30–15:00 · 曲线右端直接标注「板块名 收盘金额」，无需对照图例 · 鼠标移到图上可查看任意分钟（明细见「市场全景 → 时点数据面板」）')
        self.lbl_fan_tip = QLabel('时点数据 · 鼠标移到曲线上查看任意分钟')
        self.lbl_fan_tip.setObjectName('cardHint')
        self.lbl_fan_tip.setWordWrap(False)
        self.lbl_fan_tip.setMinimumWidth(0)
        self.lbl_fan_tip.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        body_fan.addWidget(self.lbl_fan_tip)
        self._chart_slots.append(('ch_fan', body_fan, 1, (lambda: FanChart(6.4))))
        v.addWidget(card_fan, 1)
        self.tabs.addTab(page, '总览')
        w = QWidget()
        w.setObjectName('pageRoot')
        g = QGridLayout(w)
        g.setContentsMargins(*PAD_PAGE)
        g.setSpacing(GAP_PAGE)
        self.ch_index = None
        card_idx, body_idx = make_card('指数分时（上证 + 东财全A）', '各自以开盘为基准的涨跌幅 · 全A 覆盖沪深全市场')
        self._chart_slots.append(('ch_index', body_idx, None, (lambda: IndexChart(4.0))))
        g.addWidget(card_idx, 0, 0)
        self.ch_flow = None
        card_flow, body_flow = make_card('主力资金流入 / 流出对比', '右侧红=流入 · 左侧绿=流出')
        self._chart_slots.append(('ch_flow', body_flow, None, (lambda: FlowBarChart(4.0))))
        g.addWidget(card_flow, 0, 1)
        g.setColumnStretch(0, 4)
        g.setColumnStretch(1, 5)
        g.setRowStretch(0, 1)
        self.tabs.addTab(w, '市场全景')
        # v7.0.0：原「开盘检测」页（t_open + 3×2 节点表格）原本插在这里，已整块删除。
        # 下面的 3×3 表格属于「个股异动」，与快照采集链路一一对应，不能跟着删。
        w = QWidget()
        w.setObjectName('pageRoot')
        v_st = QVBoxLayout(w)
        v_st.setContentsMargins(*PAD_PAGE)
        v_st.setSpacing(GAP_PAGE)
        _inner = QWidget()
        _inner.setObjectName('pageRoot')
        g_st = QGridLayout(_inner)
        g_st.setSpacing(GAP_PAGE)
        self.t_stock = {}
        _METRICS = (('lb', '量比 Top10', '按节点时刻量比降序'), ('vol', '成交量 Top10', '按开盘以来累计成交量(手)降序'), ('net', '主力净流入 Top10', '按开盘以来累计主力净流入降序'))
        for _ci, (_mi, _trig, _lab, _key) in enumerate(self._snap_nodes()):
            key = _key
            lab = _lab
            for _ri, (mk, mtitle, mhint) in enumerate(_METRICS):
                t = make_table(['排名', '名称', '代码', '量比', '成交量(万手)', '净流入(亿)', '涨幅%'], stretch_col=1, align={0: 'c', 1: 'l', 2: 'c'}, widths={0: 44, 2: 64, 3: 62, 4: 96, 5: 90, 6: 68})
                card, body = make_card(f'{lab} · {mtitle}', mhint)
                body.addWidget(t)
                t.setMinimumHeight(300)
                g_st.addWidget(card, _ri, _ci)
                self.t_stock[key, mk] = t
        for _c in range(3):
            g_st.setColumnStretch(_c, 1)
        for _r in range(3):
            g_st.setRowStretch(_r, 1)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setWidget(_inner)
        v_st.addWidget(sc, 1)
        card_sel, body_sel = make_card('个股精选 · 九榜出现次数排名', '统计个股在 3 节点 × 3 指标共九个前十榜中的出现次数：九项全部上榜的排第一梯队（★），其余按次数降序、同次数按净流入降序')
        self.t_select = make_table(['排名', '名称', '代码', '上榜次数', '上榜明细', '主力净流入(亿)'], stretch_col=4, align={0: 'c', 1: 'l', 2: 'c', 3: 'c'}, widths={0: 52, 2: 76, 3: 78, 5: 120})
        body_sel.addWidget(self.t_select)
        self.t_select.setMinimumHeight(220)
        v_st.addWidget(card_sel, 0)
        self.tabs.addTab(w, '个股异动')
        w = QWidget()
        w.setObjectName('pageRoot')
        g = QGridLayout(w)
        g.setContentsMargins(*PAD_PAGE)
        g.setSpacing(GAP_PAGE)
        _radar_align = {0: 'c', 1: 'l', 2: 'r', 3: 'r', 4: 'r', 5: 'r', 6: 'l'}
        c_r1, self.t_radar_in = make_labeled_table('异动雷达 · 流入（此刻资金异常涌入）', ['序号', '题材', '净额(亿)', '5分钟(亿)', 'z', '雷达分', '识别原因'], hint='四项横截面分位加权：z 突异 / 速度异动 / 排名跃迁 / 尾盘资金回流　·　不依赖任何板块名单，新出现的题材有异动即自动纳入', stretch_col=6, align=_radar_align, widths={0: SEQ_COL_W})
        c_r2, self.t_radar_out = make_labeled_table('异动雷达 · 流出（此刻资金异常撤离）', ['序号', '题材', '净额(亿)', '5分钟(亿)', 'z', '雷达分', '识别原因'], hint='方向按近 5 分钟增量的符号判定　·　识别原因 = 该条最突出的那一维', stretch_col=6, align=_radar_align, widths={0: SEQ_COL_W})
        g.addWidget(c_r1, 0, 0)
        g.addWidget(c_r2, 0, 1)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        self.tabs.addTab(w, '异动雷达')
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(*PAD_PAGE)
        g.setSpacing(GAP_PAGE)
        RANK_W = {0: 46}
        RANK_A = {0: 'c', 1: 'l'}
        c1, self.t_in = make_labeled_table('主力净流入榜', ['排名', '题材', '净额(亿)', '5分钟(亿)', '辨识度'], align=RANK_A, widths=RANK_W)
        c2, self.t_out = make_labeled_table('主力净流出榜', ['排名', '题材', '净额(亿)', '5分钟(亿)', '辨识度'], align=RANK_A, widths=RANK_W)
        g.addWidget(c1, 0, 0)
        g.addWidget(c2, 0, 1)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        self.tabs.addTab(w, '辨识度榜')
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(*PAD_PAGE)
        g.setSpacing(GAP_PAGE)
        c1, self.t_ind_in = make_labeled_table('行业净流入', ['排名', '一级行业', '净额(亿)', '5分钟(亿)', '辨识度'], align=RANK_A, widths=RANK_W)
        c2, self.t_ind_out = make_labeled_table('行业净流出', ['排名', '一级行业', '净额(亿)', '5分钟(亿)', '辨识度'], align=RANK_A, widths=RANK_W)
        g.addWidget(c1, 0, 0)
        g.addWidget(c2, 0, 1)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        self.tabs.addTab(w, '行业概况')
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        card, self.t_ev = make_labeled_table('盘中异动事件', ['时刻', '事件', '题材', '说明', '强度'], hint='全天事件流 · 按时间倒序（晚→早）· 同刻按强度 · 加速流入 / 新晋 / 资金回流 / 失血 / 跳水 / 排名跃迁', stretch_col=3, align={0: 'c', 1: 'c', 2: 'l', 3: 'l'})
        v.addWidget(card)
        self.tabs.addTab(w, '实时事件')
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(*PAD_PAGE)
        g.setSpacing(GAP_PAGE)
        c_in, self.t_th_in = make_labeled_table('流入主线', ['主线', '成员', '总净额(亿)', '集中', '代表板块'], hint='按合计净额排序', stretch_col=4, align={0: 'l', 1: 'c', 3: 'c'})
        c_out, self.t_th_out = make_labeled_table('流出主线', ['主线', '成员', '总净额(亿)', '集中', '代表板块'], hint='净额为负 = 被资金抛弃', stretch_col=4, align={0: 'l', 1: 'c', 3: 'c'})
        g.addWidget(c_in, 0, 0)
        g.addWidget(c_out, 0, 1)
        self.ch_theme = None
        card_th, body_th = make_card('题材簇预览', '左 = 流出 8 条（绿）· 右 = 流入 8 条（红）· 两栏柱条**均向右**伸 · 柱长按各栏最大值归一 → 两侧同一条数、视觉重量相当；量级差异见各栏标题「最长」，真实金额见柱尾标签')
        self._chart_slots.append(('ch_theme', body_th, None, (lambda: ThemeBoard(3.2))))
        g.addWidget(card_th, 1, 0)
        card_ld, body_ld = make_card('龙头领先反应', '龙头 = 在板块拐点上先动手的那只（不是净额最大）· 领先′ = 板块拐点 − 个股反应')
        self.lbl_leader = QLabel('等待分析…（首次约需 10~30 秒，后台进行）')
        self.lbl_leader.setObjectName('cardHint')
        body_ld.addWidget(self.lbl_leader)
        self.t_leader = make_table(['板块', '净额(亿)', '领涨龙头', '领先′', '先手', '领跌龙头', '领先′', '先手'], stretch_col=2, align={0: 'l', 1: 'r', 2: 'l', 3: 'r', 4: 'c', 5: 'l', 6: 'r', 7: 'c'})
        body_ld.addWidget(self.t_leader, 1)
        g.addWidget(card_ld, 1, 1)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        g.setRowStretch(0, 3)
        g.setRowStretch(1, 5)
        self.tabs.addTab(w, '题材簇')
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        self.ch_lead = None
        card, body = make_card('主角更替', '每行三个色块 = 该时刻辨识度前三 · 右侧为三强合计与环比')
        self._chart_slots.append(('ch_lead', body, None, (lambda: LeaderGrid(6.0))))
        v.addWidget(card)
        self.tabs.addTab(w, '主角更替')
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        self.ch_stage = None
        card, body = make_card('阶段对比', '一天 6 个时点 · 每格上半段红=流入 Top6 / 下半段绿=流出 Top6，柱长正比金额')
        self._chart_slots.append(('ch_stage', body, None, (lambda: StageGrid(6.0))))
        v.addWidget(card)
        self.tabs.addTab(w, '阶段对比')
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        card, self.t_kn = make_labeled_table('全天关键节点', ['时刻', '事件', '题材', '说明', '强度'], hint='按时间倒序排列（晚→早）· 强度见末列', stretch_col=3, align={0: 'c', 1: 'c', 2: 'l', 3: 'l'})
        v.addWidget(card)
        self.tabs.addTab(w, '关键节点')
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        card_w, body_w = make_card('板块概念实时榜单（累积池 · 只增不减）', f'开盘按辨识度双向各取 {WATCH_TOP_N} 个入榜 → 盘中检测到盘口异动立即追加 → 已入选全天保留，任何情况不移除、不替换　·　龙头选手 = 该板块拐点上先动手的那只（来自龙头领先反应，未分析到显示 —）')
        self.lbl_watch = QLabel('等待数据…')
        self.lbl_watch.setObjectName('cardHint')
        self.lbl_watch.setWordWrap(True)
        body_w.addWidget(self.lbl_watch)
        self.lbl_watch_leg = QLabel('▲新进 = 本轮刚追加　·　原因 = 入选依据（首个原因＋后续追加）　·　首次/最近 = 入选时刻与最近一次触发时刻')
        self.lbl_watch_leg.setObjectName('cardHint')
        body_w.addWidget(self.lbl_watch_leg)
        self.t_watch = make_table(['序号', '板块 / 概念', '龙头选手', '净额(亿)', '辨识度', '首次', '最近', '入选原因'], stretch_col=7, align={0: 'c', 1: 'l', 2: 'l', 3: 'r', 4: 'r', 5: 'c', 6: 'c', 7: 'l'})
        body_w.addWidget(self.t_watch, 3)
        v.addWidget(card_w, 3)
        grid_w = QGridLayout()
        grid_w.setSpacing(GAP_CARD)
        SEQ_W = {0: SEQ_COL_W}
        SEQ_A = {0: 'c', 1: 'l'}
        c_b1, self.t_wb_in = make_labeled_table('当下辨识度榜 · 流入', ['序号', '题材', '净额(亿)', '5分钟(亿)', '辨识度'], hint='按累计净额排序 · 全天体量口径', align=SEQ_A, widths=SEQ_W)
        c_b2, self.t_wb_out = make_labeled_table('当下辨识度榜 · 流出', ['序号', '题材', '净额(亿)', '5分钟(亿)', '辨识度'], hint='按累计净额排序 · 全天体量口径', align=SEQ_A, widths=SEQ_W)
        c_b3, self.t_wb_d5in = make_labeled_table('当下辨识度榜 · 五分钟净流入', ['序号', '题材', '净额(亿)', '5分钟(亿)', '辨识度'], hint='按近 5 分钟增量排序 · 此刻资金正在涌入', align=SEQ_A, widths=SEQ_W)
        c_b4, self.t_wb_d5out = make_labeled_table('当下辨识度榜 · 五分钟净流出', ['序号', '题材', '净额(亿)', '5分钟(亿)', '辨识度'], hint='按近 5 分钟增量排序 · 此刻资金正在撤离', align=SEQ_A, widths=SEQ_W)
        for _i, _c in enumerate((c_b1, c_b2, c_b3, c_b4)):
            grid_w.addWidget(_c, 0, _i)
            grid_w.setColumnStretch(_i, 1)
        grid_w.setRowStretch(0, 1)
        v.addLayout(grid_w, 3)
        self.tabs.addTab(w, '实时榜单')

        # ================= v7.0.1 特殊版：云端快照只读板块 =================
        # 设计约束：以下 4 页只读 special/snapshot.json，不进入 Worker/联网路径；
        # 原 12 页的创建顺序、索引与 on_data 流程一律不动。
        th = coloring(THEMES[self.theme_name])
        snap = self.snap or {}

        # ---- 页 13：热点驾驶舱 ----
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        self.sp_banner_cockpit = QLabel(special.banner(snap))
        self.sp_banner_cockpit.setObjectName('cardHint')
        self.sp_banner_cockpit.setWordWrap(True)
        v.addWidget(self.sp_banner_cockpit)
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(GAP_CARD)
        self.sp_kpi = {}
        for _key, _title in (('idx0', '上证指数'), ('idx1', '深证成指'), ('idx2', '创业板指'),
                             ('idx3', '科创50'), ('idx4', '北证50'), ('breadth', '上涨 / 下跌'),
                             ('limit', '涨停 / 跌停'), ('amount', '全市场成交额')):
            _card = KpiCard(_title, '—', '等待云快照')
            _card.setMinimumWidth(0)
            kpi_row.addWidget(_card, 1)
            self.sp_kpi[_key] = _card
        v.addLayout(kpi_row)
        grid = QGridLayout()
        grid.setSpacing(GAP_CARD)
        c1, self.t_sp_gain = make_labeled_table('涨幅榜 Top 15', ['序号', '名称', '代码', '现价', '涨幅', '成交额(亿)'], hint='全市场 5,582 只 · 收盘快照', stretch_col=1, align={0: 'c', 1: 'l', 2: 'c', 4: 'r', 5: 'r'}, widths={0: 44})
        c2, self.t_sp_amount = make_labeled_table('成交额榜 Top 15', ['序号', '名称', '代码', '现价', '涨幅', '成交额(亿)'], hint='按当日成交额排序', stretch_col=1, align={0: 'c', 1: 'l', 2: 'c', 4: 'r', 5: 'r'}, widths={0: 44})
        c3, self.t_sp_ind = make_labeled_table('行业热度 Top 12', ['排名', '行业', '涨幅', '成交额(亿)', '领涨股', '热度'], hint='估算热度 · 非官方资金流', stretch_col=1, align={0: 'c', 1: 'l', 2: 'r', 3: 'r', 4: 'l', 5: 'r'}, widths={0: 44})
        c4, self.t_sp_con = make_labeled_table('概念热度 Top 12', ['排名', '概念', '涨幅', '成交额(亿)', '领涨股', '热度'], hint='估算热度 · 非官方资金流', stretch_col=1, align={0: 'c', 1: 'l', 2: 'r', 3: 'r', 4: 'l', 5: 'r'}, widths={0: 44})
        for _i, _c in enumerate((c1, c2, c3, c4)):
            grid.addWidget(_c, _i // 2, _i % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(0, 1)
        grid.setRowStretch(1, 1)
        v.addLayout(grid, 1)
        self.tabs.addTab(w, '热点驾驶舱')

        # ---- 页 14：涨停 / 大涨 ----
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        self.sp_banner_limit = QLabel(special.banner(snap))
        self.sp_banner_limit.setObjectName('cardHint')
        self.sp_banner_limit.setWordWrap(True)
        v.addWidget(self.sp_banner_limit)
        lk_row = QHBoxLayout()
        lk_row.setSpacing(GAP_CARD)
        self.sp_kpi_limit = {}
        for _key, _title in (('sealed', '封板'), ('broken', '炸板 / 触板未封'), ('big', '涨幅 ≥ 8%'), ('down', '跌停')):
            _card = KpiCard(_title, '—', '云快照')
            lk_row.addWidget(_card, 1)
            self.sp_kpi_limit[_key] = _card
        v.addLayout(lk_row)
        sp = QSplitter(Qt.Horizontal)
        c1, self.t_sp_limit = make_labeled_table('涨停与触板明细', ['状态', '名称', '代码', '现价', '涨幅', '成交额(亿)', '换手%', '涨停价'],
                                                 hint='封板计入涨停家数；炸板/触板未封不计入。按状态、涨幅排序', stretch_col=1,
                                                 align={0: 'c', 1: 'l', 2: 'c', 3: 'r', 4: 'r', 5: 'r', 6: 'r', 7: 'r'})
        c2, self.t_sp_big = make_labeled_table('大涨明细（≥ 8%）', ['序号', '名称', '代码', '现价', '涨幅', '成交额(亿)', '换手%', '状态'],
                                               hint='含涨停股，专题允许重叠；按涨幅排序', stretch_col=1,
                                               align={0: 'c', 1: 'l', 2: 'c', 3: 'r', 4: 'r', 5: 'r', 6: 'r', 7: 'c'}, widths={0: 44})
        sp.addWidget(c1)
        sp.addWidget(c2)
        sp.setStretchFactor(0, 1)
        sp.setStretchFactor(1, 1)
        v.addWidget(sp, 1)
        self.tabs.addTab(w, '涨停 / 大涨')

        # ---- 页 15：板块热度 ----
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        self.sp_banner_heat = QLabel(special.banner(snap) + ' · 热度 = 成交额 50% + 涨幅 30% + 领涨股涨幅 20% 的横截面分位，估算指标')
        self.sp_banner_heat.setObjectName('cardHint')
        self.sp_banner_heat.setWordWrap(True)
        v.addWidget(self.sp_banner_heat)
        sp2 = QSplitter(Qt.Horizontal)
        c1, self.t_sp_heat_ind = make_labeled_table('行业热度 Top 30', ['排名', '行业', '涨幅', '成交额(亿)', '领涨股', '领涨涨幅', '热度'],
                                                    hint='按估算热度排序', stretch_col=1,
                                                    align={0: 'c', 1: 'l', 2: 'r', 3: 'r', 4: 'l', 5: 'r', 6: 'r'}, widths={0: 44})
        c2, self.t_sp_heat_con = make_labeled_table('概念热度 Top 30', ['排名', '概念', '涨幅', '成交额(亿)', '领涨股', '领涨涨幅', '热度'],
                                                    hint='按估算热度排序', stretch_col=1,
                                                    align={0: 'c', 1: 'l', 2: 'r', 3: 'r', 4: 'l', 5: 'r', 6: 'r'}, widths={0: 44})
        sp2.addWidget(c1)
        sp2.addWidget(c2)
        sp2.setStretchFactor(0, 1)
        sp2.setStretchFactor(1, 1)
        v.addWidget(sp2, 1)
        self.tabs.addTab(w, '板块热度')

        # ---- 页 16：5分钟异动 ----
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(*PAD_PAGE)
        v.setSpacing(GAP_PAGE)
        self.sp_banner_5m = QLabel(special.banner(snap) + ' · 仅覆盖涨停/大涨/涨幅榜/成交额榜候选股，非全市场扫描')
        self.sp_banner_5m.setObjectName('cardHint')
        self.sp_banner_5m.setWordWrap(True)
        v.addWidget(self.sp_banner_5m)
        fm_row = QHBoxLayout()
        fm_row.setSpacing(GAP_CARD)
        self.sp_kpi_5m = {}
        for _key, _title in (('rows', '异动条数'), ('top', '最强 5 分钟'), ('bar', '最近 K 线时点'), ('cover', '候选覆盖')):
            _card = KpiCard(_title, '—', '云快照')
            fm_row.addWidget(_card, 1)
            self.sp_kpi_5m[_key] = _card
        v.addLayout(fm_row)
        c5, self.t_sp_5m = make_labeled_table('5 分钟异动榜', ['序号', '名称', '代码', '现价', '当日涨幅', '5分钟涨速', '5分钟成交额(亿)', '环比增量(亿)', 'K线时点'],
                                              hint='按近两根 5 分钟 K 线的涨速排序；收盘 15:00 快照', stretch_col=1,
                                              align={0: 'c', 1: 'l', 2: 'c', 3: 'r', 4: 'r', 5: 'r', 6: 'r', 7: 'r', 8: 'c'}, widths={0: 44})
        v.addWidget(c5, 1)
        self.tabs.addTab(w, '5分钟异动')

        for _t, _on in (self.t_watch, 'watch_pool'), (self.t_wb_in, 'watch_base_in'), (self.t_wb_out, 'watch_base_out'), (self.t_wb_d5in, 'watch_base_d5in'), (self.t_wb_d5out, 'watch_base_d5out'):
            try:
                _t.setObjectName(_on)
            except Exception:
                continue
        for _t, _on in (getattr(self, 't_ev', None), 'event_stream'), (getattr(self, 't_kn', None), 'key_nodes'), (getattr(self, 't_in', None), 'board_in'), (getattr(self, 't_out', None), 'board_out'), (getattr(self, 't_ind_in', None), 'industry_in'), (getattr(self, 't_ind_out', None), 'industry_out'), (getattr(self, 't_th_in', None), 'theme_in'), (getattr(self, 't_th_out', None), 'theme_out'), (getattr(self, 't_radar_in', None), 'radar_in'), (getattr(self, 't_radar_out', None), 'radar_out'), (getattr(self, 't_leader', None), 'leader_grid'):
            if _t is not None:
                try:
                    _t.setObjectName(_on)
                except Exception:
                    continue
        try:
            self.tabs.currentChanged.connect(self.on_tab_changed)
            log_line('lazy-render hook connected (tabs.currentChanged)')
        except Exception as _e:
            log_line(f'lazy-render hook connect FAILED: {_e}')
        self.setCentralWidget(self.tabs)
        QTimer.singleShot(0, self.fill_special)
        _tabs_now = [self.tabs.tabText(i) for i in range(self.tabs.count())]
        self._tab_names_actual = _tabs_now
        if _tabs_now != PAGE_NAMES:
            log_line(f'TAB MISMATCH: tabs={_tabs_now} vs PAGE_NAMES={PAGE_NAMES}')
        sb = QStatusBar()
        self.setStatusBar(sb)
        self.lbl = QLabel('就绪')
        sb.addWidget(self.lbl)
        self.bar = QProgressBar()
        self.bar.setMaximumWidth(220)
        self.bar.setRange(0, 0)
        self.bar.hide()
        sb.addPermanentWidget(self.bar)
        QTimer.singleShot(120, self._materialize_charts)
        self.snap_worker = None
        self.snap_timer = QTimer(self)
        self.snap_timer.timeout.connect(self._snap_tick)
        if '--shot' not in sys.argv:
            self.snap_timer.start(15000)
        if '--date' in sys.argv:
            _i = sys.argv.index('--date')
            _d = sys.argv[_i + 1] if _i + 1 < len(sys.argv) else None
            if _d:
                QTimer.singleShot(80, (lambda: self.load_history(_d)))
                return
        QTimer.singleShot(80, (lambda: self.reload(force=False, incremental=True)))

    # ================= v7.0.1 特殊版：快照填充 =================
    @staticmethod
    def _sp_num(v, default=0.0):
        try:
            return float(str(v).replace(',', '').replace('%', '').replace('+', ''))
        except (TypeError, ValueError):
            return default

    def _sp_ud(self, value, th=None):
        th = th or coloring(THEMES[self.theme_name])
        f = self._sp_num(value, None)
        if f is None or f == 0:
            return None
        return QColor(th['up'] if f > 0 else th['dn'])

    def fill_special(self):
        """把 special/snapshot.json 填进 v7.0.1 的 4 个新页签。

        只读本地快照，不触发任何网络请求；快照缺失时清空并保留说明，
        原 12 页的 Worker / on_data 完全不受影响。
        """
        snap = getattr(self, 'snap', None) or {}
        th = coloring(THEMES[self.theme_name])
        text = special.banner(snap)
        for name in ('sp_banner_cockpit', 'sp_banner_limit', 'sp_banner_heat', 'sp_banner_5m'):
            lb = getattr(self, name, None)
            if lb is None:
                continue
            extra = ''
            if name == 'sp_banner_heat':
                extra = ' · 热度 = 成交额 50% + 涨幅 30% + 领涨股涨幅 20% 的横截面分位，估算指标'
            elif name == 'sp_banner_5m':
                extra = ' · 仅覆盖涨停/大涨/涨幅榜/成交额榜候选股，非全市场扫描'
            lb.setText(text + extra)

        def fmt_pct(v):
            return f'{self._sp_num(v):+.2f}%'

        def fmt_amt(v):
            return f'{self._sp_num(v):,.2f}'

        def put(table, rows, color_cols=()):
            if table is None:
                return
            colors = {c: (lambda row, _c=c: self._sp_ud(row[_c], th)) for c in color_cols}
            fill_table(table, rows, colors=colors)

        if not snap:
            for group in ('sp_kpi', 'sp_kpi_limit', 'sp_kpi_5m'):
                for card in (getattr(self, group, {}) or {}).values():
                    card.set_value('—', '未导入云快照')
            for name in ('t_sp_gain', 't_sp_amount', 't_sp_ind', 't_sp_con', 't_sp_limit',
                         't_sp_big', 't_sp_heat_ind', 't_sp_heat_con', 't_sp_5m'):
                table = getattr(self, name, None)
                if table is not None:
                    fill_table(table, [])
            return

        indices = snap.get('indices') or []
        for i in range(5):
            card = (self.sp_kpi or {}).get(f'idx{i}')
            if card is None:
                continue
            if i < len(indices):
                it = indices[i]
                pct = self._sp_num(it.get('pct'))
                card.set_value(f"{self._sp_num(it.get('last')):,.2f}",
                               f"{pct:+.2f}% · {self._sp_num(it.get('amount_yi')):,.0f}亿",
                               th['up'] if pct > 0 else (th['dn'] if pct < 0 else None))
            else:
                card.set_value('—', '未采集')

        b = snap.get('breadth') or {}
        if (self.sp_kpi or {}).get('breadth'):
            self.sp_kpi['breadth'].set_value(
                f"{b.get('up', 0):,} / {b.get('down', 0):,}",
                f"平盘 {b.get('flat', 0):,} · 中位 {self._sp_num(b.get('median_pct')):+.2f}%")
        if (self.sp_kpi or {}).get('limit'):
            self.sp_kpi['limit'].set_value(
                f"{b.get('limit_up', 0)} / {b.get('limit_down', 0)}",
                f"触板 {b.get('touched', 0)} · 炸板 {b.get('broken', 0)}")
        if (self.sp_kpi or {}).get('amount'):
            self.sp_kpi['amount'].set_value(
                f"{self._sp_num(b.get('total_amount_yi')):,.0f} 亿",
                f">5% {b.get('gt5', 0)} · >8% {b.get('gt8', 0)}")

        top_gain = sorted(snap.get('top_gain') or [], key=lambda r: self._sp_num(r.get('pct')), reverse=True)[:15]
        put(self.t_sp_gain, [[i + 1, r.get('name', ''), r.get('code', ''), f"{self._sp_num(r.get('price')):,.2f}",
                              fmt_pct(r.get('pct')), fmt_amt(r.get('amount_yi'))] for i, r in enumerate(top_gain)], (4,))
        top_amount = sorted(snap.get('top_amount') or [], key=lambda r: self._sp_num(r.get('amount_yi')), reverse=True)[:15]
        put(self.t_sp_amount, [[i + 1, r.get('name', ''), r.get('code', ''), f"{self._sp_num(r.get('price')):,.2f}",
                                fmt_pct(r.get('pct')), fmt_amt(r.get('amount_yi'))] for i, r in enumerate(top_amount)], (4,))

        inds = sorted(snap.get('industries') or [], key=lambda r: self._sp_num(r.get('heat')), reverse=True)
        cons = sorted(snap.get('concepts') or [], key=lambda r: self._sp_num(r.get('heat')), reverse=True)
        put(self.t_sp_ind, [[i + 1, r.get('name', ''), fmt_pct(r.get('pct')), fmt_amt(r.get('amount_yi')),
                             r.get('leader', ''), f"{self._sp_num(r.get('heat')):.1f}"] for i, r in enumerate(inds[:12])], (2, 5))
        put(self.t_sp_con, [[i + 1, r.get('name', ''), fmt_pct(r.get('pct')), fmt_amt(r.get('amount_yi')),
                             r.get('leader', ''), f"{self._sp_num(r.get('heat')):.1f}"] for i, r in enumerate(cons[:12])], (2, 5))
        put(self.t_sp_heat_ind, [[i + 1, r.get('name', ''), fmt_pct(r.get('pct')), fmt_amt(r.get('amount_yi')),
                                  r.get('leader', ''), fmt_pct(r.get('leader_pct')), f"{self._sp_num(r.get('heat')):.1f}"]
                                 for i, r in enumerate(inds[:30])], (2, 5, 6))
        put(self.t_sp_heat_con, [[i + 1, r.get('name', ''), fmt_pct(r.get('pct')), fmt_amt(r.get('amount_yi')),
                                  r.get('leader', ''), fmt_pct(r.get('leader_pct')), f"{self._sp_num(r.get('heat')):.1f}"]
                                 for i, r in enumerate(cons[:30])], (2, 5, 6))

        limits = snap.get('limit_up') or []
        sealed = sorted([r for r in limits if r.get('status') == '封板'], key=lambda r: self._sp_num(r.get('pct')), reverse=True)
        opened = sorted([r for r in limits if r.get('status') != '封板'], key=lambda r: self._sp_num(r.get('pct')), reverse=True)
        ordered = sealed + opened
        put(self.t_sp_limit, [[r.get('status', ''), r.get('name', ''), r.get('code', ''),
                               f"{self._sp_num(r.get('price')):,.2f}", fmt_pct(r.get('pct')),
                               fmt_amt(r.get('amount_yi')), f"{self._sp_num(r.get('turnover')):.2f}",
                               f"{self._sp_num(r.get('limit_price')):,.2f}"] for r in ordered], (4,))
        big = sorted(snap.get('big_gain') or [], key=lambda r: self._sp_num(r.get('pct')), reverse=True)
        put(self.t_sp_big, [[i + 1, r.get('name', ''), r.get('code', ''), f"{self._sp_num(r.get('price')):,.2f}",
                             fmt_pct(r.get('pct')), fmt_amt(r.get('amount_yi')),
                             f"{self._sp_num(r.get('turnover')):.2f}", r.get('status', '')]
                            for i, r in enumerate(big)], (4,))

        if self.sp_kpi_limit:
            self.sp_kpi_limit['sealed'].set_value(str(len(sealed)), f"涨停家数 {b.get('limit_up', len(sealed))}")
            self.sp_kpi_limit['broken'].set_value(str(len(opened)), '不计入涨停家数')
            self.sp_kpi_limit['big'].set_value(str(len(big)), '含涨停股 · 允许重叠')
            self.sp_kpi_limit['down'].set_value(str(b.get('limit_down', 0)), '跌停家数')

        bars = sorted(snap.get('surge5m') or [], key=lambda r: self._sp_num(r.get('chg5')), reverse=True)
        put(self.t_sp_5m, [[i + 1, r.get('name', ''), r.get('code', ''), f"{self._sp_num(r.get('price')):,.2f}",
                            fmt_pct(r.get('pct')), fmt_pct(r.get('chg5')), fmt_amt(r.get('amt5_yi')),
                            fmt_amt(r.get('amt5_delta_yi')), str(r.get('bar', ''))[11:16]]
                           for i, r in enumerate(bars)], (4, 5, 7))
        if self.sp_kpi_5m:
            self.sp_kpi_5m['rows'].set_value(str(len(bars)), '按 5 分钟涨速排序')
            if bars:
                self.sp_kpi_5m['top'].set_value(f"{self._sp_num(bars[0].get('chg5')):+.2f}%", bars[0].get('name', ''))
                self.sp_kpi_5m['bar'].set_value(str(bars[0].get('bar', ''))[11:16], '收盘快照')
            self.sp_kpi_5m['cover'].set_value(
                f"{(snap.get('coverage') or {}).get('five_minute_stocks', 0)} 只",
                f"成功 {len(bars)} 条 · 已抓 K 线 {(snap.get('coverage') or {}).get('five_minute_stocks', 0)} 只")

    def _materialize_charts(self):
        '''创建全部图表画布（v2.0.3 启动延迟优化第二段）。

★ 为什么：matplotlib 的 import（~1.0s）+ 画布创建原先在
  MainWindow.__init__ 里同步完成，逼得「双击 → 窗口出现」要 ~1.9s。
  现在 __init__ 只摆占位（ch_* = None），窗口先显示；show() 后
  120ms 由这里补建画布 —— 期间图表卡片短暂空白，而首屏数据本来
  就要 1~5s 才到，用户无感。
  Worker 线程已并行做 matplotlib import（run() 开头的 ensure_mpl），
  这里通常只需等锁几十毫秒。

★ 幂等：可安全多次调用（render_charts / on_data 里也会兜底调用）。
'''

        if getattr(self, '_charts_ready', False):
            return
        self._charts_ready = True
        try:
            ensure_mpl()
        except Exception as e:
            log_line(f'materialize: matplotlib load FAILED: {e}')
        try:
            for name, lay, stretch, factory in self._chart_slots:
                wdg = factory()
                setattr(self, name, wdg)
                if stretch is None:
                    lay.addWidget(wdg)
                else:
                    lay.addWidget(wdg, stretch)
            self._chart_slots = []
            for c in self._chart_widgets():
                c.blank('数据加载中…')
            if (self.data or {}).get('F'):
                self.render_charts(only_visible=not _env_render_all())
                return
        except Exception as e:
            log_line(f'materialize charts FAILED: {type(e).__name__}: {e}')

    def _chart_widgets(self):
        '''当前已创建的图表画布列表（未创建的自动跳过，v2.0.3）。'''

        return [c for c in (self.ch_index, self.ch_flow, self.ch_fan, self.ch_lead, self.ch_stage, self.ch_theme) if c is not None]

    @staticmethod
    def _snap_nodes():
        '''快照节点定义（3 个节点，供「个股异动」页使用；惰性 import）。

        为什么惰性 import：打包后 core/ 在 _MEIPASS 下，模块级 import
        会在窗口构建前把 opensnap 及其依赖拉起来，拖慢启动；只在真正
        要摆表格 / 判节点时再 import。

        返回：[(minutes, trigger, label, key), ...]
          minutes —— 节点时刻（距开盘的分钟数）
          trigger —— 宽限窗起点（HH:MM）
          label   —— 界面显示名
          key     —— 落盘快照里的节点键（如 'open' / 'noon' / 'close'）
        '''

        import opensnap
        return opensnap.SNAP_NODES

    def fill_open_pages(self):
        '''用当天快照填「个股异动」页（v7.0.0：开盘检测页已移除）。

        数据源 core/opensnap.py（节点定点全市场快照）。
        触发点：on_data（每次数据刷新后）与节点采集完成（_on_snap_done）。
        tag 取当前数据日 —— 回看历史日时该日没有快照，页面诚实显示未采集。
        '''

        import opensnap
        tag = (self.data or {}).get('date_tag') or datetime.now().strftime('%Y%m%d')
        p = opensnap.build_payload(tag)
        def _miss_row(ncol, hint):
            return [['—', hint] + ['—'] * (ncol - 2)]

        _mkey = {'lb': 'stock_lb_top10', 'vol': 'stock_vol_top10', 'net': 'stock_net_top10'}
        for (key, mk), t in self.t_stock.items():
            node = p['nodes'].get(key) or {}
            if node.get('missing'):
                fill_table(t, _miss_row(7, '该节点未采集（程序未在节点时刻运行）'))
                continue
            rows = [[r['rank'], r['name'], r['code'], f'{r['lb']:.2f}', f'{r['vol_wan']:,.0f}', f'{r['net_yi']:+.2f}', f'{r['pct']:+.2f}'] for r in node[_mkey[mk]]]
            fill_table(t, rows)
        sel = (p.get('select') or [])[:50]
        rows = [['★' if r['all9'] else r['rank'], r['name'], r['code'], f'{r['count']}/9' + ('（全满贯）' if r['all9'] else ''), '、'.join(r['lists']), f'{r['net_yi']:+.2f}'] for r in sel]
        fill_table(self.t_select, rows)

    def _snap_tick(self):
        '''快照节点触发检查（每 15s 一次；v7.0.0 起仅供「个股异动」页）。

        这一层只做**本地判断**，不发网络请求：
          1. 周末直接返回；
          2. 用 tradecal 判断今天是否交易日（日历不可用时退回“排除周末”）；
          3. opensnap.due_nodes(tag) 返回当前宽限窗内、当天还没采的节点；
          4. 取第一个到期节点，交给 OpenSnapWorker 后台抓取。

        ★ 15s 只是检查粒度，不是抓取频率：一个节点当天只采一次，
          正常情况下一天最多 3 次快照请求，对数据源可以忽略。
        ★ 同一时刻只允许一个 OpenSnapWorker 在跑（下面的 isRunning 守卫），
          避免节点重叠时重复抓取。
        '''

        now = datetime.now()
        if now.weekday() >= 5:
            return
        tag = now.strftime('%Y%m%d')
        try:
            import tradecal
            days, _ = tradecal.get_trading_days(refresh=False)
            if days and tag not in days:
                return
        except Exception:
            pass
        try:
            import opensnap
        except Exception as e:
            log_line(f'opensnap import failed: {e}')
        due = opensnap.due_nodes(tag)
        if not due:
            return
        if self.snap_worker is not None and self.snap_worker.isRunning():
            return
        minutes, key, trigger = due[0]
        self.snap_worker = OpenSnapWorker(minutes, key, tag)
        self.snap_worker.done.connect(self._on_snap_done)
        self.snap_worker.failed.connect(self._on_snap_fail)
        self.snap_worker.start()
        log_line(f'opensnap capture started · {key} (trigger {trigger})')

    def _on_snap_done(self, key, tag, node):
        '''节点快照完成：落盘 → 刷新「个股异动」页（v2.0.4；v7.0.0 只刷一页）。'''

        try:
            import opensnap
            with opensnap._LOCK:
                snap = opensnap.load_snap(tag)
                snap['nodes'][key] = node
                opensnap.save_snap(tag, snap['nodes'])
            log_line(f'opensnap captured · {key} · sectors={len(node['sectors'])} stocks={len(node['stocks'])} at {node.get('captured_at')}')
            self.fill_open_pages()
        except Exception as e:
            log_line(f'opensnap save failed: {type(e).__name__}: {e}')

    def _on_snap_fail(self, key, msg):
        log_line(f'opensnap capture FAILED · {key}: {msg}')

    def _build_menu(self):
        m = self.menuBar()
        f = m.addMenu('文件(&F)')
        self.act_refetch = QAction('重新抓取全部数据(&N)', self)
        self.act_refetch.setShortcut('Ctrl+R')
        self.act_refetch.triggered.connect((lambda: self.reload(force=True)))
        self.act_refetch.setVisible(False)
        self.act_refetch.setEnabled(False)
        self.act_refresh = QAction('刷新(&R)', self)
        self.act_refresh.setShortcut('F5')
        self.act_refresh.setToolTip('立即获取最新盘中数据。\n· 交易时段：走增量刷新（约 0.3 秒），拿到就是当前这一分钟\n· 非交易时段：直接读本地已存数据（盘中无新数据）')
        self.act_refresh.triggered.connect((lambda: self.reload(force=False, incremental=True)))
        f.addAction(self.act_refresh)
        f.addSeparator()
        a = QAction('退出(&X)', self)
        a.setShortcut('Ctrl+Q')
        a.triggered.connect(self.close)
        f.addAction(a)
        v = m.addMenu('视图(&V)')
        for i, nm in enumerate(PAGE_NAMES):
            act = QAction(nm, self)
            act.setShortcut(f'Ctrl+{i + 1}')
            act.triggered.connect((lambda _=False, k=i: self.tabs.setCurrentIndex(k)))
            v.addAction(act)
        v.addSeparator()
        self.act_dark = QAction('暗色主题', self, checkable=True)
        self.act_dark.triggered.connect(self.toggle_theme)
        v.addAction(self.act_dark)
        v.addSeparator()
        self.act_auto = QAction(f'自动刷新（{self._auto_label(AUTO_MS_DEFAULT)}）', self, checkable=True)
        self.act_auto.triggered.connect(self.toggle_auto)
        v.addAction(self.act_auto)
        m_iv = v.addMenu('刷新周期')
        try:
            from PySide6.QtGui import QActionGroup
            grp = QActionGroup(self)
            grp.setExclusive(True)
        except Exception:
            grp = None
        self._auto_acts = []
        for lab, ms in AUTO_MS_OPTIONS:
            a = QAction(lab, self, checkable=True)
            a.setChecked(ms == AUTO_MS_DEFAULT)
            if grp is not None:
                grp.addAction(a)
            a.triggered.connect((lambda _=False, m=ms: self._set_auto_interval(m)))
            m_iv.addAction(a)
            self._auto_acts.append((ms, a))
        t = m.addMenu('工具(&T)')
        self.act_backfill = QAction('批量合成历史数据（前 30 个交易日）(&B)', self)
        self.act_backfill.setToolTip('可选操作：一次性把前 30 个交易日填满。\n· 收盘总额 = 东财日级真实数据\n· 分钟曲线 = 形态合成（接口不提供历史分钟资金流）\n回看下拉会把这些日期标注为「合成」。\n\n不点也不影响：每个交易日收盘后会自动归档真实数据，\n攒满 30 天后新的一天挤掉最早的一天。')
        self.act_backfill.triggered.connect((lambda: self.start_backfill(auto=False)))
        t.addAction(self.act_backfill)
        self.act_leader = QAction('重新分析龙头领先反应(&L)', self)
        self.act_leader.triggered.connect((lambda: self.start_leader(force=True)))
        t.addAction(self.act_leader)
        h = m.addMenu('帮助(&H)')
        a = QAction('关于', self)
        a.triggered.connect((lambda: QMessageBox.information(self, '关于', f'资金流向 · 纯原生桌面版 v{VERSION}\n\n实现方式：Python + PySide6(Qt Widgets) + matplotlib(QtAgg)\n不含任何浏览器内核、WebView、HTML/CSS/JS。\n\n数据：东方财富公开接口\n算法：core/salience.py（辨识度 / 事件 / 聚类 / 时间轴）\n\n历史回看：最近 30 个交易日（工具栏下拉选择）；\n历史日收盘资金总额为真实数据，分钟曲线为形态合成，界面以「合成」标注。\n\n缓存：{app_data_dir()}\n日志：{app_log_path()}')))
        h.addAction(a)
        a = QAction('运行状态(&S)…', self)
        a.setToolTip('查看运行状态与说明（原「数据状态」页的内容）')
        a.triggered.connect(self.show_status_dialog)
        h.addAction(a)
        a = QAction('打开数据目录', self)
        a.triggered.connect(self.open_data_dir)
        h.addAction(a)
        a = QAction('打开日志文件', self)
        a.triggered.connect(self.open_log)
        h.addAction(a)

    def toggle_auto(self, checked):
        '''菜单「自动刷新」的总开关（v7.0.0 改为单次定时器排程）。

        打开：清零失败计数 → 按当前档位排第一轮。
              这里**不立即抓一次**：启动时的首轮加载已经由 __init__ 里的
              reload() 负责，立刻再抓会和它撞车，也会让刚启动就多打一轮请求。
        关闭：停表，但保留 _auto_ms；下次打开仍按上次选的档位。
        '''

        if checked:
            if self.timer_auto is None:
                self.timer_auto = QTimer(self)
                self.timer_auto.setSingleShot(True)   # v7.0.0：每轮重排，便于抖动/退避
                self.timer_auto.timeout.connect(self._auto_tick)
            self._auto_on = True
            self._fail_streak = 0
            self._start_auto(getattr(self, '_auto_ms', AUTO_MS_DEFAULT))
            return
        self._auto_on = False
        if self.timer_auto is not None:
            self.timer_auto.stop()
        self.lbl.setText('自动刷新已关闭')
        log_line('auto-refresh OFF')

    def _start_auto(self, ms):
        '''启动/重启自动刷新（v7.0.0：单次定时器 + 抖动 + 失败退避）。

        周期不再是固定值：每轮在 ±AUTO_JITTER 内随机，连续失败按
        2^n 退避（封顶 AUTO_BACKOFF_MAX_MS），成功后复位。这样即使
        长期开着，请求也不会形成固定节拍的"机器指纹"。

        ★ 为什么必须用单次定时器：QTimer 的周期模式 interval 是固定的，
          做不到"这一轮 53s、下一轮 68s"。改成 singleShot 后，每次
          _auto_tick 先 _arm_auto() 再决定是否刷新，抖动/退避才有落点。
        '''

        self._auto_ms = int(ms)
        if self.timer_auto is None:
            self.timer_auto = QTimer(self)
            self.timer_auto.setSingleShot(True)
            self.timer_auto.timeout.connect(self._auto_tick)
        self._arm_auto()
        txt = self._auto_label(ms)
        self.lbl.setText(f'自动刷新已开启（每 {txt} ±{int(AUTO_JITTER * 100)}% · 失败自动退避）')
        log_line(f'auto-refresh ON · {ms} ms ({txt}) jitter=±{int(AUTO_JITTER * 100)}%')

    def _arm_auto(self):
        '''排下一轮自动刷新（随机抖动 + 失败指数退避）。

        实际间隔 = min(base × 2^streak, 600s) × uniform(0.82, 1.18)

        · base   = 当前档位（默认 60000ms）
        · streak = 连续失败次数，封顶 4（2^4=16 倍，60s→16min，再被 600s 截断）
        · 抖动在**退避之后**乘：既打散固定节拍，也不会把退避乘回去变短太多。
        · 最低 5s：即使调用方传了异常小的值，也不至于打成高频。
        '''
        if self.timer_auto is None:
            return
        base = max(5000, int(getattr(self, '_auto_ms', AUTO_MS_DEFAULT)))
        streak = min(int(getattr(self, '_fail_streak', 0) or 0), 4)
        delay = min(base * (2 ** streak), AUTO_BACKOFF_MAX_MS)
        delay = int(delay * random.uniform(1.0 - AUTO_JITTER, 1.0 + AUTO_JITTER))
        delay = max(5000, delay)
        self._auto_next_s = delay / 1000.0
        self.timer_auto.start(delay)
        if streak:
            log_line(f'auto-refresh re-arm in {delay / 1000:.0f}s (fail streak={streak})')

    def _set_auto_interval(self, ms):
        '''切换刷新周期。若自动刷新开着，立即按新周期重启。

        ★ 切档位会清零失败计数：用户主动换档通常意味着网络状况变了，
          继续背旧账（比如 8 分钟退避）体验很差。
        '''

        self._auto_ms = int(ms)
        try:
            self.act_auto.setText(f'自动刷新（{self._auto_label(ms)}）')
        except Exception:
            pass
        if getattr(self, '_auto_on', False):
            self._fail_streak = 0
            self._start_auto(ms)
        else:
            self.lbl.setText(f'刷新周期已设为 {self._auto_label(ms)}（勾选「自动刷新」后生效）')
        log_line(f'auto-refresh interval set to {ms} ms')

    @staticmethod
    def _auto_label(ms):
        if ms < 60000:
            return f'{ms // 1000} 秒'
        if ms % 60000:
            return f'{ms / 60000:.1f} 分钟'
        return f'{ms // 60000} 分钟'

    def _auto_tick(self):
        '''到点触发一次增量刷新；无论是否真正发请求，都先排下一轮。

        v7.0.0：定时器改为单次，排程集中在 _arm_auto()，
        因此任何 return 分支都不会让自动刷新"悄悄停摆"。

        时间窗 09:25~15:05 的含义：
          · 09:25 起是集合竞价，东财快照开始有当日数据；
          · 15:05 之后收盘数据已定，再刷也不会变，纯浪费请求；
          · 窗口外仍然重新排程，所以第二天开盘会自动恢复，不需要重开软件。

        另外三个守卫（周末 / worker 忙 / 历史回看锁定）都只是**跳过这一轮**，
        不会关闭自动刷新 —— 下一轮照常到点。
        '''

        self._arm_auto()
        now = datetime.now()
        if now.weekday() >= 5:
            return
        hm = now.hour * 100 + now.minute
        if not 925 <= hm <= 1505:
            return
        if self.worker is not None and self.worker.isRunning():
            return
        if getattr(self, '_review_locked', False):
            return
        self.reload(force=False, incremental=True)

    def open_data_dir(self):
        p = app_data_dir()
        try:
            os.startfile(p)
            return
        except Exception as e:
            QMessageBox.information(self, '数据目录', f'{p}\n\n({e})')

    def open_log(self):
        p = app_log_path()
        try:
            if os.path.exists(p):
                os.startfile(p)
                return
            QMessageBox.information(self, '日志文件', f'暂无日志：{p}')
            return
        except Exception as e:
            QMessageBox.information(self, '日志文件', f'{p}\n\n({e})')

    def _build_toolbar(self):
        tb = QToolBar('主工具栏')
        tb.setMovable(False)
        tb.setIconSize(QSize(16, 16))
        self.addToolBar(tb)
        self.tb_refresh = QAction('刷新', self)
        self.tb_refresh.setToolTip('立即获取最新盘中数据\n· 交易时段：增量刷新（约 0.3 秒），拿到的就是当前这一分钟\n· 非交易时段：直接读本地已存数据')
        self.tb_refresh.triggered.connect((lambda: self.reload(force=False, incremental=True)))
        tb.addAction(self.tb_refresh)
        self.tb_refetch = QAction('重新抓取', self)
        self.tb_refetch.triggered.connect((lambda: self.reload(force=True)))
        self.tb_refetch.setVisible(False)
        self.tb_refetch.setEnabled(False)
        tb.addSeparator()
        tb.addWidget(QLabel(' 回看日期 '))
        self.combo_date = QComboBox()
        self.combo_date.setMinimumWidth(210)
        self.combo_date.setToolTip('选择要回看的交易日（最近 30 个）\n· 实盘：当日实抓的分钟级数据\n· 合成：日级真实总额 + 分钟形态合成\n  （东财接口不提供历史分钟资金流，收盘总额保真）')
        self.combo_date.activated.connect(self.on_date_pick)
        tb.addWidget(self.combo_date)
        tb.addSeparator()
        self.tb_info = QLabel('  尚未加载')
        tb.addWidget(self.tb_info)

    def toggle_theme(self, checked):
        self.theme_name = 'dark' if checked else 'light'
        self.apply_theme()

    def apply_theme(self):
        '''按当前主题重刷全局配色。

★ v1.2.1：配色方向已固定为红涨绿跌（A 股约定），这里不再同步任何
  "方向开关"的勾选状态 —— 原先那段"菜单项 / 工具栏按钮两处勾选态
  互相同步"的逻辑，随这两个控件一起删掉了；切换方法本身也已删除
  （全库无调用方）。若日后要恢复反向配色，只改 coloring() 一处。
'''

        base = THEMES[self.theme_name]
        th = coloring(base)
        _theme_ref['th'] = th
        app = QApplication.instance()
        pal = QPalette()
        pal.setColor(QPalette.Window, QColor(th['card']))
        pal.setColor(QPalette.WindowText, QColor(th['fg']))
        pal.setColor(QPalette.Base, QColor(th['bg']))
        pal.setColor(QPalette.AlternateBase, QColor(th['card']))
        pal.setColor(QPalette.Text, QColor(th['fg']))
        pal.setColor(QPalette.Button, QColor(th['card']))
        pal.setColor(QPalette.ButtonText, QColor(th['fg']))
        pal.setColor(QPalette.Highlight, QColor(th['accent']))
        app.setPalette(pal)
        app.setStyleSheet(build_qss(th))
        for c in self._chart_widgets():
            c.apply_theme(th)
        self.fill_kpi()
        self.fill_all()
        self.fill_special()
        self.render_charts()

    def _set_busy(self, busy):
        '''★ 加载期间禁用全部刷新入口（v1.0.5）：
        菜单/工具栏的「刷新」「重新抓取」在抓取进行中变灰不可点，
        配合进度条给出明确的忙碌反馈，也防止重复触发抓取。'''

        for a in self.act_refresh, self.tb_refresh:
            if a is not None:
                a.setEnabled(not busy)
        self.combo_date.setEnabled(not busy)
        if getattr(self, 'act_backfill', None) is not None and busy:
            self.act_backfill.setEnabled(False)
        elif getattr(self, 'act_backfill', None) is not None:
            bf_busy = self.backfiller is not None and self.backfiller.isRunning()
            self.act_backfill.setEnabled(not bf_busy)
        self.bar.setVisible(busy)

    def current_tag(self):
        '''当前应展示的日期 tag：下拉框选中值优先，默认今日。'''

        tag = self.combo_date.currentData()
        return tag or self.live_tag

    def _refresh_date_combo(self, select_tag=None):
        '''重建回看日期下拉：**只列出本地真正有数据的交易日**。

★ v1.1.5 改动（用户需求「把目前没有的日期都删了，
  但是未来我一天天攒进去，要求能回看」）：
  旧版列出整个 30 日窗口并把缺数据的日期置灰 —— 但那些日期
  永远不会自己长出来（历史分钟资金流接口不提供），
  留着只是噪声。现在直接**只列有数据的**：
    · 实盘日：当日抓取的完整分钟面板（100% 真实）
    · 合成日：日级真实总额 + 分钟形态合成
  每天收盘后自动归档一条，攒满 30 天后挤掉最早的一天
  —— 与 HTML 版的 localStorage 归档同一套滚动逻辑。
'''

        import store
        import archive as _arc
        flow_data = current_data_dir()
        local = set(store.list_local_panels(flow_data))
        rows = sorted(local, reverse=True)
        want = select_tag or self.current_tag()
        self.combo_date.blockSignals(True)
        try:
            self.combo_date.clear()
            weekday = '一二三四五六日'
            for tag in rows:
                try:
                    wd = weekday[datetime.strptime(tag, '%Y%m%d').weekday()]
                except Exception:
                    wd = '?'
                src = store.panel_source(tag, flow_data)
                mark = '合成' if src == 'backfill' else '实盘'
                label = f'{_pretty_date(tag)} 周{wd} · {mark}'
                if tag == self.live_tag:
                    label = f'★ {label}（今日）'
                self.combo_date.addItem(label, userData=tag)
            if self.combo_date.count() == 0:
                self.combo_date.addItem('（暂无本地数据）', userData=None)
                self.combo_date.model().item(0).setEnabled(False)
                self.combo_date.blockSignals(False)
                return
        finally:
            self.combo_date.blockSignals(False)
        try:
            for row in range(self.combo_date.count()):
                if not self.combo_date.itemData(row) == want:
                    continue
                self.combo_date.setCurrentIndex(row)
                break
            else:
                self.combo_date.setCurrentIndex(0)
        finally:
            self.combo_date.blockSignals(False)

    def on_date_pick(self, idx):
        '''用户在下拉框里主动选了一个交易日。'''

        tag = self.combo_date.itemData(idx)
        if not tag:
            return
        self.goto_tag(tag)

    def goto_tag(self, tag):
        '''切到指定交易日（下拉框选择与"补跳暂存日期"共用这一条路径）。

★ v1.2.1：从 on_date_pick 里抽出来，目的是让"加载中暂存的日期"
  （见 load_history / on_data）能与用户手动选择走**完全相同**的分支 ——
  否则补跳路径容易漏掉"切回今日要解锁 _review_locked"这类副作用。
'''

        if not tag:
            return
        if tag == self.live_tag:
            if (self.data or {}).get('date_tag') == self.live_tag:
                return
        if tag == self.live_tag:
            self._review_locked = False
            self.reload(force=False)
            return
        self.load_history(tag)

    def load_history(self, tag):
        '''加载某个历史交易日：与实盘完全相同的渲染管线，只是数据源是本地。'''

        if tag != self.live_tag:
            self._review_locked = True
        if self.worker is not None:
            if self.worker.isRunning():
                self._pending_tag = tag
                self.lbl.setText(f'正在加载中…稍后自动切换到 {_pretty_date(tag)}')
                self.combo_date.blockSignals(True)
                for row in range(self.combo_date.count()):
                    if not self.combo_date.itemData(row) == (self.data or {}).get('date_tag'):
                        continue
                    self.combo_date.setCurrentIndex(row)
                    break
                self.combo_date.blockSignals(False)
                return
        self._set_busy(True)
        self.lbl.setText(f'读取 {_pretty_date(tag)} 历史数据…')
        self.worker = Worker(tag=tag, local_only=True)
        self.worker.progress.connect(self.lbl.setText)
        self.worker.done.connect(self.on_data)
        self.worker.early.connect(self.on_data)
        self.worker.failed.connect(self.on_fail)
        self.worker.start()

    def start_backfill(self, auto=False):
        '''补全前 30 个交易日。auto=True 表示启动后自动触发（每次运行最多一次）。'''

        if self.backfiller is not None and self.backfiller.isRunning():
            if not auto:
                self.lbl.setText('历史补全正在进行中…')
            return
        days30 = list((self.calendar_days or [])[-30:])
        if not days30:
            if not auto:
                QMessageBox.information(self, '补全历史数据', '交易日历尚未就绪（可能网络受限）。\n请先成功加载一次实盘数据，再试。')
            return
        if self.calendar_approx:
            if not auto:
                QMessageBox.information(self, '补全历史数据', '当前只拿到「工作日推断」日历（数据源限流中），\n无法区分节假日，为避免写出错位数据，本次不执行补全。\n\n请稍后再试：日历接口恢复后会自动使用真实交易日历。')
            return
        self.act_backfill.setEnabled(False)
        self.backfiller = BackfillWorker(days30)
        self.backfiller.progress.connect(self.lbl.setText)
        self.backfiller.done.connect(self.on_backfill_done)
        self.backfiller.failed.connect(self.on_backfill_fail)
        self.backfiller.start()
        log_line(f'backfill started ({'auto' if auto else 'manual'}), window={days30[0]}~{days30[-1]}')

    def on_backfill_done(self, stats):
        self.act_backfill.setEnabled(True)
        w, s = stats.get('written', []), stats.get('skipped', [])
        msg = f'历史补全完成：新写入 {len(w)} 天，已存在 {len(s)} 天。' if w else f'历史数据已完整：{len(s)} 天全部就绪。'
        self.lbl.setText(msg)
        log_line(f'backfill ok: written={w} skipped={len(s)} sectors={stats.get('n_sectors')} failed={stats.get('failed')}')
        self._refresh_date_combo()
        if w:
            QMessageBox.information(self, '补全历史数据', f'{msg}\n\n说明：历史日的收盘资金总额为东财真实数据，\n分钟曲线为形态合成（接口不提供历史分钟资金流），\n回看下拉框中以「合成」标注，与「实盘」严格区分。')

    def on_backfill_fail(self, msg):
        self.act_backfill.setEnabled(True)
        self.lbl.setText('历史补全失败 — 可能被数据源限流，请稍后从「工具」菜单重试')
        log_line('BACKFILL FAILED:\n' + msg)

    def start_leader(self, force=False, auto=False):
        '''启动龙头领先反应分析（后台线程）。

★ 触发条件（与 HTML 版「每 5 分钟跑一轮、只分析在榜板块」一致）：
  · 仅实盘日：历史合成日的分钟曲线是合成的，算"谁先动手"没有意义；
  · 同一份数据只跑一次（leader_key 去重），除非 force；
  · **--shot 自检模式：只读缓存、不联网** ——
    联网分析会让表格逐步填充、状态栏不停改写，截图不可复现；
    但完全跳过又会让第四象限在交付截图里永远空着，
    于是这里保留"读缓存"这一步：有缓存就展示（尺寸内容都稳定），
    没缓存就显示等待文案，两种情况都可复现。
'''

        d = self.data or {}
        if not d:
            return
        if (d.get('source') or 'live') == 'backfill' or d.get('view_mode') == 'history':
            if self.leader_rows:
                self.leader_rows = []
                try:
                    self.fill_leader()
                except Exception as e:
                    log_line(f'leader clear on history failed: {e}')
            self.lbl_leader.setText('龙头分析仅对实盘日有效（历史日为合成数据）')
            return
        shot_mode = '--shot' in sys.argv and not force
        # v7.0.0：自动龙头分析限频 —— 原来每来一分钟新数据就重算一轮，
        # 是除刷新之外最大的隐藏请求源（每个待算板块都要单独取个股分钟线）。
        # 180s 的含义：龙头表最多滞后 3 分钟，但请求量降到原来的 1/3 以下；
        # 手动「工具 → 重新分析龙头领先反应」传 force=True，不受此限。
        if auto and not force and not shot_mode:
            _gap = time.time() - float(getattr(self, '_leader_last_ts', 0.0) or 0.0)
            if _gap < LEADER_MIN_GAP_SEC:
                return
        if self.leader_worker is not None and self.leader_worker.isRunning():
            return
        F = d.get('F')
        if F is None:
            return
        last_i = max(0, len(getattr(F, 'times', []) or []) - 1)
        boards, seen_bk = [], set()
        try:
            import salience as _sal
            def _push(rows):
                for r in rows or []:
                    c = r.get('code')
                    if not c:
                        continue
                    if c not in seen_bk:
                        seen_bk.add(c)
                        boards.append(r)

            _push(_sal.score_table(F, last_i, 9, kind='concept', direction='in'))
            _push(_sal.score_table(F, last_i, 9, kind='concept', direction='out'))
            _push(_sal.score_table(F, last_i, 5, kind='industry', direction='in'))
            _push(_sal.score_table(F, last_i, 5, kind='industry', direction='out'))
        except Exception as e:
            log_line(f'leader board build failed: {e}')
            boards = []
        if not boards:
            try:
                _push = None
                for r in (d.get('board') or [])[:12]:
                    boards.append(r)
                for r in (d.get('board_out') or [])[:12]:
                    boards.append(r)
            except Exception:
                boards = []
        if not boards:
            self.lbl_leader.setText('无在榜板块，跳过龙头分析')
            return
        key = d.get('date_tag'), len(getattr(F, 'times', []) or [])
        if not force:
            if self.leader_key == key and self.leader_rows:
                return
        self.leader_key = key
        self._leader_tag = d.get('date_tag')
        cached, todo = [], list(boards)
        try:
            import leader as _ld
            cached, todo = _ld.from_cache(d.get('date_tag'), boards, current_data_dir())
        except Exception as e:
            log_line(f'leader cache read skipped: {e}')
        if cached:
            self.leader_rows = cached
            self.fill_leader()
            log_line(f'leader cache hit: {len(cached)} boards')
        if shot_mode:
            if not cached:
                self.lbl_leader.setText('等待分析…（首次约需 10~30 秒，后台进行）')
            return
        if not todo:
            self.lbl_leader.setText(f'已分析 {len(cached)} 个在榜板块（缓存）· 领先′ 为正 = 个股先动手')
            return
        self.lbl_leader.setText(f'龙头分析中…（{len(todo)} 个待算' + (f'，{len(cached)} 个已用缓存' if cached else '') + '）')
        payload = {'times': list(getattr(F, 'times', []) or []), 'codes': list(getattr(F, 'codes', []) or []), 'names': dict(getattr(F, 'names', {}) or {}), 'V': getattr(F, 'V', None), 'boards': todo, 'tag': d.get('date_tag')}
        if payload['V'] is None:
            return
        self.leader_worker = LeaderWorker(payload)
        self.leader_worker.progress.connect(self.lbl_leader.setText)
        self.leader_worker.done.connect(self.on_leader_done)
        self.leader_worker.failed.connect(self.on_leader_fail)
        self.leader_worker.start()
        self._leader_last_ts = time.time()   # v7.0.0：记录本次自动分析时间
        log_line(f'leader analysis started, boards={len(todo)} (cached={len(cached)})')

    def on_leader_done(self, rows):
        rows = rows or []
        if self.leader_rows:
            by_code = {r.get('code'): r for r in self.leader_rows}
            for r in rows:
                by_code[r.get('code')] = r
            rows = list(by_code.values())
        self.leader_rows = rows
        try:
            import leader as _ld
        except Exception as e:
            log_line(f'leader cache write skipped: {e}')
        try:
            ok_rows = [r for r in rows if r.get('ok')]
            if ok_rows:
                n = _ld.save_cache(getattr(self, '_leader_tag', None) or (self.data or {}).get('date_tag'), ok_rows, current_data_dir())
                if n:
                    log_line(f'leader cache saved: {n} boards')
        except Exception as e:
            log_line(f'leader cache write skipped: {e}')
        ok = sum((1 for r in self.leader_rows if r.get('ok')))
        self.lbl_leader.setText(f'已分析 {len(self.leader_rows)} 个在榜板块（其中 {ok} 个拿到龙头）· 领先′ = 板块拐点 − 个股反应，正数=个股先动手')
        self.fill_leader()
        try:
            self.fill_watch()
        except Exception:
            pass
        log_line(f'leader analysis ok: rows={len(self.leader_rows)} with_leader={ok}')

    def on_leader_fail(self, msg):
        self.lbl_leader.setText('龙头分析失败 — 可能被数据源限流，稍后可从「工具」菜单重试')
        log_line('LEADER FAILED:\n' + msg)

    def fill_leader(self):
        '''把龙头分析结果填进第四象限的表格。'''

        rows = self.leader_rows or []
        out = []
        for r in rows:
            if not r.get('ok'):
                continue
            up = (r.get('up') or [{}])[0]
            dn = (r.get('down') or [{}])[0]
            out.append([str(r.get('name', ''))[:12], f'{float(r.get('net', 0) or 0):+.1f}', str(up.get('name', '—'))[:10], f'{float(up.get('avg_lead', 0) or 0):.1f}' if up else '—', f'{up.get('hits', 0)}/{up.get('n', 0)}' if up else '—', str(dn.get('name', '—'))[:10], f'{float(dn.get('avg_lead', 0) or 0):.1f}' if dn else '—', f'{dn.get('hits', 0)}/{dn.get('n', 0)}' if dn else '—'])
            continue
        out.sort(key=(lambda x: -abs(_fnum(x[1]))))
        try:
            fill_table(self.t_leader, out)
            return
        except Exception:
            return

    def reload(self, force=False, incremental=False):
        '''重新加载数据。

★★ v2.0.1：「刷新」的语义统一为 —— **立即拿到最新数据**。

  force       —— True 走全量重抓（1000 次请求）。这是**内部**语义：
                 首次建表、时间轴缺口补齐、自检脚本会用到。
                 界面入口「重新抓取」已按用户要求移除（并入「刷新」）。
  incremental —— True 表示"允许走增量通道取最新"。界面上的
                 刷新(F5) / 工具栏「刷新」/ 自动刷新 全部传 True。

至于"这次到底要不要联网、走全量还是增量" —— 由 Worker 内部的
决策树按「是否交易时段 / 缓存多新 / 时间轴缺口多大」判定，
界面层不再自己猜。这是修掉"点刷新有时新、有时还是旧数据"的关键：
旧版把判定散在三个分支里，同一个按钮走哪条路取决于调用参数。
'''

        if self.worker is not None and self.worker.isRunning():
            self.lbl.setText('正在加载中，请稍候…')
            return
        self._set_busy(True)
        if incremental and not force:
            self.lbl.setText('获取最新盘中数据…')
        else:
            self.lbl.setText('正在重新抓取全部数据…' if force else '正在准备数据…')
        self.worker = Worker(force=force, incremental=incremental and not force)
        self.worker.progress.connect(self.lbl.setText)
        self.worker.done.connect(self.on_data)
        self.worker.early.connect(self.on_data)
        self.worker.failed.connect(self.on_fail)
        self.worker.start()

    def _latest_local_panel(self):
        """返回本地最近一个有完整三件套（panel json / panel npy / index json）的交易日 tag。"""
        try:
            data_dir = current_data_dir()
            tags = []
            for name in os.listdir(data_dir):
                if not (name.startswith('panel_') and name.endswith('.npy')):
                    continue
                tag = name[6:-4]
                if not (len(tag) == 8 and tag.isdigit()):
                    continue
                ok = all(os.path.exists(os.path.join(data_dir, f'{kind}_{tag}.{ext}'))
                         for kind, ext in (('panel', 'json'), ('panel', 'npy'), ('index', 'json')))
                if ok:
                    tags.append(tag)
            return max(tags) if tags else None
        except Exception:
            return None

    def on_fail(self, msg):
        '''失败时给用户看得懂的提示；原始堆栈只进日志，不弹窗。

★ v1.1.6 补两件事（原来只改状态栏文字，界面其余部分毫无反应）：
  ① 图表区从「数据加载中…」切到**错误态**占位 ——
     否则用户看到的是"还在转圈"，分不清是卡住还是已经失败；
  ② 首次加载失败时清空/占位图表，避免它们停在旧数据上
     —— "状态栏说失败、图还在画昨天的数据"最容易误导。
     注意：仅在**尚无有效数据**时处理；已有数据后的刷新失败，
     保留旧数据比清成空白更有用。

★ v1.2.1：失败详情的去处调整（「数据状态」页已删除）：
  · 完整文本写入 self.status_text（帮助 →「运行状态」可查看）；
  · 关键原因同时写进日志文件；
  · 界面侧只保留状态栏一行 + 弹窗里的一句话原因。
  原先末尾那句 `setCurrentIndex(tabs.count()-1)`（跳到最后一页
  看原因）必须去掉 —— 删掉数据状态页后，count()-1 变成了
  「实时榜单」，失败时会把用户莫名其妙甩到榜单页且不报错。
'''

        self._set_busy(False)
        # v7.0.0：连续失败计数 + 自动刷新退避（手动 F5 不受影响）。
        #   · _fail_streak 封顶 4，对应最长 16 倍；再被 _arm_auto 的 600s 上限截断。
        #   · 只有自动刷新开着时才重排定时器：手动刷新失败不应该改变自动节奏。
        #   · 重排发生在 _auto_tick 已经排过一轮之后，等于用更长的间隔覆盖掉
        #     刚排的那一轮，这样失败后不会按原周期继续打。
        try:
            self._fail_streak = min(int(getattr(self, '_fail_streak', 0)) + 1, 4)
            if getattr(self, '_auto_on', False):
                self._arm_auto()
            log_line(f'refresh failed streak={self._fail_streak}')
        except Exception:
            pass
        log_line('LOAD FAILED:\n' + msg)
        # ★ v7.0.1 热修：**不再自动加载旧演示数据**。
        #   旧逻辑会在今日面板缺失时，把本地最近的 2026-09-22 演示面板
        #   直接摆出来，顶栏还写着「实盘」，用户会以为程序拿 9 月数据
        #   冒充今天。现在今日面板（20261210）已随包内置；失败就明确报错，
        #   由用户决定是否从「回看日期」手动查看历史，绝不擅自切日期。
        self.lbl.setText('加载失败 — 请检查网络后按 F5 重试')
        if not (self.data or {}).get('F'):
            try:
                for c in self._chart_widgets():
                    c.blank('数据加载失败\n（帮助 → 运行状态 可看详情 · 按 F5 重试）')
                self.lbl_leader.setText('数据加载失败，龙头分析未运行')
            except Exception:
                pass
        head = msg.splitlines()[0] if msg else ''
        if 'ModuleNotFoundError' in msg or 'ImportError' in msg:
            reason = '程序组件缺失（打包不完整）'
        elif 'getaddrinfo' in msg or 'Name or service' in msg or 'URLError' in msg:
            reason = '无法连接数据源（本机网络或 DNS 异常）'
        elif '板块清单为空' in msg or '未取到任何板块数据' in msg:
            reason = '数据源无响应或接口变更（可能被限流）'
        elif 'PermissionError' in msg:
            reason = '缓存目录不可写'
        else:
            reason = '数据加载过程中出现异常'
        detail = '\n'.join(['数据加载失败', '====================================================', '', f'【原因】{reason}', '', '【建议】', '  1. 确认本机可以正常访问互联网；', '  2. 按 F5 重试（「刷新」会自动去取最新数据，无需其他操作）；', '  3. 若为非交易时段，数据源可能尚未生成当日分钟数据，', '     此时显示的是最近一个有数据的交易日，属正常现象。', '', '【缓存目录】', f'  {app_data_dir()}', '', '【日志文件】', f'  {app_log_path()}', '', '【技术细节】（排查用，可直接忽略）', '----------------------------------------------------', msg])
        self.status_text = detail
        log_line(f'LOAD FAILED reason: {reason}')
        QMessageBox.warning(self, '数据加载失败', f'{reason}\n\n按 F5 可重试。\n详细原因见 帮助 →「运行状态」，或日志文件。')

    def on_data(self, d):
        _early = bool(d.get('_early'))
        if not _early:
            # v7.0.0：只有**完整**成功才复位退避。
            # _early 是"先给一版数据、后台还在补缺口"的中间态，
            # 把它算成功会让失败退避被提前清零，又回到高频重试。
            self._fail_streak = 0
        self.data = d
        if not _early:
            self._set_busy(False)
        n1, n2 = d.get('n_sectors', 0), d.get('n_minutes', 0)
        tag = _pretty_date(d.get('date_tag', ''))
        src = d.get('source') or 'live'
        src_cn = '合成' if src == 'backfill' else '实盘'
        is_live_view = src != 'backfill' and d.get('view_mode') != 'history'
        mode_cn = '' if is_live_view else ' · 历史回看'
        _times = d.get('times') or []
        last_hm = str(_times[-1]) if _times else ''
        upd_hm = datetime.now().strftime('%H:%M:%S')
        self.lbl.setText(f'就绪 · {n1} 个板块 · {n2} 个分钟点' + (f' · 分时到 {last_hm}' if last_hm else '') + (f' · 数据 {tag}（{src_cn}）' if tag else '') + mode_cn + f' · 更新于 {upd_hm}')
        if _early:
            self.lbl.setText(self.lbl.text() + ' · 正在后台补齐缺失分钟…')
        self.tb_info.setText(f'  板块 {n1}   分钟点 {n2}' + (f'   分时到 {last_hm}' if last_hm else '') + (f'   数据日 {tag}（{src_cn}）' if tag else ''))
        log_line(f'loaded ok · sectors={n1} minutes={n2} source={src} tag={d.get('date_tag')} times={(d.get('times') or ['?'])[0]}~{(d.get('times') or ['?'])[-1]}')
        if d.get('calendar_days'):
            self.calendar_days = list(d['calendar_days'])
            self.calendar_approx = bool(d.get('calendar_approx'))
            if self.calendar_approx:
                log_line('calendar is approx (weekday fallback)')
        self._refresh_date_combo(select_tag=d.get('date_tag'))
        _t0 = time.perf_counter()
        try:
            self.fill_kpi()
        except Exception as _e:
            log_line(f'fill_kpi failed: {type(_e).__name__}: {_e}')
        _t1 = time.perf_counter()
        try:
            self.fill_all()
        except Exception as _e:
            log_line(f'fill_all failed: {type(_e).__name__}: {_e}')
        _t2 = time.perf_counter()
        try:
            self.render_charts(only_visible=not _env_render_all())
        except Exception as _e:
            log_line(f'render_charts failed: {type(_e).__name__}: {_e}')
        _t3 = time.perf_counter()
        log_line(f'on_data UI · fill={(_t1 - _t0) * 1000:.0f}ms+{(_t2 - _t1) * 1000:.0f}ms charts={(_t3 - _t2) * 1000:.0f}ms since_boot={(_t3 - T_BOOT) * 1000:.0f}ms dirty={sorted(getattr(self, '_charts_dirty', [])) or '[]'}')
        _pend = getattr(self, '_pending_tag', None)
        if _pend and _pend != d.get('date_tag'):
            self._pending_tag = None
            QTimer.singleShot(0, (lambda t=_pend: self.goto_tag(t)))
        elif _pend:
            self._pending_tag = None
        if is_live_view and not _early:
            try:
                import archive as _arc
                res = _arc.maybe_archive(d.get('date_tag'), len(d.get('times') or []), d.get('n_sectors', 0), src, current_data_dir())
                if res and res.get('action') in ('add', 'update'):
                    if res.get('ok'):
                        log_line(f'archived {d.get('date_tag')}: {res['action']} total={res['total']} evicted={res.get('evicted')}')
                    else:
                        self._archive_warn = f'{d.get('date_tag')} 归档写入失败 —— 请检查 {app_data_dir()} 是否可写（磁盘满/只读/被占用）'
                        log_line(f'archive WRITE FAILED ({d.get('date_tag')}): action={res['action']} —— 归档未能落盘')
            except Exception as e:
                log_line(f'archive skipped: {e}')
        if is_live_view and not _early:
            self.start_leader(auto=True)
        self.show_status()
        try:
            self.fill_open_pages()
        except Exception as _e:
            log_line(f'fill_open_pages failed: {type(_e).__name__}: {_e}')

    def fill_kpi(self):
        '''填充总览顶部 6 张指标卡 —— 流入与流出必须同时呈现。'''

        d = self.data
        th = coloring(THEMES[self.theme_name])
        m = d.get('market') or {}
        times = d.get('times') or []
        rng = f'{times[0]}–{times[-1]}' if times else ''
        pct = m.get('index_pct')
        pct_all = None
        try:
            rows = d.get('index_all') or []
            if rows:
                base = float(rows[0][1])
                cur = float(rows[-1][1])
                if base:
                    pct_all = (cur - base) / base * 100
        except Exception:
            pct_all = None
        sub_idx = rng
        if pct_all is not None:
            sub_idx = f'上证 {pct:+.2f}%  ·  全A {pct_all:+.2f}%' if pct is not None else f'全A {pct_all:+.2f}%'
        if pct is None and pct_all is None:
            self.kpi_index.set_value('—', rng)
        elif pct is None:
            self.kpi_index.set_value(f'{pct_all:+.2f}%', f'东财全A（上证缺）  {rng}', color=th['up'] if pct_all >= 0 else th['dn'])
        else:
            self.kpi_index.set_value(f'{pct:+.2f}%', sub_idx, color=th['up'] if pct >= 0 else th['dn'])
        n_in, n_out = m.get('n_in', 0), m.get('n_out', 0)
        n_tot = max(1, m.get('n_total', 0))
        self.kpi_in.set_value(f'{n_in} 个', f'占比 {n_in / n_tot * 100:.0f}%  合计 {m.get('sum_in', 0):+.0f} 亿', color=th['up'])
        self.kpi_out.set_value(f'{n_out} 个', f'占比 {n_out / n_tot * 100:.0f}%  合计 {m.get('sum_out', 0):+.0f} 亿', color=th['dn'])
        net = m.get('net_total', 0)
        self.kpi_net.set_value(f'{net:+.1f} 亿', f'流入 {m.get('sum_in', 0):+.0f} / 流出 {m.get('sum_out', 0):+.0f}', color=th['up'] if net >= 0 else th['dn'])
        ti = (m.get('top_in') or [None])[0] or {}
        to = (m.get('top_out') or [None])[0] or {}
        if ti:
            self.kpi_top_in.set_value(f'{ti.get('net', 0):+.1f} 亿', str(ti.get('name', ''))[:12], color=th['up'])
        else:
            self.kpi_top_in.set_value('—', '无净流入板块')
        if to:
            self.kpi_top_out.set_value(f'{to.get('net', 0):+.1f} 亿', str(to.get('name', ''))[:12], color=th['dn'])
            return
        self.kpi_top_out.set_value('—', '无净流出板块')

    def _fmt_rows(self, rows):
        out = []
        for k, r in enumerate(rows, 1):
            out.append([k, r.get('name', ''), f'{r.get('net_yi', 0):+.2f}', f'{r.get('d5_yi', 0):+.2f}', f'{r.get('salience', r.get('score', 0)):.2f}' if isinstance(r.get('salience', r.get('score', 0)), (int, float)) else ''])
        return out

    def _net_color(self, row, idx=2):
        '''按 `row[idx]` 的数值正负取涨跌色。

★ v2.0.1：列索引用参数传（原先写死 row[2]）。
  实时榜单的累积池表在 v2.0.1 插入了「龙头选手」列，
  净额从第 2 列挪到第 3 列 —— 写死索引会让那一列按题材名的
  长度去判红绿（金额列还在、颜色却完全错），而且不报错。
'''

        try:
            c = coloring(THEMES[self.theme_name])
            if _fnum(row[idx]) >= 0:
                return QColor(c['up'])
            return QColor(c['dn'])
        except Exception:
            return

    def _leader_map(self):
        '''板块 → 龙头选手名。两个来源，优先级从高到低：

  ① **leader 领先反应**（`leader_rows`）：板块在拐点上**最先动手**的那只。
     语义更精细（回答"谁先动"），但只覆盖在榜的少量板块 ——
     它是网络密集任务（22 个板块 ≈ 250 次请求 / 42 秒），只能抽样跑。
  ② **快照领涨股**（`spot_leaders`，来自 flowdata 的 f128 字段）：
     覆盖**全部板块**、随每次刷新更新、零额外请求。

实现上 ② 先铺底、① 后写覆盖 —— 用户问的是"这个板块现在的龙头是谁"，
覆盖面优先；"拐点上先动手"是更细的追问，有则更好、没有也不影响。

★ 不编造：两个来源都没有该板块时不写入映射，界面显示「—」。
'''

        out = {}
        for secid, v in ((self.data or {}).get('spot_leaders') or {}).items():
            if not isinstance(v, dict):
                continue
            nm = str(v.get('lead') or '')
            if nm:
                out[str(secid)] = nm
                if str(secid).startswith('90.'):
                    out[str(secid)[3:]] = nm
        for r in self.leader_rows or []:
            if not r.get('ok'):
                continue
            ups = r.get('up') or []
            nm = (ups[0].get('name') if ups else '') or ''
            if not nm:
                continue
            if r.get('code'):
                out[str(r['code'])] = nm
            if r.get('name'):
                out[str(r['name'])] = nm
        return out

    def fill_watch(self):
        '''把累积池铺进「实时榜单」页（v1.1.7，v2.0.1 增列）。

★ v2.0.1 列结构变化（用户要求）：
    旧： # / 板块概念 / 净额 / 辨识度 / 首次 / 最近 / 入选原因
    新： 序号 / 板块概念 / **龙头选手** / 净额 / 辨识度 / 首次 / 最近 / 入选原因
  · 「#」改称「序号」（与中文界面其余部分一致）；
  · 新增「龙头选手」= 该板块拐点上先动手的那只个股
    （取自龙头领先反应分析，未分析到显示「—」，不编造）。

着色口径：
  · 净额列 —— 跟随涨跌配色（注意列号已因插列而变，走 _net_color(row, 3)）；
  · 板块名列 —— 本轮**新进**的用强调色（accent），已在池中的用常态色，
    这样"盘中突发被追加进来"的那几条一眼就能挑出来（用户原话：
    「这样子就能清晰看到异动的板块和概念」）。
'''

        d = self.data or {}
        rows = d.get('watch') or []
        th = coloring(THEMES[self.theme_name])
        lmap = self._leader_map()
        def _leader_of(r):
            for k in str(r.get('code') or ''), str(r.get('name') or ''):
                if not k:
                    continue
                if k in lmap:
                    return lmap[k]
            return '—'

        disp = []
        for r in rows:
            nm = str(r.get('name', ''))
            if r.get('is_new'):
                nm = '▲ ' + nm
            disp.append([r.get('rank', ''), nm, _leader_of(r), f'{float(r.get('net_yi', 0) or 0):+.2f}', f'{float(r.get('salience', 0) or 0):.2f}', str(r.get('first_time', '')), str(r.get('last_time', '')), str(r.get('reason', ''))])
        def _name_col(row):
            c = dict(th)
            return QColor(c['accent' if row[1].startswith('▲') else 'fg'])

        def _leader_col(row):
            return QColor(th['fg' if row[2] not in ('', '—') else 'muted'])

        fill_table(self.t_watch, disp, {1: _name_col, 2: _leader_col, 3: (lambda row: self._net_color(row, 3))})
        n_all, n_in, n_out, n_ev = (list(d.get('watch_stats') or []) + [0, 0, 0, 0])[:4]
        note = d.get('pool_note') or ''
        rnd = d.get('watch_rounds') or 0
        upd = d.get('watch_updated') or ''
        if rows:
            self.lbl_watch.setText(f'累计 {n_all} 个（流入 {n_in} / 流出 {n_out}）· 其中盘口异动追加 {n_ev} 个 · 已刷新 {rnd} 轮' + (f' · 最近一轮 {upd}' if upd else '') + (f' · {note}' if note else ''))
        else:
            self.lbl_watch.setText(d.get('watch_err') or note or '尚无榜单数据（等待首轮加载）')
        self.lbl_watch_leg.setText('▲ 新进 = 本轮刚追加　·　原因 = 入选依据（首个原因＋后续追加）　·　首次/最近 = 入选时刻与最近一次触发时刻')
        base_cols = {2: self._net_color, 3: self._net_color}
        fill_table(self.t_wb_in, self._fmt_rows(d.get('watch_base_in') or []), base_cols)
        fill_table(self.t_wb_out, self._fmt_rows(d.get('watch_base_out') or []), base_cols)
        fill_table(self.t_wb_d5in, self._fmt_rows(d.get('watch_d5_in') or []), base_cols)
        fill_table(self.t_wb_d5out, self._fmt_rows(d.get('watch_d5_out') or []), base_cols)

    def fill_all(self):
        '''把所有表格铺满数据 —— 按区块调度，**每块独立容错**。

★★ v2.0.1 重构（起因是一个被 --shot 自检抓出来的真实 bug）：
  【bug】原代码在本函数内用 `th` 表示「题材簇列表」
      （`th = d.get("themes") or []`），而全代码库的惯例是
      `th` = 主题色字典（`coloring(THEMES[...])`）。
      本版新增的雷达填充沿惯例写了 `th["accent"]` ——
      实际拿到的是**列表的下标访问**，抛 TypeError。
  【为什么难发现】Qt 信号槽里抛出的异常只打到 stderr、
      不会中断事件循环，于是：on_data 从那一行往后**全部不执行**
      → 图表不画、暂存日期不补跳、连耗时日志都不写。
      界面上只剩"数据加载中…"的占位，日志里一条错误都没有。
  【两层修法】
      ① 列表改名 `themes_rows`（消除与"主题色 th"惯例的冲突 ——
         同名不同义是本项目最容易反复踩的一类坑）；
      ② 每个区块各自 try/except + 记日志：任何一块失败都不再
         连累其它块，且**必然在日志里留下痕迹**。
'''

        d = self.data
        th = coloring(THEMES[self.theme_name])
        cols = {2: self._net_color, 3: self._net_color}
        def _seg(label, fn):
            try:
                fn()
                return
            except Exception as e:
                log_line(f'fill_all·{label} failed: {type(e).__name__}: {e}')

        def _boards():
            fill_table(self.t_in, self._fmt_rows(d.get('board') or []), cols)
            fill_table(self.t_out, self._fmt_rows(d.get('board_out') or []), cols)

        _seg('辨识度榜', _boards)
        _seg('实时榜单', self.fill_watch)
        def _industry():
            ind = d.get('industry') or {}
            fill_table(self.t_ind_in, self._fmt_rows(ind.get('in') or []), cols)
            fill_table(self.t_ind_out, self._fmt_rows(ind.get('out') or []), cols)

        _seg('行业概况', _industry)
        def _events():
            ev = d.get('events') or []
            fill_table(self.t_ev, [[e.get('time', ''), e.get('type', ''), e.get('name', ''), e.get('desc', ''), f'{_fnum(e.get('strength'), 0):.1f}'] for e in ev])

        _seg('实时事件', _events)
        _seg('题材簇', self._fill_themes)
        _seg('关键节点', self._fill_keynodes)
        _seg('异动雷达', self._fill_radar)

    def _fill_keynodes(self):
        '''全天关键节点（时间倒序，口径见 salience.timeline_summary）。'''

        d = self.data
        fill_table(self.t_kn, [[r.get('time', ''), r.get('type', ''), r.get('name', ''), r.get('desc', ''), f'{_fnum(r.get('strength'), 0):.1f}'] for r in d.get('timeline') or []])

    def _fill_radar(self):
        '''异动雷达两张表（问题十）。

列：序号 / 题材 / 净额(亿) / 5分钟(亿) / z / 雷达分 / 识别原因
着色：两个金额列跟随涨跌色；「雷达分」用强调色（它是本页的主排序依据）；
      「识别原因」用弱色 —— 它是说明性文字，不该和金额抢注意力。
'''

        d = self.data
        th = coloring(THEMES[self.theme_name])
        def _rows(rows):
            out = []
            for k, r in enumerate(rows or [], 1):
                out.append([k, str(r.get('name', '')), f'{_fnum(r.get('net_yi'), 0):+.2f}', f'{_fnum(r.get('d5_yi'), 0):+.2f}', f'{_fnum(r.get('z'), 0):+.2f}', f'{_fnum(r.get('anomaly'), 0):.3f}', str(r.get('why', ''))])
            return out

        accent = QColor(th['accent'])
        muted = QColor(th['muted'])
        colmap = {2: (lambda row: self._net_color(row, 2)), 3: (lambda row: self._net_color(row, 3)), 5: (lambda row: accent), 6: (lambda row: muted)}
        fill_table(self.t_radar_in, _rows(d.get('radar_in')), colmap)
        fill_table(self.t_radar_out, _rows(d.get('radar_out')), colmap)

    def _fill_themes(self):
        '''题材簇两张表（流向 / 流出分开，避免流出被绝对值挤到看不见）。'''

        d = self.data
        themes_rows = d.get('themes') or []
        thc = coloring(THEMES[self.theme_name])
        def _nm(x):
            if isinstance(x, dict):
                return str(x.get('name') or x.get('code') or '')
            return str(x)

        def _row(c, idx):
            mem = c.get('members') or []
            names = '、'.join((_nm(m) for m in mem[:12]))
            try:
                tot = f'{float(c.get('total_yi', 0)):+.2f}'
            except Exception:
                tot = str(c.get('total_yi', ''))
            try:
                sh = f'{float(c.get('lead_share', 0)) * 100:.0f}%'
            except Exception:
                sh = '—'
            return [str(c.get('seed') or c.get('core') or f'簇{idx}'), c.get('n_members', len(mem) if isinstance(mem, list) else ''), tot, sh, names]

        rows_in, rows_out = [], []
        for i, c in enumerate(themes_rows, 1):
            if not isinstance(c, dict):
                rows_in.append([str(c)[:60], '', '', '', ''])
                continue
            try:
                neg = float(c.get('total_yi', 0)) < 0
            except Exception:
                neg = False
            (rows_out if neg else rows_in).append(_row(c, i))
        rows_in.sort(key=(lambda r: -_fnum(r[2])))
        rows_out.sort(key=(lambda r: _fnum(r[2])))
        def _conc_col(row, base):
            try:
                strong = float(str(row[3]).rstrip('%')) >= 50
            except Exception:
                strong = False
            return QColor(base if strong else thc['sub'])

        up, dn = thc['up'], thc['dn']
        fill_table(self.t_th_in, rows_in, {2: (lambda row: QColor(up)), 3: (lambda row: _conc_col(row, up))})
        fill_table(self.t_th_out, rows_out, {2: (lambda row: QColor(dn)), 3: (lambda row: _conc_col(row, dn))})

    def render_charts(self, only_visible=False):
        '''绘制全部图表。

★★ v2.0.1：新增 `only_visible` —— **按页延迟绘制**。
  首屏（on_data）只画当前可见页的图，其余记入 self._charts_dirty，
  等用户切到那一页时由 on_tab_changed 补画。
  为什么这么改、以及为什么"数据处理不是瓶颈"见 CHART_PAGE 的说明。
'''

        if not getattr(self, '_charts_ready', False):
            self._materialize_charts()
        d = self.data
        if not d:
            return
        F = d.get('F')
        m = d.get('market') or {}
        times = d.get('times') or []
        cur_page = ''
        try:
            if self.tabs.count() and self.tabs.currentIndex() >= 0:
                cur_page = self.tabs.tabText(self.tabs.currentIndex())
        except Exception:
            cur_page = ''
        self._charts_dirty = set()
        def _should(name, page):
            '''该图是否现在就画？不画则登记为脏，切页时补。'''

            if only_visible and page != cur_page:
                self._charts_dirty.add(name)
                return False
            return True

        if _should('ch_index', '市场全景'):
            idx = []
            try:
                raw = getattr(F, 'index', None) or []
                for r in raw:
                    if not isinstance(r, (list, tuple)):
                        continue
                    if len(r) >= 2:
                        idx.append((str(r[0]), float(r[1])))
            except Exception:
                idx = []
            idx_all = []
            try:
                for r in d.get('index_all') or []:
                    if not isinstance(r, (list, tuple)):
                        continue
                    if len(r) >= 2:
                        idx_all.append((str(r[0]), float(r[1])))
            except Exception:
                idx_all = []
            if idx or idx_all:
                self.ch_index.plot(idx, idx_all)
            elif (d.get('source') or 'live') == 'backfill':
                self.ch_index.blank('历史日指数行情不可得\n（接口限制 · 资金流数据不受影响）')
            else:
                self.ch_index.blank()
        if _should('ch_flow', '市场全景'):
            self.ch_flow.plot(m.get('top_in') or [], m.get('top_out') or [], topn=10)
        if _should('ch_fan', '总览'):
            series = []
            try:
                half = FAN_TOP_N // 2
                for direction, rows in ('in', m.get('in_list') or []), ('out', m.get('out_list') or []):
                    for r in rows[:half]:
                        series.append({'name': r.get('name', ''), 'series': r.get('series') or [], 'net': r.get('net', 0), 'direction': direction, 'times': times})
            except Exception:
                series = []
            if not series:
                try:
                    for r in (d.get('board') or [])[:8]:
                        code = r.get('code')
                        if code is None or code not in F.codes:
                            continue
                        j = F.codes.index(code)
                        series.append({'name': r['name'], 'series': [float(x) for x in F.V[:, j]], 'net': r.get('net_yi', 0), 'direction': 'in', 'times': times})
                except Exception:
                    series = []
            self.ch_fan.plot(series)
        if _should('ch_lead', '主角更替'):
            self.ch_lead.plot(d.get('leaders') or [])
        if _should('ch_stage', '阶段对比'):
            self.ch_stage.plot(d.get('stages') or [])
        if _should('ch_theme', '题材簇'):
            try:
                self.ch_theme.plot(d.get('themes') or [])
            except Exception:
                pass
        self.ch_fan.hover_cb = self.on_fan_hover
        self.lbl_fan_tip.setText('时点数据 · 鼠标移到曲线上查看任意分钟')

    def on_tab_changed(self, idx):
        '''切页时补画该页的图表（★ v2.0.1 按页延迟绘制）。

        只在确有脏图时才动作 —— 每次切页都重画会让切页变卡，
        而"这一页的图本来就是最新的"时重画毫无收益。
        '''

        dirty = getattr(self, '_charts_dirty', None)
        if not dirty:
            return
        try:
            name = self.tabs.tabText(idx)
        except Exception:
            pass
        else:
            if any((p == name for _n, p in CHART_PAGE if _n in dirty)):
                self.render_charts(only_visible=True)
                log_line(f'lazy render · page={name} still_dirty={sorted(getattr(self, '_charts_dirty', []))}')
                return

    def on_fan_hover(self, i, hm):
        '''鼠标停在曲线的第 i 分钟 → 总览页一行时点摘要（v2.0.6 精简版）。

★★ v2.0.6：原「时点数据面板」（市场全景页的独立模块）已删除，
  悬停联动的主体现改为**曲线右端标签**——鼠标指到哪一分钟，
  每条曲线的标签就实时切换成该分钟的数值（FanChart._apply_hover_labels
  内部自管，不走本回调，也不再有 score_table 的每分钟重算）。
  本方法只剩一件事：把总览页曲线下方那一行摘要同步成当前时点。
'''

        times = (self.data or {}).get('times') or []
        hm_now = hm or (times[i] if 0 <= i < len(times) else '')
        try:
            self.lbl_fan_tip.setText(f'时点 {hm_now} · 右端标签已切换为该分钟数据 · 移出恢复收盘值')
            return
        except Exception:
            return

    def show_status(self):
        '''生成「运行状态与说明」长文，缓存到 self.status_text。

★ v1.2.1：原先它把文本直接写进「数据状态」页的 QTextBrowser。
  该页已删除，改为**只生成文本并缓存** ——
  查看入口移到 帮助菜单 →「运行状态」（弹只读对话框，内容完全一致）。
  这样删掉的只是一个常驻页签，诊断信息一条没少。
'''

        d = self.data
        F = d.get('F')
        src = d.get('source') or 'live'
        src_cn = '合成（日级真实总额 + 分钟形态合成）' if src == 'backfill' else '实盘'
        try:
            import store
            _ddir = current_data_dir()
            local = store.list_local_panels(_ddir)
            n_bf = sum((1 for t in local if store.panel_source(t, _ddir) == 'backfill'))
            n_live = len(local) - n_bf
        except Exception:
            n_live, n_bf, local = 0, 0, []
        try:
            import archive as _arc
            arc_note = _arc.summary(current_data_dir())
        except Exception:
            arc_note = '（归档模块未就绪）'
        cal = self.calendar_days or []
        lines = [f'资金流向 · 纯原生桌面版 v{VERSION}', '====================================================', '', '【实现方式】', '  GUI 框架   : PySide6 (Qt Widgets) —— 原生控件', '  图表绘制   : matplotlib (QtAgg 后端) —— 原生画布', '  浏览器依赖 : 无（不含 WebView / HTML / CSS / JS）', '', '【数据来源】', '  东方财富公开接口', '  板块清单  /api/qt/clist/get', '  分钟资金流 /api/qt/stock/fflow/kline/get?klt=1（仅当日）', '  日级资金流 /api/qt/stock/fflow/daykline/get（历史补全锚点）', '', '【历史存储与交易日历】（v1.1.0 起，v1.1.5 对齐 HTML 版归档）', f'  交易日历   : {len(cal)} 天' + (f'（{_pretty_date(cal[0])} ~ {_pretty_date(cal[-1])}）' if cal else '（未就绪）'), '  回看窗口   : 最近 30 个交易日（超出窗口的最早数据自动删除）', f'  本地已存   : {len(local)} 天（实盘 {n_live} / 合成 {n_bf}）', f'  收盘归档   : {arc_note}', '  归档机制   : 每个交易日一条记录，滚动 30 天；新的一天挤掉最早的一天。', '              回看下拉只列出**本地真正有数据**的日期。', '  合成说明   : 历史日收盘总额为真实数据，分钟曲线为形态合成；', '              历史日指数分钟行情接口不可得，总览页该图显示占位。', '', '【本次加载】', f'  板块数     : {d.get('n_sectors', 0)}', f'  分钟点数   : {d.get('n_minutes', 0)}', f'  数据日期   : {_pretty_date(d.get('date_tag', ''))}（{src_cn}）（缓存按交易日隔离，跨日自动重抓）', f'  时间范围   : {(d.get('times') or ['?'])[0]} ~ {(d.get('times') or ['?'])[-1]}', f'  榜单条数   : {len(d.get('board') or [])}', f'  事件数     : {len(d.get('events') or [])}', f'  题材簇     : 流入 {d.get('n_theme_in', 0)} + 流出 {d.get('n_theme_out', 0)}（合计 {len(d.get('themes') or [])}）', f'  关键节点   : {len(d.get('timeline') or [])}', '  实时榜单   : ' + (lambda st: f'累计 {st[0]} 个（流入 {st[1]} / 流出 {st[2]}）· 异动追加 {st[3]} 个 · 已刷新 {d.get('watch_rounds', 0)} 轮' if st and st[0] else '（空）')(list(d.get('watch_stats') or [])[:4] or None), f'  榜单机制   : 开盘按辨识度双向各取 {WATCH_TOP_N} 个 → 盘中盘口异动立即追加 → 只增不减', '  榜单存档   : watchlist_YYYYMMDD.json（按交易日隔离，随 30 日窗口滚动清理）', '', '【缓存位置】', f'  {app_data_dir()}', '', '【日志文件】', f'  {app_log_path()}', '', '【算法层（复用 core/salience.py）】', '  辨识度 = 净额排名 + 速度 + 排名跃迁 + 持续性 + 异动 z 的加权', '  事件   = 加速流入 / 新晋 / 资金回流 / 失血 / 跳水 …', '  聚类   = 龙头种子贪心（不用 union-find，避免单链串簇）', '           ★ 流入池 / 流出池各自独立聚类，两侧都出主线', '  集中度 = 最大成员占整簇比重，高 = 单龙头带跟风、低 = 全链共振', '', '【文字叙述】']
        nar = d.get('narrate')
        if isinstance(nar, str) and nar.strip():
            lines += ['  ' + x for x in nar.splitlines()[:40]]
        else:
            lines.append('  （无）')
        err = d.get('themes_err')
        if err:
            lines += ['', '【题材簇异常】', '  ' + err]
        _aw = getattr(self, '_archive_warn', '')
        if _aw:
            lines += ['', '【归档异常】', '  ' + _aw]
        self.status_text = '\n'.join(lines)

    def show_status_dialog(self):
        '''帮助菜单入口：把运行状态以只读对话框弹出（替代已删除的数据状态页）。'''

        txt = getattr(self, 'status_text', '') or '（尚未加载数据）'
        dlg = QDialog(self)
        dlg.setWindowTitle('运行状态与说明')
        dlg.resize(820, 640)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        br = QTextBrowser()
        br.setFont(QFont('Microsoft YaHei', 10))
        br.setPlainText(txt)
        lay.addWidget(br, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        btn = QPushButton('关闭')
        btn.clicked.connect(dlg.accept)
        row.addWidget(btn)
        lay.addLayout(row)
        dlg.exec()


def preflight():
    '''启动自检：确认真实依赖都在。

    历史上踩过的坑：core/ 是通过 datas= 塞进 exe 的，PyInstaller 不做静态分析，
    于是 core/flowdata.py 里的 `import requests` 没被收集，打包后必然崩。
    现在 flowdata 已改为纯标准库，这里再兜一道底，出问题也给出可读提示。
    '''

    problems = []
    stdlib_mods = ['json', 'os', 'time', 'threading', 'urllib.request', 'concurrent.futures', 'traceback', 'datetime']
    for m in stdlib_mods:
        try:
            __import__(m)
        except Exception as e:
            problems.append(f'标准库 {m}: {e}')
            continue
    for m in ('numpy', 'matplotlib', 'PySide6'):
        try:
            __import__(m)
        except Exception as e:
            problems.append(f'{m}: {e}')
            continue
    for m in ('flowdata', 'salience', 'universe', 'tradecal', 'store', 'backfill', 'archive', 'leader', 'opensnap'):
        try:
            __import__(m)
        except Exception as e:
            problems.append(f'core/{m}: {e}')
            continue
    try:
        if app_icon_path() is None:
            log_line(f'WARN app icon missing; looked near {BASE}')
    except Exception:
        pass
    if problems:
        log_line('PREFLIGHT FAILED:\n  ' + '\n  '.join(problems))
    else:
        log_line(f'preflight ok · v{VERSION} · frozen={getattr(sys, 'frozen', False)} · BASE={BASE}')
    if '--shot' in sys.argv or os.environ.get('FLOWLIVE_DIAG') == '1':
        try:
            print(f'[diag] frozen={getattr(sys, 'frozen', False)}', flush=True)
            print(f'[diag] sys.executable={sys.executable!r}', flush=True)
            print(f'[diag] BASE={BASE}', flush=True)
            print(f'[diag] portable_root={portable_root()!r}', flush=True)
            print(f'[diag] app_home={app_home()!r}', flush=True)
            print(f'[diag] log={app_log_path()!r}', flush=True)
            print(f'[diag] data={app_data_dir()!r}', flush=True)
            print(f'[diag] shots={shots_dir()!r}', flush=True)
            log_line('diag self-test (this line proves the log path is writable)')
            lp = app_log_path()
        except Exception as _e:
            print(f'[diag] failed: {type(_e).__name__}: {_e}', flush=True)
            return problems
        try:
            with open(lp, 'a', encoding='utf-8') as _f:
                _f.write('')
            print('[diag] log write test=OK', flush=True)
        except Exception as _e:
            print(f'[diag] log write test=FAILED {type(_e).__name__}: {_e}', flush=True)
            try:
                pass
            except Exception as _e:
                print(f'[diag] failed: {type(_e).__name__}: {_e}', flush=True)
        return problems
    return problems

_LOCK_FILE = None

def acquire_single_instance():
    '''单实例锁：避免重复双击开出多份（每份都会抓 1000 个板块）。

    Windows 上用 msvcrt 锁定字节；失败说明已有实例在跑。
    注意：返回 False 只是"已有实例"，不是错误 —— 允许 --shot 自检模式绕过。
    '''

    global _LOCK_FILE
    d = app_home()
    p = os.path.join(d, 'app.lock')
    try:
        f = open(p, 'a+b')
        try:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except Exception:
            f.close()
            return False
        else:
            f.seek(0)
            f.truncate()
            f.write(f'{os.getpid()}\n'.encode('ascii'))
            f.flush()
            _LOCK_FILE = f
    except Exception:
        pass
    return True

def _activate_existing_window():
    '''把已运行的实例窗口拉到前台（v2.0.3，Windows 专用，失败返回 False）。

★ 为什么需要：窗口出现前有 1~2s 的 import 空窗，用户「没反应」就会
  连点 —— v2.0.2b 的日志实测 3 秒内 4 个进程各跑了一遍 preflight。
  锁提前后，后来者能瞬间到这里；与其弹一个「已在运行中」的模态框
  （用户还得再点一次关），不如直接把已有窗口调到前面 —— 对
  「我就是要打开它」的用户，这正是他想要的结果。
'''

    try:
        import ctypes
        hwnd = ctypes.windll.user32.FindWindowW(None, f'资金流向 · 原生版 v{VERSION}')
        if not hwnd:
            return False
        ctypes.windll.user32.ShowWindow(hwnd, 9)
        ctypes.windll.user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False

def main():
    app = QApplication(sys.argv)
    app.setApplicationName('资金流向')
    app.setStyle('Fusion')
    app.setFont(QFont('Microsoft YaHei', 9))
    app.setStyleSheet(build_qss(THEMES['light']))
    _set_app_user_model_id()
    _ico = app_icon()
    if not _ico.isNull():
        app.setWindowIcon(_ico)
    else:
        log_line(f'app icon not found (looked near {BASE})')
    self_check = '--shot' in sys.argv
    if not self_check and not acquire_single_instance():
        log_line('second instance blocked by single-instance lock')
        if _activate_existing_window():
            return 0
        QMessageBox.information(None, '资金流向', '程序已在运行中。\n\n请切换到已打开的窗口；若确实需要重开，请先关闭现有窗口。')
        return 0
    probs = preflight()
    if probs:
        QMessageBox.critical(None, '启动自检失败', '程序组件不完整，无法运行：\n\n' + '\n'.join(probs[:6]) + f'\n\n日志：{app_log_path()}')
        return 2
    w = MainWindow()
    w.show()
    log_line(f'boot · window shown at {(time.perf_counter() - T_BOOT) * 1000:.0f}ms (import+UI build)')
    if '--shot' in sys.argv:
        i = sys.argv.index('--shot')
        prefix = sys.argv[i + 1] if i + 1 < len(sys.argv) else 'shot'
        want_date = None
        if '--date' in sys.argv:
            j = sys.argv.index('--date')
            if j + 1 < len(sys.argv):
                want_date = sys.argv[j + 1]
        st = {'n': 0, 'shots': 0, 'hist_asked': False, 'hist_t0': 0}
        _shot_w, _shot_h = 1480, 940
        w.resize(_shot_w, _shot_h)
        for _ in range(4):
            app.processEvents()
            time.sleep(0.1)
        if (w.width(), w.height()) != (_shot_w, _shot_h):
            print(f'  [警告] 窗口尺寸被平台夹成 {w.width()}x{w.height()}，期望 {_shot_w}x{_shot_h} —— 截图尺寸可能不可复现', flush=True)
        def tick():
            st['n'] += 1
            if st['shots'] >= w.tabs.count() or st['n'] > 240:
                print('自检完成')
                w.close()
                return
            if not w.data:
                QTimer.singleShot(1000, tick)
                return
            if want_date and not st['hist_asked']:
                st['hist_asked'] = True
                st['hist_t0'] = st['n']
                w.load_history(want_date)
                QTimer.singleShot(1000, tick)
                return
            if want_date and w.data.get('date_tag') != want_date and st['n'] - st['hist_t0'] < 45:
                QTimer.singleShot(1000, tick)
                return
            outdir = shots_dir()
            k = st['shots']
            w.tabs.setCurrentIndex(k)
            app.processEvents()
            time.sleep(0.45)
            app.processEvents()
            name = w.tabs.tabText(k)
            p = os.path.join(outdir, f'{prefix}_{k}_{name}.png')
            w.grab().save(p)
            print(f'  截图 {os.path.basename(p)}  {os.path.getsize(p):,} B', flush=True)
            if name == '关键节点':
                if getattr(w, 't_kn', None) is not None:
                    try:
                        tk = w.t_kn
                        rows_dump = []
                        for r in range(tk.rowCount()):
                            rows_dump.append([tk.item(r, c).text() if tk.item(r, c) else '' for c in range(tk.columnCount())])
                    except Exception as _e:
                        print(f'  [警告] 表格导出失败：{_e}', flush=True)
                    dp = os.path.join(outdir, f'{prefix}_{k}_{name}.table.txt')
                    with open(dp, 'w', encoding='utf-8') as fh:
                        fh.write('# 关键节点页 QTableWidget 实际内容\n')
                        fh.write(f'# rows={tk.rowCount()} cols={tk.columnCount()}\n')
                        for row in rows_dump:
                            fh.write('\t'.join(row) + '\n')
                    print(f'  表格导出 {os.path.basename(dp)}  {len(rows_dump)} 行', flush=True)
            try:
                from PySide6.QtWidgets import QTableWidget as _QTW
                for tb in w.findChildren(_QTW):
                    on = tb.objectName()
                    if on:
                        if not tb.isVisible() or tb.rowCount() == 0:
                            continue
                        rows_dump = []
                        for r in range(tb.rowCount()):
                            rows_dump.append([tb.item(r, c).text() if tb.item(r, c) else '' for c in range(tb.columnCount())])
                        dp = os.path.join(outdir, f'{prefix}_{k}_{name}.{on}.txt')
                        with open(dp, 'w', encoding='utf-8') as fh:
                            fh.write(f'# {name} · {on} · QTableWidget 实际内容\n')
                            fh.write(f'# rows={tb.rowCount()} cols={tb.columnCount()}\n')
                            for row in rows_dump:
                                fh.write('\t'.join(row) + '\n')
                        print(f'  表格导出 {os.path.basename(dp)}  {len(rows_dump)} 行', flush=True)
                    continue
            except Exception as _e2:
                print(f'  [警告] 具名表格导出失败：{_e2}', flush=True)
            st['shots'] += 1
            QTimer.singleShot(600, tick)

        QTimer.singleShot(2000, tick)
    return app.exec()

if __name__ == '__main__':
    sys.exit(main())
