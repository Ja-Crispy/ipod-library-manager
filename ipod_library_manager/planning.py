"""Freeze a local source manifest and bind profile/source-QC plans to its checksum."""
import argparse
import hashlib
import json
from pathlib import Path
import re
from mutagen.mp4 import MP4

from .config import data_root
from .mixed_profile import choose_profile
from .source_validation import recording_rejection_reasons


def build_plan(base):
    base=data_root(base)
    library=(base/'library').resolve()
    sources=json.loads((library/'manifest.json').read_text())
    diagnostic=base/'diagnostics';diagnostic.mkdir(parents=True,exist_ok=True)
    snapshot=diagnostic/'source-manifest.json'
    raw=(json.dumps(sources,indent=2,ensure_ascii=False)+'\n').encode()
    if snapshot.exists() and snapshot.read_bytes()!=raw:
        raise ValueError('An existing source freeze differs; use a separate data directory or explicitly archive the old plans first')
    snapshot.write_bytes(raw)
    checksum=hashlib.sha256(raw).hexdigest();profiles={};quality={}
    for identifier,row in sources.items():
        path=(library/row['file']).resolve()
        if not path.is_relative_to(library):raise ValueError('A source path leaves the local library')
        tags=MP4(path);genres=list(tags.get('\xa9gen',[]))
        rock=bool(re.search(r'\brock\b|\bprog(?:ressive)?\b|\bmetal\b',' '.join(genres),re.I))
        selection=choose_profile(row.get('input_audio',{}).get('codec'),rock,genres)
        profiles[identifier]={**selection,'source_id':identifier,'explicit_genres':genres}
        track=row.get('requested_track') or row.get('track') or {}
        source=row.get('source') or {}
        reasons=recording_rejection_reasons(track,source.get('title'),source.get('album'),source.get('description'),source.get('audio_channels'))
        status='held' if reasons else 'accepted' if source.get('selection_validation_version')==2 else 'review'
        if status=='review':reasons.append('Source lacks the current recording-version selection receipt; review before readiness')
        corrections={}
        if source.get('requires_edition_review'):
            if source.get('source_title'):corrections['title']=source['source_title']
            if source.get('source_album'):corrections['album']=source['source_album']
        quality[identifier]={'status':status,'reasons':reasons,'tag_corrections':corrections,
                             'studio_master_authenticated':False,'physical_device_playback_verified':False}
    profile={'manifest_sha256':checksum,'entries':profiles}
    qc={'manifest_sha256':checksum,'entries':quality,'definition':'Accepted means metadata/version checks passed; no reference-master or physical-device authentication is claimed.'}
    (diagnostic/'profile-plan.json').write_text(json.dumps(profile,indent=2)+'\n')
    (diagnostic/'source-quality-plan.json').write_text(json.dumps(qc,indent=2)+'\n')
    return profile


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    result=build_plan(data_root())
    print(json.dumps({'tracks':len(result['entries']),'source_manifest_sha256':result['manifest_sha256']},indent=2))
    return 0
