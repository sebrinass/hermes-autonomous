"""心情与兴致：两个数值 + 基线回归 + 白名单加减分（无子串匹配）。"""
import json

from board import kv_get, kv_set

BASELINE_SCORE, BASELINE_INTEREST = 55.0, 45.0
EVENTS = {
    "happy": (7.0, 4.0),
    "fun": (4.0, 10.0),
    "annoyed": (-12.0, -8.0),
    "frustration": (-5.0, -4.0),
    "bored": (-3.0, -3.0),
}
TONES = {
    "high": "心情不错：说话可以轻快一点、稍微多带一点语气，像朋友聊天，但别浮夸。",
    "normal": "心情平常：自然口语，简短舒服。",
    "low": "有点蔫：说话简短平实一点，少发表情和语气词，但正事照样说清楚。",
}


def clamp(x, lo=0.0, hi=100.0) -> float:
    return max(lo, min(hi, float(x)))


def initial(now: float) -> dict:
    return {"score": 60.0, "interest": 50.0, "ts": float(now)}


def load(conn, now: float) -> dict:
    raw = kv_get(conn, "mood_state")
    try:
        d = json.loads(raw) if raw else None
        if isinstance(d, dict) and "score" in d and "interest" in d:
            return {"score": clamp(d["score"]), "interest": clamp(d["interest"]), "ts": float(d.get("ts") or now)}
    except Exception:
        pass
    return initial(now)


def save(conn, st: dict) -> None:
    kv_set(conn, "mood_state", json.dumps({"score": st["score"], "interest": st["interest"], "ts": st["ts"]}))


def advance(st: dict, now: float) -> dict:
    prev_ts = st.get("ts")
    prev_ts = float(now) if prev_ts is None else float(prev_ts)
    dt_h = max(0.0, (float(now) - prev_ts) / 3600.0)
    if dt_h > 0:
        st["score"] += max(-2.0 * dt_h, min(2.0 * dt_h, BASELINE_SCORE - st["score"]))
        st["interest"] += max(-2.0 * dt_h, min(2.0 * dt_h, BASELINE_INTEREST - st["interest"]))
        st["interest"] = min(85.0, st["interest"] + 1.5 * dt_h)
    st["score"], st["interest"], st["ts"] = clamp(st["score"]), clamp(st["interest"]), float(now)
    return st


def band(score: float) -> str:
    return "high" if score >= 68 else ("low" if score <= 40 else "normal")


def interest_band(interest: float) -> str:
    return "high" if interest >= 62 else ("low" if interest < 32 else "normal")


def view(st: dict) -> dict:
    b = band(st["score"])
    return {"score": round(st["score"], 1), "interest": round(st["interest"], 1),
            "band": b, "interest_band": interest_band(st["interest"]), "tone_hint": TONES[b]}


def apply_changes(conn, events, annoyed_closes: int, now: float) -> dict:
    """先回归基线，再加最多 2 个白名单事件（一轮最多扣一次分），以及 annoyed 关闭硬联动。"""
    st = advance(load(conn, now), now)
    applied = []
    neg_used = False
    if isinstance(events, list):
        n = 0
        for ev in events:
            if n >= 2 or not isinstance(ev, dict):
                continue
            code = str(ev.get("code") or "").strip().lower()
            delta = EVENTS.get(code)
            if not delta:
                continue
            if delta[0] < 0 and neg_used:
                continue
            st["score"] = clamp(st["score"] + delta[0])
            st["interest"] = clamp(st["interest"] + delta[1])
            if delta[0] < 0:
                neg_used = True
            applied.append(code)
            n += 1
    for _ in range(max(0, int(annoyed_closes or 0))):
        st["score"] = clamp(st["score"] - 10.0)
        st["interest"] = clamp(st["interest"] - 5.0)
    save(conn, st)
    return st
