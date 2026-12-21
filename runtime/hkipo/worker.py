"""Bounded queue worker: verified PDFs -> existing writer -> local pending delivery.

Issuer/event/document-role confirmations are explicit, never model guesses.
No mail, draft API, scheduler installation or model calls during import.
"""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
import uuid
from .downloads import DownloadError,PDFDownloader
from .cli_runtime import ModelCapacityError
from .quota import QuotaDeferred,QuotaUnavailable,quota_deferral

SOURCE_RECHECK_SECONDS=900
SOURCE_WAIT_REASON='authoritative_source_unresolved'


def supplemental_sources(root, stock_code, mapping):
    """Freeze explicitly supplied PDFs for this stock; never search the network.

    The service can pass writer_options.supplemental_pdf_paths as a mapping
    {"00123": ["/private/research/leader-annual-report.pdf", ...]}. A stock's
    peer material is not an issuer-event document and cannot satisfy required
    announcement/prospectus roles. Content hashes participate in research ID.
    """
    if mapping is None:
        return []
    if not isinstance(mapping, dict):
        raise ValueError('supplemental_pdf_paths must map stock codes to local PDF paths')
    matched=[]
    target=str(stock_code).zfill(5)
    for key, paths in mapping.items():
        if not isinstance(key,str) or not key.isascii() or not key.isdigit() or not 1<=len(key)<=5:
            raise ValueError('supplemental source keys must be Hong Kong stock codes')
        if key.zfill(5)!=target:
            continue
        if matched:
            raise ValueError('duplicate normalized stock code in supplemental sources')
        if not isinstance(paths,(list,tuple)) or not 1<=len(paths)<=20:
            raise ValueError('supplemental sources need a bounded list of local PDF paths')
        matched=list(paths)
    frozen=[]
    for value in matched:
        if not isinstance(value,(str,Path)):
            raise ValueError('supplemental source path must be local')
        path=Path(value).expanduser().resolve(strict=True)
        if path.stat().st_size>100*1024*1024:
            raise ValueError('supplemental source PDF exceeds size limit')
        data=path.read_bytes()
        if not data.startswith(b'%PDF-'):
            raise ValueError('supplemental source must be a PDF')
        digest=hashlib.sha256(data).hexdigest()
        directory=Path(root)/'supplemental-pdfs';directory.mkdir(exist_ok=True)
        destination=directory/(digest+'.pdf')
        if not destination.exists():
            temporary=directory/(digest+'.'+uuid.uuid4().hex+'.tmp')
            try:
                temporary.write_bytes(data)
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
        elif hashlib.sha256(destination.read_bytes()).hexdigest()!=digest:
            raise ValueError('frozen supplemental PDF hash mismatch')
        if not any(row['sha256']==digest for row in frozen):
            frozen.append({'path':str(destination),'sha256':digest,'supplied_path':str(path)})
    return frozen

class Worker:
    def __init__(self,store,downloader,job_root,skill_paths,writer=None,worker_id=None,lease_seconds=1800,max_attempts=3,auto_article_kinds=None,offer_notice_enabled_since=None):
        self.store=store;self.downloader=downloader;self.root=Path(job_root).resolve();self.root.mkdir(parents=True,exist_ok=True)
        self.skill_paths=dict(skill_paths);self.writer=writer;self.id=worker_id or uuid.uuid4().hex
        self.lease_seconds=lease_seconds;self.max_attempts=max_attempts
        self.offer_notice_enabled_since=offer_notice_enabled_since
        self.auto_article_kinds=set(auto_article_kinds) if auto_article_kinds is not None else {'offer','allotment','exception'}
    def _finish(self,claim,status,reason=None,retry=0):
        changed=self.store.finish_claim(claim['token'],status,reason,retry_seconds=retry)
        return {'status':status if changed else 'lease_lost','event_ids':claim['event_ids'],'reason':reason}
    def _classified_hash(self,event,episode):
        with self.store.connect() as db:
            row=db.execute("SELECT details FROM worker_stages WHERE event_id=? AND stage='classified_pdf' ORDER BY at DESC LIMIT 1",
                           (event['event_id'],)).fetchone()
        if row:
            info=json.loads(row['details'])
            if info.get('episode_id')==episode and info.get('url')==event['url']:
                return info['sha256']
        return None

    def run_one(self,author_inputs=None,supplemental_pdf_paths=None,auto_peer_sources=False,**writer_options):
        # Injected writer recommended for offline validation. Real writer is
        # imported/called only when this explicit method passes every local gate.
        options={'offer_notice_enabled_since':self.offer_notice_enabled_since} if self.offer_notice_enabled_since else {}
        claim=self.store.claim_job_group(self.id,self.lease_seconds,self.max_attempts,**options)
        if claim is None:return {'status':'idle'}
        owned=set(claim['event_ids']);classes=claim['classifications']
        seed=next(e for e in claim['events'] if e['event_id'] in owned)
        classification=classes.get(seed['event_id'])
        for event in claim['events']:
            if event['event_id'] in owned:self.store.record_stage([event['event_id']],'first_seen',{'discovered_at':event['discovered_at'],'published_at':event['published_at'],'published_precision':'date' if event['source'].startswith('new-listings-') else 'source_value'})
        if not classification:
            return self._finish(claim,'needs_classification','issuer_event_and_document_role_unconfirmed')
        expected={'offer':'ipo_offer','allotment':'ipo_allotment','exception':'ipo_exception'}.get(seed['kind'])
        if classification['issuer_type']!='common_equity' or classification['event_type']!=expected:
            return self._finish(claim,'needs_classification','not_confirmed_ordinary_equity_ipo_event')
        episode=classification['episode_id']
        selected=[e for e in claim['events'] if classes.get(e['event_id'],{}).get('episode_id')==episode and classes[e['event_id']]['issuer_type']=='common_equity' and classes[e['event_id']]['event_type']==expected]
        roles={classes[e['event_id']]['document_role'] for e in selected}
        if seed['kind']=='offer' and not {'announcement','prospectus'}.issubset(roles):
            return self._finish(claim,'waiting_sources','formal_announcement_and_prospectus_required')
        if seed['kind']!='offer' and seed['kind'] not in roles:
            return self._finish(claim,'needs_classification','document_role_not_confirmed')
        skill=self.skill_paths.get(seed['kind'])
        if not skill:return self._finish(claim,'blocked','writing_skill_missing')
        stop=threading.Event();lost=threading.Event()
        def heartbeat():
            while not stop.wait(max(.2,self.lease_seconds/3)):
                if not self.store.renew_claim(claim['token'],self.lease_seconds):lost.set();return
        thread=threading.Thread(target=heartbeat,daemon=True);thread.start()
        try:
            downloads=[]
            for event in sorted(selected,key=lambda e:e['event_id']):
                expected_hash=self._classified_hash(event,episode) if seed['kind']=='offer' else None
                cached=(self.downloader.recent_verified(event['url'],expected_hash)
                        if expected_hash and isinstance(self.downloader,PDFDownloader)
                        and not claim['rechecking_sources'] and claim['attempts']==1 else None)
                download=cached or self.downloader.download(event['url'])
                downloads.append((event,download))
                self.store.record_stage([event['event_id']],'downloaded',download.to_dict())
                if expected_hash and download.sha256!=expected_hash:
                    return self._finish(claim,'needs_classification','classified_pdf_changed')
            identity={'stock_code':seed['stock_code'],'kind':seed['kind'],'episode_id':episode,'sources':sorted((e['event_id'],d.sha256) for e,d in downloads)}
            supplements=supplemental_sources(self.root,seed['stock_code'],supplemental_pdf_paths) if seed['kind']=='offer' else []
            if (auto_peer_sources is True and seed['kind']=='offer' and 'offer' in self.auto_article_kinds
                    and not supplements):
                from .peer_sources import collect_peer_sources,PeerSourceError
                prospectus=next((e,d) for e,d in downloads if classes[e['event_id']]['document_role']=='prospectus')
                try:
                    peer_paths=collect_peer_sources(self.root,prospectus[1].path,
                        prospectus[0]['published_at'],model=writer_options.get('model'),
                        settings_path=writer_options.get('settings_path'))
                    if not peer_paths:raise PeerSourceError('no_verified_peer')
                    supplements=supplemental_sources(self.root,seed['stock_code'],{seed['stock_code']:peer_paths})
                except PeerSourceError as error:
                    code=str(error)
                    if not (code.startswith('peer_') and code.isascii() and code.replace('_','').isalnum() and len(code)<=64):
                        code='peer_collection_unavailable'
                    self.store.record_stage(claim['event_ids'],'blocked',{'safe_error':code})
                    return self._finish(claim,'awaiting_source','peer_sources_unavailable',SOURCE_RECHECK_SECONDS)
            if supplements:identity['supplemental_sha256s']=sorted(row['sha256'] for row in supplements)
            research_id=hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
            previous=self.store.research_run(research_id)
            if previous and previous['status']=='ready_for_delivery':
                return self._finish(claim,'ready_for_delivery','existing_identical_source_hashes')
            if previous and previous['status']=='awaiting_source':
                # Hashes are checked against a fresh official download. Keep
                # the reviewed manuscript while the evidence is unchanged.
                return self._finish(claim,'awaiting_source',SOURCE_WAIT_REASON,SOURCE_RECHECK_SECONDS)
            if lost.is_set() or not self.store.renew_claim(claim['token'],self.lease_seconds):return {'status':'lease_lost','event_ids':claim['event_ids']}
            logical_event_id=hashlib.sha256(json.dumps({'stock_code':seed['stock_code'],'kind':seed['kind'],'episode_id':episode},sort_keys=True).encode()).hexdigest()
            event=dict(seed,event_id=logical_event_id,research_id=research_id,source_event_ids=[e['event_id'] for e,_ in downloads],source_events=[e for e,_ in downloads],source_hashes=[d.to_dict() for _,d in downloads],episode_id=episode)
            if supplements:event['supplemental_sources']=supplements
            if seed['kind'] not in self.auto_article_kinds:
                committed=self.store.finish_research_claim(claim['token'],research_id,{'event':event,'source_identity':identity},'material_only','author_reply_route')
                return {'status':'material_only' if committed else 'lease_lost','event_ids':claim['event_ids'],'research_id':research_id,'reason':'author_reply_route'}
            writer=self.writer
            if writer is None:
                from .writer import write_article
                writer=write_article
            directory=self.root/research_id
            self.store.research_run(research_id,{'event':event,'source_identity':identity},'writing')
            pdf_paths=list(dict.fromkeys([d.path for _,d in downloads]+[row['path'] for row in supplements]))
            result=writer(event=event,pdf_paths=pdf_paths,job_dir=directory,skill_path=skill,author_inputs=author_inputs or {},**writer_options)
            if lost.is_set() or not self.store.renew_claim(claim['token'],self.lease_seconds):return {'status':'lease_lost','event_ids':claim['event_ids']}
            defer=result.get('quota_defer') if result.get('status')=='deferred' else None
            verified=quota_deferral(defer.get('observation')) if isinstance(defer,dict) else None
            if verified:
                committed=self.store.defer_research_claim(claim['token'],research_id,{'event':event,'writer_result':result,'source_identity':identity},verified)
                return {'status':'deferred' if committed else 'lease_lost','event_ids':claim['event_ids'],'research_id':research_id,'reason':verified['reason'],'retry_at':verified['retry_at']}
            status={'ready_for_delivery':'ready_for_delivery','revision_pending':'revision_pending',
                    'needs_source':'awaiting_source'}.get(result.get('status'),'blocked')
            reason=None if status=='ready_for_delivery' else (result.get('reason') or 'writer_requires_attention')
            interval=result.get('retry_after_seconds')
            retry=interval if type(interval) is int and 1<=interval<=3600 else 60
            if status=='awaiting_source':
                reason=SOURCE_WAIT_REASON;retry=SOURCE_RECHECK_SECONDS
            committed=self.store.finish_research_claim(claim['token'],research_id,{'event':event,'writer_result':result,'source_identity':identity},status,reason,retry_seconds=retry)
            answer={'status':status if committed else 'lease_lost','event_ids':claim['event_ids'],'reason':reason}
            if not committed:return answer
            self.store.record_stage(claim['event_ids'],'written',{'research_id':research_id,'status':status,'written_at':datetime.now(timezone.utc).isoformat()})
            answer.update(research_id=research_id,logical_event_id=logical_event_id,writer_result=result)
            return answer
        except ModelCapacityError:
            # Release the slot, keep completed draft checksums, and let other
            # offers proceed. This is neither a bad article nor a quota reset.
            return self._finish(claim,'awaiting_source','model_capacity',300)
        except QuotaDeferred as error:
            # Peer selection can encounter a real limit before a research ID exists.
            wait=quota_deferral(error.observation)
            if wait:
                delay=max(1,int(wait['retry_at']-datetime.now(timezone.utc).timestamp())+1)
                return self._finish(claim,'awaiting_source',wait['reason'],delay)
            return self._finish(claim,'awaiting_source','quota_check_unavailable',SOURCE_RECHECK_SECONDS)
        except QuotaUnavailable:
            # A transport outage is not a failed manuscript. Check live limits
            # again later, never infer a reset or run while access is unknown.
            return self._finish(claim,'awaiting_source','quota_check_unavailable',SOURCE_RECHECK_SECONDS)
        except DownloadError as error:
            self.store.record_stage(claim['event_ids'],'blocked',{'safe_error':str(error)})
            if error.retry_after is not None:
                return self._finish(claim,'awaiting_source','official_download_rate_limited',max(300,int(error.retry_after)+1))
            if claim['rechecking_sources'] or (claim['attempts']>=self.max_attempts and str(error) in {
                    'download_recovery_exhausted','download_transport_failed','http_status_404'}):
                return self._finish(claim,'awaiting_source','official_download_retry',SOURCE_RECHECK_SECONDS)
            return self._finish(claim,'failed','download_failed',retry=300)
        except Exception as error:
            # Never persist raw model/HTTP error messages, which may contain
            # headers, private configuration or prompt contents.
            self.store.record_stage(claim['event_ids'],'blocked',{'error_type':type(error).__name__})
            return self._finish(claim,'failed','worker_failed_'+type(error).__name__,retry=300)
        finally:
            stop.set();thread.join(timeout=2)
    def run_batch(self,max_groups=10,**options):
        if not 1<=max_groups<=100:raise ValueError('Batch must be bounded')
        results=[]
        for _ in range(max_groups):
            result=self.run_one(**options)
            if result['status']=='idle':break
            results.append(result)
        return results
