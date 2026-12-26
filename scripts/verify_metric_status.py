#!/usr/bin/env python
"""
verify_metric_status.py — free-path verification of gap reporting and FX.

Sits beside verify_quant.py, which asserts that the numbers are right. This one
asserts that the *absences* are right: every metric that does not compute must
name the branch that declined it and classify the absence, and the cross-listed
names must now compute rather than being declined on a units technicality.

Spends nothing. A first group runs on made-up companies with Yahoo stubbed; the
rest reads yfinance statements, prices and FX crosses only — no Perplexity, no
Groq, no /api/research path.

    python scripts/verify_metric_status.py            # the standing set
    python scripts/verify_metric_status.py SKHY BABA  # only these
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# cp1252 is the default Windows console codepage and has no glyph for the
# punctuation below; printing one would raise mid-run.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import pandas as pd                                         # noqa: E402
import yfinance as yf                                       # noqa: E402

from tools import fundamentals, fx                          # noqa: E402
from tools.quant import (METHODOLOGICAL, STRUCTURAL,        # noqa: E402
                         TRANSIENT, UNSUPPORTED,
                         get_quant_metrics)

NATURES = {TRANSIENT, STRUCTURAL, UNSUPPORTED, METHODOLOGICAL}
METRICS = ("roic", "fcf_yield", "peg_ratio", "dcf", "sharpe", "beta")

# Cross-listed names: the whole point of the FX work is that these compute.
CROSS_LISTED = ("SKHY", "BABA", "TSM", "ASML", "NVO")
# Banks: the point here is the opposite — these must NOT compute a cash-flow
# valuation. Both are needed. JPM's free cash flow is negative, so a DCF would
# decline on the sign alone and prove nothing; BAC's is positive and used to
# produce a full $23/share intrinsic value, which is the branch worth guarding.
BANK_FILERS = ("JPM", "BAC")
# Insurance carriers, one per industry label the rule has to match: Property &
# Casualty, Life, Diversified, Reinsurance. These file an operating-income row,
# so the bank tell never fires on them and they used to price themselves —
# measured 2026-08-11, ALL returned a 14.5% FCF yield and a $2,794 intrinsic
# value against a $270 share price, PGR $2,281 against $214, MET $630 against
# $97, EG $1,738 against $369. One order of magnitude out, stated confidently.
INSURANCE_FILERS = ("ALL", "PGR", "MET", "AIG", "EG")
FINANCIAL_FILERS = BANK_FILERS + INSURANCE_FILERS
# The carve-out, and the reason the insurer rule keys on more than the word
# "Insurance". Yahoo files the broking houses as "Insurance Brokers", one
# prefix away from the carriers, but a broker earns commission on policies it
# does not carry and holds no float — AJG 2.8%, AON 4.3%, BRO 5.8% FCF yield
# against the carriers' 13.5–27.8%. An exchange and a card network are the
# wider Financial Services controls. None of these may be declined as
# unsupported; a transient feed gap is fine and is not this rule's business.
#
# Two brokers, not one. MMC has returned no sector, no bars and a 404 quote
# summary since at least 2026-08-11, so it currently proves nothing about the
# carve-out and left AJG carrying that assertion alone — and MMC is precisely
# the demonstration that a large listed name can drop out of the feed
# overnight. It stays as the dead-symbol canary (it is what surfaced an
# over-broad Sharpe assertion); AON restores the live redundancy.
FCF_MEANINGFUL = ("AJG", "AON", "MMC", "CME", "V")
# Plus a domestic control and a fund.
STANDING = (("PLTR", "MELI", "ORCL", "GE", "SPY")
            + FINANCIAL_FILERS + FCF_MEANINGFUL + CROSS_LISTED)

results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool | None, note: str = "") -> None:
    results.append(("SKIP" if ok is None else ("PASS" if ok else "FAIL"), name, note))


# ── Offline checks on made-up companies ────────────────────────────────────
# Yahoo is replaced by a stub, so these cover the cases no live ticker can be
# relied on to stay in: prices in pence, several share classes, heavy debt,
# blank cells.

_NAN = float("nan")
_STUB_INFO = {
    "quoteType": "EQUITY", "sector": "Technology", "currency": "USD",
    "financialCurrency": "USD", "regularMarketPrice": 100.0, "marketCap": 1e11,
    "sharesOutstanding": 1e9, "impliedSharesOutstanding": 1e9, "beta": 1.0,
    "forwardPE": 20.0, "earningsGrowth": 0.2, "revenueGrowth": 0.1,
}
_STUB_INC = {"Operating Income": [2e10], "Pretax Income": [2e10], "Tax Provision": [4e9]}
_STUB_BAL = {"Stockholders Equity": [5e10], "Total Debt": [1e10],
             "Cash And Cash Equivalents": [5e9]}
_STUB_CF = {"Free Cash Flow": [8e9, 7e9, 6e9, 5e9]}
_STUB_FX = {"USDGBP=X": 0.8}


def _stubbed(info=None, inc=None, bal=None, cf=None, drop=(),
             no_statements=False) -> dict:
    """get_quant_metrics() for one made-up company."""
    the_info = {k: v for k, v in {**_STUB_INFO, **(info or {})}.items() if k not in drop}

    def frame(rows):
        n = max(len(v) for v in rows.values())
        return pd.DataFrame(
            {pd.Timestamp(2025 - i, 12, 31): [v[i] if i < len(v) else _NAN for v in rows.values()]
             for i in range(n)}, index=list(rows))

    class Fake:
        def __init__(self, symbol):
            self.symbol = symbol
            self.info = ({"regularMarketPrice": _STUB_FX.get(symbol)}
                         if symbol.endswith("=X") else dict(the_info))
            self.income_stmt = frame(inc or _STUB_INC)
            self.balance_sheet = frame(bal or _STUB_BAL)
            self.cashflow = frame(cf or _STUB_CF)
            if no_statements:
                self.income_stmt = self.balance_sheet = self.cashflow = pd.DataFrame()

        def history(self, **_):
            return pd.DataFrame({"Close": [100.0 + (i % 2) + i * 0.01 for i in range(250)]})

    real = yf.Ticker
    yf.Ticker = Fake
    fundamentals._cache.clear()
    fx._cache.clear()
    try:
        return get_quant_metrics("STUB")
    finally:
        yf.Ticker = real
        fundamentals._cache.clear()
        fx._cache.clear()


def _dcf_shares(q: dict):
    a = q.get("dcf_assumptions") or {}
    return a.get("shares_used"), a.get("shares_source") or ""


def _dcf_flags(q: dict) -> list[str]:
    return [f for f in q.get("quant_flags", []) if f.startswith(("DCF", "Reverse DCF"))]


def offline_checks() -> None:
    base = _stubbed()
    value, upside = base.get("dcf_intrinsic_value"), base.get("dcf_upside_pct")
    check("[stub] baseline company has a DCF", value is not None and value > 0, str(value))
    check("[stub] a USD value is stated with $",
          any(f"${value}" in f for f in _dcf_flags(base)), str(_dcf_flags(base)))

    # -- which share count --
    two = _stubbed({"sharesOutstanding": 0.48e9})
    used, source = _dcf_shares(two)
    check("[share classes] every class is counted", used == 1e9, f"shares_used={used}")
    check("[share classes] value matches the all-shares value",
          two.get("dcf_intrinsic_value") == value, f"{two.get('dcf_intrinsic_value')} vs {value}")
    check("[share classes] the source is named", "implied" in source.lower(), repr(source))

    cap = _stubbed({"sharesOutstanding": 0.48e9}, drop=("impliedSharesOutstanding",))
    used, source = _dcf_shares(cap)
    check("[no implied count] market value over price is used", used == 1e9, f"shares_used={used}")
    check("[no implied count] the source is named", "market" in source.lower(), repr(source))

    last = _stubbed({"sharesOutstanding": 0.5e9},
                    drop=("impliedSharesOutstanding", "marketCap"))
    used, source = _dcf_shares(last)
    check("[neither] sharesOutstanding is used", used == 0.5e9, f"shares_used={used}")
    check("[neither] the source is named", "shares outstanding" in source.lower(), repr(source))

    pence_cap = _stubbed({"currency": "GBp", "financialCurrency": "GBP",
                          "regularMarketPrice": 10000.0},
                         drop=("impliedSharesOutstanding",))
    used, _ = _dcf_shares(pence_cap)
    check("[GBp, no implied count] the price is taken in pounds", used == 1e9, f"shares_used={used}")

    # -- prices quoted in a small unit --
    for quoted, main, units in (("GBp", "GBP", 100), ("ZAc", "ZAR", 100), ("ILA", "ILS", 100),
                                ("KWF", "KWD", 1000)):
        q = _stubbed({"currency": quoted, "financialCurrency": main,
                      "regularMarketPrice": 100.0 * units})
        iv = q.get("dcf_intrinsic_value")
        check(f"[{quoted}] the value is in the price's own unit",
              iv is not None and abs(iv - value * units) < units / 100, f"{iv} vs {value * units}")
        check(f"[{quoted}] upside is the same as in the main unit",
              q.get("dcf_upside_pct") == upside, f"{q.get('dcf_upside_pct')} vs {upside}")
        grid = q.get("dcf_sensitivity") or []
        check(f"[{quoted}] the grid is in the price's unit too",
              len(grid) == 9 and iv is not None and abs(grid[4]["intrinsic"] - iv) < 0.02,
              str(grid[4:5]))
        check(f"[{quoted}] FCF yield is unchanged",
              q.get("fcf_yield") == base.get("fcf_yield"),
              f"{q.get('fcf_yield')} vs {base.get('fcf_yield')}")
        check(f"[{quoted}] same currency is not a mismatch",
              "currency_mismatch" not in q, str(q.get("currency_mismatch")))
        check(f"[{quoted}] implied growth is found", q.get("dcf_implied_growth_pct")
              == base.get("dcf_implied_growth_pct"), str(q.get("dcf_implied_growth_pct")))
        text = " ".join(_dcf_flags(q))
        check(f"[{quoted}] the value is stated with the code, not $",
              f"{iv} {quoted}" in text and "$" not in text, text)

    usd = _stubbed({"currency": "GBp", "financialCurrency": "USD",
                    "regularMarketPrice": 10000.0})
    cm = usd.get("currency_mismatch") or {}
    check("[GBp, USD statements] USD is converted to GBP",
          cm.get("market") == "GBP" and cm.get("rate") == 0.8, str(cm))
    iv = usd.get("dcf_intrinsic_value")
    check("[GBp, USD statements] value is converted and given in pence",
          iv is not None and abs(iv - value * 80) < 1, f"{iv} vs {value * 80}")
    check("[GBp, USD statements] FCF yield is converted",
          usd.get("fcf_yield") == round(base.get("fcf_yield") * 0.8, 2), str(usd.get("fcf_yield")))
    check("FX gives no rate for a small-unit code", fx.rate("GBP", "GBp") is None)

    # -- debt larger than the value --
    debt = _stubbed(bal={**_STUB_BAL, "Total Debt": [9e11]})
    s = (debt.get("metric_status") or {}).get("dcf", {})
    check("[heavy debt] the DCF is declined as structural",
          s.get("state") == "unavailable" and s.get("nature") == STRUCTURAL, str(s))
    check("[heavy debt] the reason names net debt and present value",
          "net debt" in s.get("reason", "").lower()
          and "present value" in s.get("reason", "").lower(), s.get("reason", ""))
    check("[heavy debt] it says what would resolve it", bool(s.get("resolves")))
    leaked = [k for k in ("dcf_intrinsic_value", "dcf_upside_pct", "dcf_sensitivity",
                          "dcf_implied_growth_pct", "dcf_assumptions") if k in debt]
    check("[heavy debt] no value, upside or grid", not leaked, str(leaked))
    check("[heavy debt] no DCF flag", not _dcf_flags(debt), str(_dcf_flags(debt)))

    thin = _stubbed(bal={**_STUB_BAL, "Total Debt": [1.6e11]})
    cells = [c["intrinsic"] for c in thin.get("dcf_sensitivity") or []]
    check("[debt near the value] no grid cell is below zero",
          len(cells) == 9 and min(cells) == 0, str(cells))

    # -- true reasons: growth --
    def growth_reason(flows):
        q = _stubbed(cf={"Free Cash Flow": flows}, drop=("revenueGrowth",))
        return (q.get("metric_status") or {}).get("dcf", {}).get("reason", "")

    short = growth_reason([8e9, 7e9])
    check("[two years] the reason is too few years",
          "2 year" in short and "crosses zero" not in short, short)
    crossing = growth_reason([8e9, -1e9, 6e9, 5e9])
    check("[sign change] the reason is that it crosses zero",
          "crosses zero" in crossing and "year(s)" not in crossing, crossing)

    gap = _stubbed(cf={"Free Cash Flow": [8e9, 6e9, _NAN, 4e9]})
    used = (gap.get("dcf_assumptions") or {}).get("growth_rate_used")
    check("[blank middle year] growth is spread over three years",
          used == round(2 ** (1 / 3) - 1, 4), str(used))
    years = (((gap.get("sources") or {}).get("dcf") or {}).get("growth") or {}).get("years")
    check("[blank middle year] the span is reported as 3", years == 3, str(years))

    # -- true reasons: a blank newest cell --
    inc = {**_STUB_INC, "Operating Income": [_NAN, 1.9e10], "EBIT": [2e10, 1.8e10]}
    q = _stubbed({"sector": "Financial Services", "industry": "Credit Services"}, inc=inc)
    roic = (q.get("sources") or {}).get("roic") or {}
    check("[blank newest cell] the filled row for that year is used",
          roic.get("operating_income") == 2e10, str(roic.get("operating_income")))
    check("[blank newest cell] a payments company is not treated as a bank",
          q.get("fcf_yield") is not None and q.get("dcf_intrinsic_value") is not None,
          str(q.get("missing_metrics")))
    inc = {**_STUB_INC, "Operating Income": [_NAN, 1.9e10], "EBIT": [_NAN, 1.8e10]}
    q = _stubbed(inc=inc)
    check("[blank newest cell] an older year is never borrowed", q.get("roic") is None,
          str(q.get("roic")))

    # -- a value that only rounds to zero is not a debt problem --
    q = _stubbed({"impliedSharesOutstanding": 1e14}, bal={**_STUB_BAL, "Total Debt": [0.0]})
    s = (q.get("metric_status") or {}).get("dcf", {})
    check("[value rounds to 0.00] declined with a reason about rounding",
          s.get("state") == "unavailable" and "rounds to 0.00" in s.get("reason", ""), str(s))
    check("[value rounds to 0.00] debt is not blamed",
          "debt" not in s.get("reason", "").lower() and "dcf_intrinsic_value" not in q,
          s.get("reason", ""))

    # -- statements that did not load are a feed problem, not a short history --
    q = _stubbed({"freeCashflow": 8e9}, drop=("revenueGrowth",), no_statements=True)
    s = (q.get("metric_status") or {}).get("dcf", {})
    check("[no statements] the DCF gap is transient and says they did not load",
          s.get("nature") == TRANSIENT and "did not load" in s.get("reason", "")
          and "year(s)" not in s.get("reason", ""), str(s))
    check("[no statements] it is not passed on as a finding",
          not any(f.startswith("dcf not formed") for f in q.get("quant_flags", [])))
    q = _stubbed({"freeCashflow": 8e9}, cf={"Operating Cash Flow": [9e9]},
                 drop=("revenueGrowth",))
    s = (q.get("metric_status") or {}).get("dcf", {})
    check("[loaded, no free cash flow line] stays structural with its own reason",
          s.get("nature") == STRUCTURAL and "no free-cash-flow figures" in s.get("reason", ""),
          str(s))

    # -- an operating-income row whose newest cell is blank --
    blank = {**_STUB_INC, "Operating Income": [_NAN, 1.9e10], "EBIT": [_NAN, 1.8e10]}
    for label, info in (("payments company", {"sector": "Financial Services",
                                              "industry": "Credit Services"}),
                        ("industrial", {})):
        q = _stubbed(info, inc=blank)
        s = (q.get("metric_status") or {}).get("roic", {})
        check(f"[blank newest cell, {label}] ROIC is transient and says it is blank",
              s.get("nature") == TRANSIENT and "blank" in s.get("reason", "")
              and "carries no" not in s.get("reason", ""), str(s))
        check(f"[blank newest cell, {label}] not the bank signature",
              q.get("fcf_yield") is not None and q.get("dcf_intrinsic_value") is not None,
              str(q.get("missing_metrics")))
    bank = {"Pretax Income": [2e10], "Tax Provision": [4e9],
            "Other Non Operating Income Expenses": [_NAN]}
    q = _stubbed({"sector": "Financial Services", "industry": "Banks - Diversified"}, inc=bank)
    natures = {m: (q.get("metric_status") or {}).get(m, {}).get("nature")
               for m in ("roic", "fcf_yield", "dcf")}
    check("[no operating-income row] a financial filer is still read as a bank",
          set(natures.values()) == {UNSUPPORTED}, str(natures))

    empty = {**_STUB_INC, "Operating Income": [_NAN, _NAN], "EBIT": [_NAN, _NAN]}
    q = _stubbed({"sector": "Financial Services", "industry": "Banks - Diversified"}, inc=empty)
    natures = {m: (q.get("metric_status") or {}).get(m, {}).get("nature")
               for m in ("roic", "fcf_yield", "dcf")}
    check("[row blank in every year, financial] read as a bank",
          set(natures.values()) == {UNSUPPORTED}, str(natures))
    q = _stubbed(inc=empty)
    s = (q.get("metric_status") or {}).get("roic", {})
    check("[row blank in every year, industrial] same reason as no row",
          s.get("nature") == STRUCTURAL
          and "carries no operating-income line" in s.get("reason", ""), str(s))

    # -- true reasons: very high growth --
    q = _stubbed({"earningsGrowth": 1.2})
    reason = (q.get("metric_status") or {}).get("peg_ratio", {}).get("reason", "")
    text = reason + " " + " ".join(f for f in q.get("quant_flags", []) if f.startswith("PEG"))
    check("[120% growth] the reason states the growth", "120%" in reason, reason)
    check("[120% growth] no unchecked cause is claimed",
          not any(w in text.lower() for w in ("prior-year base", "base-effect", "base effect",
                                              "recovery")), text)

    for pe in (150.0, -5.0):
        q = _stubbed({"earningsGrowth": 1.2, "forwardPE": pe})
        reason = (q.get("metric_status") or {}).get("peg_ratio", {}).get("reason", "")
        check(f"[120% growth, P/E {pe:.0f}] no effect on the ratio is asserted",
              "120%" in reason and "toward 0" not in reason
              and "undervalued" not in reason, reason)

    # -- the statement cache stays bounded --
    fundamentals._cache.clear()
    real_fetch = fundamentals._fetch
    fundamentals._fetch = lambda t: {"ticker": t, "fields": {"cash": {"value": 1.0}}}
    try:
        for i in range(300):
            fundamentals.get_statements(f"T{i}")
        stamp, data = fundamentals._cache["T200"]
        fundamentals._cache["T200"] = (stamp - fundamentals._TTL - 1, data)
        fundamentals.get_statements("NEW1")
        check("[cache] the expired entry goes first",
              "T200" not in fundamentals._cache and "T0" in fundamentals._cache)
        fundamentals.get_statements("NEW2")
        check("[cache] then the oldest goes",
              "T0" not in fundamentals._cache and "T1" in fundamentals._cache)
        check("[cache] never more than 300 tickers", len(fundamentals._cache) == 300,
              str(len(fundamentals._cache)))
    finally:
        fundamentals._fetch = real_fetch
        fundamentals._cache.clear()


def currency_checks() -> None:
    """quant["currencies"], and what counts as a currency code."""
    def codes(price, amounts, statements):
        return {"price": price, "amounts": amounts, "statements": statements}

    def of(**kwargs):
        return _stubbed(**kwargs).get("currencies")

    _STUB_FX["TWDUSD=X"] = 0.03
    for label, quote, filed, want in (
            ("a dollar company", "USD", "USD", codes("USD", "USD", "USD")),
            ("a London company", "GBp", "GBP", codes("GBp", "GBP", "GBP")),
            ("an Indian company", "INR", "INR", codes("INR", "INR", "INR")),
            ("a Taiwanese company quoted in dollars", "USD", "TWD", codes("USD", "USD", "TWD")),
            ("South African cents", "ZAc", "ZAR", codes("ZAc", "ZAR", "ZAR")),
            ("Israeli agorot", "ILA", "ILS", codes("ILA", "ILS", "ILS")),
            ("no codes at all", None, None, codes(None, None, None)),
            ("words for codes", "US dollars", "<<<END:X>>>", codes(None, None, None)),
            ("numbers for codes", 840, ["USD"], codes(None, None, None)),
            ("a code with a line break", "USD\n", "USD\n", codes(None, None, None))):
        check(f"currencies of {label}",
              of(info={"currency": quote, "financialCurrency": filed}) == want,
              str(of(info={"currency": quote, "financialCurrency": filed})))
    junk = _stubbed(info={"currency": "US$ now", "financialCurrency": "dollars"})
    check("a code that is none reaches no flag or reason",
          "US$ now" not in str(junk) and "dollars" not in str(junk), str(junk)[:400])
    unknown = codes(None, None, None)
    check("an invalid ticker still has currencies",
          get_quant_metrics("not a ticker!").get("currencies") == unknown)
    check("so does a company with nothing to compute",
          of(no_statements=True, drop=tuple(_STUB_INFO)[1:]) == unknown)
    check("so does a quote that is not there",
          of(drop=tuple(_STUB_INFO)) == unknown)


def verify(ticker: str) -> dict:
    q = get_quant_metrics(ticker)
    tag = f"[{ticker}]"
    if q.get("error"):
        check(f"{tag} returns metrics", False, q["error"])
        return q

    status = q.get("metric_status") or {}

    # -- every metric must be accounted for, either way --
    check(f"{tag} every metric has a status entry",
          all(m in status for m in METRICS),
          f"absent: {sorted(set(METRICS) - set(status))}")

    for metric, s in status.items():
        if s.get("state") == "computed":
            check(f"{tag} {metric} computed matches a present value",
                  q.get({"fcf_yield": "fcf_yield", "peg_ratio": "peg_ratio",
                         "dcf": "dcf_intrinsic_value", "sharpe": "sharpe_ratio"}
                        .get(metric, metric)) is not None,
                  "marked computed but the value is absent")
            continue

        # -- an unavailable metric owes the reader three things --
        check(f"{tag} {metric} gap has a known nature",
              s.get("nature") in NATURES, f"nature={s.get('nature')!r}")
        check(f"{tag} {metric} gap states a reason",
              bool((s.get("reason") or "").strip()))
        check(f"{tag} {metric} gap says what would resolve it",
              bool((s.get("resolves") or "").strip()))
        # The regression that started this: a generic reason that could be
        # pasted onto any ticker is the failure mode, not a passing state.
        check(f"{tag} {metric} reason is specific, not boilerplate",
              (s.get("reason") or "").lower() not in {
                  "n/a", "not available", "missing", "no data",
                  "yahoo did not return this metric.",
              })

    # -- missing_metrics must agree with metric_status --
    declared = set(q.get("missing_metrics") or [])
    derived = {m for m, s in status.items() if s.get("state") == "unavailable"}
    check(f"{tag} missing_metrics agrees with metric_status",
          declared == derived, f"{sorted(declared)} vs {sorted(derived)}")

    # -- a currency mismatch must be converted, not declined --
    cm = q.get("currency_mismatch")
    if cm:
        check(f"{tag} currency mismatch resolved via FX",
              bool(cm.get("resolved")),
              f"{cm.get('financial')}->{cm.get('market')} unresolved (FX feed down?)")
        if cm.get("resolved"):
            check(f"{tag} FCF yield computed despite {cm['financial']}/{cm['market']}",
                  q.get("fcf_yield") is not None,
                  "still declined after conversion")
            check(f"{tag} FCF yield is plausible after conversion (|yield| < 100%)",
                  abs(q.get("fcf_yield") or 0) < 100,
                  f"{q.get('fcf_yield')}% — conversion applied in the wrong direction?")
            # Skips when the DCF was declined for a reason of its own — BABA's
            # free cash flow is -$7.5bn after conversion, so it takes the
            # negative-sign branch and there is no valuation to carry a rate.
            # That is the assertion being inapplicable, not failing; TSM, ASML
            # and NVO all compute and cover this path.
            check(f"{tag} DCF records the FX rate it used",
                  bool(((q.get("sources") or {}).get("dcf") or {}).get("fx"))
                  if q.get("dcf_intrinsic_value") is not None else None,
                  f"no DCF to carry a rate — declined "
                  f"{(status.get('dcf') or {}).get('nature')} on its own terms")

    # -- a bank or carrier must decline the cash-flow metrics, not price them --
    # Yahoo publishes a Free Cash Flow row for both, so the arithmetic succeeds
    # and prints a number that is confidently wrong: for a deposit-taking
    # institution that row tracks loan and deposit movement, and for a carrier
    # it tracks underwriting float — neither is owner's cash. An absent metric
    # with a stated reason is the correct output here.
    if ticker in FINANCIAL_FILERS:
        for metric, value_key in (("fcf_yield", "fcf_yield"),
                                  ("dcf", "dcf_intrinsic_value")):
            s = status.get(metric, {})
            check(f"{tag} {metric} is declined, not computed",
                  s.get("state") == "unavailable", f"state={s.get('state')!r}")
            check(f"{tag} {metric} gap is unsupported, not transient or structural",
                  s.get("nature") == UNSUPPORTED, f"nature={s.get('nature')!r}")
            check(f"{tag} {metric} publishes no number",
                  q.get(value_key) is None, f"{value_key}={q.get(value_key)}")
            check(f"{tag} {metric} reason names the sector it declined on",
                  (s.get("sector") or "").lower() == "financial services",
                  f"sector={s.get('sector')!r}")
            # A carrier declined on the *bank* tell would pass every assertion
            # above while proving nothing about the insurer rule — that happens
            # the moment its income statement comes back short. Naming the
            # industry is what distinguishes the branch that actually fired.
            if ticker in INSURANCE_FILERS:
                check(f"{tag} {metric} gap names the insurance industry it declined on",
                      (s.get("industry") or "").lower().startswith("insurance"),
                      f"industry={s.get('industry')!r}")

    # -- and a broker, exchange or card network must keep its cash-flow metrics --
    # The insurer rule matches on an industry label one prefix away from
    # "Insurance Brokers". Asserted as "not declined as unsupported" rather than
    # "computed": a feed gap is transient and legitimate, and MMC returned no
    # sector at all on 2026-08-11. Only an UNSUPPORTED verdict means the rule
    # reached a name whose free cash flow is real.
    if ticker in FCF_MEANINGFUL:
        for metric in ("fcf_yield", "dcf"):
            s = status.get(metric, {})
            swept = s.get("state") == "unavailable" and s.get("nature") == UNSUPPORTED
            check(f"{tag} {metric} not swept up as unsupported", not swept,
                  f"declined unsupported on sector={s.get('sector')!r} "
                  f"industry={s.get('industry')!r} — {s.get('reason')!r}")

    # -- a fund must be declared unsupported, never "the feed failed" --
    if ticker == "SPY":
        natures = {s.get("nature") for s in status.values() if s.get("state") == "unavailable"}
        check("[SPY] fund gaps are unsupported, not transient",
              natures == {UNSUPPORTED}, f"natures={sorted(natures)}")

    # -- a short-history listing must quantify the shortfall --
    # Both counts, on every transient branch including the one that fetched zero
    # rows: MMC returned no bars and a 404 quote summary on 2026-08-11, and a
    # consumer reading the structured record should not have to special-case it.
    sh = status.get("sharpe", {})
    if sh.get("state") == "unavailable" and sh.get("nature") == TRANSIENT:
        check(f"{tag} Sharpe gap cites the day count it has and needs",
              sh.get("available_days") is not None and sh.get("required_days") is not None,
              f"available={sh.get('available_days')} required={sh.get('required_days')}")

    return q


def main() -> int:
    tickers = [a.upper() for a in sys.argv[1:]] or list(STANDING)
    print(f"verify_metric_status — {len(tickers)} ticker(s), free paths only, no AI spend\n")

    try:
        offline_checks()
        currency_checks()
    except Exception as exc:                        # noqa: BLE001
        check("offline checks completed", False, f"{type(exc).__name__}: {exc}")

    # FX is the dependency the conversion rests on; prove it before blaming a
    # ticker for a gap the feed caused.
    probe = fx.rate("KRW", "USD")
    check("FX cross KRWUSD=X resolves", probe is not None,
          "yfinance FX feed unreachable — currency gaps below will read transient")
    if probe:
        check("FX rate is a plausible KRW/USD figure",
              0.0001 < probe["rate"] < 0.01, f"rate={probe['rate']}")
    check("FX identity pair short-circuits",
          (fx.rate("USD", "USD") or {}).get("rate") == 1.0)
    check("FX rejects a non-ISO code without calling out",
          fx.rate("NOTACCY", "USD") is None)

    for t in tickers:
        print(f"  … {t}", flush=True)
        try:
            verify(t)
        except Exception as exc:                    # noqa: BLE001
            check(f"[{t}] harness completed", False, f"{type(exc).__name__}: {exc}")

    print()
    width = max(len(n) for _, n, _ in results) + 2
    for status, name, note in results:
        mark = {"PASS": "ok  ", "FAIL": "FAIL", "SKIP": "--  "}[status]
        # A skip prints its note too. A bare "--" reads as a loose end, and the
        # reader cannot tell a deliberately inapplicable assertion from one that
        # quietly stopped running — which is the same failure the four natures
        # exist to prevent on the metrics themselves.
        suffix = f"  <- {note}" if status in ("FAIL", "SKIP") and note else ""
        print(f"  {mark} {name.ljust(width)}{suffix}")

    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    n_skip = sum(1 for s, _, _ in results if s == "SKIP")
    print(f"\n  {n_pass} passed · {n_fail} failed · {n_skip} not applicable "
          f"({len(results)} assertions)")
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
