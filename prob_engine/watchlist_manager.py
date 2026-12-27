import json
import os
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
WATCHLIST_PATH = os.environ.get("WATCHLIST_PATH", "data/watchlist.json")
MIN_SCORE = float(os.environ.get("WATCHLIST_MIN_SCORE", "15.0"))
MAX_WATCHLIST = int(os.environ.get("WATCHLIST_MAX_ITEMS", "30"))
TTL_DAYS = int(os.environ.get("WATCHLIST_TTL_DAYS", "30"))

# 착시·하락·희석·단순 정정 공시가 자동 편입되지 않도록 차단
BLOCK_KEYWORDS = ("하락", "희석", "경보", "악재", "제외", "기재정정", "취소")


def load_watchlist(path: str = WATCHLIST_PATH) -> list[dict]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read().strip()
        if not content:
            return []
        data = json.loads(content)
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"[WARN] {path} 읽기 예외 -> 빈 목록 사용: {e}")
        return []


def save_watchlist(items: list[dict], path: str = WATCHLIST_PATH) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def is_eligible(candidate: dict) -> bool:
    """15점 이상 + 상승 전망 시그널 + 차단 키워드 미포함 검증"""
    score = float(candidate.get("score") or 0)
    signal = str(candidate.get("signal") or "")
    note = str(candidate.get("note") or "")
    report_nm = str(candidate.get("report_nm") or "")

    if score < MIN_SCORE:
        return False
    if "상승" not in signal:
        return False
    combined_text = f"{signal} {note} {report_nm}"
    if any(k in combined_text for k in BLOCK_KEYWORDS):
        return False
    return True


def update_watchlist(candidates: list[dict], path: str = WATCHLIST_PATH) -> dict:
    today = datetime.now(KST)
    today_str = today.strftime("%Y-%m-%d")
    cutoff_str = (today - timedelta(days=TTL_DAYS)).strftime("%Y-%m-%d")

    existing_map: dict[str, dict] = {}
    expired_count = 0

    for item in load_watchlist(path):
        sc = str(item.get("stock_code", "")).strip().zfill(6)
        if not sc or sc == "000000":
            continue
        is_pinned = item.get("status") == "PINNED"
        last_seen = str(item.get("last_seen") or today_str)
        if not is_pinned and last_seen < cutoff_str:
            expired_count += 1
            continue
        item["stock_code"] = sc
        existing_map[sc] = item

    added = 0
    updated = 0
    skipped = 0

    for c in candidates:
        if not is_eligible(c):
            skipped += 1
            continue
        sc = str(c.get("stock_code", "")).strip().zfill(6)
        if not sc or sc == "000000":
            skipped += 1
            continue

        score = round(float(c.get("score") or 0), 1)
        if sc in existing_map:
            cur = existing_map[sc]
            cur["score"] = max(float(cur.get("score") or 0), score)
            cur["last_seen"] = today_str
            cur["pattern"] = c.get("pattern") or cur.get("pattern", "")
            cur["signal"] = c.get("signal") or cur.get("signal", "")
            if c.get("rcept_no"):
                cur["rcept_no"] = str(c["rcept_no"])
            if c.get("report_nm"):
                cur["report_nm"] = str(c["report_nm"])
            if c.get("note"):
                cur["note"] = str(c["note"])
            updated += 1
        else:
            existing_map[sc] = {
                "stock_code": sc,
                "name": str(c.get("name") or ""),
                "score": score,
                "pattern": str(c.get("pattern") or ""),
                "signal": str(c.get("signal") or ""),
                "first_seen": today_str,
                "last_seen": today_str,
                "rcept_no": str(c.get("rcept_no") or ""),
                "report_nm": str(c.get("report_nm") or ""),
                "note": str(c.get("note") or ""),
                "status": "ACTIVE",
            }
            added += 1

    # PINNED 우선 보존 후 점수 내림차순·최신 갱신일 순 정렬 -> MAX_WATCHLIST(30)개 제한
    pinned = [v for v in existing_map.values() if v.get("status") == "PINNED"]
    active = [v for v in existing_map.values() if v.get("status") != "PINNED"]

    pinned.sort(key=lambda x: (float(x.get("score") or 0), x.get("last_seen", "")), reverse=True)
    active.sort(key=lambda x: (float(x.get("score") or 0), x.get("last_seen", "")), reverse=True)

    cap_for_active = max(0, MAX_WATCHLIST - len(pinned))
    final_list = pinned[:MAX_WATCHLIST] + active[:cap_for_active]
    trimmed = max(0, len(existing_map) - len(final_list))

    save_watchlist(final_list, path)
    return {
        "total": len(final_list),
        "added": added,
        "updated": updated,
        "expired": expired_count,
        "trimmed": trimmed,
        "skipped": skipped,
    }


if __name__ == "__main__":
    stats = update_watchlist([])
    print(f"[Watchlist 정리 완료] {stats}")
