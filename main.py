# -*- coding: utf-8 -*-
"""
期货 / 期权开仓计算器
==================================
技术架构: Python 标准库 (http.server) + 内置浏览器 UI
- 零第三方运行时依赖, pyinstaller 打包为单文件 exe
- 双击 exe 后自动启动本地服务并打开默认浏览器

风控逻辑:
- 期货模式: 开仓金额 = 总权益 x 风险额度(可选 0.5%/1%/1.5%/2%/3%, 默认 1%)
  最大手数 = 开仓金额 / 每手风险金额(止损价差 x 乘数); 保证金仅参考展示
  盈亏比 = 止盈距离 / 止损距离, >= 1.5 建议参与, < 1.5 建议不参与
- 期权模式: 开仓金额统一 = 权益 x 3% (不再按 IV 分级)
  买入期权按权利金占用资金, 不计算盈亏比
"""

import json
import hashlib
import math
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "期货开仓计算器"
APP_VERSION = 5600            # 与 README 版本号 v56.0 对齐(数值比较用于单实例接管)
DEFAULT_MARGIN_RATE = 0.16   # 期货保证金率 16%
FUTURES_RISK_RATIO = 0.01    # 期货默认开仓金额比例 1% (可选项 0.5/1/1.5/2/3/4/5, 默认 1%)
# 风险额度可选档位(v50.83 加 4% / 5%): 期货、期权买方、期权双买共用同一套档位
# v51.07: 加 0.75% —— 「移动止损触发后开仓」的期权默认档位
FUTURES_RISK_OPTIONS = [0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0]   # 期货风险额度可选档位(%)
OPTIONS_RISK_OPTIONS = [0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0]   # 期权风险额度可选档位(%)
OPTIONS_RISK_RATIO = 0.03    # 期权默认开仓金额比例 3% (正常开仓)
# v53.0: 期权卖方(降波) —— 止盈/止损都按「权利金报价」的百分比
SELLER_TP_OPTIONS = (50, 67, 75)      # 止盈比例(%): 权利金跌到这个比例就平 (67 → 跌到 33%)
SELLER_SL_OPTIONS = (50, 67, 80, 100)  # 止损比例(%): 权利金涨这么多就平 (67 → 1.67 倍 / 100 → 2 倍)
SELLER_MARGIN_RATE = 16.0             # 保证金率(%): 仅在用户没填「每手保证金」时用于估算, 不参与手数计算
OPTIONS_RISK_RATIO_TRAIL = 0.0075   # v51.07: 移动止损触发后开仓, 默认 0.75%
OPTIONS_TP_MULTIPLES = (2, 3, 4, 6)    # 期权买方止盈目标价 = 当前期权价格 × N (v50.90: 2/4/8/16 → 2/3/4/6)
# v51.07: 开仓状态 —— 正常开仓 / 移动止损触发后开仓(仓位更小、止盈目标更远)
# v53.9: 再加「止盈回归」—— 与移动止损同一档额度(0.75%)、同一套止盈倍数(4/8/12/16)，只是策略归类不同
# v56.0: 再加「触碰均线」—— 同上(0.75% / 4-8-12-16)，只是策略归类不同
OPEN_STATE_NORMAL = "normal"
OPEN_STATE_TRAIL = "trail"
OPEN_STATE_REGRESS = "regress"
OPEN_STATE_TOUCH = "touch"
OPEN_STATES = (OPEN_STATE_NORMAL, OPEN_STATE_TRAIL, OPEN_STATE_REGRESS, OPEN_STATE_TOUCH)
OPEN_STATE_NAMES = {OPEN_STATE_NORMAL: "正常开仓", OPEN_STATE_TRAIL: "移动止损触发后开仓",
                    OPEN_STATE_REGRESS: "止盈回归开仓", OPEN_STATE_TOUCH: "触碰均线开仓"}
# 小仓位档（trail / regress / touch 共用 0.75% + 4/8/12/16）
OPEN_STATES_SMALL = (OPEN_STATE_TRAIL, OPEN_STATE_REGRESS, OPEN_STATE_TOUCH)
OPTIONS_TP_MULTIPLES_TRAIL = (4, 8, 12, 16)


def norm_open_state(v):
    """开仓状态归一: 只认 normal / trail / regress / touch, 其余(含空) → normal(老数据行为不变)"""
    s = str(v or "").strip().lower()
    return s if s in OPEN_STATES else OPEN_STATE_NORMAL


def tp_multiples_of(state):
    """该开仓状态对应的止盈目标倍数（trail / regress / touch 都是 4/8/12/16）"""
    return OPTIONS_TP_MULTIPLES_TRAIL if norm_open_state(state) in OPEN_STATES_SMALL else OPTIONS_TP_MULTIPLES


def risk_default_of(state):
    """该开仓状态对应的默认风险额度(小数) —— trail / regress / touch 都是 0.75%"""
    return OPTIONS_RISK_RATIO_TRAIL if norm_open_state(state) in OPEN_STATES_SMALL else OPTIONS_RISK_RATIO

MIN_PROFIT_LOSS_RATIO = 1.5  # 盈亏比阈值

# 行情相关
QUOTE_CACHE = {}             # code -> (quote_dict, timestamp)
QUOTE_CACHE_TTL = 5          # 行情缓存秒数(尽量接近实时)
IDLE_EXIT_SECONDS = 7200     # 无请求空闲自动退出(2小时, 避免页面开着服务中途停)

# ---------------------------------------------------------------------------
# 合约数据表 (合约乘数: 每手对应的数量单位)
# 结构: [code, 名称, 市场, 期货乘数, 期权乘数(None 表示与期货一致), 备注, 最小变动价位]
# ⚠ **第 4 列「乘数」是「报价单价 → 每手金额」的乘数**(每手金额 = 报价 × 乘数) —— 不是吨位!
#    绝大多数品种这两个数一致(报价 元/吨, 每手 N 吨), 但有个别品种报价单位不是 元/吨:
#    jd 鸡蛋: 交易单位 5 吨/手, 但**报价单位是 元/500千克**(大商所鸡蛋期货合约第八/九条)
#      → 报价 3500 是「3500 元/500千克」, 每手金额 = 3500 × (5吨 ÷ 0.5吨) = 3500 × 10, 所以这里写 10,
#        备注列写成 500千克/手 表示报价口径。**写 5 会让每手金额/每手风险少算一半**(v50.69 修正)
#    原木 lg: 报价 元/立方米, 交易单位 90 立方米/手 → 乘数 90 ✓ 一致
# ⚠ 最小变动价位已逐个核对交易所官网/公告(最近核对 2026-09-15)。下面这些是调整过的, 改动前请再核:
#    y 豆油 / p 棕榈油: 2→1 元/吨 (大商所〔2026〕32号, 2026-04-10 起)
#    lc 碳酸锂: 50→20 元/吨 (广期所〔2024〕337号, 2024-12-17 结算起)
#    ec 欧线集运: 0.1→0.5 点 (上期能源 2026-01-16 公告, 2026-05-11 起)
#    PR 瓶片: 2 元/吨 (郑商所瓶片细则 2026-05-14); TL 30年国债: 0.01 元 (中金所交易细则第七条)
# ⚠ 部分品种的「期权」最小变动价位与期货不同(如 AP 期货1/期权0.5、CF 期货5/期权1、PS 期货5/期权1、#    LG 期货0.5/期权0.25), 本表只存期货 tick; 期权模式目前不依赖 tick, 未拆列。
# ---------------------------------------------------------------------------
CONTRACTS = [
    # 上期所 (SHFE)
    ["cu", "沪铜", "上期所", 5, None, "吨/手", 10],
    ["al", "沪铝", "上期所", 5, None, "吨/手", 5],
    ["zn", "沪锌", "上期所", 5, None, "吨/手", 5],
    ["pb", "沪铅", "上期所", 5, None, "吨/手", 5],
    ["ni", "沪镍", "上期所", 1, None, "吨/手", 10],
    ["sn", "沪锡", "上期所", 1, None, "吨/手", 10],
    ["au", "沪金", "上期所", 1000, None, "克/手", 0.02],
    ["ag", "沪银", "上期所", 15, None, "千克/手", 1],
    ["rb", "螺纹钢", "上期所", 10, None, "吨/手", 1],
    ["hc", "热卷", "上期所", 10, None, "吨/手", 1],
    ["ss", "不锈钢", "上期所", 5, None, "吨/手", 5],
    ["ru", "橡胶", "上期所", 10, None, "吨/手", 5],
    ["sp", "纸浆", "上期所", 10, None, "吨/手", 2],
    ["bu", "沥青", "上期所", 10, None, "吨/手", 1],
    ["fu", "燃料油", "上期所", 10, None, "吨/手", 1],
    ["wr", "线材", "上期所", 10, None, "吨/手", 1],
    ["ao", "氧化铝", "上期所", 20, None, "吨/手", 1],
    ["br", "丁二烯橡胶", "上期所", 5, None, "吨/手", 5],
    # 能源中心 (INE)
    ["sc", "原油", "能源中心", 1000, None, "桶/手", 0.1],
    ["lu", "低硫燃料油", "能源中心", 10, None, "吨/手", 1],
    ["nr", "20号胶", "能源中心", 10, None, "吨/手", 5],
    ["bc", "国际铜", "能源中心", 5, None, "吨/手", 10],
    # 大商所 (DCE)
    ["m", "豆粕", "大商所", 10, None, "吨/手", 1],
    ["y", "豆油", "大商所", 10, None, "吨/手", 1],
    ["a", "豆一", "大商所", 10, None, "吨/手", 1],
    ["b", "豆二", "大商所", 10, None, "吨/手", 1],
    ["p", "棕榈油", "大商所", 10, None, "吨/手", 1],
    ["c", "玉米", "大商所", 10, None, "吨/手", 1],
    ["cs", "玉米淀粉", "大商所", 10, None, "吨/手", 1],
    ["jd", "鸡蛋", "大商所", 10, None, "500千克/手", 1],
    ["lh", "生猪", "大商所", 16, None, "吨/手", 5],
    ["i", "铁矿石", "大商所", 100, None, "吨/手", 0.5],
    ["j", "焦炭", "大商所", 100, None, "吨/手", 0.5],
    ["jm", "焦煤", "大商所", 60, None, "吨/手", 0.5],
    ["l", "塑料", "大商所", 5, None, "吨/手", 1],
    ["pp", "聚丙烯", "大商所", 5, None, "吨/手", 1],
    ["v", "PVC", "大商所", 5, None, "吨/手", 1],
    ["eg", "乙二醇", "大商所", 10, None, "吨/手", 1],
    ["eb", "苯乙烯", "大商所", 5, None, "吨/手", 1],
    ["pg", "液化石油气", "大商所", 20, None, "吨/手", 1],
    ["rr", "粳米", "大商所", 10, None, "吨/手", 1],
    ["lg", "原木", "大商所", 90, None, "立方米/手", 0.5],
    # 郑商所 (CZCE)
    ["SR", "白糖", "郑商所", 10, None, "吨/手", 1],
    ["CF", "棉花", "郑商所", 5, None, "吨/手", 5],
    ["TA", "PTA", "郑商所", 5, None, "吨/手", 2],
    ["MA", "甲醇", "郑商所", 10, None, "吨/手", 1],
    ["FG", "玻璃", "郑商所", 20, None, "吨/手", 1],
    ["SA", "纯碱", "郑商所", 20, None, "吨/手", 1],
    ["UR", "尿素", "郑商所", 20, None, "吨/手", 1],
    ["RM", "菜粕", "郑商所", 10, None, "吨/手", 1],
    ["OI", "菜油", "郑商所", 10, None, "吨/手", 1],
    ["AP", "苹果", "郑商所", 10, None, "吨/手", 1],
    ["CJ", "红枣", "郑商所", 5, None, "吨/手", 5],
    ["PF", "短纤", "郑商所", 5, None, "吨/手", 2],
    ["PK", "花生", "郑商所", 5, None, "吨/手", 2],
    ["CY", "棉纱", "郑商所", 5, None, "吨/手", 5],
    ["ZC", "动力煤", "郑商所", 100, None, "吨/手", 0.2],
    ["SF", "硅铁", "郑商所", 5, None, "吨/手", 2],
    ["SM", "锰硅", "郑商所", 5, None, "吨/手", 2],
    ["SH", "烧碱", "郑商所", 30, None, "吨/手", 1],
    ["PX", "对二甲苯", "郑商所", 5, None, "吨/手", 2],
    ["PR", "瓶片", "郑商所", 15, None, "吨/手", 2],
    ["RS", "菜籽", "郑商所", 10, None, "吨/手", 1],
    ["WH", "强麦", "郑商所", 20, None, "吨/手", 1],
    # 中金所 (CFFEX)
    ["IF", "沪深300", "中金所", 300, None, "元/点", 0.2],
    ["IH", "上证50", "中金所", 300, None, "元/点", 0.2],
    ["IC", "中证500", "中金所", 200, None, "元/点", 0.2],
    ["IM", "中证1000", "中金所", 200, None, "元/点", 0.2],
    ["T", "十年国债", "中金所", 10000, None, "元/点", 0.005],
    ["TF", "五年国债", "中金所", 10000, None, "元/点", 0.005],
    ["TL", "三十年期国债", "中金所", 10000, None, "元/点", 0.01],
    # 广期所 (GFEX)
    ["si", "工业硅", "广期所", 5, None, "吨/手", 5],
    ["lc", "碳酸锂", "广期所", 1, None, "吨/手", 20],
    ["ps", "多晶硅", "广期所", 3, None, "吨/手", 5],
    # 集运指数(欧线)
    ["ec", "欧线集运", "能源中心", 50, None, "元/点", 0.5],
]

# 主要品种的期权乘数 (与期货不同的单独列出; None = 与期货一致)
OPTION_MULT_OVERRIDES = {
    "IO": 100,   # 沪深300股指期权 (中金所, 元/点)
    "HO": 100,   # 上证50股指期权
    "MO": 100,   # 中证1000股指期权
}

# ---------------------------------------------------------------------------
# 交易所手续费率表 (v50.71)
# 来源: 宏源期货《保证金、手续费、申报费》20261009 的「投机」表「交易所交易手续费」列
#   本版相对上一版(20250731): 补齐了原来缺的**期权费率**(燃料油 fu / 热卷 hc / 石油沥青 bu /
#   不锈钢 ss / 国际铜 bc / 低硫燃料油 lu / 20号胶 nr / 漂针浆 sp / 螺纹 rb / 天然橡胶 ru /
#   铅 pb / 焦炭 j / 焦煤 jm / 液化石油气 pg 等), 同步了交易所调整过的期货费率, 并新增了
#   铝合金 ad / 胶版纸 op / 钯 pd / 铂 pt / 纯苯 bz / 丙烯 PL / 2年国债 TS / 股指期权 IO·HO·MO。
# 结构: code -> (期货费率, 期货平今费率, 期权费率, 期权平今费率)
#   费率写法:  数字      → 元/手
#              ("rt", X) → 成交金额 × 万分之X   (成交金额 = 价格 × 乘数 × 手数)
#   None 的含义: 平今/期权平今 = None → 与「期货费率 / 期权费率」相同(交易所未单列);
#                期权费率 = None → 该品种无期权(或表里未列)
#   纯期权品种(IO/HO/MO 股指期权): 没有对应期货 → 期货费率为 None
# 本表是「交易所标准」; 实际收多少由 FEE_MARKUP 决定(宏源 = 交易所 + 0.01 元/手)
# ⚠ 只收录「通用基准费率」: 表里那些**只针对特定合约月份**的临时加收
#   (如 pg「2605-2606合约平今12元/手」)和「临交割月第二月首个交易日起恢复原费率」的规则
#   没有纳入 —— 那些随月份变动, 收录进来一定会过期
# ⚠ 标了「合约表里暂无这品种」的只是先把费率先留档(选不到该品种), 加进 CONTRACTS 后才生效
# ---------------------------------------------------------------------------
FEE_TABLE = {
    # ==== 上期所 SHFE ====
    "ad":    (('rt', 0.5), 0.0, 5.0, 0.0),          # 万分之0.5, 平今0元/手; 期权5元/手 平今0元/手   ⚠ 合约表里暂无这品种
    "ag":    (('rt', 0.1), None, 2.0, 0.0),         # 万分之0.1; 期权2元/手 平今0元/手
    "al":    (3.0, None, 1.5, 0.0),                 # 3元/手; 期权1.5元/手 平今0元/手
    "ao":    (('rt', 1.0), None, 3.5, 0.0),         # 万分之1; 期权3.5元/手 平今0元/手
    "au":    (10.0, 0.0, 2.0, 0.0),                 # 10元/手, 平今0元/手; 期权2元/手 平今0元/手
    "br":    (('rt', 0.2), None, 0.5, 0.0),         # 万分之0.2; 期权0.5元/手 平今0元/手
    "bu":    (('rt', 0.5), 0.0, 1.0, 0.0),          # 万分之0.5, 平今0元/手; 期权1元/手 平今0元/手
    "cu":    (('rt', 0.5), ('rt', 1.0), 5.0, 0.0),  # 万分之0.5, 平今万分之1; 期权5元/手 平今0元/手
    "fu":    (('rt', 0.1), 0.0, 1.0, 0.0),          # 万分之0.1, 平今0元/手; 期权1元/手 平今0元/手
    "hc":    (('rt', 0.2), None, 2.0, 0.0),         # 万分之0.2; 期权2元/手 平今0元/手
    "ni":    (3.0, None, 1.5, 0.0),                 # 3元/手; 期权1.5元/手 平今0元/手
    "op":    (('rt', 0.2), 0.0, 5.0, 0.0),          # 万分之0.2, 平今0元/手; 期权5元/手 平今0元/手   ⚠ 合约表里暂无这品种
    "pb":    (('rt', 0.4), 0.0, 1.5, 0.0),          # 万分之0.4, 平今0元/手; 期权1.5元/手 平今0元/手
    "rb":    (('rt', 0.2), None, 1.5, 0.0),         # 万分之0.2; 期权1.5元/手 平今0元/手
    "ru":    (3.0, 0.0, 1.5, 0.0),                  # 3元/手, 平今0元/手; 期权1.5元/手 平今0元/手
    "sn":    (3.0, None, 1.5, 0.0),                 # 3元/手; 期权1.5元/手 平今0元/手
    "sp":    (('rt', 0.2), 0.0, 1.5, 0.0),          # 万分之0.2, 平今0元/手; 期权1.5元/手 平今0元/手
    "ss":    (2.0, 0.0, 1.0, 0.0),                  # 2元/手, 平今0元/手; 期权1元/手 平今0元/手
    "wr":    (('rt', 0.4), 0.0, None, None),        # 万分之0.4, 平今0元/手
    "zn":    (3.0, 0.0, 1.5, 0.0),                  # 3元/手, 平今0元/手; 期权1.5元/手 平今0元/手
    # ==== 能源中心 INE ====
    "bc":    (('rt', 0.1), 0.0, 2.0, 0.0),          # 万分之0.1, 平今0元/手; 期权2元/手 平今0元/手
    "ec":    (('rt', 6.0), ('rt', 12.0), None, None), # 万分之6, 平今万分之12
    "lu":    (('rt', 0.1), None, 0.2, 0.0),         # 万分之0.1; 期权0.2元/手 平今0元/手
    "nr":    (('rt', 0.2), 0.0, 1.5, 0.0),          # 万分之0.2, 平今0元/手; 期权1.5元/手 平今0元/手
    "sc":    (20.0, 0.0, 10.0, 0.0),                # 20元/手, 平今0元/手; 期权10元/手 平今0元/手
    # ==== 大商所 DCE ====
    "a":     (2.0, None, 0.5, None),                # 2元/手; 期权0.5元/手
    "b":     (1.0, None, 0.2, None),                # 1元/手; 期权0.2元/手
    "bb":    (('rt', 0.5), None, None, None),       # 万分之0.5   ⚠ 合约表里暂无这品种
    "bz":    (3.0, None, 1.0, None),                # 3元/手; 期权1元/手   ⚠ 合约表里暂无这品种
    "c":     (1.2, None, 0.6, None),                # 1.2元/手; 期权0.6元/手
    "cs":    (1.5, None, 0.2, None),                # 1.5元/手; 期权0.2元/手
    "eb":    (1.0, None, 0.5, None),                # 1元/手; 期权0.5元/手
    "eg":    (3.0, None, 0.5, None),                # 3元/手; 期权0.5元/手
    "fb":    (('rt', 0.5), None, None, None),       # 万分之0.5   ⚠ 合约表里暂无这品种
    "i":     (('rt', 1.0), None, 2.0, None),        # 万分之1; 期权2元/手
    "j":     (('rt', 1.0), ('rt', 1.4), 0.5, None), # 万分之1, 平今万分之1.4; 期权0.5元/手
    "jd":    (('rt', 1.5), None, 0.5, None),        # 万分之1.5; 期权0.5元/手
    "jm":    (('rt', 1.0), None, 0.5, None),        # 万分之1; 期权0.5元/手
    "l":     (1.0, None, 0.5, None),                # 1元/手; 期权0.5元/手
    "lg":    (('rt', 0.3), None, 1.0, None),        # 万分之0.3; 期权1元/手
    "lh":    (('rt', 1.0), ('rt', 2.0), 1.5, None), # 万分之1, 平今万分之2; 期权1.5元/手
    "m":     (1.5, None, 1.0, 0.5),                 # 1.5元/手; 期权1元/手 平今0.5元/手
    "p":     (2.5, None, 0.5, None),                # 2.5元/手; 期权0.5元/手
    "pg":    (6.0, None, 1.0, None),                # 6元/手; 期权1元/手
    "pp":    (1.0, None, 0.5, None),                # 1元/手; 期权0.5元/手
    "rr":    (1.0, None, None, None),               # 1元/手
    "v":     (1.0, None, 0.5, None),                # 1元/手; 期权0.5元/手
    "y":     (2.5, None, 0.5, None),                # 2.5元/手; 期权0.5元/手
    # ==== 郑商所 CZCE ====
    "AP":    (5.0, 10.0, 1.0, 0.0),                 # 5元/手, 平今10元/手; 期权1元/手 平今0元/手
    "CF":    (4.3, 0.0, 1.5, 0.0),                  # 4.3元/手, 平今0元/手; 期权1.5元/手 平今0元/手
    "CJ":    (3.0, None, 1.0, 0.0),                 # 3元/手; 期权1元/手 平今0元/手
    "CY":    (1.0, 0.0, None, None),                # 1元/手, 平今0元/手
    "FG":    (2.0, None, 0.5, 0.0),                 # 2元/手; 期权0.5元/手 平今0元/手
    "JR":    (3.0, None, None, None),               # 3元/手   ⚠ 合约表里暂无这品种
    "LR":    (3.0, None, None, None),               # 3元/手   ⚠ 合约表里暂无这品种
    "MA":    (('rt', 1.0), None, 0.5, 0.0),         # 万分之1; 期权0.5元/手 平今0元/手
    "OI":    (2.0, None, 1.5, 0.0),                 # 2元/手; 期权1.5元/手 平今0元/手
    "PF":    (2.0, 0.0, 0.5, 0.0),                  # 2元/手, 平今0元/手; 期权0.5元/手 平今0元/手
    "PK":    (2.0, None, 0.8, 0.0),                 # 2元/手; 期权0.8元/手 平今0元/手
    "PL":    (3.0, 0.0, 1.0, 0.0),                  # 3元/手, 平今0元/手; 期权1元/手 平今0元/手   ⚠ 合约表里暂无这品种
    "PM":    (30.0, None, None, None),              # 30元/手   ⚠ 合约表里暂无这品种
    "PR":    (('rt', 0.5), 0.0, 1.0, 0.0),          # 万分之0.5, 平今0元/手; 期权1元/手 平今0元/手
    "PX":    (('rt', 1.0), 0.0, 1.0, 0.0),          # 万分之1, 平今0元/手; 期权1元/手 平今0元/手
    "RI":    (2.5, None, None, None),               # 2.5元/手   ⚠ 合约表里暂无这品种
    "RM":    (1.5, 0.0, 0.8, 0.0),                  # 1.5元/手, 平今0元/手; 期权0.8元/手 平今0元/手
    "RS":    (2.0, 0.0, None, None),                # 2元/手, 平今0元/手
    "SA":    (('rt', 1.0), None, 0.5, 0.0),         # 万分之1; 期权0.5元/手 平今0元/手
    "SF":    (2.0, 0.0, 0.5, 0.0),                  # 2元/手, 平今0元/手; 期权0.5元/手 平今0元/手
    "SH":    (('rt', 1.0), 0.0, 2.0, 0.0),          # 万分之1, 平今0元/手; 期权2元/手 平今0元/手
    "SM":    (2.0, 0.0, 0.5, 0.0),                  # 2元/手, 平今0元/手; 期权0.5元/手 平今0元/手
    "SR":    (2.0, 0.0, 1.5, 0.0),                  # 2元/手, 平今0元/手; 期权1.5元/手 平今0元/手
    "TA":    (3.0, 0.0, 0.5, 0.0),                  # 3元/手, 平今0元/手; 期权0.5元/手 平今0元/手
    "UR":    (('rt', 1.0), None, 1.0, 0.0),         # 万分之1; 期权1元/手 平今0元/手
    "WH":    (30.0, None, None, None),              # 30元/手
    "ZC":    (150.0, None, 150.0, None),            # 150元/手; 期权150元/手
    # ==== 中金所 CFFEX ====
    "IC":    (('rt', 0.23), ('rt', 2.3), None, None), # 万分之0.23, 平今万分之2.3
    "IF":    (('rt', 0.23), ('rt', 2.3), None, None), # 万分之0.23, 平今万分之2.3
    "IH":    (('rt', 0.23), ('rt', 2.3), None, None), # 万分之0.23, 平今万分之2.3
    "IM":    (('rt', 0.23), ('rt', 2.3), None, None), # 万分之0.23, 平今万分之2.3
    "T":     (3.0, 0.0, None, None),                # 3元/手, 平今0元/手
    "TF":    (3.0, 0.0, None, None),                # 3元/手, 平今0元/手
    "TL":    (3.0, 0.0, None, None),                # 3元/手, 平今0元/手
    "TS":    (3.0, 0.0, None, None),                # 3元/手, 平今0元/手   ⚠ 合约表里暂无这品种
    "HO":    (None, None, 15.0, None),              # 纯期权, 无期货; 期权15元/手   ⚠ 合约表里暂无这品种
    "IO":    (None, None, 15.0, None),              # 纯期权, 无期货; 期权15元/手   ⚠ 合约表里暂无这品种
    "MO":    (None, None, 15.0, None),              # 纯期权, 无期货; 期权15元/手   ⚠ 合约表里暂无这品种
    # ==== 广期所 GFEX ====
    "lc":    (('rt', 0.8), ('rt', 3.2), 3.0, 0.0),  # 万分之0.8, 平今万分之3.2; 期权3元/手 平今0元/手
    "pd":    (('rt', 1.0), 0.0, 2.0, 0.0),          # 万分之1, 平今0元/手; 期权2元/手 平今0元/手   ⚠ 合约表里暂无这品种
    "ps":    (('rt', 1.0), ('rt', 2.5), 2.0, None), # 万分之1, 平今万分之2.5; 期权2元/手
    "pt":    (('rt', 1.0), 0.0, 2.0, 0.0),          # 万分之1, 平今0元/手; 期权2元/手 平今0元/手   ⚠ 合约表里暂无这品种
    "si":    (('rt', 1.0), 0.0, 2.0, 0.0),          # 万分之1, 平今0元/手; 期权2元/手 平今0元/手
}

FEE_MARKUP = 0.01          # 宏源: 交易所标准 + 0.01 元/手(每边)
FEE_MODE_OFF = "off"       # 不计算手续费
FEE_MODE_EX = "ex"         # 交易所标准 + 0.01
FEE_MODES = (FEE_MODE_OFF, FEE_MODE_EX)
FEE_MODE_DEFAULT = FEE_MODE_EX


def norm_fee_mode(v):
    v = str(v or "").strip().lower()
    return v if v in FEE_MODES else FEE_MODE_DEFAULT


# v50.74: 平今 / 平昨 手工标记 —— None=自动(按开仓↔平仓的交易日判), 1=平今, 0=平昨
CLOSE_TODAY_AUTO = ""
CLOSE_TODAY_YES = "1"
CLOSE_TODAY_NO = "0"


def norm_close_today(v):
    """把「平今/平昨」标记归一成 1 / 0 / None(自动)。
    存库时用 CLOSE_TODAY_* 字符串('' / '1' / '0'), 便于备份与 IFNULL 比较。"""
    s = str(v).strip().lower() if v is not None else ""
    if s in ("1", "true", "today", "今", "平今"):
        return 1
    if s in ("0", "false", "yesterday", "昨", "平昨"):
        return 0
    return None


def close_today_str(v):
    """归一成存库字符串: '' 自动 / '1' 平今 / '0' 平昨"""
    n = norm_close_today(v)
    if n is None:
        return CLOSE_TODAY_AUTO
    return CLOSE_TODAY_YES if n == 1 else CLOSE_TODAY_NO


def fee_product(underlying, contract=""):
    """从「标的」或「合约」里解析出品种代码(用于查手续费表).
    标的可能是 rb / rb2610 / rb2610空 / fg2701-P-800 这类写法。"""
    for raw in (underlying, contract):
        s = str(raw or "").strip().lower()
        if not s:
            continue
        m = re.match(r"^([a-z]+)", s)
        if not m:
            continue
        code = m.group(1)
        for row in CONTRACTS:
            if row[0].lower() == code:
                return row[0]
    return ""


def _import_fail(kind, idx, exc):
    """把「第 N 条导入失败」压成一句话(供前端展示)。
    ⚠ 导入/迁移以前是 except: pass 静默跳过 —— 用户看到「导入成功」却少了几条,
      完全无从查起。现在统一收集成明细, 至少让人知道少了什么、为什么。"""
    msg = str(exc).replace("\n", " ").strip()
    if len(msg) > 120:
        msg = msg[:120] + "…"
    return "%s 第 %d 条：%s" % (kind, idx, msg)


def _date_range(a, b):
    """[a, b] 闭区间内的所有日期字符串(用于写节假日表, 免得一天天手抄)"""
    out, d0 = [], datetime.strptime(a, "%Y-%m-%d")
    d1 = datetime.strptime(b, "%Y-%m-%d")
    while d0 <= d1:
        out.append(d0.strftime("%Y-%m-%d"))
        d0 += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# 交易日历 (v50.77)
# 期货市场交易日 = 周一~周五 且 **非法定节假日**
#   ⚠ 调休补班的周六/周日, 期货市场**不开市**(不按"上班日"算), 所以只看"工作日 + 非节假日"
#   ⚠ 为什么需要它: 夜盘(21:00 后)属于**下一个交易日** —— 周五 21:30 属于**下周一**(不是周六),
#     节前一晚属于**节后第一个工作日**。以前只做 "+1 天", 于是周五夜盘开的仓会被判成平昨, 手续费算错。
#   ⚠ 这张表**每年要更新一次**(国务院办公厅每年 11 月前后发布次年安排)。表里没有的年份会
#     自动退化成"只跳周末" —— 不报错, 只是那些年份的节假日判定回到旧行为, 所以别忘了更新。
#   来源: 国务院办公厅《关于2025年部分节假日安排的通知》《关于2026年部分节假日安排的通知》
#         2027 年按修订后《全国年节及纪念日放假办法》公布的口径录入(2026-11 媒体公布):
#         ⚠ 劳动节 4/30~5/4 是「只需调休 1 天」的推算值 —— 国务院办公厅正式通知若与此不同,
#           只改这一行即可(其余几个节日的日期已确定, 且逢周三的单日假不受调休影响)
# ---------------------------------------------------------------------------
MARKET_HOLIDAYS = frozenset(
    ["2025-01-01"]                                                   # 元旦
    + _date_range("2025-01-28", "2025-02-04")                        # 春节
    + _date_range("2025-04-04", "2025-04-06")                        # 清明
    + _date_range("2025-05-01", "2025-05-05")                        # 劳动节
    + _date_range("2025-05-31", "2025-06-02")                        # 端午
    + _date_range("2025-10-01", "2025-10-08")                        # 国庆 + 中秋
    + _date_range("2026-01-01", "2026-01-03")                        # 元旦
    + _date_range("2026-02-15", "2026-02-23")                        # 春节(含调休, 连休 9 天)
    + _date_range("2026-04-04", "2026-04-06")                        # 清明
    + _date_range("2026-05-01", "2026-05-05")                        # 劳动节
    + _date_range("2026-06-19", "2026-06-21")                        # 端午
    + _date_range("2026-09-25", "2026-09-27")                        # 中秋
    + _date_range("2026-10-01", "2026-10-07")                        # 国庆
    + _date_range("2027-01-01", "2027-01-03")                        # 元旦(1/1 周五, 不调休)
    + _date_range("2027-02-05", "2027-02-13")                        # 春节(除夕 2/5 周五起, 连休 9 天)
    + _date_range("2027-04-03", "2027-04-05")                        # 清明(4/5 周一, 不调休)
    + _date_range("2027-04-30", "2027-05-04")                        # 劳动节(调休 1 天, 推算)
    + _date_range("2027-06-09", "2027-06-09")                        # 端午(周三, 只放当天)
    + _date_range("2027-09-15", "2027-09-15")                        # 中秋(周三, 只放当天)
    + _date_range("2027-10-01", "2027-10-07")                        # 国庆(10/1 周五起, 调休 2 天)
)
# 表里已收录的年份 —— 不在其中的年份只有周末判定生效(便于 UI/测试提示"该更新日历了")
MARKET_HOLIDAY_YEARS = frozenset(int(d[:4]) for d in MARKET_HOLIDAYS)


def calendar_missing_years():
    """交易日历还需要补录的年份(v50.80 年度提醒)。

    ⚠ 表里没有的年份会退化成「只跳周末」→ 节假日前后的「平今 / 平昨」判不出来,
      手续费会算错(而现在只是静默退化, 界面上完全看不出来)。
      次年安排一般 11 月前后由国务院办公厅公布 → 从 11 月起开始提醒次年。
    """
    now = datetime.now()
    miss = []
    if now.year not in MARKET_HOLIDAY_YEARS:
        miss.append(now.year)
    if (now.year + 1) not in MARKET_HOLIDAY_YEARS and now.month >= 11:
        miss.append(now.year + 1)
    return miss


def is_trading_day(date_str):
    """该日是否为期货交易日(周一~周五 且 非法定节假日); 解析不了返回 False"""
    d = str(date_str or "").strip()[:10]
    try:
        dt = datetime.strptime(d, "%Y-%m-%d")
    except ValueError:
        return False
    if dt.weekday() >= 5:            # 5=周六 6=周日
        return False
    return d not in MARKET_HOLIDAYS


def next_trading_day(date_str):
    """下一个交易日(不含当天); 解析不了就原样返回"""
    d = str(date_str or "").strip()[:10]
    try:
        dt = datetime.strptime(d, "%Y-%m-%d")
    except ValueError:
        return d
    for _ in range(30):              # 春节最长连休 9 天 + 周末, 30 天足够覆盖任何连休
        dt += timedelta(days=1)
        s = dt.strftime("%Y-%m-%d")
        if is_trading_day(s):
            return s
    return d


_DATE_FIELD_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


# ---------------------------------------------------------------------------
# v51.02: 期权到期日推算(按交易所规则, 交割月 = 合约代码里的 YYMM)
#   上期所(除 FU) / 能源中心(除 SC): 交割月前一个月的**倒数第 5 个交易日**
#   FU 燃料油: 倒数第 10 个交易日;  SC 原油: 倒数第 13 个交易日
#   大商所: 交割月前一个月的**第 12 个交易日**
#   广期所: 交割月前一个月的**第 5 个交易日**
#   郑商所: 交割月前一个月**第 15 个日历日(含)之前**的倒数第 3 个交易日
#           (AP/CJ/PX 例外: 交割月**前两个月**最后一个日历日(含)之前的倒数第 3 个交易日)
#   中金所股指期权(IO/HO/MO): 到期月第 3 个星期五
#   ⚠ 系列期权(m-2701-MS / SR-607-MS 这类)到期日不同, 这里按**常规期权**算 —— 不适用
#   ⚠ 交易日 = 工作日且不在 MARKET_HOLIDAYS; 表没收录的年份会退化成只跳周末
# ---------------------------------------------------------------------------
def _shift_month(y, m, delta):
    """月份平移: (2027, 1, -1) → (2026, 12)"""
    idx = y * 12 + (m - 1) + delta
    return idx // 12, idx % 12 + 1


def _month_days(y, m):
    """该月天数(不引 calendar 模块)"""
    if m == 12:
        nxt = datetime(y + 1, 1, 1)
    else:
        nxt = datetime(y, m + 1, 1)
    return (nxt - datetime(y, m, 1)).days


def _trading_days_of_month(y, m):
    return ["%04d-%02d-%02d" % (y, m, d)
            for d in range(1, _month_days(y, m) + 1)
            if is_trading_day("%04d-%02d-%02d" % (y, m, d))]


def _third_friday(y, m):
    """到期月第 3 个星期五(中金所股指期权); 星期五=weekday 4"""
    offset = (4 - datetime(y, m, 1).weekday()) % 7
    return "%04d-%02d-%02d" % (y, m, 1 + offset + 14)


# ("基准月偏移", "取法", 序号)
#   取法 end=倒数第 n 个交易日 / start=正数第 n 个交易日
#   czce=前 15 个日历日(含)内的倒数第 n 个 / end=全月倒数第 n 个
OPT_EXPIRY_BY_EXCHANGE = {
    "上期所": (-1, "end", 5),
    "能源中心": (-1, "end", 5),
    "大商所": (-1, "start", 12),
    "广期所": (-1, "start", 5),
    "郑商所": (-1, "czce", 3),
}
OPT_EXPIRY_OVERRIDES = {
    "fu": (-1, "end", 10),      # 燃料油
    "sc": (-1, "end", 13),      # 原油
    "ap": (-2, "end", 3),       # 苹果(前两个月最后一个日历日之前)
    "cj": (-2, "end", 3),       # 红枣
    "px": (-2, "end", 3),       # 对二甲苯
}


def option_expiry(contract):
    """按合约代码推算期权到期日 'YYYY-MM-DD'; 解析不了 / 品种不在表里 → None"""
    m = re.match(r"^([A-Za-z]+)\s*[-\s]?(\d{3,4})", str(contract or "").strip())
    if not m:
        return None
    prod, ym = m.group(1).lower(), m.group(2)
    c = get_contract(prod)
    if not c:
        return None
    if len(ym) == 4:
        yy, mm = int(ym[:2]), int(ym[2:])
    else:                                    # 3 位写法(SR701) → 20YY
        yy, mm = int(ym[:1]), int(ym[1:])
    if not 1 <= mm <= 12:
        return None
    y = 2000 + yy
    if c["exchange"] == "中金所":
        return _third_friday(y, mm) if prod in ("io", "ho", "mo") else None
    rule = OPT_EXPIRY_OVERRIDES.get(prod) or OPT_EXPIRY_BY_EXCHANGE.get(c["exchange"])
    if not rule:
        return None
    off, mode, n = rule
    by, bm = _shift_month(y, mm, off)
    days = _trading_days_of_month(by, bm)
    if mode == "czce":
        first_half = [d for d in days if int(d[-2:]) <= 15]
        return first_half[-n] if len(first_half) >= n else None
    if mode == "start":
        return days[n - 1] if len(days) >= n else None
    return days[-n] if len(days) >= n else None


def option_expiry_info(contract, today=None):
    """到期日 + 剩余自然日; 到期日算不出来时返回 {'expiry': None, 'dte': None}"""
    exp = option_expiry(contract)
    if not exp:
        return {"contract": contract, "expiry": None, "dte": None, "expired": False}
    try:
        t = today or datetime.now().date()
        dte = (datetime.strptime(exp, "%Y-%m-%d").date() - t).days
    except ValueError:
        return {"contract": contract, "expiry": exp, "dte": None, "expired": False}
    return {"contract": contract, "expiry": exp, "dte": dte, "expired": dte < 0}



def norm_date_field(v):
    """把日期字段归一成 YYYY-MM-DD; 空 → ''; 明显不是日期的串 → 抛 ValueError。

    ⚠ v50.80: 以前日期字段完全不校验, 脏串(甚至构造过的 HTML)会进库, 而详情页/主表
      把日期直接内插进 innerHTML → 等于一条存储型 XSS。前端是 type="date" 挡得住,
      但「备份导入」和「直调 API」都能绕过, 所以在写库入口收口。
    """
    s = str(v or "").strip()[:10]
    if not s:
        return ""
    m = _DATE_FIELD_RE.match(s)
    if not m:
        raise ValueError("日期格式不正确（应为 2026-10-14 这种）")
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError("日期不存在：%s" % s)


def trade_day(date_str, time_str=""):
    """把「日期 + 时间」换算成期货**交易日**。
    ⚠ 夜盘(21:00 之后)属于**下一个交易日**: 周四 21:30 开的仓, 交易日是周五;
      周五 21:30 属于**下周一**(跳周末), 节前一晚属于节后第一个工作日。
      凌晨 00:00~02:30 是当晚夜盘的延续, 交易日就是当天(周五夜盘跨到周六 → 顺延到周一)。
      没填时间就按日盘处理(日期即交易日, 不做交易日推算 —— 那是用户手填的日期)。
    """
    d = str(date_str or "").strip()[:10]
    if not d:
        return ""
    t = str(time_str or "").strip()
    # ⚠ 分钟数允许 1~2 位: 以前写死 `(\d{2})`, 「21:5」这类串匹配不上 → 会被当成白盘
    #   (本应用的时间框是 type="time" 不会产出这种串, 但导入的备份/手工数据可能有)
    m = re.match(r"^(\d{1,2}):(\d{1,2})", t)
    if not m:
        return d
    hh = int(m.group(1))
    if hh >= 21:                       # 夜盘开市 → 下一个交易日
        return next_trading_day(d)
    if hh < 3:                         # 凌晨: 当晚夜盘延续 → 交易日是当天
        # 当天本身不是交易日(周五夜盘跨到周六凌晨) → 顺延到下一个交易日
        return d if is_trading_day(d) else next_trading_day(d)
    return d                           # 日盘 → 当天即交易日


def _fee_amount(rate, price, mult, qty, markup):
    """按费率算一笔手续费。rate: 数字=元/手, ("rt",X)=成交金额万分之X。"""
    if rate is None:
        return 0.0
    q = max(int(qty or 0), 0)
    if q <= 0:
        return 0.0
    p = float(price or 0) or 0.0
    if isinstance(rate, tuple):        # 按成交金额比例
        return p * float(mult or 1) * q * float(rate[1]) / 10000.0 + markup * q
    return float(rate) * q + markup * q


def row_fee(row, mode, fee_mode, open_day=None):
    """给一条交易记录(开/平仓)算手续费。
    fee_mode = 'off' 直接返回 0; 'ex' = 交易所标准 + 0.01 元/手(每边)。
    期权模式用「期权费率」; 平仓时若与开仓**同一交易日**则用「平今费率」, 否则用基准(平昨)。

    ⚠ 平仓记录的 open_date 是空的(库里 close 行的 open_date 约定为 ""),
      所以要判平今必须由调用方用 FIFO 配出「这笔平的是哪个开仓」→ 传 open_day 进来。
      没传就退回用该行自己的 open_date/open_time(手工造的 close 行可能带)。
    ⚠ v50.74: 记录上的 `close_today` 手工标记优先于上面的自动判定
      ('' 自动 / '1' 强制平今 / '0' 强制平昨), 有些品种平今与平昨差很多钱, 得能手选。
    ⚠ 比例费率按成交金额算: 价格 × 乘数 × 手数 —— 期权记录的价格是单价口径(见 v50.67)。"""
    fee_mode = norm_fee_mode(fee_mode)
    if fee_mode == FEE_MODE_OFF:
        return 0.0
    code = fee_product(row.get("underlying"), row.get("contract"))
    ent = FEE_TABLE.get(code)
    if not ent:
        return 0.0
    fut_rate, fut_today, opt_rate, opt_today = ent
    mode = str(row.get("mode") or "options").lower()
    is_opt = mode in OPTION_MODES
    is_close = str(row.get("op_type") or "") == "close"
    base, today = (opt_rate, opt_today) if is_opt else (fut_rate, fut_today)
    rate = base
    if is_close and today is not None:
        # v50.74: 弹窗里手选的「平今 / 平昨」优先; 没选(自动)才按交易日推
        forced = norm_close_today(row.get("close_today"))
        if forced == 1:
            want_today = True
        elif forced == 0:
            want_today = False
        else:
            o_day = open_day if open_day is not None else trade_day(row.get("open_date"), row.get("open_time"))
            c_day = trade_day(row.get("close_date"), row.get("close_time"))
            want_today = bool(o_day and c_day and o_day == c_day)
        if want_today:
            rate = today
    price = row.get("close_price") if is_close else row.get("open_price")
    qty = row.get("close_qty") if is_close else row.get("qty")
    mult = 1.0
    c = get_contract(code)
    if c:
        mult = (OPTION_MULT_OVERRIDES.get(c["code"], c["opt_mult"]) if is_opt else c["mult"]) or 1
    return _fee_amount(rate, price, mult, qty, FEE_MARKUP)


def fee_known(row, mode=""):
    """这条记录能不能算出费率: 费率表里有这个品种 + 该模式(期货/期权)有对应费率。
    例: 燃料油 fu 在表里只有期货费率、没有期权费率 → 期权记录算不出来(不是 0, 是「不知道」)。
    前端据此把手续费显示成「—」而不是「¥0」, 免得误以为该品种免手续费。"""
    ent = FEE_TABLE.get(fee_product(row.get("underlying"), row.get("contract")))
    if not ent:
        return False
    m = str(row.get("mode") or mode or "options").lower()
    is_opt = m in OPTION_MODES
    return (ent[2] if is_opt else ent[0]) is not None


def fifo_open_day(opens, closes):
    """按合约 FIFO 把每个平仓配到它实际平掉的那个开仓 → 返回 {close_id: 该开仓的交易日}。
    用来判「平今 / 平昨」: 平仓行的 open_date 是空的, 只能这样反推。"""
    q = {}
    for o in sorted(opens, key=lambda x: (x.get("open_date") or "", x.get("open_time") or "", x.get("id") or 0)):
        k = (o.get("contract") or "").strip().upper()
        q.setdefault(k, []).append([o.get("qty") or 0, trade_day(o.get("open_date"), o.get("open_time"))])
    out = {}
    for c in sorted(closes, key=lambda x: (x.get("close_date") or "", x.get("close_time") or "", x.get("id") or 0)):
        need = c.get("close_qty") or 0
        day = ""
        for slot in q.get((c.get("contract") or "").strip().upper(), []):
            if need <= 0:
                break
            if slot[0] <= 0:
                continue
            take = min(need, slot[0])
            slot[0] -= take
            need -= take
            if not day:
                day = slot[1] or ""
        out[c.get("id")] = day
    return out


def group_fee(items, opens, closes, mode, fee_mode):
    """一组记录的手续费合计(开+平; 平的按 FIFO 配到的开仓判平今/平昨)"""
    days = fifo_open_day(opens, closes)
    tot = 0.0
    for x in items:
        if x.get("op_type") == "close":
            tot += row_fee(x, mode, fee_mode, days.get(x.get("id")))
        else:
            tot += row_fee(x, mode, fee_mode)
    return round(tot, 2)


def get_contract(code: str):
    """按代码查找合约, 返回 dict 或 None"""
    for row in CONTRACTS:
        if row[0].lower() == code.lower():
            return {
                "code": row[0],
                "name": row[1],
                "exchange": row[2],
                "mult": row[3],
                "opt_mult": row[4] if row[4] else row[3],
                "unit": row[5],
                "tick": row[6],
            }
    return None


def contract_list():
    """返回合约下拉列表数据"""
    out = []
    for row in CONTRACTS:
        out.append({
            "code": row[0],
            "name": row[1],
            "exchange": row[2],
            "mult": row[3],
            "opt_mult": row[4] if row[4] else row[3],
            "unit": row[5],
            "tick": row[6],
            "label": "%s %s (%s)" % (row[1], row[0], row[2]),
        })
    return out


def _num(value, name):
    """解析正数, 非法抛 ValueError"""
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        v = float(str(value).replace(",", "").replace("，", "").strip())
    if v <= 0:
        raise ValueError("%s必须大于 0" % name)
    return v


def _num_any(value, name):
    """解析任意实数(delta 这类可为负的值), 非法抛 ValueError"""
    if value in (None, ""):
        raise ValueError("请填写 %s" % name)
    try:
        if isinstance(value, (int, float)):
            return float(value)
        return float(str(value).replace(",", "").replace("，", "").strip())
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字" % name)


# ---------------------------------------------------------------------------
# v51.06: 加仓计算 —— 只回答一个问题: 这笔加仓最多能占多少权益
#   软止损加仓 ≤ 0.5% 权益 / 执行线加仓 ≤ 1% 权益
#   口径与开仓计算器的「风险额度」一致(这笔加仓最多能亏多少), 不是保证金占用
# ---------------------------------------------------------------------------
ADDON_RISK_PCT = (("soft", "软止损加仓", 0.5), ("exec", "执行线加仓", 1.0))


def calc_addon(params):
    """加仓额度: 最多能加多少钱的仓 = 当前权益 × 档位比例

    params: equity(当前权益, 元) / position(soft=软止损 0.5% | exec=执行线 1%)
    返回: {position, position_name, risk_percent, equity, max_amount, options[]}
    """
    equity = _num(params.get("equity"), "当前权益")
    if equity <= 0:
        raise ValueError("当前权益必须大于 0")
    pos = str(params.get("position") or "soft").strip().lower()
    hit = [x for x in ADDON_RISK_PCT if x[0] == pos]
    if not hit:
        raise ValueError("加仓位置只能是 软止损(soft) / 执行线(exec)")
    _, name, pct = hit[0]
    return {
        "ok": True,
        "position": pos,
        "position_name": name,
        "risk_percent": pct,
        "equity": round(equity, 2),
        "max_amount": round(equity * pct / 100.0, 2),
        # 两档并排对比, 省得来回切
        "options": [{"position": k, "name": n, "risk_percent": p,
                     "max_amount": round(equity * p / 100.0, 2)} for k, n, p in ADDON_RISK_PCT],
    }


def calc_futures(params):
    """
    期货模式计算
    params: equity(总权益), code(标的), direction(long/short),
            entry(开仓价), stop(止损价), target(止盈价),
            margin_rate(保证金率, 默认0.16), risk_ratio(开仓比例, 默认0.15)
    返回: dict
    """
    equity = _num(params.get("equity"), "总权益")
    entry = _num(params.get("entry"), "开仓价")
    stop = _num(params.get("stop"), "止损价")
    target = _num(params.get("target"), "止盈价")
    direction = params.get("direction", "long")
    margin_rate = float(params.get("margin_rate") or DEFAULT_MARGIN_RATE)
    risk_ratio = float(params.get("risk_ratio") or FUTURES_RISK_RATIO)

    contract = get_contract(params.get("code", ""))
    if contract is None:
        raise ValueError("未找到该标的, 请从列表中选择")
    mult = contract["mult"]

    # 方向与价格合理性校验
    if direction == "long":
        if not (stop < entry < target):
            raise ValueError("做多时需满足: 止损价 < 开仓价 < 止盈价")
        risk_dist = entry - stop
        reward_dist = target - entry
    else:
        if not (target < entry < stop):
            raise ValueError("做空时需满足: 止盈价 < 开仓价 < 止损价")
        risk_dist = stop - entry
        reward_dist = entry - target

    if risk_dist <= 0:
        raise ValueError("止损距离必须大于 0")

    per_lot_risk = risk_dist * mult              # 每手风险金额(止损价差 × 乘数)
    per_lot_reward = reward_dist * mult          # 每手止盈金额(名义)

    # 阶梯止盈: 以止损价差为 1R, 按 2R~5R 推算逐级止盈价(供分批止盈/移动止损参考)
    # 做多: 止盈价 = 开仓价 + N×风险距离; 做空: 止盈价 = 开仓价 - N×风险距离
    # 价格按最小变动价位对齐: 做多向上取整(价格更高才触发), 做空向下取整(价格更低才触发)
    # per_lot_profit 为理论价(N×每手风险)的名义浮盈, 仅作参考
    tick = 0.0
    try:
        tick = float(contract["tick"])
    except (KeyError, TypeError, ValueError):
        tick = 0.0
    ladder = []
    for n in (2, 3, 4, 5):
        raw = entry + n * risk_dist if direction == "long" else entry - n * risk_dist
        if tick > 0:
            steps = raw / tick
            if direction == "long":
                aligned = (math.ceil(steps - 1e-9)) * tick   # 整除时保持不变
            else:
                aligned = (math.floor(steps + 1e-9)) * tick
            price = round(aligned, 6)
        else:
            price = round(raw, 2)
        ladder.append({
            "r": n,
            "price": price,
            "per_lot_profit": round(n * per_lot_risk, 2),   # 该档每手名义浮盈(≈N×每手风险)
        })

    # 风险额度(占权益的百分比, 如 1.5 = 1.5%): 用户可自定义; 留空则默认 1.5%
    risk_percent = params.get("risk_percent")
    if risk_percent not in (None, ""):
        rp = _num(risk_percent, "风险额度百分比")
        if rp <= 0:
            raise ValueError("风险额度百分比必须大于 0")
        budget = equity * rp / 100.0
    else:
        # 兼容旧参数: risk_amount 为具体金额
        risk_amount = params.get("risk_amount")
        if risk_amount not in (None, ""):
            budget = _num(risk_amount, "风险额度")
            if budget <= 0:
                raise ValueError("风险额度必须大于 0")
        else:
            budget = equity * risk_ratio
    # 实际使用的风险百分比(回显用, 如 权益 × 1.5%)
    if risk_percent not in (None, ""):
        risk_pct_used = float(rp)
    elif params.get("risk_amount") not in (None, ""):
        risk_pct_used = budget / equity * 100.0
    else:
        risk_pct_used = risk_ratio * 100.0
    margin_per_lot = entry * mult * margin_rate  # 每手保证金(展示用, 不参与推手数)
    max_lots = int(budget // per_lot_risk)      # 最大手数=按风险金额倒推
    margin_used = max_lots * margin_per_lot      # 最大占用保证金
    pl_ratio = reward_dist / risk_dist           # 盈亏比
    risk_used = max_lots * per_lot_risk          # 实际最大风险金额(应<=budget)
    max_reward = max_lots * per_lot_reward       # 按最大手数止盈可盈利金额

    # v50.95: 手续费(按最大手数 + 开仓价估算) → 含费口径: 最大亏损 + 往返费 / 止盈净利 − 往返费
    fees = calc_fees(contract["code"], "futures", entry, max_lots)
    fee_round = (fees or {}).get("fee_round") or 0.0

    return {
        "ok": True,
        "contract": contract["name"],
        "code": contract["code"],
        "exchange": contract["exchange"],
        "mult": mult,
        "unit": contract["unit"],
        "direction": direction,
        "entry": entry,
        "stop": stop,
        "target": target,
        "risk_percent": risk_pct_used,
        "budget": budget,
        "margin_rate": margin_rate,
        "margin_per_lot": margin_per_lot,
        "max_lots": max_lots,
        "margin_used": margin_used,
        "pl_ratio": pl_ratio,
        "per_lot_risk": per_lot_risk,
        "per_lot_reward": per_lot_reward,
        "risk_used": risk_used,
        "max_reward": max_reward,
        "fees": fees,                                  # v50.95: 手续费(开/平/往返)
        "max_loss_net": round(risk_used + fee_round, 2),      # 含费最大亏损
        "max_reward_net": round(max_reward - fee_round, 2),   # 含费止盈净利
        "ladder": ladder,
        "enough_lots": max_lots >= 1,
        "participate": pl_ratio >= MIN_PROFIT_LOSS_RATIO,
        "min_ratio": MIN_PROFIT_LOSS_RATIO,
    }


def calc_options(params):
    """
    期权买方计算 (买入单腿: 做多 → call 看涨, 做空 → put 看跌) —— v50.84

    params: equity(总权益), code(标的), direction('long' 做多 / 'short' 做空),
            month(合约年月, 如 2611), strike(行权价), delta,
            entry(期权价格 = 行情报价, 不含乘数), risk_percent(风险额度%, 默认 3%)
    开仓额度 = 权益 × risk_percent% (默认 3%, 可选项 0.5/1/1.5/2/3/4/5)
    ⚠ 口径: entry 是**期权报价**(单吨/单点价, 不含乘数), 每手权利金 = 报价 × 合约乘数 ——
      与「交易记录·期权买方」弹窗、期权双买两腿同口径。
    止盈目标价: 期权价格涨到 N 倍(N = OPTIONS_TP_MULTIPLES = 2/3/4/6)时该腿的报价 / 每手权利金 / 持仓价值 / 浮盈
    返回: dict
    """
    equity = _num(params.get("equity"), "总权益")
    entry = _num(params.get("entry"), "期权价格")

    contract = get_contract(params.get("code", ""))
    if contract is None:
        raise ValueError("未找到该标的, 请从列表中选择")
    opt_mult = contract["opt_mult"]
    if contract["code"] in OPTION_MULT_OVERRIDES:
        opt_mult = OPTION_MULT_OVERRIDES[contract["code"]]

    # 持仓方向 → 合约类型: 做多买 call(看涨), 做空买 put(看跌)
    direction = str(params.get("direction") or "long").lower()
    if direction not in ("long", "short"):
        direction = "long"
    cp = "C" if direction == "long" else "P"

    month = "".join(ch for ch in str(params.get("month") or "") if ch.isdigit())
    strike = None
    if params.get("strike") not in (None, ""):
        strike = _num(params.get("strike"), "行权价")
        if strike <= 0:
            raise ValueError("行权价必须大于 0")
    delta = None
    if params.get("delta") not in (None, ""):
        delta = _num_any(params.get("delta"), "delta")
        if abs(delta) > 1:
            raise ValueError("delta 的绝对值不能大于 1")

    # 风险额度(占权益的百分比, 如 3 = 3%): 用户可自定义; 留空按开仓状态给默认
    #   v51.07: 正常开仓 3% / 移动止损触发后开仓 0.75%
    #   v53.9: 止盈回归开仓也是 0.75%（与移动止损同一档）
    state = norm_open_state(params.get("open_state"))
    risk_percent = params.get("risk_percent")
    if risk_percent not in (None, ""):
        rp = _num(risk_percent, "风险额度百分比")
        if rp <= 0:
            raise ValueError("风险额度百分比必须大于 0")
        risk_ratio = rp / 100.0
    else:
        risk_ratio = risk_default_of(state)

    budget = equity * risk_ratio
    # 每手权利金 = 期权报价 × 合约乘数
    #   ⚠ round(...,6): 抹掉浮点毛刺(报价 × 乘数 可能得 1000.0000000000001 → 手数白少 1 手)
    premium_per_lot = round(entry * (opt_mult or 1), 6)
    max_lots = int(budget // premium_per_lot)  # 最大手数
    funds_used = max_lots * premium_per_lot    # 占用资金

    # v50.95: 手续费(期权费率) —— 买方最大亏损 = 权利金, 含费后还要加上开+平的手续费
    fees = calc_fees(contract["code"], "options", entry, max_lots)
    fee_round = (fees or {}).get("fee_round") or 0.0

    # 止盈目标价(v50.84): 期权价格涨到 N 倍 → 每手权利金 ×N, 持仓价值 = 每手 × 手数
    #   ⚠ 单腿买方的持仓价值就是这一腿的权利金市值(没有第二条腿分摊), 所以目标价 = 当前报价 × N
    targets = []
    for n in tp_multiples_of(state):
        per_lot = round(premium_per_lot * n, 2)
        value = round(per_lot * max_lots, 2)
        targets.append({
            "n": n,
            "price_unit": round(entry * n, 4),          # 报价口径的目标价(照盘面挂单用)
            "premium_per_lot": per_lot,
            "value": value,
            "profit": round(value - funds_used, 2),     # 浮盈 = 目标价值 − 权利金成本
            "profit_net": round(value - funds_used - fee_round, 2),   # v50.95: 再扣往返手续费
        })

    return {
        "ok": True,
        "contract": contract["name"],
        "code": contract["code"],
        "exchange": contract["exchange"],
        "opt_mult": opt_mult,
        "unit": contract["unit"],
        "direction": direction,
        "call_put": cp,
        "month": month,
        "strike": strike,
        "strike_fmt": _fmt_num(strike) if strike else "",
        "delta": delta,
        # 合约代码与「交易记录 · 期权买方」同一写法(品种小写 + C/P 大写); 没填年月则为空
        "contract_code": ("%s%s%s%s" % (contract["code"], month, cp, _fmt_num(strike))) if (month and strike) else "",
        "risk_ratio": risk_ratio,
        "risk_percent": risk_ratio * 100,
        # v51.07: 开仓状态(正常 / 移动止损触发后) —— 决定默认风险额度与止盈倍数
        "open_state": state,
        "open_state_name": OPEN_STATE_NAMES[state],
        "tp_multiples": list(tp_multiples_of(state)),
        "budget": budget,
        "entry_price": entry,                     # 期权报价(不含乘数)
        "premium_per_lot": premium_per_lot,       # 每手权利金 = 报价 × 乘数
        "max_lots": max_lots,
        "funds_used": funds_used,
        "fees": fees,                                   # v50.95: 手续费(开/平/往返)
        "max_loss_net": round(funds_used + fee_round, 2),   # 含费最大亏损 = 权利金 + 往返费
        "enough_lots": max_lots >= 1,
        "targets": targets,
    }


def calc_seller(params):
    """期权卖方(降波)测算 —— v53.0

    params: equity(总权益), code(标的), month(合约年月), strike(行权价), delta(可选),
            entry(期权报价), direction('call' 做空·卖看涨 / 'put' 做多·卖看跌),
            risk_percent(风险额度%, 默认 3), tp_pct(止盈%, 默认 67), sl_pct(止损%, 默认 100),
            margin_rate(参考保证金率%, 默认 16)

    口径（用户定的）:
      · 开仓额度 = 风险额度(%)                 —— 是个比例
      · 可投入开仓金额 = 权益 × 该比例          —— 是个金额
      · 卖方是**收**权利金, 手数 = 可投入 ÷ 每手权利金(= 报价 × 乘数)
        这样「止损 100% = 亏掉全部权利金」正好就是这块钱, 风险预算自洽
      · 止盈价/止损价都按**权利金报价**的百分比:
        止盈 67% → 权利金跌到 33%; 止损 100% → 涨到 2 倍
    """
    equity = _num(params.get("equity"), "总权益")
    entry = _num(params.get("entry"), "期权价格")
    if entry <= 0:
        raise ValueError("期权价格必须大于 0")

    contract = get_contract(params.get("code", ""))
    if contract is None:
        raise ValueError("未找到该标的, 请从列表中选择")
    opt_mult = contract["opt_mult"]
    if contract["code"] in OPTION_MULT_OVERRIDES:
        opt_mult = OPTION_MULT_OVERRIDES[contract["code"]]

    # 方向: call = 做空·卖看涨 / put = 做多·卖看跌
    raw_dir = str(params.get("direction") or "call").lower()
    direction = "call" if raw_dir in ("call", "short", "c") else "put"
    cp = "C" if direction == "call" else "P"
    direction_name = "做空·卖看涨" if direction == "call" else "做多·卖看跌"

    month = "".join(ch for ch in str(params.get("month") or "") if ch.isdigit())
    strike = None
    if params.get("strike") not in (None, ""):
        strike = _num(params.get("strike"), "行权价")
        if strike <= 0:
            raise ValueError("行权价必须大于 0")
    delta = None
    if params.get("delta") not in (None, ""):
        delta = _num_any(params.get("delta"), "delta")
        if abs(delta) > 1:
            raise ValueError("delta 的绝对值不能大于 1")

    # 风险额度(占权益的百分比): 留空用期权默认 3%
    rp = params.get("risk_percent")
    if rp not in (None, ""):
        r = _num(rp, "风险额度百分比")
        if r <= 0:
            raise ValueError("风险额度百分比必须大于 0")
        risk_ratio = r / 100.0
    else:
        risk_ratio = OPTIONS_RISK_RATIO

    # 止盈 / 止损比例(默认 67% / 100%)
    tp_pct = _num(params.get("tp_pct"), "止盈比例") if params.get("tp_pct") not in (None, "") else 67.0
    sl_pct = _num(params.get("sl_pct"), "止损比例") if params.get("sl_pct") not in (None, "") else 100.0
    if tp_pct <= 0 or tp_pct >= 100:
        raise ValueError("止盈比例要在 0~100% 之间")
    if sl_pct <= 0 or sl_pct > 300:
        raise ValueError("止损比例要在 0~300% 之间")

    budget = equity * risk_ratio                      # 可投入开仓金额
    # 每手权利金(收入) = 报价 × 乘数
    #   ⚠ round(...,6) 抹掉浮点毛刺, 否则 budget // 每手 会白少 1 手
    premium_per_lot = round(entry * (opt_mult or 1), 6)
    max_lots = int(budget // premium_per_lot) if premium_per_lot > 0 else 0
    premium_total = round(max_lots * premium_per_lot, 2)

    tp_price = round(entry * (1 - tp_pct / 100.0), 4)     # 止盈: 权利金跌下来
    sl_price = round(entry * (1 + sl_pct / 100.0), 4)     # 止损: 权利金涨上去
    tp_profit = round(premium_total * tp_pct / 100.0, 2)  # 到止盈价平仓能赚的权利金
    sl_loss = round(premium_total * sl_pct / 100.0, 2)    # 到止损价平仓会亏的钱

    # 每手保证金(v53.6): 以**用户手填**为准 —— 券商软件里能看到实际占用, 比公式估得准
    #   只有没填时才退回估算(行权价 × 乘数 × 保证金率, 不含虚值抵扣)
    mr = params.get("margin_rate")
    margin_rate = _num(mr, "保证金率") if mr not in (None, "") else SELLER_MARGIN_RATE
    ml_in = params.get("margin_per_lot")
    if ml_in not in (None, ""):
        margin_per_lot = round(_num(ml_in, "每手保证金"), 2)
        if margin_per_lot < 0:
            raise ValueError("每手保证金不能为负")
        margin_source = "manual"
    else:
        margin_per_lot = round((strike or 0) * (opt_mult or 1) * margin_rate / 100.0, 2)
        margin_source = "est"
    margin_total = round(margin_per_lot * max_lots, 2)

    fees = calc_fees(contract["code"], "seller", entry, max_lots)

    return {
        "ok": True,
        "contract": contract["name"],
        "code": contract["code"],
        "exchange": contract["exchange"],
        "opt_mult": opt_mult,
        "unit": contract["unit"],
        "direction": direction,
        "direction_name": direction_name,
        "call_put": cp,
        "month": month,
        "strike": strike,
        "strike_fmt": _fmt_num(strike) if strike else "",
        "delta": delta,
        "contract_code": ("%s%s%s%s" % (contract["code"], month, cp, _fmt_num(strike))) if (month and strike) else "",
        "risk_ratio": risk_ratio,
        "risk_percent": round(risk_ratio * 100, 4),
        "budget": round(budget, 2),                  # 可投入开仓金额
        "entry_price": entry,
        "premium_per_lot": premium_per_lot,          # 每手权利金(收)
        "max_lots": max_lots,
        "premium_total": premium_total,              # 全部手数收到的权利金
        "tp_pct": tp_pct,
        "sl_pct": sl_pct,
        "tp_price": tp_price,
        "sl_price": sl_price,
        "tp_profit": tp_profit,
        "sl_loss": sl_loss,
        "rr": round(tp_profit / sl_loss, 4) if sl_loss > 0 else 0.0,   # 盈亏比
        "margin_rate": margin_rate,
        "margin_per_lot": margin_per_lot,
        "margin_total": margin_total,
        "margin_source": margin_source,        # manual=手填 / est=公式估算
        # v53.5: 保证金占用占权益的比例 —— 前端拿它判断「超过 50% 提示风险较大」
        #   ⚠ 手数由权利金预算推出，保证金是另一回事，可能远超权益；这个比例就是给用户看的
        "equity": round(equity, 2),
        "margin_pct": round(margin_total / equity * 100, 2) if equity > 0 else 0.0,
        "margin_over_half": bool(equity > 0 and margin_total > equity * 0.5),
        "fees": fees,
        "enough_lots": max_lots >= 1,
    }


def _fmt_num(v):
    """数字 → 合约代码里用的字符串: 去掉多余的 0 (144000.0 → 144000, 560.50 → 560.5)"""
    if v in (None, ""):
        return ""
    f = float(v)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return ("%.4f" % f).rstrip("0").rstrip(".")


def calc_dual(params):
    """
    期权双买(买跨式 / 宽跨式)测算 — v50.59

    params: equity(总权益), code(标的), month(合约年月, 如 2611),
            call_strike / call_delta / call_premium, put_strike / put_delta / put_premium,
            risk_percent(风险额度%, 默认 3)

    口径(与用户约定):
      1. 手数按 delta 中性 →  call手数 × |call delta| = put手数 × |put delta|
      2. 预算 = 权益 × 风险额度%, 两腿权利金合计不超过预算
      3. 止盈目标价位 = 「期权权利金」的目标价(不是标的价格): 持仓总价值达到 N 倍总权利金时
         单腿各自的每手权利金 —— 上涨时 put 归零全靠 call 撑, 下跌时反过来

    ⚠ 手数求解(v50.81): 先定「每 1 手 call 配 k 手 put」(k = |callΔ|/|putΔ|), call 手数从
      budget // (call权利金 + k × put权利金) 往下试, put 取 round(k × call) ——
      规模优先次序 = ① 保住 delta 中性 ② 不超预算 ③ 同规模取更大的。
      不为了花完预算去破坏配比(预算没用完是正常的, next_pair 给出「再加一组要多少钱」)。
    """
    equity = _num(params.get("equity"), "总权益")
    risk_percent = params.get("risk_percent")
    if risk_percent not in (None, ""):
        rp = _num(risk_percent, "风险额度百分比")
        if rp <= 0:
            raise ValueError("风险额度百分比必须大于 0")
        risk_ratio = rp / 100.0
    else:
        risk_ratio = OPTIONS_RISK_RATIO
    budget = equity * risk_ratio

    contract = get_contract(params.get("code", ""))
    if contract is None:
        raise ValueError("未找到该标的, 请从列表中选择")
    opt_mult = contract["opt_mult"]
    if contract["code"] in OPTION_MULT_OVERRIDES:
        opt_mult = OPTION_MULT_OVERRIDES[contract["code"]]

    c_strike = _num(params.get("call_strike"), "call 行权价")
    p_strike = _num(params.get("put_strike"), "put 行权价")
    c_delta = _num_any(params.get("call_delta"), "call delta")
    p_delta = _num_any(params.get("put_delta"), "put delta")
    c_prem = _num(params.get("call_premium"), "call 每手权利金")
    p_prem = _num(params.get("put_premium"), "put 每手权利金")
    for v, lbl in ((c_strike, "call 行权价"), (p_strike, "put 行权价"),
                   (c_prem, "call 每手权利金"), (p_prem, "put 每手权利金")):
        if v <= 0:
            raise ValueError("%s 必须大于 0" % lbl)
    if c_delta <= 0:
        raise ValueError("call delta 必须大于 0（买方看涨）")
    if p_delta >= 0:
        raise ValueError("put delta 必须小于 0（买方看跌）")
    if abs(c_delta) > 1 or abs(p_delta) > 1:
        raise ValueError("delta 的绝对值不能大于 1")

    c_abs, p_abs = abs(c_delta), abs(p_delta)
    # 手数比: call手数 × |call delta| = put手数 × |put delta|  (两腿 delta 相加为 0)
    #   k     = 每 1 手 call 要配几手 put  (= |callΔ| / |putΔ|)
    #   ratio = 每 1 手 put 对应几手 call(旧字段 qty_ratio 的口径, 保持不变)
    k = c_abs / p_abs
    ratio = p_abs / c_abs
    unit_cost = c_prem + k * p_prem                # 1 手 call + 按中性比例配的 put 的成本

    def _cost(cq, pq):
        return cq * c_prem + pq * p_prem

    def _pair(cq):
        """给定 call 手数 → 最接近 delta 中性的 put 手数"""
        return int(round(k * cq))

    # ⚠ v50.81 修: 老算法是「按 unit_cost 估个 put 手数 → round 出 call → 逐手递减 put」,
    #   递减时 call 会跟着 round 跳变, 首个可行组合未必最接近中性 ——
    #   实测 玻璃(call 1260/手, put 150/手, Δ 0.8291 / -0.1973) 3% 预算 3300 时给出 1:6(两腿差 42.8%),
    #   而按 delta 中性应当是 1:4(差 4.8%)。现在改为「先按中性配比, 再从最大可行规模往下试」:
    #   规模优先次序 = ① 保住 delta 中性 ② 不超预算 ③ 同规模取更大的。
    call_qty = put_qty = 0
    c_max = int(budget // unit_cost) if unit_cost > 0 else 0
    for _cq in range(max(c_max, 1), 0, -1):
        _pq = _pair(_cq)
        if _pq < 1:
            break                    # call 再少更配不到 1 手 put → 后面都不会有解
        if _cost(_cq, _pq) <= budget:
            call_qty, put_qty = _cq, _pq
            break
    # 下一档(多配一组)的规模与成本 —— 前端用它解释「预算为什么没用完」
    next_pair = None
    if call_qty:
        _nc, _np = call_qty + 1, _pair(call_qty + 1)
        if _np >= 1:
            next_pair = {"call": _nc, "put": _np, "cost": round(_cost(_nc, _np), 2)}

    enough = call_qty >= 1 and put_qty >= 1
    total_premium = _cost(call_qty, put_qty)
    c_delta_sum = call_qty * c_abs
    p_delta_sum = put_qty * p_abs
    net_delta = c_delta_sum - p_delta_sum
    gap_pct = (abs(net_delta) / c_delta_sum * 100.0) if c_delta_sum > 0 else 0.0

    month = "".join(ch for ch in str(params.get("month") or "") if ch.isdigit())
    code = contract["code"]
    c_code = "%s%s-C-%s" % (code, month, _fmt_num(c_strike)) if month else ""

    # v50.60: 期权价格(单价)口径 —— 行情里的报价 = 每手权利金 ÷ 期权乘数
    #   止盈目标价按同一口径输出, 用户可直接照着盘面报价挂单
    _om = opt_mult if opt_mult else 1
    c_price = c_prem / _om
    p_price = p_prem / _om

    # v50.95: 两腿手续费(各自按「报价 × 乘数 × 手数」算成交金额) + 合计 + 往返
    fee_c = calc_fees(code, "dual", c_price, call_qty)
    fee_p = calc_fees(code, "dual", p_price, put_qty)
    fee_open_all = ((fee_c or {}).get("fee_open") or 0.0) + ((fee_p or {}).get("fee_open") or 0.0)
    fee_close_all = ((fee_c or {}).get("fee_close") or 0.0) + ((fee_p or {}).get("fee_close") or 0.0)
    fee_today_all = ((fee_c or {}).get("fee_close_today") or 0.0) + ((fee_p or {}).get("fee_close_today") or 0.0)
    fee_round_all = fee_open_all + fee_close_all
    fees = {
        "call": fee_c, "put": fee_p,
        # 两腿只要有一边费率表没收录 → 合计不可信, 前端显示「—」而不是一个偏小的数
        "known": bool((fee_c or {}).get("known")) and bool((fee_p or {}).get("known")),
        "qty": call_qty + put_qty,
        "fee_open": round(fee_open_all, 2),
        "fee_close": round(fee_close_all, 2),                 # 两腿平昨合计
        "fee_close_today": round(fee_today_all, 2),           # 两腿平今合计
        "same_close": abs(fee_today_all - fee_close_all) < 1e-9,
        "fee_round": round(fee_round_all, 2),
    }

    # 止盈目标: 持仓总价值到 N 倍权利金 → 单腿每手权利金目标价 + 期权价格目标价
    targets = []
    for n in (2, 3, 4, 5):
        t = total_premium * n
        targets.append({
            "n": n,
            "value": round(t, 2),
            "profit": round(t - total_premium, 2),         # v50.96: 该档浮盈
            "call_price": round(t / call_qty, 2) if call_qty else None,
            "put_price": round(t / put_qty, 2) if put_qty else None,
            "call_price_unit": round(t / call_qty / _om, 4) if call_qty else None,
            "put_price_unit": round(t / put_qty / _om, 4) if put_qty else None,
            "call_mult": round(t / (call_qty * c_prem), 2) if call_qty else None,
            "put_mult": round(t / (put_qty * p_prem), 2) if put_qty else None,
            # v50.97 组合价目标 = N × 当前组合价(= N × 总权利金 ÷ 乘数)
            #   等价于「两腿报价同时翻 N 倍」(配比不变) —— 与单腿口径(一腿归零、另一腿独撑)互补
            "combo_target": round(t / _om, 4),
        })

    msg = ""
    if not enough:
        # ⚠ 这里要说「1 手 call 配几手 put」→ 用 k, 以前误用了 ratio(每手 put 对应几手 call) → 写成 0.24 手
        msg = ("预算 %s 元配不出 1 组（1 手 call %s + %s 手 put %s）"
               % (_fmt_num(round(budget, 2)), _fmt_num(c_prem), _fmt_num(round(k, 2)), _fmt_num(p_prem)))

    return {
        "ok": True,
        "contract": contract["name"],
        "code": code,
        "exchange": contract["exchange"],
        "opt_mult": opt_mult,
        "unit": contract["unit"],
        "month": month,
        "risk_ratio": risk_ratio,
        "risk_percent": risk_ratio * 100,
        "budget": round(budget, 2),
        "call": {
            "strike": c_strike, "delta": c_delta, "premium_per_lot": c_prem,
            "price_per_unit": round(c_price, 6),
            "qty": call_qty, "premium_total": round(call_qty * c_prem, 2),
            "delta_sum": round(c_delta_sum, 4), "contract_code": c_code,
            "strike_fmt": _fmt_num(c_strike),
        },
        "put": {
            "strike": p_strike, "delta": p_delta, "premium_per_lot": p_prem,
            "price_per_unit": round(p_price, 6),
            "qty": put_qty, "premium_total": round(put_qty * p_prem, 2),
            "delta_sum": round(-p_delta_sum, 4),
            "contract_code": ("%s%s-P-%s" % (code, month, _fmt_num(p_strike))) if month else "",
            "strike_fmt": _fmt_num(p_strike),
        },
        "qty_ratio": round(ratio, 4),
        "put_per_call": round(k, 4),               # 每 1 手 call 配几手 put(中性配比)
        "total_premium": round(total_premium, 2),
        "funds_used": round(total_premium, 2),
        # v50.97: 当前组合价(元/吨) = Σ(手数 × 该腿报价) = 总权利金 ÷ 乘数
        "combo_price": round(total_premium / _om, 4),
        "fees": fees,                                    # v50.95: 两腿手续费(开/往返)
        "total_premium_net": round(total_premium + fee_round_all, 2),   # 含费实际付出
        "budget_left": round(budget - total_premium, 2),
        "next_pair": next_pair,                    # 下一档规模(预算不够时的解释用)
        "net_delta": round(net_delta, 4),          # 越接近 0 越中性
        "delta_gap_pct": round(gap_pct, 2),        # 两腿 delta 的不平衡度(%)
        "enough_lots": enough,
        "targets": targets,
        "message": msg,
    }


# ===========================================================================
# 实时行情 (新浪财经, 主力连续合约)
# ===========================================================================def _quote_candidates(symbol):
    """生成未来12个自然月的候选合约代码 (如 RB2608...RB2707)"""
    now = datetime.now()
    out = []
    for i in range(12):
        mm = now.month + i
        yy = now.year + (mm - 1) // 12
        mm = (mm - 1) % 12 + 1
        out.append("%s%02d%02d" % (symbol, yy % 100, mm))
    return out


def fetch_quote(code):
    """
    获取品种主力【具体合约】行情 (新浪 nf_ 接口)
    1. 批量探测未来12个自然月候选合约, 按持仓量最大确定主力合约(如 RB2610)
    2. 返回该合约最新价/昨收(上一根日K收盘)/涨跌幅/合约代码
    商品格式: 名称,时间,最新,昨收,今开,...,成交量[13],持仓量[14],...
    股指格式: 最新,昨收,今开,...,成交量[4],...,持仓量[6],...
    """
    symbol = code.upper()
    cands = _quote_candidates(symbol)
    url = "https://hq.sinajs.cn/list=" + ",".join("nf_" + c for c in cands)
    req = urllib.request.Request(url, headers={
        "Referer": "https://finance.sina.com.cn",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    })
    with urllib.request.urlopen(req, timeout=4) as resp:
        raw = resp.read().decode("gbk", "replace")

    best = None
    for m in re.finditer(r'nf_([A-Z]+\d{4})="([^"]*)"', raw):
        ccode, body = m.group(1), m.group(2)
        parts = [p.strip() for p in body.split(",")]
        if not body or len(parts) < 10:
            continue
        try:
            float(parts[0])
            is_index = True
        except ValueError:
            is_index = False
        try:
            if is_index:
                latest = float(parts[0])
                prev_close = float(parts[1])
                oi = float(parts[6])          # 持仓量
            else:
                latest = float(parts[2])
                prev_close = float(parts[3])
                oi = float(parts[14])         # 持仓量
        except (ValueError, IndexError):
            continue
        if latest <= 0:
            continue
        if best is None or oi > best["oi"]:
            best = {"code": ccode, "latest": latest, "prev_close": prev_close,
                    "oi": oi, "is_index": is_index, "parts": parts}

    if best is None:
        raise ValueError("行情数据为空(接口异常或休市)")

    parts = best["parts"]
    if best["is_index"]:
        qt = ""
        for p in parts:
            if len(p) == 8 and p[2] == ":" and p[5] == ":":
                qt = p
                break
    else:
        qt = parts[1]
        if qt and len(qt) == 6 and qt.isdigit():
            qt = "%s:%s:%s" % (qt[0:2], qt[2:4], qt[4:6])

    change = best["latest"] - best["prev_close"]
    change_pct = change / best["prev_close"] * 100 if best["prev_close"] else 0
    return {
        "contract_code": best["code"],       # 具体主力合约, 如 RB2610
        "name": best["code"],
        "latest": best["latest"],
        "prev_close": best["prev_close"],
        "change": change,
        "change_pct": change_pct,
        "time": qt,
    }


def get_quote(code):
    """带缓存的行情获取"""
    now = time.time()
    hit = QUOTE_CACHE.get(code)
    if hit and now - hit[1] < QUOTE_CACHE_TTL:
        return hit[0]
    q = fetch_quote(code)
    QUOTE_CACHE[code] = (q, now)
    return q


# ===========================================================================
# 资金曲线记录模块 (SQLite 持久化)
# - 三个策略分开记录: 期权买方(原 abe) / 期货(原威科夫) / 期权双买
# - 月度明细 + 年度汇总, 年度汇总由月度数据自动累加
# - ⚠ 数据必须存在持久目录: 打包成 exe 后 __file__ 指向临时解压目录(%TEMP%\_MEI*),
#   若按 __file__ 存数据, 程序退出后会被 bootloader 清理 → 记录丢失(已踩坑修复)
# - 数据目录可自定义(云盘同步/换电脑迁移): 优先读 config.json 的 data_dir
# ===========================================================================
def _app_config_dir():
    """配置目录(存 config.json):
    - 打包后 (frozen): %APPDATA%/OpenCalc
    - 开发时: 源码目录
    ⚠ APPDATA 缺失时(少见: 精简环境/非 Explorer 启动)回退到 ~/AppData/Roaming —
      不能直接回退到 ~, 否则会另开一个 <用户目录>/OpenCalc, 用户会以为数据丢了"""
    if getattr(sys, "frozen", False):
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
        return os.path.join(base, "OpenCalc")
    return os.path.dirname(os.path.abspath(__file__))


CONFIG_PATH = os.path.join(_app_config_dir(), "config.json")


def _load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:  # noqa: BLE001
        return {}


def _save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def _persistent_data_dir():
    """默认数据目录:
    - 打包后 (frozen): %APPDATA%/OpenCalc/data
    - 开发时: 源码目录/data
    """
    return os.path.join(_app_config_dir(), "data")


def _app_dir():
    """程序自身所在目录: 打包后 = exe 所在目录; 开发时 = 源码目录.
    ⚠ 更新软件 = 替换/清理这个目录 → 数据绝不能放在它里面"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _is_inside(child, parent):
    """child 是否位于 parent 目录内(含自身); 路径大小写/分隔符不敏感"""
    try:
        c = os.path.normcase(os.path.abspath(child)).rstrip("\\/")
        p = os.path.normcase(os.path.abspath(parent)).rstrip("\\/")
        return c == p or c.startswith(p + os.sep)
    except Exception:  # noqa: BLE001
        return False


# 启动时决定数据目录, 优先级:
#   1) 环境变量 OC_DATA_DIR (测试/便携模式: 一次运行不碰真实数据)
#   2) config.json 里的 data_dir (用户自定义/网盘)
#   3) 程序默认目录 (%APPDATA%/OpenCalc/data)
_config = _load_config()
_custom_data_dir = (_config.get("data_dir") or "").strip()
_env_data_dir = (os.environ.get("OC_DATA_DIR") or "").strip()
if _env_data_dir:
    FUND_DB_PATH = os.path.join(os.path.abspath(os.path.expanduser(_env_data_dir)), "funds.db")
elif _custom_data_dir:
    FUND_DB_PATH = os.path.join(os.path.abspath(os.path.expanduser(_custom_data_dir)), "funds.db")
else:
    FUND_DB_PATH = os.path.join(_persistent_data_dir(), "funds.db")
# ⚠ v50.80: 原来的全局 FUND_DB_CONN 已删除 —— 连接是每线程一个(_DB_LOCAL),
#   那个全局只是"最近一次 _fund_db() 的线程"的连接, 拿它去 close 可能关到别的线程的连接

# ---- 资金曲线策略(v50.59) ----
# ⚠ 'abe' 已改名为「期权买方」: 启动时会把老库里的 abe 批量迁移过来(见 _migrate_strategy_names),
#   读旧备份时也用 STRATEGY_ALIASES 兜底, 保证历史数据不丢
STRATEGY_OPTIONS_BUY = "期权买方"      # 原 abe
STRATEGY_FUTURES = "期货"              # v52.1: 原「威科夫」改名（旧名进别名表, 启动时自动迁移）
STRATEGY_DUAL_BUY = "期权双买"
FUND_STRATEGIES = [STRATEGY_OPTIONS_BUY, STRATEGY_FUTURES, STRATEGY_DUAL_BUY]
# 旧名 → 新名: 启动时据此把库里三张表的历史行批量改名(见 _db_ensure_schema)
STRATEGY_ALIASES = {"abe": STRATEGY_OPTIONS_BUY, "威科夫": STRATEGY_FUTURES}

# ---- 交易记录的三种模式(v50.59): 期权买方 / 期权双买 / 期货 ----
# v55.0: options_sim = 期权买方·模拟盘（同一套字段与算法，只是 mode 不同，数据完全隔离）
TRADE_MODES = ("options", "options_sim", "dual", "futures", "seller")
OPT_BUYER_MODES = ("options", "options_sim")   # 「期权买方口径」的两种（实盘 / 模拟盘）
TRADE_MODE_DEFAULT = "options"
# v53.0: 期权类模式(按期权费率、用 opt_mult 而不是吨位乘数)
#   ⚠ 以前这些地方写的是 mode in OPTION_MODES 的硬编码, 加模式就漏 → 统一用这个常量
OPTION_MODES = ("options", "dual", "seller")


def norm_strategy(name, default=None):
    """策略名归一: 旧名(abe) → 新名; 未知的返回 default(不传则返回原值)"""
    s = (name or "").strip()
    if s in FUND_STRATEGIES:
        return s
    if s in STRATEGY_ALIASES:
        return STRATEGY_ALIASES[s]
    return default if default is not None else s

# 自动备份: 每次数据变动后把库快照到 <数据目录>/backup/, 只保留最近 N 份
AUTO_BACKUP_KEEP = 10
BACKUP_DIRNAME = "backup"
_last_backup_ts = 0.0
# 被 min_interval 合并掉的那些「变更原因」, 攒到下一次真正落盘时一起写进说明
_pending_backup_meta = []
# v50.77: 上面两个是跨线程共享状态(ThreadingHTTPServer) → 读写统一用这把锁
_BACKUP_LOCK = threading.Lock()


def data_dir_risky():
    """数据目录是否落在软件目录内 — 更新软件(替换该目录)会连带删掉数据, 必须提醒用户迁出"""
    return _is_inside(os.path.dirname(FUND_DB_PATH), _app_dir())


def fund_backup_dir():
    return os.path.join(os.path.dirname(FUND_DB_PATH), BACKUP_DIRNAME)


def suggest_safe_data_dir():
    """建议一个「软件目录之外」的数据目录, 供「一键迁出」使用.
    取软件目录的上一级 + OpenCalc数据 (如 D:\\Workbuddy\\开仓计算器 → D:\\Workbuddy\\OpenCalc数据);
    软件若装在盘根(没有上一级)则退回 <盘>:\\OpenCalc数据"""
    app = _app_dir().rstrip("\\/")
    parent = os.path.dirname(app)
    if not parent or os.path.normcase(parent) == os.path.normcase(app):
        drive = os.path.splitdrive(app)[0]
        parent = (drive + os.sep) if drive else ""
    if not parent:
        return ""
    return os.path.join(parent, "OpenCalc数据")


def _backup_meta_path(db_path):
    """备份的说明文件路径: funds_xxx.db → funds_xxx.db.meta.json"""
    return db_path + ".meta.json"


def _write_backup_meta(db_path, reason, detail=""):
    """给这份备份写一份 sidecar 说明(变更原因), 供恢复时判断「要退回到哪一步」.
    ⚠ 故意写在 .db 之外: 不污染备份本体, 恢复时也不会把说明带进库里。
    失败静默——说明是辅助信息, 不能因为它备份失败"""
    try:
        st = os.stat(db_path)
        conn = None
        counts = {}
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % db_path.replace("?", "%3f"), uri=True)
            for key, sql in (("records", "SELECT COUNT(*) FROM records"),
                             ("trades", "SELECT COUNT(*) FROM trade_records"),
                             ("pools", "SELECT COUNT(*) FROM trade_pool_snapshots"),
                             ("reviews", "SELECT COUNT(*) FROM trade_reviews")):
                try:
                    counts[key] = conn.execute(sql).fetchone()[0]
                except Exception:  # noqa: BLE001
                    counts[key] = None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        meta = {
            "reason": (reason or "").strip(),
            "detail": (detail or "").strip(),
            "ts": st.st_mtime,
            "time": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "app_version": APP_VERSION,
            "version_name": _version_name(APP_VERSION),
            "counts": counts,
        }
        tmp = _backup_meta_path(db_path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _backup_meta_path(db_path))
        return meta
    except Exception:  # noqa: BLE001
        return None


def _read_backup_meta(db_path):
    """读备份说明; 老备份没有说明文件 → 返回 None"""
    try:
        with open(_backup_meta_path(db_path), "r", encoding="utf-8") as f:
            meta = json.load(f)
        return meta if isinstance(meta, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _trade_change_detail(rec, verb="保存"):
    """把一条交易记录压成一句话, 作为备份说明(如「期权买方 · 铁矿石 i2701 · 开仓买 6 手」).
    rec 传 None/空 → 返回空串。容错: 任何缺字段都不抛"""
    try:
        if not rec:
            return ""
        if isinstance(rec, dict):
            get = rec.get
        else:
            get = lambda k, dv=None: (rec[k] if k in rec.keys() else dv)  # noqa: E731
        mode = get("mode") or "options"
        mode_name = {"options": "期权买方", "options_sim": "期权买方(模拟盘)", "dual": "期权双买", "futures": "期货"}.get(mode, mode)
        u = (get("underlying") or "").strip()
        ct = (get("contract") or "").strip()
        cp = (get("call_put") or "").strip()
        dr = (get("direction") or "").strip()
        qty = get("qty")
        close_qty = get("close_qty")
        is_close = bool(close_qty)
        seg = [mode_name]
        if u:
            seg.append(u + (" " + ct if ct and ct.lower() != u.lower() else ""))
        # 如「开仓卖 6 手」「平仓买 3 手」—— 方向译成中文, 与记录页口径一致
        act = "平仓" if is_close else "开仓"
        if verb == "删除":
            act = "删除" + act
        parts = [act]
        if cp:
            parts.append(cp)
        if dr:
            parts.append({"buy": "买", "sell": "卖", "long": "多", "short": "空"}.get(str(dr).lower(), dr))
        n = close_qty if is_close else qty
        seg.append("".join(parts) + (" %s 手" % _fmt_qty(n) if n else ""))
        return " · ".join(s for s in seg if s)
    except Exception:  # noqa: BLE001
        return ""


def _fmt_qty(n):
    """手数显示: 整数不带小数点"""
    try:
        f = float(n)
        return str(int(f)) if abs(f - int(f)) < 1e-9 else ("%g" % f)
    except Exception:  # noqa: BLE001
        return str(n)


def _pool_change_detail(rec):
    """监控池快照压成一句话(如「期权买方 · 2026-10-12 · 3 个合约」)
    ⚠ 不列合约名: 侧栏弹窗的备份列表只有 ~330px 宽, 列出来必被截断"""
    try:
        if not rec:
            return ""
        get = rec.get if isinstance(rec, dict) else (lambda k, dv=None: (rec[k] if k in rec.keys() else dv))
        mode = get("mode") or "options"
        mode_name = {"options": "期权买方", "options_sim": "期权买方(模拟盘)", "dual": "期权双买", "futures": "期货"}.get(mode, mode)
        cs = get("contracts") or []
        if isinstance(cs, str):
            try:
                cs = json.loads(cs)
            except Exception:  # noqa: BLE001
                cs = []
        when = (get("snapshot_date") or "").strip()
        seg = [mode_name]
        if when:
            seg.append(when)
        if cs:
            seg.append("%d 个合约" % len(cs))
        return " · ".join(s for s in seg if s)
    except Exception:  # noqa: BLE001
        return ""


def fund_auto_backup(reason="", force=False, min_interval=2.0, detail=""):
    """把当前库快照到 <数据目录>/backup/funds_<时间戳>.db, 轮转只留最近 AUTO_BACKUP_KEEP 份.
    返回备份文件路径; 未备份返回 None.
    ⚠ 用 sqlite3 的 backup API 而非文件复制 — 库可能正被写入, 直接拷文件可能拿到半截状态
    ⚠ min_interval 内的重复触发合并成一次(导入/批量保存时会连续调用, 避免备份风暴)
    ⚠ 合并时把两次的 reason/detail 合并写进同一份说明, 别把后一次的原因丢掉"""
    # 测试/批量造数时可用 OC_NO_AUTO_BACKUP=1 关闭自动备份: 每次数据变动都做一次全库快照,
    # 批量删除(如 E2E 造数后清理)会连续触发备份+轮转, 既慢又会撞到文件批量删除保护
    if os.environ.get("OC_NO_AUTO_BACKUP") == "1" and not force:
        return None

    global _last_backup_ts, _pending_backup_meta
    now = time.time()
    # ⚠ 下面这段是「读-判断-写」共享状态, ThreadingHTTPServer 下多线程会并发进来 → 必须加锁,
    #   否则两个请求可能都判定"该备份"→ 重复生成两份快照(白占一个轮转位), 或丢掉被合并的 reason
    with _BACKUP_LOCK:
        if not force and min_interval and (now - _last_backup_ts) < min_interval:
            # 合并窗口内: 把原因攒起来, 等下一次真正落盘时一并写进说明
            _pending_backup_meta.append((reason or "", detail or ""))
            return None
        # ⚠ v50.80: 「占坑」必须在**离开锁之前** —— 以前是快照做完才写 _last_backup_ts,
        #   两个并发请求都能通过上面的窗口检查, 然后各做一次全库快照(白占一个轮转位)。
        #   代价: 万一下面的快照失败, 这一轮窗口也算"用掉了"——少一次自动备份比多两份重复份数划算,
        #   而且恢复路径还有别的备份兜底。
        _last_backup_ts = now
    conn_in = conn_out = None
    out_path = None
    try:
        if not os.path.exists(FUND_DB_PATH):
            return None
        bdir = fund_backup_dir()
        os.makedirs(bdir, exist_ok=True)
        out_path = os.path.join(bdir, "funds_%s.db" % datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3])
        conn_in = sqlite3.connect(FUND_DB_PATH)
        conn_out = sqlite3.connect(out_path)
        with conn_out:
            conn_in.backup(conn_out)
        conn_out.close()
        conn_in.close()
        conn_in = conn_out = None
        # 写变更说明(本次 + 被合并掉的那些原因)
        with _BACKUP_LOCK:
            merged = _pending_backup_meta + [(reason or "", detail or "")]
            _pending_backup_meta = []
        seen, parts = set(), []
        for r, d in merged:
            txt = (r + ("：" + d if d else "")).strip()
            if txt and txt not in seen:
                seen.add(txt)
                parts.append(txt)
        _write_backup_meta(out_path, " / ".join(p for p in parts if p), "")
        # 轮转: 只保留最近 N 份
        # ⚠ v51.02: 按 mtime 排, 不再按文件名 —— 文件名内嵌的是「创建时的系统时间」,
        #   一旦系统时钟被改过(或测试里造了未来时间戳的样本文件), 文件名排序就不再等于真实先后,
        #   会把刚生成的那份当"最旧"删掉。mtime 是落盘那一刻的, 更贴近真实顺序。
        files = [f for f in os.listdir(bdir) if f.startswith("funds_") and f.endswith(".db")]

        def _mt(f):
            try:
                return os.path.getmtime(os.path.join(bdir, f))
            except OSError:
                return 0
        files.sort(key=_mt)
        for f in files[:-AUTO_BACKUP_KEEP]:
            try:
                os.remove(os.path.join(bdir, f))
            except OSError:
                pass
            # 说明文件跟着走, 别留孤儿
            try:
                m = os.path.join(bdir, f + ".meta.json")
                if os.path.exists(m):
                    os.remove(m)
            except OSError:
                pass
        return out_path
    except Exception:  # noqa: BLE001
        for h in (conn_in, conn_out):
            try:
                if isinstance(h, sqlite3.Connection):
                    h.close()
            except Exception:  # noqa: BLE001
                pass
        # 失败时清掉可能写了一半的备份文件
        if out_path and os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        return None


def fund_backup_list():
    """返回备份文件列表(新→旧): [{name, path, size, mtime, records, trades, reason, detail, ...}]"""
    bdir = fund_backup_dir()
    out = []
    try:
        for f in os.listdir(bdir):
            if f.startswith("funds_") and f.endswith(".db"):
                p = os.path.join(bdir, f)
                st = os.stat(p)
                item = {"name": f, "path": p, "size": st.st_size, "mtime": st.st_mtime,
                        "records": None, "trades": None,
                        "reason": "", "detail": "", "version_name": "", "pools": None, "reviews": None}
                # 顺带读出条数, 让用户在恢复前能看清这份备份里有什么
                # ⚠ 必须 finally 关连接: 老备份可能缺 trade_records 表, 第二条 execute 抛错时
                #   原来的写法会跳过 close() → 每列一次目录就泄漏一个只读连接
                c = None
                try:
                    c = sqlite3.connect("file:%s?mode=ro" % p.replace("?", "%3f"), uri=True)
                    item["records"] = c.execute("SELECT COUNT(*) FROM records").fetchone()[0]
                    item["trades"] = c.execute("SELECT COUNT(*) FROM trade_records").fetchone()[0]
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    if c is not None:
                        try:
                            c.close()
                        except Exception:  # noqa: BLE001
                            pass
                # 变更说明(老备份没有 → 留空, 前端显示「—」)
                meta = _read_backup_meta(p)
                if meta:
                    item["reason"] = meta.get("reason") or ""
                    item["detail"] = meta.get("detail") or ""
                    item["version_name"] = meta.get("version_name") or ""
                    counts = meta.get("counts") or {}
                    if item["trades"] is None:
                        item["trades"] = counts.get("trades")
                    item["pools"] = counts.get("pools")
                    item["reviews"] = counts.get("reviews")
                out.append(item)
    except OSError:
        pass
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


# 备份差异预览用到的表(顺序 = 展示顺序)
_DIFF_TABLES = (
    ("records", "资金曲线"),
    ("trade_records", "交易记录"),
    ("trade_pool_snapshots", "监控池"),
    ("trade_reviews", "复盘笔记"),
    ("equity_daily", "账户日线"),
)


def _table_counts(conn):
    """各表条数; 表不存在(老备份) → None"""
    out = {}
    for t, _label in _DIFF_TABLES:
        try:
            out[t] = conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        except Exception:  # noqa: BLE001
            out[t] = None
    return out


def _ym(v):
    """202610 → '2026-10'"""
    try:
        n = int(v)
        return "%04d-%02d" % (n // 100, n % 100) if n else ""
    except (TypeError, ValueError):
        return ""


def _db_span(conn):
    """数据的时间跨度(用于让人一眼看出这份备份是哪一段的)"""
    r = {}
    try:
        row = conn.execute("SELECT MIN(year*100+month), MAX(year*100+month) FROM records").fetchone()
        r["records_from"], r["records_to"] = _ym(row[0]), _ym(row[1])
    except Exception:  # noqa: BLE001
        r["records_from"] = r["records_to"] = ""
    try:
        row = conn.execute(
            "SELECT MIN(NULLIF(open_date,'')), MAX(NULLIF(open_date,'')) FROM trade_records").fetchone()
        r["trades_from"], r["trades_to"] = (row[0] or ""), (row[1] or "")
    except Exception:  # noqa: BLE001
        r["trades_from"] = r["trades_to"] = ""
    return r


def fund_backup_diff(name):
    """对比一份 .db 备份与**当前库**的差异(恢复前预览, v50.78)。

    返回 {name, mtime, tables:[{key,label,backup,current,delta}], span, current_span, lines}
    · delta = 备份 − 当前(负数=这份备份比现在少, 恢复后会"退回"掉这些记录)
    · lines 是可直接显示给人看的几行说明
    ⚠ 只读打开备份(绝不写); 缺表的老备份 counts 为 None, 不报错
    """
    safe = os.path.basename((name or "").strip())
    if not safe or not safe.startswith("funds_") or not safe.endswith(".db"):
        raise ValueError("备份文件名不合法")
    src = os.path.join(fund_backup_dir(), safe)
    if not os.path.isfile(src):
        raise ValueError("备份不存在：%s" % safe)
    bk = cur = None
    try:
        bk = sqlite3.connect("file:%s?mode=ro" % src.replace("?", "%3f"), uri=True)
        bk_counts = _table_counts(bk)
        bk_span = _db_span(bk)
    finally:
        if bk is not None:
            try:
                bk.close()
            except Exception:  # noqa: BLE001
                pass
    try:
        cur = sqlite3.connect("file:%s?mode=ro" % FUND_DB_PATH.replace("?", "%3f"), uri=True)
        cur_counts = _table_counts(cur)
        cur_span = _db_span(cur)
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass

    tables = []
    lines = []
    for t, label in _DIFF_TABLES:
        b, c = bk_counts.get(t), cur_counts.get(t)
        if b is None and c is None:
            continue
        delta = None if (b is None or c is None) else (b - c)
        tables.append({"key": t, "label": label, "backup": b, "current": c, "delta": delta})
        if delta is None:
            lines.append("%s：备份 %s 条 / 现在 %s 条（这份备份缺这张表）"
                         % (label, "?" if b is None else b, "?" if c is None else c))
        else:
            arrow = "不变" if delta == 0 else ("多 %+d 条" % delta if delta > 0 else "少 %d 条" % delta)
            lines.append("%s：备份 %d 条 / 现在 %d 条（%s）" % (label, b, c, arrow))
    if bk_span.get("records_from") or bk_span.get("records_to"):
        lines.append("备份里的资金曲线跨度：%s ~ %s" % (bk_span.get("records_from") or "—",
                                                      bk_span.get("records_to") or "—"))
    if bk_span.get("trades_from") or bk_span.get("trades_to"):
        lines.append("备份里的交易开仓日跨度：%s ~ %s" % (bk_span.get("trades_from") or "—",
                                                      bk_span.get("trades_to") or "—"))
    return {
        "name": safe,
        "mtime": os.path.getmtime(src),
        "tables": tables,
        "span": bk_span,
        "current_span": cur_span,
        "lines": lines,
    }


def fund_restore_backup(name):
    """用 <数据目录>/backup/<name> 这份 .db 快照覆盖当前库.

    ⚠ 恢复前先把「当前状态」再存一份快照 → 恢复错了还能退回
    ⚠ 用 sqlite3 backup API 反向写入, 不直接拷文件(库可能有关联的 -wal/-journal)
    返回 {records, trades, pools, restored}
    """
    safe = os.path.basename((name or "").strip())
    if not safe or not safe.startswith("funds_") or not safe.endswith(".db"):
        raise ValueError("备份文件名不合法")
    src = os.path.join(fund_backup_dir(), safe)
    if not os.path.isfile(src):
        raise ValueError("备份不存在：%s" % safe)
    # 校验确实是本程序的备份(必须含三张表, 避免选到别的 sqlite 文件)
    chk = sqlite3.connect("file:%s?mode=ro" % src.replace("?", "%3f"), uri=True)
    try:
        tables = {r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        chk.close()
    for t in ("records", "trade_records", "trade_pool_snapshots"):
        if t not in tables:
            raise ValueError("该文件不是本软件的完整备份（缺少 %s 表）" % t)
    # 1) 恢复前保底: 当前状态再存一份
    fund_auto_backup("恢复前", force=True)
    # 2) 换库: 关连接 → 用 backup API 把快照写回当前库 → 重新打开
    #    ⚠ 整段持 _DB_LOCK: 换库期间不能让另一个请求线程在建表/用旧连接
    with _DB_LOCK:
        _close_fund_conn()
        src_conn = sqlite3.connect(src)
        dst_conn = sqlite3.connect(FUND_DB_PATH)
        try:
            with dst_conn:
                src_conn.backup(dst_conn)
        finally:
            src_conn.close()
            dst_conn.close()
        _fund_db()   # 重新打开并确保表结构
    return {
        "restored": safe,
        "records": len(fund_list_records()),
        "trades": len(trade_list_records()),
        "pools": len(trade_pool_list()),
    }


# ===========================================================================
# 检查更新 (v50.41)
# ---------------------------------------------------------------------------
# 更新源: GitHub 仓库 main 分支下的 version.json (清单) + dist/OpenCalc.exe (程序本体)
#   version.json 结构: {"version":5041, "version_name":"v50.41", "date":"2026-09-17",
#                      "notes":["..."], "url":"dist/OpenCalc.exe", "sha256":"...", ...}
#   url 为相对路径时按 UPDATE_BASE 拼绝对地址, 也支持直接填完整 https 地址
# ⚠ 只在用户点「检查更新」时联网, 不自动弹窗、不后台轮询 — 更新提示只落在侧栏小红点
# ===========================================================================
UPDATE_REPO = "zxcools/OpenCalc"
UPDATE_BRANCH = "main"
UPDATE_RAW_BASE = "https://raw.githubusercontent.com/%s/%s" % (UPDATE_REPO, UPDATE_BRANCH.lower())
UPDATE_MANIFEST_URL = UPDATE_RAW_BASE + "/version.json"
UPDATE_TIMEOUT = 8                       # 清单请求超时(秒), 不让界面卡住
# ⚠ 程序本体 ~10MB, 而 raw.githubusercontent.com 在部分网络下会被限速到几十 KB/s
#   (实测 20 分钟只下到 3MB) → 给足 20 分钟, 并在前端显示「已下载 x MB」以免用户以为卡死
UPDATE_DL_TIMEOUT = 1200
UPDATE_DL_UA = "OpenCalc-Updater/1.0"


def _read_url_bytes(url, timeout=None):
    """带 UA 的 GET(部分 CDN 对空 UA 返回 403), 返回 bytes; 失败抛异常"""
    req = urllib.request.Request(url, headers={"User-Agent": UPDATE_DL_UA, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout or UPDATE_TIMEOUT) as r:
        return r.read()


def _update_manifest():
    """拉取并解析 version.json"""
    raw = _read_url_bytes(UPDATE_MANIFEST_URL)
    d = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(d, dict):
        raise ValueError("更新清单格式不正确")
    ver = d.get("version")
    try:
        ver = int(ver)
    except (TypeError, ValueError):
        raise ValueError("更新清单缺少合法的 version 字段")
    # 下载地址: 相对路径 → 拼 raw 基址; 绝对 http(s) 直接用
    url = (d.get("url") or "dist/OpenCalc.exe").strip()
    if not url.lower().startswith(("http://", "https://")):
        url = UPDATE_RAW_BASE + "/" + url.lstrip("/")
    notes = d.get("notes") or []
    if isinstance(notes, str):
        notes = [x for x in notes.split("\n") if x.strip()]
    return {
        "version": ver,
        "version_name": (d.get("version_name") or ("v%s" % ver)).strip(),
        "date": (d.get("date") or "").strip(),
        "url": url,
        "sha256": (d.get("sha256") or "").strip().lower(),
        "size": d.get("size"),
        "notes": [str(x).strip() for x in notes if str(x).strip()][:30],
    }


def update_check():
    """检查是否有新版本. 返回 dict 供前端直接渲染.
    ⚠ 不抛异常给 HTTP 层: 网络不通属于正常情况, 统一返回 ok=False + error 文案"""
    cur = APP_VERSION
    try:
        m = _update_manifest()
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "current": cur,
            "current_name": _version_name(cur),
            # 失败时也带上完整键位: 前端按固定字段渲染, 缺键会让 JS 读到 undefined
            "latest": None,
            "latest_name": "",
            "has_update": False,
            "date": "",
            "notes": [],
            "download_url": "",
            "size": None,
            "frozen": bool(getattr(sys, "frozen", False)),
            "app_dir": _app_dir(),
            "error": "检查更新失败：%s" % _friendly_net_err(e),
        }
    has_new = m["version"] > cur
    return {
        "ok": True,
        "current": cur,
        "current_name": _version_name(cur),
        "latest": m["version"],
        "latest_name": m["version_name"],
        "has_update": has_new,
        "date": m["date"],
        "notes": m["notes"],
        "download_url": m["url"],
        "size": m["size"],
        "frozen": bool(getattr(sys, "frozen", False)),   # 只有 exe 模式才谈得上替换程序
        "app_dir": _app_dir(),
    }


def _version_name(v):
    """5040 → v50.40 (与 README 的版本号写法对齐)；整版号 5200 → v52.0"""
    s = str(int(v))
    if len(s) > 2:
        major, minor = s[:-2], s[-2:]
        if minor == "00":
            return "v%s.0" % major      # v52.0 这种整版，不写成 v52.00
        return "v%s.%s" % (major, minor)
    return "v" + s


def _friendly_net_err(e):
    """把底层网络异常翻译成人话(用户看 'urlopen error timed out' 没有意义)"""
    s = str(e)
    low = s.lower()
    if "timed out" in low or "timeout" in low:
        return "连接超时，请检查网络后重试"
    if "certificate" in low or "ssl" in low:
        return "HTTPS 证书校验失败（可能是网络代理拦截）"
    if "getaddrinfo" in low or "name or service" in low or "nodename" in low:
        return "无法解析更新服务器地址，请检查网络或 DNS"
    if "connection refused" in low or "unreachable" in low:
        return "无法连接到更新服务器"
    if "403" in s or "401" in s:
        return "更新服务器拒绝访问（HTTP %s）" % s.split("403")[-1][:4].strip(" :")
    if "404" in s:
        return "更新清单不存在（仓库里还没有 version.json）"
    return s[:120]


def _update_dir():
    """下载/备份落盘目录: <数据目录>/updates (数据目录外不会被软件更新清掉)"""
    d = os.path.join(os.path.dirname(FUND_DB_PATH), "updates")
    os.makedirs(d, exist_ok=True)
    return d


# 下载进度 (供前端轮询显示, 避免慢速网络下用户以为卡死)
_update_progress = {"downloaded": 0, "total": 0, "running": False, "error": ""}


def update_download():
    """下载最新版 exe 到 <数据目录>/updates/, 返回落地路径.
    ⚠ 先写 .part 临时文件, 校验(大小/sha256)通过后再改名 → 中途断了不会留下半截 exe"""
    m = _update_manifest()
    if m["version"] <= APP_VERSION:
        raise ValueError("当前已是最新版本（%s）" % _version_name(APP_VERSION))
    out_dir = _update_dir()
    fname = "OpenCalc_%s.exe" % m["version_name"].replace("/", "_")
    final = os.path.join(out_dir, fname)
    part = final + ".part"
    total = 0
    _update_progress.update({"downloaded": 0, "total": 0, "running": True, "error": ""})
    try:
        req = urllib.request.Request(m["url"], headers={"User-Agent": UPDATE_DL_UA, "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=UPDATE_DL_TIMEOUT) as r, open(part, "wb") as f:
            declared = r.headers.get("Content-Length")
            while True:
                chunk = r.read(262144)
                if not chunk:
                    break
                f.write(chunk)
                total += len(chunk)
                _update_progress["downloaded"] = total
                _update_progress["total"] = int(declared) if (declared or "").isdigit() else 0
        # 大小校验: 小于 1MB 基本可以断定不是我们的 exe(拿到了错误页/重定向页)
        if total < 1024 * 1024:
            raise ValueError("下载内容异常（仅 %d 字节），可能是网络被拦截" % total)
        if declared and declared.isdigit() and int(declared) != total:
            raise ValueError("下载不完整（%d/%s 字节），请重试" % (total, declared))
        if m["sha256"]:
            h = hashlib.sha256()
            with open(part, "rb") as f:
                for chunk in iter(lambda: f.read(262144), b""):
                    h.update(chunk)
            if h.hexdigest().lower() != m["sha256"]:
                raise ValueError("文件校验失败（sha256 不一致），已丢弃，请重新下载")
        os.replace(part, final)
        _update_progress.update({"running": False, "error": ""})
        return {"path": final, "size": total, "version_name": m["version_name"], "dir": out_dir}
    except Exception as e:
        _update_progress.update({"running": False, "error": _friendly_net_err(e)})
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        raise


def update_backup_current():
    """把「当前正在运行的 exe」备份一份到 <数据目录>/updates/backup/.
    ⚠ 运行中的 exe 不能覆盖, 但可以复制(Windows 允许读取运行中的文件) → 用分块读取而非 shutil.copy
    ⚠ 文件名带时间戳: 用户可能连续备份多次, 不能互相覆盖
    返回 {path, size, version_name}"""
    exe = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else ""
    if not exe or not os.path.isfile(exe):
        raise ValueError("当前是开发模式（非 exe），无需备份程序本体")
    bdir = os.path.join(_update_dir(), "backup")
    os.makedirs(bdir, exist_ok=True)
    name = "OpenCalc_%s_%s.exe" % (_version_name(APP_VERSION),
                                   datetime.now().strftime("%Y%m%d_%H%M%S"))
    dst = os.path.join(bdir, name)
    total = 0
    with open(exe, "rb") as src, open(dst, "wb") as out:
        while True:
            chunk = src.read(262144)
            if not chunk:
                break
            out.write(chunk)
            total += len(chunk)
    # 只保留最近 5 份备份(与资金曲线备份同样的轮转思路, 避免无限堆积占用空间)
    try:
        files = sorted(f for f in os.listdir(bdir) if f.lower().endswith(".exe"))
        for f in files[:-5]:
            os.remove(os.path.join(bdir, f))
    except OSError:
        pass
    return {"path": dst, "size": total, "version_name": _version_name(APP_VERSION), "dir": bdir}


def update_backup_list():
    """已备份的旧版本列表(新→旧)"""
    bdir = os.path.join(_update_dir(), "backup")
    out = []
    try:
        for f in os.listdir(bdir):
            if f.lower().endswith(".exe"):
                p = os.path.join(bdir, f)
                st = os.stat(p)
                out.append({"name": f, "path": p, "size": st.st_size, "mtime": st.st_mtime})
    except OSError:
        pass
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def update_open_folder(path=""):
    """在资源管理器里定位文件/打开目录(下载完成后引导用户去替换程序)"""
    target = (path or "").strip()
    if target and os.path.exists(target):
        if os.path.isfile(target):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(target)], close_fds=True)
        else:
            os.startfile(os.path.normpath(target))  # noqa: S606
        return True
    d = _update_dir()
    if os.path.isdir(d):
        os.startfile(os.path.normpath(d))  # noqa: S606
        return True
    return False


def fund_set_data_dir(new_dir):
    """设置新的数据目录(可指向网盘同步文件夹), 并把现有记录合并迁移过去
    返回 (迁移条数, 说明文字, 失败明细列表); 相同目录返回 (0, "same", [])
    ⚠ 必须迁移「全部三张表」: 资金曲线 records + 交易记录 trade_records + 监控池 trade_pool_snapshots.
      早期版本只迁移了 records → 换数据目录后交易记录全没了(用户会以为数据丢了)
    ⚠ 单条失败不能静默跳过(v50.77): 失败明细要带回前端, 让用户知道少了几条、为什么
    """
    global FUND_DB_PATH
    if _env_data_dir:
        raise ValueError("当前由 OC_DATA_DIR 环境变量锁定数据目录，无法在界面修改")
    new_dir = os.path.abspath(os.path.expanduser((new_dir or "").strip()))
    if not new_dir:
        raise ValueError("数据目录不能为空")
    cur_dir = os.path.dirname(FUND_DB_PATH)
    if os.path.normcase(new_dir) == os.path.normcase(cur_dir):
        return 0, "same", []
    # 读旧库全部数据(迁移用, 在关闭连接前) — 三张表都要
    old_records = fund_list_records()
    old_trades = trade_list_records()
    old_pools = trade_pool_list()
    # 切换前先给旧库留一份完整快照(切完即分离, 出问题可回退)
    fund_auto_backup("切换数据目录前", force=True)
    # 换库: 关旧连接 → 指向新库 → 打开并建表
    # ⚠ 整段持 _DB_LOCK, 别让别的请求线程在建表/用旧连接
    with _DB_LOCK:
        _close_fund_conn()
        FUND_DB_PATH = os.path.join(new_dir, "funds.db")
        _fund_db()
    # 合并迁移(逐条 upsert; 目标库已有且本机没有的记录保留)
    migrated = 0
    for r in old_records:
        fund_upsert(
            r["strategy"], r["year"], r["month"],
            r["initial_equity"], r["end_equity"], r["cash_flow"], r["note"],
            cash=r.get("cash", 0),
        )
        migrated += 1
    # 交易记录 / 监控池: 用保留原 id 的导入函数(幂等, 重复切换不会翻倍)
    # ⚠ 失败必须记下来(以前是静默 pass) —— 迁移条数虚高、还悄悄少了数据
    failures = []
    for i, t in enumerate(old_trades, 1):
        try:
            trade_import_record(t)
            migrated += 1
        except Exception as e:  # noqa: BLE001
            failures.append(_import_fail("交易记录", i, e))
    for i, p in enumerate(old_pools, 1):
        try:
            trade_pool_import_record(p)
            migrated += 1
        except Exception as e:  # noqa: BLE001
            failures.append(_import_fail("监控池", i, e))
    # 持久化配置
    cfg = _load_config()
    cfg["data_dir"] = new_dir
    _save_config(cfg)
    return migrated, "migrated", failures

def fund_data_info():
    """返回当前数据位置信息(UI 显示用)"""
    bks = fund_backup_list()
    return {
        "data_dir": os.path.dirname(FUND_DB_PATH),
        "db_path": FUND_DB_PATH,
        "db_exists": os.path.exists(FUND_DB_PATH),
        "record_count": len(fund_list_records()),
        "is_default": os.path.normcase(os.path.dirname(FUND_DB_PATH)) == os.path.normcase(_persistent_data_dir()),
        # ⚠ 数据是否落在软件目录内: 更新软件会连带删除, 前端需醒目提醒并提供一键迁出
        "risky": data_dir_risky(),
        "app_dir": _app_dir(),
        "suggest_dir": suggest_safe_data_dir(),     # 软件目录之外的推荐位置
        "env_locked": bool(_env_data_dir),          # 由 OC_DATA_DIR 锁定(测试模式)时禁止改
        "backup_dir": fund_backup_dir(),
        "backup_count": len(bks),
        "last_backup": bks[0] if bks else None,
        # v50.80: 交易日历年度提醒 —— 当年(或 11 月起的次年)放假安排还没录入时前端要提示
        "holiday_years": sorted(MARKET_HOLIDAY_YEARS),
        "holiday_missing": calendar_missing_years(),
    }


# ---------------------------------------------------------------------------
# 应用设置 (config.json 的 settings 字段): 默认权益 / 期货默认风险额度百分比
# ---------------------------------------------------------------------------
def get_settings():
    """读取用户设置: 返回 {futures_default_equity, options_default_equity, futures_risk_pct,
    options_risk_pct, frequent_futures, frequent_options} (无则 None/[])

    权益默认值期货/期权**互相独立**; 旧版单一 default_equity 作为两者的回退(向后兼容)。"""
    s = (_load_config().get("settings") or {})
    legacy = s.get("default_equity")   # v50.24 及以前的共用权益, 仅作回退

    def _pick(key):
        v = s.get(key)
        return v if v is not None else legacy

    return {
        "futures_default_equity": _pick("futures_default_equity"),
        "options_default_equity": _pick("options_default_equity"),
        "default_equity": legacy,   # 兼容旧前端读取
        "futures_risk_pct": s.get("futures_risk_pct"),
        "options_risk_pct": s.get("options_risk_pct"),
        "frequent_futures": s.get("frequent_futures") or [],
        "frequent_options": s.get("frequent_options") or [],
        # v51.09: 期权双买的自选单独一份(以前与期权买方共用 frequent_options)
        "frequent_dual": s.get("frequent_dual") or [],
        # v53.1: 期权卖方的自选单独一份（之前 FAV_KEYS 没 S → 加到期货自选里去了）
        "frequent_seller": s.get("frequent_seller") or [],
    }


def save_settings(patch):
    """保存用户设置 (合并, 只更新传入字段; None/空串 = 清除该默认值; 数组 = 覆盖)"""
    cfg = _load_config()
    s = cfg.setdefault("settings", {})
    for k in ("futures_default_equity", "options_default_equity", "default_equity"):
        if k in patch:
            v = patch[k]
            s[k] = None if v in (None, "") else float(v)
    # 已写入任一独立权益键 → 完成迁移, 清掉旧版共用键(避免清除后被 legacy 回退覆盖)
    if "futures_default_equity" in patch or "options_default_equity" in patch:
        s.pop("default_equity", None)
    # 风险额度: 只接受白名单档位(0.5/1/1.5/2/3/4/5, 见 FUTURES/OPTIONS_RISK_OPTIONS), 其余只允许清除
    #   ⚠ 之前任意数字都能存进去(如 999), 虽前端按 <option> 匹配后不会应用, 但配置里留脏值易误导
    for _k, _opts in (("futures_risk_pct", FUTURES_RISK_OPTIONS),
                      ("options_risk_pct", OPTIONS_RISK_OPTIONS)):
        if _k not in patch:
            continue
        v = patch[_k]
        if v in (None, ""):
            s[_k] = None
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            raise ValueError("风险额度必须为数字")
        if fv not in _opts:
            raise ValueError("风险额度只支持 %s" % " / ".join("%g" % x for x in _opts))
        s[_k] = fv
    for k in ("frequent_futures", "frequent_options", "frequent_dual", "frequent_seller"):
        if k in patch:
            v = patch[k]
            s[k] = list(v) if v else []
    _save_config(cfg)
    return get_settings()


# 窗口置顶 (Always on Top): 按页面标题找主窗口, SetWindowPos 置顶/取消
def set_window_pin(pin):
    """把主窗口置顶(pin=True)或取消置顶(pin=False); 成功返回 True"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.SetWindowPos.restype = wintypes.BOOL
        hwnd = user32.FindWindowW(None, APP_NAME)   # 窗口标题 = 页面 title
        if not hwnd:
            return False
        HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
        SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
        flag = HWND_TOPMOST if pin else HWND_NOTOPMOST
        return bool(user32.SetWindowPos(hwnd, flag, 0, 0, 0, 0,
                                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))
    except Exception:  # noqa: BLE001
        return False


def fs_list_dirs(path=""):
    """列出目录下的子文件夹与可用盘符, 供软件内置的「文件夹浏览器」使用.

    ⚠ 不用 Windows 原生对话框: 原实现走 COM IFileOpenDialog, vtable 槽位算错
      (SetOptions 应在 9 / SetTitle 17 / GetResult 20, 却写成 19/21/22) → 调用直接失败;
      且对话框无属主窗口, 在浏览器窗口前面弹不出来, 用户体感就是「点了没反应」。
    返回: {ok, path, parent, dirs:[名称], drives:[C:\\], sep}
    """
    raw = (path or "").strip().strip('"')
    if raw:
        target = os.path.abspath(os.path.expanduser(raw))
    else:
        target = os.path.dirname(FUND_DB_PATH)
    # 路径不可用时回退: 先回盘根, 再回用户目录
    if not os.path.isdir(target):
        drive, _ = os.path.splitdrive(os.path.abspath(target))
        for cand in ((drive + os.sep) if drive else "", os.path.expanduser("~")):
            if cand and os.path.isdir(cand):
                target = cand
                break
        else:
            target = os.path.expanduser("~")
    drives = []
    if os.name == "nt":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            root = letter + ":\\"
            if os.path.exists(root):
                drives.append(root)
    dirs = []
    err = ""
    try:
        with os.scandir(target) as it:
            for e in it:
                if e.name.startswith("."):
                    continue                      # 跳过隐藏目录(.git 等)
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                # 跳过系统隐藏目录(如 C:\$Recycle.Bin)
                try:
                    if getattr(e.stat(), "st_file_attributes", 0) & 0x2:
                        continue
                except OSError:
                    pass
                dirs.append(e.name)
    except OSError as e:
        err = "无法读取该目录: %s" % e
    dirs.sort(key=lambda n: n.lower())
    parent = os.path.dirname(target.rstrip("\\/"))
    if not parent or os.path.normcase(parent) == os.path.normcase(target):
        parent = ""                                # 已在盘根 → 没有上一级
    return {
        "ok": not err,
        "error": err,
        "path": target,
        "parent": parent,
        "dirs": dirs,
        "drives": drives,
        "sep": os.sep,
        "count": len(dirs),
    }


_DB_LOCAL = threading.local()      # 每线程一个连接
_DB_LOCK = threading.RLock()       # 建表/补列串行化
_DB_SCHEMA_FOR = {"path": None}    # 已完成建表/补列的库路径


def _close_fund_conn():
    """关掉并清空**当前线程**的库连接 + 标记表结构待重建。

    ⚠ 连接是「每线程一个」(_DB_LOCAL) —— 这里只关自己这一个。
      其它线程的连接不归我们管: 它们在 `_fund_db()` 里会先比库路径、再用 `SELECT 1`
      探活, 发现失效就自己重连 (v50.80: 原先关的是一个被各线程轮流覆盖的全局变量,
      等于可能去关别的线程正在用的连接, 与注释写的行为不一致)
    ⚠ 调用方应持有 _DB_LOCK(RLock), 让换库动作与建表/补列互斥"""
    conn = getattr(_DB_LOCAL, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        _DB_LOCAL.conn = None
        _DB_LOCAL.path = None
    # 换库后需要重新建表/补列
    _DB_SCHEMA_FOR["path"] = None


def _fund_db():
    """懒加载 SQLite。
    ⚠ 必须「每线程一个连接」: 服务端是 ThreadingHTTPServer, 一个请求一个线程;
      多线程共用一个 sqlite3 连接(即便 check_same_thread=False)会在并发时抛
      sqlite3.InterfaceError: bad parameter or other API misuse —— 浏览器同时发
      groups/pool/detail 多个请求时必现。
    建表与补列只对同一个库路径做一次, 用锁保护。
    """
    conn = getattr(_DB_LOCAL, "conn", None)
    # ⚠ 必须连库路径一起缓存: 用户切换数据目录后, 缓存的连接还指着旧库文件 → 会写到旧库里去
    if conn is not None:
        if getattr(_DB_LOCAL, "path", None) != FUND_DB_PATH:
            # v50.80: 换库了 → 把旧连接关掉再重开(不关的话旧库文件句柄一直挂着,
            #   Windows 上会让那个文件删不掉/覆盖不了)
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            conn = None
        else:
            try:
                conn.execute("SELECT 1")     # 连接可能已被外部 close()(数据目录切换等)
            except Exception:  # noqa: BLE001
                conn = None
    if conn is None:
        os.makedirs(os.path.dirname(FUND_DB_PATH), exist_ok=True)
        conn = sqlite3.connect(FUND_DB_PATH, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        _DB_LOCAL.conn = conn
        _DB_LOCAL.path = FUND_DB_PATH
    with _DB_LOCK:
        if _DB_SCHEMA_FOR["path"] == FUND_DB_PATH:
            return conn
        _db_ensure_schema(conn)
        _DB_SCHEMA_FOR["path"] = FUND_DB_PATH
    return conn


def _db_ensure_schema(conn):
    """建表 + 老库补列(幂等). 只在 _fund_db 首次拿到某库路径时执行一次."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS records (
            strategy    TEXT    NOT NULL,
            year        INTEGER NOT NULL,
            month       INTEGER NOT NULL,
            initial_equity REAL NOT NULL,
            end_equity    REAL NOT NULL,
            cash_flow     REAL NOT NULL DEFAULT 0,
            cash          REAL NOT NULL DEFAULT 0,
            note        TEXT,
            monthly_pnl REAL,
            month_return_rate REAL,
            created_at  TEXT,
            updated_at  TEXT,
            PRIMARY KEY (strategy, year, month)
        )
        """
    )
    # 兼容旧库: 若缺少 cash 列则 ALTER 添加
    cols = [row[1] for row in conn.execute("PRAGMA table_info(records)").fetchall()]
    if "cash" not in cols:
        conn.execute("ALTER TABLE records ADD COLUMN cash REAL NOT NULL DEFAULT 0")
    # 交易记录 (策略=期权买方, 与资金曲线共用 SQLite, 一次导出备份包含所有数据)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trade_records (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy      TEXT    NOT NULL DEFAULT 'abe',
            underlying    TEXT    NOT NULL,     -- 开仓标的(合约基础), 如 ao611
            contract      TEXT    NOT NULL,     -- 完整合约代码, 如 ao611P2500
            op_type       TEXT    NOT NULL,     -- 'open' / 'close'
            open_date     TEXT,                 -- YYYY-MM-DD
            open_delta    REAL,
            target_delta  REAL,
            call_put      TEXT,                 -- 'C' 看涨 / 'P' 看跌
            direction     TEXT    NOT NULL,     -- 'buy' 买入 / 'sell' 卖出
            open_price    REAL,                 -- 开仓价(开仓记录)
            qty           INTEGER NOT NULL,     -- 开仓/平仓数量(平仓记录存 close_qty)
            premium       REAL    NOT NULL,     -- 权利金(元/手 × 数量)
            close_qty     INTEGER,              -- 仅平仓: 平仓数量
            close_price   REAL,                 -- 仅平仓: 平仓价
            pnl           REAL,                 -- 仅平仓: 逐笔盈亏
            close_date    TEXT,                 -- 仅平仓: 平仓日期
            note          TEXT,
            created_at    TEXT,
            updated_at    TEXT
        )
        """
    )
    # 监控池快照历史
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trade_pool_snapshots (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy       TEXT    NOT NULL DEFAULT 'abe',
            snapshot_date  TEXT    NOT NULL,    -- YYYY-MM-DD
            contracts      TEXT    NOT NULL,    -- JSON 数组: ["si","lc","fu",...]
            note           TEXT,
            created_at     TEXT
        )
        """
    )
    # 复盘笔记(期货模式详情页最下方)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trade_reviews (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            mode        TEXT    NOT NULL DEFAULT 'options',
            underlying  TEXT    NOT NULL DEFAULT '',
            review_at   TEXT    NOT NULL,     -- ISO 时间, 默认当前时间
            content     TEXT    NOT NULL DEFAULT '',
            created_at  TEXT,
            batch       TEXT                  -- 批次号: 复盘跟着「哪一条记录」走(v50.52)
        )
        """
    )
    # ---- 老库补列(幂等): trade_records.mode/初次止损止盈/测算快照; 监控池.mode ----
    def _ensure_cols(table, cols):
        have = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table).fetchall()}
        for name, decl in cols:
            if name not in have:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))
    _ensure_cols("trade_records", [
        ("mode", "TEXT NOT NULL DEFAULT 'options'"),   # 'options' 期权 / 'futures' 期货
        ("init_stop", "REAL"),                          # 期货: 初次止损价
        ("init_target", "REAL"),                        # 期货: 初次止盈价
        ("calc_json", "TEXT"),                          # 期货: 开仓计算器测算结果快照(JSON)
        ("batch", "TEXT"),                              # 批次号: 空=默认批次(手动新增/老数据); 非空=独立成一条主页记录
        ("iv", "REAL"),                                 # v50.61 期权: 开仓时该品种的 IV(%)
        ("iv_pct", "REAL"),                             # v50.61 期权: 当时 IV 所处百分位(%)
        ("open_time", "TEXT"),                          # v50.70 开仓时间 HH:MM (判平今/平昨)
        ("close_time", "TEXT"),                         # v50.70 平仓时间 HH:MM
        ("close_today", "TEXT"),                        # v50.74 平今/平昨 手选: ''自动 / '1'平今 / '0'平昨
        ("close_reason", "TEXT"),                       # v51.02 平仓原因(止损触发/阶段止盈/跟踪止损/换月/到期…)
        ("open_state", "TEXT"),                         # v51.07 开仓状态: normal/trail/regress/touch(v56.0 触碰均线)
    ])
    # v51.15: 账户权益日线(收盘价口径) —— 每天手工录一条「收盘权益 + 可用资金」
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS equity_daily (
            d          TEXT PRIMARY KEY,     -- YYYY-MM-DD
            equity     REAL NOT NULL,        -- 当日收盘权益(收盘价口径, 非结算价)
            available  REAL,                 -- 当日可用资金
            note       TEXT,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    # v52.12: 持仓成本(成本口径)随记录同步 —— 小程序没有交易记录, 只能靠这个字段画仓位占比
    # v54.0: 账户变动(当日出入金) —— 正 = 入金 / 负 = 提现；日涨跌要把它剔除
    #   ⚠ 与资金曲线的 records.cash_flow **口径相反**（那边正=出金），合并计算时要先取负号
    _ensure_cols("equity_daily", [("pos_cost", "REAL"), ("flow", "REAL")])
    _ensure_cols("records", [("pos_cost", "REAL")])
    _ensure_cols("trade_pool_snapshots", [("mode", "TEXT NOT NULL DEFAULT 'options'")])
    # v53.1: 期权卖方的止盈价/止损价（按开仓时算的存下来，详情持仓表直接显示）
    _ensure_cols("trade_records", [("tp_price", "REAL"), ("sl_price", "REAL"),
                                   ("tp_pct", "REAL"), ("sl_pct", "REAL"),
                                   # v53.6: 每手保证金(手填) + 开仓时权益(算占权益的分母)
                                   ("margin_per_lot", "REAL"), ("open_equity", "REAL")])
    _ensure_cols("trade_reviews", [
        ("mode", "TEXT NOT NULL DEFAULT 'options'"),
        ("batch", "TEXT"),        # v50.52: 复盘按 (标的, 批次) 归属, 不再按品种共享
    ])
    # ---- v50.59: 老库策略改名 'abe' → '期权买方'(幂等, 表不存在则跳过) ----
    for _old, _new in STRATEGY_ALIASES.items():
        for _tbl in ("records", "trade_records", "trade_pool_snapshots"):
            try:
                conn.execute("UPDATE %s SET strategy=? WHERE strategy=?" % _tbl, (_new, _old))
            except sqlite3.OperationalError:
                pass
    # ---- v50.67: 双买记录的「开仓价」口径纠正(幂等, 见函数注释) ----
    _migrate_dual_open_price(conn)
    try:
        conn.commit()
    except Exception:
        pass


def _option_mult(code):
    """期权合约乘数: OPTION_MULT_OVERRIDES 优先, 否则取品种的 opt_mult(缺省 = 期货乘数)。"""
    c = get_contract(code)
    if not c:
        return 1.0
    try:
        return float(OPTION_MULT_OVERRIDES.get(c["code"], c["opt_mult"]) or 1) or 1.0
    except (TypeError, ValueError):
        return 1.0


def _migrate_dual_open_price(conn):
    """v50.67 一次性纠正历史数据: 期权双买的开仓价原先把**每手权利金**存成了价格。

    价格应该是「期权价格」(行情报价口径, 与止盈目标价同一口径), 而老代码存的是
    期权价格 × 期权乘数 —— 乘数=1 的品种(如 lc)看不出来, 乘数>1 的品种(如 SH=30)
    价格会凭空放大几十倍。

    判定特征: mode='dual' 且 open_price 恰好等于 premium/qty(每手权利金)。
    因为 premium 就是按「价格 × 乘数 × 手数」算出来的, 只有被乘过乘数才会两者相等;
    改完之后该等式不再成立 → 重复执行不会再动它(天然幂等)。
    改写历史数据前先做一次强制备份。
    """
    try:
        rows = conn.execute(
            "SELECT id, underlying, open_price, qty, premium FROM trade_records "
            "WHERE IFNULL(mode,'options')='dual' AND op_type='open' "
            "  AND qty>0 AND premium>0 AND open_price>0"
        ).fetchall()
    except sqlite3.OperationalError:
        return 0
    todo = []
    for r in rows:
        mult = _option_mult(r["underlying"])
        if mult <= 1:
            continue                       # 乘数=1 时价格本来就等于每手权利金, 无需处理
        per_lot = (r["premium"] or 0) / r["qty"]
        if abs((r["open_price"] or 0) - per_lot) > 0.005:
            continue                       # 已经是价格口径(或用户手改过) → 不动
        todo.append((r["id"], round(r["open_price"] / mult, 4), r["open_price"]))
    if not todo:
        return 0
    fund_auto_backup("双买开仓价口径修正前", force=True)    # 改写历史数据前先留一份
    for _id, _px, _old in todo:
        conn.execute("UPDATE trade_records SET open_price=? WHERE id=?", (_px, _id))
    print("[migrate] 期权双买开仓价口径修正: %d 条 (价格 ÷ 期权乘数)" % len(todo), file=sys.stderr)
    return len(todo)


def _calc_record_metrics(initial_equity, end_equity, cash_flow):
    """根据用户输入自动推算: 本月盈亏 + 本月收益率
    公式 (用户明确约定):
      本月盈亏 = 本月末权益 - 月初权益 + 出入金   (出金为正)
      本月收益率 = 本月盈亏 / 月初权益
    """
    monthly_pnl = end_equity - initial_equity + cash_flow
    rate = monthly_pnl / initial_equity if initial_equity > 0 else 0.0
    return monthly_pnl, rate


def _fund_record_to_dict(r):
    return {
        "strategy": r["strategy"],
        "year": r["year"],
        "month": r["month"],
        "record_date": "%04d-%02d-01" % (r["year"], r["month"]),  # 用月初当作时间戳; UI 实际显示年月
        "initial_equity": r["initial_equity"],
        "end_equity": r["end_equity"],
        "cash_flow": r["cash_flow"],
        "cash": r["cash"] if "cash" in r.keys() else 0.0,
        "monthly_pnl": r["monthly_pnl"] or 0.0,
        "month_return_rate": r["month_return_rate"] or 0.0,
        "note": r["note"] or "",
    }


def fund_list_records(strategy=None):
    db = _fund_db()
    # 默认按年月降序: 最新在最上(用户阅读顺序)
    if strategy:
        rows = db.execute(
            "SELECT * FROM records WHERE strategy=? ORDER BY year DESC, month DESC",
            (strategy,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM records ORDER BY strategy, year DESC, month DESC"
        ).fetchall()
    return [_fund_record_to_dict(r) for r in rows]


def fund_upsert(strategy, year, month, initial_equity, end_equity, cash_flow, note, cash=0):
    strategy = norm_strategy(strategy)      # v50.59: 老备份里的 'abe' 自动认成「期权买方」
    if strategy not in FUND_STRATEGIES:
        raise ValueError("未知策略: %s (支持: %s)" % (strategy, "、".join(FUND_STRATEGIES)))
    if not (1 <= month <= 12):
        raise ValueError("月份必须 1-12")
    initial_equity = float(initial_equity)
    end_equity = float(end_equity)
    cash_flow = float(cash_flow or 0)
    cash = float(cash or 0)
    monthly_pnl, rate = _calc_record_metrics(initial_equity, end_equity, cash_flow)
    now = datetime.now().isoformat(timespec="seconds")
    db = _fund_db()
    try:
        db.execute("BEGIN")
        db.execute(
            """
            INSERT INTO records (strategy, year, month, initial_equity, end_equity,
                                 cash_flow, cash, note, monthly_pnl, month_return_rate,
                                 created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(strategy, year, month) DO UPDATE SET
              initial_equity=excluded.initial_equity,
              end_equity=excluded.end_equity,
              cash_flow=excluded.cash_flow,
              cash=excluded.cash,
              note=excluded.note,
              monthly_pnl=excluded.monthly_pnl,
              month_return_rate=excluded.month_return_rate,
              updated_at=excluded.updated_at
            """,
            (strategy, year, month, initial_equity, end_equity, cash_flow, cash, note,
             monthly_pnl, rate, now, now),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    _cloud_mark("records", "%s|%s|%s" % (strategy, year, month))   # v52.5
    return True


def fund_delete(strategy, year, month):
    db = _fund_db()
    db.execute(
        "DELETE FROM records WHERE strategy=? AND year=? AND month=?",
        (strategy, year, month),
    )
    _cloud_mark("records", "%s|%s|%s" % (strategy, year, month), deleted=True)   # v52.5


def fund_clear_all():
    """一键清除所有**资金曲线**记录(三策略都清); 返回剩余条数(应为 0)
    ⚠ 只删 records, 不动 trade_records / trade_pool_snapshots / trade_reviews
      (tests.py 就在验证这条契约; 界面走的是下面的 fund_clear_all_safe)"""
    db = _fund_db()
    db.execute("DELETE FROM records")
    return db.execute("SELECT COUNT(*) FROM records").fetchone()[0]


def fund_clear_all_safe():
    """带错误检测的清除, 返回 (ok, msg); 区分只读/被锁等具体原因"""
    import os as _os
    db_path = FUND_DB_PATH
    db_dir = _os.path.dirname(db_path)
    # 1. 目录可写?
    if not _os.access(db_dir, _os.W_OK):
        return False, "数据目录不可写（可能指向了网盘或被锁的路径）：%s\n请在「⚙ 数据位置」里改回默认（%%APPDATA%%\\OpenCalc\\data）" % db_dir
    # 2. 文件存在?
    if _os.path.exists(db_path):
        if not _os.access(db_path, _os.W_OK):
            return False, "数据库文件被设为只读或被其他程序占用：%s\n请关闭其他 OpenCalc.exe 实例后重试，或右键文件去掉「只读」属性" % db_path
    # 3. SQLite 检测: 试写一行再回滚, 确认连接可写
    try:
        db = _fund_db()
        # SQLite PRAGMA quick_check + journal_mode
        row = db.execute("PRAGMA quick_check").fetchone()
        if row and row[0] != "ok":
            return False, "数据库已损坏: %s\n请尝试「⬇ 导出备份」后改用其他数据目录" % (row[0],)
        # 试执行 DELETE 后立刻 ROLLBACK, 检测是否只读
        try:
            db.execute("BEGIN")
            db.execute("DELETE FROM records")
            db.execute("ROLLBACK")
        except Exception as e:
            db.execute("ROLLBACK")
            err = str(e).lower()
            if "readonly" in err or "locked" in err or "lock" in err:
                return False, "数据库被锁/只读: %s\n请检查:\n① 是否多个 OpenCalc.exe 在运行(任务管理器结束重复进程)\n② 数据目录文件属性是否有「只读」\n③ 数据目录是否在网盘(网盘未同步会临时锁文件)" % str(e)
            raise
    except Exception as e:
        return False, "数据库连接失败: %s" % str(e)
    # 4. 实际执行清除
    try:
        db.execute("DELETE FROM records")
        n = db.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        return True, n
    except Exception as e:
        return False, "清除失败: %s" % str(e)


def fund_yearly_summary(strategy):
    """年度汇总 = 由月度明细自动累加
    年初权益 = 该年首个有记录的月份的"月初权益"
    年末权益 = 该年最后一个有记录的月份的"本月末权益"
    总出入金 = sum(月度出入金)
    年度总盈亏 = (年末权益 - 年初权益 + 总出入金)
    年化收益率 = 年度总盈亏 / 年初权益
    """
    rows = fund_list_records(strategy)
    by_year = {}
    for r in rows:
        by_year.setdefault(r["year"], []).append(r)
    summary = []
    # 年度按降序: 最新年份在最上
    for year in sorted(by_year.keys(), reverse=True):
        recs = sorted(by_year[year], key=lambda x: x["month"])
        if not recs:
            continue
        initial_eq = recs[0]["initial_equity"]
        end_eq = recs[-1]["end_equity"]
        total_cf = sum(m["cash_flow"] for m in recs)
        yearly_pnl = end_eq - initial_eq + total_cf
        annualized = yearly_pnl / initial_eq if initial_eq > 0 else 0.0
        summary.append({
            "year": year,
            "initial_equity": initial_eq,
            "end_equity": end_eq,
            "total_cash_flow": total_cf,
            "yearly_pnl": yearly_pnl,
            "annualized_return_rate": annualized,
            "month_count": len(recs),
        })
    return summary


# ===== v52.5: 云端同步埋点（微信云开发，见 cloud_sync.py） =====
#   ⚠ 只做"本地记账"：写库/删除后更新 sync_state / sync_tombstone，不联网
#   ⚠ 没配 cloud_config.json 时整段跳过 —— 否则每次写库都要多读一次配置 + 多两次 sqlite 写入
_CLOUD_CFG = {"key": None, "val": None}


def _cloud_cfg():
    """读数据目录下的 cloud_config.json（按 mtime 缓存，改配置不用重启）"""
    ddir = os.path.dirname(FUND_DB_PATH)
    p = os.path.join(ddir, "cloud_config.json")
    try:
        st = os.stat(p)
        key = (p, st.st_mtime, st.st_size)
    except OSError:
        return None
    if _CLOUD_CFG["key"] != key:
        _CLOUD_CFG["val"] = None
        try:
            import cloud_sync
            _CLOUD_CFG["val"] = cloud_sync.load_config(ddir)
        except Exception:  # noqa: BLE001
            _CLOUD_CFG["val"] = None
        _CLOUD_CFG["key"] = key
    return _CLOUD_CFG["val"]


def _cloud_mark(tbl, pk, deleted=False):
    """记一条待同步（本地 SQLite 操作，毫秒级，不联网，失败静默）"""
    if os.environ.get("OC_NO_CLOUD_SYNC") == "1":
        return
    if not _cloud_cfg():
        return
    try:
        import cloud_sync
        conn = _fund_db()
        if deleted:
            cloud_sync.tombstone(conn, tbl, pk)
        else:
            cloud_sync.touch(conn, tbl, pk)
    except Exception:  # noqa: BLE001
        pass


def cloud_sync_now(tables=None, log=None):
    """跑一轮完整同步（阻塞，API 用）；未配置 → {"ok": False, "skipped": "not_configured"}"""
    try:
        import cloud_sync
        # v52.12: 先把最新持仓成本写进 equity_daily / records，再推 →
        #   手机端没有交易记录，只能靠这两个字段画「仓位占比」
        _refresh_pos_costs()
        return cloud_sync.sync_all(_fund_db(), os.path.dirname(FUND_DB_PATH),
                                   tables=tables, log=log)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}


def cloud_status():
    try:
        import cloud_sync
        return cloud_sync.status(os.path.dirname(FUND_DB_PATH))
    except Exception as e:  # noqa: BLE001
        return {"configured": False, "error": str(e)[:120]}


# ===== v51.15: 账户权益日线(收盘价口径) =====
#   数据源：用户每天收盘后手录一条「收盘权益 + 可用资金」(15:00~15:30 券商 App 上的动态权益)
#   ⚠ 口径是**收盘价**，不是结算价：与资金曲线的月末权益(结算口径)会有零点几的差，展示时要标清楚
#   出入金：不在这里录，统一从资金曲线的 records.cash_flow 取(用户定的口径)

def _eq_date(s):
    """日期归一成 YYYY-MM-DD；接受 2026-11-25 / 2026/11/25 / 20261125"""
    raw = str(s or "").strip()
    if not raw:
        raise ValueError("请填写日期")
    raw = raw.replace("/", "-").replace(".", "-")
    parts = [x for x in raw.split("-") if x != ""]
    if len(parts) == 3:
        y, m, d = parts
        out = "%04d-%02d-%02d" % (int(y), int(m), int(d))
    elif len(raw) == 8 and raw.isdigit():
        out = "%s-%s-%s" % (raw[:4], raw[4:6], raw[6:])
    else:
        raise ValueError("日期格式请用 2026-11-25")
    datetime.strptime(out, "%Y-%m-%d")      # 非法日期(如 2-30)直接抛错
    return out


def _eq_float(v, label):
    if v in (None, ""):
        raise ValueError("请填写%s" % label)
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字" % label)
    if not (abs(f) < 1e12):
        raise ValueError("%s 超出合理范围" % label)
    return f


def equity_upsert(d, equity, available=None, note="", flow=None):
    """录/改某一天的收盘权益。同一天重复录 → 覆盖
    flow(v54.0): 当日账户变动，**正 = 入金 / 负 = 提现**（与 records.cash_flow 相反，计算时取负）"""
    d = _eq_date(d)
    eq = _eq_float(equity, "收盘权益")
    if eq <= 0:
        raise ValueError("收盘权益必须大于 0")
    av = None if available in (None, "") else _eq_float(available, "可用资金")
    fl = 0.0 if flow in (None, "") else _eq_float(flow, "账户变动")
    now = datetime.now().isoformat(timespec="seconds")
    db = _fund_db()
    db.execute(
        "INSERT INTO equity_daily (d, equity, available, note, flow, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(d) DO UPDATE SET equity=excluded.equity, available=excluded.available, "
        "note=excluded.note, flow=excluded.flow, updated_at=excluded.updated_at",
        (d, round(eq, 2), None if av is None else round(av, 2), (note or "").strip(),
         round(fl, 2), now, now),
    )
    _cloud_mark("equity_daily", d)          # v52.5: 标记待同步
    return d


def equity_delete(d):
    d = _eq_date(d)
    db = _fund_db()
    db.execute("DELETE FROM equity_daily WHERE d=?", (d,))
    _cloud_mark("equity_daily", d, deleted=True)     # v52.5: 记墓碑，否则另一端会把删掉的拉回来
    return True


def equity_days():
    """全部日权益，按日期升序"""
    db = _fund_db()
    rows = db.execute("SELECT d, equity, available, note, flow FROM equity_daily ORDER BY d ASC").fetchall()
    return [{"d": r["d"], "equity": round(r["equity"], 2),
             "available": (None if r["available"] is None else round(r["available"], 2)),
             "note": r["note"] or "",
             "flow": round((r["flow"] or 0.0), 2)} for r in rows]


def _equity_base():
    """期初基准 = 资金曲线最早一条月度记录的月初权益；cash_flow 合计(正=出金/提现, 负=入金)
    ⚠ cash_flow 的口径与资金曲线一致: **正数 = 出金(提现)**, 负数 = 入金
      (见 _calc_record_metrics: 本月盈亏 = 月末 − 月初 + cash_flow)
    ⚠ 用月度现金流的合计，不按天摊 —— 日线里不记出入金(用户订的口径)"""
    db = _fund_db()
    row = db.execute(
        "SELECT strategy, year, month, initial_equity FROM records ORDER BY year ASC, month ASC LIMIT 1"
    ).fetchone()
    if not row:
        return {"date": "", "equity": 0.0, "net_flow": 0.0}
    flow = db.execute("SELECT IFNULL(SUM(cash_flow), 0) FROM records").fetchone()[0] or 0.0
    # v54.0: 再加上每日记录里的账户变动（正=入金 → 取负号成「正=出金」）
    day_flow = db.execute("SELECT IFNULL(SUM(flow), 0) FROM equity_daily").fetchone()[0] or 0.0
    return {"date": "%04d-%02d" % (row["year"], row["month"]),
            "equity": round(row["initial_equity"], 2),
            "net_flow": round(float(flow) - float(day_flow), 2)}


def _eq_equity_before(ym):
    """某月(YYYY-MM)之前最近一条资金曲线月末权益；没有则返回 None
    ⚠ 日线第一根的「开」必须用它(而不是期初基准 2025-11)，否则第一根会凭空暴涨几十个点"""
    db = _fund_db()
    row = db.execute(
        "SELECT end_equity FROM records WHERE (year * 100 + month) < ? "
        "ORDER BY year DESC, month DESC LIMIT 1",
        (int(ym[:4]) * 100 + int(ym[5:7]),),
    ).fetchone()
    return round(row["end_equity"], 2) if row and row["end_equity"] else None


def _eq_mdd(values):
    """最大回撤(负数，如 -0.0842)；峰值按历史最高权益走"""
    peak, mdd = None, 0.0
    for v in values:
        if v is None:
            continue
        if peak is None or v > peak:
            peak = v
        if peak and peak > 0:
            dd = (v - peak) / peak
            if dd < mdd:
                mdd = dd
    return round(mdd, 6)


def _eq_hold_cost_series():
    """按日期重放期权持仓成本(仅 options/dual)，返回 {日期: 当日收盘时持仓成本合计}
    成本口径：买入开仓 +权利金；卖出开仓 −权利金；平仓按 FIFO 扣掉对应成本
    ⚠ 这个「成本」只用来算仓位占比(成本口径)，不影响权益"""
    db = _fund_db()
    rows = db.execute(
        "SELECT id, contract, op_type, direction, open_date, close_date, qty, close_qty, premium "
        "FROM trade_records WHERE IFNULL(mode, 'options') IN ('options', 'options_sim', 'dual') ORDER BY id ASC"
    ).fetchall()
    events = []
    for r in rows:
        raw = (r["open_date"] or "") if r["op_type"] == "open" else (r["close_date"] or "")
        raw = str(raw).strip()[:10]
        if not raw:
            continue
        events.append((raw, r["id"], r))
    events.sort(key=lambda x: (x[0], x[1]))
    lots, out = {}, {}
    for day, _rid, r in events:
        key = (r["contract"] or "").strip().upper()
        if r["op_type"] == "open":
            q = int(r["qty"] or 0)
            if q <= 0:
                continue
            per = (r["premium"] or 0) / q
            if (r["direction"] or "buy") == "sell":
                per = -per          # 卖出开仓收钱 → 成本为负
            lots.setdefault(key, []).append([q, per])
        else:
            q = int(r["close_qty"] or 0)
            queue = lots.get(key) or []
            while q > 0 and queue:
                lot = queue[0]
                take = min(q, lot[0])
                lot[0] -= take
                q -= take
                if lot[0] <= 0:
                    queue.pop(0)
        out[day] = round(sum(l[0] * l[1] for v in lots.values() for l in v), 2)
    return out


def _refresh_pos_costs():
    """把「当日/当月持仓成本」写进 equity_daily.pos_cost 与 records.pos_cost

    · 成本来自 _eq_hold_cost_series() 的持仓重放（只有电脑端有交易记录，手机端没有）
    · ⚠ 只在真的变了才 UPDATE，并且**顺手更新 updated_at** —— 不改时间戳的话云端按 LWW
      会认为这条没动过，新成本永远同步不到另一台设备
    """
    try:
        cost_map = _eq_hold_cost_series()
    except Exception:  # noqa: BLE001
        return {"daily": 0, "monthly": 0}
    if not cost_map:
        return {"daily": 0, "monthly": 0}
    keys = sorted(cost_map)

    def cost_until(day):
        v = 0.0
        for k in keys:
            if k <= day:
                v = cost_map[k]
            else:
                break
        return round(v, 2)

    db = _fund_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    nd = nm = 0
    NONE = -1e18
    try:
        cur = db.execute("SELECT d, IFNULL(pos_cost, ?) AS c FROM equity_daily", (NONE,))
        for r in cur.fetchall():
            c = cost_until(str(r["d"])[:10])
            if r["c"] != NONE and abs(r["c"] - c) < 0.005:
                continue
            db.execute("UPDATE equity_daily SET pos_cost=?, updated_at=? WHERE d=?",
                       (c, now, r["d"]))
            nd += 1
        cur2 = db.execute("SELECT strategy, year, month, IFNULL(pos_cost, ?) AS c FROM records", (NONE,))
        for r in cur2.fetchall():
            ym = "%04d-%02d" % (int(r["year"]), int(r["month"]))
            c = cost_until(ym + "-99")
            if r["c"] != NONE and abs(r["c"] - c) < 0.005:
                continue
            db.execute("UPDATE records SET pos_cost=?, updated_at=? "
                       "WHERE strategy=? AND year=? AND month=?",
                       (c, now, r["strategy"], r["year"], r["month"]))
            nm += 1
        db.commit()
    except Exception:  # noqa: BLE001
        pass
    finally:
        db.close()
    return {"daily": nd, "monthly": nm}


def _fund_month_equities():
    """资金曲线的月度权益，按 YYYY-MM 合并所有策略 → {ym: {initial, end}}
    ⚠ 用来给月线图打底：日记录只有最近这些天，历史月份只能从资金曲线的月度记录来"""
    db = _fund_db()
    rows = db.execute("SELECT year, month, initial_equity, end_equity FROM records").fetchall()
    out = {}
    for r in rows:
        try:
            ym = "%04d-%02d" % (int(r["year"]), int(r["month"]))
        except (TypeError, ValueError):
            continue
        m = out.setdefault(ym, {"initial": 0.0, "end": 0.0})
        m["initial"] += float(r["initial_equity"] or 0)
        m["end"] += float(r["end_equity"] or 0)
    return out


def _eq_month_flows():
    """按月合计「出入金」(统一成 cash_flow 口径: 正=出金/提现, 负=入金) → {"YYYY-MM": flow}
    来源两处相加:
      · 资金曲线 records.cash_flow（月度，历史数据全靠它）
      · 每日记录 equity_daily.flow（v54.0，正=入金 → 这里取负号对齐口径）
    ⚠ 同一笔别两边都记，否则净值会把出入金算两遍"""
    db = _fund_db()
    rows = db.execute(
        "SELECT year, month, IFNULL(SUM(cash_flow), 0) FROM records GROUP BY year, month"
    ).fetchall()
    out = {}
    for y, m, v in rows:
        try:
            out["%04d-%02d" % (int(y), int(m))] = float(v or 0)
        except (TypeError, ValueError):
            continue
    # v54.0: 日线记的账户变动（正=入金）→ 取负号并入同一口径
    for d, v in db.execute(
        "SELECT substr(d, 1, 7), IFNULL(SUM(flow), 0) FROM equity_daily GROUP BY substr(d, 1, 7)"
    ).fetchall():
        if not d:
            continue
        out[d] = out.get(d, 0.0) - float(v or 0)
    return out


def equity_overview(today=None):
    """账户权益总览：日线/月线 K 序列 + 当前状态 + 月度统计 + 回撤 + 仓位占比
    ⚠ 月线 = 日记录聚合(有日记录的月份优先) ∪ 资金曲线月度记录(历史月份兜底)"""
    days = equity_days()
    base = _equity_base()
    today = (today or datetime.now().strftime("%Y-%m-%d"))[:10]
    fund_m = _fund_month_equities()
    empty = {
        "ok": True, "empty": True, "base": base, "today": None, "cum": None,
        "month": None, "account_mdd": 0.0, "days": [], "months": [], "pos": [],
        "pos_now": 0.0, "nav": {"ok": False, "base_equity": 0.0, "base_date": ""},
    }
    if not days and not fund_m:
        return empty

    # ---- 日线：开 = 上一条收盘(第一条用上月末权益)，无影线 ----
    series = []
    anchor_eq = None
    if days:
        anchor_eq = _eq_equity_before(days[0]["d"][:7])
        if anchor_eq is None:
            anchor_eq = base["equity"] if base["equity"] > 0 else days[0]["equity"]
        prev = anchor_eq
        for x in days:
            # v54.0: 账户变动调进「开」—— 提现 1300 后权益少了 1300，那不算亏损
            #   开 = 上一条收盘 + 当日出入金（入金为正 → 起点抬高），这样实体长度 = 真实盈亏
            fl = x.get("flow") or 0.0
            o, c = prev + fl, x["equity"]
            series.append({
                "d": x["d"], "open": round(o, 2), "close": round(c, 2),
                "chg": round(c - o, 2),
                "pct": round((c - o) / o, 6) if o else 0.0,
                "flow": round(fl, 2),
                "available": x["available"], "note": x["note"],
            })
            prev = c

    # ---- 按日记录聚合出「有日数据的月份」 ----
    dsum = {}
    for x in series:
        ym = x["d"][:7]
        m = dsum.get(ym)
        if m is None:
            m = dsum[ym] = {"ym": ym, "open": x["open"], "close": x["close"], "chg": 0.0,
                            "high": x["close"], "low": x["close"], "days": 0}
        m["close"] = x["close"]
        m["chg"] += x["chg"]          # v54.0: 按日累加(每日已剔除当日出入金)
        m["high"] = max(m["high"], x["close"])
        m["low"] = min(m["low"], x["close"])
        m["days"] += 1

    # ---- 月线：有日数据 → 日聚合；没有 → 资金曲线月度记录(开=月初权益/收=月末权益) ----
    order = sorted(set(dsum) | set(fund_m))
    month_list = []
    for ym in order:
        if ym in dsum:
            m = dsum[ym]
            o, c = m["open"], m["close"]
            month_list.append({
                "ym": ym, "open": round(o, 2), "close": round(c, 2),
                "high": round(m["high"], 2), "low": round(m["low"], 2),
                "chg": round(m["chg"], 2),
                "pct": round(m["chg"] / o, 6) if o else 0.0,
                "days": m["days"], "src": "day",
                "mdd": _eq_mdd([o] + [x["close"] for x in series if x["d"][:7] == ym]),
            })
        else:
            fm = fund_m[ym]
            o, c = fm["initial"], fm["end"]
            if o <= 0 and c <= 0:
                continue
            month_list.append({
                "ym": ym, "open": round(o, 2), "close": round(c, 2),
                "high": round(max(o, c), 2), "low": round(min(o, c), 2),
                "chg": round(c - o, 2), "pct": round((c - o) / o, 6) if o else 0.0,
                "days": 0, "src": "fund", "mdd": _eq_mdd([o, c]),
            })

    # ---- 当前状态(没有日记录时用最近月末兜底, 保证月线还能看) ----
    if series:
        last = series[-1]
        last_close, last_d, last_av = last["close"], last["d"], last["available"]
        prev_close = series[-2]["close"] if len(series) >= 2 else last["open"]
        last_flow = last.get("flow") or 0.0     # v54.0
    else:
        last_m = month_list[-1]
        last_close, last_d, last_av = last_m["close"], last_m["ym"], None
        prev_close = month_list[-2]["close"] if len(month_list) >= 2 else last_m["open"]
        last_flow = 0.0                         # v54.0
    # v54.0: 当天的入金/提现不算涨跌
    chg = round(last_close - prev_close - last_flow, 2)

    cur = dsum.get(today[:7])
    if cur is None and month_list:
        cur = month_list[-1]
        cur_ym = cur["ym"]
        month_info = {
            "ym": cur_ym, "first": cur["open"], "last": cur["close"],
            "chg": cur["chg"], "pct": cur["pct"],
            "high": cur["high"], "low": cur["low"],
            "days": cur["days"], "mdd": cur["mdd"], "src": cur.get("src", "fund"),
        }
    elif cur is not None:
        o, c = cur["open"], cur["close"]
        month_info = {
            "ym": today[:7], "first": round(o, 2), "last": round(c, 2),
            # v54.0: 本月涨跌也用按日累加(已剔除出入金)
            "chg": round(cur.get("chg", c - o), 2),
            "pct": round(cur.get("chg", c - o) / o, 6) if o else 0.0,
            "high": round(cur["high"], 2), "low": round(cur["low"], 2),
            "days": cur["days"], "src": "day",
            "mdd": _eq_mdd([o] + [x["close"] for x in series if x["d"][:7] == today[:7]]),
        }
    else:
        month_info = None

    # ---- 净值曲线(剔除出入金) ----
    #   nav = (该期收盘权益 + 截至该期累计出入金) ÷ 期初权益
    #   ⚠ 和页面上的「累计涨幅」同源(1 + 累计涨幅)，这样曲线终点和数字永远对得上
    #   ⚠ cash_flow 正=出金，要加回；负=入金，要减掉 —— 否则提现会把净值砸出一个假坑
    nav_ok = base["equity"] > 0
    if nav_ok:
        flows = _eq_month_flows()
        fkeys = sorted(flows)
        acc, prefix = 0.0, {}
        for k in fkeys:
            acc += flows[k]
            prefix[k] = acc

        def _flow_until(ym):
            v = 0.0
            for k in fkeys:
                if k <= ym:
                    v = prefix[k]
                else:
                    break
            return v

        beq = base["equity"]
        for x in series:
            x["nav"] = round((x["close"] + _flow_until(x["d"][:7])) / beq, 4)
        for x in month_list:
            x["nav"] = round((x["close"] + _flow_until(x["ym"])) / beq, 4)
    else:
        for x in series:
            x["nav"] = None
        for x in month_list:
            x["nav"] = None

    # ---- 累计盈亏(剔除出入金) ----
    cum = None
    if base["equity"] > 0:
        # v52.3: cash_flow 正=出金 → 累计盈亏要把它加回来
        #   (与资金曲线 monthly_pnl 同一口径: 期末 − 期初 + 出入金; 否则提现会被当成亏损)
        pnl = last_close - base["equity"] + base["net_flow"]
        cum = {"pnl": round(pnl, 2), "pct": round(pnl / base["equity"], 6),
               "base_equity": base["equity"], "base_date": base["date"],
               "net_flow": base["net_flow"]}

    # ---- 仓位占比(成本口径) ----
    cost_map = _eq_hold_cost_series()
    keys = sorted(cost_map)
    j, cur_cost = 0, 0.0
    pos = []
    for x in series:
        while j < len(keys) and keys[j] <= x["d"]:
            cur_cost = cost_map[keys[j]]
            j += 1
        pos.append({"d": x["d"], "cost": round(cur_cost, 2),
                    "ratio": round(cur_cost / x["close"], 6) if x["close"] else 0.0})

    # ---- 月线仓位占比：每个月取「截至该月末」的持仓成本 ----
    #   ⚠ 月线模式不能复用日线 pos(只覆盖有日记录的几天) —— 拿本月最后一天的成本去比
    #     一个没有日记录的月份会串味；统一用「<= 月末」的最后一个成本事件，分母用该月收盘权益
    pos_month = []
    k2, cur2 = 0, 0.0
    for m in month_list:
        ym = m["ym"]
        last_day = ym + "-99"            # 字符串比较：> 该月任何一天，< 下月 1 号
        while k2 < len(keys) and keys[k2] <= last_day:
            cur2 = cost_map[keys[k2]]
            k2 += 1
        pos_month.append({"ym": ym, "cost": round(cur2, 2),
                          "ratio": round(cur2 / m["close"], 6) if m["close"] else 0.0})

    # ---- 账户最大回撤：按月线时间轴(有日数据用日收盘, 否则用月末) ----
    seq = []
    for ym in order:
        if ym in dsum:
            seq += [x["close"] for x in series if x["d"][:7] == ym]
        elif ym in fund_m:
            seq.append(fund_m[ym]["end"])

    return {
        "ok": True, "empty": False, "base": base, "cum": cum,
        "today": {
            "d": last_d, "equity": last_close, "available": last_av,
            "prev": round(prev_close, 2), "chg": chg,
            "pct": round(chg / prev_close, 6) if prev_close else 0.0,
        },
        "month": month_info,
        "account_mdd": _eq_mdd(seq),
        "days": series,
        "months": month_list,
        "pos": pos,
        "pos_month": pos_month,
        "pos_now": pos[-1]["ratio"] if pos else 0.0,
        "nav": {"ok": nav_ok, "base_equity": base["equity"], "base_date": base["date"]},
    }

def fund_combined_summary():
    """汇总: 各策略按月合并, 缺失月份用最近月末权益延续
    例: 期权买方 8月 月末70k, 9月无记录 → 9月视为延续(月初/月末=70k, 出金=0)
    再与其他策略当月数据相加, 得汇总月初/月末/出入金
    """
    all_records = fund_list_records()
    if not all_records:
        return []
    by_strategy = {}
    for r in all_records:
        by_strategy.setdefault(r["strategy"], []).append(r)
    for s in by_strategy:
        by_strategy[s].sort(key=lambda x: (x["year"], x["month"]))

    months = sorted({(r["year"], r["month"]) for r in all_records})

    def _latest_before(recs, year, month):
        latest = None
        for r in recs:
            if r["year"] < year or (r["year"] == year and r["month"] < month):
                latest = r
            else:
                break
        return latest

    out = []
    for year, month in months:
        active = set()
        for s, recs in by_strategy.items():
            if any(r["year"] == year and r["month"] == month for r in recs):
                active.add(s)
        if not active:
            continue
        total_init = total_end = total_cf = 0
        carried = []
        for s, recs in by_strategy.items():
            cur = next((r for r in recs if r["year"] == year and r["month"] == month), None)
            if cur:
                total_init += cur["initial_equity"]
                total_end += cur["end_equity"]
                total_cf += cur["cash_flow"]
            else:
                prev = _latest_before(recs, year, month)
                if prev:
                    total_init += prev["end_equity"]
                    total_end += prev["end_equity"]
                    carried.append(s)
        if total_init == 0 and total_end == 0:
            continue
        total_pnl = total_end - total_init + total_cf
        total_rate = total_pnl / total_init if total_init > 0 else 0.0
        out.append({
            "year": year,
            "month": month,
            "initial_equity": total_init,
            "end_equity": total_end,
            "cash_flow": total_cf,
            "monthly_pnl": total_pnl,
            "month_return_rate": total_rate,
            "strategies": sorted(list(active)),
            "carried_strategies": carried,
        })
    return out


def fund_dashboard(strategy):
    """仪表盘数据: 给出每月/每年的所有绘图字段"""
    monthly = fund_list_records(strategy)
    yearly = fund_yearly_summary(strategy)
    return {"monthly": monthly, "yearly": yearly}


def fund_withdrawal_summary():
    """各策略累计提现(出金为正的 cash_flow 合计) + 汇总
    约定: cash_flow 正 = 出金(提现), 负 = 入金; 只累加出金
    """
    db = _fund_db()
    result = {}
    for strategy in FUND_STRATEGIES:
        rows = db.execute(
            "SELECT cash_flow FROM records WHERE strategy=?", (strategy,)
        ).fetchall()
        result[strategy] = round(sum(max(float(r[0] or 0), 0.0) for r in rows), 2)
    result["combined"] = round(sum(result.get(s, 0.0) for s in FUND_STRATEGIES), 2)
    return result


def fund_export_backup():
    """导出全部数据为备份 JSON (资金曲线 + 期货/期权交易记录 + 监控池快照 + 复盘笔记, 跨电脑迁移/定期备份用)

    ⚠ v50.50 修两个「导出不全」的问题:
      1) trade_pool_list() 默认只取 options 模式 → 期货监控池根本没进备份
      2) 复盘笔记(trade_reviews) 之前完全没导出 → 恢复备份后全部丢失
    ⚠ 交易记录用 trade_list_records() 不传 mode → 两个模式全导(期货记录一直在里面)
    ⚠ 计算器「最近方案」存在 localStorage, 后端拿不到 → 由前端 plansSnapshot() 附到备份上(v50.57)
    """
    return {
        "app": "期货开仓计算器",
        "backup_version": 5,          # v50.70: 交易记录多了开/平仓时间(判平今/平昨), 旧版仍可导入
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "records": fund_list_records(),
        "trades": trade_list_records(),
        "trade_pools": [p for m in TRADE_MODES for p in trade_pool_list(mode=m)],
        "trade_reviews": [r for m in TRADE_MODES for r in trade_review_list(m)],
    }

def fund_import_backup(payload):
    """导入备份: 资金曲线 + 期货/期权交易记录 + 监控池快照 + 复盘笔记 逐条 upsert 合并(同主键覆盖, 其余保留).

    返回 (导入条数, 命中的策略名列表, 失败明细列表)

    ⚠ plans(计算器最近方案)不经后端 —— 前端在导入时自己写回 localStorage(v50.57)。
    ⚠ v50.77: 交易记录/监控池/复盘 单条失败**不再静默 pass**, 而是收集成 "交易记录 第 3 条：原因"
      的明细返回给前端。以前失败被吞掉、UI 仍提示「导入成功 N 条」→ 少了几条根本查不出来。
      资金曲线那部分保持原样: 格式错就直接报错(避免把半份脏数据写进去)。
    """
    if not isinstance(payload, dict):
        raise ValueError("备份文件格式不正确")
    if not isinstance(payload.get("records"), list):
        raise ValueError("备份文件格式不正确（缺少 records 列表）")
    strategies = set()
    imported = 0
    failures = []
    if isinstance(payload.get("records"), list):
        for r in payload["records"]:
            if not isinstance(r, dict):
                raise ValueError("资金曲线条目格式不正确")
            try:
                year = int(r["year"])
                month = int(r["month"])
                initial_equity = float(r["initial_equity"])
                end_equity = float(r["end_equity"])
            except (KeyError, TypeError, ValueError):
                raise ValueError("资金曲线条目缺少必要字段")
            cash_flow = float(r.get("cash_flow") or 0)
            cash = float(r.get("cash") or 0)
            note = str(r.get("note") or "")
            fund_upsert(r.get("strategy", STRATEGY_OPTIONS_BUY), year, month, initial_equity,
                        end_equity, cash_flow, note, cash=cash)
            strategies.add(norm_strategy(r.get("strategy"), STRATEGY_OPTIONS_BUY))
            imported += 1
    if isinstance(payload.get("trades"), list):
        for i, r in enumerate(payload["trades"], 1):
            try:
                trade_import_record(r)   # 保留原 id 直接写入(不是 trade_upsert — 带 id 会走 UPDATE 而失败)
                imported += 1
            except Exception as e:  # noqa: BLE001
                failures.append(_import_fail("交易记录", i, e))
    if isinstance(payload.get("trade_pools"), list):
        for i, r in enumerate(payload["trade_pools"], 1):
            try:
                trade_pool_import_record(r)
                imported += 1
            except Exception as e:  # noqa: BLE001
                failures.append(_import_fail("监控池", i, e))
    # 复盘笔记(v50.50): 之前完全不进备份 → 换电脑/恢复备份会静默丢失全部复盘内容
    if isinstance(payload.get("trade_reviews"), list):
        for i, r in enumerate(payload["trade_reviews"], 1):
            try:
                trade_review_import_record(r)
                imported += 1
            except Exception as e:  # noqa: BLE001
                failures.append(_import_fail("复盘", i, e))
    return imported, sorted(strategies), failures


def fund_combined_dashboard():
    monthly = fund_combined_summary()
    # 年度汇总
    by_year = {}
    for r in monthly:
        by_year.setdefault(r["year"], []).append(r)
    yearly = []
    for year in sorted(by_year.keys()):
        recs = sorted(by_year[year], key=lambda x: x["month"])
        if not recs:
            continue
        initial_eq = recs[0]["initial_equity"]
        end_eq = recs[-1]["end_equity"]
        total_cf = sum(m["cash_flow"] for m in recs)
        total_pnl = end_eq - initial_eq + total_cf
        yearly.append({
            "year": year,
            "initial_equity": initial_eq,
            "end_equity": end_eq,
            "total_cash_flow": total_cf,
            "yearly_pnl": total_pnl,
            "annualized_return_rate": total_pnl / initial_eq if initial_eq > 0 else 0.0,
        })
    return {"monthly": monthly, "yearly": yearly}


# ===========================================================================
# 交易记录 (期权买方 / 期权双买 / 期货 三种模式) — 与资金曲线共用 funds.db, 一次导出含所有数据
# ===========================================================================
TRADE_STRATEGY_DEFAULT = STRATEGY_OPTIONS_BUY
ALLOWED_CALL_PUT = ("C", "P")
ALLOWED_DIRECTION = ("buy", "sell")
ALLOWED_OP_TYPE = ("open", "close")
# v51.02: 平仓原因候选(前端下拉与统计共用; 空串 = 没填/老数据, 与「其他」区分开)
CLOSE_REASONS = (
    "止损触发", "跟踪止损", "阶段止盈", "到期平仓", "换月", "主动减仓", "其他",
)


_CP_SEP = "-_/ "   # C/P 前后允许的分隔符(国内期权代码写法多样)

# 国内期权合约的月份段: 四位(2611)或三位(611, 郑商所/上期所简写)
_MONTH_RE = re.compile(r"[0-9]{3,4}")
# 行权价段: 任意长度数字
_STRIKE_RE = re.compile(r"[0-9]+")


def _has_month(block):
    """block 内是否存在独立的 3-4 位月份数字段(前后都不是数字)"""
    return bool(re.search(r"(?<![0-9])[0-9]{3,4}(?![0-9])", block))


def _has_digits(block):
    return bool(_STRIKE_RE.search(block))


def _digit_run_left(s, i):
    """返回 s[:i] 末尾连续的纯数字串(碰到非数字即停)"""
    j = i - 1
    while j >= 0 and s[j].isdigit():
        j -= 1
    return s[j + 1:i]


def _digit_run_right(s, i):
    """返回 s[i+1:] 开头连续的纯数字串"""
    j = i + 1
    while j < len(s) and s[j].isdigit():
        j += 1
    return s[i + 1:j]


def find_cp_index(s):
    """在合约代码里定位「看涨看跌 C/P」那一位, 返回索引; 没有则 None.
    兼容写法:
      紧凑式   lc2611c144000 / sf611c6800 / ao611p2500  -> C/P 左右紧邻月份与行权价数字
      分隔式   lc2611-c-144000 / lc2611_c_144000        -> C/P 自成一段, 两侧是分隔符
      半分隔式 lc2611-c144000                           -> 左边分隔、右边直接接行权价
    ⚠ 三重坑:
      1) 24 个品种代码自带 C/P(玉米 c / 棉花 cf / 纸浆 sp / 聚丙烯 pp / 苹果 ap / 花生 pk),
         「有 c/p 就当标志位」会错判;
      2) 品种前缀里的 c/p 也可能「看起来合法」, 例如 hc2610 的 c 右边紧跟月份 2610、
         hc2610P6000 里 c 与 P 都满足结构 — 必须取「最右边」那个满足条件的位置;
      3) 判定必须依赖月份: 真实期权代码一定含月份(3-4 位), 没有月份的一律不认
         (aoc5000 / aoC5000 这类缺月份的写法无法与品种前缀区分, 不作为合法合约)."""
    if not s:
        return None
    n = len(s)

    def _is_sep(ch):
        return ch == "" or ch in _CP_SEP

    def _month_run_len(run):
        return 3 <= len(run) <= 4

    found = None
    for i, ch in enumerate(s):
        if ch not in "cpCP":
            continue
        left = s[i - 1] if i > 0 else ""
        right = s[i + 1] if i + 1 < n else ""
        leftblock = s[:i]
        rightblock = s[i + 1:]
        lrun = _digit_run_left(s, i)
        rrun = _digit_run_right(s, i)

        ok = False
        # 1) 紧凑式: 一侧是月份(3-4 位数字 run), 另一侧是行权价数字
        if left.isdigit() and right.isdigit():
            if _month_run_len(lrun) or _month_run_len(rrun):
                ok = True
        # 2) 分隔式: 左右紧邻都是分隔符/边界, 两侧块里须出现月份与行权价
        #    (月份可能在 C/P 左侧 lc2611-c-144000, 也可能在右侧 au-c-2611)
        elif _is_sep(left) and _is_sep(right):
            if (_has_month(leftblock) and _has_digits(rightblock)) or \
               (_has_digits(leftblock) and _has_month(rightblock)):
                ok = True
        # 3) 半分隔式: 一侧分隔、另一侧数字, 且分隔侧出现月份
        elif _is_sep(left) and right.isdigit() and _has_month(leftblock):
            ok = True
        elif left.isdigit() and _is_sep(right) and _has_month(rightblock):
            ok = True

        if ok:
            found = i   # 继续往后找, 取最右边一个(避开品种前缀里的 c/p)
    return found


# 分隔符统一为 "-"(用户实际写法), 避免同一合约因 _ / / 空格 不同又分裂
#   ⚠ 空白是「打字随手敲的」, 一律删掉; 只有 - _ / 才视为分段符
_SPACE_RE = re.compile(r"\s+")
_SEP_NORM = re.compile(r"[_/]+")


def _tidy_seps(s):
    """把空白去掉、把 _ / 统一成 '-'、合并连续 '-'、去掉首尾 '-'.
    例: 'br 2610 C 15800' -> 'br-2610-C-15800' ; 'lc2611_C_144000' -> 'lc2611-C-144000'"""
    s = _SPACE_RE.sub("", s.strip())
    s = _SEP_NORM.sub("-", s)
    s = re.sub(r"-+", "-", s)
    return s.strip("-")


def _collapse_seps(s, cp_i):
    """归一化后把「非 C/P 两侧」的 '-' 去掉, 得到统一写法.
    cp_i 为小写 s 中 C/P 的索引.
    例: br-2610-C-15800 -> br2610C15800(C/P 两侧原本无 '-') ;
        lc2611-C-144000 -> lc2611-C-144000(C/P 两侧原本有 '-')"""
    ch = s[cp_i].upper()
    has_l = cp_i > 0 and s[cp_i - 1] == "-"
    has_r = cp_i + 1 < len(s) and s[cp_i + 1] == "-"
    left = s[:cp_i].replace("-", "")
    right = s[cp_i + 1:].replace("-", "")
    if not left:
        return (ch + ("-" if has_r else "") + right) if right else ch
    if not right:
        return left + ("-" if has_l else "") + ch
    return left + ("-" if has_l else "") + ch + ("-" if has_r else "") + right


def normalize_contract(c):
    """合约代码归一化: 品种代码小写, 看涨看跌的 C/P 大写, 分隔符统一.
    例: BR2610c15800 -> br2610C15800 ; LC2611-c-144000 -> lc2611-C-144000 ;
        AO611P2500 -> ao611P2500 ; br 2610 C 15800 -> br2610C15800
    ⚠ 只改「月份/行权价之间」的 C/P — 品种代码自带 C/P 的很多(玉米 c / 棉花 cf / 纸浆 sp / 棕榈油 p),
      在整串里盲目大写会把品种代码改坏."""
    if not isinstance(c, str):
        return c   # 非字符串原样返回(监控池 contracts 元素可能是 dict)
    low = _tidy_seps(c).lower()
    if not low:
        return low
    i = find_cp_index(low)
    if i is None:
        return low.replace("-", "")
    return _collapse_seps(low, i)


def detect_call_put(c):
    """从合约代码推断看涨(C)/看跌(P); 识别不出返回 ''
    ⚠ 前端 TradeUI.detectCallPut 有一份同名实现 —— 两者必须同步改(tests.py 直接测这一份)"""
    if not isinstance(c, str):
        return ""
    s = _tidy_seps(c).lower()
    i = find_cp_index(s)
    return s[i].upper() if i is not None else ""


def is_opt_buyer(mode):
    """是不是「期权买方口径」（实盘 options / 模拟盘 options_sim）
    两者字段、算法、止盈倍数完全一致, 只有数据隔离; 原来写 `== "options"` 的判定都走这里"""
    return (mode or TRADE_MODE_DEFAULT) in OPT_BUYER_MODES


def _mode_arg(v):
    """解析 mode 参数: 只认 TRADE_MODES 里的值, 其余一律回退 options(老前端不带该参数时行为不变)"""
    m = (v[0] if isinstance(v, (list, tuple)) and v else v) or "options"
    return m if m in TRADE_MODES else TRADE_MODE_DEFAULT


def _trade_record_to_dict(r):
    return {
        "id": r["id"],
        "strategy": r["strategy"],
        "underlying": r["underlying"],
        "contract": r["contract"],
        "op_type": r["op_type"],
        "open_date": r["open_date"] or "",
        "open_delta": r["open_delta"],
        "target_delta": r["target_delta"],
        "call_put": r["call_put"] or "",
        "direction": r["direction"],
        "open_price": r["open_price"],
        "qty": r["qty"],
        "premium": r["premium"] or 0.0,
        "close_qty": r["close_qty"],
        "close_price": r["close_price"],
        "pnl": r["pnl"],
        "close_date": r["close_date"] or "",
        "note": r["note"] or "",
        "mode": (r["mode"] if "mode" in r.keys() else "options") or "options",
        "init_stop": (r["init_stop"] if "init_stop" in r.keys() else None),
        "init_target": (r["init_target"] if "init_target" in r.keys() else None),
        "calc_json": (r["calc_json"] if "calc_json" in r.keys() else None),
        "batch": (r["batch"] if "batch" in r.keys() else "") or "",
        "iv": (r["iv"] if "iv" in r.keys() else None),
        "iv_pct": (r["iv_pct"] if "iv_pct" in r.keys() else None),
        "open_time": ((r["open_time"] if "open_time" in r.keys() else "") or ""),
        "close_time": ((r["close_time"] if "close_time" in r.keys() else "") or ""),
        # v50.74: 平今/平昨 手选标记('' 自动 / '1' 平今 / '0' 平昨)
        "close_today": ((r["close_today"] if "close_today" in r.keys() else "") or ""),
        # v51.02: 平仓原因(老库没有该列 → 空串)
        "close_reason": ((r["close_reason"] if "close_reason" in r.keys() else "") or ""),
        # v51.07: 开仓状态原样带出('' = 没记/平仓行; 消费方用 norm_open_state 兜底成 normal)
        "open_state": ((r["open_state"] if "open_state" in r.keys() else "") or ""),
        # v53.1: 卖方止盈/止损价（期权报价口径，开仓时算好存下来）
        "tp_price": (r["tp_price"] if "tp_price" in r.keys() else None),
        "sl_price": (r["sl_price"] if "sl_price" in r.keys() else None),
        # v53.4: 开仓时选的止盈/止损比例(卖方) —— 详情直接显示, 老记录没有就由价格反推
        "tp_pct": (r["tp_pct"] if "tp_pct" in r.keys() else None),
        "sl_pct": (r["sl_pct"] if "sl_pct" in r.keys() else None),
        # v53.6: 卖方每手保证金 + 开仓时权益
        "margin_per_lot": (r["margin_per_lot"] if "margin_per_lot" in r.keys() else None),
        "open_equity": (r["open_equity"] if "open_equity" in r.keys() else None),
        "created_at": r["created_at"] or "",
        "updated_at": r["updated_at"] or "",
    }


def trade_list_records(strategy=None, mode=None):
    """列出交易记录; strategy=None 返回所有策略; mode=None 返回所有模式(导出用)."""
    db = _fund_db()
    sql, args = "SELECT * FROM trade_records", []
    where = []
    if strategy:
        where.append("strategy=?"); args.append(strategy)
    if mode:
        where.append("IFNULL(mode,'options')=?"); args.append(mode)
    if where:
        sql += " WHERE " + " AND ".join(where)
    return [_trade_record_to_dict(r) for r in db.execute(sql + " ORDER BY id ASC", args).fetchall()]


def trade_get(rec_id):
    """按 id 取一条交易记录(不存在返回 None) — 删除前留底给备份说明用"""
    try:
        db = _fund_db()
        r = db.execute("SELECT * FROM trade_records WHERE id=?", (int(rec_id),)).fetchone()
        return _trade_record_to_dict(r) if r else None
    except Exception:  # noqa: BLE001
        return None


def trade_pool_get(rec_id):
    """按 id 取一条监控池快照(不存在返回 None)"""
    try:
        db = _fund_db()
        r = db.execute("SELECT * FROM trade_pool_snapshots WHERE id=?", (int(rec_id),)).fetchone()
        if not r:
            return None
        return {
            "id": r["id"],
            "snapshot_date": r["snapshot_date"] or "",
            "contracts": json.loads(r["contracts"]) if r["contracts"] else [],
            "note": r["note"] or "",
            "mode": (r["mode"] if "mode" in r.keys() else "options") or "options",
        }
    except Exception:  # noqa: BLE001
        return None


def trade_upsert(payload):
    """新增/更新交易记录; 不传 id=新增; 传 id=更新. 自动维护 created_at/updated_at.
    ⚠ 先做一次合约归一化(品种小写 + C/P 大写), 并把「归一化后与本次保存内容完全相同的旧行」删掉 —
      否则 同一合约会因大小写被存成两条(旧行残留), 在筛选下拉里出现两次。"""
    db = _fund_db()
    now = datetime.now().isoformat(timespec="seconds")
    required = ("underlying", "contract", "op_type", "direction")
    for k in required:
        if not payload.get(k):
            raise ValueError("缺少必填字段: %s" % k)
    if payload["op_type"] not in ALLOWED_OP_TYPE:
        raise ValueError("op_type 必须为 open / close")
    if payload["direction"] not in ALLOWED_DIRECTION:
        raise ValueError("direction 必须为 buy / sell")

    strategy = TRADE_STRATEGY_DEFAULT   # 固定「期权买方」(自定义策略 UI 已撤除)

    # 合约代码归一化(品种小写 + C/P 大写), 避免同一合约因大小写不同被当成两个
    payload["contract"] = normalize_contract(payload.get("contract"))
    # 批次号(v50.47): 空串=默认批次; 主页按 (标的, 批次) 分组 → 同品种不同批次各自成一条记录
    #   ⚠ 必须在平仓校验之前归一, 校验 SQL 要用它把可平量限定在同批次内
    payload["batch"] = (payload.get("batch") or "").strip()
    # 模式(v50.59): options 期权买方 / dual 期权双买 / futures 期货; 三套记录互不可见
    #   缺省回退 options(老数据行为不变)
    #   ⚠ 必须提前到这里(v50.50): 下面的平仓校验 SQL 也要按 mode 过滤;
    #     放在校验之后的话 payload["mode"] 还是 None → IFNULL(mode,'options')=NULL 恒不匹配 → 可平量恒为 0
    if payload.get("mode") not in TRADE_MODES:
        payload["mode"] = TRADE_MODE_DEFAULT
    _dup_id = payload.get("id")

    # 平仓数量校验: 不可超过开仓剩余(按合约大小写不敏感匹配)
    def _k(c): return (c or "").strip().upper()
    if payload["op_type"] == "close" and not payload.get("id"):
        cq = int(payload.get("close_qty") or 0)
        contract = payload.get("contract")
        underlying = payload.get("underlying")
        if cq <= 0:
            raise ValueError("平仓数量必须 > 0")
        opened = db.execute(
            "SELECT COALESCE(SUM(qty),0) FROM trade_records WHERE op_type='open' AND strategy=? AND underlying=? "
            "AND UPPER(TRIM(contract))=? AND IFNULL(mode,'options')=? AND IFNULL(batch,'')=?",
            (strategy, underlying, _k(contract), payload["mode"], payload["batch"]),
        ).fetchone()[0]
        closed = db.execute(
            "SELECT COALESCE(SUM(close_qty),0) FROM trade_records WHERE op_type='close' AND strategy=? AND underlying=? "
            "AND UPPER(TRIM(contract))=? AND IFNULL(mode,'options')=? AND IFNULL(batch,'')=?",
            (strategy, underlying, _k(contract), payload["mode"], payload["batch"]),
        ).fetchone()[0]
        if cq > opened - closed:
            raise ValueError("平仓数量(%d)超过剩余可平(%d)" % (cq, opened - closed))

    # 开仓数量/价格校验: 手数须为正整数、开仓价与权利金不得为负
    #   ⚠ 负数手数曾能存进去: 持仓按 qty>0 汇总 → 负数行不出现在持仓里,
    #     用户看到「已保存」却什么都查不到(隐形脏数据); 必须拦在入口
    if payload["op_type"] == "open":
        try:
            _qty = float(payload.get("qty"))
        except (TypeError, ValueError):
            raise ValueError("开仓手数必须为数字")
        if _qty <= 0:
            raise ValueError("开仓手数必须 > 0")
        if _qty != int(_qty):
            raise ValueError("开仓手数必须为整数")
        for _f, _label in (("open_price", "开仓价"), ("premium", "权利金")):
            _v = payload.get(_f)
            if _v in (None, ""):
                continue
            try:
                _fv = float(_v)
            except (TypeError, ValueError):
                raise ValueError("%s必须为数字" % _label)
            if _fv < 0:
                raise ValueError("%s不能为负数" % _label)

    rec_id = payload.get("id")
    fields = (
        "underlying", "contract", "op_type",
        "open_date", "open_delta", "target_delta", "call_put",
        "direction", "open_price", "qty", "premium",
        "close_qty", "close_price", "pnl", "close_date", "note",
        "mode", "init_stop", "init_target", "calc_json", "batch",
        "iv", "iv_pct",
        # v50.70: 开/平仓时间(分钟级) —— 判「平今 / 平昨」用; 老记录为空 → 按日盘处理
        "open_time", "close_time",
        # v50.74: 平今/平昨 手选('' 自动 / '1' 平今 / '0' 平昨) —— 有些品种这两档费率差很多
        "close_today",
        # v51.02: 平仓原因(只对 close 行有意义; open 行为空)
        "close_reason",
        # v51.07: 开仓状态(期权买方) —— 决定默认风险额度与阶段止盈倍数
        "open_state",
        # v53.1: 期权卖方的止盈/止损价（其他模式留空）
        "tp_price", "sl_price",
        # v53.4: 以及这两个价是按多少比例算出来的
        "tp_pct", "sl_pct",
        # v53.6: 每手保证金(手填) + 开仓时权益
        "margin_per_lot", "open_equity",
    )
    payload["open_time"] = (payload.get("open_time") or "").strip()[:5]
    payload["close_time"] = (payload.get("close_time") or "").strip()[:5]
    # v50.80: 日期也要归一 + 校验(见 norm_date_field 的注释: 不校验 = 存储型 XSS 的入口)
    for _dk in ("open_date", "close_date"):
        if _dk in payload:
            payload[_dk] = norm_date_field(payload[_dk])
    # 兜底: close 类型允许 qty/premium 为空(平仓字段用 close_qty/pnl 表达; API 直调漏传不报错)
    if payload.get("op_type") == "close":
        if payload.get("qty") is None:
            payload["qty"] = 0
        if payload.get("premium") is None:
            payload["premium"] = 0.0
        if payload.get("open_price") is None:
            payload["open_price"] = 0.0
        if payload.get("open_date") is None:
            payload["open_date"] = ""
    # ⚠ 编辑时若调用方没带 calc_json, 保留原有测算快照(v50.45):
    #   从「开仓计算器 → 📥 加入记录」产生的开仓记录带测算快照, 但前端改合约号/手数时
    #   不会传这个字段 → 直接 UPDATE 会把它覆盖成空, 详情顶部整块「开仓测算结果」消失。
    #   快照属于原始测算事实, 不该被一次普通编辑抹掉
    #   ⚠ 只有「没传 / 传 null」才兜底; 显式传空串 '' 表示主动清空
    #   ⚠ 必须放在 vals 计算之前, 否则取到的还是 None
    if rec_id and payload.get("calc_json") is None:
        _old = db.execute("SELECT calc_json FROM trade_records WHERE id=?", (rec_id,)).fetchone()
        if _old is not None and _old["calc_json"]:
            payload["calc_json"] = _old["calc_json"]
    # ⚠ v50.61 同理: 编辑开仓(改合约号/手数/价格)不会传 IV → 保留原值, 免得一次普通编辑把 IV 抹掉
    # v53.1: 同理，编辑合约/手数时前端不会传 tp_price/sl_price → 别把原值抹成 NULL
    _keep_cols = ("tp_price", "sl_price", "tp_pct", "sl_pct", "margin_per_lot", "open_equity")
    if rec_id and any(payload.get(k) is None for k in _keep_cols):
        _old_tp = db.execute(
            "SELECT " + ", ".join(_keep_cols) + " FROM trade_records WHERE id=?", (rec_id,)
        ).fetchone()
        if _old_tp is not None:
            # ⚠ 循环变量别叫 _k —— 上面平仓校验用的 `_k(c)` 是函数，覆盖了会 TypeError
            for _fld in _keep_cols:
                if payload.get(_fld) is None:
                    payload[_fld] = _old_tp[_fld]
    if rec_id and payload.get("iv") is None:
        _old_iv = db.execute("SELECT iv, iv_pct FROM trade_records WHERE id=?", (rec_id,)).fetchone()
        if _old_iv is not None:
            payload["iv"] = _old_iv["iv"]
            payload["iv_pct"] = _old_iv["iv_pct"]
    # ⚠ v50.62: 「目标 delta」输入框已从界面去掉 → 编辑时同样保留历史值(显式传才覆盖)
    if rec_id and payload.get("target_delta") is None:
        _old_td = db.execute("SELECT target_delta FROM trade_records WHERE id=?", (rec_id,)).fetchone()
        if _old_td is not None and _old_td["target_delta"] is not None:
            payload["target_delta"] = _old_td["target_delta"]
    # ⚠ v50.74: 平今/平昨 手选 —— 编辑时没传(null)就保留原值, 显式传空串 '' 表示改回「自动」
    if rec_id and payload.get("close_today") is None:
        _old_ct = db.execute("SELECT close_today FROM trade_records WHERE id=?", (rec_id,)).fetchone()
        if _old_ct is not None and (_old_ct["close_today"] or "").strip():
            payload["close_today"] = _old_ct["close_today"]
    # 归一成 '' / '1' / '0'(非字符串也在这一步收口, 免得存进 1.0 这种脏值)
    payload["close_today"] = close_today_str(payload.get("close_today"))
    # v51.02: 平仓原因 —— 只对 close 行有意义; 开仓行强制清空, 长度截断防脏数据
    _cr = payload.get("close_reason")
    _cr = (str(_cr).strip() if _cr is not None else "")[:20]
    payload["close_reason"] = _cr if payload.get("op_type") == "close" else ""
    # v51.07: 开仓状态归一(normal/trail); 只有「期权买方 + 开仓行」才有这个口径, 其余存空
    payload["open_state"] = (norm_open_state(payload.get("open_state"))
                             if (payload.get("op_type") == "open"
                                 and is_opt_buyer(payload.get("mode")))
                             else "")
    vals = [payload.get(f) for f in fields]
    if rec_id:
        existing = db.execute("SELECT created_at FROM trade_records WHERE id=?", (rec_id,)).fetchone()
        if not existing:
            raise ValueError("记录不存在 id=%s" % rec_id)
        if payload["op_type"] == "close":
            cq = int(payload.get("close_qty") or 0)
            contract = payload.get("contract")
            underlying = payload.get("underlying")
            opened = db.execute(
                "SELECT COALESCE(SUM(qty),0) FROM trade_records WHERE op_type='open' AND strategy=? "
                "AND underlying=? AND UPPER(TRIM(contract))=? AND IFNULL(mode,'options')=? AND IFNULL(batch,'')=?",
                (strategy, underlying, _k(contract), payload["mode"], payload["batch"]),
            ).fetchone()[0]
            closed_ex = db.execute(
                "SELECT COALESCE(SUM(close_qty),0) FROM trade_records WHERE op_type='close' AND strategy=? "
                "AND underlying=? AND UPPER(TRIM(contract))=? AND id<>? AND IFNULL(mode,'options')=? AND IFNULL(batch,'')=?",
                (strategy, underlying, _k(contract), rec_id, payload["mode"], payload["batch"]),
            ).fetchone()[0]
            if cq > opened - closed_ex:
                raise ValueError("平仓数量(%d)超过剩余可平(%d)" % (cq, opened - closed_ex))
        set_clause = ", ".join("%s=?" % f for f in fields)
        db.execute(
            "UPDATE trade_records SET " + set_clause + ", updated_at=? WHERE id=?",
            (*vals, now, rec_id),
        )
        return rec_id
    cols = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    db.execute(
        "INSERT INTO trade_records (strategy, " + cols + ", created_at, updated_at) VALUES (?, "
        + placeholders + ", ?, ?)",
        (strategy, *vals, now, now),
    )
    new_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    # 清理大小写旧行: 同一标的+合约(大小写不敏感)且「除 id/时间戳外全部字段相同」的旧行 → 只留新写入这条
    # ⚠ 必须逐字段全量比较, 只比 qty/日期 会把价格不同的两条真实记录误删
    _cmp_cols = [f for f in fields if f != "contract"]
    _cmp_sql = " AND ".join("IFNULL(%s,'')=IFNULL(?,'')" % c for c in _cmp_cols)
    _cmp_vals = [payload.get(c) for c in _cmp_cols]
    db.execute(
        "DELETE FROM trade_records WHERE id<>? AND strategy=? AND underlying=? "
        "AND UPPER(TRIM(contract))=? AND IFNULL(mode,'options')=? AND " + _cmp_sql,
        (new_id, strategy, payload["underlying"], payload["contract"].upper(), payload["mode"], *_cmp_vals),
    )
    return new_id


def trade_delete(rec_id):
    db = _fund_db()
    db.execute("DELETE FROM trade_records WHERE id=?", (rec_id,))


def trade_groups(strategy=None, mode="options", fee_mode=FEE_MODE_DEFAULT):
    """主表汇总: 按 underlying 分组(主键=开仓标的), 输出每组:
       direction(主要方向), open_date(首次开仓), close_status(未平/部分平/全平),
       total_pnl(已实现盈亏), fee_total(手续费合计), net_pnl(净盈亏), last_close_date(最后平仓日).
       mode: 'options' 期权模式 / 'futures' 期货模式 (两套记录互不可见)
       fee_mode: 'off' 不算手续费 / 'ex' 交易所标准+0.01 (v50.70)"""
    recs = trade_list_records(strategy, mode)
    if not recs:
        return []
    # ⚠ 分组键 = (标的, 批次): 同品种不同批次各自成一条主页记录(v50.47)
    #   批次来自「开仓计算器 → 📥 加入记录」(每次生成唯一号); 手动新增/老数据批次为空 → 行为与以前一致
    by_u = {}
    for r in recs:
        by_u.setdefault((r["underlying"], r.get("batch") or ""), []).append(r)

    groups = []
    for (u, batch), items in by_u.items():
        opens = [x for x in items if x["op_type"] == "open"]
        closes = [x for x in items if x["op_type"] == "close"]
        # 首次开仓日期
        open_dates = [x["open_date"] for x in opens if x["open_date"]]
        first_open = min(open_dates) if open_dates else ""
        # 持仓数量 = 开仓 - 平仓 (按合约, 大小写不敏感避免扣减失败)
        def _k(c): return (c or "").strip().upper()
        by_c = {}
        for x in opens:
            by_c.setdefault(_k(x["contract"]), {"opened": 0, "closed": 0, "open_cost": 0.0,
                                                "direction": x.get("direction", "")})
            k = _k(x["contract"])
            by_c[k]["opened"] += x["qty"]
            by_c[k]["open_cost"] += (x["open_price"] or 0) * x["qty"]
        for x in closes:
            k = _k(x["contract"])
            if k not in by_c:
                by_c[k] = {"opened": 0, "closed": 0, "open_cost": 0.0, "direction": ""}
            by_c[k]["closed"] += (x["close_qty"] or 0)
        has_open_position = any(
            (c["opened"] - c["closed"]) > 0 for c in by_c.values()
        )
        total_pnl = sum((x["pnl"] or 0) for x in closes)
        close_dates = [x["close_date"] for x in closes if x["close_date"]]
        last_close = max(close_dates) if close_dates else ""
        # v50.70: 主表「开仓时间 / 平仓时间」要带分钟级时间 → 取最早开仓 / 最后平仓那笔的时间
        _os = sorted(opens, key=lambda y: ((y.get("open_date") or ""), (y.get("open_time") or "")))
        _cs = sorted(closes, key=lambda y: ((y.get("close_date") or ""), (y.get("close_time") or "")))
        first_open_time = (_os[0].get("open_time") or "") if _os else ""
        last_close_time = (_cs[-1].get("close_time") or "") if _cs else ""
        # 方向: 主方向=持仓最多的合约的方向; 无持仓取最近开仓的方向
        direction = ""
        call_put = ""     # v50.86: 看涨/看跌(期权买方主表在标的后面显示 多/空)
        if has_open_position:
            for c_key, st in by_c.items():
                if (st["opened"] - st["closed"]) > 0:
                    rec = next((x for x in opens if _k(x["contract"]) == c_key), None)
                    if rec:
                        direction = rec["direction"]
                        call_put = (rec.get("call_put") or "").strip().upper()
                        break
        if not direction and opens:
            direction = opens[-1]["direction"]
        if not call_put and opens:
            call_put = (opens[-1].get("call_put") or "").strip().upper()
        if not has_open_position and opens:
            close_status = "已平仓"
        elif has_open_position and total_pnl != 0:
            close_status = "部分平仓"
        else:
            close_status = "未平仓"
        _fee = group_fee(items, opens, closes, mode, fee_mode)
        # v51.13: 开仓状态(仅期权买方) —— 该组最早一条带状态的记录; 其它模式留空
        _ost = ""
        if is_opt_buyer(mode):
            _ost = OPEN_STATE_NORMAL
            for _x in sorted(opens, key=lambda y: ((y.get("open_date") or ""), y.get("id") or 0)):
                if _x.get("open_state"):
                    _ost = norm_open_state(_x.get("open_state"))
                    break
        groups.append({
            "underlying": u,
            "batch": batch,
            "open_state": _ost,
            "direction": direction,
            "call_put": call_put,
            "open_date": first_open,
            "open_time": first_open_time,
            "close_status": close_status,
            "total_pnl": round(total_pnl, 2),
            # v50.70: 手续费合计(开+平) 与净盈亏 = 毛盈亏 − 手续费
            "fee_total": _fee,
            "fee_unknown": sum(1 for x in items if not fee_known(x, mode)) if norm_fee_mode(fee_mode) != FEE_MODE_OFF else 0,
            "net_pnl": round(total_pnl - _fee, 2),
            "last_close_date": last_close,
            "last_close_time": last_close_time,
            # 该标的用到的合约(主表搜索要能按合约号命中)
            "contracts": sorted({(x.get("contract") or "").strip() for x in items if x.get("contract")}),
            # v51.03: 当前**还持仓**的合约 —— 主表「剩 N 天」只看这些(已平完的合约别拿来显示到期)
            "hold_contracts": sorted({
                (x.get("contract") or "").strip() for x in opens
                if x.get("contract") and (by_c[_k(x["contract"])]["opened"] - by_c[_k(x["contract"])]["closed"]) > 0
            }),
        })
    # 按开仓日期倒序: 最近开仓在最上
    groups.sort(key=lambda g: (g["open_date"] or ""), reverse=True)
    return groups


def _options_tp_targets(underlying, mode, holdings, opens):
    """期权买方(单腿) v50.85: 按 N = OPTIONS_TP_MULTIPLES(2/3/4/6) 倍「当前期权价格」给止盈目标价, 详情页用。

    口径与开仓计算器一致 —— 目标价位 = 当前期权价格 × N（该腿权利金市值涨到 N 倍时该挂在哪）。
    ⚠ 必须用**当前剩余持仓**(holdings)的加权均价: 老合约全平完、之后又开了新合约时,
      holdings 里就只剩新合约 → 目标价自然跟着新合约的价格走(用户明确要求的行为)。
      只有全部平完(holdings 空)才退回开仓记录, 免得点进一条已平的记录时这块是空白。
    返回 [{contract, call_put, qty, price, mult, premium_per_lot, cost, targets:[...]}] 或 []
    """
    if not is_opt_buyer(mode):
        return []
    # v51.07: 止盈倍数按**该批次的开仓状态**取(移动止损触发后 → 4/8/12/16)
    #   同一批次应当一致; 取最早带状态的持仓记录, 都没有 → normal(老数据行为不变)
    _state = OPEN_STATE_NORMAL
    for _h in (holdings or []):
        if _h.get("open_state"):
            _state = norm_open_state(_h.get("open_state"))
            break
    else:
        for _o in (opens or []):
            if _o.get("open_state"):
                _state = norm_open_state(_o.get("open_state"))
                break
    _mults = tp_multiples_of(_state)
    src = list(holdings or [])
    if not src:
        # 全平完 → 退回开仓记录(等价于「这些合约当时若还拿着」的目标价)
        src = _holdings_from_items(underlying, list(opens or []))
    out = []
    for h in src:
        qty = h.get("qty") or 0
        price = h.get("open_price") or 0          # 期权口径: 开仓均价 = 行情报价(不含乘数)
        if qty <= 0 or price <= 0:
            continue
        prod = fee_product(underlying, h.get("contract"))
        mult = _option_mult(prod) if prod else 1.0
        per_lot = round(price * mult, 6)           # 每手权利金 = 报价 × 乘数
        cost = round(per_lot * qty, 2)
        targets = []
        for n in _mults:
            pl = round(per_lot * n, 2)
            value = round(pl * qty, 2)
            targets.append({
                "n": n,
                "price_unit": round(price * n, 4),
                "premium_per_lot": pl,
                "value": value,
                "profit": round(value - cost, 2),
            })
        out.append({
            "contract": h.get("contract") or "",
            "call_put": (h.get("call_put") or "").strip().upper(),
            "qty": qty,
            "price": round(price, 6),
            "mult": mult,
            "premium_per_lot": per_lot,
            "cost": cost,
            "targets": targets,
        })
    return out


def _dual_targets(underlying, mode, holdings, opens):
    """期权双买(v50.63): 算 2/3/4/5 倍权利金的止盈目标价 —— 详情页「持仓汇总」上方要用.

    口径与开仓计算器完全一致:
      目标价 = N × 总权利金 ÷ 该腿手数 ÷ 期权乘数   (即单腿期权价格要涨到的位置)
    ⚠ 优先用**当前剩余持仓**(手里的实际仓位), 已全部平完时退回**开仓记录** ——
      这样从计算器加入的和手动新建的记录都能算出同一口径的结果。
    返回 None 表示不算(非双买 / 两腿不齐 / 没有权利金数据)
    """
    if mode != "dual":
        return None
    # ⚠ v50.96: 标的可能写成 m2701(带年月) —— 直接 get_contract("m2701") 取不到,
    #   mult 会退化成 1, 目标价 / 组合价位整体放大「乘数」倍。先用 fee_product 取品种代码兜底。
    c = get_contract(underlying)
    if c is None:
        _prod = fee_product(underlying, "")
        c = get_contract(_prod) if _prod else None
    mult = 1.0
    unit = ""
    if c:
        mult = OPTION_MULT_OVERRIDES.get(c["code"], c["opt_mult"]) or 1
        unit = c["unit"] or ""

    def _sum(rows, key_qty, key_cost):
        cq = pq = 0
        cc = pc = 0.0
        for r in rows:
            cp = (r.get("call_put") or "").strip().upper()
            q = r.get(key_qty) or 0
            if q <= 0:
                continue
            cost = r.get(key_cost) or 0
            if cp == "C":
                cq += q; cc += cost
            elif cp == "P":
                pq += q; pc += cost
        return cq, pq, cc, pc

    rows = holdings
    cq, pq, cc, pc = _sum(rows, "qty", "premium")
    src = "holdings"
    if cq < 1 or pq < 1:
        rows = opens
        cq, pq, cc, pc = _sum(rows, "qty", "premium")
        src = "open"
    if cq < 1 or pq < 1:
        return None
    total = cc + pc
    if total <= 0:
        return None

    targets = []
    for n in (2, 3, 4, 5):
        tv = total * n
        targets.append({
            "n": n,
            "value": round(tv, 2),
            "profit": round(tv - total, 2),                # v50.96: 该档浮盈
            "call_price": round(tv / cq, 2),               # 每手权利金目标
            "put_price": round(tv / pq, 2),
            "call_price_unit": round(tv / cq / mult, 4),   # 期权价格目标(与行情报价同口径)
            "put_price_unit": round(tv / pq / mult, 4),
            "call_mult": round(tv / cc, 2) if cc else None,
            "put_mult": round(tv / pc, 2) if pc else None,
            # v50.97 组合价目标 = N × 当前组合价(= N × 总权利金 ÷ 乘数)
            "combo_target": round(tv / mult, 4),
        })
    return {
        "total_premium": round(total, 2),
        "call_qty": cq, "put_qty": pq,
        "call_premium": round(cc, 2), "put_premium": round(pc, 2),
        "opt_mult": mult, "unit": unit, "source": src,
        # v50.97: 当前组合价(元/吨) = Σ(手数 × 该腿报价) = 总权利金 ÷ 乘数
        "combo_price": round(total / mult, 4),
        "targets": targets,
    }


def _holdings_from_items(underlying, items, with_risk=False):
    """按合约 FIFO 算「未平仓持仓」: 每个合约一条(剩余手数 / 未平仓部分加权均价 / 剩余权利金)。

    ⚠ 详情页(trade_detail) 与「未平仓风险汇总」(open_risk_summary) **共用这一份 FIFO** ——
      两边各写一份迟早会漂移(一边改了扣减顺序、另一边没改, 持仓数就对不上)。
    with_risk=True 时额外给出每仓的风险字段:
      mult(乘数) / mr(保证金率, 取自 calc_json 或默认 16%) / risk_left(有初始止损那部分的最大亏损)
      / no_stop_lots(没设初始止损的手数)
    """
    opens = [x for x in items if x["op_type"] == "open"]
    closes = [x for x in items if x["op_type"] == "close"]

    def _k(c): return (c or "").strip().upper()

    def _calc_mr(x):
        """保证金率: 优先用当年测算时记在 calc_json 里的那个值, 取不到就用默认"""
        try:
            cj = x.get("calc_json")
            if cj:
                v = json.loads(cj).get("margin_rate")
                if v:
                    return float(v)
        except Exception:  # noqa: BLE001
            pass
        return DEFAULT_MARGIN_RATE

    groups = {}  # k -> {orig_contract, call_put, direction, opens:[...], left, cost_left, premium_left, last_open_date}
    for x in opens:
        k = _k(x["contract"])
        g = groups.setdefault(k, {
            "orig_contract": x["contract"], "call_put": x["call_put"], "direction": x["direction"],
            "opens": [], "left": 0, "cost_left": 0.0, "premium_left": 0.0, "last_open_date": "",
            "mult": 1.0, "mr": None, "risk_left": 0.0, "no_stop_lots": 0,
            "open_state": "",     # v51.07: 该合约的开仓状态(取第一笔带值的)
        })
        qty = x["qty"] or 0
        if qty <= 0:
            continue
        if not g["open_state"] and x.get("open_state"):
            g["open_state"] = norm_open_state(x.get("open_state"))
        # 每手均价 + 每手权利金(平均到每手), close 时按手数精确扣减
        g["opens"].append({
            "qty_left": qty,
            "price_each": (x["open_price"] or 0),
            "premium_each": (x["premium"] or 0) / qty if qty else 0,
            "tp_price": x.get("tp_price"),          # v53.1
            "sl_price": x.get("sl_price"),
            "tp_pct": x.get("tp_pct"),              # v53.4
            "sl_pct": x.get("sl_pct"),
            "margin_per_lot": x.get("margin_per_lot"),   # v53.6
            "open_equity": x.get("open_equity"),
            "stop_each": x.get("init_stop"),
            # v50.80: 这笔开仓自己的保证金率(算占用资金用, 与 price_each 同粒度)
            "mr_each": (_calc_mr(x) if with_risk else None),
        })
        g["left"] += qty
        g["cost_left"] += (x["open_price"] or 0) * qty
        g["premium_left"] += x["premium"] or 0
        if (x["open_date"] or "") > g["last_open_date"]:
            g["last_open_date"] = x["open_date"] or g["last_open_date"]
        if with_risk:
            _c = get_contract(fee_product(x.get("underlying"), x.get("contract")))
            if _c:
                g["mult"] = (_c["opt_mult"] if x.get("mode") in OPTION_MODES else _c["mult"]) or 1
        # ⚠ v50.80: 保证金率按**每笔开仓**记 —— 以前是 g["mr"] 一把覆盖, 同合约开过两次
        #   (中途改过保证金率)时全部手数都按最后一次的率算, 占用资金会偏
        #   (与 FIFO 的 price_each / stop_each 保持同一粒度)

    # close 按时间 FIFO(按 close_date 升序逐单扣减, 同一合约内按 open_date 升序的 opens 顺序扣)
    closes_sorted = sorted(closes, key=lambda x: x.get("close_date") or "")
    for x in closes_sorted:
        g = groups.get(_k(x["contract"]))
        if not g:
            continue
        cq = x["close_qty"] or 0
        if cq <= 0:
            continue
        for o in g["opens"]:
            if cq <= 0:
                break
            if o["qty_left"] <= 0:
                continue
            take = min(cq, o["qty_left"])
            o["qty_left"] -= take
            g["left"] -= take
            g["cost_left"] -= take * o["price_each"]
            g["premium_left"] -= take * o["premium_each"]
            cq -= take

    holdings = []
    for k, g in groups.items():
        if g["left"] <= 0:
            continue
        avg = round(g["cost_left"] / g["left"], 4) if g["left"] > 0 else 0
        h = {
            "underlying": underlying,    # v50.45: 持仓表要显示中文标的, 前端拿不到就退回 d.underlying
            "contract": g["orig_contract"],
            "call_put": g["call_put"],
            "direction": g["direction"],
            "open_price": avg,           # 仅未平仓部分加权均价
            "qty": g["left"],
            "premium": round(g["premium_left"], 2),
            "last_open_date": g["last_open_date"],
            "open_state": g.get("open_state") or "",   # v51.07
            # v53.1: 取这批开仓里第一条带止盈/止损价的（卖方记录才有）
            "tp_price": next((o["tp_price"] for o in g["opens"] if o.get("tp_price") is not None), None),
            "sl_price": next((o["sl_price"] for o in g["opens"] if o.get("sl_price") is not None), None),
            "tp_pct": next((o["tp_pct"] for o in g["opens"] if o.get("tp_pct") is not None), None),
            "sl_pct": next((o["sl_pct"] for o in g["opens"] if o.get("sl_pct") is not None), None),
            "margin_per_lot": next((o["margin_per_lot"] for o in g["opens"] if o.get("margin_per_lot") is not None), None),
            "open_equity": next((o["open_equity"] for o in g["opens"] if o.get("open_equity") is not None), None),
        }
        if with_risk:
            # 逐手累加「有止损那部分」的风险; 没设止损的手数单列(不能当成 0 风险)
            # v50.80: 顺便按「每笔开仓自己的保证金率」累加「价 × 手数 × 率」(未平仓那部分),
            #   交由 open_risk_summary 乘上乘数当占用资金 —— 不再用一把 mr 乘加权均价
            risk = 0.0
            no_stop = 0
            margin_raw = 0.0          # Σ 价 × 剩余手数 × 保证金率(未乘乘数)
            mr_lots = 0.0             # Σ 保证金率 × 剩余手数(算加权平均用)
            mrs = set()               # 这几手里实际用到过哪几个保证金率
            for o in g["opens"]:
                if o["qty_left"] <= 0:
                    continue
                st = o.get("stop_each")
                if st is None or float(st) <= 0:
                    no_stop += o["qty_left"]
                else:
                    risk += abs(o["price_each"] - float(st)) * g["mult"] * o["qty_left"]
                _mr = o.get("mr_each") or DEFAULT_MARGIN_RATE
                margin_raw += o["price_each"] * o["qty_left"] * _mr
                mr_lots += _mr * o["qty_left"]
                mrs.add(round(_mr, 6))
            h.update({
                "mult": g["mult"],
                # mr = 手数加权平均(展示/兼容用); margin_rates = 实际用到的那几个率
                "mr": (mr_lots / g["left"]) if g["left"] else DEFAULT_MARGIN_RATE,
                "margin_rates": sorted(mrs),
                "mr_custom": any(abs(r - DEFAULT_MARGIN_RATE) > 1e-9 for r in mrs),
                "margin_raw": margin_raw,           # × mult 才是占用资金
                "risk_left": round(risk, 2),
                "no_stop_lots": no_stop,
            })
        holdings.append(h)
    return holdings


def open_risk_summary(strategy=None, mode="options"):
    """未平仓头寸风险汇总(v50.78): 一把看清「现在压着多少钱、最坏亏多少」。

    · positions  未平仓记录数(按 标的+批次 算一笔)
    · lots       剩余手数合计
    · occupied   占用资金: 期权买方/双买 = 剩余权利金; 期货 = 保证金
                 (⚠ v50.80 逐笔按**该笔开仓自己的**保证金率算, 不再拿一把率乘加权均价;
                   rate 来源 = 当年测算记在 calc_json.margin_rate 里的值, 缺省 16%)
    · margin_rates / margin_rate_custom  实际用到的保证金率(前端文案据此写, 不再固定说 16%)
    · max_loss   理论最大亏损: 期权买方/双买 = 剩余权利金(买方最多亏光权利金);
                 期货 = Σ|开仓均价 − 初始止损| × 乘数 × 手数
    · max_loss_is_partial  期货里有没设止损的手数 → 上面的 max_loss 只是**下限**
    · no_stop_lots  没设初始止损的手数
    明细按 标的+批次 给出, 按占用资金从大到小排。
    """
    recs = trade_list_records(strategy, mode)
    if not recs:
        return {"mode": mode, "positions": 0, "lots": 0, "occupied": 0.0, "max_loss": 0.0,
                "max_loss_is_partial": False, "no_stop_lots": 0,
                "margin_rate": DEFAULT_MARGIN_RATE, "margin_rates": [],
                "margin_rate_custom": False, "items": []}
    is_opt = mode in OPTION_MODES
    by_u = {}
    for r in recs:
        by_u.setdefault((r["underlying"], r.get("batch") or ""), []).append(r)

    total = {"positions": 0, "lots": 0, "occupied": 0.0, "max_loss": 0.0, "no_stop_lots": 0}
    items = []
    mr_seen = set()          # v50.80: 实际用到的保证金率(展示/文案用, 免得固定写"16%")
    mr_custom = False
    for (u, batch), sub in by_u.items():
        hs = _holdings_from_items(u, sub, with_risk=True)
        if not hs:
            continue
        occ = loss = 0.0
        lots = 0
        nos = 0
        for h in hs:
            lots += h["qty"]
            if is_opt:
                # 买方: 占用 = 剩余权利金 = 最大亏损
                occ += h["premium"]
                loss += h["premium"]
            else:
                # v50.80: 逐笔按自己的保证金率累加(见 _holdings_from_items 里的 margin_raw)
                occ += h["margin_raw"] * h["mult"]
                loss += h["risk_left"]
                nos += h["no_stop_lots"]
                for _r in (h.get("margin_rates") or [h["mr"]]):
                    mr_seen.add(round(float(_r), 6))
                if h.get("mr_custom"):
                    mr_custom = True
        total["positions"] += 1
        total["lots"] += lots
        total["occupied"] += occ
        total["max_loss"] += loss
        total["no_stop_lots"] += nos
        items.append({
            "underlying": u, "batch": batch,
            "contracts": [h["contract"] for h in hs],
            "lots": lots,
            "occupied": round(occ, 2),
            "max_loss": round(loss, 2),
            # 该笔用到的保证金率(逐笔取, 不是加权平均 —— 与前端文案「各笔记录里的率」对得上)
            "margin_rates": sorted({round(float(x), 6) for h2 in hs
                                    for x in (h2.get("margin_rates") or [h2["mr"]])}),
        })
    items.sort(key=lambda x: x["occupied"], reverse=True)
    return {
        "mode": mode,
        "positions": total["positions"],
        "lots": total["lots"],
        "occupied": round(total["occupied"], 2),
        "max_loss": round(total["max_loss"], 2),
        # 期货里有没设止损的手数 → max_loss 只是下限, 前端要标明
        "max_loss_is_partial": (not is_opt) and total["no_stop_lots"] > 0,
        "no_stop_lots": total["no_stop_lots"],
        # ⚠ 顶层不再恒定返默认值(以前前端据此写"按 16% 估", 与逐笔用 record 自己的率算出的
        #   占用金额互相矛盾) —— 改成把「实际用到哪些率」返回给前端
        "margin_rate": DEFAULT_MARGIN_RATE,
        "margin_rates": sorted(mr_seen),
        "margin_rate_custom": mr_custom,
        "items": items,
    }


def fee_estimate(underlying, contract="", mode="futures", price=0, qty=0):
    """弹窗用: 算这笔的手续费金额。
      - 开仓: 只有一档(基准费率) → fee_open
      - 平仓: 平今 / 平昨 两档 → fee_today / fee_prev (v50.78)

    ⚠ 品种解析与费率挑选全部交给 fee_product + row_fee —— 不把逻辑重写一遍,
      否则弹窗提示与详情页/主表的手续费迟早对不上。
    ⚠ underlying 和 contract 都要传: 记录里的「标的」可能是 `CF2701空` 这种写法,
      只传其中一个会解析不出品种(费率表查不到 → 误显示"未收录")。
    """
    is_opt = str(mode).lower() in OPTION_MODES
    base = {"mode": mode, "underlying": underlying, "contract": contract, "op_type": "close",
            "close_price": price, "close_qty": qty}
    fee_today = row_fee(dict(base, close_today="1"), mode, FEE_MODE_EX)
    fee_prev = row_fee(dict(base, close_today="0"), mode, FEE_MODE_EX)
    # v50.79: 开仓弹窗也要显示手续费金额(开仓不分平今/平昨, 永远走基准费率)
    fee_open = row_fee({"mode": mode, "underlying": underlying, "contract": contract,
                        "op_type": "open", "open_price": price, "qty": qty}, mode, FEE_MODE_EX)
    known = fee_known(base, mode)
    prod = fee_product(underlying, contract)
    mult = 1.0
    c = get_contract(prod)
    if c:
        mult = (c["opt_mult"] if is_opt else c["mult"]) or 1
    # v50.95: 每手费率(手数还没填时前端也能先提示) —— 按 1 手、同一价格算
    _open1 = row_fee({"mode": mode, "underlying": underlying, "contract": contract,
                      "op_type": "open", "open_price": price, "qty": 1}, mode, FEE_MODE_EX)
    _close1 = {"mode": mode, "underlying": underlying, "contract": contract,
               "op_type": "close", "close_price": price, "close_qty": 1}
    return {
        "code": prod, "is_option": is_opt, "known": known, "mult": mult,
        "fee_open": round(fee_open, 2),
        "fee_today": round(fee_today, 2), "fee_prev": round(fee_prev, 2),
        "per_lot": {
            "open": round(_open1, 2),
            "today": round(row_fee(dict(_close1, close_today="1"), mode, FEE_MODE_EX), 2),
            "prev": round(row_fee(dict(_close1, close_today="0"), mode, FEE_MODE_EX), 2),
            "round": round(_open1 + row_fee(dict(_close1, close_today="0"), mode, FEE_MODE_EX), 2),
        },
        # 两档相同(该品种没单列平今, 或费率本来就一样) → 前端不用强调"两档"
        "same": abs(fee_today - fee_prev) < 1e-9,
    }


def calc_fees(code, mode, price, qty):
    """计算器结果区用的手续费(v50.95): 开仓 / 平仓(平昨·平今两档) / 往返合计。

    ⚠ 费率与算法全部走 row_fee + FEE_TABLE —— 与交易记录同一套, 不另写一份,
      否则计算器算出来的手续费迟早跟记录里的对不上。
    ⚠ 平仓按**同一价格**估算: 比例费率的品种(如螺纹)实际平仓手续费按平仓价算,
      止盈价平仓会略高于这里的数字 —— 界面上注明「按开仓价估算」即可, 不追求到分。
    返回 None = 算不出来(品种解析不出 / 手数 < 1), 前端据此显示「—」。
    """
    q = int(qty or 0)
    if not code or q <= 0:
        return None
    mode = str(mode or "futures").lower()
    is_opt = mode in OPTION_MODES
    prod = fee_product(code, "")
    if not prod:
        return None
    base = {"mode": mode, "underlying": prod, "contract": "", "op_type": "open",
            "open_price": price, "qty": q}
    fee_open = row_fee(base, mode, FEE_MODE_EX)
    known = fee_known(base, mode)
    close_row = {"mode": mode, "underlying": prod, "contract": "", "op_type": "close",
                 "close_price": price, "close_qty": q}
    fee_prev = row_fee(dict(close_row, close_today="0"), mode, FEE_MODE_EX)
    fee_today = row_fee(dict(close_row, close_today="1"), mode, FEE_MODE_EX)
    fee_round = fee_open + fee_prev
    return {
        "known": known, "code": prod, "qty": q, "is_option": is_opt,
        "fee_open": round(fee_open, 2),
        "fee_close": round(fee_prev, 2),          # 平昨 / 基准费率(默认口径)
        "fee_close_today": round(fee_today, 2),   # 平今(与基准不同时前端会标出来)
        "same_close": abs(fee_today - fee_prev) < 1e-9,
        "fee_round": round(fee_round, 2),         # 往返 = 开 + 平(平昨)
        "fee_per_lot": round(fee_open / q, 2),    # 开仓每手
        "fee_round_per_lot": round(fee_round / q, 2),
    }


def trade_detail(underlying, strategy=TRADE_STRATEGY_DEFAULT, mode="options", batch="",
                 fee_mode=FEE_MODE_DEFAULT):
    """单个标的详情: 上方持仓汇总(按 contract 分组, 仅算未平仓部分加权均价), 下方操作记录(按日期升序).
    batch: 批次号(v50.47), 只取该批次的操作记录; 空串=默认批次
    fee_mode: v50.70 'off' 不算手续费 / 'ex' 交易所标准+0.01 → 每条操作带 fee, 整批带合计与净盈亏"""
    db = _fund_db()
    rows = db.execute(
        "SELECT * FROM trade_records WHERE strategy=? AND underlying=? "
        "AND IFNULL(mode,'options')=? AND IFNULL(batch,'')=? ORDER BY id ASC",
        (strategy, underlying, mode, batch or ""),
    ).fetchall()
    items = [_trade_record_to_dict(r) for r in rows]
    opens = [x for x in items if x["op_type"] == "open"]
    closes = [x for x in items if x["op_type"] == "close"]

    # 持仓汇总: 与「未平仓风险汇总」共用同一份 FIFO(见 _holdings_from_items)
    holdings = _holdings_from_items(underlying, items)

    # 操作记录: 按日期升序(open_date 或 close_date)
    def _op_dt(x):
        return x["open_date"] if x["op_type"] == "open" else x["close_date"]
    ops = sorted(items, key=_op_dt)
    # v50.70: 每条操作的手续费(开+平都算) + 整批合计与净盈亏
    #   平仓行的 open_date 空着 → 用 FIFO 配到的开仓交易日判平今/平昨
    _days = fifo_open_day(opens, closes)
    for _x in ops:
        _od = _days.get(_x.get("id")) if _x["op_type"] == "close" else None
        if _od is None:
            _od = trade_day(_x.get("open_date"), _x.get("open_time"))
        _x["fee"] = round(row_fee(_x, mode, fee_mode, _od), 2)
        _x["fee_unknown"] = (not fee_known(_x, mode)) and norm_fee_mode(fee_mode) != FEE_MODE_OFF
        _cd = trade_day(_x.get("close_date"), _x.get("close_time"))
        _x["open_day"] = _od or ""
        _x["close_day"] = _cd
        # v50.74: 手选的平今/平昨优先于自动判定; `fee_today_manual` 让前端在提示里标出「手选」
        _forced = norm_close_today(_x.get("close_today")) if _x["op_type"] == "close" else None
        if _forced == 1:
            _x["fee_is_today"] = True
        elif _forced == 0:
            _x["fee_is_today"] = False
        else:
            _x["fee_is_today"] = bool(_x["op_type"] == "close" and _od and _cd and _od == _cd)
        _x["fee_today_manual"] = _forced is not None
    fee_total = round(sum(x["fee"] for x in ops), 2)

    # ⚠ v50.51: 这五项必须由**本批次自己**算出来返回给前端。
    #   原先前端 renderDetail 去主表 groups 里按 underlying 找 → 同品种有多条(不同批次)时
    #   会拿到别条记录的平仓盈亏/状态, 表现为「新记录明明没平过却显示有平仓收益」。
    open_dates = [x["open_date"] for x in opens if x["open_date"]]
    close_dates = [x["close_date"] for x in closes if x["close_date"]]
    total_pnl = sum((x["pnl"] or 0) for x in closes)
    has_pos = any((h["qty"] or 0) > 0 for h in holdings)
    direction = ""
    if has_pos:
        direction = max(holdings, key=lambda h: h["qty"] or 0)["direction"]
    if not direction and opens:
        direction = opens[-1]["direction"]
    if not has_pos and opens:
        close_status = "已平仓"
    elif has_pos and total_pnl != 0:
        close_status = "部分平仓"
    else:
        close_status = "未平仓"

    # v50.61: 开仓时的 IV / IV 百分位(取该批次最早一条带 IV 的开仓记录)
    _iv = _iv_pct = None
    for x in opens:
        if x.get("iv") is not None:
            _iv, _iv_pct = x["iv"], x.get("iv_pct")
            break

    # v51.07: 开仓状态(正常 / 移动止损触发后) —— 取该批次最早一条带值的开仓记录
    _state = OPEN_STATE_NORMAL
    for x in opens:
        if x.get("open_state"):
            _state = norm_open_state(x.get("open_state"))
            break

    # v51.11/13: 期权买方「当前剩余风险」
    #   持仓权利金   = 剩余持仓还压着的权利金成本(holdings 的 premium 合计)
    #   已平仓权利金 = 平仓时**收回**的权利金(平仓价 × 手数 × 乘数, 只算期权)
    #   平仓亏损     = 亏损那几笔的亏损额合计(正数; 盈利笔不计)
    #   当前剩余风险 = 持仓权利金 − 已平仓权利金 + 平仓亏损
    #     ⚠ 加亏损是因为"收回的钱"里没有体现亏掉的部分(亏着平仓时收回额照样不小),
    #       不加就会把还亏着的记录算成"已无风险"
    #   全平(没有持仓)时这个指标没有意义 → residual 归 0, 前端改按整笔盈亏显示
    _open_premium = round(sum((x.get("premium") or 0) for x in opens), 2)
    _hold_premium = round(sum((h.get("premium") or 0) for h in holdings), 2)
    _closed_premium = 0.0
    if is_opt_buyer(mode):
        for x in closes:
            _prod = fee_product(underlying, x.get("contract"))
            _m = _option_mult(_prod) if _prod else 1.0
            _closed_premium += (x.get("close_price") or 0) * (x.get("close_qty") or 0) * _m
    _closed_premium = round(_closed_premium, 2)
    _loss_amt = round(-sum((x.get("pnl") or 0) for x in closes if (x.get("pnl") or 0) < 0), 2)
    # v51.13: 详情页顶部显示合约乘数(期权用 opt_mult) —— fee_product 返回的是品种代码, 期货要再查合约表
    _mult = 1.0
    if opens:
        _prod0 = fee_product(underlying, opens[0].get("contract"))
        if is_opt_buyer(mode):
            _mult = _option_mult(_prod0) or 1.0
        else:
            _c0 = get_contract(_prod0) if _prod0 else None
            _mult = (_c0["mult"] if _c0 else 1.0) or 1.0

    return {"underlying": underlying, "batch": batch or "",
            "mult": _mult,
            "direction": direction,
            "open_date": min(open_dates) if open_dates else "",
            "close_status": close_status,
            "total_pnl": round(total_pnl, 2),
            "last_close_date": max(close_dates) if close_dates else "",
            "iv": _iv, "iv_pct": _iv_pct,
            # v51.07: 开仓状态与它对应的止盈倍数(详情页标题/止盈表用)
            "open_state": _state,
            "open_state_name": OPEN_STATE_NAMES[_state],
            "tp_multiples": list(tp_multiples_of(_state)),
            # v51.11/13: 当前剩余风险(仅期权买方, 其它模式给 None)
            "premium": {
                "open": _open_premium,
                "closed": _closed_premium,
                "holding": _hold_premium,
                "loss": _loss_amt,
                "realized": round(total_pnl, 2),
                "full_closed": not has_pos,
                "residual": round(_hold_premium - _closed_premium + _loss_amt, 2) if has_pos else 0.0,
            } if is_opt_buyer(mode) else None,
            # v50.70: 手续费合计 / 净盈亏(毛盈亏 − 手续费) / 当前手续费口径
            "fee_total": fee_total,
            "fee_mode": norm_fee_mode(fee_mode),
            "net_pnl": round(total_pnl - fee_total, 2),
            # v50.63: 双买止盈价测算(详情页持仓汇总上方展示) —— 前端不再自己算
            "dual_targets": _dual_targets(underlying, mode, holdings, opens),
            # v50.85: 期权买方(单腿)止盈目标价 —— 按**当前持仓**的期权价格现算 2/3/4/6 倍(v50.90 改档)
            "tp_targets": _options_tp_targets(underlying, mode, holdings, opens),
            "holdings": holdings, "operations": ops}


# ----- 监控池快照 -----
def split_pool_contracts(items):
    """监控池品种拆分(v50.94).

    前端输入框里可以用 逗号/顿号/分号/空格/换行/反斜杠/斜杠/竖线 分隔 ——
    用户习惯用 si+lc+fu 这种反斜杠写法, 以前只认前几种, 于是整串被当成一个品种(显示成一个 chip、加不上)。
    ⚠ 这里再做一次兜底: 元素本身若还带着分隔符就继续拆(老数据/直接调接口都能修正),
      品种代码里不会出现这些字符, 拆分是安全的。
    """
    out = []
    for it in items or []:
        # ⚠ 元素可能不是字符串: 老监控池/导入数据里有 {"contract": "si", ...} 这种 dict
        #   (见 normalize_contract 的注释) → 原样保留, 别 str() 掉, 否则那条记录就废了
        if not isinstance(it, str):
            out.append(it)
            continue
        for part in re.split(r"[,，、;；/|\\\s]+", it):
            part = part.strip()
            if part and part not in out:      # 去重(保留顺序): si\lc\si 只留 si 一次
                out.append(part)
    return out


def trade_pool_list(strategy=TRADE_STRATEGY_DEFAULT, mode="options"):
    db = _fund_db()
    rows = db.execute(
        "SELECT * FROM trade_pool_snapshots WHERE strategy=? AND IFNULL(mode,'options')=? "
                "ORDER BY snapshot_date DESC, id DESC",
        (strategy, mode),
    ).fetchall()
    out = []
    for r in rows:
        try:
            cs = json.loads(r["contracts"]) if r["contracts"] else []
        except Exception:
            cs = []
        cs = split_pool_contracts(cs)     # v50.94: 老数据里可能存着 "si\lc" 整串
        out.append({
            "id": r["id"],
            "snapshot_date": r["snapshot_date"] or "",
            "contracts": cs,
            "note": r["note"] or "",
            "created_at": r["created_at"] or "",
            # ⚠ 导出必须带 mode(v50.50): 否则备份恢复后所有期货监控池都变成期权模式
            "mode": (r["mode"] if "mode" in r.keys() else "options") or "options",
        })
    return out


def trade_pool_upsert(payload):
    """新增/更新监控池快照; 不传 id=新建快照; 传 id=修改内容; 自动设 snapshot_date=今天"""
    db = _fund_db()
    now = datetime.now().isoformat(timespec="seconds")
    contracts = payload.get("contracts") or []
    if not isinstance(contracts, list):
        raise ValueError("contracts 必须是数组")
    contracts = [normalize_contract(c) for c in split_pool_contracts(contracts)]
    cs = json.dumps(contracts, ensure_ascii=False)
    note = payload.get("note") or ""
    mode = payload.get("mode") if payload.get("mode") in TRADE_MODES else TRADE_MODE_DEFAULT
    rec_id = payload.get("id")
    if rec_id:
        existing = db.execute("SELECT snapshot_date FROM trade_pool_snapshots WHERE id=?", (rec_id,)).fetchone()
        if not existing:
            raise ValueError("快照不存在 id=%s" % rec_id)
        db.execute(
            "UPDATE trade_pool_snapshots SET contracts=?, note=?, snapshot_date=? WHERE id=?",
            (cs, note, payload.get("snapshot_date") or existing["snapshot_date"], rec_id),
        )
        return rec_id
    today = payload.get("snapshot_date") or datetime.now().date().isoformat()
    db.execute(
        "INSERT INTO trade_pool_snapshots (strategy, snapshot_date, contracts, note, created_at, mode) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (TRADE_STRATEGY_DEFAULT, today, cs, note, now, mode),
    )
    return db.execute("SELECT last_insert_rowid()").fetchone()[0]


def trade_pool_delete(rec_id):
    db = _fund_db()
    db.execute("DELETE FROM trade_pool_snapshots WHERE id=?", (rec_id,))


# ----- 备份导入专用: 保留原 id 直接写入(同 id 覆盖), 使重复导入幂等 -----
# ⚠ 不能复用 trade_upsert / trade_pool_upsert — 它们见到 id 就走 UPDATE 分支,
#   目标库(如换电脑后的空库)没有该 id 会抛"记录不存在", 导致整批记录被静默丢弃。
_TRADE_IMPORT_COLS = (
    "id", "strategy", "underlying", "contract", "op_type", "open_date", "open_delta",
    "target_delta", "call_put", "direction", "open_price", "qty", "premium",
    "close_qty", "close_price", "pnl", "close_date", "note", "created_at", "updated_at",
    # ⚠ 这几个必须带上: 之前只导上面那些字段 → 恢复备份后期货记录全变成 options 模式、
    #   初次止损止盈与测算快照被清空、批次号丢失(v50.47 一并修)
    "mode", "init_stop", "init_target", "calc_json", "batch",
    # v50.61: 期权的 IV / IV 百分位(不带上 → 备份恢复后开仓时的 IV 全丢)
    "iv", "iv_pct",
    # v50.70: 开/平仓时间(不带上 → 备份恢复后平今/平昨判不出来, 手续费会算成平昨)
    "open_time", "close_time",
    # v50.74: 平今/平昨 的手选标记(不带上 → 恢复后手选的档位丢失, 手续费会按自动判定重算)
    "close_today",
    # v51.02: 平仓原因(不带上 → 备份恢复后原因全丢)
    "close_reason",
    # v51.07: 开仓状态(不带上 → 恢复后移动止损那批又变回正常开仓, 止盈倍数跟着错)
    "open_state",
    # v53.4: 卖方止盈/止损价与比例(⚠ v53.1 加前两个字段时漏了这里 → 备份恢复后目标价全丢)
    "tp_price", "sl_price", "tp_pct", "sl_pct",
    # v53.6: 卖方每手保证金 + 开仓时权益
    "margin_per_lot", "open_equity",
)


def trade_review_to_dict(r):
    return {"id": r["id"], "mode": (r["mode"] if "mode" in r.keys() else "options") or "options",
            "underlying": r["underlying"] or "", "review_at": r["review_at"] or "",
            "content": r["content"] or "", "created_at": r["created_at"] or "",
            "batch": (r["batch"] if "batch" in r.keys() else "") or ""}


def trade_review_list(mode="options", underlying=None, batch=None):
    """复盘笔记列表: 按时间倒序(最近的在最上)。

    underlying=None → 该模式全部(导出备份用)
    underlying=某标的 → 只取该标的; 再传 batch → 只取该「记录(批次)」的复盘(v50.52)
    ⚠ 详情页必须 underlying + batch 一起传, 否则同品种多条记录会看到同一份复盘
    """
    db = _fund_db()
    sql = "SELECT * FROM trade_reviews WHERE IFNULL(mode,'options')=?"
    args = [mode]
    if underlying is not None:
        sql += " AND underlying=?"; args.append(underlying)
    if batch is not None:
        sql += " AND IFNULL(batch,'')=?"; args.append(batch or "")
    rows = db.execute(sql + " ORDER BY review_at DESC, id DESC", args).fetchall()
    return [trade_review_to_dict(r) for r in rows]


def trade_review_upsert(payload):
    """新增/更新复盘笔记。不传 review_at → 默认当前时间。"""
    db = _fund_db()
    now = datetime.now().isoformat(timespec="seconds")
    mode = payload.get("mode") if payload.get("mode") in TRADE_MODES else TRADE_MODE_DEFAULT
    content = (payload.get("content") or "").strip()
    if not content:
        raise ValueError("复盘内容不能为空")
    review_at = (payload.get("review_at") or "").strip() or now
    underlying = (payload.get("underlying") or "").strip()
    batch = (payload.get("batch") or "").strip()
    rec_id = payload.get("id")
    if rec_id:
        old = db.execute("SELECT underlying, IFNULL(batch,'') AS batch FROM trade_reviews WHERE id=?", (rec_id,)).fetchone()
        if not old:
            raise ValueError("复盘不存在 id=%s" % rec_id)
        # 编辑时调用方没传归属 → 保持原样, 免得一次改内容把复盘挪到别的记录去
        if not underlying:
            underlying = old["underlying"] or ""
        if payload.get("batch") is None:
            batch = old["batch"] or ""
        db.execute("UPDATE trade_reviews SET review_at=?, content=?, underlying=?, batch=? WHERE id=?",
                   (review_at, content, underlying, batch, rec_id))
        return rec_id
    db.execute(
        "INSERT INTO trade_reviews (mode, underlying, review_at, content, created_at, batch) "
        "VALUES (?,?,?,?,?,?)",
        (mode, underlying, review_at, content, now, batch))
    return db.execute("SELECT last_insert_rowid()").fetchone()[0]


def trade_review_delete(rec_id):
    _fund_db().execute("DELETE FROM trade_reviews WHERE id=?", (rec_id,))


def trade_review_import_record(r):
    """导入单条复盘笔记(备份恢复用): 保留原 id, 同 id 覆盖 → 重复导入幂等

    ⚠ 不能复用 trade_review_upsert — 见到 id 会走 UPDATE, 目标库没有该 id 直接抛错被吞掉
    """
    if not isinstance(r, dict):
        raise ValueError("复盘条目格式不正确")
    content = (r.get("content") or "").strip()
    if not content:
        raise ValueError("复盘内容不能为空")
    now = datetime.now().isoformat(timespec="seconds")
    row = {
        "id": r.get("id"),
        "mode": r.get("mode") if r.get("mode") in TRADE_MODES else TRADE_MODE_DEFAULT,
        "underlying": (r.get("underlying") or "").strip(),
        "review_at": (r.get("review_at") or "").strip() or now,
        "content": content,
        "created_at": r.get("created_at") or now,
        "batch": (r.get("batch") or "").strip(),
    }
    cols = ("id", "mode", "underlying", "review_at", "content", "created_at", "batch")
    db = _fund_db()
    if row["id"] is None:
        cols2 = [c for c in cols if c != "id"]
        db.execute(
            "INSERT INTO trade_reviews (%s) VALUES (%s)" % (", ".join(cols2), ", ".join("?" for _ in cols2)),
            [row[c] for c in cols2],
        )
        return db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.execute(
        "INSERT OR REPLACE INTO trade_reviews (%s) VALUES (%s)" % (", ".join(cols), ", ".join("?" for _ in cols)),
        [row[c] for c in cols],
    )
    return row["id"]


def trade_import_record(r):
    """导入单条交易记录(备份恢复用): 保留原 id, 同 id 覆盖 → 重复导入幂等"""
    if not isinstance(r, dict):
        raise ValueError("交易记录条目格式不正确")
    for k in ("underlying", "contract", "op_type", "direction"):
        if not r.get(k):
            raise ValueError("交易记录缺少必填字段: %s" % k)
    if r["op_type"] not in ALLOWED_OP_TYPE:
        raise ValueError("op_type 必须为 open / close")
    now = datetime.now().isoformat(timespec="seconds")
    row = {
        "id": r.get("id"),
        "strategy": r.get("strategy") or TRADE_STRATEGY_DEFAULT,
        "underlying": r["underlying"],
        "contract": normalize_contract(r["contract"]),
        "op_type": r["op_type"],
        "open_date": norm_date_field(r.get("open_date")),
        "open_delta": r.get("open_delta"),
        "target_delta": r.get("target_delta"),
        "call_put": r.get("call_put"),
        "direction": r["direction"],
        "open_price": r.get("open_price") or 0,
        "qty": int(r.get("qty") or 0),
        "premium": float(r.get("premium") or 0),
        "close_qty": r.get("close_qty"),
        "close_price": r.get("close_price"),
        "pnl": r.get("pnl"),
        "close_date": norm_date_field(r.get("close_date")),
        "note": r.get("note") or "",
        "created_at": r.get("created_at") or now,
        "updated_at": r.get("updated_at") or now,
        "mode": r.get("mode") if r.get("mode") in TRADE_MODES else TRADE_MODE_DEFAULT,
        "init_stop": r.get("init_stop"),
        "init_target": r.get("init_target"),
        "calc_json": r.get("calc_json") or None,
        "batch": (r.get("batch") or "").strip(),
        "iv": r.get("iv"),
        "iv_pct": r.get("iv_pct"),
        # ⚠ v50.77: 与 trade_upsert 保持同一口径 —— 时间统一截成 HH:MM,
        #   否则 21:20:00 这种带秒的值会经备份往返存回来, 同一字段两种存法
        "open_time": (r.get("open_time") or "").strip()[:5],
        "close_time": (r.get("close_time") or "").strip()[:5],
        # v50.74: 平今/平昨 手选('' 自动 / '1' 平今 / '0' 平昨)
        "close_today": close_today_str(r.get("close_today")),
        # v51.02: 平仓原因(与 trade_upsert 同口径: 只留 close 行, 截 20 字)
        "close_reason": ((str(r.get("close_reason") or "").strip())[:20]
                         if r.get("op_type") == "close" else ""),
        # v51.07: 开仓状态与 trade_upsert 同口径(只有期权买方开仓行才有)
        "open_state": (norm_open_state(r.get("open_state"))
                       if (r.get("op_type") == "open"
                           and is_opt_buyer(r.get("mode")))
                       else ""),
        # v53.4: 卖方止盈/止损价与比例（老备份没有这些键 → None，不影响恢复）
        "tp_price": r.get("tp_price"),
        "sl_price": r.get("sl_price"),
        "tp_pct": r.get("tp_pct"),
        "sl_pct": r.get("sl_pct"),
        "margin_per_lot": r.get("margin_per_lot"),
        "open_equity": r.get("open_equity"),
    }
    db = _fund_db()
    if row["id"] is None:
        cols = [c for c in _TRADE_IMPORT_COLS if c != "id"]
        db.execute(
            "INSERT INTO trade_records (%s) VALUES (%s)" % (", ".join(cols), ", ".join("?" for _ in cols)),
            [row[c] for c in cols],
        )
        return db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.execute(
        "INSERT OR REPLACE INTO trade_records (%s) VALUES (%s)" % (
            ", ".join(_TRADE_IMPORT_COLS), ", ".join("?" for _ in _TRADE_IMPORT_COLS)),
        [row[c] for c in _TRADE_IMPORT_COLS],
    )
    return row["id"]


def trade_pool_import_record(r):
    """导入单条监控池快照(备份恢复用): 保留原 id, 同 id 覆盖"""
    if not isinstance(r, dict):
        raise ValueError("监控池条目格式不正确")
    contracts = r.get("contracts") or []
    if not isinstance(contracts, list):
        raise ValueError("contracts 必须是数组")
    contracts = [normalize_contract(c) for c in contracts]
    now = datetime.now().isoformat(timespec="seconds")
    row = {
        "id": r.get("id"),
        "strategy": r.get("strategy") or TRADE_STRATEGY_DEFAULT,
        "snapshot_date": r.get("snapshot_date") or datetime.now().date().isoformat(),
        "contracts": json.dumps(contracts, ensure_ascii=False),
        "note": r.get("note") or "",
        "created_at": r.get("created_at") or now,
    }
    # ⚠ 必须带上 mode(v50.50): 老备份没这个键 → 回退 options, 与导入前的默认行为一致
    row["mode"] = r.get("mode") if r.get("mode") in TRADE_MODES else TRADE_MODE_DEFAULT
    cols = ("id", "strategy", "snapshot_date", "contracts", "note", "created_at", "mode")
    db = _fund_db()
    if row["id"] is None:
        cols2 = [c for c in cols if c != "id"]
        db.execute(
            "INSERT INTO trade_pool_snapshots (%s) VALUES (%s)" % (", ".join(cols2), ", ".join("?" for _ in cols2)),
            [row[c] for c in cols2],
        )
        return db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.execute(
        "INSERT OR REPLACE INTO trade_pool_snapshots (%s) VALUES (%s)" % (", ".join(cols), ", ".join("?" for _ in cols)),
        [row[c] for c in cols],
    )
    return row["id"]


# ===========================================================================
# HTTP 服务
# ===========================================================================
def _json(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


FAVICON = None
CHARTJS_BYTES = None


def _favicon_bytes():
    """读取打包进 exe 的 icon.ico (作为页面 favicon / 窗口图标)"""
    global FAVICON
    if FAVICON is None:
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(base, "icon.ico"), "rb") as f:
            FAVICON = f.read()
    return FAVICON


def _chartjs_bytes():
    """读取打包进 exe 的 chart.min.js (本地 Chart.js, 不依赖网络)"""
    global CHARTJS_BYTES
    if CHARTJS_BYTES is None:
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(base, "chart.min.js"), "rb") as f:
            CHARTJS_BYTES = f.read()
    return CHARTJS_BYTES


# 静态资源(收款码等) MIME 映射
_ASSET_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def _read_asset_bytes(name):
    """读取 assets/<name>(开发=源码目录, 打包=_MEIPASS 临时目录), 返回 (bytes, mime) 或 (None, None)"""
    # 安全: 禁止路径穿越
    safe = (name or "").replace("\\", "/").lstrip("/")
    if not safe or ".." in safe or safe.startswith("/"):
        return None, None
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    fp = os.path.join(base, "assets", safe)
    if not os.path.isfile(fp):
        return None, None
    ext = os.path.splitext(fp)[1].lower()
    with open(fp, "rb") as f:
        return f.read(), _ASSET_MIME.get(ext, "application/octet-stream")


def _err_text(exc):
    """异常 → 给用户看的一句话(细节仍打到控制台, 方便排查)"""
    t = str(exc).strip()
    if isinstance(exc, sqlite3.Error):
        return "数据库出错：%s" % (t or exc.__class__.__name__)
    return t or exc.__class__.__name__


class Handler(BaseHTTPRequestHandler):
    server_version = "OpenPosCalc/1.0"

    def log_message(self, fmt, *args):
        pass  # 静默日志

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.server.last_request_time = time.time()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_crash(self, exc):
        """请求处理里出了没预料到的异常 → 也要回一句 JSON。

        ⚠ v50.80: 以前任何未捕获异常都会冒到 socketserver, 直接**断开连接** ——
          浏览器只报 `Failed to fetch`, 既看不到是哪个接口、也看不到原因。
          现在统一兜住并打印堆栈(异常本身还是要修的, 兜底只是别让它"消失")。"""
        traceback.print_exc()
        try:
            self._send(200, _json({"ok": False, "error": "服务端异常：" + _err_text(exc)}))
        except Exception:  # noqa: BLE001
            pass          # 响应可能已经发出去了(如进度流) → 忽略

    def do_GET(self):
        try:
            self._do_GET()
        except Exception as e:  # noqa: BLE001
            self._send_crash(e)

    def _do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/contracts":
            self._send(200, _json({"ok": True, "contracts": contract_list()}))
        elif path == "/api/market/holidays":
            # v51.02: 把休市日下发给前端, 供「非交易时段暂停行情轮询」判断
            self._send(200, _json({"ok": True, "holidays": sorted(MARKET_HOLIDAYS)}))
        elif path == "/api/options/expiry":
            # v51.02: 批量推算期权到期日 / 剩余自然日(交易记录列表与详情页共用)
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            raw = (qs.get("codes") or [""])[0]
            codes = [c.strip() for c in raw.split(",") if c.strip()][:200]
            items = {}
            today = datetime.now().date()
            for c in codes:
                items[c] = option_expiry_info(c, today)
            self._send(200, _json({"ok": True, "today": today.isoformat(), "items": items}))
        elif path == "/api/health":
            self._send(200, _json({"ok": True, "app": APP_NAME}))
        elif path == "/api/version":
            self._send(200, _json({"ok": True, "app": APP_NAME, "version": APP_VERSION}))
        elif path == "/favicon.ico":
            try:
                self._send(200, _favicon_bytes(), "image/x-icon")
            except Exception:  # noqa: BLE001
                self._send(404, _json({"ok": False, "error": "icon not found"}))
        elif path == "/chart.min.js":
            try:
                self._send(200, _chartjs_bytes(), "application/javascript; charset=utf-8")
            except Exception:  # noqa: BLE001
                self._send(404, _json({"ok": False, "error": "chart.js not bundled"}))
        elif path == "/api/quote":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            code = (qs.get("code") or [""])[0].strip()
            if not code:
                self._send(200, _json({"ok": False, "error": "缺少 code 参数"}))
                return
            try:
                q = get_quote(code)
                self._send(200, _json({"ok": True, **q}))
            except Exception as e:  # noqa: BLE001
                self._send(200, _json({"ok": False, "error": "行情获取失败: %s" % e}))
        elif path == "/api/shutdown":
            self._send(200, _json({"ok": True, "msg": "应用已退出"}))
            threading.Timer(0.5, lambda: os._exit(0)).start()

        # ---------- 资金曲线模块 ----------
        elif path == "/api/funds/strategies":
            self._send(200, _json({"ok": True, "strategies": FUND_STRATEGIES}))

        elif path == "/api/funds/withdrawals":
            self._send(200, _json({"ok": True, **fund_withdrawal_summary()}))

        elif path == "/api/funds/records":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            strategy = (qs.get("strategy") or [None])[0]
            self._send(200, _json({"ok": True, "records": fund_list_records(strategy)}))

        elif path == "/api/funds/yearly":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            strategy = (qs.get("strategy") or [None])[0]
            self._send(200, _json({"ok": True, "yearly": fund_yearly_summary(strategy)}))

        elif path == "/api/funds/dashboard":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            strategy = (qs.get("strategy") or [None])[0]
            self._send(200, _json({"ok": True, **({"combined": True, **fund_combined_dashboard()} if strategy in (None, "combined") else fund_dashboard(strategy))}))

        elif path == "/api/funds/combined":
            self._send(200, _json({"ok": True, "records": fund_combined_summary()}))

        elif path == "/api/funds/export":
            self._send(200, _json({"ok": True, **fund_export_backup()}))

        # ---- v51.15: 账户权益日线 ----
        elif path == "/api/cloud/status":
            self._send(200, _json({"ok": True, **cloud_status()}))

        elif path == "/api/equity/overview":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            today = (qs.get("today") or [None])[0]
            self._send(200, _json(equity_overview(today)))

        # ---- 期权交易记录 ----
        elif path == "/api/trades/groups":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            strategy = (qs.get("strategy") or [None])[0]   # None → 全部策略
            mode = _mode_arg(qs.get("mode"))
            fee_mode = (qs.get("fee") or [FEE_MODE_DEFAULT])[0]   # v50.70: off / ex
            self._send(200, _json({"ok": True, "groups": trade_groups(strategy, mode, fee_mode)}))

        elif path == "/api/trades/detail":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            underlying = qs.get("underlying", [""])[0]
            strategy = (qs.get("strategy") or [TRADE_STRATEGY_DEFAULT])[0]
            mode = _mode_arg(qs.get("mode"))
            batch = (qs.get("batch") or [""])[0]        # v50.47: 批次号(缺省=默认批次)
            fee_mode = (qs.get("fee") or [FEE_MODE_DEFAULT])[0]   # v50.70: off / ex
            if not underlying:
                self._send(200, _json({"ok": False, "error": "缺少 underlying"}))
                return
            self._send(200, _json({"ok": True, **trade_detail(underlying, strategy, mode, batch, fee_mode)}))

        elif path == "/api/trades/pool":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            mode = _mode_arg(qs.get("mode"))
            self._send(200, _json({"ok": True, "snapshots": trade_pool_list(TRADE_STRATEGY_DEFAULT, mode)}))

        elif path == "/api/trades/open-risk":
            # v50.78: 未平仓头寸风险汇总(三个模式各看各的)
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            mode = _mode_arg(qs.get("mode"))
            strategy = (qs.get("strategy") or [None])[0]
            self._send(200, _json({"ok": True, **open_risk_summary(strategy, mode)}))

        elif path == "/api/fees/estimate":
            # v50.78: 平仓弹窗要显示「平今 / 平昨」两档金额 —— 复用 row_fee, 不另写一套算术
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            underlying = (qs.get("underlying") or [""])[0]
            contract = (qs.get("contract") or [""])[0]
            mode = _mode_arg(qs.get("mode"))
            try:
                price = float((qs.get("price") or ["0"])[0] or 0)
                qty = float((qs.get("qty") or ["0"])[0] or 0)
            except ValueError:
                price, qty = 0.0, 0.0
            if not (underlying or contract):
                self._send(200, _json({"ok": False, "error": "缺少 underlying / contract"}))
            else:
                self._send(200, _json({"ok": True, **fee_estimate(underlying, contract, mode, price, qty)}))

        elif path == "/api/trades/reviews":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            mode = _mode_arg(qs.get("mode"))
            u = (qs.get("underlying") or [None])[0]
            # v50.52: 详情页要同时传 batch, 复盘才跟着「这条记录」走
            bt = (qs.get("batch") or [None])[0]
            self._send(200, _json({"ok": True, "reviews": trade_review_list(mode, u, bt)}))

        elif path == "/api/funds/data-info":
            self._send(200, _json({"ok": True, **fund_data_info()}))

        elif path == "/api/funds/backups":
            self._send(200, _json({"ok": True, "backups": fund_backup_list()}))

        elif path == "/api/funds/backup-diff":
            # v50.78: 恢复前先看差异(这份备份比现在多/少哪些记录)
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            try:
                self._send(200, _json({"ok": True, **fund_backup_diff((qs.get("name") or [""])[0])}))
            except Exception as e:  # noqa: BLE001
                # ⚠ v50.80: 以前只捕 ValueError; 当前库文件不存在/损坏时抛的是
                #   sqlite3.OperationalError → 逃出 do_GET → 连接直接断(前端 Failed to fetch),
                #   而现在这里给一句人话, 前端照旧走"差异取不到不挡住恢复"的分支
                self._send(200, _json({"ok": False, "error": _err_text(e)}))

        elif path == "/api/fs/list":
            # 内置文件夹浏览器: 列子目录 + 盘符(替代原来会静默失败的 Windows 原生对话框)
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            want = (qs.get("path") or [""])[0]
            self._send(200, _json(fs_list_dirs(want)))

        elif path == "/api/settings":
            self._send(200, _json({"ok": True, "settings": get_settings()}))

        # ---- 检查更新 ----
        elif path == "/api/update/check":
            self._send(200, _json(update_check()))
        elif path == "/api/update/progress":
            self._send(200, _json({"ok": True, **_update_progress}))
        elif path == "/api/update/backups":
            self._send(200, _json({"ok": True, "backups": update_backup_list(),
                                   "version_name": _version_name(APP_VERSION),
                                   "frozen": bool(getattr(sys, "frozen", False)),
                                   "dir": _update_dir()}))
        elif path == "/api/update/open-folder":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            ok = update_open_folder((qs.get("path") or [""])[0])
            self._send(200, _json({"ok": ok, "msg": "已打开" if ok else "没有可打开的目录"}))

        elif path.startswith("/api/assets/"):
            name = path[len("/api/assets/"):]
            data, ctype = _read_asset_bytes(name)
            if data is None:
                self._send(404, _json({"ok": False, "error": "asset not found"}))
            else:
                self._send(200, data, ctype)

        else:
            self._send(404, _json({"ok": False, "error": "Not Found"}))

    def do_POST(self):
        try:
            self._do_POST()
        except Exception as e:  # noqa: BLE001
            self._send_crash(e)

    def _do_POST(self):
        path = self.path.split("?")[0]
        try:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b"{}"
            params = json.loads(raw.decode("utf-8") or "{}")
        except Exception as e:  # noqa: BLE001
            self._send(200, _json({"ok": False, "error": "JSON 解析失败: %s" % e}))
            return

        try:
            if path == "/api/calc/futures":
                result = calc_futures(params)
            elif path == "/api/calc/addon":
                result = calc_addon(params)
            elif path == "/api/calc/options":
                result = calc_options(params)
            elif path == "/api/calc/dual":
                result = calc_dual(params)
            elif path == "/api/calc/seller":
                result = calc_seller(params)
            elif path == "/api/funds/records":
                action = params.get("action", "upsert")
                if action == "delete":
                    # v51.02: 备份必须在删除**之前** —— 删完再拍快照, 恢复它只会把这条记录再删一次
                    fund_auto_backup("资金曲线-删除前", detail="%s %s年%s月" % (
                        norm_strategy(params.get("strategy"), params.get("strategy") or ""),
                        params.get("year", ""), params.get("month", "")))
                    fund_delete(params["strategy"], int(params["year"]), int(params["month"]))
                    self._send(200, _json({"ok": True, "msg": "已删除"}))
                else:
                    fund_upsert(
                        params["strategy"],
                        int(params["year"]),
                        int(params["month"]),
                        params["initial_equity"],
                        params["end_equity"],
                        params.get("cash_flow", 0),
                        params.get("note", ""),
                        cash=params.get("cash", 0),
                    )
                    fund_auto_backup("资金曲线-保存", detail="%s %s年%s月" % (
                        norm_strategy(params.get("strategy"), params.get("strategy") or ""),
                        params.get("year", ""), params.get("month", "")))
                    self._send(200, _json({"ok": True, "msg": "已保存"}))
                return
            elif path == "/api/funds/import":
                # 导入前先留一份(万一导入的内容不对还能退回)
                fund_auto_backup("导入前", force=True)
                imported, strategies, failures = fund_import_backup(params)
                fund_auto_backup("导入后", force=True)
                self._send(200, _json({
                    "ok": True,
                    "msg": "导入完成",
                    "imported": imported,
                    "strategies": strategies,
                    # v50.77: 有单条写不进去时必须让用户知道(以前静默跳过)
                    "failed": len(failures),
                    "failed_samples": failures[:5],
                }))
                return
            elif path == "/api/funds/clear-all":
                # ⚠ 清空前先备份: 清完再备份就只剩空库了, 起不到保护作用
                fund_auto_backup("清除前", force=True)
                ok, info = fund_clear_all_safe()
                if ok:
                    self._send(200, _json({"ok": True, "remaining": info, "msg": "已清除全部记录"}))
                else:
                    self._send(200, _json({"ok": False, "error": info}))
                return
            elif path == "/api/funds/backup":
                p = fund_auto_backup("手动备份", force=True)
                if p:
                    self._send(200, _json({"ok": True, "path": p, "msg": "已备份"}))
                else:
                    self._send(200, _json({"ok": False, "error": "备份失败：数据文件不存在或不可写"}))
                return
            elif path == "/api/funds/data-dir":
                migrated, status, failures = fund_set_data_dir(params.get("dir", ""))
                self._send(200, _json({
                    "ok": True,
                    "data_dir": os.path.dirname(FUND_DB_PATH),
                    "migrated": migrated,
                    "status": status,
                    # v50.77: 迁移中单条失败也要报出来, 别让条数虚高
                    "failed": len(failures),
                    "failed_samples": failures[:5],
                    "msg": "数据位置已更新" if status != "same" else "当前已是该位置，无需迁移",
                }))
                return
            elif path == "/api/funds/restore":
                # 用 backup 目录里的某个 .db 快照恢复当前库(恢复前会给当前库再存一份)
                cnt = fund_restore_backup(params.get("name", ""))
                self._send(200, _json({"ok": True, **cnt, "msg": "已恢复"}))
                return

            # ---- v52.5: 云端同步 (POST) ----
            elif path == "/api/cloud/sync":
                res = cloud_sync_now()
                self._send(200, _json(res))
                return

            # ---- v51.15: 账户权益日线 (POST) ----
            elif path == "/api/equity/upsert":
                d = equity_upsert(params.get("d"), params.get("equity"),
                                  params.get("available"), params.get("note", ""),
                                  params.get("flow"))       # v54.0: 账户变动(正入金/负提现)
                fund_auto_backup("账户日线-保存", detail="账户日线 %s" % d)
                self._send(200, _json({"ok": True, "d": d, "msg": "已保存"}))
                return
            elif path == "/api/equity/delete":
                d = equity_delete(params.get("d"))
                fund_auto_backup("账户日线-删除", detail="删除账户日线 %s" % d)
                self._send(200, _json({"ok": True, "msg": "已删除"}))
                return

            # ---- 期权交易记录 (POST) ----
            elif path == "/api/trades/upsert":
                rec_id = trade_upsert(params)
                fund_auto_backup("交易记录-保存", detail=_trade_change_detail(params, "保存"))
                self._send(200, _json({"ok": True, "id": rec_id, "msg": "已保存"}))
                return
            elif path == "/api/trades/delete":
                old = None
                try:
                    old = trade_get(int(params["id"]))
                except Exception:  # noqa: BLE001
                    old = None
                # v51.02: 删除前备份(删完再备份 = 恢复它只是再删一次)
                fund_auto_backup("交易记录-删除前", detail=_trade_change_detail(old, "删除"))
                trade_delete(int(params["id"]))
                self._send(200, _json({"ok": True, "msg": "已删除"}))
                return
            elif path == "/api/trades/pool/upsert":
                rec_id = trade_pool_upsert(params)
                fund_auto_backup("监控池-保存", detail=_pool_change_detail(params))
                self._send(200, _json({"ok": True, "id": rec_id, "msg": "已保存"}))
                return
            elif path == "/api/trades/pool/delete":
                old = None
                try:
                    old = trade_pool_get(int(params["id"]))
                except Exception:  # noqa: BLE001
                    old = None
                # v51.02: 同上, 删除前先留一份
                fund_auto_backup("监控池-删除前", detail=_pool_change_detail(old))
                trade_pool_delete(int(params["id"]))
                self._send(200, _json({"ok": True, "msg": "已删除"}))
                return

            elif path == "/api/settings":
                self._send(200, _json({"ok": True, "settings": save_settings(params)}))
                return
            # ---- 检查更新 (下载/备份都比较慢, 走 POST 并放宽前端 fetch 超时) ----
            elif path == "/api/update/download":
                try:
                    self._send(200, _json({"ok": True, **update_download()}))
                except Exception as e:  # noqa: BLE001
                    self._send(200, _json({"ok": False, "error": _friendly_net_err(e)}))
                return
            elif path == "/api/update/backup-current":
                try:
                    self._send(200, _json({"ok": True, **update_backup_current()}))
                except Exception as e:  # noqa: BLE001
                    self._send(200, _json({"ok": False, "error": str(e)}))
                return
            elif path == "/api/pin":
                pinned = set_window_pin(bool(params.get("pin", True)))
                self._send(200, _json({"ok": True, "pinned": pinned}))
                return
            elif path == "/api/trades/review/upsert":
                result = {"ok": True, "id": trade_review_upsert(params)}
            elif path == "/api/trades/review/delete":
                trade_review_delete(params.get("id"))
                result = {"ok": True}
            else:
                self._send(404, _json({"ok": False, "error": "Not Found"}))
                return
            self._send(200, _json(result))
        except (ValueError, KeyError) as e:
            self._send(200, _json({"ok": False, "error": str(e)}))
        except Exception as e:  # noqa: BLE001
            self._send(200, _json({"ok": False, "error": "请求处理失败: %s" % e}))


def find_free_port(prefer=8765):
    """优先使用 prefer 端口, 被占用则随机分配; 支持环境变量 OC_PORT 强制指定(测试/多开用)
    ⚠ 不再设置 SO_REUSEADDR: Windows 上该选项允许多进程同绑一端口, 会导致 HTTP 请求
    随机路由到旧实例(页面/接口版本错配)。默认独占绑定, 第二个实例会绑定失败自动换端口。"""
    try:
        prefer = int(os.environ.get("OC_PORT") or prefer)
    except (TypeError, ValueError):
        pass
    for port in (prefer, 0):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", port))
            actual = s.getsockname()[1]
            s.close()
            return actual
        except OSError:
            continue
    return 0


def _peer_info(port=8765):
    """探测 port 上是否运行着本应用实例(单实例接管用)。
    返回: None=无本应用(空闲或被他程序占用); 0=本应用旧版(无 /api/version); >0=该实例版本号"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/version" % port, timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
            if d.get("ok") and d.get("app") == APP_NAME:
                v = d.get("version")
                return int(v) if str(v).isdigit() else 0
    except Exception:  # noqa: BLE001
        pass
    # 旧版本实例没有 /api/version 路由 → 用 /api/health 兜底识别(响应体小, 避免大 HTML 中断)
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
            if d.get("app") == APP_NAME:
                return 0
    except Exception:  # noqa: BLE001
        pass
    return None


def _ask_shutdown(port=8765):
    """请已运行的实例退出(供新版本接管端口); /api/shutdown 为 GET 路由, 响应后 0.5s 自杀"""
    try:
        urllib.request.urlopen("http://127.0.0.1:%d/api/shutdown" % port, timeout=1.5)
    except Exception:  # noqa: BLE001
        pass


def _find_browser():
    """查找可用于 --app 独立窗口模式的浏览器 (Chrome 优先, 其次 Edge)"""
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    la = os.environ.get("LOCALAPPDATA", os.path.expanduser(r"~\AppData\Local"))
    candidates = [
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(la, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(la, "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _screen_left_half():
    """返回窗口尺寸与位置, 使软件窗口默认占主显示器左半边(全高, 减少上下翻):
    (width, height, x, y); 获取失败时回退默认 1180x840 居中(位置 None)
    """
    try:
        if os.name == "nt":
            import ctypes
            u = ctypes.windll.user32
            sw = u.GetSystemMetrics(48)   # SM_CXWORKAREA 工作区宽(排除任务栏)
            sh = u.GetSystemMetrics(49)   # SM_CYWORKAREA 工作区高
            if sw >= 800 and sh >= 500:   # 下限保护, 异常小值(无头/受限会话)回退默认
                return sw // 2, sh, 0, 0
    except Exception:  # noqa: BLE001
        pass
    return 1180, 840, None, None


def open_browser(url):
    """优先 Chromium --app 独立窗口(无地址栏, 体验接近原生软件); 失败回退系统默认浏览器"""
    browser = _find_browser()
    if browser:
        try:
            w, h, x, y = _screen_left_half()
            args = [browser, "--app=%s" % url, "--window-size=%d,%d" % (w, h)]
            if x is not None:
                args.append("--window-position=%d,%d" % (x, y))
            subprocess.Popen(args, close_fds=True)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass


def idle_watchdog(server, timeout=IDLE_EXIT_SECONDS):
    """长时间无请求自动退出, 避免后台残留进程"""
    while True:
        time.sleep(20)
        if time.time() - server.last_request_time > timeout:
            os._exit(0)


def main():
    # 单实例接管: 若 8765 已有实例在跑 → 旧版(<本版)请其退出后本实例接管; 同版/更新版则直接复用其窗口
    #   设 OC_NO_TAKEOVER=1 可跳过此检查(配合 OC_PORT 另起一个实例做测试, 不影响正在用的窗口)
    if not os.environ.get("OC_NO_TAKEOVER"):
        peer = _peer_info()
        if peer is not None:
            if peer == 0 or peer < APP_VERSION:
                _ask_shutdown()
                for _ in range(10):            # 最多等 ~2s 让旧实例退出释放端口
                    time.sleep(0.2)
                    if _peer_info() is None:
                        break
            else:
                open_browser("http://127.0.0.1:8765/")
                return

    port = find_free_port()
    url = "http://127.0.0.1:%d/" % port
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.last_request_time = time.time()

    # v51.00: 启动不再自动备份 —— 只有真正改动数据时才留快照(各写库入口的 fund_auto_backup),
    # 否则每开一次软件就多一份「启动」快照, 白占轮转位、把真正改过什么的那几份挤出去
    try:
        if data_dir_risky():
            print("⚠ 数据目录在软件目录内(%s) — 更新软件会删除数据, 建议在「⚙ 数据位置」里迁到软件目录之外"
                  % os.path.dirname(FUND_DB_PATH))
        _miss_years = calendar_missing_years()
        if _miss_years:
            print("⚠ 交易日历还没录入 %s 的放假安排 — 节假日前后的「平今/平昨」会退回「只跳周末」, 手续费可能算错"
                  % "、".join("%d 年" % y for y in _miss_years))
    except Exception:  # noqa: BLE001
        pass

    # 空闲自动退出(用户关闭窗口后自动回收进程)
    threading.Thread(target=idle_watchdog, args=(server,), daemon=True).start()

    # v52.5: 启动后台云同步（延迟 8 秒，别跟首屏抢；之后每小时一轮）
    #   未配置 cloud_config.json / OC_NO_CLOUD_SYNC=1 时线程直接退出
    def _cloud_loop():
        if os.environ.get("OC_NO_CLOUD_SYNC") == "1":
            return
        time.sleep(8)
        while True:
            try:
                if _cloud_cfg():
                    r = cloud_sync_now(log=lambda m: print("%s %s" % (
                        datetime.now().strftime("%H:%M:%S"), m)))
                    if not r.get("ok") and r.get("skipped") != "not_configured":
                        print("⚠ 云同步未完成: %s" % str(r.get("tables") or r)[:160])
            except Exception as e:  # noqa: BLE001
                print("⚠ 云同步异常: %s" % str(e)[:160])
            time.sleep(3600)

    threading.Thread(target=_cloud_loop, daemon=True).start()
    # 延迟打开浏览器, 确保服务先就绪
    threading.Timer(0.4, open_browser, args=(url,)).start()

    if getattr(sys, "frozen", False):
        import ctypes
        try:
            ctypes.windll.kernel32.SetConsoleTitleW("期货开仓计算器 - 端口 %d" % port)
        except Exception:  # noqa: BLE001
            pass

    print("服务已启动: %s  (窗口关闭后 %d 分钟无操作自动退出)" % (url, IDLE_EXIT_SECONDS // 60))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# ===========================================================================
# 前端界面 (内嵌 HTML)
# ===========================================================================
HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>期货开仓计算器</title>
<link rel="icon" type="image/x-icon" href="/favicon.ico?v=50.40">
<script src="/chart.min.js"></script>
<style>
:root{
  /* 护眼暗色(夜间): 低蓝光墨绿黑, 减少刺激 */
  --bg:#0e1612; --panel:#152019; --panel2:#1b2920; --border:rgba(150,205,175,.13);
  --text:#e2efe6; --sub:#93a898; --accent:#4cd493; --accent2:#93e6b8;
  --good:#2ecc8f; --bad:#ff6b6b; --warn:#ffb86b; --gold:#f5c76b;
  --modal-mask:rgba(8,14,10,.62);
  --shadow:0 18px 50px rgba(0,0,0,.45);
  --glow1:rgba(90,190,150,.14);   /* 背景右上光晕(护眼绿) */
  --glow2:rgba(130,210,170,.08);  /* 背景左下光晕 */
  --chart-grid:rgba(150,205,175,.12); --chart-tick:#9db3a2;  /* 图表网格/刻度 */
  --chart-stroke:rgba(11,16,32,.85); --chart-label:#d9e6dc;    /* 数值标签描边/填充 */
  /* ===== 字号档位变量 (默认=中) =====
     切换: <body class="fz-sm|fz-md|fz-lg">, 覆盖整组变量即整体放大/缩小 */
  --fz-th:14px;      /* 表格表头 */
  --fz-td:15px;      /* 表格正文(资金曲线 .tbl td) */
  --fz-td2:14.5px;   /* 交易记录 td */
  --fz-tag:13.5px;   /* 标签 */
  --fz-btn:13.5px;   /* 小按钮 xs/ghost */
  --fz-btn2:14.5px;  /* 中按钮 sm */
  --fz-h2:16.5px;    /* 卡片标题 */
  --fz-seg:15px;     /* seg 切换按钮 */
  --fz-chk:14.5px;   /* 复选框 */
  --fz-tip:14px;     /* 提示 */
  --fz-icon:17px;    /* 行内 ✎🗑 图标 */
  --fz-opf:14px;     /* 筛选行 */
  --fz-lbl:13.5px;   /* 表单标签 */
  --fz-input:15px;   /* 输入框/下拉 */
  --fz-micro:12px;   /* 极小说明(mode small/ladder-note 等) */
  --fz-small:12.5px; /* 次级说明(bignum .s/unit .u 等) */
  --fz-mid:13px;     /* 常规小字(quote qname/bignum .t 等) */
  --fz-fml:12px;     /* 预算公式行 */
  --fz-legend:13px;  /* 图表图例 */
  --fz-chart:13px;    /* Chart.js 刻度字号(实时读取) */
  --fz-chart2:14px;   /* Chart.js 数值标签 */
  /* 分页面「开仓测算结果」专用(v50.48): 侧栏窄, 通用变量偏小 → 这一组整体放大一档 */
  --fz-calc-k:13px;   /* 测算卡标签(通用 micro=12) */
  --fz-calc-v:17px;   /* 测算卡数值(通用 td2=14.5) */
  --fz-rungq:24px;    /* 阶梯止盈价格(原写死 20) */
  --fz-lbh:14.5px;    /* 阶梯止盈标题(原写死 13) */
  --fz-stat:22px;     /* 交易统计卡片大数字(v50.53) */
  --fz-dt-n:15px;     /* 双买止盈表: 目标倍数 N(v50.64) */
  --fz-dt-px:23px;    /* 双买止盈表: 目标价大数字 */
  /* v50.66: Call / Put 身份色 —— 计算器两腿、结果手数卡、止盈目标表、交易记录止盈表共用一套
     口径与「做多红 / 做空青」一致: Call(看涨)红, Put(看跌)青 */
  --cp-call:#ff8484; --cp-put:#46d6ea;
  --cp-call-bg:rgba(255,132,132,.13); --cp-put-bg:rgba(70,214,234,.13);
  --cp-call-bg2:rgba(255,132,132,.045); --cp-put-bg2:rgba(70,214,234,.045);
  --cp-call-line:rgba(255,132,132,.42); --cp-put-line:rgba(70,214,234,.42);
}
body.fz-sm{
  --fz-th:12.5px; --fz-td:13.5px; --fz-td2:13px; --fz-tag:12px;
  --fz-btn:12px; --fz-btn2:13px; --fz-h2:15px; --fz-seg:13.5px;
  --fz-chk:13px; --fz-tip:12.5px; --fz-icon:15px; --fz-opf:12.5px;
  --fz-lbl:12.5px; --fz-input:13.5px;
  --fz-micro:11px; --fz-small:11.5px; --fz-mid:12px; --fz-fml:11px;
  --fz-legend:11.5px; --fz-chart:11.5px; --fz-chart2:12.5px;
  --fz-calc-k:12px; --fz-calc-v:15.5px; --fz-rungq:21px; --fz-lbh:13.5px;
  --fz-stat:20px; --fz-dt-n:14px; --fz-dt-px:20px;
}
body.fz-lg{
  --fz-th:15.5px; --fz-td:17px; --fz-td2:16px; --fz-tag:15px;
  --fz-btn:15px; --fz-btn2:16.5px; --fz-h2:18.5px; --fz-seg:17px;
  --fz-chk:16px; --fz-tip:15.5px; --fz-icon:19px; --fz-opf:15.5px;
  --fz-lbl:15px; --fz-input:17px;
  --fz-micro:13.5px; --fz-small:14px; --fz-mid:14.5px; --fz-fml:13.5px;
  --fz-legend:14.5px; --fz-chart:15px; --fz-chart2:16px;
  --fz-calc-k:14.5px; --fz-calc-v:19px; --fz-rungq:27px; --fz-lbh:16.5px;
  --fz-stat:25px; --fz-dt-n:17px; --fz-dt-px:27px;
}
[data-theme="light"]{
  /* 护眼浅色(白天): 豆绿底 + 米绿卡片(明显非纯白) */
  --bg:#e6efe0; --panel:#f0f6e9; --panel2:#dde8d3; --border:#c9d8c0;
  --text:#2c3a2e; --sub:#5f7663; --accent:#18a163; --accent2:#0f9e6e;
  --good:#16a06b; --bad:#e05252; --warn:#d98a1f; --gold:#b8860b;
  --modal-mask:rgba(60,80,60,.28);
  --shadow:0 18px 44px rgba(50,90,60,.10);
  --glow1:rgba(120,190,130,.18);  /* 背景右上光晕(柔和绿) */
  --glow2:rgba(170,215,160,.16);  /* 背景左下光晕 */
  --chart-grid:rgba(90,130,100,.14); --chart-tick:#54685a;  /* 图表网格/刻度(浅底深字) */
  --chart-stroke:rgba(50,80,58,.65); --chart-label:#ffffff;   /* 数值标签: 深绿描边+白字(浅色柱顶) */
  /* v50.66: Call / Put 身份色(浅色主题用深一档, 否则浅底上发飘看不清) */
  --cp-call:#d64545; --cp-put:#0e7c93;
  --cp-call-bg:rgba(214,69,69,.11); --cp-put-bg:rgba(14,124,147,.11);
  --cp-call-bg2:rgba(214,69,69,.05); --cp-put-bg2:rgba(14,124,147,.05);
  --cp-call-line:rgba(214,69,69,.4); --cp-put-line:rgba(14,124,147,.4);
}
*{box-sizing:border-box;margin:0;padding:0}
body{
  font-family:"Segoe UI","Microsoft YaHei",system-ui,sans-serif;
  background:var(--bg);color:var(--text);min-height:100vh;
  transition:background .35s,color .35s;
  background-image:
    radial-gradient(900px 420px at 85% -10%, var(--glow1), transparent 60%),
    radial-gradient(700px 380px at -10% 30%, var(--glow2), transparent 55%);
}
.wrap{max-width:1100px;margin-left:0;margin-right:auto;padding:28px 20px 60px}

/* 顶部 */
header{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:26px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:14px}
/* 顶部字号切换(置顶左侧, 小/中/大) */
.fzseg{display:flex;gap:2px;background:var(--panel);border:1px solid var(--border);
  border-radius:12px;padding:3px;flex:none;align-self:center}
.fzseg button{padding:6px 11px;border-radius:8px;cursor:pointer;border:0;
  background:transparent;color:var(--sub);font-weight:600;font-size:var(--fz-mid);
  line-height:1;transition:all .2s}
.fzseg button.active{background:linear-gradient(135deg,#3ecf8f,#28b470);color:#fff}
.fzseg button:not(.active):hover{background:var(--panel2);color:var(--text)}
.logo{width:46px;height:46px;border-radius:14px;flex:none;
  background:#0E1620;
  display:flex;align-items:center;justify-content:center;
  box-shadow:0 8px 24px rgba(10,18,28,.5)}
.logo svg{width:34px;height:34px;display:block}
.brand h1{font-size:21px;letter-spacing:.5px}
.brand p{font-size:var(--fz-mid);color:var(--sub);margin-top:2px}
.topbtns{display:flex;align-items:center;gap:10px}
.iconbtn{width:38px;height:38px;border-radius:11px;border:1px solid var(--border);
  background:var(--panel);color:var(--text);cursor:pointer;font-size:16px;
  transition:transform .2s,background .2s;display:flex;align-items:center;justify-content:center}
.iconbtn:hover{transform:translateY(-2px);background:var(--panel2)}
.iconbtn.pinned{background:linear-gradient(135deg,#f5b942,#d98a1f);color:#fff;border-color:transparent;
  box-shadow:0 6px 16px rgba(217,138,31,.4)}

/* 模式切换 (v50.61: 三个模式排一行; v50.62: 文字放大但仍保持一行) */
.modes{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:6px;background:var(--panel);
  border:1px solid var(--border);border-radius:14px;padding:5px;margin-bottom:22px}
/* v51.06: 加仓计算面板 */
.addon-big{display:flex;align-items:baseline;gap:8px;margin:16px 0 8px;flex-wrap:wrap}
.addon-big .ab-l,.addon-big .ab-u{font-size:13px;color:var(--sub)}
.addon-big .ab-v{font-size:32px;font-weight:800;color:var(--accent);letter-spacing:.5px;line-height:1.1}
.addon-opts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:16px}
.addon-opt{border:1px solid var(--border);border-radius:12px;padding:10px 12px;background:var(--panel2)}
.addon-opt.on{border-color:var(--accent);box-shadow:0 0 0 2px rgba(76,212,147,.16)}
.addon-opt .ao-name{font-size:12.5px;color:var(--text);font-weight:600}
.addon-opt .ao-pct{font-size:11px;color:var(--sub);margin-top:2px}
.addon-opt .ao-amt{font-size:19px;font-weight:700;margin-top:6px;color:var(--text)}
.addon-opt.on .ao-amt{color:var(--accent)}
.mode{padding:11px 8px;text-align:center;border-radius:10px;cursor:pointer;font-weight:600;
  color:var(--sub);transition:all .28s;user-select:none;font-size:15.5px;position:relative;
  line-height:1.3;min-width:0}
.mode small{display:block;font-weight:400;font-size:11.5px;margin-top:2px;opacity:.75;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mode.active{background:linear-gradient(135deg,#a78bfa,#7c3aed);color:#fff;
  box-shadow:0 8px 20px rgba(139,92,246,.4)}
.mode.active small{opacity:.9}
.mode:not(.active):hover{background:var(--panel2);color:var(--text)}

/* 主体布局 */
.grid{display:grid;grid-template-columns:400px 1fr;gap:22px;align-items:start}
@media(max-width:900px){.grid{grid-template-columns:1fr}}

.card{background:var(--panel);border:1px solid var(--border);border-radius:20px;
  padding:22px;box-shadow:var(--shadow)}
.card h2{font-size:var(--fz-h2);color:var(--sub);font-weight:600;letter-spacing:1px;
  margin-bottom:16px;display:flex;align-items:center;gap:8px}
.card h2 .dot{width:8px;height:8px;border-radius:50%;background:var(--accent);display:inline-block}

label{display:block;font-size:var(--fz-lbl);color:var(--sub);margin:14px 0 6px}
input,select{width:100%;padding:11px 13px;border-radius:11px;border:1px solid var(--border);
  background:var(--panel2);color:var(--text);font-size:var(--fz-input);outline:none;
  transition:border .2s,box-shadow .2s;font-family:inherit}
input:focus,select:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(62,207,143,.18)}
input::placeholder{color:var(--sub);opacity:.55}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:stretch}
.row2>div{display:flex;flex-direction:column}
.row2>div .unit-suffix{margin-top:auto}
.unit-suffix{position:relative}
.unit-suffix input{padding-right:44px}
.unit-suffix .u{position:absolute;right:12px;top:50%;transform:translateY(-50%);
  color:var(--sub);font-size:12px;pointer-events:none}
select{cursor:pointer;appearance:none;
  background-image:linear-gradient(45deg,transparent 50%,var(--sub) 50%),linear-gradient(135deg,var(--sub) 50%,transparent 50%);
  background-position:calc(100% - 18px) 50%,calc(100% - 13px) 50%;
  background-size:5px 5px;background-repeat:no-repeat}

/* 持仓方向 双按钮(与标题同行, 做多红 / 做空青) */
.dirrow{display:flex;align-items:center;gap:14px;margin:16px 0 2px}
.dirrow .dirlabel{font-size:12.5px;color:var(--sub);flex:none}
.dseg{flex:1;display:flex;gap:4px;background:var(--panel);border:1px solid var(--border);
  padding:3px;border-radius:11px}
.dseg button{flex:1;border:0;background:transparent;padding:7px 0;border-radius:8px;cursor:pointer;
  font-size:13.5px;font-weight:700;color:var(--sub);transition:background .15s,color .15s}
.dseg button:hover{color:var(--text)}
.dseg button[data-dir="long"].active{background:rgba(255,91,91,.16);color:#ff6b6b}
.dseg button[data-dir="short"].active{background:rgba(70,214,234,.15);color:#46d6ea}
/* v53.1: 期权卖方用的是 data-dir="call/put"（做空·卖看涨 / 做多·卖看跌）——
   上面那两条只认 long/short，选中了完全没样式 */
/* ⚠ v53.2: 卖方是反的 —— 卖看涨 = 做空(青)，卖看跌 = 做多(红)。
   跟买方「买 call 红 / 买 put 青」正好相反，别再按 C/P 配色 */
.dseg button[data-dir="call"].active{background:rgba(70,214,234,.15);color:#46d6ea;box-shadow:inset 0 0 0 1px rgba(70,214,234,.45)}
.dseg button[data-dir="put"].active{background:rgba(255,91,91,.16);color:#ff6b6b;box-shadow:inset 0 0 0 1px rgba(255,107,107,.45)}
[data-theme="light"] .dseg button[data-dir="long"].active{background:rgba(224,82,82,.14);color:#e05252}
[data-theme="light"] .dseg button[data-dir="short"].active{background:rgba(14,159,200,.13);color:#0e9fc8}

/* v53.9: 弹窗里的开仓状态独占一整行 —— 放两列里三个按钮会把弹窗撑破（出现横向滚动条） */
#tmOpenStateWrap{grid-column:1 / -1}
#tmOpenStateWrap #tmOpenState{width:100%}
#tmOpenStateWrap #tmOpenState .pick-opt{flex:1;text-align:center}
/* v51.08: 开仓状态分段 —— 选中给紫色底
   ⚠ 之前只定义了 [data-dir] 两个方向色的 .active, 这个分段压根没有选中样式, 选没选看不出来 */
/* v53.9: 三个状态挤一行 —— 文案收短 + 强制不换行（否则「移动止损触发后开仓」会折成两行） */
#openStateSegO button{white-space:nowrap;padding:7px 2px;font-size:12.5px}
#openStateSegO button.active{background:linear-gradient(135deg,#a78bfa,#7c3aed);color:#fff;
  box-shadow:0 4px 12px rgba(124,58,237,.32)}
#openStateSegO button.active:hover{color:#fff}
/* 弹窗里的同一个选项也用紫色, 两处保持一个视觉(原本是 .seg.pick 的绿色) */
#tmOpenState .pick-opt.active,
#tmOpenState .pick-opt.active:hover{background:linear-gradient(135deg,#a78bfa,#7c3aed);color:#fff}

/* 结果区 */
.results{display:flex;flex-direction:column;gap:16px}
.budgetbar{display:flex;align-items:baseline;justify-content:space-between;
  background:var(--panel2);border:1px solid var(--border);border-radius:14px;padding:14px 18px}
.budgetbar .k{font-size:12.5px;color:var(--sub)}
.budgetbar .k .fml{display:block;margin-top:3px;font-size:11px;color:var(--accent);font-weight:600;letter-spacing:.2px}
.budgetbar .v{font-size:24px;font-weight:700;color:var(--accent2)}
.budgetbar .v small{font-size:12px;color:var(--sub);font-weight:400;margin-left:4px}

.hud{display:grid;grid-template-columns:1.2fr 1fr;gap:16px}
.bignum{background:var(--panel2);border:1px solid var(--border);border-radius:18px;
  padding:20px;text-align:center;position:relative;overflow:hidden}
.bignum::before{content:"";position:absolute;inset:0;
  background:radial-gradient(160px 90px at 50% -10%,rgba(62,207,143,.22),transparent 70%)}
.bignum .t{font-size:12px;color:var(--sub);position:relative}
.bignum .n{font-size:46px;font-weight:800;position:relative;line-height:1.15;
  background:linear-gradient(135deg,#fff,#b9ccff);-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
[data-theme="light"] .bignum .n{background:linear-gradient(135deg,#1e5f3c,#18a163);-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
.bignum .s{font-size:11px;color:var(--sub);position:relative}

.badge{display:inline-flex;align-items:center;gap:8px;padding:12px 22px;border-radius:14px;
  font-size:17px;font-weight:700;letter-spacing:1px}
.badge .ico{font-size:20px}
.badge.good{background:rgba(46,204,143,.14);color:var(--good);border:1px solid rgba(46,204,143,.35)}
.badge.bad{background:rgba(255,107,107,.13);color:var(--bad);border:1px solid rgba(255,107,107,.35)}
.ratio-strip{display:flex;align-items:center;justify-content:space-between;gap:14px;
  background:var(--panel2);border:1px solid var(--border);border-radius:16px;padding:16px 20px;flex-wrap:wrap}
.ratio-strip .l{font-size:12.5px;color:var(--sub)}
.ratio-strip .r{font-size:32px;font-weight:800}
.ratio-strip .r small{font-size:12px;color:var(--sub);font-weight:400}

/* 明细表格 */
.details{background:var(--panel2);border:1px solid var(--border);border-radius:16px;overflow:hidden}
.details .drow{display:flex;justify-content:space-between;padding:11px 18px;font-size:13.5px;
  border-bottom:1px dashed var(--border)}
.details .drow:last-child{border-bottom:none}
.details .k{color:var(--sub)}
.details .v{font-weight:600}
.details .v.good{color:var(--good)} .details .v.bad{color:var(--bad)} .details .v.warn{color:var(--warn)} .details .v.gold{color:var(--gold)}
/* 两列明细(测算结果): 每格上下两行(标签在上/数值在下), 8 项从 8 行压到 4 行 */
.details.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));overflow:visible}
.details.grid2 .dcell{padding:9px 16px;border-bottom:1px dashed var(--border);min-width:0}
.details.grid2 .dcell:nth-child(odd){border-right:1px dashed var(--border)}
.details.grid2 .dcell:nth-last-child(-n+2){border-bottom:none}
.details.grid2 .k{display:block;font-size:11.5px;line-height:1.35;margin-bottom:3px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.details.grid2 .v{display:block;font-size:14.5px;font-variant-numeric:tabular-nums;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
/* 窄屏(单列布局/小窗口)退回一行一项, 免得数字被截断 */
@media(max-width:560px){
  .details.grid2{grid-template-columns:1fr}
  .details.grid2 .dcell{border-right:none!important}
  .details.grid2 .dcell:nth-last-child(-n+2){border-bottom:1px dashed var(--border)}
  .details.grid2 .dcell:last-child{border-bottom:none}
  .details.grid2 .k{white-space:normal}
}

/* 阶梯止盈 (期货, 独立方块) */
.ladder-block{border:1px solid var(--border);border-radius:16px;padding:14px 16px;
  background:linear-gradient(135deg,rgba(62,207,143,.07),transparent 60%)}
.ladder-hd{display:flex;align-items:baseline;justify-content:space-between;gap:10px;
  flex-wrap:wrap;margin-bottom:10px}
.ladder-hd .lb{font-size:13px;font-weight:700;letter-spacing:.4px}
.ladder-hd .ladder-sub{font-size:11.5px;color:var(--sub);font-weight:400;margin-left:4px}
.ladder-hd .ladder-note{font-size:11px;color:var(--sub)}
.ladder-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
@media(max-width:680px){.ladder-grid{grid-template-columns:repeat(2,1fr)}}
.rung{background:var(--panel2);border:1px solid var(--border);border-radius:12px;
  padding:10px 12px;display:flex;flex-direction:column;gap:2px;min-width:0}
.rung .rt{display:flex;align-items:center;justify-content:space-between;font-size:11px;color:var(--sub)}
.rung .rt b{font-size:12.5px;color:var(--text)}
.rung .rt .ad{font-size:13px}
.rung .rq{font-size:20px;font-weight:800;font-variant-numeric:tabular-nums;
  line-height:1.25;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rung .rq.long{color:#ff6b6b}
.rung .rq.short{color:#46d6ea}
[data-theme="light"] .rung .rq.long{color:#e05252}
[data-theme="light"] .rung .rq.short{color:#0e9fc8}
/* 平仓状态 tag 浅色主题(保证浅底可读): 未平仓=深绿 / 部分=深橙 / 已平仓=灰 */
[data-theme="light"] .tag.closed{background:rgba(110,120,115,.13);color:#5d6b63}
[data-theme="light"] .tag.partial{background:rgba(217,138,31,.15);color:#b8720f}
[data-theme="light"] .tag.unclosed{background:rgba(22,160,107,.15);color:#16a06b}
.rung .rp{font-size:10.5px;color:var(--sub)}
.rung .rp b{color:var(--bad);font-weight:600}

/* 最近方案 (期货, 最多3组) */
/* 期权双买(v50.59): 两列参数行 + 三列表单(行权价/delta/每手权利金) */
.dual-row{display:grid;grid-template-columns:1fr 1fr;gap:10px;align-items:end}
.dual-leg{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:4px}
.dual-leg>div{display:flex;flex-direction:column;gap:3px;min-width:0}
.dual-leg .k{font-size:var(--fz-micro);color:var(--sub)}
.dual-leg .k .u{opacity:.72;font-weight:400;margin-left:3px}
.dual-leg input{margin:0}
.dual-leg-hint{font-size:var(--fz-micro);color:var(--sub);opacity:.85;margin:0 0 8px}

/* ===== v50.66: Call / Put 用「颜色 + 标签」把两腿分开 =====
   Call(看涨)=红, Put(看跌)=青, 跟做多/做空一个口径; 三处共用:
   ① 计算器开仓参数的两腿卡片 ② 测算结果的手数卡 ③ 止盈目标价位表的两列 */
.cp-badge{display:inline-block;font-size:var(--fz-micro);font-weight:800;letter-spacing:.6px;
  padding:2px 9px;border-radius:6px;line-height:1.5}
.cp-badge.call{background:var(--cp-call-bg);color:var(--cp-call)}
.cp-badge.put{background:var(--cp-put-bg);color:var(--cp-put)}
/* 两腿参数卡片: 左侧色条 + 同色描边/浅底, 一眼分得开 */
.leg-card{position:relative;border:1px solid var(--border);border-radius:12px;
  padding:11px 13px 9px 16px;margin-bottom:10px}
.leg-card.call{border-color:var(--cp-call-line);background:var(--cp-call-bg2)}
.leg-card.put{border-color:var(--cp-put-line);background:var(--cp-put-bg2)}
.leg-card::before{content:'';position:absolute;left:0;top:11px;bottom:11px;width:3px;border-radius:0 3px 3px 0}
.leg-card.call::before{background:var(--cp-call)}
.leg-card.put::before{background:var(--cp-put)}
.leg-card .leg-hd{display:flex;align-items:center;gap:8px;margin-bottom:9px;flex-wrap:wrap}
.leg-card .leg-name{font-size:var(--fz-lbl);font-weight:600;color:var(--text)}
.leg-card .leg-sub{font-size:var(--fz-small);color:var(--sub);font-weight:400}
.leg-card .dual-leg{margin-bottom:0}
.leg-card .dual-leg-hint{margin:8px 0 0}
/* 测算结果的两张手数卡: 边框 + 数字都跟腿走色 */
.bignum.cp-call{border-color:var(--cp-call-line)}
.bignum.cp-put{border-color:var(--cp-put-line)}
.bignum.cp-call::before{background:radial-gradient(160px 90px at 50% -10%,var(--cp-call-bg),transparent 70%)}
.bignum.cp-put::before{background:radial-gradient(160px 90px at 50% -10%,var(--cp-put-bg),transparent 70%)}
.bignum.cp-call .t{color:var(--cp-call);font-weight:700}
.bignum.cp-put .t{color:var(--cp-put);font-weight:700}
.bignum.cp-call .n{background:none;-webkit-text-fill-color:var(--cp-call);color:var(--cp-call)}
.bignum.cp-put .n{background:none;-webkit-text-fill-color:var(--cp-put);color:var(--cp-put)}

/* ===== 期权双买「止盈目标价位」(v50.64) =====
   原来是一张裸表, 目标价和别的明细一个字号 → 用户反馈「不明显」。
   改成: 独立卡片 + 大号配色价格 + N 倍胶囊, 目的是一眼看到「涨到多少该平腿」 */
.dt-head{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin:0 0 9px}
.dt-head .dt-ico{font-size:var(--fz-mid);line-height:1}
.dt-head .dt-title{font-size:var(--fz-lbl);font-weight:700;color:var(--text);letter-spacing:.3px}
.dt-head .dt-title small{font-weight:400;color:var(--sub);font-size:var(--fz-small);margin-left:7px}
.dt-head .dt-sum{margin-left:auto;font-size:var(--fz-small);color:var(--sub);background:var(--panel2);
  border:1px solid var(--border);border-radius:999px;padding:4px 12px;white-space:nowrap}
.dt-head .dt-sum b{color:var(--gold);font-weight:700}
.dual-target-tbl{width:100%;border-collapse:separate;border-spacing:0;font-size:var(--fz-td);
  background:var(--panel2);border:1px solid var(--border);border-radius:12px;overflow:hidden}
.dual-target-tbl th{text-align:right;font-weight:600;color:var(--sub);font-size:var(--fz-micro);
  padding:9px 13px;background:rgba(255,255,255,.035);border-bottom:1px solid var(--border);white-space:nowrap}
.dual-target-tbl th:first-child{text-align:left}
.dual-target-tbl td{text-align:right;padding:11px 13px;border-top:1px dashed var(--border);
  font-variant-numeric:tabular-nums;vertical-align:middle}
.dual-target-tbl tbody tr:first-child td{border-top:0}
.dual-target-tbl td:first-child{text-align:left;color:var(--sub);white-space:nowrap}
.dual-target-tbl .big{font-weight:700;color:var(--text)}
.dual-target-tbl .dt-n b{display:inline-block;min-width:32px;padding:2px 9px;border-radius:999px;
  background:rgba(165,138,224,.2);color:#a58ae0;font-size:var(--fz-dt-n);font-weight:800;text-align:center}
.dual-target-tbl .dt-n .dt-val{display:block;font-size:var(--fz-small);color:var(--sub);margin-top:5px}
.dual-target-tbl .dt-px{display:inline-block;font-size:var(--fz-dt-px);font-weight:800;letter-spacing:.2px;
  font-variant-numeric:tabular-nums;line-height:1.12}
.dual-target-tbl .big.call .dt-px{color:var(--cp-call)}
.dual-target-tbl .big.put .dt-px{color:var(--cp-put)}
.dual-target-tbl .dt-mult{font-size:var(--fz-small);color:var(--sub);font-weight:400;margin-left:6px}
.dual-target-tbl .dt-per{display:block;font-size:var(--fz-small);color:var(--sub);font-weight:400;margin-top:4px}
[data-theme="light"] .dual-target-tbl{background:#eef4e8}
[data-theme="light"] .dual-target-tbl th{background:rgba(60,90,60,.05)}
[data-theme="light"] .dual-target-tbl .dt-n b{background:rgba(122,86,190,.16);color:#6b46b8}
/* ⚠ v50.66: 两列的身份色规则必须放在上面那条 [data-theme=light] th 规则**之后**
   (选择器权重相同, 靠源码顺序取胜), 否则浅色主题下表头底纹会被覆盖掉 */
.dual-target-tbl th.cp-call{color:var(--cp-call);background:var(--cp-call-bg);font-weight:700}
.dual-target-tbl th.cp-put{color:var(--cp-put);background:var(--cp-put-bg);font-weight:700}
.dual-target-tbl td.cp-call{background:var(--cp-call-bg2)}
.dual-target-tbl td.cp-put{background:var(--cp-put-bg2)}
/* v50.84: 单腿(期权买方)止盈表多两列数值 —— 表格里没有 .details .v 那套颜色类, 补上 */
.dual-target-tbl.opt-tbl th,.dual-target-tbl.opt-tbl td{padding:10px 7px;white-space:nowrap}
.dual-target-tbl.opt-tbl th{font-size:var(--fz-micro)}
.dual-target-tbl.opt-tbl .dt-n b{min-width:0;padding:2px 7px}
/* v50.97: 组合价止盈表 —— 「组合价」是这一块的重点数字(金色), 浮盈仍走 pos/neg(红涨绿跌) */
.dual-target-tbl.combo-tbl{margin-top:4px}
.dual-target-tbl.combo-tbl th,.dual-target-tbl.combo-tbl td{padding:10px 9px;white-space:nowrap}
/* 目标列(td.dt-n 里是「2×」+ 合计)只占够用的宽度, 其余三列平分剩余 */
.dual-target-tbl.combo-tbl th:first-child,.dual-target-tbl.combo-tbl td:first-child{width:1%;white-space:nowrap}
.dual-target-tbl.combo-tbl th.combo-px{color:var(--gold);background:rgba(240,196,90,.08);font-weight:700}
/* 组合价那一列的值(金色, 与 Call 红 / Put 青区分开) */
.dual-target-tbl td.combo .dt-px{color:var(--gold);font-weight:800}
[data-theme="light"] .dual-target-tbl.combo-tbl th.combo-px{background:rgba(200,150,30,.1)}
.dual-target-tbl td.gold{color:var(--gold);font-weight:700}
/* v50.91: 浮盈列统一「红涨绿跌」—— 跟主表 pos/neg 同一套(bad=红 / good=绿),
   ⚠ 别用 good/bad 这两个语义色, 那是「好消息=绿」的西方习惯, 在这个软件里会反色 */
.dual-target-tbl td.pos{color:var(--bad);font-weight:700}
.dual-target-tbl td.neg{color:var(--good);font-weight:700}
/* v50.85: 单腿止盈表的「合约小标题」行(一个批次里可能同时持有多个合约) */
.dual-target-tbl tr.tp-sep td{background:rgba(122,86,190,.09);color:var(--sub);font-size:var(--fz-small);
  text-align:left;font-weight:600;padding:7px 13px}
[data-theme="light"] .dual-target-tbl tr.tp-sep td{background:rgba(60,90,60,.06)}
/* 期权买方的「加入记录」一行 */
/* v50.95: 计算器结果区的「手续费」条 —— 三个模式共用一套 markup(.fee-strip), 别各写一种
   ⚠ 手续费金额带两位小数(¥0.65/手这种), 不能用 fmtMoney(它取整到元) */
.fee-strip{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin-top:12px;
  background:var(--panel2);border:1px solid var(--border);border-radius:12px;padding:9px 14px;
  font-size:var(--fz-lbl);line-height:1.7}
.fee-strip.warn{border-color:rgba(240,180,60,.45)}
.fee-strip .fs-hd{display:flex;align-items:center;gap:7px;font-weight:700;color:var(--text);white-space:nowrap}
.fee-strip .fs-hd small{font-weight:400;color:var(--sub);font-size:var(--fz-micro);margin-left:1px}
.fee-strip .fs-item{color:var(--sub);white-space:nowrap}
.fee-strip .fs-item b{color:var(--text);font-weight:700;font-variant-numeric:tabular-nums}
.fee-strip .fs-item em{font-style:normal;color:var(--sub);font-size:var(--fz-micro);margin-left:6px;opacity:.9}
.fee-strip .fs-item.today b{color:var(--gold)}
.fee-strip .fs-dot{color:var(--sub);opacity:.45}
/* 含费口径单独占一行并右对齐 —— 跟着明细挤在一行时, 换行后会跑到左边, 看着乱 */
.fee-strip .fs-net{flex-basis:100%;text-align:right;margin-top:3px;padding-top:6px;
  border-top:1px dashed var(--border);color:var(--sub);font-size:var(--fz-small)}
.fee-strip .fs-net b{color:var(--text);font-weight:700;font-variant-numeric:tabular-nums}
.fee-strip .fs-net b.pos{color:var(--bad)}
.fee-strip .fs-net b.neg{color:var(--good)}
.fee-strip .fs-net b.gold{color:var(--gold)}

.opt-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:14px}
.plans-empty{font-size:12px;color:var(--sub);background:var(--panel2);border:1px dashed var(--border);
  border-radius:10px;padding:10px 14px;line-height:1.6}
.plans-item{display:flex;align-items:center;gap:12px;background:var(--panel2);
  border:1px solid var(--border);border-radius:12px;padding:9px 14px;cursor:pointer;
  transition:border-color .15s,transform .15s}
.plans-item:hover{border-color:var(--accent);transform:translateY(-1px)}
.plans-item .nm{font-weight:600;font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.plans-item .nm .d{font-weight:800;margin:0 2px}
.plans-item .nm .d.long{color:#ff6b6b}
.plans-item .nm .d.short{color:#46d6ea}
[data-theme="light"] .plans-item .nm .d.long{color:#e05252}
[data-theme="light"] .plans-item .nm .d.short{color:#0e9fc8}
.plans-item .meta{font-size:11px;color:var(--sub);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* 删除按钮(v50.58): 放在「调出」左边, 单独占位, 点击不会触发调出 */
.plans-item .del{margin-left:auto;flex:none;width:22px;height:22px;display:flex;align-items:center;
  justify-content:center;border-radius:7px;color:var(--sub);font-size:15px;line-height:1;
  border:1px solid transparent;transition:color .15s,background .15s,border-color .15s}
.plans-item .del:hover{color:#ff6b6b;background:rgba(255,107,107,.14);border-color:rgba(255,107,107,.35)}
.plans-item .del:active{transform:scale(.94)}
.plans-item .go{margin-left:8px;flex:none;font-size:12px;font-weight:600;color:var(--accent);
  background:rgba(62,207,143,.1);border:1px solid rgba(62,207,143,.35);border-radius:8px;padding:4px 12px}
.plans-item:hover .go{background:rgba(62,207,143,.2)}
.plans-item .go:active{transform:scale(.96)}

.tip{margin-top:16px;font-size:var(--fz-tip);color:var(--sub);line-height:1.8;
  background:var(--panel2);border:1px solid var(--border);border-radius:12px;padding:12px 16px}
.tip b{color:var(--accent2);font-weight:600}

.warnbox{border:1px solid rgba(255,184,107,.4);background:rgba(255,184,107,.08);
  border-radius:14px;padding:12px 16px;font-size:13px;color:var(--warn);line-height:1.7}
.errorbox{border:1px solid rgba(255,107,107,.4);background:rgba(255,107,107,.08);
  border-radius:14px;padding:12px 16px;font-size:13px;color:var(--bad);line-height:1.7}

/* 备份列表: 每份快照的变更说明 */
.bk-row{display:flex;align-items:center;gap:10px;padding:8px 10px}
.bk-row.sep{border-top:1px solid var(--line)}
/* ⚠ 全局 label{margin:14px 0 6px} 会把非 label 的自建块推低 → 这里显式归零 */
.bk-chg{margin:3px 0 1px;font-size:12.5px;line-height:1.45;color:var(--accent2);font-weight:600;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-all}
.bk-chg .bk-dt{color:var(--sub);font-weight:400}
.bk-chg.bk-none{color:var(--sub);font-weight:400;opacity:.75}
.bk-ver{margin-left:6px;padding:1px 6px;border-radius:6px;font-size:11px;font-weight:600;
  color:var(--sub);background:var(--panel2);border:1px solid var(--border)}

/* 搜索选择器 */
.searchbox{position:relative}
.slist{position:absolute;top:calc(100% + 6px);left:0;right:0;background:var(--panel2);
  border:1px solid var(--border);border-radius:12px;box-shadow:var(--shadow);z-index:50;
  max-height:280px;overflow-y:auto}
.sitem{padding:10px 14px;cursor:pointer;font-size:13.5px;display:flex;gap:8px;align-items:baseline;
  border-bottom:1px dashed var(--border)}
.sitem:last-child{border-bottom:none}
.sitem:hover{background:var(--accent);color:#fff}
.sitem b{font-family:Consolas,monospace}
.sitem .dim{color:var(--sub);font-size:11.5px;margin-left:auto;white-space:nowrap}
.sitem:hover .dim{color:rgba(255,255,255,.85)}

/* 行情卡片 */
.quote{display:flex;align-items:center;gap:10px;margin-top:12px;background:var(--panel2);
  border:1px solid var(--border);border-radius:12px;padding:10px 14px;flex-wrap:wrap}
.quote .qname{font-size:12px;color:var(--sub)}
.quote .qprice{font-size:20px;font-weight:700}
.quote .qchg{font-size:12.5px;font-weight:600;padding:3px 9px;border-radius:7px}
.quote .qchg.up{color:#ff5b5b;background:rgba(255,91,91,.13)}
.quote .qchg.down{color:#2ecc8f;background:rgba(46,204,143,.13)}
.quote .qchg.flat{color:var(--sub);background:rgba(154,166,200,.14)}
.qref{margin-left:auto;border:1px solid var(--border);background:var(--panel);color:var(--sub);
  font-size:11.5px;padding:4px 10px;border-radius:8px;cursor:pointer;transition:all .2s}
.qref:hover{color:var(--text);border-color:var(--accent)}
.qerr{font-size:11.5px;color:var(--bad)}

.hidden{display:none!important}
footer{margin-top:34px;text-align:center;font-size:11.5px;color:var(--sub);opacity:.7;line-height:1.8}
.money{font-variant-numeric:tabular-nums}

/* 左侧竖条导航 (开仓计算 / 资金曲线) */
.app-shell{display:flex;min-height:100vh}
.side{width:96px;flex:none;display:flex;flex-direction:column;gap:14px;align-items:center;
  padding:20px 10px;background:var(--panel);border-right:1px solid var(--border);
  position:sticky;top:0;height:100vh;z-index:50}
.maintab{width:100%;padding:16px 4px;text-align:center;border-radius:14px;cursor:pointer;
  font-weight:600;font-size:13px;color:var(--sub);transition:all .25s;user-select:none;
  display:flex;flex-direction:column;align-items:center;gap:6px;line-height:1.2}
.maintab .mi{width:22px;height:22px;flex:none;display:flex;align-items:center;justify-content:center}
.maintab .mi svg{width:100%;height:100%;display:block}
/* 侧栏图标配色: 非激活=品牌彩色; 激活(绿底 pill)上改白 + 提亮琥珀, 保证对比度 */
:root{--mk-base:var(--text);--mk-main:#7FA8CC;--mk-acc:#E8B255}
.maintab.active{--mk-base:#fff;--mk-main:#fff;--mk-acc:#ffe08a}
.maintab small{font-weight:400;font-size:10px;opacity:.72}
.maintab.active{background:linear-gradient(135deg,#3ecf8f,#28b470);color:#fff;
  box-shadow:0 10px 26px rgba(62,207,143,.35)}
.maintab.active small{opacity:.92}
.maintab:not(.active):hover{background:var(--panel2);color:var(--text)}
/* v50.99 侧边栏显示设置: 关掉的入口不占位; 但它一旦成为当前页仍然显示
   (「加入记录」等程序跳转不会跳到看不见的页面, 用户永远知道自己站在哪) */
/* v55.0: 模拟盘 tab —— 图标右下角「模拟」角标 + 选中态用琥珀色(与实盘的绿色区分) */
.maintab .mi.simi{position:relative}
.maintab .mi .simdot{position:absolute;right:-10px;bottom:-6px;font-style:normal;font-size:9px;
  line-height:1;padding:2px 3px;border-radius:4px;background:#f0a63c;color:#1a1206;font-weight:700;
  letter-spacing:0}
.maintab.simtab.active{background:linear-gradient(135deg,#f0a63c,#d9822b);color:#2a1a04}
.maintab.simtab.active small{opacity:.9}
/* v55.1: 显示设置里的「模拟」前置小标 */
.tp-sim{display:inline-block;margin-right:6px;padding:1px 5px;border-radius:4px;
  background:#f0a63c;color:#1a1206;font-style:normal;font-size:10px;font-weight:700;vertical-align:1px}
/* 模拟盘顶部横幅 */
.sim-banner{display:flex;align-items:center;gap:8px;margin:0 0 14px;padding:10px 14px;border-radius:12px;
  border:1px solid rgba(240,166,60,.45);background:rgba(240,166,60,.12);color:#f0a63c;
  font-size:13px;font-weight:600}
.sim-banner b{color:#ffc46b}
.sim-banner .sbdot{width:8px;height:8px;border-radius:50%;background:#f0a63c;flex:none}
.btn.simbtn{background:rgba(240,166,60,.14)!important;color:#f0a63c!important;border-color:rgba(240,166,60,.5)!important}
.btn.simbtn:hover{background:rgba(240,166,60,.24)!important}
.maintab.tab-off{display:none}
.maintab.tab-off.active{display:flex}
.main{flex:1;min-width:0}

/* v51.09: 自选列表列(左导航右侧) —— 只在「开仓计算」页显示 */
.fav-col{width:158px;flex:none;position:sticky;top:0;height:100vh;overflow-y:auto;
  background:var(--panel);border-right:1px solid var(--border);padding:18px 10px 20px;z-index:40}
.fav-col.hidden{display:none}
.fav-hd{display:flex;align-items:center;gap:6px;font-size:12px;font-weight:700;color:var(--sub);
  letter-spacing:.4px;margin-bottom:10px}
.fav-hd small{font-weight:500;font-size:10.5px;padding:1px 6px;border-radius:6px;
  background:rgba(167,139,250,.18);color:#b39dff}
[data-theme="light"] .fav-hd small{background:rgba(124,58,237,.12);color:#6d3fd4}
.fav-list{display:flex;flex-direction:column;gap:3px}
.fav-item{display:flex;align-items:center;gap:6px;padding:6px 8px;border-radius:9px;cursor:pointer;
  font-size:12.5px;color:var(--text);transition:background .15s}
.fav-item:hover{background:var(--panel2)}
.fav-item.active{background:linear-gradient(135deg,#a78bfa,#7c3aed);color:#fff}
.fav-item .nm{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fav-item .cd{flex:none;font-size:10.5px;opacity:.66;font-family:ui-monospace,Consolas,monospace}
.fav-item.active .cd{opacity:.85}
.fav-item .x{flex:none;width:14px;text-align:center;font-size:13px;line-height:1;opacity:0}
.fav-item:hover .x{opacity:.7}
.fav-item .x:hover{opacity:1;color:#e5484d}
.fav-item.active .x:hover{color:#ffe08a}
.fav-empty{font-size:11px;color:var(--sub);opacity:.72;line-height:1.75;margin-top:8px}
.fav-empty.hidden{display:none}

/* v50.99 侧边栏显示设置弹窗 */
/* v53.0: 显示设置弹窗内容变长（页面 + 计算器两组）→ 限高滚动，别把底部按钮挤出屏幕 */
#tabPrefsBg .modal{max-height:90vh;overflow-y:auto}
/* v53.1: 两组并排 —— 之前上下排，12 个勾选项滚半天 */
#tabPrefsBg .tp-wrap{display:grid;grid-template-columns:1fr 1fr;gap:0 20px;align-items:start}
@media (max-width:680px){#tabPrefsBg .tp-wrap{grid-template-columns:1fr}}
#tabPrefsBg .tp-item{padding:9px 12px}
/* v53.2: 卖方止盈/止损专属区块 —— 止盈=红(赚) / 止损=绿(亏)，与「做多红做空青」一套语义 */
.sell-target-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px}
.st-card{display:flex;flex-direction:column;gap:5px;padding:13px 15px;border-radius:12px;
  background:var(--panel2);border:1px solid var(--border)}
.st-card.tp{border-color:rgba(255,107,107,.42);background:rgba(255,107,107,.07)}
.st-card.sl{border-color:rgba(46,204,143,.42);background:rgba(46,204,143,.07)}
.st-k{font-size:12px;color:var(--sub)}
.st-line{display:flex;align-items:baseline;gap:5px}
.st-px{font-size:29px;font-weight:800;line-height:1.1;letter-spacing:-.3px}
.st-card.tp .st-px{color:#ff8484}
.st-card.sl .st-px{color:#4fd8a0}
.st-u{font-size:12px;color:var(--sub)}
.st-note{font-size:11.5px;color:var(--sub)}
.st-note b{font-weight:700}
.st-card.tp .st-note b{color:#ff8484}
.st-card.sl .st-note b{color:#4fd8a0}
/* v53.3: 详情页里多合约时卡片整体收紧一点(弹窗宽度有限, 29px 大字保留) */
#tdSellTargets .st-card{padding:12px 14px}
#tdSellTargets .dt-head{margin-bottom:2px}
/* v53.4: 卖方 止盈/止损「存为默认」一行 */
.tsdefault-row{display:flex;align-items:center;gap:9px;margin-top:8px;flex-wrap:wrap}
.tsdefault-hint{font-size:11.5px;color:var(--sub)}
/* v53.3: 详情页这些块是「按模式才填内容」的，空着也要占 12~14px 外边距 →
   切到卖方时 #tdRisk / #tdTpTargets 明明没内容，meta 和卡片之间却空出一大截 */
#tdRisk:empty,
#tdCalcCard:empty,
#tdDualTargets:empty,
#tdTpTargets:empty,
#tdSellTargets:empty,
#tdSellerMargin:empty{display:none}
/* v53.0: 计算器显隐 —— 不勾的模式直接不占位 */
.modes .mode.off{display:none}
.tp-sec{margin:14px 0 6px;font-size:12px;font-weight:600;color:var(--sub);letter-spacing:.3px}
.tp-list{display:flex;flex-direction:column;gap:8px;margin:12px 0 0}
.tp-item{display:flex;align-items:center;gap:10px;padding:10px 12px;border:1px solid var(--border);
  border-radius:10px;background:var(--panel2);cursor:pointer;font-size:13.5px;transition:.15s}
.tp-item:hover{border-color:var(--accent)}
.tp-item input{width:16px;height:16px;flex:none;margin:0;cursor:pointer;accent-color:var(--accent)}
.tp-item .tp-t{font-weight:600;color:var(--text)}
.tp-item small{margin-left:auto;font-size:11.5px;color:var(--sub);font-weight:400}

/* 侧边栏额外操作区(图标按钮, 不重叠) */
.side-extras{margin-top:auto;width:100%;display:flex;flex-direction:column;gap:8px;
  padding-top:14px;border-top:1px solid var(--panel2)}
.side-btn{padding:10px 4px;border-radius:10px;border:1px solid var(--panel2);
  background:var(--panel);color:var(--text);font-size:18px;cursor:pointer;
  text-align:center;line-height:1;min-height:36px;
  transition:background .15s,border-color .15s,transform .1s}
.side-btn:hover{background:var(--panel2);border-color:var(--accent)}
.side-btn:active{transform:scale(0.94)}
/* ⟳ 是无 emoji 变体的箭头类符号: 不强制文本呈现时部分字体会掉成彩色图形或细线 */
#btnUpdate{font-size:17px;font-variant-emoji:text}

.trades-header{display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;gap:16px;flex-wrap:wrap}
/* 交易记录页顶部收紧(v50.55): #tradesArea 外面已有全局 header(margin-bottom:26px),
   里面这层 .wrap 再留 28px padding-top 就太空 → 只留 4px, 总间距约 30px */
#tradesArea .wrap{padding-top:4px}
/* 交易记录页 toolbar: 左侧筛选, 右侧操作按钮 */
.trades-toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;width:100%}
.trades-toolbar > .spacer{flex:1}
/* 交易统计卡片(v50.53): 口径 = 主表每条记录(一条=一笔), 不看分表逐笔操作; 左侧色条区分卡片
   默认 5 列排一行; 窗口不够宽时依次降到 3 列 / 2 列(数字有 ellipsis + title 兜底) */
.stat-cards{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px;margin-bottom:16px}
@media(max-width:1180px){.stat-cards{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:680px){.stat-cards{grid-template-columns:repeat(2,minmax(0,1fr))}}
.stat-card{position:relative;background:var(--panel2);border:1px solid var(--border);border-radius:10px;
  padding:10px 12px 9px 15px;overflow:hidden;min-width:0}
.stat-card::before{content:'';position:absolute;left:0;top:8px;bottom:8px;width:3px;
  border-radius:0 2px 2px 0;background:var(--accent)}
.stat-card.k2::before{background:#46d6ea}
.stat-card.k3::before{background:#e2c985}
.stat-card.k4::before{background:#a58ae0}
.stat-card.k5::before{background:#e78fb5}
.stat-card .sk{font-size:var(--fz-micro);color:var(--sub);letter-spacing:.3px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stat-card .sv{font-size:var(--fz-stat);font-weight:800;font-variant-numeric:tabular-nums;
  margin:2px 0 3px;line-height:1.25;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stat-card .ss{font-size:var(--fz-micro);color:var(--sub);opacity:.85;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* ⚠ margin:0 必须写(v50.55): 全局 label{margin:14px 0 6px} 是给表单用的,
   工具栏里的 .chk 是 flex item, 会被这 14px 上边距推低(align-items:center 按 margin box 居中) */
.chk{display:flex;align-items:center;gap:6px;font-size:var(--fz-chk);color:var(--text);cursor:pointer;white-space:nowrap;margin:0}
.chk input{accent-color:var(--accent);margin:0}
/* 手续费口径选择(v50.70; v50.71 从 <select> 改成「选项平铺」的分段控件):
   与工具栏其它控件同一行同一高; 视觉沿用资金曲线工具栏的 .seg(同一套组件语言)
   ⚠ 自建控件 margin 必须归零 —— 全局 label{margin:14px 0 6px} 会把 flex item 按 margin box 居中推低
   v50.76: 类名 .fee-sel → .segbar(通用化), 手续费口径 与 统计区间 两处共用同一套规则 */
.segbar{display:flex;align-items:center;gap:8px;margin:0;flex:none}
.segbar .fee-lbl{font-size:var(--fz-btn);color:var(--sub);white-space:nowrap}
.segbar .seg{display:flex;gap:3px;padding:2px;border:1px solid var(--border);border-radius:10px;
  background:var(--panel)}
.segbar .fee-opt{padding:4px 11px;border:0;border-radius:8px;background:transparent;color:var(--sub);
  font-family:inherit;font-size:var(--fz-btn);font-weight:600;line-height:1.3;white-space:nowrap;
  cursor:pointer;transition:all .2s}
.segbar .fee-opt:hover{background:var(--panel2);color:var(--text)}
.segbar .fee-opt.active{background:linear-gradient(135deg,#3ecf8f,#28b470);color:#fff}
.segbar .fee-opt.active:hover{color:#fff}
/* v50.92: 品种统计(监控池下面) —— 数值列右对齐, 盈亏用 pos/neg(红涨绿跌) */
#prodCard h2 .prod-sub{font-weight:400;font-size:var(--fz-small);color:var(--sub);margin-left:8px;letter-spacing:0}
.prod-tbl{width:100%;border-collapse:collapse;font-size:var(--fz-td2);margin-top:4px}
.prod-tbl th{text-align:right;padding:9px 10px;color:var(--sub);font-weight:600;font-size:var(--fz-th);
  letter-spacing:.5px;border-bottom:1px solid var(--border);background:var(--panel2)}
.prod-tbl th:first-child{text-align:left}
.prod-tbl td{text-align:right;padding:10px;border-bottom:1px solid var(--border);
  font-variant-numeric:tabular-nums}
.prod-tbl td:first-child{text-align:left}
.prod-tbl tr:last-child td{border-bottom:none}
.prod-tbl tr:hover td{background:var(--panel2)}
.prod-tbl .p-name{font-weight:600;color:var(--text)}
.prod-tbl .p-code{font-size:var(--fz-small);color:var(--sub);margin-left:5px;text-transform:uppercase}
.prod-tbl td.pos{color:var(--bad);font-weight:700}
.prod-tbl td.neg{color:var(--good);font-weight:700}
.prod-tbl .p-dim{color:var(--sub)}
/* v50.93: 行背景柱状图 —— 宽度 = 该品种|盈亏| ÷ 全部品种里最大的那个(参考柱状图, 直观看出量级)
   ⚠ 柱子是**行的背景**(低透明度 .16/.13), 表格文字画在背景之上 → 数据不会被颜色盖住;
     用「硬停止」渐变而不是 background-size: 表格行的 background-size 在部分场景不生效 */
.prod-tbl tbody tr{background-repeat:no-repeat}
.prod-tbl tbody tr.bar-pos{
  background-image:linear-gradient(90deg,rgba(255,107,107,.16) 0 var(--w,0%),rgba(255,107,107,0) var(--w,0%));
}
.prod-tbl tbody tr.bar-neg{
  background-image:linear-gradient(90deg,rgba(46,204,143,.15) 0 var(--w,0%),rgba(46,204,143,0) var(--w,0%));
}
[data-theme="light"] .prod-tbl tbody tr.bar-pos{
  background-image:linear-gradient(90deg,rgba(224,82,82,.14) 0 var(--w,0%),rgba(224,82,82,0) var(--w,0%));
}
[data-theme="light"] .prod-tbl tbody tr.bar-neg{
  background-image:linear-gradient(90deg,rgba(22,160,107,.13) 0 var(--w,0%),rgba(22,160,107,0) var(--w,0%));
}
/* 悬停时别把柱子盖掉 */
.prod-tbl tr:hover td{background:transparent}
.prod-tbl tr:hover{filter:brightness(1.12)}
/* v50.88: 工具栏「当前权益」输入(手续费口径右边) —— 跟工具栏按钮同高, 别用全局 input 的大内边距 */
.eqbar{display:flex;align-items:center;gap:6px;flex:none}
.eqbar input{width:76px;margin:0;padding:5px 8px;font-size:var(--fz-btn);text-align:right;border-radius:8px}
.eqbar .eq-u{font-size:var(--fz-btn);color:var(--sub);white-space:nowrap}
/* v50.76: 统计区间工具条(在统计卡上方一行): 区间 + 口径 + 当前区间说明 */
#rangeBar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 6px}
.range-note-row{margin:0 0 10px;line-height:1.5}
.range-note-row.hidden{display:none}
.range-note{font-size:var(--fz-btn);color:var(--sub);white-space:nowrap;line-height:1.5}
.range-note b{color:var(--accent2);font-weight:600}
.range-note .r-hint{opacity:.8}
/* v50.74: 弹窗里的「平今 / 平昨」分段控件 —— 与上面手续费口径同一套视觉(两处别各写一套) */
.seg.pick{display:flex;gap:3px;padding:2px;border:1px solid var(--border);border-radius:10px;
  background:var(--panel);align-self:flex-start}
.seg.pick > .pick-opt{padding:4px 11px;border:0;border-radius:8px;background:transparent;color:var(--sub);
  font-family:inherit;font-size:var(--fz-btn);font-weight:600;line-height:1.3;white-space:nowrap;
  cursor:pointer;transition:all .2s}
.seg.pick > .pick-opt:hover{background:var(--panel2);color:var(--text)}
.seg.pick > .pick-opt.active{background:linear-gradient(135deg,#3ecf8f,#28b470);color:#fff}
.seg.pick > .pick-opt.active:hover{color:#fff}
/* v50.78: 平仓弹窗里的「平今 / 平昨」两档金额 —— 当前选中的那一档高亮, 一眼看出差多少 */
#tmFeeHint b{font-weight:600;color:var(--sub)}
#tmFeeHint b.on{color:var(--accent2);text-decoration:underline}
/* v50.79: 详情页点合约代码即复制 */
.copyc{cursor:pointer;border-bottom:1px dashed transparent;transition:border-color .12s}
.copyc:hover{border-bottom-color:currentColor}
.copyc:active{opacity:.6}
/* v50.79: 轻提示(复制成功反馈) */
#ocToast{position:fixed;left:50%;bottom:54px;transform:translate(-50%,10px);z-index:9999;
  background:rgba(0,0,0,.84);color:#fff;padding:7px 14px;border-radius:8px;
  font-size:12.5px;max-width:70vw;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  opacity:0;pointer-events:none;transition:opacity .16s,transform .16s}
#ocToast.on{opacity:1;transform:translate(-50%,0)}
/* v50.78: 未平仓头寸风险汇总(交易记录页, 统计卡下方) */
.riskbar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin:0 0 10px;padding:9px 12px;
  border:1px solid var(--line);border-radius:10px;background:var(--panel2);font-size:var(--fz-btn)}
.riskbar .rb-k{color:var(--sub);white-space:nowrap}
.riskbar .rb-v{font-weight:700;color:var(--text);white-space:nowrap}
.riskbar .rb-v.warn{color:var(--warn)}
.riskbar .rb-item{display:flex;align-items:baseline;gap:5px;white-space:nowrap}
.riskbar .rb-spacer{flex:1}
.riskbar .rb-tip{color:var(--sub);opacity:.85;white-space:nowrap;font-size:var(--fz-micro)}
/* 交易记录页 - 主表保持原宽(拉宽窗口位置不变), 分页面 fixed 浮在右侧(不挤压主表) */
.trades-layout{display:block;position:relative}
/* 期货/期权模式切换: 带 .opt-only 的元素只在期权模式显示(v50.39) */
[data-tm="futures"] .opt-only{display:none !important}
[data-tm="options"] .fut-only,
[data-tm="dual"] .fut-only,
[data-tm="seller"] .fut-only{display:none !important}
/* v50.63: 只在「期权双买」显示的块(止盈价测算) */
[data-tm="futures"] .dual-only,
[data-tm="options"] .dual-only,
[data-tm="seller"] .dual-only{display:none !important}
/* v53.1: 止盈/止损列只在「期权卖方」显示 */
[data-tm="futures"] .sell-only,
[data-tm="options"] .sell-only,
[data-tm="dual"] .sell-only{display:none !important}
/* 复盘笔记 */
.review-item{background:var(--panel2);border:1px solid var(--border);border-radius:10px;padding:9px 12px;margin-bottom:8px}
.review-item .rv-t{font-size:11.5px;color:var(--sub);display:flex;align-items:center;gap:8px;margin-bottom:4px}
.review-item .rv-c{font-size:13px;white-space:pre-wrap;word-break:break-word;line-height:1.6}
.review-item .rv-acts{margin-left:auto;flex:none;display:flex;gap:6px;align-items:center}
.review-item .rv-acts .btn{padding:2px 8px;font-size:11.5px;line-height:1.5}
/* 测算卡里的阶梯止盈: 面板窄时自动换行, 不硬挤 4 列 */
#tdCalcCard .ladder-grid{grid-template-columns:repeat(auto-fit,minmax(118px,1fr))}
.trades-layout.has-detail .trades-main{width:100%;min-width:0}
.trades-layout.has-detail .trades-side{
  position:fixed;top:60px;right:0;width:min(1240px,86vw);height:calc(100vh - 60px);
  z-index:50;background:var(--panel);border-left:1px solid var(--panel2);
  box-shadow:-4px 0 18px rgba(0,0,0,.4);overflow:auto;animation:fadeSlide .25s ease
}
@media (max-width:1100px){
  .trades-layout.has-detail .trades-side{
    position:relative;top:auto;right:auto;width:100%;height:auto;
    border-left:none;box-shadow:none
  }
}
.trades-side{animation:fadeSlide .25s ease}
.trades-tbl th,.trades-tbl td{white-space:nowrap}
.tblwrap{overflow-x:auto}
.tblwrap.capped{overflow-y:auto}   /* 展开态: 高度锁定, 容器内滚动(表头 .tbl th 已 sticky 会自动吸顶) */
/* 表头帮助问号 tooltip(仅算未平仓部分说明等) */
.help-tip{position:relative;cursor:help;border-bottom:1px dashed var(--sub)}
.help-tip:hover::after{
  content:attr(data-tip);position:absolute;left:50%;top:calc(100% + 6px);transform:translateX(-50%);
  background:var(--panel2);color:var(--text);padding:6px 10px;border-radius:6px;
  border:1px solid var(--border);box-shadow:0 4px 12px rgba(0,0,0,.3);
  font-size:11px;line-height:1.4;white-space:normal;width:max-content;max-width:260px;
  z-index:100;pointer-events:none
}
@keyframes fadeSlide{from{opacity:0;transform:translateX(10px)}to{opacity:1;transform:translateX(0)}}

/* 详情面板 header: 左标题 + 右操作按钮组(新建开仓/新建平仓/关闭) */
.td-head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.td-head-actions{display:flex;gap:8px;flex-wrap:wrap}
/* 详情页操作记录: 标题 + 合约筛选 同行 */
.op-filter-row{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin:18px 0 8px}
.op-filter{display:flex;align-items:center;gap:6px;font-size:11.5px;color:var(--sub);white-space:nowrap}
.op-filter select{padding:3px 6px;border-radius:6px;border:1px solid var(--panel2);
  background:var(--panel2);color:var(--text);font-size:12px;max-width:180px}
.trades-tbl th{font-size:11px}
/* v50.81: 主表表头点击排序 —— 箭头用 ::after 伪元素(不写进 textContent, 免得打挂「表头文案」类断言)
   三态: 无标记(默认) → ↑ 升序 → ↓ 降序 → 回默认 */
.trades-tbl th.th-sort{cursor:pointer;user-select:none}
.trades-tbl th.th-sort::after{content:'↕';opacity:.26;margin-left:4px;font-size:10px}
.trades-tbl th.th-sort:hover{color:var(--text)}
.trades-tbl th.th-sort:hover::after{opacity:.6}
.trades-tbl th.th-sort[data-dir="asc"]::after{content:'↑';opacity:.95;color:var(--accent2);font-weight:700}
.trades-tbl th.th-sort[data-dir="desc"]::after{content:'↓';opacity:.95;color:var(--accent2);font-weight:700}
.trades-tbl td{font-size:12px;padding:6px 8px}
.trades-tbl tr.row-open td{background:rgba(62,207,143,.04)}
.trades-tbl tr.row-close td{background:rgba(255,107,155,.04)}
.trades-tbl tr.clickable{cursor:pointer}
.trades-tbl tr.clickable:hover{background:var(--panel2)}
.tag{display:inline-block;padding:2px 7px;border-radius:6px;font-size:var(--fz-tag);font-weight:600}
.tag.long{background:rgba(255,107,107,.18);color:#ff8484}
.tag.short{background:rgba(70,214,234,.18);color:#46d6ea}
.tag.open{background:rgba(62,207,143,.18);color:#63d89c}
.tag.close{background:rgba(255,107,155,.18);color:#ff84b9}
/* 平仓状态三态区分: 未平仓=绿(持仓中) / 部分平仓=橙(进行中) / 已平仓=灰(已了结归档) */
.tag.closed{background:rgba(150,160,155,.16);color:#8d9a92}
.tag.partial{background:rgba(255,180,80,.18);color:#ffb450}
.tag.unclosed{background:rgba(62,207,143,.18);color:#63d89c}
/* v52.11: 开仓状态(正常 / 移动止损) —— 同一列统一成胶囊, 只靠颜色区分 */
.tag.os-normal{background:rgba(150,160,155,.16);color:#8d9a92}
.tag.os-trail{background:rgba(255,180,80,.18);color:#ffb450}
.tag.os-regress{background:rgba(167,139,250,.18);color:#b39dfb}
/* v56.0: 触碰均线 —— 浅蓝(与 trail 橙 / regress 紫 / normal 灰区分) */
.tag.os-touch{background:rgba(110,190,255,.18);color:#7cc4ff}
/* 方向色(中国习惯): 买入红 / 卖出青; 看涨红 / 看跌青 */
.tag.buy{background:rgba(255,107,107,.18);color:#ff8484}
.tag.sell{background:rgba(70,214,234,.18);color:#46d6ea}
/* v51.02: 平仓原因标签(中性灰蓝, 不与方向/看涨看跌抢色) */
.tag.rsn{background:rgba(140,160,200,.18);color:#9fb4d8;font-weight:500}
[data-theme="light"] .tag.rsn{background:rgba(80,110,160,.12);color:#4a6b96}
/* v51.02: 期权剩余到期天数徽标 —— 正常灰蓝 / ≤20 天红(警示色, 不是涨跌色) / 已到期灰删除线 */
.dte{display:inline-block;margin-left:6px;padding:1px 6px;border-radius:6px;font-size:var(--fz-tag);
  font-weight:600;white-space:nowrap;background:rgba(140,160,200,.16);color:#9fb4d8}
.dte:empty{display:none}
.dte.dte-warn{background:rgba(229,72,77,.20);color:#ff8484}
.dte.dte-dead{background:rgba(150,160,155,.16);color:#8d9a92;text-decoration:line-through}
[data-theme="light"] .dte{background:rgba(80,110,160,.12);color:#4a6b96}
[data-theme="light"] .dte.dte-warn{background:rgba(214,69,69,.14);color:#c0392b}
[data-theme="light"] .dte.dte-dead{background:rgba(110,120,115,.13);color:#5d6b63}
/* v51.04: 双买「已开 N 天」徽标 —— 超过 30 天转红(警示色, 与涨跌红绿无关) */
.age{display:inline-block;margin-left:6px;padding:1px 6px;border-radius:6px;font-size:var(--fz-tag);
  font-weight:600;white-space:nowrap;background:rgba(140,160,200,.16);color:#9fb4d8}
.age.age-old{background:rgba(229,72,77,.20);color:#ff8484}
[data-theme="light"] .age{background:rgba(80,110,160,.12);color:#4a6b96}
[data-theme="light"] .age.age-old{background:rgba(214,69,69,.14);color:#c0392b}
/* v51.11: 详情页「当前剩余风险」条(期权买方) */
.risk-strip{display:grid;grid-template-columns:1.35fr 1fr 1fr 1fr;gap:10px;align-items:center;
  border:1px solid var(--border);border-radius:12px;padding:10px 12px;background:var(--panel2)}
/* v53.7: 字号接上「A- A+」的档位变量（原来写死 10.5/20/13.5，调字号纹丝不动）并整体放大一档 */
.risk-strip .k{display:block;font-size:var(--fz-small);color:var(--sub);letter-spacing:.2px;margin-bottom:3px}
.risk-strip .rs-main .v{font-size:var(--fz-stat);font-weight:800;line-height:1.2}
.risk-strip .rs-main .v.warn{color:#ffb450}
.risk-strip .rs-main .v.safe{color:var(--accent);font-size:var(--fz-calc-v)}
.risk-strip .rs-main .sub{display:block;font-size:var(--fz-small);color:var(--sub);margin-top:3px}
.risk-strip .rs-cell b{font-size:var(--fz-calc-v);font-weight:700;color:var(--text)}
@media (max-width:1180px){ .risk-strip{grid-template-columns:1fr 1fr;row-gap:12px} }
/* ===== v51.15: 账户K线(日线/月线) ===== */
.eq-top{display:flex;align-items:center;gap:12px;margin:0 0 14px;flex-wrap:wrap}
.eq-title{font-size:15px;font-weight:600;color:var(--text)}
.eq-title small{font-size:11px;font-weight:400;color:var(--sub);margin-left:8px}
.eq-hero{display:grid;grid-template-columns:1.15fr 1fr 1fr 1.1fr;gap:16px;align-items:start;
  padding:16px 18px;background:var(--panel2);border:1px solid var(--border);
  border-radius:14px;margin-bottom:12px}
.eq-hero .k{display:block;font-size:12.5px;color:var(--sub);margin-bottom:5px;letter-spacing:.2px}
.eq-hero .v{font-size:15px;font-weight:700;color:var(--text)}
.eq-big{font-size:29px;font-weight:800;line-height:1.12;color:var(--text);letter-spacing:-.3px}
.eq-chg{font-size:13.5px;font-weight:700;margin-left:9px}
.eq-2r{display:grid;gap:11px}
.eq-monthbar{display:flex;align-items:baseline;gap:24px;flex-wrap:wrap;padding:2px 2px 10px;
  font-size:13px;color:var(--sub)}
.eq-monthbar b{color:var(--text);font-size:14px;font-weight:700}
.eq-mdd{margin-left:auto;display:flex;align-items:center;gap:8px;padding:5px 11px;border-radius:9px;
  background:rgba(255,107,107,.10);border:1px solid rgba(255,107,107,.35);font-size:12px;color:var(--sub)}
.eq-mdd b{color:var(--bad);font-size:14px}
/* v52.4: 涨跌配色 —— 账户K线区内的数字统一 涨=红 / 跌=绿
   ⚠ .eq-hero .v / .eq-monthbar b 本来就写了 color:var(--text)(特异性 0,2,0 / 0,1,1),
     单靠 .pos 覆盖不住 → 必须写同权重或更高权重的规则 */
#equityArea .pos,.eq-hero .v.pos,.eq-hero .eq-big.pos,.eq-monthbar b.pos{color:var(--bad) !important}
#equityArea .neg,.eq-hero .v.neg,.eq-hero .eq-big.neg,.eq-monthbar b.neg{color:var(--good) !important}
.eq-hero .v.pos,.eq-hero .v.neg{font-weight:800}
/* v52.7: 净值曲线开关 */
.eq-chartbar{display:flex;align-items:center;gap:10px;margin:0 2px 8px;flex-wrap:wrap}
.eq-navbtn{display:inline-flex;align-items:center;gap:7px;padding:4px 11px;border-radius:8px;
  background:rgba(226,201,133,.10);border:1px solid rgba(226,201,133,.38);color:#e2c985;
  font-size:12px;cursor:pointer;font-variant-numeric:tabular-nums;font-family:inherit}
.eq-navbtn b{color:#f0dcae;font-size:13px;font-weight:700}
.eq-navbtn:hover{background:rgba(226,201,133,.18)}
.eq-navbtn.off{background:transparent;border-color:var(--border);color:var(--sub)}
.eq-navbtn.off b{color:var(--sub)}
.eq-navbtn::before{content:'';width:14px;height:2px;border-radius:2px;background:currentColor}
.eq-navtip{font-size:11.5px;color:var(--sub)}
/* v52.8: 云端同步弹窗 */
.cloud-box{border:1px solid var(--border);border-radius:11px;padding:13px 16px;background:var(--panel2);margin-bottom:11px}
.cloud-box.warn{border-color:rgba(255,184,107,.45);background:rgba(255,184,107,.07)}
.cloud-box.detail{background:rgba(0,0,0,.18)}
.cloud-row{display:flex;align-items:baseline;gap:10px;font-size:13px;color:var(--sub);padding:3.5px 0}
.cloud-row>span{width:84px;flex:none;color:var(--sub)}
.cloud-row>b{color:var(--text);font-weight:600;word-break:break-all}
.cloud-ok{color:var(--good)!important}
.cloud-bad{color:var(--bad)!important}
.cloud-box p{margin:6px 0;font-size:13px;color:var(--sub);line-height:1.7}
.cloud-path{margin:9px 0;padding:9px 12px;border-radius:8px;background:rgba(0,0,0,.3);
  font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#9ecfae;word-break:break-all}
.cloud-box code{background:rgba(0,0,0,.25);padding:1px 5px;border-radius:4px;font-size:11.5px;color:#b9d3c3}
.cloud-note{font-size:12px;color:var(--sub);line-height:1.7;padding:0 2px}
#eqChart{width:100%;display:block;background:var(--panel2);border:1px solid var(--border);border-radius:12px}
.eq-pos{margin-top:14px;padding:12px 14px;background:var(--panel2);border:1px solid var(--border);border-radius:12px}
.eq-pos .hd{display:flex;align-items:baseline;gap:10px;margin-bottom:8px;font-size:12px;color:var(--text)}
.eq-pos .hd small{color:var(--sub);font-size:11px}
.eq-pos .hd .now{margin-left:auto;font-size:12px;color:var(--sub)}
.eq-pos .hd .now b{color:var(--text);font-size:13px}
#eqPosChart{width:100%;display:block;height:92px}
/* v52.4: 每日记录表(可改历史) */
.eq-daily{margin-top:14px;padding:12px 14px;background:var(--panel2);border:1px solid var(--border);border-radius:12px}
.eq-daily .hd{display:flex;align-items:center;gap:10px;margin-bottom:8px;font-size:13px;color:var(--text)}
.eq-daily .hd small{color:var(--sub);font-size:12px}
.eq-daily .hd .r{margin-left:auto;display:flex;align-items:center;gap:8px;font-size:12px;color:var(--sub)}
.eq-daily .scroll{max-height:308px;overflow:auto;border:1px solid var(--border);border-radius:9px}
.eq-daily .tbl{margin-top:0}
.eq-daily .tbl th{padding:8px 10px;font-size:12px;background:var(--panel)}
.eq-daily .tbl td{padding:8px 10px;font-size:13px}
.eq-daily .tbl td.mono{font-variant-numeric:tabular-nums}
.eq-daily .tbl td.note{color:var(--sub);max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.eq-daily .tbl tr.today td{background:rgba(122,167,255,.07)}
.eq-daily .rowbtn{background:transparent;border:1px solid var(--border);color:var(--sub);cursor:pointer;
  font-size:12px;padding:3px 9px;border-radius:7px;margin-left:6px}
.eq-daily .rowbtn:hover{color:var(--text);border-color:var(--accent)}
.eq-daily .rowbtn.del:hover{color:var(--bad);border-color:var(--bad)}
.eq-daily .tag.lat{background:rgba(122,167,255,.16);color:#8fb8ff;font-size:10.5px;padding:1px 6px}
.eq-empty{padding:44px 20px;text-align:center;color:var(--sub);font-size:13px;line-height:1.9}

/* v51.13: 主表「开仓状态」列只在期权买方出现 */
[data-tm="futures"] .col-openstate,
[data-tm="dual"] .col-openstate{display:none !important}
.iconbtn{background:transparent;border:none;color:var(--sub);cursor:pointer;font-size:14px;padding:2px 6px;border-radius:6px}
.iconbtn:hover{background:var(--panel2);color:var(--accent)}
.row-actions{display:flex;gap:4px;justify-content:flex-end}
/* 操作记录「备注」列(在操作列前): 限宽省略, 悬停 title 看全文 */
.op-note{color:var(--sub)}
.op-note-txt{display:inline-block;max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:bottom}

/* 监控池 */
.pool-block{margin-bottom:14px}
.pool-title{font-size:var(--fz-mid);font-weight:600;color:var(--accent2);display:flex;align-items:center;gap:8px;cursor:pointer}
.pool-title .arrow{transition:transform .15s}
.pool-title.collapsed .arrow{transform:rotate(-90deg)}
.pool-content{margin-top:6px;display:flex;flex-wrap:wrap;gap:6px;font-size:var(--fz-small);line-height:1.7}
.pool-chip{background:var(--panel2);padding:2px 8px;border-radius:6px;font-family:Consolas,monospace;font-size:var(--fz-small)}

/* 录入对话框(共用) */
.formgrid{display:grid;grid-template-columns:1fr 1fr;column-gap:14px;row-gap:12px;margin-top:12px}
.formgrid label{display:flex;flex-direction:column;gap:4px;font-size:var(--fz-lbl);color:var(--sub);align-items:stretch;min-width:0}
.formgrid label>input,
.formgrid label>select{width:100%;margin:0;box-sizing:border-box;min-width:0}
.formgrid .full{grid-column:1/-1}
.formgrid .req{display:inline-flex;align-items:center;gap:3px;white-space:nowrap;font-weight:600;color:var(--text)}
.formgrid .req i{color:#ff8484;font-style:normal;font-weight:bold;margin-left:1px}
/* 平仓时字段禁用样式 */
.formgrid label.disabled{opacity:.55}
.formgrid label.disabled input,.formgrid label.disabled select{pointer-events:none}
@media (max-width:640px){
  .side{width:64px;padding:16px 6px;gap:10px}
  .maintab{font-size:11px;padding:12px 2px}
  .maintab .mi{width:18px;height:18px}
  .maintab small{display:none}
}

/* 资金曲线 */
.funds-bar{display:flex;gap:8px;align-items:center;margin-bottom:18px;flex-wrap:nowrap;white-space:nowrap}
.funds-bar .btn.sm{padding:5px 10px;font-size:12px}
.funds-bar .seg button{padding:6px 12px;font-size:12.5px}
.funds-bar .seg{display:flex;gap:4px;background:var(--panel);border:1px solid var(--border);
  border-radius:12px;padding:4px}
.funds-bar .seg button{padding:8px 16px;border-radius:8px;cursor:pointer;border:0;
  background:transparent;color:var(--sub);font-weight:600;font-size:13px;transition:all .2s}
.funds-bar .seg button.active{background:linear-gradient(135deg,#3ecf8f,#28b470);color:#fff}
.funds-bar .seg button:not(.active):hover{background:var(--panel2);color:var(--text)}
/* 资金曲线工具栏的标签与累计提现(v50.56):
   ⚠ 原来「策略」写死 12.5px、提现胶囊写死 11.5px(还是内联样式) → 明显比旁边的
     seg 按钮(--fz-seg) 和右侧按钮(--fz-btn2) 小, 且切字号时纹丝不动。
     现在统一到 --fz-btn2, 既与同行按钮一致, 也跟着 小/中/大 字号设置缩放 */
.funds-bar .funds-label{font-weight:600;color:var(--sub);font-size:var(--fz-btn2);letter-spacing:.5px}
.funds-bar .withdraw-box{display:flex;gap:6px;align-items:center;flex-wrap:nowrap;margin-left:8px;
  font-size:var(--fz-btn2);white-space:nowrap}
.funds-bar .withdraw-box .w-lbl{color:var(--sub)}
/* 累计提现展示 */
.wchip{padding:5px 11px;border-radius:8px;border:1px solid var(--border);background:var(--panel2);
  color:var(--text);font-weight:600;font-size:var(--fz-btn2);white-space:nowrap}
.wchip b{color:var(--accent)}
.btn{padding:10px 18px;border-radius:11px;border:1px solid var(--border);background:var(--panel2);
  color:var(--text);font-weight:600;cursor:pointer;transition:all .2s;font-size:var(--fz-btn)}
.btn:hover{transform:translateY(-1px);background:var(--panel);border-color:var(--accent)}
.btn.primary{background:linear-gradient(135deg,#3ecf8f,#28b470);border:0;color:#fff;
  box-shadow:0 6px 18px rgba(40,180,112,.3)}
.btn.primary:hover{box-shadow:0 10px 24px rgba(40,180,112,.45)}
.btn.danger{background:rgba(255,107,107,.12);border-color:rgba(255,107,107,.3);color:var(--bad)}
.btn.danger:hover{background:rgba(255,107,107,.22)}
.btn.sm{padding:6px 12px;font-size:var(--fz-btn2)}
.btn.xs{padding:3px 10px;font-size:var(--fz-btn);border-radius:8px;vertical-align:middle}
.btn.ghost{background:transparent;border-color:var(--border);color:var(--sub)}
.btn.ghost:hover{color:var(--accent);border-color:var(--accent)}
/* 交易记录动作按钮配色: 开仓(买入/做多)红, 平仓(卖出/做空)青 — 中国习惯 */
.btn.rose{background:linear-gradient(135deg,#ff8484,#ff5f6d);border:0;color:#fff;
  box-shadow:0 4px 12px rgba(255,95,109,.28)}
.btn.rose:hover{box-shadow:0 8px 20px rgba(255,95,109,.42)}
.btn.cyan{background:linear-gradient(135deg,#46d6ea,#21b6cf);border:0;color:#0b2230;
  box-shadow:0 4px 12px rgba(70,214,234,.25)}
.btn.cyan:hover{box-shadow:0 8px 20px rgba(70,214,234,.4)}
/* 琥珀金(v50.50): 「保存当前方案」等次要但需一眼找到的动作 */
.btn.gold{background:linear-gradient(135deg,#f5c76b,#e0a53a);border:0;color:#3a2a06;
  box-shadow:0 4px 14px rgba(224,165,58,.28)}
.btn.gold:hover{box-shadow:0 8px 20px rgba(224,165,58,.45)}
/* 实心按钮(rose/cyan/gold)原本 border:0, 比描边按钮矮 2px → 同一行 flex 居中后错位 1px。
   补一层透明边框统一盒模型, 保证工具栏/表头一排按钮像素级对齐(v50.55) */
.btn.rose, .btn.cyan, .btn.gold{border:1px solid transparent}

/* 期权品种单选按钮组 */
.chipgroup{display:flex;flex-wrap:wrap;gap:8px;margin:2px 0 6px}
.chip{padding:8px 14px;border-radius:10px;border:1px solid var(--border);background:var(--panel2);
  color:var(--text);font-weight:600;font-size:12.5px;cursor:pointer;transition:all .2s;user-select:none}
.chip small{display:block;font-weight:400;font-size:var(--fz-micro);opacity:.65;margin-top:1px}
.chip:hover{border-color:var(--accent);transform:translateY(-1px)}
.chip.active{background:linear-gradient(135deg,#3ecf8f,#28b470);border-color:transparent;color:#fff;
  box-shadow:0 6px 16px rgba(40,180,112,.35)}
.chip.active small{opacity:.85}
/* 常用区 (favorites): 横向 chip 列表, 悬停右上角 X 可删除 */
.freq{display:flex;flex-wrap:wrap;gap:8px;margin:4px 0 6px;align-items:center}
.freq .lbl{font-size:12px;color:var(--sub);margin-right:4px}
.fchip{position:relative;padding:6px 24px 6px 12px;border-radius:9px;border:1px solid var(--border);
  background:var(--panel2);color:var(--text);font-size:12.5px;cursor:pointer;transition:all .2s;user-select:none}
.fchip:hover{border-color:var(--accent)}
.fchip.active{background:linear-gradient(135deg,#3ecf8f,#28b470);border-color:transparent;color:#fff}
.fchip .x{position:absolute;top:-6px;right:-6px;width:18px;height:18px;border-radius:50%;
  background:var(--bad);color:#fff;font-size:11px;line-height:18px;text-align:center;
  opacity:0;transition:opacity .15s;font-weight:700;cursor:pointer;box-shadow:0 2px 6px rgba(0,0,0,.3)}
.fchip:hover .x{opacity:1}
.fchip .x:hover{background:#c93b3b}
/* 资金曲线表头点击排序 */
.tbl th.sortable{cursor:pointer;user-select:none}
.tbl th.sortable:hover{color:var(--accent)}
.tbl th .sort-arrow{font-size:10px;margin-left:4px;opacity:.7}

.tbl{width:100%;border-collapse:collapse;font-size:var(--fz-td2);margin-top:6px}
.tbl th{text-align:left;padding:10px 10px;color:var(--sub);font-weight:600;font-size:var(--fz-th);
  letter-spacing:.5px;border-bottom:1px solid var(--border);background:var(--panel2);
  position:sticky;top:0;z-index:2}   /* 表头固定: 滚动时首行不消失 */
.tbl td{padding:11px 10px;border-bottom:1px solid var(--border)}
.tbl tr:hover td{background:var(--panel2)}
.tbl .num{text-align:right;font-variant-numeric:tabular-nums}

/* ===== 交易记录 / 资金曲线 字号放大 (2026-09-09 v3, 变量驱动支持三档) ===== */
#tradesArea .tbl th, #fundsArea .tbl th{font-size:var(--fz-th)}
#tradesArea .tbl td, #fundsArea .tbl td{font-size:var(--fz-td)}
#tradesArea .trades-tbl th{font-size:var(--fz-th)}
#tradesArea .trades-tbl td{font-size:var(--fz-td2);padding:8px 10px}
#tradesArea .tag, #fundsArea .tag{font-size:var(--fz-tag);padding:3px 9px}
#tradesArea .btn.xs, #fundsArea .btn.xs{font-size:var(--fz-btn);padding:5px 13px}
#tradesArea .btn.sm, #fundsArea .btn.sm{font-size:var(--fz-btn2);padding:7px 15px}
#tradesArea .btn.ghost, #fundsArea .btn.ghost{font-size:var(--fz-btn)}
#tradesArea .chk{font-size:var(--fz-chk)}
/* 「只展示未平仓」等筛选开关统一成按钮外观(v50.55):
   与旁边 .btn.xs.ghost（隐藏统计）同款 padding/圆角/字号, 选中态高亮 + 打勾 */
#tradesArea .chk.tgl{gap:0;padding:5px 13px;border:1px solid var(--border);border-radius:8px;
  background:transparent;color:var(--sub);font-size:var(--fz-btn);transition:all .2s}
#tradesArea .chk.tgl:hover{color:var(--accent);border-color:var(--accent)}
/* 原生勾选框藏起来(保留 input 语义与 change 事件), 用整个 label 当按钮 */
#tradesArea .chk.tgl input{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none}
#tradesArea .chk.tgl.on{background:rgba(76,212,147,.16);border-color:var(--accent);color:var(--text);font-weight:600}
#tradesArea .chk.tgl.on .tgl-txt::before{content:'✓ ';font-weight:700}
#tradesArea .op-filter{font-size:var(--fz-opf)}
#tradesArea .op-filter select{font-size:var(--fz-opf);padding:5px 9px}
#tradesArea .iconbtn{font-size:var(--fz-icon)}
#tradesArea .card h2, #fundsArea .card h2{font-size:var(--fz-h2)}
#fundsArea .funds-bar .seg button{font-size:var(--fz-seg);padding:9px 18px}
#fundsArea .funds-bar .btn.sm{font-size:var(--fz-btn2);padding:7px 13px}
#tradesArea .tip, #fundsArea .tip{font-size:var(--fz-tip)}
/* 详情页测算卡(开仓测算结果+阶梯止盈)跟随字号 (v50.46): 规则与 #calcArea 完全一致。
   测算卡 v50.43 从计算器抄进交易详情后没带字号覆盖, 基础样式写死 px → 切字号一直不变
   v50.48: 侧栏窄、整体偏小 → 数值类改用放大的 --fz-calc-* / --fz-rungq / --fz-lbh 一组,
           并把之前漏掉的 .rung .rq(阶梯止盈价格, 写死 20px) / .ladder-hd .lb 也接上变量 */
#tradesArea .ratio-strip .l{font-size:var(--fz-lbl)}
#tradesArea .ratio-strip .l .dim{font-size:var(--fz-micro)}
#tradesArea .details.grid2 .dcell{padding:10px 16px}
#tradesArea .details.grid2 .k{font-size:var(--fz-calc-k)}
#tradesArea .details.grid2 .v{font-size:var(--fz-calc-v)}
#tradesArea .ladder-hd .lb{font-size:var(--fz-lbh)}
#tradesArea .ladder-hd .ladder-sub{font-size:var(--fz-small)}
#tradesArea .ladder-hd .ladder-note{font-size:var(--fz-micro)}
#tradesArea .rung .rt{font-size:var(--fz-micro)}
#tradesArea .rung .rt b{font-size:var(--fz-lbl)}
#tradesArea .rung .rt .ad{font-size:var(--fz-mid)}
#tradesArea .rung .rq{font-size:var(--fz-rungq)}
#tradesArea .rung .rp{font-size:var(--fz-micro)}
/* v50.47: 同品种多条记录时, 标的下面的合约小字(区分用) */
/* v50.86: 期权买方主表「开仓标的」后面的方向徽章 —— 买 call=多(红) / 买 put=空(青) */
#tradesArea .trades-tbl .u-dir{font-size:var(--fz-micro);font-weight:700;margin-left:5px;
  padding:1px 7px;border-radius:6px;border:1px solid transparent;white-space:nowrap}
#tradesArea .trades-tbl .u-dir.long{color:#ff6b6b;background:rgba(255,107,107,.14);border-color:rgba(255,107,107,.32)}
#tradesArea .trades-tbl .u-dir.short{color:#46d6ea;background:rgba(70,214,234,.13);border-color:rgba(70,214,234,.32)}
[data-theme="light"] #tradesArea .trades-tbl .u-dir.long{color:#e05252;background:rgba(224,82,82,.12);border-color:rgba(224,82,82,.3)}
[data-theme="light"] #tradesArea .trades-tbl .u-dir.short{color:#0e9fc8;background:rgba(14,159,200,.11);border-color:rgba(14,159,200,.3)}
#tradesArea .trades-tbl .u-sub{font-size:var(--fz-micro);color:var(--sub);font-weight:400;
  margin-top:2px;font-family:Consolas,monospace;opacity:.85}
/* v50.82: 开仓标的列限宽 + 合约换行 —— 双买那种一长串合约(3 个 P-100000 之类)会把这一列
   撑到 300px+ , 整张表就超出容器、下面冒出横向滚动条。
   列宽跟随窗口(clamp), 长列表按「每个合约一个整体」换行(不在 lc2701-P-100000 中间断开) */
#tradesArea .trades-tbl th.col-name,
#tradesArea .trades-tbl td.col-name{max-width:clamp(120px, 16vw, 240px);white-space:normal;overflow-wrap:anywhere}
#tradesArea .trades-tbl .u-sub i{display:inline-block;font-style:normal;white-space:nowrap;
  max-width:100%;overflow:hidden;text-overflow:ellipsis;vertical-align:bottom}
#tradesArea .trades-tbl .u-sub i:not(:last-child)::after{content:'/';margin:0 4px;opacity:.5}
/* v50.82: 窄窗口(半屏 / 笔记本)下再收紧一点内边距 —— 8 列 × 8px ≈ 64px,
   刚好能把「整张表比容器宽一点点 → 下面冒横向滚动条」压掉 */
@media (max-width:1200px){
  #tradesArea .trades-tbl th,#tradesArea .trades-tbl td{padding:8px 6px}
  #tradesArea .trades-tbl th.col-name,
  #tradesArea .trades-tbl td.col-name{max-width:clamp(110px, 14vw, 200px)}
}
#fundsArea .chartbox .legend{font-size:var(--fz-legend)}

/* ===== 开仓计算页 字号放大 (变量驱动) ===== */
#calcArea label{font-size:var(--fz-lbl)}
#calcArea .dirrow .dirlabel{font-size:var(--fz-lbl)}
#calcArea .unit-suffix .u{font-size:var(--fz-lbl)}
#calcArea .budgetbar .k{font-size:var(--fz-lbl)}
#calcArea .budgetbar .k .fml{font-size:var(--fz-fml)}
#calcArea .budgetbar .v small{font-size:var(--fz-mid)}
#calcArea .bignum .t{font-size:var(--fz-mid)}
#calcArea .bignum .s{font-size:var(--fz-small)}
#calcArea .ratio-strip .l{font-size:var(--fz-lbl)}
#calcArea .ratio-strip .r small{font-size:var(--fz-mid)}
#calcArea .details .drow{font-size:var(--fz-td2);padding:12px 18px}
#calcArea .drow .k{font-size:var(--fz-mid)}
/* 两列明细在计算器页跟随「字号」设置缩放(标签/数值分别跟 k/v) */
#calcArea .details.grid2 .dcell{padding:10px 16px}
#calcArea .details.grid2 .k{font-size:var(--fz-micro)}
#calcArea .details.grid2 .v{font-size:var(--fz-td2)}
#calcArea .mode small{font-size:var(--fz-micro)}
#calcArea .plans-item .meta{font-size:var(--fz-small)}
#calcArea .plans-empty{font-size:var(--fz-lbl)}
#calcArea .quote .qname{font-size:var(--fz-mid)}
#calcArea .quote .qchg{font-size:var(--fz-lbl)}
#calcArea .ladder-hd .ladder-sub{font-size:var(--fz-small)}
#calcArea .ladder-hd .ladder-note{font-size:var(--fz-micro)}
#calcArea .rung .rt{font-size:var(--fz-micro)}
#calcArea .rung .rt b{font-size:var(--fz-lbl)}
#calcArea .rung .rp{font-size:var(--fz-micro)}
#calcArea .tip{font-size:13.5px}
/* 月度明细限高滚动(记录多时默认只显示最近 5 条, 其余可滚动) */
.tbl-scroll{max-height:420px;overflow-y:auto;overflow-x:auto}
.tbl-scroll tr.hidden{display:none}
/* 图表放大按钮 */
.chartbox .ct{display:flex;align-items:center;gap:8px}
.zoombtn{margin-left:auto;font-size:11.5px}
/* 图表放大(v50.69): 点多了就把画布画宽, 外面套一层可横向滚动 + 一条滑块 */
.zoomscroll{overflow-x:auto;overflow-y:hidden;height:66vh}
.zoominner{position:relative;height:100%}
.zoompan{display:flex;align-items:center;gap:12px;margin-top:10px}
.zoompan-lbl{font-size:var(--fz-small);color:var(--sub);white-space:nowrap}
.zoompan input[type=range]{flex:1;min-width:0;height:20px;accent-color:var(--accent);cursor:pointer}
/* 中国习惯: 盈利=红, 亏损=绿 (与开仓模块一致) */
.tbl .pos{color:var(--bad)}
.tbl .neg{color:var(--good)}
/* 详情面板顶部 meta 里的 <b class="pos/neg"> 不在 .tbl 内, 单独覆盖 */
#tradesArea .pos{color:var(--bad);font-weight:600}
#tradesArea .neg{color:var(--good);font-weight:600}
.tbl .actions{text-align:right}
.tbl .actions button{margin-left:4px}

.fund-grid{display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-bottom:18px}
@media(max-width:900px){.fund-grid{grid-template-columns:1fr}}
.chartbox{background:var(--panel);border:1px solid var(--border);border-radius:18px;
  padding:18px;box-shadow:var(--shadow)}
.chartbox .ct{font-size:13.5px;font-weight:600;letter-spacing:.5px;margin-bottom:8px;
  display:flex;align-items:center;gap:8px;color:var(--text)}
.chartbox .ct .dot{width:8px;height:8px;border-radius:50%;background:var(--accent2)}
/* v50.73: 图例样式改成通用 .legend —— 原来只写了 .chartbox .legend,
   于是放大弹窗 #chartZoomLegend 里的色块 <i> 没有宽高, 在弹窗里根本看不见 */
.legend{display:flex;gap:14px;font-size:11.5px;color:var(--sub);flex-wrap:wrap;margin-bottom:6px}
.legend .lg{display:flex;align-items:center;gap:5px}
.legend .lg i{display:inline-block;width:11px;height:11px;border-radius:3px;flex:none}
/* v50.73: 点图例 = 显示/隐藏对应系列(线条或柱) */
.legend .lg[data-ds]{cursor:pointer;user-select:none;padding:1px 6px;margin:-1px -6px;border-radius:6px;
  transition:background .15s,opacity .15s}
.legend .lg[data-ds]:hover{background:rgba(150,205,175,.14)}
.legend .lg[data-ds]:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.legend .lg[data-ds].off{opacity:.45;text-decoration:line-through}
.legend .lg[data-ds].off i{filter:grayscale(1);opacity:.7}
.chartbox canvas{width:100%!important;height:260px!important}

.modalbg{position:fixed;inset:0;background:var(--modal-mask);z-index:999;
  display:flex;align-items:center;justify-content:center;animation:pop .18s ease}
.modal{background:var(--panel);border:1px solid var(--border);border-radius:18px;
  padding:22px 24px;width:min(480px,90vw);max-height:92vh;overflow:auto;
  box-shadow:var(--shadow);animation:pop .25s cubic-bezier(.16,1,.3,1)}
.modal h3{margin-bottom:16px;font-size:16px;display:flex;align-items:center;gap:8px}
.modal .row2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.modal .modal-actions{display:flex;gap:10px;justify-content:flex-end;margin-top:18px}
.selpill{padding:6px 14px;border-radius:20px;background:var(--panel2);border:1px solid var(--border);
  font-size:12.5px;color:var(--sub);cursor:pointer;transition:.2s}
.selpill.active{background:linear-gradient(135deg,#3ecf8f,#28b470);color:#fff;border:0}

/* 金额自动换算"万"提示 */
.wanhint{font-size:11px;color:var(--sub);margin-top:5px;min-height:15px;letter-spacing:.3px}
.wanhint b{color:var(--accent);font-weight:600}
.wanhint .auto{color:var(--gold)}
input[readonly]{background:var(--panel2);color:var(--sub);cursor:not-allowed}
.autohint{font-size:11px;color:var(--gold);margin-top:3px}

@keyframes pop{0%{transform:scale(.96);opacity:0}100%{transform:scale(1);opacity:1}}
.anim{animation:pop .35s cubic-bezier(.16,1,.3,1)}
</style>
</head>
<body data-theme="dark">
<!-- 数据安全横幅: 数据落在软件目录内时由 checkDataSafety() 显示(非阻塞, 不打断使用) -->
<div id="dataRiskBanner" class="hidden" style="position:fixed;top:0;left:0;right:0;z-index:9999;background:#8c2f2f;color:#fff;padding:9px 14px;font-size:13px;line-height:1.6;display:flex;gap:12px;align-items:center;box-shadow:0 2px 10px rgba(0,0,0,.35)">
  <span style="flex:1">
    <b>⚠ 数据存在软件自己的文件夹里</b>（<span id="dataRiskPath" style="opacity:.85;word-break:break-all"></span>）
    —— 以后更新软件（替换/清理该文件夹）会把记录一起删掉，建议立刻迁到软件目录之外。
  </span>
  <button class="btn xs" id="dataRiskMigrate" style="flex:none">一键迁出</button>
  <button class="btn xs" id="dataRiskLater" style="flex:none">稍后</button>
  <button class="btn xs" id="dataRiskClose" style="flex:none">✕</button>
</div>
<!-- 交易日历年度提醒横幅(v50.80): 当年(或 11 月起的次年)放假安排还没录入时由 checkDataSafety() 显示 -->
<div id="calStaleBanner" class="hidden" style="position:fixed;top:0;left:0;right:0;z-index:9998;background:#8a6a1f;color:#fff;padding:9px 14px;font-size:13px;line-height:1.6;display:flex;gap:12px;align-items:center;box-shadow:0 2px 10px rgba(0,0,0,.35)">
  <span style="flex:1">
    <b>📅 交易日历还没录入 <span id="calStaleYears"></span> 的放假安排</b>
    —— 节假日前后的「平今 / 平昨」会退回「只跳周末」来判，手续费可能算错。等国务院办公厅公布后补一下日历即可。
  </span>
  <button class="btn xs" id="calStaleClose" style="flex:none">知道了</button>
</div>
<div class="app-shell">
  <aside class="side" id="mainTabs">
    <div class="maintab active" data-tab="calc"><span class="mi"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="var(--mk-base)"/><rect x="26" y="10" width="48" height="56" rx="10" fill="none" stroke="var(--mk-main)" stroke-width="8"/><rect x="35" y="18" width="30" height="11" rx="3" fill="var(--mk-acc)"/><rect x="34" y="34" width="13" height="13" rx="1.5" fill="var(--mk-main)"/><rect x="53" y="34" width="13" height="13" rx="1.5" fill="var(--mk-main)"/><rect x="34" y="49" width="13" height="13" rx="1.5" fill="var(--mk-main)"/><rect x="53" y="49" width="13" height="13" rx="1.5" fill="var(--mk-main)"/></svg></span><span class="mt">开仓计算</span><small>期货 · 期权</small></div>
    <div class="maintab" data-tab="trades"><span class="mi"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="var(--mk-base)"/><rect x="26" y="36" width="48" height="11" rx="3" fill="var(--mk-main)"/><rect x="26" y="53" width="30" height="11" rx="3" fill="var(--mk-acc)"/></svg></span><span class="mt">交易记录</span><small>期权买方</small></div>
    <!-- v55.0: 期权买方模拟盘 —— 与实盘同界面同算法, 数据隔离; 图标右下角带「模拟」角标 -->
    <div class="maintab simtab" data-tab="tradesSim"><span class="mi simi"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="var(--mk-base)"/><rect x="26" y="36" width="48" height="11" rx="3" fill="var(--mk-main)" opacity=".55"/><rect x="26" y="53" width="30" height="11" rx="3" fill="var(--mk-main)" opacity=".55"/><circle cx="72" cy="26" r="14" fill="none" stroke="var(--mk-acc)" stroke-width="6"/><path d="M66 26 L71 31 L79 21" fill="none" stroke="var(--mk-acc)" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/></svg><i class="simdot">模拟</i></span><span class="mt">交易记录</span><small>期权买方</small></div>
    <div class="maintab" data-tab="tradesDual"><span class="mi"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="var(--mk-base)"/><rect x="22" y="36" width="26" height="11" rx="3" fill="var(--mk-main)"/><rect x="52" y="36" width="26" height="11" rx="3" fill="var(--mk-acc)"/><rect x="22" y="53" width="56" height="11" rx="3" fill="var(--mk-base)" opacity=".55"/></svg></span><span class="mt">交易记录</span><small>期权双买</small></div>
    <div class="maintab" data-tab="tradesSeller"><span class="mi"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="var(--mk-base)"/><path d="M50 16 L50 34 M41 26 L50 35 L59 26" fill="none" stroke="var(--mk-acc)" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/><rect x="26" y="46" width="48" height="11" rx="3" fill="var(--mk-main)"/></svg></span><span class="mt">交易记录</span><small>期权卖方</small></div>
    <div class="maintab" data-tab="tradesFut"><span class="mi"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="var(--mk-base)"/><rect x="26" y="36" width="30" height="11" rx="3" fill="var(--mk-acc)"/><rect x="26" y="53" width="48" height="11" rx="3" fill="var(--mk-main)"/></svg></span><span class="mt">交易记录</span><small>期货模式</small></div>
    <div class="maintab" data-tab="funds"><span class="mi"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="var(--mk-base)"/><path d="M25 62 L42 48 L57 57 L74 31" fill="none" stroke="var(--mk-main)" stroke-width="11" stroke-linecap="round" stroke-linejoin="round"/><circle cx="75" cy="30" r="7" fill="var(--mk-acc)"/></svg></span><span class="mt">资金曲线</span><small>多策略</small></div>
    <div class="maintab" data-tab="equity"><span class="mi"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="20" y="30" width="12" height="34" rx="2" fill="none" stroke="var(--mk-main)" stroke-width="7"/><rect x="44" y="18" width="12" height="46" rx="2" fill="var(--mk-acc)"/><rect x="68" y="40" width="12" height="24" rx="2" fill="none" stroke="var(--mk-main)" stroke-width="7"/><rect x="16" y="76" width="68" height="7" rx="3.5" fill="var(--mk-base)"/></svg></span><span class="mt">账户K线</span><small>日线 · 月线</small></div>
    <div class="side-extras">
      <button class="side-btn" id="btnTabPrefs" title="侧边栏显示设置：勾选要显示的页面（没勾的只是隐藏入口，数据照常保存）">☰</button>
      <button class="side-btn" id="btnExport" title="导出全部数据（资金曲线 + 期货/期权交易记录（含开平仓时间）+ 监控池 + 复盘笔记 + 计算器最近方案 + 手续费口径 / 统计区间设置）">⬆</button>
      <button class="side-btn" id="btnImport" title="导入备份（合并资金曲线 + 期货/期权交易记录（含开平仓时间）+ 监控池 + 复盘笔记 + 计算器最近方案 + 手续费口径 / 统计区间设置）">⬇</button>
      <button class="side-btn" id="btnDataDir" style="position:relative" title="把数据存到网盘同步文件夹，换电脑不丢记录">⚙<span id="dataRiskDot" class="hidden" style="position:absolute;top:2px;right:2px;width:8px;height:8px;border-radius:50%;background:#e5484d;box-shadow:0 0 0 2px var(--panel)"></span></button>
      <button class="side-btn" id="btnCloud" style="position:relative" title="云端同步：看上次同步时间 / 立即同步">☁<span id="cloudDot" class="hidden" style="position:absolute;top:2px;right:2px;width:8px;height:8px;border-radius:50%;background:#e5484d;box-shadow:0 0 0 2px var(--panel)"></span></button>
      <button class="side-btn" id="btnUpdate" style="position:relative" title="检查更新">⟳<span id="updateDot" class="hidden" style="position:absolute;top:2px;right:2px;width:8px;height:8px;border-radius:50%;background:#e5484d;box-shadow:0 0 0 2px var(--panel)"></span></button>
      <button class="side-btn" id="btnContact" title="联系作者 / 赞赏">💬</button>
    </div>
  </aside>

  <!-- v51.09: 自选列表(只在「开仓计算」页显示) —— 三个模式各自一份, 点一下就直接选中标的 -->
  <aside class="fav-col hidden" id="favCol">
    <div class="fav-hd">自选 <small id="favModeTxt">期货</small></div>
    <div class="fav-list" id="favList"></div>
    <div class="fav-empty" id="favEmpty">还没有自选<br>选好标的后点「＋ 加入自选」</div>
  </aside>
  <div class="main">
  <div class="wrap">

  <header>
    <div class="brand">
      <div class="logo"><span id="logoIco"><svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="#E8EDF2"/><rect x="26" y="10" width="48" height="56" rx="10" fill="none" stroke="#7FA8CC" stroke-width="8"/><rect x="35" y="18" width="30" height="11" rx="3" fill="#E8B255"/><rect x="34" y="34" width="13" height="13" rx="1.5" fill="#7FA8CC"/><rect x="53" y="34" width="13" height="13" rx="1.5" fill="#7FA8CC"/><rect x="34" y="49" width="13" height="13" rx="1.5" fill="#7FA8CC"/><rect x="53" y="49" width="13" height="13" rx="1.5" fill="#7FA8CC"/></svg></span></div>
      <div>
        <h1 id="appTitle">期货开仓计算器</h1>
        <p id="appSubtitle">风控仓位计算 · 盈亏比决策 · 保证金测算</p>
      </div>
    </div>
    <div class="topbtns">
      <div class="fzseg" id="fontSeg" title="界面字号">
        <button data-fz="sm">A-</button>
        <button data-fz="md" class="active">A</button>
        <button data-fz="lg">A+</button>
      </div>
      <button class="iconbtn" id="refreshBtn" title="刷新页面(网络中断/数据异常时点此恢复)">🔄</button>
      <button class="iconbtn" id="pinBtn" title="窗口置顶（始终显示在其他窗口之上）">📌</button>
      <button class="iconbtn" id="themeBtn" title="切换主题">🌙</button>
      <button class="iconbtn" id="exitBtn" title="退出应用">✕</button>
    </div>
  </header>

  <div id="calcArea">
    <div class="modes">
      <div class="mode active" data-mode="futures">期货模式<small>盈亏比决策 · 保证金测算</small></div>
      <div class="mode" data-mode="options">期权买方<small>权利金占用 · 单一方向</small></div>
      <div class="mode" data-mode="dual">期权双买<small>delta 中性 · 翻倍止盈</small></div>
      <div class="mode" data-mode="seller">期权卖方<small>降波收租 · 止盈止损</small></div>
      <div class="mode" data-mode="addon">加仓计算<small>软止损 0.5% · 执行线 1%</small></div>
    </div>

  <div class="grid">
    <!-- 输入区 -->
    <div class="card">
      <h2><span class="dot"></span>开仓参数</h2>

      <label>当前总权益（万元）
        <button class="btn xs ghost" id="btnDefEquity" title="把当前填写的权益保存为默认值，下次打开自动填入" style="margin-left:8px">存为默认</button>
      </label>
      <div class="unit-suffix">
        <input id="equity" type="number" min="0" step="any" placeholder="例如：100（=100 万元）" inputmode="decimal">
        <span class="u">万元</span>
      </div>
      <div class="wanhint" id="wanEquity"></div>
      <div class="tip hidden" id="defEquityHint"></div>

      <div id="futuresFields">
        <label>风险额度（占权益的百分比，单选）
          <button class="btn xs ghost" id="btnDefRisk" title="把当前选中的百分比保存为默认，下次打开自动选中" style="margin-left:8px">设为默认</button>
        </label>
        <select id="riskAmount">
          <option value="0.5">0.5%</option>
          <option value="0.75">0.75%</option>
          <option value="1" selected>1%</option>
          <option value="1.5">1.5%</option>
          <option value="2">2%</option>
          <option value="3">3%</option>
          <option value="4">4%</option>
          <option value="5">5%</option>
        </select>
        <div class="wanhint" id="riskHint" style="color:var(--sub)"></div>

        <label>开仓标的（代码 / 中文搜索）</label>
        <div class="searchbox" style="display:flex;gap:6px;align-items:stretch">
          <input id="cSearch" placeholder="搜索代码/名称，如 rb / 螺纹钢" autocomplete="off" style="flex:1">
          <button class="btn xs ghost" id="favF" title="把当前选中的标的加入自选（三个模式各自独立）">＋ 加入自选</button>
          <div class="slist hidden" id="cList" style="left:0;right:0"></div>
        </div>
        <div class="quote hidden" id="quoteF" title="行情来自新浪财经，约20秒延迟，与交易软件可能存在细微差异；价格自动每10秒刷新">
          <span class="qname" id="qNameF">—</span>
          <span class="qprice" id="qPriceF">—</span>
          <span class="qchg" id="qChgF"></span>
          <button class="qref" id="qRefF">刷新</button>
        </div>

        <!-- v50.70: 合约年月 —— 加入记录时把「合约」与「标的」都拼成年月形式(如 rb2610) -->
        <label>合约年月（可选，如 2610）
          <span class="dim" style="font-weight:400;font-size:var(--fz-small)">填了 → 加入记录的标的与合约都带年月</span>
        </label>
        <input id="futMonth" placeholder="如 2610" maxlength="4" inputmode="numeric" autocomplete="off">

        <div class="dirrow">
          <span class="dirlabel">持仓方向</span>
          <div class="dseg" id="dirSeg">
            <button type="button" class="active" data-dir="long">做多</button>
            <button type="button" data-dir="short">做空</button>
          </div>
        </div>

        <div class="row2">
          <div>
            <label>开仓价</label>
            <div class="unit-suffix">
              <input id="entry" type="number" min="0" step="any" inputmode="decimal" placeholder="0.00">
              <span class="u" id="unitF">—</span>
            </div>
          </div>
          <div>
            <label>保证金率</label>
            <div class="unit-suffix">
              <input id="marginRate" type="number" min="1" max="100" step="any" value="16">
              <span class="u">%</span>
            </div>
          </div>
        </div>

        <div class="row2">
          <div>
            <label>止损价</label>
            <div class="unit-suffix">
              <input id="stop" type="number" min="0" step="any" inputmode="decimal" placeholder="0.00">
              <span class="u">—</span>
            </div>
          </div>
          <div>
            <label>止盈价</label>
            <div class="unit-suffix">
              <input id="target" type="number" min="0" step="any" inputmode="decimal" placeholder="0.00">
              <span class="u">—</span>
            </div>
          </div>
        </div>
        <button class="btn xs ghost" id="btnClearPrices" title="一键清空开仓价、止损价、止盈价，重新输入" style="margin-top:10px">🧹 清空价格</button>
        <div class="tip">合约乘数、保证金占用等数据已内置常用品种，选择标的后自动带出。<b>价格请手动输入最新行情。</b>开仓/止损/止盈价可点输入框上下箭头，按该品种最小变动价位（1 跳）步进调节。</div>
        <div class="wanhint" id="tickHint" style="color:var(--sub)"></div>
      </div>

      <div id="optionsFields" class="hidden">
        <label>开仓标的（搜索 / 选常用）</label>
        <div class="searchbox" style="display:flex;gap:6px;align-items:stretch">
          <input id="cSearchO" placeholder="搜索代码/名称，如 si / 工业硅" autocomplete="off" style="flex:1">
          <button class="btn xs ghost" id="favO" title="把当前选中的标的加入自选（三个模式各自独立）">＋ 加入自选</button>
          <div class="slist hidden" id="cListO" style="left:0;right:0"></div>
        </div>
        <div class="quote hidden" id="quoteO" title="行情来自新浪财经，约20秒延迟，与交易软件可能存在细微差异；价格自动每10秒刷新">
          <span class="qname" id="qNameO">—</span>
          <span class="qprice" id="qPriceO">—</span>
          <span class="qchg" id="qChgO"></span>
          <button class="qref" id="qRefO">刷新</button>
        </div>

        <!-- v51.07: 开仓状态 —— 正常开仓(默认 3%) / 移动止损触发后开仓(默认 0.75%, 止盈 4/8/12/16 倍) -->
        <!-- v53.9: 再加「止盈回归开仓」—— 额度与止盈倍数同移动止损那一档 -->
        <div class="dirrow">
          <span class="dirlabel">开仓状态</span>
          <div class="dseg" id="openStateSegO">
            <button type="button" class="active" data-state="normal">正常开仓</button>
            <button type="button" data-state="trail">移动止损后</button>
            <button type="button" data-state="regress">止盈回归</button>
            <button type="button" data-state="touch">触碰均线</button>
          </div>
        </div>
        <div class="wanhint" id="openStateHintO" style="color:var(--sub)"></div>

        <!-- v50.84: 合约年月与风险额度同一行(与双买一致) -->
        <div class="dual-row">
          <div>
            <label>合约年月</label>
            <input id="optMonth" placeholder="如 2611" maxlength="4" inputmode="numeric" autocomplete="off">
          </div>
          <div>
            <label>风险额度
              <button class="btn xs ghost" id="btnDefRiskO" title="把当前选中的百分比保存为默认，下次打开自动选中" style="margin-left:6px">设为默认</button>
            </label>
            <select id="riskAmountO">
              <option value="0.5">0.5%</option>
              <option value="0.75">0.75%</option>
              <option value="1">1%</option>
              <option value="1.5">1.5%</option>
              <option value="2">2%</option>
              <option value="3" selected>3%</option>
              <option value="4">4%</option>
              <option value="5">5%</option>
            </select>
          </div>
        </div>
        <div class="wanhint" id="riskHintO" style="color:var(--sub)"></div>

        <!-- v50.84: 持仓方向决定买哪条腿 —— 做多 → call(红框), 做空 → put(青框), 与双买同一套腿色 -->
        <div class="dirrow">
          <span class="dirlabel">持仓方向</span>
          <div class="dseg" id="dirSegO">
            <button type="button" class="active" data-dir="long">做多 · 买看涨</button>
            <button type="button" data-dir="short">做空 · 买看跌</button>
          </div>
        </div>

        <div class="leg-card call" id="optLegCard">
          <div class="leg-hd">
            <span class="cp-badge call" id="optLegBadge">CALL</span>
            <span class="leg-name" id="optLegName">看涨腿</span>
            <span class="leg-sub" id="optLegSub">买入 · 标的涨则赚</span>
          </div>
          <div class="dual-leg">
            <div><span class="k">行权价</span>
              <input id="optStrike" type="number" min="0" step="any" inputmode="decimal" placeholder="如 80000"></div>
            <div><span class="k">delta</span>
              <input id="optDelta" type="number" step="0.0001" min="-1" max="1" inputmode="decimal" placeholder="0.30"></div>
            <div><span class="k">期权价格<span class="u" id="unitO">（元/吨）</span></span>
              <input id="entryO" type="number" min="0" step="any" inputmode="decimal" placeholder="0.00"></div>
            <div><span class="k">每手权利金<span class="u">自动</span></span>
              <input id="optPremium" type="number" min="0" step="any" inputmode="decimal" placeholder="自动算"></div>
          </div>
          <!-- 每手权利金 = 期权价格 × 合约乘数(与「交易记录·期权买方」弹窗、期权双买同一口径) -->
          <div class="dual-leg-hint" id="entryOHint"></div>
        </div>
        <div class="tip">开仓金额 = 权益 × 所选百分比。<b>期权价格填行情里的报价</b>（元/吨、元/克 等，<b>不含</b>合约乘数），
          <b>每手权利金 = 期权价格 × 合约乘数</b>，手数 = 预算 ÷ 每手权利金，按权利金全额占用资金。
          合约年月 + 行权价会自动拼出合约代码（做多 → C，做空 → P）。</div>
      </div>

      <!-- ===== 期权双买(v50.59): 同时买入 call 与 put, 两腿 delta 中性 ===== -->
      <div id="dualFields" class="hidden">
        <label>开仓标的（搜索 / 选常用）</label>
        <div class="searchbox" style="display:flex;gap:6px;align-items:stretch">
          <input id="cSearchD" placeholder="搜索代码/名称，如 lc / 碳酸锂" autocomplete="off" style="flex:1">
          <button class="btn xs ghost" id="favD" title="把当前选中的标的加入自选（三个模式各自独立）">＋ 加入自选</button>
          <div class="slist hidden" id="cListD" style="left:0;right:0"></div>
        </div>
        <div class="quote hidden" id="quoteD" title="行情来自新浪财经，约20秒延迟，与交易软件可能存在细微差异">
          <span class="qname" id="qNameD">—</span>
          <span class="qprice" id="qPriceD">—</span>
          <span class="qchg" id="qChgD"></span>
          <button class="qref" id="qRefD">刷新</button>
        </div>

        <div class="dual-row">
          <div>
            <label>合约年月</label>
            <input id="dualMonth" placeholder="如 2611" maxlength="4" inputmode="numeric">
          </div>
          <div>
            <label>风险额度（占权益）</label>
            <select id="riskAmountD">
              <option value="0.5">0.5%</option>
              <option value="0.75">0.75%</option>
              <option value="1">1%</option>
              <option value="1.5">1.5%</option>
              <option value="2">2%</option>
              <option value="3" selected>3%</option>
              <option value="4">4%</option>
              <option value="5">5%</option>
            </select>
          </div>
        </div>
        <div class="wanhint" id="riskHintD" style="color:var(--sub)"></div>

        <!-- v50.61: 开仓时的 IV 与 IV 百分位(不影响测算, 记录在案供复盘) -->
        <div class="dual-row">
          <div>
            <label>当前 IV（%）</label>
            <input id="dualIv" type="number" min="0" step="any" inputmode="decimal" placeholder="如 32.5">
          </div>
          <div>
            <label>当前 IV 百分位（%）</label>
            <input id="dualIvPct" type="number" min="0" max="100" step="any" inputmode="decimal" placeholder="如 92">
          </div>
        </div>

        <!-- v50.66: 两腿拆成两张带颜色的卡片(Call 红 / Put 青), 避免看串行 -->
        <div class="leg-card call">
          <div class="leg-hd"><span class="cp-badge call">CALL</span><span class="leg-name">看涨腿</span>
            <span class="leg-sub">买入 · 标的涨则赚</span></div>
          <div class="dual-leg">
            <div><span class="k">行权价</span><input id="callStrike" type="number" min="0" step="any" inputmode="decimal" placeholder="144000"></div>
            <div><span class="k">delta</span><input id="callDelta" type="number" step="0.01" min="0" max="1" inputmode="decimal" placeholder="0.30"></div>
            <div><span class="k">期权价格<span class="u" id="callPriceUnit"></span></span><input id="callPrice" type="number" min="0" step="any" inputmode="decimal" placeholder="9800"></div>
            <div><span class="k">每手权利金<span class="u">自动</span></span><input id="callPremium" type="number" min="0" step="any" inputmode="decimal" placeholder="9800"></div>
          </div>
          <div class="dual-leg-hint" id="callLegHint">期权价格 = 行情里的单吨/单点报价；每手权利金 = 期权价格 × 期权乘数（两者自动联动）</div>
        </div>

        <div class="leg-card put">
          <div class="leg-hd"><span class="cp-badge put">PUT</span><span class="leg-name">看跌腿</span>
            <span class="leg-sub">买入 · 标的跌则赚</span></div>
          <div class="dual-leg">
            <div><span class="k">行权价</span><input id="putStrike" type="number" min="0" step="any" inputmode="decimal" placeholder="120000"></div>
            <div><span class="k">delta</span><input id="putDelta" type="number" step="0.01" min="-1" max="0" inputmode="decimal" placeholder="-0.30"></div>
            <div><span class="k">期权价格<span class="u" id="putPriceUnit"></span></span><input id="putPrice" type="number" min="0" step="any" inputmode="decimal" placeholder="8500"></div>
            <div><span class="k">每手权利金<span class="u">自动</span></span><input id="putPremium" type="number" min="0" step="any" inputmode="decimal" placeholder="8500"></div>
          </div>
          <div class="dual-leg-hint" id="putLegHint">期权价格 = 行情里的单吨/单点报价；每手权利金 = 期权价格 × 期权乘数（两者自动联动）</div>
        </div>
        <div class="tip">两腿手数按 <b>delta 中性</b> 配比（call手数 × |call delta| = put手数 × |put delta|），合计权利金不超过预算。<b>止盈目标价位</b>按<b>期权价格</b>口径给出：持仓总价值涨到 2 / 3 / 4 / 5 倍权利金时，<b>组合价</b>（两腿按手数合成的价格）与<b>单腿</b>期权价格各要涨到哪。</div>
      </div>
      <!-- v51.06: 加仓计算 —— 只算「这笔加仓最多能占多少权益」 -->
      <!-- ===== 期权卖方(v53.0): 卖出单腿收权利金, 按权利金预算倒推手数 ===== -->
      <div id="sellerFields" class="hidden">
        <label>开仓标的（搜索 / 选常用）</label>
        <div class="searchbox" style="display:flex;gap:6px;align-items:stretch">
          <input id="cSearchS" placeholder="搜索代码/名称，如 rb / 螺纹钢" autocomplete="off" style="flex:1">
          <button class="btn xs ghost" id="favS" title="把当前选中的标的加入自选（各模式独立）">＋ 加入自选</button>
          <div class="slist hidden" id="cListS" style="left:0;right:0"></div>
        </div>
        <div class="quote hidden" id="quoteS" title="行情来自新浪财经，约20秒延迟；价格每10秒刷新">
          <span class="qname" id="qNameS">—</span>
          <span class="qprice" id="qPriceS">—</span>
          <span class="qchg" id="qChgS"></span>
          <button class="qref" id="qRefS">刷新</button>
        </div>

        <div class="dual-row">
          <div>
            <label>合约年月</label>
            <input id="optMonthS" placeholder="如 2611" maxlength="4" inputmode="numeric" autocomplete="off">
          </div>
          <div>
            <label>风险额度</label>
            <select id="riskAmountS">
              <option value="0.5">0.5%</option>
              <option value="1">1%</option>
              <option value="1.5">1.5%</option>
              <option value="2">2%</option>
              <option value="3" selected>3%</option>
              <option value="4">4%</option>
              <option value="5">5%</option>
            </select>
          </div>
        </div>

        <div class="dual-row">
          <div>
            <label title="权利金跌到这个比例就平仓止盈">止盈比例</label>
            <select id="tpPctS">
              <option value="50">50% 就走</option>
              <option value="67" selected>67% 就走</option>
              <option value="75">75% 就走</option>
            </select>
          </div>
          <div>
            <label title="权利金涨到这个比例就平仓止损">止损比例</label>
            <select id="slPctS">
              <option value="50">50%（1.5 倍）</option>
              <option value="67">67%（1.67 倍）</option>
              <option value="80">80%（1.8 倍）</option>
              <option value="100" selected>100%（2 倍）</option>
            </select>
          </div>
        </div>
        <div class="tsdefault-row">
          <button type="button" class="btn xs ghost" id="btnSaveTsDefault"
                  title="把当前止盈/止损比例记为本机默认，下次打开计算器自动带出；只影响计算器，不改已存的交易记录">⭐ 存为默认</button>
          <span class="tsdefault-hint" id="tsDefaultHint"></span>
        </div>
        <div class="wanhint" id="sellerHintS" style="color:var(--sub)"></div>

        <!-- 方向: 做空·卖看涨(C) / 做多·卖看跌(P) -->
        <div class="dirrow">
          <span class="dirlabel">持仓方向</span>
          <div class="dseg" id="dirSegS">
            <button type="button" class="active" data-dir="call">做空 · 卖看涨</button>
            <button type="button" data-dir="put">做多 · 卖看跌</button>
          </div>
        </div>

        <div class="leg-card call" id="selLegCard">
          <div class="leg-hd">
            <span class="cp-badge call" id="selLegBadge">CALL</span>
            <span class="leg-name" id="selLegName">看涨腿 · 卖出</span>
            <span class="leg-sub" id="selLegSub">标的不涨则赚 · 收权利金</span>
          </div>
          <div class="dual-leg">
            <div><span class="k">行权价</span>
              <input id="optStrikeS" type="number" min="0" step="any" inputmode="decimal" placeholder="如 3600"></div>
            <div><span class="k">delta</span>
              <input id="optDeltaS" type="number" step="0.0001" min="-1" max="1" inputmode="decimal" placeholder="-0.28"></div>
            <div><span class="k">期权价格<span class="u" id="unitS">（元/吨）</span></span>
              <input id="entryS" type="number" min="0" step="any" inputmode="decimal" placeholder="0.00"></div>
            <div><span class="k">每手权利金<span class="u">自动</span></span>
              <input id="optPremiumS" type="number" min="0" step="any" inputmode="decimal" placeholder="自动算"></div>
            <div><span class="k">每手保证金<span class="u">元 · 手填</span></span>
              <input id="marginPerLotS" type="number" min="0" step="any" inputmode="decimal"
                     placeholder="按券商填" title="券商软件里的「每手保证金」。不填则按 行权价 × 乘数 × 16% 估算"></div>
            <div><span class="k">占用权益<span class="u">自动</span></span>
              <input id="marginPctS" type="text" readonly placeholder="测算后显示"
                     title="占用保证金 ÷ 总权益；超过 50% 会标橙提醒"></div>
          </div>
          <div class="dual-leg-hint" id="entrySHint"></div>
        </div>
        <div class="tip">卖方是<b>收</b>权利金，手数 = 可投入金额 ÷ 每手权利金（= 期权价格 × 乘数）。
          <b>止盈价 / 止损价都是权利金报价</b>：止盈 67% → 权利金跌到 33% 就平；止损 100% → 涨到 2 倍就平。
          <b>每手保证金按券商实际值填</b>（不填才用 行权价 × 乘数 × 16% 估），占用超过权益一半会提醒。</div>
      </div>

      <div id="addonFields" class="hidden">
        <label>加仓位置</label>
        <span class="seg pick" id="addonPos" role="group" aria-label="加仓位置">
          <button type="button" class="pick-opt active" data-pos="soft" aria-pressed="true">软止损加仓 · 0.5%</button>
          <button type="button" class="pick-opt" data-pos="exec" aria-pressed="false">执行线加仓 · 1%</button>
        </span>
        <div class="tip" style="margin-top:12px">
          加仓额度 = <b>当前权益 × 档位比例</b>（软止损 0.5% / 执行线 1%），与开仓计算器同一「风险额度」口径 ——
          算出来的是这笔加仓<b>最多能亏多少</b>，不动原有持仓的预算。
        </div>
      </div>
    </div>

    <!-- 结果区 -->
    <div class="card results">
      <h2><span class="dot"></span>测算结果</h2>
      <div id="empty" class="tip" style="text-align:center;padding:34px 16px">
        请填写左侧参数，结果将实时计算显示
      </div>

      <div id="resultF" class="hidden">
        <div class="ratio-strip anim">
          <span class="l">开仓额度 · 当前风险额度</span>
          <span class="badge good" id="rIvBadgeF"><span class="ico">◈</span>权益 × 1%</span>
        </div>
        <div class="budgetbar anim">
          <span class="k">可投入开仓金额（预算）<span class="fml" id="rFormulaF"></span></span>
          <span class="v money" id="rBudgetF">—</span>
        </div>
        <div class="hud">
          <div class="bignum anim">
            <div class="t">建议最大开仓手数</div>
            <div class="n" id="rLotsF">—</div>
            <div class="s">手 · 按风险金额倒推</div>
          </div>
          <div class="bignum anim">
            <div class="t">盈亏比</div>
            <div class="n" id="rRatioF">—</div>
            <div class="s">止盈距离 ÷ 止损距离</div>
          </div>
        </div>
        <div class="ratio-strip anim" id="rBadgeWrap">
          <span class="l" id="rBadgeLabel">决策建议</span>
          <span class="badge good hidden" id="rBadgeGood"><span class="ico">✓</span>可以参与</span>
          <span class="badge bad hidden" id="rBadgeBad"><span class="ico">✕</span>不建议参与</span>
        </div>
        <div class="warnbox hidden" id="rWarn"></div>
        <div class="details grid2 anim" id="rDetailF">
          <div class="dcell"><span class="k">开仓标的</span><span class="v" id="rContractF">—</span></div>
          <div class="dcell"><span class="k">合约乘数</span><span class="v" id="rMultF">—</span></div>
          <div class="dcell"><span class="k" title="开仓价 × 乘数 × 16%">每手保证金（参考占用）</span><span class="v money" id="rMarginF">—</span></div>
          <div class="dcell"><span class="k" title="止损价差 × 乘数">每手风险金额</span><span class="v money good" id="rRiskF">—</span></div>
          <div class="dcell"><span class="k" title="止盈价差 × 乘数">每手止盈金额</span><span class="v money bad" id="rRewardF">—</span></div>
          <div class="dcell"><span class="k" title="每手风险 × 手数，≤ 预算">实际最大风险金额</span><span class="v money good" id="rRiskUsedF">—</span></div>
          <div class="dcell"><span class="k" title="每手止盈 × 手数">按最大手数止盈可盈利</span><span class="v money bad" id="rMaxRewardF">—</span></div>
          <div class="dcell"><span class="k" title="每手保证金 × 手数">最大占用保证金</span><span class="v money gold" id="rMarginUsedF">—</span></div>
        </div>
        <!-- v50.95: 手续费(开仓 / 平仓 / 往返) + 含费口径的最大亏损与止盈净利 -->
        <div id="rFeeF" class="anim"></div>
        <div class="anim" style="margin-top:12px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <button class="btn xs cyan" id="btnAddToTrade" title="把当前开仓价/止损价/止盈价与上面的测算结果一键写入「交易记录：期货模式」；上面填了合约年月，合约与标的都会带上（如 rb2610）">📥 加入记录</button>
          <span class="dim" style="font-size:11.5px">写入「交易记录：期货模式」；标的默认取品种代码，可在记录里点 ✎ 补月份</span>
        </div>
        <!-- 阶梯止盈: 以止损价差为 1R, 2R~5R 逐级目标价 (独立方块) -->
        <div class="ladder-block anim" id="rLadderF">
          <div class="ladder-hd">
            <span class="lb">🪜 阶梯止盈参考<span class="ladder-sub" id="rLadderDirF"></span></span>
            <span class="ladder-note" id="rLadderNoteF"></span>
          </div>
          <div class="ladder-grid" id="rLadderGridF"></div>
        </div>
      </div>

      <div id="resultO" class="hidden">
        <div class="ratio-strip anim">
          <span class="l">开仓额度</span>
          <span class="badge good" id="rIvBadge"><span class="ico">◈</span>固定 权益 × 3%</span>
        </div>
        <div class="budgetbar anim" style="margin-top:14px">
          <span class="k">可投入开仓金额</span>
          <span class="v money" id="rBudgetO">—</span>
        </div>
        <div class="hud" style="margin-top:16px">
          <div class="bignum anim">
            <div class="t">建议最大开仓手数</div>
            <div class="n" id="rLotsO">—</div>
            <div class="s">手 · 按权利金（=最大亏损）倒推</div>
          </div>
          <div class="bignum anim">
            <div class="t">每手权利金（报价 × 乘数）</div>
            <div class="n" id="rPremiumO" style="font-size:30px">—</div>
            <div class="s" id="rPremSubO">1 手价格 · 含合约乘数</div>
          </div>
        </div>
        <div class="details grid2 anim" id="rDetailO" style="margin-top:16px">
          <div class="dcell"><span class="k">开仓标的</span><span class="v" id="rContractO">—</span></div>
          <div class="dcell"><span class="k">合约</span><span class="v" id="rCodeO">—</span></div>
          <div class="dcell"><span class="k">期权合约乘数</span><span class="v" id="rMultO">—</span></div>
          <div class="dcell"><span class="k" title="行情里的期权报价(不含乘数)">期权价格（报价）</span><span class="v" id="rEntryO">—</span></div>
          <div class="dcell"><span class="k">delta</span><span class="v" id="rDeltaO">—</span></div>
          <div class="dcell"><span class="k" title="权利金 × 手数">占用资金</span><span class="v money gold" id="rFundsO">—</span></div>
        </div>
        <!-- v50.95: 手续费(开仓 / 平仓 / 往返) + 含费最大亏损(权利金 + 往返费) -->
        <div id="rFeeO" class="anim"></div>
        <!-- v50.84/90: 期权止盈目标价位(2× / 3× / 4× / 6× 当前期权价格), 与双买共用一套表格样式 -->
        <div id="rTargetsO" class="anim" style="margin-top:16px"></div>
        <div class="opt-actions anim">
          <button class="btn cyan sm" id="btnAddOpt" title="把这次测算写入「交易记录 · 期权买方」的开仓记录，并跳过去">📥 加入记录</button>
          <!-- v55.0: 同一份测算存到「模拟盘」——字段算法一样, 只是 mode 不同, 不占实盘统计 -->
          <button class="btn sm simbtn" id="btnAddOptSim" title="把这次测算写入「交易记录 · 期权买方（模拟盘）」—— 数据与实盘分开, 不影响实盘盈亏">📥 加入记录（模拟盘）</button>
          <span class="tip" style="margin:0">写入后可在交易记录里补备注 / 平仓；合约代码由「合约年月 + 行权价」自动拼出</span>
        </div>
        <div class="warnbox hidden" id="rWarnO"></div>
        <div class="tip">期权买入不占用保证金，资金按权利金全额占用。期权乘数请以交易所最新规定为准。</div>
      </div>

      <!-- 期权双买 测算结果(v50.59) -->
      <div id="resultD" class="hidden">
        <div class="ratio-strip anim">
          <span class="l">开仓额度 · 当前风险额度</span>
          <span class="badge good" id="rIvBadgeD"><span class="ico">◈</span>权益 × 3%</span>
        </div>
        <div class="budgetbar anim">
          <span class="k">可投入开仓金额（预算）</span>
          <span class="v money" id="rBudgetD">—</span>
        </div>
        <div class="hud">
          <div class="bignum anim cp-call">
            <div class="t">Call 手数</div>
            <div class="n" id="rQtyCD">—</div>
            <div class="s">按 delta 中性配比</div>
          </div>
          <div class="bignum anim cp-put">
            <div class="t">Put 手数</div>
            <div class="n" id="rQtyPD">—</div>
            <div class="s">按 delta 中性配比</div>
          </div>
        </div>
        <!-- v50.81: 配比优先 —— 预算没用完时说明白为什么(否则会以为算错了) -->
        <div id="rQtyHintD" class="tip" style="margin-top:8px"></div>
        <div id="rTargetsD" style="margin-top:16px"></div>
        <div class="details grid2 anim" id="rDetailD" style="margin-top:16px">
          <div class="dcell"><span class="k">开仓标的 / 合约</span><span class="v" id="rContractD">—</span></div>
          <div class="dcell"><span class="k" title="两腿 delta 相加, 越接近 0 越中性">两腿净 delta（越接近 0 越中性）</span><span class="v" id="rDeltaD">—</span></div>
          <div class="dcell"><span class="k">期权价格（Call / Put）</span><span class="v" id="rPriceD">—</span></div>
          <div class="dcell"><span class="k">每手权利金（Call / Put）</span><span class="v" id="rPremPerLotD">—</span></div>
          <div class="dcell"><span class="k">当前 IV（开仓时）</span><span class="v" id="rIvD">—</span></div>
          <div class="dcell"><span class="k">当前 IV 百分位</span><span class="v" id="rIvPctD">—</span></div>
        </div>
        <!-- v50.95: 手续费(两腿开仓 / 往返) + 含费实际付出 -->
        <div id="rFeeD" class="anim"></div>
        <div class="warnbox hidden" id="rWarnD"></div>
        <div style="display:flex;align-items:center;gap:8px;margin-top:14px;flex-wrap:wrap">
          <button class="btn xs cyan" id="btnAddDual" title="把这次测算的 call / put 两条腿一键写入「交易记录：期权双买」">📥 加入记录</button>
        </div>
        <div class="tip">双买 = 同时买入 call 与 put。上涨时 put 归零、全靠 call 腿撑；下跌时反过来。「止盈目标价位」那张表里：<b>组合价</b>是把两腿报价按手数合成的一个价格（如 3 手 call + 5 手 put 就是 3×call + 5×put），看它涨到 N 倍是多少；<b>Call / Put 目标价</b>是单腿期权价格（与左侧「期权价格」同一口径，假设一腿归零、另一腿独撑）。</div>
      </div>

      <!-- v51.06: 加仓计算的结果(内容由 renderAddon 整块生成) -->
      <!-- 期权卖方 测算结果(v53.0) -->
      <div id="resultS" class="hidden">
        <div class="ratio-strip anim">
          <span class="l">开仓额度</span>
          <span class="badge good" id="rIvBadgeS"><span class="ico">◈</span>权益 × 3%</span>
        </div>
        <div class="budgetbar anim" style="margin-top:14px">
          <span class="k">可投入开仓金额</span>
          <span class="v money" id="rBudgetS">—</span>
        </div>
        <div class="hud" style="margin-top:16px">
          <div class="bignum anim">
            <div class="t">建议最大开仓手数</div>
            <div class="n" id="rLotsS">—</div>
            <div class="s">手 · 按权利金预算倒推</div>
          </div>
          <div class="bignum anim">
            <div class="t">预计收取权利金</div>
            <div class="n" id="rPremS" style="font-size:30px">—</div>
            <div class="s" id="rPremSubS">手数 × 每手权利金</div>
          </div>
        </div>
        <div class="details grid2 anim" id="rDetailS" style="margin-top:16px">
          <div class="dcell"><span class="k">开仓标的</span><span class="v" id="rContractS">—</span></div>
          <div class="dcell"><span class="k">合约</span><span class="v" id="rCodeS">—</span></div>
          <div class="dcell"><span class="k">方向</span><span class="v" id="rDirS">—</span></div>
          <div class="dcell"><span class="k">每手权利金</span><span class="v" id="rPerLotS">—</span></div>
          <div class="dcell"><span class="k">盈亏比</span><span class="v" id="rRrS">—</span></div>
          <div class="dcell"><span class="k" title="每手保证金（你填的值）× 建议手数；没填才按 行权价 × 乘数 × 16% 估">占用保证金</span><span class="v" id="rMarginS">—</span></div>
        </div>
        <!-- v53.2: 止盈/止损独立成块（跟买方「阶梯止盈」一样的分量），两个价位一眼看到 -->
        <div id="rTargetsS" class="anim" style="margin-top:16px"></div>
        <div id="rFeeS" class="anim"></div>
        <div class="opt-actions anim">
          <button class="btn cyan sm" id="btnAddSeller" title="把这次测算写入「交易记录 · 期权卖方」的卖出开仓记录">📥 加入记录</button>
          <span class="tip" style="margin:0">写入后可在交易记录里补备注 / 平仓；方向为「卖出开仓」</span>
        </div>
        <div class="warnbox hidden" id="rWarnS"></div>
        <div class="tip">卖家收益有限（最多收全部权利金）、风险大 —— 手数按权利金预算倒推，
          所以止损 100% 时最大亏损正好等于「可投入开仓金额」。保证金请另按券商要求核对。</div>
      </div>

      <div id="resultA" class="hidden"></div>

      <!-- 最近保存的方案 (期货/期权买方/期权双买 各自独立, 各最多10组, 一键调出) -->
      <div id="recentPlans" class="hidden" style="border-top:1px dashed var(--border);padding-top:14px;margin-top:2px">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap">
          <span style="font-size:12.5px;color:var(--sub);letter-spacing:.5px">最近方案 <small style="opacity:.75">（最多保留最近 10 组）</small></span>
          <button class="btn xs gold" id="btnSavePlan" style="margin-left:auto" title="保存当前参数为方案，点「调出」一键恢复并重算">💾 保存当前方案</button>
        </div>
        <div id="planList" style="display:flex;flex-direction:column;gap:6px"></div>
      </div>
    </div>
  </div>

  <footer>数据仅供风控参考，不构成投资建议 · 保证金率与乘数以交易所最新公告为准<br>本应用本地运行，数据不出本机</footer>
  </div><!-- /calcArea -->

  <!-- ============================================================ -->
  <!-- 资金曲线模块                                                  -->
  <!-- ============================================================ -->
  <div id="fundsArea" class="hidden">
    <div class="funds-bar">
      <div class="funds-label">策略</div>
      <div class="seg" id="stratSeg">
        <button class="active" data-strategy="期权买方">期权买方</button>
        <button data-strategy="期货">期货</button>
        <button data-strategy="期权双买">期权双买</button>
        <button data-strategy="combined">汇总</button>
      </div>
      <!-- 各策略累计提现(出金) 展示 -->
      <div id="withdrawBox" class="withdraw-box">
        <span class="w-lbl">提现</span>
        <span class="wchip" id="wdAbe">期权买方 ¥0</span>
        <span class="wchip" id="wdWk">期货 ¥0</span>
        <span class="wchip" id="wdDual">期权双买 ¥0</span>
        <span class="wchip" id="wdAll">汇总 ¥0</span>
      </div>
      <div style="margin-left:auto;display:flex;gap:6px;align-items:center;flex-wrap:nowrap">
        <button class="btn danger sm" id="btnClearAll" title="一键清除资金曲线的月度记录（交易记录 / 监控池 / 复盘不受影响）">🗑 清除资金曲线</button>
        <button class="btn primary sm" id="btnAddRecord">＋ 记录月度</button>
        <input type="file" id="importFile" accept=".opcalc,.json,application/json" class="hidden">
      </div>
    </div>

    <!-- 月度明细表 -->
    <div class="card" style="margin-bottom:18px">
      <h2 style="display:flex;align-items:center;gap:10px"><span class="dot"></span><span id="monthlyTitle">期权买方 · 月度明细</span>
        <button class="btn sm" id="btnShowAllFunds" style="margin-left:auto" title="记录较多时默认只显示最近 5 条">显示全部</button>
      </h2>
      <div class="tbl-scroll">
        <table class="tbl" id="tblMonthly">
          <thead><tr>
            <th class="sortable" id="thSortMonthly">年月 <span class="sort-arrow">↓</span></th>
            <th class="num">月初权益</th>
            <th class="num">本月末权益</th>
            <th class="num">出入金</th>
            <th class="num">本月现金</th>
            <th class="num">本月盈亏</th>
            <th class="num">本月收益率</th>
            <th>备注</th>
            <th class="actions">操作</th>
          </tr></thead>
          <tbody></tbody>
        </table>
      </div>
      <div id="monthlyEmpty" class="tip" style="text-align:center;padding:30px">暂无记录，点击「＋ 记录月度」开始</div>
    </div>

    <!-- 年度汇总表 -->
    <div class="card" style="margin-bottom:18px">
      <h2><span class="dot"></span><span id="yearlyTitle">期权买方 · 年度汇总</span></h2>
      <div style="overflow-x:auto">
        <table class="tbl" id="tblYearly">
          <thead><tr>
            <th class="sortable" id="thSortYearly">年份 <span class="sort-arrow">↓</span></th>
            <th class="num">年初权益</th>
            <th class="num">年末权益</th>
            <th class="num">总出入金</th>
            <th class="num">年度总盈亏</th>
            <th class="num">年化收益率</th>
            <th class="num">记录月数</th>
          </tr></thead>
          <tbody></tbody>
        </table>
      </div>
      <div id="yearlyEmpty" class="tip" style="text-align:center;padding:24px">仅在录入 2 个月以上时显示年度汇总</div>
    </div>

    <!-- 仪表盘 / 图表区 -->
    <div class="fund-grid">
      <div class="chartbox">
        <div class="ct"><span class="dot"></span><span id="chartMonthlyTitle">期权买方 · 月收益图</span>
          <button class="btn sm zoombtn" data-zoom="monthly" title="放大查看">⤢ 放大</button></div>
        <div class="legend" id="chartMonthlyLegend">
          <span class="lg" data-ds="0" role="button" tabindex="0" title="点击隐藏 / 显示「本月末权益」柱"><i style="background:#a58ae0"></i>本月末权益（扣掉出入金之后）</span>
          <span class="lg" data-ds="1" role="button" tabindex="0" title="点击隐藏 / 显示「本月盈亏」柱"><i style="background:#e78fb5"></i>本月盈亏</span>
          <span class="lg" data-ds="2" role="button" tabindex="0" title="点击隐藏 / 显示「本月收益率」折线"><i style="background:#e2c985"></i>本月收益率（折线，右轴）</span>
        </div>
        <canvas id="chartMonthly"></canvas>
      </div>
      <div class="chartbox">
        <div class="ct"><span class="dot"></span><span id="chartYearlyTitle">期权买方 · 年盈亏分析</span>
          <button class="btn sm zoombtn" data-zoom="yearly" title="放大查看">⤢ 放大</button></div>
        <div class="legend" id="chartYearlyLegend">
          <span class="lg" data-ds="0" role="button" tabindex="0" title="点击隐藏 / 显示「年末权益」柱"><i style="background:#a58ae0"></i>年末权益</span>
          <span class="lg" data-ds="1" role="button" tabindex="0" title="点击隐藏 / 显示「年度总盈亏」柱"><i style="background:#e78fb5"></i>年度总盈亏</span>
          <span class="lg" data-ds="2" role="button" tabindex="0" title="点击隐藏 / 显示「年化收益率」折线"><i style="background:#e2c985"></i>年化收益率（折线，右轴）</span>
        </div>
        <canvas id="chartYearly"></canvas>
      </div>
    </div>
  </div><!-- /fundsArea -->

  <!-- ============================ 账户K线 v51.15 ============================ -->
  <div id="equityArea" class="hidden">
    <div class="wrap">
      <div class="eq-top">
        <div class="eq-title">账户权益<small>收盘价口径</small></div>
        <span class="segbar" title="周期：日线看本月每个交易日，月线看历史每月">
          <span class="seg" id="eqPeriodSeg" role="group" aria-label="周期">
            <button type="button" class="fee-opt active" data-p="day" aria-pressed="true">日线</button>
            <button type="button" class="fee-opt" data-p="month" aria-pressed="false">月线</button>
          </span>
        </span>
        <span class="spacer"></span>
        <button class="btn xs ghost" id="btnEqDelete" title="删除当前选中那一天的记录">删除当天</button>
        <button class="btn xs" id="btnEqRecord">录入收盘</button>
      </div>
      <div id="eqBody"></div>
    </div>
  </div>

  <!-- 录入弹窗 -->
  <div class="modal-bg hidden" id="eqModalBg">
    <div class="modal" style="max-width:420px">
      <div class="m-hd"><b id="eqModalTitle">录入今日收盘</b>
        <button class="xbtn" id="eqModalX" aria-label="关闭">×</button></div>
      <div class="m-body" style="display:grid;gap:10px">
        <label>日期<input id="eqDate" type="date"></label>
        <label>收盘权益（元）<input id="eqEquity" type="number" step="0.01" min="0" inputmode="decimal" placeholder="券商 App 上的动态权益"></label>
        <label>可用资金（元）<input id="eqAvailable" type="number" step="0.01" min="0" inputmode="decimal" placeholder="可留空"></label>
        <label>账户变动（元）<input id="eqFlow" type="number" step="0.01" inputmode="decimal" placeholder="入金填正数、提现填负数，没有就留空"></label>
        <label>备注<input id="eqNote" placeholder="选填"></label>
        <div class="tip" style="margin:0"><b>15:00 收盘后</b>就能录，填 App 上显示的动态权益（收盘价口径）；过了 16:00 结算后会变成结算价口径。
          <br><b>账户变动</b>：当天入金填正数、提现填负数 —— 它只影响资金，不算盈亏，日涨跌会自动剔除。</div>
      </div>
      <div class="m-ft">
        <button class="btn ghost" id="eqModalCancel">取消</button>
        <button class="btn" id="eqModalSave">保存</button>
      </div>
    </div>
  </div>

  <!-- ============================ 期权交易记录 ============================ -->
  <div id="tradesArea" class="hidden">
    <div class="wrap">
      <!-- v55.0: 模拟盘横幅 —— 只在模拟盘 tab 显示, 进页面第一眼就知道这不是实盘 -->
      <div class="sim-banner hidden" id="simBanner">
        <span class="sbdot"></span>
        <span>模拟盘 · 虚拟资金练习记录，<b>不计入实盘盈亏与统计</b></span>
      </div>
      <header class="trades-header">
        <div class="trades-toolbar">
          <!-- 筛选开关统一成按钮外观(v50.55): 与右边「🙈 隐藏统计」同款 .btn.xs.ghost 尺寸/圆角 -->
          <label class="chk tgl" id="onlyOpenLbl"><input type="checkbox" id="tradesOnlyOpen"><span class="tgl-txt">只展示未平仓</span></label>
          <!-- 统计卡片显示/隐藏(v50.55): 状态存 localStorage, 下次打开保持上次的选择 -->
          <button class="btn xs ghost" id="btnToggleStats" title="隐藏顶部统计卡片与「统计区间」设置行（状态会记住）">🙈 隐藏统计与区间</button>
          <!-- 手续费口径(v50.70): 只影响「净盈亏」列, 不改动原始平仓盈亏
               v50.71: 原来是个 <select> 下拉框, 选项藏起来了 → 改成把两个选项直接平铺出来 -->
          <span class="segbar" id="feeSeg" title="手续费口径：影响主表「净盈亏」列与统计卡的「净盈亏比」（净盈亏 = 平仓盈亏 − 手续费）">
            <span class="fee-lbl">手续费</span>
            <span class="seg" role="group" aria-label="手续费口径">
              <button type="button" class="fee-opt active" data-fee="ex" aria-pressed="true">交易所 + 0.01</button>
              <button type="button" class="fee-opt" data-fee="off" aria-pressed="false">不计算</button>
            </span>
          </span>
          <!-- v50.88: 当前权益(用户手填, 万元) —— 用来自动算下面风险条里的「风险比例」
               = 未平仓最大亏损 ÷ 当前权益; 与计算器里的权益一样按「万元」填 -->
          <span class="eqbar" id="curEqBar" title="当前账户权益（万元）：用来自动算下方「风险比例」= 未平仓最大亏损 ÷ 当前权益（状态会记住）">
            <span class="fee-lbl">当前权益</span>
            <input id="curEquity" type="number" min="0" step="any" inputmode="decimal" placeholder="如 120">
            <span class="eq-u">万</span>
          </span>
          <span class="spacer"></span>
          <button class="btn xs rose" id="btnNewOpen">➕ 新建开仓</button>
        </div>
      </header>
      <!-- 统计区间(v50.76): 三个模式共用; 选好后统计卡与下方主表一起收窄到该区间 -->
      <div id="rangeBar">
        <span class="segbar" title="统计区间：统计卡片与下方主表一起收窄到这段时间内的记录">
          <span class="fee-lbl">统计区间</span>
          <span class="seg" id="rangeSeg" role="group" aria-label="统计区间">
            <button type="button" class="fee-opt" data-range="1m" aria-pressed="false">近一月</button>
            <button type="button" class="fee-opt" data-range="3m" aria-pressed="false">近三月</button>
            <button type="button" class="fee-opt" data-range="1y" aria-pressed="false">近一年</button>
            <button type="button" class="fee-opt" data-range="ytd" aria-pressed="false">今年以来</button>
            <button type="button" class="fee-opt active" data-range="all" aria-pressed="true">全部</button>
          </span>
        </span>
        <span class="segbar" title="区间口径：按「开仓时间」还是「最后一笔平仓时间」判断这条记录是否落在区间内">
          <span class="seg" id="basisSeg" role="group" aria-label="区间口径">
            <button type="button" class="fee-opt active" data-basis="open" aria-pressed="true">按开仓时间</button>
            <button type="button" class="fee-opt" data-basis="close" aria-pressed="false">按平仓时间</button>
          </span>
        </span>
        <!-- v51.14: 统计口径(按开仓状态) —— 只换上方统计卡与品种统计的数字, 不收窄下方主表; 仅期权买方有 -->
        <span class="segbar" id="stateSegBar" title="统计口径：只影响上方统计卡与品种统计的数字，不收窄下方主表（仅期权买方有开仓状态）">
          <span class="fee-lbl">统计口径</span>
          <span class="seg" id="stateSeg" role="group" aria-label="统计口径">
            <button type="button" class="fee-opt active" data-state="all" aria-pressed="true">按全部开仓计算</button>
            <button type="button" class="fee-opt" data-state="normal" aria-pressed="false">按正常开仓计算</button>
            <button type="button" class="fee-opt" data-state="trail" aria-pressed="false">按移动止损开仓计算</button>
            <button type="button" class="fee-opt" data-state="regress" aria-pressed="false">按止盈回归开仓计算</button>
            <button type="button" class="fee-opt" data-state="touch" aria-pressed="false">按触碰均线开仓计算</button>
          </span>
        </span>
      </div>
      <!-- v51.14: 区间说明单独一行 —— 挤在 #rangeBar 里会让加了「统计口径」的工具条掉到第 3 行 -->
      <div class="range-note-row" id="rangeNoteRow"><span class="range-note" id="rangeNote"></span></div>
      <!-- 交易统计卡片(v50.53): 全部按主表「记录」统计(一条记录=一笔), 不看分表逐笔操作 -->
      <div class="stat-cards" id="tradeStats"></div>
      <!-- v50.78: 未平仓头寸风险汇总(占用资金 / 理论最大亏损)。不受统计区间与搜索影响 -->
      <div class="riskbar hidden" id="openRisk"></div>
      <div class="trades-layout" data-tm="options">
        <div class="trades-main">
          <div class="card results">
            <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px">
              <h2 style="margin:0;flex:1;min-width:0"><span class="dot"></span><span id="mainTableTitle">期权交易</span><span id="mainTableOrder">(按开仓时间倒序, 最近在最上, 默认 10 条)</span></h2>
              <span id="tradesSearchHint" class="dim" style="font-size:12px;flex:none"></span>
              <button class="btn xs ghost" id="btnShowAllTrades" hidden style="flex:none" title="默认只显示最近 10 条, 点此展开全部">显示全部</button>
              <input id="tradesSearch" type="text" autocomplete="off" spellcheck="false"
                     placeholder="搜索 标的 / 合约 / 状态 / 日期" style="width:240px;flex:none">
              <button class="btn xs ghost" id="tradesSearchClear" hidden style="flex:none">清除</button>
            </div>
            <div class="tblwrap">
              <table class="tbl trades-tbl" id="tradesTable">
                  <thead><tr>
            <th class="th-sort col-name" data-sort="underlying" title="点击排序：升序 → 降序 → 恢复默认">开仓标的</th>
            <th class="th-sort" data-sort="direction" title="点击排序：升序 → 降序 → 恢复默认">方向</th>
            <th class="th-sort col-openstate" data-sort="open_state" title="点击排序：正常开仓 / 移动止损触发后开仓 / 止盈回归开仓 / 触碰均线开仓（仅期权买方有）">开仓状态</th>
            <th class="th-sort" data-sort="open_date" title="点击排序：升序 → 降序 → 恢复默认">开仓时间</th>
            <th class="th-sort" data-sort="close_status" title="点击排序：升序 → 降序 → 恢复默认">是否平仓</th>
            <th class="th-sort" data-sort="total_pnl" title="点击排序：升序 → 降序 → 恢复默认">平仓盈亏</th>
            <th class="th-sort" data-sort="net_pnl" title="点击排序：升序 → 降序 → 恢复默认">净盈亏</th>
            <th class="th-sort" data-sort="last_close_date" title="点击排序：升序 → 降序 → 恢复默认">平仓时间</th>
            <th>操作</th>
                  </tr></thead>
                  <tbody></tbody>
                </table>
            </div>
          </div>

          <div class="card results" id="poolCard" style="margin-top:14px">
            <h2><span class="dot"></span><span id="poolTitle">期权买方监控池</span></h2>
            <div id="poolArea"><div class="tip">暂无监控池快照，点下面按钮新建</div></div>
            <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
              <button class="btn xs" id="btnNewPool">➕ 新建监控池快照</button>
              <button class="btn xs ghost" id="btnPoolHistory" hidden>📜 查看历史快照</button>
            </div>
          </div>

          <!-- v50.92: 品种统计 —— 按「开仓标的的品种」归并(期权按标的, 不按合约号), 与上方统计区间同口径 -->
          <div class="card results" id="prodCard" style="margin-top:14px">
            <h2><span class="dot"></span>品种统计
              <span class="prod-sub">按标的品种归并 · 期权按开仓标的（如 p2701 → p），不按合约</span>
            </h2>
            <div id="prodStats"></div>
          </div>
        </div>

        <aside class="trades-side hidden" id="tradeDetailPanel">
          <div class="card results">
            <div class="td-head">
              <h2><span class="dot"></span><span id="tdTitle">—</span><span id="tdAge" class="age hidden"></span></h2>
              <div class="td-head-actions">
                <button class="btn xs rose" id="tdNewOpen">➕ 新建开仓</button>
                <button class="btn xs cyan" id="tdNewClose">➖ 新建平仓</button>
                <button class="btn xs ghost" id="tdClose">✕ 关闭</button>
              </div>
            </div>
            <div class="tip" id="tdMeta" style="margin:6px 0 10px"></div>
            <!-- v51.11: 期权买方「当前剩余风险」= 已平仓收回权利金 − 剩余持仓权利金 -->
            <div class="opt-only" id="tdRisk" style="margin:0 0 12px"></div>
            <div class="fut-only" id="tdCalcCard" style="margin:0 0 12px"></div>
            <!-- v50.63: 期权双买止盈价测算(持仓汇总上方) -->
            <div class="dual-only" id="tdDualTargets" style="margin:0 0 14px"></div>
            <!-- v50.85: 期权买方(单腿)止盈目标价 —— 按当前持仓的期权价格现算(持仓汇总上方) -->
            <div class="opt-only" id="tdTpTargets" style="margin:0 0 14px"></div>
            <!-- v53.6: 期权卖方 占用保证金 / 占权益 -->
            <div class="sell-only" id="tdSellerMargin" style="margin:0 0 12px"></div>
            <!-- v53.3: 期权卖方 止盈/止损价位 —— 从持仓表里拿出来, 和计算器同一套大卡 -->
            <div class="sell-only" id="tdSellTargets" style="margin:0 0 14px"></div>
            <h3 style="font-size:13px;margin:6px 0 8px;color:var(--accent2)">当前持仓(按合约汇总, 仅算未平仓部分)</h3>
            <div class="tblwrap">
              <table class="tbl trades-tbl">
                <thead><tr>
                  <th>标的</th><th>合约代码</th><th class="opt-only">看涨看跌</th><th>方向</th>
                  <th><span class="help-tip" data-tip="仅算未平仓部分(扣减已平仓后剩余的开仓手数)的加权均价, 不会受已平仓的开仓成本影响">开仓均价 ?</span></th><th>数量</th>
                  <th class="th-prem">权利金</th>
                  <th class="opt-only" title="按交易所规则推算的期权到期日; ≤20 天标红(自然日)">剩余天数</th>
                </tr></thead>
                <tbody id="tdHoldings"></tbody>
              </table>
            </div>
                        <div class="op-filter-row">
              <h3 style="font-size:13px;margin:6px 0 8px;color:var(--accent2)">操作记录(按时间升序, 最近在最下方)</h3>
              <label class="op-filter">筛选合约
                <select id="tdContractFilter">
                  <option value="">全部合约</option>
                </select>
              </label>
            </div>
            <div class="tblwrap">
              <table class="tbl trades-tbl">
                <thead><tr>
                  <th>合约</th><th>日期</th><th>操作</th>
                  <th class="opt-only">delta</th><th class="opt-only">看涨看跌</th>
                <th>方向</th><th>数量</th><th>价格</th><th class="th-prem">权利金</th>
                <th>平仓盈亏</th><th>平仓原因</th><th>手续费</th><th>状态</th><th>备注</th><th>操作</th>
                </tr></thead>
                <tbody id="tdOps"></tbody>
              </table>
            </div>

            <!-- 复盘笔记(期货/期权两个模式各记各的, 按记录归属) -->
            <div style="margin-top:16px;border-top:1px dashed var(--border);padding-top:12px">
              <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
                <h3 style="font-size:13px;margin:0;color:var(--accent2)">复盘笔记</h3>
                <span class="dim" id="rvHint" style="font-size:11.5px"></span>
                <button class="btn xs ghost" id="btnNewReview" style="margin-left:auto">➕ 新建复盘</button>
              </div>
              <div id="reviewList"><div class="tip">暂无复盘笔记，点右上角「新建复盘」记录一条</div></div>
            </div>
          </div>
        </aside>
      </div>
    </div>
  </div><!-- /tradesArea -->

  <!-- 图表放大 弹窗 -->
  <div class="modalbg hidden" id="chartZoomBg">
    <div class="modal" style="width:min(1120px,94vw);max-height:92vh">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:12px">
        <h3 style="margin:0"><span class="dot"></span><span id="chartZoomTitle">图表</span></h3>
        <span class="dim" style="font-size:12px;margin-left:auto">滚动查看更清晰</span>
        <button class="btn" id="chartZoomClose">关闭</button>
      </div>
      <div class="legend" id="chartZoomLegend"></div>
      <!-- v50.69: 数据点多时图表画得更宽, 用下面这条滑块左右滑动查看 -->
      <div class="zoomscroll" id="zoomScroll">
        <div class="zoominner" id="zoomInner"><canvas id="chartZoom"></canvas></div>
      </div>
      <div class="zoompan hidden" id="zoomPanBar">
        <span class="zoompan-lbl">◀ 左右滑动 ▶</span>
        <input type="range" id="zoomPan" min="0" max="0" value="0" step="1" aria-label="左右滑动图表">
      </div>
    </div>
  </div>

  <!-- 记录月度 弹窗 -->
  <div class="modalbg hidden" id="modalBg">
    <div class="modal">
      <h3><span class="dot"></span><span id="modalTitle">记录月度权益</span></h3>
      <div style="color:var(--sub);font-size:12px;margin-bottom:14px">出金记为正数（如取现 1 万填 10000），入金记为负数</div>
      <div class="row2">
        <div>
          <label>年份</label>
          <input id="fldYear" type="number" placeholder="2026" min="2000" max="2100">
        </div>
        <div>
          <label>月份</label>
          <input id="fldMonth" type="number" placeholder="1-12" min="1" max="12">
        </div>
      </div>
      <label>月初权益</label>
      <input id="fldInit" type="number" inputmode="decimal" step="any" placeholder="如 100000">
      <div class="wanhint" id="wanInit"></div>
      <label>本月末权益（扣掉出入金之后）</label>
      <input id="fldEnd" type="number" inputmode="decimal" step="any" placeholder="如 105000">
      <div class="wanhint" id="wanEnd"></div>
      <label>出入金（出金是正，如取现 1 万填 10000）</label>
      <input id="fldCF" type="number" inputmode="decimal" step="any" placeholder="0（不填则按 0）">
      <div class="wanhint" id="wanCF"></div>
      <label>本月现金（自定义记录，如当月现金余额）</label>
      <input id="fldCash" type="number" inputmode="decimal" step="any" placeholder="0（不填则按 0）">
      <div class="wanhint" id="wanCash"></div>
      <label>备注（可选）</label>
      <input id="fldNote" type="text" placeholder="如 11月建仓" maxlength="80">
      <div class="modal-actions">
        <button class="btn" id="btnCancel">取消</button>
        <button class="btn primary" id="btnSave">保存</button>
      </div>
    </div>
  </div>

  <!-- 数据位置设置 弹窗 -->
  <div class="modalbg hidden" id="setBg">
    <div class="modal">
      <h3><span class="dot"></span>⚙ 数据位置设置</h3>
      <!-- ⚠ 数据落在软件目录内时的醒目警告: 更新软件会连数据一起删掉 -->
      <div id="setRisk" class="hidden" style="background:#8c2f2f;color:#fff;border-radius:8px;padding:10px 12px;font-size:12.5px;line-height:1.75;margin-bottom:12px">
        <b>⚠ 危险：数据存在软件自己的文件夹里</b><br>
        当前路径属于软件目录（<span id="setRiskApp" style="opacity:.85"></span>）。<br>
        <b>以后更新软件（替换/清理这个文件夹）会把记录一起删掉。</b><br>
        请点下面的「一键迁出」，把数据挪到软件目录之外（比如 D:\Workbuddy 下另建一个数据文件夹）。
      </div>
      <div style="color:var(--sub);font-size:12.5px;line-height:1.8;margin-bottom:10px">
        当前数据目录：<b id="setCurDir" style="color:var(--text);word-break:break-all">—</b><br>
        当前记录：<b id="setCurCnt" style="color:var(--accent)">—</b> 条
      </div>
      <div style="color:var(--sub);font-size:12.5px;line-height:1.8;margin-bottom:12px;border-top:1px dashed var(--line);padding-top:10px">
        💾 <b>自动备份</b>：每次交易记录 / 资金曲线发生变动都会自动存一份快照，<b>最多保留最近 10 份</b>；只打开软件不改数据时不会备份。<br>
        备份位置：<b id="setBkDir" style="color:var(--text);word-break:break-all">—</b><br>
        已有备份：<b id="setBkCnt" style="color:var(--accent)">—</b> 份
        <span id="setBkLast" style="opacity:.75"></span>
        <button class="btn xs" id="setBkNow" style="margin-left:6px">立即备份</button>
        <div class="tip" style="margin-top:6px">每份备份都标着<b>它的时机</b>：「交易记录-保存 …」是保存<b>之后</b>的状态；「交易记录-删除前 …」是删除<b>之前</b>的状态（删掉的东西能从这里找回来）。恢复前先看一眼就知道会退回到哪一步。点右侧「恢复」即可退回（恢复前会自动把当前状态再存一份，可以再退回来）。</div>
        <div id="setBkList" style="margin-top:8px;max-height:230px;overflow:auto;border:1px solid var(--line);border-radius:8px"></div>
      </div>
      <label>新的数据目录（建议填<u>网盘同步文件夹</u>，如 百度网盘/OneDrive/坚果云 的某个目录）</label>
      <div style="display:flex;gap:8px">
        <input id="setDir" type="text" placeholder="点击「浏览」选择文件夹，或手动输入路径" autocomplete="off" style="flex:1">
        <button class="btn" id="setBrowse" style="flex:none">浏览…</button>
      </div>
      <div class="tip" style="margin-top:10px">保存后，现有记录会<b>自动迁移（合并）</b>到新位置，不会丢失。<br>
        换电脑时：新电脑装好网盘客户端同步该文件夹 → 在这里填<b>同一个路径</b> → 记录自动恢复。</div>
      <div class="modal-actions">
        <button class="btn" id="setCancel">取消</button>
        <button class="btn" id="setMigrateSafe">一键迁出软件目录</button>
        <button class="btn primary" id="setSave">保存并迁移</button>
      </div>
    </div>
  </div>

  <!-- 文件夹浏览器 弹窗 (替代原来会静默失败的 Windows 原生对话框) -->
  <div class="modalbg hidden" id="pickBg">
    <div class="modal" style="width:min(680px,94vw)">
      <h3><span class="dot"></span>选择文件夹</h3>
      <div style="display:flex;gap:8px;align-items:center;margin-bottom:8px">
        <button class="btn xs" id="pickUp" style="flex:none">↑ 上一级</button>
        <input id="pickPath" type="text" autocomplete="off" spellcheck="false" style="flex:1"
               placeholder="可直接输入或粘贴路径后回车">
      </div>
      <div id="pickDrives" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px"></div>
      <div id="pickList" style="height:260px;overflow:auto;border:1px solid var(--line);border-radius:8px"></div>
      <div class="tip" style="margin-top:8px">双击文件夹进入；选中后点「选择此文件夹」。</div>
      <div class="modal-actions">
        <button class="btn" id="pickCancel">取消</button>
        <button class="btn primary" id="pickOk">选择此文件夹</button>
      </div>
    </div>
  </div>

  <!-- 期权交易记录 录入/修改 弹窗 -->
  <div class="modalbg hidden" id="tradeModalBg">
    <div class="modal" style="max-width:640px" data-tm="options">
      <h3><span class="dot"></span><span id="tmTitle">新建开仓</span></h3>
      <div class="formgrid">
        <label><span class="req">开仓标的 <i>*</i></span>
          <input id="tmUnderlying" type="text" placeholder="如 ao611">
        </label>
        <!-- 合约: 期权/期货都填(期货之前隐含「标的即合约」, v50.44 起由用户手填具体合约号) -->
        <label id="tmContractWrap"><span class="req"><span id="tmContractLabel">合约代码</span> <i>*</i></span>
          <input id="tmContract" type="text" placeholder="如 ao611P2500">
        </label>
        <label id="tmOpTypeWrap" style="display:none">
          <span style="font-size:11px;color:var(--sub)">操作类型</span>
          <select id="tmOpType">
            <option value="open">开仓</option>
            <option value="close">平仓</option>
          </select>
        </label>

        <label><span class="req">开仓日期 <i>*</i></span>
          <input id="tmOpenDate" type="date">
        </label>
        <!-- v50.70: 时间用来判「平今 / 平昨」(夜盘 21:00 后算下一交易日); 不填就当日盘处理 -->
        <label>开仓时间
          <input id="tmOpenTime" type="time" step="60" title="填了才判得出平今/平昨；夜盘 21:00 之后算下一个交易日">
        </label>
        <label>平仓日期
          <input id="tmCloseDate" type="date">
        </label>
        <label>平仓时间
          <input id="tmCloseTime" type="time" step="60" title="与开仓时间同一交易日 → 按「平今」费率算手续费">
        </label>
        <!-- v51.02: 平仓原因(仅平仓) —— 复盘时按原因统计「止损触发 / 阶段止盈」各占多少 -->
        <label id="tmCloseReasonWrap">平仓原因
          <select id="tmCloseReason" title="复盘用：这条平仓是什么触发的（可留空）">
            <option value="">— 未填 —</option>
            <option value="止损触发">止损触发</option>
            <option value="跟踪止损">跟踪止损</option>
            <option value="阶段止盈">阶段止盈</option>
            <option value="到期平仓">到期平仓</option>
            <option value="换月">换月</option>
            <option value="主动减仓">主动减仓</option>
            <option value="其他">其他</option>
          </select>
        </label>
        <!-- v50.74: 平今 / 平昨 手选(仅平仓) —— 有些品种这两档费率差很多钱, 自动判不准时能强制 -->
        <label id="tmCloseTodayWrap" title="只影响手续费按「平今」还是「平昨」档算；不影响盈亏">平今 / 平昨
          <span class="seg pick" id="tmCloseToday" role="group" aria-label="手续费按平今还是平昨算">
            <button type="button" class="pick-opt active" data-ct="" aria-pressed="true">自动</button>
            <button type="button" class="pick-opt" data-ct="1" aria-pressed="false">平今</button>
            <button type="button" class="pick-opt" data-ct="0" aria-pressed="false">平昨</button>
          </span>
          <span id="tmCloseTodayHint" style="font-size:10.5px;color:var(--sub);margin-top:2px"></span>
        </label>
        <!-- v50.78/79: 手续费金额提示(开仓/平仓都要显示)
             ⚠ 不能放在 #tmCloseTodayWrap 里面 —— 那个 label 在开仓弹窗里是 display:none,
               提示会跟着一起看不见(文本设进去了但用户看不到) -->
        <div class="full" id="tmFeeRow" style="margin-top:-6px;font-size:var(--fz-lbl);color:var(--sub)">
          <span id="tmFeeHint"></span>
        </div>

        <label class="opt-only">看涨/看跌
          <select id="tmCallPut">
            <option value="">—</option>
            <option value="C">看涨</option>
            <option value="P">看跌</option>
          </select>
        </label>
        <label id="tmDirectionWrap"><span class="req">方向 <i>*</i></span>
          <select id="tmDirection">
            <option value="buy">买入</option>
            <option value="sell">卖出</option>
          </select>
        </label>

        <label class="opt-only">开仓 delta
          <input id="tmOpenDelta" type="number" step="0.0001" min="0" max="1" placeholder="0.1900">
        </label>
        <!-- v51.07: 开仓状态(仅期权买方 + 开仓) —— 决定详情页阶段止盈倍数 -->
        <label class="opt-only" id="tmOpenStateWrap" style="display:none">开仓状态
          <span class="seg pick" id="tmOpenState" role="group" aria-label="开仓状态">
            <button type="button" class="pick-opt active" data-os="normal" aria-pressed="true">正常开仓</button>
            <button type="button" class="pick-opt" data-os="trail" aria-pressed="false">移动止损</button>
            <button type="button" class="pick-opt" data-os="regress" aria-pressed="false">止盈回归</button>
            <button type="button" class="pick-opt" data-os="touch" aria-pressed="false">触碰均线</button>
          </span>
          <span id="tmOpenStateHint" style="font-size:10.5px;color:var(--sub);margin-top:2px"></span>
        </label>
        <label class="fut-only" id="tmInitStopWrap">初次止损价
          <input id="tmInitStop" type="number" step="0.0001" min="0" placeholder="3450">
        </label>
        <label class="fut-only" id="tmInitTargetWrap">初次止盈价
          <input id="tmInitTarget" type="number" step="0.0001" min="0" placeholder="3650">
        </label>

        <label>开仓价
          <input id="tmOpenPrice" type="number" step="0.0001" min="0" placeholder="700">
          <span id="tmTickHint" style="font-size:10.5px;color:var(--sub);margin-top:2px"></span>
        </label>
        <label id="tmClosePriceWrap">平仓价
          <input id="tmClosePrice" type="number" step="0.0001" min="0" placeholder="510">
        </label>

        <label><span class="req">数量 <i>*</i></span>
          <input id="tmQty" type="number" step="1" min="1" placeholder="4">
        </label>
        <label id="tmCloseQtyWrap">平仓数量
          <input id="tmCloseQty" type="number" step="1" min="1" placeholder="4">
          <span id="tmCloseQtyHint" style="font-size:10.5px;color:var(--sub);margin-top:2px"></span>
        </label>

        <label><span class="th-prem-lbl">权利金(元)</span>
          <input id="tmPremium" type="number" step="0.01" min="0" placeholder="1400">
          <span id="tmPremiumHint" style="font-size:10.5px;color:var(--sub);margin-top:2px"></span>
        </label>
        <label id="tmPnlWrap"><span class="th-prem-lbl">平仓盈亏（不含手续费）</span>
          <input id="tmPnl" type="number" step="0.01" placeholder="按 开仓价 / 平仓价 自动算">
          <span id="tmPnlHint" style="font-size:10.5px;color:var(--sub);margin-top:2px"></span>
        </label>

        <label class="full">备注
          <input id="tmNote" type="text" placeholder="可选">
        </label>
      </div>
      <div id="tmError" style="color:#ff8484;font-size:12px;min-height:18px;margin-top:8px"></div>
      <div class="modal-actions">
        <button class="btn" id="tmCancel">取消</button>
        <button class="btn primary" id="tmSave">保存</button>
      </div>
    </div>
  </div>

  <!-- 期权双买 · 新建开仓 弹窗(v50.62): 一次把 call / put 两条腿都填上, 权利金按开仓价自动算 -->
  <div class="modalbg hidden" id="dualModalBg">
    <div class="modal" style="width:min(720px,94vw)">
      <h3><span class="dot"></span>新建开仓 · 期权双买</h3>
      <div class="formgrid">
        <label><span class="req">开仓标的 <i>*</i></span>
          <input id="dmUnderlying" type="text" placeholder="品种代码，如 lc / cu">
        </label>
        <label><span class="req">合约年月 <i>*</i></span>
          <input id="dmMonth" type="text" maxlength="4" inputmode="numeric" placeholder="如 2611">
        </label>
        <label><span class="req">开仓日期 <i>*</i></span>
          <input id="dmOpenDate" type="date">
        </label>
        <label>当前 IV（%）<input id="dmIv" type="number" step="any" min="0" placeholder="如 32.5"></label>
        <label>当前 IV 百分位（%）<input id="dmIvPct" type="number" step="any" min="0" max="100" placeholder="如 92"></label>
        <label class="full" style="margin-top:2px"><span class="cp-badge call">CALL</span><span style="font-size:12.5px;color:var(--cp-call);font-weight:600;margin-left:6px">看涨腿</span></label>
        <label><span class="req">行权价 <i>*</i></span><input id="dmCallStrike" type="number" step="any" min="0" placeholder="144000"></label>
        <label><span class="req">delta <i>*</i></span><input id="dmCallDelta" type="number" step="0.0001" min="0" max="1" placeholder="0.3000"></label>
        <label><span class="req">期权价格 <i>*</i></span><input id="dmCallPrice" type="number" step="any" min="0" placeholder="9800"></label>
        <label><span class="req">手数 <i>*</i></span><input id="dmCallQty" type="number" step="1" min="1" placeholder="1"></label>
        <label class="full" style="margin-top:2px"><span class="cp-badge put">PUT</span><span style="font-size:12.5px;color:var(--cp-put);font-weight:600;margin-left:6px">看跌腿</span></label>
        <label><span class="req">行权价 <i>*</i></span><input id="dmPutStrike" type="number" step="any" min="0" placeholder="120000"></label>
        <label><span class="req">delta <i>*</i></span><input id="dmPutDelta" type="number" step="0.0001" min="-1" max="0" placeholder="-0.3000"></label>
        <label><span class="req">期权价格 <i>*</i></span><input id="dmPutPrice" type="number" step="any" min="0" placeholder="8500"></label>
        <label><span class="req">手数 <i>*</i></span><input id="dmPutQty" type="number" step="1" min="1" placeholder="1"></label>
        <label class="full">备注
          <input id="dmNote" type="text" placeholder="可选">
        </label>
      </div>
      <div class="tip" id="dmHint" style="margin-top:10px"></div>
      <div id="dmError" style="color:#ff8484;font-size:12px;min-height:18px;margin-top:6px"></div>
      <div class="modal-actions">
        <button class="btn" id="dmCancel">取消</button>
        <button class="btn primary" id="dmSave">保存（两条腿一起写入）</button>
      </div>
    </div>
  </div>

  <!-- 复盘笔记 弹窗 -->
  <div class="modalbg hidden" id="reviewModalBg">
    <div class="modal" style="max-width:560px">
      <h3><span class="dot"></span><span id="rvTitle">新建复盘</span></h3>
      <label>时间
        <input id="rvAt" type="datetime-local">
      </label>
      <label style="margin-top:10px">内容
        <textarea id="rvContent" rows="7" placeholder="今天怎么做的、哪里对、哪里错、下次怎么改…"
          style="width:100%;resize:vertical;font-family:inherit;font-size:13px;line-height:1.6"></textarea>
      </label>
      <div id="rvError" style="color:#ff8484;font-size:12px;min-height:18px;margin-top:6px"></div>
      <div class="modal-actions">
        <button class="btn" id="rvCancel">取消</button>
        <button class="btn primary" id="rvSave">保存</button>
      </div>
    </div>
  </div>

  <!-- 联系作者 modal -->
  <div class="modalbg hidden" id="contactBg">
    <div class="modal" style="max-width:680px">
      <h3><span class="dot"></span>💬 联系作者</h3>
      <div style="margin:8px 0 18px">
        <div style="font-size:13.5px;color:var(--sub);margin-bottom:10px">1. 知乎：<a href="https://www.zhihu.com/people/zhang-xu-11-6-63" target="_blank" style="color:var(--accent);text-decoration:underline"><b>假装很稳定</b></a></div>
        <div style="font-size:13.5px;color:var(--sub);margin-bottom:14px">2. 支持一下（扫码即可）：</div>
        <div style="display:flex;gap:18px;justify-content:center;flex-wrap:wrap">
          <div style="text-align:center">
            <img src="/api/assets/qrcode-wechat.png" alt="微信收款码" style="width:200px;height:200px;border-radius:12px;background:#fff;padding:6px;box-shadow:0 4px 12px rgba(0,0,0,.25)">
            <div style="margin-top:8px;font-size:12px;color:var(--sub)">微信</div>
          </div>
          <div style="text-align:center">
            <img src="/api/assets/qrcode-alipay.png" alt="支付宝收款码" style="width:200px;height:200px;border-radius:12px;background:#fff;padding:6px;box-shadow:0 4px 12px rgba(0,0,0,.25)">
            <div style="margin-top:8px;font-size:12px;color:var(--sub)">支付宝</div>
          </div>
        </div>
      </div>
      <div class="tip">本应用开源分享，你的支持是持续维护的最大动力 🙌</div>
      <div class="modal-actions">
        <button class="btn" id="contactClose">关闭</button>
      </div>
    </div>
  </div>

  <!-- v50.99 侧边栏显示设置 -->
  <div class="modalbg hidden" id="tabPrefsBg">
    <div class="modal" style="width:min(880px,96vw)">
      <h3><span class="dot"></span>☰ 显示设置</h3>
      <div class="tip">左边是侧栏页面，右边是计算器模式。没勾的只是入口隐藏，<b>记录和数据照常保存</b>，随时勾回来即可。</div>
      <div class="tp-wrap">
      <div class="tp-col">
      <div class="tp-sec" style="margin-top:0">侧栏页面</div>
      <div class="tp-list" id="tpList">
        <label class="tp-item"><input type="checkbox" data-ptab="calc"><span class="tp-t">开仓计算</span><small>期货 · 期权</small></label>
        <label class="tp-item"><input type="checkbox" data-ptab="trades"><span class="tp-t">交易记录</span><small>期权买方</small></label>
        <label class="tp-item"><input type="checkbox" data-ptab="tradesSim"><span class="tp-t"><i class="tp-sim">模拟</i>交易记录</span><small>期权买方</small></label>
        <label class="tp-item"><input type="checkbox" data-ptab="tradesDual"><span class="tp-t">交易记录</span><small>期权双买</small></label>
        <label class="tp-item"><input type="checkbox" data-ptab="tradesSeller"><span class="tp-t">交易记录</span><small>期权卖方</small></label>
        <label class="tp-item"><input type="checkbox" data-ptab="tradesFut"><span class="tp-t">交易记录</span><small>期货模式</small></label>
        <label class="tp-item"><input type="checkbox" data-ptab="funds"><span class="tp-t">资金曲线</span><small>多策略</small></label>
        <label class="tp-item"><input type="checkbox" data-ptab="equity"><span class="tp-t">账户K线</span><small>日线 · 月线</small></label>
      </div>
      </div><!-- /tp-col -->
      <div class="tp-col">
      <div class="tp-sec" style="margin-top:0">计算器显示</div>
      <div class="tp-list" id="calcList">
        <label class="tp-item"><input type="checkbox" data-ctab="futures"><span class="tp-t">期货模式</span><small>保证金 · 盈亏比</small></label>
        <label class="tp-item"><input type="checkbox" data-ctab="options"><span class="tp-t">期权买方</span><small>权利金 · 单一方向</small></label>
        <label class="tp-item"><input type="checkbox" data-ctab="dual"><span class="tp-t">期权双买</span><small>delta 中性</small></label>
        <label class="tp-item"><input type="checkbox" data-ctab="seller"><span class="tp-t">期权卖方</span><small>降波收租</small></label>
        <label class="tp-item"><input type="checkbox" data-ctab="addon"><span class="tp-t">加仓计算</span><small>软止损 · 执行线</small></label>
      </div>
      </div><!-- /tp-col -->
      </div><!-- /tp-wrap -->
      <div class="modal-actions">
        <button class="btn ghost" id="tpAll">全选</button>
        <button class="btn ghost" id="tpCancel">取消</button>
        <button class="btn" id="tpSave">保存</button>
      </div>
    </div>
  </div>

  <!-- 检查更新 modal -->
  <div class="modalbg hidden" id="cloudBg">
    <div class="modal" style="width:min(620px,94vw)">
      <h3><span class="dot"></span>☁ 云端同步</h3>
      <div id="cloudBody">
        <div class="tip" style="text-align:center;padding:20px 0">读取中…</div>
      </div>
      <div class="modal-actions">
        <button class="btn ghost" id="cloudClose">关闭</button>
        <button class="btn ghost" id="cloudDir">📁 数据目录</button>
        <button class="btn primary" id="cloudSync">立即同步</button>
      </div>
    </div>
  </div>

  <div class="modalbg hidden" id="updateBg">
    <div class="modal" style="width:min(700px,94vw)">
      <h3><span class="dot"></span>⟳ 检查更新</h3>
      <div id="updBody">
        <div class="tip" style="text-align:center;padding:18px 0">正在检查…</div>
      </div>
      <div class="modal-actions">
        <button class="btn" id="updClose">关闭</button>
        <button class="btn ghost" id="updOpenDir" style="display:none">📁 打开所在文件夹</button>
        <button class="btn" id="updBackup" style="display:none" title="把当前正在运行的程序复制一份到 updates/backup/，方便随时退回">🛟 备份当前版本</button>
        <button class="btn primary" id="updDownload" style="display:none">⬇ 下载最新版</button>
      </div>
    </div>
  </div>

</div><!-- /wrap -->
  </div><!-- /main -->
</div><!-- /app-shell -->

<script>
const $ = id => document.getElementById(id);
let CONTRACTS = [];
let curMode = 'futures';
// ⚠ 加模式必须一起加键: F 期货 / O 期权买方 / D 期权双买 / S 期权卖方
const selCode = {F: null, O: null, D: null, S: null};   // 当前选中的标的代码
const lastPicked = {F: null, O: null, D: null, S: null}; // 上次真正选中的品种(用于"切换品种→自动清空价格"判断)
let dirF = 'long';                     // 期货持仓方向(做多红/做空青 双按钮)
let dirO = 'long';                     // v50.84 期权买方方向(做多→CALL 红框 / 做空→PUT 青框)

/* 清空价格/开仓参数: 期货=开仓/止损/止盈价, 期权买方=开仓价(每手权利金),
   期权双买=两腿 4 组参数 + 合约年月 + IV(一个品种的期权链参数换到别的品种就作废);
   供手动按钮与「切换品种自动清空」共用 */
function clearPrices(which){
  if (which === 'F'){
    ['entry','stop','target'].forEach(id=>{ $(id).value=''; });
  } else if (which === 'O'){
    // v50.84: 换品种要连合约参数一起清 —— 旧品种的行权价/delta 当成新品种的会算出错误合约代码
    ['optMonth','optStrike','optDelta','entryO','optPremium'].forEach(id=>{
      const el = $(id); if (el) el.value='';
    });
    updateEntryOUI();
  } else if (which === 'S'){
    // v53.0 期权卖方: 换品种连期权参数一起清（旧行权价/报价拿去算会拼出错误合约）
    // v53.6: 每手保证金/占权益也要清 —— 旧品种的保证金当成新品种的会算错占用
    ['optMonthS','optStrikeS','optDeltaS','entryS','optPremiumS','marginPerLotS','marginPctS'].forEach(id=>{
      const el = $(id); if (el) el.value='';
    });
    updateSellerUI();
    clearCalcCache('seller');
  } else if (which === 'D'){
    // ⚠ 双买(v50.65): 换品种必须清干净 —— 否则旧品种的行权价/delta/权利金会当成新品种的参数算，
    //   连 IV 一起清是因为 IV 是随记录入库的(留档旧品种的 IV 会污染新品种的复盘)
    ['dualMonth','callStrike','callDelta','callPrice','callPremium',
     'putStrike','putDelta','putPrice','putPremium',
     'dualIv','dualIvPct'].forEach(id=>{ const el=$(id); if(el) el.value=''; });
    updateDualLegUI();            // 乘数提示要跟着新标的刷新(否则还显示上个品种的乘数)
    clearCalcCache('dual');       // 旧测算结果作废, 免得「切走再切回双买」又把旧结果翻出来
  }
  updateTickHint();
  onInput();
}

const fmt = v => (v==null||isNaN(v)) ? '—' : Number(v).toLocaleString('zh-CN',{maximumFractionDigits:2,minimumFractionDigits:0});
const fmtMoney = v => (v==null||isNaN(v)) ? '—' : '¥ ' + Number(v).toLocaleString('zh-CN',{maximumFractionDigits:0});
/* 数字 → 精简显示: 3800 → "3800", 3800.50 → "3800.5", 1.0 → "1" */
const fmtTrim = v => {
  const n = Number(v);
  if (!isFinite(n)) return '—';
  return n.toFixed(2).replace(/\.?0+$/, '');
};

/* delta 统一保留 4 位小数(v50.62): 0.3 → 0.3000; 空/非法 → '' */
const fmtDelta4 = v => {
  if (v === '' || v === null || v === undefined) return '';
  const n = Number(v);
  return isFinite(n) ? n.toFixed(4) : '';
};
/* fetch 带超时(默认8秒), 避免行情网络慢时界面卡住 */
function fetchT(url, opts, ms){
  const ctrl = new AbortController();
  const t = setTimeout(()=>ctrl.abort(), ms || 8000);
  return fetch(url, Object.assign({signal:ctrl.signal}, opts)).finally(()=>clearTimeout(t));
}

function init(){
  fetchT('/api/contracts').then(r=>r.json()).then(d=>{
    if(!d.ok) return;
    CONTRACTS = d.contracts;
    initContractSearch('cSearch','cList','favF','futures', c => pickContract(c,'F'));
    initContractSearch('cSearchO','cListO','favO','options', c => pickContract(c,'O'));
    initContractSearch('cSearchD','cListD','favD','dual', c => pickContract(c,'D'));
    initContractSearch('cSearchS','cListS','favS','seller', c => pickContract(c,'S'));   // v53.0 期权卖方
    if (typeof FAV !== 'undefined') FAV.render();   // v51.09: 合约表就绪后再渲染一次自选(要查品种名)
  });
  loadTheme();
  loadSettings();
  bindWanEquity();            // 权益输入单位=万元, 实时显示对应元金额
  function onRiskChange(mode){
    updateRiskHint(mode);
    onInput();   // 立即重新测算
  }
  // 权益输入: 同步记到当前模式(切模式时各自恢复), 并刷新风险提示
  const _onEqInput = ()=>{
    if (curMode) equityByMode[curMode] = $('equity').value;
    const hint = $('defEquityHint');
    if (hint && $('equity').value) hint.classList.add('hidden');   // 用户手动改过 → 隐藏"已自动填入"
    updateRiskHint('futures'); updateRiskHint('options');
  };
  $('equity').addEventListener('input', _onEqInput);
  $('equity').addEventListener('change', _onEqInput);
  $('riskAmount').addEventListener('change', ()=>onRiskChange('futures'));
  $('riskAmountO').addEventListener('change', ()=>onRiskChange('options'));
$('riskAmountD').addEventListener('change', ()=>onRiskChange('dual'));
  // 存为默认: 权益 / 风险百分比(期货+期权)
  $('btnDefEquity').addEventListener('click', saveDefaultEquity);
  $('btnDefRisk').addEventListener('click', ()=>saveDefaultRisk('futures'));
  $('btnDefRiskO').addEventListener('click', ()=>saveDefaultRisk('options'));
  // 一键清空开仓/止损/止盈价(与"切换品种自动清空"共用同一逻辑)
  $('btnClearPrices').addEventListener('click', ()=>clearPrices('F'));
  updateRiskHint('futures');
  updateRiskHint('options');
  updateRiskHint('dual');
}

/* ---- 默认值设置: 权益 / 期货风险百分比 (持久化到 config.json) ---- */
/* 风险额度预算提示(期货 + 期权共用, 内部按 mode 取对应 select 的值) — 全局函数: setMode/applyEquityForMode 也会调 */
function updateRiskHint(mode){
  const eqEl = $('equity');
  if (!eqEl) return;
  const eq = (parseFloat(eqEl.value) || 0) * 10000;   // 万元 → 元
  const defPct = mode === 'futures' ? 1 : 3;        // 期货默认 1%, 期权买方/双买默认 3%
  const selId = mode === 'futures' ? 'riskAmount' : (mode === 'dual' ? 'riskAmountD' : 'riskAmountO');
  const hintId = mode === 'futures' ? 'riskHint' : (mode === 'dual' ? 'riskHintD' : 'riskHintO');
  const sel = $(selId), hint = $(hintId);
  if (!sel || !hint) return;
  const pct = parseFloat(sel.value);
  if (isNaN(eq) || eq <= 0) { hint.innerHTML = ''; return; }
  const p = isNaN(pct) || pct <= 0 ? defPct : pct;
  const budget = eq * p / 100;
  hint.innerHTML = '预算 = 权益 × ' + p + '% = <b style="color:var(--accent)">¥' + budget.toLocaleString('en-US', {maximumFractionDigits:2}) + '</b>';
}
let settingsCache = {futures_default_equity:null, options_default_equity:null, futures_risk_pct:null, options_risk_pct:null, frequent_futures:[], frequent_options:[], frequent_dual:[], frequent_seller:[]};
/* 期货/期权各自的当前权益输入值(万元, null=未填过) — 两模式互不影响 */
let equityByMode = {futures:null, options:null, dual:null, seller:null};
/* 取某模式的默认权益(元) */
function defaultEquityOf(mode){
  // 期权双买与期权买方共用「期权默认权益」, 期货用期货的(v50.59)
  // v51.06: 加仓计算也用期货默认权益(它算的是「这笔加仓能占多少」, 与开仓同口径)
  // v53.0: 期权卖方同样走「期权默认权益」
  return (mode === 'options' || mode === 'dual' || mode === 'seller')
    ? settingsCache.options_default_equity : settingsCache.futures_default_equity;
}
/* 把当前 equity 输入框的值切到指定模式: 有记忆值用记忆值, 否则用该模式默认值, 都没有则清空 */
function applyEquityForMode(mode){
  const eq = $('equity');
  if (!eq) return;
  const remembered = equityByMode[mode];
  const def = defaultEquityOf(mode);
  if (remembered != null && remembered !== '') eq.value = remembered;
  else if (def != null) eq.value = def / 10000;   // 元 → 万元
  else eq.value = '';
  bindWanEquity();
  const hint = $('defEquityHint');
  if (hint){
    const isDefault = (remembered == null || remembered === '') && def != null;
    if (isDefault){
      const _ml = mode === 'futures' ? '期货'
        : (mode === 'dual' ? '期权双买' : (mode === 'addon' ? '加仓计算（期货口径）' : '期权买方'));
      hint.classList.remove('hidden');
      hint.innerHTML = '✓ 已自动填入' + _ml + '默认权益：<b>'
        + (def/10000).toLocaleString('en-US',{maximumFractionDigits:2})
        + ' 万元</b>（可点「存为默认」更换）';
    } else {
      hint.classList.add('hidden');
    }
  }
  updateRiskHint('futures');
  updateRiskHint('options');
}
function loadSettings(){
  fetchT('/api/settings').then(r=>r.json()).then(d=>{
    if(!d.ok) return;
    const s = d.settings || {};
    settingsCache = s;
    // 按当前模式填入该模式自己的默认权益(期货/期权独立)
    applyEquityForMode(curMode);
    if (s.futures_risk_pct != null) {
      const sel = $('riskAmount');
      const opts = [...sel.options].map(o=>parseFloat(o.value));
      if (opts.indexOf(parseFloat(s.futures_risk_pct)) >= 0) sel.value = String(s.futures_risk_pct);
    }
    if (s.options_risk_pct != null) {
      const sel = $('riskAmountO');
      const opts = [...sel.options].map(o=>parseFloat(o.value));
      if (opts.indexOf(parseFloat(s.options_risk_pct)) >= 0) sel.value = String(s.options_risk_pct);
    }
    // 刷新提示(风险额度提示由 applyEquityForMode 内 updateRiskHint 处理; 不派发 change 以免误清"已自动填入"提示)
    // 渲染常用区
    if (typeof FAV !== 'undefined') FAV.render();
    onInput();
  });
}
function saveDefaultEquity(){
  const eqWan = parseFloat($('equity').value);
  if (isNaN(eqWan) || eqWan <= 0) { alert('请先填写有效的权益金额'); return; }
  const eqYuan = eqWan * 10000;   // 万元 → 元(存储)
  const key = curMode === 'futures' ? 'futures_default_equity' : 'options_default_equity';
  const label = curMode === 'futures' ? '期货' : (curMode === 'dual' ? '期权双买（与期权买方共用）' : '期权买方');
  fetchT('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({[key]: eqYuan})}).then(r=>r.json()).then(d=>{
    if(d.ok){
      settingsCache[key] = eqYuan;
      equityByMode[curMode] = null;   // 值已等于默认值 → 不算手动记忆, 让它显示"已自动填入"提示
      applyEquityForMode(curMode);
      alert('✅ 已把 ' + label + '默认权益保存为：' + eqWan.toLocaleString('en-US',{maximumFractionDigits:2}) + ' 万元（下次打开自动填入，不影响期货模式）');
    }
    else alert('保存失败：' + (d.error||''));
  });
}
function saveDefaultRisk(mode){
  const selId = mode === 'futures' ? 'riskAmount' : (mode === 'dual' ? 'riskAmountD' : 'riskAmountO');
  const key = mode === 'futures' ? 'futures_risk_pct' : 'options_risk_pct';
  const label = mode === 'futures' ? '期货' : (mode === 'dual' ? '期权双买（与期权买方共用）' : '期权买方');
  const pct = parseFloat($(selId).value);
  fetchT('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({[key]: pct})}).then(r=>r.json()).then(d=>{
    if(d.ok) alert('✅ 已把 ' + label + ' ' + pct + '% 保存为默认风险额度，下次打开自动选中');
    else alert('保存失败：' + (d.error||''));
  });
}

/* 金额输入自动换算提示: 输入 1000000 → 显示 "= 100.00 万" */
function bindWanHint(inputId, hintId){
  const el = $(inputId), hint = $(hintId);
  if (!el || !hint) return;
  const update = ()=>{
    const v = parseFloat(el.value);
    hint.innerHTML = isNaN(v) ? '' : '≈ <b>' + (v/10000).toFixed(2) + '</b> 万';
  };
  el.addEventListener('input', update);
  el.addEventListener('change', update);
  update();
}

/* 权益输入(单位万元) → 实时显示对应元金额 */
function bindWanEquity(){
  const el = $('equity'), hint = $('wanEquity');
  if (!el || !hint) return;
  const update = ()=>{
    const v = parseFloat(el.value);
    hint.innerHTML = isNaN(v) ? '' : '= <b style="color:var(--accent)">¥' + (v*10000).toLocaleString('en-US', {maximumFractionDigits:0}) + '</b> 元';
  };
  if (!el.dataset.wanBound){   // 只绑一次(切模式会多次调用)
    el.addEventListener('input', update);
    el.addEventListener('change', update);
    el.dataset.wanBound = '1';
  }
  update();
}

/* 搜索 + 自选(v51.09): 输入搜索 + 选标的; 「＋ 加入自选」写进左侧那一列, 三个模式各自一份 */
// v53.1: 加 S（期权卖方）—— 之前缺这个键，setMode('S') 直接 return，
//   点「加入自选」会加进期货那份，看起来就是「点了没反应 / 自选串台」
const FAV_KEYS = {F: 'frequent_futures', O: 'frequent_options', D: 'frequent_dual', S: 'frequent_seller'};
const FAV_MODE_TXT = {F: '期货', O: '期权买方', D: '期权双买', S: '期权卖方'};
const FAV = {
  mode: 'F',
  pickers: {},          // mKey -> pick(c), 由 initContractSearch 注册

  key(){ return FAV_KEYS[this.mode] || FAV_KEYS.F; },
  setMode(mKey){
    if (!FAV_KEYS[mKey]) return;
    this.mode = mKey;
    this.render();
  },
  add(code){
    if (!code){ alert('请先在搜索框里选好标的'); return; }
    const k = this.key(), cur = settingsCache[k] || [];
    if (cur.indexOf(code) >= 0){ alert('该标的已在自选中'); return; }
    settingsCache[k] = [...cur, code];
    this.save(k);
  },
  remove(code){
    const k = this.key();
    settingsCache[k] = (settingsCache[k] || []).filter(x => x !== code);
    this.save(k);
  },
  save(k){
    return fetchT('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({[k]: settingsCache[k] || []})}).then(r=>r.json()).then(d=>{
      if (d.ok && d.settings) settingsCache = d.settings;
      this.render();
    });
  },
  render(){
    const box = $('favList');
    if (!box) return;
    const hd = $('favModeTxt');
    if (hd) hd.textContent = FAV_MODE_TXT[this.mode] || '';
    const codes = settingsCache[this.key()] || [];
    const items = codes
      .map(code => CONTRACTS.find(x => String(x.code).toLowerCase() === String(code).toLowerCase()))
      .filter(Boolean);
    const empty = $('favEmpty');
    if (empty) empty.classList.toggle('hidden', items.length > 0);
    box.innerHTML = items.map(c => {
      const on = String(selCode[this.mode] || '').toLowerCase() === String(c.code).toLowerCase();
      return '<div class="fav-item' + (on ? ' active' : '') + '" data-code="' + escHtml(c.code)
        + '" title="点击选中 ' + escHtml(c.name) + '">'
        + '<span class="nm">' + escHtml(c.name) + '</span>'
        + '<span class="cd">' + escHtml(c.code) + '</span>'
        + '<span class="x" title="从自选移除">×</span></div>';
    }).join('');
  },
};

/* 自选列只属于「开仓计算」页; 加仓模式没有标的 → 一起收起 */
function syncFavCol(tab){
  const col = $('favCol');
  if (!col) return;
  const on = (tab === 'calc') && curMode !== 'addon';
  col.classList.toggle('hidden', !on);
  // v53.1: 卖方用自己那份自选
  if (on) FAV.setMode(curMode === 'futures' ? 'F'
    : (curMode === 'dual' ? 'D' : (curMode === 'seller' ? 'S' : 'O')));
}

/* 点自选条目 = 选中该标的(走与搜索点击同一条 pick 路径); 点 × 移除 */
document.addEventListener('click', e => {
  const it = e.target.closest ? e.target.closest('#favList .fav-item') : null;
  if (!it) return;
  if (e.target.classList.contains('x')){ FAV.remove(it.dataset.code); return; }
  const c = CONTRACTS.find(x => String(x.code).toLowerCase() === String(it.dataset.code).toLowerCase());
  const fn = FAV.pickers[FAV.mode];
  if (c && fn) fn(c);
});

function initContractSearch(inputId, listId, favBtnId, mode, onPick){
  const input = $(inputId), list = $(listId), favBtn = $(favBtnId);
  // v53.0: F 期货 / D 双买 / S 卖方 / 其余 = 期权买方
  const mKey = mode==='futures' ? 'F' : (mode==='dual' ? 'D' : (mode==='seller' ? 'S' : 'O'));
  let items = [];

  function render(q){
    q = (q||'').trim().toLowerCase();
    items = CONTRACTS.filter(c => !q || c.code.toLowerCase().includes(q) || c.name.toLowerCase().includes(q));
    const top = items.slice(0, 14);
    if(!top.length){
      list.innerHTML = '<div class="sitem" style="cursor:default"><span class="dim">无匹配品种</span></div>';
    } else {
      list.innerHTML = top.map((c,i)=>`<div class="sitem" data-i="${i}">${c.name} <b>${c.code}</b><span class="dim">${c.exchange} · 乘数 ${mode==='futures'?c.mult:c.opt_mult}</span></div>`).join('');
    }
    list.classList.remove('hidden');
  }
  input.addEventListener('input', ()=>{ selCode[mKey] = null; render(input.value); });
  input.addEventListener('focus', ()=>render(input.value));
  input.addEventListener('keydown', e=>{
    if(e.key==='Enter' && items.length){ pick(items[0]); }
  });
  list.addEventListener('mousedown', e=>{
    const it = e.target.closest('.sitem');
    if(!it || it.dataset.i === undefined) return;
    pick(items[+it.dataset.i]);
  });
  document.addEventListener('click', e=>{
    if(!input.contains(e.target) && !list.contains(e.target) && !favBtn.contains(e.target)) list.classList.add('hidden');
  });
  function pick(c){
    // 切换品种(与上次选中不同) → 自动清空开仓/止损/止盈价, 免手动点清空
    // 注意: 用 lastPicked 而非 selCode 判断 — 搜索输入会把 selCode 置 null, 同品种重选不应清空
    const isSwitch = !!lastPicked[mKey] && String(lastPicked[mKey]).toLowerCase() !== String(c.code).toLowerCase();
    lastPicked[mKey] = c.code;
    input.value = c.name + ' ' + c.code + ' · ' + c.exchange;
    selCode[mKey] = c.code;
    list.classList.add('hidden');
    input.blur();
    if (isSwitch) clearPrices(mKey);   // 先清空再加载新品种
    onPick(c);
    FAV.render();   // 刷新自选列表的选中态
  }

  favBtn.addEventListener('click', ()=>{ FAV.add(selCode[mKey]); });

  // v51.09: 注册给侧栏自选列用 —— 点自选条目 = 走同一条 pick 路径
  FAV.pickers[mKey] = pick;
}

function pickContract(c, which){
  selCode[which] = c.code;   // 统一标记选中(所有调用路径生效; 搜索点击路径此前已赋值, 幂等)
  lastPicked[which] = c.code;   // 同步记录(方案调出路径也在此, 使后续"切换品种"判断一致)
  if(which==='F'){
    // ⚠ 顺序有讲究: 「500千克/手」(jd) 必须先换, 否则会被下面的 '千克/手' 规则换成「500千元/克」
    $('unitF').textContent = c.unit.replace('500千克/手','元/500千克')
      .replace('吨/手','元/吨').replace('克/手','元/克').replace('千克/手','元/千克').replace('桶/手','元/桶');
    // 按品种最小变动价位设置价格步进(上下箭头 1 跳)
    ['entry','stop','target'].forEach(id=>{ $(id).step = c.tick; });
    updateTickHint();
    loadQuote(c.code, 'F');
  } else if(which==='O') {
    updateEntryOUI();   // v50.83: 单位跟着品种(元/吨、元/克…), 并刷新「报价 × 乘数 = 每手权利金」提示
    loadQuote(c.code, 'O');
  } else if (which === 'S') {
    // v53.0 期权卖方: 只刷单位 + 每手权利金
    loadQuote(c.code, 'S');
    updateSellerUI();
  } else {
    // 期权双买: 取行情做参考; 换品种后乘数变 → 按「期权价格」重算每手权利金
    loadQuote(c.code, 'D');
    const cp = parseFloat($('callPrice').value), pp = parseFloat($('putPrice').value);
    if (cp > 0) $('callPremium').value = premFromPrice(cp);
    else if (parseFloat($('callPremium').value) > 0) $('callPrice').value = priceFromPrem($('callPremium').value);
    if (pp > 0) $('putPremium').value = premFromPrice(pp);
    else if (parseFloat($('putPremium').value) > 0) $('putPrice').value = priceFromPrem($('putPremium').value);
    updateDualLegUI();
  }
  onInput();
}

/* 最小变动价位提示 + 价格整数倍软校验(不阻断计算) */
function updateTickHint(){
  const c = selCode.F ? CONTRACTS.find(x=>x.code===selCode.F) : null;
  if(!c){ $('tickHint').innerHTML=''; return; }
  const tick = c.tick;
  const names = {entry:'开仓价', stop:'止损价', target:'止盈价'};
  const bad = ['entry','stop','target'].filter(id=>{
    const v = parseFloat($(id).value);
    return !isNaN(v) && v>0 && Math.abs(v/tick - Math.round(v/tick)) > 1e-6;
  });
  if(bad.length){
    $('tickHint').innerHTML = '⚠ <b style="color:var(--bad)">' + bad.map(id=>names[id]).join('、') + '</b> 不是最小变动价位 ' + tick + ' 的整数倍，请按 ' + tick + ' 的倍数调整';
  } else {
    $('tickHint').innerHTML = '最小变动价位（1 跳）：<b style="color:var(--accent)">' + tick + '</b>，价格上下箭头按此步进调节';
  }
}

/* 主力合约行情 (具体合约, 价格+涨跌幅以昨收为基准; 约20秒延迟; 每10秒自动刷新) */
const QUOTE_IDS = {
  F: ['quoteF', 'qNameF', 'qPriceF', 'qChgF'],
  O: ['quoteO', 'qNameO', 'qPriceO', 'qChgO'],
  D: ['quoteD', 'qNameD', 'qPriceD', 'qChgD'],     // v50.59 期权双买
  S: ['quoteS', 'qNameS', 'qPriceS', 'qChgS'],     // v53.0 期权卖方
};
const quoteTimers = {F:null, O:null, D:null, S:null};

/* ===== v51.02: 交易时段判断 —— 收盘 / 非交易日不再空轮询行情 =====
   日盘 09:00-11:30、13:30-15:00; 夜盘 21:00 起, 按品种分别 23:00 / 01:00 / 02:30 收
   ⚠ 节假日表拿不到时一律「算开」(宁可多拉几次, 也不要该刷新时不刷新) */
const NIGHT_CROSS_END = {                       // 跨零点收盘(分钟数): 01:00=60, 02:30=150
  au: 150, ag: 150, sc: 150,
  cu: 60, al: 60, zn: 60, pb: 60, ni: 60, sn: 60, nr: 60, bc: 60,
};
// 明确没有夜盘的品种(中金所全部 + 郑商所这几个)。⚠ 宁可漏列, 不要错列 —— 错列会导致该刷新时不刷新
const NO_NIGHT = ['IF','IH','IC','IM','T','TF','TL','ap','cj','pk','sf','sm'];
const MARKET = { holidays: null, at: 0 };

function _ymd(d){
  return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-'
    + String(d.getDate()).padStart(2, '0');
}
function _addDay(d, n){ const x = new Date(d.getTime()); x.setDate(x.getDate() + n); return x; }
function isHolidayJs(d){ return !!(MARKET.holidays && MARKET.holidays.has(_ymd(d))); }
function isTradingDayJs(d){
  const w = d.getDay();
  if (w === 0 || w === 6) return false;         // 调休上班的周末期货也不开市
  return !isHolidayJs(d);
}
function loadHolidays(){
  return fetchT('/api/market/holidays').then(r => r.json()).then(d => {
    if (d && d.ok){ MARKET.holidays = new Set(d.holidays || []); MARKET.at = Date.now(); }
  }).catch(() => { /* 拿不到就退化成「一直轮询」 */ });
}
function marketOpenNow(code){
  if (!MARKET.holidays) return true;
  const now = new Date();
  const mins = now.getHours() * 60 + now.getMinutes();
  const key = String(code || '').toLowerCase();
  if (isTradingDayJs(now)){
    if (mins >= 540 && mins < 690) return true;   // 09:00-11:30
    if (mins >= 810 && mins < 900) return true;   // 13:30-15:00
  }
  if (NO_NIGHT.indexOf(key) >= 0 || NO_NIGHT.indexOf(String(code || '').toUpperCase()) >= 0) return false;
  const crossEnd = NIGHT_CROSS_END[key] || 0;
  const eveningEnd = crossEnd > 0 ? 1440 : 1380; // 跨零点品种开到 24:00, 其余 23:00
  if (mins >= 1260 && mins < eveningEnd){
    if (!isTradingDayJs(now)) return false;
    if (isHolidayJs(_addDay(now, 1))) return false;      // 节前那一晚没有夜盘
    return true;
  }
  if (crossEnd > 0 && mins < crossEnd){                  // 00:00 ~ 01:00 / 02:30
    if (!isTradingDayJs(_addDay(now, -1))) return false; // 周日凌晨 = 周六晚, 无夜盘
    if (isHolidayJs(now)) return false;
    return true;
  }
  return false;
}
function loadQuote(code, which, silent){
  const ids = QUOTE_IDS[which] || QUOTE_IDS.O;
  const box = $(ids[0]);
  const nameEl = $(ids[1]);
  const priceEl = $(ids[2]);
  const chgEl = $(ids[3]);
  clearInterval(quoteTimers[which]);
  if(!silent){
    box.classList.remove('hidden');
    nameEl.textContent = '行情加载中…';
    priceEl.textContent = '—'; chgEl.textContent = '';
  }
  fetchT('/api/quote?code='+encodeURIComponent(code)).then(r=>r.json()).then(d=>{
    if(!d.ok || d.latest <= 0){
      /* 拿不到最新价就不显示行情, 避免误导 */
      box.classList.add('hidden');
      return;
    }
    const c = CONTRACTS.find(x=>x.code===code);
    const cname = c ? c.name : code;
    const now = new Date();
    const diff = d.time ? Math.max(0, Math.round((now.getTime() - (new Date(now.toDateString()+' '+d.time)).getTime())/1000)) : null;
    nameEl.textContent = cname + ' 主力 ' + d.contract_code + ' · 更新 ' + d.time
      + (diff!=null ? '（约'+diff+'秒前）' : '');
    priceEl.textContent = fmt(d.latest);
    const up = d.change >= 0;
    chgEl.textContent = (up?'+':'')+d.change.toFixed(2)+'  '+(up?'+':'')+d.change_pct.toFixed(2)+'%';
    chgEl.className = 'qchg ' + (Math.abs(d.change_pct) < 0.005 ? 'flat' : (up ? 'up' : 'down'));
    /* 选中状态保持时每10秒自动刷新(v51.02: 收盘/非交易日跳过, 开市后自动恢复) */
    quoteTimers[which] = setInterval(()=>{
      if(selCode[which]!==code) return;
      if(!marketOpenNow(code)) return;
      loadQuote(code, which, true);
    }, 10000);
  }).catch(()=>{
    /* 网络失败同样隐藏, 不显示误导价格 */
    box.classList.add('hidden');
  });
}
$('qRefF').addEventListener('click',()=>{ if(selCode.F) loadQuote(selCode.F,'F'); });
$('qRefO').addEventListener('click',()=>{ if(selCode.O) loadQuote(selCode.O,'O'); });
$('qRefD').addEventListener('click',()=>{ if(selCode.D) loadQuote(selCode.D,'D'); });

/* 模式切换 (期货/期权); 调出方案时也走这里 */
function setMode(m){
  // 切走前: 记住当前模式的权益输入(两模式权益互相独立)
  if (curMode && $('equity') && curMode !== m) equityByMode[curMode] = $('equity').value;
  document.querySelectorAll('.mode').forEach(x=>x.classList.toggle('active', x.dataset.mode===m));
  curMode = m;
  $('futuresFields').classList.toggle('hidden', curMode!=='futures');
  $('optionsFields').classList.toggle('hidden', curMode!=='options');
  $('dualFields').classList.toggle('hidden', curMode!=='dual');
  if ($('sellerFields')) $('sellerFields').classList.toggle('hidden', curMode!=='seller');   // v53.0
  // v51.06: 加仓模式(第四种) —— 只换一块参数面板, 没有「最近方案」
  const _adF = $('addonFields');
  if (_adF) _adF.classList.toggle('hidden', curMode!=='addon');
  if (curMode === 'addon' && $('recentPlans')) $('recentPlans').classList.add('hidden');
  if (typeof renderPlans === 'function' && curMode !== 'addon') renderPlans();   // 最近方案区(三种模式各一套)
  if (typeof applyEquityForMode === 'function') applyEquityForMode(curMode);   // 切到该模式自己的权益
  if (curMode === 'seller' && typeof updateSellerUI === 'function') updateSellerUI();
  if (typeof updateDualLegUI === 'function') updateDualLegUI();               // 双买价格/权利金联动提示
  // v51.09: 自选列跟着模式换(但只在开仓计算页才显示, 在交易记录页调 setMode 不该冒出来)
  if (typeof syncFavCol === 'function')
    syncFavCol(($('calcArea') && !$('calcArea').classList.contains('hidden')) ? 'calc' : 'other');
  // ⚠ v50.60: 换模式先把结果区清空; 换回「上次算过的模式」才恢复它自己的结果
  restoreResultForMode(curMode);
}
document.querySelectorAll('.mode').forEach(m=>{
  m.addEventListener('click', ()=>setMode(m.dataset.mode));
});

/* 主题 */
function loadTheme(){
  const t = localStorage.getItem('oc-theme') || 'dark';
  applyTheme(t);
}
function applyTheme(t){
  document.body.dataset.theme = t;
  $('themeBtn').textContent = t==='dark' ? '☀️' : '🌙';
  localStorage.setItem('oc-theme', t);
}
$('themeBtn').addEventListener('click',()=>{
  applyTheme(document.body.dataset.theme==='dark' ? 'light' : 'dark');
});

/* 刷新页面: 网络中断/数据异常时一键 reload(数据存本地, 不会丢失) */
$('refreshBtn').addEventListener('click',()=>location.reload());

/* 字号档位: 小(sm) / 中(md) / 大(lg) — body class 覆盖 CSS 变量组 */
const FONT_LEVELS = ['sm','md','lg'];
let fontLevel = localStorage.getItem('oc-font') || 'md';
function applyFontLevel(lv, skipChart){
  if (!FONT_LEVELS.includes(lv)) lv = 'md';
  fontLevel = lv;
  document.body.classList.remove('fz-sm','fz-md','fz-lg');
  document.body.classList.add('fz-' + lv);
  localStorage.setItem('oc-font', lv);
  document.querySelectorAll('#fontSeg button').forEach(b=>{
    b.classList.toggle('active', b.dataset.fz === lv);
  });
  // 图表字号实时读 CSS 变量 → 已开图表需重建(含放大图); 页面初始化时 FundUI 尚未定义, 跳过
  if (!skipChart){
    try{
      if (FundUI && (FundUI.chartMonthly || FundUI.chartYearly)) FundUI.renderCharts();
      if (FundUI && FundUI.chartZoom) FundUI.closeChartZoom();
    }catch(e){}
  }
}
document.querySelectorAll('#fontSeg button').forEach(b=>{
  b.addEventListener('click', ()=>applyFontLevel(b.dataset.fz));
});
applyFontLevel(fontLevel, true);   // 初始: 只需设 class, 图表由 FundUI.init 后续按变量渲染

/* 窗口置顶 (Always on Top) */
let pinned = localStorage.getItem('oc-pin') === '1';
function applyPinUI(){
  $('pinBtn').classList.toggle('pinned', pinned);
  $('pinBtn').title = pinned ? '已置顶，点击取消' : '窗口置顶（始终显示在其他窗口之上）';
}
function requestPin(on){
  return fetchT('/api/pin', {method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({pin: on})}, 5000).then(r=>r.json()).then(d=>{
    if(!d.ok || !d.pinned) alert('置顶设置失败（可能窗口已被移动，请重试）');
  }).catch(()=>{ /* 服务未就绪则仅记住本地状态 */ });
}
function togglePin(){
  pinned = !pinned;
  localStorage.setItem('oc-pin', pinned ? '1' : '0');
  applyPinUI();
  requestPin(pinned);
}
$('pinBtn').addEventListener('click', togglePin);
applyPinUI();
if (pinned) requestPin(true);   // 上次置顶 → 本次打开自动恢复置顶

/* v51.02: 交易日历下发一次(供行情轮询判断); 每小时刷新, 跨零点的夜盘/跨日也能及时跟上 */
loadHolidays();
setInterval(loadHolidays, 3600 * 1000);

/* 退出 */
$('exitBtn').addEventListener('click',()=>{
  if(confirm('确定退出开仓计算器吗？')){ fetch('/api/shutdown'); }
});

/* 输入事件 */
['equity','entry','stop','target','marginRate','entryO','futMonth',
 'dualMonth','callStrike','callDelta','putStrike','dualIv','dualIvPct',
 'optMonth','optStrike'].forEach(id=>{
  const el = $(id);
  if (el) el.addEventListener('input',onInput);
});
/* 期权买方(v50.83/84): 价格/行权价/年月一改就刷新「乘数 · 算式 · 合约代码」提示 */
['entryO','optStrike','optMonth'].forEach(id=>{
  const el = $(id);
  if (el) el.addEventListener('input', updateEntryOUI);
});
/* 期权买方: 期权价格 ⇄ 每手权利金 联动 */
if ($('entryO')) $('entryO').addEventListener('input', ()=>{
  if ($('optPremium')) $('optPremium').value = optPremFromPrice($('entryO').value);
  updateEntryOUI();
});
if ($('optPremium')) $('optPremium').addEventListener('input', ()=>{
  $('entryO').value = optPriceFromPrem($('optPremium').value);
  updateEntryOUI();
});
/* 期权买方 delta: 做空(put) 自动带负号, 失焦统一 4 位小数
   ⚠ 单独绑(不放进上面的 onInput 列表): 要先改完正负号再算, 否则算的是改符号前的值 */
if ($('optDelta')){
  $('optDelta').addEventListener('input', ()=>{
    const el = $('optDelta'), v = String(el.value || '');
    if (dirO === 'short' && v && v.charAt(0) !== '-') el.value = '-' + v;
    if (dirO === 'long' && v && v.charAt(0) === '-') el.value = v.slice(1);
    onInput();
  });
  $('optDelta').addEventListener('blur', ()=>{ $('optDelta').value = fmtDelta4($('optDelta').value); });
}
/* 期权买方 持仓方向: 做多 → CALL(红框) / 做空 → PUT(青框) */
document.querySelectorAll('#dirSegO button').forEach(b=>{
  b.addEventListener('click', ()=>{
    if (b.dataset.dir === dirO) return;
    dirO = b.dataset.dir;
    document.querySelectorAll('#dirSegO button').forEach(x=>x.classList.toggle('active', x===b));
    // 方向变了: delta 正负跟着改, 合约代码里的 C/P 也跟着变
    const de = $('optDelta');
    if (de){
      const v = String(de.value || '');
      if (dirO === 'short' && v && v.charAt(0) !== '-') de.value = '-' + v;
      if (dirO === 'long' && v && v.charAt(0) === '-') de.value = v.slice(1);
    }
    updateEntryOUI();
    onInput();
  });
});
if ($('btnAddOpt')) $('btnAddOpt').addEventListener('click', () => addOptionsToTradeRecord());
if ($('btnAddOptSim')) $('btnAddOptSim').addEventListener('click', () => addOptionsToTradeRecord('options_sim'));
if ($('btnAddSeller')) $('btnAddSeller').addEventListener('click', () => addSellerToTradeRecord());

/* v53.4: 卖方「存为默认」—— 止盈/止损比例记在本机(localStorage)，下次打开计算器自动带出
   ⚠ 只是计算器的默认值，不写库、不影响已存的交易记录；记录里的比例由「加入记录」时带上 */
const TS_DEFAULT_KEY = 'oc-seller-ts';

function loadTsDefault(){
  try {
    const o = JSON.parse(localStorage.getItem(TS_DEFAULT_KEY) || 'null');
    if (!o || !o.tp || !o.sl) return null;
    return {tp: String(o.tp), sl: String(o.sl)};
  } catch (e){ return null; }
}

function updateTsDefaultHint(){
  const el = $('tsDefaultHint');
  if (!el) return;
  const d = loadTsDefault();
  el.textContent = d ? ('默认：止盈 ' + d.tp + '% / 止损 ' + d.sl + '%')
                     : '未设默认（用 67% / 100%）';
}

/** 套用默认值；⚠ 选项里没有这个值时别把下拉清空（value 设不进去会变 ''） */
function applyTsDefault(){
  const d = loadTsDefault();
  if (d){
    const tp = $('tpPctS'), sl = $('slPctS');
    if (tp){ tp.value = d.tp; if (!tp.value) tp.value = '67'; }
    if (sl){ sl.value = d.sl; if (!sl.value) sl.value = '100'; }
  }
  updateTsDefaultHint();
}

function saveTsDefault(){
  const tp = ($('tpPctS') || {}).value;
  const sl = ($('slPctS') || {}).value;
  if (!tp || !sl){ alert('先选好止盈 / 止损比例'); return; }
  try { localStorage.setItem(TS_DEFAULT_KEY, JSON.stringify({tp: tp, sl: sl})); } catch (e){}
  updateTsDefaultHint();
  const b = $('btnSaveTsDefault');
  if (b){
    const t0 = b.textContent;
    b.textContent = '✓ 已存为默认';
    setTimeout(() => { b.textContent = t0; }, 1400);
  }
  updateSellerUI();
  if (curMode === 'seller') calcSeller();
}

/** v53.0: 卖方测算 → 交易记录(卖出开仓) */
async function addSellerToTradeRecord(){
  if (curMode !== 'seller'){ alert('请先切到开仓计算器的「期权卖方」'); return; }
  const d = lastCalcS;
  if (!d){ alert('测算结果还没生成，请稍候再点'); return; }
  if (!d.enough_lots || !(d.max_lots > 0)){ alert('当前测算开不出 1 手（可投入金额不足），无法加入记录'); return; }
  if (!d.contract_code){ alert('请先填「合约年月」与「行权价」，才能拼出合约代码'); return; }
  const now = new Date();
  const und = d.code + (d.month || '');
  const payload = {
    mode: 'seller',
    underlying: und,
    contract: d.contract_code,
    batch: newBatch(),
    op_type: 'open',
    direction: 'sell',                       // 卖方 = 卖出开仓
    call_put: d.call_put,
    open_date: now.toISOString().slice(0, 10),
    open_time: now.toTimeString().slice(0, 5),
    open_price: d.entry_price,               // 期权报价口径
    qty: d.max_lots,
    premium: Math.round(d.premium_per_lot * d.max_lots * 100) / 100,   // 收到的权利金
    open_delta: d.delta,
    open_state: 'normal',
    tp_price: d.tp_price,                    // v53.1: 详情持仓表要显示
    sl_price: d.sl_price,
    tp_pct: d.tp_pct,                        // v53.4: 把比例一起存下来(详情直接显示, 不再反推)
    sl_pct: d.sl_pct,
    margin_per_lot: d.margin_per_lot,        // v53.6: 每手保证金(手填或估算), 详情页算占用
    open_equity: d.equity,                   // v53.6: 开仓时权益 —— 算「占权益多少」的分母
    note: '来自开仓计算器 · 期权卖方 ' + d.contract + (d.month ? ' ' + d.month : '')
          + ' ' + d.direction_name + ' 行权价 ' + (d.strike_fmt || '—')
          + ' @' + fmtTrim(d.entry_price) + ' 止盈 ' + fmtTrim(d.tp_price) + ' / 止损 ' + fmtTrim(d.sl_price),
  };
  try {
    const r = await fetchT('/api/trades/upsert', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(payload)});
    const j = await r.json();
    if (!j.ok){ alert('加入记录失败：' + (j.error || '未知错误')); return; }
    if (typeof TradeUI !== 'undefined'){
      TradeUI.setMode('seller');
      await TradeUI.refresh();
      const tab = document.querySelector('#mainTabs .maintab[data-tab="tradesSeller"]');
      if (tab) tab.click();
      TradeUI.loadDetail(und, payload.batch);
    }
  } catch (e) {
    alert('加入记录失败：' + e);
  }
}
/* 双买 delta(v50.62): put 一边输就自动带负号(免得后端报「put delta 必须小于 0」); 失焦统一 4 位小数 */
[['putDelta', false], ['callDelta', true]].forEach(([id, canBePositive])=>{
  const el = $(id);
  if (!el) return;
  el.addEventListener('input', ()=>{
    const v = String(el.value || '');
    if (!canBePositive && v && v.charAt(0) !== '-') el.value = '-' + v;
    onInput();
  });
  el.addEventListener('blur', ()=>{ el.value = fmtDelta4(el.value); });
});
/* 双买: 期权价格 / 每手权利金 联动(v50.60) —— 改哪个都自动补另一个, 再重算 */
[['callPrice','callPremium'],['putPrice','putPremium']].forEach(([pid, mid])=>{
  const pe = $(pid), me = $(mid);
  if (!pe || !me) return;
  pe.addEventListener('input', ()=>{
    me.value = premFromPrice(pe.value);
    updateDualLegUI();
    onInput();
  });
  me.addEventListener('input', ()=>{
    pe.value = priceFromPrem(me.value);
    updateDualLegUI();
    onInput();
  });
});
/* 持仓方向 双按钮: 做多(红) / 做空(青) */
document.querySelectorAll('#dirSeg button').forEach(b=>{
  b.addEventListener('click', ()=>{
    if (b.dataset.dir === dirF) return;
    dirF = b.dataset.dir;
    document.querySelectorAll('#dirSeg button').forEach(x=>x.classList.toggle('active', x===b));
    onInput();
  });
});

/* 计算 */
/* ===================== 加仓计算(v51.06) =====================
   输入: 当前权益(共用顶部「当前总权益」) + 加仓位置(软止损 0.5% / 执行线 1%)
   输出: 这笔加仓最多能加多少钱的仓 = 权益 × 比例(风险额度口径) */
let addonPos = 'soft';
const ADDON_POS_TXT = {soft: '软止损加仓', exec: '执行线加仓'};

function addonCalc(){
  const eq = (parseFloat($('equity').value) || 0) * 10000;   // 万元 → 元
  if (!eq){
    hideAllResults();
    $('empty').classList.remove('hidden');
    $('empty').textContent = '请先填写左侧「当前总权益」，再选加仓位置';
    return;
  }
  fetchT('/api/calc/addon', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({equity: eq, position: addonPos})})
    .then(r=>r.json()).then(d=>{
      if (!d.ok){ showError(d.error || '计算失败'); return; }
      renderAddon(d);
    })
    .catch(()=>showError('应用服务连接已断开：请关闭窗口后重新双击桌面「期货开仓计算器」图标启动。测算在本机完成，无需联网。'));
}

function renderAddon(d){
  hideAllResults();
  $('empty').classList.add('hidden');
  const box = $('resultA');
  if (!box) return;
  const money = v => 'CN¥' + Number(v || 0).toLocaleString('en-US', {maximumFractionDigits: 2});
  const wan = v => (Number(v || 0) / 10000).toLocaleString('en-US', {maximumFractionDigits: 2});
  const opts = (d.options || []).map(o =>
    '<div class="addon-opt' + (o.position === d.position ? ' on' : '') + '">'
    + '<div class="ao-name">' + escHtml(o.name) + '</div>'
    + '<div class="ao-pct">权益 × ' + o.risk_percent + '%</div>'
    + '<div class="ao-amt">' + money(o.max_amount) + '</div></div>').join('');
  box.innerHTML = `
    <div class="ratio-strip anim">
      <span class="l">最多可加仓 · ${escHtml(d.position_name)}</span>
      <span class="badge good"><span class="ico">◈</span>权益 × ${d.risk_percent}%</span>
    </div>
    <div class="addon-big">
      <span class="ab-l">最多加</span>
      <b class="ab-v">${money(d.max_amount)}</b>
      <span class="ab-u">的仓</span>
    </div>
    <div class="tip">当前权益 <b>${wan(d.equity)} 万元</b> × ${d.risk_percent}% = <b>${money(d.max_amount)}</b>
      —— 风险额度口径：这笔加仓最多亏这么多，原有持仓的预算不动。</div>
    <div class="addon-opts">${opts}</div>`;
  box.classList.remove('hidden');
}

document.querySelectorAll('#addonPos .pick-opt').forEach(b=>{
  b.addEventListener('click', ()=>{
    addonPos = b.dataset.pos || 'soft';
    document.querySelectorAll('#addonPos .pick-opt').forEach(x=>{
      const on = x.dataset.pos === addonPos;
      x.classList.toggle('active', on);
      x.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    if (curMode === 'addon') addonCalc();
  });
});

function onInput(){
  // v51.06: 加仓模式只认「当前权益 + 加仓位置」, 不能让三个开仓模式的算法跑起来(参数块是隐藏的)
  if(curMode==='addon'){ addonCalc(); return; }
  if(curMode==='futures'){ updateTickHint(); calcFutures(); }
  else if(curMode==='dual'){ calcDual(); }      // v50.59 期权双买
  else if(curMode==='seller'){ calcSeller(); }  // v53.0 期权卖方
  else calcOptions();
}

/* ===================== 期权双买(v50.59) ===================== */
let lastCalcD = null;          // 最近一次双买测算结果, 供「📥 加入记录」用
let lastCalcO = null;          // 最近一次期权买方结果 (v50.60: 切模式时用来恢复)

/* ---- 结果区显隐(v50.60): 三个模式各自一块, 必须一起隐藏, 否则上个模式的结果会残留 ---- */
function hideAllResults(){
  ['resultF','resultO','resultD','resultS','resultA'].forEach(id=>{
    const el = $(id);
    if (el) el.classList.add('hidden');
  });
}

/* ---- 作废某个模式的测算缓存(v50.65) ----
   缓存只该保存「当前参数算出来的有效结果」。输入被清空 / 参数被改到算不出来时,
   必须一起作废, 否则「切走再切回这个模式」会走 restoreResultForMode 把旧结果翻出来,
   表现为「输入框是空的, 下面却挂着上一次的结果」 */
function clearCalcCache(mode){
  if (mode === 'futures') lastCalcF = null;
  else if (mode === 'options') lastCalcO = null;
  else if (mode === 'dual') lastCalcD = null;
  else if (mode === 'seller') lastCalcS = null;
}

/* ---- 双买: 期权价格(单价) ⇄ 每手权利金 双向换算 ----
   期权价格 = 行情里的单吨/单点报价; 每手权利金 = 期权价格 × 期权乘数
   ⚠ 乘数取当前所选标的的 opt_mult(缺省=mult), 没选标的时按 1 处理 */
/* ---- 品种的「价格 → 每手金额」乘数(v50.69) ----
   期权用 opt_mult, 缺省回落到期货乘数 —— 与后端 `_option_mult()` 同一口径。
   用途: 期权权利金 = 开仓价(行情报价) × 该乘数 × 手数 */
function optMultOf(code){
  const c = CONTRACTS.find(x => String(x.code).toLowerCase() === String(code || '').toLowerCase());
  return (c && (c.opt_mult || c.mult)) || 1;
}
function dualOptMult(){
  return optMultOf(selCode.D);
}
/* 报价单位(元/吨 等): which = 'O' 期权买方 / 'D' 双买 */
function optUnitTxt(which){
  const code = (which === 'D') ? selCode.D : selCode.O;
  const c = CONTRACTS.find(x => String(x.code).toLowerCase() === String(code || '').toLowerCase());
  const u = (c && c.unit) ? String(c.unit).split('/')[0] : '';
  return u ? ('元/' + u) : '元';
}
function dualUnitTxt(){
  return optUnitTxt('D');
}
/* v50.83/84: 期权买方 —— 期权价格是「报价」，每手权利金 = 报价 × 乘数。
   这里把乘数/算式/拼出来的合约代码实时写出来，并按方向把卡片切成 CALL(红) / PUT(青) */
function optCpO(){ return dirO === 'short' ? 'P' : 'C'; }
/* 合约代码 = 品种 + 年月 + C/P + 行权价(与「交易记录·期权买方」同一写法); 缺年月或行权价则空 */
function optContractCodeO(){
  const mo = $('optMonth') ? String($('optMonth').value || '').trim() : '';
  const k = $('optStrike') ? parseFloat($('optStrike').value) : NaN;
  if (!selCode.O || !/^\d{3,4}$/.test(mo) || !(k > 0)) return '';
  return String(selCode.O).toLowerCase() + mo + optCpO() + fmtTrim(k);
}
function updateEntryOUI(){
  const isPut = dirO === 'short';
  const card = $('optLegCard');
  if (card){
    card.classList.toggle('put', isPut);
    card.classList.toggle('call', !isPut);
  }
  if ($('optLegBadge')){
    $('optLegBadge').textContent = isPut ? 'PUT' : 'CALL';
    $('optLegBadge').className = 'cp-badge ' + (isPut ? 'put' : 'call');
  }
  if ($('optLegName')) $('optLegName').textContent = isPut ? '看跌腿' : '看涨腿';
  if ($('optLegSub')) $('optLegSub').textContent = isPut ? '买入 · 标的跌则赚' : '买入 · 标的涨则赚';
  if ($('unitO')) $('unitO').textContent = '（' + optUnitTxt('O') + '）';
  const he = $('entryOHint');
  if (!he) return;
  if (!selCode.O){ he.textContent = '选好标的后，这里按 期权价格 × 合约乘数 算出每手权利金'; return; }
  const m = optMultOf(selCode.O);
  const pv = parseFloat($('entryO').value);
  const code = optContractCodeO();
  he.textContent = '合约乘数 ' + m + ' · ' + (pv > 0 ? fmt(pv) : '—') + ' × ' + m
    + ' = 每手 ' + (pv > 0 ? '¥' + fmt(pv * m) : '—')
    + (code ? ' · 合约 ' + code : ' · 填「合约年月 + 行权价」自动拼合约代码');
}
/* 期权价格 ⇄ 每手权利金 双向联动(与双买两腿同一套: 改哪个都自动补另一个) */
function optPremFromPrice(price){
  const v = parseFloat(price), m = optMultOf(selCode.O);
  return (v > 0) ? fmtTrim(v * m) : '';
}
function optPriceFromPrem(prem){
  const v = parseFloat(prem), m = optMultOf(selCode.O) || 1;
  return (v > 0) ? fmtTrim(v / m) : '';
}
function premFromPrice(price){
  const v = parseFloat(price), m = dualOptMult();
  return (v > 0) ? fmtTrim(v * m) : '';
}
function priceFromPrem(prem){
  const v = parseFloat(prem), m = dualOptMult() || 1;
  return (v > 0) ? fmtTrim(v / m) : '';
}
function updateDualLegUI(){
  const m = dualOptMult(), u = dualUnitTxt();
  if ($('callPriceUnit')) $('callPriceUnit').textContent = '（' + u + '）';
  if ($('putPriceUnit'))  $('putPriceUnit').textContent  = '（' + u + '）';
  const sets = [['callPrice','callPremium','callLegHint'], ['putPrice','putPremium','putLegHint']];
  sets.forEach(([pid, mid, hid])=>{
    const pe = $(pid), me = $(mid), he = $(hid);
    if (!he) return;
    const pv = parseFloat(pe && pe.value), mv = parseFloat(me && me.value);
    he.textContent = '乘数 ' + m + ' · ' + (pv > 0 ? fmt(pv) : '—') + ' × ' + m
      + ' = 每手 ' + (mv > 0 ? '¥' + fmt(mv) : '—');
  });
}

/* ---- 切模式时的结果处理(v50.60): 先清空; 换回「上次算过的模式」直接渲染缓存结果 ----
   ⚠ 不重新请求接口 —— 缓存就是该模式最近一次的测算结果, 参数在表单里原样保留 */
function restoreResultForMode(m){
  hideAllResults();
  if (m === 'addon'){ addonCalc(); return; }   // v51.06: 加仓模式自己一套(不复用三模式缓存)
  if (m === 'futures' && lastCalcF){ renderF(lastCalcF); return; }
  if (m === 'dual' && lastCalcD){ renderD(lastCalcD); return; }
  if (m === 'options' && lastCalcO){ renderO(lastCalcO); return; }
  if (m === 'seller' && lastCalcS){ renderS(lastCalcS); return; }   // v53.0 期权卖方
  onInput();     // 该模式还没算过 → 走正常流程(填全了自动算, 没填全就是空态)
}

function calcDual(){
  const eq = (parseFloat($('equity').value) || 0) * 10000;   // 万元 → 元
  if(!selCode.D){ showEmpty('请先选择开仓标的（支持代码 / 中文搜索）'); return; }
  if(!eq){ showEmpty('请先填写当前总权益'); return; }
  const month = ($('dualMonth').value || '').trim();
  const cS = $('callStrike').value, cD = $('callDelta').value, cP = $('callPremium').value;
  const pS = $('putStrike').value,  pD = $('putDelta').value,  pP = $('putPremium').value;
  if(!month || cS === '' || cD === '' || cP === '' || pS === '' || pD === '' || pP === ''){
    showEmpty('请完整填写：合约年月 + 两腿的行权价 / delta / 每手权利金');
    return;
  }
  fetchT('/api/calc/dual',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({
      equity: eq, code: selCode.D, month: month,
      risk_percent: $('riskAmountD').value ? parseFloat($('riskAmountD').value) : 3,
      call_strike: cS, call_delta: cD, call_premium: cP,
      put_strike: pS,  put_delta: pD,  put_premium: pP,
    })})
    .then(r=>r.json()).then(d=>{
      if(!d.ok){ showError(d.error||'计算失败'); return; }
      renderD(d);
    }).catch(()=>showError('应用服务连接已断开：请关闭窗口后重新双击桌面「期货开仓计算器」图标启动。测算在本机完成，无需联网。'));
}

function renderD(d){
  lastCalcD = d;
  $('empty').classList.add('hidden');
  hideAllResults();
  $('resultD').classList.remove('hidden');
  const pctTxt = fmtTrim(d.risk_percent != null ? d.risk_percent : (parseFloat($('riskAmountD').value) || 3));
  const eqWanTxt = fmtTrim(parseFloat($('equity').value) || 0);
  $('rIvBadgeD').innerHTML = '<span class="ico">◈</span>权益 × ' + pctTxt + '%';
  $('rBudgetD').innerHTML = fmtMoney(d.budget) + ' <span class="dim" style="font-size:12px">＝ 权益 ' + eqWanTxt + ' 万 × ' + pctTxt + '%</span>';
  $('rQtyCD').textContent = d.call.qty;
  $('rQtyPD').textContent = d.put.qty;
  $('rContractD').textContent = d.contract + '（' + d.code + (d.month ? ' · ' + d.month : '') + '）';
  $('rDeltaD').innerHTML = '<b>' + Number(d.net_delta).toFixed(4) + '</b>'
    + (d.delta_gap_pct <= 2
        ? ' <span style="color:var(--good)">（中性）</span>'
        : ' <span style="color:var(--sub)">（两腿差 ' + d.delta_gap_pct + '%，取整所致）</span>');
  /* v50.81: 手数按「delta 中性优先」定, 预算可能用不完 —— 说明清楚, 免得以为是算错了 */
  const qh = $('rQtyHintD');
  if (qh){
    if (!d.enough_lots || !(d.budget_left >= 1)){
      qh.innerHTML = '';
    } else {
      qh.innerHTML = '按 delta 中性只能配到 <b>' + d.call.qty + ' : ' + d.put.qty + '</b>，预算还剩 '
        + fmtMoney(d.budget_left) + (d.next_pair
          ? ('；再多配一组（' + d.next_pair.call + ' 手 call + ' + d.next_pair.put + ' 手 put）需 '
             + fmtMoney(d.next_pair.cost) + '，超预算')
          : '')
        + ' —— 配比优先，不为了花完预算破坏两腿平衡。';
    }
  }
  /* 目标价位表(v50.60): 按「期权价格」口径给 —— 持仓总价值涨到 N 倍权利金时, 单腿期权价格要到的位置 */
  const _u = (d.unit || '').split('/')[0];
  const _uTxt = _u ? ('（元/' + _u + '）') : '';
  /* v50.98: 组合价并进同一张表(第 4 列) —— 不再单独占一块
     Call / Put 是「一腿归零、另一腿独撑」的单腿目标价; 组合价是两腿按手数合成的价格(两腿同步涨) */
  const _cQ = (d.call && d.call.qty) || 0, _pQ = (d.put && d.put.qty) || 0;
  $('rTargetsD').innerHTML = d.enough_lots ? (
    '<div class="dt-head">'
    + '<span class="dt-ico">🎯</span>'
    + '<span class="dt-title">止盈目标价位<small>组合价 = 两腿按手数合成；Call / Put 是一腿归零时的单腿目标价</small></span>'
    + '<span class="dt-sum">合计 <b id="rTgtSumD">' + fmtMoney(d.total_premium) + '</b>'
    + (d.combo_price != null ? ' · 组合价 ' + fmtMoney(d.combo_price) : '')
    + (_cQ && _pQ ? ' · ' + _cQ + 'C / ' + _pQ + 'P' : '') + '</span>'
    + '</div>'
    + '<table class="dual-target-tbl combo-tbl"><thead><tr>'
    + '<th>目标</th><th class="cp-call">Call 目标价' + _uTxt + '</th>'
    + '<th class="cp-put">Put 目标价' + _uTxt + '</th>'
    + '<th class="combo-px" title="两腿报价按手数加起来的价格（当前 1 组合 = ' + (_cQ ? _cQ + ' 手 call' : '') + ' + ' + (_pQ ? _pQ + ' 手 put' : '') + '）">组合价' + _uTxt + '</th>'
    + '</tr></thead><tbody>'
    + d.targets.map(t =>
        '<tr><td class="dt-n"><b>' + t.n + '×</b><span class="dt-val">合计 ' + fmtMoney(t.value) + '</span></td>'
        + '<td class="big call cp-call"><span class="dt-px">¥' + fmt(t.call_price_unit) + '</span>'
        + '<span class="dt-mult">' + t.call_mult + '×</span>'
        + '<span class="dt-per">每手 ' + fmtMoney(t.call_price) + '</span></td>'
        + '<td class="big put cp-put"><span class="dt-px">¥' + fmt(t.put_price_unit) + '</span>'
        + '<span class="dt-mult">' + t.put_mult + '×</span>'
        + '<span class="dt-per">每手 ' + fmtMoney(t.put_price) + '</span></td>'
        + '<td class="big combo"><span class="dt-px">¥' + fmt(t.combo_target) + '</span>'
        + '<span class="dt-mult">' + t.n + '×</span>'
        + '<span class="dt-per">' + (_cQ && _pQ ? _cQ + 'C+' + _pQ + 'P' : '两腿合计') + '</span></td></tr>'
      ).join('')
    + '</tbody></table>'
    + '<div class="tip">三列价位都可用盘面报价直接挂单：<b>组合价</b> = 手数 × 该腿报价 再加总'
    + (_cQ && _pQ ? ('（当前就是 ' + _cQ + '×call + ' + _pQ + '×put）') : '')
    + '，盯盘时把两腿报价加起来对；<b>Call / Put 目标价</b>是「一腿归零、另一腿独撑」的口径 —— '
    + '涨到 Call 目标价就平 call 腿（此时 put 已基本归零），跌到 Put 目标价就平 put 腿。</div>'
  ) : '';
  /* v50.66: 这两格是「Call / Put」两个值并排, 用腿色区分, 免得看串 */
  if ($('rPriceD')) $('rPriceD').innerHTML =
    '<span class="cp-call">' + (d.call.price_per_unit != null ? '¥' + fmt(d.call.price_per_unit) : '—') + '</span>'
    + ' <span style="opacity:.5">/</span> '
    + '<span class="cp-put">' + (d.put.price_per_unit != null ? '¥' + fmt(d.put.price_per_unit) : '—') + '</span>';
  if ($('rPremPerLotD')) $('rPremPerLotD').innerHTML =
    '<span class="cp-call">' + fmtMoney(d.call.premium_per_lot) + '</span>'
    + ' <span style="opacity:.5">/</span> '
    + '<span class="cp-put">' + fmtMoney(d.put.premium_per_lot) + '</span>';
  /* v50.61: IV / IV 百分位来自左侧输入(测算本身不需要它, 只随记录留档) */
  const _ivV = parseFloat($('dualIv').value), _ivPV = parseFloat($('dualIvPct').value);
  if ($('rIvD')) $('rIvD').textContent = (_ivV > 0) ? fmtTrim(_ivV) + '%' : '—';
  if ($('rIvPctD')) $('rIvPctD').textContent = isFinite(_ivPV) ? fmtTrim(_ivPV) + '%' : '—';
  // v50.95: 手续费条 —— 两腿各按「报价 × 乘数 × 手数」算, 含费实际付出 = 权利金 + 往返费
  if ($('rFeeD')){
    const f = d.fees;
    const legsTxt = (f && f.call && f.put)
      ? ('call ' + d.call.qty + ' 手 ' + feeMoney(f.call.fee_open)
         + ' + put ' + d.put.qty + ' 手 ' + feeMoney(f.put.fee_open))
      : '';
    $('rFeeD').innerHTML = f ? feeStripHTML(f, {
      isOpt: true, legsText: legsTxt,
      net: '含费实际付出 <b>' + feeMoney(d.total_premium_net)
        + '</b><span style="opacity:.75">（权利金 + 往返费）</span>',
      tip: '两腿手续费分开算（按各自的报价 × 乘数 × 手数）；往返 = 开仓 + 平仓。'
        + '含费实际付出 = 两腿权利金 + 往返手续费。',
    }) : '';
  }
  const warn = $('rWarnD');
  if (!d.enough_lots){
    warn.classList.remove('hidden');
    warn.innerHTML = '⚠ ' + (d.message || '按当前预算与权利金，两腿都买不到 1 手，建议不开仓');
  } else warn.classList.add('hidden');
}

/* 双买测算 → 交易记录: 两条腿写进同一个批次(主表显示为一条记录) */
async function addDualToTradeRecord(){
  if (curMode !== 'dual'){ alert('请先切到开仓计算器的「期权双买」'); return; }
  const d = lastCalcD;
  if (!d){ alert('测算结果还没生成，请稍候再点'); return; }
  if (!d.enough_lots || !d.call.qty || !d.put.qty){
    alert('当前测算两腿都买不到 1 手（预算不足），无法加入记录');
    return;
  }
  if (!d.call.contract_code || !d.put.contract_code){
    alert('请先填写合约年月（如 2611）');
    return;
  }
  const batch = newBatch();
  const today = new Date().toISOString().slice(0, 10);
  const _ivV = parseFloat($('dualIv').value), _ivPV = parseFloat($('dualIvPct').value);
  const _ivNum = (isFinite(_ivV) && _ivV > 0) ? _ivV : null;
  const _ivPctNum = isFinite(_ivPV) ? _ivPV : null;
  const _ivNote = _ivNum != null ? (' · IV ' + fmtTrim(_ivNum) + '%'
    + (_ivPctNum != null ? '（百分位 ' + fmtTrim(_ivPctNum) + '%）' : '')) : '';
  const legs = [
    // v50.67: open_price 存「期权价格」(行情报价口径, 与止盈目标价同一口径) ——
    //   之前误存成每手权利金(= 期权价格 × 期权乘数), 乘数>1 的品种价格会凭空放大几十倍
    { cp: 'C', contract: d.call.contract_code, qty: d.call.qty,
      price: d.call.price_per_unit,
      prem: d.call.premium_per_lot, total: d.call.premium_total, delta: d.call.delta },
    { cp: 'P', contract: d.put.contract_code, qty: d.put.qty,
      price: d.put.price_per_unit,
      prem: d.put.premium_per_lot, total: d.put.premium_total, delta: d.put.delta },
  ];
  try {
    for (const l of legs){
      const r = await fetchT('/api/trades/upsert', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({
          mode: 'dual', underlying: d.code, contract: l.contract, batch: batch,
          op_type: 'open', direction: 'buy', call_put: l.cp, open_date: today,
          open_price: l.price, qty: l.qty, premium: l.total, open_delta: l.delta,
          iv: _ivNum, iv_pct: _ivPctNum,
          note: '来自开仓计算器 · ' + d.contract + ' ' + d.month + ' 双买' + _ivNote,
        })});
      const j = await r.json();
      if (!j.ok){ alert('加入记录失败：' + (j.error || '未知错误')); return; }
    }
    // v50.60: 与期货模式一致 —— 不弹成功框, 直接跳到「交易记录 · 期权双买」并打开这条记录
    if (typeof TradeUI !== 'undefined'){
      TradeUI.setMode('dual');
      await TradeUI.refresh();
      const tab = document.querySelector('#mainTabs .maintab[data-tab="tradesDual"]');
      if (tab) tab.click();
      TradeUI.loadDetail(d.code, batch);
    }
  } catch(e){ alert('加入记录失败：' + e); }
}

function calcFutures(){
  const eq = (parseFloat($('equity').value) || 0) * 10000;   // 万元 → 元
  const entry = parseFloat($('entry').value);
  const stop = parseFloat($('stop').value);
  const target = parseFloat($('target').value);
  const mr = parseFloat($('marginRate').value) || 16;
  if(!selCode.F){
    showEmpty('请先选择开仓标的（支持代码 / 中文搜索）');
    return;
  }
  if(!eq || !entry || !stop || !target){
    showEmpty('请完整填写：总权益、开仓价、止损价、止盈价');
    return;
  }
  fetchT('/api/calc/futures',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({equity:eq,code:selCode.F,direction:dirF,
      entry,stop,target,margin_rate:mr/100,
      risk_percent: $('riskAmount').value ? parseFloat($('riskAmount').value) : 1})})
    .then(r=>r.json()).then(d=>{
      if(!d.ok){ showError(d.error||'计算失败'); return; }
      renderF(d);
    }).catch(()=>showError('应用服务连接已断开：请关闭窗口后重新双击桌面「期货开仓计算器」图标启动。测算在本机完成，无需联网。'));
}

/* v50.95: 手续费金额一律带两位小数(¥0.65/手这种), 不能用 fmtMoney(它取整到元) */
const feeMoney = v => '¥' + Number(v || 0).toLocaleString('en-US',
  {minimumFractionDigits: 2, maximumFractionDigits: 2});

/* v50.95: 计算器结果区的「手续费」条 —— 三个模式共用一套 markup(.fee-strip)
   ⚠ 金额全部来自后端 calc_*.fees(= row_fee + FEE_TABLE, 与交易记录同一套),
     前端只排版不重算 —— 否则计算器算出来的手续费跟记录里迟早对不上 */
function feeStripHTML(f, o){
  o = o || {};
  if (!f) return '';
  const head = '<span class="fs-hd">💸 手续费<small>交易所 + ¥0.01/手</small></span>';
  if (f.known === false){
    return '<div class="fee-strip warn">' + head
      + '<span class="fs-item">费率表里没收录该品种的' + (o.isOpt ? '期权' : '期货')
      + '费率 → 这里按 ¥0 计（不代表真的免手续费）</span></div>';
  }
  const qty = Number(f.qty) || 0;
  const items = [];
  items.push('<span class="fs-item">开仓 <b>' + feeMoney(f.fee_open) + '</b><em>'
    + (o.legsText || (qty > 1 ? (qty + ' 手 × ' + feeMoney(f.fee_per_lot)) : (qty + ' 手'))) + '</em></span>');
  items.push('<span class="fs-item">平仓 <b>' + feeMoney(f.fee_close) + '</b><em>'
    + (o.closeHint || '平昨费率') + '</em></span>');
  items.push('<span class="fs-item">往返 <b>' + feeMoney(f.fee_round) + '</b><em>开 + 平</em></span>');
  // 平今费率与平昨不同时才额外列一行(期权很多品种平今只收申报费, 差得不少)
  if (!f.same_close){
    items.push('<span class="fs-item today">平今 <b>' + feeMoney(f.fee_close_today)
      + '</b><em>当天平</em></span>');
  }
  const net = o.net ? '<span class="fs-net">' + o.net + '</span>' : '';
  return '<div class="fee-strip" title="' + (o.tip
    || '手续费按当前手数与价格估算：交易所标准 + 0.01 元/手（宏源口径）；平仓按同一价格算，比例费率的品种会略有出入') + '">'
    + head + items.join('<span class="fs-dot">·</span>') + net + '</div>';
}

let lastCalcF = null;   // 最近一次期货测算结果, 供「📥 加入记录」用
function renderF(d){
  lastCalcF = d;
  $('empty').classList.add('hidden');
  hideAllResults();
  $('resultF').classList.remove('hidden');
  $('rBudgetF').textContent = fmtMoney(d.budget);
  // 当前风险额度核对: 徽章 权益 × X% + 预算公式行(如 权益 9万 × 1.5%)
  const pctUsed = d.risk_percent != null ? d.risk_percent : (parseFloat($('riskAmount').value) || 1);
  const pctTxt = fmtTrim(pctUsed);
  const eqWanTxt = fmtTrim(parseFloat($('equity').value) || 0);
  $('rIvBadgeF').innerHTML = '<span class="ico">◈</span>权益 × ' + pctTxt + '%';
  $('rFormulaF').innerHTML = '＝ 权益 <b>' + eqWanTxt + ' 万</b> × ' + pctTxt + '%';
  $('rLotsF').textContent = d.max_lots;
  $('rRatioF').textContent = d.pl_ratio.toFixed(2);
  $('rContractF').textContent = d.contract
    + (($('futMonth') && ($('futMonth').value || '').trim()) ? ' ' + ($('futMonth').value || '').trim() : '')
    + '（' + d.code + ' · ' + d.exchange + '）';
  $('rMultF').textContent = d.mult+' '+d.unit;
  $('rMarginF').textContent = fmtMoney(d.margin_per_lot);
  $('rRiskF').textContent = fmtMoney(d.per_lot_risk);
  $('rRewardF').textContent = fmtMoney(d.per_lot_reward);
  $('rRiskUsedF').textContent = fmtMoney(d.risk_used);
  $('rMaxRewardF').textContent = fmtMoney(d.max_reward);
  $('rMarginUsedF').textContent = fmtMoney(d.margin_used);
  // v50.95: 手续费条(开仓 / 平仓 / 往返) + 含费口径的最大亏损与止盈净利
  if ($('rFeeF')){
    $('rFeeF').innerHTML = d.fees ? feeStripHTML(d.fees, {
      isOpt: false,
      net: '含费：最大亏损 <b>' + feeMoney(d.max_loss_net) + '</b> ｜ 止盈净利 <b class="gold">'
        + feeMoney(d.max_reward_net) + '</b>',
      tip: '手续费 = 交易所标准 + 0.01 元/手（开、平各收一次）。'
        + '含费最大亏损 = 实际最大风险金额 + 往返手续费；含费止盈净利 = 止盈金额 − 往返手续费。'
        + '平仓手续费按开仓价估算（比例费率的品种实际按平仓价算，会略有出入）。',
    }) : '';
  }
  $('rBadgeLabel').textContent = d.direction==='long' ? '做多决策' : '做空决策';

  /* 阶梯止盈: 2R~5R 逐级止盈价, 按方向对齐颜色 (做多红/做空青) */
  const dirLong = d.direction === 'long';
  $('rLadderDirF').textContent = dirLong ? '（做多 · 逐级上移）' : '（做空 · 逐级下移）';
  $('rLadderNoteF').textContent = '1R = 止损价差' + (d.entry != null ? ' · 开仓 ' + fmtTrim(d.entry) : '');
  const grid = $('rLadderGridF');
  if (d.ladder && d.ladder.length){
    grid.innerHTML = d.ladder.map(s=>{
      const p = s.price;
      const lvl = s.r + 'R';
      const cls = dirLong ? 'long' : 'short';
      const arrow = dirLong ? '↗' : '↘';
      const profitTxt = fmtMoney(s.per_lot_profit);
      return '<div class="rung" title="分批止盈：每达一档平一部分，剩余仓位目标移到下一档">' +
        '<div class="rt"><b>' + lvl + '</b><span class="ad">' + arrow + '</span></div>' +
        '<div class="rq ' + cls + '">' + fmtTrim(p) + '</div>' +
        '<div class="rp">每手浮盈 <b>' + profitTxt + '</b></div>' +
      '</div>';
    }).join('');
  } else {
    grid.innerHTML = '<div class="plans-empty">暂无阶梯止盈数据</div>';
  }

  const good = $('rBadgeGood'), bad = $('rBadgeBad'), warn = $('rWarn');
  if(!d.enough_lots){
    /* 资金不足 1 手 -> 硬性不开仓 */
    good.classList.add('hidden');
    bad.classList.remove('hidden');
    bad.innerHTML = '<span class="ico">✕</span>不开仓';
    warn.classList.remove('hidden');
    warn.innerHTML = '⛔ 资金不足 1 手（每手保证金 '+fmtMoney(d.margin_per_lot)+'），按风控要求<b>不开仓</b>。';
  } else if(d.participate){
    good.classList.remove('hidden');
    good.innerHTML = '<span class="ico">✓</span>可以参与';
    bad.classList.add('hidden');
    warn.classList.add('hidden');
  } else {
    good.classList.add('hidden');
    bad.classList.remove('hidden');
    bad.innerHTML = '<span class="ico">✕</span>不建议参与';
    warn.classList.remove('hidden');
    warn.innerHTML = '⚠ 盈亏比 '+d.pl_ratio.toFixed(2)+' < 1.5，按风控要求<b>不建议参与</b>。';
  }
}

/* ===== v51.07: 开仓状态(期权买方) =====
   正常开仓: 默认 3% 权益, 阶段止盈 2/3/4/6 倍
   移动止损触发后开仓: 默认 0.75% 权益, 阶段性止盈 4/8/12/16 倍(仓位更小、目标更远) */
let openStateO = 'normal';
const OPEN_STATE_TP_JS = {normal: [2, 3, 4, 6], trail: [4, 8, 12, 16],
                          regress: [4, 8, 12, 16], touch: [4, 8, 12, 16]};
const OPEN_STATE_LABEL_JS = {normal: '正常开仓', trail: '移动止损触发后开仓',
                             regress: '止盈回归开仓', touch: '触碰均线开仓'};

// 小仓位档：移动止损 / 止盈回归 / 触碰均线 都是 0.75%
const OPEN_STATES_SMALL_JS = ['trail', 'regress', 'touch'];
function openStateRiskPct(st){ return (OPEN_STATES_SMALL_JS.indexOf(st) >= 0) ? 0.75 : 3; }
function isSmallState(st){ return OPEN_STATES_SMALL_JS.indexOf(st) >= 0; }

function applyOpenStateO(st, setRisk){
  openStateO = (OPEN_STATES_SMALL_JS.indexOf(st) >= 0 || st === 'normal') ? st : 'normal';
  document.querySelectorAll('#openStateSegO button').forEach(b=>{
    const on = b.dataset.state === openStateO;
    b.classList.toggle('active', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  // 切状态时把风险额度一键切到该状态的默认档(用户仍可再手改)
  if (setRisk && $('riskAmountO')){
    $('riskAmountO').value = String(openStateRiskPct(openStateO));
    // ⚠ 下拉换了值要同步刷新下面那行「预算 = 权益 × x% = ¥y」，
    //   否则切到 0.75% 它还写着「× 3% = ¥30,000」（v53.9 修）
    updateRiskHint('options');
  }
  const h = $('openStateHintO');
  if (h){
    const tp = OPEN_STATE_TP_JS[openStateO].join(' / ') + ' 倍';
    h.innerHTML = isSmallState(openStateO)
      ? (OPEN_STATE_LABEL_JS[openStateO] + '：默认 <b>0.75%</b> 权益，阶段止盈 <b>' + tp + '</b>')
      : ('正常开仓：默认 <b>3%</b> 权益，阶段止盈 <b>' + tp + '</b>');
  }
}

document.querySelectorAll('#openStateSegO button').forEach(b=>{
  b.addEventListener('click', ()=>{
    applyOpenStateO(b.dataset.state, true);
    if (curMode === 'options') calcOptions();
  });
});
applyOpenStateO('normal', false);   // 初始化提示文案(不动风险额度默认值)

/* ===================== v53.0 期权卖方(降波) ===================== */
let sellerDir = 'call';        // call = 做空·卖看涨 / put = 做多·卖看跌
let lastCalcS = null;          // 最近一次卖方测算, 切模式恢复用

function selOptMult(){
  const c = selCode.S ? CONTRACTS.find(x => x.code === selCode.S) : null;
  return c ? (c.opt_mult || c.mult || 1) : 1;
}

function selUnitTxt(){
  const c = selCode.S ? CONTRACTS.find(x => x.code === selCode.S) : null;
  if (!c) return '元/吨';
  // ⚠ jd 的 500千克 要先换, 否则被 '千克/手' 规则吃掉
  return String(c.unit || '吨/手')
    .replace('500千克/手','元/500千克').replace('吨/手','元/吨')
    .replace('克/手','元/克').replace('千克/手','元/千克').replace('桶/手','元/桶');
}

function updateSellerUI(){
  const isPut = (sellerDir === 'put');
  const card = $('selLegCard');
  // v53.2: 颜色按「做多/做空」而不是 C/P —— 卖看跌(做多)用红，卖看涨(做空)用青
  if (card){
    card.classList.toggle('call', isPut);
    card.classList.toggle('put', !isPut);
  }
  if ($('selLegBadge')){
    $('selLegBadge').textContent = isPut ? 'PUT' : 'CALL';
    $('selLegBadge').className = 'cp-badge ' + (isPut ? 'call' : 'put');
  }
  if ($('selLegName')) $('selLegName').textContent = isPut ? '看跌腿 · 卖出' : '看涨腿 · 卖出';
  if ($('selLegSub')) $('selLegSub').textContent = isPut ? '标的跌则亏 · 收权利金' : '标的不涨则赚 · 收权利金';
  if ($('unitS')) $('unitS').textContent = '（' + selUnitTxt() + '）';

  const hint = $('sellerHintS');
  if (hint){
    const tp = parseFloat($('tpPctS') && $('tpPctS').value) || 67;
    const sl = parseFloat($('slPctS') && $('slPctS').value) || 100;
    hint.innerHTML = '止盈：权利金跌 <b>' + tp + '%</b>（到 <b>' + (100 - tp) + '%</b>）就平，赚 <b>' + tp + '%</b>；'
      + '止损：权利金涨 <b>' + sl + '%</b>（到 <b>' + ((100 + sl) / 100).toFixed(2) + ' 倍</b>）就平，亏 <b>' + sl + '%</b>';
  }
  updateEntrySHint();
}

function updateEntrySHint(){
  const h = $('entrySHint');
  if (!h) return;
  const price = parseFloat(($('entryS') || {}).value) || 0;
  const m = selOptMult();
  const strike = parseFloat(($('optStrikeS') || {}).value) || 0;
  const mrPct = (lastCalcS && lastCalcS.margin_rate) || 16;      // 与后端 SELLER_MARGIN_RATE 一致
  let line1;
  if (price > 0){
    const prem = price * m;
    if ($('optPremiumS')) $('optPremiumS').value = fmtTrim(prem);
    line1 = '每手权利金 = <b>' + fmtTrim(price) + '</b> × 乘数 <b>' + m + '</b> = <b>'
      + fmtMoney(prem) + '</b>（卖出时收到）';
  } else {
    line1 = '填期权价格后自动算每手权利金（= 报价 × 合约乘数 ' + m + '）';
  }
  // v53.6: 每手保证金以手填为准，这里只标注「填了 / 没填用估算」
  const mlIn = parseFloat(($('marginPerLotS') || {}).value) || 0;
  const estPerLot = strike > 0 ? (strike * m * mrPct / 100) : 0;
  let line2;
  if (mlIn > 0){
    line2 = '每手保证金 <b>' + fmtMoney(mlIn) + '</b>（手填）'
      + (estPerLot > 0 ? '，按 16% 估算为 ' + fmtMoney(estPerLot) : '');
  } else if (estPerLot > 0){
    line2 = '每手保证金未填 → 暂按 <b>' + fmtMoney(estPerLot) + '</b> 估（行权价 × ' + m + ' × ' + mrPct + '%），建议照券商填实际值';
  } else {
    line2 = '每手保证金：填「每手保证金」或填行权价后按 ' + mrPct + '% 估算';
  }
  h.innerHTML = line1 + '<br>' + line2;
  h.title = '每手保证金请按券商软件里的实际值填；不填则按 行权价 × 期权乘数 × 保证金率 ' + mrPct + '% 估算（不含虚值抵扣）';
}

function calcSeller(){
  const eq = (parseFloat($('equity').value) || 0) * 10000;   // 万元 → 元
  const price = parseFloat($('entryS').value);
  if (!selCode.S){
    showEmpty('请先选择开仓标的（点击上方品种按钮）');
    return;
  }
  if (!eq || !price){
    showEmpty('请完整填写：总权益、期权价格');
    return;
  }
  const mo = String(($('optMonthS') || {}).value || '').trim();
  if (mo && !/^\d{3,4}$/.test(mo)){ showError('合约年月请填 3~4 位数字（如 2611）'); return; }

  fetchT('/api/calc/seller', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({
      equity: eq,
      code: selCode.S,
      direction: sellerDir,
      month: mo,
      strike: ($('optStrikeS') || {}).value,
      delta: ($('optDeltaS') || {}).value,
      entry: price,
      risk_percent: ($('riskAmountS') && $('riskAmountS').value) ? parseFloat($('riskAmountS').value) : 3,
      tp_pct: parseFloat(($('tpPctS') || {}).value) || 67,
      sl_pct: parseFloat(($('slPctS') || {}).value) || 100,
      margin_per_lot: ($('marginPerLotS') && $('marginPerLotS').value) || ''   // v53.6: 手填优先
    })})
    .then(r=>r.json()).then(d=>{
      if(!d.ok){ showError(d.error||'计算失败'); return; }
      renderS(d);
    }).catch(()=>showError('应用服务连接已断开：请关闭窗口后重新双击桌面「期货开仓计算器」图标启动。测算在本机完成，无需联网。'));
}

function renderS(d){
  lastCalcS = d;
  $('empty').classList.add('hidden');
  hideAllResults();
  $('resultS').classList.remove('hidden');

  sellerDir = (d.direction === 'put') ? 'put' : 'call';
  document.querySelectorAll('#dirSegS button').forEach(b=>b.classList.toggle('active', b.dataset.dir === sellerDir));
  updateSellerUI();

  const u0 = String(d.unit || '吨/手').split('/')[0];
  $('rBudgetS').textContent = fmtMoney(d.budget);
  $('rLotsS').textContent = d.max_lots;
  $('rPremS').textContent = fmtMoney(d.premium_total);
  $('rPremSubS').textContent = d.max_lots + ' 手 × ' + fmtMoney(d.premium_per_lot);
  $('rContractS').textContent = d.contract + '（' + d.code + ' · ' + d.exchange + '）';
  $('rCodeS').textContent = d.contract_code || '—（填合约年月 + 行权价后自动拼出）';
  $('rDirS').textContent = d.direction_name;
  $('rPerLotS').textContent = fmtMoney(d.premium_per_lot);
  // v53.2: 止盈/止损独立区块（止盈红 / 止损绿）
  if ($('rTargetsS')){
    $('rTargetsS').innerHTML =
      '<div class="dt-head">'
      + '<span class="dt-ico">🎯</span>'
      + '<span class="dt-title">止盈 / 止损价位'
      + '<small>按权利金报价：跌到 ' + (100 - d.tp_pct) + '% 止盈、涨到 ' + ((100 + d.sl_pct)) + '% 止损</small></span>'
      + '<span class="dt-sum">权利金收入 <b>' + fmtMoney(d.premium_total) + '</b></span>'
      + '</div>'
      + '<div class="sell-target-grid">'
      + '<div class="st-card tp">'
      + '<span class="st-k">止盈价（权利金跌 ' + d.tp_pct + '%）</span>'
      + '<span class="st-line"><b class="st-px">' + fmt(d.tp_price) + '</b>'
      + '<span class="st-u">元/' + u0 + '</span></span>'
      + '<span class="st-note">到价平仓可赚 <b>+' + fmtMoney(d.tp_profit) + '</b></span>'
      + '</div>'
      + '<div class="st-card sl">'
      + '<span class="st-k">止损价（权利金涨 ' + d.sl_pct + '%）</span>'
      + '<span class="st-line"><b class="st-px">' + fmt(d.sl_price) + '</b>'
      + '<span class="st-u">元/' + u0 + '</span></span>'
      + '<span class="st-note">到价平仓会亏 <b>-' + fmtMoney(d.sl_loss) + '</b></span>'
      + '</div></div>';
  }
  $('rRrS').textContent = d.rr ? d.rr.toFixed(2) : '—';
  // v53.5: 参考保证金带上「占权益多少」；超过 50% 标橙提醒
  const mgEl = $('rMarginS');
  if (mgEl){
    if (d.margin_total > 0){
      const pct = (d.margin_pct != null) ? Number(d.margin_pct) : 0;
      // ⚠ 这里外层 .v 是 white-space:nowrap + ellipsis，长串会被「…」截掉 → 拆成两行
      mgEl.innerHTML = '<span style="display:block">' + fmtMoney(d.margin_total) + '</span>'
        + '<span style="display:block;font-size:11px;font-weight:400;line-height:1.4;color:'
        + (d.margin_over_half ? '#ffb450' : 'var(--sub)') + '">每手 ' + fmtMoney(d.margin_per_lot)
        + (d.margin_source === 'est' ? '（估）' : '')
        + (pct > 0 ? ' · 占权益 ' + pct.toFixed(1) + '%' : '') + '</span>';
      mgEl.style.color = d.margin_over_half ? '#ffb450' : '';
      mgEl.title = d.margin_over_half
        ? '按 ' + d.max_lots + ' 手开仓，占用保证金已达权益的 ' + pct.toFixed(0) + '%（超过 50%）'
        : '';
    } else {
      mgEl.textContent = '—';
      mgEl.style.color = '';
      mgEl.title = '';
    }
  }

  // v53.6: 参数区「占用权益」只读框
  const pctEl = $('marginPctS');
  if (pctEl){
    const pct = Number(d.margin_pct || 0);
    pctEl.value = d.margin_total > 0 ? (pct.toFixed(1) + '%') : '';
    pctEl.style.color = d.margin_over_half ? '#ffb450' : '';
    pctEl.title = d.margin_total > 0
      ? ('占用保证金 ' + fmtMoney(d.margin_total) + ' ÷ 权益 ' + fmtMoney(d.equity) + ' = ' + pct.toFixed(1) + '%'
         + (d.margin_over_half ? '（超过 50%）' : ''))
      : '';
  }

  const badge = $('rIvBadgeS');
  if (badge){
    badge.className = 'badge good';
    badge.innerHTML = '<span class="ico">◈</span>权益 × '
      + Number(d.risk_percent).toLocaleString('en-US', {maximumFractionDigits: 2}) + '%';
  }

  // 手续费（期权费率）
  if ($('rFeeS')){
    $('rFeeS').innerHTML = d.fees ? feeStripHTML(d.fees, {
      isOpt: true,
      net: '含费净收入 <b>' + feeMoney(d.premium_total - (d.fees.fee_round || 0)) + '</b>'
        + '<span style="opacity:.75">（权利金 − 往返手续费）</span>',
      tip: '卖方开仓收权利金、同时付手续费；平仓再付一次。手续费按开仓价估算。',
    }) : '';
  }

  const warn = $('rWarnS');
  if (warn){
    const msgs = [];
    if (!d.enough_lots) msgs.push('按当前可投入金额连 1 手都开不出来 —— 调大风险额度，或换权利金更低的合约。');
    // v53.5: 保证金占用超过权益 50% —— 手数按权利金预算推出来的，保证金可能远超权益
    // v53.7: 去掉「超过可投入金额」那条 —— 卖方保证金本来就远大于权利金预算，几乎必触发，纯噪音
    if (d.margin_over_half){
      msgs.push('按 ' + d.max_lots + ' 手开仓要占用保证金 ' + fmtMoney(d.margin_total)
        + '，已达权益的 ' + Number(d.margin_pct || 0).toFixed(0) + '%（超过 50%）—— 风险较大，'
        + '建议减到 ' + Math.max(1, Math.floor(d.equity * 0.5 / (d.margin_per_lot || 1))) + ' 手以内，或换保证金更低的合约。');
    }
    if (msgs.length){ warn.className = 'warnbox'; warn.innerHTML = msgs.map(m => '⚠ ' + escHtml(m)).join('<br>'); }
    else { warn.className = 'warnbox hidden'; warn.innerHTML = ''; }
  }
}

/* 卖方面板事件（DOM 在脚本之前，可直接绑） */
(function(){
  const seg = $('dirSegS');
  if (seg){
    seg.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
      sellerDir = (b.dataset.dir === 'put') ? 'put' : 'call';
      seg.querySelectorAll('button').forEach(x => x.classList.toggle('active', x.dataset.dir === sellerDir));
      updateSellerUI();
      if (curMode === 'seller') calcSeller();
    }));
  }
  ['tpPctS','slPctS'].forEach(id => {
    const el = $(id);
    if (el) el.addEventListener('change', () => {
      updateTsDefaultHint();
      updateSellerUI();
      if (curMode === 'seller') calcSeller();
    });
  });
  applyTsDefault();
  if ($('btnSaveTsDefault')) $('btnSaveTsDefault').addEventListener('click', saveTsDefault);
  ['entryS','optStrikeS','optDeltaS','optMonthS'].forEach(id => {
    const el = $(id);
    if (el) el.addEventListener('input', () => {
      if (id === 'entryS' || id === 'optStrikeS') updateEntrySHint();   // v53.5: 保证金要用行权价
      if (curMode === 'seller') calcSeller();
    });
  });
  const rk = $('riskAmountS');
  if (rk) rk.addEventListener('change', () => { if (curMode === 'seller') calcSeller(); });
  // v53.6: 每手保证金（手填）—— 改完立刻重算，顺带刷新那行说明
  const mlEl = $('marginPerLotS');
  if (mlEl) mlEl.addEventListener('input', () => {
    updateEntrySHint();
    if (curMode === 'seller') calcSeller();
  });
})();

function calcOptions(){
  const eq = (parseFloat($('equity').value) || 0) * 10000;   // 万元 → 元
  const price = parseFloat($('entryO').value);
  if(!selCode.O){
    showEmpty('请先选择开仓标的（点击上方品种按钮）');
    return;
  }
  if(!eq || !price){
    showEmpty('请完整填写：总权益、期权价格');
    return;
  }
  const mo = String(($('optMonth') ? $('optMonth').value : '') || '').trim();
  if (mo && !/^\d{3,4}$/.test(mo)){ showError('合约年月请填 3~4 位数字（如 2611）'); return; }
  fetchT('/api/calc/options',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({equity:eq,code:selCode.O,direction:dirO,month:mo,
      strike: ($('optStrike') ? $('optStrike').value : ''),
      delta: ($('optDelta') ? $('optDelta').value : ''),
      entry: price,
      open_state: openStateO,   // v51.07: 决定默认风险额度与止盈倍数
      risk_percent: $('riskAmountO').value ? parseFloat($('riskAmountO').value) : 3})})
    .then(r=>r.json()).then(d=>{
      if(!d.ok){ showError(d.error||'计算失败'); return; }
      renderO(d);
    }).catch(()=>showError('应用服务连接已断开：请关闭窗口后重新双击桌面「期货开仓计算器」图标启动。测算在本机完成，无需联网。'));
}

function renderO(d){
  lastCalcO = d;                              // v50.60: 缓存, 切回期权买方时恢复
  $('empty').classList.add('hidden');
  hideAllResults();
  $('resultO').classList.remove('hidden');
  // v50.84: 方向/腿色跟结果一起恢复(切模式回来时卡片颜色不能错)
  dirO = (d.direction === 'short') ? 'short' : 'long';
  document.querySelectorAll('#dirSegO button').forEach(b=>b.classList.toggle('active', b.dataset.dir === dirO));
  updateEntryOUI();
  $('rBudgetO').textContent = fmtMoney(d.budget);
  $('rLotsO').textContent = d.max_lots;
  $('rPremiumO').textContent = fmtMoney(d.premium_per_lot);
  $('rContractO').textContent = d.contract+'（'+d.code+' · '+d.exchange+'）';
  $('rMultO').textContent = d.opt_mult+' '+d.unit;
  // v50.83: 期权价格 = 行情报价(不含乘数), 每手权利金 = 报价 × 乘数 —— 两处都写清楚
  const _u0 = String(d.unit || '吨/手').split('/')[0];
  if ($('rPremSubO')) $('rPremSubO').textContent = '1 手价格 = 期权价格 × 乘数 ' + d.opt_mult;
  if ($('rEntryO')) $('rEntryO').textContent = fmt(d.entry_price) + ' 元/' + _u0;
  if ($('rCodeO')) $('rCodeO').textContent = d.contract_code || '—（填合约年月 + 行权价后自动拼出）';
  if ($('rDeltaO')) $('rDeltaO').textContent = (d.delta == null) ? '—' : fmtDelta4(d.delta);
  $('rFundsO').textContent = fmtMoney(d.funds_used);
  // v50.95: 手续费条 —— 期权买方最大亏损 = 权利金, 含费后要加上开 + 平的手续费
  if ($('rFeeO')){
    $('rFeeO').innerHTML = d.fees ? feeStripHTML(d.fees, {
      isOpt: true,
      net: '含费最大亏损 <b>' + feeMoney(d.max_loss_net)
        + '</b><span style="opacity:.75">（权利金 + 往返费）</span>',
      tip: '期权买方最大亏损 = 已付权利金；含费后再加开仓 + 平仓两笔手续费。'
        + '很多品种平今只收申报费（比平昨便宜很多），这里两个费率都列出来了。',
    }) : '';
  }
  const b = $('rIvBadge');
  b.className = 'badge good';
  // v51.07: 0.75% 这类档位用 toFixed(1) 会被四舍五入成「0.8%」→ 改成最多 2 位、去掉尾随 0
  const pct = (d.risk_percent != null ? d.risk_percent : 3)
    .toLocaleString('en-US', {maximumFractionDigits: 2});
  b.innerHTML = '<span class="ico">◈</span>权益 × ' + pct + '%';
  /* v50.84/90: 止盈目标价位 —— 期权价格涨到 2/3/4/6 倍时, 直接给出下单价位与持仓价值
     ⚠ 单腿买方: 目标价 = 当前期权价格 × N(该腿权利金市值), 与左侧「期权价格」同一口径 */
  if ($('rTargetsO')){
    const isPut = (d.call_put === 'P');
    const cpCls = isPut ? 'cp-put' : 'cp-call';
    $('rTargetsO').innerHTML = (d.enough_lots && (d.targets || []).length) ? (
      '<div class="dt-head">'
      + '<span class="dt-ico">🎯</span>'
      + '<span class="dt-title">期权止盈目标价位<small>期权价格涨到 N 倍（＝当前 '
      + fmt(d.entry_price) + ' × N）时的价位与持仓价值</small></span>'
      + '<span class="dt-sum">权利金成本 <b>' + fmtMoney(d.funds_used) + '</b></span>'
      + '</div>'
      + '<table class="dual-target-tbl opt-tbl"><thead><tr>'
      + '<th>目标</th><th class="' + cpCls + '">期权价格目标（元/' + _u0 + '）</th>'
      + '<th>每手权利金</th><th>合计价值</th><th>浮盈</th>'
      + '<th title="浮盈 − 开仓与平仓的往返手续费">净浮盈（含手续费）</th></tr></thead><tbody>'
      + d.targets.map(t =>
          '<tr><td class="dt-n"><b>' + t.n + '×</b></td>'
          + '<td class="big ' + cpCls + '"><span class="dt-px">¥' + fmt(t.price_unit) + '</span>'
          + '<span class="dt-mult">' + t.n + '×</span></td>'
          + '<td>' + fmtMoney(t.premium_per_lot) + '</td>'
          + '<td class="gold">' + fmtMoney(t.value) + '</td>'
          + '<td class="' + (t.profit >= 0 ? 'pos' : 'neg') + '">'
          + (t.profit >= 0 ? '+' : '−') + fmtMoney(Math.abs(t.profit)) + '</td>'
          + '<td class="' + (t.profit_net >= 0 ? 'pos' : 'neg') + '">'
          + (t.profit_net >= 0 ? '+' : '−') + fmtMoney(Math.abs(t.profit_net)) + '</td></tr>'
        ).join('')
      + '</tbody></table>'
      + '<div class="tip">目标价与左侧「期权价格」同一口径（元/' + _u0 + '），可直接照着盘面报价挂单；'
      + '按 ' + d.max_lots + ' 手算的持仓价值与浮盈。'
      + (d.fees ? '「净浮盈」再扣掉开仓 + 平仓的往返手续费 ' + feeMoney(d.fees.fee_round) + '。' : '')
      + '</div>'
    ) : '';
  }
  const warnO = $('rWarnO');
  if(!d.enough_lots){
    warnO.classList.remove('hidden');
    warnO.innerHTML = '⛔ 资金不足 1 手（每手权利金 '+fmtMoney(d.premium_per_lot)+'），按风控要求<b>不开仓</b>。';
  } else {
    warnO.classList.add('hidden');
  }
}

/* v50.84: 期权买方测算 → 交易记录(单腿, 与「新建开仓」弹窗同一套字段)
   v55.0: targetMode 可传 'options_sim' —— 同一份测算存进模拟盘(数据隔离, 不占实盘统计) */
async function addOptionsToTradeRecord(targetMode){
  const toSim = (targetMode === 'options_sim');
  if (curMode !== 'options'){ alert('请先切到开仓计算器的「期权买方」'); return; }
  const d = lastCalcO;
  if (!d){ alert('测算结果还没生成，请稍候再点'); return; }
  if (!d.enough_lots || !(d.max_lots > 0)){ alert('当前测算买不到 1 手（预算不足），无法加入记录'); return; }
  if (!d.contract_code){ alert('请先填「合约年月」与「行权价」，才能拼出合约代码（如 cu2612C80000）'); return; }
  const now = new Date();
  // ⚠ v50.85: 标的带上合约年月(如 p2701) —— 不带的话主表里不同月份的记录都挤成一条「p」
  const und = d.code + (d.month || '');
  const payload = {
    mode: toSim ? 'options_sim' : 'options',   // v55.0
    underlying: und,
    contract: d.contract_code,
    batch: newBatch(),
    op_type: 'open',
    direction: 'buy',                        // 期权买方 = 买入开仓
    call_put: d.call_put,                    // 做多 → C, 做空 → P
    open_date: now.toISOString().slice(0, 10),
    open_time: now.toTimeString().slice(0, 5),
    open_price: d.entry_price,               // 期权价格(报价口径, 与弹窗/双买一致)
    qty: d.max_lots,
    premium: Math.round(d.premium_per_lot * d.max_lots * 100) / 100,   // 每手 × 手数
    open_delta: d.delta,
    open_state: (d.open_state || openStateO),   // v51.07: 正常 / 移动止损触发后
    note: '来自开仓计算器' + (toSim ? '（模拟盘）' : '') + ' · ' + d.contract + (d.month ? ' ' + d.month : '')
          + (d.call_put === 'P' ? ' 看跌 put' : ' 看涨 call')
          + ' 行权价 ' + (d.strike_fmt || '—') + ' @' + fmtTrim(d.entry_price),
  };
  try {
    const r = await fetchT('/api/trades/upsert', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(payload)});
    const j = await r.json();
    if (!j.ok){ alert('加入记录失败：' + (j.error || '未知错误')); return; }
    // 与期货/双买一致: 不弹成功框, 直接跳到对应记录页并打开这条
    if (typeof TradeUI !== 'undefined'){
      TradeUI.setMode(toSim ? 'options_sim' : 'options');
      await TradeUI.refresh();
      const tab = document.querySelector('#mainTabs .maintab[data-tab="' + (toSim ? 'tradesSim' : 'trades') + '"]');
      if (tab) tab.click();
      TradeUI.loadDetail(und, payload.batch);
    }
  } catch(e){ alert('加入记录失败：' + e); }
}

function showEmpty(msg){
  hideAllResults();
  clearCalcCache(curMode);   // v50.65: 参数不全 → 该模式的旧缓存同时作废, 免得切走再切回翻出旧结果
  $('empty').classList.remove('hidden');
  $('empty').textContent = msg;
}
function showError(msg){
  hideAllResults();
  clearCalcCache(curMode);   // v50.65: 同上
  const box = $('empty');
  box.classList.remove('hidden');
  // v50.80: 用 textContent 而不是拼 innerHTML —— error 文案里可能带用户输入(如手填的合约号),
  //   拼字符串就等于把用户输入当 HTML 执行
  box.innerHTML = '';
  const sp = document.createElement('span');
  sp.style.color = 'var(--bad)';
  sp.textContent = '⚠ ' + String(msg == null ? '' : msg);
  box.appendChild(sp);
}

/* =================================================================
   最近方案 (期货 / 期权各自独立): 保存当前参数, 各最多保留 3 组; 平铺列表, 一键调出
   ================================================================= */
/* v50.83: 风险额度可选档位 —— 必须与后端 FUTURES_RISK_OPTIONS / OPTIONS_RISK_OPTIONS 一致
   (加档位时: 后端常量 + 三处 <select> + 这里, 缺一处就是「下拉里有、调出方案时恢复不了」) */
const RISK_OPTS = [0.5, 0.75, 1, 1.5, 2, 3, 4, 5];
const PLAN_KEY = 'oc_futures_plans';
const PLAN_MAX = 10;
const PLAN_KEY_O = 'oc_options_plans';   // 期权方案独立存储, 与期货互不挤占
const PLAN_MAX_O = 10;
const PLAN_KEY_D = 'oc_dual_plans';      // v50.59: 期权双买方案
const PLAN_MAX_D = 10;
const PLAN_KEY_S = 'oc_seller_plans';    // v53.1: 期权卖方方案（之前没这个键 → 卖方页显示的是期货方案）
const PLAN_MAX_S = 10;
let planList = [];
let planListO = [];
let planListD = [];
let planListS = [];
/* 当前模式对应的方案列表与上限 */
function activePlans(){
  return curMode === 'options' ? planListO
    : (curMode === 'dual' ? planListD : (curMode === 'seller' ? planListS : planList));
}
function activePlanMax(){
  return curMode === 'options' ? PLAN_MAX_O
    : (curMode === 'dual' ? PLAN_MAX_D : (curMode === 'seller' ? PLAN_MAX_S : PLAN_MAX));
}
function escHtml(s){
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}
/* v50.79: 轻提示 —— 页面里原本没有 toast, 点合约代码复制后需要一个即时反馈 */
let _ocToastTimer = null;
function ocToast(msg){
  let el = document.getElementById('ocToast');
  if (!el){
    el = document.createElement('div');
    el.id = 'ocToast';
    document.body.appendChild(el);
  }
  el.textContent = msg;
  el.classList.add('on');
  clearTimeout(_ocToastTimer);
  _ocToastTimer = setTimeout(() => el.classList.remove('on'), 1500);
}
/* 导入/迁移的失败明细提示 (v50.77)
   ⚠ 后端以前把单条写库失败静默 pass 掉, UI 只说"成功 N 条" → 少了几条根本查不出来。
     现在后端把失败明细带回来, 这里统一拼成可直接展示的一段话。 */
function failNotice(d){
  const n = d && d.failed;
  const s = (d && d.failed_samples) || [];
  if (!n) return '';
  return '\n\n失败明细：\n· ' + s.join('\n· ')
    + (n > s.length ? '\n…（共 ' + n + ' 条，这里只列前 ' + s.length + ' 条）' : '')
    + '\n\n这些条目已跳过（其余已写入）。备份文件请先留好、别删。';
}
/* 生成一个新的批次号(v50.49): 时间戳14位 + 2位随机(同一秒连点也不会撞号)
   ⚠ 这是全局函数, 不能嵌在 init()/别的作用域里 —— openEditModal 与 addToTradeRecord 都要用 */
function newBatch(){
  return new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '')
    + Math.random().toString(36).slice(2, 4);
}
function loadPlans(){
  try { planList = JSON.parse(localStorage.getItem(PLAN_KEY) || '[]') || []; }
  catch(e){ planList = []; }
  try { planListO = JSON.parse(localStorage.getItem(PLAN_KEY_O) || '[]') || []; }
  catch(e){ planListO = []; }
  try { planListD = JSON.parse(localStorage.getItem(PLAN_KEY_D) || '[]') || []; }
  catch(e){ planListD = []; }
  try { planListS = JSON.parse(localStorage.getItem(PLAN_KEY_S) || '[]') || []; }   // v53.1
  catch(e){ planListS = []; }
}
function persistPlans(){
  const save = (list, key, mx) => {
    if (list.length > mx) list.length = mx;
    try { localStorage.setItem(key, JSON.stringify(list)); } catch(e){}
  };
  if (curMode === 'options')   save(planListO, PLAN_KEY_O, PLAN_MAX_O);
  else if (curMode === 'dual') save(planListD, PLAN_KEY_D, PLAN_MAX_D);
  else if (curMode === 'seller') save(planListS, PLAN_KEY_S, PLAN_MAX_S);
  else                         save(planList,  PLAN_KEY,   PLAN_MAX);
  renderPlans();
}
/* 备份用: 导出两个模式的「最近方案」(v50.57)
   ⚠ 方案存在 localStorage, 不在后端库里 → 之前备份完全没带它们, 换电脑后方案全丢 */
function plansSnapshot(){
  loadPlans();
  // v50.70: 手续费口径也存 localStorage, 一并打包(否则换电脑后手续费设置丢)
  let feeMode = 'ex';
  try { feeMode = localStorage.getItem('oc-fee-mode') || 'ex'; } catch(e){}
  // v50.76: 统计区间 + 区间口径也存 localStorage → 一并打包
  let tradeRange = 'all', tradeRangeBasis = 'open';
  try { tradeRange = localStorage.getItem('oc-trade-range') || 'all'; } catch(e){}
  try { tradeRangeBasis = localStorage.getItem('oc-trade-range-basis') || 'open'; } catch(e){}
  // v51.14: 统计口径(全部/正常/移动止损) 同样存 localStorage → 一并打包
  let tradeState = 'all';
  try { tradeState = localStorage.getItem('oc-trade-state') || 'all'; } catch(e){}
  // v50.88/89: 交易记录工具栏的「当前权益」(万元) 也一并打包 —— 三个模式各一份(分账户)
  const eqOf = m => {
    try { const v = localStorage.getItem('oc-cur-equity-' + m); if (v != null && v !== '') return v; } catch(e){}
    try { return localStorage.getItem('oc-cur-equity') || ''; } catch(e){ return ''; }   // 老版本共用键
  };
  const okEq = v => /^\d*\.?\d*$/.test(String(v || '')) ? String(v) : '';
  return { futures: planList.slice(), options: planListO.slice(), dual: planListD.slice(),
           seller: planListS.slice(),
           feeMode: (feeMode === 'off') ? 'off' : 'ex',
           curEquity: { futures: okEq(eqOf('futures')), options: okEq(eqOf('options')),
                        dual: okEq(eqOf('dual')) },
           tradeRange: (['1m','3m','1y','ytd','all'].indexOf(tradeRange) >= 0) ? tradeRange : 'all',
           tradeRangeBasis: (tradeRangeBasis === 'close') ? 'close' : 'open',
           tradeState: (['all', 'normal', 'trail'].indexOf(tradeState) >= 0) ? tradeState : 'all' };
}
/* 备份恢复: 把备份里的方案写回 localStorage 与本进程内存, 返回恢复的组数 */
function plansRestore(pl){
  if (!pl || typeof pl !== 'object' || Array.isArray(pl)) return 0;
  let n = 0;
  [[PLAN_KEY, 'futures', PLAN_MAX], [PLAN_KEY_O, 'options', PLAN_MAX_O],
   [PLAN_KEY_D, 'dual', PLAN_MAX_D], [PLAN_KEY_S, 'seller', PLAN_MAX_S]].forEach(([key, k, mx]) => {
    const arr = Array.isArray(pl[k]) ? pl[k].filter(x => x && typeof x === 'object') : null;
    if (!arr || !arr.length) return;
    const cut = arr.slice(0, mx);
    try { localStorage.setItem(key, JSON.stringify(cut)); } catch(e){}
    n += cut.length;
  });
  // v50.70: 恢复手续费口径(老备份没有这个键 → 不动本机设置)
  //   ⚠ 不计入返回值 n —— n 的语义是「恢复了多少组方案」, 设置项不算一组
  if (pl.feeMode === 'off' || pl.feeMode === 'ex'){
    try { localStorage.setItem('oc-fee-mode', pl.feeMode); } catch(e){}
    if (typeof TradeUI !== 'undefined' && TradeUI.applyFeePref) TradeUI.applyFeePref();
  }
  // v50.76: 恢复统计区间 + 区间口径(老备份没有这两个键 → 不动本机设置; 同样不计入 n)
  if (['1m','3m','1y','ytd','all'].indexOf(pl.tradeRange) >= 0){
    try { localStorage.setItem('oc-trade-range', pl.tradeRange); } catch(e){}
  }
  if (pl.tradeRangeBasis === 'open' || pl.tradeRangeBasis === 'close'){
    try { localStorage.setItem('oc-trade-range-basis', pl.tradeRangeBasis); } catch(e){}
  }
  if (['all', 'normal', 'trail'].indexOf(pl.tradeState) >= 0){
    try { localStorage.setItem('oc-trade-state', pl.tradeState); } catch(e){}
  }
  if (typeof TradeUI !== 'undefined' && TradeUI.applyRangePref) TradeUI.applyRangePref();
  if (typeof TradeUI !== 'undefined' && TradeUI.applyStateFilterPref) TradeUI.applyStateFilterPref();
  // v50.88/89: 恢复「当前权益」—— 新备份是按模式存的; 老备份只有一个字符串(→ 三个模式都写)
  const okEq2 = v => (typeof v === 'string' && /^\d*\.?\d*$/.test(v)) ? v : null;
  if (pl.curEquity && typeof pl.curEquity === 'object'){
    ['futures', 'options', 'dual'].forEach(m => {
      const v = okEq2(pl.curEquity[m]);
      if (v != null){ try { localStorage.setItem('oc-cur-equity-' + m, v); } catch(e){} }
    });
    if (typeof TradeUI !== 'undefined' && TradeUI.applyCurEquityPref) TradeUI.applyCurEquityPref();
  } else {
    const v = okEq2(pl.curEquity);
    if (v != null){
      ['futures', 'options', 'dual'].forEach(m => {
        try { localStorage.setItem('oc-cur-equity-' + m, v); } catch(e){}
      });
      if (typeof TradeUI !== 'undefined' && TradeUI.applyCurEquityPref) TradeUI.applyCurEquityPref();
    }
  }
  if (n){ loadPlans(); renderPlans(); }
  return n;
}
/* 把当前期货测算一键写入「交易记录：期货模式」 */
async function addToTradeRecord(){
  if (curMode !== 'futures'){ alert('请先切到开仓计算器的「期货模式」'); return; }
  if (!selCode.F){ alert('请先选择开仓标的'); return; }
  const eq = parseFloat($('equity').value);
  const entry = parseFloat($('entry').value);
  const stop = parseFloat($('stop').value);
  const target = parseFloat($('target').value);
  if (!(eq > 0 && entry > 0 && stop > 0 && target > 0)){
    alert('请先完整填写：总权益、开仓价、止损价、止盈价');
    return;
  }
  if (!lastCalcF){ alert('测算结果还没生成，请稍候再点'); return; }
  const lots = lastCalcF.max_lots || 0;
  if (!(lots > 0)){
    alert('当前测算建议手数为 0（止损距离过大或预算不足），无法加入记录');
    return;
  }
  const c = CONTRACTS.find(x => x.code.toLowerCase() === String(selCode.F).toLowerCase())
    || {code: selCode.F, name: selCode.F};
  // v50.70: 合约年月(可选) —— 填了就把年月拼进合约与标的(rb → rb2610)
  const month = ($('futMonth') ? ($('futMonth').value || '').trim() : '');
  if (month && !/^\d{3,4}$/.test(month)){
    alert('合约年月请填 3~4 位数字（如 2610）');
    return;
  }
  const futCode = c.code + month;
  const snap = {
    code: futCode, name: c.name, dir: dirF,
    entry: entry, stop: stop, target: target,
    riskPct: fmtTrim(lastCalcF.risk_percent != null ? lastCalcF.risk_percent : 1),
    budget: lastCalcF.budget,
    lots: lots,
    pl_ratio: lastCalcF.pl_ratio,
    per_lot_risk: lastCalcF.per_lot_risk,
    risk_used: lastCalcF.risk_used,
    margin_used: lastCalcF.margin_used,
    ladder: (lastCalcF.ladder || []).map(x => ({r: x.r, price: x.price})),
  };
  // 批次号(v50.47): 每次「加入记录」生成一个唯一批次 → 同品种多次开仓在主页各自成一条记录,
  //   不再全部塞进同一条里当「新操作」
  const batch = newBatch();
  const payload = {
    mode: 'futures',
    underlying: futCode,      // v50.70: 标的带上合约年月(如 rb2610) → 不同月份各自成一条记录
    contract: futCode,
    batch: batch,
    op_type: 'open',
    direction: dirF === 'short' ? 'sell' : 'buy',
    open_date: new Date().toISOString().slice(0, 10),
    open_time: new Date().toTimeString().slice(0, 5),   // v50.70: 开仓时间(判平今/平昨用)
    call_put: '',
    open_price: entry,
    qty: lots,
    premium: lastCalcF.margin_used || 0,     // 期货: 该字段含义为「保证金」
    init_stop: stop,
    init_target: target,
    calc_json: JSON.stringify(snap),
    note: '来自开仓计算器 · ' + c.name + (month ? ' ' + month : '')
          + (dirF === 'short' ? ' 空头' : ' 多头')
          + ' @' + fmtTrim(entry) + ' 止损' + fmtTrim(stop) + ' 止盈' + fmtTrim(target),
  };
  try {
    const r = await fetchT('/api/trades/upsert', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(payload)});
    const d = await r.json();
    if (!d.ok){ alert('加入记录失败：' + (d.error || '未知错误')); return; }
    if (typeof TradeUI !== 'undefined'){
      TradeUI.setMode('futures');
      await TradeUI.refresh();
    }
    // 直接跳到交易记录：期货模式, 并打开该标的详情
    const tab = document.querySelector('#mainTabs .maintab[data-tab="tradesFut"]');
    if (tab) tab.click();
    if (typeof TradeUI !== 'undefined') TradeUI.loadDetail(futCode, batch);
  } catch (e) { alert('加入记录失败：' + e); }
}

function renderPlans(){
  const box = $('planList');
  if (!box) return;
  const isOpt = curMode === 'options';
  const isDual = curMode === 'dual';
  const isSeller = curMode === 'seller';
  const modeTxt = isDual ? '期权双买' : (isOpt ? '期权买方' : (isSeller ? '期权卖方' : '期货'));
  $('recentPlans').classList.remove('hidden');          // 三种模式都显示
  const btn = $('btnSavePlan');
  if (btn) btn.title = isDual
    ? '把当前双买参数（标的/合约年月/两腿行权价·delta·权利金/风险额度/权益）保存为方案，点「调出」一键恢复并重算'
    : (isOpt
      ? '把当前期权参数（标的/开仓价(期权报价)/风险额度/权益）保存为方案，点「调出」一键恢复并重算'
      : (isSeller
        ? '把当前卖方参数（标的/方向/行权价/报价/止盈止损比例/风险额度/权益）保存为方案'
        : '把当前开仓参数（标的/方向/价格/保证金率/风险额度/权益）保存为方案，点「调出」一键恢复并重算'));
  const list = activePlans();
  const maxN = activePlanMax();
  if (!list.length){
    box.innerHTML = '<div class="plans-empty">暂无保存方案 — 完成一次' + modeTxt
      + '测算后点「💾 保存当前方案」，这里平铺显示最近 ' + maxN + ' 组，点任意一条「调出」一键恢复并重算。</div>';
    return;
  }
  box.innerHTML = list.map((p,i)=>{
    if (isSeller){
      const isPut = (p.dir === 'put');
      return '<div class="plans-item" data-idx="' + i + '" title="点击调出: ' + escHtml(p.contract)
        + ' ' + escHtml(p.month || '') + ' ' + (isPut ? '卖看跌 P' : '卖看涨 C') + escHtml(p.strike) + '">' +
        '<span class="nm">' + escHtml(p.contract) + ' <span class="d ' + (isPut ? 'short' : 'long') + '">'
          + (isPut ? '卖P' : '卖C') + '</span> ' + escHtml(p.month || '') + '</span>' +
        '<span class="meta">行权 ' + escHtml(p.strike) + ' · 报价 ' + escHtml(p.entry)
          + (p.tpPrice ? ' · 止盈 ' + escHtml(p.tpPrice) : '') + (p.slPrice ? ' / 止损 ' + escHtml(p.slPrice) : '')
          + '</span>' +
        '<span class="acts"><button class="btn xs ghost del" title="删除该方案">✕</button></span></div>';
    }
    if (isDual){
      return '<div class="plans-item" data-idx="' + i + '" title="点击调出: ' + escHtml(p.contract)
        + ' ' + escHtml(p.month || '') + ' C' + escHtml(p.callStrike) + '/P' + escHtml(p.putStrike) + '">' +
        '<span class="nm">' + escHtml(p.contract) + ' <span class="d long">双买</span> ' + escHtml(p.month || '') + '</span>' +
        '<span class="meta">C ' + escHtml(p.callStrike) + ' / P ' + escHtml(p.putStrike)
        + ' · ' + escHtml(p.qtyC) + 'C + ' + escHtml(p.qtyP) + 'P · 权利金 ' + escHtml(p.premiumTotal)
        + ' · 风险 ' + escHtml(p.riskPct) + '%' + (p.eqWan ? ' · 权益 ' + escHtml(p.eqWan) + '万' : '') + '</span>' +
        '<span class="del" data-del="1" title="删除这条方案">✕</span>' +
        '<span class="go">调出</span>' +
      '</div>';
    }
    if (isOpt){
      // v50.84: 卡片标出方向(看涨 call / 看跌 put)与合约年月·行权价, 老方案没有这些键则省略
      const _cpTxt = (p.cp === 'P' || p.dir === 'short') ? '看跌 put' : '看涨 call';
      const _cpCls = (p.cp === 'P' || p.dir === 'short') ? 'short' : 'long';
      const _con = (p.month ? (String(p.code || '') + p.month + (p.cp === 'P' ? 'P' : 'C')
        + (p.strike || '')) : '');
      return '<div class="plans-item" data-idx="' + i + '" title="点击调出: ' + escHtml(p.contract) + ' ' + _cpTxt
        + ' 期权价格 ' + escHtml(p.entry) + '">' +
        '<span class="nm">' + escHtml(p.contract) + ' <span class="d ' + _cpCls + '">' + _cpTxt + '</span> '
        + escHtml(p.entry) + '</span>' +
        '<span class="meta">' + (_con ? escHtml(_con) + ' · ' : '')
        + escHtml(String(p.code || '').toUpperCase()) + ' · 期权价格 ' + escHtml(p.entry)
        + (p.delta ? ' · Δ' + escHtml(p.delta) : '')
        + ' · 风险 ' + escHtml(p.riskPct) + '%' +
        (p.eqWan ? ' · 权益 ' + escHtml(p.eqWan) + '万' : '') + '</span>' +
        '<span class="del" data-del="1" title="删除这条方案">✕</span>' +
        '<span class="go">调出</span>' +
      '</div>';
    }
    const dCls = p.dir === 'short' ? 'short' : 'long';
    const dTxt = p.dir === 'short' ? '空' : '多';
    return '<div class="plans-item" data-idx="' + i + '" title="点击调出: ' + escHtml(p.contract) + ' ' + dTxt + ' @' + escHtml(p.entry) + '">' +
      '<span class="nm">' + escHtml(p.contract) + ' <span class="d ' + dCls + '">' + dTxt + '</span> ' + escHtml(p.entry) + '</span>' +
      '<span class="meta">' + escHtml(String(p.code||'').toUpperCase()) + ' · 止损 ' + escHtml(p.stop) + ' → 止盈 ' + escHtml(p.target) + ' · 风险 ' + escHtml(p.riskPct) + '%</span>' +
      '<span class="del" data-del="1" title="删除这条方案">✕</span>' +
      '<span class="go">调出</span>' +
    '</div>';
  }).join('');
}
function saveCurrentPlan(){
  /* v53.1: 期权卖方方案（标的/方向/年月/行权价/delta/报价/止盈止损比例/风险额度/权益 + 当时算出的止盈止损价） */
  if (curMode === 'seller'){
    if (!selCode.S){ alert('请先选择开仓标的'); return; }
    const rawValS = id => { const el = $(id); return el ? String(el.value || '').trim() : ''; };
    const eqWanS = parseFloat($('equity').value);
    const monthS = rawValS('optMonthS');
    const strikeS = parseFloat(rawValS('optStrikeS'));
    const priceS = parseFloat(rawValS('entryS'));
    if (!(eqWanS > 0 && monthS && strikeS > 0 && priceS > 0)){
      alert('请先完整填写：总权益、合约年月、行权价、期权价格，再保存方案');
      return;
    }
    const cdS = CONTRACTS.find(x=>String(x.code).toLowerCase() === String(selCode.S).toLowerCase())
      || {name: selCode.S, code: selCode.S};
    const sigS = [String(cdS.code).toLowerCase(), monthS, strikeS, sellerDir].join('|');
    planListS = planListS.filter(x =>
      [String(x.code).toLowerCase(), x.month, parseFloat(x.strike), x.dir || 'call'].join('|') !== sigS);
    planListS.unshift({
      code: cdS.code, contract: cdS.name, month: monthS, dir: sellerDir,
      strike: rawValS('optStrikeS'), delta: rawValS('optDeltaS'), entry: rawValS('entryS'),
      tpPct: rawValS('tpPctS') || '67', slPct: rawValS('slPctS') || '100',
      marginPerLot: rawValS('marginPerLotS') || '',        // v53.6: 手填的每手保证金跟着方案走
      riskPct: String($('riskAmountS').value || '3'),
      eqWan: rawValS('equity'),
      tpPrice: (lastCalcS && lastCalcS.tp_price) ? String(lastCalcS.tp_price) : '',
      slPrice: (lastCalcS && lastCalcS.sl_price) ? String(lastCalcS.sl_price) : '',
      at: Date.now()
    });
    persistPlans();
    return;
  }
  /* ⚠ v50.68: 所有参数一律存**输入框里的原始字符串**, 不要再 fmtTrim。
     fmtTrim 是 toFixed(2) —— 会把 delta 0.3921 四舍五入成 0.39、把 tick=0.005 的国债价
     105.335 变成 105.34。用户要求「输入多少就是多少」, 所以原样留档、调出也原样回填。 */
  const rawVal = id => { const el = $(id); return el ? String(el.value || '').trim() : ''; };
  /* 期权双买(v50.59): 保存 标的 / 合约年月 / 两腿(行权价·delta·每手权利金) / 风险额度 / 权益 */
  if (curMode === 'dual'){
    if (!selCode.D){ alert('请先选择开仓标的'); return; }
    const eqWanD = parseFloat($('equity').value);
    const month = ($('dualMonth').value || '').trim();
    const cS = parseFloat($('callStrike').value), cD = parseFloat($('callDelta').value), cP = parseFloat($('callPremium').value);
    const pS = parseFloat($('putStrike').value), pD = parseFloat($('putDelta').value), pP = parseFloat($('putPremium').value);
    if (!(eqWanD > 0 && month && cS > 0 && cD > 0 && cP > 0 && pS > 0 && pD < 0 && pP > 0)){
      alert('请先完整填写：总权益、合约年月、两腿的行权价 / delta / 每手权利金，再保存方案');
      return;
    }
    const cd = CONTRACTS.find(x=>x.code.toLowerCase() === String(selCode.D).toLowerCase())
      || {name: selCode.D, code: selCode.D};
    const sigD = [String(cd.code).toLowerCase(), month, cS, pS].join('|');
    planListD = planListD.filter(x =>
      [String(x.code).toLowerCase(), x.month, parseFloat(x.callStrike), parseFloat(x.putStrike)].join('|') !== sigD);
    planListD.unshift({
      code: cd.code, contract: cd.name, month: month,
      callStrike: rawVal('callStrike'), callDelta: rawVal('callDelta'), callPremium: rawVal('callPremium'),
      callPrice: rawVal('callPrice'),                  // v50.60 期权价格(与每手权利金联动, 一并留档)
      putStrike: rawVal('putStrike'), putDelta: rawVal('putDelta'), putPremium: rawVal('putPremium'),
      putPrice: rawVal('putPrice'),
      iv: rawVal('dualIv'), ivPct: rawVal('dualIvPct'),   // v50.61
      riskPct: String($('riskAmountD').value || '3'),
      eqWan: rawVal('equity'),
      qtyC: (lastCalcD && lastCalcD.call) ? lastCalcD.call.qty : '',
      qtyP: (lastCalcD && lastCalcD.put) ? lastCalcD.put.qty : '',
      premiumTotal: (lastCalcD ? fmtTrim(lastCalcD.total_premium) : ''),
    });
    persistPlans();
    return;
  }
  /* 期权买方: 保存 标的 / 方向 / 合约年月·行权价·delta / 期权价格 / 风险额度 / 权益 (v50.84) */
  if (curMode === 'options'){
    if (!selCode.O){ alert('请先选择开仓标的'); return; }
    const eqWanO = parseFloat($('equity').value);
    const prem = parseFloat($('entryO').value);
    if (!(eqWanO > 0 && prem > 0)){
      alert('请先完整填写：总权益、期权价格，再保存方案');
      return;
    }
    const co = CONTRACTS.find(x=>x.code.toLowerCase() === String(selCode.O).toLowerCase())
      || {name: selCode.O, code: selCode.O};
    const moO = String($('optMonth') ? $('optMonth').value : '').trim();
    const kO = String($('optStrike') ? $('optStrike').value : '').trim();
    // 同「标的 + 方向 + 年月 + 行权价」视为同一组方案(覆盖旧的); 期权价格不同也算同一组
    const sigO = String(co.code).toLowerCase() + '|' + dirO + '|' + moO + '|' + kO;
    planListO = planListO.filter(x => (String(x.code).toLowerCase() + '|' + (x.dir || 'long') + '|'
      + (x.month || '') + '|' + (x.strike || '')) !== sigO);
    planListO.unshift({
      code: co.code,
      contract: co.name,
      dir: dirO,
      month: rawVal('optMonth'),
      strike: rawVal('optStrike'),
      delta: rawVal('optDelta'),
      entry: rawVal('entryO'),                 // 期权价格(报价口径)
      premium: rawVal('optPremium'),
      cp: optCpO(),
      riskPct: String($('riskAmountO').value || '3'),
      openState: openStateO,                   // v51.07: 正常 / 移动止损触发后
      eqWan: rawVal('equity'),
    });
    persistPlans();
    return;
  }
  if (curMode !== 'futures') return;
  if (!selCode.F){ alert('请先选择开仓标的'); return; }
  const eqWan = parseFloat($('equity').value);
  const entry = parseFloat($('entry').value);
  const stop = parseFloat($('stop').value);
  const target = parseFloat($('target').value);
  if (!(eqWan > 0 && entry > 0 && stop > 0 && target > 0)){
    alert('请先完整填写：总权益、开仓价、止损价、止盈价，再保存方案');
    return;
  }
  const c = CONTRACTS.find(x=>x.code.toLowerCase() === String(selCode.F).toLowerCase())
    || {name: selCode.F, code: selCode.F};
  const sig = String(c.code).toLowerCase() + '|' + dirF + '|' + entry;
  planList = planList.filter(x => (String(x.code).toLowerCase() + '|' + x.dir + '|' + parseFloat(x.entry)) !== sig);
  planList.unshift({
    code: c.code,
    contract: c.name,
    dir: dirF,
    entry: rawVal('entry'),
    stop: rawVal('stop'),
    target: rawVal('target'),
    mr: parseFloat($('marginRate').value) || 16,
    riskPct: String($('riskAmount').value || '1'),
    eqWan: rawVal('equity'),
  });
  persistPlans();
}
function recallPlan(p){
  if (!p) return;
  const c = CONTRACTS.find(x=>x.code.toLowerCase() === String(p.code).toLowerCase());
  if (curMode === 'seller'){                                    // v53.1
    if (!c){ alert('当前品种表中找不到 ' + p.code + '，请重新搜索选择标的'); return; }
    setMode('seller');
    $('cSearchS').value = c.name + ' ' + c.code + ' · ' + c.exchange;
    pickContract(c, 'S');
    sellerDir = (p.dir === 'put') ? 'put' : 'call';
    document.querySelectorAll('#dirSegS button').forEach(b=>b.classList.toggle('active', b.dataset.dir === sellerDir));
    if ($('optMonthS')) $('optMonthS').value = p.month || '';
    if ($('optStrikeS')) $('optStrikeS').value = p.strike || '';
    if ($('optDeltaS')) $('optDeltaS').value = p.delta || '';
    if ($('entryS')) $('entryS').value = p.entry || '';
    if ($('tpPctS') && p.tpPct) $('tpPctS').value = p.tpPct;
    if ($('slPctS') && p.slPct) $('slPctS').value = p.slPct;
    if ($('marginPerLotS')) $('marginPerLotS').value = p.marginPerLot || '';   // v53.6
    const wantS = Number(p.riskPct);
    if (RISK_OPTS.indexOf(wantS) >= 0 && $('riskAmountS')) $('riskAmountS').value = String(wantS);
    if (p.eqWan){
      equityByMode.seller = p.eqWan;
      $('equity').value = p.eqWan;
      bindWanEquity();
    }
    updateSellerUI();
    onInput();
    return;
  }
  if (curMode === 'options'){
    if (!c){ alert('当前品种表中找不到 ' + p.code + '，请重新搜索选择标的'); return; }
    setMode('options');
    $('cSearchO').value = c.name + ' ' + c.code + ' · ' + c.exchange;   // 同步搜索框显示
    pickContract(c, 'O');                                 // 设置单位/行情(内部会触发一次计算)
    // v50.84: 方向 + 合约参数一起恢复(老方案没有这些键 → 退化为原来的「只恢复期权价格」)
    dirO = (p.dir === 'short') ? 'short' : 'long';
    document.querySelectorAll('#dirSegO button').forEach(b=>b.classList.toggle('active', b.dataset.dir === dirO));
    if ($('optMonth')) $('optMonth').value = p.month || '';
    if ($('optStrike')) $('optStrike').value = p.strike || '';
    if ($('optDelta')) $('optDelta').value = p.delta || '';
    $('entryO').value = p.entry;
    if ($('optPremium')) $('optPremium').value = p.premium || optPremFromPrice(p.entry);
    updateEntryOUI();
    // v51.07: 先恢复开仓状态(会按状态切默认风险额度), 再用方案里存的风险额度覆盖
    applyOpenStateO(p.openState || 'normal', true);
    const wantO = Number(p.riskPct);
    if (RISK_OPTS.indexOf(wantO) >= 0) $('riskAmountO').value = String(wantO);
    if (p.eqWan){                                          // 恢复该方案当时的总权益
      equityByMode.options = p.eqWan;
      $('equity').value = p.eqWan;
      bindWanEquity();
    }
    onInput();
    return;
  }
  if (curMode === 'dual'){
    if (!c){ alert('当前品种表中找不到 ' + p.code + '，请重新搜索选择标的'); return; }
    setMode('dual');
    $('cSearchD').value = c.name + ' ' + c.code + ' · ' + c.exchange;
    pickContract(c, 'D');
    $('dualMonth').value = p.month || '';
    $('callStrike').value = p.callStrike || ''; $('callDelta').value = p.callDelta || ''; $('callPremium').value = p.callPremium || '';
    $('putStrike').value = p.putStrike || '';   $('putDelta').value = p.putDelta || '';   $('putPremium').value = p.putPremium || '';
    $('dualIv').value = p.iv || ''; $('dualIvPct').value = p.ivPct || '';   // v50.61
    if (p.callPrice) $('callPrice').value = p.callPrice;                     // v50.60 期权价格
    if (p.putPrice)  $('putPrice').value = p.putPrice;
    // ⚠ v50.68: 这里**不再**用 fmtDelta4 重新格式化 —— 存的就是用户输入的原文(0.3921 就是 0.3921),
    //   之前 "存 fmtTrim(2位) + 调出 fmtDelta4(4位)" 一来一回把精度丢了(0.3921 → 0.3900)
    updateDualLegUI();
    const wantD = Number(p.riskPct);
    if (RISK_OPTS.indexOf(wantD) >= 0) $('riskAmountD').value = String(wantD);
    if (p.eqWan){                                          // 恢复该方案当时的总权益
      equityByMode.dual = p.eqWan;
      $('equity').value = p.eqWan;
      bindWanEquity();
    }
    onInput();
    return;
  }
  if (!c){ alert('当前品种表中找不到 ' + p.code + '，请重新搜索选择标的'); return; }
  setMode('futures');                                   // 切回期货模式(也会刷新方案区)
  $('cSearch').value = c.name + ' ' + c.code + ' · ' + c.exchange;   // 同步搜索框显示
  pickContract(c, 'F');                                 // 设置乘数/单位/行情(内部会触发一次计算)
  dirF = (p.dir === 'short') ? 'short' : 'long';
  document.querySelectorAll('#dirSeg button').forEach(b=>b.classList.toggle('active', b.dataset.dir === dirF));
  $('equity').value = p.eqWan;
  $('entry').value = p.entry;
  $('stop').value = p.stop;
  $('target').value = p.target;
  $('marginRate').value = p.mr;
  const want = Number(p.riskPct);
  if (RISK_OPTS.indexOf(want) >= 0) $('riskAmount').value = String(want);
  $('equity').dispatchEvent(new Event('input'));        // 刷新权益换算提示
  updateTickHint();
  onInput();                                            // 用方案参数重新测算
}
/* 删除一条方案(v50.58): 只动当前模式的列表, 写回本地存储后重渲染 */
function deletePlan(idx){
  const list = activePlans();
  const p = list[idx];
  if (!p) return;
  const name = String(p.contract || p.code || '这条方案');
  if (!confirm('删除方案「' + name + '」？删除后不可恢复，需要时重新测算再保存。')) return;
  list.splice(idx, 1);
  persistPlans();                    // 内部会按当前模式写回 localStorage 并 renderPlans()
}
loadPlans();
renderPlans();
$('btnSavePlan').addEventListener('click', saveCurrentPlan);
const _btnAttr = $('btnAddToTrade');
if (_btnAttr) _btnAttr.addEventListener('click', addToTradeRecord);
const _btnAddD = $('btnAddDual');
if (_btnAddD) _btnAddD.addEventListener('click', addDualToTradeRecord);
$('planList').addEventListener('click', e=>{
  const it = e.target.closest('.plans-item');
  if (!it || it.dataset.idx === undefined) return;
  const idx = +it.dataset.idx;
  if (e.target.closest('.del')){ deletePlan(idx); return; }   // v50.58: 卡片上的 ✕ 只删方案, 不触发调出
  recallPlan(activePlans()[idx]);   // 取当前模式的方案列表(期货/期权各一套)
});

init();

/* =================================================================
   期权交易记录模块（命名空间 TradeUI）
   ================================================================= */
// 网络/连接错误友好提示(TypeError: Failed to fetch 多为服务被关闭/接管)
function fmtNetError(e){
  if (e && (e.name === 'TypeError' || (e.message || '').includes('fetch') || (e.message || '').includes('NetworkError'))) {
    return '网络中断或服务已退出，请刷新页面后重试';
  }
  return (e && e.message) ? e.message : String(e || '未知错误');
}
const TradeUI = {
  groups: [],           // 主表行(按 underlying 聚合)
  detail: null,         // 当前详情(underlying)
  pool: [],             // 监控池快照历史
  poolCollapsed: {},    // {date: true/false} 历史快照折叠状态
  onlyOpen: false,      // 只展示未平仓
  mainQuery: '',        // 主表搜索关键词(空=不过滤)
  showAll: false,       // 是否展开全部(>10)
  feeMode: 'ex',        // v50.70 手续费口径: 'ex' 交易所+0.01 / 'off' 不计算
  // v50.76 统计区间: '1m'/'3m'/'1y'/'ytd'/'all'; 区间口径 'open' 开仓时间 / 'close' 最后一笔平仓时间
  range: 'all',         // 默认「全部」= 等价于原行为(不动任何数据口径)
  rangeBasis: 'open',
  stateFilter: 'all',        // v51.14 统计口径: all / normal / trail
  RANGES: ['1m', '3m', '1y', 'ytd', 'all'],
  _closeModal: false,   // v50.72 当前弹窗是不是「平仓」(决定要不要自动算平仓盈亏)
  // v51.02: 合约 → 到期日/剩余天数 缓存(按合约号缓, 一次刷新只请求一次)
  _dte: {},
  _closeToday: '',      // v50.74 平今/平昨 手选('' 自动 / '1' 平今 / '0' 平昨)
  _openState: 'normal', // v51.07 开仓状态(期权买方): normal 正常 / trail 移动止损触发后
  // v50.81 主表排序: sortKey='' 表示默认顺序(后端给的「开仓时间倒序」);
  //   sortState: 0=默认 / 1=升序 / 2=降序 —— 点表头循环这三态
  sortKey: '',
  sortState: 0,

  // 预处理: 空白是打字随手敲的 → 直接删; _ / 视为有意分段 → 统一成 '-'; 合并连续'-'; 去首尾'-'
  //   'br 2610 C 15800' -> 'br-2610-C-15800' ; 'lc2611_C_144000' -> 'lc2611-C-144000'
  tidySeps(s){
    s = String(s || '').trim().replace(/\s+/g, '');
    s = s.replace(/[_/]+/g, '-').replace(/-+/g, '-').replace(/^-|-$/g, '');
    return s;
  },

  // 合约代码归一化: 品种代码小写, C/P(看涨/看跌)大写, 分隔符统一
  //   ⚠ 只改「月份/行权价之间」的 C/P — 品种代码自带 C/P 的多(玉米 c / 棉花 cf / 纸浆 sp / 棕榈油 p),
  //     整串盲目大写会把品种代码改坏
  normalizeContract(c){
    const low = this.tidySeps(c).toLowerCase();
    if (!low) return low;
    const i = this.findCpIndex(low);
    if (i < 0) return low.replace(/-/g, '');
    // C/P 两侧原本带 '-' 就保留分段, 否则输出紧凑写法
    const ch = low[i].toUpperCase();
    const hasL = i > 0 && low[i - 1] === '-';
    const hasR = i + 1 < low.length && low[i + 1] === '-';
    const left = low.slice(0, i).replace(/-/g, '');
    const right = low.slice(i + 1).replace(/-/g, '');
    if (!left) return right ? (ch + (hasR ? '-' : '') + right) : ch;
    if (!right) return left + (hasL ? '-' : '') + ch;
    return left + (hasL ? '-' : '') + ch + (hasR ? '-' : '') + right;
  },

  // 定位看涨看跌 C/P 的位置(与后端 find_cp_index 规则一致), 找不到返回 -1
  //   紧凑式 lc2611c144000 / sf611c6800 | 分隔式 lc2611-c-144000 | 半分隔 lc2611-c144000
  //   ⚠ 三重坑:
  //     1) 24 个品种代码自带 C/P(玉米 c / 棉花 cf / 纸浆 sp / 聚丙烯 pp / 苹果 ap / 花生 pk);
  //     2) 品种前缀的 c/p 也可能「看着合法」(hc2610P6000 里 c 与 P 都满足结构) → 取最右侧;
  //     3) 判定依赖月份(3-4 位), 没有月份的写法不认(aoc5000 无法与品种前缀区分)
  findCpIndex(s){
    if (!s) return -1;
    const SEP = '-_/ ';
    const isSep = (v) => v === '' || SEP.indexOf(v) >= 0;
    const isDigit = (v) => v >= '0' && v <= '9';
    const runLeft = (i) => { let j = i - 1; while (j >= 0 && isDigit(s[j])) j--; return s.slice(j + 1, i); };
    const runRight = (i) => { let j = i + 1; while (j < s.length && isDigit(s[j])) j++; return s.slice(i + 1, j); };
    const hasMonth = (b) => /(^|[^0-9])[0-9]{3,4}([^0-9]|$)/.test(b);
    const hasDigit = (b) => /[0-9]/.test(b);
    const isMonthRun = (r) => r.length >= 3 && r.length <= 4;
    let found = -1;
    for (let i = 0; i < s.length; i++){
      const ch = s[i];
      if (ch !== 'c' && ch !== 'p') continue;
      const left = i > 0 ? s[i - 1] : '';
      const right = i + 1 < s.length ? s[i + 1] : '';
      const lb = s.slice(0, i), rb = s.slice(i + 1);
      let ok = false;
      if (isDigit(left) && isDigit(right)){
        // 紧凑式: 一侧是月份(3-4 位 run), 另一侧是行权价数字
        if (isMonthRun(runLeft(i)) || isMonthRun(runRight(i))) ok = true;
      } else if (isSep(left) && isSep(right)){
        // 分隔式: 两侧块里须出现月份与行权价(月份可能在 C/P 左侧或右侧)
        if ((hasMonth(lb) && hasDigit(rb)) || (hasDigit(lb) && hasMonth(rb))) ok = true;
      } else if (isSep(left) && isDigit(right) && hasMonth(lb)){
        ok = true;    // 半分隔式: lc2611-c144000
      } else if (isDigit(left) && isSep(right) && hasMonth(rb)){
        ok = true;    // 半分隔式(镜像)
      }
      if (ok) found = i;   // 继续往后找, 取最右侧
    }
    return found;
  },

  // 从合约代码推断看涨(C)/看跌(P), 识别不出返回 ''
  detectCallPut(c){
    const s = this.tidySeps(c).toLowerCase();
    const i = this.findCpIndex(s);
    return i >= 0 ? s[i].toUpperCase() : '';
  },
  contractFilter: '',   // 详情操作记录合约筛选(空=全部)
  MAX: 10,
  mode: 'options',      // 'options' 期权买方 / 'dual' 期权双买 / 'futures' 期货(三个 tab 共用同一套界面)

  /* 切模式: 只改状态与文案, 数据由 refresh() 拉 */
  setMode(m){
    // v53.0: seller = 期权卖方(期权口径, 但没有 delta 中性那套)
    // v55.0: options_sim = 期权买方模拟盘(同界面同算法, 数据隔离)
    const nm = (m === 'futures') ? 'futures'
      : (m === 'dual' ? 'dual'
        : (m === 'seller' ? 'seller'
          : (m === 'options_sim' ? 'options_sim' : 'options')));
    const changed = (this.mode !== nm);
    this.mode = nm;
    const isFut = nm === 'futures';
    const lay = document.querySelector('.trades-layout'); if (lay) lay.dataset.tm = nm;
    const md = $('tradeModalBg') && $('tradeModalBg').querySelector('.modal');
    if (md) md.dataset.tm = nm;
    const isDual = nm === 'dual';
    // v51.14: 「统计口径(按开仓状态)」只有期权买方有这个概念
    if (typeof this.syncStateSeg === 'function') this.syncStateSeg();
    const isSim = nm === 'options_sim';
    // 模拟盘复用期权买方的布局/字段样式, 只多一个 data-sim 标记(横幅、配色用)
    if (lay) lay.dataset.sim = isSim ? '1' : '';
    const _mname = isFut ? '期货'
      : (isDual ? '期权双买'
        : (nm === 'seller' ? '期权卖方' : (isSim ? '期权买方·模拟盘' : '期权买方')));
    if ($('mainTableTitle')) $('mainTableTitle').textContent = isFut ? '期货交易' : _mname;
    // v55.0: 模拟盘醒目横幅
    const _sb = $('simBanner');
    if (_sb) _sb.classList.toggle('hidden', !isSim);
    if ($('poolTitle')) $('poolTitle').textContent = isFut ? '期货模式监控池' : (_mname + '监控池');
    // v50.60: 期权双买不设品种监控池 → 整块隐藏(标题/列表/按钮一起)
    const pc = $('poolCard');
    if (pc) pc.style.display = isDual ? 'none' : '';
    document.querySelectorAll('.th-prem').forEach(el => { el.textContent = isFut ? '保证金' : '权利金'; });
    const pl = document.querySelector('.th-prem-lbl');
    if (pl) pl.textContent = isFut ? '保证金(元)' : '权利金(元)';
    const se = $('tradesSearch');
    if (se) se.placeholder = isFut ? '搜索 标的 / 状态 / 日期' : '搜索 标的 / 合约 / 状态 / 日期';
    if ($('btnNewOpen')) $('btnNewOpen').textContent = '➕ 新建开仓';
    if (changed){
      this.detail = null; this.showAll = false; this.mainQuery = '';
      if ($('tradesSearch')) $('tradesSearch').value = '';
      if ($('tradesSearchClear')) $('tradesSearchClear').hidden = true;
      this.closeDetail();
    }
    // v50.89: 分账户 → 换模式就把「当前权益」换成该模式自己的值
    //   ⚠ 旧风险数据属于上一个模式, 换模式后要等 refresh() 重拉 → 先清空, 免得
    //     「新模式权益 + 旧模式最大亏损」算出一个错的百分比
    if (changed) this.risk = null;
    this.applyCurEquityPref();
    this.renderRisk();
  },

  dirTxt(d){
    if (this.mode === 'futures') return d === 'buy' ? '多头' : (d === 'sell' ? '空头' : '—');
    return d === 'buy' ? '买入' : (d === 'sell' ? '卖出' : '—');
  },
  /* 标的显示文案(v50.44): 期货模式显示品种中文名(如 cu → 沪铜), 查不到就原样显示代码
     ⚠ 只对显示层生效, 分组/筛选/存库仍用原始 underlying, 老数据不受影响 */
  underlyingText(u){
    const s = String(u || '');
    if (!s || !this.isFut()) return s;
    if (typeof CONTRACTS === 'undefined' || !CONTRACTS.length) return s;
    const low = s.toLowerCase();
    let c = CONTRACTS.find(x => String(x.code).toLowerCase() === low);
    if (!c){
      // 兼容把合约号填进标的的情况(如 a2609 → 取字母前缀 a → 豆一)
      const m = low.match(/^([a-z]+)/);
      if (m) c = CONTRACTS.find(x => String(x.code).toLowerCase() === m[1]);
    }
    return c ? (c.name + ' (' + s + ')') : s;
  },
  /* 从合约列表里抽「年月」(v50.60): lc2611-C-144000 → 2611; 找不到返回 ''
     ⚠ 入参既可能是字符串数组(主表 g.contracts), 也可能是对象数组(详情 holdings) */
  monthFromContracts(list){
    for (const x of (list || [])){
      const raw = (x && typeof x === 'object') ? (x.contract || x.contract_code) : x;
      const m = String(raw || '').match(/^[A-Za-z]+(\d{3,4})/);
      if (m) return m[1];
    }
    return '';
  },
  /* 期权双买: 主表标的后面带年月, 便于区分同品种不同月份 */
  dualMonthOf(g){
    if (this.mode !== 'dual') return '';
    return this.monthFromContracts(g && g.contracts);
  },
  /* 资金占用字段名: 期权 权利金 / 期货 保证金 */
  premLabel(){ return this.mode === 'futures' ? '保证金' : '权利金'; },
  /* 接口带 mode + 手续费口径(v50.70: 所有 groups/detail 请求都带上 fee) */
  modeQ(){ return 'mode=' + this.mode + '&fee=' + this.feeMode; },
  isFut(){ return this.mode === 'futures'; },
  /* v55.0: 「期权买方口径」= 实盘 options / 模拟盘 options_sim —— 字段与算法完全一致 */
  isOptBuyer(){ return this.mode === 'options' || this.mode === 'options_sim'; },

  fmtDate(d){
    if (!d) return '—';
    const s = String(d);
    // v50.80: 不是「YYYY-MM-DD」的串是脏数据(历史库/手工导入的备份都可能有), 转义后再显示 ——
    //   这个返回值会被直接内插进 innerHTML, 原样返回等于给自己开一条存储型 XSS 的路
    //   (写入侧也补了校验, 这里再兜一道: 老库里已经存在的脏数据也得挡住)
    return /^\d{4}-\d{2}-\d{2}$/.test(s) ? s : escHtml(s);
  },
  /* 日期 + 时间(v50.70): 有填时间就显示成 2026-10-09 21:33 */
  fmtDateTime(d, t){
    const ds = this.fmtDate(d);
    const hh = String(t || '').trim().slice(0, 5);
    return (ds && ds !== '—' && hh) ? (ds + ' ' + hh) : ds;
  },

  async init(){
    $('tradesOnlyOpen').addEventListener('change', e => {
      this.onlyOpen = e.target.checked;
      this.syncOnlyOpenBtn();      // v50.55: 按钮外观的选中态
      this.renderMain();
    });
    // v50.81: 主表表头点击排序(三态循环) —— 用委托, 表头只写一次
    const _th = document.querySelector('#tradesTable thead');
    if (_th) _th.addEventListener('click', e => {
      const th = (e.target && e.target.closest) ? e.target.closest('th.th-sort') : null;
      if (th && th.dataset.sort) this.cycleSort(th.dataset.sort);
    });
    this.syncSortHead();
    this.syncOnlyOpenBtn();
    $('btnToggleStats').addEventListener('click', () => this.toggleStats());
    this.applyStatsPref();        // v50.55: 恢复上次的统计卡片显隐选择(默认显示)
    // v50.70: 手续费口径选择(交易所+0.01 / 不计算), 切换即重拉 → 净盈亏列跟着变
    const feeSeg = $('feeSeg');
    if (feeSeg) feeSeg.addEventListener('click', e => {
      const b = e.target.closest ? e.target.closest('.fee-opt') : null;
      if (b && b.dataset.fee !== this.feeMode) this.setFeeMode(b.dataset.fee);
    });
    this.applyFeePref();
    // v50.88: 当前权益(用户手填) —— 记在 localStorage, 输入即重画风险条(风险比例跟着变)
    this.applyCurEquityPref();
    if ($('curEquity')) $('curEquity').addEventListener('input', () => {
      this.setCurEquity($('curEquity').value);
      this.renderRisk();
    });
    // v50.76 统计区间 + 区间口径: 切换只改前端过滤 → 立刻重画(不用重拉接口)
    const rangeBar = $('rangeBar');
    if (rangeBar) rangeBar.addEventListener('click', e => {
      const el = e.target.closest ? e.target.closest('.fee-opt') : null;
      if (!el) return;
      if (el.dataset.range) this.setRange(el.dataset.range);
      else if (el.dataset.basis) this.setRangeBasis(el.dataset.basis);
      else if (el.dataset.state) this.setStateFilter(el.dataset.state);   // v51.14
    });
    this.applyRangePref();
    this.applyStateFilterPref();   // v51.14
    // 主表搜索框: 输入即筛选(与「只展示未平仓」叠加生效)
    $('tradesSearch').addEventListener('input', e => {
      this.mainQuery = e.target.value;
      $('tradesSearchClear').hidden = !this.mainQuery.trim();
      this.renderMain();
    });
    $('tradesSearchClear').addEventListener('click', () => {
      this.mainQuery = '';
      $('tradesSearch').value = '';
      $('tradesSearchClear').hidden = true;
      this.renderMain();
      $('tradesSearch').focus();
    });
    // 输入框内按 Esc 快速清空
    $('tradesSearch').addEventListener('keydown', e => {
      if (e.key === 'Escape') $('tradesSearchClear').click();
    });
    $('btnShowAllTrades').addEventListener('click', () => { this.showAll = !this.showAll; this.renderMain(); });
    $('btnNewOpen').addEventListener('click', () => {
      // v50.62: 期权双买在主表「新建开仓」一次开两条腿 → 走专用弹窗
      if (this.mode === 'dual'){ this.openNewDualModal(); return; }
      this.openEditModal('open');
    });
    $('btnNewPool').addEventListener('click', () => this.openPoolModal());
    $('btnPoolHistory').addEventListener('click', () => this.togglePoolHistory());
    const _rv = $('btnNewReview');
    if (_rv) _rv.addEventListener('click', () => this.openReviewModal());
    const _rc = $('rvCancel');
    if (_rc) _rc.addEventListener('click', () => this.closeReviewModal());
    const _rs = $('rvSave');
    if (_rs) _rs.addEventListener('click', () => this.submitReview());
    const _rb = $('reviewModalBg');
    if (_rb) _rb.addEventListener('click', e => { if (e.target === _rb) this.closeReviewModal(); });
    const _at = $('rvAt');
    if (_at) _at.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); this.submitReview(); } });
    $('tdClose').addEventListener('click', () => this.closeDetail());
    $('tdNewOpen').addEventListener('click', () => this.openEditModal('open', { underlying: this.detail ? this.detail.underlying : '', fromDetail: true }));

    /* 期权双买弹窗(v50.62): 取消 / 保存 / 遮罩关闭 / 输入即刷新权利金提示 */
    if ($('dmCancel')) $('dmCancel').addEventListener('click', () => this.closeDualModal());
    if ($('dmSave')) $('dmSave').addEventListener('click', () => this.submitDualModal());
    if ($('dualModalBg')) $('dualModalBg').addEventListener('click', e => {
      if (e.target === $('dualModalBg')) this.closeDualModal();
    });
    ['dmUnderlying','dmCallPrice','dmPutPrice','dmCallQty','dmPutQty'].forEach(id => {
      const el = $(id);
      if (el) el.addEventListener('input', () => this.syncDualModalHint());
    });
    const _dmPd = $('dmPutDelta');     // put delta 自动带负号 + 失焦 4 位小数
    if (_dmPd){
      _dmPd.addEventListener('input', () => {
        const v = String(_dmPd.value || '');
        if (v && v.charAt(0) !== '-') _dmPd.value = '-' + v;
      });
      _dmPd.addEventListener('blur', () => { _dmPd.value = fmtDelta4(_dmPd.value); });
    }
    const _dmCd = $('dmCallDelta');
    if (_dmCd) _dmCd.addEventListener('blur', () => { _dmCd.value = fmtDelta4(_dmCd.value); });
    // 操作记录合约筛选
    $('tdContractFilter').addEventListener('change', e => {
      this.contractFilter = e.target.value;
      this.renderOps();
    });
    $('tdNewClose').addEventListener('click', () => {
      if (!this.detail){ alert('请先在主表点开一个标的的详情'); return; }
      if (!this.detail.holdings || !this.detail.holdings.length){ alert('当前持仓为空, 无可平仓的合约'); return; }
      // ⚠ 必须带 fromDetail + batch(v50.50): 少了它会被当成「主页新建」→ 生成全新批次,
      //   后端在那一批里查不到开仓 → 明明有 5 手却报「平仓数量(1)超过剩余可平(0)」
      this.openEditModal('close', { underlying: this.detail.underlying, fromDetail: true,
                                    batch: this.detail.batch || '' });
    });
    // modal 关闭/保存
    $('tmCancel').addEventListener('click', () => $('tradeModalBg').classList.add('hidden'));
    $('tradeModalBg').addEventListener('click', e => { if (e.target === $('tradeModalBg')) $('tradeModalBg').classList.add('hidden'); });
    $('tmSave').addEventListener('click', () => this.submitModal());
    // v50.69: 期权模式「权利金」跟着「开仓价 / 数量 / 标的」自动算
    //   ⚠ 用事件委托绑在弹窗上 —— tmContract 在不同模式下是 input / select, 直接绑元素会被换掉
    // v50.72: 平仓盈亏跟着「平仓价 / 平仓数量 / 合约 / 标的」自动算(不含手续费)
    ['input', 'change'].forEach(evt => $('tradeModalBg').addEventListener(evt, e => {
      const id = e.target && e.target.id;
      if (id === 'tmOpenPrice' || id === 'tmQty' || id === 'tmUnderlying' || id === 'tmContract'){
        this.syncModalPremium();
      }
      if (this._closeModal && (id === 'tmClosePrice' || id === 'tmCloseQty' || id === 'tmContract' || id === 'tmUnderlying')){
        this.syncModalPnl(true);
      }
      // v50.79: 手续费金额 —— 开仓看「开仓价/数量」, 平仓看「平仓价/平仓数量」
      if (id === 'tmOpenPrice' || id === 'tmQty' || id === 'tmClosePrice' || id === 'tmCloseQty'
          || id === 'tmUnderlying' || id === 'tmContract'){
        this.syncModalFee();
      }
    }));
    // v50.74: 平今/平昨 分段控件(按钮走 click, 不在上面的 input/change 委托里)
    $('tradeModalBg').addEventListener('click', e => {
      const b = e.target.closest ? e.target.closest('#tmCloseToday .pick-opt') : null;
      if (!b) return;
      const v = b.dataset.ct || '';
      if (v === (this._closeToday || '')) return;
      this._closeToday = v;
      this.syncCloseTodaySeg();
      this.syncCloseTodayHint(null);
      this._paintModalFee();      // v50.78: 只换高亮, 不用重新请求
    });
    // v51.07: 开仓状态分段(期权买方)
    $('tradeModalBg').addEventListener('click', e => {
      const b = e.target.closest ? e.target.closest('#tmOpenState .pick-opt') : null;
      if (!b) return;
      this.setOpenStateSeg(b.dataset.os || 'normal');
    });
    // 回车保存: 在 tradeModalBg 内任意 input/select 按 Enter 直接保存(shift+enter/textarea 不触发)
    $('tradeModalBg').addEventListener('keydown', e => {
      if (e.key !== 'Enter') return;
      if ($('tradeModalBg').classList.contains('hidden')) return;
      if (e.target.tagName === 'TEXTAREA') return;
      e.preventDefault();
      $('tmSave').click();
    });
    // 侧边栏全局按钮: 委托给 FundUI(导出已含交易记录)
    const se = $('btnExport'); const si = $('btnImport');
    if (se) se.addEventListener('click', () => FundUI.exportBackup());
    if (si) si.addEventListener('click', () => $('importFile').click());
    // v50.79: 点合约代码即复制(详情页 持仓汇总 + 操作记录) —— 表格会重渲染,
    //   所以用事件委托挂在 document 上, 不随每次 renderOps 重新绑
    document.addEventListener('click', e => {
      const el = (e.target && e.target.closest) ? e.target.closest('.copyc') : null;
      if (!el) return;
      const txt = String(el.dataset.copy || el.textContent || '').trim();
      if (!txt) return;
      this.copyText(txt).then(ok => ocToast(ok ? ('已复制：' + txt) : '复制失败，请手动选中后复制'));
    });
    const contact = $('btnContact');
    if (contact) contact.addEventListener('click', () => {
      const bg = $('contactBg'); if (bg) bg.classList.remove('hidden');
    });
    await this.refresh();
  },

  async refresh(){
    try {
      const [gr, pl, rk] = await Promise.all([
        fetchT('/api/trades/groups?' + this.modeQ()).then(r => r.json()),
        fetchT('/api/trades/pool?' + this.modeQ()).then(r => r.json()),
        // v50.78: 未平仓风险汇总(与手续费口径、统计区间都无关)
        fetchT('/api/trades/open-risk?' + this.modeQ()).then(r => r.json()),
      ]);
      this.groups = gr.ok ? gr.groups : [];
      this.pool = pl.ok ? pl.snapshots : [];
      this.risk = rk.ok ? rk : null;
    } catch (e) { console.error('TradeUI refresh', e); this.groups = []; this.pool = []; this.risk = null; }
    this.renderMain();
    this.renderRisk();
    this.renderPool();
    if (this.detail) {
      const u = this.detail.underlying;
      this.loadDetail(u, this.detail.batch || '');   // v50.47: 带上批次, 否则会跳回默认批次那条
    }
  },

  /* ===== v50.76 统计区间: 统计卡与主表共用同一份「区间内记录」 =====
     口径: 区间按所选基准时间判断 —— open=该记录首次开仓日 / close=最后一笔平仓日
     ⚠ 未平仓记录没有平仓日: 按 close 口径且区间≠全部时会被排除(说明文字里写明) */
  rangeLabel(){
    return { '1m': '近一月', '3m': '近三月', '1y': '近一年', 'ytd': '今年以来', 'all': '全部' }[this.range] || '全部';
  },
  /* 区间起点(YYYY-MM-DD); 全部 → ''(不过滤) */
  rangeFrom(){
    if (this.range === 'all') return '';
    const now = new Date();
    const y = now.getFullYear(), m = now.getMonth(), d = now.getDate();
    const iso = dt => dt.getFullYear() + '-' + String(dt.getMonth() + 1).padStart(2, '0')
      + '-' + String(dt.getDate()).padStart(2, '0');
    if (this.range === 'ytd') return y + '-01-01';
    const back = { '1m': 1, '3m': 3, '1y': 12 }[this.range];
    if (!back) return '';
    // ⚠ 先落到当月 1 号再整体回退月份 → 避免 3/31 减一月时 Date 溢出成 3/3
    const dt = new Date(y, m, 1);
    dt.setMonth(dt.getMonth() - back);
    // 再把「日号」夹到目标月的最后一天(3/31 的近一月 → 2/28)
    const lastDay = new Date(dt.getFullYear(), dt.getMonth() + 1, 0).getDate();
    dt.setDate(Math.min(d, lastDay));
    return iso(dt);
  },
  /* 区间内的主表记录: 统计卡与主表都用它, 保证「看到的条数」与「算出来的战绩」一致 */
  scopedGroups(){
    const gs = this.groups || [];
    if (this.range === 'all') return gs;
    const from = this.rangeFrom();
    if (!from) return gs;
    const key = this.rangeBasis === 'close' ? 'last_close_date' : 'open_date';
    return gs.filter(g => {
      const d = String(g[key] || '').slice(0, 10);
      return d ? d >= from : false;      // 没有该基准日期的记录不计入区间
    });
  },
  syncRangeSeg(){
    document.querySelectorAll('#rangeSeg .fee-opt').forEach(el => {
      const on = el.dataset.range === this.range;
      el.classList.toggle('active', on);
      el.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    document.querySelectorAll('#basisSeg .fee-opt').forEach(el => {
      const on = el.dataset.basis === this.rangeBasis;
      el.classList.toggle('active', on);
      el.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  },
  applyRangePref(){
    let r = 'all', b = 'open';
    try { r = localStorage.getItem('oc-trade-range') || 'all'; } catch (e) {}
    try { b = localStorage.getItem('oc-trade-range-basis') || 'open'; } catch (e) {}
    this.range = (this.RANGES || []).indexOf(r) >= 0 ? r : 'all';
    this.rangeBasis = (b === 'close') ? 'close' : 'open';
    this.syncRangeSeg();
  },
  setRange(v){
    if ((this.RANGES || []).indexOf(v) < 0 || v === this.range) return;
    this.range = v;
    try { localStorage.setItem('oc-trade-range', v); } catch (e) {}
    this.syncRangeSeg();
    this.showAll = false;      // 换区间后收回「显示全部」, 免得停在展开态看着奇怪
    return this.renderMain();
  },
  setRangeBasis(v){
    const b = (v === 'close') ? 'close' : 'open';
    if (b === this.rangeBasis) return;
    this.rangeBasis = b;
    try { localStorage.setItem('oc-trade-range-basis', b); } catch (e) {}
    this.syncRangeSeg();
    return this.renderMain();
  },

  /* ===== v51.14: 统计口径(按开仓状态) =====
     all = 按全部开仓计算 / normal = 按正常开仓 / trail = 按移动止损开仓
     ⚠ 只影响**统计**(统计卡 + 品种统计), 不收窄主表 —— 主表仍按「统计区间」走 */
  applyStateFilterPref(){
    let v = 'all';
    try { v = localStorage.getItem('oc-trade-state') || 'all'; } catch (e) {}
    this.stateFilter = (v === 'normal' || v === 'trail' || v === 'regress') ? v : 'all';
    this.syncStateSeg();
  },
  syncStateSeg(){
    const box = $('stateSeg');
    if (!box) return;
    box.querySelectorAll('.fee-opt').forEach(el => {
      const on = (el.dataset.state || 'all') === this.stateFilter;
      el.classList.toggle('active', on);
      el.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    const bar = $('stateSegBar');
    // v55.1: 模拟盘也是期权买方口径 → 同样有开仓状态, 统计口径要显示
    if (bar) bar.classList.toggle('hidden', !this.isOptBuyer());   // 双买/期货没有开仓状态
  },
  setStateFilter(v){
    const nv = (v === 'normal' || v === 'trail' || v === 'regress' || v === 'touch') ? v : 'all';
    if (nv === this.stateFilter) return;
    this.stateFilter = nv;
    try { localStorage.setItem('oc-trade-state', nv); } catch (e) {}
    this.syncStateSeg();
    return this.renderMain();     // 统计卡 + 品种统计跟着重算(主表不受影响)
  },
  /* 统计口径下的分组: 统计区间 + 开仓状态; 主表仍用 scopedGroups() */
  statsGroups(){
    const gs = this.scopedGroups();
    if (!this.isOptBuyer() || this.stateFilter === 'all') return gs;
    return gs.filter(g => ((g.open_state || 'normal') === this.stateFilter));
  },
  stateFilterLabel(){
    const m = {normal: '按正常开仓计算', trail: '按移动止损开仓计算',
               regress: '按止盈回归开仓计算', touch: '按触碰均线开仓计算'};
    return m[this.stateFilter] || '按全部开仓计算';
  },
  /* 区间说明: 起算日 + 口径 + 区间内条数(未平仓不计入时提示一句) */
  renderRangeNote(scopedN){
    const box = $('rangeNote');
    if (!box) return;
    if (this.range === 'all'){
      box.innerHTML = '当前：<b>全部记录</b><span class="r-hint">（共 ' + (this.groups || []).length + ' 条）</span>';
      return;
    }
    const n = (scopedN == null) ? this.scopedGroups().length : scopedN;
    const basisTxt = this.rangeBasis === 'close' ? '按平仓时间' : '按开仓时间';
    const extra = (this.rangeBasis === 'close')
      ? '<span class="r-hint">（未平仓记录没有平仓时间，不计入）</span>' : '';
    box.innerHTML = '当前：<b>' + escHtml(this.rangeLabel()) + '</b>'
      + '<span class="r-hint">（' + escHtml(this.rangeFrom()) + ' 起 · ' + basisTxt + '）</span>'
      + ' · 区间内 <b>' + n + '</b> 条 ' + extra;
  },

  /* ---------- 交易统计卡片 (v50.53; v50.76 起按「统计区间」收窄) ----------
     口径: 全部按**主表每条记录**(一条记录 = 一笔交易)统计, 不去汇总分表的逐笔操作。
     已实现盈亏 = 该记录 close 记录 pnl 之和(即主表「平仓盈亏」列)。
     ⚠ 不受搜索 /「只展示未平仓」影响 —— 那俩只是表格显示过滤, 不该改变战绩口径
     ⚠ 但**受统计区间影响** —— 区间是口径本身(用户要按区间看战绩), 卡片刻意跟着走 */
  calcStats(gs0){
    const gs = gs0 || this.statsGroups();   // v51.14: 统计口径(全部/正常/移动止损)
    // ⚠ v50.77: 持仓数**始终按全量算**, 不跟着统计区间走。
    //   区间是「已实现战绩」的口径; 而「按平仓时间」那条区间会把未平仓记录整条滤掉
    //   (它们没有平仓日) → 用区间算就会恒为 0, 卡片写「持仓中: 0」而用户实际有持仓, 自相矛盾。
    const all = this.groups || [];
    const pnlOf = g => (g.total_pnl || 0);
    // v50.71: 净盈亏口径(扣掉手续费) —— 后端按当前手续费口径算好放在 net_pnl 里
    const netOf = g => (g.net_pnl != null ? g.net_pnl : pnlOf(g));
    const closed = gs.filter(g => pnlOf(g) !== 0);        // 有已实现盈亏(已平完 + 部分平)
    const wins = closed.filter(g => pnlOf(g) > 0);
    const losses = closed.filter(g => pnlOf(g) < 0);
    const grossWin = wins.reduce((s, g) => s + pnlOf(g), 0);
    const grossLoss = losses.reduce((s, g) => s + pnlOf(g), 0);   // 负数
    const realized = grossWin + grossLoss;
    // 净口径用**同一批「已平仓」记录**(只把这批的盈亏换成净盈亏), 免得没平的持仓被开仓手续费拖成"亏损"
    const netWin = closed.reduce((s, g) => s + Math.max(netOf(g), 0), 0);
    const netLoss = closed.reduce((s, g) => s + Math.min(netOf(g), 0), 0);   // 负数
    const flat = gs.filter(g => g.close_status === '已平仓').length;
    // 持仓中: 全量口径(见上); 区间外的未平仓也算持仓
    const holdingAll = all.filter(g => g.close_status !== '已平仓').length;
    return {
      n: gs.length, nAll: all.length, flat, holding: holdingAll,
      closedN: closed.length, wins: wins.length, losses: losses.length,
      grossWin, grossLoss, realized,
      netWin, netLoss,
      // 费率表没收录的笔数(这部分手续费按 0 计, 净口径会略微偏乐观) → 卡片 tooltip 里提示
      feeUnknown: closed.reduce((s, g) => s + (g.fee_unknown ? 1 : 0), 0),
      winRate: closed.length ? wins.length / closed.length : null,
      plRatio: grossLoss ? grossWin / Math.abs(grossLoss) : null,
      netRatio: netLoss ? netWin / Math.abs(netLoss) : null,
      avg: closed.length ? realized / closed.length : null,
      maxWin: wins.length ? Math.max(...wins.map(pnlOf)) : 0,
      maxLoss: losses.length ? Math.min(...losses.map(pnlOf)) : 0,
      /* v50.86: 夏普比率 = 平均每笔盈亏 ÷ 每笔盈亏标准差(样本标准差, n−1)
         ⚠ 记录级数据只有「每笔一笔」的盈亏, 没有连续的净值序列 → 只能算**每笔口径**,
           不做年化(样本少时年化会放大成离谱的数字, 反而误导)。
         样本 <2 笔 或 所有盈亏完全一样(标准差 0) → null(卡片显示 —) */
      sharpe: (() => {
        const xs = closed.map(pnlOf);
        const n = xs.length;
        if (n < 2) return null;
        const m = xs.reduce((a, b) => a + b, 0) / n;
        const sd = Math.sqrt(xs.reduce((a, b) => a + (b - m) * (b - m), 0) / (n - 1));
        return sd > 1e-9 ? m / sd : null;
      })(),
      avgPnl: closed.length ? realized / closed.length : null,
      sdPnl: (() => {
        const xs = closed.map(pnlOf);
        const n = xs.length;
        if (n < 2) return null;
        const m = xs.reduce((a, b) => a + b, 0) / n;
        return Math.sqrt(xs.reduce((a, b) => a + (b - m) * (b - m), 0) / (n - 1));
      })(),
      /* v50.87: 年化夏普 = 每笔夏普 × √(每年笔数) —— 这才是通常跟基金/策略对比的「年化夏普」
         每年笔数 = 已平仓笔数 ÷ 跨度(年), 跨度 = 这批里最早开仓日 → 最晚平仓日
         ⚠ 只在「跨度 ≥ 30 天 且 ≥ 5 笔」时给: 笔数太少/时间太短时 √N 会把数字放大到没有意义,
           那种情况宁可不显示(卡片只报每笔口径) */
      sharpeAnn: (() => {
        const xs = closed.map(pnlOf);
        const n = xs.length;
        if (n < 5) return null;
        const m = xs.reduce((a, b) => a + b, 0) / n;
        const sd = Math.sqrt(xs.reduce((a, b) => a + (b - m) * (b - m), 0) / (n - 1));
        if (!(sd > 1e-9)) return null;
        const od = closed.map(g => g.open_date || '').filter(Boolean).sort();
        const cd = closed.map(g => g.last_close_date || '').filter(Boolean).sort();
        if (!od.length || !cd.length) return null;
        const t0 = Date.parse(od[0]), t1 = Date.parse(cd[cd.length - 1]);
        if (!isFinite(t0) || !isFinite(t1)) return null;
        const days = (t1 - t0) / 86400000;
        if (!(days >= 30)) return null;
        return {v: (m / sd) * Math.sqrt(n / (days / 365)), days, perYear: n / (days / 365)};
      })(),
    };
  },
  /* 「只展示未平仓」按钮外观的选中态(v50.55): 原生 checkbox 已隐藏, 用 label 上的 .on 表示选中 */
  syncOnlyOpenBtn(){
    const el = $('tradesOnlyOpen');
    const lbl = el && el.closest ? el.closest('.chk') : null;
    if (lbl) lbl.classList.toggle('on', !!el.checked);
  },

  /* 统计卡片显示/隐藏(v50.55): 状态存 localStorage(oc-trade-stats: '1'显示/'0'隐藏),
     默认显示; 用户点过隐藏后, 下次打开软件仍是隐藏 —— 期权/期货模式共用一个开关
     ⚠ v50.76: 「统计区间」那一行是统计卡的口径控件, 属于同一块 → 隐藏时必须跟着一起收起
       (否则只剩一排区间按钮挂在主表上方, 不知道是给谁用的) */
  statsHidden: false,
  applyStatsPref(){
    try { this.statsHidden = localStorage.getItem('oc-trade-stats') === '0'; } catch (e) { this.statsHidden = false; }
    this.syncStatsToggle();
  },
  syncStatsToggle(){
    const box = $('tradeStats');
    if (box) box.classList.toggle('hidden', !!this.statsHidden);
    const rb = $('rangeBar');
    if (rb) rb.classList.toggle('hidden', !!this.statsHidden);
    const rn = $('rangeNoteRow');   // v51.14: 区间说明行跟着统计一起收起
    if (rn) rn.classList.toggle('hidden', !!this.statsHidden);
    const btn = $('btnToggleStats');
    if (btn){
      btn.textContent = this.statsHidden ? '👁 显示统计与区间' : '🙈 隐藏统计与区间';
      btn.title = (this.statsHidden ? '显示' : '隐藏') + '顶部统计卡片与「统计区间」设置行（状态会记住）';
    }
  },
  toggleStats(){
    this.statsHidden = !this.statsHidden;
    try { localStorage.setItem('oc-trade-stats', this.statsHidden ? '0' : '1'); } catch (e) {}
    this.syncStatsToggle();
  },

  /* 手续费口径(v50.70): 状态存 localStorage(oc-fee-mode), 三个模式共用;
     切换后重拉一次数据(手续费是后端按当前口径现算的, 前端不缓存)
     v50.71: 选项从 <select> 变成平铺的分段控件 → 选中态靠 .active 类, 不再靠 select.value */
  applyFeePref(){
    let v = 'ex';
    try { v = localStorage.getItem('oc-fee-mode') || 'ex'; } catch (e) {}
    this.feeMode = (v === 'off') ? 'off' : 'ex';
    this.syncFeeSeg();
  },
  /* v50.88/89: 当前权益(万元) —— 用户手填
     ⚠ v50.89: 三个模式**分账户**, 各自存一份(`oc-cur-equity-futures` / `-options` / `-dual`),
       切模式时输入框跟着换成该模式的值; 老版本只有一个共用键 `oc-cur-equity`,
       首次读取时把它当默认值(三个模式都继承一次, 之后再各改各的) */
  curEquityKey(m){
    const k = (m || this.mode);
    return 'oc-cur-equity-' + (k === 'futures' ? 'futures'
      : (k === 'dual' ? 'dual' : (k === 'options_sim' ? 'options_sim' : 'options')));
  },
  getCurEquity(m){
    const k = this.curEquityKey(m);
    let v = null, legacy = null;
    try { v = localStorage.getItem(k); } catch(e){ v = null; }
    if (v != null && v !== '') return v;
    // 兼容老版本: 只有一个共用键 → 当作该模式的初值(写回到自己的键, 之后互不影响)
    try { legacy = localStorage.getItem('oc-cur-equity'); } catch(e){ legacy = null; }
    if (legacy != null && legacy !== ''){
      try { localStorage.setItem(k, legacy); } catch(e){}
      return legacy;
    }
    return '';
  },
  setCurEquity(v){
    try { localStorage.setItem(this.curEquityKey(), String(v == null ? '' : v)); } catch(e){}
  },
  applyCurEquityPref(){
    const el = $('curEquity');
    if (!el) return;
    el.value = this.getCurEquity();
  },
  curEquityYuan(){
    const v = parseFloat(($('curEquity') || {}).value);
    return (isFinite(v) && v > 0) ? v * 10000 : 0;
  },
  /* 分段控件的选中态: 与 #feeSeg 里按钮的 data-fee 对齐 */
  syncFeeSeg(){
    document.querySelectorAll('#feeSeg .fee-opt').forEach(b => {
      const on = b.dataset.fee === this.feeMode;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  },
  setFeeMode(v){
    this.feeMode = (v === 'off') ? 'off' : 'ex';
    try { localStorage.setItem('oc-fee-mode', this.feeMode); } catch (e) {}
    this.syncFeeSeg();
    return this.refresh();
  },

  renderStats(){
    const box = $('tradeStats');
    if (!box) return;
    this.syncStatsToggle();   // 保证显隐/按钮文案与状态一致(隐藏时不占高度, .hidden 连 margin 一起去掉)
    const s = this.calcStats();
    const money = v => (v > 0 ? '+CN¥' : (v < 0 ? '-CN¥' : 'CN¥'))
      + Math.abs(v).toLocaleString('en-US', {maximumFractionDigits: 2});
    // 卡片小字用纯数字(参考图标尺): 5 列一行时列窄, 带 CN¥ 前缀会被 ellipsis 截掉
    const num = v => Math.abs(v).toLocaleString('en-US', {maximumFractionDigits: 2});
    const cls = v => v > 0 ? 'pos' : (v < 0 ? 'neg' : '');
    const card = (k, title, val, sub, valCls, tip) =>
      '<div class="stat-card k' + k + '">'
      + '<div class="sk">' + escHtml(title) + '</div>'
      + '<div class="sv ' + (valCls || '') + '" title="' + escHtml(tip || (title + ' ' + val)) + '">'
      + escHtml(val) + '</div>'
      + '<div class="ss" title="' + escHtml(sub) + '">' + escHtml(sub) + '</div></div>';
    // 比率文本: 有亏损才有比值; 只盈不亏 → ∞; 没数据 → —
    const rTxt = (r, win) => r != null ? r.toFixed(2) : (win > 0 ? '∞' : '—');
    // v50.76: 卡片 tooltip 里写明当前统计区间, 免得只看卡片不知道口径
    const scopeTip = '统计区间：' + this.rangeLabel()
      + (this.range === 'all' ? '' : '（' + this.rangeFrom() + ' 起 · '
         + (this.rangeBasis === 'close' ? '按最后一笔平仓时间' : '按开仓时间') + '）')
      + ' · 区间内 ' + s.n + ' 条'
      // v51.14: 统计口径(全部/正常/移动止损) 一起写进 tooltip, 免得只看数字不知道筛的是哪批
      + (this.isOptBuyer() && this.stateFilter !== 'all'
          ? '\n统计口径：' + this.stateFilterLabel() + '（下方主表不受影响）' : '')
      // v50.77: 持仓数不受区间影响, 说明一下免得跟"区间内 N 条"对不上
      + (this.range === 'all' ? '' : '\n持仓中 ' + s.holding + ' 条按**全部记录**算（持仓不受统计区间影响）');
    // 第 3 卡的小字: 区间非「全部」时, 「持仓中」是全量、「条数」是区间内 → 分别写明口径
    const card3sub = (this.range === 'all')
      ? ('持仓中: ' + s.holding + ' · 共 ' + s.n + ' 条')
      : ('持仓中 ' + s.holding + '（全部） · 区间内 ' + s.n + ' 条');
    box.innerHTML =
      card(1, '累计盈亏', s.closedN ? money(s.realized) : '—',
           s.closedN ? ('已实现 · ' + s.closedN + ' 笔') : '暂无已平仓记录', cls(s.realized), scopeTip)
      + card(2, '胜率', s.winRate == null ? '—' : (s.winRate * 100).toFixed(1) + '%',
           s.closedN ? (s.wins + ' 胜 / ' + s.losses + ' 负') : '暂无已平仓记录', '', scopeTip)
      + card(3, '已平仓', String(s.flat), card3sub, '', scopeTip)
      // v50.71: 「盈亏比」扩成「盈亏比 / 净盈亏比」—— 净 = 扣掉手续费后的同一口径
      + card(4, '盈亏比 / 净盈亏比',
           s.closedN ? (rTxt(s.plRatio, s.grossWin) + ' / ' + rTxt(s.netRatio, s.netWin)) : '—',
           s.closedN ? ('盈利 ' + num(s.grossWin) + ' / 亏损 ' + num(Math.abs(s.grossLoss))) : '—',
           '', s.closedN
             ? ('盈亏比 ' + rTxt(s.plRatio, s.grossWin) + '（未扣手续费）· 净盈亏比 '
                + rTxt(s.netRatio, s.netWin) + '（扣手续费后）\n'
                + '毛：盈利 ' + num(s.grossWin) + ' / 亏损 ' + num(Math.abs(s.grossLoss))
                + '\n净：盈利 ' + num(s.netWin) + ' / 亏损 ' + num(Math.abs(s.netLoss))
                + (s.feeUnknown ? '\n⚠ 有 ' + s.feeUnknown + ' 条的费率表未收录，手续费按 0 计' : ''))
             : '暂无已平仓记录')
      /* v50.86: 第 5 卡由「平均盈亏」换成「夏普比率」
         v50.87: 小字里再报「年化」(= 每笔 × √每年笔数), tooltip 把两个口径都讲清楚 ——
           只有每笔口径会显得偏低(它不按时间换算), 用户对比基金口径时容易以为算错了 */
      + card(5, '夏普比率',
           s.sharpe == null ? '—' : s.sharpe.toFixed(2),
           s.closedN >= 2
             ? ('每笔 · ' + s.closedN + ' 笔已平仓'
                + (s.sharpeAnn ? (' · 年化 ' + s.sharpeAnn.v.toFixed(2)) : ''))
             : '需 ≥2 笔已平仓',
           s.sharpe == null ? '' : cls(s.sharpe),
           s.closedN >= 2
             ? ('夏普比率 = 平均每笔盈亏 ÷ 每笔盈亏标准差（样本 n−1，按平仓盈亏、未扣手续费）\n'
                + '平均每笔 ' + num(s.avgPnl) + ' · 标准差 ' + num(s.sdPnl || 0)
                + ' · 最大盈 ' + num(s.maxWin) + ' / 亏 ' + num(Math.abs(s.maxLoss)) + '\n'
                + '每笔口径 ' + (s.sharpe == null ? '—' : s.sharpe.toFixed(2))
                + '：平均每笔赚的钱 ≈ 每笔盈亏波动的 ' + (s.sharpe == null ? '—' : s.sharpe.toFixed(2))
                + ' 倍 —— 不按时间换算，所以看着偏小是正常的\n'
                + (s.sharpeAnn
                    ? ('年化口径 ' + s.sharpeAnn.v.toFixed(2) + '：每笔 ' + s.sharpe.toFixed(2) + ' × √(每年 '
                       + s.sharpeAnn.perYear.toFixed(1) + ' 笔)，跨度 ' + Math.round(s.sharpeAnn.days)
                       + ' 天 —— 这才是通常跟基金/策略对比的「年化夏普」\n')
                    : '年化口径：已平仓不足 5 笔或跨度不足 30 天，暂不年化（样本太小时 √N 会放大到失真）\n')
                + '⚠ 笔数少 / 交易集中在几天时会高估，仅供横向参考。\n' + scopeTip)
             : ('共 ' + s.closedN + ' 笔已平仓，不足 2 笔算不出标准差。\n' + scopeTip));
  },

  renderStatsByState(){ return ''; },   // v51.14: 改成「统计口径」筛选, 不再单列一张表

  /* ===== v50.92: 品种统计(监控池下面) =====
     用户要求: **期权按开仓的期货标的统计, 不按期权合约统计**
       p2701 / p2703 / fu2612多 / si2611空 → 分别归到 p / p / fu / si
     ⚠ 归一规则 = 取标的名开头的字母前缀(与 fee_product 同一条规则); 认不出来的原样保留
     ⚠ 口径与上方统计卡完全一致: 用 scopedGroups()(受「统计区间」影响, 不受搜索/只展示未平仓影响) */
  productKey(u){
    const str = String(u || '').trim();
    const m = str.match(/^([A-Za-z]+)/);
    return (m ? m[1] : str).toLowerCase();
  },
  productName(key){
    const c = (typeof CONTRACTS !== 'undefined')
      ? CONTRACTS.find(x => String(x.code).toLowerCase() === key) : null;
    return c ? c.name : key;
  },
  renderByProduct(){
    const box = $('prodStats');
    if (!box) return;
    const map = new Map();
    this.statsGroups().forEach(g => {   // v51.14: 品种统计跟随统计口径
      const k = this.productKey(g.underlying);
      if (!k) return;
      const d = map.get(k) || {key: k, n: 0, closed: 0, wins: 0, losses: 0,
                               pnl: 0, winSum: 0, lossSum: 0};
      d.n++;
      const p = Number(g.total_pnl) || 0;
      if (p !== 0){                       // 与统计卡同口径: 有已实现盈亏才算「已平仓」
        d.closed++;
        d.pnl += p;
        if (p > 0){ d.wins++; d.winSum += p; } else { d.losses++; d.lossSum += p; }
      }
      map.set(k, d);
    });
    const rows = [...map.values()].sort((a, b) => b.pnl - a.pnl || b.n - a.n);
    if (!rows.length){
      box.innerHTML = '<div class="tip" style="margin:2px 0 0">暂无记录</div>';
      return;
    }
    const money = v => (v > 0 ? '+CN¥' : (v < 0 ? '-CN¥' : 'CN¥'))
      + Math.abs(v).toLocaleString('en-US', {maximumFractionDigits: 2});
    const rate = d => d.closed ? (d.wins / d.closed * 100).toFixed(1) + '%' : '—';
    const ratio = d => d.lossSum ? (d.winSum / Math.abs(d.lossSum)).toFixed(2)
                    : (d.winSum > 0 ? '∞' : '—');
    const tot = rows.reduce((t, d) => ({n: t.n + d.n, closed: t.closed + d.closed,
                                        pnl: t.pnl + d.pnl}), {n: 0, closed: 0, pnl: 0});
    // v50.93: 背景柱状图宽度 = |本品种盈亏| ÷ 最大 |盈亏|(与参考图一致, 一眼看出量级差)
    const maxAbs = rows.reduce((m, d) => Math.max(m, Math.abs(d.pnl)), 0) || 1;
    const barOf = d => {
      if (!d.pnl) return {cls: '', w: ''};
      const pctW = Math.max(2, Math.round(Math.abs(d.pnl) / maxAbs * 100));   // 至少 2%, 太小看不见
      return {cls: (d.pnl > 0 ? 'bar-pos' : 'bar-neg'), w: ' style="--w:' + pctW + '%" title="占最大品种盈亏的 '
        + pctW + '%"'};
    };
    box.innerHTML =
      '<table class="prod-tbl"><thead><tr>'
      + '<th>品种</th><th>记录数</th><th>已平仓</th><th>盈亏</th><th>胜率</th><th>盈亏比</th>'
      + '</tr></thead><tbody>'
      + rows.map(d => {
          const bar = barOf(d);
          return '<tr class="' + bar.cls + '"' + bar.w + '>'
          + '<td><span class="p-name">' + escHtml(this.productName(d.key)) + '</span>'
          + '<span class="p-code">' + escHtml(d.key) + '</span></td>'
          + '<td>' + d.n + '</td>'
          + '<td>' + (d.closed ? d.closed : '<span class="p-dim">—</span>') + '</td>'
          + '<td class="' + (d.pnl > 0 ? 'pos' : (d.pnl < 0 ? 'neg' : 'p-dim')) + '">'
          + (d.closed ? money(d.pnl) : '—') + '</td>'
          + '<td>' + rate(d) + '</td><td>' + ratio(d) + '</td></tr>';
        }).join('')
      + '</tbody></table>'
      + '<div class="tip" style="margin:8px 0 0">共 ' + rows.length + ' 个品种 · ' + tot.n
      + ' 条记录（已平仓 ' + tot.closed + '）· 盈亏合计 ' + money(tot.pnl)
      + '。胜率 = 盈利记录 ÷ 有已实现盈亏的记录；盈亏比 = 总盈利 ÷ 总亏损（未扣手续费）。</div>';
  },

  /* v50.78: 未平仓头寸风险汇总 —— 一把看清「现在压着多少钱、最坏亏多少」
     口径(与后端 open_risk_summary 一致):
       · 期权买方/双买: 占用 = 剩余权利金; 最大亏损 = 剩余权利金(买方最多亏光权利金)
       · 期货: 占用 = 保证金(开仓均价 × 乘数 × 手数 × 保证金率); 最大亏损 = Σ|开仓均价 − 初始止损| × 乘数 × 手数
     ⚠ 不受统计区间 / 搜索 /「只展示未平仓」影响 —— 它讲的是"当前真实持仓" */
  renderRisk(){
    const box = $('openRisk');
    if (!box) return;
    const r = this.risk;
    if (!r || !r.positions){ box.classList.add('hidden'); box.innerHTML = ''; box.title = ''; return; }
    const isOpt = this.isOptBuyer() || this.mode === 'dual';
    const money = v => 'CN¥' + Number(v || 0).toLocaleString('en-US', {maximumFractionDigits: 2});
    const occLabel = isOpt ? '占用权利金' : '占用保证金';
    const lossLabel = isOpt ? '最大亏损' : '理论最大亏损';
    const item = (k, v, cls) => '<span class="rb-item"><span class="rb-k">' + k + '</span>'
      + '<span class="rb-v ' + (cls || '') + '">' + v + '</span></span>';
    /* v50.88: 风险比例 = 未平仓最大亏损 ÷ 当前权益(工具栏手填, 万元)
       ⚠ max_loss = 0 时不报 0%（那通常是一笔都没设止损, 真实风险未知）→ 显示「—」;
         有没设止损的手数时是下限 → 前面加「≥」 */
    const eqYuan = this.curEquityYuan();
    const ratio = (eqYuan > 0 && r.max_loss > 0) ? (r.max_loss / eqYuan * 100) : null;
    box.innerHTML =
      item('未平仓', r.positions + ' 笔 · ' + r.lots + ' 手')
      + item(occLabel, money(r.occupied))
      + item(lossLabel, money(r.max_loss), 'warn')
      + item('风险比例', ratio == null ? '—' : ((r.max_loss_is_partial ? '≥ ' : '') + ratio.toFixed(2) + '%'))
      + (r.max_loss_is_partial
          ? '<span class="rb-tip">还有 ' + r.no_stop_lots + ' 手没设初始止损，实际可能更大</span>' : '')
      + '<span class="rb-spacer"></span>'
      + '<span class="rb-tip">' + (isOpt
          ? '买方最大亏损 = 已付权利金'
          : this._mrTip(r))
      + '（点这行看逐笔明细）</span>';
    // 悬停看逐笔明细(按占用资金从大到小); 有自定义保证金率时把率也标出来, 便于核对
    box.title = (r.items || []).slice(0, 12).map(x =>
      x.underlying + ' ' + (x.contracts || []).join('/')
      + ' · ' + x.lots + ' 手 · 占用 ' + money(x.occupied) + ' · 最大亏损 ' + money(x.max_loss)
      + ((r.margin_rate_custom && (x.margin_rates || []).length)
          ? ' · 保证金率 ' + x.margin_rates.map(v => Math.round(v * 100 * 100) / 100 + '%').join('/') : '')).join('\n')
      + ((r.items || []).length > 12 ? '\n…' : '')
      // v50.88: 明细后面附带风险比例的算式, 一眼能核对
      + '\n\n' + (ratio != null
          ? ('风险比例 = 最大亏损 ' + money(r.max_loss) + ' ÷ 当前权益 ' + money(eqYuan)
             + ' = ' + ratio.toFixed(2) + '%' + (r.max_loss_is_partial ? '（下限，有手数没设止损）' : ''))
          : (eqYuan > 0
             ? '风险比例：当前没有可算的最大亏损（未设止损或空仓）'
             : '风险比例：先在工具栏「当前权益」填上账户权益（万元）'));
    box.classList.remove('hidden');
  },

  /* v50.80: 保证金率文案 —— 占用资金是逐笔按「该笔开仓自己记的率」算的,
     所以这里也要照实说。以前恒定写「按 16% 估」, 记录里带自定义率时数字与说明会打架 */
  _mrTip(r){
    const pct = v => Math.round(Number(v) * 100 * 100) / 100 + '%';
    const rates = (r.margin_rates || []).filter(v => v > 0);
    if (!rates.length || !r.margin_rate_custom){
      return '保证金按 ' + pct(r.margin_rate || 0.16) + ' 估 · 止损按初始止损价';
    }
    return '保证金按各笔记录里的保证金率估（' + rates.map(pct).join(' / ') + '） · 止损按初始止损价';
  },

  /* ===== v50.81 主表排序(三个模式共用同一张表) =====
     排序键: underlying/direction/open_date/close_status/total_pnl/net_pnl/last_close_date
     ⚠ 只改显示顺序 —— 统计卡/区间条数不受影响(它们只做求和/计数)
     ⚠ 默认态直接返回原列表(后端已按开仓时间倒序), 保证老行为/老测试不变 */
  sortKeys(){
    return ['underlying', 'direction', 'open_date', 'close_status',
            'total_pnl', 'net_pnl', 'last_close_date'];
  },
  _sortVal(g, key){
    if (key === 'underlying') return this.underlyingText(g.underlying);
    if (key === 'direction') return this.dirTxt(g.direction);
    if (key === 'open_date') return String(g.open_date || '') + ' ' + String(g.open_time || '');
    if (key === 'close_status'){
      // 未平仓 < 部分平仓 < 已平仓(按「平掉的程度」排, 比按文字排有意义)
      const rank = { '未平仓': 0, '部分平仓': 1, '已平仓': 2 };
      return (rank[g.close_status] != null) ? rank[g.close_status] : 9;
    }
    if (key === 'total_pnl') return Number(g.total_pnl) || 0;
    if (key === 'net_pnl') return Number(g.net_pnl != null ? g.net_pnl : g.total_pnl) || 0;
    if (key === 'last_close_date') return String(g.last_close_date || '') + ' ' + String(g.last_close_time || '');
    return '';
  },
  applySort(list){
    if (!this.sortKey || this.sortState === 0) return list;
    const key = this.sortKey;
    const sgn = (this.sortState === 2) ? -1 : 1;
    const isNum = (key === 'total_pnl' || key === 'net_pnl' || key === 'close_status');
    return [...list].sort((a, b) => {
      const x = this._sortVal(a, key), y = this._sortVal(b, key);
      let r = isNum ? (x - y) : String(x).localeCompare(String(y), 'zh-Hans-CN');
      if (r === 0){   // 同值 → 按开仓时间 + 批次兜底, 顺序稳定可预期
        r = String(a.open_date || '').localeCompare(String(b.open_date || ''))
          || String(a.open_time || '').localeCompare(String(b.open_time || ''))
          || String(a.batch || '').localeCompare(String(b.batch || ''));
        return sgn * r;
      }
      return sgn * r;
    });
  },
  /* 三态循环: 新字段 → 升序 / 同字段 → 升序→降序→默认 */
  cycleSort(key){
    if (key !== this.sortKey){ this.sortKey = key; this.sortState = 1; }
    else this.sortState = (this.sortState + 1) % 3;
    if (this.sortState === 0) this.sortKey = '';
    this.syncSortHead();
    this.renderMain();
  },
  syncSortHead(){
    document.querySelectorAll('#tradesTable thead th.th-sort').forEach(th => {
      if (!this.sortKey || this.sortState === 0 || th.dataset.sort !== this.sortKey) th.removeAttribute('data-dir');
      else th.setAttribute('data-dir', this.sortState === 1 ? 'asc' : 'desc');
    });
    // v50.81: 标题里的「按开仓时间倒序」在排序后就不成立了, 跟着改成当前口径
    const ord = $('mainTableOrder');
    if (ord){
      if (!this.sortKey || this.sortState === 0){
        ord.textContent = '(按开仓时间倒序, 最近在最上, 默认 10 条)';
      } else {
        const label = { underlying: '开仓标的', direction: '方向', open_date: '开仓时间',
                        close_status: '是否平仓', total_pnl: '平仓盈亏', net_pnl: '净盈亏',
                        last_close_date: '平仓时间' }[this.sortKey] || this.sortKey;
        ord.textContent = '（按 ' + label + (this.sortState === 1 ? ' 升序' : ' 降序')
          + '，再点表头换顺序）';
      }
    }
  },

  renderMain(){
    const tb = document.querySelector('#tradesTable tbody');
    this.renderStats();          // v50.53: 顶部统计卡片随数据一起刷新
    this.renderByProduct();      // v50.92: 品种统计(与统计卡同一份 scopedGroups 口径)
    // v50.76: 先用「统计区间」收窄(与统计卡同一份口径), 再叠加「只展示未平仓」与搜索
    let rows = this.scopedGroups();
    const scopedN = rows.length;
    this.renderRangeNote(scopedN);
    if (this.onlyOpen) rows = rows.filter(g => g.close_status !== '已平仓');
    const q = (this.mainQuery || '').trim();
    if (q) rows = rows.filter(g => this.matchGroup(g, q));
    rows = this.applySort(rows);        // v50.81: 表头排序(默认态原样返回)
    const total = rows.length;
    // 搜索命中数提示(区间条数由 #rangeNote 负责, 这里只报「筛选后」的)
    const hint = $('tradesSearchHint');
    if (hint) hint.textContent = q ? ('筛选出 ' + total + ' 条') : '';
    const limit = this.showAll ? total : this.MAX;
    const show = rows.slice(0, limit);
    const btnAll = $('btnShowAllTrades');
    btnAll.hidden = total <= this.MAX;
    btnAll.textContent = this.showAll ? '收起' : ('显示全部 ' + (total - this.MAX) + ' 条');
    // 限高容器: 只要不是「展开且确实超长」, 就恢复自然高度
    const tw = $('tradesTable').closest('.tblwrap');
    if (tw && !(this.showAll && total > this.MAX)) { tw.style.maxHeight = ''; tw.classList.remove('capped'); }
    if (!show.length){
      let msg;
      if (q) msg = '没有匹配「' + q + '」的记录';
      else if (this.range !== 'all') msg = '「' + this.rangeLabel() + '」区间内没有记录（点上方「全部」可查看所有记录）';
      else msg = '暂无记录，点上面「新建开仓」添加';
      tb.innerHTML = '<tr><td colspan="' + (this.isOptBuyer() ? 9 : 8)
        + '" style="text-align:center;padding:18px;color:var(--sub)">'
        + escHtml(msg) + '</td></tr>';
      return;
    }
    tb.innerHTML = show.map(g => {
      const dirTxt = this.dirTxt(g.direction);
      const dirTag = g.direction === 'buy' ? 'buy' : (g.direction === 'sell' ? 'sell' : '');
      const statusTag = g.close_status === '已平仓' ? 'closed' : (g.close_status === '部分平仓' ? 'partial' : 'unclosed');
      const pnl = g.total_pnl;
      const pnlCls = pnl > 0 ? 'pos' : (pnl < 0 ? 'neg' : '');
      // v50.70: 净盈亏 = 平仓盈亏 − 手续费; 手续费口径为「不计算」时两者相同, 该列显示 —
      const net = (g.net_pnl != null) ? g.net_pnl : pnl;
      const netCls = net > 0 ? 'pos' : (net < 0 ? 'neg' : '');
      const fee = g.fee_total || 0;
      // v50.47: 同品种会有多条(不同批次) → 标的下面补一行合约小字, 否则两行长得一模一样分不清
      // v50.82: 每个合约单独一个 inline-block(整体换行, 不在合约号中间断开); 分隔符走 CSS
      const con = (g.contracts || []).filter(Boolean);
      const conTxt = con.length
        ? ('<div class="u-sub">' + con.map(x => '<i>' + escHtml(x) + '</i>').join('') + '</div>')
        : '';
      // v50.60: 期权双买 → 标的列带上合约年月(如 lc 2611), 一眼看清是哪个到期月
      const dualM = this.dualMonthOf(g);
      const nameRaw = this.underlyingText(g.underlying) + (dualM ? ' ' + dualM : '');
      /* v50.86: 期权买方在「开仓标的」后面带方向 —— 买 call = 多(红) / 买 put = 空(青)。
         ⚠ 老记录把 多/空 直接写进了标的(如 fu2612多) → 展示时剥掉这一段, 统一改成徽章。
           但**只在写法与 call_put 一致时才剥**: 不一致的记录(如标的写「空」而合约是 C)
           保持原样 + 徽章按合约走, 并在悬停里提示核对 —— 不静默改掉用户自己写的东西 */
      const cpTxt = (this.isOptBuyer() && g.call_put === 'C') ? '多'
                  : ((this.isOptBuyer() && g.call_put === 'P') ? '空' : '');
      const cpCls = cpTxt === '空' ? 'short' : 'long';
      const tailM = nameRaw.match(/(空头|空|多头|多)$/);
      const nameTail = tailM ? tailM[1] : '';
      const mismatch = !!(nameTail && cpTxt && nameTail.charAt(0) !== cpTxt);
      const nameTxt = (nameTail && cpTxt && !mismatch)
        ? nameRaw.slice(0, nameRaw.length - nameTail.length) : nameRaw;
      const cpBadge = cpTxt ? (' <span class="u-dir ' + cpCls + '">' + cpTxt + '</span>') : '';
      const nameTip = mismatch
        ? ('⚠ 标的里写着「' + nameTail + '」，但合约是 ' + ((cpTxt === '多') ? '看涨 call' : '看跌 put')
           + '（' + (con[0] || '—') + '）—— 请核对这条记录的方向')
        : '';
      // v51.02/v51.03: 期权买方标的后面带「剩余到期天数」
      //   只看**当前还持仓**的合约, 多个合约时取最近到期的那条; 全部平完 → 不显示
      const hold = (g.hold_contracts && g.hold_contracts.length) ? g.hold_contracts : [];
      const dteChip = (this.isOptBuyer() && hold.length)
        ? '<span class="dte" data-codes="' + escHtml(hold.join(',')) + '"></span>' : '';
      // v51.04: 期权双买 —— 标的右侧显示「已开 N 天」, 超过 30 天转红(提醒这个组合持有一段时间了)
      //   ⚠ 只给还有持仓的记录算: 全平的记录「开仓距今」只会越来越大, 没有参考价值
      let ageChip = '';
      if (this.mode === 'dual' && g.close_status !== '已平仓'){
        const ai = this.dualAgeInfo(g.open_date);
        if (ai) ageChip = '<span class="age' + (ai.old ? ' age-old' : '') + '" title="'
          + escHtml(ai.tip) + '">已开 ' + ai.days + ' 天</span>';
      }
      // v51.13: 开仓状态(仅期权买方) —— trail 橙 / normal 灰
      // v52.11: 两个都得是胶囊 —— 之前 trail 用 tag、normal 用 dim 小字, 同一列两种形态看着不齐
      // v53.9: 三种状态 —— 正常(灰) / 移动止损(橙) / 止盈回归(紫)
      const osChip = (this.isOptBuyer())
        ? (g.open_state === 'trail'
            ? '<span class="tag os-trail">移动止损</span>'
            : (g.open_state === 'regress'
                ? '<span class="tag os-regress">止盈回归</span>'
                : (g.open_state === 'touch'
                    ? '<span class="tag os-touch">触碰均线</span>'
                    : '<span class="tag os-normal">正常</span>')))
        : '—';
      return `<tr class="clickable" data-u="${escHtml(g.underlying)}" data-b="${escHtml(g.batch || '')}">
        <td class="col-name"${nameTip ? ' title="' + escHtml(nameTip) + '"' : ''}><b>${escHtml(nameTxt)}</b>${cpBadge}${dteChip}${ageChip}${conTxt}</td>
        <td><span class="tag ${dirTag}">${dirTxt}</span></td>
        <td class="col-openstate">${osChip}</td>
        <td>${this.fmtDateTime(g.open_date, g.open_time)}</td>
        <td><span class="tag ${statusTag}">${escHtml(g.close_status)}</span></td>
        <td class="${pnlCls}" style="font-weight:600">${pnl ? (pnl > 0 ? '+' : '') + 'CN¥' + pnl.toLocaleString('en-US',{maximumFractionDigits:2}) : '—'}</td>
        <td class="${netCls}" style="font-weight:600" title="净盈亏 = 平仓盈亏 − 手续费${fee ? '（本记录手续费合计 ¥' + fee.toLocaleString('en-US',{maximumFractionDigits:2}) + '）' : ''}${g.fee_unknown ? '（有 ' + g.fee_unknown + ' 笔费率表未收录，未计入）' : ''}">${(pnl || fee) ? (net > 0 ? '+' : '') + 'CN¥' + net.toLocaleString('en-US',{maximumFractionDigits:2}) : '—'}</td>
        <td>${this.fmtDateTime(g.last_close_date, g.last_close_time)}</td>
        <td class="row-actions">
          <button class="iconbtn" data-act="edit" data-u="${escHtml(g.underlying)}" data-b="${escHtml(g.batch || '')}" title="修改开仓内容">✎</button>
          <button class="iconbtn" data-act="del" data-u="${escHtml(g.underlying)}" data-b="${escHtml(g.batch || '')}" title="删除该记录全部操作">🗑</button>
        </td>
      </tr>`;
    }).join('');
    this.paintDte();
    // 展开态: 把高度锁成折叠态(表头 + MAX 行)的高度, 多出的行在容器内滚动 —— 页面高度与上方布局都不动
    if (tw && this.showAll && total > this.MAX) {
      const th = $('tradesTable').querySelector('thead');
      const tr0 = tb.querySelector('tr');
      const hHead = th ? th.getBoundingClientRect().height : 0;
      const hRow = tr0 ? tr0.getBoundingClientRect().height : 0;
      if (hHead && hRow) {
        // +2 补表格自身边框/下沿, 与折叠态自然高度对齐(实测差 2px)
        tw.style.maxHeight = (Math.ceil(hHead + hRow * this.MAX) + 2) + 'px';
        tw.classList.add('capped');
      }
    }
    // 行点击打开详情(操作列按钮不触发)
    tb.querySelectorAll('tr.clickable').forEach(tr => {
      tr.addEventListener('click', e => {
        const btn = e.target.closest('[data-act]');
        if (btn) {
          e.stopPropagation();
          const u = btn.dataset.u, b = btn.dataset.b || '';
          if (btn.dataset.act === 'edit') this.editUnderlying(u, b);
          else if (btn.dataset.act === 'del') this.deleteUnderlying(u, b);
          return;
        }
        this.loadDetail(tr.dataset.u, tr.dataset.b || '');
      });
    });
  },

  // 主表搜索: 命中 标的/合约/方向/状态/日期/盈亏; 空格分隔多个关键词时需全部命中
  matchGroup(g, q){
    const dirTxt = this.dirTxt(g.direction);
    const pnl = g.total_pnl;
    const hay = [
      g.underlying || '',
      this.underlyingText(g.underlying),   // 显示的是中文名 → 搜「豆一」也要能搜到(v50.44)
      (g.contracts || []).join(' '),
      dirTxt, g.direction || '',
      g.close_status || '',
      g.open_date || '', g.last_close_date || '',
      pnl == null ? '' : String(pnl),
      pnl ? ('CN¥' + pnl) : '',
    ].join(' ').toLowerCase();
    return q.toLowerCase().split(/\s+/).filter(Boolean).every(t => hay.indexOf(t) >= 0);
  },

  async loadDetail(underlying, batch){
    batch = batch || '';
    try {
      const r = await fetchT('/api/trades/detail?' + this.modeQ() + '&underlying=' + encodeURIComponent(underlying)
        + '&batch=' + encodeURIComponent(batch));   // v50.47: 只取该批次的操作记录
      const d = await r.json();
      if (!d.ok) { alert('加载详情失败: ' + d.error); return; }
      this.detail = d;
      this.renderDetail();
    } catch (e) { alert('加载详情失败: ' + e); }
  },

  /* 期货: 在 meta 行追加「初次止损/止盈」(取最早一条开仓记录上的值) */
  futMetaExtra(d){
    const opens = (d.operations || []).filter(o => o.op_type === 'open')
      .sort((a, b) => String(a.open_date || '').localeCompare(String(b.open_date || '')));
    const first = opens.find(o => o.init_stop != null || o.init_target != null) || null;
    if (!first) return '';   // 都没填就不显示这行, 免得留两个「—」
    const s1 = first.init_stop != null ? first.init_stop.toLocaleString('en-US',{maximumFractionDigits:4}) : '—';
    const t1 = first.init_target != null ? first.init_target.toLocaleString('en-US',{maximumFractionDigits:4}) : '—';
    return `<br>初次止损价 <b>${s1}</b>&nbsp;&nbsp;初次止盈价 <b>${t1}</b>`;
  },

  /* v51.07: 期权买方「开仓状态」—— 只有移动止损触发后才占位置(正常开仓是默认, 不额外显示) */
  openStateMetaExtra(d){
    if (!this.isOptBuyer()) return '';
    if ((d.open_state || 'normal') !== 'trail') return '';
    const mults = (d.tp_multiples || [4, 8, 12, 16]).join(' / ');
    return `<br><span class="tag" style="background:rgba(255,180,80,.18);color:#ffb450">移动止损触发后开仓</span>`
      + `<span class="dim" style="font-size:11.5px"> · 阶段止盈 ${mults} 倍</span>`;
  },

  /* v50.61 期权: 在 meta 行追加「当前 IV / IV 百分位」(该批次开仓时记录的值) */
  ivMetaExtra(d){
    if (d.iv == null && d.iv_pct == null) return '';   // 没记录过就不占位置
    const f = v => (v == null) ? '—' : (Number(v).toLocaleString('en-US',{maximumFractionDigits:2}) + '%');
    return `<br>当前 IV <b>${f(d.iv)}</b>&nbsp;&nbsp;IV 百分位 <b>${f(d.iv_pct)}</b>`;
  },

  /* v50.79: 整批的「手续费合计 / 净盈亏」(后端 trade_detail 已算好, 之前前端没用上)
     ⚠ 未平仓时净盈亏 = 平仓盈亏(0) − 手续费 → 显示为负的手续费, tooltip 里写明口径 */
  feeMetaExtra(d){
    if (this.feeMode === 'off') return '';
    const fee = d.fee_total || 0;
    const gross = d.total_pnl || 0;
    const net = (d.net_pnl != null) ? d.net_pnl : (gross - fee);
    if (!fee && !gross) return '';     // 都没有就不占位置(老数据 / 费率表未收录)
    const m2 = v => Math.abs(v).toLocaleString('en-US',{maximumFractionDigits:2});
    const feeStr = fee ? ('CN¥' + m2(fee)) : '—';
    const netCls = net > 0 ? 'pos' : (net < 0 ? 'neg' : '');
    const tip = '手续费合计 = 开仓 + 平仓两笔之和'
      + (d.close_status === '已平仓' ? '' : '（还没平完，只含已发生的那部分）')
      + '；净盈亏 = 平仓盈亏 − 手续费';
    return `<br>手续费合计 <b>${feeStr}</b>&nbsp;&nbsp;净盈亏 <b class="${netCls}"`
      + ` title="${escHtml(tip)}">${(net > 0 ? '+' : (net < 0 ? '-' : '')) + 'CN¥' + m2(net)}</b>`;
  },

  /* 期权双买: 持仓汇总上方的「止盈价测算」(v50.63)
     数据来自后端 trade_detail().dual_targets —— 计算器加入的和手动新建的用同一套口径现算 */
  renderDualTargets(d){
    const box = $('tdDualTargets');
    if (!box) return;
    const t = d && d.dual_targets;
    if (this.mode !== 'dual' || !t || !t.targets || !t.targets.length){ box.innerHTML = ''; return; }
    const u = String(t.unit || '').split('/')[0];
    const uTxt = u ? ('（元/' + u + '）') : '';
    const money = v => '¥ ' + Number(v || 0).toLocaleString('en-US',{maximumFractionDigits:2});
    box.innerHTML =
      '<div class="dt-head">'
      + '<span class="dt-ico">🎯</span>'
      + '<span class="dt-title">止盈目标价位<small>组合价 = 两腿按手数合成；Call / Put 是一腿归零时的单腿目标价</small></span>'
      + '<span class="dt-sum">合计 <b>' + money(t.total_premium) + '</b>'
      + (t.combo_price != null ? ' · 组合价 ' + money(t.combo_price) : '')
      + ' · ' + t.call_qty + 'C / ' + t.put_qty + 'P</span></div>'
      + '<table class="dual-target-tbl combo-tbl"><thead><tr>'
      + '<th>目标</th><th class="cp-call">Call 目标价' + uTxt + '</th>'
      + '<th class="cp-put">Put 目标价' + uTxt + '</th>'
      + '<th class="combo-px" title="两腿报价按手数加起来的价格（当前 1 组合 = ' + t.call_qty + ' 手 call + ' + t.put_qty + ' 手 put）">组合价' + uTxt + '</th>'
      + '</tr></thead><tbody>'
      + t.targets.map(x =>
          '<tr><td class="dt-n"><b>' + x.n + '×</b><span class="dt-val">合计 ' + money(x.value) + '</span></td>'
          + '<td class="big call cp-call"><span class="dt-px">¥' + fmt(x.call_price_unit) + '</span>'
          + (x.call_mult != null ? '<span class="dt-mult">' + x.call_mult + '×</span>' : '')
          + '<span class="dt-per">每手 ' + money(x.call_price) + '</span></td>'
          + '<td class="big put cp-put"><span class="dt-px">¥' + fmt(x.put_price_unit) + '</span>'
          + (x.put_mult != null ? '<span class="dt-mult">' + x.put_mult + '×</span>' : '')
          + '<span class="dt-per">每手 ' + money(x.put_price) + '</span></td>'
          + '<td class="big combo"><span class="dt-px">¥' + fmt(x.combo_target) + '</span>'
          + '<span class="dt-mult">' + x.n + '×</span>'
          + '<span class="dt-per">' + t.call_qty + 'C+' + t.put_qty + 'P</span></td></tr>'
        ).join('')
      + '</tbody></table>'
      + '<div class="tip">' + (t.source === 'open'
          ? '持仓已全部平掉，这里按<b>原始开仓记录</b>回算，仅供复盘参考。'
          : '按<b>当前剩余持仓</b>计算（' + t.call_qty + ' 手 call + ' + t.put_qty + ' 手 put，权利金 ' + money(t.total_premium) + '）。')
      + '<b>组合价</b> = 手数 × 该腿报价 再加总，盯盘时把两腿报价加起来对；'
      + '<b>Call / Put 目标价</b>是「一腿归零、另一腿独撑」的口径 —— 涨到 Call 目标价就平 call 腿（此时 put 基本归零），'
      + '跌到 Put 目标价就平 put 腿。</div>';
  },

  /* 期权买方(单腿) v50.85: 止盈目标价位 = 当前期权价格 × 2/3/4/6
     数据来自后端 trade_detail().tp_targets —— 手动新建 / 计算器加入的记录都按**当前持仓**现算:
     老合约平完、只拿着新合约时, 目标价自然跟着新合约的价格走 */
  /* v51.11/13: 期权买方「当前剩余风险」
     = 持仓权利金(还压着) − 已平仓权利金(已收回) + 平仓亏损金额
     正数 → 还有这么多裸风险; 0 或负数 → 已经无风险
     全平(没有持仓) → 改报整笔结果: 盈利=已无风险, 亏损=亏了多少钱 */
  renderRiskStrip(d){
    const box = $('tdRisk');
    if (!box) return;
    const p = d && d.premium;
    if (!this.isOptBuyer() || !p){ box.innerHTML = ''; return; }
    const money = v => '¥ ' + Number(v || 0).toLocaleString('en-US', {maximumFractionDigits: 2});
    const res = Number(p.residual || 0);
    const realized = Number(p.realized || 0);
    const full = !!p.full_closed;
    let main, sub, cls;
    if (full){
      if (realized < 0){ main = money(-realized); sub = '整笔已亏（已无仓位）'; cls = 'warn'; }
      else { main = '已无风险'; sub = realized > 0 ? ('整笔已盈利 ' + money(realized) + '（已无仓位）') : '整笔平手（已无仓位）'; cls = 'safe'; }
    } else if (res > 0){
      main = money(res); sub = '还剩这么多权利金裸风险'; cls = 'warn';
    } else {
      main = '已无风险'; sub = res < 0 ? ('已多收回 ' + money(-res)) : '正好收回成本，风险归零'; cls = 'safe';
    }
    box.innerHTML =
      '<div class="risk-strip">'
      + '<div class="rs-main"><span class="k">当前剩余风险</span>'
      + '<b class="v ' + cls + '">' + main + '</b>'
      + '<span class="sub">' + sub + '</span></div>'
      + '<div class="rs-cell"><span class="k">已平仓权利金（收回）</span><b>' + money(p.closed) + '</b></div>'
      + '<div class="rs-cell"><span class="k">持仓权利金（还压着）</span><b>' + money(p.holding) + '</b></div>'
      + '<div class="rs-cell"><span class="k">平仓亏损（已亏掉）</span><b' + (Number(p.loss || 0) > 0 ? ' class="neg"' : '') + '>'
      + money(p.loss) + '</b></div>'
      + '</div>'
      + '<div class="tip" style="margin-top:6px">口径：当前剩余风险 = 持仓权利金 − 已平仓权利金 + 平仓亏损金额'
      + '（正数=仍有风险；0 或负数=已无风险）</div>';
  },

  /* v53.6: 期权卖方 —— 占用保证金 + 占权益
     数据来自开仓记录上的 margin_per_lot（手填的每手保证金）与 open_equity（开仓时权益）
     ⚠ 保证金按「当前剩余手数」乘，平掉一部分后自动变小；全平了就不显示
     老记录没这两个字段 → 整块不显示（不猜） */
  renderSellMargin(d){
    const box = $('tdSellerMargin');
    if (!box) return;
    if (this.mode !== 'seller' || !d || !d.holdings || !d.holdings.length){ box.innerHTML = ''; return; }
    const list = d.holdings.filter(h => (h.margin_per_lot || 0) > 0 && (h.qty || 0) > 0);
    if (!list.length){ box.innerHTML = ''; return; }

    const money = v => '¥' + Number(v || 0).toLocaleString('en-US', {maximumFractionDigits: 0});
    const total = list.reduce((a, h) => a + Number(h.margin_per_lot) * Number(h.qty), 0);
    const qty = list.reduce((a, h) => a + Number(h.qty), 0);
    // 分母：开仓时权益（多条取最大的那条，同一批开仓基本一致）
    const eq = list.reduce((a, h) => Math.max(a, Number(h.open_equity) || 0), 0);
    const pct = eq > 0 ? (total / eq * 100) : 0;
    const over = eq > 0 && pct > 50;

    const perLot = list.length === 1
      ? money(list[0].margin_per_lot)
      : (money(list[0].margin_per_lot) + ' 起');

    box.innerHTML = '<div class="risk-strip">'
      + '<div class="rs-main"><span class="k">占用保证金</span>'
      + '<b class="v' + (over ? ' warn' : '') + '">' + money(total) + '</b>'
      + '<span class="sub">' + qty + ' 手 · 每手 ' + perLot + '</span></div>'
      + '<div class="rs-cell"><span class="k">占开仓时权益</span><b'
      + (over ? ' style="color:#ffb450"' : '') + '>'
      + (eq > 0 ? pct.toFixed(1) + '%' : '—') + '</b></div>'
      + '<div class="rs-cell"><span class="k">开仓时权益</span><b>'
      + (eq > 0 ? money(eq) : '未记录') + '</b></div>'
      + '<div class="rs-cell"><span class="k">每手保证金</span><b>' + perLot + '</b></div>'
      + '</div>';
    if (over){
      box.innerHTML += '<div class="tip" style="margin-top:6px;color:#ffb450">⚠ 占用保证金已超过权益的 50%（'
        + pct.toFixed(0) + '%）—— 卖方是收租不是扛单，留足保证金比多开几手重要。</div>';
    } else if (eq <= 0){
      box.innerHTML += '<div class="tip" style="margin-top:6px">这条记录没存开仓时权益，算不出占比（重新开仓即可记上）。</div>';
    }
  },

  /* v53.3: 期权卖方 —— 止盈 / 止损价位
     从「当前持仓」表里拿出来, 用和计算器完全一样的 `🎯 标题 + 两张并排大卡` 呈现:
       止盈卡(红) / 止损卡(绿), 价格大字 + 到价金额
     多合约时按合约各给一组（每组标题栏右侧写 合约 · 手数 · 权利金）
     ⚠ tp_price / sl_price 是开仓时按「权利金报价」算好存下来的, 老记录没有就不显示 */
  renderSellTargets(d){
    const box = $('tdSellTargets');
    if (!box) return;
    if (this.mode !== 'seller' || !d || !d.holdings || !d.holdings.length){ box.innerHTML = ''; return; }
    const list = d.holdings.filter(h => h.tp_price != null || h.sl_price != null);
    if (!list.length){ box.innerHTML = ''; return; }

    const money = v => '¥' + Math.abs(Number(v || 0)).toLocaleString('en-US', {maximumFractionDigits: 2});
    const num = v => Number(v || 0).toLocaleString('en-US', {maximumFractionDigits: 4});
    // 单位: 从合约代码开头的字母找品种（rb2611C3600 → rb → 元/吨）
    const unitOf = code => {
      const m = String(code || '').match(/^([a-zA-Z]+)/);
      const c = m ? CONTRACTS.find(x => x.code.toLowerCase() === m[1].toLowerCase()) : null;
      return (c && c.unit) ? String(c.unit).split('/')[0] : '';
    };
    const pctTxt = (target, base, up) => {
      if (target == null || !base) return '';
      const r = up ? (target / base - 1) * 100 : (1 - target / base) * 100;
      const v = Math.round(r);
      return (Number.isFinite(v) && v > 0) ? v : '';
    };

    box.innerHTML = list.map(h => {
      const base = Number(h.open_price) || 0;
      const u0 = unitOf(h.contract);
      const uTxt = u0 ? ('元/' + u0) : '元';
      // 到价能赚/会亏: 权利金与报价成正比 → (差价 ÷ 原报价) × 持仓权利金
      const tpAmt = (h.tp_price == null || !base) ? null : h.premium * (base - Number(h.tp_price)) / base;
      const slAmt = (h.sl_price == null || !base) ? null : h.premium * (Number(h.sl_price) - base) / base;
      // v53.4: 有存下来的比例就直接用（计算器选 67% 存 67%），老记录才按价格反推
      const tpPct = (h.tp_pct != null) ? Math.round(h.tp_pct) : pctTxt(h.tp_price, base, false);
      const slPct = (h.sl_pct != null) ? Math.round(h.sl_pct) : pctTxt(h.sl_price, base, true);
      const who = escHtml(h.contract) + ' · ' + h.qty + ' 手';

      const card = (cls, kTitle, price, pct, note, amt, sign) => {
        if (price == null){
          return '<div class="st-card ' + cls + '">'
            + '<span class="st-k">' + kTitle + '</span>'
            + '<span class="st-line"><b class="st-px" style="opacity:.45">—</b></span>'
            + '<span class="st-note">这条持仓没存过' + kTitle.slice(0, 2) + '价（老记录，重开一次即可记上）</span>'
            + '</div>';
        }
        return '<div class="st-card ' + cls + '">'
          + '<span class="st-k">' + kTitle + (pct ? '（权利金' + (sign > 0 ? '涨' : '跌') + ' ' + pct + '%）' : '') + '</span>'
          + '<span class="st-line"><b class="st-px">' + num(price) + '</b>'
          + '<span class="st-u">' + uTxt + '</span></span>'
          + '<span class="st-note">' + note + ' <b>' + (amt == null ? '—' : money(amt)) + '</b>'
          + '<span style="opacity:.7">（' + h.qty + ' 手）</span></span>'
          + '</div>';
      };

      return '<div class="dt-head">'
        + '<span class="dt-ico">🎯</span>'
        + '<span class="dt-title">止盈 / 止损价位<small>' + who + ' · 开仓 ¥' + num(h.open_price) + ' ' + uTxt + '</small></span>'
        + '<span class="dt-sum">权利金 <b>' + money(h.premium) + '</b></span>'
        + '</div>'
        + '<div class="sell-target-grid">'
        + card('tp', '止盈价', h.tp_price, tpPct, '到价平仓可赚', tpAmt, -1)
        + card('sl', '止损价', h.sl_price, slPct, '到价平仓会亏', slAmt, 1)
        + '</div>';
    }).join('<div style="height:14px"></div>')
      + '<div class="tip" style="margin-top:8px">价格按<b>权利金报价</b>算，取开仓时存下的值（之后改止盈/止损比例要重新开仓）；'
      + '金额按当前剩余手数估算。</div>';
  },

  renderOptTargets(d){
    const box = $('tdTpTargets');
    if (!box) return;
    const gs = d && d.tp_targets;
    if (!this.isOptBuyer() || !gs || !gs.length){ box.innerHTML = ''; return; }
    const money = v => '¥ ' + Number(v || 0).toLocaleString('en-US',{maximumFractionDigits:2});
    // 从合约代码开头的字母解析品种 → 取单位(元/吨、元/克…), 与计算器同一口径
    const unitOf = code => {
      const m = String(code || '').match(/^([a-zA-Z]+)/);
      const c = m ? CONTRACTS.find(x => x.code.toLowerCase() === m[1].toLowerCase()) : null;
      return (c && c.unit) ? String(c.unit).split('/')[0] : '';
    };
    const costAll = gs.reduce((s, g) => s + (g.cost || 0), 0);
    const qtyAll = gs.reduce((s, g) => s + (g.qty || 0), 0);
    const u0 = unitOf(gs[0].contract);
    const rows = gs.map(g => {
      const u = unitOf(g.contract);
      const uTxt = u ? ('（元/' + u + '）') : '';
      const cpCls = (g.call_put === 'P') ? 'cp-put' : 'cp-call';
      const cpTxt = (g.call_put === 'P') ? '看跌 put' : '看涨 call';
      return '<tr class="tp-sep"><td colspan="5">' + escHtml(g.contract) + ' · ' + cpTxt
        + ' · ' + g.qty + ' 手 · 当前 ¥' + fmt(g.price) + uTxt + '（每手 ' + money(g.premium_per_lot) + '）</td></tr>'
        + g.targets.map(x =>
            '<tr><td class="dt-n"><b>' + x.n + '×</b></td>'
            + '<td class="big ' + cpCls + '"><span class="dt-px">¥' + fmt(x.price_unit) + '</span>'
            + '<span class="dt-mult">' + x.n + '×</span></td>'
            + '<td>' + money(x.premium_per_lot) + '</td>'
            + '<td class="gold">' + money(x.value) + '</td>'
            + '<td class="' + (x.profit >= 0 ? 'pos' : 'neg') + '">'
            + (x.profit >= 0 ? '+' : '−') + money(Math.abs(x.profit)) + '</td></tr>'
          ).join('');
    }).join('');
    box.innerHTML =
      '<div class="dt-head">'
      + '<span class="dt-ico">🎯</span>'
      + '<span class="dt-title">期权止盈目标价位<small>期权价格涨到 '
      + (d.tp_multiples || [2, 3, 4, 6]).join(' / ')
      + ' 倍（＝当前期权价格 × N）时的价位与持仓价值</small></span>'
      + '<span class="dt-sum">权利金成本 <b>' + money(costAll) + '</b> · ' + qtyAll + ' 手</span></div>'
      + '<table class="dual-target-tbl"><thead><tr>'
      + '<th>目标</th><th class="' + (gs[0].call_put === 'P' ? 'cp-put' : 'cp-call') + '">期权价格目标'
      + (u0 ? '（元/' + u0 + '）' : '') + '</th>'
      + '<th>每手权利金</th><th>合计价值</th><th>浮盈</th></tr></thead><tbody>' + rows + '</tbody></table>'
      + '<div class="tip">按<b>当前剩余持仓</b>的期权价格现算（每手权利金 = 期权价格 × 合约乘数）；'
      + '合约换月 / 新开合约后，这里会自动跟着新合约的价格走。目标价位可直接照着盘面挂单。</div>';
  },

  /* 期货: 详情顶部展示来自开仓计算器的测算结果(取最早一条带快照的开仓记录) */
  renderCalcCard(d){
    const box = $('tdCalcCard');
    if (!box) return;
    if (!this.isFut()){ box.innerHTML = ''; return; }
    const opens = (d.operations || []).filter(o => o.op_type === 'open')
      .sort((a, b) => String(a.open_date || '').localeCompare(String(b.open_date || '')));
    const src = opens.find(o => o.calc_json) || null;
    let c = null;
    if (src){ try { c = JSON.parse(src.calc_json); } catch(e){ c = null; } }
    if (!c){
      box.innerHTML = '<div class="tip" style="margin:0">暂无测算结果 — 在开仓计算器（期货模式）测算后点「📥 加入记录」，或编辑开仓记录补上。</div>';
      return;
    }
    const money = v => v == null ? '—' : ('¥ ' + Number(v).toLocaleString('en-US',{maximumFractionDigits:2}));
    /* 阶梯止盈改成与开仓计算器一致的独立方块, 见 ladderBlockHtml() */
    /* 测算明细与计算器同款两列网格(.details.grid2 + .dcell): 标签在上数值在下, 长标签挪 title(v50.43) */
    box.innerHTML =
      '<div class="ratio-strip" style="margin-bottom:8px"><span class="l">开仓测算结果'
      + '<span class="dim">（开仓计算器 · ' + escHtml(c.name || c.code || '')
      + ' ' + (c.dir === 'short' ? '空头' : '多头') + '）</span></span></div>'
      + '<div class="details grid2" style="margin-top:0">'
      + '<div class="dcell"><span class="k">开仓额度（预算）</span><span class="v money">' + money(c.budget) + '</span></div>'
      + '<div class="dcell"><span class="k" title="对应风险金额 = 权益 × ' + escHtml(String(c.riskPct)) + '%">风险金额（权益 × ' + escHtml(String(c.riskPct)) + '%）</span><span class="v money good">' + money(c.budget) + '</span></div>'
      + '<div class="dcell"><span class="k">开仓手数</span><span class="v">' + (c.lots != null ? c.lots + ' 手' : '—') + '</span></div>'
      + '<div class="dcell"><span class="k">初次开仓盈亏比</span><span class="v">' + (c.pl_ratio != null ? Number(c.pl_ratio).toFixed(2) : '—') + '</span></div>'
      + '<div class="dcell"><span class="k">每手风险金额</span><span class="v money good">' + money(c.per_lot_risk) + '</span></div>'
      + '<div class="dcell"><span class="k" title="实际最大风险金额 = 每手风险 × 手数">实际最大风险金额</span><span class="v money good">' + money(c.risk_used) + '</span></div>'
      + '</div>'
      + this.ladderBlockHtml(c);
  },

  /* 阶梯止盈方块: 与「开仓计算器 · 期货模式」同一套 markup + CSS, 两处长相完全一致 */
  ladderBlockHtml(c){
    const dirLong = c.dir !== 'short';
    const grid = (c.ladder && c.ladder.length)
      ? c.ladder.map(s => {
          const cls = dirLong ? 'long' : 'short';
          const arrow = dirLong ? '↗' : '↘';
          const profit = s.per_lot_profit != null
            ? Number(s.per_lot_profit) : Number(c.per_lot_risk || 0) * Number(s.r);
          return '<div class="rung" title="分批止盈：每达一档平一部分，剩余仓位目标移到下一档">'
            + '<div class="rt"><b>' + s.r + 'R</b><span class="ad">' + arrow + '</span></div>'
            + '<div class="rq ' + cls + '">' + fmtTrim(s.price) + '</div>'
            + '<div class="rp">每手浮盈 <b>' + fmtMoney(profit) + '</b></div>'
            + '</div>';
        }).join('')
      : '<div class="plans-empty">暂无阶梯止盈数据</div>';
    return '<div class="ladder-block" style="margin-top:12px">'
      + '<div class="ladder-hd">'
      + '<span class="lb">🪜 阶梯止盈参考<span class="ladder-sub">'
      + (dirLong ? '（多头 · 逐级上移）' : '（空头 · 逐级下移）') + '</span></span>'
      + '<span class="ladder-note">1R = 止损价差'
      + (c.entry != null ? ' · 开仓 ' + fmtTrim(c.entry) : '') + '</span>'
      + '</div>'
      + '<div class="ladder-grid">' + grid + '</div>'
      + '</div>';
  },

  /* ---- 复盘笔记(两个模式各记各的, 按「标的 + 批次」归属) ---- */
  async loadReviews(){
    const u = (this.detail && this.detail.underlying) || '';
    if (!u){ this.reviews = []; this.renderReviews(); return; }
    // ⚠ v50.52: 必须带 batch —— 复盘跟着「这条记录」走, 只按品种查会让同品种多条记录看到同一份复盘
    // ⚠ v50.57: mode 跟着当前模式走, 期货/期权互不可见(期权也支持复盘了)
    const b = (this.detail && this.detail.batch) || '';
    try {
      const r = await fetchT('/api/trades/reviews?' + this.modeQ() + '&underlying=' + encodeURIComponent(u)
        + '&batch=' + encodeURIComponent(b));
      const d = await r.json();
      this.reviews = d.ok ? (d.reviews || []) : [];
    } catch (e) { this.reviews = []; }
    this.renderReviews();
  },
  renderReviews(){
    const box = $('reviewList');
    if (!box) return;
    const list = this.reviews || [];
    if ($('rvHint')) $('rvHint').textContent = list.length ? ('共 ' + list.length + ' 条 · 按时间倒序') : '';
    if (!list.length){
      box.innerHTML = '<div class="tip">暂无复盘笔记，点右上角「新建复盘」记录一条</div>';
      return;
    }
    box.innerHTML = list.map(x =>
      '<div class="review-item"><div class="rv-t"><span>🕘 '
      + escHtml(String(x.review_at || '').replace('T', ' ').slice(0, 16)) + '</span>'
      + '<span class="rv-acts">'
      + '<button class="btn xs ghost" data-rvedit="' + x.id + '" title="修改这条复盘">✎ 修改</button>'
      + '<button class="btn xs ghost rv-del" data-rvdel="' + x.id + '">删除</button>'
      + '</span></div>'
      + '<div class="rv-c">' + escHtml(x.content) + '</div></div>').join('');
    box.querySelectorAll('[data-rvdel]').forEach(b =>
      b.addEventListener('click', () => this.deleteReview(+b.dataset.rvdel)));
    box.querySelectorAll('[data-rvedit]').forEach(b =>
      b.addEventListener('click', () => {
        const rec = (this.reviews || []).find(x => String(x.id) === String(b.dataset.rvedit));
        if (rec) this.openReviewModal(rec);
      }));
  },
  openReviewModal(rec){
    const bg = $('reviewModalBg'); if (!bg) return;
    const isEdit = !!(rec && rec.id);
    const n = new Date();
    const p = v => String(v).padStart(2, '0');
    const nowLocal = n.getFullYear() + '-' + p(n.getMonth() + 1) + '-' + p(n.getDate())
      + 'T' + p(n.getHours()) + ':' + p(n.getMinutes());
    bg.dataset.editing = isEdit ? String(rec.id) : '';
    $('rvTitle').textContent = isEdit ? '修改复盘' : '新建复盘';
    // 新建: 默认当前时间; 修改: 回填原时间与原内容
    $('rvAt').value = isEdit ? String(rec.review_at || '').replace(' ', 'T').slice(0, 16) : nowLocal;
    if (!$('rvAt').value) $('rvAt').value = nowLocal;
    $('rvContent').value = isEdit ? (rec.content || '') : '';
    $('rvError').textContent = '';
    bg.classList.remove('hidden');
    setTimeout(() => $('rvContent').focus(), 30);
  },
  closeReviewModal(){ const bg = $('reviewModalBg'); if (bg) bg.classList.add('hidden'); },
  async submitReview(){
    const errBox = $('rvError');
    const content = $('rvContent').value.trim();
    if (!content){ errBox.textContent = '复盘内容不能为空'; return; }
    const editing = $('reviewModalBg').dataset.editing;
    const payload = {
      mode: this.mode,   // v50.57: 跟着当前模式 —— 期货/期权复盘互不可见
      underlying: (this.detail && this.detail.underlying) || '',
      batch: (this.detail && this.detail.batch) || '',   // v50.52: 复盘跟着当前这条记录走
      review_at: $('rvAt').value || '',
      content: content,
    };
    if (editing) payload.id = +editing;   // 带 id = 修改已有那条
    try {
      const r = await fetchT('/api/trades/review/upsert', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify(payload)});
      const d = await r.json();
      if (!d.ok){ errBox.textContent = d.error || '保存失败'; return; }
      this.closeReviewModal();
      this.loadReviews();
    } catch (e) { errBox.textContent = '保存失败: ' + e; }
  },
  async deleteReview(id){
    if (!confirm('删除这条复盘笔记?')) return;
    try {
      await fetchT('/api/trades/review/delete', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({id})});
    } catch (e) {}
    this.loadReviews();
  },

  renderDetail(){
    const d = this.detail;
    if (!d) return;
    document.querySelector('.trades-layout').classList.add('has-detail');
    $('tradeDetailPanel').classList.remove('hidden');
    const _dM = (this.mode === 'dual') ? this.monthFromContracts(d.holdings) : '';
    // v55.0: 模拟盘的详情标题前面加醒目标记, 免得和实盘混淆
    const _simTag = (this.mode === 'options_sim') ? '【模拟盘】' : '';
    $('tdTitle').textContent = _simTag + this.underlyingText(d.underlying) + (_dM ? ' ' + _dM : '') + ' 详情';
    if ($('tdTitle')) $('tdTitle').style.color = (this.mode === 'options_sim') ? '#f0a63c' : '';
    // v51.05: 双买详情页标题旁也挂「已开 N 天」(与主表同一口径; 全平则不显示)
    {
      const _ageEl = $('tdAge');
      if (_ageEl){
        const _ai = (this.mode === 'dual' && d.close_status !== '已平仓') ? this.dualAgeInfo(d.open_date) : null;
        if (_ai){
          _ageEl.textContent = '已开 ' + _ai.days + ' 天';
          _ageEl.title = _ai.tip;
          _ageEl.className = 'age' + (_ai.old ? ' age-old' : '');
        } else {
          _ageEl.textContent = '';
          _ageEl.className = 'age hidden';
          _ageEl.removeAttribute('title');
        }
      }
    }
    // 顶部 meta: 方向/开仓时间/是否平仓/平仓盈亏/平仓时间
    // ⚠ v50.51: 全部用本批次自己的数据(d.*), 不再去主表 groups 里按 underlying 找 ——
    //   同品种有多条记录(不同批次)时会捞到别条的平仓盈亏/状态, 看起来像「没平过却有收益」
    const dirTxt = this.dirTxt(d.direction);
    const pnl = d.total_pnl || 0;
    const pnlStr = pnl ? (pnl > 0 ? '+CN¥' : (pnl < 0 ? '-CN¥' : 'CN¥')) + Math.abs(pnl).toLocaleString('en-US',{maximumFractionDigits:2}) : '—';
    // v51.13: 最上方补一个「合约乘数」徽章(期权 = 报价 × 乘数 = 每手权利金)
    const multChip = '<span class="tag" style="background:rgba(167,139,250,.18);color:#b39dff"'
      + ' title="合约乘数：期权价格 × 乘数 = 每手权利金；期货 = 每手多少' + escHtml(String(d.unit || '').split('/')[0] || '单位') + '">'
      + '乘数 ×' + escHtml(String(d.mult != null ? d.mult : 1)) + '</span>&nbsp;';
    $('tdMeta').innerHTML = multChip + `
      <span class="tag ${d.direction==='buy'?'buy':(d.direction==='sell'?'sell':'')}">${dirTxt}</span>
      &nbsp;开仓时间 <b>${this.fmtDate(d.open_date)}</b>
      &nbsp;状态 <span class="tag ${d.close_status==='已平仓'?'closed':(d.close_status==='部分平仓'?'partial':'unclosed')}">${escHtml(d.close_status||'—')}</span>
      &nbsp;平仓盈亏 <b class="${pnl>0?'pos':(pnl<0?'neg':'')}">${pnlStr}</b>
      &nbsp;平仓时间 <b>${this.fmtDate(d.last_close_date)}</b>`
      + this.feeMetaExtra(d)
      + (this.isFut() ? this.futMetaExtra(d) : '')
      + this.ivMetaExtra(d)
      + this.openStateMetaExtra(d);   // v51.07: 移动止损触发后开仓的标记

    // 持仓汇总
    const hb = $('tdHoldings');
    if (!d.holdings.length){
      hb.innerHTML = '<tr><td colspan="' + (this.isFut() ? 6 : 8) + '" style="text-align:center;padding:14px;color:var(--sub)">当前无持仓(全部已平仓)</td></tr>';
    } else {
      hb.innerHTML = d.holdings.map(h => `<tr>
        <td>${escHtml(this.underlyingText(h.underlying || d.underlying))}</td>
        <td><b class="copyc" data-copy="${escHtml(h.contract)}" title="点击复制合约代码">${escHtml(h.contract)}</b></td>
        <td class="opt-only"><span class="tag ${h.call_put==='P'?'short':(h.call_put==='C'?'long':'')}">${h.call_put==='P'?'看跌':(h.call_put==='C'?'看涨':'—')}</span></td>
        <td><span class="tag ${h.direction==='buy'?'buy':'sell'}">${this.dirTxt(h.direction)}</span></td>
        <td>${h.open_price.toLocaleString('en-US',{maximumFractionDigits:4})}</td>
        <td>${h.qty}</td>
        <td>${h.premium.toLocaleString('en-US',{maximumFractionDigits:2})}</td>
        <td class="opt-only"><span class="dte" data-codes="${escHtml(h.contract)}"></span></td>
      </tr>`).join('');
      this.paintDte();
    }
    // 合约筛选下拉: 选项 = 该标的下全部合约(按归一化后去重, 避免 br2610C15800 / br2610c15800 出现两行)
    const _seen = {};
    const contracts = [];
    d.operations.forEach(o => {
      const n = this.normalizeContract(o.contract);
      const k = n.toUpperCase();
      if (!_seen[k]){ _seen[k] = 1; contracts.push(n); }
    });
    const selF = $('tdContractFilter');
    const prevSel = selF.value;
    selF.innerHTML = '<option value="">全部合约</option>' + contracts.map(c =>
      `<option value="${escHtml(c)}">${escHtml(c)}</option>`).join('');
    if (contracts.indexOf(prevSel) >= 0) selF.value = prevSel;
    this.contractFilter = selF.value;
    this.renderOps();
    this.renderCalcCard(d);        // 期货: 顶部测算结果卡
    this.renderDualTargets(d);     // v50.63: 双买: 持仓汇总上方的止盈价测算
    this.renderOptTargets(d);      // v50.85: 期权买方: 持仓汇总上方的止盈目标价位
    this.renderSellMargin(d);      // v53.6: 期权卖方: 占用保证金 / 占权益
    this.renderSellTargets(d);     // v53.3: 期权卖方: 止盈/止损价位(两张并排大卡)
    this.renderRiskStrip(d);       // v51.11: 期权买方: 当前剩余风险 = 已平仓权利金 − 持仓权利金
    this.loadReviews();            // 底部复盘笔记(两个模式都有)
  },

  /* v51.04/v51.05: 双买「已开 N 天」的天数口径 —— 开仓日到今天(自然日), 主表与详情页共用
     返回 {days, old(>30 天), tip}; 日期空/解析不了 → null */
  dualAgeInfo(openDate){
    const s = String(openDate || '').slice(0, 10);
    if (!s) return null;
    const t0 = new Date(s + 'T00:00:00');
    if (isNaN(t0.getTime())) return null;
    const now = new Date(); now.setHours(0, 0, 0, 0);
    const days = Math.round((now.getTime() - t0.getTime()) / 86400000);
    if (!isFinite(days) || days < 0) return null;
    return {days: days, old: days > 30, tip: '开仓 ' + s + ' · 已持有 ' + days + ' 天'};
  },

  /* v51.02: 期权「剩余到期天数」—— 列表/详情里所有 .dte[data-codes] 占位一次性补齐
     到期日由后端按交易所规则推算(option_expiry); 前端只负责取数、挑最近的一条、配色 */
  async paintDte(){
    const els = Array.from(document.querySelectorAll('.dte[data-codes]'));
    if (!els.length) return;
    const need = [];
    els.forEach(el => String(el.dataset.codes || '').split(',').forEach(c => {
      const k = c.trim().toUpperCase();
      if (k && !(k in this._dte) && need.indexOf(k) < 0) need.push(k);
    }));
    if (need.length){
      try{
        const r = await fetchT('/api/options/expiry?codes=' + encodeURIComponent(need.join(',')));
        const d = await r.json();
        if (d && d.ok){
          Object.keys(d.items || {}).forEach(k => { this._dte[String(k).toUpperCase()] = d.items[k]; });
          need.forEach(k => { if (!(k in this._dte)) this._dte[k] = { expiry: null, dte: null }; });
        }
      }catch(e){ /* 取不到就留空, 不影响其它渲染 */ }
    }
    document.querySelectorAll('.dte[data-codes]').forEach(el => {
      const codes = String(el.dataset.codes || '').split(',')
        .map(s => s.trim().toUpperCase()).filter(Boolean);
      let best = null;
      codes.forEach(c => {
        const it = this._dte[c];
        if (it && it.expiry && it.dte != null && (!best || it.dte < best.dte)) best = it;
      });
      if (!best){ el.textContent = ''; el.className = 'dte'; el.removeAttribute('title'); return; }
      const dd = best.dte;
      el.textContent = dd < 0 ? '已到期' : ('剩 ' + dd + ' 天');
      el.title = '持仓里最近到期的合约 ' + (best.contract || '') + ' · 到期日 ' + best.expiry
        + (dd < 0 ? '（已过 ' + (-dd) + ' 天）' : '（还有 ' + dd + ' 个自然日）');
      el.className = 'dte' + (dd < 0 ? ' dte-dead' : (dd <= 20 ? ' dte-warn' : ''));
    });
  },

  /* v50.79: 把一段文字写进剪贴板 —— 优先异步 Clipboard API(127.0.0.1 属安全上下文),
     不可用/被拒时退回隐藏 textarea + execCommand(老内核 / http 场景兜底) */
  async copyText(txt){
    const s = String(txt == null ? '' : txt).trim();
    if (!s) return false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText){
        await navigator.clipboard.writeText(s);
        return true;
      }
    } catch (e) { /* 落到下面的兜底 */ }
    try {
      const ta = document.createElement('textarea');
      ta.value = s;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.top = '-1000px';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      try {
        ta.select();
        ta.setSelectionRange(0, s.length);
        return !!document.execCommand('copy');
      } finally {
        // v50.80: 必须 finally —— execCommand/select 抛异常时也要把这个临时节点收掉,
        //   否则每失败一次就在 body 里剩一个隐藏 textarea
        if (ta.parentNode) ta.parentNode.removeChild(ta);
      }
    } catch (e) { return false; }
  },

  renderOps(){
    const d = this.detail;
    if (!d) return;
    const ob = $('tdOps');
    const _f = this.contractFilter ? this.contractFilter.toUpperCase() : '';
    const ops = _f
      ? d.operations.filter(o => this.normalizeContract(o.contract).toUpperCase() === _f)
      : d.operations;
    if (!ops.length){
      ob.innerHTML = '<tr><td colspan="' + (this.isFut() ? 12 : 15) + '" style="text-align:center;padding:14px;color:var(--sub)">' +
        (d.operations.length ? '该合约无操作记录' : '暂无操作记录') + '</td></tr>';
      return;
    }
    ob.innerHTML = ops.map(o => {
      const isOpen = o.op_type === 'open';
      const dt = isOpen ? o.open_date : o.close_date;
      const price = isOpen ? o.open_price : o.close_price;
      // 计算该合约当前持仓状态(为该行提供 "状态" 字段)
      const st = this._rowStatus(o, d);
      const pnlCls = (o.pnl||0) > 0 ? 'pos' : ((o.pnl||0) < 0 ? 'neg' : '');
      const opTag = isOpen ? 'open' : 'close';
      const opTxt = isOpen ? '开仓' : '平仓';
      // 权利金: 开仓显示金额, 平仓填 "/"(平仓不产生新权利金); 数量: 平仓显示 close_qty
      const premiumTxt = isOpen ? o.premium.toLocaleString('en-US',{maximumFractionDigits:2}) : '/';
      const qtyTxt = isOpen ? o.qty : (o.close_qty != null ? o.close_qty : o.qty);
      // v50.70: 该笔的手续费(手续费口径为「不计算」时后端返回 0 → 显示 —)
      //   ⚠ 费率表里没收录这个品种(如燃料油期权)时显示「—」而不是「¥0」, 免得误以为免手续费
      const feeUnknown = !!o.fee_unknown;
      const feeTxt = feeUnknown ? '—'
        : ((o.fee > 0) ? 'CN¥' + o.fee.toLocaleString('en-US',{maximumFractionDigits:2}) : '—');
      return `<tr class="row-${opTag}">
        <td><b class="copyc" data-copy="${escHtml(o.contract)}" title="点击复制合约代码">${escHtml(o.contract)}</b></td>
        <td>${this.fmtDateTime(dt, isOpen ? o.open_time : o.close_time)}</td>
        <td><span class="tag ${opTag}">${opTxt}</span></td>
        <td class="opt-only">${fmtDelta4(o.open_delta) || '—'}</td>
        <td class="opt-only"><span class="tag ${o.call_put==='P'?'short':(o.call_put==='C'?'long':'')}">${o.call_put==='P'?'看跌':(o.call_put==='C'?'看涨':'—')}</span></td>
        <td><span class="tag ${o.direction==='buy'?'buy':'sell'}">${this.dirTxt(o.direction)}</span></td>
        <td>${qtyTxt}</td>
        <td>${(price||0).toLocaleString('en-US',{maximumFractionDigits:4})}</td>
        <td>${premiumTxt}</td>
        <td class="${pnlCls}">${o.pnl!=null ? (o.pnl>0?'+CN¥':(o.pnl<0?'-CN¥':'CN¥'))+Math.abs(o.pnl).toLocaleString('en-US',{maximumFractionDigits:2}) : '—'}</td>
        <td class="op-reason">${(!isOpen && o.close_reason) ? '<span class="tag rsn">' + escHtml(o.close_reason) + '</span>' : '—'}</td>
        <td class="op-fee"${o.fee > 0 ? ' title="' + (isOpen ? '开仓' : ((o.fee_is_today ? '平今' : '平昨') + (o.fee_today_manual ? ' · 手选' : ''))) + '手续费"' : ''}${feeUnknown ? ' title="手续费费率表里没有收录这个品种的期权费率，需要的话补进 FEE_TABLE"' : ''}>${feeTxt}</td>
        <td><span class="tag ${st.cls}">${st.txt}</span></td>
        <td class="op-note"><span class="op-note-txt"${o.note ? ' title="' + escHtml(o.note) + '"' : ''}>${o.note ? escHtml(o.note) : '—'}</span></td>
        <td class="row-actions">
          <button class="iconbtn" data-edit="${o.id}" title="修改">✎</button>
          <button class="iconbtn" data-del="${o.id}" title="删除">🗑</button>
        </td>
      </tr>`;
    }).join('');
    ob.querySelectorAll('[data-edit]').forEach(b => b.addEventListener('click', () => {
      const op = d.operations.find(x => x.id === +b.dataset.edit);
      if (op) this.openEditModal(op.op_type, op);
    }));
    ob.querySelectorAll('[data-del]').forEach(b => b.addEventListener('click', () => this.deleteOp(+b.dataset.del)));
  },

  _rowStatus(op, detail){
    // 统计该合约 open qty - close qty (FIFO): 当前剩余数量
    const ops = detail.operations;
    let opened = 0, closed = 0;
    for (const x of ops){
      if (x.contract !== op.contract) continue;
      if (x.op_type === 'open') opened += x.qty;
      else closed += (x.close_qty||0);
    }
    if (op.op_type === 'open'){
      // 此 open 自身被后续 close 平掉的数量
      let closedAfter = 0;
      let seen = false;
      for (const x of ops){
        if (x === op){ seen = true; continue; }
        if (!seen) continue;
        if (x.contract !== op.contract) continue;
        if (x.op_type === 'close') closedAfter += (x.close_qty||0);
      }
      const left = op.qty - closedAfter;
      if (left <= 0) return { cls: 'closed', txt: '已平仓' };
      if (closedAfter > 0) return { cls: 'partial', txt: '部分平仓' };
      return { cls: 'unclosed', txt: '未平仓' };
    } else {
      // close 行: 显示此 close 是否为"全平"该 open
      return { cls: 'close', txt: '平仓' };
    }
  },

  closeDetail(){
    this.detail = null;
    $('tradeDetailPanel').classList.add('hidden');
    document.querySelector('.trades-layout').classList.remove('has-detail');
  },

  renderPool(){
    const box = $('poolArea');
    if (!this.pool.length){
      box.innerHTML = '<div class="tip">暂无监控池快照，点「➕ 新建监控池快照」记录当前品种</div>';
      $('btnPoolHistory').hidden = true;
      return;
    }
    $('btnPoolHistory').hidden = false;
    // 最新快照展开, 历史快照折叠(可点击展开)
    box.innerHTML = this.pool.map((s, idx) => {
      const collapsed = idx > 0 && !this.poolCollapsed[s.snapshot_date];
      const content = collapsed ? '' : `<div class="pool-content">${
        s.contracts.map(c => `<span class="pool-chip">${escHtml(c)}</span>`).join('')
      }</div>`;
      const head = `<div class="pool-title${collapsed?' collapsed':''}" data-date="${escHtml(s.snapshot_date)}" data-id="${s.id}">
        <span class="arrow">▼</span>
        <span>${escHtml(s.snapshot_date)} 更新</span>
        <span class="row-actions" style="margin-left:auto">
          <button class="iconbtn" data-edit-pool="${s.id}" data-date="${escHtml(s.snapshot_date)}" data-cs='${escHtml(JSON.stringify(s.contracts))}' title="修改">✎</button>
          <button class="iconbtn" data-del-pool="${s.id}" title="删除">🗑</button>
        </span>
      </div>`;
      return `<div class="pool-block">${head}${content}</div>`;
    }).join('');
    box.querySelectorAll('.pool-title').forEach(t => t.addEventListener('click', e => {
      const btn = e.target.closest('[data-edit-pool], [data-del-pool]');
      if (btn) {
        e.stopPropagation();
        if (btn.hasAttribute('data-edit-pool')) {
          this.openPoolModal({
            id: +btn.dataset.editPool,
            snapshot_date: btn.dataset.date,
            contracts: JSON.parse(btn.dataset.cs),
          });
        } else {
          this.deletePool(+btn.dataset.delPool);
        }
        return;
      }
      this.poolCollapsed[t.dataset.date] = !this.poolCollapsed[t.dataset.date];
      this.renderPool();
    }));
    this.updatePoolHistoryBtn();
  },

  // 「查看历史快照」一键展开/收起历史快照(最新快照始终展开)
  togglePoolHistory(){
    const historical = this.pool.slice(1);   // 最新一条是 idx=0 始终展开
    if (!historical.length) return;
    const allExpanded = historical.every(s => this.poolCollapsed[s.snapshot_date] === true);
    if (allExpanded){
      // 当前全部展开 → 收起
      historical.forEach(s => { this.poolCollapsed[s.snapshot_date] = false; });
    } else {
      // 当前有收起 → 全部展开
      historical.forEach(s => { this.poolCollapsed[s.snapshot_date] = true; });
    }
    this.renderPool();
  },

  // 按当前折叠状态更新按钮文字
  updatePoolHistoryBtn(){
    const historical = this.pool.slice(1);
    if (!historical.length){ $('btnPoolHistory').textContent = '📜 查看历史快照'; return; }
    const allExpanded = historical.every(s => this.poolCollapsed[s.snapshot_date] === true);
    $('btnPoolHistory').textContent = allExpanded ? '📜 收起历史快照' : '📜 查看历史快照';
  },

  /* 弹窗落到哪个批次(v50.49): 决定这条操作记录是「新建一条主页记录」还是「并入某条已有记录」
     - 编辑已有记录    → 用它自己的批次(改了不外逃)
     - 详情页发起      → 跟着当前详情批次(加仓/平仓应属于这条记录)
     - 主页新建开仓    → 期货模式生成全新批次(必须是独立一条); 期权模式沿用空批次(多条腿仍归并)
     ⚠ 之前主页也取 detail.batch, 而 detail 是上一次点开的那行、关闭也不清空
       → 主页新建同品种会被吞进那条旧记录, 表现为「没新建出去」 */
  _resolveBatch(preset, fromDetail, type){
    if (preset && preset.id) return (preset.batch != null ? preset.batch : '') || '';
    // 平仓永远属于「当前这条详情」——它平的就是详情里那笔持仓, 不可能属于新批次
    if (type === 'close') return (this.detail && this.detail.batch) || '';
    if (fromDetail) return (this.detail && this.detail.batch) || '';
    if (this.isFut()) return newBatch();
    return (preset && preset.batch) || '';
  },

  /* ---------- 期权双买 · 新建开仓弹窗(v50.62): 一次填两条腿, 权利金按开仓价自动算 ---------- */
  openNewDualModal(){
    const bg = $('dualModalBg');
    if (!bg) return;
    ['dmUnderlying','dmMonth','dmCallStrike','dmCallDelta','dmCallPrice','dmCallQty',
     'dmPutStrike','dmPutDelta','dmPutPrice','dmPutQty','dmIv','dmIvPct','dmNote']
      .forEach(id=>{ const el = $(id); if (el) el.value = ''; });
    $('dmOpenDate').value = new Date().toISOString().slice(0, 10);
    $('dmError').textContent = '';
    this.syncDualModalHint();
    bg.classList.remove('hidden');
    setTimeout(()=>{ const el = $('dmUnderlying'); if (el) el.focus(); }, 60);
  },
  closeDualModal(){ const bg = $('dualModalBg'); if (bg) bg.classList.add('hidden'); },
  /* 期权乘数按标的查表(与计算器同一口径) */
  dualModalMult(){
    const u = String(($('dmUnderlying') || {}).value || '').trim().toLowerCase();
    const m = u.match(/^([a-z]+)/);
    const code = m ? m[1] : u;
    const c = CONTRACTS.find(x => String(x.code).toLowerCase() === code);
    return (c && (c.opt_mult || c.mult)) || 1;
  },
  syncDualModalHint(){
    const box = $('dmHint');
    if (!box) return;
    const mult = this.dualModalMult();
    const num = id => parseFloat(($(id) || {}).value);
    const int = id => parseInt((($(id) || {}).value) || '0', 10) || 0;
    const money = v => '¥' + Number(v || 0).toLocaleString('en-US',{maximumFractionDigits:2});
    const cP = (num('dmCallPrice') > 0 ? num('dmCallPrice') : 0) * mult;
    const pP = (num('dmPutPrice')  > 0 ? num('dmPutPrice')  : 0) * mult;
    const qC = int('dmCallQty'), qP = int('dmPutQty');
    box.innerHTML = '期权乘数 <b>' + mult + '</b>　每手权利金 = 期权价格 × ' + mult
      + '　→　Call ' + money(cP) + ' × ' + qC + ' 手 + Put ' + money(pP) + ' × ' + qP + ' 手'
      + '　合计 <b>' + money(cP * qC + pP * qP) + '</b>（手数由你决定，软件不按 delta 配比）';
  },
  async submitDualModal(){
    const err = $('dmError');
    const u = String(($('dmUnderlying') || {}).value || '').trim();
    const month = String(($('dmMonth') || {}).value || '').replace(/\D/g, '');
    const date = $('dmOpenDate').value;
    const num = id => parseFloat($(id).value);
    const int = id => parseInt($(id).value || '0', 10) || 0;
    if (!u) return err.textContent = '请填写开仓标的（品种代码，如 lc）', false;
    if (!/^\d{3,4}$/.test(month)) return err.textContent = '请填写合约年月（3~4 位数字，如 2611）', false;
    if (!date) return err.textContent = '请填写开仓日期', false;
    if (!(num('dmCallStrike') > 0) || !(num('dmPutStrike') > 0)) return err.textContent = '请填写两腿的行权价', false;
    // delta: call 取正、put 自动取负(填正数也帮你加上 -)
    let cD = num('dmCallDelta'), pD = num('dmPutDelta');
    if (!isFinite(cD)) return err.textContent = '请填写 Call delta', false;
    if (!isFinite(pD)) return err.textContent = '请填写 Put delta', false;
    if (cD < 0){ cD = Math.abs(cD); $('dmCallDelta').value = fmtDelta4(cD); }
    if (pD > 0){ pD = -pD; $('dmPutDelta').value = fmtDelta4(pD); }
    if (Math.abs(cD) > 1 || Math.abs(pD) > 1) return err.textContent = 'delta 的绝对值不能大于 1', false;
    if (!(num('dmCallPrice') > 0) || !(num('dmPutPrice') > 0)) return err.textContent = '请填写两腿的期权价格', false;
    if (!(int('dmCallQty') > 0) || !(int('dmPutQty') > 0)) return err.textContent = '请填写两腿的手数（>0）', false;

    const mult = this.dualModalMult();
    const batch = newBatch();
    const iv = num('dmIv'), ivPct = num('dmIvPct');
    const ivOk = isFinite(iv) && iv > 0;
    const ivPctOk = isFinite(ivPct);
    const ivNote = ivOk ? (' · IV ' + fmtTrim(iv) + '%' + (ivPctOk ? '（百分位 ' + fmtTrim(ivPct) + '%）' : '')) : '';
    const legs = [
      { cp: 'C', strike: num('dmCallStrike'), delta: cD, price: num('dmCallPrice'), qty: int('dmCallQty') },
      { cp: 'P', strike: num('dmPutStrike'),  delta: pD, price: num('dmPutPrice'),  qty: int('dmPutQty')  },
    ];
    try {
      for (const l of legs){
        const contract = u + month + '-' + l.cp + '-' + fmtTrim(l.strike);
        const prem = l.price * mult;                       // 每手权利金 = 期权价格 × 乘数
        const r = await fetchT('/api/trades/upsert', {method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({
            mode: 'dual', underlying: u, contract: contract, batch: batch,
            op_type: 'open', direction: 'buy', call_put: l.cp, open_date: date,
            open_price: l.price,                            // v50.67: 存期权价格, 不乘乘数
            qty: l.qty, premium: prem * l.qty,
            open_delta: l.delta,
            iv: ivOk ? iv : null, iv_pct: ivPctOk ? ivPct : null,
            note: (($('dmNote').value || '').trim() || ('手动新建 · 双买 ' + u + month + ' 两腿' + ivNote)),
          })});
        const j = await r.json();
        if (!j.ok){ err.textContent = '保存失败：' + (j.error || '未知错误'); return false; }
      }
    } catch(e){ err.textContent = '保存失败：' + e; return false; }
    this.closeDualModal();
    this.setMode('dual');
    await this.refresh();
    await this.loadDetail(u, batch);
    return true;
  },

  /* ---------- 新建/编辑 开仓/平仓 弹框 (统一 modal) ---------- */
  openEditModal(type, preset){
    preset = preset || {};
    const bg = $('tradeModalBg');
    if (!bg) return;
    // 重置
    ['tmUnderlying','tmContract','tmOpenDate','tmCloseDate','tmOpenDelta',
     'tmOpenPrice','tmClosePrice','tmQty','tmCloseQty','tmPremium','tmPnl','tmNote',
     'tmInitStop','tmInitTarget','tmOpenTime','tmCloseTime'].forEach(id=>{ const el=$(id); if (el) el.value=''; });
    $('tmCallPut').value = preset.call_put || '';
    $('tmDirection').value = preset.direction || 'buy';
    $('tmOpType').value = type;
    // v50.74: 平今/平昨 手选('' 自动 / '1' 平今 / '0' 平昨) —— 编辑时沿用记录里的选择
    this._closeToday = preset.close_today ? String(preset.close_today) : '';
    $('tmError').textContent = '';
    // 标记「从详情页发起」: 详情页的新建开仓不显示初次止损/止盈(v50.40)
    bg.dataset.fromDetail = preset.fromDetail ? '1' : '';
    // 批次号(v50.47): 编辑已有记录 → 用它自己的批次; 详情页发起的开/平仓 → 跟着当前详情(加仓/平仓进同一条)
    //   ⚠ v50.49: 主页「新建开仓」必须生成**全新批次**, 否则会被当作旧记录的加仓。
    //     之前取 detail.batch, 而 detail 是上一次点开的行、关掉了也不清空 → 主页新建同品种记录会被吞进那条里
    bg.dataset.batch = this._resolveBatch(preset, !!preset.fromDetail, type);
    const isOpen = type === 'open';
    const isEdit = !!preset.id;
    $('tmTitle').textContent = isEdit ? ('修改' + (isOpen?'开仓':'平仓')) : ('新建' + (isOpen?'开仓':'平仓'));
    // 字段随模式切换(方向选项文案 + 期货隐藏合约代码)
    this.syncModalFields(isOpen);

    // 平仓模式下: 锁定 underlying, contract 改成下拉选择(从 holdings 取); 方向自动取反且隐藏
    const contractInput = $('tmContract');
    const isFut = this.isFut();
    if (isFut){
      // 期货(v50.44): 标的就是标的(只读回填), 具体合约由下面通用分支处理 —— 开仓手填、平仓下拉选持仓
      const u = (this.detail && this.detail.underlying) || preset.underlying || '';
      $('tmUnderlying').value = u;
      $('tmUnderlying').readOnly = !!u;
    }
    if (!isOpen && isEdit){
      // 修改已有平仓记录: 直接用 preset 数据填充, 不依赖 holdings(全部平完时 holdings 为空也能编辑)
      const inp = document.createElement('input');
      inp.id = 'tmContract';
      inp.type = 'text';
      contractInput.replaceWith(inp);
      $('tmUnderlying').value = preset.underlying || '';
      $('tmUnderlying').readOnly = true;
      $('tmDirectionWrap').classList.add('disabled');
      $('tmDirection').disabled = true;
      $('tmDirection').value = preset.direction || 'sell';
      $('tmCallPut').value = preset.call_put || '';
      $('tmCallPut').disabled = true;
      $('tmCloseQtyHint').textContent = '';
    } else if (!isOpen && this.detail && this.detail.holdings && this.detail.holdings.length){
      const sel = document.createElement('select');
      sel.id = 'tmContract';
      sel.dataset.contractSelect = '1';
      this.detail.holdings.forEach((h, i) => {
        const o = document.createElement('option');
        o.value = h.contract;
        o.dataset.remaining = h.qty;
        o.dataset.opendir = h.direction;
        o.dataset.callput = h.call_put || '';
        // v50.72: 平仓盈亏自动算要用「开仓均价」(持仓汇总里的加权均价)
        o.dataset.openprice = (h.open_price != null ? h.open_price : '');
        // 期货没有看涨看跌, 文案只留 合约 + 方向 + 余量 + 均价
        o.textContent = isFut
          ? `${h.contract} ${h.direction==='buy'?'多头':'空头'} 余${h.qty}手 @均价${h.open_price}`
          : `${h.contract} 看${h.call_put==='P'?'跌':'涨'} ${h.direction==='buy'?'买入':'卖出'} 余${h.qty}手 @均价${h.open_price}`;
        if (i === 0) o.selected = true;
        sel.appendChild(o);
      });
      contractInput.replaceWith(sel);
      $('tmUnderlying').value = this.detail.underlying;
      $('tmUnderlying').readOnly = true;
      // 方向: 自动取反(跟随所选合约的开仓方向; 开仓买→平仓卖, 开仓卖→平仓买)
      // 看涨看跌: 自动与原合约一致; 数量按实际平仓写; 权利金填 "/"(平仓不占用新权利金)
      const _syncCp = () => {
        const selEl = $('tmContract');
        const opt = selEl.options[selEl.selectedIndex];
        $('tmCallPut').value = opt ? (opt.dataset.callput || '') : '';
      };
      const _syncDir = () => {
        const selEl = $('tmContract');
        const opt = selEl.options[selEl.selectedIndex];
        const openDir = opt ? (opt.dataset.opendir || 'buy') : 'buy';
        $('tmDirection').value = openDir === 'buy' ? 'sell' : 'buy';
      };
      _syncDir(); _syncCp();
      $('tmDirectionWrap').classList.add('disabled');
      $('tmDirection').disabled = true;
      $('tmContract').addEventListener('change', () => { _syncDir(); _syncCp(); this._refreshCloseQtyHint(); });
      // 提示 close_qty 上限
      this._refreshCloseQtyHint();
    } else if (!isOpen){
      alert('请先在详情页里打开一个标的, 再点击「新建平仓」');
      return;
    } else {
      // 开仓: contract 是文本输入; 输入合约自动推断看涨看跌(带 P→看跌, 带 C→看涨, 忽略大小写)
      const inp = document.createElement('input');
      inp.id = 'tmContract';
      inp.type = 'text';
      inp.placeholder = isFut ? '如 a2609' : '如 lc2611-C-144000 或 ao611P2500';
      contractInput.replaceWith(inp);
      $('tmUnderlying').value = preset.underlying || '';
      $('tmUnderlying').readOnly = !!preset.underlying;
      $('tmDirectionWrap').classList.remove('disabled');
      $('tmDirection').disabled = false;
      $('tmCloseQtyHint').textContent = '';
      // 输入即自动填看涨看跌; 兼容 lc2611-C-144000(分隔) / ao611P2500(紧凑) 两种写法
      // ⚠ 不能只按「有 C/P」判断 — 24 个品种代码自带 C/P(玉米 c / 棉花 cf / 纸浆 sp / 棕榈油 p / 聚丙烯 pp / 苹果 ap / 花生 pk)
      const _autoCp = () => {
        const cp = this.detectCallPut(inp.value);
        if (cp) $('tmCallPut').value = cp;
      };
      inp.addEventListener('input', () => { _autoCp(); this.syncModalTick(); });
      // 失焦时把输入框内容格式化成规范写法(品种小写 + C/P 大写 + 分隔符统一), 与后端保存口径一致
      inp.addEventListener('blur', () => {
        const v = this.normalizeContract(inp.value);
        if (v && v !== inp.value) inp.value = v;
      });
      if (!preset.call_put) _autoCp();
    }

    // 字段显示: 开仓需要 open_date/qty/premium/open_price; 平仓需要 close_date/close_qty/close_price/pnl
    document.getElementById('tmOpenDate').parentElement.style.display = isOpen ? '' : 'none';
    document.getElementById('tmOpenDelta').parentElement.style.display = isOpen ? '' : 'none';
    document.getElementById('tmOpenPrice').parentElement.style.display = isOpen ? '' : 'none';
    document.getElementById('tmQty').parentElement.style.display = isOpen ? '' : 'none';
    document.getElementById('tmPremium').parentElement.style.display = isOpen ? '' : 'none';
    document.getElementById('tmCallPut').parentElement.style.display = '';   // 两模式都显示
    document.getElementById('tmCallPut').disabled = !isOpen;                // 平仓自动, 只读
    document.getElementById('tmCloseDate').parentElement.style.display = isOpen ? 'none' : '';
    document.getElementById('tmCloseTime').parentElement.style.display = isOpen ? 'none' : '';
    document.getElementById('tmOpenTime').parentElement.style.display = isOpen ? '' : 'none';
    document.getElementById('tmCloseQtyWrap').style.display = isOpen ? 'none' : '';
    document.getElementById('tmClosePriceWrap').style.display = isOpen ? 'none' : '';
    document.getElementById('tmPnlWrap').style.display = isOpen ? 'none' : '';
    // v51.02: 平仓原因只在平仓时出现
    if (document.getElementById('tmCloseReasonWrap'))
      document.getElementById('tmCloseReasonWrap').style.display = isOpen ? 'none' : '';
    // v51.07: 开仓状态只在「期权买方 + 开仓」时出现(双买/期货/平仓都没有这个概念)
    const _osWrap = document.getElementById('tmOpenStateWrap');
    if (_osWrap) _osWrap.style.display = (isOpen && this.isOptBuyer()) ? '' : 'none';

    // 预设值(编辑模式)
    if (preset.id){
      $('tmUnderlying').value = preset.underlying || '';
      const contractEl = $('tmContract');
      if (contractEl.tagName === 'INPUT') contractEl.value = preset.contract || '';
      else if (contractEl.dataset.contractSelect){ /* 平仓 select 设 value */ contractEl.value = preset.contract || ''; }
      $('tmOpenDate').value = preset.open_date || '';
      $('tmCloseDate').value = preset.close_date || '';
      $('tmOpenTime').value = preset.open_time || '';
      $('tmCloseTime').value = preset.close_time || '';
      $('tmOpenDelta').value = preset.open_delta != null ? fmtDelta4(preset.open_delta) : '';
      $('tmOpenPrice').value = preset.open_price != null ? preset.open_price : '';
      $('tmClosePrice').value = preset.close_price != null ? preset.close_price : '';
      $('tmQty').value = preset.qty || '';
      $('tmCloseQty').value = preset.close_qty || '';
      $('tmPremium').value = preset.premium || '';
      $('tmPnl').value = preset.pnl != null ? preset.pnl : '';
      $('tmCallPut').value = preset.call_put || '';
      $('tmDirection').value = preset.direction || 'buy';
      $('tmNote').value = preset.note || '';
      if ($('tmCloseReason')) $('tmCloseReason').value = preset.close_reason || '';
      this.setOpenStateSeg(preset.open_state || 'normal');   // v51.07
      if ($('tmInitStop')) $('tmInitStop').value = preset.init_stop != null ? preset.init_stop : '';
      if ($('tmInitTarget')) $('tmInitTarget').value = preset.init_target != null ? preset.init_target : '';
    } else {
      this.setOpenStateSeg('normal');   // v51.07: 新建默认正常开仓
      // 默认日期
      const today = new Date().toISOString().slice(0,10);
      if (isOpen) $('tmOpenDate').value = today;
      else $('tmCloseDate').value = today;
      // v50.70: 默认带上当前时间(判平今/平昨要用); 平仓时开仓时间不好猜 → 留空由用户按需填
      const nowHHMM = new Date().toTimeString().slice(0, 5);
      if (isOpen) $('tmOpenTime').value = nowHHMM;
      else $('tmCloseTime').value = nowHHMM;
      // 开仓默认 contract = underlying (用户可改); 期货不预填 —— 标的≠合约, 预填会让人以为填好了(v50.44)
      if (isOpen && preset.underlying && !this.isFut()) $('tmContract').value = preset.underlying;
      // 行内+开仓默认 delta 0.3 (v50.62: 目标 delta 字段已去掉)
      if (isOpen && preset.underlying){
        $('tmOpenDelta').value = '0.3000';
      }
    }
    $('tmUnderlying').readOnly = preset.id ? true : (preset.underlying ? true : false);
    this.syncModalTick();     // v50.57: 价格框按当前品种的最小变动价位步进
    // v50.69: 预填/刷新「权利金」提示; ⚠ 编辑已有记录时**不能**重算, 会把库里存的权利金覆盖掉
    if ($('tmPremiumHint')) $('tmPremiumHint').textContent = '';
    if (!preset.id) this.syncModalPremium();
    // v50.72: 平仓盈亏也自动算(不含手续费)
    //   ⚠ 编辑已有平仓记录时**只写提示、不动输入框**(库里存的值可能是手改过的),
    //     但只要用户改了平仓价/平仓数量/合约, 就会重算 —— 见下面的事件委托
    if ($('tmPnlHint')) $('tmPnlHint').textContent = '';
    this._closeModal = !isOpen;
    if (!isOpen) this.syncModalPnl(!preset.id);
    // v50.74: 平今/平昨 手选(仅平仓) —— 编辑已有平仓时把「自动会判成什么」也提示出来
    if ($('tmCloseTodayWrap')) $('tmCloseTodayWrap').style.display = isOpen ? 'none' : '';
    this.syncCloseTodaySeg();
    this.syncCloseTodayHint(preset);
    this._feeLast = null;              // v50.78: 换弹窗就丢掉上一次的两档金额
    if ($('tmFeeHint')) $('tmFeeHint').innerHTML = '';
    this.syncModalFee();               // v50.79: 开仓弹窗也显示手续费(之前只在平仓时显示)
    bg.classList.remove('hidden');
    bg.dataset.editing = preset.id || '';
  },

  /* 价格输入框按当前品种的最小变动价位步进(v50.57)
     ⚠ 之前弹窗里四个价格框都写死 step="0.0001", 上下箭头按 0.0001 跳, 跟品种 tick 无关;
       现在期货跟着合约 tick 走(与开仓计算器口径一致), 期权权利金保持精细步进 */
  syncModalTick(){
    const ids = ['tmOpenPrice', 'tmInitStop', 'tmInitTarget', 'tmClosePrice'];
    const c = this.isFut() ? this._tickContract() : null;
    const tick = (c && +c.tick > 0) ? +c.tick : 0;
    ids.forEach(id => { const el = $(id); if (el) el.step = tick ? String(tick) : '0.0001'; });
    const hint = $('tmTickHint');
    if (hint){
      hint.textContent = tick
        ? ('最小变动价位 ' + tick + '（1 跳），价格上下箭头按此步进')
        : (this.isFut() ? '选好品种/合约后按最小变动价位步进' : '');
    }
  },

  /* v50.69: 期权模式「权利金」不再手填 —— 自动 = 开仓价(行情报价) × 乘数 × 数量。
     期货模式该字段含义是保证金, 不参与自动计算。
     仍可手改: 改完不会被覆盖, 只有再动「开仓价 / 数量 / 标的」时才重算。 */
  syncModalPremium(){
    const hint = $('tmPremiumHint');
    if (this.isFut()){ if (hint) hint.textContent = ''; return; }
    const c = this._tickContract();
    const mult = (c && (c.opt_mult || c.mult)) || 1;
    const price = parseFloat($('tmOpenPrice').value);
    const qty = parseInt($('tmQty').value || '0', 10);
    if (!(price > 0)){
      if (hint) hint.textContent = c ? ('每手 = 开仓价 × 乘数 ' + mult + '（填了开仓价自动算）') : '';
      return;
    }
    const per = price * mult;
    const total = qty > 0 ? per * qty : 0;
    if (qty > 0) $('tmPremium').value = String(Math.round(total * 100) / 100);
    if (hint) hint.textContent = '每手 ¥' + fmt(per) + ' ＝ 开仓价 ' + fmt(price) + ' × 乘数 ' + mult
      + (qty > 0 ? '，' + qty + ' 手合计 ¥' + fmt(total) : '');
  },

  /* v50.72: 平仓盈亏自动算 —— **不含手续费**
     口径: 平仓盈亏 = (平仓价 − 开仓均价) × 方向系数 × 合约乘数 × 平仓手数
       · 方向系数: 开仓是买(多头) → +1(价涨赚); 开仓是卖(空头) → −1(价跌赚)
       · 乘数: 期货用 mult; 期权(买方/双买)用 opt_mult —— 与「权利金 = 开仓价 × 乘数 × 手数」同一口径
       · 期权记录的开仓价/平仓价都是**单价**(行情报价口径, 见 v50.67)
     ⚠ 仍然可以手改: 手填的值不会被覆盖, 只有再动「平仓价 / 平仓数量 / 合约 / 标的」时才重算
     ⚠ 开仓均价来源(close 行自己不带开仓价, 库里约定 open_price=0):
       ① 平仓下拉的选项带 data-openprice(持仓汇总的加权均价, 与详情页显示的一致)
       ② 编辑已有平仓记录 → 从当前 detail 的 holdings / 开仓记录里按合约算加权均价
       ③ 都取不到 → 不填, 提示让用户手填(不猜)  */
  syncModalPnl(write = true){
    const hint = $('tmPnlHint');
    const wrap = $('tmPnlWrap');
    if (!wrap || wrap.style.display === 'none'){ if (hint) hint.textContent = ''; return; }
    const sel = $('tmContract');
    const contract = sel ? (sel.tagName === 'SELECT'
      ? (sel.selectedIndex >= 0 ? sel.value : '') : sel.value) : '';
    const info = this._openAvgInfo(contract, sel);
    const closePrice = parseFloat($('tmClosePrice').value);
    const qty = parseInt($('tmCloseQty').value || '0', 10);
    if (!info){
      if (hint) hint.textContent = '这个合约找不到开仓价（可能开仓记录已删），盈亏请手动填';
      return;
    }
    const mult = info.mult || 1;
    const sign = info.direction === 'sell' ? -1 : 1;
    const head = '开仓均价 ' + fmt(info.price) + ' × 乘数 ' + mult;
    if (!(closePrice > 0) || !(qty > 0)){
      if (hint) hint.textContent = '（' + head + '）填了平仓价与平仓数量就自动算（不含手续费）';
      return;
    }
    const raw = (closePrice - info.price) * sign * mult * qty;
    const val = Math.round(raw * 100) / 100;
    if (write) $('tmPnl').value = String(val);
    if (hint) hint.textContent = '(' + fmt(closePrice) + ' − ' + fmt(info.price) + ')'
      + (sign < 0 ? ' × −1' : '') + ' × 乘数 ' + mult + ' × ' + qty + ' 手 = '
      + (val > 0 ? '+' : (val < 0 ? '−' : '')) + '¥' + fmt(Math.abs(val)) + '（不含手续费）';
  },

  /* 取某个合约的「开仓均价 + 开仓方向 + 乘数」, 取不到返回 null */
  _openAvgInfo(contract, sel){
    const key = s => this.normalizeContract(String(s || '')).toUpperCase();
    const cU = key(contract);
    if (!cU) return null;
    const c = this._tickContract();
    const mult = c ? ((this.isFut() ? c.mult : (c.opt_mult || c.mult)) || 1) : 1;
    // ① 平仓下拉的选项自带(持仓汇总的加权均价)
    if (sel && sel.tagName === 'SELECT' && sel.selectedIndex >= 0){
      const o = sel.options[sel.selectedIndex];
      if (o && key(o.value) === cU){
        const p = parseFloat(o.dataset.openprice);
        if (p > 0) return {price: p, direction: o.dataset.opendir || 'buy', mult: mult, contract: o.value};
      }
    }
    const d = this.detail || {};
    // ② 当前持仓里同合约(编辑部分平仓时最常见)
    const hit = (d.holdings || []).find(h => key(h.contract) === cU);
    if (hit && +hit.open_price > 0){
      return {price: +hit.open_price, direction: hit.direction || 'buy', mult: mult, contract: hit.contract};
    }
    // ③ 从该合约的开仓记录算加权均价(已全部平掉、holdings 为空时)
    let sum = 0, q = 0, dir = '';
    (d.operations || []).forEach(o => {
      if (o.op_type !== 'open' || key(o.contract) !== cU) return;
      const n = +o.qty || 0;
      if (n <= 0) return;
      sum += (+o.open_price || 0) * n; q += n;
      if (!dir) dir = o.direction || '';
    });
    if (q > 0 && sum > 0) return {price: sum / q, direction: dir || 'buy', mult: mult, contract: contract};
    return null;
  },

  /* v50.74: 平今 / 平昨 手选 —— 只影响「手续费」按哪一档费率算, 不影响盈亏。
     有些品种平今与平昨差很多(平今 0 / 平昨 4.3 元/手这种), 自动按时间判不准时能强制。 */
  /* v51.07: 开仓状态分段(期权买方) —— normal 正常 / trail 移动止损触发后 */
  setOpenStateSeg(st){
    this._openState = (OPEN_STATES_SMALL_JS.indexOf(st) >= 0 || st === 'normal') ? st : 'normal';
    document.querySelectorAll('#tmOpenState .pick-opt').forEach(b=>{
      const on = (b.dataset.os || 'normal') === this._openState;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    const h = $('tmOpenStateHint');
    if (h){
      h.textContent = isSmallState(this._openState)
        ? (OPEN_STATE_LABEL_JS[this._openState] || '') + '：默认 0.75% 权益，阶段止盈 4× / 8× / 12× / 16×'
        : '正常开仓：默认 3% 权益，阶段止盈 2× / 3× / 4× / 6×';
    }
  },

  syncCloseTodaySeg(){
    document.querySelectorAll('#tmCloseToday .pick-opt').forEach(b=>{
      const on = (b.dataset.ct || '') === (this._closeToday || '');
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  },
  syncCloseTodayHint(preset){
    const el = $('tmCloseTodayHint');
    if (!el) return;
    const ct = this._closeToday || '';
    if (ct === '1'){ el.textContent = '强制按「平今」档费率算手续费'; return; }
    if (ct === '0'){ el.textContent = '强制按「平昨」档费率算手续费'; return; }
    // 自动档: 编辑已有平仓记录时, 把后端自动判出来的结果显示出来(前端不重算交易日)
    const auto = (preset && preset.id) ? (preset.fee_is_today ? '平今' : '平昨') : '';
    el.textContent = auto
      ? ('自动判定：' + auto + '（按开仓 ↔ 平仓的交易日，夜盘 21:00 后算下一交易日）')
      : '自动：按开仓 ↔ 平仓的交易日推；判不准/想强制时选平今或平昨';
  },

  /* v50.78/79: 弹窗直接显示手续费**金额**
       平仓 → 「平今 / 平昨」两档(可手选, 选中档高亮)
       开仓 → 一档「开仓手续费」(顺带把手续费口径为「不计算」时的提示也交给它)
     费率挑选逻辑一律走后端 /api/fees/estimate(内部复用 row_fee) ——
     前端不重算, 否则弹窗提示与详情页/主表的手续费迟早对不上。 */
  syncModalFee(){
    const el = $('tmFeeHint');
    if (!el) return;
    const src = this._feeCode();
    if (!src.underlying && !src.contract){ el.innerHTML = ''; return; }
    const isOpen = !this._closeModal;
    const price = parseFloat(($(isOpen ? 'tmOpenPrice' : 'tmClosePrice') || {}).value) || 0;
    const qty = parseFloat(($(isOpen ? 'tmQty' : 'tmCloseQty') || {}).value) || 0;
    // v50.95: 数量还没填时也给「每手」费率(以前直接返回一句提示, 用户根本不知道有这项)
    const perLot = !(qty > 0);
    // 打字时别每按一键就发一次请求
    clearTimeout(this._feeTimer);
    this._feeTimer = setTimeout(() => this._fetchModalFee(src.underlying, src.contract, price,
      perLot ? 1 : qty, isOpen, perLot), 150);
  },
  /* 弹窗里的「标的 / 合约」原样取出 —— 两个都传给后端, 由 fee_product 解析品种
     ⚠ 只传其中一个会解析失败(记录里的标的可能写成 CF2701空 这类) → 会误报"费率表未收录" */
  _feeCode(){
    const uEl = $('tmUnderlying');
    const cEl = $('tmContract');
    const underlying = uEl ? String(uEl.value || '').trim() : '';
    const contract = cEl ? String(cEl.value || '').trim() : '';
    return { underlying, contract };
  },
  async _fetchModalFee(underlying, contract, price, qty, isOpen, perLot){
    const el = $('tmFeeHint');
    if (!el) return;
    this._feeReqSeq = (this._feeReqSeq || 0) + 1;
    const seq = this._feeReqSeq;
    try {
      const d = await (await fetchT('/api/fees/estimate'
        + '?underlying=' + encodeURIComponent(underlying)
        + '&contract=' + encodeURIComponent(contract)
        + '&mode=' + encodeURIComponent(this.mode)
        + '&price=' + price + '&qty=' + qty)).json();
      if (seq !== this._feeReqSeq) return;      // 已有更新的请求, 丢弃这次结果
      // v50.95: _perLot = 数量没填, 这次是按 1 手算的「每手费率」
      this._feeLast = (d && d.ok)
        ? Object.assign({}, d, { _isOpen: !!isOpen, _qty: qty, _perLot: !!perLot }) : null;
      this._paintModalFee();
    } catch (e) { /* 算不出就不显示, 不打扰 */ }
  },
  /* 用缓存的费率结果重画提示(切换平今/平昨档位时只需换高亮, 不用再请求一次) */
  _paintModalFee(){
    const el = $('tmFeeHint');
    if (!el) return;
    const d = this._feeLast;
    if (!d){ el.innerHTML = ''; return; }
    if (!d.known){
      el.innerHTML = '<span style="opacity:.8">费率表未收录该品种，手续费按 ¥0 计</span>';
      return;
    }
    const m = v => Number(v).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
    // v50.95: 数量还没填 → 先报「每手费率」(以前这里什么都不显示, 用户不知道开仓也有手续费)
    if (d._perLot){
      const pl = d.per_lot || {};
      const tail = ' <span style="opacity:.8">（填数量后显示合计）</span>';
      if (d._isOpen){
        el.innerHTML = '开仓手续费：<b class="on">¥' + m(pl.open || 0) + '/手</b>'
          + ' <span style="opacity:.6">·</span> 往返（开+平）<b>¥' + m(pl.round || 0) + '/手</b>' + tail;
        return;
      }
      const cur0 = this._closeToday || '';
      el.innerHTML = '手续费（每手）：'
        + '<b class="' + (cur0 === '1' ? 'on' : '') + '">平今 ¥' + m(pl.today || 0) + '</b>'
        + ' <span style="opacity:.6">/</span> '
        + '<b class="' + (cur0 === '0' ? 'on' : '') + '">平昨 ¥' + m(pl.prev || 0) + '</b>' + tail;
      return;
    }
    // 开仓: 只有一档, 与平今/平昨无关
    if (d._isOpen){
      const q = Number(d._qty) || 0;
      el.innerHTML = '开仓手续费：<b class="on">¥' + m(d.fee_open) + '</b>'
        + ' <span style="opacity:.8">（' + q + ' 手合计' + (q > 1 ? '，¥' + m(d.fee_open / q) + '/手' : '') + '）</span>'
        // v50.95: 一并给「往返」(开 + 平), 这是真正要付的两笔
        + ' <span style="opacity:.6">·</span> 往返（开+平）<b>¥' + m(d.fee_open + d.fee_prev) + '</b>'
        + ' <span style="opacity:.8">（平仓按平昨费率'
        + (d.same ? '' : '；平今 ¥' + m(d.fee_open + d.fee_today)) + '）</span>';
      return;
    }
    const cur = this._closeToday || '';
    if (d.same){
      el.innerHTML = '手续费：<b class="on">¥' + m(d.fee_today) + '</b>'
        + ' <span style="opacity:.8">（该品种平今与平昨同价）</span>';
      return;
    }
    const tag = (label, val, key) => '<b class="' + (cur === key ? 'on' : '') + '">'
      + label + ' ¥' + m(val) + '</b>';
    el.innerHTML = '手续费：' + tag('平今', d.fee_today, '1')
      + ' <span style="opacity:.6">/</span> ' + tag('平昨', d.fee_prev, '0')
      + (cur === '' ? ' <span style="opacity:.8">（当前：自动）</span>' : '');
  },

  /* 从标的(品种代码)或手填合约里解析品种, 用来取最小变动价位 */
  _tickContract(){
    const uEl = $('tmUnderlying'), cEl = $('tmContract');
    const cands = [uEl ? uEl.value : '', cEl && cEl.tagName === 'INPUT' ? cEl.value : ''];
    for (const raw of cands){
      const s = String(raw || '').trim().toLowerCase();
      if (!s) continue;
      let c = CONTRACTS.find(x => String(x.code).toLowerCase() === s);
      if (!c){
        const m = s.match(/^([a-z]+)\d/);        // 手填合约如 a2609 / SA2611 → 取前导字母
        if (m) c = CONTRACTS.find(x => String(x.code).toLowerCase() === m[1]);
      }
      if (c) return c;
    }
    return null;
  },

  /* 当前弹窗所选合约的「剩余可平手数」; 取不到返回 null(交给后端兜底校验, 不误拦) */
  _closeQtyLeft(f){
    let base = null;
    const sel = $('tmContract');
    if (sel && sel.tagName === 'SELECT'){
      const opt = sel.options[sel.selectedIndex];
      base = (opt && opt.dataset.remaining != null) ? +opt.dataset.remaining : null;
    } else if (this.detail && this.detail.holdings && this.detail.holdings.length){
      // 文本框场景(编辑已平记录/holdings 为空时): 按合约号在持仓里找
      const key = this.normalizeContract(f.contract).toUpperCase();
      const h = this.detail.holdings.find(x => this.normalizeContract(x.contract).toUpperCase() === key);
      if (h) base = +h.qty || 0;
    }
    if (base == null) return null;
    // 编辑已有平仓记录: 这条自己占掉的额度要还回去(后端是按「排除本条」算剩余)
    const editing = $('tradeModalBg').dataset.editing || '';
    if (editing){
      const op = ((this.detail && this.detail.operations) || []).find(o => String(o.id) === String(editing));
      if (op && op.close_qty) base += (+op.close_qty || 0);
    }
    return base;
  },

  _refreshCloseQtyHint(){
    const sel = $('tmContract');
    if (!sel || sel.tagName !== 'SELECT') return;
    const opt = sel.options[sel.selectedIndex];
    const remaining = opt ? +opt.dataset.remaining : 0;
    const hint = $('tmCloseQtyHint');
    if (hint) hint.textContent = remaining ? ('已开仓剩余 ' + remaining + ' 手, 最多可平 ' + remaining) : '该合约无可平仓余量';
  },

  /* 弹窗字段随模式/开平切换: 方向选项文案 + 期货补初次止损止盈 */
  syncModalFields(isOpen){
    const isFut = this.isFut();
    const dir = $('tmDirection');
    if (dir){
      dir.innerHTML = isOpen
        ? (isFut ? '<option value="buy">多头</option><option value="sell">空头</option>'
                 : '<option value="buy">买入</option><option value="sell">卖出</option>')
        : (isFut ? '<option value="sell">卖出平多头</option><option value="buy">买入平空头</option>'
                 : '<option value="buy">买入</option><option value="sell">卖出</option>');
    }
    // 合约: 两种模式都要填(v50.44 起期货也手填具体合约号, 不再「标的即合约」)
    const cw = $('tmContractWrap'); if (cw) cw.hidden = false;
    const cl = $('tmContractLabel'); if (cl) cl.textContent = isFut ? '开仓合约' : '合约代码';
    const ci = $('tmContract');
    if (ci && ci.tagName === 'INPUT') ci.placeholder = isFut ? '如 a2609' : '如 ao611P2500';
    // 初次止损/止盈: 只有「期货模式 + 主页面新建开仓」需要 —— 分页面新建开仓、新建平仓都不需要(v50.40)
    const bgEl = $('tradeModalBg');
    const showInit = isFut && isOpen && !(bgEl && bgEl.dataset.fromDetail === '1');
    ['tmInitStopWrap', 'tmInitTargetWrap'].forEach(id => {
      const el = $(id); if (el) el.style.display = showInit ? '' : 'none';
    });
    const md = $('tradeModalBg') && $('tradeModalBg').querySelector('.modal');
    if (md) md.dataset.tm = this.mode;
  },

  collectFromModal(){
    const isOpen = $('tmOpType').value === 'open';
    const contractEl = $('tmContract');
    const contractVal = contractEl.tagName === 'SELECT' ? contractEl.value : contractEl.value.trim();
    const fields = {
      id: $('tradeModalBg').dataset.editing || null,
      op_type: isOpen ? 'open' : 'close',
      underlying: $('tmUnderlying').value.trim(),
      contract: TradeUI.normalizeContract(contractVal),
      open_date: $('tmOpenDate').value,
      open_time: ($('tmOpenTime') ? $('tmOpenTime').value : ''),
      close_time: ($('tmCloseTime') ? $('tmCloseTime').value : ''),
      open_delta: $('tmOpenDelta').value === '' ? null : parseFloat($('tmOpenDelta').value),
      target_delta: null,        // v50.62: 「目标 delta」字段已去掉, 老数据仍保留在库里
      call_put: $('tmCallPut').value,
      direction: $('tmDirection').value,
      open_price: $('tmOpenPrice').value === '' ? null : parseFloat($('tmOpenPrice').value),
      qty: parseInt($('tmQty').value || '0', 10),
      premium: parseFloat($('tmPremium').value || '0') || 0,
      close_qty: parseInt($('tmCloseQty').value || '0', 10),
      close_price: $('tmClosePrice').value === '' ? null : parseFloat($('tmClosePrice').value),
      pnl: $('tmPnl').value === '' ? null : parseFloat($('tmPnl').value),
      close_date: $('tmCloseDate').value,
      // v50.74: 平今/平昨 手选('' 自动 / '1' 平今 / '0' 平昨) —— 只影响手续费按哪档算
      close_today: this._closeToday || '',
      // v51.02: 平仓原因(开仓行强制空)
      close_reason: isOpen ? '' : (($('tmCloseReason') || {}).value || ''),
      // v51.07: 开仓状态(只有期权买方有这个口径; 其它模式/平仓行留空)
      open_state: (this.isOptBuyer() && isOpen) ? (this._openState || 'normal') : '',
      note: $('tmNote').value,
      mode: this.mode,
      batch: ($('tradeModalBg').dataset.batch || ''),   // v50.47: 跟随批次, 平仓/加仓落进同一条主页记录
    };
    // 期货: 无看涨看跌/delta; 合约就是用户填的具体合约号(v50.44 起不再「标的即合约」); 补初次止损止盈
    if (this.isFut()){
      fields.call_put = '';
      fields.open_delta = null;
      fields.target_delta = null;
      const _s = $('tmInitStop').value, _t = $('tmInitTarget').value;
      fields.init_stop = _s === '' ? null : parseFloat(_s);
      fields.init_target = _t === '' ? null : parseFloat(_t);
    }
    return fields;
  },

  async submitModal(){
    const f = this.collectFromModal();
    const errBox = $('tmError');
    if (!f.underlying) return errBox.textContent = '请填写开仓标的', false;
    if (!f.contract) return errBox.textContent = '请填写合约代码', false;
    if (f.op_type === 'open'){
      if (!f.open_date) return errBox.textContent = '请填写开仓日期', false;
      if (!(f.qty > 0)) return errBox.textContent = '请填写有效数量(>0)', false;
    } else {
      if (!f.close_date) return errBox.textContent = '请填写平仓日期', false;
      if (!(f.close_qty > 0)) return errBox.textContent = '请填写平仓数量(>0)', false;
      // ⚠ 平仓数量不能大于该合约剩余可平(后端也拦, 这里提前挡掉省得填完一堆字段才报错)
      const left = this._closeQtyLeft(f);
      if (left != null && f.close_qty > left){
        return errBox.textContent = '平仓数量 ' + f.close_qty + ' 超过该合约剩余可平 ' + left + ' 手', false;
      }
    }
    errBox.textContent = '';
    try {
      const r = await fetchT('/api/trades/upsert', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(f)});
      const d = await r.json();
      if (!d.ok) { errBox.textContent = '保存失败: ' + d.error; return false; }
      $('tradeModalBg').classList.add('hidden');
      await this.refresh();
      return true;
    } catch (e) { errBox.textContent = '保存失败: ' + fmtNetError(e); return false; }
  },

  async deleteOp(id){
    if (!confirm('确认删除这条操作记录?')) return;
    try {
      const r = await fetchT('/api/trades/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({id})});
      const d = await r.json();
      if (!d.ok) { alert('删除失败: ' + d.error); return; }
      await this.refresh();
    } catch (e) { alert('删除失败: ' + e); }
  },

  /* 主表行修改/删除: 编辑最新一条 open 记录 / 删除该 (标的, 批次) 的全部记录 */
  async editUnderlying(underlying, batch){
    batch = batch || '';
    try {
      const r = await fetchT('/api/trades/detail?' + this.modeQ() + '&underlying=' + encodeURIComponent(underlying)
        + '&batch=' + encodeURIComponent(batch));
      const d = await r.json();
      if (!d.ok || !d.operations.length){ alert('无记录可编辑'); return; }
      // 取最早一条 open 记录(代表性"开仓内容")
      const open = d.operations.find(x => x.op_type === 'open');
      if (!open){ alert('该标的没有开仓记录, 无需修改'); return; }
      this.loadDetail(underlying, batch);   // 同时展开分页面, 让用户看到全貌
      this.openEditModal('open', open);
    } catch (e) { alert('加载失败: ' + e); }
  },

  async deleteUnderlying(underlying, batch){
    batch = batch || '';
    const _nm = this.underlyingText(underlying);
    if (!confirm('确认删除「' + _nm + '」这条记录下的全部操作? 此操作不可恢复')) return;
    try {
      const r = await fetchT('/api/trades/detail?' + this.modeQ() + '&underlying=' + encodeURIComponent(underlying)
        + '&batch=' + encodeURIComponent(batch));
      const d = await r.json();
      if (!d.ok){ alert('加载失败'); return; }
      for (const op of d.operations){
        await fetchT('/api/trades/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({id: op.id})});
      }
      this.closeDetail();
      await this.refresh();
    } catch (e) { alert('删除失败: ' + e); }
  },

  /* ---------- 监控池弹框 ---------- */
  openPoolModal(preset){
    preset = preset || {};
    const cur = preset.contracts ? preset.contracts.join('、') : '';
    const input = prompt('监控品种(逗号、顿号、空格、反斜杠 都能分隔, 如 si\\lc\\fu 或 si、lc、fu):', cur);
    if (input === null) return;
    // v50.94: 分隔符补上反斜杠\ / 斜杠 / 竖线 / 分号 —— 用户习惯敲 si\lc\fu, 以前整串被当成一个品种
    const contracts = input.split(/[,，、;；/|\\\s]+/).map(s => s.trim()).filter(Boolean);
    if (!contracts.length) { alert('至少输入一个品种'); return; }
    const date = preset.snapshot_date || new Date().toISOString().slice(0,10);
    // ⚠ 必须带 mode(v50.50): 不带的话后端按默认 'options' 落库 → 在期货模式里新建的监控池
    //   会跑到期权模式去(期货列表里永远看不到), 表现为「加不上」
    const payload = { id: preset.id || null, snapshot_date: date, contracts, note: '', mode: this.mode };
    fetchT('/api/trades/pool/upsert', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)})
      .then(r => r.json()).then(d => {
        if (!d.ok) { alert('保存失败: ' + d.error); return; }
        this.refresh();
      }).catch(e => alert('保存失败: ' + fmtNetError(e)));
  },

  async deletePool(id){
    if (!confirm('确认删除这个监控池快照?')) return;
    try {
      const r = await fetchT('/api/trades/pool/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({id})});
      const d = await r.json();
      if (!d.ok) { alert('删除失败: ' + d.error); return; }
      await this.refresh();
    } catch (e) { alert('删除失败: ' + e); }
  },
};
TradeUI.init();

/* =================================================================
   资金曲线模块（独立命名空间 FundUI）
   ================================================================= */
/* 图表数值标签插件: 柱状图顶部显示金额(万), 折线图节点上方显示 % */
function fmtWan(v){
  const abs = Math.abs(v);
  if (abs >= 10000) return (v/10000).toFixed(2) + '万';
  return v.toLocaleString('en-US');
}
// 读 CSS 变量字号(px), 供 Chart.js 随字号档位联动
function cssFz(name, fallback){
  const v = getComputedStyle(document.body).getPropertyValue(name).trim();
  const n = parseFloat(v);
  return isNaN(n) ? fallback : n;
}
// 读 CSS 变量颜色值, 供 Chart.js 随明暗主题联动
function cssClr(name, fallback){
  const v = getComputedStyle(document.body).getPropertyValue(name).trim();
  return v || fallback;
}
const valueLabelPlugin = {
  id: 'valueLabel',
  afterDatasetsDraw(chart, args, opts){
    const {ctx} = chart;
    ctx.save();
    const fs = (chart.options.plugins && chart.options.plugins.valueLabel && chart.options.plugins.valueLabel.fontSize)
      || cssFz('--fz-chart2', 14);
    ctx.font = 'bold ' + fs + 'px "Segoe UI","Microsoft YaHei",sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    // 让数字加描边, 在深色背景上更清晰
    ctx.lineWidth = 2.5;
    ctx.lineJoin = 'round';
    chart.data.datasets.forEach((ds, di)=>{
      const meta = chart.getDatasetMeta(di);
      // v50.73: 被图例点掉的系列不再画数值标签(否则柱子没了、数字还浮在原地)
      if (!meta || meta.hidden || !chart.isDatasetVisible(di)) return;
      const isLine = ds.type === 'line';
      meta.data.forEach((pt, i)=>{
        if (!pt || !isFinite(pt.x) || !isFinite(pt.y)) return;
        const v = ds.data[i];
        if (v == null || isNaN(v)) return;
        const label = isLine ? v.toFixed(1) + '%' : fmtWan(v);
        ctx.strokeStyle = cssClr('--chart-stroke','rgba(11,16,32,.85)');   // 描边色(随主题)
        ctx.strokeText(label, pt.x, pt.y + (isLine ? -10 : (v >= 0 ? -5 : 16)));
        ctx.fillStyle = isLine ? '#e2c985' : cssClr('--chart-label','#d9e6dc');
        ctx.fillText(label, pt.x, pt.y + (isLine ? -10 : (v >= 0 ? -5 : 16)));
      });
    });
    ctx.restore();
  },
};

const FundUI = {
  strategy: '期权买方',      // 当前选中策略: 期权买方 / 期货 / 期权双买 / combined(汇总)
  monthly: [],
  yearly: [],
  chartMonthly: null,
  chartYearly: null,
  showAllRows: false,       // 月度明细是否显示全部(默认只显示最近 5 条)
  chartZoom: null,          // 放大图实例
  // v50.73: 被点图例关掉的系列下标; 缩略图与放大图共用同一份(同一份数据, 同一个偏好)
  //  ⚠ 故意只放内存: localStorage 的新键都得挂进 .opcalc 备份, 这里不值得动备份链路
  legendOff: {monthly:new Set(), yearly:new Set()},

  /* ---- v50.99 侧边栏显示设置 (只隐藏入口, 数据照存) ---- */
  sideTabKeys(){ return ['calc','trades','tradesSim','tradesDual','tradesSeller','tradesFut','funds','equity']; },
  sideTabsOn(){
    const all = this.sideTabKeys();
    try{
      let raw = localStorage.getItem('oc-side-tabs-v2');
      // v52.1: 老偏好(oc-side-tabs)里没有「账户K线」这个新页面 → 迁移时默认给它打开,
      //   否则老用户升级后永远看不到入口(applySideTabs 会把不在清单里的 tab 全隐藏)
      if (!raw){
        const legacy = localStorage.getItem('oc-side-tabs');
        if (legacy){
          const arr0 = JSON.parse(legacy);
          if (Array.isArray(arr0) && arr0.length){
            const migrated = all.filter(k => arr0.indexOf(k) >= 0 || k === 'equity');
            localStorage.setItem('oc-side-tabs-v2', JSON.stringify(migrated));
            return migrated;
          }
        }
        return all.slice();
      }
      let arr = JSON.parse(raw);
      if (!Array.isArray(arr)) return all.slice();
      // v53.0: 老偏好里没有「交易记录·期权卖方」→ 补一次（用标记位保证只补一次，
      //   否则用户主动关掉它、下次打开又被加回来）
      if (!localStorage.getItem('oc-side-mig53')){
        if (arr.indexOf('tradesSeller') < 0){ arr = arr.concat(['tradesSeller']); localStorage.setItem('oc-side-tabs-v2', JSON.stringify(arr)); }
        localStorage.setItem('oc-side-mig53', '1');
      }
      // v55.0: 同理补「交易记录·期权买方（模拟盘）」
      if (!localStorage.getItem('oc-side-mig55')){
        if (arr.indexOf('tradesSim') < 0){ arr = arr.concat(['tradesSim']); localStorage.setItem('oc-side-tabs-v2', JSON.stringify(arr)); }
        localStorage.setItem('oc-side-mig55', '1');
      }
      const on = all.filter(k => arr.indexOf(k) >= 0);
      return on.length ? on : all.slice();   // 空/全非法 → 当作没设过, 别把侧栏清空
    }catch(e){ return all.slice(); }
  },
  applySideTabs(){
    const on = this.sideTabsOn();
    document.querySelectorAll('#mainTabs .maintab').forEach(el=>{
      el.classList.toggle('tab-off', on.indexOf(el.dataset.tab) < 0);
    });
  },
  initSideTabs(){
    this.applySideTabs();
    this.applyCalcTabs();       // v53.0: 计算器模式显隐（只切 class，不动当前模式）
    const bg = $('tabPrefsBg'); if (!bg || !$('btnTabPrefs')) return;
    const boxes = ()=>Array.from(document.querySelectorAll('#tpList input[data-ptab]'));
    const cboxes = ()=>Array.from(document.querySelectorAll('#calcList input[data-ctab]'));
    $('btnTabPrefs').addEventListener('click', ()=>{
      const on = this.sideTabsOn();
      boxes().forEach(b=>{ b.checked = on.indexOf(b.dataset.ptab) >= 0; });
      const cOn = this.calcTabsOn();
      cboxes().forEach(b=>{ b.checked = cOn.indexOf(b.dataset.ctab) >= 0; });
      bg.classList.remove('hidden');
    });
    $('tpAll').addEventListener('click', ()=>{
      boxes().forEach(b=>{ b.checked = true; });
      cboxes().forEach(b=>{ b.checked = true; });
    });
    $('tpCancel').addEventListener('click', ()=>bg.classList.add('hidden'));
    bg.addEventListener('click', e=>{ if (e.target === bg) bg.classList.add('hidden'); });
    $('tpSave').addEventListener('click', ()=>{
      const on = boxes().filter(b=>b.checked).map(b=>b.dataset.ptab);
      if (!on.length){ alert('至少保留一个页面，否则左侧栏就空了'); return; }
      // v53.0: 计算器勾选与侧栏一起保存
      const cOn = cboxes().filter(b=>b.checked).map(b=>b.dataset.ctab);
      if (!cOn.length){ alert('计算器至少要保留一个模式'); return; }
      localStorage.setItem('oc-side-tabs-v2', JSON.stringify(on));
      localStorage.setItem('oc-calc-tabs', JSON.stringify(cOn));
      this.applySideTabs();
      this.applyCalcTabs();
      this.ensureCalcModeVisible();
      bg.classList.add('hidden');
      // 当前页刚好被关掉 → 落到第一个还显示的页面
      const cur = document.querySelector('#mainTabs .maintab.active');
      if (cur && on.indexOf(cur.dataset.tab) < 0){
        const first = document.querySelector('#mainTabs .maintab:not(.tab-off)');
        if (first) first.click();
      }
    });
  },

  /* ---- v53.0 计算器显示设置（纯视图，不进 .opcalc 备份，和侧栏显隐一个待遇） ---- */
  calcTabKeys(){ return ['futures','options','dual','seller','addon']; },
  calcTabsOn(){
    const all = this.calcTabKeys();
    try{
      const raw = localStorage.getItem('oc-calc-tabs');
      if (!raw) return all.slice();               // 没设过 = 全开
      const arr = JSON.parse(raw);
      if (!Array.isArray(arr)) return all.slice();
      const on = all.filter(k => arr.indexOf(k) >= 0);
      return on.length ? on : all.slice();        // 空 = 当作没设过，别把计算器清空
    }catch(e){ return all.slice(); }
  },
  /** 只切显隐，不碰当前模式（启动早期调 setMode 会踩到还没初始化的东西） */
  applyCalcTabs(){
    const on = this.calcTabsOn();
    document.querySelectorAll('#calcArea .mode').forEach(el=>{
      el.classList.toggle('off', on.indexOf(el.dataset.mode) < 0);
    });
  },
  /** 当前模式刚好被关掉 → 落到第一个还显示的（保存设置后 / 启动完成后调） */
  ensureCalcModeVisible(){
    const on = this.calcTabsOn();
    if (typeof curMode === 'string' && on.indexOf(curMode) >= 0) return;
    const first = Array.from(document.querySelectorAll('#calcArea .mode'))
      .find(el => on.indexOf(el.dataset.mode) >= 0);
    if (first && typeof setMode === 'function') setMode(first.dataset.mode);
  },

  /* ---- 主 tab 切换 ---- */
  initMainTabs(){
    document.querySelectorAll('#mainTabs .maintab').forEach(t=>{
      t.addEventListener('click', ()=>{
        document.querySelectorAll('#mainTabs .maintab').forEach(x=>x.classList.remove('active'));
        t.classList.add('active');
        const tab = t.dataset.tab;
        localStorage.setItem('oc-last-tab', tab);
        $('calcArea').classList.toggle('hidden', tab !== 'calc');
        if (typeof syncFavCol === 'function') syncFavCol(tab);   // v51.09: 自选列只在开仓计算页出现
        $('fundsArea').classList.toggle('hidden', tab !== 'funds');
        $('equityArea').classList.toggle('hidden', tab !== 'equity');   // v52.0
        if (tab === 'equity' && typeof EqUI !== 'undefined') EqUI.reload();
        const isTradeTab = (tab === 'trades' || tab === 'tradesDual'
                            || tab === 'tradesSeller' || tab === 'tradesFut'
                            || tab === 'tradesSim');   // v55.0 加模拟盘
        $('tradesArea').classList.toggle('hidden', !isTradeTab);
        // 两个交易记录 tab 共用同一套界面, 靠 mode 切换字段与标签
        if (isTradeTab && typeof TradeUI !== 'undefined') {
          TradeUI.setMode(tab === 'tradesFut' ? 'futures'
            : (tab === 'tradesDual' ? 'dual'
              : (tab === 'tradesSeller' ? 'seller'
                : (tab === 'tradesSim' ? 'options_sim' : 'options'))));
        }
        // header 标题随 tab 联动
        const titles = {
          calc:   {t:'期货开仓计算器', s:'风控仓位计算 · 盈亏比决策 · 保证金测算'},
          trades:    {t:'交易记录：期权买方', s:'期权买方代替期货开仓 · 逐笔记录 + 自动汇总'},
          tradesDual:{t:'交易记录：期权双买', s:'call + put 两腿同批次记录 · 逐笔盈亏 · 复盘'},
          tradesSeller:{t:'交易记录：期权卖方', s:'卖出开仓收权利金 · 止盈止损 · 逐笔盈亏'},   // v53.0
          tradesFut: {t:'交易记录：期货模式', s:'期货开平仓逐笔记录 · 持仓汇总 · 复盘笔记'},
          tradesSim: {t:'交易记录：期权买方（模拟盘）', s:'模拟盘专用户 · 虚拟资金 · 不计入实盘统计'},   // v55.0
          funds:  {t:'资金曲线',        s:'期权买方 · 期货 · 期权双买 多策略记录'},
          equity: {t:'账户权益K线',     s:'每日收盘权益 · 日线/月线 · 收盘价口径'}
        };
        // header logo 跟随当前 tab, 与左侧栏图标保持一致
        const logos = {
          calc:   '<svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="#E8EDF2"/><rect x="26" y="10" width="48" height="56" rx="10" fill="none" stroke="#7FA8CC" stroke-width="8"/><rect x="35" y="18" width="30" height="11" rx="3" fill="#E8B255"/><rect x="34" y="34" width="13" height="13" rx="1.5" fill="#7FA8CC"/><rect x="53" y="34" width="13" height="13" rx="1.5" fill="#7FA8CC"/><rect x="34" y="49" width="13" height="13" rx="1.5" fill="#7FA8CC"/><rect x="53" y="49" width="13" height="13" rx="1.5" fill="#7FA8CC"/></svg>',
          trades:    '<svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="#E8EDF2"/><rect x="26" y="36" width="48" height="11" rx="3" fill="#7FA8CC"/><rect x="26" y="53" width="30" height="11" rx="3" fill="#E8B255"/></svg>',
          tradesDual:'<svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="#E8EDF2"/><rect x="22" y="36" width="26" height="11" rx="3" fill="#7FA8CC"/><rect x="52" y="36" width="26" height="11" rx="3" fill="#E8B255"/><rect x="22" y="53" width="56" height="11" rx="3" fill="#7FA8CC" opacity=".55"/></svg>',
          tradesSeller:'<svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="#E8EDF2"/><path d="M50 16 L50 34 M41 26 L50 35 L59 26" fill="none" stroke="#E8B255" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/><rect x="26" y="46" width="48" height="11" rx="3" fill="#7FA8CC"/></svg>',
          tradesFut: '<svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="#E8EDF2"/><rect x="26" y="36" width="30" height="11" rx="3" fill="#E8B255"/><rect x="26" y="53" width="48" height="11" rx="3" fill="#7FA8CC"/></svg>',
          tradesSim: '<svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="#E8EDF2"/><rect x="26" y="36" width="48" height="11" rx="3" fill="#7FA8CC" opacity=".5"/><rect x="26" y="53" width="30" height="11" rx="3" fill="#7FA8CC" opacity=".5"/><circle cx="72" cy="26" r="14" fill="none" stroke="#E8B255" stroke-width="6"/><path d="M66 26 L71 31 L79 21" fill="none" stroke="#E8B255" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
          funds:  '<svg viewBox="0 0 100 100" aria-hidden="true"><rect x="16" y="74" width="68" height="8" rx="4" fill="#E8EDF2"/><path d="M25 62 L42 48 L57 57 L74 31" fill="none" stroke="#7FA8CC" stroke-width="11" stroke-linecap="round" stroke-linejoin="round"/><circle cx="75" cy="30" r="7" fill="#E8B255"/></svg>',
          equity: '<svg viewBox="0 0 100 100" aria-hidden="true"><rect x="20" y="30" width="12" height="34" rx="2" fill="none" stroke="#7FA8CC" stroke-width="7"/><rect x="44" y="18" width="12" height="46" rx="2" fill="#E8B255"/><rect x="68" y="40" width="12" height="24" rx="2" fill="none" stroke="#7FA8CC" stroke-width="7"/><rect x="16" y="76" width="68" height="7" rx="3.5" fill="#E8EDF2"/></svg>'
        };
        const ti = titles[tab];
        if (ti) { $('appTitle').textContent = ti.t; $('appSubtitle').textContent = ti.s; }
        if (logos[tab] && $('logoIco')) $('logoIco').innerHTML = logos[tab];
        if (isTradeTab && typeof TradeUI !== 'undefined') TradeUI.refresh();
        if (tab === 'funds' && (!this.monthly.length && !this.yearly.length)) {
          this.refreshAll();
        }
      });
    });
    // 刷新后恢复上次所在页面(默认 calc); v50.99: 只恢复「显示中」的页面, 隐藏了就落到第一个可见页
    const saved = localStorage.getItem('oc-last-tab');
    const on = this.sideTabsOn();
    if (saved && saved !== 'calc' && on.indexOf(saved) >= 0
        && document.querySelector('#mainTabs .maintab[data-tab="' + saved + '"]')) {
      document.querySelector('#mainTabs .maintab[data-tab="' + saved + '"]').click();
    } else {
      const act = document.querySelector('#mainTabs .maintab.active');
      if (act && act.classList.contains('tab-off')) {
        const first = document.querySelector('#mainTabs .maintab:not(.tab-off)');
        if (first) first.click();
      }
    }
    // v51.10: 启动时也要同步一次自选列
    //   ⚠ 原来只有「点 tab」才会调 syncFavCol —— 首屏默认就停在计算器时没人调, 列一直是 hidden,
    //     必须切走再切回才出现。这里按最终激活的页面补一次。
    if (typeof syncFavCol === 'function') {
      const _actTab = document.querySelector('#mainTabs .maintab.active');
      syncFavCol(_actTab ? _actTab.dataset.tab : 'calc');
    }
  },

  /* ---- 策略切换 ---- */
  initStrategySeg(){
    document.querySelectorAll('#stratSeg button').forEach(b=>{
      b.addEventListener('click', ()=>{
        document.querySelectorAll('#stratSeg button').forEach(x=>x.classList.remove('active'));
        b.classList.add('active');
        this.strategy = b.dataset.strategy;
        // 汇总视图是自动计算, 不允许录入
        $('btnAddRecord').classList.toggle('hidden', this.strategy === 'combined');
        this.refreshAll();
      });
    });
  },

  /* ---- 模态框 + 录入 (新增/修改双模式) ---- */
  editing: null,   // null=新增; {year, month}=修改该月记录

  bindWanHints(){
    [['fldInit','wanInit'],['fldEnd','wanEnd'],['fldCF','wanCF'],['fldCash','wanCash']].forEach(([i,h])=>{
      const el = $(i), hint = $(h);
      if (!el || !hint) return;
      const update = ()=>{
        const v = parseFloat(el.value);
        hint.innerHTML = isNaN(v) ? '' : '≈ <b>' + (v/10000).toFixed(2) + '</b> 万';
      };
      el.addEventListener('input', update);
      el.addEventListener('change', update);
    });
  },

  /* 打开录入框: rec=null 新增; rec=对象 修改预填 */
  openModal(rec){
    const d = new Date();
    this.editing = rec ? {year: rec.year, month: rec.month} : null;
    $('modalTitle').textContent = rec ? ('修改 ' + rec.year + '年' + rec.month + '月 记录') : '记录月度权益';
    $('fldYear').value = rec ? rec.year : d.getFullYear();
    $('fldMonth').value = rec ? rec.month : (d.getMonth() + 1);
    $('fldInit').value = rec ? rec.initial_equity : '';
    $('fldEnd').value = rec ? rec.end_equity : '';
    $('fldCF').value = rec ? rec.cash_flow : '';
    $('fldCash').value = rec ? (rec.cash || '') : '';
    $('fldNote').value = rec ? (rec.note||'') : '';
    // 万提示同步
    ['fldInit','fldEnd','fldCF','fldCash'].forEach(i=>{ const e=$(i); e.dispatchEvent(new Event('input')); });
    this.applyAutoInit(rec);
    $('modalBg').classList.remove('hidden');
    setTimeout(()=>{ (rec ? $('fldEnd') : $('fldInit')).focus(); }, 60);
  },

  /* 月初权益自动调取: 严格匹配相邻上一月(y, m-1); 跨年(1月→上年12月)
     缺失(中间断层/第一次)→ 不自动填, 提示手动输入, 不写死 */
  async applyAutoInit(rec){
    const fld = $('fldInit'), hint = $('wanInit');
    fld.removeAttribute('readonly');
    fld.placeholder = '如 100000';
    hint.innerHTML = '';
    if (rec || this.strategy === 'combined') return;
    try {
      const r = await fetchT('/api/funds/records?strategy=' + encodeURIComponent(this.strategy));
      const d = await r.json();
      if (!d.ok || !d.records || !d.records.length) return;   // 第一次, 手动填
      const y = parseInt($('fldYear').value), m = parseInt($('fldMonth').value);
      if (!y || !m || m < 1 || m > 12) return;
      // 严格匹配相邻上月
      let py = y, pm = m - 1;
      if (pm < 1) { pm = 12; py--; }
      const prev = d.records.find(x => x.year === py && x.month === pm);
      if (prev) {
        fld.value = prev.end_equity;
        fld.setAttribute('readonly', 'readonly');
        fld.placeholder = '';
        hint.innerHTML = '≈ <b>' + (prev.end_equity/10000).toFixed(2) + '</b> 万 · <span class="auto">自动取自 ' + prev.year + '/' + String(prev.month).padStart(2,'0') + ' 月末权益</span>';
      } else {
        // 缺失相邻记录 → 不自动填, 提示手动
        hint.innerHTML = '<span class="auto">⚠ 缺少 ' + py + '/' + String(pm).padStart(2,'0') + ' 记录，请手动输入月初权益</span>';
      }
    } catch (e) { /* 静默, 允许手动填 */ }
  },

  /* ---- 导出备份: 优先系统"另存为"对话框(可自选保存位置), 不支持则回退自动下载 ---- */
  async exportBackup(){
    try {
      const r = await fetchT('/api/funds/export');
      const d = await r.json();
      if (!d.ok) { alert('导出失败：' + (d.error||'')); return; }
      // 备份含五部分: 资金曲线 / 期货+期权交易记录 / 监控池 / 复盘笔记 / 计算器最近方案
      const nRec = (d.records||[]).length;
      const nTrd = (d.trades||[]).length;
      const nPool = (d.trade_pools||[]).length;
      const nRev = (d.trade_reviews||[]).length;
      const plans = plansSnapshot();          // v50.57: 方案在 localStorage, 由前端一并打包
      const nPlan = plans.futures.length + plans.options.length;
      const total = nRec + nTrd + nPool + nRev + nPlan;
      if (!total) { alert('当前没有可导出的数据（资金曲线 / 交易记录 / 监控池 / 复盘笔记 / 最近方案均为空）'); return; }
      d.plans = plans;
      const summary = '资金曲线 ' + nRec + ' 条 · 交易记录 ' + nTrd + ' 条 · 监控池 ' + nPool
        + ' 条 · 复盘 ' + nRev + ' 条 · 最近方案 ' + nPlan + ' 组';
      const blob = new Blob([JSON.stringify(d, null, 2)], {type:'application/json'});
      const now = new Date();
      const pad = n=>String(n).padStart(2,'0');
      const fname = 'OpenCalc备份_' + now.getFullYear() + pad(now.getMonth()+1) + pad(now.getDate()) + '_' + pad(now.getHours()) + pad(now.getMinutes()) + '.opcalc';
      // 优先: 系统保存对话框 (Chrome 桌面版支持, 可自选保存位置)
      if (window.showSaveFilePicker) {
        try {
          const handle = await window.showSaveFilePicker({
            suggestedName: fname,
            types: [{ description: 'OpenCalc 备份文件', accept: {'application/json': ['.opcalc', '.json']} }],
          });
          const writable = await handle.createWritable();
          await writable.write(blob);
          await writable.close();
          alert('✅ 已导出 → ' + handle.name + '\n' + summary + '\n请把该文件拷贝到新电脑，用「导入」恢复。');
          return;
        } catch (err) {
          if (err && err.name === 'AbortError') return;   // 用户点了取消
          /* 其他错误 → 回退自动下载 */
        }
      }
      // 回退: 自动下载到浏览器默认下载目录
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = fname;
      document.body.appendChild(a);
      a.click();
      setTimeout(()=>{ URL.revokeObjectURL(a.href); a.remove(); }, 200);
      alert('✅ 已导出 → ' + fname + '\n' + summary + '\n文件已保存到浏览器默认「下载」目录，如需自选位置请使用新版弹窗。');
    } catch (e) {
      alert('导出失败：' + e);
    }
  },

  /* ---- 导入备份: 读取 .opcalc 文件并恢复 ---- */
  importBackup(file){
    if (!file) return;
    const reader = new FileReader();
    reader.onload = async ()=>{
      try {
        const payload = JSON.parse(reader.result);
        const r = await fetchT('/api/funds/import', {method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify(payload)});
        const d = await r.json();
        if (!d.ok) { alert('导入失败：' + (d.error||'备份文件格式不正确')); return; }
        const nPlan = plansRestore(payload.plans);      // v50.57: 方案在前端 localStorage, 这里单独写回
        alert((d.failed ? ('⚠ 导入完成：成功 ' + d.imported + ' 条，失败 ' + d.failed + ' 条')
                        : ('✅ 导入成功：共 ' + d.imported + ' 条'))
          + '（资金曲线 + 期货/期权交易记录 + 监控池 + 复盘笔记，同主键覆盖合并）'
          + (nPlan ? '\n计算器最近方案：' + nPlan + ' 组已恢复' : '')
          + (d.strategies && d.strategies.length ? '\n资金曲线策略：' + d.strategies.join('、') : '')
          + failNotice(d));
        this.refreshAll();
        if (typeof TradeUI !== 'undefined' && TradeUI.refresh) TradeUI.refresh();   // 交易记录页同步刷新
      } catch (e) {
        alert('导入失败：文件不是有效的备份文件（' + e.message + '）');
      }
    };
    reader.onerror = ()=>alert('读取文件失败');
    reader.readAsText(file, 'utf-8');
  },

  /* ---- 数据位置设置: 指向网盘文件夹, 换电脑不丢 ---- */
  async openDataDir(){
    try {
      const r = await fetchT('/api/funds/data-info');
      const d = await r.json();
      if (!d.ok) return;
      $('setCurDir').textContent = d.data_dir;
      $('setCurCnt').textContent = d.record_count;
      $('setDir').value = d.data_dir;
      // 数据落在软件目录内 → 醒目警告(更新软件会连数据一起删)
      const risk = $('setRisk');
      if (d.risky) { $('setRiskApp').textContent = d.app_dir; risk.classList.remove('hidden'); }
      else { risk.classList.add('hidden'); }
      // 自动备份信息
      $('setBkDir').textContent = d.backup_dir || '—';
      $('setBkCnt').textContent = d.backup_count || 0;
      $('setBkLast').textContent = d.last_backup
        ? '（最近 ' + new Date(d.last_backup.mtime*1000).toLocaleString('zh-CN', {hour12:false}) + '）' : '';
      $('setMigrateSafe').style.display = d.risky ? '' : 'none';
      $('setBg').classList.remove('hidden');
      this.loadBackups();                      // 备份列表(含每份的条数 + 恢复按钮)
      setTimeout(()=>$('setDir').focus(), 60);
    } catch (e) {
      alert('读取数据位置失败：' + e);
    }
  },

  // 立即手动备份一份
  async backupNow(){
    try {
      const r = await fetchT('/api/funds/backup', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
      const d = await r.json();
      if (d.ok) { this.openDataDir(); }
      else { alert('备份失败：' + (d.error||'')); }
    } catch (e) { alert('备份失败：' + e); }
  },

  /* ---- 备份列表: 展示每份快照的时间/条数, 支持一键恢复 ---- */
  async loadBackups(){
    const box = $('setBkList');
    if (!box) return;
    box.innerHTML = '<div style="padding:10px;color:var(--sub);font-size:12.5px">读取中…</div>';
    try {
      const d = await (await fetchT('/api/funds/backups')).json();
      const list = d.backups || [];
      if (!list.length) {
        box.innerHTML = '<div style="padding:12px;color:var(--sub);font-size:12.5px">还没有备份（做一次增删改就会自动生成）</div>';
        return;
      }
      box.innerHTML = list.map((b, i) => {
        const t = new Date(b.mtime * 1000).toLocaleString('zh-CN', {hour12:false});
        const info = (b.records == null) ? '' :
          ('资金 ' + b.records + ' 条 · 交易 ' + (b.trades==null?'?':b.trades) + ' 条');
        // v50.75: 显示这份备份「是在哪次变更之后」存的, 恢复前一眼看清要退到哪一步
        const chgTxt = b.reason ? (b.reason + (b.detail ? '（' + b.detail + '）' : '')) : '无变更说明（旧备份）';
        const chg = b.reason
          ? '<div class="bk-chg" title="' + escHtml(chgTxt) + '">' + escHtml(b.reason) + (b.detail ? ' <span class="bk-dt">' + escHtml(b.detail) + '</span>' : '') + '</div>'
          : '<div class="bk-chg bk-none">— 无变更说明（旧备份）</div>';
        return '<div class="bk-row' + (i ? ' sep' : '') + '">'
          + '<span style="flex:1;min-width:0">'
          + '<b style="font-size:12.5px">' + t + '</b>'
          + (i === 0 ? ' <span style="color:var(--accent);font-size:11.5px">最新</span>' : '')
          + (b.version_name ? ' <span class="bk-ver">' + escHtml(b.version_name) + '</span>' : '')
          + chg
          + '<div style="color:var(--sub);font-size:11.5px">' + info + '</div>'
          + '</span>'
          + '<button class="btn xs" data-bkrestore="' + escHtml(b.name) + '">恢复</button>'
          + '</div>';
      }).join('');
      box.querySelectorAll('[data-bkrestore]').forEach(btn => {
        const b = list.find(x => x.name === btn.dataset.bkrestore);
        btn.addEventListener('click', () => this.restoreBackup(btn.dataset.bkrestore, b));
      });
    } catch (e) {
      box.innerHTML = '<div style="padding:10px;color:var(--sub);font-size:12.5px">读取备份失败：' + e + '</div>';
    }
  },

  async restoreBackup(name, info){
    const t = info && info.mtime ? new Date(info.mtime * 1000).toLocaleString('zh-CN', {hour12:false}) : '';
    let lines = ['⚠ 将用这份备份【覆盖当前数据】：', name];
    if (t) lines.push('备份时间：' + t);
    // 变更说明: 让用户恢复前就知道会退回到「哪一步之后」
    if (info && info.reason) lines.push('最后变更：' + info.reason + (info.detail ? '（' + info.detail + '）' : ''));
    else lines.push('最后变更：无说明（旧备份）');
    if (info && info.records != null) lines.push('内含：资金 ' + info.records + ' 条 · 交易 ' + (info.trades==null?'?':info.trades) + ' 条');
    // v50.78: 恢复前先列出「这份备份与现在的差异」——少了几条/多了几条, 恢复前就看清
    //   ⚠ 差异取不到(备份损坏/权限)不能挡住恢复, 静默跳过这一段
    try {
      const d = await (await fetchT('/api/funds/backup-diff?name=' + encodeURIComponent(name))).json();
      if (d.ok && d.lines && d.lines.length) lines = lines.concat(['', '与现在的差异：'], d.lines);
      else if (d.ok === false && d.error) lines.push('', '（差异读取失败：' + d.error + '）');
    } catch (e) { /* 不阻断 */ }
    lines.push('', '当前的数据会先自动备份一份，所以还能再退回来。', '', '确定恢复吗？');
    if (!confirm(lines.join('\n'))) return;
    try {
      const r = await fetchT('/api/funds/restore', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({name})}, 30000);
      const d = await r.json();
      if (!d.ok) { alert('恢复失败：' + (d.error||'')); return; }
      alert('✅ 已恢复\n\n资金曲线 ' + d.records + ' 条 · 交易记录 ' + d.trades + ' 条 · 监控池 ' + d.pools + ' 条');
      this.openDataDir();
      this.refreshAll();
    } catch (e) { alert('恢复失败：' + e); }
  },

  /* ---- 内置文件夹浏览器(不依赖 COM/tkinter, 原生对话框在部分机器上会静默失败) ---- */
  async browseDataDir(){
    $('pickBg').classList.remove('hidden');
    await this.pickLoad($('setDir').value.trim() || '');
  },

  async pickLoad(path){
    try {
      const d = await (await fetchT('/api/fs/list?path=' + encodeURIComponent(path || ''))).json();
      if (!d.ok && d.error) { /* 目录读不了也照样展示盘符, 不静默 */ }
      this.pickCur = d.path || '';
      $('pickPath').value = this.pickCur;
      // 盘符快捷区
      // ⚠ 必须转义: 这些字符串直接拼进属性与标签体(目录名来自文件系统, 可能含 " 或 <img onerror>)
      $('pickDrives').innerHTML = (d.drives || []).map(function (dr) {
        return '<button class="btn xs" data-pickdrive="' + escHtml(dr) + '">' + escHtml(dr) + '</button>';
      }).join('');
      $('pickDrives').querySelectorAll('[data-pickdrive]').forEach(btn => {
        btn.addEventListener('click', () => this.pickLoad(btn.dataset.pickdrive));
      });
      // 目录列表
      const rows = (d.dirs || []).map(function (n) {
        return '<div data-pickdir="' + escHtml(n) + '" style="display:flex;align-items:center;gap:8px;padding:7px 10px;'
          + 'border-bottom:1px solid var(--line);cursor:pointer">📁 <span style="flex:1">' + escHtml(n) + '</span></div>';
      });
      $('pickList').innerHTML = rows.length ? rows.join('')
        : '<div style="padding:12px;color:var(--sub);font-size:12.5px">'
          + (d.error ? ('读取失败：' + escHtml(d.error)) : '该目录下没有子文件夹') + '</div>';
      $('pickList').querySelectorAll('[data-pickdir]').forEach(el => {
        el.addEventListener('click', () => this.pickLoad(this.pickJoin(this.pickCur, el.dataset.pickdir)));
        el.addEventListener('dblclick', () => this.pickLoad(this.pickJoin(this.pickCur, el.dataset.pickdir)));
      });
    } catch (e) {
      $('pickList').innerHTML = '<div style="padding:12px;color:var(--sub);font-size:12.5px">读取失败：' + escHtml(e) + '</div>';
    }
  },

  pickJoin(base, name){
    if (!base) return name;
    const sep = (base.indexOf('\\') >= 0) ? '\\' : '/';
    return base.replace(/[\\/]+$/, '') + sep + name;
  },

  // 一键迁出: 把数据挪到软件目录之外的推荐位置(后端算好, 避免前端拼路径出错)
  async migrateOutOfAppDir(){
    let suggested = '';
    try {
      suggested = (await (await fetchT('/api/funds/data-info')).json()).suggest_dir || '';
    } catch (e) { /* 下面兜底 */ }
    if (!suggested) { alert('未能自动推荐安全位置，请在下面手动填写一个软件目录之外的路径。'); return; }
    if (!confirm('将把数据迁移到下面这个位置（软件目录之外，更新软件不会影响）：\n\n' + suggested + '\n\n确定继续吗？')) return;
    try {
      const r = await fetchT('/api/funds/data-dir', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({dir: suggested})}, 30000);
      const d = await r.json();
      if (d.ok) {
        alert('✅ 已迁出到：\n' + d.data_dir + '\n\n共迁移 ' + d.migrated + ' 条记录。\n以后更新软件不会再动到这份数据。' + failNotice(d));
        this.openDataDir();
        this.refreshAll();
      } else {
        alert('迁出失败：' + (d.error||''));
      }
    } catch (e) { alert('迁出失败：' + e); }
  },

  async clearAllRecords(){
    // ⚠ v50.77 修正文案: 这里**只删资金曲线(records)**, 交易记录/监控池/复盘都不动。
    //   原文案写「所有数据将被永久删除」是错的 —— 容易被误解成交易记录也没了。
    if (!confirm('⚠ 确定要清除【资金曲线】的全部月度记录吗？\n\n'
      + '· 影响范围：所有策略的月度记录（期初/期末权益、出入金、备注）\n'
      + '· 不受影响：交易记录、监控池、复盘笔记都不会动\n\n'
      + '此操作不可恢复，建议先「⬆ 导出备份」再清除。')) return;
    if (!confirm('再次确认：资金曲线的全部月度记录将被永久删除（不可恢复）！\n\n'
      + '交易记录 / 监控池 / 复盘不受影响。')) return;
    try {
      const r = await fetchT('/api/funds/clear-all', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
      const d = await r.json();
      if (d.ok) {
        alert('✅ 已清除全部 ' + d.remaining + ' 条记录');
        this.refreshAll();
      } else {
        alert('清除失败：' + (d.error||''));
      }
    } catch (e) {
      alert('清除失败：' + e);
    }
  },

  async saveDataDir(){
    const dir = $('setDir').value.trim();
    if (!dir) { alert('请输入数据目录路径'); return; }
    try {
      // ⚠ 若目标目录落在软件目录内, 明确警告(否则用户又把数据放进会被更新的位置)
      try {
        const info = await (await fetchT('/api/funds/data-info')).json();
        const norm = (p) => String(p||'').replace(/\//g,'\\').replace(/\\+$/,'').toLowerCase();
        const t = norm(dir), a = norm(info.app_dir);
        if (a && (t === a || t.startsWith(a + '\\'))) {
          if (!confirm('⚠ 这个目录在软件自己的文件夹里面：\n' + dir + '\n\n以后更新软件（替换/清理该文件夹）会把记录一起删掉。\n\n确定还要用这里吗？')) return;
        }
      } catch (e) { /* 校验失败不阻断 */ }
      const r = await fetchT('/api/funds/data-dir', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({dir})});
      const d = await r.json();
      if (!d.ok) { alert('设置失败：' + (d.error||'')); return; }
      alert(d.status === 'same'
        ? '当前已是该位置，无需迁移。'
        : '✅ 已迁移 ' + d.migrated + ' 条记录到：\n' + d.data_dir + '\n\n以后数据都保存在这里，网盘会自动同步。' + failNotice(d));
      $('setBg').classList.add('hidden');
      this.refreshAll();
    } catch (e) {
      alert('设置失败：' + e);
    }
  },

  initModal(){
    const close = ()=>$('modalBg').classList.add('hidden');
    $('btnAddRecord').addEventListener('click', ()=>{
      if (this.strategy === 'combined') { alert('汇总视图为自动计算结果，请在 期权买方 / 期货 / 期权双买 下录入'); return; }
      this.openModal(null);
    });
    $('btnCancel').addEventListener('click', close);
    $('modalBg').addEventListener('click', e=>{ if (e.target===$('modalBg')) close(); });
    $('btnSave').addEventListener('click', ()=>this.saveRecord());
    // 切换年月后重新自动调取月初权益
    $('fldYear').addEventListener('change', ()=>this.applyAutoInit(null));
    $('fldMonth').addEventListener('change', ()=>this.applyAutoInit(null));
    // 导出 / 导入
    $('btnExport').addEventListener('click', ()=>this.exportBackup());
    $('btnImport').addEventListener('click', ()=>$('importFile').click());
    $('importFile').addEventListener('change', e=>{
      this.importBackup(e.target.files[0]);
      e.target.value = '';   // 允许重复选择同一文件
    });
    // 数据位置设置
    $('btnDataDir').addEventListener('click', ()=>this.openDataDir());
    $('setCancel').addEventListener('click', ()=>$('setBg').classList.add('hidden'));
    $('setBg').addEventListener('click', e=>{ if (e.target===$('setBg')) $('setBg').classList.add('hidden'); });
    $('setSave').addEventListener('click', ()=>this.saveDataDir());
    $('setBkNow').addEventListener('click', ()=>this.backupNow());
    $('setMigrateSafe').addEventListener('click', ()=>this.migrateOutOfAppDir());
    // 数据安全横幅按钮
    $('dataRiskMigrate').addEventListener('click', ()=>this.migrateOutOfAppDir());
    $('dataRiskLater').addEventListener('click', ()=>$('dataRiskBanner').classList.add('hidden'));
    $('dataRiskClose').addEventListener('click', ()=>{
      sessionStorage.setItem('dataRiskClosed', '1');    // 本次会话不再提示
      $('dataRiskBanner').classList.add('hidden');
    });
    // v50.80: 交易日历年度提醒「知道了」
    if ($('calStaleClose')) $('calStaleClose').addEventListener('click', ()=>{
      sessionStorage.setItem('calStaleClosed', '1');    // 本次会话不再提示
      $('calStaleBanner').classList.add('hidden');
    });
    // 一键清除所有记录
    $('btnClearAll').addEventListener('click', ()=>this.clearAllRecords());
    // 联系作者(侧栏 💬 按钮; v50.61 去掉左下角重复的浮动按钮)
    $('contactClose').addEventListener('click', ()=>$('contactBg').classList.add('hidden'));
    $('contactBg').addEventListener('click', e=>{ if (e.target===$('contactBg')) $('contactBg').classList.add('hidden'); });
    $('setBrowse').addEventListener('click', ()=>this.browseDataDir());
    // 内置文件夹浏览器
    $('pickCancel').addEventListener('click', ()=>$('pickBg').classList.add('hidden'));
    $('pickBg').addEventListener('click', e=>{ if (e.target===$('pickBg')) $('pickBg').classList.add('hidden'); });
    $('pickUp').addEventListener('click', async ()=>{
      const d = await (await fetchT('/api/fs/list?path=' + encodeURIComponent(this.pickCur || ''))).json();
      this.pickLoad(d.parent || this.pickCur || '');
    });
    $('pickOk').addEventListener('click', ()=>{
      const cur = (this.pickCur || '').trim();
      if (cur) $('setDir').value = cur;
      $('pickBg').classList.add('hidden');
    });
    $('pickPath').addEventListener('keydown', e=>{ if (e.key === 'Enter') this.pickLoad($('pickPath').value); });
    // 月度明细「显示全部 / 收起」
    $('btnShowAllFunds').addEventListener('click', ()=>{
      this.showAllRows = !this.showAllRows;
      this.renderTables();
    });
    // 年月/年份列点击排序: desc ↔ asc 来回切换
    const toggleSort = ()=>{
      this.sortDir = (this.sortDir === 'desc') ? 'asc' : 'desc';
      this.renderTables();
    };
    ['thSortMonthly','thSortYearly'].forEach(id=>{
      const el = $(id);
      if (!el) return;
      el.addEventListener('click', toggleSort);
      // 同步箭头(默认 desc ↓)
      const arrow = el.querySelector('.sort-arrow');
      if (arrow) arrow.textContent = this.sortDir === 'desc' ? '↓' : '↑';
    });
    this.bindWanHints();
  },

  async saveRecord(){
    const strategy = this.strategy === 'combined' ? '期权买方' : this.strategy; // 不可写入汇总
    const year = parseInt($('fldYear').value);
    const month = parseInt($('fldMonth').value);
    const initial_equity = parseFloat($('fldInit').value);
    const end_equity = parseFloat($('fldEnd').value);
    const cash_flow = parseFloat($('fldCF').value || '0');
    const cash = parseFloat($('fldCash').value || '0');
    const note = $('fldNote').value.trim();
    if (!year || !month || !(month>=1 && month<=12) || isNaN(initial_equity) || isNaN(end_equity)) {
      alert('请完整填写：年份/月份/月初权益/本月末权益'); return;
    }
    try {
      const r = await fetchT('/api/funds/records', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({strategy, year, month, initial_equity, end_equity, cash_flow, cash, note})});
      const d = await r.json();
      if (!d.ok) { alert('保存失败：' + (d.error||'未知错误')); return; }
      $('modalBg').classList.add('hidden');
      this.editing = null;
      this.refreshAll();
    } catch (e) {
      alert('保存失败：' + fmtNetError(e));
    }
  },

  async deleteRecord(year, month){
    if (!confirm('确定删除 ' + year + '年' + month + '月 的记录？')) return;
    try {
      const r = await fetchT('/api/funds/records', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({strategy: this.strategy, year, month, action:'delete'})});
      const d = await r.json();
      if (!d.ok) { alert('删除失败：' + (d.error||'')); return; }
      this.refreshAll();
    } catch (e) {
      alert('删除失败：' + e);
    }
  },

  /* ---- 数据获取 ---- */
  // 启动时检查数据是否落在软件目录内: 是则亮红点 + 顶部横幅提醒(更新软件会删数据)
  // ⚠ 用横幅而不是 confirm(): 阻塞对话框会打断用户, 也会卡住自动化测试
  async checkDataSafety(){
    try {
      const d = await (await fetchT('/api/funds/data-info')).json();
      const dot = $('dataRiskDot');
      const banner = $('dataRiskBanner');
      if (d.risky) {
        if (dot) dot.classList.remove('hidden');
        $('btnDataDir').title = '⚠ 数据存在软件目录内，更新软件会删除！点这里迁出';
        if (banner && !sessionStorage.getItem('dataRiskClosed')) {
          $('dataRiskPath').textContent = d.data_dir;
          banner.classList.remove('hidden');
        }
      } else {
        if (dot) dot.classList.add('hidden');
        if (banner) banner.classList.add('hidden');
        $('btnDataDir').title = '把数据存到网盘同步文件夹，换电脑不丢记录';
      }
      // v50.80: 交易日历年度提醒 —— 当年/次年放假安排没录入时, 节假日前后平今/平昨会判错
      const cb = $('calStaleBanner');
      if (cb){
        const miss = d.holiday_missing || [];
        if (miss.length && !sessionStorage.getItem('calStaleClosed')){
          $('calStaleYears').textContent = miss.map(y => y + ' 年').join('、');
          cb.classList.remove('hidden');
          // 两条横幅都有时把这条推到下面, 别叠在一起
          cb.style.top = (banner && !banner.classList.contains('hidden'))
            ? (banner.offsetHeight + 'px') : '0';
        } else {
          cb.classList.add('hidden');
        }
      }
    } catch (e) { /* 静默 */ }
  },

  async refreshAll(){
    const s = this.strategy;
    if (s === 'combined') {
      const [m, y] = await Promise.all([fetchT('/api/funds/combined'), fetchT('/api/funds/dashboard?strategy=combined')]);
      const dm = await m.json(); const dy = await y.json();
      this.monthly = dm.records || [];
      this.yearly = dy.yearly || [];
    } else {
      const [r, y] = await Promise.all([
        fetchT('/api/funds/records?strategy=' + encodeURIComponent(s)),
        fetchT('/api/funds/yearly?strategy=' + encodeURIComponent(s)),
      ]);
      const dr = await r.json(); const dy = await y.json();
      this.monthly = dr.records || [];
      this.yearly = dy.yearly || [];
    }
    this.renderTables();
    this.renderCharts();
    this.loadWithdrawals();
  },

  /* ---- 各策略累计提现(出金) ---- */
  async loadWithdrawals(){
    try {
      const r = await fetchT('/api/funds/withdrawals');
      const d = await r.json();
      if (!d.ok) return;
      const fmt = v => '¥' + Math.round(v).toLocaleString('en-US');
      $('wdAbe').innerHTML = '期权买方 <b>' + fmt(d['期权买方'] || 0) + '</b>';
      $('wdWk').innerHTML = '期货 <b>' + fmt(d['期货'] || 0) + '</b>';
      if ($('wdDual')) $('wdDual').innerHTML = '期权双买 <b>' + fmt(d['期权双买'] || 0) + '</b>';
      $('wdAll').innerHTML = '汇总 <b>' + fmt(d.combined || 0) + '</b>';
    } catch (e) { /* 静默 */ }
  },

  /* ---- 渲染表格 ---- */
  renderTables(){
    this.sortDir = this.sortDir || 'desc';   // 默认最新在顶
    const fmtMoney = v => v==null ? '—' : (v<0?'-':'') + '¥' + Math.abs(Math.round(v)).toLocaleString('en-US');
    const fmtPct = v => v==null ? '—' : (v>=0?'':'−') + (Math.abs(v)*100).toFixed(2) + '%';
    const isCombined = this.strategy === 'combined';
    const titleStr = (this.strategy === 'combined' ? '汇总账户' : this.strategy);

    // 月度明细 (记录多时默认只显示最近 MAX_SHOW 条, 其余隐藏可滚动)
    const tb = document.querySelector('#tblMonthly tbody');
    tb.innerHTML = '';
    const MAX_SHOW = 5;
    // sortDir: 'desc' 最新在顶(默认) / 'asc' 最早在顶
    const sd = this.sortDir || 'desc';
    const sgn = sd === 'desc' ? -1 : 1;
    const sorted = [...this.monthly].sort((a,b)=> sgn * ((a.year-b.year) || (a.month-b.month)));
    const hasMore = sorted.length > MAX_SHOW;
    for (let i = 0; i < sorted.length; i++) {
      const r = sorted[i];
      const tr = document.createElement('tr');
      const cls = r.monthly_pnl >= 0 ? 'pos' : 'neg';
      tr.innerHTML =
        '<td>' + r.year + '/' + String(r.month).padStart(2,'0') + '</td>' +
        '<td class="num">' + fmtMoney(r.initial_equity) + '</td>' +
        '<td class="num">' + fmtMoney(r.end_equity) + '</td>' +
        '<td class="num">' + (r.cash_flow ? (r.cash_flow>=0?'+':'') + fmtMoney(r.cash_flow) : '¥0') + '</td>' +
        '<td class="num">' + (r.cash ? fmtMoney(r.cash) : '¥0') + '</td>' +
        '<td class="num ' + cls + '">' + fmtMoney(r.monthly_pnl) + '</td>' +
        '<td class="num ' + cls + '">' + fmtPct(r.month_return_rate) + '</td>' +
        '<td>' + (r.note ? r.note.replace(/[<>&]/g, s=>s==='<'?'&lt;':s==='>'?'&gt;':'&amp;') : '') + '</td>' +
        (isCombined ? '<td class="actions"></td>' :
         '<td class="actions">' +
           '<button class="btn sm" data-edit="' + r.year + ',' + r.month + '">修改</button>' +
           '<button class="btn danger sm" data-del="' + r.year + ',' + r.month + '">删除</button>' +
         '</td>');
      // 记录多时: 降序 → 隐藏末尾旧记录(索引 >= MAX_SHOW); 升序 → 隐藏开头旧记录(索引 < length-MAX_SHOW)
      if (hasMore && !this.showAllRows) {
        const hidden = sd === 'desc' ? (i >= MAX_SHOW) : (i < sorted.length - MAX_SHOW);
        if (hidden) tr.classList.add('hidden');
      }
      tb.appendChild(tr);
    }
    $('monthlyTitle').textContent = titleStr + ' · 月度明细';
    $('monthlyEmpty').classList.toggle('hidden', sorted.length > 0);
    // 「显示全部 / 收起」按钮
    $('btnShowAllFunds').classList.toggle('hidden', !hasMore);
    $('btnShowAllFunds').textContent = this.showAllRows ? '收起' : ('显示全部 ' + (sorted.length - MAX_SHOW) + ' 条');
    if (!isCombined) {
      tb.querySelectorAll('button[data-edit]').forEach(b=>{
        b.addEventListener('click', ()=>{
          const [y, m] = b.dataset.edit.split(',').map(Number);
          const rec = this.monthly.find(x=>x.year===y && x.month===m);
          if (rec) this.openModal(rec);
        });
      });
      tb.querySelectorAll('button[data-del]').forEach(b=>{
        b.addEventListener('click', ()=>{
          const [y, m] = b.dataset.del.split(',').map(Number);
          this.deleteRecord(y, m);
        });
      });
    }

    // 年度汇总
    const tb2 = document.querySelector('#tblYearly tbody');
    tb2.innerHTML = '';
    const sorted2 = [...this.yearly].sort((a,b)=> sgn * (a.year-b.year));
    for (const r of sorted2) {
      const cls = r.yearly_pnl >= 0 ? 'pos' : 'neg';
      const tr = document.createElement('tr');
      tr.innerHTML =
        '<td>' + r.year + '</td>' +
        '<td class="num">' + fmtMoney(r.initial_equity) + '</td>' +
        '<td class="num">' + fmtMoney(r.end_equity) + '</td>' +
        '<td class="num">' + fmtMoney(r.total_cash_flow) + '</td>' +
        '<td class="num ' + cls + '">' + fmtMoney(r.yearly_pnl) + '</td>' +
        '<td class="num ' + cls + '">' + fmtPct(r.annualized_return_rate) + '</td>' +
        '<td class="num">' + (r.month_count||'') + '</td>';
      tb2.appendChild(tr);
    }
    $('yearlyTitle').textContent = titleStr + ' · 年度汇总';
    $('yearlyEmpty').classList.toggle('hidden', sorted2.length > 0);

    // 图表标题
    $('chartMonthlyTitle').textContent = titleStr + ' · 月收益图';
    $('chartYearlyTitle').textContent = titleStr + ' · 年盈亏分析';
    // 同步排序箭头
    const arrow = sd === 'desc' ? '↓' : '↑';
    ['thSortMonthly','thSortYearly'].forEach(id=>{
      const a = $(id) && $(id).querySelector('.sort-arrow');
      if (a) a.textContent = arrow;
    });
  },

  /* ---- 渲染图表 ---- */
  renderCharts(){
    if (typeof Chart === 'undefined') {
      console.warn('Chart.js 未加载'); return;
    }
    // 月收益图：柱(本月末权益, 本月盈亏) + 折线(本月收益率, 右轴)
    const sorted = [...this.monthly].sort((a,b)=> (a.year-b.year) || (a.month-b.month));
    const labels = sorted.map(r=> r.year + '/' + String(r.month).padStart(2,'0'));
    const equity = sorted.map(r=> r.end_equity);
    const pnl = sorted.map(r=> r.monthly_pnl);
    const rate = sorted.map(r=> r.month_return_rate * 100);  // 百分比

    if (this.chartMonthly) this.chartMonthly.destroy();
    const ctxM = $('chartMonthly').getContext('2d');
    this.chartMonthly = new Chart(ctxM, {
      type: 'bar',
      plugins: [valueLabelPlugin],
      data: {
        labels,
        datasets: [
          {label: '本月末权益', data: equity, backgroundColor: 'rgba(165,138,224,.9)', borderRadius: 6, order: 2, yAxisID: 'y'},
          {label: '本月盈亏',  data: pnl,    backgroundColor: 'rgba(231,143,181,.9)', borderRadius: 6, order: 2, yAxisID: 'y'},
          {label: '本月收益率(%)', data: rate, type: 'line', borderColor: '#e2c985', backgroundColor: '#e2c985',
            tension: 0.35, pointRadius: 4, borderWidth: 2.5, order: 1, yAxisID: 'y1'},
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: {display: false},
          tooltip: {intersect: false, mode: 'index', titleFont: {size: cssFz('--fz-chart2',14)}, bodyFont: {size: cssFz('--fz-chart',13)},
            callbacks: {label: ctx=> ctx.dataset.label + ': ' + ctx.formattedValue + (ctx.dataset.label.includes('%')?'%':'')}},
        },
        scales: {
          y:  {position:'left',  grid:{color:cssClr('--chart-grid','rgba(150,205,175,.12)')}, ticks:{color:cssClr('--chart-tick','#9db3a2'), font:{size: cssFz('--fz-chart',13)}, callback:v=>v.toLocaleString()}},
          y1: {position:'right', grid:{display:false},            ticks:{color:'#e2c985', font:{size: cssFz('--fz-chart',13)}, callback:v=>v.toFixed(0)+'%'}},
          x:  {grid:{display:false}, ticks:{color:cssClr('--chart-tick','#9db3a2'), font:{size: cssFz('--fz-chart',13)}, autoSkip: true, maxRotation: 0}},
        },
      },
    });

    // 年盈亏分析：柱(年末权益, 年度总盈亏) + 折线(年化收益率, 右轴)
    const sortedY = [...this.yearly].sort((a,b)=>a.year-b.year);
    const labelsY = sortedY.map(r=> String(r.year));
    const endEq = sortedY.map(r=> r.end_equity);
    const yPnl  = sortedY.map(r=> r.yearly_pnl);
    const yRate = sortedY.map(r=> r.annualized_return_rate * 100);

    if (this.chartYearly) this.chartYearly.destroy();
    const ctxY = $('chartYearly').getContext('2d');
    this.chartYearly = new Chart(ctxY, {
      type: 'bar',
      plugins: [valueLabelPlugin],
      data: {
        labels: labelsY,
        datasets: [
          {label: '年末权益',   data: endEq, backgroundColor: 'rgba(165,138,224,.9)', borderRadius: 6, order: 2, yAxisID: 'y'},
          {label: '年度总盈亏', data: yPnl,  backgroundColor: 'rgba(231,143,181,.9)', borderRadius: 6, order: 2, yAxisID: 'y'},
          {label: '年化收益率(%)', data: yRate, type: 'line', borderColor: '#e2c985', backgroundColor: '#e2c985',
            tension: 0.35, pointRadius: 5, borderWidth: 2.5, order: 1, yAxisID: 'y1'},
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: {display: false},
          tooltip: {intersect: false, mode: 'index', titleFont: {size: cssFz('--fz-chart2',14)}, bodyFont: {size: cssFz('--fz-chart',13)},
            callbacks: {label: ctx=> ctx.dataset.label + ': ' + ctx.formattedValue + (ctx.dataset.label.includes('%')?'%':'')}},
        },
        scales: {
          y:  {position:'left',  grid:{color:cssClr('--chart-grid','rgba(150,205,175,.12)')}, ticks:{color:cssClr('--chart-tick','#9db3a2'), font:{size: cssFz('--fz-chart',13)}, callback:v=>v.toLocaleString()}},
          y1: {position:'right', grid:{display:false},            ticks:{color:'#e2c985', font:{size: cssFz('--fz-chart',13)}, callback:v=>v.toFixed(0)+'%'}},
          x:  {grid:{display:false}, ticks:{color:cssClr('--chart-tick','#9db3a2'), font:{size: cssFz('--fz-chart',13)}}},
        },
      },
    });

    // v50.73: 图表重建后把「被点掉的系列」恢复回去(否则换策略/改字号档位后一律弹回来)
    this.restoreLegend('monthly', this.chartMonthly);
    this.restoreLegend('yearly',  this.chartYearly);
  },

  /* ==== v50.73 图例点击显示 / 隐藏系列(柱 / 折线) ==== */

  // 缩略图与放大图分别属于哪个 kind
  legendEl(kind){
    return $(kind === 'monthly' ? 'chartMonthlyLegend' : 'chartYearlyLegend');
  },

  // off 集合 → 图表: 隐藏数据集; 折线藏了收右轴, 两根柱都藏了收左轴
  applyLegendVis(chart, off, doUpdate){
    if (!chart) return;
    chart.data.datasets.forEach((ds, i)=> chart.setDatasetVisibility(i, !off.has(i)));
    const sc = chart.options.scales || {};
    if (sc.y)  sc.y.display  = !(off.has(0) && off.has(1));
    if (sc.y1) sc.y1.display = !off.has(2);
    if (doUpdate !== false) chart.update();
  },

  // 图例项的「已关闭」外观 + 悬停提示
  paintLegend(el, off){
    if (!el) return;
    el.querySelectorAll('.lg[data-ds]').forEach(it=>{
      const i = parseInt(it.dataset.ds, 10);
      const isOff = off.has(i);
      it.classList.toggle('off', isOff);
      it.title = (isOff ? '点击显示' : '点击隐藏') + '「' + (it.textContent || '').trim() + '」';
    });
  },

  // 图表刚重建完 → 把外观与可见性都对回 off 集合
  restoreLegend(kind, chart){
    const off = this.legendOff[kind];
    this.paintLegend(this.legendEl(kind), off);
    if (off.size) this.applyLegendVis(chart, off);
  },

  // 挂点击(keydown 也支持)。⚠ 弹窗图例每次 innerHTML 重建 → 每次都要重挂
  bindLegend(el, kind){
    if (!el) return;
    el.querySelectorAll('.lg[data-ds]').forEach(it=>{
      const i = parseInt(it.dataset.ds, 10);
      if (it.dataset.wired) return;
      it.dataset.wired = '1';
      const fire = ()=> this.toggleDs(kind, i);
      it.addEventListener('click', fire);
      it.addEventListener('keydown', e=>{
        if (e.key === 'Enter' || e.key === ' '){ e.preventDefault(); fire(); }
      });
    });
  },

  toggleDs(kind, i){
    const off = this.legendOff[kind];
    if (off.has(i)) off.delete(i); else off.add(i);
    // 缩略图
    this.applyLegendVis(kind === 'monthly' ? this.chartMonthly : this.chartYearly, off);
    this.paintLegend(this.legendEl(kind), off);
    // 放大图开着且是同一张 → 一起跟着切
    if (this.chartZoom && this.zoomKind === kind){
      this.applyLegendVis(this.chartZoom, off);
      this.paintLegend($('chartZoomLegend'), off);
    }
  },

  /* ---- 图表放大: 弹出大图查看 (v50.69 加了左右滑动滑块) ---- */
  initZoom(){
    document.querySelectorAll('.zoombtn').forEach(b=>{
      b.addEventListener('click', ()=>this.openChartZoom(b.dataset.zoom));
    });
    $('chartZoomClose').addEventListener('click', ()=>this.closeChartZoom());
    $('chartZoomBg').addEventListener('click', e=>{ if (e.target===$('chartZoomBg')) this.closeChartZoom(); });
    window.addEventListener('keydown', e=>{ if (e.key==='Escape') this.closeChartZoom(); });
    // 滑块 → 图表横向滚动
    const bar = $('zoomPan');
    if (bar) bar.addEventListener('input', ()=>{
      const sc = $('zoomScroll');
      if (sc) sc.scrollLeft = parseInt(bar.value, 10) || 0;
    });
    // 鼠标拖 / 触控板滚动 / 缩放窗口 → 滑块跟着走
    const sc = $('zoomScroll');
    if (sc) sc.addEventListener('scroll', ()=>{
      const b = $('zoomPan');
      if (b && !b.classList.contains('hidden')) b.value = String(Math.round(sc.scrollLeft));
    });
    window.addEventListener('resize', ()=>{
      if ($('chartZoomBg') && !$('chartZoomBg').classList.contains('hidden')) this.renderZoomChart();
    });
  },

  openChartZoom(kind){
    const isMonthly = kind === 'monthly';
    const isCombined = this.strategy === 'combined';
    const titleStr = isCombined ? '汇总账户' : this.strategy;
    $('chartZoomTitle').textContent = titleStr + ' · ' + (isMonthly ? '月收益图' : '年盈亏分析');
    const leg1 = m => '<span class="lg" data-ds="0" role="button" tabindex="0"><i style="background:#a58ae0"></i>' + m[0] + '</span>'
                    + '<span class="lg" data-ds="1" role="button" tabindex="0"><i style="background:#e78fb5"></i>' + m[1] + '</span>'
                    + '<span class="lg" data-ds="2" role="button" tabindex="0"><i style="background:#e2c985"></i>' + m[2] + '</span>';
    $('chartZoomLegend').innerHTML = isMonthly
      ? leg1(['本月末权益（扣掉出入金之后）', '本月盈亏', '本月收益率（折线，右轴）'])
      : leg1(['年末权益', '年度总盈亏', '年化收益率（折线，右轴）']);
    this.zoomKind = kind;
    // ⚠ 上面刚重建了 innerHTML → 旧监听器全没了, 必须重挂
    this.bindLegend($('chartZoomLegend'), kind);
    this.paintLegend($('chartZoomLegend'), this.legendOff[kind]);
    $('chartZoomBg').classList.remove('hidden');
    const sc = $('zoomScroll');
    if (sc) sc.scrollLeft = 0;                       // 每次打开都从最左边开始
    // modal 显示后再渲染, 否则 canvas 尺寸为 0
    setTimeout(()=>this.renderZoomChart(), 60);
  },

  closeChartZoom(){
    $('chartZoomBg').classList.add('hidden');
    if (this.chartZoom) { this.chartZoom.destroy(); this.chartZoom = null; }
  },

  /* 数据点多就把画布画宽(每点至少占 zoomPerPoint 像素, 最少铺满容器) →
     超出容器宽度时才出现左右滑动; 滑块范围 = 可滚动的像素数 */
  syncZoomPan(n){
    const sc = $('zoomScroll'), inner = $('zoomInner'), bar = $('zoomPanBar'), bar2 = $('zoomPan');
    if (!sc || !inner || !bar || !bar2) return;
    const per = this.zoomKind === 'monthly' ? 76 : 104;
    const cw = sc.clientWidth || 900;
    inner.style.width = Math.max(cw, Math.round(n * per)) + 'px';
    const max = Math.max(0, inner.offsetWidth - sc.clientWidth);
    bar.classList.toggle('hidden', max <= 2);
    bar2.max = String(max);
    if (parseInt(bar2.value, 10) > max) bar2.value = String(max);
    bar2.value = String(Math.round(sc.scrollLeft));
  },

  renderZoomChart(){
    if (typeof Chart === 'undefined') return;
    const isMonthly = this.zoomKind === 'monthly';
    const labels = isMonthly
      ? [...this.monthly].sort((a,b)=> (a.year-b.year) || (a.month-b.month)).map(r=> r.year + '/' + String(r.month).padStart(2,'0'))
      : [...this.yearly].sort((a,b)=>a.year-b.year).map(r=> String(r.year));
    this.syncZoomPan(labels.length);      // ⚠ 必须在 new Chart 之前定好父容器宽度
    const d1 = isMonthly
      ? [...this.monthly].sort((a,b)=> (a.year-b.year) || (a.month-b.month)).map(r=> r.end_equity)
      : [...this.yearly].sort((a,b)=>a.year-b.year).map(r=> r.end_equity);
    const d2 = isMonthly
      ? [...this.monthly].sort((a,b)=> (a.year-b.year) || (a.month-b.month)).map(r=> r.monthly_pnl)
      : [...this.yearly].sort((a,b)=>a.year-b.year).map(r=> r.yearly_pnl);
    const d3 = isMonthly
      ? [...this.monthly].sort((a,b)=> (a.year-b.year) || (a.month-b.month)).map(r=> r.month_return_rate * 100)
      : [...this.yearly].sort((a,b)=>a.year-b.year).map(r=> r.annualized_return_rate * 100);
    const t1 = isMonthly ? '本月末权益' : '年末权益';
    const t2 = isMonthly ? '本月盈亏' : '年度总盈亏';
    const t3 = isMonthly ? '本月收益率(%)' : '年化收益率(%)';

    if (this.chartZoom) this.chartZoom.destroy();
    const ctx = $('chartZoom').getContext('2d');
    this.chartZoom = new Chart(ctx, {
      type: 'bar',
      plugins: [valueLabelPlugin],
      data: {
        labels,
        datasets: [
          {label: t1, data: d1, backgroundColor: 'rgba(165,138,224,.9)', borderRadius: 6, order: 2, yAxisID: 'y'},
          {label: t2, data: d2, backgroundColor: 'rgba(231,143,181,.9)', borderRadius: 6, order: 2, yAxisID: 'y'},
          {label: t3, data: d3, type: 'line', borderColor: '#e2c985', backgroundColor: '#e2c985',
            tension: 0.35, pointRadius: 6, borderWidth: 3, order: 1, yAxisID: 'y1'},
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: {duration: 400},
        plugins: {
          legend: {display: false},
          valueLabel: {fontSize: cssFz('--fz-chart2',14) + 2},   // 放大图数值标签更大
          tooltip: {intersect: false, mode: 'index', titleFont: {size: cssFz('--fz-chart2',14)}, bodyFont: {size: cssFz('--fz-chart',13)},
            callbacks: {label: ctx=> ctx.dataset.label + ': ' + ctx.formattedValue + (ctx.dataset.label.includes('%')?'%':'')}},
        },
        scales: {
          y:  {position:'left',  grid:{color:cssClr('--chart-grid','rgba(150,205,175,.12)')}, ticks:{color:cssClr('--chart-tick','#9db3a2'), font:{size: cssFz('--fz-chart',13) + 0.5}, callback:v=>v.toLocaleString()}},
          y1: {position:'right', grid:{display:false},            ticks:{color:'#e2c985', font:{size: cssFz('--fz-chart',13) + 0.5}, callback:v=>v.toFixed(0)+'%'}},
          x:  {grid:{display:false}, ticks:{color:cssClr('--chart-tick','#9db3a2'), font:{size: cssFz('--fz-chart',13) + 0.5}, autoSkip: true, maxRotation: 0}},
        },
      },
    });
    // v50.73: 缩略图里点掉的系列, 放大看也该是关着的(共用同一份 legendOff)
    this.restoreLegend(this.zoomKind, this.chartZoom);
  },

  init(){
    this.initSideTabs();   // v50.99: 先按偏好隐藏入口, 再恢复上次页面(才能判断该页是否被隐藏)
    this.initMainTabs();
    this.initStrategySeg();
    this.initModal();
    this.initZoom();
    // v50.73: 两个缩略图的图例(静态 DOM, 挂一次就够); 弹窗图例每次开图时重建 → 在那里挂
    this.bindLegend(this.legendEl('monthly'), 'monthly');
    this.bindLegend(this.legendEl('yearly'),  'yearly');
  },
};

/* ============================================================
   v51.15 账户K线（日线/月线）
   · 数据 = 每天手录的「收盘权益」（收盘价口径，非结算价）
   · 指标 = 今日/昨收/可用/月内高低/累计盈亏(剔除出入金)/最大回撤/仓位占比(成本口径)
   · 图 = Canvas 自绘：日线无影线(实体=昨收→今收)、月线带影线(高低=月内极值)
   ============================================================ */
const EqUI = {
  period: 'day',
  data: null,
  selDate: '',
  hover: -1,
  // 净值曲线开关（记在本地，下次打开保持）
  showNav: (function(){ try { return localStorage.getItem('oc-eq-nav') !== '0'; } catch (e) { return true; } })(),
  posHover: -1,        // 仓位占比副图：鼠标悬停的那根（-1 = 没悬停）
  _loading: false,

  init(){
    const seg = $('eqPeriodSeg');
    if (seg) seg.addEventListener('click', e => {
      const b = e.target.closest('.fee-opt');
      if (!b) return;
      this.setPeriod(b.dataset.p);
    });
    if ($('btnEqRecord')) $('btnEqRecord').addEventListener('click', () => this.openModal());
    if ($('btnEqDelete')) $('btnEqDelete').addEventListener('click', () => this.del());
    if ($('eqModalX')) $('eqModalX').addEventListener('click', () => this.closeModal());
    if ($('eqModalCancel')) $('eqModalCancel').addEventListener('click', () => this.closeModal());
    if ($('eqModalSave')) $('eqModalSave').addEventListener('click', () => this.save());
    if ($('eqModalBg')) $('eqModalBg').addEventListener('click', e => {
      if (e.target === $('eqModalBg')) this.closeModal();
    });
    // v52.4: 每日记录表的「修改 / 删除 / 录入一天」走事件委托(表格是 innerHTML 渲染的)
    const body = $('eqBody');
    if (body) body.addEventListener('click', e => {
      const b = e.target.closest('[data-eqact]');
      if (b){
        const ds = b.dataset.d || '';
        if (b.dataset.eqact === 'edit') this.openModal(ds);
        else if (b.dataset.eqact === 'del') this.delDate(ds);
        return;
      }
      if (e.target.closest('#btnEqAddRow')) this.openModal('', true);
    });
    // ⚠ 这两个 canvas 是 render 时 innerHTML 重建的 → 事件必须在每次 render 后重新绑
    this.bindChartEvents();
    window.addEventListener('resize', () => { if (this.data) this.draw(); });
  },

  /** 绑定主图 + 仓位副图的鼠标事件（每次 render 重建 DOM 后调一次） */
  bindChartEvents(){
    const cv = $('eqChart');
    if (cv && !cv.dataset.wired) {
      cv.dataset.wired = '1';
      cv.addEventListener('mousemove', e => {
        const bars = this.bars();
        if (!bars.length) return;
        const r = cv.getBoundingClientRect();
        const geo = this.geo(cv.clientWidth, cv.clientHeight, bars);
        const idx = Math.floor((e.clientX - r.left - geo.padL) / geo.step);
        const i = Math.max(0, Math.min(bars.length - 1, idx));
        if (i !== this.hover) { this.hover = i; this.draw(); }
      });
      cv.addEventListener('mouseleave', () => { this.hover = -1; this.draw(); });
      cv.addEventListener('click', () => {
        const bars = this.bars();
        if (this.hover >= 0 && bars[this.hover]) this.selDate = this.keyOf(bars[this.hover]);
      });
    }

    const pv = $('eqPosChart');
    if (pv && !pv.dataset.wired) {
      pv.dataset.wired = '1';
      pv.addEventListener('mousemove', e => {
        const geo = this._posGeo;
        if (!geo) return;
        const n = this.posData().length;
        if (!n) return;
        const r = pv.getBoundingClientRect();
        let i = Math.floor((e.clientX - r.left - geo.padL) / geo.step);
        i = Math.max(0, Math.min(n - 1, i));
        if (i !== this.posHover) { this.posHover = i; this.drawPos(geo); }
      });
      const clear = () => {
        if (this.posHover !== -1) {
          this.posHover = -1;
          if (this._posGeo) this.drawPos(this._posGeo);
        }
      };
      pv.addEventListener('mouseleave', clear);
      pv.addEventListener('click', clear);
    }
  },

  async reload(){
    if (this._loading) return;
    this._loading = true;
    try {
      const r = await fetchT('/api/equity/overview');
      const d = await r.json();
      if (!d.ok) throw new Error(d.error || '加载失败');
      this.data = d;
      this.render();
    } catch (e) {
      const box = $('eqBody');
      if (box) box.innerHTML = '<div class="eq-empty">账户K线数据加载失败：' + escHtml(String(e && e.message || e)) + '</div>';
    } finally {
      this._loading = false;
    }
  },

  setPeriod(p){
    this.period = (p === 'month') ? 'month' : 'day';
    this.posHover = -1;                 // 换了粒度，旧的悬停下标没意义
    document.querySelectorAll('#eqPeriodSeg .fee-opt').forEach(b => {
      const on = b.dataset.p === this.period;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    if (this.data) this.render();
  },

  bars(){
    const d = this.data;
    if (!d || d.empty) return [];
    return this.period === 'day' ? (d.days || []) : (d.months || []);
  },

  keyOf(bar){ return this.period === 'day' ? bar.d : bar.ym; },

  fmtMoney(v){
    if (v == null) return '—';
    return '¥ ' + Number(v).toLocaleString('en-US', {maximumFractionDigits: 2});
  },

  fmtSigned(v, digits){
    const n = Number(v || 0);
    const sign = n > 0 ? '+' : (n < 0 ? '-' : '');
    return sign + Math.abs(n).toLocaleString('en-US', {maximumFractionDigits: digits == null ? 2 : digits});
  },

  fmtPct(v, digits){
    const n = Number(v || 0);
    const sign = n > 0 ? '+' : (n < 0 ? '-' : '');
    return sign + (Math.abs(n) * 100).toFixed(digits == null ? 2 : digits) + '%';
  },

  clsOf(v){ return v > 0 ? 'pos' : (v < 0 ? 'neg' : ''); },

  render(){
    const box = $('eqBody');
    if (!box) return;
    this.posHover = -1;                 // DOM 要重建，悬停状态跟着作废
    const d = this.data;
    if (!d || d.empty){
      box.innerHTML = '<div class="eq-empty">还没有任何记录。<br>点右上角「录入收盘」，把今天 15:00 收盘后看到的账户动态权益填进来，第二天起就会长出一根 K 线。</div>';
      return;
    }
    const t = d.today || {};
    const m = d.month || {};
    const cum = d.cum || {};
    const isDay = this.period === 'day';
    // v52.3: 累计口径提示(出金为正, 要加回来)
    const cumTip = '累计盈亏 = 当前收盘权益 − 期初权益 '
      + Number((d.base && d.base.equity) || 0).toLocaleString('en-US', {maximumFractionDigits: 2})
      + ' + 累计出入金 '
      + Number((cum && cum.net_flow) || 0).toLocaleString('en-US', {maximumFractionDigits: 2})
      + '（出金为正，会加回）；起点 ' + ((d.base && d.base.date) || '—');
    const mdd = isDay ? (m.mdd || 0) : (d.account_mdd || 0);
    const mddLabel = isDay ? '本月最大回撤' : '账户最大回撤';
    const rangeLabel = isDay
      ? (d.days.length
          ? ('本月 · ' + d.days[0].d.slice(5) + ' 至 ' + d.days[d.days.length - 1].d.slice(5))
          : '本月 · 还没有日线记录')
      : ('共 ' + (d.months || []).length + ' 个月');

    // 净值图例：当前可见范围的最后一期
    const navBars = (isDay ? (d.days || []) : (d.months || [])).filter(x => x.nav != null);
    const navLast = navBars.length ? navBars[navBars.length - 1].nav : null;
    const navLine = (d.nav && d.nav.ok && navLast != null) ? `
      <div class="eq-chartbar">
        <button class="eq-navbtn${this.showNav === false ? ' off' : ''}" id="btnEqNav"
                title="点一下显示 / 隐藏净值曲线">净值 <b>${Number(navLast).toFixed(4)}</b></button>
        <span class="eq-navtip">=（权益 ＋ 累计出入金）÷ 期初权益 ${escHtml(this.fmtMoney(d.nav.base_equity).replace('¥ ', ''))}（${escHtml(d.nav.base_date || '—')}），出金/入金不计入涨跌</span>
      </div>` : '';

    box.innerHTML = `
      <div class="eq-hero">
        <div>
          <span class="k">今日收盘（CNY）</span>
          <div class="eq-big ${this.clsOf(t.chg)}">${escHtml(this.fmtMoney(t.equity).replace('¥ ', ''))}</div>
          <span class="eq-chg ${this.clsOf(t.chg)}">${this.fmtSigned(t.chg)}</span>
          <span class="eq-chg ${this.clsOf(t.pct)}">${this.fmtPct(t.pct)}</span>
        </div>
        <div class="eq-2r">
          <div><span class="k">昨收</span><span class="v">${escHtml(this.fmtMoney(t.prev).replace('¥ ', ''))}</span></div>
          <div><span class="k">可用资金</span><span class="v">${escHtml(this.fmtMoney(t.available).replace('¥ ', ''))}</span></div>
        </div>
        <div class="eq-2r">
          <div><span class="k">月内高</span><span class="v pos">${escHtml(this.fmtMoney(m.high).replace('¥ ', ''))}</span></div>
          <div><span class="k">月内低</span><span class="v neg">${escHtml(this.fmtMoney(m.low).replace('¥ ', ''))}</span></div>
        </div>
        <div class="eq-2r">
          <div><span class="k" title="${escHtml(cumTip)}">累计盈亏</span>
            <span class="v ${this.clsOf(cum.pnl)}">${this.fmtSigned(cum.pnl)}</span></div>
          <div><span class="k" title="${escHtml(cumTip)}">累计涨幅</span>
            <span class="v ${this.clsOf(cum.pct)}">${this.fmtPct(cum.pct)}</span></div>
        </div>
      </div>

      <div class="eq-monthbar">
        <span>${escHtml(rangeLabel)}</span>
        <span>月初权益 <b>${escHtml(this.fmtMoney(m.first).replace('¥ ', ''))}</b></span>
        <span>${isDay ? '本月' : '该月'}涨跌 <b class="${this.clsOf(m.chg)}">${this.fmtSigned(m.chg)}</b></span>
        <span>${isDay ? '本月' : '该月'}涨幅 <b class="${this.clsOf(m.pct)}">${this.fmtPct(m.pct)}</b></span>
        <span class="eq-mdd">${escHtml(mddLabel)} <b>${this.fmtPct(mdd)}</b></span>
      </div>

      ${navLine}
      <canvas id="eqChart"></canvas>

      <div class="eq-pos">
        <div class="hd">仓位占比 <small>按持仓成本 / 权益 · 鼠标移到柱子上看当天的</small>
          <span class="now">当前 <b>${this.fmtPct(d.pos_now, 2).replace('+', '')}</b></span></div>
        <canvas id="eqPosChart"></canvas>
      </div>

      <div id="eqDaily"></div>`;

    // 容器刚显示出来时 clientWidth 可能还是 0 → 下一帧再画一次
    if (!($('eqChart') && $('eqChart').clientWidth)) {
      requestAnimationFrame(() => this.draw());
    } else {
      this.draw();
    }
    const navBtn = $('btnEqNav');
    if (navBtn) navBtn.addEventListener('click', () => this.toggleNav());
    this.bindChartEvents();
    this.renderDaily();
  },

  /** 显示/隐藏净值曲线（只重绘画布，不重建 DOM） */
  toggleNav(){
    this.showNav = !this.showNav;
    try { localStorage.setItem('oc-eq-nav', this.showNav ? '1' : '0'); } catch (e) {}
    const b = $('btnEqNav');
    if (b) b.classList.toggle('off', !this.showNav);
    this.draw();
  },

  /* v52.4: 每日记录表 —— 过去的记录也能点「修改」，不用重新录一遍 */
  renderDaily(){
    const box = $('eqDaily');
    if (!box) return;
    const d = this.data;
    const rows = ((d && d.days) || []).slice().reverse();   // 最新在上
    if (!rows.length){
      box.innerHTML = '<div class="eq-daily"><div class="hd">每日记录<small>还没有日线记录</small></div></div>';
      return;
    }
    const n = rows.length;
    const body = rows.map((x, i) => {
      const isToday = (i === 0);
      return '<tr class="' + (isToday ? 'today' : '') + '" data-d="' + escHtml(x.d) + '">'
        + '<td class="mono">' + escHtml(x.d) + (isToday ? ' <span class="tag lat">最新</span>' : '') + '</td>'
        + '<td class="mono num">' + escHtml(this.fmtMoney(x.close).replace('¥ ', '')) + '</td>'
        + '<td class="mono num ' + this.clsOf(x.chg) + '">' + this.fmtSigned(x.chg) + '</td>'
        + '<td class="mono num ' + this.clsOf(x.pct) + '">' + this.fmtPct(x.pct) + '</td>'
        // v54.0: 账户变动 —— 入金/提现不是盈亏, 不用涨跌色, 用青(入)/灰(出)
        + '<td class="mono num" style="' + (x.flow ? ('color:' + (x.flow > 0 ? 'var(--accent)' : 'var(--sub)')) : '') + '">'
        + (x.flow ? (x.flow > 0 ? '+' : '-') + escHtml(this.fmtMoney(Math.abs(x.flow)).replace('¥ ', '')).replace('-', '') : '—') + '</td>'
        + '<td class="mono num">' + (x.available == null ? '—' : escHtml(this.fmtMoney(x.available).replace('¥ ', ''))) + '</td>'
        + '<td class="note" title="' + escHtml(x.note || '') + '">' + escHtml(x.note || '—') + '</td>'
        + '<td class="actions" style="text-align:right;white-space:nowrap">'
        + '<button class="rowbtn" data-eqact="edit" data-d="' + escHtml(x.d) + '">修改</button>'
        + '<button class="rowbtn del" data-eqact="del" data-d="' + escHtml(x.d) + '">删除</button>'
        + '</td></tr>';
    }).join('');
    box.innerHTML =
      '<div class="eq-daily">'
      + '<div class="hd">每日记录<small>共 ' + n + ' 天 · 点「修改」可直接改历史</small>'
      + '<span class="r"><button class="btn xs ghost" id="btnEqAddRow">＋ 补录一天</button></span></div>'
      + '<div class="scroll"><table class="tbl"><thead><tr>'
      + '<th>日期</th><th class="num">收盘权益</th><th class="num">日涨跌</th><th class="num">日涨跌幅</th>'
      + '<th class="num" title="当日入金(+) / 提现(-)，已从日涨跌里剔除">账户变动</th>'
      + '<th class="num">可用资金</th><th>备注</th><th style="text-align:right">操作</th>'
      + '</tr></thead><tbody>' + body + '</tbody></table></div>'
      + '</div>';
  },

  geo(W, H, bars, padR){
    const padL = 58, padT = 16, padB = 22;
    padR = (padR == null ? 14 : padR);      // 右侧留白：画净值曲线时要宽一点放刻度
    const cw = Math.max(40, W - padL - padR), ch = Math.max(40, H - padT - padB);
    let hi = -Infinity, lo = Infinity;
    bars.forEach(b => {
      hi = Math.max(hi, b.high != null ? b.high : Math.max(b.open, b.close));
      lo = Math.min(lo, b.low != null ? b.low : Math.min(b.open, b.close));
    });
    if (!isFinite(hi) || !isFinite(lo)) { hi = 1; lo = 0; }
    const span = hi - lo;
    const pad = span > 0 ? span * 0.1 : Math.max(1, hi * 0.02);
    hi += pad; lo -= pad;
    const step = cw / Math.max(1, bars.length);
    return {padL, padR, padT, padB, cw, ch, hi, lo, step};
  },

  draw(){
    const cv = $('eqChart');
    if (!cv) return;
    const bars = this.bars();
    const W = cv.clientWidth || cv.parentElement.clientWidth || 720;
    const H = 300;
    const dpr = window.devicePixelRatio || 1;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    cv.style.height = H + 'px';
    const g = cv.getContext('2d');
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, W, H);
    const cs0 = getComputedStyle(document.documentElement);
    const cSub0 = cs0.getPropertyValue('--sub').trim() || '#8a9a8f';
    if (!bars.length){
      g.fillStyle = cSub0;
      g.font = '13px -apple-system, Segoe UI, Microsoft YaHei, sans-serif';
      g.textAlign = 'center'; g.textBaseline = 'middle';
      g.fillText(this.period === 'day'
        ? '本月还没有日线记录 —— 点右上角「录入收盘」；要看历史请切「月线」'
        : '还没有任何记录 —— 先录入一天收盘权益', W / 2, H / 2);
      this.drawPos(this.geo(W, H, [{open: 0, close: 1, high: 1, low: 0}]));
      return;
    }

    const cs = getComputedStyle(document.documentElement);
    const cSub = cs.getPropertyValue('--sub').trim() || '#8a9a8f';
    const cGrid = 'rgba(255,255,255,0.07)';
    const cBad = cs.getPropertyValue('--bad').trim() || '#ff6b6b';
    const cGood = cs.getPropertyValue('--good').trim() || '#2ecc8f';
    // 净值曲线（剔除出入金）：右轴独立刻度，起点 1.00
    let navHi = 0, navLo = 0, hasNav = false;
    for (let i = 0; i < bars.length; i++) {
      const nv = bars[i].nav;
      if (nv == null) continue;
      if (!hasNav) { navHi = navLo = nv; hasNav = true; }
      else { if (nv > navHi) navHi = nv; if (nv < navLo) navLo = nv; }
    }
    const showNav = hasNav && this.showNav !== false;
    if (showNav) {
      const sp = Math.max(0.01, navHi - navLo);
      navHi += sp * 0.12; navLo -= sp * 0.12;
    }

    // ⚠ 右侧留白按「有没有净值数据」定，不按开关 —— 否则每次点开关 K 线都会横着抖一下
    const geo = this.geo(W, H, bars, hasNav ? 52 : 14);
    const y = v => geo.padT + geo.ch - (v - geo.lo) / (geo.hi - geo.lo) * geo.ch;
    const yNav = v => geo.padT + geo.ch - (v - navLo) / (navHi - navLo) * geo.ch;

    // 网格 + 左侧刻度
    g.font = '11px -apple-system, Segoe UI, Microsoft YaHei, sans-serif';
    g.textBaseline = 'middle';
    const lines = 4;
    for (let i = 0; i <= lines; i++) {
      const v = geo.lo + (geo.hi - geo.lo) * i / lines;
      const yy = y(v);
      g.strokeStyle = cGrid; g.lineWidth = 1;
      g.beginPath(); g.moveTo(geo.padL, yy); g.lineTo(W - geo.padR, yy); g.stroke();
      g.fillStyle = cSub; g.textAlign = 'right';
      g.fillText((v / 1000).toFixed(0) + 'k', geo.padL - 8, yy);
    }

    // K 线
    const bw = Math.min(15, Math.max(3, geo.step * 0.62));
    bars.forEach((b, i) => {
      const cx = geo.padL + geo.step * (i + 0.5);
      const up = b.close >= b.open;
      const col = up ? cBad : cGood;
      const y1 = y(b.open), y2 = y(b.close);
      const top = Math.min(y1, y2), h = Math.max(2, Math.abs(y2 - y1));
      if (this.period === 'month') {
        g.strokeStyle = col; g.lineWidth = 1.2;
        g.beginPath(); g.moveTo(cx, y(b.high)); g.lineTo(cx, y(b.low)); g.stroke();
      }
      if (up) {
        g.strokeStyle = col; g.lineWidth = 1.6;
        g.strokeRect(cx - bw / 2, top, bw, h);
      } else {
        g.fillStyle = col;
        g.fillRect(cx - bw / 2, top, bw, h);
      }
      if (i === this.hover) {
        g.strokeStyle = 'rgba(255,255,255,.45)'; g.lineWidth = 1;
        g.strokeRect(cx - bw / 2 - 3, geo.padT, bw + 6, geo.ch);
      }
    });

    // 净值曲线（金色线 + 右轴刻度）—— 剔除出入金后的账户净值
    if (showNav) {
      g.strokeStyle = 'rgba(226,201,133,.92)';
      g.lineWidth = 1.8;
      g.beginPath();
      let started = false;
      bars.forEach((b, i) => {
        if (b.nav == null) return;
        const cx = geo.padL + geo.step * (i + 0.5);
        const yy = yNav(b.nav);
        if (!started) { g.moveTo(cx, yy); started = true; } else { g.lineTo(cx, yy); }
      });
      g.stroke();
      // 线尾点
      for (let i = bars.length - 1; i >= 0; i--) {
        if (bars[i].nav == null) continue;
        const cx = geo.padL + geo.step * (i + 0.5);
        g.fillStyle = 'rgba(226,201,133,.98)';
        g.beginPath(); g.arc(cx, yNav(bars[i].nav), 2.8, 0, Math.PI * 2); g.fill();
        break;
      }
      // 右轴刻度（净值）
      // ⚠ 净值跨度很小(只有 1~2 个点)时，画 5 条刻度会全变成 3.57 / 3.57 …
      //   这种情况只标一个中点，并多留一位小数
      g.fillStyle = 'rgba(226,201,133,.85)';
      g.textAlign = 'left';
      g.textBaseline = 'middle';
      const navSpan = navHi - navLo;
      if (navSpan < 0.02) {
        const mid = (navHi + navLo) / 2;
        g.fillText(mid.toFixed(3), W - geo.padR + 6, yNav(mid));
      } else {
        for (let i = 0; i <= lines; i++) {
          const v = navLo + navSpan * i / lines;
          g.fillText(v.toFixed(2), W - geo.padR + 6, yNav(v));
        }
      }
    }

    // 当前值虚线
    const last = bars[bars.length - 1];
    const ly = y(last.close);
    g.save();
    g.setLineDash([4, 4]);
    g.strokeStyle = 'rgba(120,170,255,.55)'; g.lineWidth = 1;
    g.beginPath(); g.moveTo(geo.padL, ly); g.lineTo(W - geo.padR, ly); g.stroke();
    g.restore();
    g.fillStyle = '#7aa7ff'; g.textAlign = 'left';
    g.fillText((last.close / 1000).toFixed(1) + 'k', W - geo.padR - 34, Math.max(geo.padT + 8, ly - 9));

    // X 轴日期
    const n = bars.length;
    const every = Math.max(1, Math.ceil(n / 6));
    g.fillStyle = cSub; g.textAlign = 'center'; g.textBaseline = 'top';
    bars.forEach((b, i) => {
      if (i % every !== 0 && i !== n - 1) return;
      const cx = geo.padL + geo.step * (i + 0.5);
      const label = this.period === 'day' ? b.d.slice(5) : b.ym.slice(2);
      g.fillText(label, Math.min(W - geo.padR - 14, Math.max(geo.padL + 14, cx)), H - 16);
    });

    // 悬停提示
    if (this.hover >= 0 && bars[this.hover]) {
      const b = bars[this.hover];
      const cx = geo.padL + geo.step * (this.hover + 0.5);
      const navTxt = (b.nav == null) ? '' : ('  净值 ' + Number(b.nav).toFixed(4));
      const txt = this.period === 'day'
        ? (b.d + '  收 ' + Number(b.close).toLocaleString('en-US', {maximumFractionDigits: 2})
           + '  ' + this.fmtPct(b.pct) + navTxt)
        : (b.ym + '  开 ' + Number(b.open).toLocaleString('en-US', {maximumFractionDigits: 0})
           + '  收 ' + Number(b.close).toLocaleString('en-US', {maximumFractionDigits: 0})
           + '  ' + this.fmtPct(b.pct) + navTxt);
      g.font = '11.5px -apple-system, Segoe UI, Microsoft YaHei, sans-serif';
      const w = g.measureText(txt).width + 16;
      let bx = Math.min(W - geo.padR - w, Math.max(geo.padL, cx - w / 2));
      g.fillStyle = 'rgba(10,14,20,.92)';
      g.strokeStyle = 'rgba(255,255,255,.16)';
      g.beginPath();
      if (g.roundRect) g.roundRect(bx, geo.padT + 2, w, 22, 6); else g.rect(bx, geo.padT + 2, w, 22);
      g.fill(); g.stroke();
      g.fillStyle = '#e6edf3'; g.textAlign = 'left'; g.textBaseline = 'middle';
      g.fillText(txt, bx + 8, geo.padT + 13);
    }

    this.drawPos(geo);
  },

  /** 仓位占比数据：日线用 pos（逐日），月线用 pos_month（逐月） */
  posData(){
    const d = this.data || {};
    return (this.period === 'month' ? (d.pos_month || []) : (d.pos || []));
  },

  /**
   * 仓位占比副图
   *   平时只标最新那根的数字，其余靠鼠标悬停（鼠标移开就清掉）
   *   ⚠ 月线必须用 pos_month —— 用日线 pos 的话月线模式下只有 1 根柱子
   */
  drawPos(geo){
    const cv = $('eqPosChart');
    if (!cv) return;
    const pos = this.posData();
    const W = cv.clientWidth || cv.parentElement.clientWidth || 720;
    const H = 92;
    const dpr = window.devicePixelRatio || 1;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    cv.style.height = H + 'px';
    const g = cv.getContext('2d');
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, W, H);
    this._posGeo = geo;                     // 鼠标反算下标要用
    if (!pos.length) return;

    const cs = getComputedStyle(document.documentElement);
    const cSub = cs.getPropertyValue('--sub').trim() || '#8a9a8f';
    const baseY = H - 16, maxH = H - 30;
    const maxRatio = Math.max(0.4, ...pos.map(p => Math.abs(p.ratio || 0))) || 0.4;
    const bw = Math.min(15, Math.max(3, geo.step * 0.62));
    const hover = (this.posHover >= 0 && this.posHover < pos.length) ? this.posHover : -1;

    // 悬停那根先铺一条背景，压在最底下
    if (hover >= 0) {
      const cx = geo.padL + geo.step * (hover + 0.5);
      g.fillStyle = 'rgba(255,255,255,.05)';
      g.fillRect(cx - geo.step * 0.5, 0, geo.step, baseY + 4);
    }

    pos.forEach((p, i) => {
      const cx = geo.padL + geo.step * (i + 0.5);
      const h = Math.max(1, Math.abs(p.ratio || 0) / maxRatio * maxH);
      g.fillStyle = (p.ratio || 0) >= 0 ? 'rgba(255,107,107,.62)' : 'rgba(46,204,143,.62)';
      g.fillRect(cx - bw / 2, baseY - h, bw, h);

      // 只标「最新那根」和「鼠标悬停那根」，全标会糊成一片
      if (i === pos.length - 1 || i === hover) {
        g.fillStyle = (i === hover) ? '#e6edf3' : cSub;
        g.font = '11px -apple-system, Segoe UI, Microsoft YaHei, sans-serif';
        g.textAlign = 'center'; g.textBaseline = 'bottom';
        g.fillText((Math.abs(p.ratio || 0) * 100).toFixed(1) + '%', cx, Math.max(10, baseY - h - 2));
      }
    });

    // 悬停时左上角写清是哪一天/哪个月，别让人猜
    if (hover >= 0) {
      const p = pos[hover];
      const when = (this.period === 'month') ? p.ym : p.d;
      const txt = when + '　' + (p.ratio * 100).toFixed(2) + '%';
      g.font = '11px -apple-system, Segoe UI, Microsoft YaHei, sans-serif';
      g.textAlign = 'left'; g.textBaseline = 'middle';
      const tw = g.measureText(txt).width + 14;
      g.fillStyle = 'rgba(10,14,20,.88)';
      g.strokeStyle = 'rgba(255,255,255,.14)';
      g.lineWidth = 1;
      g.beginPath();
      if (g.roundRect) g.roundRect(geo.padL, 3, tw, 20, 6); else g.rect(geo.padL, 3, tw, 20);
      g.fill(); g.stroke();
      g.fillStyle = '#e6edf3';
      g.fillText(txt, geo.padL + 7, 13);
    }

    g.strokeStyle = 'rgba(255,255,255,.10)'; g.lineWidth = 1;
    g.beginPath(); g.moveTo(geo.padL, baseY + 0.5); g.lineTo(W - geo.padR, baseY + 0.5); g.stroke();
  },

  /* v52.4: 三个入口共用这个弹窗
     - openModal()            顶栏「录入收盘」：默认今天，今天已有值就带出来(改今天)
     - openModal('2026-11-20') 记录表「修改」：载入那天的值来改
     - openModal('', true)     记录表「补录一天」：空表单，日期默认今天可改
     ⚠ 日期用本地 _ymd()，别用 toISOString()（UTC 会让凌晨那天差一天） */
  openModal(date, blank){
    const days = (this.data && this.data.days) || [];
    const today = _ymd(new Date());
    const target = date || today;
    const rec = blank ? null : days.find(x => x.d === target);
    if ($('eqDate')) $('eqDate').value = target;
    if ($('eqEquity')) $('eqEquity').value = rec ? rec.close : '';
    if ($('eqAvailable')) $('eqAvailable').value = (rec && rec.available != null) ? rec.available : '';
    // v54.0: 账户变动（正=入金 / 负=提现），没存过就空
    if ($('eqFlow')) $('eqFlow').value = (rec && rec.flow) ? rec.flow : '';
    if ($('eqNote')) $('eqNote').value = rec ? (rec.note || '') : '';
    if ($('eqModalTitle')) $('eqModalTitle').textContent =
      rec ? ('修改 ' + target + ' 的收盘权益') : (blank ? '补录一天的收盘权益' : '录入收盘权益');
    this._origDate = rec ? target : '';     // 编辑时改日期 → 要把原来那天删掉
    this._editD = rec ? target : '';
    $('eqModalBg').classList.remove('hidden');
    setTimeout(() => { if ($('eqEquity')) $('eqEquity').focus(); }, 30);
  },

  closeModal(){
    if ($('eqModalBg')) $('eqModalBg').classList.add('hidden');
    this._origDate = '';
    this._editD = '';
  },

  async save(){
    const d = ($('eqDate').value || '').trim();
    const eq = ($('eqEquity').value || '').trim();
    if (!d) { alert('请选择日期'); return; }
    if (!(parseFloat(eq) > 0)) { alert('请填写有效的收盘权益'); return; }
    const exists = ((this.data && this.data.days) || []).some(x => x.d === d);
    if (!this._editD && exists && !confirm(d + ' 已有记录，保存会覆盖，继续？')) return;
    try {
      const r = await fetchT('/api/equity/upsert', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          d: d,
          equity: parseFloat(eq),
          available: ($('eqAvailable').value || '').trim(),
          flow: ($('eqFlow').value || '').trim(),      // v54.0
          note: ($('eqNote').value || '').trim()
        })
      });
      const j = await r.json();
      if (!j.ok) { alert(j.error || '保存失败'); return; }
      // 改了日期 → 把原来那天删掉，不然会多出一条旧的
      if (this._origDate && this._origDate !== j.d){
        await fetchT('/api/equity/delete', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({d: this._origDate})
        });
      }
      this._origDate = '';
      this.closeModal();
      await this.reload();
    } catch (e) {
      alert('保存失败：' + e);
    }
  },

  async delDate(d){
    if (!/^\d{4}-\d{2}-\d{2}$/.test(d || '')) { alert('没有可删除的日线记录（历史月份来自资金曲线，请去资金曲线里改）'); return; }
    if (!confirm('删除 ' + d + ' 这一天的收盘权益？')) return;
    try {
      const r = await fetchT('/api/equity/delete', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({d: d})
      });
      const j = await r.json();
      if (!j.ok) { alert(j.error || '删除失败'); return; }
      this.selDate = '';
      await this.reload();
    } catch (e) {
      alert('删除失败：' + e);
    }
  },

  async del(){
    const d = this.selDate || (this.data && this.data.today && this.data.today.d) || '';
    return this.delDate(d);
  }
};
EqUI.init();

/* ============================================================
   v52.8 云端同步入口
   · 之前只有后台静默同步，配好了也看不到状态、没法手动触发（换电脑时全靠猜）
   · 这里只做「看状态 + 立即同步 + 数据目录」三件事，同步逻辑仍走 cloud_sync.py
   ============================================================ */
const CloudUI = {
  _st: null,
  _last: null,
  _dir: '',
  busy: false,

  init(){
    const b = $('btnCloud');
    if (b) b.addEventListener('click', () => this.open());
    if ($('cloudClose')) $('cloudClose').addEventListener('click', () => this.close());
    if ($('cloudBg')) $('cloudBg').addEventListener('click', e => {
      if (e.target === $('cloudBg')) this.close();
    });
    if ($('cloudSync')) $('cloudSync').addEventListener('click', () => this.syncNow());
    if ($('cloudDir')) $('cloudDir').addEventListener('click', () => {
      this.close();
      if ($('btnDataDir')) $('btnDataDir').click();
    });
    // 启动 12 秒后查一次（等首轮自动同步跑完），失败才亮红点
    setTimeout(() => this.poll(), 12000);
  },

  async poll(){
    try {
      this._st = await (await fetchT('/api/cloud/status')).json();
      this.dot();
    } catch (e) { /* 静默：不影响主流程 */ }
  },

  dot(){
    const dot = $('cloudDot');
    if (!dot) return;
    const bad = !!(this._st && this._st.configured && this._st.last_ok === false);
    dot.classList.toggle('hidden', !bad);
    dot.title = bad ? '上次云端同步失败，点开看原因' : '';
  },

  open(){
    if ($('cloudBg')) $('cloudBg').classList.remove('hidden');
    this.refresh();
  },

  close(){
    if ($('cloudBg')) $('cloudBg').classList.add('hidden');
  },

  async refresh(){
    const box = $('cloudBody');
    if (box) box.innerHTML = '<div class="tip" style="text-align:center;padding:20px 0">读取中…</div>';
    try {
      const st = await (await fetchT('/api/cloud/status')).json();
      let dir = '';
      try { dir = (await (await fetchT('/api/funds/data-info')).json()).data_dir || ''; } catch (e) {}
      this._st = st;
      this._dir = dir;
      this.render();
      this.dot();
    } catch (e) {
      if (box) box.innerHTML = '<div class="tip">读取状态失败：' + escHtml(String(e && e.message || e)) + '</div>';
    }
  },

  render(){
    const box = $('cloudBody');
    if (!box) return;
    const st = this._st || {};
    let html = '';
    if (!st.configured) {
      html = '<div class="cloud-box warn"><b>还没配置云端同步</b>'
        + '<p>把 <code>cloud_config.json</code> 放进数据目录（和 <code>funds.db</code> 同一层）：</p>'
        + (this._dir ? '<div class="cloud-path">' + escHtml(this._dir) + '</div>' : '')
        + '<p>内容格式：<code>{"appid":"wx…","appsecret":"…","env":"cloud1-…","enabled":true}</code></p>'
        + '<p>放好后点「立即同步」即可，不用重启软件。</p></div>'
        + '<div class="cloud-note">同步范围：<b>账户K线日记录</b> + <b>资金曲线月度</b>。'
        + '<br>交易记录、监控池、复盘不在云端 —— 换电脑请另外拷 <code>funds.db</code>。</div>';
    } else {
      const ok = st.last_ok;
      const stateTxt = st.enabled ? '<b class="cloud-ok">已启用</b>' : '<b class="cloud-bad">已停用（enabled=false）</b>';
      const resTxt = (ok === true) ? '<b class="cloud-ok">成功</b>'
        : (ok === false ? '<b class="cloud-bad">失败</b>' : '<b>—</b>');
      html = '<div class="cloud-box">'
        + '<div class="cloud-row"><span>状态</span>' + stateTxt + '</div>'
        + '<div class="cloud-row"><span>环境</span><b>' + escHtml(st.env || '—') + '</b></div>'
        + '<div class="cloud-row"><span>上次同步</span><b>' + (st.last_sync ? escHtml(st.last_sync) : '还没同步过') + '</b></div>'
        + '<div class="cloud-row"><span>结果</span>' + resTxt + '</div>'
        + '</div>'
        + this.detailHtml()
        + '<div class="cloud-note">同步范围：<b>账户K线日记录</b> + <b>资金曲线月度</b>。'
        + '<br>交易记录、监控池、复盘不在云端 —— 换电脑请另外拷 <code>funds.db</code>。</div>';
    }
    box.innerHTML = html;
    // 没配置就没必要点「立即同步」
    const sb = $('cloudSync');
    if (sb) sb.disabled = !st.configured;
  },

  /** 本次手动同步的明细（拉/推/删 条数） */
  detailHtml(){
    const d = this._last;
    if (!d || !d.tables) return '';
    const name = { equity_daily: '账户K线', records: '资金曲线' };
    const rows = Object.keys(d.tables).map(k => {
      const t = d.tables[k] || {};
      if (t.error) {
        return '<div class="cloud-row"><span>' + (name[k] || k) + '</span>'
          + '<b class="cloud-bad">失败：' + escHtml(String(t.error).slice(0, 70)) + '</b></div>';
      }
      const pull = (t.pull && t.pull.pulled) || 0;
      const push = (t.push && t.push.pushed) || 0;
      const del = (t.pull && t.pull.removed) || 0;
      return '<div class="cloud-row"><span>' + (name[k] || k) + '</span>'
        + '<b>拉 ' + pull + ' · 推 ' + push + (del ? ' · 删 ' + del : '') + '</b></div>';
    }).join('');
    if (!rows) return '';
    return '<div class="cloud-box detail">'
      + '<div class="cloud-row"><span>本次同步</span><b>' + escHtml(d.at || '') + '</b></div>'
      + rows + '</div>';
  },

  async syncNow(){
    if (this.busy) return;
    this.busy = true;
    const btn = $('cloudSync');
    const oldTxt = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = '同步中…'; }
    try {
      // 云函数两表各一次调用，给足时间（默认 fetchT 8s 不够）
      const d = await (await fetchT('/api/cloud/sync',
        { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }, 60000)).json();
      this._last = d;
      await this.refresh();
      // 数据可能变了 → 顺手刷新两个页面，免得还要手动切来切去
      try { if (typeof EqUI !== 'undefined' && EqUI.reload) EqUI.reload(); } catch (e) {}
      try { if (typeof FundUI !== 'undefined' && FundUI.refreshAll) FundUI.refreshAll(); } catch (e) {}
    } catch (e) {
      alert('同步失败：' + (e && e.message || e));
    } finally {
      this.busy = false;
      if (btn) {
        btn.disabled = !(this._st && this._st.configured);
        btn.textContent = oldTxt || '立即同步';
      }
    }
  }
};

CloudUI.init();

FundUI.init();
try { FundUI.ensureCalcModeVisible(); } catch (e) { /* 早期元素没齐也不影响主流程 */ }
// 启动时检查数据是否落在软件目录内(更新软件会删数据) → 亮红点 + 提示一次
try { FundUI.checkDataSafety(); } catch (e) { /* 启动检查失败不影响使用 */ }

/* ===========================================================================
   检查更新 (v50.41)
   - 不自动弹窗: 只有用户点侧栏「⬆」才打开弹窗
   - 启动时静默查一次, 有新版本只在侧栏按钮上亮红点(不打扰)
   - 「下载最新版」把新 exe 落到 <数据目录>/updates/, 不自动替换运行中的程序
     (运行中的 exe 无法覆盖, 且自动替换太粗暴 → 交给用户手动替换)
   =========================================================================== */
const UpdUI = {
  info: null,
  busy: false,

  async init(){
    const btn = $('btnUpdate');
    if (btn) btn.addEventListener('click', ()=>this.open());
    $('updClose').addEventListener('click', ()=>$('updateBg').classList.add('hidden'));
    $('updateBg').addEventListener('click', e=>{ if (e.target===$('updateBg')) $('updateBg').classList.add('hidden'); });
    $('updDownload').addEventListener('click', ()=>this.download());
    $('updBackup').addEventListener('click', ()=>this.backupCurrent());
    $('updOpenDir').addEventListener('click', ()=>this.openFolder());
    // 启动静默检查: 延迟 3 秒避开启动时的接口高峰; 失败什么都不做(不打扰用户)
    setTimeout(()=>this.silentCheck(), 3000);
  },

  /* 静默检查: 只更新红点, 不开弹窗、不报错 */
  async silentCheck(){
    try {
      const d = await (await fetchT('/api/update/check', null, 10000)).json();
      this.info = d;
      this.paintDot();
    } catch (e) { /* 网络不通就静默跳过 */ }
  },

  paintDot(){
    const dot = $('updateDot');
    if (!dot) return;
    const has = !!(this.info && this.info.ok && this.info.has_update);
    dot.classList.toggle('hidden', !has);
    const btn = $('btnUpdate');
    if (btn) btn.title = has ? ('有新版本 ' + this.info.latest_name + '，点这里查看') : '检查更新';
  },

  /* 打开弹窗 → 现场再查一次(保证看到的是最新结果) */
  async open(){
    $('updateBg').classList.remove('hidden');
    await this.render(true);
  },

  async render(fetchNow){
    const box = $('updBody');
    if (fetchNow || !this.info){
      box.innerHTML = '<div class="tip" style="text-align:center;padding:18px 0">正在检查…</div>';
      try {
        this.info = await (await fetchT('/api/update/check', null, 12000)).json();
      } catch (e) {
        box.innerHTML = '<div class="warnbox">检查更新失败：无法访问更新服务器，请检查网络后重试</div>';
        $('updDownload').style.display = 'none';
        $('updBackup').style.display = 'none';
        $('updOpenDir').style.display = this.info && this.info.frozen ? 'inline-block' : 'none';
        return;
      }
    }
    this.paintDot();
    const d = this.info;
    if (!d.ok){
      box.innerHTML = '<div class="warnbox">' + escHtml(d.error || '检查失败') + '</div>'
        + '<div class="tip">更新源：GitHub 上的 OpenCalc 仓库。网络受限时可稍后再试。</div>';
      $('updDownload').style.display = 'none';
      $('updBackup').style.display = 'none';
      $('updOpenDir').style.display = this.info && this.info.frozen ? 'inline-block' : 'none';
      return;
    }
    const curName = d.current_name || ('v' + d.current);
    const isFrozen = !!d.frozen;
    let html = '';
    if (d.has_update){
      html += '<div class="ratio-strip" style="margin-bottom:12px">'
        + '<span class="l">发现新版本</span>'
        + '<span class="badge good" style="font-size:15px">⬆ ' + escHtml(d.latest_name) + '</span>'
        + '</div>'
        + '<div style="color:var(--sub);font-size:12.5px;line-height:1.9;margin-bottom:10px">'
        + '当前版本：<b style="color:var(--text)">' + escHtml(curName) + '</b>　→　'
        + '最新版本：<b style="color:var(--accent)">' + escHtml(d.latest_name) + '</b>'
        + (d.date ? '　<span style="opacity:.7">(' + escHtml(d.date) + ')</span>' : '')
        + '</div>';
      if (d.notes && d.notes.length){
        html += '<div style="border:1px solid var(--line);border-radius:8px;padding:10px 14px;margin-bottom:12px;'
          + 'max-height:200px;overflow:auto"><div style="font-size:12px;color:var(--sub);margin-bottom:6px">更新内容</div>'
          + '<ul style="margin:0;padding-left:18px;font-size:12.5px;line-height:1.85">'
          + d.notes.map(n=>'<li>' + escHtml(n) + '</li>').join('') + '</ul></div>';
      }
      if (isFrozen){
        html += '<div class="tip">点「下载最新版」会把新程序存到数据目录下的 <b>updates</b> 文件夹（不影响当前运行的程序）。'
          + '下载完成后关掉本窗口，用新文件替换原来的 OpenCalc.exe 即可。</div>';
      } else {
        html += '<div class="tip">当前是<b>开发模式</b>（源码运行），没有可替换的 exe。'
          + '更新请直接 git pull 或更新源码目录。</div>';
      }
    } else {
      html += '<div class="ratio-strip" style="margin-bottom:12px">'
        + '<span class="l">当前版本 ' + escHtml(curName) + '</span>'
        + '<span class="badge good" style="font-size:15px">✓ 已是最新</span>'
        + '</div>'
        + '<div class="tip">更新源：GitHub 上的 OpenCalc 仓库。点「⬆」可随时重新检查。</div>';
    }
    if (isFrozen){
      html += '<div id="updBkBox" style="margin-top:14px;border-top:1px dashed var(--line);padding-top:12px">'
        + '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">'
        + '<span style="font-size:12.5px;color:var(--sub)">🛟 已备份的旧版本</span>'
        + '<span class="dim" style="font-size:11.5px">（最多保留 5 份，更新出问题可换回来）</span>'
        + '</div><div id="updBkList" style="margin-top:8px;font-size:12px;color:var(--sub)">加载中…</div></div>';
    }
    box.innerHTML = html;
    $('updDownload').style.display = (d.has_update && isFrozen) ? 'inline-block' : 'none';
    $('updBackup').style.display = isFrozen ? 'inline-block' : 'none';
    $('updOpenDir').style.display = isFrozen ? 'inline-block' : 'none';
    $('updDownload').disabled = false;
    $('updBackup').disabled = false;
    if (isFrozen) this.renderBackupList();
  },

  async renderBackupList(){
    const el = $('updBkList');
    if (!el) return;
    try {
      const d = await (await fetchT('/api/update/backups')).json();
      const list = (d.ok && d.backups) || [];
      if (!list.length){
        el.innerHTML = '暂无备份 — 点「🛟 备份当前版本」把现在这份存起来（建议每次更新前先备份）';
        return;
      }
      el.innerHTML = list.map(b =>
        '<div style="display:flex;justify-content:space-between;gap:10px;padding:5px 0;border-bottom:1px dashed var(--line)">'
        + '<span style="word-break:break-all">' + escHtml(b.name) + '</span>'
        + '<span style="opacity:.75;white-space:nowrap">' + (b.size/1048576).toFixed(1) + ' MB</span>'
        + '</div>').join('');
    } catch (e) {
      el.textContent = '读取备份列表失败';
    }
  },

  async download(){
    if (this.busy) return;
    this.busy = true;
    const b = $('updDownload');
    const old = b.textContent;
    b.disabled = true;
    b.textContent = '⬇ 下载中…';
    // 慢速网络下 10MB 可能要好几分钟 → 轮询显示进度, 让用户看得出在动
    const tick = setInterval(async () => {
      try {
        const p = await (await fetchT('/api/update/progress', null, 4000)).json();
        if (p && p.downloaded){
          const got = (p.downloaded / 1048576).toFixed(1);
          b.textContent = p.total
            ? '⬇ ' + got + '/' + (p.total / 1048576).toFixed(1) + ' MB'
            : '⬇ 已下载 ' + got + ' MB';
        }
      } catch (e) { /* 进度查询失败不影响下载本身 */ }
    }, 1200);
    try {
      // ⚠ 后端容忍 20 分钟(限速网络下 raw 下载很慢), 前端超时给到 21 分钟
      const d = await (await fetchT('/api/update/download', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: '{}'}, 1260000)).json();
      if (!d.ok){ alert('下载失败：' + (d.error || '未知错误')); return; }
      b.style.display = 'none';
      alert('✅ 已下载 ' + d.version_name + '（' + (d.size/1048576).toFixed(1) + ' MB）\n\n位置：' + d.path
        + '\n\n更新方法：关闭本程序 → 用这个新文件替换原来的 OpenCalc.exe（建议先点「🛟 备份当前版本」）');
      this.openFolder(d.path);
      // 已经拿到新版了, 红点没必要再亮
      if (this.info) { this.info.has_update = false; this.paintDot(); }
    } catch (e) {
      alert('下载失败：网络中断或超时，请重试');
    } finally {
      clearInterval(tick);
      this.busy = false;
      b.disabled = false;
      b.textContent = old;
    }
  },

  async backupCurrent(){
    if (this.busy) return;
    this.busy = true;
    const b = $('updBackup');
    const old = b.textContent;
    b.disabled = true;
    b.textContent = '🛟 备份中…';
    try {
      const d = await (await fetchT('/api/update/backup-current', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: '{}'}, 60000)).json();
      if (!d.ok){ alert('备份失败：' + (d.error || '未知错误')); return; }
      alert('✅ 已备份当前版本 ' + d.version_name + '（' + (d.size/1048576).toFixed(1) + ' MB）\n\n位置：' + d.path);
      this.renderBackupList();
    } catch (e) {
      alert('备份失败：' + e.message);
    } finally {
      this.busy = false;
      b.disabled = false;
      b.textContent = old;
    }
  },

  openFolder(path){
    fetchT('/api/update/open-folder' + (path ? '?path=' + encodeURIComponent(path) : ''))
      .catch(()=>{ /* 打开文件夹失败无所谓 */ });
  },
};
try { UpdUI.init(); } catch (e) { /* 更新模块初始化失败不影响主功能 */ }
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
