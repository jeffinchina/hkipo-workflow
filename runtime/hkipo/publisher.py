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
from .delivery import Deliverer,DeliveryError
from .draft_covers import OfferDraftCovers
from .quota import QuotaDeferred,QuotaUnavailable,quota_deferral
from .release_worker import prepare_release,RenderUnavailable,WordLayoutRejected
from .service import singleton_lock,write_json
from .store import StateStore
from .wechat_ip_watch import WeChatIPWatch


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
    def __post_init__(self):
        for key in ('enable_deliveries','production_accepted','acceptance_mode'):
            if type(getattr(self,key)) is not bool:raise ValueError('Explicit JSON booleans required')
        if not isinstance(self.accepted_event_ids,list) or any(not isinstance(x,str) or not x for x in self.accepted_event_ids):raise ValueError('Explicit acceptance event list required')
        if not isinstance(self.offer_cover_paths,list) or any(not isinstance(path,str) or not path for path in self.offer_cover_paths):raise ValueError('Offer cover paths must be a list of local files')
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
        self.offer_covers=OfferDraftCovers(self.store,settings.offer_cover_paths) if settings.offer_cover_paths else None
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
        return self._record(row['research_id'],'deferred',{**report,'reason':reason,'recovery_attempt':attempt,'retry_at':retry},retry)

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
                    ip_state={'status':'monitor_failed','error_class':type(exc).__name__}
            with self.store.connect() as c:
                rows=c.execute("SELECT r.*,p.report AS previous_report FROM research_runs r LEFT JOIN publication_runs p USING(research_id) WHERE r.status='ready_for_delivery' AND (p.status IS NULL OR (p.status='deferred' AND (p.retry_at IS NULL OR p.retry_at<=?)) OR (p.status='prepared' AND ?)) ORDER BY r.updated_at LIMIT ?",(datetime.now(timezone.utc).timestamp(),cfg.enable_deliveries,cfg.max_jobs)).fetchall()
            results=[]
            for row in rows:
                rid=row['research_id']
                try:
                    previous=json.loads(row['previous_report']) if row['previous_report'] else {}
                    legacy_ip_wait=(previous.get('reason')=='delivery_preflight_retry' and
                                    previous.get('draft',{}).get('error')=='wechat_token_unavailable')
                    if ((previous.get('reason')=='wechat_ip_whitelist_required' or legacy_ip_wait) and
                            ip_state.get('status')=='blocked'):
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
                    release=self.preparer(job,settings_path=cfg.settings_path)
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
                        results.append(self._record(rid,'prepared',{'release_path':str(job/'release.json'),'delivery_enabled':False}));continue
                    sender=self.deliverer or Deliverer(self.store,config_path=cfg.private_config)
                    try:email=sender.email(release)
                    except DeliveryError:email={'status':'blocked','error':'email_preparation_failed'}
                    try:
                        cover={'thumb_media_id':cfg.thumb_media_id}
                        if self.offer_covers is not None and not cfg.acceptance_mode:
                            cover=self.offer_covers.select(release,payload['event'],cfg.thumb_media_id)
                        draft=sender.draft(release,update_existing=True,**cover)
                    except DeliveryError as exc:
                        code=str(exc)
                        draft={'status':'retryable','error':code} if code.startswith('offer_cover_') else {'status':'blocked','error':'draft_preparation_failed'}
                    confirmed={'confirmed','already_confirmed'}
                    report={'email':email,'draft':draft,'release_path':str(job/'release.json')}
                    if draft.get('error')=='wechat_ip_whitelist_required' and draft.get('errcode')==40164:
                        try:
                            alert=self._ip_monitor().blocked(draft.get('required_ips',[]),
                                research_id=rid,event_id=payload['event']['event_id'])
                        except Exception as exc:
                            alert={'status':'monitor_failed','error_class':type(exc).__name__}
                        report['ip_whitelist']=alert
                        ip_state.setdefault('blocked',[]).append(alert)
                    outcomes={email.get('status'),draft.get('status')}
                    if 'retryable' in outcomes:
                        draft_reason=draft.get('error','')
                        reason=draft_reason if (draft_reason.startswith('offer_cover_') or draft_reason=='wechat_ip_whitelist_required') else 'delivery_preflight_retry'
                        results.append(self._retry(row,reason,report))
                    else:
                        results.append(self._record(rid,'delivered' if outcomes<=confirmed else 'needs_attention',report))
                except RenderUnavailable as exc:
                    results.append(self._retry(row,'word_render_unavailable',{'failures':exc.failures}))
                except WordLayoutRejected:
                    results.append(self._record(rid,'needs_attention',{'reason':'word_layout_rejected'}))
                except QuotaDeferred as exc:
                    deferred=quota_deferral(exc.observation)
                    results.append(self._record(rid,'deferred' if deferred else 'blocked',{'reason':'quota_deferred' if deferred else 'quota_unverified_or_hard_limit','observation':exc.observation},deferred['retry_at'] if deferred else None))
                    break
                except QuotaUnavailable:
                    results.append(self._record(rid,'blocked',{'reason':'quota_unverified_or_hard_limit'}));break
                except Exception as exc:
                    # Original diagnostics stay in controller-owned QA files.
                    # Health files never contain private model/article bodies.
                    results.append(self._record(rid,'blocked',{'reason':'release_preparation_failed','error_class':type(exc).__name__}))
            with self.store.connect() as c:
                attention=[{'research_id':r['research_id'],'status':r['status']}
                    for r in c.execute("SELECT research_id,status FROM publication_runs WHERE status IN ('blocked','needs_attention')")]
                recovery=[{'research_id':r['research_id'],'reason':json.loads(r['report']).get('reason'),'retry_at':r['retry_at']}
                    for r in c.execute("SELECT research_id,report,retry_at FROM publication_runs WHERE status='deferred' ORDER BY retry_at")]
            ip_unhealthy=(ip_state.get('status') not in {'idle','healthy','recovered','disabled'} or
                          any(item.get('status')=='blocked' for item in ip_state.get('blocked',[])))
            return {'status':'needs_attention' if attention else ('recovering' if recovery or ip_unhealthy else 'ok'),
                    'ok':not attention and not ip_unhealthy,
                    'delivery_enabled':cfg.enable_deliveries,'attention':attention,'recovery':recovery,
                    'ip_whitelist':ip_state,'results':results}

    def run_loop(self,stop,max_cycles=None):
        cycles=0;last=None
        while not stop.is_set():
            try:last=self.cycle()
            except Exception:last={'status':'failed','reason':'publisher_cycle_failed'}
            cycles+=1;write_json(self.root/'health.json',{'cycles':cycles,'last':last,
                'at':datetime.now(timezone.utc).isoformat(),'pid':os.getpid(),
                'effective_config':{'queue_poll_seconds':self.settings.poll_seconds,
                                    'ip_check_interval_seconds':self.settings.ip_check_interval_seconds}})
            if max_cycles is not None and cycles>=max_cycles:break
            stop.wait(self.settings.poll_seconds)
        return {'status':'stopped','cycles':cycles,'last':last}
