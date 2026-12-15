#!/usr/bin/env python3
"""Keep failed music downloads in a durable retry queue and stage upgrades safely."""
import argparse
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from collections import deque
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import time
from urllib.parse import urlparse

import requests

from . import ipod_music as music

from .config import data_root
BASE = data_root()
BACKOFF = (30, 120)
run_worker = music.run_worker


def load(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def save_queue(base, queue):
    queue['updated_at'] = time.time()
    music.save_json(base/'retry-queue.json', queue)


def is_lossless(entry):
    codec = str(entry.get('input_audio', {}).get('codec') or entry.get('source', {}).get('codec') or '').lower()
    return codec in ('flac', 'alac', 'wave', 'aiff', 'aifc') or codec.startswith('pcm_')


def source_counts(manifest):
    counts = {'youtube': 0, 'lossless_input': 0, 'other': 0, 'total': len(manifest)}
    for entry in manifest.values():
        host = urlparse(entry.get('source', {}).get('url') or '').hostname or ''
        if host in ('youtube.com', 'www.youtube.com', 'music.youtube.com', 'youtu.be'):
            counts['youtube'] += 1
        elif not is_lossless(entry):
            counts['other'] += 1
        if is_lossless(entry):
            counts['lossless_input'] += 1
    return counts


def collect_failures(base, upgrade=False):
    queue = load(base/'retry-queue.json', {'tracks': {}, 'unresolved_log_lines': []})
    tracks = {}
    for path in sorted((base/'library'/'catalog').glob('*.json')):
        for track in load(path, {}).get('tracks', []):
            tracks.setdefault(track['id'], track)
    manifest = load(base/'library'/'manifest.json', {})
    by_name = {}
    for identifier, track in tracks.items():
        by_name.setdefault(track['name'], []).append(identifier)

    def record(identifier, error, origin):
        if identifier not in tracks and identifier not in manifest:
            return
        entry = queue['tracks'].setdefault(identifier, {
            'track': manifest.get(identifier, {}).get('requested_track') or manifest.get(identifier, {}).get('track') or tracks[identifier],
            'status': 'queued', 'attempts': [], 'failures': [], 'next_attempt_at': 0})
        failure = {'error': error, 'origin': origin}
        if failure not in entry['failures']:
            entry['failures'].append(failure)

    for filename in ('progress.json', 'report.json'):
        for error in load(base/'library'/filename, {}).get('errors', []):
            if error.get('track'):
                record(error['track'], error.get('error', 'Unknown failure'), filename)
    ledger = base/'library'/'failed-tracks.jsonl'
    if ledger.exists():
        for line in ledger.read_text(errors='replace').splitlines():
            try:
                error = json.loads(line)
                track = error.get('track')
                identifier = track.get('id') if isinstance(track, dict) else track
                if isinstance(track, dict) and identifier:
                    tracks.setdefault(identifier, track)
                if identifier:
                    record(identifier, error.get('error', 'Unknown failure'), 'failed-tracks.jsonl')
            except (ValueError, TypeError):
                continue
    log = base/'download.log'
    if log.exists():
        for line in log.read_text(errors='replace').splitlines():
            if not line.startswith('Track failed: '):
                continue
            text = line[len('Track failed: '):]
            names = [name for name in by_name if text.startswith(name + ': ')]
            name = max(names, key=len, default=None)
            matches = by_name.get(name, [])
            if len(matches) > 1:
                matches = [identifier for identifier in matches if identifier not in manifest]
            if name and len(matches) == 1:
                record(matches[0], text[len(name) + 2:], 'download.log')
            elif line not in queue['unresolved_log_lines']:
                queue['unresolved_log_lines'].append(line)
    if upgrade:
        for identifier, existing in manifest.items():
            if is_lossless(existing):
                continue
            record(identifier, 'Upgrade compressed input to a lossless original', 'upgrade request')
            queue['tracks'][identifier]['upgrade'] = True
            if queue['tracks'][identifier]['status'] == 'resolved_by_bulk':
                queue['tracks'][identifier]['status'] = 'queued'
    for identifier, entry in queue['tracks'].items():
        terminal = ('staged', 'merged', 'fallback_staged', 'fallback_accepted')
        if identifier in manifest and (is_lossless(manifest[identifier]) or not entry.get('upgrade')) and entry['status'] not in terminal:
            entry['status'] = 'resolved_by_bulk'
    save_queue(base, queue)
    return queue


def alternate_youtube(track, attempt):
    from yt_dlp import YoutubeDL
    artist = ' '.join(track['artists'])
    variants = [f"{artist} {track['name']}", f"{artist} {track['name']} audio",
                f'"{track["artists"][0]}" "{track["name"]}"']
    options = {'extract_flat': True, 'quiet': True, 'cachedir': False,
               'socket_timeout': 20, 'retries': 1, 'noplaylist': True}
    with YoutubeDL(options) as ydl:
        result = ydl.extract_info('ytsearch15:' + variants[min(attempt - 1, 2)], download=False)
    scored = [(music.match_score(track, item), item) for item in result.get('entries', []) if item]
    score, item = max(scored, key=lambda pair: pair[0], default=(0, {}))
    return item.get('url') if score >= 85 else None


def lossless_source(track, staging, attempt=1):
    try:
        adapter = importlib.import_module('ipod_library_manager.lossless_sources')
    except ModuleNotFoundError as exc:
        if exc.name != 'lossless_sources':
            raise
    else:
        result = adapter.find_source(track) if attempt == 1 else None
        if result:
            return result.get('url') if isinstance(result, dict) else result
        if attempt > 1:
            import requests
            # Broaden discovery, not the validation: the adapter still checks artist/title/album/duration.
            field = 'creator' if attempt == 2 else 'title'
            value = track['artists'][0] if attempt == 2 else adapter.album_key(track.get('album') or '')
            response = requests.get('https://archive.org/advancedsearch.php',
                                    params={'q': 'mediatype:audio AND ' + field + ':' + json.dumps(value, ensure_ascii=False),
                                            'output': 'json', 'rows': 20, 'fl[]': 'identifier'}, timeout=(8, 20))
            response.raise_for_status()
            for item in response.json()['response']['docs']:
                metadata = adapter.metadata(item['identifier'], str(adapter.DEFAULT_CACHE))
                matches = adapter.match_files(track, metadata)
                if matches:
                    from urllib.parse import quote
                    return 'https://archive.org/download/' + quote(item['identifier'], safe='') + '/' + quote(matches[0]['name'], safe='/')
    return music.archive_lossless(track, staging)


def retry_one(track, staging, overrides, attempt, lossless_only=False):
    from spotipyfree import Spotify
    if not track.get('album') or not track.get('cover_url'):
        track = music.track_from_spotify(Spotify(login=False).track(track['id']))
    choices = overrides.get(track['id']) or []
    if isinstance(choices, str):
        choices = [choices]
    lookup_error = None
    try:
        source = choices[attempt - 1] if attempt <= len(choices) else lossless_source(track, staging, attempt)
    except (requests.RequestException, KeyError) as exc:
        if lossless_only or (isinstance(exc, KeyError) and exc.args not in [('response',), ('docs',)]):
            raise
        source = None
        lookup_error = f'{type(exc).__name__}: {exc}'
    if not source and not lossless_only:
        source = alternate_youtube(track, attempt)
    if not source:
        reason = 'No verified matching lossless source found' if lossless_only else 'No sufficiently close alternative source found'
        if lookup_error:
            reason += '; lossless lookup failed: ' + lookup_error
        raise ValueError(reason)
    if lossless_only and (urlparse(source).hostname or '').endswith(('youtube.com', 'youtu.be', 'soundcloud.com')):
        raise ValueError('Compressed streaming fallback is disabled in lossless-only mode')
    entry = music.prepare_track(track, staging, {track['id']: source}, lossless_only=lossless_only)
    if lookup_error:
        entry.setdefault('source', {})['lossless_lookup_error'] = lookup_error
    if lossless_only and not is_lossless(entry):
        path = staging/entry['file']
        rejected = staging/'rejected'/path.name
        rejected.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not rejected.exists():
            path.rename(rejected)
        raise ValueError('The selected host returned compressed audio, not a lossless original')
    music.save_json(staging/'completed'/(track['id'] + '.json'), entry)
    return entry


def failed_lossless_attempts(entry):
    return sum(a.get('lossless_only') and a.get('status') == 'failed' for a in entry['attempts'])


def youtube_fallback(track, base, staging, overrides, attempt):
    existing = load(base/'library'/'manifest.json', {}).get(track['id'])
    from .source_validation import recording_rejection_reasons
    if existing:
        old_source=existing.get('source') or {}
        reasons=recording_rejection_reasons(track,old_source.get('title'),old_source.get('album'),old_source.get('description'),old_source.get('audio_channels'))
        if reasons:existing=None
    host = urlparse((existing or {}).get('source', {}).get('url') or '').hostname or ''
    reused = bool(existing and host in ('youtube.com', 'www.youtube.com', 'music.youtube.com', 'youtu.be')
                  and (base/'library'/existing['file']).is_file())
    if reused:
        if existing['source'].get('selection_validation_version')!=2:
            existing=dict(existing,source=music.refresh_cached_youtube_source(track,existing['source']))
        source = base/'library'/existing['file']
        destination = staging/'tracks-fallback'/source.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            os.link(source, destination)
        entry = dict(existing, file=str(destination.relative_to(staging)), source=dict(existing['source']))
    else:
        entry = retry_one(track, staging, overrides, attempt, lossless_only=False)
    entry['fallback'] = {'after_lossless_failures': 3, 'reused_existing': reused,
                         'input_is_lossy': not is_lossless(entry), 'output_container': 'ALAC .m4a'}
    if reused:
        entry['fallback']['master_file'] = existing['file']
    entry['source']['fallback_after_lossless'] = True
    music.save_json(staging/'completed'/(track['id'] + '.json'), entry)
    return entry


def retry_pass(base, queue, now=None, workers=4, lossless_only=False, rounds=3, youtube_after_lossless=False, merge=False):
    now = time.time() if now is None else now
    staging = music.safe_output(base/'retry-staging')
    staging.mkdir(parents=True, exist_ok=True)
    staged = load(staging/'manifest.json', {})
    # Recover worker journals if a previous parent stopped after a completed conversion.
    for path in (staging/'completed').glob('*.json'):
        entry = load(path, {})
        if entry.get('track', {}).get('id') and (staging/entry.get('file', '')).is_file():
            staged[entry['track']['id']] = entry
    for identifier in staged:
        if identifier in queue['tracks'] and queue['tracks'][identifier]['status'] not in ('merged', 'fallback_accepted'):
            queue['tracks'][identifier]['status'] = 'fallback_staged' if staged[identifier].get('fallback') else 'staged'
    def publish():
        if merge and not load(base/'library'/'progress.json', {}).get('running', False):
            count = merge_staged(base, queue)
            if count:
                print('Published completed tracks:', count, flush=True)
    publish()
    candidates = []
    for identifier, entry in queue['tracks'].items():
        if entry.get('next_attempt_at', 0) > now:
            continue
        fallback_attempts = sum(a.get('phase') == 'youtube_fallback' for a in entry['attempts'])
        if youtube_after_lossless and failed_lossless_attempts(entry) >= 3 and fallback_attempts < 3 and entry['status'] in ('exhausted', 'fallback_wait'):
            candidates.append((identifier, entry, 'youtube_fallback'))
        elif entry['status'] in ('queued', 'retry_wait') and len(entry['attempts']) < rounds:
            candidates.append((identifier, entry, 'lossless' if lossless_only else 'normal'))
    # Finish due retries/fallbacks promptly, but reserve every fourth slot for a first attempt.
    priority = deque(sorted((c for c in candidates if c[1]['attempts']),
                            key=lambda c: (c[2] != 'youtube_fallback', c[1].get('next_attempt_at', 0))))
    fresh = deque(c for c in candidates if not c[1]['attempts'])
    candidates = []
    while priority or fresh:
        for _ in range(3):
            if priority:
                candidates.append(priority.popleft())
        if fresh:
            candidates.append(fresh.popleft())
    overrides = load(base/'sources.json', {})
    overrides.update(load(base/'retry-sources.json', {}))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        iterator = iter(candidates)
        active = {}
        def submit_next():
            item = next(iterator, None)
            if item is None:
                return
            identifier, entry, phase = item
            attempt = 1 + sum(a.get('phase') == 'youtube_fallback' for a in entry['attempts']) if phase == 'youtube_fallback' else len(entry['attempts']) + 1
            entry['status'] = 'running'
            if phase == 'youtube_fallback':
                future = pool.submit(run_worker, youtube_fallback, entry['track'], base, staging, overrides, attempt)
            else:
                future = pool.submit(run_worker, retry_one, entry['track'], staging, overrides, attempt, lossless_only)
            active[future] = (identifier, attempt, phase)
        for _ in range(workers):
            submit_next()
        save_queue(base, queue)
        while active:
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                identifier, attempt, phase = active.pop(future)
                entry = queue['tracks'][identifier]
                record = {'number': attempt, 'at': now, 'lossless_only': lossless_only and phase != 'youtube_fallback', 'phase': phase}
                try:
                    result = future.result()
                    staged[identifier] = result
                    music.save_json(staging/'manifest.json', staged)
                    entry['status'] = 'fallback_staged' if phase == 'youtube_fallback' else 'staged'
                    record.update({'status': 'staged', 'source': result.get('source'),
                                   'input_audio': result.get('input_audio')})
                    print('Retry staged: ' + entry['track']['name'], flush=True)
                except Exception as exc:
                    record.update({'status': 'failed', 'error': str(exc)})
                    entry['status'] = ('fallback_exhausted' if attempt >= 3 else 'fallback_wait') if phase == 'youtube_fallback' else ('exhausted' if attempt >= rounds else 'retry_wait')
                    entry['next_attempt_at'] = now + BACKOFF[min(attempt - 1, len(BACKOFF) - 1)]
                    if entry['status'] == 'exhausted' and youtube_after_lossless:
                        entry['next_attempt_at'] = now
                    print(f"Retry failed ({attempt}/{rounds}): {entry['track']['name']}: {exc}", flush=True)
                entry['attempts'].append(record)
                save_queue(base, queue)
                publish()
                submit_next()
            save_queue(base, queue)
    music.save_json(staging/'source-audit.json', source_counts(staged))
    return len(candidates)


def merge_staged(base, queue):
    root, staging = base/'library', base/'retry-staging'
    if load(root/'progress.json', {}).get('running', False):
        raise RuntimeError('Bulk download is still running or paused; staged files were not merged')
    lock = root/'.retry-merge.lock'
    with lock.open('x'):
        pass
    try:
        manifest = load(root/'manifest.json', {})
        staged = load(staging/'manifest.json', {})
        merged = 0
        for identifier, result in staged.items():
            if queue['tracks'].get(identifier, {}).get('status') in ('merged', 'fallback_accepted'):
                continue
            source = staging/result['file']
            if not source.is_file():
                continue
            fallback = result.get('fallback') or {}
            destination = root/fallback['master_file'] if fallback.get('reused_existing') else root/'tracks'/source.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists() and not fallback.get('reused_existing'):
                digest = hashlib.sha256(source.read_bytes()).hexdigest()[:10]
                destination = destination.with_name(destination.stem + ' - ' + ('fallback-' if fallback else 'lossless-') + digest + destination.suffix)
            if not destination.exists():
                os.link(source, destination)
            new_entry = dict(result, file=str(destination.relative_to(root)))
            if identifier in manifest:
                new_entry['previous_version'] = manifest[identifier]
            manifest[identifier] = new_entry
            music.save_json(root/'manifest.json', manifest)
            queue['tracks'][identifier]['status'] = 'fallback_accepted' if fallback else 'merged'
            queue['tracks'][identifier]['merged_file'] = new_entry['file']
            save_queue(base, queue)
            merged += 1
        for path in (root/'catalog').glob('*.json'):
            catalog = load(path, {})
            if not catalog.get('id') or not catalog.get('name'):
                continue
            paths = [root/manifest[t['id']]['file'] for t in catalog.get('tracks', [])
                     if t['id'] in manifest and (root/manifest[t['id']]['file']).is_file()]
            music.write_playlist(root/'playlists'/f"Library - {music.safe_name(catalog['name'])} - {catalog['id']}.m3u8", paths)
        music.save_json(root/'source-audit.json', source_counts(manifest))
        return merged
    finally:
        lock.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, default=BASE)
    parser.add_argument('--watch', action='store_true', help='Continue watching new bulk failures and scheduled retries')
    parser.add_argument('--merge', action='store_true', help='Merge staged successes only after bulk progress is stopped')
    parser.add_argument('--lossless-only', action='store_true', help='Never fall back to compressed streaming sources')
    parser.add_argument('--youtube-after-lossless', action='store_true', help='Allow best YouTube audio only after three failed lossless passes')
    parser.add_argument('--upgrade', action='store_true', help='Also queue completed tracks whose input was compressed')
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 3 or not 1 <= args.workers <= 4:
        parser.error('Use 1–3 rounds and 1–4 retry workers')
    if args.youtube_after_lossless and (not args.lossless_only or args.rounds != 3):
        parser.error('--youtube-after-lossless requires --lossless-only --rounds 3')
    base = music.safe_output(args.base)
    while True:
        queue = collect_failures(base, args.upgrade)
        # A stopped retry parent may leave running entries; the next run can safely retry them.
        for entry in queue['tracks'].values():
            if entry['status'] == 'running':
                entry['status'] = 'retry_wait'
        retry_pass(base, queue, workers=args.workers, lossless_only=args.lossless_only, rounds=args.rounds, youtube_after_lossless=args.youtube_after_lossless, merge=args.merge)
        bulk_running = load(base/'library'/'progress.json', {}).get('running', False)
        if args.merge and not bulk_running:
            print('Merged staged tracks:', merge_staged(base, queue), flush=True)
        remaining = any(e['status'] in ('queued', 'retry_wait', 'running', 'fallback_wait') or
                        (args.youtube_after_lossless and e['status'] == 'exhausted' and failed_lossless_attempts(e) >= 3)
                        for e in queue['tracks'].values())
        if not args.watch or (not bulk_running and not remaining):
            break
        time.sleep(10)
    print(json.dumps({'tracks': len(queue['tracks']), 'statuses': {
        status: sum(e['status'] == status for e in queue['tracks'].values())
        for status in sorted({e['status'] for e in queue['tracks'].values()})}}, indent=2))


if __name__ == '__main__':
    main()
