# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dmitrymake
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))
import youtube_solver as solver


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.worker = solver.SolverWorker()
        self.addCleanup(self.worker.close)
        self.popen = subprocess.Popen

    def fake_process(self, code):
        return lambda command, **kwargs: self.popen([sys.executable, "-u", "-c", code], **kwargs)

    def test_round_trips_share_a_process_and_close_reaps_it(self):
        code = "import sys,json\nfor line in sys.stdin:\n print(json.dumps({'type':'result','responses':[json.loads(line)]}),flush=True)"
        with patch.object(solver.subprocess, "Popen", self.fake_process(code)):
            first = json.loads(self.worker.exchange("runtime", '{"input":"one"}'))
            process = self.worker.process
            second = json.loads(self.worker.exchange("runtime", '{"input":"two"}'))
        self.assertIs(process, self.worker.process)
        self.assertEqual(first["responses"][0]["input"], "one")
        self.assertEqual(second["responses"][0]["input"], "two")
        self.worker.close()
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)

    def test_idle_timeout_reaps_worker_and_next_request_restarts(self):
        idle_worker = solver.SolverWorker(idle_timeout=0.08)
        self.addCleanup(idle_worker.close)
        code = "import sys,json\nfor line in sys.stdin:\n print(json.dumps({'type':'result','responses':[json.loads(line)]}),flush=True)"
        with patch.object(solver.subprocess, "Popen", self.fake_process(code)):
            first = json.loads(idle_worker.exchange("runtime", '{"input":"one"}'))
            first_proc = idle_worker.process
            self.assertEqual(first["responses"][0]["input"], "one")
            deadline = time.monotonic() + 2.0
            while idle_worker.process is not None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIsNone(idle_worker.process)
            self.assertIsNotNone(first_proc.poll())
            second = json.loads(idle_worker.exchange("runtime", '{"input":"two"}'))
            second_proc = idle_worker.process
        self.assertEqual(second["responses"][0]["input"], "two")
        self.assertIsNotNone(second_proc)
        self.assertIsNot(first_proc, second_proc)

    def test_activity_extends_idle_timeout_without_restarting(self):
        idle_worker = solver.SolverWorker(idle_timeout=0.15)
        self.addCleanup(idle_worker.close)
        code = "import sys,json\nfor line in sys.stdin:\n print(json.dumps({'type':'result','responses':[json.loads(line)]}),flush=True)"
        with patch.object(solver.subprocess, "Popen", self.fake_process(code)):
            idle_worker.exchange("runtime", '{"n":1}')
            proc = idle_worker.process
            for idx in range(2, 5):
                time.sleep(0.07)
                out = json.loads(idle_worker.exchange("runtime", json.dumps({"n": idx})))
                self.assertEqual(out["responses"][0]["n"], idx)
                self.assertIs(proc, idle_worker.process)

    def test_timeout_kills_worker_and_next_request_can_restart(self):
        with patch.object(solver.subprocess, "Popen", self.fake_process("import time;time.sleep(10)")):
            with self.assertRaises(solver.JsChallengeProviderError):
                self.worker.exchange("runtime", "{}", timeout=0.05)
        self.assertIsNone(self.worker.process)
        code = "import sys\nfor line in sys.stdin:\n print('{\"type\":\"result\",\"responses\":[]}',flush=True)"
        with patch.object(solver.subprocess, "Popen", self.fake_process(code)):
            self.assertEqual(json.loads(self.worker.exchange("runtime", "{}"))["responses"], [])

    def test_bad_output_is_rejected_without_leaking_runtime_details(self):
        for code in ("print('secret-output',flush=True)", "print('{\"type\":\"error\",\"error\":\"secret-output\"}',flush=True)"):
            with self.subTest(code=code), patch.object(solver.subprocess, "Popen", self.fake_process(code)):
                with self.assertRaises(solver.JsChallengeProviderError) as error:
                    self.worker.exchange("runtime", "{}")
                self.assertNotIn("secret-output", str(error.exception))
                self.assertIsNone(self.worker.process)

    @unittest.skipUnless(shutil.which("deno"), "Deno integration runs on the moOde device")
    def test_cached_compilation_has_fresh_globals_and_accepts_solver_updates(self):
        packet = {
            "lib": "const lib = {};", "key": "version-one",
            "core": "function jsc(data){const result={};Function('_result',data.preprocessed_player)(result);return {type:'result',responses:[result.n()]};}",
            "data": {"preprocessed_player": "globalThis.counter=(globalThis.counter||0)+1;_result.n=()=>globalThis.counter;"},
        }
        for _ in range(3):
            output = json.loads(self.worker.exchange(shutil.which("deno"), json.dumps(packet)))
            self.assertEqual(output["responses"], [1])
        packet.update(key="version-two", core=packet["core"].replace("[result.n()]", "[result.n()+10]"))
        output = json.loads(self.worker.exchange(shutil.which("deno"), json.dumps(packet)))
        self.assertEqual(output["responses"], [11])
