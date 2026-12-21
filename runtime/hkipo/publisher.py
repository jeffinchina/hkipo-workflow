"""Local ready-job → Word QA → frozen email/private draft worker.

Separate from discovery so a long model/renderer call cannot delay source scans.
Historical acceptance is event-allowlisted. No public publishing API exists here.
"""
from dataclasses import dataclass,field
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from . import delivery
from .delivery import Deliverer,DeliveryError
from .draft_covers import OfferDraftCovers, validate_offer_cover_rotation
from .quota import QuotaDeferred,QuotaUnavailable,quota_deferral
from .release_worker import prepare_release,RenderUnavailable,WordLayoutRejected,review_cli_unavailable
from .service import singleton_lock,write_json
from .store import StateStore
from .wechat_ip_watch import WeChatIPWatch


_CONFIRMED = {'confirmed', 'already_confirmed'}


def _error_fields(exc):
    """Never serialize exception messages, paths, API payloads or SQL."""
    name=type(exc).__name__
    fields={'error_class':name if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}',name) else 'Exception'}
    if isinstance(exc,OSError) and type(exc.errno) is int:
        fields['errno']=exc.errno
    if isinstance(exc,sqlite3.Error):
        code=getattr(exc,'sqlite_errorcode',None)
        label=getattr(exc,'sqlite_errorname',None)
        if type(code) is int:
            fields['sqlite_errorcode']=code
            if isinstance(label,str) and label.startswith('SQLITE_') and getattr(sqlite3,label,None)==code:
                fields['sqlite_errorname']=label
    return fields


def _email_reference(report):
    """Carry a lookup key across preparation retries, never trust a cached verdict."""
    hold={'mail_pending_with_ip':True} if isinstance(report,dict) and report.get('mail_pending_with_ip') is True else {}
    email=report.get('email') if isinstance(report,dict) else None
    key=email.get('delivery_key') if isinstance(email,dict) else None
    if isinstance(key,str) and re.fullmatch(r'[0-9a-f]{64}',key):
        return {**hold,'email':{'delivery_key':key}}
    return hold


def _loop_failure(result):
    """Identify an unusable worker, separate from queued work or API results."""
    if result.get('status')=='busy':
        return 'publisher_lock_busy'
    if result.get('status')=='failed':
        return 'publisher_cycle_failed'
    watch=result.get('ip_whitelist',{})
    if (result.get('status')=='monitor_failed' or watch.get('status')=='monitor_failed' or
            any(record.get('status')=='monitor_failed' for record in watch.get('blocked',[]))):
        return 'monitor_failed'
    return None


def _last_success(path):
    """Keep the last completed queue check even if this process starts broken."""
    try:
        previous=json.loads(path.read_text())
        # The previous health schema only provided the latest cycle time.
        if 'last_success_at' in previous:
            value=previous['last_success_at']
        elif previous['last']['status']=='ok' and not _loop_failure(previous['last']):
            value=previous['at']
        else:
            return None
        stamp=datetime.fromisoformat(value)
        if stamp.tzinfo is not None and stamp<=datetime.now(timezone.utc):
            return stamp.astimezone(timezone.utc).isoformat()
    except (OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError):
        pass
    return None


@dataclass
class PublisherSettings:
    data_dir:str
    state_db:str
    research_root:str
    private_config:str
    settings_path:str|None=None
    enable_deliveries:bool=False
    production_accepted:bool=False
    acceptance_mode:bool=False
    accepted_event_ids:list=field(default_factory=list)
    thumb_media_id:str|None=None
    poll_seconds:int=60
    ip_check_interval_seconds:int=18000
    max_jobs:int=2
    offer_cover_paths:list=field(default_factory=list)
    offer_cover_rotation:list|None=None
    def __post_init__(self):
        for key in ('enable_deliveries','production_accepted','acceptance_mode'):
            if type(getattr(self,key)) is not bool:raise ValueError('Explicit JSON booleans required')
        if not isinstance(self.accepted_event_ids,list) or any(not isinstance(x,str) or not x for x in self.accepted_event_ids):raise ValueError('Explicit acceptance event list required')
        if not isinstance(self.offer_cover_paths,list) or any(not isinstance(path,str) or not path for path in self.offer_cover_paths):raise ValueError('Offer cover paths must be a list of local files')
        self.offer_cover_rotation=validate_offer_cover_rotation(self.offer_cover_rotation)
        if not 1<=self.max_jobs<=10 or self.poll_seconds<15:raise ValueError('Invalid bounded publisher settings')
        if (type(self.ip_check_interval_seconds) is not int or
                not 1<=self.ip_check_interval_seconds<=18000):
            raise ValueError('IP check interval must be an integer from 1 to 18000 seconds')


class Publisher:
    def __init__(self,settings,*,preparer=None,deliverer=None,ip_watch=None):
        self.settings=settings;self.root=Path(settings.data_dir).resolve()
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.store=StateStore(settings.state_db)
        self.preparer=preparer or prepare_release;self.deliverer=deliverer
        self.ip_watch=ip_watch
        self.offer_covers=(OfferDraftCovers(self.store,settings.offer_cover_paths,rotation=settings.offer_cover_rotation)
                           if settings.offer_cover_paths or settings.offer_cover_rotation is not None else None)
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE');self.store._worker_schema(c)
            c.execute('CREATE TABLE IF NOT EXISTS publication_runs(research_id TEXT PRIMARY KEY,status TEXT NOT NULL,report TEXT NOT NULL,retry_at REAL)')

    def _record(self,rid,status,report,retry=None):
        with self.store.connect() as c:
            c.execute('INSERT OR REPLACE INTO publication_runs VALUES(?,?,?,?)',(rid,status,json.dumps(report,ensure_ascii=False),retry))
        return {'research_id':rid,'status':status,**report}

    def _retry(self,row,reason,report):
        previous=json.loads(row['previous_report']) if row['previous_report'] else {}
        delays=((self.settings.ip_check_interval_seconds,) if reason=='wechat_ip_whitelist_required'
                else (60,300,900,1800))
        attempt=min(previous.get('recovery_attempt',0)+1,len(delays)) if previous.get('reason')==reason else 1
        retry=datetime.now(timezone.utc).timestamp()+delays[attempt-1]
        return self._record(row['research_id'],'deferred',{**_email_reference(previous),**report,
            'reason':reason,'recovery_attempt':attempt,'retry_at':retry},retry)

    def _confirmed_email(self,previous,release):
        # An explicit earlier send may have targeted a different recipient list.
        # Only resume that exact publication, with its original SMTP ledger row.
        ref=_email_reference(previous)
        if 'email' not in ref:return None
        key=ref['email']['delivery_key']
        row=self.store.delivery(key)
        if (not row or row['event_id']!=release['event_id'] or row['channel']!='email'
                or row['status']!='confirmed'):
            return None
        try:
            receipt=json.loads(row['receipt'])
        except (TypeError,ValueError):
            return None
        if not isinstance(receipt,dict) or receipt.get('smtp_accepted') is not True:
            return None
        frozen=delivery.verify_release(release)
        payload={'title':frozen['article']['title'],'text':frozen['text'],'html':frozen['html'],
                 'docx_sha256':delivery.sha(frozen['files']['article.docx'])}
        if frozen['event_id']!=row['event_id'] or receipt.get('payload_sha256')!=delivery.fingerprint(payload):
            return None
        return {'status':'already_confirmed','delivery_key':key,'receipt':receipt}

    def _eligible(self,payload):
        event=payload.get('event',{});eid=event.get('event_id')
        if self.settings.acceptance_mode:
            return eid in self.settings.accepted_event_ids
        ids=event.get('source_event_ids',[])
        if not ids:return False
        with self.store.connect() as c:
            # A real queued non-baseline trigger is mandatory. Merely finding an
            # old release or a downloaded PDF never makes it publishable.
            return any(c.execute("SELECT 1 FROM events e JOIN jobs j USING(event_id) WHERE e.event_id=? AND e.baseline=0 AND j.status='ready_for_delivery'",(i,)).fetchone() for i in ids)

    def _ip_monitor(self):
        if self.ip_watch is None:
            cfg=self.settings
            self.ip_watch=WeChatIPWatch(self.store,cfg.private_config,
                authorized=cfg.enable_deliveries and (cfg.production_accepted or cfg.acceptance_mode),
                monitor_idle=True,probe_interval=cfg.ip_check_interval_seconds,
                idle_probe_interval=cfg.ip_check_interval_seconds)
        return self.ip_watch

    def _resume_verified_ip_jobs(self, research_ids):
        """A successful token probe may shorten only a known IP preflight wait."""
        if not isinstance(research_ids,(list,tuple,set)):
            return []
        resumed=[]
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for rid in sorted(set(value for value in research_ids
                                  if isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value))):
                row=db.execute("SELECT report FROM publication_runs WHERE research_id=? AND status='deferred'",(rid,)).fetchone()
                if row is None:continue
                report=json.loads(row['report']);reason=report.get('reason')
                legacy=(reason=='delivery_preflight_retry' and
                        report.get('draft',{}).get('error') in {'wechat_token_unavailable','wechat_ip_whitelist_required'})
                if reason!='wechat_ip_whitelist_required' and not legacy:continue
                db.execute("UPDATE publication_runs SET retry_at=NULL WHERE research_id=? AND status='deferred'",(rid,))
                resumed.append(rid)
        return resumed

    def cycle(self):
        self._cycle_stage='acquire_lock'
        with singleton_lock(self.root/'.publisher.lock') as acquired:
            if not acquired:return {'status':'busy','results':[]}
            cfg=self.settings
            if cfg.enable_deliveries and not (cfg.production_accepted or cfg.acceptance_mode):
                return {'status':'blocked','reason':'real_delivery_acceptance_required','results':[]}
            ip_state={'status':'disabled'}
            if cfg.enable_deliveries:
                try:
                    monitor=self._ip_monitor()
                    ip_state=monitor.probe()
                    candidates=ip_state.get('recovered_research_ids',[])
                    catch_up=getattr(monitor,'recovery_candidates',None)
                    if callable(catch_up):
                        persisted=catch_up()
                        if isinstance(persisted,(list,tuple,set)):
                            candidates=list(candidates)+list(persisted)
                    ip_state['resumed_research_ids']=self._resume_verified_ip_jobs(candidates)
                except Exception as exc:
                    # Keep delivery working if monitoring configuration is broken;
                    # report the bounded class without credentials or HTTP text.
                    ip_state={'status':'monitor_failed',**_error_fields(exc)}
            self._cycle_stage='read_queue'
            with self.store.connect() as c:
                rows=c.execute("SELECT r.*,p.report AS previous_report FROM research_runs r LEFT JOIN publication_runs p USING(research_id) WHERE r.status='ready_for_delivery' AND (p.status IS NULL OR (p.status='deferred' AND (p.retry_at IS NULL OR p.retry_at<=?)) OR (p.status='prepared' AND ?)) ORDER BY r.updated_at LIMIT ?",(datetime.now(timezone.utc).timestamp(),cfg.enable_deliveries,cfg.max_jobs)).fetchall()
            self._cycle_stage='process_job'
            results=[]
            for row in rows:
                rid=row['research_id']
                previous={}
                try:
                    previous=json.loads(row['previous_report']) if row['previous_report'] else {}
                    # Older mixed failures could defer an uncertain email along
                    # with a retryable draft. IP recovery cannot authorize a resend.
                    prior_mail=previous.get('email',{}).get('status')
                    if prior_mail is not None and prior_mail not in _CONFIRMED and prior_mail!='retryable':
                        report={k:v for k,v in previous.items() if k not in {'recovery_attempt','retry_at'}}
                        results.append(self._record(rid,'needs_attention',{**report,'reason':'email_confirmation_required'}))
                        continue
                    legacy_ip_wait=(previous.get('reason')=='delivery_preflight_retry' and
                                    previous.get('draft',{}).get('error')=='wechat_token_unavailable')
                    # A retryable SMTP preflight owns its own short timer. A
                    # blocked token must not defer that mail for five hours.
                    mail_wait=previous.get('mail_pending_with_ip') is True
                    hold_draft=((previous.get('reason')=='wechat_ip_whitelist_required' or legacy_ip_wait or mail_wait)
                                and ip_state.get('status') in {'blocked','monitor_failed','unhealthy'})
                    if hold_draft and not mail_wait and prior_mail!='retryable':
                        report={key:value for key,value in previous.items()
                                if key not in {'reason','recovery_attempt','retry_at'}}
                        results.append(self._retry(row,'wechat_ip_whitelist_required',report))
                        continue
                    payload=json.loads(row['payload'])
                    if not cfg.acceptance_mode and payload.get('event',{}).get('kind','offer')!='offer':
                        results.append(self._record(rid,'material_only',{'reason':'v06_author_reply_route'}));continue
                    if not re.fullmatch(r'[0-9a-f]{64}',rid) or not self._eligible(payload):
                        results.append(self._record(rid,'blocked',{'reason':'not_a_live_queued_event_or_authorized_acceptance'}));continue
                    job=(Path(cfg.research_root).resolve()/rid)
                    status=json.loads((job/'status.json').read_text())
                    if (status.get('status')!='ready_for_delivery' or not status.get('request_id')
                            or payload.get('writer_result',{}).get('request_id')!=status.get('request_id')):
                        results.append(self._record(rid,'blocked',{'reason':'queued_writer_request_changed'}));continue
                    try:
                        release=self.preparer(job,settings_path=cfg.settings_path)
                    except RuntimeError as exc:
                        # Only retry known pre-delivery failures. No transport
                        # or unverified quota window is treated as a reset.
                        if review_cli_unavailable(exc):
                            reason='word_review_cli_unavailable'
                        elif type(exc) is QuotaUnavailable and str(exc) in {
                                'Timed out reading live quota','Quota transport closed',
                                'Quota request failed','Codex CLI is unavailable'}:
                            reason='quota_probe_unavailable'
                        else:
                            raise
                        results.append(self._retry(row,reason,_error_fields(exc)))
                        continue
                    current=json.loads((job/'status.json').read_text())
                    if (current.get('status')!='ready_for_delivery' or current.get('request_id')!=status.get('request_id')
                            or release.get('request_id')!=status.get('request_id')):
                        results.append(self._record(rid,'blocked',{'reason':'queued_writer_request_changed'}));continue
                    if release['event_id']!=payload['event']['event_id']:
                        raise ValueError('Release identity differs from queued event')
                    selected=self.store.research_run(rid)
                    if not selected or selected['status']!='ready_for_delivery':
                        results.append(self._record(rid,'superseded',{'reason':'newer_research_ready'}));continue
                    if not cfg.enable_deliveries:
                        results.append(self._record(rid,'prepared',{**_email_reference(previous),
                            'release_path':str(job/'release.json'),'delivery_enabled':False}));continue
                    sender=self.deliverer or Deliverer(self.store,config_path=cfg.private_config)
                    try:email=self._confirmed_email(previous,release) or sender.email(release)
                    except DeliveryError:email={'status':'blocked','error':'email_preparation_failed'}
                    # Never consume a cover slot or mutate a draft while email
                    # is outstanding. Only a known unsent preflight can retry.
                    if email.get('status') not in _CONFIRMED:
                        report={'email':email,'draft':previous.get('draft',{'status':'waiting_for_email'}),
                                'mail_pending_with_ip':hold_draft,'release_path':str(job/'release.json')}
                        if email.get('status')=='retryable':
                            results.append(self._retry(row,'smtp_preflight_retry',report))
                        else:
                            results.append(self._record(rid,'needs_attention',{**report,'reason':'email_confirmation_required'}))
                        continue
                    if hold_draft:
                        report={'email':email,'draft':{'status':'retryable','error':'wechat_ip_whitelist_required'},
                                'mail_pending_with_ip':False,'release_path':str(job/'release.json')}
                        results.append(self._retry(row,'wechat_ip_whitelist_required',report))
                        continue
                    try:
                        cover={'thumb_media_id':cfg.thumb_media_id}
                        if self.offer_covers is not None and not cfg.acceptance_mode:
                            cover=self.offer_covers.select(release,payload['event'],cfg.thumb_media_id)
                        draft=sender.draft(release,update_existing=True,**cover)
                    except DeliveryError as exc:
                        code=str(exc)
                        draft={'status':'retryable','error':code} if code.startswith('offer_cover_') else {'status':'blocked','error':'draft_preparation_failed'}
                    report={'email':email,'draft':draft,'release_path':str(job/'release.json'),'mail_pending_with_ip':False}
                    if draft.get('error')=='wechat_ip_whitelist_required' and draft.get('errcode')==40164:
                        try:
                            alert=self._ip_monitor().blocked(draft.get('required_ips',[]),
                                research_id=rid,event_id=payload['event']['event_id'])
                        except Exception as exc:
                            alert={'status':'monitor_failed',**_error_fields(exc)}
                        report['ip_whitelist']=alert
                        ip_state.setdefault('blocked',[]).append(alert)
                    if draft.get('status')=='retryable':
                        draft_reason=draft.get('error','')
                        reason=draft_reason if (draft_reason.startswith('offer_cover_') or draft_reason=='wechat_ip_whitelist_required') else 'delivery_preflight_retry'
                        results.append(self._retry(row,reason,report))
                    else:
                        results.append(self._record(rid,'delivered' if draft.get('status') in _CONFIRMED else 'needs_attention',report))
                except RenderUnavailable as exc:
                    results.append(self._retry(row,'word_render_unavailable',{'failures':exc.failures}))
                except WordLayoutRejected:
                    results.append(self._record(rid,'needs_attention',{'reason':'word_layout_rejected'}))
                except QuotaDeferred as exc:
                    deferred=quota_deferral(exc.observation)
                    results.append(self._record(rid,'deferred' if deferred else 'blocked',{**_email_reference(previous),
                        'reason':'quota_deferred' if deferred else 'quota_unverified_or_hard_limit','observation':exc.observation},
                        deferred['retry_at'] if deferred else None))
                    break
                except QuotaUnavailable:
                    results.append(self._record(rid,'blocked',{'reason':'quota_unverified_or_hard_limit'}));break
                except Exception as exc:
                    # Original diagnostics stay in controller-owned QA files.
                    # Health files never contain private model/article bodies.
                    results.append(self._record(rid,'blocked',{'reason':'release_preparation_failed',**_error_fields(exc)}))
            self._cycle_stage='queue_health'
            with self.store.connect() as c:
                attention=[{'research_id':r['research_id'],'status':r['status']}
                    for r in c.execute("SELECT research_id,status FROM publication_runs WHERE status IN ('blocked','needs_attention')")]
                recovery=[{'research_id':r['research_id'],'reason':json.loads(r['report']).get('reason'),'retry_at':r['retry_at']}
                    for r in c.execute("SELECT research_id,report,retry_at FROM publication_runs WHERE status='deferred' ORDER BY retry_at")]
            ip_unhealthy=(ip_state.get('status') not in {'idle','healthy','recovered','disabled'} or
                          any(item.get('status')=='blocked' for item in ip_state.get('blocked',[])))
            self._cycle_stage='release_lock'
            return {'status':'needs_attention' if attention else ('recovering' if recovery or ip_unhealthy else 'ok'),
                    'ok':not attention and not ip_unhealthy,
                    'delivery_enabled':cfg.enable_deliveries,'attention':attention,'recovery':recovery,
                    'ip_whitelist':ip_state,'results':results}

    def run_loop(self,stop,max_cycles=None):
        cycles=0;last=None;failures=0
        path=self.root/'health.json'
        last_success_at=_last_success(path)
        while not stop.is_set():
            self._cycle_stage='cycle'
            try:
                last=self.cycle()
                fault=_loop_failure(last)
            except Exception as exc:
                fault='publisher_cycle_failed'
                last={'status':'failed','ok':False,'reason':'publisher_cycle_failed',
                      'stage':self._cycle_stage,**_error_fields(exc)}
            at=datetime.now(timezone.utc).isoformat()
            failures=failures+1 if fault else 0
            if not fault and last.get('status') in {'ok','recovering','needs_attention'}:
                # A queue heartbeat does not claim delivery or token success.
                last_success_at=at
            # Yield to the existing KeepAlive supervisor after repeated loop
            # failures. Job retries and IP checks use their own durable timers.
            restart=failures>=3
            cycles+=1;write_json(path,{'cycles':cycles,'last':last,
                'at':at,'last_success_at':last_success_at,'failure_reason':fault,'pid':os.getpid(),
                'consecutive_failures':failures,'restart_requested':restart,
                'effective_config':{'queue_poll_seconds':self.settings.poll_seconds,
                                    'ip_check_interval_seconds':self.settings.ip_check_interval_seconds}})
            if restart:return {'status':'restart_required','cycles':cycles,'last':last}
            if max_cycles is not None and cycles>=max_cycles:break
            stop.wait(self.settings.poll_seconds)
        return {'status':'stopped','cycles':cycles,'last':last}
