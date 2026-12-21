"""Local cycle orchestration. Discovery and slow writing have separate processes.

No scheduler, model call or external delivery is started on import. Safe defaults
only scan/classify; work requires explicit enable_writer or an injected worker.
"""
from contextlib import contextmanager
from dataclasses import dataclass,field,asdict
from datetime import datetime,timezone,timedelta
import fcntl
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit,parse_qs
from .classification import aggregate_evidence,title_evidence,classify_offer,classify_followup,apply_classification,OfficialDocumentEvidence
from .downloads import PDFDownloader,DownloadError
from .models import DocumentEvent
from .monitor import Monitor
from .sources import SourceError,TitleSearchSource,AggregateSource
from .store import StateStore
from .worker import Worker


def _now():return datetime.now(timezone.utc)
def _hash(data):return hashlib.sha256(data).hexdigest()

def private_write(path,data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,temp=tempfile.mkstemp(prefix='.'+path.name+'-',dir=path.parent)
    try:
        os.fchmod(fd,0o600)
        with os.fdopen(fd,'wb') as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)

def write_json(path,value):private_write(path,json.dumps(value,ensure_ascii=False,sort_keys=True,indent=2).encode())

@contextmanager
def singleton_lock(path,*,wait_seconds=0):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    handle=path.open('a+b');os.chmod(path,0o600)
    try:
        deadline=time.monotonic()+wait_seconds
        while True:
            try:
                fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic()>=deadline:
                    yield False;return
                time.sleep(.05)
        yield True
    finally:
        fcntl.flock(handle.fileno(),fcntl.LOCK_UN);handle.close()


def _sanitize(body,format):
    """Keep public response data, remove ephemeral session/cookie/token values.
    The manifest records both original and stored SHA, making changes explicit."""
    if not isinstance(body,str):raise SourceError('snapshot body must be text')
    value=body
    if format in {'json','legacy_aggregate'}:
        parsed=json.loads(body)
        def clean(o):
            if isinstance(o,dict):return {k:('[REDACTED]' if re.search(r'token|cookie|session|secret|password|viewstate',k,re.I) else clean(v)) for k,v in o.items()}
            if isinstance(o,list):return [clean(x) for x in o]
            return o
        # Preserve original response byte-for-byte if no sensitive keys occur.
        cleaned=clean(parsed)
        if cleaned!=parsed:value=json.dumps(cleaned,ensure_ascii=False)
    value=re.sub(r'(?i)(;jsessionid=)[^\s"\'<>?;]+',r'\1[REDACTED]',value)
    value=re.sub(r'(?i)((?:access_token|auth_token|sessionid|csrf_token|cookie|secret)=)[^&\s"\'<>]+',r'\1[REDACTED]',value)
    def hidden(match):
        tag=match[0]
        if re.search(r'type\s*=\s*["\']?hidden|ViewState|csrf|session',tag,re.I):
            return re.sub(r'(?i)(value\s*=\s*)(["\']).*?\2',r'\1"[REDACTED]"',tag)
        return tag
    value=re.sub(r'<input\b[^>]*>',hidden,value,flags=re.I)
    if format=='html':
        # Public listing tables need no executable scripts or account/session
        # metadata. Strip these from the retained body and record that its hash
        # differs from the original response, never pretend it is byte-exact.
        value=re.sub(r'<script\b[^>]*>.*?</script>', '[SCRIPT OMITTED]',value,flags=re.I|re.S)
        value=re.sub(r'<meta\b(?=[^>]*(?:csrf|token|session|cookie))[^>]*>', '[SESSION META OMITTED]',value,flags=re.I)
    return value

class SnapshotArchive:
    def __init__(self,root,allow_legacy_replay=False):
        self.root=Path(root).resolve();self.root.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(self.root,0o700)
        self.allow_legacy_replay=allow_legacy_replay
    def _url(self,url,format):
        p=urlsplit(url)
        if p.scheme!='https' or p.username or p.password or p.port not in (None,443):raise SourceError('snapshot endpoint rejected')
        aggregate=p.hostname=='www2.hkexnews.hk' and re.fullmatch(r'/New-Listings/New-Listing-Information/(Main-Board|GEM)',p.path) is not None
        title=p.hostname=='www1.hkexnews.hk' and p.path=='/search/titleSearchServlet.do'
        if not (aggregate or title):raise SourceError('snapshot endpoint rejected')
        allowed={'sc_lang'} if aggregate else {'sortDir','sortByOptions','category','market','stockId','documentType','fromDate','toDate','title','searchType','t1code','t2Gcode','t2code','rowRange','lang'}
        if set(parse_qs(p.query))-allowed:raise SourceError('snapshot query fields rejected')
        if format=='legacy_aggregate' and not (aggregate and self.allow_legacy_replay):raise SourceError('legacy snapshot replay not enabled')
        if format not in {'html','json','legacy_aggregate'}:raise SourceError('snapshot format rejected')
        return url
    def save_result(self,result,*,allow_partial=False):
        if (not result.complete and not allow_partial) or not result.responses:
            raise SourceError('complete raw response audit required')
        records=[]
        for response in result.responses:
            format=response['format'];url=self._url(response['url'],format);raw=response['body'];stored=_sanitize(raw,format)
            original_sha=_hash(raw.encode());stored_sha=_hash(stored.encode());ext='html' if format=='html' else 'json'
            path=self.root/'bodies'/(stored_sha+'.'+ext)
            if not path.is_file() or _hash(path.read_bytes())!=stored_sha:private_write(path,stored.encode())
            records.append({'url':url,'format':format,'path':str(path),'original_sha256':original_sha,'sha256':stored_sha,'sanitized':original_sha!=stored_sha,'captured_at':_now().isoformat()})
        safe_name=_hash(result.source.encode())[:20]
        manifest={'source':result.source,'complete':result.complete,'count':result.count,'parse_audit':result.evidence,'responses':records,'saved_at':_now().isoformat()}
        write_json(self.root/'latest'/(safe_name+'.json'),manifest)
        return records
    def manifests(self):
        for path in sorted((self.root/'latest').glob('*.json')):yield json.loads(path.read_text())
    def evidence(self):
        evidence=[];errors=[]
        for manifest in self.manifests():
            for record in manifest['responses']:
                try:
                    data=Path(record['path']).read_bytes()
                    if _hash(data)!=record['sha256']:raise ValueError()
                    raw=data.decode();format=record['format']
                    if format=='html':evidence.extend(aggregate_evidence(raw,record['url']))
                    elif format=='json':evidence.extend(title_evidence(raw))
                    elif self.allow_legacy_replay:evidence.extend(self._legacy(raw,record))
                except Exception:errors.append({'source':manifest['source'],'error':'snapshot_hash_or_schema_invalid'})
        return evidence,errors
    def _legacy(self,raw,record):
        """Replay existing parsed snapshots honestly; never label as raw HTML."""
        data=json.loads(raw);out=[]
        for stock in data['stocks']:
            for key,role in [('announcement','announcement'),('prospectus','prospectus'),('allotment','allotment')]:
                if stock.get(key):out.append(OfficialDocumentEvidence(stock[key],str(stock['code']).zfill(5),stock['name'],role,'legacy_parsed_aggregate_replay',record['url'],record['sha256'],'legacy snapshot field:'+key,data['date']))
        return out

class _AuditedSource:
    def __init__(self,source,archive):self.source=source;self.archive=archive;self.name=source.name;self.timestamp_precision=getattr(source,'timestamp_precision',None)
    def fetch(self,start,end):
        result=self.source.fetch(start,end)
        self._save(result) # before Monitor commits successful cutoff
        return result
    def recover(self,start,end):
        if not callable(getattr(type(self.source),'recover',None)):
            raise SourceError('source has no daily recovery')
        result=self.source.recover(start,end)
        self._save(result,allow_partial=True)
        return result
    def _save(self,result,*,allow_partial=False):
        recovery_name=getattr(type(self.source),'recovery_name',None)
        if not result.complete and (not allow_partial or not recovery_name or result.source!=recovery_name):
            raise SourceError('unverified recovery audit')
        self.archive.save_result(result,allow_partial=allow_partial)
        if result.complete and recovery_name:
            # Retire the evidence pointer after complete replay. Content-addressed
            # response bodies remain available for existing audit references.
            name=_hash(recovery_name.encode())[:20]
            (self.archive.root/'latest'/(name+'.json')).unlink(missing_ok=True)

@dataclass
class ServiceSettings:
    data_dir: str
    scan_seconds: float = 60
    overlap_hours: float = .25
    initial_days: int = 3
    aggregate_seconds: float = 900
    max_classification_groups: int = 10
    max_worker_groups: int = 2
    writer_processes: int = 1
    enable_writer: bool = False
    include_gem: bool = False
    allow_legacy_replay: bool = False
    skill_paths: dict = field(default_factory=dict)
    writer_options: dict = field(default_factory=dict)
    author_inputs: dict = field(default_factory=dict)
    auto_article_kinds: tuple = ('offer','allotment')
    grey_state_db: str|None = None
    offer_notice_config: str|None = None
    offer_notice_enabled_since: str|None = None
    publisher_health_path: str|None = None
    def __post_init__(self):
        if type(self.writer_processes) is not int or not 1<=self.writer_processes<=3:raise ValueError('Invalid writer process count')
        if type(self.writer_options.get('auto_peer_sources',False)) is not bool:raise ValueError('auto_peer_sources must be boolean')
        if self.scan_seconds<1 or self.aggregate_seconds<1 or self.overlap_hours<0 or self.initial_days<1:raise ValueError('Invalid service timing')
        if not 1<=self.max_classification_groups<=100 or not 1<=self.max_worker_groups<=100:raise ValueError('Unbounded service batch')
        if self.offer_notice_config and (not self.offer_notice_enabled_since or datetime.fromisoformat(self.offer_notice_enabled_since).tzinfo is None):
            raise ValueError('Offer notices require an activation timestamp with a timezone')

class LocalService:
    def __init__(self,settings,sources=None,downloader=None,worker=None,process_factory=None):
        self.settings=settings if isinstance(settings,ServiceSettings) else ServiceSettings(**settings)
        self.root=Path(self.settings.data_dir).resolve();self.root.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(self.root,0o700)
        self.store=StateStore(self.root/'state.sqlite3');os.chmod(self.root/'state.sqlite3',0o600)
        self.archive=SnapshotArchive(self.root/'snapshots',self.settings.allow_legacy_replay)
        self.sources=list(sources) if sources is not None else [TitleSearchSource(),AggregateSource('Main-Board')]+([AggregateSource('GEM')] if self.settings.include_gem else [])
        self.downloader=downloader or PDFDownloader(self.root/'pdf',self.store)
        self.worker=worker
        self.process_factory=process_factory or multiprocessing.get_context('spawn').Process
        self._process=None
        self._writer_process=None
        self._notice_process=None
    def _state(self,part='scan'):
        path=self.root/(part+'-state.json')
        try:return json.loads(path.read_text())
        except FileNotFoundError:return {'last_source_scans':{},'classification_inputs':{},'download_failures':{}}
    def _persist(self,state,part='scan'):write_json(self.root/(part+'-state.json'),state)
    def scan_cycle(self,now=None):
        now=now or _now();state=self._state();due=[]
        for source in self.sources:
            interval=self.settings.aggregate_seconds if source.name.startswith('new-listings-') else self.settings.scan_seconds
            last=state['last_source_scans'].get(source.name)
            if last and (now-datetime.fromisoformat(last)).total_seconds()<interval:continue
            due.append(_AuditedSource(source,self.archive));state['last_source_scans'][source.name]=now.isoformat()
        if due:
            result=Monitor(self.store,due,overlap_hours=self.settings.overlap_hours,initial_days=self.settings.initial_days,interval_seconds=self.settings.scan_seconds).scan(now)
        else:result={'ok':True,'sources':[],'alerts':self.store.alerts(),'skipped':'not_due'}
        self._persist(state);return result
    def _events(self):
        with self.store.connect() as c:
            return [(json.loads(r['payload']),r['baseline']) for r in c.execute('SELECT payload,baseline FROM events')]
    def classify_cycle(self,now=None,*,on_offer=None):
        now=now or _now();state=self._state('classification');evidence,errors=self.archive.evidence()
        all_events=self._events();active=[e for e,b in all_events if b in (0,2) and e['kind'] in {'offer','allotment','exception'}]
        if self.settings.grey_state_db and Path(self.settings.grey_state_db).is_file():
            # A current/future broker session may belong to an offer present at
            # startup. Confirm its IPO episode from complete official covers,
            # without promoting baseline documents or writing historical offers.
            import sqlite3
            with sqlite3.connect(self.settings.grey_state_db) as db:
                current={code for code,day,status in db.execute("SELECT json_extract(payload,'$.stock_code'),trade_date,delivery_status FROM grey_sessions")
                         if status not in ('skipped_history','superseded') and -7<=(datetime.fromisoformat(day).date()-now.date()).days<=60}
            existing={e['event_id'] for e in active}
            active += [e for e,b in all_events if b==1 and e['kind']=='offer' and e['stock_code'] in current and e['event_id'] not in existing]
        # Only actual official role-linked candidates are downloaded. Preliminary,
        # routine listings and random title keywords never spend model budget.
        # A title search can roll past an announcement before the prospectus
        # appears. Retain only recent, observed offer links for active stocks.
        cutoff=(now.astimezone(timezone(timedelta(hours=8))).date()-timedelta(days=7)).isoformat()
        offer_keys={(e['stock_code'],e['url']) for e in active if e['kind']=='offer'}
        live_keys={(x.stock_code,x.url) for x in evidence}
        evidence=list(evidence)
        for row in state.get('recent_offer_links',[]):
            key=(row['stock_code'],row['url'])
            if key in offer_keys and key not in live_keys and row['public_date']>=cutoff:
                evidence.append(OfficialDocumentEvidence(**row))
        state['recent_offer_links']=[asdict(x) for x in dict.fromkeys(evidence)
            if (x.stock_code,x.url) in offer_keys and x.public_date>=cutoff and x.role in ('prospectus','announcement')]
        official_urls={x.url for x in evidence}
        unconfirmed=[e['event_id'] for e in active if e['url'] not in official_urls]
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE');self.store._worker_schema(c)
            changed={r[0] for r in c.execute("SELECT event_id FROM jobs WHERE status='needs_classification' AND reason='classified_pdf_changed'")}
            c.executemany("""UPDATE jobs SET status='needs_classification',reason='official_role_missing'
                WHERE event_id=? AND status='pending' AND NOT EXISTS
                (SELECT 1 FROM worker_classifications w WHERE w.event_id=jobs.event_id)""",((eid,) for eid in unconfirmed))
        active=[e for e in active if e['url'] in official_urls]
        groups={}
        for event in active:
            dates=sorted({x.public_date for x in evidence if x.url==event['url'] and x.stock_code==event['stock_code']})
            key=(event['stock_code'],event['language'],event['kind'],tuple(dates))
            groups.setdefault(key,[]).append(event)
        decisions=[];attention=[]
        processed=0
        # Current formal offers take priority over historical reclassification.
        def priority(item):
            code,language,kind,dates=item[0]
            return (kind=='offer', max(dates,default=''), code)
        for key,events in sorted(groups.items(),key=priority,reverse=True):
            code,language,kind,dates=key
            material=[e for e,_ in all_events if e['stock_code']==code and e['language']==language and e['kind']==kind and any(x.url==e['url'] and x.public_date in dates for x in evidence)]
            prior_context=[]
            if kind!='offer':
                for file in (self.root/'classification').glob('*.json'):
                    prior=json.loads(file.read_text())
                    if prior.get('decision')=='confirmed' and prior.get('prospectus_public_date') and prior.get('stock_code')==code:
                        prior_context.append((prior.get('episode_id'),prior.get('prospectus_public_date')))
            urls={e['url'] for e in material}
            links={(x.url,x.role,x.public_date,x.stock_code,x.locator) for x in evidence if x.url in urls}
            paired=(kind=='offer' and {'announcement','prospectus'} <= {r[1] for r in links if r[3]==code})
            def input_key(version):
                return _hash(json.dumps({'ids':sorted(e['event_id'] for e in material),
                    'evidence':sorted(links),'classifier_rules':version,
                    'prior_ipo_episodes':sorted(set(prior_context))},sort_keys=True).encode())
            # Rule upgrades replay unresolved pairs, never reopen an already
            # confirmed delivery or consume the queue with single documents.
            cache=state['classification_inputs']
            previous=input_key(4)
            refresh=any(e['event_id'] in changed for e in material)
            recent=paired and (refresh or any(d>=cutoff for d in dates))
            prior_keys=[previous, input_key(5)] if paired else [previous]
            # A cached success is usable only while its classification file
            # exists. Rebuild missing current evidence without clearing receipts.
            def confirmed(k):
                return (cache.get(k,{}).get('decision')=='confirmed' and
                        (not recent or (self.root/'classification'/(k+'.json')).is_file()))
            if not refresh and any(confirmed(k) for k in prior_keys):continue
            identity=input_key(6) if paired else previous
            if paired and not recent and any(k in cache for k in prior_keys):continue
            cached=cache.get(identity)
            if recent and cached and cached['decision']=='confirmed' and not confirmed(identity):
                cached=None
            if cached and not (refresh and cached['decision']=='confirmed'):
                if not recent or cached['decision']=='confirmed':continue
                # A complete formal pair must never silently disappear into
                # the general queue of unrelated unclassified announcements.
                if not cached.get('retry_at') or now<datetime.fromisoformat(cached['retry_at']):
                    attention.append({'stock_code':code,'reason':cached.get('reason','offer_pair_unresolved'),
                                      'input_sha256':identity,'retry_at':cached.get('retry_at'),
                                      'details':cached.get('details',[])})
                    continue
            if any(state['download_failures'].get(e['event_id']) and now<datetime.fromisoformat(state['download_failures'][e['event_id']]['retry_at']) for e in material):continue
            if processed>=self.settings.max_classification_groups:break
            processed+=1
            paths={};failed=False
            for event in material:
                old_failure=state['download_failures'].get(event['event_id'])
                if old_failure and now<datetime.fromisoformat(old_failure['retry_at']):failed=True;continue
                try:
                    downloaded=self.downloader.download(event['url']);paths[event['event_id']]=downloaded.path
                    state['download_failures'].pop(event['event_id'],None)
                    self.store.record_stage([event['event_id']],'downloaded',downloaded.to_dict())
                except Exception as error:
                    seconds=max(300,int(getattr(error,'retry_after',None) or 0)+1)
                    state['download_failures'][event['event_id']]={'retry_at':(now+timedelta(seconds=seconds)).isoformat(),'error':type(error).__name__}
                    failed=True
            if failed:continue
            if kind=='offer':decision=classify_offer(material,paths,evidence)
            else:
                offers=[]
                for file in (self.root/'classification').glob('*.json'):
                    previous=json.loads(file.read_text())
                    if previous.get('decision')=='confirmed' and previous.get('prospectus_public_date') and previous.get('stock_code')==code:offers.append(previous)
                matching=[]
                for event in material:
                    for offer in offers:
                        possible=classify_followup(event,paths[event['event_id']],evidence,offer)
                        if possible['decision']=='confirmed':matching.append(possible)
                if matching and len({d['episode_id'] for d in matching})==1:
                    decision=dict(matching[0])
                    decision['assignments']=list({a['event_id']:a for d in matching for a in d['assignments']}.values())
                    decision['audit']=[a for d in matching for a in d['audit']]
                else:decision={'decision':'needs_classification','reason':'prior_episode_missing_or_ambiguous','audit':[],'assignments':[]}
            decision['service_input_sha256']=identity
            write_json(self.root/'classification'/(identity+'.json'),decision)
            # Classification proves document/issuer type, not whether a date-only
            # late-recovery record was published after service startup. Keep
            # baseline=2 until the precise title source promotes it (or an
            # operator explicitly authorizes historical replay elsewhere).
            if kind=='offer' and decision['decision']=='confirmed':
                for row in decision['audit']:
                    if row['event_id'] in {a['event_id'] for a in decision['assignments']}:
                        self.store.record_stage([row['event_id']],'classified_pdf',{
                            'episode_id':decision['episode_id'],'url':row['official_evidence'][0]['url'],
                            'sha256':row['cover']['sha256']})
            apply_classification(self.store,decision,promote_candidates=False)
            record={'decision':decision['decision'],'at':now.isoformat(),'reason':decision['reason']}
            if recent and decision['decision']!='confirmed':
                attempt=(cached or {}).get('attempts',0)+1
                delay=(300,900,3600,21600)[min(attempt,4)-1]
                # A complete pair published this morning must not wait six
                # hours after a format failure. HTTP Retry-After is separate.
                hk_now=now.astimezone(timezone(timedelta(hours=8)))
                if hk_now.date().isoformat() in dates and hk_now.hour < 12:
                    delay=min(delay,900)
                details=sorted({reason for a in decision.get('audit',[]) for reason in
                                [a.get('role_conflict'),a.get('rule'),*a.get('cover',{}).get('reasons',[])]
                                if reason})
                record.update(attempts=attempt,retry_at=(now+timedelta(seconds=delay)).isoformat(),
                              details=details)
                attention.append({'stock_code':code,'reason':decision['reason'],'details':details,
                                  'input_sha256':identity,'retry_at':record['retry_at']})
            cache[identity]=record
            if on_offer and kind=='offer' and decision['decision']=='confirmed':
                self._persist(state,'classification')
                on_offer()
            decisions.append({'decision':decision['decision'],'reason':decision['reason'],'input_sha256':identity})
        self._persist(state,'classification')
        return {'decisions':decisions,'offer_attention':attention,'snapshot_errors':errors,'download_failures':state['download_failures']}
    def work_cycle(self):
        if self.worker is None and not self.settings.enable_writer:return {'status':'disabled','results':[]}
        worker=self.worker or Worker(self.store,self.downloader,self.root/'research',self.settings.skill_paths,
            auto_article_kinds=self.settings.auto_article_kinds,
            offer_notice_enabled_since=self.settings.offer_notice_enabled_since if self.settings.offer_notice_config else None)
        results=worker.run_batch(self.settings.max_worker_groups,author_inputs=self.settings.author_inputs,**self.settings.writer_options)
        return {'status':'completed','results':results}
    def _publisher_health(self):
        """Read the last successful queue cycle independently of the process PID.

        Never call the token endpoint or propagate private provider diagnostics.
        """
        if not self.settings.publisher_health_path:return None
        try:
            data=json.loads(Path(self.settings.publisher_health_path).read_text())
            stamp=data.get('last_success_at')
            if not stamp:return {'ok':False,'reason':'publisher_no_success'}
            age=(_now()-datetime.fromisoformat(stamp)).total_seconds()
            if age < -60 or age > 600:
                return {'ok':False,'reason':'publisher_heartbeat_stale','last_success_at':stamp}
            if data.get('restart_requested') or data.get('consecutive_failures',0)>=3:
                return {'ok':False,'reason':'publisher_restarting','last_success_at':stamp}
            return {'ok':True,'last_success_at':stamp}
        except (OSError,ValueError,TypeError,AttributeError,OverflowError):
            return {'ok':False,'reason':'publisher_health_unavailable'}
    def _offer_coverage(self,db,now):
        """Reconcile recent HKEX document pairs against actual notice receipts.

        Start from observed official roles, never the output of the cover parser.
        This is read-only. A missing or uncertain receipt cannot authorize a replay.
        """
        if not self.settings.offer_notice_config:
            return []
        since=datetime.fromisoformat(self.settings.offer_notice_enabled_since)
        today=now.astimezone(timezone(timedelta(hours=8))).date()
        cutoff=(today-timedelta(days=7)).isoformat()
        links={}
        for row in self._state('classification').get('recent_offer_links',[]):
            if cutoff<=row['public_date']<=today.isoformat():
                links.setdefault((row['stock_code'],row['url']),set()).add((row['public_date'],row['role']))
        if not links:return []
        groups={}
        rows=db.execute("""SELECT e.payload,e.baseline,c.episode_id,c.document_role
            FROM events e LEFT JOIN worker_classifications c USING(event_id)
            WHERE json_extract(e.payload,'$.kind')='offer' AND e.baseline IN (0,2)""")
        for row in rows:
            event=json.loads(row['payload'])
            key=(event['stock_code'],event['url'])
            for day,role in links.get(key,()):
                if role not in ('announcement','prospectus'):continue
                group=groups.setdefault((day,key[0]),dict(roles={},episodes={},live=False))
                seen=datetime.fromisoformat(event['discovered_at'])
                if row['baseline']==0 and seen>=since:group['live']=True
                group['roles'][role]=min(seen,group['roles'].get(role,seen))
                if row['episode_id'] and row['document_role']==role:
                    group['episodes'].setdefault(row['episode_id'],set()).add(role)
        confirmed={row[0] for row in db.execute("""SELECT event_id FROM deliveries
                      WHERE channel='offer_opening_email' AND status='confirmed'""")}
        result=[]
        for (day,code),group in sorted(groups.items()):
            if not group['live'] or len(group['roles'])!=2:continue
            episodes={k for k,v in group['episodes'].items() if len(v)==2}
            state=('confirmed' if len(episodes)==1 and episodes<=confirmed else
                   'notice_unconfirmed' if len(episodes)==1 else 'classification_unconfirmed')
            result.append(dict(stock_code=code,public_date=day,status=state,
                               overdue=state!='confirmed' and now-max(group['roles'].values())>=timedelta(minutes=5)))
        return result

    def _health(self,result):
        for name,value in result.items():write_json(self.root/'health-components'/(name+'.json'),{'at':_now().isoformat(),'result':value})
        components={p.stem:json.loads(p.read_text()) for p in (self.root/'health-components').glob('*.json')}
        pipeline=self._state('classification')
        health={'at':_now().isoformat(),'alerts':self.store.alerts(),'external_delivery_enabled':False,'writer_enabled':self.settings.enable_writer,'components':components,'download_failures':pipeline.get('download_failures',{})}
        health['offer_notice_email_enabled']=bool(self.settings.offer_notice_config)
        classification=components.get('classification',{}).get('result',{})
        notice=components.get('offer_notices',{}).get('result',{})
        health['pipeline_process_alive']=bool(self._process is not None and self._process.is_alive())
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE');self.store._worker_schema(c)
            attention=[dict(r) for r in c.execute("""SELECT j.event_id,j.status,j.reason,j.updated_at
                FROM jobs j JOIN events e USING(event_id) WHERE j.status IN ('blocked','failed')
                OR (j.status='needs_classification' AND j.reason='classified_pdf_changed')
                OR (j.status='awaiting_source' AND json_extract(e.payload,'$.kind')='offer')""")]
            recovery=[dict(r) for r in c.execute("SELECT event_id,status,reason,retry_after FROM jobs WHERE status IN ('waiting_sources','awaiting_source') OR (status='pending' AND reason IS NOT NULL AND retry_after IS NOT NULL) ORDER BY retry_after,event_id")]
            counts={r['status']:r['count'] for r in c.execute('SELECT status,COUNT(*) AS count FROM jobs GROUP BY status')}
        # Reconcile outside the schema/update transaction so a mailbox or
        # disk issue cannot keep a write lock on the queue.
        with self.store.connect() as c:
            health['offer_coverage']=self._offer_coverage(c,_now())
        health['queue_counts']=counts
        health['queue_attention']=attention
        health['queue_recovery']=recovery
        health['ok']=not health['alerts'] and not classification.get('snapshot_errors') and not classification.get('offer_attention') and not health['download_failures'] and not attention and not notice.get('attention')
        if any(pair['overdue'] for pair in health['offer_coverage']):
            health['ok']=False
        publisher=self._publisher_health()
        if publisher is not None:
            health['publisher']=publisher
            health['ok']=health['ok'] and publisher['ok']
        write_json(self.root/'health.json',health);return health
    def cycle(self,scan=True,classify=False,work=False,now=None,*,on_offer=None):
        # Scan and pipeline have different locks, so a slow writer never owns the
        # discovery lock. Combined mode is for bounded foreground/offline runs.
        result={}
        if scan:
            with singleton_lock(self.root/'locks/scan.lock') as acquired:
                if acquired:result['scan']=self.scan_cycle(now)
                else:result['scan']={'status':'busy'}
        if classify:
            with singleton_lock(self.root/'locks/pipeline.lock') as acquired:
                if acquired:result['classification']=self.classify_cycle(now,on_offer=on_offer)
                else:result['pipeline']={'status':'busy'}
        if work:
            with singleton_lock(self.root/'locks/writer.lock') as acquired:
                if acquired:result['work']=self.work_cycle()
                else:result['work']={'status':'busy'}
        result['health']=self._health({k:v for k,v in result.items()})
        return result
    def dispatch_pipeline(self):
        def start(attribute,target):
            current=getattr(self,attribute,None)
            if current is not None and current.is_alive():return 'already_running'
            if current is not None:current.join(timeout=0)
            process=self.process_factory(target=target,args=(asdict(self.settings),),daemon=False)
            setattr(self,attribute,process)
            process.start()
            return 'started'

        result={'status':start('_process',_pipeline_process)}
        if self.settings.offer_notice_config:result['offer_notices']=start('_notice_process',_offer_notice_process)
        if self.settings.enable_writer:
            result['writer']=start('_writer_process',_writer_process)
            if self.settings.writer_processes>1:
                from functools import partial
                for slot in range(1,self.settings.writer_processes):
                    result[f'writer_{slot}']=start(f'_writer_process_{slot}',partial(_writer_process,slot=slot))
        return result
    def run_loop(self,stop,max_cycles=None,dispatch=True):
        count=0
        with singleton_lock(self.root/'locks/monitor-loop.lock') as acquired:
            if not acquired:return {'status':'already_running','cycles':0}
            while not stop.is_set() and (max_cycles is None or count<max_cycles):
                self.cycle(scan=True,classify=False,work=False)
                if dispatch:self.dispatch_pipeline()
                count+=1
                if max_cycles is not None and count>=max_cycles:break
                stop.wait(self.settings.scan_seconds)
        return {'status':'stopped','cycles':count}


def _pipeline_process(settings):
    service=LocalService(settings)
    # Only the activated watch process may send. Foreground scans and
    # classification replays remain free of external delivery side effects.
    callback=(lambda: _offer_notice_process(settings,wait_for_lock=True)) if service.settings.offer_notice_config else None
    service.cycle(scan=False,classify=True,on_offer=callback)


def _writer_process(settings,slot=0):
    service=LocalService(settings)
    if slot==0:
        service.cycle(scan=False,work=True)
        return
    # Separate processes isolate PDF rendering. The SQLite lease is the
    # authority for each episode, including across restarts.
    with singleton_lock(service.root/f'locks/writer-{slot}.lock') as acquired:
        if acquired:service._health({f'work_{slot}':service.work_cycle()})


def _offer_notice_process(settings,wait_for_lock=False):
    from .offer_notice import OfferNotices

    service=LocalService(settings)
    with singleton_lock(service.root/'locks/offer-notices.lock',wait_seconds=5 if wait_for_lock else 0) as acquired:
        if not acquired:return
        try:
            notice=OfferNotices(service.store,service.root/'classification',service.settings.offer_notice_config,
                                datetime.fromisoformat(service.settings.offer_notice_enabled_since),
                                research_root=service.root/'research')
            result=notice.cycle()
        except Exception:
            result={'attention':['offer_notice_cycle_failed'],'results':[]}
        service._health({'offer_notices':result})
