#!/usr/bin/env python3
"""Prepare tagged music on the Mac. Never sync or write to an iPod."""
import argparse
from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import traceback
import unicodedata
import uuid
from urllib.parse import urlparse, quote

from .config import data_root
BASE = data_root()


def run_worker(function, *args):
    """Keep provider exception context without transporting raw traceback objects."""
    try:
        return function(*args)
    except Exception as exc:
        raise RuntimeError(f'{type(exc).__name__}: {exc}\n{traceback.format_exc()}') from None


def safe_output(path):
    path = path.expanduser().resolve()
    if path == Path('/Volumes') or Path('/Volumes') in path.parents:
        raise ValueError('Prepare music on the Mac, not on a mounted device.')
    return path


def safe_name(value):
    return re.sub(r'[^\w .()\-]', '_', str(value), flags=re.UNICODE).strip(' .')[:100] or 'Untitled'


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f'.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    try:
        temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def normalize(value):
    text = unicodedata.normalize('NFKD', value).casefold()
    return ' '.join(re.findall(r'\w+', text))


def match_score(track, entry):
    from rapidfuzz.fuzz import ratio, token_set_ratio
    from .source_validation import recording_rejection_reasons
    if recording_rejection_reasons(track,entry.get('title'),entry.get('album'),entry.get('description'),entry.get('audio_channels')):
        return 0
    title = normalize(entry.get('title') or '')
    expected = normalize(track['name'])
    artist = normalize(track['artists'][0])
    duration = entry.get('duration')
    if not duration or abs(duration - track['duration']) > max(8, track['duration'] * .03):
        return 0
    if token_set_ratio(expected, title) < 80:
        return 0
    channel = normalize(entry.get('channel') or '')
    clean_channel = re.sub(r'\s*(vevo|official|topic)$', '', channel).strip()
    prefix = normalize(re.split(r'\s+[-–—]\s+', entry.get('title') or '')[0])
    if max(ratio(artist, channel), ratio(artist, clean_channel), ratio(artist, prefix)) < 90:
        return 0
    score=token_set_ratio(artist + ' ' + expected, title) + (3 if entry.get('channel_is_verified') else 0)
    if channel.endswith(' topic'):score+=12
    if re.search(r'provided to youtube',entry.get('description') or '',re.I):score+=10
    if re.search(r'official audio|audio stream',entry.get('title') or '',re.I):score+=8
    if re.search(r'music video|lyric',entry.get('title') or '',re.I):score-=4
    return score


def target_rate(rate):
    # 48 kHz is a community-supported stock-firmware limit; test playback on the device.
    return min(int(rate or 48000), 48000)


def audio_info(path, ffmpeg):
    from mutagen import File
    audio = File(path)
    if audio and hasattr(audio.info, 'sample_rate'):
        return {'sample_rate': audio.info.sample_rate,
                'codec': getattr(audio.info, 'codec', type(audio).__name__),
                'duration': audio.info.length}
    result = subprocess.run([ffmpeg, '-hide_banner', '-i', str(path)], capture_output=True, text=True)
    match = re.search(r'Audio: ([^,]+).*? (\d+) Hz', result.stderr)
    if not match:
        raise ValueError('Cannot identify downloaded audio: ' + str(path))
    result_info = {'sample_rate': int(match[2]), 'codec': match[1]}
    duration = re.search(r'Duration: (\d+):(\d+):([\d.]+)', result.stderr)
    if duration:
        result_info['duration'] = int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3])
    return result_info


def convert(src, dst, track, art, ffmpeg):
    from mutagen.mp4 import MP4, MP4Cover
    from PIL import Image
    if dst.exists():
        raise FileExistsError(dst)
    info = audio_info(src, ffmpeg)
    expected_duration = track.get('duration')
    if expected_duration and (not info.get('duration') or abs(info['duration'] - expected_duration) > max(8, expected_duration * .03)):
        raise ValueError('Decoded source duration does not match Spotify track')
    temp = dst.with_suffix('.partial.m4a')
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-n', '-i', str(src),
                        '-map', '0:a:0', '-vn', '-c:a', 'alac', '-sample_fmt', 's16p',
                        '-ar', str(target_rate(info['sample_rate'])), '-ac', '2',
                        '-af', 'aresample=dither_method=triangular', '-threads', '2', str(temp)], check=True)
        result = MP4(temp)
        result['\xa9nam'] = [track['name']]
        result['\xa9ART'] = ['; '.join(track['artists'])]
        result['\xa9alb'] = [track['album']]
        result['aART'] = [track.get('album_artist') or track['artists'][0]]
        result['\xa9day'] = [track.get('date') or '']
        result['trkn'] = [(int(track.get('track_number') or 0), 0)]
        result['disk'] = [(int(track.get('disc_number') or 1), 0)]
        result['\xa9cmt'] = [track['spotify_url']]
        with Image.open(io.BytesIO(art)) as image:
            image = image.convert('RGB')
            image.thumbnail((600, 600))
            jpeg = io.BytesIO()
            image.save(jpeg, 'JPEG', quality=92)
        result['covr'] = [MP4Cover(jpeg.getvalue(), imageformat=MP4Cover.FORMAT_JPEG)]
        result.save()
        result = MP4(temp)
        if result.info.codec != 'alac' or result.info.bits_per_sample != 16 or result.info.sample_rate > 48000:
            raise ValueError('Output failed stock firmware profile check')
        # Hard-link publication fails if another process already created the final file.
        os.link(temp, dst)
    finally:
        temp.unlink(missing_ok=True)
    return info


def write_playlist(path, paths):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ['#EXTM3U'] + [Path(os.path.relpath(p, path.parent)).as_posix() for p in paths]
    path.write_text('\n'.join(lines) + '\n')


def track_from_spotify(raw):
    artists = [a['name'] for a in raw.get('artists', []) if a.get('name')]
    if not raw.get('id') or not artists or not raw.get('name') or not raw.get('duration_ms'):
        raise ValueError('Unavailable or incomplete Spotify track')
    album = raw.get('album') or {}
    images = album.get('images') or []
    return {'id': raw['id'], 'name': raw['name'], 'artists': artists,
            'duration': raw['duration_ms'] / 1000, 'album': album.get('name') or '',
            'album_artist': (album.get('artists') or [{'name': artists[0]}])[0]['name'],
            'date': album.get('release_date') or '', 'cover_url': images[0]['url'] if images else None,
            'track_number': raw.get('track_number'), 'disc_number': raw.get('disc_number'),
            'spotify_url': 'https://open.spotify.com/track/' + raw['id']}


def playlist_track(item):
    from spotipyfree import SpotifyFormatter
    if 'mediaType' not in item.get('itemV2', {}).get('data', {}):
        return None
    return track_from_spotify(SpotifyFormatter.formatPlaylistTrack(item)['track'])


def resolve(url, root):
    from spotipyfree import Spotify
    from spotapi import PublicPlaylist
    match = re.fullmatch(r'https://open\.spotify\.com/(playlist|album)/([A-Za-z0-9]{22})(?:\?.*)?', url)
    if not match:
        raise ValueError('Expected a Spotify playlist or album URL')
    kind, identifier = match.groups()
    path = root/'catalog'/f'{identifier}.json'
    if path.exists():
        return json.loads(path.read_text())
    client = Spotify(login=False)
    tracks, unavailable = [], []
    if kind == 'playlist':
        public = PublicPlaylist(identifier)
        data = public.get_playlist_info()['data']['playlistV2']
        if not data.get('name'):
            raise ValueError('Spotify did not expose this playlist; a public copy or track-list export is needed')
        name = data['name']
        expected = data['content']['totalCount']
        for page in public.paginate_playlist():
            for item in page['items']:
                position = len(tracks) + len(unavailable) + 1
                try:
                    track = playlist_track(item)
                    if track is None:
                        raise ValueError('Spotify entry is unavailable')
                    track['position'] = position
                    tracks.append(track)
                except (KeyError, ValueError, TypeError) as exc:
                    unavailable.append({'position': position, 'error': str(exc),
                                        'uri': item.get('itemV3', {}).get('data', {}).get('uri')})
        if len(tracks) + len(unavailable) != expected:
            raise ValueError(f'Incomplete playlist pagination: expected {expected}, received {len(tracks) + len(unavailable)}')
    else:
        album = client.album(identifier)
        name = album['name']
        page = client.album_tracks(identifier)
        for raw in page['items']:
            raw['album'] = album
            tracks.append(track_from_spotify(raw))
        if len(tracks) != album['total_tracks']:
            raise ValueError('Incomplete album track list')
    if not tracks:
        raise ValueError('No accessible tracks; private and personalized playlists may need a public copy')
    catalog = {'url': url.split('?')[0], 'id': identifier, 'name': name,
               'tracks': tracks, 'unavailable': unavailable}
    save_json(path, catalog)
    return catalog


def local_lossless(track, incoming):
    from mutagen import File
    for path in incoming.rglob('*'):
        if path.suffix.lower() not in ('.flac', '.wav', '.aiff', '.aif', '.m4a'):
            continue
        audio = File(path, easy=True)
        if not audio:
            continue
        if path.suffix.lower() == '.m4a' and getattr(audio.info, 'codec', '') != 'alac':
            continue
        title = (audio.get('title') or [''])[0]
        artist = (audio.get('artist') or [''])[0]
        candidate = {'title': artist + ' ' + title, 'channel': artist, 'duration': audio.info.length}
        if title and artist and match_score(track, candidate) >= 90:
            return path
    return None


def archive_candidate(track, item):
    from rapidfuzz.fuzz import ratio
    from .source_validation import archive_rejection_reasons
    metadata = item.get('metadata') or {}
    if archive_rejection_reasons(track,item):return None
    creators = metadata.get('creator') or []
    if isinstance(creators, str):
        creators = [creators]
    if max((ratio(normalize(track['artists'][0]), normalize(c)) for c in creators), default=0) < 95:
        return None
    if ratio(normalize(track['album']), normalize(metadata.get('title') or '')) < 95:
        return None
    for file in item.get('files', []):
        if not file.get('name', '').lower().endswith('.flac'):
            continue
        if archive_rejection_reasons(track,item,file):continue
        title = file.get('title') or re.sub(r'^\d+[ ._-]*', '', Path(file['name']).stem)
        if ratio(normalize(title), normalize(track['name'])) >= 95:
            return file['name']
    return None


def archive_lossless(track, root):
    """Search public Archive.org metadata; require the album, artist and track to agree."""
    import requests
    key = hashlib.sha256((track['artists'][0] + '\n' + track['album']).encode()).hexdigest()[:24]
    cache = root/'archive-search'/f'{key}.json'
    if cache.exists():
        items = json.loads(cache.read_text())
    else:
        # JSON quoting escapes values in Archive.org's Lucene query syntax.
        query = 'mediatype:audio AND creator:' + json.dumps(track['artists'][0], ensure_ascii=False) + ' AND title:' + json.dumps(track['album'], ensure_ascii=False)
        response = requests.get('https://archive.org/advancedsearch.php',
                                params={'q': query, 'output': 'json', 'rows': 3, 'fl[]': 'identifier'},
                                timeout=(10, 20))
        response.raise_for_status()
        items = []
        for doc in response.json()['response']['docs']:
            identifier = doc['identifier']
            response = requests.get('https://archive.org/metadata/' + quote(identifier, safe=''), timeout=(10, 20))
            response.raise_for_status()
            item = response.json()
            items.append({'identifier': identifier, 'metadata': item.get('metadata'), 'files': item.get('files')})
        save_json(cache, items)
    for item in items:
        filename = archive_candidate(track, item)
        if filename:
            return 'https://archive.org/download/' + quote(item['identifier'], safe='') + '/' + quote(filename, safe='/')
    return None


def local_source_evidence(track,path):
    from mutagen import File
    from .source_validation import recording_rejection_reasons
    audio=File(path,easy=True)
    if audio is None:raise ValueError('Source audio metadata could not be read')
    title=(audio.get('title') or [''])[0]
    album=(audio.get('album') or [''])[0]
    reasons=recording_rejection_reasons(track,title,album,audio_channels=getattr(audio.info,'channels',None),require_requested=bool(title or album))
    if reasons:raise ValueError('Rejected source audio: '+'; '.join(reasons))
    evidence={'selection_validation_version':2,'studio_authenticated':False,'exact_master_authenticated':False,
              'recording_verification':'embedded metadata only; studio/master not authenticated'}
    if album:evidence.update({'source_album':album,'source_title':title,'requires_edition_review':normalize(album)!=normalize(track.get('album') or '')})
    return evidence


def validate_youtube_info(track,info):
    from .source_validation import recording_rejection_reasons
    reasons=recording_rejection_reasons(track,info.get('title'),info.get('album'),info.get('description'),info.get('audio_channels'))
    if reasons:raise ValueError('Rejected recording: '+'; '.join(reasons))
    if match_score(track,info)<85:raise ValueError('Full source metadata fails artist/title/duration matching')


def youtube_edition_evidence(track,info):
    from .lossless_sources import album_label
    actual_album=info.get('album')
    requested_album=track.get('album') or ''
    requested_edition=bool(re.search(r'remaster|reissue|edition|deluxe|anniversary|\bmono\b|\bstereo\b',requested_album+' '+track['name'],re.I))
    different=bool(actual_album and normalize(actual_album)!=normalize(requested_album))
    review=different or (requested_edition and not actual_album)
    result={'requires_edition_review':review,'exact_master_authenticated':False,'studio_authenticated':False}
    if review:
        result['source_album']=actual_album or album_label(requested_album)
        result['source_album_label_inferred']=not bool(actual_album)
        result['source_title']=info.get('track') or (track['name'] if normalize(track['name']) in normalize(info.get('title') or '') else album_label(track['name']))
    return result


def refresh_cached_youtube_source(track,source):
    from yt_dlp import YoutubeDL
    options={'skip_download':True,'quiet':True,'cachedir':False,'socket_timeout':20,'retries':1,'noplaylist':True}
    if shutil.which('node'):options['js_runtimes']={'node':{'path':shutil.which('node')}}
    with YoutubeDL(options) as ydl:info=ydl.extract_info(source['url'],download=False)
    validate_youtube_info(track,info)
    return {**source,**{k:info.get(k) for k in ('title','channel','channel_id','channel_is_verified','description','album','artist','track','audio_channels','duration')},
            **youtube_edition_evidence(track,info),
            'selection_validation_version':2,'studio_authenticated':False,'exact_master_authenticated':False,
            'recording_verification':'full public metadata checked; studio/master not authenticated'}


def get_source(track, root, sources, lossless_only=False):
    from yt_dlp import YoutubeDL
    import requests
    source = sources.get(track['id'])
    if source and not source.startswith('https://'):
        path = Path(source).expanduser().resolve()
        if not path.is_file():
            raise ValueError('Local source does not exist: ' + source)
        return path, {'url': str(path), 'method': 'explicit local source',**local_source_evidence(track,path)}
    local = local_lossless(track, root/'incoming') if not source else None
    if local:
        return local, {'url': str(local), 'method': 'tag-matched local lossless',**local_source_evidence(track,local)}
    archive_status = 'not searched (explicit source supplied)'
    if not source and lossless_only:
        from .lossless_sources import find_source
        source = find_source(track)
        archive_status = 'lossless source search'
        if not source:
            raise ValueError('No verified lossless source found yet; queued for another source-search pass')
    if not source:
        try:
            source = archive_lossless(track, root)
            archive_status = 'matching FLAC found' if source else 'no exact album and track match'
        except (requests.RequestException, KeyError, ValueError, TypeError) as exc:
            archive_status = 'lookup failed: ' + str(exc)
    cache = root/'sources'/track['id']
    cache.mkdir(parents=True, exist_ok=True)
    if source and urlparse(source).path.lower().endswith(('.flac', '.wav', '.aiff', '.aif', '.m4a')):
        from .lossless_sources import source_evidence
        evidence=source_evidence(track,source)
        path = cache/(hashlib.sha256(source.encode()).hexdigest()[:16] + Path(urlparse(source).path).suffix.lower())
        if not path.exists():
            temp = path.with_suffix('.part')
            with requests.get(source, stream=True, timeout=(15, 90)) as response:
                response.raise_for_status()
                with temp.open('wb') as output:
                    for chunk in response.iter_content(1024 * 1024):
                        output.write(chunk)
            temp.replace(path)
        return path, {'url': source, 'method': 'hosted audio', 'archive_lookup': archive_status,**evidence,**local_source_evidence(track,path)}
    if lossless_only:
        raise ValueError('Lossless-only pass requires an audio file source; YouTube fallback is disabled')
    options = {'format': 'bestaudio[audio_channels<=2]/bestaudio', 'noplaylist': True, 'cachedir': False,
               'socket_timeout': 20, 'retries': 2, 'fragment_retries': 2,
               'outtmpl': str(cache/'%(id)s.%(ext)s')}
    if shutil.which('node'):
        options['js_runtimes'] = {'node': {'path': shutil.which('node')}}
    score = None
    if not source:
        query = ' '.join(track['artists']) + ' ' + track['name'] + ' official audio'
        with YoutubeDL({**options, 'extract_flat': True, 'quiet': True}) as ydl:
            data = ydl.extract_info('ytsearch5:' + query, download=False)
        choices = [(match_score(track, e), e) for e in data.get('entries', []) if e]
        score, chosen = max(choices, key=lambda pair: pair[0], default=(0, {}))
        if score < 85:
            raise ValueError('No sufficiently close YouTube match; add an exact source in sources.json')
        source = chosen['url']
    with YoutubeDL(options) as ydl:
        # Inspect full recording metadata before downloading; flat search results omit descriptions.
        info = ydl.extract_info(source, download=False)
        validate_youtube_info(track,info)
        ydl.process_info(info)
        path = Path(ydl.prepare_filename(info))
    if info.get('duration') and abs(info['duration'] - track['duration']) > max(8, track['duration'] * .03):
        raise ValueError('Source duration does not match Spotify track')
    return path, {'url': source, 'method': 'yt-dlp', 'match_score': score,
                  **youtube_edition_evidence(track,info),
                  'archive_lookup': archive_status,
                  'title': info.get('title'), 'codec': info.get('acodec'),
                  'selection_validation_version':2,'recording_verification':'metadata_match_only; studio/master not authenticated',
                  'studio_authenticated':False,'exact_master_authenticated':False,
                  'channel':info.get('channel'),'channel_id':info.get('channel_id'),'channel_is_verified':info.get('channel_is_verified'),
                  'album':info.get('album'),'artist':info.get('artist'),'track':info.get('track'),
                  'description':info.get('description'),'audio_channels':info.get('audio_channels'),
                  'bitrate_kbps': info.get('abr'), 'format_id': info.get('format_id')}


def metadata_for_source(track,source):
    """Keep the requested identity separately and never relabel a different CD edition."""
    actual=dict(track)
    if source.get('requires_edition_review'):
        if source.get('source_album'):actual['album']=source['source_album']
        if source.get('source_title'):actual['name']=source['source_title']
    return actual


def prepare_track(track, root, sources, lossless_only=False):
    """A worker owns only this track's media; the parent owns the shared manifest."""
    from spotipyfree import Spotify
    import imageio_ffmpeg
    import requests
    identifier = track['id']
    if not track.get('cover_url') or not track.get('album'):
        track = track_from_spotify(Spotify(login=False).track(identifier))
    if not track['cover_url'] or not track['album']:
        raise ValueError('Album metadata or cover is missing; refusing an untagged import')
    cover = requests.get(track['cover_url'], timeout=(15, 30))
    cover.raise_for_status()
    src, source = get_source(track, root, sources, lossless_only)
    requested_track=dict(track)
    # If a close CD edition was used, label the actual supplied edition, not a requested remaster.
    track=metadata_for_source(track,source)
    input_info = audio_info(src, imageio_ffmpeg.get_ffmpeg_exe())
    if lossless_only and input_info['codec'].lower() not in ('flac', 'alac', 'wave', 'wav', 'aiff', 'pcm_s16le', 'pcm_s24le', 'pcm_s32le'):
        raise ValueError('Source decoder reports a compressed codec; refusing it in the lossless-only pass')
    directory = 'tracks-lossless' if lossless_only else 'tracks'
    dst = root/directory/f"{identifier} - {safe_name(track['artists'][0])} - {safe_name(track['name'])}.m4a"
    info = convert(src, dst, track, cover.content, imageio_ffmpeg.get_ffmpeg_exe())
    return {'file': str(dst.relative_to(root)), 'track': track, 'requested_track':requested_track,
            'source': source, 'input_audio': info,
            'stock_firmware_playback_verified':False,
            'profile_validation':'container checked; physical stock-iPod playback remains unverified',
            'output': 'ALAC 16-bit <=48kHz; source provenance is not certified'}


def download_parallel(catalogs, root, sources, manifest, errors, workers=6, limit=None, lossless_only=False, upgrade=False):
    tracks = {}
    for catalog in catalogs:
        for track in catalog['tracks']:
            tracks.setdefault(track['id'], manifest.get(track['id'], {}).get('requested_track') or manifest.get(track['id'], {}).get('track') or track)
    pending = [track for identifier, track in tracks.items()
               if identifier not in manifest or not (root/manifest[identifier]['file']).is_file()
               or (upgrade and manifest[identifier].get('input_audio', {}).get('codec', '').lower() not in ('flac', 'alac', 'wave', 'wav', 'aiff'))]
    if limit is not None:
        pending = pending[:limit]
    started = datetime.now(timezone.utc).isoformat()
    active = {}
    attempted, failed = 0, 0

    def progress(running):
        save_json(root/'progress.json', {
            'total': len(tracks),
            'completed': sum(identifier in manifest and (root/manifest[identifier]['file']).is_file()
                             for identifier in tracks),
            'attempted': attempted, 'failed': failed, 'running': running,
            'active': [{'id': t['id'], 'name': t['name']} for t in active.values()],
            'workers': workers, 'started_at': started,
            'lossless_only': lossless_only, 'paused': False,
            'updated_at': datetime.now(timezone.utc).isoformat(), 'errors': errors[-50:]})

    progress(True)
    iterator = iter(pending)
    try:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            def submit_next():
                nonlocal attempted
                track = next(iterator, None)
                if track is None:
                    return False
                future = (pool.submit(run_worker, prepare_track, track, root, sources, True) if lossless_only
                          else pool.submit(run_worker, prepare_track, track, root, sources))
                active[future] = track
                attempted += 1
                return True
            for _ in range(workers):
                submit_next()
            progress(True)
            while active:
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    track = active.pop(future)
                    try:
                        result = future.result()
                        manifest[track['id']] = result
                        save_json(root/'manifest.json', manifest)
                        print('Prepared: ' + str(root/result['file']), flush=True)
                    except Exception as exc:
                        failed += 1
                        errors.append({'track': track['id'], 'name': track['name'], 'error': str(exc)})
                        with (root/'failed-tracks.jsonl').open('a') as ledger:
                            ledger.write(json.dumps({'track': track, 'error': str(exc),
                                                     'lossless_only': lossless_only,
                                                     'at': datetime.now(timezone.utc).isoformat()}) + '\n')
                        print(f"Track failed: {track['name']}: {exc}", file=sys.stderr, flush=True)
                    submit_next()
                progress(True)
    finally:
        for catalog in catalogs:
            paths = [root/manifest[t['id']]['file'] for t in catalog['tracks']
                     if t['id'] in manifest and (root/manifest[t['id']]['file']).is_file()]
            write_playlist(root/'playlists'/f"Library - {safe_name(catalog['name'])} - {catalog['id']}.m3u8", paths)
        progress(False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['resolve', 'download'])
    parser.add_argument('--links', type=Path, default=BASE/'playlists.txt')
    parser.add_argument('--root', type=Path, default=BASE/'library')
    parser.add_argument('--limit', type=int, help='Maximum unique tracks to prepare in this run')
    parser.add_argument('--workers', type=int, default=6, help='Concurrent downloads (1–16; default 6)')
    parser.add_argument('--lossless-only', action='store_true', help='Require decoded lossless input; never fall back to YouTube')
    parser.add_argument('--upgrade', action='store_true', help='Search for lossless replacements for existing compressed-source files')
    args = parser.parse_args()
    if not 1 <= args.workers <= 16:
        parser.error('--workers must be between 1 and 16')
    if args.limit is not None and args.limit < 0:
        parser.error('--limit cannot be negative')
    root = safe_output(args.root)
    root.mkdir(parents=True, exist_ok=True)
    sources_path = BASE/'sources.json'
    sources = json.loads(sources_path.read_text()) if sources_path.exists() else {}
    catalogs, errors = [], []
    for url in dict.fromkeys(args.links.read_text().splitlines()):
        if not url.strip() or url.startswith('#'):
            continue
        try:
            catalog = resolve(url.strip(), root)
            catalogs.append(catalog)
            print(f"{catalog['name']}: {len(catalog['tracks'])} tracks", flush=True)
            if catalog.get('unavailable'):
                errors.append({'playlist': url, 'unavailable_entries': catalog['unavailable']})
        except Exception as exc:
            errors.append({'playlist': url, 'error': str(exc)})
            print(f'Playlist failed: {url}: {exc}', file=sys.stderr, flush=True)
    manifest_path = root/'manifest.json'
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    if args.action == 'download':
        download_parallel(catalogs, root, sources, manifest, errors, args.workers, args.limit, args.lossless_only, args.upgrade)
    report = {'playlists_resolved': len(catalogs), 'tracks_in_lists': sum(len(c['tracks']) for c in catalogs),
              'unique_tracks_in_lists': len({t['id'] for c in catalogs for t in c['tracks']}),
              'prepared_files': len(manifest), 'prepared_bytes': sum((root/m['file']).stat().st_size for m in manifest.values() if (root/m['file']).is_file()),
              'playlist_completion': [{'name': c['name'], 'listed_tracks': len(c['tracks']),
                                       'prepared_entries': sum(t['id'] in manifest and (root/manifest[t['id']]['file']).is_file() for t in c['tracks']),
                                       'unavailable_entries': len(c.get('unavailable', []))} for c in catalogs],
              'errors': errors, 'ipod_modified': False}
    save_json(root/'report.json', report)
    print(json.dumps(report, indent=2), flush=True)
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
