#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""최상위 고래 30명의 2026-09-01~현재 BTC 롱 비율 복원 (userFunding 1시간 정산).

하이퍼리퀴드 /info `userFunding` 은 지갑별 펀딩 정산 내역을 정산 시각(매시 :00)과
그 시점 포지션 수량(`szi`)까지 돌려줍니다. 펀딩은 열린 포지션에 매시 정산되므로
어떤 시각의 정산 기록이 없으면 그 시각 포지션은 0 입니다. 이 성질로 지갑 30곳의
BTC 포지션을 시간별로 되살려 롱/숏 평가액(수량 × 그 시각 BTC 1h 종가)을 계산합니다.
(12-11 고래 20곳 84일 복원에서 검증한 방식과 같습니다.)

수집은 429를 피하려고 창(window) 크기를 지갑별 응답량에 맞춰 조절하며 진행하고
(무거운 지갑은 3시간, 가벼운 지갑은 며칠씩), 중간에 끊겨도 이어받습니다.

사용 예:
    python3 scripts/restore_top30.py extract --minutes 4    # 수집(이어받기)
    python3 scripts/restore_top30.py build                  # data/top30_snapshots.json 생성
    python3 scripts/restore_top30.py status                 # 진행률
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_URL = "https://api.hyperliquid.xyz/info"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK = os.path.join(ROOT, ".tmp", "top30")
OUT = os.path.join(ROOT, "data", "top30_snapshots.json")
COIN = "BTC"
START_ISO = "2026-09-01T00:00:00"
HOUR_MS = 36e5
PAGE_CAP = 500            # userFunding 한 번에 돌려주는 최대 건수
MAX_WINDOW_H = 168
TARGET_ENTRIES = 430      # 한 번의 응답이 이 정도가 되도록 창 크기를 맞춤
STATE = os.path.join(WORK, "state.json")
MAX_WINDOW_H = 168


def log(msg: str) -> None:
    print(msg, flush=True)


def iso_ms(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


def ms_iso(t: int) -> str:
    return datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def info(payload: dict, attempts: int = 7):
    body = json.dumps(payload).encode("utf-8")
    last = None
    for k in range(attempts):
        try:
            req = urllib.request.Request(
                API_URL, data=body, method="POST",
                headers={"Content-Type": "application/json", "Accept": "application/json",
                         "User-Agent": "whale-monitor-restore/1.0"},
            )
            with urllib.request.urlopen(req, timeout=35) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429 or 500 <= e.code < 600:
                wait = (8 + 6 * k) if e.code == 429 else 1.5 * (2 ** k)
                wait += random.uniform(0, 1.5)
                log(f"  · HTTP {e.code} — {wait:.1f}s 후 재시도({k + 1}/{attempts})")
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last = e
            time.sleep(1.5 * (2 ** k) + random.uniform(0, 0.5))
    raise RuntimeError(f"조회 실패: {last}")


def load_wallets() -> list[str]:
    with open(os.path.join(ROOT, "data", "top30_wallets.json"), encoding="utf-8") as f:
        doc = json.load(f)
    return [str(a).lower() for a in doc.get("wallets") or []]


def load_state() -> dict:
    if os.path.isfile(STATE):
        try:
            with open(STATE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            pass
    return {}


def save_state(st: dict) -> None:
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE)


def data_path(addr: str) -> str:
    return os.path.join(WORK, f"funding_{addr}.jsonl")


def seen_times(addr: str) -> set[int]:
    out = set()
    p = data_path(addr)
    if not os.path.isfile(p):
        return out
    with open(p, encoding="utf-8") as f:
        for line in f:
            try:
                out.add(int(json.loads(line)["t"]))
            except Exception:  # noqa: BLE001
                continue
    return out


def extract(minutes: float) -> int:
    os.makedirs(WORK, exist_ok=True)
    wallets = load_wallets()
    st = load_state()
    end = int(time.time() // 3600 * 3600 * 1000)      # 이번 정각까지만(완결된 시간)
    deadline = time.time() + minutes * 60
    t0 = iso_ms(START_ISO)

    for addr in wallets:
        s = st.setdefault(addr, {"cursor": t0, "window_h": 24, "done": False, "requests": 0})
        if s.get("done"):
            continue
        seen = seen_times(addr)
        reqs = 0
        with open(data_path(addr), "a", encoding="utf-8") as f:
            while s["cursor"] < end:
                if time.time() > deadline:
                    save_state(st)
                    log(f"[time] {addr[:10]}… 커서 {ms_iso(s['cursor'])} · 요청 {reqs}회 저장 후 종료")
                    return 0
                cur = s["cursor"]
                w = int(s.get("window_h") or 24) * int(HOUR_MS)
                hi = min(cur + w, end)
                r = info({"type": "userFunding", "user": addr, "startTime": cur, "endTime": hi})
                reqs += 1
                s["requests"] = s.get("requests", 0) + 1
                r = r if isinstance(r, list) else []
                covered_h = (hi - cur) / HOUR_MS
                density = (len(r) / covered_h) if covered_h > 0 else 0
                last_t = cur - 1
                new = 0
                for it in r:
                    try:
                        t = int(it["time"])
                    except Exception:  # noqa: BLE001
                        continue
                    last_t = max(last_t, t)
                    d = it.get("delta") or {}
                    if d.get("coin") != COIN:
                        continue
                    if t in seen:
                        continue
                    seen.add(t)
                    f.write(json.dumps({"t": t, "szi": float(d.get("szi") or 0)},
                                       separators=(",", ":")) + "\n")
                    new += 1
                f.flush()
                if len(r) >= PAGE_CAP:
                    # 창이 잘렸을 수 있음 → 마지막 시각 다음부터 이어가고 창을 줄입니다
                    s["cursor"] = max(cur + 1, last_t + 1)
                    s["window_h"] = max(1, int(covered_h * 0.6))
                else:
                    s["cursor"] = hi
                    # 응답이 목표 건수에 가깝게 나오도록 다음 창을 조절
                    if density > 0:
                        s["window_h"] = max(1, min(MAX_WINDOW_H, int(TARGET_ENTRIES / density)))
                    else:
                        s["window_h"] = MAX_WINDOW_H
                time.sleep(1.05 + random.uniform(0, 0.25))
            s["done"] = True
            save_state(st)
            log(f"[ok] {addr[:10]}… 요청 {reqs}회 · BTC 정산 {len(seen)}개 · 창 {s['window_h']}h")
    save_state(st)
    log("[all done] 30곳 수집 완료")
    return 0


def status() -> int:
    st = load_state()
    wallets = load_wallets()
    t0, end = iso_ms(START_ISO), int(time.time() // 3600 * 3600 * 1000)
    done = 0
    total_req = 0
    for a in wallets:
        s = st.get(a) or {}
        if s.get("done"):
            done += 1
        total_req += s.get("requests", 0)
    log(f"[status] 완료 {done}/{len(wallets)}곳 · 요청 {total_req}회")
    for a in wallets:
        s = st.get(a) or {}
        if not s:
            continue
        prog = (s["cursor"] - t0) / (end - t0) * 100 if end > t0 else 0
        sl = os.path.getsize(data_path(a)) if os.path.isfile(data_path(a)) else 0
        log(f"  {a[:10]}… {'완료' if s.get('done') else f'{prog:5.1f}%'} "
            f"창 {s.get('window_h')}h · 요청 {s.get('requests')}회 · {sl / 1024:.0f}KB")
    return 0


def btc_hourly(start_ms: int, end_ms: int) -> dict[int, float]:
    """BTC 1시간 종가 (start~end)."""
    out: dict[int, float] = {}
    cur = start_ms
    while cur < end_ms:
        r = info({"type": "candleSnapshot",
                  "req": {"coin": COIN, "interval": "1h", "startTime": cur, "endTime": end_ms}})
        if not isinstance(r, list) or not r:
            break
        for c in r:
            out[int(c["t"])] = float(c["c"])
        nxt = max(int(c["t"]) for c in r) + int(HOUR_MS)
        if nxt <= cur:
            break
        cur = nxt
        if len(r) < 4000:
            break
        time.sleep(0.6)
    return out


def block(long_usd: float, short_usd: float, acc: dict, ok: int, total: int) -> dict:
    tot = long_usd + short_usd
    return {
        "netLongPct": round(long_usd / tot * 100, 2) if tot > 0 else None,
        "longUsd": round(long_usd, 2),
        "shortUsd": round(short_usd, 2),
        "netUsd": round(long_usd - short_usd, 2),
        "accounts": {"long": acc["long"], "short": acc["short"], "flat": acc["flat"]},
        "coverage": {"ok": ok, "total": total},
    }


def build() -> int:
    """data/top30_snapshots.json 생성.

    펀딩 정산은 UTC 매일 00:00(= KST 09:00) 한 번이므로 복원점도 그 시각의 일별 점입니다.
    (그 시각 정산 내역이 없으면 그날 그 시각 포지션은 0)
    1시간 실측 스냅샷은 snapshot.py 가 앞으로 덧붙이며, 이 스크립트는 'src': 'snapshot'
    항목을 지우지 않고 함께 남깁니다.
    """
    wallets = load_wallets()
    t0 = iso_ms(START_ISO)
    now_h = int(time.time() // 3600 * 3600 * 1000)
    px = btc_hourly(t0 - int(HOUR_MS), now_h + int(HOUR_MS))
    log(f"[candles] BTC 1h {len(px):,}봉 · {ms_iso(min(px))} ~ {ms_iso(max(px))}")

    pos: dict[str, dict[int, float]] = {}
    for a in wallets:
        d: dict[int, float] = {}
        p = data_path(a)
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        o = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    d[int(o["t"]) // int(HOUR_MS) * int(HOUR_MS)] = float(o["szi"])
        pos[a] = d
        log(f"  · {a[:10]}… BTC 정산 {len(d):,}개")

    # 정산 시각(UTC 00:00 = KST 09:00)만 모읍니다.
    days = [t for t in sorted(px) if t0 <= t <= now_h and t % 86400000 == 0]
    rows = []
    for t in days:
        lng = sht = 0.0
        acc = {"long": 0, "short": 0, "flat": 0}
        price = px[t]
        for a in wallets:
            szi = pos[a].get(t, 0.0)
            if szi:
                v = abs(szi) * price
                if szi > 0:
                    lng += v
                else:
                    sht += v
            if szi > 0:
                acc["long"] += 1
            elif szi < 0:
                acc["short"] += 1
            else:
                acc["flat"] += 1
        rows.append({"t": t, "long": lng, "short": sht, "acc": acc, "ok": len(wallets)})

    # 기존 파일(1시간 실측 스냅샷)과 합칩니다. 복원 구간 안의 실측 값은 실측을 남깁니다.
    old = {}
    if os.path.isfile(OUT):
        try:
            with open(OUT, encoding="utf-8") as f:
                od = json.load(f)
            if od.get("wallets") == wallets:
                for s in od.get("snapshots") or []:
                    if isinstance(s, dict) and isinstance(s.get("ts"), (int, float)) and s.get("src") == "snapshot":
                        old[int(s["ts"])] = s
        except Exception as e:  # noqa: BLE001
            log(f"[warn] 기존 {os.path.basename(OUT)} 읽기 실패: {e}")

    snaps = []
    for r in rows:
        ts = r["t"]
        snaps.append({
            "ts": ts,
            "iso": ms_iso(ts),
            "btc": block(r["long"], r["short"], r["acc"], r["ok"], len(wallets)),
            "xf": True,
            "src": "funding",
        })
    have = {int(s["ts"]) for s in snaps}
    for ts, s in old.items():
        if ts not in have:
            snaps.append(s)
    snaps.sort(key=lambda s: s["ts"])

    last = snaps[-1] if snaps else None
    doc = {
        "version": 1,
        "updated": ms_iso(int(time.time() * 1000)),
        "scope": COIN,
        "rule": "24h 거래량 $100K 이상 활성 트레이더 중 계좌가치 상위에서 BTC 무기한 포지션 $10K 이상 보유 30곳(2026-12-15 고정)",
        "source": {
            "history": "userFunding 일별 정산 복원 (2026-09-01~, 매일 00:00 UTC = 09:00 KST)",
            "live": "scripts/snapshot.py 가 매시간 실행하며 같은 목록의 실측 스냅샷을 덧붙임",
        },
        "wallets": wallets,
        "count": len(snaps),
        "snapshots": snaps,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    log(f"[write] {OUT} · {len(snaps)}점 · {os.path.getsize(OUT) / 1024:.0f}KB")
    if last:
        b = last["btc"]
        log(f"[최근] {last['iso']} · 롱 {b['netLongPct']}% "
            f"(롱 ${b['longUsd']:,.0f} / 숏 ${b['shortUsd']:,.0f}) · 커버리지 {b['coverage']['ok']}/{b['coverage']['total']}")
    # 일별 요약 몇 개
    daily = [s for s in snaps if int(s["ts"]) % 86400000 == 0]
    for s in daily[:3] + daily[-3:]:
        if s["btc"]["netLongPct"] is not None:
            log(f"  {s['iso'][:10]} 롱 {s['btc']['netLongPct']:.1f}% · 순 {s['btc']['netUsd']/1e6:+.1f}M")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="최상위 고래 30명 2026-09-01~ BTC 롱 비율 복원")
    ap.add_argument("cmd", choices=["extract", "build", "status"])
    ap.add_argument("--minutes", type=float, default=4.0)
    a = ap.parse_args()
    if a.cmd == "extract":
        return extract(a.minutes)
    if a.cmd == "status":
        return status()
    return build()


if __name__ == "__main__":
    sys.exit(main())
