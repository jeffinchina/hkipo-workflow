import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hkipo.offer_article_status import current_article
from hkipo.store import StateStore


class OfferArticleStatusTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = StateStore(self.root / 'state.db')
        with self.store.connect() as db:
            self.store._worker_schema(db)
        self.episode = 'offer-test'
        self.rid = '1' * 64
        self.job = self.root / self.rid
        self.job.mkdir()
        (self.job / 'sources').mkdir()
        (self.job / 'sources/manifest.json').write_text('{"documents":[]}')
        self.status = {'status': 'ready_for_delivery', 'request_id': 'current-request', 'source_mode': 'text_first'}
        self.bundle = {'event_id': 'logical-event', 'kind': 'offer', 'article': {
            'title': '当前文章标题', 'blocks': [{'role': 'paragraph', 'text': '当前完整正文', 'fact_ids': []}]}}
        for key, content in [('bundle', self.bundle), ('review', {'decision': 'pass'}), ('quality', {'pass': True})]:
            path = self.job / (key + '.json')
            path.write_text(json.dumps(content))
            self.status[key + '_path'] = str(path)
        self.save()
        self.validation = patch('hkipo.offer_article_status.validate_bundle', return_value={'pass': True})
        self.validator = self.validation.start(); self.addCleanup(self.validation.stop)

    def save(self, state='ready_for_delivery', *, rid=None, request='current-request'):
        (self.job / 'status.json').write_text(json.dumps(self.status))
        payload = {'event': {'event_id': 'logical-event', 'episode_id': self.episode, 'kind': 'offer'},
                   'writer_result': {'status': state, 'request_id': request}}
        self.store.research_run(rid or self.rid, payload, state)

    def check(self):
        return current_article(self.store, self.episode, self.root)

    def test_ready_content_includes_full_text_before_word_qa_without_publication_table(self):
        status, text = self.check()
        self.assertIn('文章已写好并通过内容审核', status)
        self.assertIn('Word排版验收', status)
        self.assertIn('当前文章标题\n\n当前完整正文', text)
        self.assertEqual(self.validator.call_args.kwargs['source_mode'], 'text_first')

    def test_unreviewed_revision_never_exposes_draft(self):
        self.status['status'] = 'revision_pending'; self.save('revision_pending')
        status, text = self.check()
        self.assertIn('独立审核尚未通过', status)
        self.assertIsNone(text)
        self.validator.assert_not_called()

    def test_failed_current_revalidation_never_includes_article(self):
        self.validator.return_value = {'pass': False}
        status, text = self.check()
        self.assertIn('暂无法核实', status)
        self.assertIsNone(text)

    def test_changed_request_cannot_reuse_old_ready_article(self):
        self.status['request_id'] = 'new-request'; self.save()
        status, text = self.check()
        self.assertIn('当前版本', status)
        self.assertIsNone(text)
        self.validator.assert_not_called()

    def test_update_during_verification_omits_old_version(self):
        def changed(*args, **kwargs):
            self.status['request_id'] = 'new-request'
            (self.job / 'status.json').write_text(json.dumps(self.status))
            return {'pass': True}
        self.validator.side_effect = changed
        status, text = self.check()
        self.assertIn('版本正在更新', status)
        self.assertIsNone(text)

    def test_newer_writing_run_wins_over_previous_completed_run(self):
        rid = '2' * 64
        job = self.root / rid; job.mkdir()
        (job / 'status.json').write_text('{"status":"preparing","request_id":"new"}')
        payload = {'event': {'event_id': 'logical-event', 'episode_id': self.episode, 'kind': 'offer'}}
        self.store.research_run(rid, payload, 'writing')
        with self.store.connect() as db:
            db.execute("UPDATE research_runs SET updated_at='2099-01-01' WHERE research_id=?", (rid,))
        status, text = self.check()
        self.assertIn('正在整理正式资料', status)
        self.assertIsNone(text)

    def test_writing_without_checkpoint_and_with_old_ready_checkpoint_is_visible(self):
        self.save('writing')
        (self.job / 'status.json').unlink()
        status, text = self.check()
        self.assertIn('正在写作或独立审核', status)
        self.assertIsNone(text)
        self.save('writing')
        status, text = self.check()
        self.assertIn('正在写作或独立审核', status)
        self.assertIsNone(text)

    def test_stale_release_does_not_hide_current_verified_content(self):
        (self.job / 'release.json').write_text('{"event_id":"logical-event","request_id":"old-request"}')
        status, text = self.check()
        self.assertIn('已写好并通过内容审核', status)
        self.assertIn('当前完整正文', text)
        self.validator.assert_called_once()

    def test_other_episode_does_not_provide_a_manuscript(self):
        status, text = current_article(self.store, 'another-offer', self.root)
        self.assertIn('尚未开写', status)
        self.assertIsNone(text)

    def test_publication_delivery_status_is_visible(self):
        with self.store.connect() as db:
            db.execute('CREATE TABLE publication_runs(research_id TEXT PRIMARY KEY,status TEXT,report TEXT,retry_at REAL)')
            db.execute('INSERT INTO publication_runs VALUES(?,?,?,NULL)', (self.rid, 'delivered', json.dumps({
                'email': {'status': 'confirmed'}, 'draft': {'status': 'already_confirmed'}})))
        status, text = self.check()
        self.assertIn('分析邮件已发送', status)
        self.assertIn('公众号私有草稿已保存', status)
        self.assertIsNotNone(text)
