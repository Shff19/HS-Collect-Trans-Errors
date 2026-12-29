"""Optional synthetic benchmark: python tests/benchmark_organize_repeat.py (no user data)."""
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


def legacy_sync(self, conn, prior):
    """Previous unchanged path: decode every case body, then skip matching versions."""
    for case in self.store.all("case", conn):
        current = prior.get("case:" + case["id"], {}).get("source_case_version")
        if current == case.get("version"):
            continue
        raise RuntimeError("benchmark case changed")


def legacy_items(self, conn, prior):
    return self.store.all("knowledge_item", conn)


def measure(knowledge, legacy):
    samples = []
    for _ in range(3):
        tracemalloc.start()
        start = time.perf_counter()
        if legacy:
            with patch.object(Knowledge, "_sync_cases", legacy_sync), \
                    patch.object(Knowledge, "_ordered_knowledge_items", legacy_items):
                result = knowledge.organize()
        else:
            result = knowledge.organize()
        elapsed = time.perf_counter() - start
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert result["unchanged"]
        samples.append((elapsed, peak))
    return {"median_ms": round(statistics.median(sample[0] for sample in samples) * 1000, 2),
            "peak_python_mib": round(max(sample[1] for sample in samples) / 1024 ** 2, 2)}


def main():
    store = MemoryStore()
    try:
        with store.connect(True) as conn:
            for index in range(600):
                store._put(conn, "case", {
                    "id": f"case-{index}", "status": "pending", "version": 1,
                    "source_lang": "en", "target_lang": "zh", "source_text": f"Source {index}",
                    "translated_text": "译文", "corrected_text": "", "error_type": "mistranslation",
                    "content_type": "news", "error_analysis": "说明", "prevention": "", "evidence": [],
                    "audit_payload": "CASE-" + ("x" * 20000),
                }, f"case-key-{index}")
                store._put(conn, "knowledge_item", {
                    "id": f"extra-{index}", "pair": "en>zh", "source_lang": "en", "target_lang": "zh",
                    "domain": "技术文档", "source_text": f"Extra {index}", "translated_text": "译文",
                    "entry_type": "pattern", "status": "pending", "version": 1, "reviews": [],
                    "classification_manual": True, "taxonomy_code": "accuracy.mistranslation",
                    "unmapped": False, "error_l1": "准确性", "error_l2": "误译",
                    "sources": [{"details": "ITEM-" + ("y" * 12000)}],
                }, f"extra-key-{index}")
        knowledge = Knowledge(store)
        knowledge.organize()
        before = store.all("knowledge_item")
        old = measure(knowledge, True)
        new = measure(knowledge, False)
        assert before == store.all("knowledge_item")
        print(json.dumps({"cases": 600, "extra_knowledge_items": 600, "repeats": 3,
                          "previous_repeat": old, "current_repeat": new, "records_identical": True}, indent=2))
    finally:
        store.connection.close()


if __name__ == "__main__":
    main()
