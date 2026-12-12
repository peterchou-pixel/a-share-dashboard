import os
import re
import sys
import time
import json
import webbrowser
import requests
import pandas as pd
import akshare as ak
from datetime import date, datetime, timedelta


CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")
CACHE_PATH = os.path.join(CACHE_DIR, "market_history.json")
CACHE_DAYS_INDEX = 260
CACHE_DAYS_INDUSTRY = 260
CACHE_DAYS_ETF = 30

INDEX_COLS = ["date", "open", "high", "low", "close", "volume", "amount"]
INDUSTRY_COLS = ["date", "close", "amount", "turnover"]
ETF_COLS = ["date", "close", "amount"]

CN_TO_EN = {
    "日期": "date", "开盘": "open", "收盘": "close", "最高": "high",
    "最低": "low", "成交量": "volume", "成交额": "amount", "换手率": "turnover",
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
    """行业日线: 东财增量(带重试) -> 缓存。返回 (DataFrame, stale)。"""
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
                (ak.stock_board_industry_hist_em, {"symbol": name, "period": "日k", "start_date": sd, "end_date": ed, "adjust": ""}),
            ], INDUSTRY_COLS, f"行业 {name} 增量") if r["date"] > rows[-1]["date"]]
            if new_rows:
                rows = sorted(rows + new_rows, key=lambda r: r["date"])[-CACHE_DAYS_INDUSTRY:]
        stale = rows[-1]["date"] < ref
        entry["rows"] = rows[-CACHE_DAYS_INDUSTRY:]
        df = rows_to_df(entry["rows"], INDUSTRY_COLS)
        df = df.rename(columns={"date": "日期", "amount": "成交额", "turnover": "换手率"})
        df["date"] = df["日期"]
        return df, stale
    start = (today - timedelta(days=400)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    rows = _try_sources([
        (ak.stock_board_industry_hist_em, {"symbol": name, "period": "日k", "start_date": start, "end_date": end, "adjust": ""}),
    ], INDUSTRY_COLS, f"行业 {name} 全量")
    rows = rows[-CACHE_DAYS_INDUSTRY:]
    if len(rows) >= 20:
        entry["rows"] = rows
        df = rows_to_df(rows, INDUSTRY_COLS)
        df = df.rename(columns={"date": "日期", "amount": "成交额", "turnover": "换手率"})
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
    all_etf_codes = ["510300", "159338", "588000", "512100", "159915", "510500", "510050", "588190"]
    snapshot = fetch_sina_snapshot(all_index_codes + [_etf_full_code(s) for s in all_etf_codes])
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

    print("[INFO] 正在拉取行业板块数据...")
    industry_rows = []
    try:
        ind_spot = fetch_with_retry(ak.stock_board_industry_name_em)
        spot_map = {row["板块名称"]: row for _, row in ind_spot.iterrows()}
        industry_names = list(spot_map.keys())
        print(f"[INFO] 行业现货列表共 {len(industry_names)} 个板块")
    except Exception as e:
        print(f"[WARN] 行业现货列表拉取失败, 使用缓存中的行业名单: {e}")
        spot_map = {}
        industry_names = sorted({k.split(":", 1)[1] for k in cache["series"] if k.startswith("industry:")})
    for b_name in industry_names:
        try:
            row = spot_map.get(b_name)
            hist, ind_stale = get_industry_df(b_name, cache, latest_date)
            if hist is None or len(hist) < 20:
                continue
            hist = hist.tail(250).copy()
            hist["date"] = pd.to_datetime(hist["日期"]).dt.strftime("%Y-%m-%d")
            m = pd.merge(hist, market[["date", "total_amount"]], on="date")
            if len(m) < 20:
                continue
            m["amt_ratio"] = m["成交额"] / m["total_amount"] * 100
            amt_ratio_now = round(float(m["amt_ratio"].iloc[-1]), 2)
            amt_rank = calc_percentile(m["amt_ratio"], 250)
            amt_rank_prev = calc_percentile(m["amt_ratio"].iloc[:-1], 250)
            turn_rank = calc_percentile(m["换手率"], 250)
            turn_rank_prev = calc_percentile(m["换手率"].iloc[:-1], 250)
            crowding = round(0.6 * amt_rank + 0.4 * turn_rank, 1)
            crowding_prev = round(0.6 * amt_rank_prev + 0.4 * turn_rank_prev, 1)
            crowding_diff = round(crowding - crowding_prev, 1)
            level_text, level_cls = get_crowding_level(crowding)
            if row is not None:
                pct_chg = round(float(row["涨跌幅"]), 2)
                turnover = round(float(row["换手率"]), 2)
            else:
                pct_chg = round((float(m["close"].iloc[-1]) / float(m["close"].iloc[-2]) - 1) * 100, 2)
                turnover = round(float(m["换手率"].iloc[-1]), 2)
            signals = []
            if crowding >= 85:
                signals.append("拥挤过热")
            if crowding_diff >= 10:
                signals.append("快速升温")
            if crowding <= 20:
                signals.append("极度冷清")
            if ind_stale:
                signals.append("缓存兜底")
            industry_rows.append({
                "name": b_name,
                "category": "行业板块",
                "amt_yi": round(float(m["成交额"].iloc[-1]) / 1e8, 1),
                "crowding": crowding,
                "crowding_diff": crowding_diff,
                "level": level_text,
                "level_cls": level_cls,
                "close": round(float(m["close"].iloc[-1]), 2) if "close" in m.columns else 0.0,
                "pct_chg": pct_chg,
                "turnover": turnover,
                "amt_ratio": amt_ratio_now,
                "amt_rank": amt_rank,
                "rank_diff": round(amt_rank - amt_rank_prev, 1),
                "turn_rank": turn_rank,
                "signals": signals,
                "top_stock": row["领涨股票"] if row is not None and "领涨股票" in row else "-",
            })
        except Exception as e:
            print(f"[WARN] 行业 {b_name} 跳过: {e}")
            continue
        finally:
            time.sleep(0.5)
    industry_rows = sorted(industry_rows, key=lambda x: x["crowding"], reverse=True)

    print("[INFO] 正在拉取宽基ETF资金趋势...")
    etf_cards = []
    etf_targets = [
        ("沪深300ETF", "510300"),
        ("中证A500ETF", "159338"),
        ("科创50ETF", "588000"),
        ("中证1000ETF", "512100"),
        ("创业板ETF", "159915"),
        ("中证500ETF", "510500"),
        ("上证50ETF", "510050"),
        ("科创100ETF", "588190"),
    ]
    for etf_name, symbol in etf_targets:
        try:
            ehist, etf_stale = get_etf_df(symbol, cache, snapshot, latest_date)
            if ehist is None or len(ehist) < 2:
                continue
            ehist = ehist.tail(15)
            closes = ehist["收盘"].tolist()
            vols = ehist["成交额"].tolist()
            flows = [round((closes[i] / closes[i - 1] - 1) * 100 * vols[i] / 1e8, 2) for i in range(1, len(closes))]
            total_flow = round(sum(flows), 2)
            avg_flow = round(sum(flows) / len(flows), 2) if flows else 0.0
            pct_chg_5d = round((closes[-1] / closes[-5] - 1) * 100, 2) if len(closes) >= 5 else 0.0
            pct_chg_1d = round((closes[-1] / closes[-2] - 1) * 100, 2)
            amt_1d = round(vols[-1] / 1e8, 1)
            etf_cards.append({
                "name": etf_name,
                "code": symbol,
                "close": round(float(closes[-1]), 3),
                "pct_chg": pct_chg_1d,
                "pct_chg_5d": pct_chg_5d,
                "amt": amt_1d,
                "flow": total_flow,
                "avg_flow": avg_flow,
                "today": round(flows[-1], 2) if flows else 0.0,
                "sum5": round(sum(flows[-5:]), 2) if flows else 0.0,
                "spark": [round(float(c), 3) for c in closes],
                "sparkline": [round(float(c), 3) for c in closes],
                "stale": etf_stale,
            })
        except Exception as e:
            print(f"[WARN] ETF {etf_name} 跳过: {e}")
            continue

    save_cache(cache)
    return {
        "date": latest_date,
        "total_amount": total_amt_latest,
        "total_amt_yi": round(total_amt_latest / 1e8, 1),
        "style": {
            "value_100": val_100,
            "growth_100": grw_100,
            "subs": style_subs,
            "verdict": style_verdict(val_100, grw_100),
        },
        "broad_indices": broad_indices,
        "industries": industry_rows,
        "etfs": etf_cards,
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


def render_html(data: dict, output_path: str = "index.html"):
    ind_list = data["industries"]
    top_amt = sorted(ind_list, key=lambda x: x["amt_ratio"], reverse=True)[:3]
    top_high = sorted(ind_list, key=lambda x: x["amt_rank"], reverse=True)[:3]
    top_low = sorted(ind_list, key=lambda x: x["amt_rank"])[:3]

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
</style>
</head>
<body>
<div class="container">
<div class="header">
<h1>A股每日拥挤度、风格对照与资金看板</h1>
<div class="meta">数据截止：{data['date']} 收盘 ｜ 两市成交额：{data['total_amt_yi']} 亿 ｜ 公式：60% 占比分位 + 40% 活跃度分位</div>
</div>
<div class="section-title">一、风格指数参照（国证价值100 vs 国证成长100）</div>
<div class="grid-2" id="style-section"></div>
<div class="section-title">二、核心榜单（行业资金扎堆与分位极值）</div>
<div class="grid-3">
<div class="card">
<h3>成交额占比最高 TOP3（视角 A · 资金扎堆）</h3>
{''.join(f'<div class="rank-row"><span>{r["name"]}</span><b>{r["amt_ratio"]}%</b></div>' for r in top_amt) or '<div class="sub-text">行业数据暂不可用（东财限流，恢复后自动补全）</div>'}
</div>
<div class="card">
<h3>近一年分位数最高 TOP3（视角 B · 拥挤过热）</h3>
{''.join(f'<div class="rank-row"><span>{r["name"]}</span><b>{r["amt_rank"]}%</b></div>' for r in top_high) or '<div class="sub-text">行业数据暂不可用（东财限流，恢复后自动补全）</div>'}
</div>
<div class="card">
<h3>近一年分位数最低 TOP3（视角 C · 冰点潜伏）</h3>
{''.join(f'<div class="rank-row"><span>{r["name"]}</span><b>{r["amt_rank"]}%</b></div>' for r in top_low) or '<div class="sub-text">行业数据暂不可用（东财限流，恢复后自动补全）</div>'}
</div>
</div>
<div class="section-title">三、核心宽基 ETF 资金动向（近 10 日趋势）</div>
<div class="grid-4" id="etf-grid"></div>
<div class="section-title">四、全量明细（点击表头全局排序）</div>
<div class="toolbar">
<input class="search" id="searchInput" placeholder="搜索指数或行业名称..." oninput="filterTable()">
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
</div>
<script>
const RAW_DATA = {json.dumps(data, ensure_ascii=False)};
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
function renderETFs() {{
  const grid = document.getElementById('etf-grid');
  (RAW_DATA.etfs || []).forEach(item => {{
    const cls = (item.today ?? 0) >= 0 ? 'pos' : 'neg';
    const sign = (item.today ?? 0) >= 0 ? '+' : '';
    const pts = item.sparkline || [];
    const min = pts.length ? Math.min(...pts) : 0;
    const max = pts.length ? Math.max(...pts) : 1;
    const range = (max - min) || 1;
    const poly = pts.length > 1
      ? pts.map((v, i) => `${{(i/(pts.length-1))*120}},${{28 - ((v-min)/range)*24}}`).join(' ')
      : '0,14 120,14';
    const stroke = (item.today ?? 0) >= 0 ? '#d92d20' : '#079455';
    grid.innerHTML += `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <b>${{item.name}}</b>
          <span class="sub-text">5日 ${{(item.sum5 ?? 0) >= 0 ? '+' : ''}}${{item.sum5 ?? 0}}亿</span>
        </div>
        <div class="etf-val ${{cls}}">${{sign}}${{item.today ?? 0}} <span style="font-size:12px;font-weight:400;">亿</span></div>
        <svg width="100%" height="32" viewBox="0 0 120 32" preserveAspectRatio="none">
          <polyline fill="none" stroke="${{stroke}}" stroke-width="2" points="${{poly}}" />
        </svg>
      </div>`;
  }});
}}
function renderRows(rows) {{
  const tbody = document.getElementById('tableBody');
  tbody.innerHTML = '';
  rows.forEach(r => {{
    const barColor = r.crowding >= 70 ? '#cf1322' : (r.crowding >= 40 ? '#d48806' : '#389e0d');
    const diffCls = r.crowding_diff >= 0 ? 'pos' : 'neg';
    const chgCls = r.pct_chg >= 0 ? 'pos' : 'neg';
    const rDiffCls = r.rank_diff >= 0 ? 'pos' : 'neg';
    const sigHtml = (r.signals || []).map(s => `<span class="sig-pill">${{s}}</span>`).join('');
    tbody.innerHTML += `
      <tr>
        <td><b>${{r.name}}</b></td>
        <td><span class="badge tag-neutral">${{r.category}}</span></td>
        <td>
          <div class="bar-box">
            <div class="mini-bar"><div class="mini-fill" style="width:${{r.crowding}}%;background:${{barColor}}"></div></div>
            <b style="color:${{barColor}}">${{r.crowding.toFixed(1)}}</b>
          </div>
        </td>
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
  }});
}}
let allRows = [...(RAW_DATA.broad_indices || []), ...(RAW_DATA.industries || [])];
let sortAsc = false;
function filterTable() {{
  const q = document.getElementById('searchInput').value.trim().toLowerCase();
  const filtered = allRows.filter(r => r.name.toLowerCase().includes(q) || r.category.toLowerCase().includes(q));
  renderRows(filtered);
}}
function sortTable(colIdx) {{
  const keys = ['name', 'category', 'crowding', 'crowding_diff', 'level', 'pct_chg', 'amt_yi', 'amt_ratio', 'amt_rank', 'rank_diff', 'turn_rank'];
  const key = keys[colIdx];
  sortAsc = !sortAsc;
  allRows.sort((a, b) => {{
    if (typeof a[key] === 'string') return sortAsc ? a[key].localeCompare(b[key]) : b[key].localeCompare(a[key]);
    return sortAsc ? a[key] - b[key] : b[key] - a[key];
  }});
  filterTable();
}}
renderStyleSection();
renderETFs();
renderRows(allRows);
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
