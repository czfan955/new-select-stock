# -*- coding: utf-8 -*-
"""腾讯财经公开接口封装（纯标准库，无第三方依赖）。

数据通道（全部为腾讯系公开 HTTP GET，无需登录）：
  行业列表(124 个腾讯行业)   ifzq.gtimg.cn/appstock/app/mktHs/rank?l=200&p=1&t=01/averatio&o=0
  板块 / 个股资金流           proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab?code=<sh600000|pt01801054>
                              &type=historyFundFlow,todayFundFlow&klineNeedDay=30
                              → 今日主力净额 / 流入 / 流出、近 30 个交易日主力净额序列；
                                type=todayFundTrend → 今日分分钟主力净流入（累计，仅悬停时按需拉取）
  全市场行情 + 主力净额       proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList?board_code=aStock&...  (5581 只，含 zljlr)
  行业成分股（今日快照）      同上 board_code=pt01801054
  分时（近 5 个交易日）       web.ifzq.gtimg.cn/appstock/app/day/query?code=sh600000
  日 K（含成交额 / 换手率）   proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param=sh600000,day,,,40,qfq

口径：腾讯「主力」= 超大单 + 大单（成交金额 ≥ 20 万元或 ≥ 6 万股），主力净额 = 主力流入 − 主力流出，单位元。
实现要点：gzip + Keep-Alive（线程本地连接复用，避免每次 TLS 握手）、8 路有界并发、内存 TTL 缓存。
"""
import gzip
import http.client
import json
import threading
import time
import urllib.parse
import zlib
from concurrent.futures import ThreadPoolExecutor

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Referer": "https://gu.qq.com/", "Accept": "*/*",
           "Accept-Encoding": "gzip, deflate", "Connection": "keep-alive"}

POOL = ThreadPoolExecutor(max_workers=8)   # 实测：带宽受限时 8 路吞吐最佳，24 路反而变慢
HIST_DAYS = 30                             # 资金流历史深度（交易日）

_local = threading.local()


# ------------------------------------------------------------------ HTTP（gzip + keep-alive）
def _reset_connection(key):
    conns = getattr(_local, "conns", None)
    if conns and key in conns:
        try:
            conns.pop(key).close()
        except Exception:  # noqa: BLE001
            pass


def _connection(scheme, host):
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    c = conns.get((scheme, host))
    if c is None:
        if scheme == "https":
            c = http.client.HTTPSConnection(host, timeout=20)
        else:
            c = http.client.HTTPConnection(host, timeout=20)
        conns[(scheme, host)] = c
    return c


def http_get(url, timeout=20, retries=2, encoding="utf-8"):
    parts = urllib.parse.urlsplit(url)
    key = (parts.scheme, parts.netloc)
    path = parts.path + (("?" + parts.query) if parts.query else "")
    last = None
    for attempt in range(retries + 1):
        c = _connection(*key)
        try:
            c.request("GET", path, headers=HEADERS)
            resp = c.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            enc = (resp.getheader("Content-Encoding") or "").lower()
            if "gzip" in enc:
                body = gzip.decompress(body)
            elif "deflate" in enc:
                body = zlib.decompress(body)
            return body.decode(encoding, "replace")
        except Exception as exc:  # noqa: BLE001
            last = exc
            _reset_connection(key)
            if attempt < retries:
                time.sleep(0.3 * (attempt + 1))
    raise RuntimeError(f"腾讯接口请求失败 {url.split('?')[0]}（{last}）")


def http_get_json(url, **kw):
    return json.loads(http_get(url, **kw))


def pmap(fn, items):
    """有界并发 map，保持输入顺序；单项异常向上抛。"""
    items = list(items)
    if not items:
        return []
    return list(POOL.map(fn, items))


def pmap_safe(fn, items, on_done=None):
    """有界并发 map，单项异常以 {"error": ...} 返回而不是中断整体；可选进度回调 on_done(done, total)。"""
    items = list(items)
    if not items:
        return []
    total = len(items)
    lock = threading.Lock()
    state = {"done": 0}
    results = [None] * total

    def run(i):
        try:
            r = fn(items[i])
        except Exception as exc:  # noqa: BLE001
            r = {"error": str(exc)}
        with lock:
            state["done"] += 1
            done = state["done"]
        if on_done:
            on_done(done, total)
        results[i] = r

    list(POOL.map(run, range(total)))
    return results


class TTLCache:
    """线程安全的内存缓存：key -> (过期时间戳, 值)。"""

    def __init__(self):
        self._data = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            if item[0] < time.time():
                del self._data[key]
                return None
            return item[1]

    def set(self, key, value, ttl):
        with self._lock:
            self._data[key] = (time.time() + ttl, value)

    def clear(self):
        with self._lock:
            self._data.clear()

    def size(self):
        with self._lock:
            return len(self._data)


CACHE = TTLCache()


def cached(key, ttl, fn):
    hit = CACHE.get(key)
    if hit is not None:
        return hit
    value = fn()
    CACHE.set(key, value, ttl)
    return value


def fnum(x, default=None):
    """腾讯接口所有数字都是字符串，统一转 float；空串/异常返回 default。"""
    try:
        if x is None or x == "":
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ 实时报价（GBK）→ 最新交易日
QUOTE_URL = "http://qt.gtimg.cn/q="


def fetch_quotes(symbols, ttl=60):
    """qt.gtimg.cn 批量报价（GBK），返回 {symbol: [字段...]}；字段 30 为行情时间戳 YYYYMMDDHHMMSS。"""
    symbols = list(symbols)

    def load():
        text = http_get(QUOTE_URL + ",".join(symbols), encoding="gbk")
        out = {}
        for line in text.split(";"):
            if '="' not in line:
                continue
            sym, _, rest = line.partition('="')
            fields = rest.rstrip('";\n ').split("~")
            if len(fields) > 30:
                out[sym.strip().replace("v_", "")] = fields
        return out

    return cached("quote:" + ",".join(symbols), ttl, load)


def latest_trade_date(ttl=60):
    """最新交易日 = 上证指数行情时间戳的日期部分（非交易日为上一交易日 15:00）。"""
    q = fetch_quotes(["sh000001"], ttl)
    ts = (q.get("sh000001") or [""] * 31)[30]
    if len(ts) >= 8 and ts[:8].isdigit():
        return f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
    raise RuntimeError("无法解析腾讯行情时间戳（取最新交易日失败）")


# ------------------------------------------------------------------ 行业列表（124 个）
BOARD_LIST_URL = "https://ifzq.gtimg.cn/appstock/app/mktHs/rank?l=200&p=1&t=01/averatio&o=0"


def fetch_board_list(ttl=120):
    """腾讯行业板块列表 + 今日板块涨幅 / 领涨股。"""

    def load():
        data = http_get_json(BOARD_LIST_URL).get("data") or []
        out = []
        for b in data:
            out.append({
                "code": b.get("bd_code", ""),
                "name": b.get("bd_name", ""),
                "price": fnum(b.get("bd_zxj")),
                "pct": fnum(b.get("bd_zdf")),
                "change": fnum(b.get("bd_zd")),
                "pct5": fnum(b.get("bd_zdf5")),
                "pct20": fnum(b.get("bd_zdf20")),
                "lead_code": b.get("nzg_code", ""),
                "lead_name": b.get("nzg_name", ""),
                "lead_pct": fnum(b.get("nzg_zdf")),
                "lead_price": fnum(b.get("nzg_zxj")),
            })
        return out

    return cached("boards", ttl, load)


# ------------------------------------------------------------------ 资金流（个股 / 板块通用）
FUND_URL = "https://proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab?code="


def fetch_fund_flow(code, ttl=60):
    """今日主力净额 / 流入 / 流出 + 近 HIST_DAYS 个交易日主力净额序列（不拉分分钟趋势，payload ≈ 1.2KB）。"""

    def load():
        url = f"{FUND_URL}{code}&type=historyFundFlow,todayFundFlow&klineNeedDay={HIST_DAYS}"
        d = http_get_json(url).get("data") or {}
        today = d.get("todayFundFlow") or {}
        hist = (d.get("historyFundFlow") or {}).get("oneDayKlineList") or []
        return {
            "code": code,
            "net_today": fnum(today.get("mainNetIn")),
            "in_today": fnum(today.get("mainIn")),
            "out_today": fnum(today.get("mainOut")),
            "rank": (today.get("summary") or {}).get("rank") or "",
            "ins": d.get("insCode") or "",
            "hist": [{"date": h.get("date"), "net": fnum(h.get("mainNetIn")), "price": fnum(h.get("price"))}
                     for h in hist],
        }

    return cached("ff:" + code, ttl, load)


def fetch_fund_trend(code, ttl=60):
    """今日分分钟主力净流入（累计，元）+ 分分钟主力流入 / 流出（累计）。"""

    def load():
        d = http_get_json(f"{FUND_URL}{code}&type=todayFundTrend").get("data") or {}
        trend = (d.get("todayFundTrend") or {}).get("minList") or []
        return [{"t": (x.get("time") or "")[-4:], "price": fnum(x.get("Price")),
                 "net": fnum(x.get("MainNetInflow")), "in": fnum(x.get("MainInflow")),
                 "out": fnum(x.get("MainOutflow"))} for x in trend]

    return cached("ft:" + code, ttl, load)


# ------------------------------------------------------------------ 排行 / 成分股
RANK_URL = "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"


def _rank_page(board_code, offset, count=200):
    q = urllib.parse.urlencode({
        "board_code": board_code, "sort_type": "PriceRatio", "direct": "down",
        "offset": offset, "count": count, "_appver": "11.17.0",
    })
    j = http_get_json(RANK_URL + "?" + q)
    if j.get("code") != 0:
        raise RuntimeError(f"腾讯排行接口返回错误：{j.get('msg')}")
    d = j.get("data") or {}
    return d.get("rank_list") or [], int(d.get("total") or 0)


def _parse_rank_row(r):
    """单位：zljlr/zllr/zllc/turnover 为万元，ltsz/zsz 为亿元，volume 为手。"""
    return {
        "symbol": r.get("code", ""),
        "name": r.get("name", ""),
        "stock_type": r.get("stock_type", ""),
        "price": fnum(r.get("zxj")), "change": fnum(r.get("zd")), "pct": fnum(r.get("zdf")),
        "net": fnum(r.get("zljlr")), "in": fnum(r.get("zllr")), "out": fnum(r.get("zllc")),
        "in5": fnum(r.get("zllr_d5")), "out5": fnum(r.get("zllc_d5")),
        "ltsz": fnum(r.get("ltsz")), "zsz": fnum(r.get("zsz")),
        "lb": fnum(r.get("lb")), "hsl": fnum(r.get("hsl")), "zf": fnum(r.get("zf")),
        "pe": fnum(r.get("pe_ttm")), "pb": fnum(r.get("pn")),
        "amount": fnum(r.get("turnover")), "volume": fnum(r.get("volume")),
        "pct5": fnum(r.get("zdf_d5")), "pct20": fnum(r.get("zdf_d20")), "pct60": fnum(r.get("zdf_d60")),
    }


def fetch_board_stocks(board_code, ttl=120):
    """某行业的成分股（今日快照：名称 / 市值 / 涨幅 / 量比 / 换手等）。"""

    def load():
        rows, total = _rank_page(board_code, 0, 100)
        out = list(rows)
        offsets = list(range(100, total, 100))
        for page in pmap(lambda o: _rank_page(board_code, o, 100), offsets):
            out.extend(page[0])
        return [_parse_rank_row(r) for r in out]

    return cached("bs:" + board_code, ttl, load)


def fetch_all_stocks(ttl=60):
    """全市场（沪深北 5581 只）今日快照，含主力净额 zljlr。28 页并发拉取。"""

    def load():
        first, total = _rank_page("aStock", 0, 200)
        rows = list(first)
        offsets = list(range(200, total, 200))
        for page in pmap(lambda o: _rank_page("aStock", o, 200), offsets):
            rows.extend(page[0])
        out = {}
        for r in rows:
            if r.get("code"):
                row = _parse_rank_row(r)
                out[row["symbol"]] = row
        return out

    return cached("all", ttl, load)


# ------------------------------------------------------------------ 分时（近 5 个交易日）
MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query?code="


def fetch_minute_days(symbol, ttl=60):
    """返回近 5 个交易日分时：每分钟 [HHMM, 价格, 累计量(手), 累计额(元)]，裁掉 15:00 之后的冗余点。
    行业板块代码（pt…）的点只有 3 个字段（无成交额），第 4 项为 None，前端据此不画均价线。"""

    def load():
        j = http_get_json(MINUTE_URL + symbol)
        d = (j.get("data") or {}).get(symbol) or {}
        qt = (d.get("qt") or {}).get(symbol) or []
        days = []
        for day in d.get("data") or []:
            pts = []
            for s in day.get("data") or []:
                p = s.split()
                if len(p) < 3:
                    continue
                hhmm = p[0]
                if hhmm > "1500":
                    continue
                pts.append([hhmm, fnum(p[1]), fnum(p[2]), fnum(p[3]) if len(p) > 3 else None])
            if pts:
                days.append({"date": day.get("date"), "points": pts})
        return {"symbol": symbol, "name": qt[1] if len(qt) > 1 else "",
                "prec": fnum(qt[4]) if len(qt) > 4 else None, "days": days}

    return cached("min:" + symbol, ttl, load)


# ------------------------------------------------------------------ 日 K（含成交额 / 换手率）
KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param="


def fetch_daily(symbol, n=40, ttl=60):
    """前复权日 K：date/open/close/high/low/volume(手)/turnover(%)/amount(万元)。"""

    def load():
        j = http_get_json(KLINE_URL + f"{symbol},day,,,{n},qfq")
        d = (j.get("data") or {}).get(symbol) or {}
        key = "qfqday" if d.get("qfqday") else "day"
        bars = []
        for r in d.get(key) or []:
            if len(r) < 6:
                continue
            bars.append({
                "date": r[0], "open": fnum(r[1]), "close": fnum(r[2]), "high": fnum(r[3]),
                "low": fnum(r[4]), "volume": fnum(r[5]),
                "turnover": fnum(r[7]) if len(r) > 7 else None,
                "amount": fnum(r[8]) if len(r) > 8 else None,
            })
        return bars

    return cached("k:" + symbol, ttl, load)
