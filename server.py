#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""行业主力净额选股（腾讯数据）· 本地服务

用法：
  py -3 server.py                      # 启动后自动打开浏览器  http://127.0.0.1:<port>/
  py -3 server.py --port 8800 --no-open
  py -3 server.py --verbose            # 打印每个请求日志

流程：选日期 → 行业主力净额 TOP5 → 点击行业取成分股 → 三排行（净成占比 / 净流占比 / 主力净额）+ 筛选 → 悬停看分时
数据：全部来自腾讯财经公开接口（见 tencent.py），纯标准库，无需安装任何第三方包。
"""
import argparse
import datetime
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import export as exporter  # noqa: E402
import redis_store  # noqa: E402
import tencent as tx  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
redis_store.load_dotenv(os.path.join(HERE, ".env"))
REF_BOARD = "pt01801054"          # 小金属：用于探测可用交易日（腾讯资金流历史 tx.HIST_DAYS 个交易日）
MAIN_PREFIX = ("sh60", "sz00")    # 主板：沪 60xxxx；深 00xxxx / 001 / 002 / 003（原中小板已并入主板）
API_VERSION = 6                   # 页面启动时比对，防止改了代码但服务端未重启
VERBOSE = False

# ------------------------------------------------------------------ 定时导出：每个交易日 EXPORT_AT 触发，导出最新交易日全部行业到 <YYYYMM>/
AUTO_EXPORT = {"enabled": True, "time": "15:01", "date": None, "result": None, "running": False, "last": None}
#   date    = 已成功导出的日期（同一天不重复；服务重启后仍生效）
#   last    = 最近一次尝试 {date, ts, ok, folder|error, elapsed}，供页头 / /api/status 展示
#   result  = 当日成功结果（供页面展示路径与 ZIP 链接）
_AELOCK = threading.Lock()

# ------------------------------------------------------------------ 进度（供前端轮询）
PROGRESS = {}
_PLOCK = threading.Lock()


def progress_set(key, done, total, label=""):
    with _PLOCK:
        PROGRESS[key] = {"done": done, "total": total, "label": label, "ts": time.time()}


def progress_clear(key):
    with _PLOCK:
        PROGRESS.pop(key, None)


def progress_get(key):
    with _PLOCK:
        p = PROGRESS.get(key)
        if not p:
            return None
        return {"done": p["done"], "total": p["total"], "label": p["label"]}


# ------------------------------------------------------------------ 规则
def is_main_board(symbol, stock_type=""):
    """主板判定：代码前缀 60/00，且腾讯类型为 GP-A（排除创业板 GP-A-CYB / 科创板 GP-A-KCB / 北交所 GP）。"""
    return symbol[:4] in MAIN_PREFIX and stock_type in ("", "GP-A")


def is_st(name):
    n = (name or "").upper().replace(" ", "")
    return "ST" in n or "退" in n


# ------------------------------------------------------------------ 筛选条件持久化（Redis）
FILTER_NUM_FIELDS = ("pctMin", "pctMax", "lb", "amt", "ltszMin", "ltszMax")


def clean_filter(raw):
    """校验并规范化前端提交的股票筛选条件。amt / ltsz* 单位均为元。"""
    if not isinstance(raw, dict):
        raise ValueError("filter 必须是对象")
    out = {}
    for k in FILTER_NUM_FIELDS:
        v = raw.get(k)
        if v is None or v == "":
            out[k] = None
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"筛选字段 {k} 必须是数字或 null")
        v = float(v)
        if not math.isfinite(v):
            raise ValueError(f"筛选字段 {k} 不是有效数字")
        out[k] = v
    out["netPos"] = bool(raw.get("netPos", False))
    return out


def saved_filter_get():
    data = redis_store.get_json()
    if not data:
        return {"ok": True, "filter": None, "savedAt": None}
    if isinstance(data, dict) and "filter" in data:
        flt, saved_at = data.get("filter"), data.get("savedAt")
    else:
        flt, saved_at = data, None
    if flt is not None:
        try:
            flt = clean_filter(flt)
        except ValueError:
            flt = None
    return {"ok": True, "filter": flt, "savedAt": saved_at}


# ------------------------------------------------------------------ 日历
def trading_calendar():
    """腾讯资金流可回查的交易日（近 tx.HIST_DAYS 个），最早 → 最新。

    最新交易日取上证指数行情时间戳的日期；腾讯夜间会把当日从 historyFundFlow 移出、但 todayFundFlow 仍保留，
    因此最新交易日的净额一律取 todayFundFlow，历史日期取 historyFundFlow。
    """
    latest = tx.latest_trade_date(ttl=60)
    ff = tx.fetch_fund_flow(REF_BOARD, ttl=60)
    dates = {h["date"] for h in ff["hist"] if h.get("date")}
    dates.add(latest)
    if not dates:
        raise RuntimeError("无法获取交易日历（腾讯资金流接口无返回）")
    return sorted(dates)


def net_on(ff, date, latest):
    """某只标的在 date 的主力净额（元）：最新交易日取 todayFundFlow，否则取历史序列。"""
    if date == latest:
        return ff["net_today"]
    return next((h["net"] for h in ff["hist"] if h["date"] == date), None)


def check_date(date):
    cal = trading_calendar()
    if date not in cal:
        raise ValueError(f"{date} 不在可查范围：腾讯资金流仅保留近 {len(cal)} 个交易日（{cal[0]} ~ {cal[-1]}），且须为交易日")
    return cal


# ------------------------------------------------------------------ 行业 TOP
def build_industries(date):
    cal = check_date(date)
    latest = cal[-1]
    is_latest = date == latest
    boards = tx.fetch_board_list(ttl=120)
    by_code = {b["code"]: b for b in boards}
    codes = list(by_code)
    pkey = ("industries", date)
    progress_set(pkey, 0, len(codes), "行业资金流")

    def on_done(done, total):
        progress_set(pkey, done, total, "行业资金流")

    try:
        flows = tx.pmap_safe(lambda c: tx.fetch_fund_flow(c, ttl=60 if is_latest else 1800), codes, on_done)
    finally:
        progress_clear(pkey)
    items, errors = [], 0
    for fl in flows:
        if "error" in fl:
            errors += 1
            continue
        b = by_code.get(fl["code"], {})
        hist = fl["hist"]
        net = net_on(fl, date, latest)
        idx = next((i for i, h in enumerate(hist) if h["date"] == date), None)
        price = hist[idx]["price"] if idx is not None else (b.get("price") if is_latest else None)
        prev = hist[idx - 1]["price"] if idx is not None and idx > 0 else None
        pct = b.get("pct") if is_latest else (
            (price / prev - 1) * 100 if (price and prev) else None)
        if net is None and idx is None:
            continue
        prev_net = hist[idx - 1]["net"] if (idx is not None and idx > 0) else (hist[-1]["net"] if (idx is None and hist) else None)
        items.append({
            "code": fl["code"],
            "name": b.get("name") or fl["code"],
            "net": net, "prev_net": prev_net,
            "inflow": fl["in_today"] if is_latest else None,
            "outflow": fl["out_today"] if is_latest else None,
            "pct": pct,
            "price": price,
            "lead": ({"code": b.get("lead_code"), "name": b.get("lead_name"),
                      "pct": b.get("lead_pct"), "price": b.get("lead_price")} if is_latest else None),
            "flow_rank": fl["rank"] if is_latest else "",
        })
    items.sort(key=lambda x: -(x["net"] if x["net"] is not None else -1e18))
    return {
        "date": date, "latest": latest, "is_latest": is_latest,
        "calendar": cal, "asof": time.strftime("%H:%M:%S"),
        "tier": "latest" if is_latest else "history",
        "items": items, "errors": errors,
    }


# ------------------------------------------------------------------ 成分股 + 指标
def _today_metrics(row):
    """最新交易日：直接用腾讯全市场快照（含 zljlr / 量比 / 换手，均为腾讯口径）。万元 → 元，亿元 → 元。"""
    return {
        "price": row["price"], "pct": row["pct"], "net": (row["net"] or 0) * 1e4,
        "inflow": row["in"] * 1e4 if row["in"] is not None else None,
        "outflow": row["out"] * 1e4 if row["out"] is not None else None,
        "amount": (row["amount"] or 0) * 1e4,
        "lb": row["lb"], "hsl": row["hsl"], "volume": (row["volume"] or 0) * 100,
        "high": None, "low": None,
    }


def _hist_metrics(symbol, date, latest):
    """历史日期：主力净额取资金流历史序列；涨幅 / 成交额 / 换手 / 量比由日 K 推算。"""
    ff = tx.fetch_fund_flow(symbol, ttl=1800)
    net = net_on(ff, date, latest)
    bars = tx.fetch_daily(symbol, 40, ttl=1800)
    m = {"net": net, "price": None, "pct": None, "inflow": None, "outflow": None,
         "amount": None, "lb": None, "hsl": None, "volume": None, "high": None, "low": None}
    i = next((k for k, b in enumerate(bars) if b["date"] == date), None)
    if i is None:
        return m
    b = bars[i]
    prev = bars[i - 1]["close"] if i > 0 else None
    prev5 = bars[max(0, i - 5):i]
    vol5 = sum(x["volume"] or 0 for x in prev5) / len(prev5) if prev5 else 0
    m.update({
        "price": b["close"], "pct": (b["close"] / prev - 1) * 100 if prev else None,
        "amount": (b["amount"] or 0) * 1e4, "lb": (b["volume"] / vol5) if vol5 and b["volume"] else None,
        "hsl": b["turnover"], "volume": (b["volume"] or 0) * 100,
        "high": b["high"], "low": b["low"],
    })
    return m


def _compose(row, m, date_is_latest, error=None):
    symbol, name = row["symbol"], row["name"]
    net, amount = m.get("net"), m.get("amount")
    ltsz = (row.get("ltsz") or 0) * 1e8          # 流通市值（亿 → 元）
    if not date_is_latest and ltsz and row.get("price") and m.get("price"):
        # 历史日期流通市值 ≈ 当前流通市值 × (当日收盘 / 现价)，忽略股本变动
        ltsz = ltsz * m["price"] / row["price"]
    return {
        "symbol": symbol, "code": symbol[2:], "name": name,
        "main": is_main_board(symbol, row.get("stock_type", "")), "st": is_st(name),
        "price": m.get("price"), "pct": m.get("pct"), "net": net,
        "inflow": m.get("inflow"), "outflow": m.get("outflow"),
        "amount": amount, "ltsz": ltsz if ltsz else None, "lb": m.get("lb"), "hsl": m.get("hsl"),
        "volume": m.get("volume"), "high": m.get("high"), "low": m.get("low"),
        "net_in_ratio": (net / amount * 100) if net is not None and amount else None,
        "net_float_ratio": (net / ltsz * 100) if net is not None and ltsz else None,
        "error": error,
    }


def stocks_for_board(board_code, board_name, date, rows, latest, on_progress=None):
    """成分股 + 指标。最新交易日用腾讯全市场快照；历史日期逐股取资金流历史与日 K（on_progress(done,total) 可选）。"""
    is_latest = date == latest
    out, errors = [], 0
    if is_latest:
        allrows = tx.fetch_all_stocks(ttl=60)
        missing = [r for r in rows if (allrows.get(r["symbol"]) or {}).get("net") is None]
        extra_by = {}
        if missing:
            extra = tx.pmap_safe(lambda r: _hist_metrics(r["symbol"], date, latest), missing, on_progress)
            extra_by = {r["symbol"]: m for r, m in zip(missing, extra)}
        for r in rows:
            a = allrows.get(r["symbol"])
            if a and a.get("net") is not None:
                out.append(_compose(r, _today_metrics(a), True))
            else:
                m = extra_by.get(r["symbol"]) or {}
                out.append(_compose(r, m if "error" not in m else {}, True, m.get("error")))
                errors += 1 if "error" in m else 0
    else:
        ms = tx.pmap_safe(lambda r: _hist_metrics(r["symbol"], date, latest), rows, on_progress)
        for r, m in zip(rows, ms):
            if "error" in m:
                errors += 1
                out.append(_compose(r, {}, False, m["error"]))
            else:
                out.append(_compose(r, m, False))
    return {
        "date": date, "latest": latest, "tier": "latest" if is_latest else "history",
        "industry": {"code": board_code, "name": board_name, "pct_today": None},
        "count": len(out), "errors": errors, "stocks": out,
    }


def build_stocks(board_code, date):
    cal = check_date(date)
    latest = cal[-1]
    boards = {b["code"]: b for b in tx.fetch_board_list(ttl=120)}
    board = boards.get(board_code)
    if board is None:
        raise ValueError(f"未知行业代码 {board_code}")
    pkey = ("stocks", board_code, date)
    rows = tx.fetch_board_stocks(board_code, ttl=120)

    def on_progress(d, t):
        progress_set(pkey, d, t, "成分股资金流 + 日K")

    progress_set(pkey, 0, 0, "全市场快照")
    try:
        data = stocks_for_board(board_code, board["name"], date, rows, latest, on_progress)
    finally:
        progress_clear(pkey)
    data["industry"]["pct_today"] = board.get("pct")
    return data


# ------------------------------------------------------------------ 导出文件夹（离线网页 + 数据）
def ranking_symbols(stocks_data, top=5):
    """三排行涉及的个股代码（主板非ST，各取前 top）。"""
    pool = [s for s in stocks_data["stocks"] if s["main"] and not s["st"]]
    syms = set()
    for key in ("net_in_ratio", "net_float_ratio", "net"):
        for s in sorted([s for s in pool if s.get(key) is not None], key=lambda s: -s[key])[:top]:
            syms.add(s["symbol"])
    return sorted(syms)


def build_export_folder(date, current_code, open_folder=True):
    """在项目目录生成 <YYYYMM>/导出_<日期>_<时间>/（按所选日期的月份归档）：index.html（与页面同份）+ chart.js + data.js（124 个行业与成分股）+ CSV/JSON。
    历史日期逐股取数成本高，仅导出净额前 30 的行业 + 当前行业；最新交易日全量。"""
    t0 = time.time()
    cal = check_date(date)
    latest = cal[-1]
    ind_data = build_industries(date)
    items = ind_data["items"]
    if not items:
        raise ValueError("没有行业数据可导出")
    keep = {i["code"] for i in items} if date == latest else ({i["code"] for i in items[:30]} | {current_code})
    pkey = ("export", date)
    stocks_by_code = {}
    try:
        for n, it in enumerate([i for i in items if i["code"] in keep], 1):
            progress_set(pkey, n - 1, len(keep), f"导出：{it['name']} 成分股")
            rows = tx.fetch_board_stocks(it["code"], ttl=120)
            stocks_by_code[it["code"]] = stocks_for_board(it["code"], it["name"], date, rows, latest,
                                                            lambda d, t: progress_set(pkey, n - 1, len(keep), "导出：成分股资金流 + 日K"))
    finally:
        progress_clear(pkey)
    # 分分钟主力净流入（腾讯该接口不允许跨域，离线页面取不到）：内嵌当前行业三排行个股 + TOP5 板块，仅最新交易日
    trend = {}
    if date == latest and current_code in stocks_by_code:
        syms = ranking_symbols(stocks_by_code[current_code]) + [i["code"] for i in items[:5]]

        def load(sym):
            try:
                return sym, [[x["t"], x["net"]] for x in tx.fetch_fund_trend(sym, ttl=600)]
            except Exception:  # noqa: BLE001
                return sym, None
        for sym, t in tx.pmap(load, syms):
            if t:
                trend[sym] = t
    folder, files = exporter.write_export_folder(HERE, date, ind_data, stocks_by_code, current_code, trend,
                                                 latest=latest, today=time.strftime("%Y-%m-%d"))
    if open_folder and sys.platform.startswith("win"):
        try:
            os.startfile(folder)  # Windows 本机：在资源管理器中打开；Linux 服务器上改为页面里提供 ZIP 下载
        except Exception:  # noqa: BLE001
            pass
    prune_exports()
    return {
        "ok": True, "folder": folder, "name": os.path.basename(folder), "files": files, "date": date,
        "tier": "latest" if date == latest else "history",
        "industries": len(stocks_by_code), "industries_total": len(items),
        "stocks": sum(sd["count"] for sd in stocks_by_code.values()), "elapsed": round(time.time() - t0, 1),
        "zip_url": "/api/export-zip?folder=" + os.path.basename(folder),
    }


# ------------------------------------------------------------------ 定时导出（内置调度）
def _parse_hhmm(s):
    try:
        h, m = s.strip().split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except (ValueError, AttributeError):
        pass
    raise ValueError(f"时间格式应为 HH:MM，收到 {s!r}")


def auto_export_status():
    """定时导出状态（给 /api/status 与页头）。"""
    with _AELOCK:
        d = dict(AUTO_EXPORT)
    latest = None
    try:
        latest = trading_calendar()[-1]
    except Exception:  # noqa: BLE001
        pass
    today = time.strftime("%Y-%m-%d")
    h, m = _parse_hhmm(d["time"])
    now = datetime.datetime.now()
    nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= now:
        nxt += datetime.timedelta(days=1)
    done_date = d["date"]
    if done_date is None and latest and latest in _exported_dates():
        done_date = latest                    # 重启后内存状态为空，但磁盘上已有最新交易日的导出文件夹
    return {
        "enabled": d["enabled"], "time": d["time"], "today": today, "latest": latest,
        "done_date": done_date,
        "done_today": done_date == today,
        "running": d["running"], "last": d["last"],
        "next": nxt.strftime("%Y-%m-%d %H:%M"),
    }


def _exported_dates(keep_months=3):
    """扫描磁盘上最近 keep_months 个月份文件夹，返回已存在的导出日期集合 {YYYY-MM-DD}（以磁盘为准，服务重启不丢）。"""
    dates = set()
    try:
        months = sorted(d for d in os.listdir(HERE) if exporter.MONTH_RE.match(d) and os.path.isdir(os.path.join(HERE, d)))[-keep_months:]
        for mo in months:
            for name in os.listdir(os.path.join(HERE, mo)):
                m = exporter.FOLDER_RE.match(name)
                if m and os.path.isdir(os.path.join(HERE, mo, name)):
                    d = m.group(1)
                    dates.add(f"{d[:4]}-{d[4:6]}-{d[6:]}")
    except Exception:  # noqa: BLE001
        pass
    return dates


def _already_exported(date):
    return AUTO_EXPORT["date"] == date or date in _exported_dates()


def run_auto_export(trigger="schedule"):
    """执行一次定时导出：最新交易日、全部行业（TOP1 作为当前行业）。同一天已导出则跳过；与手动导出共用 build_export_folder。
    trigger: schedule（定时）/ startup（启动补偿）/ manual（页面手动触发）。返回结果字典。"""
    with _AELOCK:
        if AUTO_EXPORT["running"]:
            return {"ok": False, "skipped": True, "reason": "正在导出中"}
        AUTO_EXPORT["running"] = True
    t0 = time.time()
    date = None
    try:
        date = trading_calendar()[-1]                    # 最新交易日
        today = time.strftime("%Y-%m-%d")
        if trigger == "schedule" and date != today:
            # 定时触发只导出当天：周末 / 节假日 latest 停在上一交易日，不重复导出
            _auto_export_record(date, False, None, f"非交易日，跳过（最新交易日 {date}）", t0, trigger, skipped=True)
            return {"ok": False, "skipped": True, "reason": "非交易日"}
        if _already_exported(date):
            # 同一天只导一次：含磁盘上已存在的 导出_<date>_*/（手动「导出」或重启前定时导出的）
            with _AELOCK:
                AUTO_EXPORT["date"] = date
            _auto_export_record(date, False, None, f"{date} 已导出，跳过", t0, trigger, skipped=True)
            return {"ok": False, "skipped": True, "reason": "当日已导出"}
        cur = build_industries(date)["items"][0]["code"]        # 当前行业 = 主力净额 TOP1（离线页默认选中）
        res = build_export_folder(date, cur, open_folder=False)   # 后台导出：不弹资源管理器
        with _AELOCK:
            AUTO_EXPORT["date"] = date
        _auto_export_record(date, True, res.get("folder"), None, t0, trigger)
        print(f"  [定时导出] {date} 完成 → {res.get('folder')}（{res.get('elapsed')}s，{res.get('industries')} 个行业，{res.get('stocks')} 条）", flush=True)
        return {"ok": True, **res}
    except Exception as exc:  # noqa: BLE001
        _auto_export_record(date, False, None, str(exc), t0, trigger)
        print(f"  [定时导出] {date or '?'} 失败：{exc}", flush=True)
        return {"ok": False, "error": str(exc)}
    finally:
        with _AELOCK:
            AUTO_EXPORT["running"] = False


def _auto_export_record(date, ok, folder, error, t0, trigger, skipped=False):
    with _AELOCK:
        if skipped and AUTO_EXPORT["last"] and AUTO_EXPORT["last"]["ok"] and AUTO_EXPORT["last"]["date"] == date:
            return                      # 同日已成功导出后的「跳过」不覆盖成功记录（页头仍显示成功路径）
        AUTO_EXPORT["last"] = {"date": date, "ok": ok, "folder": folder, "error": error, "skipped": skipped,
                                "trigger": trigger, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "elapsed": round(time.time() - t0, 1)}


def auto_export_loop():
    """调度线程：到点且当天（交易日）未导出 → 触发；服务在触发时间之后才启动则启动即补导。"""
    if not AUTO_EXPORT["enabled"]:
        return
    h, m = _parse_hhmm(AUTO_EXPORT["time"])
    now = datetime.datetime.now()
    if (now.hour, now.minute) >= (h, m):
        run_auto_export("startup")          # 启动补偿：收盘快照不随时间变化，晚导也完整（当天磁盘上已有导出则内部跳过）
    while True:
        now = datetime.datetime.now()
        h, m = _parse_hhmm(AUTO_EXPORT["time"])
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if now >= target:
            target += datetime.timedelta(days=1)
        wait = (target - now).total_seconds()
        if wait > 0:
            time.sleep(min(wait, 30))       # 分段睡眠：Ctrl+C / 休眠唤醒后能及时重新对时
            continue
        run_auto_export("schedule")
        time.sleep(31)                       # 跨过触发分钟，避免同一分钟内重复检查


def prune_exports(keep=10):
    """每个月份文件夹（<YYYYMM>/）内只保留最近 keep 个导出文件夹，空月份文件夹一并删除，避免服务器上越积越多。
    项目根目录下早期未归档的 导出_* 文件夹不在此列（不动）。"""
    try:
        for d in sorted(os.listdir(HERE)):
            month_path = os.path.join(HERE, d)
            if not (exporter.MONTH_RE.match(d) and os.path.isdir(month_path)):
                continue
            dirs = sorted(x for x in os.listdir(month_path)
                          if exporter.FOLDER_RE.match(x) and os.path.isdir(os.path.join(month_path, x)))
            for x in dirs[:-keep] if len(dirs) > keep else []:
                shutil.rmtree(os.path.join(month_path, x), ignore_errors=True)
            if not os.listdir(month_path):               # 只删空目录（os.rmdir），月份文件夹里有其他文件时保留
                os.rmdir(month_path)
    except Exception:  # noqa: BLE001
        pass


def zip_export_folder(name):
    """把某个导出文件夹打包为 zip 字节流（远程部署时下载用）。文件夹在 <项目>/<YYYYMM>/ 下，月份由文件夹名推出。"""
    src = exporter.resolve_folder(HERE, name)
    if not os.path.isdir(src):
        raise ValueError(f"导出文件夹不存在：{name}")
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(src):
            for fn in files:
                full = os.path.join(root, fn)
                zf.write(full, os.path.join(name, os.path.relpath(full, src)))   # zip 内以导出文件夹名为根，不含月份文件夹
    return buf.getvalue(), name + ".zip"


# ------------------------------------------------------------------ 分时 / 日 K（悬停：当日 + 次日；个股 sh600000 与行业板块 pt01801054 通用）
def _minute_points(day):
    if not day:
        return None
    pts = []
    for hhmm, price, vol, amt in day["points"]:
        vwap = amt / (vol * 100) if (vol and amt is not None) else None
        pts.append([hhmm, price, vol, amt, vwap])
    return {"points": pts}


def build_minute(symbol, date):
    cal = check_date(date)
    latest = cal[-1]
    is_latest = date == latest
    ttl = 60 if is_latest else 1800
    md = tx.fetch_minute_days(symbol, ttl=ttl)
    bars = tx.fetch_daily(symbol, 40, ttl=ttl)
    by_date = {b["date"]: b for b in bars}
    days_by_date = {d["date"]: d for d in md["days"]}

    def day_pack(d, prec):
        """某一交易日的分时包：分时（近 5 日腾讯保留）或日 K 回退。"""
        bar = by_date.get(d)
        return {
            "date": d, "prec": prec, "close": bar["close"] if bar else None,
            "minute": _minute_points(days_by_date.get(d.replace("-", ""))),
            "bar": bar,
            "pct": (bar["close"] / prec - 1) * 100 if (bar and prec) else None,
        }

    dates = [b["date"] for b in bars]
    i = dates.index(date) if date in dates else None
    prev_close = bars[i - 1]["close"] if (i is not None and i > 0) else None
    bar = by_date.get(date)
    close = bar["close"] if bar else None
    pack = day_pack(date, prev_close)

    # 下一交易日：按交易日历取；若已是最新交易日则为 None
    idx = cal.index(date)
    next_date = cal[idx + 1] if idx + 1 < len(cal) else None
    ff = tx.fetch_fund_flow(symbol, ttl=ttl)
    pack["net"] = net_on(ff, date, latest)
    nxt = day_pack(next_date, close) if next_date else None
    if nxt:
        nxt["net"] = net_on(ff, next_date, latest)          # 次日主力净额（资金流历史）
        nb = nxt["bar"]
        nxt["amount"] = nb["amount"] * 1e4 if nb and nb.get("amount") is not None else None

    flow = None
    if is_latest:
        try:
            trend = tx.fetch_fund_trend(symbol, ttl=60)
            if trend:
                flow = [[t["t"], t["net"], t["in"], t["out"]] for t in trend]
        except Exception:  # noqa: BLE001
            flow = None
    return {
        "api": API_VERSION,
        "symbol": symbol, "name": md.get("name") or "", "date": date,
        "latest": latest, "minute_days": [d["date"] for d in md["days"]],
        "prec": pack["prec"], "close": close, "minute": pack["minute"], "flow": flow, "net": pack["net"],
        "bar": bar, "pct": pack["pct"], "daily": bars,
        "next": nxt,
    }


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "IndustryFlow/1.0"

    def log_message(self, fmt, *args):  # noqa: A003
        if VERBOSE:
            sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype):
        with open(path, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _download(self, body, fname):
        from urllib.parse import quote
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(fname))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        q = parse_qs(u.query)
        date = (q.get("date") or [None])[0]
        try:
            if u.path in ("/", "/index.html"):
                return self._file(os.path.join(HERE, "index.html"), "text/html; charset=utf-8")
            if u.path == "/chart.js":
                return self._file(os.path.join(HERE, "chart.js"), "application/javascript; charset=utf-8")
            if u.path == "/api/export-folder":
                # 一键导出到项目目录下的文件夹：与页面同份 index.html + data.js（可切换行业）+ CSV/JSON
                date = date or trading_calendar()[-1]
                code = (q.get("industry") or [None])[0] or build_industries(date)["items"][0]["code"]
                return self._json(build_export_folder(date, code, open_folder=(q.get("open") or ["1"])[0] != "0"))
            if u.path == "/api/export-zip":
                blob, fname = zip_export_folder((q.get("folder") or [""])[0])
                return self._download(blob, fname)
            if u.path == "/api/calendar":
                cal = trading_calendar()
                return self._json({"latest": cal[-1], "dates": cal, "today": time.strftime("%Y-%m-%d")})
            if u.path == "/api/industries":
                date = date or trading_calendar()[-1]
                return self._json(build_industries(date))
            m = re.match(r"^/api/industry/([A-Za-z0-9_]+)/stocks$", u.path)
            if m:
                date = date or trading_calendar()[-1]
                return self._json(build_stocks(m.group(1), date))
            m = re.match(r"^/api/minute/([a-z]{2}\d{6,8})$", u.path)   # 个股 6 位 / 行业板块 8 位代码
            if m:
                date = date or trading_calendar()[-1]
                return self._json(build_minute(m.group(1), date))
            if u.path == "/api/progress":
                kind = (q.get("kind") or [""])[0]
                code = (q.get("code") or [""])[0]
                date = date or ""
                key = ("industries", date) if kind == "industries" else ("stocks", code, date) if kind == "stocks" else ("export", date)
                return self._json({"progress": progress_get(key)})
            if u.path == "/api/filter":
                return self._json(saved_filter_get())
            if u.path == "/api/refresh":
                tx.CACHE.clear()
                return self._json({"ok": True, "cache": tx.CACHE.size()})
            if u.path == "/api/status":
                return self._json({"ok": True, "api": API_VERSION, "cache": tx.CACHE.size(), "time": time.strftime("%H:%M:%S"),
                                   "auto_export": auto_export_status()})
            if u.path == "/api/auto-export":   # 手动触发一次定时导出（等价于定时到点）
                if not AUTO_EXPORT["enabled"]:
                    return self._json({"ok": False, "error": "定时导出已禁用（--no-auto-export）"}, 400)
                return self._json(run_auto_export("manual"))
            self._json({"error": "not found"}, 404)
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"取数失败：{exc}"}, 502)

    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        if u.path != "/api/filter":
            return self._json({"error": "not found"}, 404)
        try:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > 65536:
                raise ValueError("请求体为空或过大")
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("请求体不是合法 JSON") from exc
            raw = payload.get("filter") if isinstance(payload, dict) and "filter" in payload else payload
            flt = clean_filter(raw)
            saved_at = time.strftime("%Y-%m-%d %H:%M:%S")
            redis_store.set_json({"filter": flt, "savedAt": saved_at})
            return self._json({"ok": True, "filter": flt, "savedAt": saved_at})
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"保存筛选失败：{exc}"}, 502)

    def do_DELETE(self):  # noqa: N802
        u = urlparse(self.path)
        if u.path != "/api/filter":
            return self._json({"error": "not found"}, 404)
        try:
            deleted = redis_store.delete()
            return self._json({"ok": True, "deleted": deleted})
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"清除保存的筛选失败：{exc}"}, 502)


def warm_up():
    """启动后预热：日历、最新日期行业 TOP、全市场快照，首屏与第一次点击都能秒开。"""
    try:
        t0 = time.time()
        latest = trading_calendar()[-1]
        build_industries(latest)
        tx.fetch_all_stocks(ttl=60)
        print(f"  预热完成 {time.time() - t0:.1f}s  最新交易日 {latest}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"  预热失败（页面仍可用，会按需拉取）：{exc}", flush=True)


def pick_port(host, start, tries=30):
    for port in range(start, start + tries):
        try:
            return ThreadingHTTPServer((host, port), Handler)
        except OSError:
            continue
    raise SystemExit(f"{start}~{start + tries - 1} 端口均被占用，请用 --port 指定")


def lan_ip():
    """本机局域网 IP（绑 0.0.0.0 时提示用；取不到返回 None）。"""
    try:
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("223.5.5.5", 80))
            return s.getsockname()[0]
    except Exception:  # noqa: BLE001
        return None


def main():
    global VERBOSE
    ap = argparse.ArgumentParser(description="行业主力净额选股（腾讯数据）")
    ap.add_argument("--port", type=int, default=8766, help="起始端口（被占用则自动顺延）")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址；部署到云服务器供远程访问用 0.0.0.0")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器（无桌面的服务器自动跳过）")
    ap.add_argument("--verbose", action="store_true", help="打印请求日志")
    ap.add_argument("--export-time", default=AUTO_EXPORT["time"], help=f"定时导出触发时间 HH:MM，仅交易日生效（默认 {AUTO_EXPORT['time']}）")
    ap.add_argument("--no-auto-export", action="store_true", help="关闭定时导出")
    args = ap.parse_args()
    VERBOSE = args.verbose
    AUTO_EXPORT["time"] = args.export_time
    _parse_hhmm(AUTO_EXPORT["time"])                     # 启动时校验格式，非法直接报错退出
    AUTO_EXPORT["enabled"] = not args.no_auto_export

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

    srv = pick_port(args.host, args.port)
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print("=" * 56)
    print("  行业主力净额选股 · 腾讯数据")
    print(f"  本机访问：{url}")
    if args.host == "0.0.0.0":
        ip = lan_ip()
        if ip:
            print(f"  局域网/公网访问：http://{ip}:{port}/   （需在云安全组 / 防火墙放行 TCP {port}）")
        print("  注意：服务无登录验证，请用安全组限制来源 IP 或通过 SSH 隧道访问")
    print("  数据：腾讯财经公开接口（主力 = 超大单 + 大单）")
    if AUTO_EXPORT["enabled"]:
        st = auto_export_status()
        hh, mm = _parse_hhmm(AUTO_EXPORT["time"])
        now = datetime.datetime.now()
        pending = (now.hour, now.minute) >= (hh, mm) and not st["done_today"]   # 已过触发时间且今天还没导出 → 调度线程启动即补导
        done = "今日已导出" if st["done_today"] else ("启动后立即补导今日数据" if pending else f"下次 {st['next']}")
        print(f"  定时导出：每交易日 {AUTO_EXPORT['time']} → <YYYYMM>/导出_<日期>_<时分>/（{done}）")
    else:
        print("  定时导出：已关闭（--no-auto-export）")
    print("  关闭服务：Ctrl+C")
    print("=" * 56, flush=True)
    threading.Thread(target=warm_up, daemon=True).start()
    threading.Thread(target=auto_export_loop, daemon=True, name="auto-export").start()
    headless = sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if not args.no_open and not headless:
        def _open():
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
        threading.Timer(0.6, _open).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
