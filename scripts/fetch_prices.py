#!/usr/bin/env python3
"""Fetch flight prices via SerpApi google_flights and write data/prices.json.

Security rules:
- The API key comes only from the SERPAPI_KEY environment variable
  (GitHub Actions secret). It is never printed, logged, or written to disk.
- Before any search, account usage is checked via the free Account API.
  If usage cannot be confirmed, no search is performed.
- Hard cap: stop before account usage in the current billing cycle
  would exceed HARD_CAP searches. Never auto-upgrade.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "routes.json"
DATA_PATH = ROOT / "data" / "prices.json"
TAIPEI = timezone(timedelta(hours=8))
HARD_CAP = 230
RETRY_MAX_PER_CYCLE = 12
MANUAL_MAX_PER_CYCLE = 24
ACCOUNT_URL = "https://serpapi.com/account.json"
SEARCH_URL = "https://serpapi.com/search.json"


class FetchError(Exception):
    def __init__(self, message, kind):
        super().__init__(message)
        self.kind = kind  # network | server | auth | quota | no_results | other


def now_taipei():
    return datetime.now(TAIPEI)


def http_get_json(url, params, timeout=60):
    """GET JSON. Raises FetchError with a classified kind. Never logs params."""
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"User-Agent": "flight-deal-monitor/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise FetchError("認證失敗（HTTP %s）" % e.code, "auth")
        if e.code == 429:
            raise FetchError("額度不足或被限流（HTTP 429）", "quota")
        if 500 <= e.code < 600:
            raise FetchError("伺服器錯誤（HTTP %s）" % e.code, "server")
        raise FetchError("HTTP 錯誤（%s）" % e.code, "other")
    except (urllib.error.URLError, TimeoutError, OSError):
        raise FetchError("網路錯誤", "network")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise FetchError("回應不是有效 JSON", "server")
    if isinstance(data, dict) and data.get("error"):
        msg = str(data["error"])
        low = msg.lower()
        if "api key" in low or "invalid" in low and "key" in low:
            raise FetchError("認證失敗", "auth")
        if "run out" in low or "quota" in low or "searches" in low and "left" in low:
            raise FetchError("額度不足", "quota")
        if "no results" in low or "hasn't returned" in low or "no flights" in low:
            raise FetchError("查無航班", "no_results")
        # Never echo raw API messages: they could contain request details.
        raise FetchError("API 錯誤（未分類）", "other")
    return data


def should_retry(kind):
    """Retry at most once, only for network or server errors."""
    return kind in ("network", "server")


def parse_cheapest(payload):
    """Return cheapest itinerary dict or None. Prices are whole-itinerary."""
    options = []
    for key in ("best_flights", "other_flights"):
        for item in payload.get(key) or []:
            if isinstance(item, dict) and isinstance(item.get("price"), (int, float)):
                options.append(item)
    if not options:
        return None
    best = min(options, key=lambda x: x["price"])
    legs = best.get("flights") or []
    airlines = []
    flight_numbers = []
    for leg in legs:
        a = leg.get("airline")
        if a and a not in airlines:
            airlines.append(a)
        if leg.get("flight_number"):
            flight_numbers.append(leg["flight_number"])
    first = legs[0] if legs else {}
    last = legs[-1] if legs else {}
    meta = payload.get("search_metadata") or {}
    return {
        "price": int(best["price"]),
        "airlines": airlines,
        "flight_numbers": flight_numbers,
        "stops": len(best.get("layovers") or []),
        "total_duration_min": best.get("total_duration"),
        "departure_time": (first.get("departure_airport") or {}).get("time"),
        "arrival_time": (last.get("arrival_airport") or {}).get("time"),
        "google_flights_url": meta.get("google_flights_url"),
    }


def is_expired(route, today):
    try:
        out = datetime.strptime(route["outbound_date"], "%Y-%m-%d").date()
    except (KeyError, ValueError):
        return True
    return out < today


def guard_decision(account_usage, planned_searches, hard_cap=HARD_CAP):
    """Return (allowed, reason). Usage is SerpApi account actual usage."""
    if account_usage is None:
        return False, "查不到 SerpApi 帳戶實際用量，停止本次查詢"
    if account_usage + planned_searches > hard_cap:
        return False, (
            "接近硬上限：本週期已用 %d 次，本次需 %d 次，硬上限 %d 次，停止查詢"
            % (account_usage, planned_searches, hard_cap)
        )
    return True, ""


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_data(data):
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    trigger = os.environ.get("TRIGGER", "schedule")  # schedule | manual
    config = load_json(CONFIG_PATH, {})
    routes_cfg = config.get("routes") or []
    markets = config.get("markets") or ["tw", "jp", "th"]
    currency = config.get("currency") or "TWD"
    hard_cap = int(config.get("hard_cap") or HARD_CAP)
    prev = load_json(DATA_PATH, {})
    prev_routes = {r.get("id"): r for r in (prev.get("routes") or [])}
    today = now_taipei().date()
    stamp = now_taipei().strftime("%Y-%m-%d %H:%M:%S")

    def base_data(status, message, account=None, counters=None, routes_out=None):
        return {
            "status": status,
            "message": message,
            "generated_at": stamp + " (Asia/Taipei)",
            "last_success_at": prev.get("last_success_at"),
            "currency": currency,
            "currency_rule": config.get("currency_rule", ""),
            "hard_cap": hard_cap,
            "account": account if account is not None else prev.get("account"),
            "counters": counters if counters is not None else prev.get("counters"),
            "routes": routes_out if routes_out is not None else prev.get("routes") or [],
        }

    active = [r for r in routes_cfg if not is_expired(r, today)]
    expired_ids = {r["id"] for r in routes_cfg if is_expired(r, today)}

    def merge_routes(fresh_by_id):
        out = []
        for cfg in routes_cfg:
            rid = cfg["id"]
            if rid in fresh_by_id:
                out.append(fresh_by_id[rid])
            elif rid in prev_routes:
                old = dict(prev_routes[rid])
                old.update({k: cfg[k] for k in cfg if k not in ("markets", "best_price", "best_market", "history")})
                if rid in expired_ids:
                    old["expired"] = True
                out.append(old)
            else:
                entry = dict(cfg)
                entry.update({"markets": {}, "best_price": None, "best_market": None,
                              "history": [], "expired": rid in expired_ids})
                out.append(entry)
        return out

    key = os.environ.get("SERPAPI_KEY", "").strip()
    if not key:
        save_data(base_data("waiting_for_secret",
                            "尚未設定 SERPAPI_KEY secret，未查價、未用額度。",
                            routes_out=merge_routes({})))
        print("SERPAPI_KEY not set; skipped without using quota.")
        return 0

    if not active:
        save_data(base_data("all_routes_expired",
                            "所有航線日期已過期，自動停查，未用額度。",
                            routes_out=merge_routes({})))
        print("All routes expired; skipped.")
        return 0

    # 1) Account usage first (free, does not count toward quota).
    try:
        account_raw = http_get_json(ACCOUNT_URL, {"api_key": key})
    except FetchError as e:
        save_data(base_data("account_check_failed",
                            "查不到 SerpApi 帳戶用量（%s），停止本次查詢，未查價。" % e,
                            routes_out=merge_routes({})))
        print("Account check failed; stopped before any search.")
        return 1

    usage = account_raw.get("this_month_usage")
    if not isinstance(usage, int):
        save_data(base_data("account_check_failed",
                            "SerpApi 帳戶用量欄位缺失，停止本次查詢，未查價。",
                            routes_out=merge_routes({})))
        print("Account usage missing; stopped before any search.")
        return 1

    account = {
        "this_month_usage": usage,
        "searches_per_month": account_raw.get("searches_per_month"),
        "plan_searches_left": account_raw.get("plan_searches_left"),
        "plan_renewal_date": account_raw.get("plan_renewal_date"),
        "checked_at": stamp + " (Asia/Taipei)",
        "note": "用量以 SerpApi 帳戶實際用量為準；額度依帳單週期重置，重置日見 plan_renewal_date，不是每月 1 號。",
    }
    cycle = account_raw.get("plan_renewal_date") or "unknown"
    counters = prev.get("counters") or {}
    if counters.get("cycle") != cycle:
        counters = {"cycle": cycle, "manual_searches": 0, "retry_searches": 0,
                    "scheduled_searches": 0}

    planned = len(active) * len(markets)
    allowed, reason = guard_decision(usage, planned, hard_cap)
    if not allowed:
        save_data(base_data("quota_hard_cap", reason, account=account,
                            counters=counters, routes_out=merge_routes({})))
        print("Quota guard stopped this run.")
        return 0
    if trigger == "manual" and counters["manual_searches"] + planned > MANUAL_MAX_PER_CYCLE:
        save_data(base_data("manual_quota_cap",
                            "手動查詢已達本週期分配上限（%d 次查詢），停止本次手動查詢。"
                            % MANUAL_MAX_PER_CYCLE,
                            account=account, counters=counters,
                            routes_out=merge_routes({})))
        print("Manual allocation cap reached; stopped.")
        return 0

    # 2) Searches. Each attempt counts; retry at most once for network/server.
    attempts = 0
    successes = 0
    fresh = {}
    for cfg in active:
        entry = dict(cfg)
        entry["expired"] = False
        entry["markets"] = {}
        prev_entry = prev_routes.get(cfg["id"]) or {}
        for market in markets:
            params = {
                "engine": "google_flights",
                "departure_id": cfg["from"],
                "arrival_id": cfg["to"],
                "outbound_date": cfg["outbound_date"],
                "return_date": cfg["return_date"],
                "type": 1,
                "travel_class": 1,
                "adults": 1,
                "currency": currency,
                "gl": market,
                "hl": "zh-tw",
                "api_key": key,
            }
            result = None
            error = None
            for attempt in range(2):
                if attempt == 1:
                    # Retry only within retry allocation and hard cap.
                    if counters["retry_searches"] >= RETRY_MAX_PER_CYCLE:
                        break
                    if usage + attempts + 1 > hard_cap:
                        break
                    counters["retry_searches"] += 1
                attempts += 1
                if trigger == "manual":
                    counters["manual_searches"] += 1
                else:
                    counters["scheduled_searches"] += 1
                try:
                    payload = http_get_json(SEARCH_URL, params)
                    result = parse_cheapest(payload)
                    if result is None:
                        error = "查無航班"
                    break
                except FetchError as e:
                    error = str(e)
                    if attempt == 0 and should_retry(e.kind):
                        continue
                    break
            if result:
                successes += 1
                result["currency"] = currency
                result["checked_at"] = stamp + " (Asia/Taipei)"
                entry["markets"][market] = result
            else:
                entry["markets"][market] = {"price": None, "error": error or "查無航班",
                                            "checked_at": stamp + " (Asia/Taipei)"}
        priced = {m: v["price"] for m, v in entry["markets"].items() if v.get("price")}
        if priced:
            best_market = min(priced, key=priced.get)
            entry["best_price"] = priced[best_market]
            entry["best_market"] = best_market
        else:
            entry["best_price"] = None
            entry["best_market"] = None
        history = list(prev_entry.get("history") or [])
        if entry["best_price"] is not None:
            today_s = today.isoformat()
            history = [h for h in history if h.get("date") != today_s]
            history.append({"date": today_s, "price": entry["best_price"]})
            history = history[-90:]
        entry["history"] = history
        fresh[cfg["id"]] = entry

    # 3) Re-check account usage after searches for accurate reporting.
    try:
        after = http_get_json(ACCOUNT_URL, {"api_key": key})
        if isinstance(after.get("this_month_usage"), int):
            account["this_month_usage"] = after["this_month_usage"]
            account["plan_searches_left"] = after.get("plan_searches_left")
            account["plan_renewal_date"] = after.get("plan_renewal_date")
    except FetchError:
        pass

    data = base_data(
        "ok" if successes else "search_failed",
        "查價完成：%d/%d 個市場成功，本次嘗試 %d 次查詢。" % (successes, planned, attempts)
        if successes else "本次查價全部失敗，顯示上次資料並標示過期。",
        account=account, counters=counters, routes_out=merge_routes(fresh))
    if successes:
        data["last_success_at"] = stamp + " (Asia/Taipei)"
    save_data(data)
    print("Done. successes=%d/%d attempts=%d usage=%s" %
          (successes, planned, attempts, account["this_month_usage"]))
    return 0 if successes else 1


if __name__ == "__main__":
    sys.exit(main())
