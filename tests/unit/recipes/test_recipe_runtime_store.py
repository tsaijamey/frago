"""Tests for the stdlib Store used inside isolated recipes."""

import importlib.util
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

# Recipes load this ABI as a standalone stdlib module, without importing frago.
runtime_path = (
    Path(__file__).resolve().parents[3] / "src/frago/recipes/runtime/frago_recipe.py"
)
spec = importlib.util.spec_from_file_location("frago_recipe", runtime_path)
assert spec is not None and spec.loader is not None
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class TestRecipeRuntimeStore(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = runtime.Store(self.root)
        self.target = self.root / "directory.json"

    def test_concurrent_replacements_publish_each_complete_payload(self):
        payloads = [{"text": "甲" * 500}, {"text": "乙" * 4}]
        replace = Path.replace
        ready = threading.Barrier(2, timeout=5)
        published = []
        lock = threading.Lock()

        def publish(tmp, target):
            # Both writes are finished before either replace. Record each version
            # while another thread is prevented from replacing it.
            ready.wait()
            with lock:
                result = replace(tmp, target)
                published.append(json.loads(Path(target).read_text(encoding="utf-8")))
                return result

        with patch.object(Path, "replace", publish):
            with ThreadPoolExecutor(max_workers=2) as executor:
                jobs = [
                    executor.submit(self.store.write_json, payload, "directory.json")
                    for payload in payloads
                ]
                self.assertEqual([job.result(timeout=8) for job in jobs], [self.target, self.target])

        self.assertCountEqual(published, payloads)
        self.assertIn(self.store.read_json("directory.json"), payloads)
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_write_failure_keeps_previous_file_and_cleans_staging(self):
        previous = {"version": "previous"}

        for owner, method in [(os, "fsync"), (Path, "replace")]:
            with self.subTest(method=method):
                self.store.write_json(previous, "directory.json")
                with patch.object(owner, method, side_effect=OSError("write failed")):
                    with self.assertRaisesRegex(OSError, "write failed"):
                        self.store.write_json({"version": "new"}, "directory.json")
                self.assertEqual(self.store.read_json("directory.json"), previous)
                self.assertEqual(list(self.root.iterdir()), [self.target])
