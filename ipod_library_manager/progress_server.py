#!/usr/bin/env python3
"""Read-only, loopback-only progress page for the iPod preparation jobs."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from collections import Counter, deque
import argparse
import datetime
import json
import re
import shutil
import time
import os

BASE = Path(__file__).resolve().parent
from .config import data_root
DATA_ROOT = data_root()
DEVICE_MOUNT = None
BACKUP_ROOT = None
TRANSFER_SAMPLES = {}
CATALOG_ROUTES = {
    '/collection': ('catalog.html', 'text/html; charset=utf-8'),
    '/catalog.csv': ('catalog.csv', 'text/csv; charset=utf-8'),
    '/catalog.json': ('catalog.json', 'application/json; charset=utf-8'),
    '/catalog-report.json': ('catalog-report.json', 'application/json; charset=utf-8'),
}


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def source_kind(source_url):
    parsed = urlparse(str(source_url or ''))
    host = (parsed.hostname or '').lower()
    if host == 'youtu.be' or host == 'youtube.com' or host.endswith('.youtube.com'):
        return 'youtube'
    if host == 'archive.org' or host.endswith('.archive.org'):
        return 'archive'
    if parsed.scheme in ('http', 'https'):
        return 'other_host'
    if str(source_url).startswith('/') or parsed.scheme == 'file':
        return 'local'
    return 'unknown'


def retry_status(base):
    queue = read_json(base / 'retry-queue.json', {})
    if not queue:
        return read_json(base / 'library' / 'retry-status.json', {})
    tracks = list((queue.get('tracks') or {}).values())
    states = {}
    for track in tracks:
        state = track.get('status', 'unknown')
        states[state] = states.get(state, 0) + 1
    counts = dict.fromkeys(('youtube', 'archive', 'other_host', 'local', 'unknown'), 0)
    lossless = 0
    for item in read_json(base / 'retry-staging' / 'manifest.json', {}).values():
        path = base / 'retry-staging' / item.get('file', '')
        if not path.is_file():
            continue
        counts[source_kind((item.get('source') or {}).get('url'))] += 1
        codec = str((item.get('input_audio') or {}).get('codec') or '').lower()
        lossless += int('flac' in codec or 'alac' in codec)
    return {'total': len(tracks), 'attempted': sum(bool(t.get('attempts')) for t in tracks),
            'attempts_total': sum(len(t.get('attempts') or []) for t in tracks),
            'succeeded': sum(states.get(k, 0) for k in ('staged', 'merged')),
            'resolved_by_bulk': states.get('resolved_by_bulk', 0),
            'failed': states.get('exhausted', 0)+states.get('fallback_exhausted',0), 'states': states,
            'state': 'running' if states.get('running') else 'waiting to retry' if states.get('retry_wait') else 'queued' if any(k not in ('staged','merged','resolved_by_bulk','exhausted','fallback_accepted','fallback_exhausted') for k in states) else 'complete',
            'source_counts': counts, 'lossless_input_count': lossless}


def transfer_status(base):
    transfer = read_json(base / 'transfer-progress.json', {})
    transfer['observation_source']='saved_status'
    if transfer.get('state') == 'copying':
        try:
            mount=DEVICE_MOUNT or transfer.get('device_mount')
            if not mount:raise OSError('No device mount configured')
            free = shutil.disk_usage(mount).free
            baseline = transfer.get('device_start_free_bytes', transfer.get('baseline_device_free_bytes'))
            if baseline is None:raise OSError('No transfer baseline provided')
            transfer['device_free_bytes'] = free
            transfer['copied_bytes_estimate'] = min(transfer.get('playlist_bytes', 0), max(0, baseline - free))
            transfer['observation_source']='live_free_space_estimate'
            transfer['observation_updated_at']=time.time()
        except OSError:
            transfer['copied_bytes_estimate'] = transfer.get('copied_bytes_estimate', transfer.get('added_bytes_since_first_track', 0))
    return transfer


def transfer_view(base,transfer):
    now=time.time();state=transfer.get('phase') or transfer.get('state','not_started')
    total=transfer.get('playlist_bytes')
    verified=state=='verified_complete'
    copied=total if verified else transfer.get('copied_bytes_estimate')
    observed=transfer.get('observation_updated_at',transfer.get('updated_at'))
    if isinstance(observed,str):
        try:observed=datetime.datetime.fromisoformat(observed).timestamp()
        except ValueError:observed=None
    stale=max(0,now-observed) if isinstance(observed,(int,float)) else None
    key=(str(base.resolve()),transfer.get('playlist'),total,transfer.get('device_start_free_bytes'))
    samples=TRANSFER_SAMPLES.setdefault(key,deque(maxlen=180))
    if state=='copying' and isinstance(copied,(int,float)) and (not samples or now-samples[-1]['at']>=1):
        samples.append({'at':now,'bytes':max(0,copied)})
    rate=None;eta=None
    if state=='copying' and stale is not None and stale<=30 and len(samples)>=2:
        older=next((s for s in reversed(samples) if now-s['at']>=15),None)
        if older and copied>older['bytes']:
            rate=(copied-older['bytes'])/(now-older['at'])
            if total and rate:eta=max(0,(total-copied)/rate)
    return {**transfer,'state':state,'target_tracks':transfer.get('playlist_rows'),
            'copied_tracks':transfer.get('copied_tracks',transfer.get('verified_tracks') if verified else None),
            'total_bytes':total,'copied_bytes':copied,'verified':verified,
            'percent':min(100,100*copied/total) if total and isinstance(copied,(int,float)) else None,
            'observation_age_seconds':stale,'stale':stale is None or stale>30,
            'rate_bytes_per_second':rate,'eta_seconds':eta,'samples':list(samples),
            'verification_note':'Device files and playlist checks completed; physical playback is separate.' if verified else 'Disk-space progress is an estimate. Final file, tag and playlist checks follow copying.'}


def requested_collections(base,catalogs,downloaded_ids,aliases,selected_ids,device_verified=False,active_playlists=None):
    by_id={c.get('id'):c for c in catalogs if c.get('id')}
    labels=read_json(base/'playlist-labels.json',{})
    if 'labels' in labels:labels=labels['labels']
    try:links=(base/'playlists.txt').read_text().splitlines()
    except OSError:links=[]
    rows=[];seen=set()
    for url in links:
        url=url.strip().split('?',1)[0]
        if not url or url.startswith('#'):continue
        identifier=url.rsplit('/',1)[-1]
        if identifier in seen:continue
        seen.add(identifier);catalog=by_id.get(identifier)
        label=labels.get(identifier)
        if isinstance(label,dict):label=label.get('name')
        tracks=catalog.get('tracks',[]) if catalog else []
        canonical=[aliases.get(t.get('id'),t.get('id')) for t in tracks]
        actual=(active_playlists or {}).get(catalog.get('name') if catalog else label or '',[]) if active_playlists is not None else None
        selected=(sum(i in set(canonical) for i in actual) if actual is not None else sum(i in selected_ids for i in canonical)) if catalog else None
        rows.append({'id':identifier,'url':url,'name':catalog.get('name') if catalog else label or 'Playlist awaiting access',
                     'name_confirmed':bool(catalog or label),'resolved':catalog is not None,
                     'source_tracks':len(tracks) if catalog else None,
                     'source_unique_tracks':len({t.get('id') for t in tracks}) if catalog else None,
                     'downloaded_entries':sum(t.get('id') in downloaded_ids for t in tracks) if catalog else None,
                     'selected_entries':selected,'selected_unique_recordings':len(set(canonical)&set(actual)) if catalog and actual is not None else len({i for i in canonical if i in selected_ids}) if catalog else None,
                     'available_on_device_unique_recordings':len(set(canonical)&selected_ids) if catalog and device_verified else None,
                     'current_playlist_total_entries':len(actual) if actual is not None else None,
                     'device_verified_entries':selected if device_verified and catalog else None,
                     'unavailable_entries':len(catalog.get('unavailable',[])) if catalog else None,
                     'status':'track_list_resolved' if catalog else 'needs_playlist_access',
                     'reason':None if catalog else 'No readable track-list snapshot yet. Counts and coverage are unknown; this is not an empty playlist.'})
    return rows


def future_work(base,selected_ids=None,device_verified=False):
    selected_ids=selected_ids or set()
    future={}
    for folder in ['rnb-replacements','current-song-replacements','replacements-v2']:
        name='replacement-status.json' if folder=='replacements-v2' else 'status.json'
        for identifier,row in read_json(base/'diagnostics'/folder/name,{}).get('tracks',{}).items():
            if identifier in future:continue
            state=row.get('state','pending')
            future[identifier]={'id':identifier,'title':row.get('name') or row.get('title') or identifier,
                                'artist':row.get('artist'),'state':state,
                                'candidate_ready':state=='future_candidate_ready','group':folder,
                                'candidate_in_active_transfer':False,
                                'recording_already_selected':identifier in selected_ids,
                                'recording_in_verified_collection':device_verified and identifier in selected_ids}
    request_records=read_json(base/'diagnostics/new-track-requests.json',{}).get('tracks',{})
    requests=[]
    for p in sorted((base/'diagnostics').glob('new-track-*.json')):
        row=read_json(p,{})
        if not row.get('id'):continue
        requested=request_records.get(row['id'],{})
        requests.append({'id':row['id'],'title':row.get('name','Requested track'),
                         'artist':'; '.join(a.get('name','') for a in row.get('artists',[])),
                         'state':'verified_on_device' if device_verified and row['id'] in selected_ids else requested.get('state','metadata_found'),
                         'prepared':requested.get('prepared') is True,
                         'profile':requested.get('profile'),
                         'duration_note':requested.get('duration_note'),
                         'source_label':requested.get('source'),
                         'has_preparation_proof':bool(requested.get('proof')),
                         'requested_playlists':requested.get('requested_playlists',[]),
                         'in_current_target':row['id'] in selected_ids or requested.get('in_current_target') is True})
    return {'items':list(future.values()),'candidate_files_ready':sum(r['candidate_ready'] for r in future.values()),
            'needs_review_or_source':sum(not r['candidate_ready'] for r in future.values()),'new_requests':requests,
            'note':'Candidate history is separate from active-file verification. Recordings already in the verified collection are labeled explicitly; new candidates are not imported automatically.'}


def new_acquisition_status(base):
    root=base/'new-playlist-downloads'
    observed=read_json(root/'acquisition-status.json',{})
    if not observed:return {'configured':False,'state':'not_started','running_verified':False,'new_files':0,'_new_ids':[]}
    now=time.time();updated=observed.get('updated_at');age=max(0,now-updated) if isinstance(updated,(int,float)) else None
    pid=observed.get('pid');alive=False
    if isinstance(pid,int) and pid>1:
        try:os.kill(pid,0);alive=True
        except PermissionError:alive=True  # Process exists, but signal permission is restricted.
        except ProcessLookupError:pass
    running=observed.get('state')=='running' and alive and age is not None and age<=120
    queue=read_json(root/'retry-queue.json',{}).get('tracks',{})
    counts=dict(Counter(r.get('status','unknown') for r in queue.values())) or observed.get('queue_counts',{})
    files=read_json(root/'library/manifest.json',{})
    fresh=[]
    for identifier,row in files.items():
        if row.get('existing_reference') or row.get('availability_only'):continue
        raw=row.get('file')
        if not raw:continue
        path=Path(raw) if Path(raw).is_absolute() else root/'library'/raw
        if path.is_file():fresh.append({'id':identifier,'title':row.get('track',{}).get('name',identifier)})
    state='running' if running else observed.get('state','unknown')
    if state=='running' and not running:state='observation_pending'
    return {'configured':True,'state':state,'running_verified':running,'pid':pid,'pid_alive':alive,
            'observation_age_seconds':age,'workers':observed.get('workers'),'new_ids_queued':observed.get('queued_new_ids'),
            'existing_availability_references':observed.get('existing_reference_ids'),
            'new_files':len(fresh),'_new_ids':[r['id'] for r in fresh],'recent_new_files':fresh[-4:][::-1],
            'queue_counts':counts,'all_terminal':observed.get('all_terminal') is True,
            'note':'Isolated acquisition only. Existing references are availability records, not source-QC approval. New files are not added to the verified iPod collection.'}


def new_preparation_status(base):
    root=base/'new-playlist-downloads';diag=root/'diagnostics'
    audit=read_json(diag/'new-batch-audit.json',{})
    qc=read_json(diag/'fresh-source-quality-plan.json',{})
    mixed=read_json(root/'mixed-library/progress.json',{})
    verified=read_json(root/'mixed-library/final-verification.json',{})
    native=read_json(diag/'native-import-status.json',{})
    target=read_json(diag/'next-music-playlist-plan.json',{})
    age=max(0,time.time()-native['updated_at']) if isinstance(native.get('updated_at'),(int,float)) else None
    alive=False
    if isinstance(native.get('pid'),int) and native['pid']>1:
        try:os.kill(native['pid'],0);alive=True
        except PermissionError:alive=True
        except ProcessLookupError:pass
    return {'configured':bool(audit or qc or mixed or native),
            'audit':{k:audit.get(k) for k in ['state','tested','expected','mac_decoders_pass','actual_failures']},
            'qc':{'state':qc.get('state'),'counts':qc.get('counts',{}),'total':qc.get('entry_count')},
            'mixed':{k:mixed.get(k) for k in ['state','completed','total','ALAC_count','AAC_count','bytes']},
            'verification_passed':verified.get('passed') is True,
            'native':{**{k:native.get(k) for k in ['state','imported','expected','Music_stage_only','ready_for_device_sync']},
                      'running_verified':native.get('state')=='importing' and alive and age is not None and age<=120},
            'next_target':{k:target.get(k) for k in ['state','unique_tracks','protected_existing_tracks','new_tracks','bytes','free_after_reserve_bytes','fits_with_reserve']},
            'device_copy_verified':False,
            'note':'New preparation and Music staging are Mac-only. The verified device collection above is separate; these additions are not claimed on the iPod.'}


def tracker_view(base,catalogs,downloaded,transfer,backup):
    diag=base/'diagnostics'
    qc=read_json(diag/'source-quality-plan.json',{})
    counts=qc.get('counts') or dict(Counter(r.get('status','pending') for r in qc.get('entries',{}).values()))
    mixed=read_json(base/'mixed-library/progress.json',{})
    imported=read_json(diag/'mixed-mac-import-status.json',{})
    plan=read_json(diag/'mixed-playlist-plan.json',{})
    aliases=plan.get('effective_alias_to_canonical') or plan.get('alias_to_canonical',{})
    active_targets=read_json(diag/'mixed-final-playlist-targets.json',{})
    selected=set(active_targets.get('tracks',{})) if active_targets.get('unique_tracks')==transfer.get('playlist_rows') else set(imported.get('tracks',{}))
    if transfer.get('playlist_rows') is not None and len(selected)!=transfer['playlist_rows']:
        selected=set()  # Do not use a different cohort to label active playlist coverage.
    transfer_data=transfer_view(base,transfer)
    acquisition=new_acquisition_status(base)
    downloaded=downloaded|set(acquisition.pop('_new_ids',[]))
    downloaded|=selected
    active_playlists={p['name']:p.get('canonical_ids',[]) for p in active_targets.get('targets',[])} if set(active_targets.get('tracks',{}))==selected else None
    requested=requested_collections(base,catalogs,downloaded,aliases,selected,transfer_data['verified'],active_playlists)
    union={t.get('id') for c in catalogs for t in c.get('tracks',[])}
    organization_path=diag/'organization-plan.json'
    if not organization_path.is_file():
        candidates=sorted(diag.glob('organization-plan-*.json'),key=lambda p:p.stat().st_mtime,reverse=True)
        organization_path=candidates[0] if candidates else organization_path
    organization=read_json(organization_path,{})
    memberships=sum(len(c.get('tracks',[])) for c in catalogs)
    overlap=[]
    resolved=[r for r in requested if r['resolved']]
    catalog_sets={c['id']:{t['id'] for t in c.get('tracks',[])} for c in catalogs if c.get('id')}
    for left in resolved:
        overlap.append([len(catalog_sets[left['id']] & catalog_sets[right['id']]) for right in resolved])
    exact=len(plan.get('known_verified_aliases',[]))+len(plan.get('additional_exact_pcm_aliases',[]))
    recording=len(plan.get('recording_id_alias_overlay',{}).get('aliases',{}))
    audit=read_json(diag/'mac-ready-audit-loop-status.json',{}) or read_json(diag/'mac-ready-audit.json',{})
    mac_checked=audit.get('cohort_entries',audit.get('tested'))
    original=read_json((BACKUP_ROOT or base.parent/'ipod-backup')/'catalog-report.json',{})
    future=future_work(base,selected,transfer_data['verified'])
    known_names={r['name'].strip().casefold() for r in requested if r['name_confirmed']}
    unmatched_names=sorted({r['name'] for item in future['new_requests'] for r in item.get('requested_playlists',[]) if r.get('name') and r['name'].strip().casefold() not in known_names})
    return {'requested_collections':requested,'request_count':len(requested),'resolved_request_count':sum(r['resolved'] for r in requested),
            'unmatched_named_requests':unmatched_names,
            'pipeline':[
                {'key':'download','label':'Downloaded','count':len(downloaded&union),'total':len(union), 'unit':'available source IDs','note':f'{len(union-downloaded):,} catalog IDs not yet available locally'},
                {'key':'qc','label':'Frozen source review','count':counts.get('accepted'),'total':len(qc.get('entries',{})) or None,'unit':'accepted sources','note':f"{counts.get('review',0):,} review · {counts.get('held',0):,} held; new acquisition separate"},
                {'key':'mixed','label':'Mixed library','count':mixed.get('completed'),'total':mixed.get('total'),'unit':'staged recordings','note':'Includes files not approved for transfer'},
                {'key':'transfer','label':'Selected for iPod','count':transfer.get('playlist_rows'),'total':transfer.get('playlist_rows'),'unit':'confirmed recordings','note':'Copy and device verification shown separately'}],
            'qc':{'accepted':counts.get('accepted',0),'review':counts.get('review',0),'held':counts.get('held',0),'total':len(qc.get('entries',{}))},
            'mixed':mixed,'active_profiles':{'alac':transfer.get('ALAC_tracks',imported.get('profiles',{}).get('alac')),
                                             'aac':transfer.get('AAC_320_tracks',imported.get('profiles',{}).get('aac'))},
            'transfer':transfer_data,'future':future,'acquisition':acquisition,'preparation':new_preparation_status(base),
            'organization':{k:organization.get(k) for k in ['verified_current_unique_recordings','new3_summary','new3_union']},
            'dedup':{'exact_pcm_aliases':exact,'recording_id_aliases':recording,'total_aliases':exact+recording,
                     'source_playlist_memberships':memberships,'unique_source_ids':len(union),'overlapping_memberships':memberships-len(union),
                     'duplicate_rows_within_lists':memberships-sum(len(s) for s in catalog_sets.values()),
                     'cross_playlist_overlaps':sum(len(s) for s in catalog_sets.values())-len(union),
                     'matrix':overlap,'labels':[r['name'] for r in resolved]},
            'checks':{'mac_decoder_checked':mac_checked,'mac_decoder_passes':audit.get('mac_decoders_pass'),
                      'source_authentication':'Metadata/source review is separate from decoder checks.',
                      'device_copy_verified':transfer_data['verified'],'physical_playback_verified':transfer.get('device_playback_verified') is True,
                      'backup_verified_files':backup.get('verified_files'),'backup_total_files':backup.get('total_files'),
                      'original_collection_kinds':original.get('kind_counts',{})},
            'budget':read_json(diag/'mixed-budget-status.json',{})}


def status(base=None):
    base=Path(base) if base is not None else DATA_ROOT
    library = base / 'library'
    manifest = read_json(library / 'manifest.json', {})
    progress = read_json(library / 'progress.json', {})
    pause_path = library / 'progress.paused.json'
    pause = read_json(pause_path, {})
    if pause.get('paused'):
        try:
            started = datetime.datetime.fromisoformat(progress.get('started_at', '')).timestamp()
        except (TypeError, ValueError):
            started = 0
        try:
            paused_at = pause_path.stat().st_mtime
        except OSError:
            paused_at = 0
        if not progress.get('running') or started <= paused_at:
            progress = {**progress, 'paused': True, 'running': False, 'active': [],
                        'pause_reason': progress.get('pause_reason') or pause.get('pause_reason')}
    catalogs = [read_json(p, {}) for p in sorted((library / 'catalog').glob('*.json'))]
    track_ids = {t['id'] for c in catalogs for t in c.get('tracks', []) if t.get('id')}
    completed = []
    total_bytes = 0
    source_counts = dict.fromkeys(('youtube', 'archive', 'other_host', 'local', 'unknown'), 0)
    lossless_input_count = 0
    for key, item in manifest.items():
        path = library / item.get('file', '')
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
            total_bytes += size
            source_counts[source_kind((item.get('source') or {}).get('url'))] += 1
            codec = str((item.get('input_audio') or {}).get('codec') or '').lower()
            lossless_input_count += int('flac' in codec or 'alac' in codec)
            track = item.get('track', {})
            completed.append({'id': key, 'title': track.get('name', path.name),
                              'artist': '; '.join(track.get('artists', [])),
                              'bytes': size})
        except OSError:
            continue
    log = ''
    try:
        log_path = base / ('lossless-download.log' if progress.get('lossless_only') else 'download.log')
        with log_path.open('rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 64000))
            log = f.read().decode('utf-8', 'replace')
    except OSError:
        pass
    lines = [re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', l).strip() for l in re.split(r'[\r\n]', log)]
    lines = [l for l in lines if l]
    failures = [l for l in lines if l.startswith(('Track failed:', 'Playlist failed:', 'ERROR:'))]
    backup = read_json((BACKUP_ROOT or base.parent / 'ipod-backup') / 'backup-status.json', {})
    transfer=transfer_status(base)
    return {'updated_at': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
            'completed': len(completed), 'total': len(track_ids), 'bytes': total_bytes,
            'playlists': [{'name': c.get('name', 'Unknown playlist'),
                           'tracks': len(c.get('tracks', [])),
                           'completed': sum(t.get('id') in manifest and (library / manifest[t['id']].get('file', '')).is_file()
                                            for t in c.get('tracks', [])),
                           'unavailable': len(c.get('unavailable', []))} for c in catalogs],
            'recent': completed[-8:][::-1], 'errors': failures[-8:][::-1],
            'activity': lines[-1][:500] if lines else 'Waiting for the first download log entry',
            'worker': progress, 'backup': backup,
            'retry': retry_status(base),
            'transfer': transfer,
            'tracker':tracker_view(base,catalogs,{r['id'] for r in completed},transfer,backup),
            'source_counts': source_counts, 'lossless_input_count': lossless_input_count,
            'mac_free_bytes': shutil.disk_usage(base if base.exists() else next(p for p in base.parents if p.exists())).free,
            'device_free_bytes_at_inspection': read_json(base/'tracker-config.json',{}).get('device_free_bytes_at_inspection')}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlparse(self.path).path
        if path == '/status':
            body = json.dumps(status(DATA_ROOT)).encode()
            kind = 'application/json; charset=utf-8'
        elif path in ('/', '/progress.html'):
            body = (BASE / 'progress.html').read_bytes()
            kind = 'text/html; charset=utf-8'
        elif path in CATALOG_ROUTES:
            filename, kind = CATALOG_ROUTES[path]
            try:
                body = ((BACKUP_ROOT or DATA_ROOT.parent / 'ipod-backup') / filename).read_bytes()
            except OSError:
                self.send_error(404)
                return
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def main():
    global DATA_ROOT, BACKUP_ROOT, DEVICE_MOUNT
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root',type=Path,default=data_root())
    parser.add_argument('--backup-root',type=Path)
    parser.add_argument('--device-mount',type=Path)
    parser.add_argument('--port',type=int,default=8765)
    args=parser.parse_args()
    DATA_ROOT=data_root(args.data_root);BACKUP_ROOT=args.backup_root.resolve() if args.backup_root else None;DEVICE_MOUNT=args.device_mount
    port=args.port
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    print(f'Live progress: http://127.0.0.1:{server.server_address[1]}/', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
