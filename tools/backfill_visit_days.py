"""衰减修订 v1 段 1:把历史上"她来过的日子"一次性填进 _visit_days.json。

规则(F 2026-12-22 裁定 2):有聊天记录的时期用确证日;更早的用"当天有住户 hold / grow / 追加"
近似;同一天只算一行。没有聊天记录的家全程近似,到 --until 为止。

默认只出数,不写;加 --apply 才写。可以重复跑:已有的日子不会多,也不会被近似顶掉。

  python tools/backfill_visit_days.py days-from-chat <conversations.db>      # 出确证日(JSON,只读)
  python tools/backfill_visit_days.py plan <家> --buckets <目录> --confirmed <上一步的 JSON> \
         [--until 2026-12-22] [--import-day 2026-07-05] [--apply]

--import-day:账本开始之前、整批导入的那天。桶的 created 落在那天不算她来过。
输出只有日期和数目,没有桶名、没有正文。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from visit_clock import APPROX, CONFIRMED, VisitClock, visit_day  # noqa: E402

_WRITES = {"hold", "grow"}
_STRONG = {"hold_append", "meaning_append"}
_FRONT = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.S)


def days_from_chat(db_path: str) -> dict[str, list[str]]:
    """每家:她在这家房间里发过消息的日子。没归家的房间不算。"""
    db = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    out: dict[str, set[str]] = {}
    try:
        for persona, stamp in db.execute(
            "SELECT c.persona_id, m.timestamp FROM messages m JOIN conversations c ON c.conv_id = m.conv_id "
            "WHERE m.role = 'user' AND c.persona_id IS NOT NULL"
        ):
            text = str(stamp).replace("Z", "+00:00")
            # 聊天库存的是 UTC;没带时区的补上,不然会被当成洛杉矶时间。
            if not re.search(r"[+-]\d{2}:\d{2}$", text):
                text += "+00:00"
            out.setdefault(persona, set()).add(visit_day(text).isoformat())
    finally:
        db.close()
    return {persona: sorted(days) for persona, days in out.items()}


def _jsonl(path: str):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def approx_days(buckets: str, import_days: set[str]) -> set[str]:
    days: set[str] = set()
    first: str | None = None
    for event in _jsonl(os.path.join(buckets, "_ledger", "events.jsonl")):
        stamp = event.get("recorded_at")
        if not stamp:
            continue
        day = visit_day(stamp).isoformat()
        first = min(first or day, day)
        if event.get("event_type") == "TraceCreated" and (event.get("payload") or {}).get("source_tool") in _WRITES:
            days.add(day)
    for event in _jsonl(os.path.join(buckets, "_ledger", "citations.jsonl")):
        payload = event.get("payload") or {}
        stamp = event.get("recorded_at") or payload.get("at")
        if stamp and event.get("event_type") == "StrongSignal" and payload.get("kind") in _STRONG:
            days.add(visit_day(stamp).isoformat())
    # 账本开始之前:看桶自己的 created。
    for folder in ("dynamic", "permanent", "archive"):
        for root, _dirs, names in os.walk(os.path.join(buckets, folder)):
            for name in names:
                if not name.endswith(".md"):
                    continue
                with open(os.path.join(root, name), encoding="utf-8", errors="replace") as handle:
                    head = _FRONT.match(handle.read())
                created = head and re.search(r"^created:\s*['\"]?([^'\"\r\n]+)", head[1], re.M)
                if not created:
                    continue
                try:
                    day = visit_day(created[1].strip()).isoformat()
                except ValueError:
                    continue
                if (first is None or day < first) and day not in import_days:
                    days.add(day)
    return days


def build_plan(buckets: str, confirmed: list[str], until: str | None, import_days: set[str]) -> dict:
    confirmed = sorted(set(confirmed))
    approx = approx_days(buckets, import_days)
    if confirmed:
        approx = {d for d in approx if d < confirmed[0]}
    elif until:
        approx = {d for d in approx if d <= until}
    return {"confirmed": confirmed, "approx": sorted(approx),
            "total": len(set(confirmed) | approx)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    chat = sub.add_parser("days-from-chat")
    chat.add_argument("db")
    plan = sub.add_parser("plan")
    plan.add_argument("persona")
    plan.add_argument("--buckets", required=True)
    plan.add_argument("--confirmed", required=True, help="days-from-chat 出的 JSON 文件,- 表示从标准输入读")
    plan.add_argument("--until")
    plan.add_argument("--import-day", action="append", default=[])
    plan.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    if args.mode == "days-from-chat":
        print(json.dumps(days_from_chat(args.db)))
        return 0

    text = sys.stdin.read() if args.confirmed == "-" else Path(args.confirmed).read_text(encoding="utf-8")
    found = json.loads(text)
    result = build_plan(args.buckets, found.get(args.persona, []), args.until, set(args.import_day))
    clock = VisitClock(args.buckets)
    before = clock.total()
    print(f"{args.persona}: 确证 {len(result['confirmed'])} + 更早的近似 {len(result['approx'])} "
          f"= {result['total']} 天;现在表里 {before} 天")
    print("近似:", " ".join(result["approx"]))
    print("确证:", " ".join(result["confirmed"]))
    if not args.apply:
        print("只出数,没有写。")
        return 0
    clock.record_days(result["approx"], APPROX, "backfill")
    clock.record_days(result["confirmed"], CONFIRMED, "backfill")
    print(f"写好了:{before} → {clock.total()} 天")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
