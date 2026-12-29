"""Trusted local intake, using exactly the same preview and commit as the UI."""
import argparse
import json
import os
import sys
from pathlib import Path

from collector.knowledge import Knowledge
from collector.store import Store
from run import acquire_lock


def main():
    parser = argparse.ArgumentParser(description="知识库导入：默认仅预览，--commit 确认写入。")
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--data", type=Path, default=Path(os.environ.get("TRANSLATION_ERRORS_DATA", Path(__file__).parent / "data")))
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()
    # The running app owns the instance lock; a second writer could interleave with its transactions.
    lock = acquire_lock(args.data.resolve())
    if lock is None:
        print("此数据目录正被运行中的实例使用。请先在工作台中停止，或使用工作台导入。", file=sys.stderr)
        raise SystemExit(1)
    knowledge = Knowledge(Store(args.data))
    try:
        for path in args.files:
            if path.stat().st_size > 20 * 1024 * 1024:
                raise ValueError("每个文件最大 20 MB。")
            preview = knowledge.preview(path.read_bytes(), path.name)
            print(json.dumps({"summary": preview["summary"], "errors": preview["errors"]}, ensure_ascii=False))
            if args.commit:
                print(json.dumps(knowledge.commit(preview["preview_id"]), ensure_ascii=False))
    except (ValueError, OSError) as exc:
        # Show the validation message only; a traceback adds no actionable detail here.
        print("导入失败：" + str(exc), file=sys.stderr)
        raise SystemExit(1)
    finally:
        lock.close()


if __name__ == "__main__":
    main()
