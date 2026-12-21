"""Read the current offer manuscript without starting writing or publication."""
import json
from pathlib import Path
import re

from .delivery import verify_release
from .quality import validate_bundle
from .render import article_text
from .visual import trusted_visuals


def _latest(db, episode):
    return db.execute("""SELECT * FROM research_runs WHERE json_valid(payload)
        AND json_extract(payload,'$.event.episode_id')=?
        AND json_extract(payload,'$.event.kind')='offer'
        AND status<>'superseded' ORDER BY updated_at DESC,research_id DESC LIMIT 1""", (episode,)).fetchone()


def _phase(state, reason=None):
    if reason in {'model_capacity', 'ModelCapacityError'}:
        return '写作或复核遇到模型繁忙，已安排重试。文章通过独立审核后发送。'
    if state == 'awaiting_source' and reason == 'peer_sources_unavailable':
        return '正式招股文件已确认。正在补核同行估值资料，文章会在资料齐备并通过审核后发送。'
    if reason in {'quota_reserve', 'quota_window_exhausted', 'quota_deferred'}:
        return '尚未完成：模型额度保护暂停中，等待额度恢复后继续。'
    return {
        'pending': '尚未开写：已进入处理队列。',
        'preparing': '尚未成稿：正在整理正式资料并准备写作。',
        'running': '尚未成稿：正在采集或整理正式资料。',
        'writing': '尚未完成：正在写作或独立审核。',
        'revision_pending': '已有初稿：独立审核尚未通过，正在继续修订。',
        'waiting_sources': '尚未成稿：等待补齐招股公告和招股书。',
        'awaiting_source': '尚未完成：等待补充或重新核实正式来源。',
        'needs_source': '已有初稿：审核要求补充来源，仍在核实。',
        'needs_visual_review': '尚未完成：等待核实来源中的关键图表。',
        'needs_scoped_visual_review': '已有初稿：等待核实来源中的关键图表。',
        'deferred': '尚未完成：处理暂时暂停，等待恢复。',
        'blocked': '尚未完成：流程受阻，需要处理后继续。',
        'failed': '尚未完成：本轮处理失败，等待重试或修复。',
        'needs_attention': '已有初稿：仍有审核问题需要处理。',
        'material_only': '资料已整理，尚未进入自动写作。',
    }.get(state, '当前写作状态暂无法核实。')


def _inside(job, value):
    path = Path(value).resolve(strict=True)
    if not path.is_relative_to(job):
        raise ValueError('article_checkpoint_outside_job')
    return path


def _reviewed_text(job, status, event_id):
    # A frozen release has the strongest existing checks, including Word QA.
    release_path = job / 'release.json'
    if release_path.is_file():
        release = json.loads(release_path.read_text())
        if release.get('request_id') == status.get('request_id'):
            if release.get('event_id') != event_id:
                raise ValueError('article_release_changed')
            return verify_release(release)['text']
    # Content may be finished before Word visual QA and publication. Recheck
    # the same fact/source/review gates; do not label an unreviewed draft ready.
    bundle_path = _inside(job, status['bundle_path'])
    review_path = _inside(job, status['review_path'])
    quality_path = _inside(job, status['quality_path'])
    bundle = json.loads(bundle_path.read_text())
    review = json.loads(review_path.read_text())
    if bundle.get('event_id') != event_id or bundle.get('kind') != 'offer':
        raise ValueError('article_identity_mismatch')
    if json.loads(quality_path.read_text()).get('pass') is not True:
        raise ValueError('article_quality_not_passed')
    sources = json.loads((job / 'sources/manifest.json').read_text())
    visual_paths, visual_hashes, _ = trusted_visuals(status.get('visual_registry'), sources)
    quality = validate_bundle(bundle, sources, review, visual_reviews=visual_paths,
        trusted_visual_review_sha256s=visual_hashes, source_mode=status.get('source_mode', 'legacy_strict'),
        scoped_visual_registry=status.get('scoped_visual_registry'),
        scope_approval_registry=status.get('scope_approval_registry'),
        bundle_path=str(bundle_path), review_path=str(review_path))
    if quality.get('pass') is not True:
        raise ValueError('article_current_quality_not_passed')
    # Render from the revalidated bundle, never an unrelated or stale txt file.
    return article_text(bundle['article'])


def current_article(store, episode, research_root=None):
    """Return a reader-facing status and, only for verified current content, text."""
    try:
        with store.connect() as db:
            row = _latest(db, episode)
            if row is None:
                queued = db.execute('''SELECT j.status,j.reason FROM jobs j
                    JOIN worker_classifications c USING(event_id)
                    WHERE c.episode_id=? AND c.event_type='ipo_offer'
                    ORDER BY j.updated_at DESC LIMIT 1''', (episode,)).fetchone()
                return _phase(queued['status'], queued['reason']) if queued else '尚未开写：未找到文章写作记录。', None
            payload = json.loads(row['payload'])
            publication = None
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='publication_runs'").fetchone():
                publication = db.execute('SELECT * FROM publication_runs WHERE research_id=?', (row['research_id'],)).fetchone()
        result = payload.get('writer_result', {})
        status = result
        job = None
        raw_status = None
        if research_root is not None and re.fullmatch(r'[0-9a-f]{64}', row['research_id']):
            job = (Path(research_root).resolve() / row['research_id']).resolve()
            try:
                raw_status = (job / 'status.json').read_bytes()
                status = json.loads(raw_status)
            except (OSError, ValueError):
                if row['status'] != 'ready_for_delivery':
                    return _phase(row['status'], result.get('reason')), None
                raise
        if row['status'] != 'ready_for_delivery' or status.get('status') != 'ready_for_delivery':
            phase = status.get('status') or row['status']
            if phase == 'ready_for_delivery':
                phase = row['status']
            return _phase(phase, status.get('reason')), None
        if job is None or not status.get('request_id') or status['request_id'] != result.get('request_id'):
            return '文章已有成稿，但当前版本和审核状态暂无法核实，暂不附全文。', None
        text = _reviewed_text(job, status, payload['event']['event_id'])
        with store.connect() as db:
            current = _latest(db, episode)
        if (current is None or dict(current) != dict(row)
                or (job / 'status.json').read_bytes() != raw_status):
            return '文章版本正在更新，暂不附旧版本全文。', None
        message = '文章已写好并通过内容审核。'
        report = json.loads(publication['report']) if publication else {}
        confirmed = {'confirmed', 'already_confirmed'}
        if report.get('email', {}).get('status') in confirmed:
            message += '分析邮件已发送。'
        if report.get('draft', {}).get('status') in confirmed:
            message += '公众号私有草稿已保存，等待作者预览发表。'
        elif publication and publication['status'] in {'blocked', 'needs_attention'}:
            message += '排版或投递环节仍有问题需要处理。'
        elif (not (job / 'release.json').is_file() or
              json.loads((job / 'release.json').read_text()).get('request_id') != status['request_id']):
            message += 'Word排版验收及后续投递仍在处理。'
        else:
            message += '后续投递尚未全部完成。'
        return message, text
    except Exception:
        # Status errors must not suppress the fixed reminder or expose private
        # diagnostics. Unverified content is never inserted into the email.
        return '当前写作状态暂无法核实，暂不附文章全文；需要检查写作或审核记录。', None
