# -*- coding: utf-8 -*-
"""导出文件夹：与页面完全一致的离线网页 + 数据。

目录结构（生成在项目目录下，按页面所选日期的月份归档：<YYYYMM>/导出_<日期>_<时分>/，如 202612/导出_20261203_1519/）
  index.html   与线上页面同一份文件，仅多一行 <script src="data.js">；页面检测到 window.__EXPORT_DATA__ 即进入离线模式
  chart.js     绘图库（同份复制）
  data.js      window.__EXPORT_DATA__ = {...}：行业榜、全部行业成分股与指标、当前行业、（最新交易日）分分钟主力净流入
  行业主力净额_<日期>.csv / 成分股_全部行业_<日期>.csv / 三排行_全部行业_<日期>.csv / 数据_<日期>.json / 说明.txt

离线页面里悬停分时由浏览器直接向腾讯接口取（这些接口允许跨域）；分分钟主力净流入接口不允许跨域，故内嵌。
"""
import csv
import io
import json
import os
import re
import shutil
import time

RANKS = [("净成占比", "net_in_ratio"), ("净流占比", "net_float_ratio"), ("主力净额", "net")]

# 导出目录结构：导出文件夹名 导出_<YYYYMMDD>_<HHMM>，位于同月份的 <YYYYMM>/ 文件夹内
FOLDER_RE = re.compile(r"^导出_(\d{8})_\d{4}$")
MONTH_RE = re.compile(r"^\d{6}$")


def month_of(date):
    """导出日期 → 月份文件夹名：2026-12-03 → 202612（按页面所选日期归档，与文件夹名里的日期一致）。"""
    return date.replace("-", "")[:6]


def export_rel_path(date, hhmm):
    """导出文件夹相对项目目录的路径：<YYYYMM>/导出_<YYYYMMDD>_<HHMM>。"""
    return os.path.join(month_of(date), f"导出_{date.replace('-', '')}_{hhmm}")


def resolve_folder(project_dir, name):
    """由导出文件夹名反查实际路径（月份文件夹由名字里的日期推出，不接受任意路径）；名字不合法抛 ValueError。"""
    m = FOLDER_RE.match(name or "")
    if not m:
        raise ValueError("导出文件夹名不合法")
    return os.path.join(project_dir, m.group(1)[:6], name)


# ------------------------------------------------------------------ 格式化
def _yi(v):
    return "" if v is None else f"{v / 1e8:.4f}"


def _pct(v):
    return "" if v is None else f"{v:.2f}"


def _n(v, d=2):
    return "" if v is None else f"{v:.{d}f}"


def csv_text(header, rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


def write_text(path, text, bom=False):
    with open(path, "w", encoding="utf-8-sig" if bom else "utf-8", newline="\n") as fh:
        fh.write(text)


# ------------------------------------------------------------------ 组装
def write_export_folder(project_dir, date, ind_data, stocks_by_code, current_code, trend, latest, today):
    items = ind_data["items"]
    tier = ind_data["tier"]
    generated = time.strftime("%Y-%m-%d %H:%M:%S")
    folder = os.path.join(project_dir, export_rel_path(date, time.strftime("%H%M")))
    if os.path.isdir(folder):
        shutil.rmtree(folder)
    os.makedirs(folder)                                  # 月份文件夹 <YYYYMM>/ 不存在时自动创建
    files = []

    # 1) 页面与绘图库：同份复制，index.html 注入 data.js 引用
    src_html = open(os.path.join(project_dir, "index.html"), encoding="utf-8").read()
    marker = '<script src="chart.js"></script>'
    if marker in src_html:
        src_html = src_html.replace(marker, '<script src="data.js"></script>\n' + marker, 1)
    else:
        src_html = src_html.replace("<script>\n(() => {", '<script src="data.js"></script>\n<script>\n(() => {', 1)
    write_text(os.path.join(folder, "index.html"), src_html)
    files.append("index.html")
    shutil.copyfile(os.path.join(project_dir, "chart.js"), os.path.join(folder, "chart.js"))
    files.append("chart.js")

    # 2) 数据（离线页面的唯一数据源）
    data = {
        "date": date, "latest": latest, "today": today, "tier": tier, "generated": generated,
        "current": current_code, "industries": ind_data, "stocks": stocks_by_code, "trend": trend,
    }
    json_text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    write_text(os.path.join(folder, "data.js"), "window.__EXPORT_DATA__ = " + json_text.replace("</", "<\\/") + ";\n")
    files.append("data.js")
    write_text(os.path.join(folder, f"数据_{date}.json"), json_text)
    files.append(f"数据_{date}.json")

    # 3) CSV
    ind_rows = [[i + 1, it["code"], it["name"], _yi(it["net"]), _yi(it.get("prev_net")), _pct(it["pct"]), _yi(it["inflow"]), _yi(it["outflow"]),
                 _n(it["price"]), (it.get("lead") or {}).get("name") or "", (it.get("lead") or {}).get("code") or "", _pct((it.get("lead") or {}).get("pct"))]
                for i, it in enumerate(items)]
    p = os.path.join(folder, f"行业主力净额_{date}.csv")
    write_text(p, csv_text(["名次", "行业代码", "行业名称", "主力净额(亿)", "前一交易日净额(亿)", "涨幅%", "主力流入(亿)", "主力流出(亿)", "板块指数", "领涨股", "领涨股代码", "领涨股涨幅%"], ind_rows), bom=True)
    files.append(os.path.basename(p))

    stk_rows = []
    rank_rows = []
    exported_names = []
    for it in items:
        sd = stocks_by_code.get(it["code"])
        if not sd:
            continue
        exported_names.append(it["name"])
        name = sd["industry"]["name"]
        for s in sd["stocks"]:
            stk_rows.append([s["symbol"], s["name"], "是" if s["main"] else "否", "是" if s["st"] else "否", _n(s["price"]), _pct(s["pct"]), _yi(s["net"]),
                             _yi(s["inflow"]), _yi(s["outflow"]), _pct(s["net_in_ratio"]), _pct(s["net_float_ratio"]), _yi(s["amount"]), _yi(s["ltsz"]),
                             _n(s["lb"]), _pct(s["hsl"]), name, it["code"]])
        pool = [s for s in sd["stocks"] if s["main"] and not s["st"]]
        for title, key in RANKS:
            for i, s in enumerate(sorted([s for s in pool if s.get(key) is not None], key=lambda s: -s[key])[:5], 1):
                rank_rows.append([name, title, i, s["symbol"], s["name"], _n(s["price"]), _pct(s["pct"]), _yi(s["net"]), _pct(s["net_in_ratio"]),
                                  _pct(s["net_float_ratio"]), _yi(s["amount"]), _yi(s["ltsz"]), _n(s["lb"]), _pct(s["hsl"])])
    p = os.path.join(folder, f"成分股_全部行业_{date}.csv")
    write_text(p, csv_text(["代码", "名称", "主板", "ST", "现价", "涨幅%", "主力净额(亿)", "主力流入(亿)", "主力流出(亿)", "净成占比%", "净流占比%", "成交额(亿)", "流通市值(亿)", "量比", "换手%", "所属行业", "行业代码"], stk_rows), bom=True)
    files.append(os.path.basename(p))
    p = os.path.join(folder, f"三排行_全部行业_{date}.csv")
    write_text(p, csv_text(["行业", "排行", "名次", "代码", "名称", "现价", "涨幅%", "主力净额(亿)", "净成占比%", "净流占比%", "成交额(亿)", "流通市值(亿)", "量比", "换手%"], rank_rows), bom=True)
    files.append(os.path.basename(p))

    # 4) 说明
    scope = "全部 124 个行业" if len(stocks_by_code) == len(items) else f"净额前 {len(stocks_by_code)} 个行业（历史日期逐股取数成本高，未全量导出）"
    write_text(os.path.join(folder, "说明.txt"), README_TXT.format(
        date=date, generated=generated, tier="最新交易日" if tier == "latest" else "历史日期（指标由日 K 与资金流历史推算）",
        scope=scope, n_ind=len(stocks_by_code), n_stock=len(stk_rows), current=next((i["name"] for i in items if i["code"] == current_code), ""),
    ))
    files.append("说明.txt")
    return folder, files


README_TXT = """选股导出（数据来源：腾讯财经公开接口）
日期：{date}（{tier}）      生成时间：{generated}
导出范围：{scope}，共 {n_ind} 个行业、{n_stock} 条成分股记录；导出时页面所选行业：{current}

怎么用
  双击 index.html 用浏览器打开（Chrome / Edge）。页面与在线版完全一致：
  点行业卡片切换行业、展开「全部行业」可按名称 / 净额 / 涨幅筛选、三排行与筛选栏照常使用，
  悬停股票行或行业卡片可看当日与次日分时（分时由浏览器直接向腾讯接口获取，需联网；
  分分钟主力净流入线仅导出时所选行业的排行股与 TOP5 行业内嵌，其余行业没有这条线）。
  日期固定为导出日期；「重新拉取」「导出」在离线页面不可用。

文件说明
  index.html / chart.js / data.js   离线网页（三者放同一目录，缺一不可）
  行业主力净额_<日期>.csv            124 个行业按主力净额排序
  成分股_全部行业_<日期>.csv         导出范围内全部行业的成分股（含主板 / ST 标记与所属行业）
  三排行_全部行业_<日期>.csv         每个行业的净成占比 / 净流占比 / 主力净额各 TOP5（主板非ST）
  数据_<日期>.json                   与 data.js 相同的全部数据

口径：主力 = 超大单 + 大单（腾讯：成交额 ≥ 20 万元或 ≥ 6 万股）；主力净额 = 流入 − 流出；
      净成占比 = 主力净额 ÷ 成交额；净流占比 = 主力净额 ÷ 流通市值。CSV 为 UTF-8 带 BOM，Excel 直接打开。
仅供研究，不构成投资建议。
"""
