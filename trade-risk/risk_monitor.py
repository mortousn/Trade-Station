#!/usr/bin/env python3
"""
Read-only trade risk monitor. Reads local trade-station state and limits.json;
writes risk.json and status.txt under the configured output directory.
Never places trades, never writes under /opt/trade-station.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_LIMITS = SCRIPT_DIR / "limits.json"
UNKNOWN = "unknown"


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iso_tehran() -> str:
    return datetime.now(TEHRAN).replace(microsecond=0).isoformat()


def _load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def _minutes_ago(ts: datetime | None, now: datetime) -> float | None:
    if ts is None:
        return None
    return (now - ts).total_seconds() / 60.0


def _get_nested(d: dict[str, Any], *keys: str, default: Any = None) -> Any:
    cur: Any = d
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur


def _first(d: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


def _num(value: Any) -> float | None:
    if value is None or value is UNKNOWN:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _limit_is_unknown(limit: Any) -> bool:
    if limit is None:
        return True
    if isinstance(limit, str) and limit.strip().lower() == UNKNOWN:
        return True
    return False


@dataclass
class Check:
    name: str
    value: Any
    limit: Any
    status: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "limit": self.limit,
            "status": self.status,
        }


def load_limits(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return _load_json(path)


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return _load_json(path)


def account_metrics(state: dict[str, Any]) -> dict[str, float | None]:
    acct = _first(state, "account", default={})
    if not isinstance(acct, dict):
        acct = state
    equity = _num(_first(acct, "equity", "total_equity", "balance"))
    peak = _num(_first(acct, "peak_equity", "high_water_mark", "hwm"))
    daily_start = _num(_first(acct, "daily_start_equity", "day_start_equity", "session_start_equity"))
    main = _num(_first(acct, "main_balance", "MAIN", "main", "wallet_main"))

    if peak is None and equity is not None:
        peak = _num(_first(state, "peak_equity", "high_water_mark"))
    if daily_start is None and equity is not None:
        daily_start = _num(_first(state, "daily_start_equity"))

    dd_pct = None
    if equity is not None and peak is not None and peak > 0:
        dd_pct = max(0.0, (peak - equity) / peak * 100.0)

    daily_pnl_pct = None
    if equity is not None and daily_start is not None and daily_start > 0:
        daily_pnl_pct = (equity - daily_start) / daily_start * 100.0

    return {
        "equity": equity,
        "peak_equity": peak,
        "daily_start_equity": daily_start,
        "main_balance": main,
        "drawdown_pct": dd_pct,
        "daily_pnl_pct": daily_pnl_pct,
    }


def positions_list(state: dict[str, Any]) -> list[dict[str, Any]]:
    raw = _first(state, "positions", "open_positions", default=[])
    if not isinstance(raw, list):
        return []
    return [p for p in raw if isinstance(p, dict)]


def exposure_by_asset(positions: list[dict[str, Any]], equity: float | None) -> dict[str, float]:
    if equity is None or equity <= 0:
        return {}
    totals: dict[str, float] = {}
    for p in positions:
        asset = str(_first(p, "asset", "symbol", "market", default="?"))
        notional = _num(_first(p, "notional_usd", "exposure_usd", "size_usd", "value_usd"))
        if notional is None:
            size = _num(_first(p, "size", "qty", "amount"))
            price = _num(_first(p, "mark_price", "price", "entry_price"))
            if size is not None and price is not None:
                notional = abs(size * price)
        if notional is None:
            continue
        totals[asset] = totals.get(asset, 0.0) + abs(notional)
    return {a: (v / equity * 100.0) for a, v in totals.items()}


def bag_info(state: dict[str, Any], name: str) -> dict[str, Any]:
    bags = _first(state, "bags", "wallets", "subaccounts", default={})
    if not isinstance(bags, dict):
        return {}
    node = bags.get(name) or bags.get(name.upper()) or {}
    if not isinstance(node, dict):
        return {}
    margin = _num(_first(node, "margin", "margin_used", "used_margin"))
    limit = _first(node, "limit", "margin_limit", "max_margin")
    distance = _num(_first(node, "distance_to_limit", "limit_distance", "headroom"))
    if distance is None and margin is not None and not _limit_is_unknown(limit):
        lim_n = _num(limit)
        if lim_n is not None:
            distance = lim_n - margin
    return {"margin": margin, "limit": limit, "distance_to_limit": distance}


def run_checks(
    limits: dict[str, Any],
    state: dict[str, Any],
    now: datetime,
) -> tuple[list[Check], list[str], str]:
    checks: list[Check] = []
    breaches: list[str] = []
    metrics = account_metrics(state)
    positions = positions_list(state)

    # Drawdown
    lim_dd = limits.get("max_drawdown_pct")
    dd = metrics["drawdown_pct"]
    if _limit_is_unknown(lim_dd):
        checks.append(Check("drawdown_pct", _fmt_pct(dd), lim_dd, UNKNOWN))
    elif dd is None:
        checks.append(Check("drawdown_pct", None, lim_dd, UNKNOWN))
    else:
        st = "breach" if dd > float(lim_dd) else "ok"
        checks.append(Check("drawdown_pct", round(dd, 4), lim_dd, st))
        if st == "breach":
            breaches.append("drawdown_pct")

    # Daily PnL (loss = negative %)
    lim_daily = limits.get("max_daily_loss_pct", limits.get("max_daily_loss"))
    daily = metrics["daily_pnl_pct"]
    if _limit_is_unknown(lim_daily):
        checks.append(Check("daily_pnl_pct", _fmt_pct(daily), lim_daily, UNKNOWN))
    elif daily is None:
        checks.append(Check("daily_pnl_pct", None, lim_daily, UNKNOWN))
    else:
        max_loss = float(lim_daily)
        st = "breach" if daily < -max_loss else "ok"
        checks.append(Check("daily_pnl_pct", round(daily, 4), lim_daily, st))
        if st == "breach":
            breaches.append("daily_pnl_pct")

    # Exposure per asset
    lim_exp = limits.get("max_exposure_per_asset_pct")
    exposures = exposure_by_asset(positions, metrics["equity"])
    if not exposures:
        if _limit_is_unknown(lim_exp):
            checks.append(Check("max_exposure_per_asset", None, lim_exp, UNKNOWN))
        else:
            checks.append(Check("max_exposure_per_asset", None, lim_exp, "ok"))
    else:
        max_exp = max(exposures.values())
        worst_asset = max(exposures, key=lambda a: exposures[a])
        if _limit_is_unknown(lim_exp):
            checks.append(
                Check(
                    "max_exposure_per_asset",
                    {"asset": worst_asset, "pct": round(max_exp, 4)},
                    lim_exp,
                    UNKNOWN,
                )
            )
        else:
            st = "breach" if max_exp > float(lim_exp) else "ok"
            checks.append(
                Check(
                    "max_exposure_per_asset",
                    {"asset": worst_asset, "pct": round(max_exp, 4)},
                    lim_exp,
                    st,
                )
            )
            if st == "breach":
                breaches.append("max_exposure_per_asset")
        for asset, pct in sorted(exposures.items()):
            if _limit_is_unknown(lim_exp):
                checks.append(Check(f"exposure_{asset}", round(pct, 4), lim_exp, UNKNOWN))
            else:
                st = "breach" if pct > float(lim_exp) else "ok"
                checks.append(Check(f"exposure_{asset}", round(pct, 4), lim_exp, st))

    # Max position size
    lim_pos = limits.get("max_position_size")
    if _limit_is_unknown(lim_pos):
        max_sz = _max_position_notional(positions)
        checks.append(Check("max_position_size", max_sz, lim_pos, UNKNOWN))
    else:
        max_sz = _max_position_notional(positions)
        lim_f = float(lim_pos)
        if max_sz is None:
            checks.append(Check("max_position_size", None, lim_pos, UNKNOWN))
        else:
            st = "breach" if max_sz > lim_f else "ok"
            checks.append(Check("max_position_size", max_sz, lim_pos, st))
            if st == "breach":
                breaches.append("max_position_size")

    # Stop loss
    sl_req = limits.get("stop_loss_required")
    if sl_req is UNKNOWN or sl_req is None:
        checks.append(Check("stop_loss_required", _stop_loss_summary(positions), sl_req, UNKNOWN))
    elif sl_req in (True, "yes", "true", "True"):
        missing = [p for p in positions if not _has_stop_loss(p)]
        if not positions:
            checks.append(Check("stop_loss_required", "no_positions", True, "ok"))
        elif missing:
            checks.append(Check("stop_loss_required", len(missing), True, "breach"))
            breaches.append("stop_loss_required")
        else:
            checks.append(Check("stop_loss_required", 0, True, "ok"))
    else:
        checks.append(Check("stop_loss_required", "not_required", sl_req, "ok"))

    # MAIN floor
    main_floor = limits.get("main_floor")
    main_bal = metrics["main_balance"]
    if _limit_is_unknown(main_floor):
        checks.append(Check("main_balance", main_bal, main_floor, UNKNOWN))
    elif main_bal is None:
        checks.append(Check("main_balance", None, main_floor, UNKNOWN))
    else:
        floor = float(main_floor)
        st = "breach" if main_bal < floor else "ok"
        checks.append(Check("main_balance", main_bal, main_floor, st))
        if st == "breach":
            breaches.append("main_balance")

    # Bag1 / Bag6
    for bag, lim_key in (("bag1", "bag1_limit_distance"), ("bag6", "bag6_limit_distance")):
        info = bag_info(state, bag)
        lim_val = limits.get(lim_key, limits.get(f"{bag}_limit"))
        margin = info.get("margin")
        dist = info.get("distance_to_limit")
        payload = {
            "margin": margin,
            "distance_to_limit": dist,
            "limit_from_state": info.get("limit"),
        }
        if _limit_is_unknown(lim_val):
            checks.append(Check(f"{bag}_margin", payload, lim_val, UNKNOWN))
        elif dist is None and margin is None:
            checks.append(Check(f"{bag}_margin", payload, lim_val, UNKNOWN))
        else:
            use_dist = dist if dist is not None else margin
            st = "breach" if use_dist is not None and use_dist < float(lim_val) else "ok"
            if use_dist is None:
                st = UNKNOWN
            checks.append(Check(f"{bag}_margin", payload, lim_val, st))
            if st == "breach":
                breaches.append(f"{bag}_margin")

    # Heartbeat / data age
    hb_ts = _parse_ts(_first(state, "heartbeat_ts", "heartbeat_at", "last_heartbeat"))
    if hb_ts is None:
        hb_ts = _parse_ts(_get_nested(state, "meta", "heartbeat_ts"))
    data_ts = _parse_ts(_first(state, "data_ts", "market_data_ts", "last_data_ts"))
    if data_ts is None:
        data_ts = _parse_ts(_get_nested(state, "meta", "data_ts"))

    hb_age = _minutes_ago(hb_ts, now)
    data_age = _minutes_ago(data_ts, now)

    checks.append(Check("heartbeat_age_minutes", _fmt_age(hb_age), limits.get("heartbeat_max_minutes"), "ok"))
    checks.append(Check("data_age_minutes", _fmt_age(data_age), limits.get("stale_data_max_minutes"), "ok"))

    lim_hb = limits.get("heartbeat_max_minutes")
    if not _limit_is_unknown(lim_hb) and hb_age is not None:
        st = "breach" if hb_age > float(lim_hb) else "ok"
        checks[-2] = Check("heartbeat_age_minutes", round(hb_age, 2), lim_hb, st)
        if st == "breach":
            breaches.append("heartbeat_stale")

    lim_data = limits.get("stale_data_max_minutes")
    if not _limit_is_unknown(lim_data) and data_age is not None:
        st = "breach" if data_age > float(lim_data) else "ok"
        checks[-1] = Check("data_age_minutes", round(data_age, 2), lim_data, st)
        if st == "breach":
            breaches.append("data_stale")

    overall = "breach" if breaches else "ok"
    if not state:
        overall = UNKNOWN
    elif any(c.status == UNKNOWN for c in checks) and not breaches:
        if overall == "ok":
            overall = UNKNOWN

    stale = False
    if breaches and any(n.endswith("_stale") for n in breaches):
        stale = True
    if not breaches:
        for c in checks:
            if c.name in ("heartbeat_age_minutes", "data_age_minutes") and c.status == "breach":
                stale = True
                overall = "stale"
                break

    if breaches and not stale:
        overall = "breach"
    elif breaches and stale:
        overall = "stale"

    return checks, breaches, overall


def _fmt_pct(v: float | None) -> Any:
    return round(v, 4) if v is not None else None


def _fmt_age(v: float | None) -> Any:
    return round(v, 2) if v is not None else None


def _max_position_notional(positions: list[dict[str, Any]]) -> float | None:
    best: float | None = None
    for p in positions:
        n = _num(_first(p, "notional_usd", "size_usd", "value_usd"))
        if n is None:
            size = _num(_first(p, "size", "qty"))
            price = _num(_first(p, "mark_price", "price"))
            if size is not None and price is not None:
                n = abs(size * price)
        if n is None:
            continue
        best = n if best is None else max(best, n)
    return best


def _has_stop_loss(p: dict[str, Any]) -> bool:
    if _first(p, "stop_loss", "has_stop_loss", "sl_set") in (True, 1, "yes"):
        return True
    if _num(_first(p, "stop_price", "sl_price")) is not None:
        return True
    return False


def _stop_loss_summary(positions: list[dict[str, Any]]) -> Any:
    if not positions:
        return "no_positions"
    missing = sum(1 for p in positions if not _has_stop_loss(p))
    return {"positions": len(positions), "missing_sl": missing}


def build_status_line(
    overall: str,
    checks: list[Check],
    breaches: list[str],
    metrics: dict[str, float | None],
) -> str:
    if overall == "breach" or (breaches and overall != "stale"):
        names = ",".join(breaches) if breaches else "breach"
        return f"BREACH {names}"
    if overall == "stale":
        return f"STALE {','.join(breaches) or 'data'}"
    if overall == UNKNOWN:
        dd = metrics.get("drawdown_pct")
        daily = metrics.get("daily_pnl_pct")
        dd_s = f"{dd:.1f}%" if dd is not None else "?"
        daily_s = f"{daily:.1f}%" if daily is not None else "?"
        return f"UNKNOWN dd={dd_s} daily={daily_s}"
    dd = metrics.get("drawdown_pct")
    daily = metrics.get("daily_pnl_pct")
    max_exp_check = next((c for c in checks if c.name == "max_exposure_per_asset"), None)
    max_exp = "?"
    if max_exp_check and isinstance(max_exp_check.value, dict):
        max_exp = f"{max_exp_check.value.get('pct', '?')}%"
    elif max_exp_check and max_exp_check.value is not None:
        max_exp = f"{max_exp_check.value}%"
    dd_s = f"{dd:.1f}%" if dd is not None else "?"
    daily_s = f"{daily:.1f}%" if daily is not None else "?"
    return f"OK dd={dd_s} daily={daily_s} maxExp={max_exp}"


def maybe_wake(hook: str | None, breaches: list[str]) -> None:
    if not hook or not breaches:
        return
    if not hook.startswith(("http://", "https://")):
        return
    body = json.dumps({"event": "risk_breach", "breaches": breaches}).encode("utf-8")
    req = urllib.request.Request(
        hook,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read(256)
    except (urllib.error.URLError, TimeoutError, OSError):
        pass


def write_outputs(output_dir: Path, payload: dict[str, Any], status_line: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    risk_path = output_dir / "risk.json"
    status_path = output_dir / "status.txt"
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    if len(text.encode("utf-8")) > 5120:
        payload["checks"] = payload["checks"][:50]
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    tmp = risk_path.with_suffix(".tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    tmp.replace(risk_path)
    status_path.write_text(status_line.strip() + "\n", encoding="utf-8")


def resolve_paths(
    limits_path: Path,
    limits: dict[str, Any],
    cli_state: Path | None,
    cli_output: Path | None,
) -> tuple[Path, Path]:
    state = cli_state or Path(
        os.environ.get("TRADE_RISK_STATE_PATH", limits.get("state_path", "/opt/trade-station/var/state.json"))
    )
    out = cli_output or Path(
        os.environ.get("TRADE_RISK_OUTPUT_DIR", limits.get("output_dir", "/var/lib/trade-risk"))
    )
    _ = limits_path
    return state, out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only trade risk monitor")
    parser.add_argument(
        "--limits",
        type=Path,
        default=DEFAULT_LIMITS if DEFAULT_LIMITS.is_file() else DEFAULT_LIMITS.with_name("limits.json.example"),
        help="Path to limits.json",
    )
    parser.add_argument("--state", type=Path, default=None, help="Override trade-station state JSON path")
    parser.add_argument("--output-dir", type=Path, default=None, help="Override output directory")
    parser.add_argument("--dry-run", action="store_true", help="Use bundled fixtures/state_ok.json")
    args = parser.parse_args(argv)

    limits_path = args.limits
    limits = load_limits(limits_path) if limits_path.is_file() else {}

    if args.dry_run:
        fixture = SCRIPT_DIR / "fixtures" / "state_ok.json"
        state = load_state(fixture)
        out_dir = args.output_dir or Path("/tmp/trade-risk-dry-run")
        state_path = fixture
    else:
        state_path, out_dir = resolve_paths(limits_path, limits, args.state, args.output_dir)
        if args.output_dir:
            out_dir = args.output_dir
        state = load_state(state_path)

    now = datetime.now(timezone.utc)
    checks, breaches, overall = run_checks(limits, state, now)
    metrics = account_metrics(state)

    payload = {
        "ts": _iso_now(),
        "ts_tehran": _iso_tehran(),
        "status": overall,
        "state_path": str(state_path),
        "checks": [c.as_dict() for c in checks],
        "breaches": breaches,
    }
    status_line = build_status_line(overall, checks, breaches, metrics)
    write_outputs(out_dir, payload, status_line)

    hook = os.environ.get("TRADE_RISK_WAKE_HOOK") or limits.get("wake_hook")
    if isinstance(hook, str) and hook.strip().lower() in ("", "null", "none"):
        hook = None
    maybe_wake(hook if isinstance(hook, str) else None, breaches)

    return 1 if overall == "breach" else (2 if overall in (UNKNOWN, "stale") else 0)


if __name__ == "__main__":
    sys.exit(main())