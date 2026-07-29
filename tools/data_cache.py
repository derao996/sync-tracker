"""
本地 K 线数据缓存模块
- 每次拉取时自动合并到本地 JSON，减少 API 依赖
- 支持增量更新：只拉取本地缺失的时间段
- 设计为云服务器 cron 每日运行，日积月累形成完整历史库

目录结构:
  data_cache/
    BTC_USDT-5m-2026-07.json
    BTC_USDT-4h-2026-07.json
    BTC_USDT-1h-2026-07.json
    _meta.json             ← 缓存元信息（最后更新时间、覆盖区间）
"""
import os
import json
import time
from datetime import datetime, timezone, timedelta
from collections import defaultdict

CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data_cache")
CST = timezone(timedelta(hours=8))

os.makedirs(CACHE_DIR, exist_ok=True)


def _cache_path(symbol: str, interval: str, year: int, month: int) -> str:
    return os.path.join(CACHE_DIR, f"{symbol}-{interval}-{year}-{month:02d}.json")


def _meta_path() -> str:
    return os.path.join(CACHE_DIR, "_meta.json")


def _load_json(path: str) -> list:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_json(path: str, data: list):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _raw_to_dict(k) -> dict:
    """Kline dataclass → 可序列化 dict"""
    return {
        "t": k.open_time // 1000,
        "o": k.open,
        "h": k.high,
        "l": k.low,
        "c": k.close,
        "v": k.volume,
        "ct": k.close_time // 1000,
        "qv": k.quote_volume,
    }


def _dict_to_kline(d: dict, interval_sec: int, KlineClass):
    """dict → Kline dataclass"""
    return KlineClass(
        open_time=d["t"] * 1000,
        open=d["o"], high=d["h"], low=d["l"], close=d["c"],
        volume=d["v"],
        close_time=(d["t"] + interval_sec) * 1000,
        quote_volume=d.get("qv", 0),
        trades=0, taker_buy_volume=0, taker_buy_quote_volume=0,
    )


def merge_klines(symbol: str, interval: str, interval_sec: int,
                 klines: list, KlineClass) -> list:
    """
    将新拉取的 klines 与本地缓存合并，去重，返回完整时间升序列表。
    按月分文件存储。
    """
    if not klines:
        return _load_from_cache(symbol, interval, interval_sec, KlineClass)

    # 按月分组新数据
    groups: dict[tuple, list] = defaultdict(list)
    for k in klines:
        dt = datetime.fromtimestamp(k.open_time / 1000, tz=CST)
        key = (dt.year, dt.month)
        groups[key].append(k)

    for (y, m), batch in groups.items():
        path = _cache_path(symbol, interval, y, m)
        existing = _load_json(path)
        existing_map = {e["t"]: e for e in existing}

        added = 0
        for k in batch:
            raw = _raw_to_dict(k)
            if raw["t"] not in existing_map:
                existing.append(raw)
                existing_map[raw["t"]] = raw
                added += 1

        existing.sort(key=lambda x: x["t"])
        _save_json(path, existing)

        # 更新元信息
        _update_meta(symbol, interval, y, m)

    # 返回完整数据
    return _load_from_cache(symbol, interval, interval_sec, KlineClass)


def _load_from_cache(symbol: str, interval: str, interval_sec: int,
                     KlineClass, from_ts: int = None, to_ts: int = None) -> list:
    """从缓存加载指定区间 K 线"""
    result = []
    for fname in sorted(os.listdir(CACHE_DIR)):
        if not fname.startswith(f"{symbol}-{interval}-"):
            continue
        data = _load_json(os.path.join(CACHE_DIR, fname))
        for d in data:
            t = d["t"]
            if from_ts and t < from_ts:
                continue
            if to_ts and t > to_ts:
                continue
            result.append(_dict_to_kline(d, interval_sec, KlineClass))
    return result


def _update_meta(symbol: str, interval: str, year: int, month: int):
    path = _meta_path()
    meta = _load_json(path) if os.path.exists(path) else {}
    key = f"{symbol}-{interval}"
    if key not in meta:
        meta[key] = {"months": [], "last_updated": ""}
    month_str = f"{year}-{month:02d}"
    if month_str not in meta[key]["months"]:
        meta[key]["months"].append(month_str)
        meta[key]["months"].sort()
    meta[key]["last_updated"] = datetime.now(CST).isoformat()
    _save_json(path, meta)


def cache_info(symbol: str, interval: str) -> dict:
    """查看缓存状态"""
    path = _meta_path()
    if not os.path.exists(path):
        return {"cached": False, "months": []}
    meta = _load_json(path)
    key = f"{symbol}-{interval}"
    if key not in meta:
        return {"cached": False, "months": []}
    info = meta[key]
    total = 0
    for m in info["months"]:
        f = _cache_path(symbol, interval, *[int(x) for x in m.split("-")])
        total += len(_load_json(f))
    return {"cached": True, "months": info["months"],
            "total_bars": total, "last_updated": info["last_updated"]}
