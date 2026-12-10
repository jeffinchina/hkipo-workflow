"""Persistent IP-whitelist alerts and read-only token recovery checks.

The publisher supplies explicit delivery authorization. Importing or constructing
this module never sends mail or calls WeChat. Tokens and private configuration
remain in memory; persisted diagnostics contain only validated IPs, hashes, IDs,
bounded error codes, timestamps and states. Successful token access does not
prove which entries are currently stored in the account's whitelist.
"""
from datetime import datetime, timezone
from email.message import EmailMessage
from email.policy import SMTP
import ipaddress
import json
import math
import re
import uuid

from .delivery import (BeforeArticleDelivery, DeliveryError, WeChatClient,
                       email_recipients, fingerprint, load_private_config,
                       recipient_header, recipient_target, sha, smtp_send)


def _timestamp(now):
    if now is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            raise ValueError('Timezone-aware time required')
        return now.astimezone(timezone.utc).timestamp()
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise ValueError('Invalid time')
    return float(now)


def _ips(values):
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set)) or len(values) > 16:
        raise ValueError('Validated IP list required')
    result = set()
    for value in values:
        if not isinstance(value, str) or '%' in value:
            raise ValueError('Validated IP list required')
        result.add(str(ipaddress.ip_address(value)))
    return sorted(result)


def _id(value):
    if value is None:
        return ''
    if (not isinstance(value, str) or not value or len(value) > 128
            or not re.fullmatch(r'[A-Za-z0-9_.:-]+', value)):
        raise ValueError('Invalid associated identifier')
    return value


def _api_error(error):
    code = getattr(error, 'errcode', None)
    if isinstance(code, bool):
        code = None
    if isinstance(code, int) or isinstance(code, str) and re.fullmatch(r'-?\d{1,12}', code):
        return int(code)
    # Legacy clients expose an already-sanitized numeric code in DeliveryError.
    match = re.fullmatch(r'wechat_api_error_(-?\d{1,12})', str(error))
    return int(match[1]) if match else None


class WeChatIPWatch:
    def __init__(self, store, config_path, *, sender=smtp_send,
                 authorized=False, probe_interval=18000,
                 monitor_idle=False, idle_probe_interval=18000, baseline_ips=None):
        if type(authorized) is not bool:
            raise ValueError('Explicit delivery authorization required')
        if type(monitor_idle) is not bool:
            raise ValueError('Explicit idle monitoring flag required')
        if (isinstance(probe_interval, bool) or not isinstance(probe_interval, (int, float))
                or not math.isfinite(probe_interval) or not 1 <= probe_interval <= 18000):
            raise ValueError('IP recovery probe interval must be at most 18000 seconds')
        if (isinstance(idle_probe_interval, bool) or not isinstance(idle_probe_interval, (int, float))
                or not math.isfinite(idle_probe_interval) or not 1 <= idle_probe_interval <= 18000):
            raise ValueError('Idle IP monitoring interval must be at most 18000 seconds')
        self.store = store
        self.config_path = config_path
        self.sender = sender
        self.authorized = authorized
        self.probe_interval = float(probe_interval)
        self.monitor_idle = monitor_idle
        self.idle_probe_interval = float(idle_probe_interval)
        self.baseline_ips = _ips(baseline_ips) if baseline_ips is not None else None
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS wechat_ip_watch (
                episode_id TEXT PRIMARY KEY, account_sha256 TEXT NOT NULL,
                ip_key TEXT NOT NULL, required_ips TEXT NOT NULL,
                status TEXT NOT NULL, opened_at REAL NOT NULL,
                last_seen_at REAL NOT NULL, last_probe_at REAL,
                next_probe_at REAL NOT NULL, recovered_at REAL,
                user_confirmed_at REAL, last_error TEXT NOT NULL,
                notification_status TEXT NOT NULL, notification_retry_at REAL)''')
            db.execute('''CREATE INDEX IF NOT EXISTS wechat_ip_watch_pending
                ON wechat_ip_watch(account_sha256,status,ip_key)''')
            db.execute('''CREATE TABLE IF NOT EXISTS wechat_ip_watch_research (
                episode_id TEXT NOT NULL, research_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                PRIMARY KEY(episode_id,research_id,event_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS wechat_ip_watch_health (
                account_sha256 TEXT PRIMARY KEY, last_probe_at REAL NOT NULL,
                next_probe_at REAL NOT NULL, status TEXT NOT NULL, error TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS wechat_ip_watch_observed (
                account_sha256 TEXT PRIMARY KEY, observed_ips TEXT NOT NULL,
                observed_at REAL NOT NULL, source TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS wechat_ip_watch_notice_scope (
                episode_id TEXT PRIMARY KEY, notification_ips TEXT NOT NULL,
                previous_ips TEXT NOT NULL, change_verified INTEGER NOT NULL,
                suppression_reason TEXT NOT NULL)''')

    def _observation(self, db, account, now):
        """Seed only from explicit knowledge; token success never supplies an IP."""
        known = db.execute('SELECT * FROM wechat_ip_watch_observed WHERE account_sha256=?',
                           (account,)).fetchone()
        if known is not None:
            return json.loads(known['observed_ips'])
        history = db.execute("SELECT required_ips,last_seen_at FROM wechat_ip_watch "
                             "WHERE account_sha256=? AND status='recovered' AND user_confirmed_at IS NOT NULL "
                             "ORDER BY recovered_at DESC,opened_at DESC LIMIT 1", (account,)).fetchone()
        if history is not None and _ips(json.loads(history['required_ips'])):
            values = _ips(json.loads(history['required_ips']))
            source, stamp = 'user_confirmed_and_access_restored', history['last_seen_at']
        elif self.baseline_ips:
            values = self.baseline_ips
            source, stamp = 'explicit_baseline', now
        else:
            return None
        db.execute('INSERT INTO wechat_ip_watch_observed VALUES(?,?,?,?)',
                   (account, json.dumps(values), stamp, source))
        return values

    def _classify_change(self, db, account, required, now):
        previous = self._observation(db, account, now)
        pending = set()
        for row in db.execute('''SELECT w.required_ips,w.notification_status,s.notification_ips,s.change_verified
                FROM wechat_ip_watch w LEFT JOIN wechat_ip_watch_notice_scope s USING(episode_id)
                WHERE w.account_sha256=? AND w.status='blocked' ''', (account,)):
            if row['notification_ips'] is not None:
                if row['change_verified']:
                    pending.update(_ips(json.loads(row['notification_ips'])))
            elif not row['notification_status'].startswith('suppressed'):
                # Legacy notices may already have been transmitted. Preserve
                # their fence even when the newer scope metadata is absent.
                pending.update(_ips(json.loads(row['required_ips'])))
        if not required:
            return [], previous or [], False, 'suppressed_unverified_ip'
        if previous is None:
            new, verified, reason = [], False, 'suppressed_initial_baseline'
        else:
            unseen = set(required) - set(previous)
            new = sorted(unseen - pending)
            verified = bool(unseen)
            reason = '' if new else ('suppressed_pending_ip' if unseen else 'suppressed_same_ip')
        db.execute('''INSERT INTO wechat_ip_watch_observed VALUES(?,?,?,?)
            ON CONFLICT(account_sha256) DO UPDATE SET observed_ips=excluded.observed_ips,
            observed_at=excluded.observed_at,source=excluded.source''',
                   (account, json.dumps(required), now,
                    'wechat_40164_initial_observation' if previous is None else 'wechat_40164_observation'))
        return new, previous or [], verified, reason

    def baseline_state(self, now=None):
        """Initialize/read the configured account's baseline without any HTTP."""
        if not self.authorized:
            return {'status': 'disabled'}
        stamp = _timestamp(now)
        _, account = self._config()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._observation(db, account, stamp)
            row = db.execute('SELECT * FROM wechat_ip_watch_observed WHERE account_sha256=?', (account,)).fetchone()
        if row is None:
            return {'status': 'unknown', 'account_sha256': account, 'observed_ips': []}
        return {'status': 'known', 'account_sha256': account,
                'observed_ips': json.loads(row['observed_ips']),
                'observed_at': row['observed_at'], 'source': row['source']}

    def _config(self):
        cfg = load_private_config(self.config_path)
        wechat = cfg.get('wechat', {})
        if not isinstance(wechat, dict) or not isinstance(wechat.get('appid'), str) or not wechat['appid']:
            raise DeliveryError('wechat_configuration_incomplete')
        return cfg, sha(wechat['appid'].encode())

    @staticmethod
    def _state(row):
        return {'episode_id': row['episode_id'], 'account_sha256': row['account_sha256'],
                'required_ips': json.loads(row['required_ips']), 'status': row['status'],
                'opened_at': row['opened_at'], 'last_seen_at': row['last_seen_at'],
                'last_probe_at': row['last_probe_at'], 'next_probe_at': row['next_probe_at'],
                'recovered_at': row['recovered_at'], 'user_confirmed_at': row['user_confirmed_at'],
                'error': row['last_error'], 'notification_status': row['notification_status']}

    def _notice(self, episode_id, now):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM wechat_ip_watch WHERE episode_id=?', (episode_id,)).fetchone()
        if not self.authorized:
            return {'status': 'disabled'}
        key = fingerprint(['wechat-ip-whitelist-notice-v1', episode_id])
        prior = self.store.delivery(key)
        if prior:
            state = 'confirmed' if prior['status'] == 'confirmed' else 'needs_reconciliation'
            self._notice_state(episode_id, state)
            return {'status': state}
        with self.store.connect() as db:
            scope = db.execute('SELECT * FROM wechat_ip_watch_notice_scope WHERE episode_id=?',
                               (episode_id,)).fetchone()
        if scope is None or not scope['change_verified'] or not json.loads(scope['notification_ips']):
            reason = scope['suppression_reason'] if scope is not None else 'suppressed_unverified_change'
            self._notice_state(episode_id, reason)
            return {'status': reason}
        if row['notification_retry_at'] is not None and row['notification_retry_at'] > now:
            return {'status': 'retryable', 'retry_at': row['notification_retry_at']}
        try:
            config, account = self._config()
            if account != row['account_sha256']:
                raise DeliveryError('wechat_account_changed')
            cfg = config.get('email', {})
            if not isinstance(cfg, dict):
                raise DeliveryError('email_configuration_incomplete')
            recipients = email_recipients(cfg)
            if not all(cfg.get(k) for k in ('smtp_host', 'smtp_port', 'user', 'password')):
                raise DeliveryError('email_configuration_incomplete')
            required = json.loads(scope['notification_ips'])
            addresses = '\n'.join(required)
            message = EmailMessage(policy=SMTP)
            message['From'] = cfg['user']
            message['To'] = recipient_header(recipients)
            message['Subject'] = '【公众号草稿受阻】请更新接口IP白名单'
            message['Message-ID'] = f'<hkipo-wechat-ip-{key}@local.invalid>'
            message.set_content(
                '公众号接口返回40164，当前出口IP未获微信接口白名单授权，私人草稿投递已暂停。\n\n'
                '需要核对并添加的IP：\n' + addresses + '\n\n'
                '请在微信公众平台后台更新IP白名单并保留仍需使用的旧项。\n'
                '系统将按约5小时的间隔定时复测；你确认更新后可立即复测。实际访问恢复后会记录状态并继续受阻草稿。\n'
                '文章邮件按原账本去重，不会因为草稿恢复而重新发送。\n'
                '本提醒仅说明接口访问受阻，系统未读取或修改后台白名单。\n')
        except (OSError, ValueError, TypeError, RuntimeError):
            self._notice_state(episode_id, 'retryable', now + 60)
            return {'status': 'retryable', 'error': 'notification_configuration_unavailable', 'retry_at': now + 60}
        if not self.store.begin_delivery(key, episode_id, 'wechat_ip_whitelist_email'):
            self._notice_state(episode_id, 'needs_reconciliation')
            return {'status': 'needs_reconciliation'}
        try:
            receipt = self.sender(cfg, message, recipient_target(recipients))
            if (isinstance(receipt, dict) and receipt.get('smtp_accepted') is True
                    and receipt.get('message_id') == message['Message-ID']):
                self.store.finish_delivery(key, 'confirmed',
                                           {'message_id': str(message['Message-ID']), 'smtp_accepted': True})
                self._notice_state(episode_id, 'confirmed')
                return {'status': 'confirmed'}
        except BeforeArticleDelivery:
            if self.store.release_unsent_delivery(key):
                self._notice_state(episode_id, 'retryable', now + 60)
                return {'status': 'retryable', 'retry_at': now + 60}
        except Exception:
            pass
        self._notice_state(episode_id, 'needs_reconciliation')
        return {'status': 'needs_reconciliation'}

    def _notice_state(self, episode_id, status, retry_at=None):
        with self.store.connect() as db:
            db.execute('UPDATE wechat_ip_watch SET notification_status=?,notification_retry_at=? WHERE episode_id=?',
                       (status, retry_at, episode_id))

    def blocked(self, required_ips, research_id=None, event_id=None, now=None):
        """Record 40164; alert only on a verified, newly observed pending IP."""
        required = _ips(required_ips)
        rid, eid = _id(research_id), _id(event_id)
        stamp = _timestamp(now)
        _, account = self._config()
        ip_key = fingerprint(required)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM wechat_ip_watch WHERE account_sha256=? AND ip_key=? AND status='blocked' ORDER BY opened_at LIMIT 1",
                             (account, ip_key)).fetchone()
            if row is None:
                new_ips, previous, changed, reason = self._classify_change(db, account, required, stamp)
                episode = uuid.uuid4().hex
                db.execute('''INSERT INTO wechat_ip_watch VALUES(
                    ?,?,?,?,'blocked',?,?,NULL,?,NULL,NULL,'wechat_api_error_40164','pending',NULL)''',
                           (episode, account, ip_key, json.dumps(required), stamp, stamp, stamp + self.probe_interval))
                db.execute('INSERT INTO wechat_ip_watch_notice_scope VALUES(?,?,?,?,?)',
                           (episode, json.dumps(new_ips), json.dumps(previous), int(changed), reason))
            else:
                episode = row['episode_id']
                # Persist the actual observation without granting a repeated or
                # overlapping pending address a second notification allowance.
                new_ips, previous, changed, reason = self._classify_change(db, account, required, stamp)
                scope = db.execute('SELECT * FROM wechat_ip_watch_notice_scope WHERE episode_id=?',
                                   (episode,)).fetchone()
                if (new_ips and changed and scope is not None and
                        not scope['change_verified'] and not json.loads(scope['notification_ips'])):
                    # An initial/same-IP observation was deliberately silent.
                    # If the address later truly changes back before recovery,
                    # it is still entitled to its first (not a duplicate) alert.
                    db.execute('''UPDATE wechat_ip_watch_notice_scope SET notification_ips=?,previous_ips=?,
                        change_verified=1,suppression_reason='' WHERE episode_id=?''',
                               (json.dumps(new_ips), json.dumps(previous), episode))
                    db.execute("UPDATE wechat_ip_watch SET notification_status='pending',notification_retry_at=NULL WHERE episode_id=?",
                               (episode,))
                db.execute("UPDATE wechat_ip_watch SET last_seen_at=?,last_error='wechat_api_error_40164' WHERE episode_id=?",
                           (stamp, episode))
            if rid or eid:
                db.execute('INSERT OR IGNORE INTO wechat_ip_watch_research VALUES(?,?,?)', (episode, rid, eid))
        notice = self._notice(episode, stamp)
        return {'status': 'blocked', 'episode_id': episode, 'account_sha256': account,
                'required_ips': required, 'errcode': 40164, 'recovered_research_ids': [], 'notification': notice}

    def confirm_updated(self, required_ips=None, now=None):
        """Record the user's statement without treating it as access verification."""
        stamp = _timestamp(now)
        _, account = self._config()
        required = _ips(required_ips) if required_ips is not None else None
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            query = "UPDATE wechat_ip_watch SET user_confirmed_at=?,next_probe_at=? WHERE account_sha256=? AND status='blocked'"
            args = [stamp, stamp, account]
            if required is not None:
                query += ' AND ip_key=?'; args.append(fingerprint(required))
            count = db.execute(query, args).rowcount
            status = 'verification_pending'
            if not count:
                query = "SELECT episode_id FROM wechat_ip_watch WHERE account_sha256=? AND status='recovered'"
                args = [account]
                if required is not None:
                    query += ' AND ip_key=?'; args.append(fingerprint(required))
                row = db.execute(query + ' ORDER BY opened_at DESC LIMIT 1', args).fetchone()
                if row:
                    count = db.execute('UPDATE wechat_ip_watch SET user_confirmed_at=? WHERE episode_id=?',
                                       (stamp, row['episode_id'])).rowcount
                    status = 'access_already_verified'
                else:
                    status = 'no_matching_episode'
        return {'status': status, 'account_sha256': account,
                'user_confirmed_at': stamp, 'episodes': count, 'recovered_research_ids': []}

    def token_restored(self, required_ips=None, account=None, now=None):
        """Trusted callback ONLY after a real successful token call.

        User confirmation belongs in confirm_updated(); it is not evidence of
        recovered access. Token success verifies access, not whitelist contents.
        All blocked IP episodes for this configured account may now resume.
        """
        stamp = _timestamp(now)
        _, configured = self._config()
        if account is not None and account != configured:
            raise ValueError('Token recovery account does not match configuration')
        if required_ips is not None:
            _ips(required_ips)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute("SELECT episode_id FROM wechat_ip_watch WHERE account_sha256=? AND status='blocked'", (configured,)).fetchall()
            recovered = set()
            for row in rows:
                recovered.update(item['research_id'] for item in db.execute(
                    'SELECT research_id FROM wechat_ip_watch_research WHERE episode_id=? AND research_id<>\'\'',
                    (row['episode_id'],)))
            db.execute("UPDATE wechat_ip_watch SET status='recovered',recovered_at=?,last_probe_at=?,last_error='token_probe_succeeded' WHERE account_sha256=? AND status='blocked'",
                       (stamp, stamp, configured))
        return {'status': 'recovered' if rows else 'idle', 'account_sha256': configured,
                'verification': 'verified_access_restored' if rows else None,
                'recovered_at': stamp if rows else None, 'recovered_research_ids': sorted(recovered)}

    def probe(self, client=None, now=None):
        """Read-only periodic check with observable effective configuration."""
        result = self._probe(client, now)
        result.update(configured_probe_interval_seconds=self.probe_interval,
                      configured_idle_probe_interval_seconds=self.idle_probe_interval)
        account = result.get('account_sha256')
        if account:
            with self.store.connect() as db:
                pending = db.execute("SELECT MIN(next_probe_at) AS next_probe_at,MAX(last_probe_at) AS last_probe_at "
                                     "FROM wechat_ip_watch WHERE account_sha256=? AND status='blocked'", (account,)).fetchone()
                health = db.execute('SELECT * FROM wechat_ip_watch_health WHERE account_sha256=?', (account,)).fetchone()
                observed = db.execute('SELECT * FROM wechat_ip_watch_observed WHERE account_sha256=?', (account,)).fetchone()
            schedule = pending if pending['next_probe_at'] is not None else health
            if schedule is not None:
                result['next_probe_at'] = schedule['next_probe_at']
                result['last_probe_at'] = schedule['last_probe_at']
            if observed is not None:
                result['ip_baseline'] = {'observed_ips': json.loads(observed['observed_ips']),
                                         'observed_at': observed['observed_at'], 'source': observed['source']}
        return result

    def _probe(self, client=None, now=None):
        """At most one read-only token call per configured periodic interval."""
        stamp = _timestamp(now)
        with self.store.connect() as db:
            pending = db.execute("SELECT 1 FROM wechat_ip_watch WHERE status='blocked' LIMIT 1").fetchone()
        if not pending and not self.monitor_idle:
            return {'status': 'idle', 'recovered_research_ids': [], 'notification': []}
        if not self.authorized:
            return {'status': 'disabled', 'recovered_research_ids': [], 'notification': []}
        try:
            config, account = self._config()
        except (OSError, ValueError, TypeError, RuntimeError):
            return {'status': 'blocked', 'error': 'ip_watch_configuration_unavailable',
                    'recovered_research_ids': [], 'notification': []}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._observation(db, account, stamp)
            rows = db.execute("SELECT * FROM wechat_ip_watch WHERE account_sha256=? AND status='blocked' ORDER BY opened_at", (account,)).fetchall()
        if not rows:
            if self.monitor_idle:
                return self._probe_idle(client, config, account, stamp)
            return {'status': 'idle', 'recovered_research_ids': [], 'notification': []}
        notices = [{'episode_id': row['episode_id'], **self._notice(row['episode_id'], stamp)} for row in rows]
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            due = db.execute("SELECT 1 FROM wechat_ip_watch WHERE account_sha256=? AND status='blocked' AND next_probe_at<=? LIMIT 1",
                             (account, stamp)).fetchone()
            if due:
                db.execute("UPDATE wechat_ip_watch SET last_probe_at=?,next_probe_at=? WHERE account_sha256=? AND status='blocked'",
                           (stamp, stamp + self.probe_interval, account))
        if not due:
            return {'status': 'blocked', 'account_sha256': account, 'recovered_research_ids': [], 'notification': notices}
        try:
            token = (client or WeChatClient()).token(config.get('wechat', {}))
            if not isinstance(token, str) or not token:
                raise DeliveryError('wechat_token_missing')
            # Never serialize the value or pass it into draft creation.
            del token
        except Exception as error:
            code = _api_error(error)
            safe_error = f'wechat_api_error_{code}' if code is not None else 'wechat_token_probe_failed'
            self._record_health(account, stamp, 'blocked', safe_error)
            with self.store.connect() as db:
                db.execute("UPDATE wechat_ip_watch SET last_error=? WHERE account_sha256=? AND status='blocked'", (safe_error, account))
            if code == 40164:
                try:
                    ips = _ips(getattr(error, 'required_ips', []))
                    if ips:
                        result = self.blocked(ips, now=stamp)
                        notices.append({'episode_id': result['episode_id'], **result['notification']})
                except ValueError:
                    pass
            return {'status': 'blocked', 'account_sha256': account, 'error': safe_error,
                    'errcode': code, 'recovered_research_ids': [], 'notification': notices}
        self._record_health(account, stamp, 'healthy', 'token_probe_succeeded')
        return {**self.token_restored(account=account, now=stamp), 'notification': notices}

    def _record_health(self, account, now, status, error):
        with self.store.connect() as db:
            db.execute('''INSERT INTO wechat_ip_watch_health VALUES(?,?,?,?,?)
                ON CONFLICT(account_sha256) DO UPDATE SET last_probe_at=excluded.last_probe_at,
                next_probe_at=excluded.next_probe_at,status=excluded.status,error=excluded.error''',
                       (account, now, now + self.idle_probe_interval, status, error))

    def _probe_idle(self, client, config, account, now):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM wechat_ip_watch_health WHERE account_sha256=?', (account,)).fetchone()
            if row and row['next_probe_at'] > now:
                return {'status': row['status'], 'account_sha256': account,
                        'next_probe_at': row['next_probe_at'], 'recovered_research_ids': [], 'notification': []}
            db.execute('''INSERT INTO wechat_ip_watch_health VALUES(?,?,?,'checking','token_probe_pending')
                ON CONFLICT(account_sha256) DO UPDATE SET last_probe_at=excluded.last_probe_at,
                next_probe_at=excluded.next_probe_at,status=excluded.status,error=excluded.error''',
                       (account, now, now + self.idle_probe_interval))
        try:
            token = (client or WeChatClient()).token(config.get('wechat', {}))
            if not isinstance(token, str) or not token:
                raise DeliveryError('wechat_token_missing')
            del token
        except Exception as error:
            code = _api_error(error)
            safe_error = f'wechat_api_error_{code}' if code is not None else 'wechat_token_probe_failed'
            self._record_health(account, now, 'blocked' if code == 40164 else 'unhealthy', safe_error)
            if code == 40164:
                try:
                    required = _ips(getattr(error, 'required_ips', []))
                except ValueError:
                    required = []
                return {**self.blocked(required, now=now), 'error': safe_error, 'idle_probe': True}
            return {'status': 'unhealthy', 'account_sha256': account, 'error': safe_error,
                    'errcode': code, 'recovered_research_ids': [], 'notification': [], 'idle_probe': True}
        self._record_health(account, now, 'healthy', 'token_probe_succeeded')
        return {'status': 'healthy', 'account_sha256': account, 'last_probe_at': now,
                'next_probe_at': now + self.idle_probe_interval,
                'recovered_research_ids': [], 'notification': [], 'idle_probe': True}

    def recovery_candidates(self):
        """Replay verified recovery after a controller crash before job wake-up.

        A newer active block for this account suppresses old recovery records.
        The publisher limits wake-ups to its own IP-blocked deferred jobs.
        """
        if not self.authorized:
            return []
        with self.store.connect() as db:
            any_history = db.execute("SELECT 1 FROM wechat_ip_watch WHERE status='recovered' LIMIT 1").fetchone()
        if not any_history:
            return []
        _, account = self._config()
        with self.store.connect() as db:
            if db.execute("SELECT 1 FROM wechat_ip_watch WHERE account_sha256=? AND status='blocked' LIMIT 1", (account,)).fetchone():
                return []
            return sorted({row['research_id'] for row in db.execute('''
                SELECT r.research_id FROM wechat_ip_watch_research r
                JOIN wechat_ip_watch w USING(episode_id)
                WHERE w.account_sha256=? AND w.status='recovered' AND r.research_id<>'' ''', (account,))})

    def state(self):
        """Safe persistent episode history for controller health reporting."""
        with self.store.connect() as db:
            rows = db.execute('''SELECT w.*,s.notification_ips,s.change_verified,s.suppression_reason
                FROM wechat_ip_watch w LEFT JOIN wechat_ip_watch_notice_scope s USING(episode_id)
                ORDER BY opened_at,episode_id''').fetchall()
        result = []
        for row in rows:
            item = self._state(row)
            item.update(notification_ips=json.loads(row['notification_ips'] or '[]'),
                        ip_change_verified=bool(row['change_verified']),
                        suppression_reason=row['suppression_reason'])
            result.append(item)
        return result
