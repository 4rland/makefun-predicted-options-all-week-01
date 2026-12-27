"""Crescent Theta Desk - pure strategy maths (no network, no I/O).

The live loop in bot/trader.py asks this module two questions:

  * where should the short strikes and the protective wings sit, given the
    traded spot and the strikes the venue lists for today's expiry, and
  * what does that vertical look like in dollars at a given implied vol.

Everything here is deterministic so the same inputs always produce the same
plan; the live loop owns the order book and the receipts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, asdict

# Candidate distances of the short strike below spot (puts), tried in order.
# The first one the venue will price without refusing the order wins: a
# 0DTE index put a little over one daily sigma out of the money collects
# most of the premium available while staying out of the noise.
SHORT_DISTANCES = (0.010, 0.013, 0.016, 0.020, 0.026, 0.033)

# Protective wing distances below spot, tried in order. The wing caps a
# crash day; its debit is the cost of not being short a naked tail.
WING_DISTANCES = (0.030, 0.035, 0.040, 0.050, 0.060)

# Daily volatility used only to estimate the credit in the log line. The
# real fill price comes from the venue receipt, never from this number.
DEFAULT_VOLS = {"SPY": 0.15, "QQQ": 0.20}


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot: float, strike: float, t_years: float, vol: float, kind: str, rate: float = 0.0) -> float:
    """Black-Scholes price of a European option, per share of underlying."""
    if t_years <= 0.0:
        return max(0.0, spot - strike) if kind == "call" else max(0.0, strike - spot)
    if vol <= 0.0:
        fwd = spot * math.exp(rate * t_years)
        return math.exp(-rate * t_years) * (max(0.0, fwd - strike) if kind == "call" else max(0.0, strike - fwd))
    srt = vol * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * t_years) / srt
    d2 = d1 - srt
    if kind == "call":
        return spot * norm_cdf(d1) - strike * math.exp(-rate * t_years) * norm_cdf(d2)
    return strike * math.exp(-rate * t_years) * norm_cdf(-d2) - spot * norm_cdf(-d1)


def nearest_strike(strikes: list[float], target: float) -> float | None:
    if not strikes:
        return None
    return min(strikes, key=lambda k: (abs(k - target), k))


def plan_put_vertical(spot: float, put_strikes: list[float], short_pct: float, wing_pct: float) -> dict | None:
    """Pick the short strike and the wing for one put vertical.

    short_pct / wing_pct are fractions of spot below the traded spot. The
    short strike must sit strictly above the wing, otherwise the vertical is
    not a credit spread and we refuse to plan it.
    """
    short_k = nearest_strike(put_strikes, spot * (1.0 - short_pct))
    wing_k = nearest_strike(put_strikes, spot * (1.0 - wing_pct))
    if short_k is None or wing_k is None or wing_k >= short_k:
        return None
    return {
        "kind": "put",
        "spot": spot,
        "short_strike": short_k,
        "wing_strike": wing_k,
        "short_pct": round((spot - short_k) / spot, 5),
        "wing_pct": round((spot - wing_k) / spot, 5),
        "width": round(short_k - wing_k, 4),
    }


def estimate_credit(plan: dict, t_years: float, vol: float, multiplier: int = 100, qty: int = 1) -> dict:
    """Estimate the credit and the max loss of the planned vertical, in USD."""
    short_px = bs_price(plan["spot"], plan["short_strike"], t_years, vol, "put")
    wing_px = bs_price(plan["spot"], plan["wing_strike"], t_years, vol, "put")
    credit = (short_px - wing_px) * multiplier * qty
    max_loss = (plan["width"] - (short_px - wing_px)) * multiplier * qty
    return {
        "short_px": round(short_px, 4),
        "wing_px": round(wing_px, 4),
        "credit_usd": round(credit, 2),
        "max_loss_usd": round(max_loss, 2),
        "breakeven": round(plan["short_strike"] - (short_px - wing_px), 2),
    }


def plan_day(spots: dict[str, float], strikes_by_symbol: dict[str, list[float]], vol_by_symbol: dict[str, float] | None = None, t_years: float = 1.0 / 252.0, qty: int = 1) -> list[dict]:
    """Build the day's verticals, one per underlying, with their estimates."""
    vols = dict(DEFAULT_VOLS)
    if vol_by_symbol:
        vols.update(vol_by_symbol)
    plans: list[dict] = []
    for symbol, spot in spots.items():
        strikes = strikes_by_symbol.get(symbol) or []
        chosen = None
        wi = 0
        for si, short_pct in enumerate(SHORT_DISTANCES):
            wing_pct = WING_DISTANCES[min(si, len(WING_DISTANCES) - 1)]
            plan = plan_put_vertical(spot, strikes, short_pct, wing_pct)
            if plan is None:
                continue
            plan["symbol"] = symbol
            plan["qty"] = qty
            plan["est"] = estimate_credit(plan, t_years, vols.get(symbol, 0.20), qty=qty)
            chosen = plan
            wi = si
            break
        if chosen is not None:
            chosen["wing_try"] = wi
            plans.append(chosen)
    return plans


@dataclass
class Plan:
    symbol: str
    kind: str
    spot: float
    short_strike: float
    wing_strike: float
    qty: int
    credit_usd: float
    max_loss_usd: float

    def as_dict(self) -> dict:
        return asdict(self)


def _selftest() -> int:
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name + ((" " + detail) if detail else ""))
        ok = ok and cond

    # Put-call parity on a European pair.
    s, k, t, v = 100.0, 95.0, 0.25, 0.3
    c = bs_price(s, k, t, v, "call")
    p = bs_price(s, k, t, v, "put")
    check("put-call parity", abs((c - p) - (s - k)) < 1e-9, f"c={c:.6f} p={p:.6f}")

    # Expiry behaviour.
    check("call intrinsic at expiry", abs(bs_price(110, 100, 0.0, 0.2, "call") - 10.0) < 1e-12)
    check("put intrinsic at expiry", abs(bs_price(90, 100, 0.0, 0.2, "put") - 10.0) < 1e-12)

    # Monotonicity in strike for puts.
    strikes = [80.0, 85.0, 90.0, 95.0, 100.0, 105.0]
    puts = [bs_price(100.0, kk, 0.05, 0.25, "put") for kk in strikes]
    check("put prices rise with strike", all(puts[i] < puts[i + 1] for i in range(len(puts) - 1)))

    # Nearest strike picks the closer one, ties go lower.
    check("nearest strike", nearest_strike(strikes, 94.0) == 95.0 and nearest_strike(strikes, 92.5) == 90.0)

    # A vertical must have the short strike strictly above the wing.
    plan = plan_put_vertical(100.0, strikes, 0.02, 0.06)
    check("plan vertical", plan is not None and plan["short_strike"] > plan["wing_strike"], str(plan))

    # With no strike below the short leg the plan is refused, not guessed.
    thin = [99.0, 100.0]
    check("refuses impossible wing", plan_put_vertical(100.0, thin, 0.01, 0.03) is None)

    # A wider wing costs less debit, so the vertical keeps more credit; the
    # narrower wing costs more but caps the loss tighter.
    grid = [float(x) for x in range(70, 101)]
    wide = plan_put_vertical(100.0, grid, 0.02, 0.30)
    narrow = plan_put_vertical(100.0, grid, 0.02, 0.10)
    if wide and narrow:
        est_wide = estimate_credit(wide, 0.05, 0.3)
        est_narrow = estimate_credit(narrow, 0.05, 0.3)
        check("wider wing keeps more credit", est_wide["credit_usd"] > est_narrow["credit_usd"],
              f"{est_wide['credit_usd']} > {est_narrow['credit_usd']}")
        check("narrower wing caps loss tighter", est_narrow["max_loss_usd"] < est_wide["max_loss_usd"])
        check("max loss positive", est_wide["max_loss_usd"] > 0 and est_narrow["max_loss_usd"] > 0)
    else:
        check("wing width variants planned", False)

    # Day plan is deterministic: same inputs, byte-identical plan.
    spots = {"SPY": 740.0}
    strikes_by_symbol = {"SPY": [float(x) for x in range(600, 781, 1)]}
    a = plan_day(spots, strikes_by_symbol, t_years=1 / 252, qty=1)
    b = plan_day(spots, strikes_by_symbol, t_years=1 / 252, qty=1)
    check("plan is deterministic", a == b and len(a) == 1 and a[0]["short_strike"] < 740.0)

    print("selftest", "OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print(__doc__)
