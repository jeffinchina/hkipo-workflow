"""Independent discovery notices and timetable-based offer reminders."""
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from .delivery import (BeforeArticleDelivery, DEFAULT_RECIPIENT, email_recipients,
                       recipient_target, recipient_header, fingerprint, load_private_config, sha, smtp_send)
from .models import canonical_url
from .offer_article_status import current_article

HONG_KONG = ZoneInfo('Asia/Hong_Kong')
REMINDER_SLOTS = ('07:15', '08:45')
_ROW_DATE = r'(?:\s{0,20}[（(](?:附[註注])?\d+[）)])?[\s.．…:：]{0,250}(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日'
_PUBLIC_OFFER = r'香港公[開开][發发]售(?:及[優优]先[發发]售)?'
_OPENING_DATE = re.compile(r'^' + _PUBLIC_OFFER + r'[：:]?(?:開始|开始)(?:時間|时间)?' + _ROW_DATE, re.MULTILINE)
_CLOSING_DATE = re.compile(r'^截止[辦办]理(?:' + _PUBLIC_OFFER + r'|[認认][購购])?申[請请]登[記记]' + _ROW_DATE, re.MULTILINE)


def opening_dates(text, pattern=_OPENING_DATE):
    # The separate opening of formal application registration often falls on
    # closing day. Match only the timetable row that starts the public offer.
    text = re.sub(r'(?m)^[ \t\u00a0]+', '', text)
    text = re.sub(r'[ \t\u00a0]+', '', text)
    return {date(int(y), int(m), int(d)) for y, m, d in pattern.findall(text)}


def _source_labels(decision, links):
    """Use only the document links already checked against local PDF hashes."""
    names = {'announcement':'正式发售公告', 'prospectus':'招股书'}
    labels = {}
    for item in decision['audit']:
        cover = item.get('cover', {})
        role = cover.get('document_role')
        if not cover.get('pass') or item.get('role_conflict') or role not in names:
            continue
        for evidence in item['official_evidence']:
            if (evidence.get('role') == role and evidence.get('stock_code') == decision['stock_code']
                    and evidence['url'] in links):
                labels[evidence['url']] = names[role]
    return labels


def _official_documents(decision):
    # A confirmed document's identity and link remain usable even when its
    # timetable uses a layout this parser cannot yet understand.
    for entry in decision['audit']:
        cover = entry.get('cover', {})
        if cover.get('pass') is not True or entry.get('role_conflict'):
            continue
        if cover.get('document_role') not in {'announcement', 'prospectus'}:
            continue
        links = {canonical_url(e['url']) for e in entry['official_evidence']
                 if e['role'] == cover['document_role'] and e['stock_code'] == decision['stock_code']}
        if not links:
            continue
        pdf = Path(cover['path']).read_bytes()
        if sha(pdf) != cover['sha256']:
            raise ValueError('classified_document_changed')
        yield pdf, links


def official_timetable(decision):
    import fitz

    dates = set()
    closing_dates = set()
    sources = set()
    for pdf, links in _official_documents(decision):
        with fitz.open(stream=pdf, filetype='pdf') as doc:
            texts = [doc[page].get_text() for page in range(min(16, len(doc)))]
        sources.update(links)
        found = {day for page in texts for day in opening_dates(page)}
        if found:
            dates.update(found)
            closing_dates.update(day for page in texts for day in opening_dates(page, _CLOSING_DATE))
    if len(dates) != 1:
        raise ValueError('missing_or_conflicting_opening_timetable')
    start = dates.pop()
    close = next(iter(closing_dates)) if len(closing_dates) == 1 else None
    return start, close if close is not None and close >= start else None, sorted(sources)


class OfferNotices:
    def __init__(self, store, classification_dir, config_path, enabled_since, *, sender=smtp_send, research_root=None):
        self.store = store
        self.classifications = Path(classification_dir)
        self.config_path = config_path
        self.enabled_since = enabled_since
        self.sender = sender
        self.research_root = research_root
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS offer_notices (
                episode_id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS offer_notice_reminders (
                episode_id TEXT NOT NULL, slot TEXT NOT NULL, due_at REAL NOT NULL,
                expires_at REAL NOT NULL, status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL,
                PRIMARY KEY(episode_id,slot))''')

    def _eligible(self, decision):
        if decision.get('decision') != 'confirmed' or not decision.get('prospectus_public_date'):
            return False
        with self.store.connect() as db:
            live = db.execute('''SELECT e.payload FROM worker_classifications c JOIN events e USING(event_id)
                JOIN jobs j USING(event_id) WHERE c.episode_id=? AND c.event_type='ipo_offer'
                AND c.issuer_type='common_equity' AND e.baseline=0''', (decision['episode_id'],)).fetchall()
        return any(datetime.fromisoformat(json.loads(r['payload'])['discovered_at']) >= self.enabled_since for r in live)

    def _discover(self, today):
        attention = set()
        blocked = set()
        unverified = set()
        visited = set()
        paths = sorted(self.classifications.glob('*.json'), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in paths:
            episode = None
            try:
                decision = json.loads(path.read_text())
                published = decision.get('prospectus_public_date')
                if not published or not today - timedelta(days=7) <= date.fromisoformat(published) <= today:
                    continue
                if not self._eligible(decision):
                    continue
                episode = decision['episode_id']
                if episode in visited:
                    continue
                visited.add(episode)
                with self.store.connect() as db:
                    known = db.execute('SELECT payload,status FROM offer_notices WHERE episode_id=?', (episode,)).fetchone()
                known_payload = json.loads(known['payload']) if known else {}
                if (known_payload.get('classification') == path.name and known_payload.get('opening_date')):
                    continue
                links = sorted({link for _, document_links in _official_documents(decision) for link in document_links})
                if not links:
                    raise ValueError('confirmed_official_offer_documents_missing')
                payload = {'opening_date': None, 'closing_date': None, 'code': decision['stock_code'],
                           'issuer': decision['issuer'], 'sources': links, 'classification': path.name,
                           'source_labels': _source_labels(decision, links)}
                try:
                    opening, closing, timetable_links = official_timetable(decision)
                    payload.update(opening_date=opening.isoformat(),
                                   closing_date=closing.isoformat() if closing else None,
                                   sources=timetable_links)
                except (OSError, ValueError, KeyError, RuntimeError, TypeError):
                    attention.add('offer_timetable_not_verified')
                    blocked.add(episode)
                with self.store.connect() as db:
                    if known and known['status'] in {'confirmed', 'needs_reconciliation'}:
                        # A newer formal timetable may change the scheduled
                        # follow-ups, without reopening the immediate send.
                        db.execute('UPDATE offer_notices SET payload=? WHERE episode_id=?',
                                   (json.dumps(payload, ensure_ascii=False), episode))
                        continue
                    db.execute('''INSERT INTO offer_notices VALUES(?,?,?,?,NULL)
                        ON CONFLICT(episode_id) DO UPDATE SET payload=excluded.payload,status='pending'
                        WHERE offer_notices.status IN ('pending','expired')''',
                        (episode, json.dumps(payload, ensure_ascii=False), 'pending', 0))
            except (OSError, ValueError, KeyError, RuntimeError, TypeError):
                attention.add('offer_discovery_not_verified')
                if episode:
                    blocked.add(episode)
                    unverified.add(episode)
        return sorted(attention), blocked, unverified

    def _send(self, episode, payload, *, late, slot=None, on_opening_day=True):
        key = fingerprint(['offer-opening-notice-v1', episode] if slot is None else
                          ['offer-opening-reminder-v1', episode, payload['opening_date'], slot])
        prior = self.store.delivery(key)
        if prior:
            return 'confirmed' if prior['status'] == 'confirmed' else 'needs_reconciliation'
        try:
            cfg = load_private_config(self.config_path).get('email', {})
            recipients = email_recipients(cfg)
            if not recipients or not all(cfg.get(k) for k in ('smtp_host', 'smtp_port', 'user', 'password')):
                return 'retryable'
            identity = f"{payload['issuer']}（{payload['code']}）"
            msg = EmailMessage(policy=SMTP)
            mid = f'<hkipo-offer-{key}@local.invalid>'
            msg['From'] = cfg['user']
            msg['To'] = recipient_header(recipients)
            unknown_timetable = not payload.get('opening_date')
            msg['Subject'] = (f'【港股招股提醒·{slot}】{identity}' if slot else
                              f'【港股新股发现提醒】{identity}' if unknown_timetable else
                              f'【港股招股提醒{"补发" if late else ""}】{identity}')
            msg['Message-ID'] = mid
            labels = payload.get('source_labels', {})
            sources = '\n'.join((labels[url] + '\n' if url in labels else '') + url for url in payload['sources'])
            if slot:
                status, text = current_article(self.store, episode, self.research_root)
                progress = '当前文章写作情况：' + status
                if text is not None:
                    progress += '\n\n文章全文\n\n' + text
            else:
                progress = ('文章经独立审核后将另行发送。' if unknown_timetable else
                            '新股分析流程已进入处理队列。文章经独立审核后将另行发送。')
            if unknown_timetable:
                facts = f'{identity}：发现港交所正式招股文件，招股日期待核验。'
            else:
                day = payload['opening_date'] if late or not on_opening_day else f"今天（{payload['opening_date']}，香港时间）"
                facts = f'{identity} 的公开招股开始日期为{day}。'
                if payload.get('closing_date'):
                    facts += f"\n香港公开发售截止登记日为 {payload['closing_date']}，券商截单时间以各自通知为准。"
            msg.set_content(f"{facts}\n\n{progress}\n\n港交所正式文件\n{sources}\n")
        except (OSError, ValueError, RuntimeError, TypeError):
            return 'retryable'
        if not self.store.begin_delivery(key, episode, 'offer_opening_reminder_email' if slot else 'offer_opening_email'):
            return 'needs_reconciliation'
        try:
            receipt = self.sender(cfg, msg, recipient_target(recipients))
            if receipt.get('smtp_accepted') is True and receipt.get('message_id') == mid:
                self.store.finish_delivery(key, 'confirmed', {'message_id': mid, 'smtp_accepted': True})
                return 'confirmed'
        except BeforeArticleDelivery:
            if self.store.release_unsent_delivery(key):
                return 'retryable'
        except Exception:
            pass
        return 'needs_reconciliation'

    def _schedule_reminders(self, now):
        # Register future slots as soon as the official opening date is known.
        # On first discovery after a slot's minute, skip it rather than burst
        # historical reminders alongside the immediate notice. Existing pending
        # slots survive restarts and may catch up until the next slot/day end.
        with self.store.connect() as db:
            rows = db.execute('SELECT episode_id,payload FROM offer_notices').fetchall()
            for row in rows:
                payload = json.loads(row['payload'])
                if not payload.get('opening_date'):
                    continue
                opening = date.fromisoformat(payload['opening_date'])
                for index, slot in enumerate(REMINDER_SLOTS):
                    hour, minute = map(int, slot.split(':'))
                    due = datetime(opening.year, opening.month, opening.day, hour, minute, tzinfo=HONG_KONG)
                    expiry = (due.replace(hour=8, minute=45) if index == 0 else
                              due.replace(hour=0, minute=0) + timedelta(days=1))
                    state = 'pending' if now.timestamp() < due.timestamp() + 60 else 'expired'
                    db.execute('''INSERT INTO offer_notice_reminders
                        (episode_id,slot,due_at,expires_at,status) VALUES(?,?,?,?,?)
                        ON CONFLICT(episode_id,slot) DO UPDATE SET due_at=excluded.due_at,
                            expires_at=excluded.expires_at,status=excluded.status,attempts=0,retry_at=NULL
                        WHERE offer_notice_reminders.due_at<>excluded.due_at
                            AND offer_notice_reminders.status<>'needs_reconciliation' ''',
                        (row['episode_id'], slot, due.timestamp(), expiry.timestamp(), state))

    def _fresh_reminder_payload(self, episode, payload):
        # Re-read the current official classification immediately before each
        # fixed reminder. New input hashes produce new filenames; retain the
        # latest same-episode offer decision even when its timetable is missing,
        # rather than silently falling back to an older confirmed schedule.
        json.loads((self.classifications / payload['classification']).read_text())
        selected = None
        paths = sorted(self.classifications.glob('*.json'), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in paths:
            try:
                candidate = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if candidate.get('episode_id') != episode:
                continue
            assignments = candidate.get('assignments', [])
            if assignments and not any(item.get('event_type') == 'ipo_offer' for item in assignments):
                # Follow-up allotment/exception classification files share the
                # episode but are not replacement offer timetables.
                continue
            selected = path, candidate
            break
        if selected is None:
            raise ValueError('offer_classification_missing')
        path, decision = selected
        if (decision.get('decision') != 'confirmed' or decision.get('stock_code') != payload['code']
                or not decision.get('prospectus_public_date')):
            raise ValueError('offer_classification_changed')
        with self.store.connect() as db:
            changes = db.execute('''SELECT e.payload FROM worker_classifications c
                JOIN events e USING(event_id) WHERE c.episode_id=? AND c.issuer_type='common_equity'
                AND c.event_type='ipo_exception' AND c.document_role='exception' AND e.baseline=0''', (episode,)).fetchall()
        if any(re.search(r'延[期遲迟]|撤[回銷销]|終止|终止|取消|withdraw|postpon|delay|terminat|cancel',
                         json.loads(row['payload']).get('title', ''), re.I) for row in changes):
            return None
        opening, closing, sources = official_timetable(decision)
        return {**payload, 'opening_date': opening.isoformat(),
                'closing_date': closing.isoformat() if closing else None, 'sources': sources,
                'classification': path.name, 'source_labels': _source_labels(decision, sources)}

    def _send_due_reminders(self, now, blocked):
        results = []
        with self.store.connect() as db:
            rows = db.execute('''SELECT r.*,n.payload FROM offer_notice_reminders r
                JOIN offer_notices n USING(episode_id) WHERE r.status='pending' AND r.due_at<=?
                AND (r.retry_at IS NULL OR r.retry_at<=?) ORDER BY r.due_at,r.episode_id''',
                (now.timestamp(), now.timestamp())).fetchall()
        for row in rows:
            if now.timestamp() >= row['expires_at']:
                with self.store.connect() as db:
                    db.execute("UPDATE offer_notice_reminders SET status='expired',retry_at=NULL WHERE episode_id=? AND slot=? AND status='pending'",
                               (row['episode_id'], row['slot']))
                continue
            if row['episode_id'] in blocked:
                continue
            payload = json.loads(row['payload'])
            try:
                current = self._fresh_reminder_payload(row['episode_id'], payload)
            except (OSError, ValueError, KeyError, RuntimeError, TypeError):
                results.append({'episode_id': row['episode_id'], 'slot': row['slot'],
                                'status': 'blocked', 'reason': 'offer_reminder_timetable_not_verified'})
                continue
            if current is None:
                with self.store.connect() as db:
                    db.execute("UPDATE offer_notice_reminders SET status='cancelled',retry_at=NULL WHERE episode_id=? AND status='pending'",
                               (row['episode_id'],))
                results.append({'episode_id': row['episode_id'], 'slot': row['slot'],
                                'status': 'cancelled', 'reason': 'offer_postponed_or_withdrawn'})
                continue
            if current != payload:
                with self.store.connect() as db:
                    db.execute('UPDATE offer_notices SET payload=? WHERE episode_id=?',
                               (json.dumps(current, ensure_ascii=False), row['episode_id']))
                self._schedule_reminders(now)
                if current['opening_date'] != payload['opening_date']:
                    continue
            # Another due row may have cancelled this episode during the same
            # cycle. Recheck its durable state before reserving delivery.
            with self.store.connect() as db:
                active = db.execute('SELECT status FROM offer_notice_reminders WHERE episode_id=? AND slot=?',
                                    (row['episode_id'], row['slot'])).fetchone()
            if active['status'] != 'pending':
                continue
            state = self._send(row['episode_id'], current, late=False, slot=row['slot'])
            attempt = row['attempts'] + 1
            retry = now.timestamp() + (60, 300, 900, 1800)[min(attempt, 4)-1] if state == 'retryable' else None
            with self.store.connect() as db:
                db.execute('''UPDATE offer_notice_reminders SET status=?,attempts=?,retry_at=?
                    WHERE episode_id=? AND slot=?''',
                    ('pending' if retry else state, attempt, retry, row['episode_id'], row['slot']))
            results.append({'episode_id': row['episode_id'], 'slot': row['slot'], 'status': state, 'retry_at': retry})
        return results

    def cycle(self, now=None):
        now = now or datetime.now(timezone.utc)
        today = now.astimezone(HONG_KONG).date()
        attention, blocked, unverified = self._discover(today)
        self._schedule_reminders(now)
        with self.store.connect() as db:
            pending = db.execute("SELECT * FROM offer_notices WHERE status='pending' AND (retry_at IS NULL OR retry_at<=?)",
                                 (now.timestamp(),)).fetchall()
        results = []
        for row in pending:
            episode = row['episode_id']
            if episode in unverified:
                continue
            payload = json.loads(row['payload'])
            opening = date.fromisoformat(payload['opening_date']) if payload.get('opening_date') else None
            # Discovery is independent of both date parsing and article state.
            # Dates govern only the separate fixed-morning reminder schedule.
            state = self._send(episode, payload, late=bool(opening and opening < today),
                               on_opening_day=opening == today)
            attempt = row['attempts'] + 1
            retry = now.timestamp() + (60, 300, 900, 1800)[min(attempt, 4)-1] if state == 'retryable' else None
            with self.store.connect() as db:
                db.execute('UPDATE offer_notices SET status=?,attempts=?,retry_at=? WHERE episode_id=?',
                           ('pending' if retry else state, attempt, retry, episode))
            results.append({'episode_id': episode, 'status': state, 'retry_at': retry})
        results.extend(self._send_due_reminders(now, blocked))
        if any(r.get('reason') == 'offer_reminder_timetable_not_verified' for r in results):
            attention.append('offer_reminder_timetable_not_verified')
        if any(r.get('reason') == 'offer_postponed_or_withdrawn' for r in results):
            attention.append('offer_reminders_cancelled_for_issue_change')
        with self.store.connect() as db:
            if db.execute("SELECT 1 FROM offer_notices WHERE status='needs_reconciliation' LIMIT 1").fetchone():
                attention.append('offer_email_outcome_unconfirmed')
            if db.execute("SELECT 1 FROM offer_notice_reminders WHERE status='needs_reconciliation' LIMIT 1").fetchone():
                attention.append('offer_reminder_outcome_unconfirmed')
            if db.execute("SELECT 1 FROM offer_notices WHERE status='expired' LIMIT 1").fetchone():
                attention.append('offer_email_window_missed')
        return {'results': results, 'attention': attention}
