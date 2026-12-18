"""Reserve private WeChat covers for concurrent IPO drafts and their retries."""
from datetime import date
import json
from pathlib import Path
import re

from .delivery import DeliveryError, fingerprint, sha
from .offer_notice import opening_dates
from .render_profile import NEWS_CROP_RATIOS, defaults, validate_cover_info


def _profile(value):
    if not isinstance(value, dict) or set(value) != {'thumb_media_id', 'cover_info'}:
        raise ValueError('Each offer cover needs a permanent media ID and its own crops')
    media = value['thumb_media_id']
    if (not isinstance(media, str) or not media or not media.isprintable()
            or any(c.isspace() for c in media)):
        raise ValueError('Invalid offer cover media ID')
    crop = validate_cover_info(value['cover_info'])
    if not crop or len(crop['crop_percent_list']) != len(NEWS_CROP_RATIOS):
        raise ValueError('Each offer cover needs both wide and square crops')
    return {'thumb_media_id': media, 'cover_info': crop}


def validate_offer_cover_rotation(value):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError('Offer cover rotation requires four covers')
    profiles = [_profile(item) for item in value]
    if len({item['thumb_media_id'] for item in profiles}) != len(profiles):
        raise ValueError('Offer cover rotation needs distinct media IDs')
    return profiles


def _date(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def _frozen_opening_day(release, event):
    try:
        sources = {source['sha256'] for source in event.get('source_hashes', [])}
        if not sources or not release.get('sourcesmanifest_path'):
            return None
        manifest = json.loads(Path(release['sourcesmanifest_path']).read_text())
        days = set()
        for document in manifest['documents']:
            if document.get('sha256') in sources:
                for page in document['pages'][:16]:
                    days.update(opening_dates(page['text']))
        return days.pop().isoformat() if len(days) == 1 else None
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _cover_key(path):
    try:
        if path.suffix.lower() not in {'.jpg', '.jpeg', '.png'} or not 0 < path.stat().st_size <= 10 * 1024 * 1024:
            return None
        return 'file:' + sha(path.read_bytes())
    except OSError:
        return None


class OfferDraftCovers:
    def __init__(self, store, alternate_paths, *, rotation=None):
        self.store = store
        self.rotation = validate_offer_cover_rotation(rotation)
        self.alternates = [Path(path).expanduser().resolve() for path in alternate_paths]
        with store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS offer_draft_covers (
                event_id TEXT PRIMARY KEY, opening_day TEXT, prospectus_day TEXT,
                cover_key TEXT NOT NULL, media_id TEXT, cover_path TEXT)''')
            # Existing six-column reservations stay valid. Snapshot each media
            # ID together with both crop rectangles, even across profile edits.
            db.execute('''CREATE TABLE IF NOT EXISTS offer_draft_cover_profiles (
                cover_key TEXT PRIMARY KEY, payload TEXT NOT NULL)''')

    @staticmethod
    def _snapshot(db, profile):
        key = 'rotation:' + fingerprint(profile)
        db.execute('INSERT OR IGNORE INTO offer_draft_cover_profiles VALUES(?,?)',
                   (key, json.dumps(profile, sort_keys=True)))
        return key

    @staticmethod
    def _reserved(db, row):
        if row['cover_key'].startswith('rotation:'):
            stored = db.execute('SELECT payload FROM offer_draft_cover_profiles WHERE cover_key=?',
                                (row['cover_key'],)).fetchone()
            try:
                profile = _profile(json.loads(stored['payload'])) if stored else None
            except (TypeError, ValueError):
                profile = None
            if (not profile or row['cover_path'] is not None or profile['thumb_media_id'] != row['media_id']
                    or 'rotation:' + fingerprint(profile) != row['cover_key']):
                raise DeliveryError('offer_cover_reserved_profile_changed')
            return profile
        if row['cover_path'] is None:
            return {'thumb_media_id': row['media_id']}
        if _cover_key(Path(row['cover_path'])) != row['cover_key']:
            raise DeliveryError('offer_cover_reserved_asset_changed')
        return {'cover_path': row['cover_path'], 'cover_authorized': True}

    def bind_existing(self, db, event_id, expected_key, index):
        """Record an operator-confirmed cover update inside a caller transaction."""
        if (not db.in_transaction or not self.rotation or type(index) is not int
                or not 0 <= index < len(self.rotation)):
            raise ValueError('Explicit transaction and cover rotation index required')
        profile = self.rotation[index]
        key = self._snapshot(db, profile)
        changed = db.execute('''UPDATE offer_draft_covers SET cover_key=?, media_id=?, cover_path=NULL
            WHERE event_id=? AND cover_key=?''',
            (key, profile['thumb_media_id'], event_id, expected_key)).rowcount
        if changed != 1:
            raise DeliveryError('offer_cover_reservation_changed')
        row = db.execute('SELECT * FROM offer_draft_covers WHERE event_id=?', (event_id,)).fetchone()
        return self._reserved(db, row)

    def _next_profile(self, db, day):
        # The official HK opening date wins. A prospectus date is only a
        # fallback when that issue has no verified opening date.
        peers = db.execute('''SELECT media_id FROM offer_draft_covers
            WHERE COALESCE(opening_day,prospectus_day)=? ORDER BY rowid''', (day,)).fetchall()
        size = len(self.rotation)
        recent = {row['media_id'] for row in peers[-(size - 1):]}
        # Skip a recent ID if the configured order changed during the day.
        for offset in range(size):
            candidate = self.rotation[(len(peers) + offset) % size]
            if candidate['thumb_media_id'] not in recent:
                return candidate
        raise DeliveryError('offer_cover_pool_exhausted')

    def select(self, release, event, default_media_id=None):
        event_id = event['event_id']
        episode_id = event.get('episode_id', '')
        official_episode = re.fullmatch(r'ipo-\d{5}-(\d{4}-\d{2}-\d{2})-[0-9a-f]{12}', episode_id)
        prospectus = _date(official_episode[1]) if official_episode else None
        opening = _frozen_opening_day(release, event)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM offer_draft_covers WHERE event_id=?', (event_id,)).fetchone()
            if previous:
                return self._reserved(db, previous)
            if opening is None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='offer_notices'").fetchone():
                notice = db.execute('SELECT payload FROM offer_notices WHERE episode_id=?', (episode_id,)).fetchone()
                if notice:
                    opening = _date(json.loads(notice['payload']).get('opening_date'))
            if not opening and not prospectus:
                raise DeliveryError('offer_cover_date_unverified')
            if self.rotation:
                profile = self._next_profile(db, opening or prospectus)
                key = self._snapshot(db, profile)
                db.execute('INSERT INTO offer_draft_covers VALUES(?,?,?,?,?,NULL)',
                           (event_id, opening, prospectus, key, profile['thumb_media_id']))
                row = db.execute('SELECT * FROM offer_draft_covers WHERE event_id=?', (event_id,)).fetchone()
                return self._reserved(db, row)
            # An issue may be queued long after another one in the same cohort.
            # Compare both official dates and keep the allocation across retries.
            peers = db.execute('''SELECT cover_key FROM offer_draft_covers
                WHERE opening_day IN (?,?) OR prospectus_day IN (?,?)''',
                (opening, prospectus, opening, prospectus)).fetchall()
            used = {row['cover_key'] for row in peers}
            media_id = default_media_id or defaults().get('thumb_media_id')
            key = 'default'
            path = None
            if key in used:
                for candidate in self.alternates:
                    digest = _cover_key(candidate)
                    if digest and digest not in used:
                        key, path, media_id = digest, str(candidate), None
                        break
                else:
                    raise DeliveryError('offer_cover_pool_exhausted')
            db.execute('INSERT INTO offer_draft_covers VALUES(?,?,?,?,?,?)',
                       (event_id, opening, prospectus, key, media_id, path))
            return {'thumb_media_id': media_id} if path is None else {'cover_path': path, 'cover_authorized': True}
