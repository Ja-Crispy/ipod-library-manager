"""Conservative public Archive.org FLAC discovery; no YouTube or account access."""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import quote, urlparse, unquote

import requests
from .source_validation import archive_rejection_reasons, version_markers

from .config import data_root
DEFAULT_CACHE = data_root()/'cache/source-metadata'
# Optional known sources can be supplied by local configuration; no collection-specific defaults.
SEEDS = ()


def key(value):
    return ' '.join(re.findall(r'\w+',unicodedata.normalize('NFKD',str(value)).casefold()))


def album_label(value):
    value=re.sub(r'[\[(]([^\])]*(?:remaster|reissue|edition|deluxe|anniversary|stereo|mono)[^\])]*)[\])]',
                 lambda m:m[0] if version_markers(m[0]) else '',str(value),flags=re.I)
    value=re.sub(r'\s*[-–:]?\s*(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?\s*$', '',value,flags=re.I)
    return value.strip()


def album_key(value):
    return key(album_label(value))


def title_key(value):
    return key(re.sub(r'\s*[\[(](?:feat\.?|featuring)\b[^\])]*[\])]', '',str(value),flags=re.I))


def artist_matches(expected, value):
    values=value if isinstance(value,list) else [value]
    names={key(v) for v in values}
    return key(expected) in names


def match_files(track,item):
    metadata=item.get('metadata') or {}
    matches=[]
    if archive_rejection_reasons(track,item):return matches
    for file in item.get('files') or []:
        if not file.get('name','').lower().endswith('.flac') or file.get('private'):
            continue
        if archive_rejection_reasons(track,item,file):continue
        if not artist_matches(track['artists'][0],file.get('creator') or metadata.get('creator') or ''):
            continue
        if album_key(title_key(file.get('title') or '')) != album_key(title_key(track['name'])):
            continue
        try:
            delta=abs(float(file['length'])-float(track['duration']))
        except (KeyError,ValueError,TypeError):
            continue
        album=track.get('album') or ''
        if album:
            candidate=file.get('album') or metadata.get('title') or ''
            if album_key(candidate)!=album_key(album):
                continue
            if delta>max(2,float(track['duration'])*.01):
                continue
        elif delta>.25:
            # Without album tags require a near-identical duration and exact title/artist.
            continue
        matches.append({**file,'duration_delta_seconds':delta})
    return sorted(matches,key=lambda f:f['duration_delta_seconds'])


def source_evidence(track,url,cache_dir=None):
    """Check provenance even for an explicit/cached Archive URL; retain actual edition labels."""
    parsed=urlparse(url)
    if parsed.hostname not in ('archive.org','www.archive.org'):return {}
    parts=unquote(parsed.path).split('/')
    if len(parts)<4 or parts[1]!='download':raise ValueError('Unrecognized Archive download URL')
    item=metadata(parts[2],str(Path(cache_dir or DEFAULT_CACHE).resolve()))
    file=next((f for f in item.get('files',[]) if f.get('name')=='/'.join(parts[3:])),None)
    if file is None:raise ValueError('Source file is absent from Archive metadata')
    reasons=archive_rejection_reasons(track,item,file)
    if reasons:raise ValueError('Rejected Archive recording: '+'; '.join(reasons))
    actual_album=file.get('album') or (item.get('metadata') or {}).get('title') or ''
    actual_title=file.get('title') or ''
    return {'recording_verification':'metadata_match_only; studio/master not authenticated',
            'selection_validation_version':2,'source_album':actual_album,'source_title':actual_title,
            'requested_album':track.get('album'),'requested_title':track['name'],
            'mastering_label_agrees':key(actual_album)==key(track.get('album') or ''),
            'requires_edition_review':key(actual_album)!=key(track.get('album') or ''),
            'exact_master_authenticated':False,'studio_authenticated':False}


@lru_cache(maxsize=256)
def metadata(identifier,cache_dir):
    path=Path(cache_dir)/(identifier+'.json')
    if path.exists():
        return json.loads(path.read_text())
    response=requests.get('https://archive.org/metadata/'+quote(identifier,safe=''),timeout=(8,15))
    response.raise_for_status()
    data=response.json()
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(data))
    return data


@lru_cache(maxsize=256)
def search_ids(artist,album,cache_dir):
    query='mediatype:audio AND creator:'+json.dumps(artist,ensure_ascii=False)
    if album:
        query+=' AND title:'+json.dumps(album_key(album),ensure_ascii=False)
    path=Path(cache_dir)/('search-'+hashlib.sha256(query.encode()).hexdigest()[:20]+'.json')
    if path.exists():
        return json.loads(path.read_text())
    response=requests.get('https://archive.org/advancedsearch.php',
                          params={'q':query,'output':'json','rows':12,'fl[]':'identifier'},timeout=(8,15))
    response.raise_for_status()
    ids=[d['identifier'] for d in response.json()['response']['docs']]
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(ids))
    return ids


def find_source(track,cache_dir=None):
    """Return a direct public FLAC URL whose metadata agrees, or None.

    Metadata matching is not a certificate of the recording's lossless origin.
    The caller must download, check actual codec/tags/duration, and handle HTTP failures.
    """
    cache_dir=str(Path(cache_dir or DEFAULT_CACHE).resolve())
    ids=list(SEEDS)
    checked=set()
    def candidate(identifier):
        try:
            item=metadata(identifier,cache_dir)
            matches=match_files(track,item)
            if matches:
                return 'https://archive.org/download/'+quote(identifier,safe='')+'/'+quote(matches[0]['name'],safe='/')
        except (requests.RequestException,ValueError,TypeError,KeyError):
            return None
        return None
    for identifier in ids:
        result=candidate(identifier)
        checked.add(identifier)
        if result:
            return result
    try:
        ids=search_ids(track['artists'][0],track.get('album') or '',cache_dir)
    except (requests.RequestException,ValueError,TypeError,KeyError):
        return None
    remaining=[identifier for identifier in ids if identifier not in checked]
    with ThreadPoolExecutor(max_workers=4) as executor:
        for result in executor.map(candidate,remaining):
            if result:
                return result
    return None
