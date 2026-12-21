"""T-3 修订 1(2026-12-20):把已经 kept 的旧梦一次性补进文件区 梦境书.md。

从这版起,每次 dream_keep(住户调,或她在后台点"保留")成功都会把那晚的梦追加进
<buckets_dir>/files/梦境书.md。这之前留下的梦不在里面,用这个脚本补。

用法(容器里):
    python3 /app/tools/backfill_dream_book_file.py           # 只列不写:列出 kept 的梦和哪些要补
    python3 /app/tools/backfill_dream_book_file.py --write   # 按日期从早到晚追加缺的那些

- 只追加,不改写、不删;和 dream_keep 用同一个追加函数,按标题行查重,重跑不会重复。
- 文件里已经有别的段落(发版后有人 keep 过)时,补的会接在它们后面,这种情况只列模式会提示。
- 只看 dream_book/ 里 keep_status=kept 的;fresh / burned 的不碰。
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from utils import load_config  # noqa: E402
from dream_engine import (  # noqa: E402
    DREAM_BOOK_FILE_NAME,
    append_kept_dream_to_file,
    dream_book_file_has,
    dream_book_file_path,
    list_dream_book_entries,
)


def plan(buckets_dir: str) -> tuple[list[dict], list[dict]]:
    """返回 (全部 kept, 其中文件里还没有的),都按日期从早到晚。"""
    kept = [e for e in list_dream_book_entries(buckets_dir) if e.get("keep_status") == "kept"]
    kept.sort(key=lambda e: str(e["date"]))
    missing = [e for e in kept if not dream_book_file_has(buckets_dir, str(e["date"]))]
    return kept, missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把已 kept 的旧梦补进文件区 梦境书.md")
    parser.add_argument("--write", action="store_true", help="真的追加(不给就只列不写)")
    args = parser.parse_args(argv)

    buckets_dir = str(load_config().get("buckets_dir") or "")
    path = dream_book_file_path(buckets_dir)
    kept, missing = plan(buckets_dir)
    exists = os.path.isfile(path)
    print(f"文件区 {DREAM_BOOK_FILE_NAME}:{'已存在' if exists else '还没有'}")
    print(f"kept 的梦共 {len(kept)} 晚;文件里已有 {len(kept) - len(missing)} 晚;要补 {len(missing)} 晚。")
    for e in kept:
        mark = "要补" if e in missing else "已有"
        print(f"  {e['date']}  {e.get('tone') or '-'} · {e.get('level') or '-'}  正文 {len(e.get('content') or '')} 字  [{mark}]")
    if exists and missing and len(kept) > len(missing):
        print("注意:文件里已经有别的段落,补的会接在后面,日期顺序不会是连着的。")

    if not args.write:
        print("只列不写。要补就加 --write 再跑一次。")
        return 0
    written = 0
    for e in missing:
        if append_kept_dream_to_file(buckets_dir, str(e["date"]), e.get("tone", ""), e.get("level", ""), e.get("content", "")):
            written += 1
    print(f"已追加 {written} 晚。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
