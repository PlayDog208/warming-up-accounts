#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Polymarket Merge Scanner — VWAP + Top-of-Book (with links)
"""
import os
import sys
import time
import json
from decimal import Decimal, getcontext
from dataclasses import dataclass
from typing import Dict, List, Tuple, Optional
from datetime import datetime, timezone
from urllib.error import URLError, HTTPError
from urllib.parse import urlencode
from urllib.request import (build_opener, Request, ProxyHandler,
                            HTTPSHandler)

try:
    from dotenv import load_dotenv, find_dotenv  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    def find_dotenv(filename: str = ".env", usecwd: bool = True):
        search_paths = []
        if usecwd:
            search_paths.append(os.getcwd())
        search_paths.append(os.path.dirname(__file__))
        for base in search_paths:
            candidate = os.path.join(base, filename)
            if os.path.exists(candidate):
                return candidate
        return ""

    def load_dotenv(path: str = "", override: bool = True):
        if not path or not os.path.exists(path):
            return False
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if override or key not in os.environ:
                    os.environ[key] = value
        return True

# ---------- Precision ----------
getcontext().prec = 28
DEBUG = True

# ---------- CONFIG ----------
DRY_RUN = True
LOOP_SLEEP_SEC = 12

VWAP_TARGET_SHARES   = Decimal("100")
MIN_SHARES_EACH_SIDE = Decimal("0")
VOLUME_24H_MIN_USD   = Decimal("0")
VOLUME_TOTAL_MIN_USD = Decimal("0")

TOB_MIN_SIZE = Decimal("50")
MAX_ROWS_PRINT = 60

CLOB_HOST   = "https://clob.polymarket.com"
GAMMA_HOST  = "https://gamma-api.polymarket.com"
MARKETS_URL = f"{GAMMA_HOST}/markets"
BOOK_URL    = f"{CLOB_HOST}/book"

load_dotenv(find_dotenv(filename=".env", usecwd=True), override=True)
PROXY_URL   = os.getenv("PM_PROXY_URL")
PRIVATE_KEY = os.getenv("PM_PRIVATE_KEY", "")

SESSION_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "pm-merge-bot/1.1",
    "Origin": "https://polymarket.com",
    "Referer": "https://polymarket.com/",
}

_proxy_handler = ProxyHandler({}) if not PROXY_URL else ProxyHandler({
    "http": PROXY_URL,
    "https": PROXY_URL,
})
_opener = build_opener(_proxy_handler, HTTPSHandler())


def _http_get(url: str, params: Optional[Dict[str, str]] = None, timeout: int = 15) -> Tuple[int, str, Dict[str, str]]:
    if params:
        query = urlencode(params)
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{query}"
    request = Request(url, headers=SESSION_HEADERS, method="GET")
    try:
        with _opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            body = response.read().decode("utf-8", errors="replace")
            headers = {k: v for k, v in response.headers.items()}
            return status, body, headers
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        headers = exc.headers if hasattr(exc, "headers") and exc.headers else {}
        return exc.code, body, {k: v for k, v in headers.items()}
    except URLError as exc:  # pragma: no cover - network
        if DEBUG:
            print(f"[HTTP] URL error for {url}: {exc}")
        raise


def _http_get_json(url: str, params: Optional[Dict[str, str]] = None, timeout: int = 15, retries: int = 3):
    last_exc: Optional[Exception] = None
    for attempt in range(retries):
        try:
            status, body, headers = _http_get(url, params=params, timeout=timeout)
            if DEBUG:
                print("[HTTP] GET", url, "status:", status)
                if attempt == 0:
                    print("[HTTP] Content-Type:", headers.get("Content-Type"))
                    print("[HTTP] Head:", body[:200].replace("\n", " "))
            if 200 <= status < 300:
                return json.loads(body)
            if status in {429, 500, 502, 503, 504}:
                time.sleep(0.3 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {status}: {body[:200]}")
        except (URLError, json.JSONDecodeError, RuntimeError) as exc:
            last_exc = exc
            if DEBUG:
                print(f"[HTTP] retry {attempt+1}/{retries} for {url}: {exc}")
            time.sleep(0.3 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: {last_exc}")

@dataclass
class MarketInfo:
    market_id: str
    question: str
    token_id_yes: str
    token_id_no: str
    ticker: str
    vol24h: Decimal
    vol_total: Decimal

def _to_dec(x, default="0") -> Decimal:
    try:
        if x is None:
            return Decimal(default)
        if isinstance(x, (int, float, Decimal)):
            return Decimal(str(x))
        s = str(x).replace(",", "").strip()
        return Decimal(s)
    except Exception:
        return Decimal(default)


def parse_price(value) -> Decimal:
    price = _to_dec(value)
    if price <= 0:
        return Decimal("0")
    if price > Decimal("1.5"):
        price = price / Decimal("100")
    return price.quantize(Decimal("0.0001"))


def market_url_from_slug(slug: str) -> str:
    if not slug:
        return ""
    s = slug.lstrip("/")
    if s.startswith("event/"):
        return f"https://polymarket.com/{s}"
    return f"https://polymarket.com/event/{s}"


def pick_token_id(t: dict) -> Optional[str]:
    val = (
        t.get("clob_token_id") or t.get("clobTokenId") or
        t.get("token_id") or t.get("tokenId") or
        t.get("asset_id") or t.get("assetId") or
        t.get("id")
    )
    return str(val) if val is not None else None


def _norm_label(raw: str) -> str:
    return (raw or "").strip().lower()


def resolve_token_pair(outcomes: List, token_ids: List) -> Optional[Tuple[str, str]]:
    yes = None
    no = None
    if isinstance(outcomes, list):
        for outcome in outcomes:
            if not isinstance(outcome, dict):
                continue
            label = _norm_label(outcome.get("name") or outcome.get("outcome") or outcome.get("title"))
            token = pick_token_id(outcome)
            if label in {"yes", "y", "true", "1"} and token:
                yes = token
            elif label in {"no", "n", "false", "0"} and token:
                no = token
    if yes and no:
        return str(yes), str(no)
    if isinstance(token_ids, list) and len(token_ids) >= 2:
        return str(token_ids[0]), str(token_ids[1])
    return None


def http_get_markets() -> List[Dict]:
    url = f"{MARKETS_URL}?limit=1000&active=true"
    data = _http_get_json(url, timeout=15)
    if isinstance(data, dict) and isinstance(data.get("markets"), list):
        return data["markets"]
    if isinstance(data, list):
        return data
    for k in ("data", "results", "items"):
        if isinstance(data.get(k), list):
            return data[k]
    return []


def http_get_order_book(token_id: str) -> Dict:
    for key in ("tokenId", "token_id"):
        try:
            data = _http_get_json(BOOK_URL, params={key: token_id}, timeout=12)
            if isinstance(data, dict):
                return data
        except RuntimeError as exc:
            if DEBUG:
                print(f"[DBG] order book fetch failed for {token_id} with {key}: {exc}")
        except URLError as exc:
            if DEBUG:
                print(f"[DBG] order book URL error for {token_id} with {key}: {exc}")
            break
    return {"bids": [], "asks": []}


def vwap_from_side(levels: List[Dict], want_shares: Decimal) -> Tuple[Decimal, Decimal]:
    if not levels or want_shares <= 0:
        return Decimal("0"), Decimal("0")
    remain = want_shares
    notional = Decimal("0")
    filled = Decimal("0")
    for lvl in levels:
        p = parse_price(lvl.get("price"))
        s = _to_dec(lvl.get("size"))
        if p <= 0 or s <= 0:
            continue
        take = s if s <= remain else remain
        notional += p * take
        filled += take
        remain -= take
        if remain <= 0:
            break
    if filled == 0:
        return Decimal("0"), Decimal("0")
    return (notional / filled).quantize(Decimal("0.0001")), filled


def pass_volume_filters(m: MarketInfo) -> bool:
    if m.vol24h < VOLUME_24H_MIN_USD:
        return False
    if m.vol_total < VOLUME_TOTAL_MIN_USD:
        return False
    return True


def list_binary_markets() -> List[MarketInfo]:
    raw = http_get_markets()
    out: List[MarketInfo] = []
    for m in raw:
        if not isinstance(m, dict):
            continue
        if m.get("archived") is True:
            continue
        if m.get("enableOrderBook") is False:
            continue
        if m.get("closed") is True or m.get("resolved") is True or m.get("isResolved") is True:
            continue
        end_raw = (
            m.get("endDate")
            or m.get("end_date")
            or m.get("endTime")
            or m.get("expiryDate")
        )
        if end_raw:
            try:
                end_str = str(end_raw).replace("Z", "+00:00")
                end_dt = datetime.fromisoformat(end_str)
                if end_dt.tzinfo is None:
                    end_dt = end_dt.replace(tzinfo=timezone.utc)
                if end_dt < datetime.now(timezone.utc):
                    continue
            except Exception:
                pass

        slug = m.get("slug") or m.get("ticker") or m.get("question") or m.get("title") or ""

        outcomes_raw = m.get("outcomes") or m.get("tokens") or []
        if isinstance(outcomes_raw, str):
            try:
                outcomes = json.loads(outcomes_raw)
            except Exception:
                outcomes = []
        else:
            outcomes = outcomes_raw

        is_binary = isinstance(outcomes, list) and len(outcomes) == 2
        if not is_binary:
            continue

        ids_raw = m.get("clobTokenIds") or m.get("clob_token_ids") or "[]"
        if isinstance(ids_raw, str):
            try:
                token_ids = json.loads(ids_raw)
            except Exception:
                token_ids = []
        elif isinstance(ids_raw, list):
            token_ids = ids_raw
        else:
            token_ids = []

        if (not token_ids) and isinstance(outcomes, list):
            tmp_ids = []
            for t in outcomes:
                if isinstance(t, dict):
                    cid = pick_token_id(t)
                    if cid:
                        tmp_ids.append(str(cid))
            if tmp_ids:
                token_ids = tmp_ids

        resolved = resolve_token_pair(outcomes, token_ids)
        if not resolved:
            continue
        tid_yes, tid_no = resolved

        vol24 = _to_dec(
            m.get("volume24hrClob")
            or m.get("volume24hr")
            or m.get("volume24h")
            or m.get("dayVolume")
            or m.get("day_volume")
        )
        volt = _to_dec(
            m.get("volumeClob")
            or m.get("volume")
            or m.get("volumeTotal")
            or m.get("volume_total")
            or m.get("totalVolume")
        )

        out.append(MarketInfo(
            market_id=str(m.get("id") or m.get("market_id") or ""),
            question=str(m.get("question") or m.get("title") or m.get("name") or ""),
            token_id_yes=tid_yes,
            token_id_no=tid_no,
            ticker=str(slug),
            vol24h=vol24,
            vol_total=volt,
        ))

    return out


def scan_once(markets: List[MarketInfo]) -> List[Tuple[MarketInfo, Decimal, Decimal, Decimal, Decimal, str, str]]:
    opps = []
    for m in markets:
        if not pass_volume_filters(m):
            continue

        by = http_get_order_book(m.token_id_yes)
        bn = http_get_order_book(m.token_id_no)

        bids_y = by.get("bids", []) or []
        bids_n = bn.get("bids", []) or []
        asks_y = by.get("asks", []) or []
        asks_n = bn.get("asks", []) or []
        url = market_url_from_slug(m.ticker or m.question)

        ay_b, fy_b = vwap_from_side(bids_y, VWAP_TARGET_SHARES)
        an_b, fn_b = vwap_from_side(bids_n, VWAP_TARGET_SHARES)
        if ay_b > 0 and an_b > 0:
            s_b = (ay_b + an_b).quantize(Decimal("0.0001"))
            if s_b < Decimal("1.0") and min(fy_b, fn_b) >= MIN_SHARES_EACH_SIDE:
                opps.append((m, ay_b, an_b, s_b, min(fy_b, fn_b), url, "VWAP-BID"))

        ay_a, fy_a = vwap_from_side(asks_y, VWAP_TARGET_SHARES)
        an_a, fn_a = vwap_from_side(asks_n, VWAP_TARGET_SHARES)
        if ay_a > 0 and an_a > 0:
            s_a = (ay_a + an_a).quantize(Decimal("0.0001"))
            if s_a < Decimal("1.0") and min(fy_a, fn_a) >= MIN_SHARES_EACH_SIDE:
                opps.append((m, ay_a, an_a, s_a, min(fy_a, fn_a), url, "VWAP-ASK"))

        if bids_y and bids_n:
            best_y = parse_price(bids_y[0].get("price"))
            best_n = parse_price(bids_n[0].get("price"))
            size_y = _to_dec(bids_y[0].get("size"))
            size_n = _to_dec(bids_n[0].get("size"))
            if best_y > 0 and best_n > 0:
                s2 = (best_y + best_n)
                if s2 < Decimal("1.0") and min(size_y, size_n) >= TOB_MIN_SIZE:
                    opps.append((m, best_y, best_n, s2.quantize(Decimal("0.0001")),
                                 min(size_y, size_n), url, "TOB-BID"))

        if asks_y and asks_n:
            best_y = parse_price(asks_y[0].get("price"))
            best_n = parse_price(asks_n[0].get("price"))
            size_y = _to_dec(asks_y[0].get("size"))
            size_n = _to_dec(asks_n[0].get("size"))
            if best_y > 0 and best_n > 0:
                s2 = (best_y + best_n)
                if s2 < Decimal("1.0") and min(size_y, size_n) >= TOB_MIN_SIZE:
                    opps.append((m, best_y, best_n, s2.quantize(Decimal("0.0001")),
                                 min(size_y, size_n), url, "TOB-ASK"))

    opps.sort(key=lambda x: (x[3], -x[4]))
    return opps


def print_opportunities(opps):
    if not opps:
        print("No BID/ASK merge opportunities right now under current filters.")
        return
    print("\n=== Merge Opportunities (sum < 1.0) ===")
    print(f"{'Mode':8} | {'SUM':>7} | {'YES':>8} | {'NO':>8} | {'Size':>8} | Market link")
    print("-"*130)
    for (_m, py, pn, s, liq, url, mode) in opps[:MAX_ROWS_PRINT]:
        name = (_m.ticker or _m.question)[:70]
        print(f"{mode:8} | {str(s):>7} | {str(py):>8} | {str(pn):>8} | {str(liq):>8} | {name} -> {url}")
    print("-"*130)
    print(f"Total opportunities: {len(opps)}\n")


def shares_calculator():
    print("\n=== Shares Calculator (Equal-merge) ===")
    p_yes_raw = input("Enter YES price (in $ or ¢): ").strip().replace(",", ".")
    p_no_raw  = input("Enter  NO price (in $ or ¢): ").strip().replace(",", ".")
    budget_raw = input("Enter total budget in $:     ").strip().replace(",", ".")

    def norm_price(x: str) -> Decimal:
        d = Decimal(x)
        if d >= 1 and d <= 100:
            d = d / Decimal("100")
        return d.quantize(Decimal("0.0001"))

    p_yes = norm_price(p_yes_raw)
    p_no  = norm_price(p_no_raw)
    budget = Decimal(budget_raw).quantize(Decimal("0.01"))

    per_set = (p_yes + p_no).quantize(Decimal("0.0001"))
    if per_set <= 0:
        print("Invalid prices.")
        return

    shares_each = (budget / per_set).quantize(Decimal("0.0001"))
    payout = shares_each
    profit = (payout - budget).quantize(Decimal("0.01"))
    roi = (profit / budget * 100).quantize(Decimal("0.01")) if budget > 0 else Decimal("0")

    print("\n--- Result ---")
    print(f"YES price: {p_yes}  | NO price: {p_no}")
    print(f"Per complete set cost: {per_set} $")
    print(f"Buy shares: YES = {shares_each},  NO = {shares_each}")
    print(f"Budget: {budget} $  | Payout (either outcome): {payout} $")
    print(f"Profit: {profit} $  | ROI: {roi} %")
    print("----------------\n")


def main():
    if "--calc" in sys.argv:
        shares_calculator()
        return

    once = ("--once" in sys.argv)

    try:
        markets = list_binary_markets()
    except Exception as exc:
        print("Failed to load markets:", exc)
        return

    print(f"Loaded {len(markets)} binary markets. Volume filters: 24h>={VOLUME_24H_MIN_USD}, total>={VOLUME_TOTAL_MIN_USD}.")
    print(f"Looking for BID-merge windows where VWAP_bid_yes + VWAP_bid_no < 1.0 and both sides have ≥ {MIN_SHARES_EACH_SIDE} shares.\n")

    while True:
        try:
            opps = scan_once(markets)
            print_opportunities(opps)
            if once:
                break
            time.sleep(LOOP_SLEEP_SEC)
        except KeyboardInterrupt:
            print("Stopped by user.")
            break
        except Exception as exc:
            print("Loop error:", repr(exc))
            time.sleep(5)


if __name__ == "__main__":
    print("Loaded proxy URL:", PROXY_URL or "<none>")
    print("Loaded private key:", "✅ set" if PRIVATE_KEY else "❌ not set")
    main()
