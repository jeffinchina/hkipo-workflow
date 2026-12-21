import json
import tempfile
import unittest
import sys
from unittest.mock import patch
from pathlib import Path
from hkipo.writer import write_article, run_codex


class WriterTests(unittest.TestCase):
    def test_prepare_failure_invalidates_old_ready_and_current_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "status.json").write_text(json.dumps({"status": "ready_for_delivery", "bundle_path": "old"}))
            (path / "release.json").write_text('{"old":true}')
            with self.assertRaises(FileNotFoundError):
                write_article({"kind": "offer", "event_id": "new"}, [str(path / "missing.pdf")], path, path / "missing-skill")
            status = json.loads((path / "status.json").read_text())
            self.assertEqual(status["status"], "deferred")
            self.assertNotIn("bundle_path", status)
            self.assertFalse((path / "release.json").exists())
            self.assertEqual(len(list(path.glob("release.previous-*.json"))), 1)

    def fake_cli(self, path, completed=True):
        script = path / "fake-codex"
        script.write_text("#!" + sys.executable + "\n" +
            "import sys,json,pathlib\n"
            "args=sys.argv[1:];sys.stdin.read()\n"
            "dest=pathlib.Path(args[args.index('--output-last-message')+1])\n"
            "dest.write_text(json.dumps({'ok':'yes'}))\n"
            "pathlib.Path('argv.json').write_text(json.dumps(args))\n"
            "print(json.dumps({'type':'thread.started'}))\n" +
            ("print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'{ok:yes}'}}))\n"
             "print(json.dumps({'type':'turn.completed','usage':{}}))\n" if completed else ""))
        script.chmod(0o700)
        return str(script)

    def test_long_review_retains_every_page_native_block_and_independent_transcription(self):
        from hkipo.writer import documents_context, fit_source_prompt
        def doc(name):
            pages = []
            for n in range(1, 501):
                raw = f'原句 {n}，[bbox 8.7,6.5,4.3,2.1] 0.125%'
                pages.append(dict(pdf_page=n, text=raw, native_blocks=[
                    dict(text=raw, bbox=[-2.33, 7.99, 512.0, 765.78])]))
            return dict(document_id=name, pages_total=500, sha256='a'*64, unreadable_pages=[], pages=pages)
        manifest = {'documents':[doc('a'),doc('b')]}
        visual = {('b',500): dict(decision='approved',transcription='转录原文',reason='fixture',reviewer='test')}
        original = documents_context(manifest, visual)
        before = '复核材料\n' + original + '\n额外要求'
        self.assertEqual(fit_source_prompt(before, manifest, visual, limit=len(before)), before)
        short = fit_source_prompt(before, manifest, visual, limit=len(before)-8900)
        self.assertTrue(short.startswith('复核材料\n'))
        self.assertTrue(short.endswith('\n额外要求'))
        self.assertEqual(short.count('转录原文'), 1)
        self.assertEqual(short.count('[-23,80,5120,7658] 原句 '), 1000)
        expanded = short.replace('原文块前的 [x0,y0,x1,y1] 是边界框坐标，每个整数单位为 0.1 PDF 点。\n','')
        expanded = expanded.replace('[-23,80,5120,7658] ', '[bbox -2.3,8.0,512.0,765.8] ')
        self.assertEqual(expanded, before)

    def test_large_source_never_truncates_or_guesses_an_unmarked_section(self):
        from hkipo.writer import documents_context, fit_source_prompt
        manifest = {'documents':[dict(document_id='a',pages_total=1,sha256='b'*64,
            unreadable_pages=[],pages=[dict(pdf_page=1,text='a'*150)])]}
        with self.assertRaisesRegex(ValueError, "exceeds CLI"):
            fit_source_prompt(documents_context(manifest),manifest,limit=100)
        with self.assertRaisesRegex(ValueError, "Cannot identify"):
            fit_source_prompt('unrelated',manifest,limit=4)

    def test_capacity_requires_explicit_terminal_cli_error(self):
        from hkipo.cli_runtime import ModelCapacityError, terminal_model_busy
        busy = "Selected model is at capacity. Please try a different model."
        transient = json.dumps({"type":"error", "message":"Reconnecting... 1/5 ("+busy+")"})+"\n"
        self.assertFalse(terminal_model_busy(transient+json.dumps({"type":"turn.completed"})))
        self.assertFalse(terminal_model_busy(transient+json.dumps({"type":"turn.failed","error":{"message":"unauthorized"}})))
        self.assertFalse(terminal_model_busy(json.dumps({"type":"item.completed","message":busy})))
        self.assertFalse(terminal_model_busy("invalid"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = Path(self.fake_cli(root, completed=False))
            final = json.dumps({"type":"turn.failed","error":{"message":busy}})
            with binary.open('a') as out:
                out.write("print("+repr(final)+")\n")
            with patch("hkipo.writer.quota_gate", return_value={"allowed":True}):
                with self.assertRaises(ModelCapacityError):
                    run_codex("test", {"type":"object"}, root / "run", "review", executable=str(binary), timeout=10)
            self.assertFalse((root/"run"/"review.input-sha256").exists())

    def test_actual_image_argument_and_complete_jsonl_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);image = root / "page.png";image.write_bytes(b"fake-image-fixture")
            binary = self.fake_cli(root)
            with patch("hkipo.writer.quota_gate", return_value={"allowed": True}):
                result = run_codex("test", {"type":"object"}, root / "run", "draft",
                                   images=[image], executable=binary, timeout=10)
            self.assertEqual(result, {"ok":"yes"})
            argv = json.loads((root / "run/argv.json").read_text())
            self.assertEqual(argv[argv.index("--image")+1], str(image.resolve()))
            self.assertIn("--ephemeral", argv)
            self.assertNotIn("resume", argv)
            self.assertTrue(json.loads((root / "run/draft.completion.json").read_text())["success"])

    def test_exit_zero_and_result_without_turn_completed_is_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);binary = self.fake_cli(root, completed=False)
            with patch("hkipo.writer.quota_gate", return_value={"allowed": True}):
                with self.assertRaisesRegex(RuntimeError, "did not complete"):
                    run_codex("test", {"type":"object"}, root / "run", "draft", executable=binary, timeout=10)


class WriterQuotaDeferralTests(unittest.TestCase):
    def test_only_typed_fresh_quota_returns_structured_deferred(self):
        from hkipo.quota import QuotaDeferred, evaluate_limits
        import time
        now = time.time()
        observation = evaluate_limits({'rateLimits': {'limitId': 'codex', 'primary': {
            'windowDurationMins': 300, 'usedPercent': 100, 'resetsAt': now+300}}}, now=now)
        with tempfile.TemporaryDirectory() as tmp, patch('hkipo.writer._write_article', side_effect=QuotaDeferred(observation)):
            status = write_article({'event_id': 'fake'}, [], tmp, '/fake')
            self.assertEqual(status['status'], 'deferred')
            self.assertEqual(status['quota_defer']['retry_at'], now+420)
            self.assertEqual(json.loads((Path(tmp)/'status.json').read_text())['reason'], 'quota_window_exhausted')


if __name__ == "__main__":
    unittest.main()
