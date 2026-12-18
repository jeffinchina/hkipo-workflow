import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from PIL import Image

from hkipo.delivery import DeliveryError
from hkipo.draft_covers import OfferDraftCovers
from hkipo.store import StateStore


def rotation():
    # Each synthetic 2:1 source has its own square placement.
    return [{'thumb_media_id': f'fixture-{n}', 'cover_info': {'crop_percent_list': [
        {'ratio': '2.35_1', 'x1': '0', 'y1': '0.074468', 'x2': '1', 'y2': '0.925532'},
        {'ratio': '1_1', 'x1': f'0.{n}', 'y1': '0', 'x2': f'0.{n + 5}', 'y2': '1'},
    ]}} for n in range(1, 5)]


class OfferDraftCoverTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = StateStore(self.root / 'state.sqlite3')
        self.default = 'fixture-default-media'
        self.red = self._image('red', (180, 30, 30))
        self.blue = self._image('blue', (30, 30, 180))

    def _image(self, name, color):
        path = self.root / (name + '.png')
        Image.new('RGB', (300, 150), color).save(path)
        return str(path)

    def _issue(self, code, publication_day, opening_day=None, *, trusted=True):
        event_id = hashlib.sha256(f'event:{code}'.encode()).hexdigest()
        source_bytes = f'source:{code}'.encode()
        source = self.root / (code + '.pdf')
        source.write_bytes(source_bytes)
        source_sha = hashlib.sha256(source_bytes).hexdigest()
        event = {
            'event_id': event_id, 'stock_code': code, 'kind': 'offer',
            'episode_id': f'ipo-{code}-{publication_day}-aabbcc112233',
            'source_hashes': [{'sha256': source_sha, 'path': str(source)}],
        }
        release = {'event_id': event_id}
        if opening_day:
            year, month, day = map(int, opening_day.split('-'))
            timetable = f'香港公開發售開始 ...... {year}年{month}月{day}日'
            manifest = self.root / (code + '.manifest.json')
            manifest.write_text(json.dumps({'documents': [{
                'document_id': source_sha[:12], 'sha256': source_sha if trusted else 'bad',
                'path': str(source), 'pages': [{'pdf_page': 1, 'text': timetable}],
            }]}, ensure_ascii=False))
            release['sourcesmanifest_path'] = str(manifest)
        return release, event

    def test_independent_opening_days_keep_the_default_cover(self):
        selector = OfferDraftCovers(self.store, [self.red])
        first = self._issue('01231', '2026-11-25', '2026-11-25')
        second = self._issue('01232', '2026-11-26', '2026-11-26')
        self.assertEqual(selector.select(*first, self.default), {'thumb_media_id': self.default})
        self.assertEqual(selector.select(*second, self.default), {'thumb_media_id': self.default})

    def test_rotation_cycles_in_order_and_uses_opening_date_before_prospectus_date(self):
        profiles = rotation()
        selector = OfferDraftCovers(self.store, [self.red], rotation=profiles)
        events = [self._issue(str(i), '2026-11-25', '2026-11-27') for i in range(12000, 12011)]
        for i, issue in enumerate(events):
            self.assertEqual(selector.select(*issue, self.default), profiles[i % 4])
        # Same publication day but a different verified opening date starts over.
        other = self._issue('12011', '2026-11-25', '2026-11-28')
        self.assertEqual(selector.select(*other), profiles[0])
        # An issue without a verified timetable uses its official prospectus date.
        self.assertEqual(selector.select(*self._issue('12012', '2026-11-27')), profiles[3])
        self.assertEqual(selector.select(*self._issue('12013', '2026-11-25')), profiles[0])

    def test_retry_preserves_original_media_and_crops_despite_reorder_or_config_changes(self):
        selector = OfferDraftCovers(self.store, [], rotation=rotation())
        a, b, c = (self._issue(str(i), '2026-11-25') for i in range(12001, 12004))
        first = selector.select(*a)
        first['cover_info']['crop_percent_list'].clear()
        replacement = rotation()[::-1]
        replacement[-1]['cover_info'] = replacement[0]['cover_info']
        reopened = OfferDraftCovers(StateStore(self.store.dbpath), [], rotation=replacement)
        self.assertEqual(reopened.select(*a), rotation()[0])
        self.assertEqual(reopened.select(*b), replacement[1])
        changed = [replacement[0], replacement[3], replacement[1], replacement[2]]
        next_selector = OfferDraftCovers(self.store, [], rotation=changed)
        # Third configured ID collides with the second reservation.
        self.assertEqual(next_selector.select(*c), changed[3])
        with self.store.connect() as db:
            db.execute("UPDATE offer_draft_cover_profiles SET payload='{}'")
        with self.assertRaisesRegex(DeliveryError, 'offer_cover_reserved_profile_changed'):
            next_selector.select(*a)

    def test_only_confirmed_legacy_rows_are_rebound_atomically(self):
        a, b, c = (self._issue(str(i), '2026-11-25') for i in range(12001, 12004))
        old = OfferDraftCovers(self.store, [self.red])
        before = [old.select(*issue, self.default) for issue in (a, b)]
        selector = OfferDraftCovers(self.store, [], rotation=rotation())
        self.assertEqual([selector.select(*issue) for issue in (a, b)], before)
        with self.assertRaisesRegex(DeliveryError, 'offer_cover_reservation_changed'):
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                selector.bind_existing(db, a[1]['event_id'], 'default', 0)
                selector.bind_existing(db, b[1]['event_id'], 'stale-key', 1)
        self.assertEqual([selector.select(*issue) for issue in (a, b)], before)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('SELECT event_id,cover_key FROM offer_draft_covers ORDER BY rowid').fetchall()
            for i, row in enumerate(rows):
                self.assertEqual(selector.bind_existing(db, *row, i), rotation()[i])
        self.assertEqual([selector.select(*issue) for issue in (a, b, c)], rotation()[:3])
        with self.store.connect() as db:
            db.execute("UPDATE offer_draft_covers SET media_id='tampered' WHERE event_id=?", (a[1]['event_id'],))
        with self.assertRaisesRegex(DeliveryError, 'offer_cover_reserved_profile_changed'):
            selector.select(*a)

    def test_concurrent_reservations_and_retries_never_consume_extra_positions(self):
        selector = OfferDraftCovers(self.store, [], rotation=rotation())
        issues = [self._issue(str(i), '2026-11-25') for i in range(13000, 13012)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda issue: selector.select(*issue), issues * 2))
        self.assertEqual(results[:12], results[12:])
        with self.store.connect() as db:
            rows = db.execute('SELECT media_id FROM offer_draft_covers ORDER BY rowid').fetchall()
            self.assertEqual([r['media_id'] for r in rows], [p['thumb_media_id'] for p in rotation()] * 3)
            self.assertEqual(db.execute('SELECT count(*) FROM offer_draft_cover_profiles').fetchone()[0], 4)

    def test_same_opening_day_with_different_issue_days_allocates_distinct_covers(self):
        selector = OfferDraftCovers(self.store, [self.red, self.blue])
        a = self._issue('01231', '2026-11-25', '2026-11-27')
        b = self._issue('01232', '2026-11-26', '2026-11-27')
        c = self._issue('01233', '2026-11-27', '2026-11-27')
        self.assertEqual(selector.select(*a, self.default), {'thumb_media_id': self.default})
        self.assertEqual(selector.select(*b, self.default), {'cover_path': self.red, 'cover_authorized': True})
        self.assertEqual(selector.select(*c, self.default), {'cover_path': self.blue, 'cover_authorized': True})

    def test_opening_day_and_other_issues_prospectus_day_overlap(self):
        selector = OfferDraftCovers(self.store, [self.red])
        first = self._issue('01231', '2026-11-27')
        second = self._issue('01232', '2026-11-26', '2026-11-27')
        self.assertEqual(selector.select(*first, self.default), {'thumb_media_id': self.default})
        self.assertEqual(selector.select(*second, self.default), {'cover_path': self.red, 'cover_authorized': True})

    def test_restart_and_cover_order_change_preserve_assigned_cover(self):
        first = self._issue('01231', '2026-11-27')
        second = self._issue('01232', '2026-11-27')
        selector = OfferDraftCovers(self.store, [self.red, self.blue])
        selector.select(*first, self.default)
        self.assertEqual(selector.select(*second, self.default)['cover_path'], self.red)

        reopened = OfferDraftCovers(StateStore(self.store.dbpath), [self.blue, self.red])
        release, event = second
        revised = dict(event, research_id='next-reviewed-research')
        self.assertEqual(reopened.select(release, revised, self.default)['cover_path'], self.red)

    def test_duplicate_image_bytes_do_not_supply_another_cover(self):
        duplicate = self.root / 'duplicate.png'
        duplicate.write_bytes(Path(self.red).read_bytes())
        selector = OfferDraftCovers(self.store, [self.red, str(duplicate)])
        selector.select(*self._issue('01231', '2026-11-27'), self.default)
        self.assertEqual(selector.select(*self._issue('01232', '2026-11-27'), self.default)['cover_path'], self.red)
        with self.assertRaisesRegex(DeliveryError, '^offer_cover_pool_exhausted$'):
            selector.select(*self._issue('01233', '2026-11-27'), self.default)

    def test_unlinked_timetable_and_unverified_episode_cannot_assign_a_cover(self):
        selector = OfferDraftCovers(self.store, [self.red])
        release, event = self._issue('01231', 'not-a-date', '2026-11-27', trusted=False)
        with self.assertRaisesRegex(DeliveryError, '^offer_cover_date_unverified$'):
            selector.select(release, event, self.default)
