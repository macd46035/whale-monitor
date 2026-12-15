#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""고래 모니터 1시간 스냅샷 — 하이퍼리퀴드 고래의 BTC 롱/숏 노출을 기록합니다.

두 목록을 한 번의 실행으로 함께 기록합니다.
  ① data/snapshots.json        — 대시보드 기본 고래 20곳 (index.html DEFAULTS / data/wallets.json)
  ② data/top30_snapshots.json  — '최상위 고래 30명' 고정 목록 (data/top30_wallets.json,
                                  scripts/pick_top30.py 가 선정)

GitHub Actions(.github/workflows/snapshot.yml)가 매시 정각에 실행하고, 결과를 각 파일에
덧붙여 커밋합니다. 대시보드(index.html)는 이 파일을 읽어 체결 복원이 닿지 않는 구간을
실측 스냅샷으로 채웁니다. 두 목록에 겹치는 지갑은 `clearinghouseState` 응답을 한 번만
받아 재사용합니다(20 + 30곳이라도 실제 요청은 중복 제거 후 38곳 안팎).

사용 예:
    python3 scripts/snapshot.py                 # 스냅샷 1회 기록(두 파일)
    python3 scripts/snapshot.py --dry-run       # API 조회·집계만, 파일 쓰기 없음
    python3 scripts/snapshot.py --force         # 30분 중복 방지 창 무시
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_URL = "https://api.hyperliquid.xyz/info"
SCOPE_COINS = ("BTC",)
DEDUPE_SEC = 30 * 60          # 같은 30분 창 안의 중복 스냅샷은 건너뜀
MAX_ENTRIES = 10000           # 보관 상한 (1시간 간격 약 1년 1개월)
SPACING_SEC = 0.35            # 지갑 사이 간격(429 예방)
MAX_ATTEMPTS = 4              # 429/5xx 재시도 횟수
TIMEOUT_SEC = 20

TOP30_WALLETS_FILE = os.path.join("data", "top30_wallets.json")
TOP30_OUT_FILE = os.path.join("data", "top30_snapshots.json")

# index.html 을 읽지 못했을 때만 쓰는 최후 기본값(2026-11-23 기준 대시보드 기본 20곳)
FALLBACK_WALLETS = [
    "0xecb63caa47c7c4e77f60f1ce858cf28dc2b82b00",
    "0x7fdafde5cfb5465924316eced2d3715494c517d1",
    "0x64b766b07362405a9cc19c2226490f3015929da9",
    "0x45d26f28196d226497130c4bac709d808fed4029",
    "0xfc27136e42af1732ddc9ce2605ea9bff1b959d9d",
    "0x8af700ba841f30e0a3fcb0ee4c4a9d223e1efa05",
    "0x92cbb22a9b9fc01da9914c9b39ed904dd61b859c",
    "0x023a3d058020fb76cca98f01b3c48c8938a22355",
    "0xfc667adba8d4837586078f4fdcdc29804337ca06",
    "0xdf954bbe619273a56e0cfa90dad8382195dc7d72",
    "0x519c721de735f7c9e6146d167852e60d60496a47",
    "0x10e14ba2d77263543be1bdb2851b0933ddf4f4bd",
    "0x77eeda199553e33b246e4b4666849b9ad0972902",
    "0x58b27998b4ff896949d5f57466b259e50ee211f3",
    "0xfe7ce058edc7cfcde9ef8262ba51f8d4796ab7ae",
    "0xca4903c207a0df58bf37d4bc8bbc5210726f53c8",
    "0xc926ddba8b7617dbc65712f20cf8e1b58b8598d3",
    "0xe867fbdad3291530e41530301ecb77693850c78e",
    "0x960b6c2c4b1498681b8422eb572a8b3a6aa3f0fc",
    "0xec85bc052ec5b6d6cb2b40f5caa45e39b61a77fe",
]

ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def log(msg: str) -> None:
    print(msg, flush=True)


def repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_wallets(root: str) -> tuple[list[str], str]:
    """대시보드 기본 고래 20곳과 그 출처를 돌려줍니다."""
    wj = os.path.join(root, "data", "wallets.json")
    if os.path.isfile(wj):
        try:
            with open(wj, encoding="utf-8") as f:
                raw = json.load(f)
            items = raw.get("wallets") if isinstance(raw, dict) else raw
            out = []
            for it in items or []:
                addr = it.get("address") if isinstance(it, dict) else it
                if isinstance(addr, str) and ADDR_RE.match(addr.strip()):
                    out.append(addr.strip().lower())
            if out:
                return dedupe(out), "data/wallets.json"
        except Exception as e:  # noqa: BLE001
            log(f"[warn] data/wallets.json 읽기 실패({e}) — index.html 로 대체합니다")

    idx = os.path.join(root, "index.html")
    if os.path.isfile(idx):
        try:
            with open(idx, encoding="utf-8", errors="replace") as f:
                html = f.read()
            m = re.search(r"var\s+DEFAULTS\s*=\s*\[(.*?)\]\s*;", html, re.S)
            if m:
                out = [a.lower() for a in re.findall(r'address\s*:\s*"([^"]+)"', m.group(1))
                       if ADDR_RE.match(a.strip())]
                if out:
                    return dedupe(out), "index.html DEFAULTS"
        except Exception as e:  # noqa: BLE001
            log(f"[warn] index.html 파싱 실패({e})")

    return list(FALLBACK_WALLETS), "built-in fallback"


def load_top30(root: str) -> tuple[list[str], str]:
    """'최상위 고래 30명' 고정 목록(data/top30_wallets.json)을 읽습니다."""
    p = os.path.join(root, TOP30_WALLETS_FILE)
    if not os.path.isfile(p):
        return [], "none"
    try:
        with open(p, encoding="utf-8") as f:
            doc = json.load(f)
        out = []
        for a in doc.get("wallets") or []:
            a = str(a).strip().lower()
            if ADDR_RE.match(a):
                out.append(a)
        return dedupe(out), TOP30_WALLETS_FILE
    except Exception as e:  # noqa: BLE001
        log(f"[warn] {TOP30_WALLETS_FILE} 읽기 실패: {e}")
        return [], "error"


def dedupe(seq: list[str]) -> list[str]:
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def post_info(payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        API_URL, data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "whale-monitor-snapshot/1.0 (+https://github.com/macd46035/whale-monitor)",
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_state(addr: str) -> dict:
    """429/5xx/네트워크 오류는 지수 백오프로 재시도합니다."""
    last = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            data = post_info({"type": "clearinghouseState", "user": addr})
            if not isinstance(data, dict):
                raise ValueError("응답이 객체가 아닙니다")
            return data
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429 or 500 <= e.code < 600:
                wait = (1.5 * (2 ** attempt)) + random.uniform(0, 0.5)
                log(f"  · {addr[:10]}… HTTP {e.code} — {wait:.1f}s 후 재시도")
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last = e
            wait = (1.5 * (2 ** attempt)) + random.uniform(0, 0.5)
            log(f"  · {addr[:10]}… {type(e).__name__} — {wait:.1f}s 후 재시도")
            time.sleep(wait)
    raise RuntimeError(f"{addr} 조회 실패: {last}")


def num(v) -> float:
    try:
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else 0.0
    except (TypeError, ValueError):
        return 0.0


def exposures(state: dict) -> dict:
    """BTC 포지션만 평가액 기준으로 집계합니다(index.html parsePositions 와 같은 규칙)."""
    long_usd = short_usd = 0.0
    btc_long = btc_short = 0.0
    for item in state.get("assetPositions") or []:
        p = (item or {}).get("position") or item or {}
        coin = str(p.get("coin") or "").upper()
        if coin not in SCOPE_COINS:
            continue
        size = num(p.get("szi"))
        if size == 0:
            continue
        value = abs(num(p.get("positionValue")))
        if value == 0:
            value = abs(size) * num(p.get("entryPx"))
        if not value:
            continue
        if size > 0:
            long_usd += value
        else:
            short_usd += value
        if coin == "BTC":
            if size > 0:
                btc_long += value
            else:
                btc_short += value
    return {
        "long": long_usd, "short": short_usd, "net": long_usd - short_usd,
        "btcLong": btc_long, "btcShort": btc_short,
    }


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


def aggregate(wallets: list[str], states: dict) -> dict:
    """지갑 목록 하나의 BTC 집계(롱·숏 평가액, 계좌 수, 커버리지)."""
    long_usd = short_usd = btc_long = btc_short = 0.0
    ok = 0
    acc = {"long": 0, "short": 0, "flat": 0}
    for addr in wallets:
        st = states.get(addr)
        if st is None:
            continue
        ex = exposures(st)
        ok += 1
        long_usd += ex["long"]
        short_usd += ex["short"]
        btc_long += ex["btcLong"]
        btc_short += ex["btcShort"]
        if ex["net"] > 0:
            acc["long"] += 1
        elif ex["net"] < 0:
            acc["short"] += 1
        else:
            acc["flat"] += 1
    return {"btcLong": btc_long, "btcShort": btc_short,
            "long": long_usd, "short": short_usd, "ok": ok, "acc": acc}


def record(path: str, wallets: list[str], ts: int, iso: str, entry: dict,
           extra: dict | None = None, dry_run: bool = False, tag: str = "") -> int:
    """스냅샷 항목을 파일에 덧붙입니다(중복 창·지갑 목록 변경·보관 상한 처리)."""
    doc = {"version": 1, "updated": iso, "wallets": wallets, "scope": "BTC", "snapshots": []}
    if extra:
        doc.update(extra)
    prev_wallets = None
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, list):
                doc["snapshots"] = old
            elif isinstance(old, dict):
                doc.update({k: v for k, v in old.items() if k not in ("snapshots",)})
                doc["snapshots"] = old.get("snapshots") or []
                doc["version"] = 1
                doc["scope"] = "BTC"
                prev_wallets = old.get("wallets") or None
                doc["wallets"] = wallets          # 지갑 목록은 항상 현재 기준으로 갱신
        except Exception as e:  # noqa: BLE001
            log(f"[warn] 기존 {os.path.basename(path)} 을 읽지 못해 새로 씁니다: {e}")
    snapshots = [s for s in doc["snapshots"] if isinstance(s, dict) and isinstance(s.get("ts"), (int, float))]
    snapshots.sort(key=lambda s: s["ts"])

    # 지갑 목록이 바뀌면(예: 10 → 20곳 확장) 예전 목록으로 잰 값은 같은 지표가 아니므로 버리고
    # 새 목록 기준으로 다시 쌓습니다. 대시보드도 목록이 다르면 스냅샷을 합치지 않습니다.
    if prev_wallets is not None and prev_wallets != wallets and snapshots:
        log(f"[reset]{tag} 지갑 목록이 바뀌어({len(prev_wallets)}곳 → {len(wallets)}곳) "
            f"기존 {len(snapshots)}개 스냅샷을 비웁니다.")
        snapshots = []

    last = snapshots[-1] if snapshots else None
    if last and (ts - last["ts"]) < DEDUPE_SEC * 1000:
        gap_min = (ts - last["ts"]) / 60000
        log(f"[skip]{tag} 마지막 스냅샷이 {gap_min:.1f}분 전입니다 — 30분 중복 방지 창 안이라 건너뜁니다."
            " (강제 기록: --force)")
        return 0

    snapshots = [s for s in snapshots if s["ts"] != ts]
    snapshots.append(entry)
    snapshots.sort(key=lambda s: s["ts"])
    if len(snapshots) > MAX_ENTRIES:
        snapshots = snapshots[-MAX_ENTRIES:]
    doc["snapshots"] = snapshots
    doc["updated"] = iso
    doc["count"] = len(snapshots)

    if dry_run:
        log(f"[dry-run]{tag} {len(snapshots)}개 항목 · 파일을 쓰지 않았습니다.")
        return 0

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2, separators=(",", ": "))
        f.write("\n")
    os.replace(tmp, path)
    log(f"[write]{tag} {path} · {len(snapshots)}개 항목")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="하이퍼리퀴드 고래 BTC 노출 1시간 스냅샷")
    ap.add_argument("--dry-run", action="store_true", help="파일을 쓰지 않고 결과만 출력")
    ap.add_argument("--force", action="store_true", help="30분 중복 방지 창 무시")
    ap.add_argument("--out", default=None, help="20곳 출력 파일 경로(기본 data/snapshots.json)")
    ap.add_argument("--top30-out", default=None, help="30곳 출력 파일 경로(기본 data/top30_snapshots.json)")
    args = ap.parse_args()

    root = repo_root()
    out_path = args.out or os.path.join(root, "data", "snapshots.json")
    top30_path = args.top30_out or os.path.join(root, TOP30_OUT_FILE)
    wallets, src = load_wallets(root)
    top30, tsrc = load_top30(root)
    log(f"[wallets] {len(wallets)}곳 · 출처: {src}")
    log(f"[top30]   {len(top30)}곳 · 출처: {tsrc}")

    # 바이낸스 상위 트레이더 롱 비율(data/binance_ls.json)도 같은 실행에서 갱신합니다.
    # 실패해도 고래 스냅샷 기록은 그대로 진행합니다.
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from binance_ls import update_archive  # noqa: PLC0415
        res = update_archive(root, dry_run=args.dry_run)
        log(f"[binance] 갱신 {'있음' if res.get('changed') else '없음'} · {res.get('updated')}")
    except Exception as e:  # noqa: BLE001
        log(f"[warn] 바이낸스 롱 비율 갱신 실패(무시하고 계속): {e}")

    # 두 목록을 합쳐 중복 지갑은 한 번만 조회합니다(20 + 30곳 → 실제 요청 40곳 안팎).
    allw = dedupe(wallets + top30)
    states: dict[str, dict] = {}
    failed: list[str] = []
    for i, addr in enumerate(allw):
        if i:
            time.sleep(SPACING_SEC)
        try:
            states[addr] = fetch_state(addr)
        except Exception as e:  # noqa: BLE001
            failed.append(addr)
            log(f"[fail] {addr} — {e}")

    now = datetime.now(timezone.utc)
    ts = int(now.timestamp() * 1000)
    iso = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts % 1000:03d}Z"

    rc = 0
    if wallets:
        agg = aggregate(wallets, states)
        if agg["ok"] == 0:
            log("[error] 고래 20곳 모든 지갑 조회에 실패해 스냅샷을 만들지 않습니다.")
            rc = 1
        else:
            entry = {
                "ts": ts,
                "iso": iso,
                # btcEth 는 예전 스키마 호환용 필드입니다. 범위가 BTC 뿐이라 btc 와 같은 값이 들어갑니다.
                "btcEth": block(agg["long"], agg["short"], agg["acc"], agg["ok"], len(wallets)),
                "btc": block(agg["btcLong"], agg["btcShort"], agg["acc"], agg["ok"], len(wallets)),
            }
            log(f"[snapshot] {iso} · BTC 롱 {entry['btc']['netLongPct']}% "
                f"(롱 ${agg['btcLong']:,.0f} / 숏 ${agg['btcShort']:,.0f}) · 커버리지 {agg['ok']}/{len(wallets)}"
                + (f" · 실패 {len(failed)}곳" if failed else ""))
            record(out_path, wallets, ts, iso, entry,
                   dry_run=args.dry_run, tag=" [20곳]")

    if top30:
        agg30 = aggregate(top30, states)
        if agg30["ok"] == 0:
            log("[error] 최상위 30곳 모든 지갑 조회에 실패해 top30 스냅샷을 만들지 않습니다.")
            rc = 1
        else:
            entry30 = {
                "ts": ts,
                "iso": iso,
                "btc": block(agg30["btcLong"], agg30["btcShort"], agg30["acc"], agg30["ok"], len(top30)),
                "xf": agg30["ok"] >= len(top30),
                "src": "snapshot",
            }
            log(f"[top30] {iso} · BTC 롱 {entry30['btc']['netLongPct']}% "
                f"(롱 ${agg30['btcLong']:,.0f} / 숏 ${agg30['btcShort']:,.0f}) · 커버리지 {agg30['ok']}/{len(top30)}")
            record(top30_path, top30, ts, iso, entry30,
                   extra={"rule": "24h 거래량 $100K 이상 활성 트레이더 중 계좌가치 상위에서 "
                                  "BTC 무기한 포지션 $10K 이상 보유 30곳(2026-12-15 고정)"},
                   dry_run=args.dry_run, tag=" [30곳]")
    else:
        log("[warn] 최상위 30곳 목록이 없어 top30 스냅샷은 건너뜁니다(data/top30_wallets.json).")

    return rc


if __name__ == "__main__":
    sys.exit(main())
