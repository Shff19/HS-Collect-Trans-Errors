"""Optional synthetic benchmark: python tests/benchmark_lead_sync.py (no user data)."""
import json
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collector.knowledge import Knowledge
from test_knowledge_performance import MemoryStore


def measure(knowledge, full_body):
    samples = []
    for _ in range(3):
        tracemalloc.start()
        start = time.perf_counter()
        if full_body:
            with patch.object(knowledge, "_lead_articles", side_effect=lambda conn: knowledge.store.all("article", conn)):
                result = knowledge.organize()
        else:
            result = knowledge.organize()
        elapsed = time.perf_counter() - start
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert result["unchanged"]
        samples.append((elapsed, peak))
    return {"median_ms": round(statistics.median(s[0] for s in samples) * 1000, 2),
            "peak_python_mib": round(max(s[1] for s in samples) / 1024 ** 2, 2)}


def main():
    store = MemoryStore()
    try:
        with store.connect(True) as conn:
            for index in range(300):
                store._put(conn, "article", {"id": f"article-{index}", "status": "lead", "title": f"Source {index}",
                    "url": f"https://example.test/{index}", "content_hash": str(index),
                    "text": "Context text. " * 10000, "structured": [{"candidate": "x" * 100000}]})
        knowledge = Knowledge(store)
        knowledge.organize()
        before = store.all("knowledge_item")
        old = measure(knowledge, True)
        new = measure(knowledge, False)
        assert before == store.all("knowledge_item")
        print(json.dumps({"articles": 300, "repeats": 3, "full_body_reader": old,
                          "excerpt_reader": new, "records_identical": True}, indent=2))
    finally:
        store.connection.close()


if __name__ == "__main__":
    main()
