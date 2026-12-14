import os
import re
import sys
import time
import json
import webbrowser
import requests
import pandas as pd
import akshare as ak
from datetime import date, datetime, timedelta, timezone


CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")
CACHE_PATH = os.path.join(CACHE_DIR, "market_history.json")
CACHE_DAYS_INDEX = 260
CACHE_DAYS_INDUSTRY = 260
CACHE_DAYS_ETF = 30
CACHE_DAYS_SUB = 30  # 申购/份额历史保留天数

INDEX_COLS = ["date", "open", "high", "low", "close", "volume", "amount"]
INDUSTRY_COLS = ["date", "close", "amount", "volume"]
ETF_COLS = ["date", "close", "amount"]

CN_TO_EN = {
    "日期": "date", "开盘": "open", "收盘": "close", "最高": "high",
    "最低": "low", "成交量": "volume", "成交额": "amount", "换手率": "turnover",
    "开盘价": "open", "收盘价": "close", "最高价": "high", "最低价": "low",
    "date": "date", "open": "open", "close": "close", "high": "high",
    "low": "low", "volume": "volume", "amount": "amount",
}


def fetch_with_retry(fn, *args, retries=3, base_delay=2.0, **kwargs):
    """单个请求最多重试 3 次, 间隔递增; 全部失败则抛出最后一次异常。"""
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            last_exc = e
            print(f"[WARN] 请求失败 (第{attempt}/{retries}次): {e}")
            if attempt < retries:
                time.sleep(base_delay * attempt)
    raise last_exc


def load_cache() -> dict:
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            cache = json.load(f)
        if isinstance(cache, dict) and isinstance(cache.get("series"), dict):
            n = len(cache["series"])
            print(f"[INFO] 缓存加载成功: {n} 个系列")
            return cache
    except FileNotFoundError:
        print("[INFO] 未找到缓存文件, 将执行首次全量拉取。")
    except Exception as e:
        print(f"[WARN] 缓存文件损坏或无法解析, 将重新全量拉取: {e}")
    return {"version": 1, "updated_at": "", "series": {}}


def save_cache(cache: dict) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        cache["updated_at"] = date.today().strftime("%Y-%m-%d")
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
        print(f"[INFO] 缓存已保存: {CACHE_PATH}")
    except Exception as e:
        print(f"[WARN] 缓存保存失败: {e}")


def normalize_ohlcv(df, required):
    """把 akshare 返回的中文列名统一成英文列名, 并校验必需列。"""
    if df is None or len(df) == 0:
        raise ValueError("返回数据为空")
    df = df.rename(columns={c: CN_TO_EN.get(c, c) for c in df.columns})
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"缺少必需列: {missing}, 实际列: {list(df.columns)}")
    return df


def df_to_rows(df, cols):
    out = []
    for _, r in df.iterrows():
        row = {"date": str(r["date"])}
        for c in cols:
            if c == "date":
                continue
            v = r[c]
            row[c] = float(v) if pd.notna(v) else 0.0
        out.append(row)
    return out


def rows_to_df(rows, cols):
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows, columns=cols)


def fetch_sina_snapshot(codes):
    """新浪实时快照: 一次请求批量拿多个指数/ETF 的当日行情。返回 {code: row}，失败返回 {}。"""
    if not codes:
        return {}
    url = "https://hq.sinajs.cn/list=" + ",".join(codes)
    try:
        resp = fetch_with_retry(requests.get, url, headers={"Referer": "https://finance.sina.com.cn/"}, timeout=20)
        resp.encoding = "gbk"
        rows = {}
        for line in resp.text.strip().split("\n"):
            m = re.search(r'var hq_str_([a-z]{2}\d{6})="([^"]*)";', line)
            if not m:
                continue
            code, payload = m.group(1), m.group(2)
            parts = payload.split(",")
            if len(parts) < 31:
                continue
            try:
                rows[code] = {
                    "date": parts[30].strip(),
                    "open": float(parts[1]),
                    "prev_close": float(parts[2]),
                    "close": float(parts[3]),
                    "high": float(parts[4]),
                    "low": float(parts[5]),
                    "volume": float(parts[8]),
                    "amount": float(parts[9]),
                }
            except (ValueError, IndexError):
                continue
        print(f"[INFO] 新浪快照获取 {len(rows)}/{len(codes)} 个标的")
        return rows
    except Exception as e:
        print(f"[WARN] 新浪快照获取失败: {e}")
        return {}


def _try_sources(chain, cols, label):
    """按顺序尝试多个数据源, 返回 rows 或 []。chain: [(fn, kwargs), ...]。"""
    for fn, kwargs in chain:
        try:
            df = fetch_with_retry(fn, **kwargs)
        except Exception as e:
            print(f"[WARN] {label} {fn.__name__} 失败: {e}")
            continue
        if df is None or len(df) == 0:
            print(f"[INFO] {label} {fn.__name__} 无新数据")
            continue
        try:
            df = normalize_ohlcv(df, cols)
        except Exception as e:
            print(f"[WARN] {label} {fn.__name__} 数据校验失败: {e}")
            continue
        rows = df_to_rows(df, cols)
        if rows:
            print(f"[INFO] {label} {fn.__name__} 返回 {len(rows)} 行")
            return rows
    return []


def _etf_full_code(symbol: str) -> str:
    return "sh" + symbol if symbol.startswith("5") else "sz" + symbol


# 17 类宽基代表 ETF (朋友看板同口径): 每类取规模最大的代表 ETF, 净申购 = 份额变化 x 收盘价
SUB_TARGETS = [
    ("中证A500", "159338"), ("沪深300", "510300"), ("科创50", "588000"),
    ("中证1000", "512100"), ("创业板指", "159915"), ("中证500", "510500"),
    ("上证50", "510050"), ("创业板50", "159150"), ("科创100", "588190"),
    ("上证综合", "510210"), ("科创创业50", "588380"), ("中证2000", "563300"),
    ("科创综指", "589000"), ("深证100", "159901"), ("科创200", "588200"),
    ("中证A50", "159592"), ("中证800", "515800"),
]


def style_verdict(val, grw):
    if not val or not grw:
        return "风格对照数据暂缺"
    diff = val["crowding"] - grw["crowding"]
    if diff >= 10:
        return f"价值风格明显更拥挤 ({val['crowding']} vs {grw['crowding']})"
    if diff <= -10:
        return f"成长风格明显更拥挤 ({grw['crowding']} vs {val['crowding']})"
    if diff >= 5:
        return f"价值风格略拥挤 ({val['crowding']} vs {grw['crowding']})"
    if diff <= -5:
        return f"成长风格略拥挤 ({grw['crowding']} vs {val['crowding']})"
    return f"价值成长相对均衡 ({val['crowding']} vs {grw['crowding']})"


def get_index_df(code: str, cache: dict, snapshot: dict | None = None, ref_date: str | None = None):
    """指数日线: 新浪快照(当日) -> 腾讯增量 -> 东财增量 -> 缓存。返回 (DataFrame, stale)。"""
    key = f"index:{code}"
    entry = cache["series"].setdefault(key, {"kind": "index", "rows": []})
    rows = sorted(entry.get("rows", []), key=lambda r: r["date"])
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")
    ref = ref_date or today_str
    if len(rows) >= 20:
        snap = (snapshot or {}).get(code)
        if snap and snap["date"] > rows[-1]["date"]:
            rows.append({c: snap[c] for c in INDEX_COLS})
            rows = sorted(rows, key=lambda r: r["date"])
            print(f"[INFO] 指数 {code} 新浪快照更新至 {snap['date']}")
        if rows[-1]["date"] < today_str:
            start = datetime.strptime(rows[-1]["date"], "%Y-%m-%d").date() + timedelta(days=1)
            sd, ed = start.strftime("%Y%m%d"), today.strftime("%Y%m%d")
            new_rows = [r for r in _try_sources([
                (ak.index_zh_daily_tx, {"symbol": code, "start_date": sd, "end_date": ed}),
                (ak.index_zh_daily_em, {"symbol": code, "start_date": sd, "end_date": ed}),
            ], INDEX_COLS, f"指数 {code} 增量") if r["date"] > rows[-1]["date"]]
            if new_rows:
                rows = sorted(rows + new_rows, key=lambda r: r["date"])[-CACHE_DAYS_INDEX:]
        stale = rows[-1]["date"] < ref
        entry["rows"] = rows[-CACHE_DAYS_INDEX:]
        return rows_to_df(entry["rows"], INDEX_COLS), stale
    start = (today - timedelta(days=400)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    rows = _try_sources([
        (ak.index_zh_daily_tx, {"symbol": code, "start_date": start, "end_date": end}),
        (ak.index_zh_daily_em, {"symbol": code, "start_date": start, "end_date": end}),
    ], INDEX_COLS, f"指数 {code} 全量")
    rows = rows[-CACHE_DAYS_INDEX:]
    if len(rows) >= 20:
        entry["rows"] = rows
        return rows_to_df(rows, INDEX_COLS), False
    return None, True


def get_industry_df(name: str, cache: dict, ref_date: str | None = None):
    """行业日线(同花顺行业指数): 同花顺增量(带重试) -> 缓存。返回 (DataFrame, stale)。"""
    key = f"industry:{name}"
    entry = cache["series"].setdefault(key, {"kind": "industry", "rows": []})
    rows = sorted(entry.get("rows", []), key=lambda r: r["date"])
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")
    ref = ref_date or today_str
    if len(rows) >= 20:
        if rows[-1]["date"] < today_str:
            start = datetime.strptime(rows[-1]["date"], "%Y-%m-%d").date() + timedelta(days=1)
            sd, ed = start.strftime("%Y%m%d"), today.strftime("%Y%m%d")
            new_rows = [r for r in _try_sources([
                (ak.stock_board_industry_index_ths, {"symbol": name, "start_date": sd, "end_date": ed}),
            ], INDUSTRY_COLS, f"行业 {name} 增量") if r["date"] > rows[-1]["date"]]
            if new_rows:
                rows = sorted(rows + new_rows, key=lambda r: r["date"])[-CACHE_DAYS_INDUSTRY:]
        stale = rows[-1]["date"] < ref
        entry["rows"] = rows[-CACHE_DAYS_INDUSTRY:]
        df = rows_to_df(entry["rows"], INDUSTRY_COLS)
        df = df.rename(columns={"date": "日期", "amount": "成交额", "volume": "成交量"})
        df["date"] = df["日期"]
        return df, stale
    start = (today - timedelta(days=400)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    rows = _try_sources([
        (ak.stock_board_industry_index_ths, {"symbol": name, "start_date": start, "end_date": end}),
    ], INDUSTRY_COLS, f"行业 {name} 全量")
    rows = rows[-CACHE_DAYS_INDUSTRY:]
    if len(rows) >= 20:
        entry["rows"] = rows
        df = rows_to_df(rows, INDUSTRY_COLS)
        df = df.rename(columns={"date": "日期", "amount": "成交额", "volume": "成交量"})
        df["date"] = df["日期"]
        return df, False
    return None, True


def get_etf_df(symbol: str, cache: dict, snapshot: dict | None = None, ref_date: str | None = None):
    """ETF 日线: 新浪快照(当日) -> 腾讯增量 -> 东财增量 -> 缓存。返回 (DataFrame, stale)。"""
    key = f"etf:{symbol}"
    entry = cache["series"].setdefault(key, {"kind": "etf", "rows": []})
    rows = sorted(entry.get("rows", []), key=lambda r: r["date"])
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")
    ref = ref_date or today_str
    full = _etf_full_code(symbol)
    if len(rows) >= 10:
        snap = (snapshot or {}).get(full)
        if snap and snap["date"] > rows[-1]["date"]:
            rows.append({c: snap[c] for c in ETF_COLS})
            rows = sorted(rows, key=lambda r: r["date"])
            print(f"[INFO] ETF {symbol} 新浪快照更新至 {snap['date']}")
        if rows[-1]["date"] < today_str:
            start = datetime.strptime(rows[-1]["date"], "%Y-%m-%d").date() + timedelta(days=1)
            sd, ed = start.strftime("%Y%m%d"), today.strftime("%Y%m%d")
            new_rows = [r for r in _try_sources([
                (ak.stock_zh_a_hist_tx, {"symbol": _etf_full_code(symbol), "start_date": sd, "end_date": ed, "adjust": ""}),
                (ak.fund_etf_hist_em, {"symbol": symbol, "period": "daily", "start_date": sd, "end_date": ed, "adjust": ""}),
            ], ETF_COLS, f"ETF {symbol} 增量") if r["date"] > rows[-1]["date"]]
            if new_rows:
                rows = sorted(rows + new_rows, key=lambda r: r["date"])[-CACHE_DAYS_ETF:]
        stale = rows[-1]["date"] < ref
        entry["rows"] = rows[-CACHE_DAYS_ETF:]
        df = rows_to_df(entry["rows"], ETF_COLS)
        df = df.rename(columns={"close": "收盘", "amount": "成交额"})
        return df, stale
    start = (today - timedelta(days=60)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    rows = _try_sources([
        (ak.stock_zh_a_hist_tx, {"symbol": _etf_full_code(symbol), "start_date": start, "end_date": end, "adjust": ""}),
        (ak.fund_etf_hist_em, {"symbol": symbol, "period": "daily", "start_date": start, "end_date": end, "adjust": ""}),
    ], ETF_COLS, f"ETF {symbol} 全量")
    rows = rows[-CACHE_DAYS_ETF:]
    if len(rows) >= 10:
        entry["rows"] = rows
        df = rows_to_df(rows, ETF_COLS)
        df = df.rename(columns={"close": "收盘", "amount": "成交额"})
        return df, False
    return None, True


def calc_percentile(series: pd.Series, window: int = 250) -> float:
    s = series.dropna().tail(window)
    if len(s) < 10:
        return 50.0
    latest = s.iloc[-1]
    return round(float((s <= latest).mean() * 100), 1)



def fetch_sw_level2():
    """申万二级列表: 乐咕乐股 items?level=2 (HTML 片段)。返回 [(code, name, parent_name)]，code 不带 .SI。
    akshare 的 index_second_info_sw 抓同一页面的静态 HTML, 二级是动态加载的故恒返回 0 行, 这里直接调 items 接口。"""
    url = "https://legulegu.com/stockdata/sw-industry-overview/items?level=2"
    try:
        resp = fetch_with_retry(requests.get, url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36",
        }, timeout=20)
        resp.raise_for_status()
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "lxml")
        out = []
        for it in soup.find_all("div", class_="lg-industries-item"):
            code_el = it.find("div", class_="lg-industries-item-chinese-title")
            num_el = it.find("div", class_="lg-industries-item-number")
            if not code_el or not num_el:
                continue
            code = code_el.get_text().strip().replace(".SI", "")
            txt = num_el.get_text()
            name = txt.split("(")[0].strip()
            parent = txt.split("[")[1].split("]")[0].strip() if "[" in txt else ""
            if code and name:
                out.append((code, name, parent))
        print(f"[INFO] 申万二级列表共 {len(out)} 个")
        return out
    except Exception as e:
        print(f"[WARN] 申万二级列表拉取失败: {e}")
        return []


def fetch_sw_spot():
    """申万现货: 一级 + 二级各一次调用, 返回 {code: {close, amount, volume, prev_close}}。
    用于每日增量 (index_hist_sw 无日期范围参数, 不能只拉最新一天)。
    单位注意 (2026-12-13 线上实测 + 现货接口原文核对): 现货接口 (current/) 的成交额原始单位为万元、
    成交量原始单位为万股, 与历史接口 (trend/, bargainsum 为亿元、bargainamount 为亿股) 不同,
    这里统一换算为亿元/亿股再返回。实测: 食品饮料 l5=53749.36 万元 (537.49亿)、l11=2827.71 万股 (28.28亿股)。
    漏换算会导致快照成交额大 100 倍, 且周一现货增量行会污染历史分位。失败返回 {}。"""
    out = {}
    for level in ("一级行业", "二级行业"):
        try:
            df = fetch_with_retry(ak.index_spot_sw, symbol=level)
        except Exception as e:
            print(f"[WARN] 申万现货 {level} 拉取失败: {e}")
            continue
        if df is None or len(df) == 0:
            continue
        for _, r in df.iterrows():
            code = str(r["指数代码"]).replace(".SI", "")
            try:
                out[code] = {
                    "close": float(r["最新价"]),
                    "amount": float(r["成交额"]) / 100.0,  # 现货原始单位为万元, 换算为亿元
                    "volume": float(r["成交量"]) / 100.0,  # 现货原始单位为万股, 换算为亿股
                    "prev_close": float(r["昨收盘"]),
                }
            except (KeyError, TypeError, ValueError):
                continue
    print(f"[INFO] 申万现货共 {len(out)} 个指数")
    return out


def get_sw_hist_df(code: str, cache: dict, spot_map: dict | None = None, ref_date: str | None = None):
    """申万指数日线: 现货增量(当日) -> 全量历史(index_hist_sw) -> 缓存。返回 (DataFrame, stale)。
    列: 日期/close/成交额/成交量/date。数据源为申万宏源官网 (swsresearch.com)。"""
    key = f"sw:{code}"
    entry = cache["series"].setdefault(key, {"kind": "sw_industry", "rows": []})
    rows = sorted(entry.get("rows", []), key=lambda r: r["date"])
    today_str = date.today().strftime("%Y-%m-%d")
    ref = ref_date or today_str
    if len(rows) >= 20:
        spot = (spot_map or {}).get(code)
        if spot and rows[-1]["date"] < ref:
            rows.append({"date": ref, "close": spot["close"], "amount": spot["amount"], "volume": spot["volume"]})
            rows = sorted(rows, key=lambda r: r["date"])
            print(f"[INFO] 申万 {code} 现货更新至 {ref}")
        elif rows[-1]["date"] < today_str:
            new_rows = _try_sources([
                (ak.index_hist_sw, {"symbol": code, "period": "day"}),
            ], ["date", "close", "amount", "volume"], f"申万 {code} 全量补")
            if new_rows:
                merged = {r["date"]: r for r in rows}
                for r in new_rows:
                    merged[r["date"]] = r
                rows = sorted(merged.values(), key=lambda r: r["date"])[-CACHE_DAYS_INDUSTRY:]
        stale = rows[-1]["date"] < ref
        entry["rows"] = rows[-CACHE_DAYS_INDUSTRY:]
        df = rows_to_df(entry["rows"], ["date", "close", "amount", "volume"])
        df = df.rename(columns={"date": "日期", "amount": "成交额", "volume": "成交量"})
        df["date"] = df["日期"]
        return df, stale
    rows = _try_sources([
        (ak.index_hist_sw, {"symbol": code, "period": "day"}),
    ], ["date", "close", "amount", "volume"], f"申万 {code} 全量")
    rows = rows[-CACHE_DAYS_INDUSTRY:]
    if len(rows) >= 20:
        entry["rows"] = rows
        df = rows_to_df(rows, ["date", "close", "amount", "volume"])
        df = df.rename(columns={"date": "日期", "amount": "成交额", "volume": "成交量"})
        df["date"] = df["日期"]
        return df, False
    return None, True


import re as _re

# ETF -> 17 类宽基 的映射规则 (按基金简称匹配, 先匹配先得; 顺序按特异性从高到低)。
# 规则经 2026-12-11 真实数据验证: 上交所成员合计与朋友数据.js 的类别合计基本一致
# (沪深300 +14.76 vs +14.75, 中证1000 +55.74 vs +57.46, 中证500 +16.01 vs +16.19)。
SMART_BETA_WORDS = ["红利", "低波", "价值", "成长", "增强", "指增", "动量", "质量"]
CATEGORIZE_RULES = [
    ("科创综指", r"科创综指|科综指|综指科创", []),
    ("科创创业50", r"科创创业|双创50|双创ETF|双创基金|^双创$", ["AI", "智能", "增强", "龙头"]),
    ("创业板50", r"创业板50", []),
    ("创业板指", r"^创业板(指)?(ETF|基金|$)", []),
    ("中证A500", r"A500", SMART_BETA_WORDS),
    ("中证A50", r"A50(?!0)", SMART_BETA_WORDS + ["龙头"]),
    ("科创50", r"科创50|科创板50|科创板$", []),
    ("科创100", r"科创100", []),
    ("科创200", r"科创200", []),
    ("中证1000", r"1000", SMART_BETA_WORDS),
    ("中证2000", r"2000", []),
    ("沪深300", r"(?<!\d)300(?!\d)", SMART_BETA_WORDS),
    ("中证500", r"(?<!\d)500(?!\d)", ["A500"] + SMART_BETA_WORDS),
    ("中证800", r"(?<!\d)800(?!\d)", SMART_BETA_WORDS + ["现金"]),
    ("上证50", r"上证50|^50ETF", []),
    ("深证100", r"深证100", ["LOF"]),
    ("上证综合", r"综指", ["科创", "科综指", "创业"]),
]


def categorize_etf(name: str) -> str | None:
    """按基金简称把一只 ETF 归入 17 类宽基之一, 归不进返回 None。"""
    name = str(name or "")
    for cat, pat, excl in CATEGORIZE_RULES:
        if _re.search(pat, name):
            if any(e in name for e in excl):
                continue
            return cat
    return None


def fetch_etf_shares(cache: dict, trading_days: list, latest_date: str):
    """ETF 份额 (全口径, 按类别汇总):
    上交所按日 (fund_etf_scale_sse, 当日 + 冷启动回填最近 6 个交易日) + 深交所最新 (fund_etf_scale_szse)。
    只保留能归入 17 类宽基的成员 ETF (按基金简称映射, 见 categorize_etf)。
    写入 cache["shares"][code][date] = 份额(份), 保留最近 30 天。
    返回 (members_by_cat {类别: [代码]}, today_shares {code: 份额})。
    注意: 深交所无历史份额接口, 首日深交所成员只有当日份额、算不出净申购, 次日才有完整数据。"""
    shares_cache = cache.setdefault("shares", {})
    today_shares = {}
    members_by_cat = {}
    rep_sh = [c for _, c in SUB_TARGETS if c.startswith("5")]
    need_backfill = any(len(shares_cache.get(c, {})) < 2 for c in rep_sh)
    sse_dates = [d.replace("-", "") for d in trading_days[-6:]] if need_backfill else [latest_date.replace("-", "")]
    for d8 in sse_dates:
        try:
            df = fetch_with_retry(ak.fund_etf_scale_sse, date=d8)
        except Exception as e:
            print(f"[WARN] 上交所份额 {d8} 拉取失败: {e}")
            continue
        if df is None or len(df) == 0:
            continue
        dstr = f"{d8[:4]}-{d8[4:6]}-{d8[6:]}"
        n = 0
        for _, r in df.iterrows():
            code = str(r["基金代码"])
            cat = categorize_etf(str(r["基金简称"]))
            if cat is None:
                continue
            try:
                sh = float(r["基金份额"])
            except (KeyError, TypeError, ValueError):
                continue
            shares_cache.setdefault(code, {})[dstr] = sh
            if dstr == latest_date:
                members_by_cat.setdefault(cat, []).append(code)
                today_shares[code] = sh
            n += 1
        print(f"[INFO] 上交所份额 {dstr}: {n} 只成员 ETF")
    # 深交所: 只有最新 (无日期参数), 按当日记
    try:
        df = fetch_with_retry(ak.fund_etf_scale_szse)
        if df is not None and len(df) > 0:
            n = 0
            for _, r in df.iterrows():
                code = str(r["基金代码"])
                cat = categorize_etf(str(r["基金简称"]))
                if cat is None:
                    continue
                try:
                    sh = float(r["基金份额"])
                except (KeyError, TypeError, ValueError):
                    continue
                shares_cache.setdefault(code, {})[latest_date] = sh
                members_by_cat.setdefault(cat, []).append(code)
                today_shares[code] = sh
                n += 1
            print(f"[INFO] 深交所份额已更新 ({latest_date}): {n} 只成员 ETF")
    except Exception as e:
        print(f"[WARN] 深交所份额拉取失败: {e}")
    # 修剪到最近 30 天
    for code in list(shares_cache.keys()):
        ds = sorted(shares_cache[code].keys())[-CACHE_DAYS_SUB:]
        shares_cache[code] = {d: shares_cache[code][d] for d in ds}
    return members_by_cat, today_shares


def build_subscription_section(cache: dict, member_snapshot: dict, latest_date: str, members_by_cat: dict):
    """真实申购 (全口径类别合计):
    当日净申购 = sum over 该类成员 ETF (当日份额 - 上日份额) x 当日收盘价 (新浪快照)。
    每日类别净申购存入 cache["subs"][类别] (保留 30 天); 5 日合计为已缓存天数的滚动和
    (上线首日只有当日 1 天, 5 个交易日后为完整滚动值; 深交所成员首日无历史份额, 次日起计入)。
    member_snapshot: {full_code: {"close": ...}} 当日收盘价快照。
    返回 subs dict (当日合计/近5日合计/最强/最弱/17 类明细 + 每日净申购走势)。"""
    shares_cache = cache.setdefault("shares", {})
    subs_cache = cache.setdefault("subs", {})
    items = []
    for name, rep_code in SUB_TARGETS:
        codes = members_by_cat.get(name, [])
        # 当日类别净申购 (成员逐只求和)
        net_today = 0.0
        counted = 0
        for code in codes:
            sh = shares_cache.get(code, {})
            dates = sorted(sh.keys())
            if len(dates) < 2 or dates[-1] != latest_date:
                continue
            sp = member_snapshot.get(_etf_full_code(code))
            if not sp or sp.get("close") is None:
                continue
            net_today += (sh[dates[-1]] - sh[dates[-2]]) * float(sp["close"]) / 1e8
            counted += 1
        hist = subs_cache.get(name, [])
        if counted > 0:
            # 写入/更新当日类别净申购
            hist = [h for h in hist if h.get("date") != latest_date]
            hist.append({"date": latest_date, "net_yi": round(net_today, 2)})
            hist = sorted(hist, key=lambda h: h["date"])[-CACHE_DAYS_SUB:]
            subs_cache[name] = hist
        if not hist or hist[-1].get("date") != latest_date:
            continue
        sum5 = round(sum(h["net_yi"] for h in hist[-5:]), 2)
        items.append({
            "name": name,
            "code": rep_code,
            "today_yi": hist[-1]["net_yi"],
            "sum5_yi": sum5,
            "sparkline": [h["net_yi"] for h in hist],
            "spark_dates": [h["date"] for h in hist],
        })
    if not items:
        return None
    total_today = round(sum(i["today_yi"] for i in items), 1)
    total_5d = round(sum(i["sum5_yi"] for i in items), 1)
    strongest = max(items, key=lambda i: i["today_yi"])
    weakest = min(items, key=lambda i: i["today_yi"])
    return {
        "date": latest_date,
        "n_etfs": len(items),
        "total_today_yi": total_today,
        "total_5d_yi": total_5d,
        "avg_5d_yi": round(total_5d / 5, 1),
        "strongest": {"name": strongest["name"], "today_yi": strongest["today_yi"], "sum5_yi": strongest["sum5_yi"]},
        "weakest": {"name": weakest["name"], "today_yi": weakest["today_yi"], "sum5_yi": weakest["sum5_yi"]},
        "items": items,
    }


def get_crowding_level(score: float) -> tuple[str, str]:
    if score >= 85:
        return "极度拥挤", "tag-hot"
    elif score >= 70:
        return "高度拥挤", "tag-warm"
    elif score >= 60:
        return "偏拥挤", "tag-mild-warm"
    elif score >= 40:
        return "中性", "tag-neutral"
    elif score >= 25:
        return "偏冷清", "tag-mild-cold"
    else:
        return "极度冷清", "tag-cold"


def calc_index_metrics(name: str, code: str, category: str, tag: str, market_df: pd.DataFrame, df: pd.DataFrame | None, stale: bool = False) -> dict | None:
    try:
        if df is None or len(df) < 20:
            return None
        df = df.tail(260).copy()
        m = pd.merge(df, market_df[["date", "total_amount"]], on="date")
        if len(m) < 20:
            return None

        m["amt_ratio"] = m["amount"] / m["total_amount"] * 100
        m["vol_proxy"] = m["volume"] / m["volume"].rolling(20).mean()

        amt_pct_today = round(float(m["amt_ratio"].iloc[-1]), 2)
        amt_rank_today = calc_percentile(m["amt_ratio"], 250)
        amt_rank_prev = calc_percentile(m["amt_ratio"].iloc[:-1], 250)
        turn_rank_today = calc_percentile(m["vol_proxy"], 250)
        turn_rank_prev = calc_percentile(m["vol_proxy"].iloc[:-1], 250)

        crowding = round(0.6 * amt_rank_today + 0.4 * turn_rank_today, 1)
        crowding_prev = round(0.6 * amt_rank_prev + 0.4 * turn_rank_prev, 1)
        crowding_diff = round(crowding - crowding_prev, 1)

        close_now = round(float(m["close"].iloc[-1]), 2)
        pct_chg = round((float(m["close"].iloc[-1]) / float(m["close"].iloc[-2]) - 1) * 100, 2)
        amt_yi = round(float(m["amount"].iloc[-1]) / 1e8, 1)

        level_text, level_cls = get_crowding_level(crowding)
        signals = []
        if crowding >= 85:
            signals.append("拥挤过热")
        if crowding_diff >= 10:
            signals.append("快速升温")
        if amt_rank_today >= 98:
            signals.append("一年新高")
        if crowding < 25:
            signals.append("极度冷清")
        if stale:
            signals.append("缓存兜底")

        return {
            "name": name,
            "code": code,
            "tag": tag,
            "category": category,
            "crowding": crowding,
            "crowding_diff": crowding_diff,
            "level": level_text,
            "level_cls": level_cls,
            "close": close_now,
            "pct_chg": pct_chg,
            "amt_yi": amt_yi,
            "amt_ratio": amt_pct_today,
            "amt_rank": amt_rank_today,
            "rank_diff": round(amt_rank_today - amt_rank_prev, 1),
            "turn_rank": turn_rank_today,
            "signals": signals,
        }
    except Exception as e:
        print(f"[WARN] 指数 {name} ({code}) 跳过: {e}")
        return None


def fetch_market_data():
    cache = load_cache()
    all_index_codes = ["sh000001", "sz399001", "sz399371", "sz399370", "sh000300", "sh000905", "sh000852", "sz399006", "sh000688", "sh000016", "sh000906"]
    snapshot = fetch_sina_snapshot(all_index_codes)
    ref_date = max((r["date"] for r in snapshot.values()), default=None) or date.today().strftime("%Y-%m-%d")
    print(f"[INFO] 正在拉取全市场基准数据... (参考日期 {ref_date})")
    sh_df, sh_stale = get_index_df("sh000001", cache, snapshot, ref_date)
    sz_df, sz_stale = get_index_df("sz399001", cache, snapshot, ref_date)
    if sh_df is None or sz_df is None:
        raise RuntimeError("全市场基准数据不可用且无缓存, 本次无法生成看板")
    if sh_stale or sz_stale:
        print("[WARN] 基准指数使用了缓存兜底数据")

    market = pd.merge(sh_df[["date", "amount"]], sz_df[["date", "amount"]], on="date", suffixes=("_sh", "_sz"))
    market["total_amount"] = market["amount_sh"] + market["amount_sz"]
    latest_date = market["date"].iloc[-1]
    total_amt_latest = market["total_amount"].iloc[-1]
    print(f"[INFO] 基准数据截止 {latest_date}, 两市成交 {total_amt_latest / 1e8:.1f} 亿")

    index_codes = ["sz399371", "sz399370", "sh000300", "sh000905", "sh000852",
                   "sz399006", "sh000688", "sh000016", "sh000906"]
    index_dfs = {"sh000001": sh_df, "sz399001": sz_df}
    index_stale = {"sh000001": sh_stale, "sz399001": sz_stale}
    for code in index_codes:
        df, stale = get_index_df(code, cache, snapshot, latest_date)
        index_dfs[code] = df
        index_stale[code] = stale

    print("[INFO] 正在计算风格指数参照...")
    val_100 = calc_index_metrics("国证价值100", "sz399371", "价值风格", "国证口径", market,
                                 index_dfs.get("sz399371"), index_stale.get("sz399371", False))
    grw_100 = calc_index_metrics("国证成长100", "sz399370", "成长风格", "国证口径", market,
                                 index_dfs.get("sz399370"), index_stale.get("sz399370", False))

    style_sub_targets = [
        ("沪深300", "sh000300", "大盘均衡", "核心资产"),
        ("中证500", "sh000905", "中盘均衡", "中盘代表"),
        ("中证1000", "sh000852", "中小盘成长", "小盘代表"),
        ("创业板指", "sz399006", "成长风格", "创业板口径"),
        ("科创50", "sh000688", "成长风格", "科创板口径"),
        ("上证50", "sh000016", "价值风格", "大盘蓝筹"),
    ]
    style_subs = [item for item in (calc_index_metrics(*t, market, index_dfs.get(t[1]),
                                                        index_stale.get(t[1], False))
                                     for t in style_sub_targets) if item]
    style_subs = sorted(style_subs, key=lambda x: x["crowding"], reverse=True)

    broad_index_targets = [
        ("科创50", "sh000688", "成长风格", "科创板口径"),
        ("上证指数", "sh000001", "大盘均衡", "核心指数"),
        ("上证50", "sh000016", "价值风格", "大盘蓝筹"),
        ("中证800", "sh000906", "大盘均衡", "核心指数"),
        ("中证500", "sh000905", "中盘均衡", "中盘代表"),
        ("沪深300", "sh000300", "大盘均衡", "核心资产"),
        ("中证1000", "sh000852", "中小盘成长", "小盘代表"),
        ("创业板指", "sz399006", "成长风格", "创业板口径"),
        ("深证成指", "sz399001", "大盘均衡", "核心指数"),
        ("国证价值100", "sz399371", "价值风格", "国证口径"),
        ("国证成长100", "sz399370", "成长风格", "国证口径"),
    ]
    broad_indices = [item for item in (calc_index_metrics(*t, market, index_dfs.get(t[1]),
                                                           index_stale.get(t[1], False))
                                        for t in broad_index_targets) if item]
    broad_indices = sorted(broad_indices, key=lambda x: x["crowding"], reverse=True)

    print("[INFO] 正在拉取申万行业数据...")
    # 一级列表 (申万官方顺序) + 二级列表 (乐咕乐股)
    sw_level1 = []
    try:
        df1 = fetch_with_retry(ak.index_first_info_sw)
        for _, r in df1.iterrows():
            code = str(r["行业代码"]).replace(".SI", "")
            sw_level1.append((code, str(r["行业名称"])))
        print(f"[INFO] 申万一级共 {len(sw_level1)} 个")
    except Exception as e:
        print(f"[WARN] 申万一级列表拉取失败, 使用缓存: {e}")
    sw_level2 = fetch_sw_level2()
    if not sw_level1 and not sw_level2:
        cached_sw = sorted({k.split(":", 1)[1] for k in cache["series"] if k.startswith("sw:")})
        print(f"[WARN] 申万名单均拉取失败, 使用缓存中的 {len(cached_sw)} 个代码")
        sw_level1 = [(c, c) for c in cached_sw]
    spot_map = fetch_sw_spot()

    def calc_sw_row(code, name, depth, parent):
        hist, stale = get_sw_hist_df(code, cache, spot_map, latest_date)
        if hist is None or len(hist) < 20:
            return None
        hist = hist.tail(250).copy()
        hist["date"] = pd.to_datetime(hist["日期"]).dt.strftime("%Y-%m-%d")
        m = pd.merge(hist, market[["date", "total_amount"]], on="date")
        if len(m) < 20:
            return None
        # 申万成交额单位为亿元 (bargainsum; 31 个一级合计约等于两市成交额已验证),
        # 两市 total_amount 单位为元, 故 amt_ratio 须先把亿元换算成元; amt_yi 即为亿元数本身。
        # 现货 (spot) 的 amount/volume 已在 fetch_sw_spot 里由万元/万股换算为亿元/亿股, 与历史口径一致。
        m["amt_ratio"] = m["成交额"] * 1e8 / m["total_amount"] * 100
        amt_ratio_now = round(float(m["amt_ratio"].iloc[-1]), 2)
        amt_rank = calc_percentile(m["amt_ratio"], 250)
        amt_rank_prev = calc_percentile(m["amt_ratio"].iloc[:-1], 250)
        m["vol_proxy"] = m["成交量"] / m["成交量"].rolling(20).mean()
        turn_rank = calc_percentile(m["vol_proxy"], 250)
        turn_rank_prev = calc_percentile(m["vol_proxy"].iloc[:-1], 250)
        crowding = round(0.6 * amt_rank + 0.4 * turn_rank, 1)
        crowding_prev = round(0.6 * amt_rank_prev + 0.4 * turn_rank_prev, 1)
        crowding_diff = round(crowding - crowding_prev, 1)
        level_text, level_cls = get_crowding_level(crowding)
        pct_chg = round((float(m["close"].iloc[-1]) / float(m["close"].iloc[-2]) - 1) * 100, 2)
        signals = []
        if crowding >= 85:
            signals.append("拥挤过热")
        if crowding_diff >= 10:
            signals.append("快速升温")
        if crowding <= 20:
            signals.append("极度冷清")
        if stale:
            signals.append("缓存兜底")
        return {
            "name": name,
            "code": code,
            "depth": depth,
            "parent": parent,
            "category": parent if depth == 2 else name,
            "amt_yi": round(float(m["成交额"].iloc[-1]), 1),  # 申万成交额已为亿元, 不再除 1e8
            "crowding": crowding,
            "crowding_diff": crowding_diff,
            "level": level_text,
            "level_cls": level_cls,
            "close": round(float(m["close"].iloc[-1]), 2),
            "pct_chg": pct_chg,
            "amt_ratio": amt_ratio_now,
            "amt_rank": amt_rank,
            "rank_diff": round(amt_rank - amt_rank_prev, 1),
            "turn_rank": turn_rank,
            "signals": signals,
        }

    level1_rows = {}
    for code, name in sw_level1:
        try:
            row = calc_sw_row(code, name, 1, "")
            if row:
                level1_rows[code] = row
        except Exception as e:
            print(f"[WARN] 申万一级 {name} 跳过: {e}")
    l2_by_parent = {}
    for code, name, parent in sw_level2:
        l2_by_parent.setdefault(parent, []).append((code, name))
    all_l2_rows = []
    sw_groups = []
    seen_l2 = set()
    for code, name in sw_level1:
        child_rows = []
        for c2, n2 in l2_by_parent.get(name, []):
            try:
                row = calc_sw_row(c2, n2, 2, name)
                if row:
                    child_rows.append(row)
                    seen_l2.add(c2)
            except Exception as e:
                print(f"[WARN] 申万二级 {n2} 跳过: {e}")
        child_rows = sorted(child_rows, key=lambda x: x["crowding"], reverse=True)
        all_l2_rows.extend(child_rows)
        l1_row = level1_rows.get(code)
        if l1_row or child_rows:
            sw_groups.append({"name": name, "code": code, "row": l1_row, "children": child_rows})
    # 父一级不在名单中的孤儿二级: 单独成组
    for code, name, parent in sw_level2:
        if code in seen_l2:
            continue
        try:
            row = calc_sw_row(code, name, 2, parent)
        except Exception as e:
            print(f"[WARN] 申万二级 {name} 跳过: {e}")
            continue
        if row:
            all_l2_rows.append(row)
            sw_groups.append({"name": parent or name, "code": code, "row": None, "children": [row]})
    industry_rows = sorted(all_l2_rows, key=lambda x: x["crowding"], reverse=True)
    if not industry_rows:
        industry_rows = sorted(level1_rows.values(), key=lambda x: x["crowding"], reverse=True)
    print(f"[INFO] 申万行业: {len(sw_groups)} 个一级组, {len(all_l2_rows)} 个二级行业")

    print("[INFO] 正在拉取宽基ETF真实申购 (全口径类别合计)...")
    trading_days = market["date"].tolist()
    members_by_cat, _today_shares = fetch_etf_shares(cache, trading_days, latest_date)
    # 成员 ETF 当日收盘价 (新浪快照批量, 用于净申购 = 份额变化 x 收盘价)
    member_codes = sorted({c for codes in members_by_cat.values() for c in codes})
    member_snapshot = fetch_sina_snapshot([_etf_full_code(c) for c in member_codes]) if member_codes else {}
    subs = build_subscription_section(cache, member_snapshot, latest_date, members_by_cat)
    if subs is None:
        print("[WARN] 真实申购数据暂不可用 (份额/收盘价缺失)")
        subs = {"date": latest_date, "n_etfs": 0, "total_today_yi": 0.0, "total_5d_yi": 0.0,
                "avg_5d_yi": 0.0, "strongest": None, "weakest": None, "items": []}

    print("[INFO] 正在组装盘中快照...")
    live_snapshot = build_live_snapshot(snapshot, spot_map, sw_level1)
    if live_snapshot is None:
        print("[WARN] 盘中快照组装失败 (新浪快照缺失)")

    save_cache(cache)
    return {
        "date": latest_date,
        "total_amount": total_amt_latest,
        "total_amt_yi": round(total_amt_latest / 1e8, 1),
        "snapshot": live_snapshot,
        "style": {
            "value_100": val_100,
            "growth_100": grw_100,
            "subs": style_subs,
            "verdict": style_verdict(val_100, grw_100),
        },
        "broad_indices": broad_indices,
        "industries": industry_rows,
        "sw_groups": sw_groups,
        "subs": subs,
        "cache_meta": {"series": len(cache["series"]), "updated_at": cache.get("updated_at", "")},
    }


def build_mobile_summary(data: dict, pages_url: str = "") -> str:
    ind_list = data.get("industries", [])
    hot_top3 = ind_list[:3]
    cold_top3 = sorted(ind_list, key=lambda x: x["crowding"])[:3]
    fast_up = sorted(ind_list, key=lambda x: x["crowding_diff"], reverse=True)[:3]

    lines = [
        f"\u3010A\u80a1\u62e5\u6324\u5ea6\u65e5\u62a5 \u00b7 {data['date']}\u3011",
        f"\u4e24\u5e02\u6210\u4ea4\uff1a{data['total_amt_yi']} \u4ebf",
        f"\u98ce\u683c\u5bf9\u7167\uff1a{data['style'].get('verdict', '风格对照数据暂缺')}",
    ]
    subs = data.get("subs") or {}
    if subs.get("n_etfs"):
        lines.append(f"\u5bbd\u57fa\u7533\u8d2d\uff1a\u5f53\u65e5\u5408\u8ba1 {subs['total_today_yi']} \u4ebf (\u8fd15\u65e5 {subs['total_5d_yi']} \u4ebf)")

    if hot_top3:
        lines.append("\u62e5\u6324\u5ea6\u6700\u9ad8 TOP3\uff1a" + "\u3001".join(f"{x['name']}({x['crowding']})" for x in hot_top3))
    if cold_top3:
        lines.append("\u62e5\u6324\u5ea6\u6700\u4f4e TOP3\uff1a" + "\u3001".join(f"{x['name']}({x['crowding']})" for x in cold_top3))
    if fast_up:
        lines.append("\u73af\u6bd4\u5347\u6e29\u6700\u5feb\uff1a" + "\u3001".join(f"{x['name']}({x['crowding_diff']:+.1f})" for x in fast_up))

    if pages_url:
        lines.append(f"\u5b8c\u6574\u770b\u677f\uff1a{pages_url}")

    return "\n".join(lines)


def send_mobile_notification(summary_text: str):
    tg_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    tg_chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()

    sent = False
    if tg_token and tg_chat_id:
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={"chat_id": tg_chat_id, "text": summary_text, "disable_web_page_preview": False},
                timeout=15,
            )
            resp.raise_for_status()
            print("[INFO] Telegram \u63a8\u9001\u6210\u529f")
            sent = True
        except Exception as e:
            print(f"[WARN] Telegram \u63a8\u9001\u5931\u8d25: {e}")

    if webhook_url:
        try:
            payload = {"msgtype": "text", "text": {"content": summary_text}, "content": summary_text}
            resp = requests.post(webhook_url, json=payload, timeout=15)
            resp.raise_for_status()
            print("[INFO] Webhook \u63a8\u9001\u6210\u529f")
            sent = True
        except Exception as e:
            print(f"[WARN] Webhook \u63a8\u9001\u5931\u8d25: {e}")

    if not sent:
        print("[INFO] \u672a\u68c0\u6d4b\u5230\u63a8\u9001\u73af\u5883\u53d8\u91cf\uff0c\u5df2\u8df3\u8fc7\u624b\u673a\u63a8\u9001\u3002")


# ---- 盘中快照 (实时价格, 每 5 分钟由 GitHub Actions 刷新) ----
# 申万一级无新浪/腾讯实时接口 (实测 s_sh801010 / sh801010 均为空),
# 故快照只能走服务端: 新浪快照 (宽基) + 申万现货 (一级, swsresearch, runner 可达)。
SNAPSHOT_BROAD_ORDER = [
    ("上证指数", "sh000001"), ("深证成指", "sz399001"), ("沪深300", "sh000300"),
    ("中证500", "sh000905"), ("中证1000", "sh000852"), ("中证800", "sh000906"),
    ("创业板指", "sz399006"), ("科创50", "sh000688"), ("上证50", "sh000016"),
    ("国证价值100", "sz399371"), ("国证成长100", "sz399370"),
]
BJ_TZ = timezone(timedelta(hours=8))


def _beijing_now():
    return datetime.now(BJ_TZ)


def _trading_status(now=None):
    """A 股交易状态 (北京时间): 交易中 / 午间休市 / 已收盘。"""
    now = now or _beijing_now()
    if now.weekday() >= 5:
        return "已收盘"
    t = now.hour * 60 + now.minute
    if (9 * 60 + 30 <= t < 11 * 60 + 30) or (13 * 60 <= t < 15 * 60):
        return "交易中"
    if 11 * 60 + 30 <= t < 13 * 60:
        return "午间休市"
    return "已收盘"


def _pct_chg(close, prev_close):
    try:
        if not prev_close:
            return None
        return round((float(close) / float(prev_close) - 1) * 100, 2)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def build_live_snapshot(snapshot, spot_map, sw_level1):
    """由新浪快照 (宽基) + 申万现货 (一级) 组装盘中快照。拉不到宽基返回 None (不覆盖旧快照)。
    snapshot: fetch_sina_snapshot 的返回值; spot_map: fetch_sw_spot 的返回值;
    sw_level1: [(code, name)] 申万一级官方顺序。"""
    if not snapshot:
        return None
    now = _beijing_now()
    data_date = max((r["date"] for r in snapshot.values()), default=None)
    if not data_date:
        return None
    broad = []
    for name, code in SNAPSHOT_BROAD_ORDER:
        r = snapshot.get(code)
        if not r:
            continue
        broad.append({
            "name": name, "code": code,
            "price": round(float(r["close"]), 2),
            "pct_chg": _pct_chg(r["close"], r.get("prev_close")),
            "amt_yi": round(float(r["amount"]) / 1e8, 1),
        })
    if not broad:
        return None
    sw_l1 = []
    for code, name in (sw_level1 or []):
        s = (spot_map or {}).get(code)
        if not s:
            continue
        sw_l1.append({
            "name": name, "code": code,
            "price": round(float(s["close"]), 2),
            "pct_chg": _pct_chg(s["close"], s.get("prev_close")),
            "amt_yi": round(float(s["amount"]), 1),  # 申万现货成交额已为亿元
        })
    sw_l1.sort(key=lambda x: (x["pct_chg"] is None, -(x["pct_chg"] or 0)))
    sh = snapshot.get("sh000001") or {}
    sz = snapshot.get("sz399001") or {}
    total_amt_yi = round((float(sh.get("amount") or 0) + float(sz.get("amount") or 0)) / 1e8, 1)
    return {
        "updated_at": now.strftime("%Y-%m-%d %H:%M"),
        "data_date": data_date,
        "status": _trading_status(now),
        "trading": _trading_status(now) == "交易中",
        "total_amt_yi": total_amt_yi,
        "broad": broad,
        "sw_l1": sw_l1,
    }


# 宽基实时拉取 JS: 页面打开时用 <script> 标签拉腾讯行情 (跨域可执行, 返回 v_<code> 全局变量),
# 更新宽基 11 行 + 头部时间/状态/两市成交额, 每 30 秒刷新。拉取失败静默保留服务端渲染值。
# 申万一级无实时接口, 不在此列, 保持服务端快照。__CODES__ 由 render 时注入代码列表。
_SNAPSHOT_LIVE_JS = """
<script>
(function () {
  var CODES = __CODES__;
  function fmtTime(t) {  // YYYYMMDDHHMMSS -> YYYY-MM-DD HH:MM:SS
    return t.slice(0, 4) + '-' + t.slice(4, 6) + '-' + t.slice(6, 8) + ' ' +
           t.slice(8, 10) + ':' + t.slice(10, 12) + ':' + t.slice(12, 14);
  }
  function statusOf(t) {  // 与服务端 _trading_status 同口径, 按行情时间判断
    var d = new Date(+t.slice(0, 4), +t.slice(4, 6) - 1, +t.slice(6, 8));
    if (d.getDay() === 0 || d.getDay() === 6) return '已收盘';
    var mins = (+t.slice(8, 10)) * 60 + (+t.slice(10, 12));
    if ((mins >= 570 && mins < 690) || (mins >= 780 && mins < 900)) return '交易中';
    if (mins >= 690 && mins < 780) return '午间休市';
    return '已收盘';
  }
  function apply() {
    var amtByCode = {}, headTime = null;
    CODES.forEach(function (code) {
      try {
        var raw = window['v_' + code];
        if (typeof raw !== 'string') return;
        var f = raw.split('~');
        if (f.length <= 37) return;
        var price = parseFloat(f[3]), pct = parseFloat(f[32]), amtWan = parseFloat(f[37]);
        var t = f[30];
        if (!(price > 0) || !isFinite(pct) || !(amtWan >= 0) || !/^\\d{14}$/.test(t)) return;
        amtByCode[code] = amtWan / 10000;  // 万元 -> 亿元
        if (code === 'sh000001' || !headTime) headTime = t;
        var row = document.querySelector('tr[data-code="' + code + '"]');
        if (!row) return;
        var cPrice = row.querySelector('[data-field="price"]');
        var cPct = row.querySelector('[data-field="pct"]');
        var cAmt = row.querySelector('[data-field="amt"]');
        if (cPrice) cPrice.textContent = price.toFixed(2);
        if (cPct) cPct.innerHTML = '<span class="' + (pct >= 0 ? 'pos' : 'neg') + '">' +
                                   (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%</span>';
        if (cAmt) cAmt.textContent = (amtWan / 10000).toFixed(1);
      } catch (e) { /* 单行异常保留服务端值 */ }
    });
    try {
      if (headTime) {
        var elT = document.getElementById('snap-live-time');
        var elD = document.getElementById('snap-data-date');
        var elS = document.getElementById('snap-status');
        if (elT) elT.textContent = fmtTime(headTime);
        if (elD) elD.textContent = headTime.slice(0, 4) + '-' + headTime.slice(4, 6) + '-' + headTime.slice(6, 8);
        if (elS) elS.textContent = statusOf(headTime);
      }
      if (amtByCode['sh000001'] != null && amtByCode['sz399001'] != null) {
        var elA = document.getElementById('snap-total-amt');
        if (elA) elA.textContent = (amtByCode['sh000001'] + amtByCode['sz399001']).toFixed(1) + ' 亿';
      }
    } catch (e) { /* 头部异常保留服务端值 */ }
  }
  function refresh() {
    try {
      var s = document.createElement('script');
      s.charset = 'gbk';
      s.src = 'https://qt.gtimg.cn/q=' + CODES.join(',') + '&_=' + Date.now();
      s.onload = function () { try { apply(); } catch (e) {} s.remove(); };
      s.onerror = function () { s.remove(); };  // 拉取失败保留服务端值, 不报错
      document.head.appendChild(s);
    } catch (e) { /* 静默 */ }
  }
  refresh();
  setInterval(refresh, 30000);
})();
</script>"""


def render_snapshot_section(snapshot):
    """盘中快照 HTML 片段 (含起止标记, 供 snapshot_intraday.py 原地替换)。
    宽基 11 行为服务端渲染兜底值 + 页面 JS 拉腾讯行情实时覆盖; 申万 31 行为服务端快照。"""
    if not snapshot:
        inner = '<div class="card"><div class="sub-text">盘中快照暂不可用（行情源未返回，稍后自动恢复）</div></div>'
        return "<!-- SNAPSHOT-START -->\n" + inner + "\n<!-- SNAPSHOT-END -->"

    def _chg_cell(pct):
        if pct is None:
            return '<span class="sub-text">-</span>'
        cls = "pos" if pct >= 0 else "neg"
        return f'<span class="{cls}">{pct:+.2f}%</span>'

    broad_rows = "".join(
        f'<tr data-code="{b["code"]}"><td><b>{b["name"]}</b></td>'
        f'<td data-field="price">{b["price"]}</td>'
        f'<td data-field="pct">{_chg_cell(b["pct_chg"])}</td>'
        f'<td data-field="amt">{b["amt_yi"]}</td></tr>'
        for b in snapshot["broad"]
    )
    if snapshot["sw_l1"]:
        sw_rows = "".join(
            f'<tr><td><b>{r["name"]}</b></td><td>{r["price"]}</td><td>{_chg_cell(r["pct_chg"])}</td><td>{r["amt_yi"]}</td></tr>'
            for r in snapshot["sw_l1"]
        )
    else:
        sw_rows = '<tr><td colspan="4" style="text-align:center;color:#86909c;">申万现货暂不可用，稍后自动恢复</td></tr>'
    live_js = _SNAPSHOT_LIVE_JS.replace(
        "__CODES__", json.dumps([c for _, c in SNAPSHOT_BROAD_ORDER]))
    inner = f'''<div class="snap-head">
<span class="meta-line">宽基实时 <b id="snap-live-time">{snapshot["updated_at"]}</b> · <span id="snap-status">{snapshot["status"]}</span> · 行情日期 <span id="snap-data-date">{snapshot["data_date"]}</span> · 两市成交额 <b id="snap-total-amt">{snapshot["total_amt_yi"]} 亿</b>（腾讯实时）</span>
<button class="refresh-btn" onclick="location.reload()">刷新</button>
</div>
<div class="grid-2">
<div class="card"><h3>宽基指数（实时 · 腾讯）</h3>
<table class="snap-table"><thead><tr><th>指数</th><th>最新价</th><th>涨跌幅</th><th>成交额(亿)</th></tr></thead><tbody>{broad_rows}</tbody></table>
</div>
<div class="card"><h3>申万一级（服务端快照 · 按涨跌幅排序）</h3>
<div class="sub-text">快照时间 {snapshot["updated_at"]}，非实时</div>
<table class="snap-table"><thead><tr><th>行业</th><th>最新价</th><th>涨跌幅</th><th>成交额(亿)</th></tr></thead><tbody>{sw_rows}</tbody></table>
</div>
</div>
<div class="sub-text" style="margin-top:8px;">仅供盘中参考：宽基为腾讯实时行情（打开页面即更新、每 30 秒刷新）；申万一级为服务端快照，非实时；拥挤度分位与申购仍以收盘数据为准。交易时段本页每 5 分钟自动刷新。</div>{live_js}'''
    return "<!-- SNAPSHOT-START -->\n" + inner + "\n<!-- SNAPSHOT-END -->"


def render_html(data: dict, output_path: str = "index.html"):
    ind_list = data["industries"]
    top_amt = sorted(ind_list, key=lambda x: x["amt_ratio"], reverse=True)[:3]
    top_high = sorted(ind_list, key=lambda x: x["amt_rank"], reverse=True)[:3]
    top_low = sorted(ind_list, key=lambda x: x["amt_rank"])[:3]
    # 快照不进 RAW_DATA (它是服务端渲染的 HTML 片段, JS 不读它; 否则每日构建的旧快照会与
    # 5 分钟刷新的新快照并存, 造成混淆)
    js_data = {k: v for k, v in data.items() if k != "snapshot"}

    html_content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>A股每日拥挤度与风格看板 ({data['date']})</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; background: #f4f6f9; color: #1f2329; margin: 0; padding: 16px;}}
.container {{ max-width: 1440px; margin: 0 auto;}}
.header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 16px;}}
.header h1 {{ font-size: 20px; margin: 0;}}
.meta {{ font-size: 12px; color: #646a73; background: #fff; padding: 6px 12px; border-radius: 6px; border: 1px solid #e5e6eb;}}
.section-title {{ font-size: 16px; font-weight: 700; border-left: 4px solid #165dff; padding-left: 10px; margin: 22px 0 12px;}}
.grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 14px;}}
.grid-3 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px;}}
.grid-4 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px;}}
.card {{ background: #fff; border-radius: 8px; padding: 14px 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.04); border: 1px solid #eaecf0;}}
.card h3 {{ font-size: 13px; color: #4e5969; margin: 0 0 10px;}}
.style-banner {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; background: #f8faff; border: 1px solid #d6e4ff; border-radius: 6px; padding: 10px 14px; margin-bottom: 12px; gap: 8px;}}
.style-verdict {{ font-size: 14px; font-weight: 700; color: #165dff;}}
.style-metrics {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 10px;}}
.style-box {{ background: #fafafa; border-radius: 6px; padding: 10px 12px; border: 1px solid #f0f0f0;}}
.style-box.st-title {{ font-size: 13px; font-weight: 700; margin-bottom: 4px;}}
.style-box.st-score {{ font-size: 20px; font-weight: 700;}}
.style-sub-row {{ display: flex; justify-content: space-between; font-size: 12px; padding: 5px 0; border-bottom: 1px dashed #f2f3f5;}}
.style-sub-row:last-child {{ border-bottom: none;}}
.rank-row {{ display: flex; justify-content: space-between; padding: 6px 0; border-bottom: 1px dashed #f2f3f5; font-size: 13px;}}
.rank-row:last-child {{ border-bottom: none;}}
.etf-val {{ font-size: 20px; font-weight: 700; margin: 4px 0;}}
.pos {{ color: #d92d20;}}
.neg {{ color: #079455;}}
.sub-text {{ font-size: 12px; color: #86909c;}}
.toolbar {{ display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin-bottom: 10px;}}
input.search {{ padding: 7px 12px; border: 1px solid #d0d5dd; border-radius: 6px; width: 240px; font-size: 13px;}}
.legend {{ font-size: 12px; color: #667085; display: flex; align-items: center; gap: 6px;}}
.color-bar {{ width: 90px; height: 8px; border-radius: 4px; background: linear-gradient(90deg, #52c41a, #fadb14, #ff4d4f);}}
.table-wrap {{ background: #fff; border-radius: 8px; overflow-x: auto; border: 1px solid #eaecf0;}}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; text-align: right;}}
th {{ background: #f8f9fb; color: #4e5969; font-weight: 600; padding: 10px 12px; cursor: pointer; user-select: none; border-bottom: 1px solid #e5e6eb; white-space: nowrap;}}
th:first-child, td:first-child, th:nth-child(2), td:nth-child(2) {{ text-align: left;}}
td {{ padding: 9px 12px; border-bottom: 1px solid #f2f3f5; white-space: nowrap;}}
tr:hover {{ background: #f9fafb;}}
.bar-box {{ display: flex; align-items: center; justify-content: flex-end; gap: 8px;}}
.mini-bar {{ width: 64px; height: 6px; background: #f2f3f5; border-radius: 3px; overflow: hidden;}}
.mini-fill {{ height: 100%;}}
.badge {{ padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600;}}
.tag-hot {{ background: #ffece8; color: #f53f3f;}}
.tag-warm {{ background: #fff3e8; color: #ff7d00;}}
.tag-mild-warm {{ background: #fff7e8; color: #d25f00;}}
.tag-neutral {{ background: #f2f3f5; color: #4e5969;}}
.tag-mild-cold {{ background: #e8ffea; color: #009a29;}}
.tag-cold {{ background: #e8fffb; color: #0fc6c2;}}
.sig-pill {{ border: 1px solid #ffa39e; color: #cf1322; background: #fff1f0; padding: 1px 6px; border-radius: 8px; font-size: 11px; margin-left: 4px;}}
.snap-head {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; background: #fff; border: 1px solid #eaecf0; border-radius: 8px; padding: 10px 14px; margin-bottom: 12px; font-size: 13px;}}
.snap-head .meta-line {{ color: #4e5969;}}
button.refresh-btn {{ padding: 6px 14px; border: 1px solid #165dff; color: #165dff; background: #fff; border-radius: 6px; font-size: 13px; cursor: pointer;}}
.snap-table {{ width: 100%; border-collapse: collapse; font-size: 13px; text-align: right;}}
.snap-table th, .snap-table td {{ padding: 6px 8px; border-bottom: 1px dashed #f2f3f5; white-space: nowrap;}}
.snap-table th {{ background: #f8f9fb; color: #4e5969; font-weight: 600;}}
.snap-table td:first-child, .snap-table th:first-child {{ text-align: left;}}
</style>
</head>
<body>
<div class="container">
<div class="header">
<h1>A股每日拥挤度、风格对照与资金看板</h1>
<div class="meta">数据截止：{data['date']} 收盘 ｜ 两市成交额：{data['total_amt_yi']} 亿 ｜ 公式：60% 占比分位 + 40% 活跃度分位</div>
</div>
<div class="section-title">盘中快照（实时价格 · 每 5 分钟更新）</div>
{render_snapshot_section(data.get("snapshot"))}
<div class="section-title">一、风格指数参照（国证价值100 vs 国证成长100）</div>
<div class="grid-2" id="style-section"></div>
<div class="section-title">二、核心榜单（行业资金扎堆与分位极值）</div>
<div class="grid-3">
<div class="card">
<h3>成交额占比最高 TOP3（视角 A · 资金扎堆）</h3>
{''.join(f'<div class="rank-row"><span>{r["name"]}</span><b>{r["amt_ratio"]}%</b></div>' for r in top_amt) or '<div class="sub-text">行业数据暂不可用（数据源限流，恢复后自动补全）</div>'}
</div>
<div class="card">
<h3>近一年分位数最高 TOP3（视角 B · 拥挤过热）</h3>
{''.join(f'<div class="rank-row"><span>{r["name"]}</span><b>{r["amt_rank"]}%</b></div>' for r in top_high) or '<div class="sub-text">行业数据暂不可用（数据源限流，恢复后自动补全）</div>'}
</div>
<div class="card">
<h3>近一年分位数最低 TOP3（视角 C · 冰点潜伏）</h3>
{''.join(f'<div class="rank-row"><span>{r["name"]}</span><b>{r["amt_rank"]}%</b></div>' for r in top_low) or '<div class="sub-text">行业数据暂不可用（数据源限流，恢复后自动补全）</div>'}
</div>
</div>
<div class="section-title">三、宽基 ETF 真实申购（份额变化 × 收盘价）</div>
<div id="sub-section"></div>
<div class="section-title">四、全量明细（申万一级/二级分层，点击表头排序）</div>
<div class="toolbar">
<input class="search" id="searchInput" placeholder="搜索行业名称..." oninput="filterTable()">
<select id="catFilter" onchange="filterTable()" style="padding:7px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px;">
<option value="">全部大类</option>
</select>
<div class="legend">
<div class="color-bar"></div>
<span>分位色阶：绿(冷) → 黄 → 红(热)</span>
</div>
</div>
<div class="table-wrap">
<table id="mainTable">
<thead>
<tr>
<th onclick="sortTable(0)">名称 ↕</th>
<th onclick="sortTable(1)">大类 ↕</th>
<th onclick="sortTable(2)">相对拥挤度 ↕</th>
<th onclick="sortTable(3)">拥挤度环比 ↕</th>
<th onclick="sortTable(4)">等级 ↕</th>
<th onclick="sortTable(5)">涨跌幅% ↕</th>
<th onclick="sortTable(6)">成交额(亿) ↕</th>
<th onclick="sortTable(7)">成交额占比% ↕</th>
<th onclick="sortTable(8)">占比分位 ↕</th>
<th onclick="sortTable(9)">分位环比 ↕</th>
<th onclick="sortTable(10)">活跃度分位 ↕</th>
<th>信号</th>
</tr>
</thead>
<tbody id="tableBody"></tbody>
</table>
</div>
<div class="sub-text" style="margin-top:8px;">默认按申万一级行业官方顺序排列，组内按拥挤度降序 ｜ 层级视图：点击一级行展开/收起二级行业 ｜ 申万口径：申万宏源官网指数 + 乐咕乐股分类</div>
</div>
<script>
const RAW_DATA = {json.dumps(js_data, ensure_ascii=False)};
function heatColor(pct) {{
  const hue = Math.round((100 - Math.min(100, Math.max(0, pct))) * 1.2);
  return `hsl(${{hue}}, 78%, 62%)`;
}}
function renderStyleSection() {{
  const el = document.getElementById('style-section');
  const st = RAW_DATA.style || {{}};
  const v = st.value_100;
  const g = st.growth_100;
  const vCard = v ? `
    <div class="style-box">
      <div class="st-title">国证价值100 (${{v.code}})</div>
      <div class="st-score" style="color:#cf1322;">${{v.crowding.toFixed(1)}} <span class="badge ${{v.level_cls}}">${{v.level}}</span></div>
      <div class="sub-text" style="margin-top:6px;">
        涨跌 <span class="${{v.pct_chg >= 0 ? 'pos' : 'neg'}}">${{v.pct_chg >= 0 ? '+' : ''}}${{v.pct_chg}}%</span> ｜ 成交额 ${{v.amt_yi}}亿 ｜ 占比 ${{v.amt_ratio}}% (分位 ${{v.amt_rank}}%)
      </div>
    </div>` : '<div class="style-box">国证价值100 数据暂不可用</div>';
  const gCard = g ? `
    <div class="style-box">
      <div class="st-title">国证成长100 (${{g.code}})</div>
      <div class="st-score" style="color:#165dff;">${{g.crowding.toFixed(1)}} <span class="badge ${{g.level_cls}}">${{g.level}}</span></div>
      <div class="sub-text" style="margin-top:6px;">
        涨跌 <span class="${{g.pct_chg >= 0 ? 'pos' : 'neg'}}">${{g.pct_chg >= 0 ? '+' : ''}}${{g.pct_chg}}%</span> ｜ 成交额 ${{g.amt_yi}}亿 ｜ 占比 ${{g.amt_ratio}}% (分位 ${{g.amt_rank}}%)
      </div>
    </div>` : '<div class="style-box">国证成长100 数据暂不可用</div>';
  const subsHtml = (st.subs || []).map(s => `
    <div class="style-sub-row">
      <span><b>${{s.name}}</b> <span class="sub-text">(${{s.category}})</span></span>
      <span>
        拥挤度 <b>${{s.crowding.toFixed(1)}}</b> ·
        涨跌 <span class="${{s.pct_chg >= 0 ? 'pos' : 'neg'}}">${{s.pct_chg >= 0 ? '+' : ''}}${{s.pct_chg}}%</span>
      </span>
    </div>`).join('');
  el.innerHTML = `
    <div class="card">
      <div class="style-banner">
        <span class="style-verdict">核心对照：${{st.verdict || ''}}</span>
        <span class="sub-text">正值偏价值，负值偏成长</span>
      </div>
      <div class="style-metrics">${{vCard}}${{gCard}}</div>
      <div class="sub-text">说明：拥挤度综合反映当前资金交易热度与历史分位，可辅助判断价值防御与成长进攻的轮动强弱。</div>
    </div>
    <div class="card">
      <h3>大小盘与成长/价值辅助参照</h3>
      ${{subsHtml || '<div class="sub-text">暂无辅助指数数据</div>'}}
    </div>`;
}}
function renderSubs() {{
  const el = document.getElementById('sub-section');
  const subs = RAW_DATA.subs || {{}};
  const items = subs.items || [];
  if (!items.length) {{
    el.innerHTML = '<div class="card"><div class="sub-text">申购数据暂不可用（ETF 份额数据源限流或缺失，恢复后自动补全）</div></div>';
    return;
  }}
  const st = subs.strongest || {{}};
  const wk = subs.weakest || {{}};
  const sgn = v => (v == null ? '' : (v >= 0 ? '+' : '') + v);
  const sumHtml = `
    <div class="grid-4" style="margin-bottom:12px;">
      <div class="card"><h3>${{subs.date}} 合计净申购</h3><div class="etf-val ${{subs.total_today_yi >= 0 ? 'pos' : 'neg'}}">${{sgn(subs.total_today_yi)}} <span style="font-size:12px;font-weight:400;">亿</span></div><div class="sub-text">${{subs.n_etfs}} 类宽基合计</div></div>
      <div class="card"><h3>近 5 日合计</h3><div class="etf-val">${{sgn(subs.total_5d_yi)}} <span style="font-size:12px;font-weight:400;">亿</span></div><div class="sub-text">日均 ${{sgn(subs.avg_5d_yi)}} 亿</div></div>
      <div class="card"><h3>当日最强</h3><div class="etf-val pos">${{st.name || '-'}} ${{sgn(st.today_yi)}} <span style="font-size:12px;font-weight:400;">亿</span></div><div class="sub-text">5日累计 ${{sgn(st.sum5_yi)}} 亿</div></div>
      <div class="card"><h3>当日最弱</h3><div class="etf-val neg">${{wk.name || '-'}} ${{sgn(wk.today_yi)}} <span style="font-size:12px;font-weight:400;">亿</span></div><div class="sub-text">5日累计 ${{sgn(wk.sum5_yi)}} 亿</div></div>
    </div>`;
  let cards = '';
  items.forEach(item => {{
    const cls = (item.today_yi ?? 0) >= 0 ? 'pos' : 'neg';
    const pts = item.sparkline || [];
    const min = pts.length ? Math.min(...pts) : 0;
    const max = pts.length ? Math.max(...pts) : 1;
    const range = (max - min) || 1;
    const poly = pts.length > 1
      ? pts.map((v, i) => `${{(i/(pts.length-1))*120}},${{28 - ((v-min)/range)*24}}`).join(' ')
      : '0,14 120,14';
    const stroke = (item.today_yi ?? 0) >= 0 ? '#d92d20' : '#079455';
    cards += `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <b>${{item.name}}</b>
          <span class="sub-text">5日 ${{sgn(item.sum5_yi)}}亿</span>
        </div>
        <div class="etf-val ${{cls}}">${{sgn(item.today_yi)}} <span style="font-size:12px;font-weight:400;">亿</span></div>
        <svg width="100%" height="32" viewBox="0 0 120 32" preserveAspectRatio="none">
          <polyline fill="none" stroke="${{stroke}}" stroke-width="2" points="${{poly}}" />
        </svg>
      </div>`;
  }});
  el.innerHTML = sumHtml + '<div class="grid-4">' + cards + '</div>';
}}
// ---- 申万分层明细表 ----
const SW_GROUPS = (() => {{
  const gs = (RAW_DATA.sw_groups || []).map(g => ({{name: g.name, code: g.code, row: g.row || null, children: g.children || []}}));
  const broad = (RAW_DATA.broad_indices || []).map(r => ({{...r, depth: 0, parent: '', category: r.category}}));
  if (broad.length) gs.unshift({{name: '宽基指数', code: '__broad__', row: null, children: broad}});
  return gs;
}})();
let swExpanded = new Set();
if (SW_GROUPS.length) {{
  swExpanded.add(SW_GROUPS[0].code);
  if (SW_GROUPS.find(g => g.code === '__broad__')) swExpanded.add('__broad__');
}}
let swSortKey = null, swSortAsc = false;
function rowHtml(r, indent) {{
  const barColor = r.crowding >= 70 ? '#cf1322' : (r.crowding >= 40 ? '#d48806' : '#389e0d');
  const diffCls = r.crowding_diff >= 0 ? 'pos' : 'neg';
  const chgCls = r.pct_chg >= 0 ? 'pos' : 'neg';
  const rDiffCls = r.rank_diff >= 0 ? 'pos' : 'neg';
  const sigHtml = (r.signals || []).map(s => `<span class="sig-pill">${{s}}</span>`).join('');
  const nameCell = indent ? `<span style="padding-left:22px;">└ ${{r.name}}</span>` : `<b>${{r.name}}</b>`;
  return `<tr>
    <td>${{nameCell}}</td>
    <td><span class="badge tag-neutral">${{r.category}}</span></td>
    <td><div class="bar-box"><div class="mini-bar"><div class="mini-fill" style="width:${{r.crowding}}%;background:${{barColor}}"></div></div><b style="color:${{barColor}}">${{r.crowding.toFixed(1)}}</b></div></td>
    <td class="${{diffCls}}">${{r.crowding_diff >= 0 ? '+' : ''}}${{r.crowding_diff.toFixed(1)}}</td>
    <td><span class="badge ${{r.level_cls}}">${{r.level}}</span></td>
    <td class="${{chgCls}}">${{r.pct_chg >= 0 ? '+' : ''}}${{r.pct_chg.toFixed(2)}}%</td>
    <td>${{r.amt_yi.toFixed(1)}}</td>
    <td>${{r.amt_ratio.toFixed(2)}}%</td>
    <td style="background:${{heatColor(r.amt_rank)}};font-weight:600;">${{r.amt_rank.toFixed(1)}}%</td>
    <td class="${{rDiffCls}}">${{r.rank_diff >= 0 ? '+' : ''}}${{r.rank_diff.toFixed(1)}}</td>
    <td style="background:${{heatColor(r.turn_rank)}};">${{r.turn_rank.toFixed(1)}}%</td>
    <td style="text-align:left;">${{sigHtml}}</td>
  </tr>`;
}}
function groupHeaderHtml(g) {{
  const open = swExpanded.has(g.code);
  const arrow = open ? '▼' : '▶';
  const n = (g.children || []).length;
  if (!g.row) {{
    return `<tr style="background:#f8f9fb;cursor:pointer;" onclick="toggleGroup('${{g.code}}')">
      <td><b>${{arrow}} ${{g.name}}</b> <span class="sub-text">(${{n}} 个)</span></td>
      <td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td>
    </tr>`;
  }}
  const r = g.row;
  const barColor = r.crowding >= 70 ? '#cf1322' : (r.crowding >= 40 ? '#d48806' : '#389e0d');
  const diffCls = r.crowding_diff >= 0 ? 'pos' : 'neg';
  const chgCls = r.pct_chg >= 0 ? 'pos' : 'neg';
  const rDiffCls = r.rank_diff >= 0 ? 'pos' : 'neg';
  const sigHtml = (r.signals || []).map(s => `<span class="sig-pill">${{s}}</span>`).join('');
  return `<tr style="background:#f8f9fb;cursor:pointer;" onclick="toggleGroup('${{g.code}}')">
    <td><b>${{arrow}} ${{r.name}}</b> <span class="sub-text">(${{n}} 个二级)</span></td>
    <td><span class="badge tag-neutral">${{r.category}}</span></td>
    <td><div class="bar-box"><div class="mini-bar"><div class="mini-fill" style="width:${{r.crowding}}%;background:${{barColor}}"></div></div><b style="color:${{barColor}}">${{r.crowding.toFixed(1)}}</b></div></td>
    <td class="${{diffCls}}">${{r.crowding_diff >= 0 ? '+' : ''}}${{r.crowding_diff.toFixed(1)}}</td>
    <td><span class="badge ${{r.level_cls}}">${{r.level}}</span></td>
    <td class="${{chgCls}}">${{r.pct_chg >= 0 ? '+' : ''}}${{r.pct_chg.toFixed(2)}}%</td>
    <td>${{r.amt_yi.toFixed(1)}}</td>
    <td>${{r.amt_ratio.toFixed(2)}}%</td>
    <td style="background:${{heatColor(r.amt_rank)}};font-weight:600;">${{r.amt_rank.toFixed(1)}}%</td>
    <td class="${{rDiffCls}}">${{r.rank_diff >= 0 ? '+' : ''}}${{r.rank_diff.toFixed(1)}}</td>
    <td style="background:${{heatColor(r.turn_rank)}};">${{r.turn_rank.toFixed(1)}}%</td>
    <td style="text-align:left;">${{sigHtml}}</td>
  </tr>`;
}}
function renderSWTable() {{
  const tbody = document.getElementById('tableBody');
  const q = (document.getElementById('searchInput').value || '').trim().toLowerCase();
  const cat = document.getElementById('catFilter').value || '';
  let groups = SW_GROUPS.filter(g => !cat || g.name === cat);
  if (swSortKey) {{
    const key = swSortKey;
    const cmp = (a, b) => {{
      const va = a == null ? null : a[key], vb = b == null ? null : b[key];
      if (va == null && vb == null) return 0;
      if (va == null) return 1;
      if (vb == null) return -1;
      if (typeof va === 'string') return swSortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
      return swSortAsc ? va - vb : vb - va;
    }};
    groups = [...groups].sort((ga, gb) => cmp(ga.row, gb.row));
    groups = groups.map(g => ({{...g, children: [...g.children].sort(cmp)}}));
  }}
  let html = '';
  groups.forEach(g => {{
    let children = g.children || [];
    let showGroup = true;
    if (q) {{
      const gMatch = g.name.toLowerCase().includes(q) || (g.row && g.row.name.toLowerCase().includes(q));
      children = children.filter(c => c.name.toLowerCase().includes(q) || (c.category || '').toLowerCase().includes(q));
      showGroup = gMatch || children.length > 0;
      if (gMatch && !children.length) children = g.children || [];
    }}
    if (!showGroup) return;
    html += groupHeaderHtml(g);
    const open = swExpanded.has(g.code) || !!q;
    if (open) {{
      children.forEach(c => {{ html += rowHtml(c, true); }});
    }}
  }});
  tbody.innerHTML = html || '<tr><td colspan="12" style="text-align:center;color:#86909c;">暂无匹配数据</td></tr>';
}}
function toggleGroup(code) {{
  if (swExpanded.has(code)) swExpanded.delete(code); else swExpanded.add(code);
  renderSWTable();
}}
function filterTable() {{ renderSWTable(); }}
function sortTable(colIdx) {{
  const keys = ['name', 'category', 'crowding', 'crowding_diff', 'level', 'pct_chg', 'amt_yi', 'amt_ratio', 'amt_rank', 'rank_diff', 'turn_rank'];
  const key = keys[colIdx];
  if (swSortKey === key) swSortAsc = !swSortAsc;
  else {{ swSortKey = key; swSortAsc = false; }}
  renderSWTable();
}}
(function fillCatFilter() {{
  const sel = document.getElementById('catFilter');
  SW_GROUPS.forEach(g => {{
    const opt = document.createElement('option');
    opt.value = g.name; opt.textContent = g.name;
    sel.appendChild(opt);
  }});
}})();
renderStyleSection();
renderSubs();
renderSWTable();
// 盘中快照: 交易时段 (北京时间) 每 5 分钟自动刷新本页; 非交易时段不刷新
(function autoReloadSnapshot() {{
  try {{
    const parts = new Intl.DateTimeFormat('en-US', {{timeZone: 'Asia/Shanghai', weekday: 'short', hour: '2-digit', minute: '2-digit', hour12: false}}).formatToParts(new Date());
    const get = t => parts.find(p => p.type === t).value;
    const wd = get('weekday');
    const mins = parseInt(get('hour'), 10) * 60 + parseInt(get('minute'), 10);
    const isWeekday = !['Sat', 'Sun'].includes(wd);
    const inSession = (mins >= 570 && mins < 690) || (mins >= 780 && mins < 900);
    if (isWeekday && inSession) setTimeout(() => location.reload(), 300000);
  }} catch (e) {{ /* 不自动刷新, 用户可点刷新按钮 */ }}
}})();
</script>
</body>
</html>"""

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_content)
    print(f"[INFO] 看板已生成: {os.path.abspath(output_path)}")


if __name__ == "__main__":
    try:
        market_data = fetch_market_data()
    except Exception as e:
        print(f"[ERROR] 数据拉取失败, 本次不生成看板: {e}")
        sys.exit(1)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    out_file = os.path.join(base_dir, "index.html")
    render_html(market_data, out_file)

    repo_slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    pages_url = f"https://{repo_slug.split('/')[0]}.github.io/{repo_slug.split('/')[1]}/" if "/" in repo_slug else ""
    summary = build_mobile_summary(market_data, pages_url=pages_url)
    print("\n" + summary + "\n")
    send_mobile_notification(summary)

    if os.environ.get("GITHUB_ACTIONS") != "true":
        webbrowser.open("file://" + out_file)
