"""只读文本视图：log / list 的人类可读输出。"""
import json

from board import connect, to_iso


def render_log(settings, now, n: int) -> str:
    conn = connect()
    total = conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0]
    lines = [f"累计已发出主动 DM：{total} 条（最近 {n} 条明细如下）"]
    rows = conn.execute("SELECT ts, detail FROM events WHERE kind='send' ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    if not rows:
        lines.append("（还没有真实发送记录）")
    for r in reversed(rows):
        try:
            d = json.loads(r["detail"])
            lines.append(f"- {to_iso(r['ts'], settings)} ids={d.get('ids')} 文本：{d.get('text')}")
        except Exception:
            pass
    closes = conn.execute("SELECT ts, kind, detail FROM events WHERE kind IN ('close','auto_snooze') ORDER BY id DESC LIMIT ?", (max(5, n // 2),)).fetchall()
    if closes:
        lines.append("最近关闭/自动推迟：")
        for r in reversed(closes):
            lines.append(f"- {to_iso(r['ts'], settings)} [{r['kind']}] {r['detail']}")
    errs = conn.execute("SELECT ts, ids, error FROM send_errors ORDER BY id DESC LIMIT 5").fetchall()
    if errs:
        lines.append("最近发送失败：")
        for r in reversed(errs):
            lines.append(f"- {to_iso(r['ts'], settings)} ids={r['ids']} {r['error']}")
    conn.close()
    return "\n".join(lines)


def render_list(settings, now, show_all: bool) -> str:
    conn = connect()
    q = "SELECT * FROM followups" + ("" if show_all else " WHERE status='active'") + " ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, revisit_at, id"
    rows = conn.execute(q).fetchall()
    out = [f"{'全部' if show_all else '活跃'}条目 {len(rows)} 条："]
    for r in rows:
        out.append(f"#{r['id']} [{r['status']}/{r['why']}/{r['contract']}] 下次 {to_iso(r['revisit_at'], settings)} 已发 {r['sends'] or 0} 次 outcome={r['outcome'] or '-'} | {r['subject']}")
    conn.close()
    return "\n".join(out)
