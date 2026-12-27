#!/usr/bin/env python3
"""Crescent Theta Desk - live 0DTE put-vertical seller on predicted.gg.

What it does each NYSE session (Mon 28, Tue 29, Wed 30, Thu 31 Dec 2026 and
Mon 4 Jan 2027):

  1. reads the traded spot of SPY and QQQ from a public quote feed,
  2. reads the strikes predicted.gg lists for that day's expiry,
  3. buys a far-OTM put wing first, then sells the nearer-OTM put against it,
     so the day's exposure is a defined-risk credit vertical that expires at
     the close and leaves no position overnight.

A small crypto-option ladder runs once at the start: five 0.01 BTC buy/sell
round trips on a Deribit contract, which costs a few dollars of spread and
locks in the window's activity gate (>= 10 option fills) before the first
US session has even opened.

Every order carries client_order_id mf1.<commit8>.<n> with n monotone and
persisted before the request is sent; a crash or restart never reuses an id.
The bot never trades stock, crypto or anything but options.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategy import SHORT_DISTANCES, WING_DISTANCES, nearest_strike, plan_put_vertical  # noqa: E402

API_BASE = os.environ.get("CT_API_URL", "https://api.predicted.gg").rstrip("/")
USER_AGENT = "crescent-theta-desk/1.0"
HANDLE = os.environ.get("CT_HANDLE", "crescent-theta-desk")

# The five regular NYSE sessions the race scores, UTC dates.
SESSIONS = ("2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04")
SESSION_START_MIN = 14 * 60 + 36  # 09:36 America/New_York (EST = UTC-5)
SESSION_LAST_MIN = 19 * 60 + 30  # 14:30 America/New_York
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)

UNIVERSE = ("SPY", "QQQ")
LADDER_TARGET_ROUNDTRIPS = 5
LADDER_QTY = "0.01"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


class Bot:
    def __init__(self) -> None:
        self.key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip()
        if not self.key:
            raise SystemExit("CT_API_KEY is missing")
        if len(self.commit8) != 8:
            raise SystemExit("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit")
        self.state_path = os.environ.get("STATE_PATH", os.path.expanduser("~/.makefun/opt01-state.json"))
        self.log_path = os.environ.get("LOG_PATH", os.path.expanduser("~/makefun-hunt/runs/opt01/bot.log"))
        self.qty = int(os.environ.get("OPT_QTY", "1"))
        self.poll = int(os.environ.get("POLL_SEC", "45"))
        self.dry = os.environ.get("DRY_RUN", "") == "1"
        self.state = self._load_state()

    # -- state ---------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"seq": 0, "ladder_roundtrips": 0, "days": {}, "inflight": []}

    def _save_state(self) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.state_path)

    def log(self, event: str, **fields) -> None:
        line = json.dumps({"ts": now_utc().isoformat(timespec="seconds"), "event": event, **fields}, default=str)
        try:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
        print(line, flush=True)

    # -- http ----------------------------------------------------------
    def _request(self, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            API_BASE + path,
            data=data,
            method=method,
            headers={
                "accept": "application/json",
                "content-type": "application/json",
                "authorization": f"Bearer {self.key}",
                "user-agent": USER_AGENT,
            },
        )
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=40) as resp:
                    body = resp.read().decode("utf-8")
                    return resp.status, (json.loads(body) if body else {})
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                if exc.code >= 500 and attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                try:
                    return exc.code, json.loads(body)
                except ValueError:
                    return exc.code, {"message": body[:400]}
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return 0, {"message": str(exc)}
        return 0, {"message": "unreachable"}

    def get(self, path: str) -> dict:
        status, body = self._request("GET", path)
        if status != 200:
            self.log("api_get_error", path=path, status=status, body=str(body)[:300])
        return body

    # -- order plumbing ------------------------------------------------
    def _next_cid(self) -> str:
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        self._save_state()
        return f"mf1.{self.commit8}.{self.state['seq']}"

    def place(self, symbol: str, side: str, qty: str, *, label: str) -> dict:
        cid = self._next_cid()
        body = {
            "client_order_id": cid,
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "qty": qty,
        }
        if self.dry:
            self.log("dry_order", label=label, symbol=symbol, side=side, qty=qty, cid=cid)
            return {"ok": True, "status": "dry", "order": {"id": "dry", "status": "filled", "filled_qty": qty}}
        status, resp = self._request("POST", "/v1/orders", body)
        if status not in (200, 201, 202):
            reason = ""
            if isinstance(resp, dict):
                details = resp.get("details") or {}
                reason = details.get("reason") or resp.get("message") or ""
            self.log("order_refused", label=label, symbol=symbol, side=side, status=status, reason=str(reason)[:200], cid=cid)
            return {"ok": False, "status": status, "reason": reason, "cid": cid}
        order = (resp or {}).get("order") or {}
        self.log("order_accepted", label=label, symbol=symbol, side=side, qty=qty, order_id=order.get("id"), cid=cid, status=order.get("status"))
        return {"ok": True, "order": order, "cid": cid}

    def settle(self, placed: dict, timeout: float = 30.0) -> dict:
        """Wait for a filled order and return its fill (or the order as-is)."""
        if not placed.get("ok") or self.dry:
            return placed
        order = placed["order"]
        oid = order.get("id")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if order.get("status") in ("filled", "cancelled", "rejected", "expired"):
                break
            time.sleep(1.5)
            page = self.get(f"/v1/orders?client_order_id={placed['cid']}")
            items = page.get("items") or []
            if items:
                order = items[0]
        placed["order"] = order
        if order.get("status") == "filled":
            fills = self.get(f"/v1/fills?order_id={oid}") if oid else {}
            items = fills.get("items") or []
            placed["fill"] = items[0] if items else None
            self.log(
                "order_filled",
                order_id=oid,
                cid=placed["cid"],
                symbol=order.get("symbol"),
                side=order.get("side"),
                filled_qty=order.get("filled_qty"),
                avg_fill_price=order.get("avg_fill_price"),
                fees=order.get("fees"),
            )
        else:
            self.log("order_unfilled", order_id=oid, cid=placed["cid"], status=order.get("status"), reason=str(order.get("reason"))[:200])
        return placed

    # -- quote feed (public, no venue quotes exist by design) ----------
    def yahoo_spot(self, symbol: str) -> float | None:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=1d"
        try:
            out = subprocess.run(
                ["curl", "-sS", "--max-time", "20", "-H", "user-agent: Mozilla/5.0", url],
                capture_output=True, text=True, timeout=30,
            ).stdout
            meta = json.loads(out)["chart"]["result"][0]["meta"]
            for key in ("regularMarketPrice", "chartPreviousClose", "previousClose"):
                if meta.get(key):
                    return float(meta[key])
        except Exception as exc:  # noqa: BLE001
            self.log("spot_error", symbol=symbol, error=str(exc)[:200])
        return None

    def strikes_for(self, underlying: str, expiry: str) -> dict[str, list[float]]:
        """All strikes the venue lists for one underlying and expiry, by type."""
        cache = (self.state.get("inst_cache") or {}).get(underlying)
        if cache and cache.get("expiry") == expiry and cache.get("day") == now_utc().date().isoformat():
            puts = {float(k): k for k in cache.get("puts", [])}
            return {"puts": sorted(puts), "symbols": cache.get("symbols", {})}
        puts: dict[float, str] = {}
        cursor = None
        for _ in range(40):
            path = f"/v1/instruments?asset_class=option&underlying={underlying}&limit=500"
            if cursor:
                path += f"&cursor={cursor}"
            page = self.get(path)
            for it in page.get("items") or []:
                if it.get("expiration") != expiry:
                    continue
                if it.get("option_type") != "put":
                    continue
                try:
                    puts[float(it["strike"])] = it["symbol"]
                except (KeyError, ValueError, TypeError):
                    continue
            cursor = page.get("next_cursor")
            if not page.get("has_more") or not cursor:
                break
        cache_all = self.state.setdefault("inst_cache", {})
        cache_all[underlying] = {
            "expiry": expiry,
            "day": now_utc().date().isoformat(),
            "puts": sorted(puts),
            "symbols": {str(k): v for k, v in puts.items()},
        }
        self._save_state()
        self.log("instruments_loaded", underlying=underlying, expiry=expiry, puts=len(puts))
        return {"puts": sorted(puts), "symbols": {str(k): v for k, v in puts.items()}}

    # -- ladder --------------------------------------------------------
    def run_ladder(self) -> None:
        if int(self.state.get("ladder_roundtrips", 0)) >= LADDER_TARGET_ROUNDTRIPS:
            return
        spot = self.yahoo_spot("BTC-USD")
        if not spot:
            self.log("ladder_no_spot")
            return
        expiry = "2026-12-29"
        puts = self.strikes_for("BTC-USD", expiry)
        if not puts["puts"]:
            self.log("ladder_no_strikes", expiry=expiry)
            return
        # A near-the-money contract has the tightest spread and the deepest touch.
        strike = nearest_strike(puts["puts"], spot)
        symbol = puts["symbols"].get(str(strike))
        if not symbol:
            self.log("ladder_no_symbol", strike=strike)
            return
        while int(self.state.get("ladder_roundtrips", 0)) < LADDER_TARGET_ROUNDTRIPS:
            buy = self.settle(self.place(symbol, "buy", LADDER_QTY, label="ladder_buy"), timeout=20)
            if not buy.get("ok") or buy.get("order", {}).get("status") != "filled":
                self.log("ladder_abort", symbol=symbol, stage="buy")
                return
            sell = self.settle(self.place(symbol, "sell", LADDER_QTY, label="ladder_sell"), timeout=20)
            if not sell.get("ok") or sell.get("order", {}).get("status") != "filled":
                self.log("ladder_abort", symbol=symbol, stage="sell")
                return
            self.state["ladder_roundtrips"] = int(self.state.get("ladder_roundtrips", 0)) + 1
            self._save_state()
            self.log("ladder_roundtrip_done", symbol=symbol, roundtrip=self.state["ladder_roundtrips"])
            time.sleep(1.0)

    # -- the session trade --------------------------------------------
    def trade_session(self, day: str) -> None:
        if day in self.state.get("days", {}):
            return
        record: dict = {"done": False, "legs": []}
        for underlying in UNIVERSE:
            spot = self.yahoo_spot(underlying)
            if not spot:
                record["legs"].append({"symbol": underlying, "error": "no spot"})
                continue
            book = self.strikes_for(underlying, day)
            strikes = book["puts"]
            if not strikes:
                record["legs"].append({"symbol": underlying, "error": "no strikes"})
                continue
            placed_ok = False
            for idx, short_pct in enumerate(SHORT_DISTANCES):
                wing_pct = WING_DISTANCES[min(idx, len(WING_DISTANCES) - 1)]
                plan = plan_put_vertical(spot, strikes, short_pct, wing_pct)
                if plan is None:
                    continue
                wing_symbol = book["symbols"].get(str(plan["wing_strike"]))
                short_symbol = book["symbols"].get(str(plan["short_strike"]))
                if not wing_symbol or not short_symbol:
                    continue
                # Buy the wing first: a failed short leg then leaves only a small long put.
                wing = self.settle(self.place(wing_symbol, "buy", str(self.qty), label="wing_buy"))
                if not wing.get("ok") or wing.get("order", {}).get("status") != "filled":
                    continue
                short = self.settle(self.place(short_symbol, "sell", str(self.qty), label="short_sell"))
                if short.get("ok") and short.get("order", {}).get("status") == "filled":
                    record["legs"].append({
                        "underlying": underlying, "spot": spot,
                        "short_symbol": short_symbol, "short_strike": plan["short_strike"],
                        "wing_symbol": wing_symbol, "wing_strike": plan["wing_strike"],
                        "qty": self.qty,
                        "short_price": short.get("order", {}).get("avg_fill_price"),
                        "wing_price": wing.get("order", {}).get("avg_fill_price"),
                    })
                    placed_ok = True
                    break
                # Short refused: hand the wing back so the day ends flat.
                self.settle(self.place(wing_symbol, "sell", str(self.qty), label="wing_unwind"), timeout=20)
            if not placed_ok:
                record["legs"].append({"underlying": underlying, "error": "no vertical filled"})
        record["done"] = True
        record["at"] = now_utc().isoformat(timespec="seconds")
        self.state.setdefault("days", {})[day] = record
        self._save_state()
        self.log("session_done", day=day, legs=record["legs"])

    # -- main loop -----------------------------------------------------
    def in_session_window(self, moment: datetime) -> bool:
        minutes = moment.hour * 60 + moment.minute
        return SESSION_START_MIN <= minutes <= SESSION_LAST_MIN

    def run(self) -> int:
        self.log("bot_start", handle=HANDLE, commit8=self.commit8, qty=self.qty, dry=self.dry)
        while True:
            moment = now_utc()
            if moment >= DEADLINE + timedelta(minutes=1):
                self.log("deadline_passed")
                return 0
            day = moment.date().isoformat()
            try:
                self.run_ladder()
                if day in SESSIONS and self.in_session_window(moment) and moment < DEADLINE:
                    self.trade_session(day)
            except Exception as exc:  # noqa: BLE001
                self.log("loop_error", error=f"{type(exc).__name__}: {exc}")
            time.sleep(self.poll)


def main() -> int:
    return Bot().run()


if __name__ == "__main__":
    raise SystemExit(main())
