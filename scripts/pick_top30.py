#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""하이퍼리퀴드 '최상위 고래 30명' 고정 목록을 고릅니다.

선정 규칙(2026-12-15 확정):
  1) 리더보드(https://stats-data.hyperliquid.xyz/Mainnet/leaderboard)에서 최근 24시간
     거래량(day vlm)이 $100,000 이상인 활성 트레이더만 후보로 둡니다.
  2) 후보를 계좌가치(accountValue) 내림차순으로 훑으며 `clearinghouseState`를 조회해
     현재 BTC 무기한 포지션을 실제로 보유한 지갑을 위에서부터 30곳 채웁니다.
     (금고·현물 대기 계좌처럼 BTC 포지션이 없는 계좌는 제외)
  3) 목록은 한 번 정하면 고정합니다(지표를 과거와 같은 모집단으로 비교하기 위해).

결과는 data/top30_wallets.json 에 저장합니다({wallets:[...], meta:{...}}).

사용 예:
    python3 scripts/pick_top30.py                 # 30곳 선정 → data/top30_wallets.json
    python3 scripts/pick_top30.py --dry-run       # 파일 쓰기 없이 결과만 출력
"""
from __future__ import annotations

import argparse
import json
import os
import random
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_URL = "https://api.hyperliquid.xyz/info"
LB_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
SCOPE = "BTC"
MIN_DAY_VLM = 100_000
MIN_BTC_POS = 10_000        # BTC 포지션 평가액이 이보다 작으면 '실제 보유'로 보지 않음(먼지·정리된 계좌 제외)
TARGET = 30
MAX_CANDIDATES = 260
SPACING_SEC = 0.3
MAX_ATTEMPTS = 5
TIMEOUT_SEC = 25


def log(msg: str) -> None:
    print(msg, flush=True)


def repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "whale-monitor-pick/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def post_info(payload: dict):
    body = json.dumps(payload).encode("utf-8")
    last = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            req = urllib.request.Request(
                API_URL, data=body, method="POST",
                headers={"Content-Type": "application/json", "Accept": "application/json",
                         "User-Agent": "whale-monitor-pick/1.0"},
            )
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429 or 500 <= e.code < 600:
                wait = 2.0 * (2 ** attempt) + random.uniform(0, 1)
                log(f"  · HTTP {e.code} — {wait:.1f}s 후 재시도")
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last = e
            time.sleep(1.5 * (2 ** attempt) + random.uniform(0, 0.5))
    raise RuntimeError(f"조회 실패: {last}")


def day_perf(row: dict) -> dict:
    for k, v in row.get("windowPerformances") or []:
        if k == "day":
            return v or {}
    return {}


def num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def btc_position(state: dict) -> dict:
    """BTC 무기한 포지션(수량·평가액)만 돌려줍니다."""
    for item in state.get("assetPositions") or []:
        p = (item or {}).get("position") or item or {}
        if str(p.get("coin") or "").upper() != SCOPE:
            continue
        szi = num(p.get("szi"))
        if szi == 0:
            continue
        value = abs(num(p.get("positionValue")))
        if value == 0:
            value = abs(szi) * num(p.get("entryPx"))
        return {"szi": szi, "value": value, "entry": num(p.get("entryPx"))}
    return {"szi": 0.0, "value": 0.0, "entry": 0.0}


def main() -> int:
    ap = argparse.ArgumentParser(description="최상위 고래 30명 고정 목록 선정")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=MAX_CANDIDATES,
                    help="계좌가치 상위 몇 곳까지 훑을지(기본 260)")
    args = ap.parse_args()

    lb = get_json(LB_URL)
    rows = lb.get("leaderboardRows") or []
    cands = []
    for r in rows:
        vlm = num(day_perf(r).get("vlm"))
        if vlm <= MIN_DAY_VLM:
            continue
        cands.append({
            "address": str(r.get("ethAddress") or "").lower(),
            "accountValue": num(r.get("accountValue")),
            "dayVlm": vlm,
        })
    cands = [c for c in cands if c["address"].startswith("0x") and len(c["address"]) == 42]
    cands.sort(key=lambda c: -c["accountValue"])
    log(f"[leaderboard] 활성(24h vlm > ${MIN_DAY_VLM:,}) 후보 {len(cands):,}곳 · 계좌가치 상위부터 조회")

    picked = []
    scanned = 0
    for c in cands[: args.limit]:
        if len(picked) >= TARGET:
            break
        scanned += 1
        try:
            st = post_info({"type": "clearinghouseState", "user": c["address"]})
        except Exception as e:  # noqa: BLE001
            log(f"[fail] {c['address']} — {e}")
            time.sleep(SPACING_SEC)
            continue
        time.sleep(SPACING_SEC + random.uniform(0, 0.08))
        pos = btc_position(st if isinstance(st, dict) else {})
        st_account = num(((st or {}).get("marginSummary") or {}).get("accountValue"))
        mark = ""
        if pos["value"] >= MIN_BTC_POS:
            picked.append({
                "address": c["address"],
                "accountValue": round(c["accountValue"], 2),
                "stateAccountValue": round(st_account, 2),
                "dayVlm": round(c["dayVlm"], 2),
                "btcSzi": pos["szi"],
                "btcValue": round(pos["value"], 2),
            })
            mark = f"  ✔ BTC {'롱' if pos['szi'] > 0 else '숏'} ${pos['value']:,.0f}"
        if scanned <= 12 or mark:
            log(f"[{len(picked):2d}/{TARGET}] {c['address'][:12]}… 가치 ${c['accountValue']:,.0f}"
                f" · 24h ${c['dayVlm']:,.0f}{mark}")

    if len(picked) < TARGET:
        log(f"[warn] {scanned}곳을 훑어 {len(picked)}곳만 찾았습니다.")

    now = datetime.now(timezone.utc)
    doc = {
        "version": 1,
        "pickedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rule": "24h 거래량 $100K 이상 활성 트레이더 중 계좌가치 상위에서 BTC 무기한 포지션 $10K 이상 보유 30곳(고정)",
        "scope": SCOPE,
        "wallets": [p["address"] for p in picked],
        "details": picked,
    }
    log(f"[picked] {len(picked)}곳 · BTC 노출 ${sum(p['btcValue'] for p in picked):,.0f}")
    if args.dry_run:
        log("[dry-run] 파일을 쓰지 않았습니다.")
        return 0
    out = os.path.join(repo_root(), "data", "top30_wallets.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")
    log(f"[write] {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
