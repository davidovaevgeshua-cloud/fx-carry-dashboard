#!/usr/bin/env python3
"""
Котировки валютных фьючерсов из MOEX ISS (без ключей) → data/fx.json.

Каждый запуск:
1. Снимок секции FORTS: два ближайших квартальных Si и CR, вечные USDRUBF и CNYRUBF
   (bid, ask, последняя/расчётная цена, текущий фандинг SWAPRATE).
2. История расчётных цен и фандинга вечных фьючерсов за ~140 дней.
   Если история не загрузилась, сохраняется ранее записанная.
3. Справочный спот: CNYRUB_TOM и курс ЦБ по доллару.
4. Пишет data/fx.json и data/status.json.

Запуск: python3 scripts/update_fx.py [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MSK = timezone(timedelta(hours=3))
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "fx.json"
STATUS = ROOT / "data" / "status.json"
ISS = "https://iss.moex.com/iss"
HIST_DAYS = 140

CUR = {
    "usd": {"perp": "USDRUBF", "re": re.compile(r"^Si[HMUZ]\d$")},
    "cny": {"perp": "CNYRUBF", "re": re.compile(r"^CR[HMUZ]\d$")},
}

# iss.moex.com работает на сертификате НУЦ Минцифры (Russian Trusted Root CA),
# которого нет в стандартных хранилищах. Доверяем ему поверх системных корней —
# проверка TLS не отключается.
RU_CA = ROOT / "certs" / "russian_trusted_ca.pem"
SSL_CTX = ssl.create_default_context()
if RU_CA.exists():
    SSL_CTX.load_verify_locations(cafile=str(RU_CA))


def get(url: str, retries: int = 6) -> dict:
    err = None
    for i in range(retries):
        try:
            req = Request(url, headers={"User-Agent": "fx-carry-dashboard/1.0"})
            with urlopen(req, timeout=45, context=SSL_CTX) as r:
                return json.loads(r.read())
        except (URLError, HTTPError, TimeoutError, OSError, json.JSONDecodeError) as e:
            err = e
            if i < retries - 1:
                time.sleep(5 * (i + 1))
    raise RuntimeError(f"ISS недоступен: {url} — {err}")


def table(d: dict, name: str) -> list[dict]:
    blk = d.get(name) or {}
    cols = blk.get("columns", [])
    return [dict(zip(cols, row)) for row in blk.get("data", [])]


def snapshot(today: str) -> dict:
    d = get(f"{ISS}/engines/futures/markets/forts/securities.json"
            "?iss.meta=off&iss.only=securities,marketdata")
    sec = table(d, "securities")
    md = {r["SECID"]: r for r in table(d, "marketdata")}

    def rec(r: dict) -> dict:
        m = md.get(r["SECID"], {})
        return {
            "secid": r["SECID"],
            "exp": str(r.get("LASTTRADEDATE") or "")[:10] or None,
            "bid": m.get("BID"),
            "ask": m.get("OFFER"),
            "last": m.get("LAST") or m.get("SETTLEPRICE") or r.get("PREVSETTLEPRICE"),
            "swaprate": m.get("SWAPRATE"),
            "time": " ".join(x for x in [m.get("TRADEDATE"), m.get("UPDATETIME")] if x) or None,
        }

    out = {}
    for k, c in CUR.items():
        qs = sorted((r for r in sec if c["re"].match(r["SECID"])
                     and str(r.get("LASTTRADEDATE") or "")[:10] > today),
                    key=lambda r: r["LASTTRADEDATE"])[:2]
        perp = next((r for r in sec if r["SECID"] == c["perp"]), None)
        if len(qs) < 2 or not perp:
            raise RuntimeError(f"{k}: не найдены контракты (квартальных {len(qs)}, вечный {'есть' if perp else 'нет'})")
        out[k] = {"perp": rec(perp), "q1": rec(qs[0]), "q2": rec(qs[1])}
    return out


def history(secid: str, frm: str) -> list[list]:
    rows, start = [], 0
    for _ in range(10):
        d = get(f"{ISS}/history/engines/futures/markets/forts/securities/{secid}.json"
                f"?iss.meta=off&from={frm}&start={start}")
        r = table(d, "history")
        rows += r
        start += len(r)
        cur = table(d, "history.cursor")
        if not r or not cur or start >= cur[0].get("TOTAL", 0):
            break
    seen = {}
    for x in rows:
        if x.get("SETTLEPRICE"):
            sr = x.get("SWAPRATE")
            seen[x["TRADEDATE"]] = [x["TRADEDATE"], x["SETTLEPRICE"], None if sr is None else sr]
    return [seen[k] for k in sorted(seen)]


def spot_cny() -> float | None:
    d = get(f"{ISS}/engines/currency/markets/selt/boards/CETS/securities/CNYRUB_TOM.json"
            "?iss.meta=off&iss.only=marketdata")
    m = (table(d, "marketdata") or [{}])[0]
    return m.get("LAST") or m.get("WAPRICE") or m.get("LCURRENTPRICE")


def cbr_usd() -> float | None:
    d = get(f"{ISS}/statistics/engines/currency/markets/selt/rates.json?iss.meta=off")
    for name in d:
        for r in table(d, name):
            if r.get("CBRF_USD_LAST"):
                return r["CBRF_USD_LAST"]
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    now = datetime.now(MSK)
    today = now.strftime("%Y-%m-%d")
    status = {"run_at": now.strftime("%Y-%m-%d %H:%M МСК"), "ok": [], "warn": []}
    prev = json.loads(OUT.read_text()) if OUT.exists() else {}

    inst = snapshot(today)  # без снимка обновлять нечего: ошибка → файл не меняется
    status["ok"].append("снимок: " + ", ".join(v[s]["secid"] for v in inst.values() for s in ("perp", "q1", "q2")))

    frm = (now - timedelta(days=HIST_DAYS)).strftime("%Y-%m-%d")
    hist = {}
    for k, c in CUR.items():
        try:
            hist[k] = history(c["perp"], frm)
            n_sr = sum(1 for x in hist[k] if x[2] is not None)
            status["ok"].append(f"{c['perp']}: история {len(hist[k])} сесс., фандинг в {n_sr}")
            if hist[k] and not n_sr:
                status["warn"].append(f"{c['perp']}: в истории ISS нет SWAPRATE")
        except Exception as e:  # noqa: BLE001
            hist[k] = (prev.get("hist") or {}).get(k, [])
            status["warn"].append(f"{c['perp']}: история не загружена — {e}")

    spot = {}
    for k, fn in (("usd", cbr_usd), ("cny", spot_cny)):
        try:
            spot[k] = fn()
        except Exception as e:  # noqa: BLE001
            spot[k] = None
            status["warn"].append(f"спот {k}: {e}")

    data = {"updated": status["run_at"], "inst": inst, "hist": hist, "spot": spot}
    if a.dry_run:
        print(json.dumps(data, ensure_ascii=False)[:2000])
    else:
        OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        STATUS.write_text(json.dumps(status, ensure_ascii=False, indent=1))
    print(json.dumps(status, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
