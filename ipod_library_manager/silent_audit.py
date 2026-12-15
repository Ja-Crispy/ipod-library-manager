#!/usr/bin/env python3
"""Silent, offline decoder audit of Mac snapshots. Never plays audio or writes to an iPod."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import copy
import csv
import hashlib
import html
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import wave

from .config import data_root
BASE = data_root()
DEFAULT_WORK = BASE / '.work' / 'silent-audit'
LIMITATION = 'Mac decoder checks only. Stock iPod firmware and physical playback are not verified.'


def local_path(path):
    path = Path(path).expanduser().resolve()
    if path == Path('/Volumes') or Path('/Volumes') in path.parents:
        raise ValueError('Only local Mac snapshot/work/output paths are allowed')
    return path


def file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + '\n')
    temp.replace(path)


def run(command, timeout):
    try:
        p = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, timeout=timeout, check=False)
        return {'ok': p.returncode == 0, 'returncode': p.returncode,
                'stderr': p.stderr[-16000:], 'command': command}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'timeout': True, 'command': command, 'stderr': 'Process timed out'}
    except OSError as exc:
        return {'ok': False, 'command': command, 'stderr': str(exc)}


def pcm_info(path):
    h = hashlib.sha256()
    with wave.open(str(path), 'rb') as audio:
        info = {'frames': audio.getnframes(), 'sample_rate': audio.getframerate(),
                'channels': audio.getnchannels(), 'sample_width_bytes': audio.getsampwidth()}
        for frames in iter(lambda: audio.readframes(65536), b''):
            h.update(frames)
    info['sha256'] = h.hexdigest()
    return info


def stats(stderr):
    values = {}
    for label, key in [('RMS level dB', 'rms_dbfs'), ('Peak level dB', 'peak_dbfs')]:
        found = re.findall(re.escape(label) + r':\s*([-+\w.]+)', stderr)
        if found:
            try:
                value = float(found[-1])
                values[key] = value if math.isfinite(value) else None
            except ValueError:
                pass
    values['audio_present'] = values.get('peak_dbfs') is not None
    return values


def decode_pair(src, folder, ffmpeg, timeout):
    ffwav, applewav = folder/'ffmpeg.wav', folder/'apple.wav'
    ff = run([ffmpeg, '-nostdin', '-hide_banner', '-v', 'info', '-xerror', '-threads', '1',
              '-i', str(src), '-map', '0:a:0', '-vn', '-af', 'astats=metadata=0:reset=0',
              '-c:a', 'pcm_s16le', '-threads', '1', '-f', 'wav', str(ffwav)], timeout)
    apple = run([shutil.which('afconvert') or '/usr/bin/afconvert', '-f', 'WAVE', '-d', 'LEI16',
                 str(src), str(applewav)], timeout)
    for result, wav in [(ff, ffwav), (apple, applewav)]:
        if result['ok']:
            try:
                result['pcm'] = pcm_info(wav)
                if result['pcm']['frames'] == 0:
                    result['ok'] = False
                    result['stderr'] += '\nZero decoded frames'
            except (OSError, wave.Error, EOFError) as exc:
                result['ok'] = False
                result['stderr'] += '\nInvalid decoded WAV: ' + str(exc)
    comparison = {'sha256_equal': False, 'frame_counts_equal': False, 'format_equal': False}
    if ff['ok'] and apple['ok']:
        a, b = ff['pcm'], apple['pcm']
        comparison = {'sha256_equal': a['sha256'] == b['sha256'],
                      'frame_counts_equal': a['frames'] == b['frames'],
                      'format_equal': all(a[k] == b[k] for k in ['sample_rate', 'channels', 'sample_width_bytes'])}
    from mutagen import File, MutagenError
    try:
        encoded=File(src)
    except (OSError,MutagenError):
        encoded=None
    codec=str(getattr(encoded.info,'codec','') if encoded else '').casefold()
    kind=type(encoded).__name__.casefold() if encoded else ''
    lossy=codec.startswith('mp4a.') or codec in {'aac','mp3','ac-3','ec-3'} or kind in {'mp3','aac','oggopus','oggvorbis'}
    comparison.update({'codec':codec or kind,'exact_pcm_required':not lossy,
                       'frame_difference':abs(ff['pcm']['frames']-apple['pcm']['frames']) if ff['ok'] and apple['ok'] else None,
                       'frame_tolerance':4096 if lossy else 0})
    # Independent lossy decoders can differ in rounding; do not label that as corruption.
    passed=(ff['ok'] and apple['ok'] and comparison['format_equal']
            and comparison['frame_difference']<=comparison['frame_tolerance']
            and (lossy or comparison['sha256_equal']))
    status = 'mac_decoders_pass' if passed else 'decoder_pcm_mismatch' if ff['ok'] and apple['ok'] else 'decoder_failure'
    return {'ffmpeg': ff, 'apple': apple, 'pcm_comparison': comparison,
            'compatibility': status, 'audio_stats': stats(ff['stderr'])}, ffwav, applewav


def waveform(wav, output, ffmpeg, timeout):
    result = run([ffmpeg, '-nostdin', '-v', 'error', '-i', str(wav), '-filter_complex',
                  'showwavespic=s=1200x160:split_channels=1:colors=0x3d8b6d',
                  '-frames:v', '1', '-threads', '1', str(output)], timeout)
    return result


def audit_entry(entry, output, work, timeout=180, repair_attempts=1, ffmpeg=None):
    import imageio_ffmpeg
    output, work = local_path(output), local_path(work)
    output.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    identifier = str(entry.get('id') or hashlib.sha256(str(entry).encode()).hexdigest()[:20])
    key = re.sub(r'[^A-Za-z0-9_-]', '_', identifier)[:80]
    result = {'id': identifier, 'title': entry.get('title', ''), 'artist': entry.get('artist', ''),
              'device_path': entry.get('device_path'), 'state': 'testing',
              'compatibility': 'not_tested', 'stock_firmware_verified': False,
              'limitation': LIMITATION, 'review_flags': [], 'repair_attempts': [],
              'copy_journal_audio_payload_matches': entry.get('audio_payload_sha256_matches')}
    try:
        src = local_path(entry.get('snapshot_file', ''))
    except ValueError as exc:
        return {**result, 'state': 'unsafe_snapshot_path', 'error': str(exc)}
    result['snapshot_file'] = str(src)
    if not src.is_file():
        return {**result, 'state': 'snapshot_missing', 'error': 'Mac snapshot file is missing'}
    result['snapshot_sha256'] = file_hash(src)
    if entry.get('device_sha256') and result['snapshot_sha256'] != entry['device_sha256']:
        return {**result, 'state': 'snapshot_hash_mismatch', 'error': 'Snapshot hash differs from the device-copy journal'}
    if entry.get('audio_payload_sha256_matches') is False:
        result['review_flags'].append('device_vs_mac_audio_payload_mismatch')
    ffmpeg = ffmpeg or imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory(prefix=key+'-', dir=work) as temp:
        folder = Path(temp)
        pair, ffwav, applewav = decode_pair(src, folder, ffmpeg, timeout)
        result.update(pair)
        audio = pair['audio_stats']
        if pair['ffmpeg']['ok']:
            if not audio['audio_present']:
                result['review_flags'].append('silent_audio')
            elif audio.get('rms_dbfs') is not None and audio['rms_dbfs'] < -70:
                result['review_flags'].append('very_low_audio_level')
            if audio.get('peak_dbfs') is not None and audio['peak_dbfs'] >= -0.001:
                result['review_flags'].append('full_scale_peak_review_not_proof_of_clipping')
        usable = ffwav if pair['ffmpeg']['ok'] else applewav if pair['apple']['ok'] else None
        if usable:
            wave_dir = output/'waveforms'
            wave_dir.mkdir(exist_ok=True)
            image = wave_dir/(key+'.png')
            if image.exists():
                image.unlink()
            generated = waveform(usable, image, ffmpeg, timeout)
            result['waveform_status'] = generated
            if generated['ok']:
                result['waveform'] = str(image)
        # Only decoder failures/mismatches get a variant. Silence/levels are review flags.
        if pair['compatibility'] != 'mac_decoders_pass' and usable and repair_attempts:
            repairs = output/'staged-variants'
            repairs.mkdir(exist_ok=True)
            variant = repairs/(key+'-apple-16bit.m4a')
            if variant.exists():
                variant = repairs/(key+'-apple-16bit-'+str(time.time_ns())+'.m4a')
            encoded = run([shutil.which('afconvert') or '/usr/bin/afconvert', '-f', 'm4af', '-d', 'alac',
                           str(usable), str(variant)], timeout)
            repair = {'attempt': 1, 'encoder': encoded, 'staged_file': str(variant),
                      'input_intermediate': 'explicit 16-bit WAV at original decoded sample rate',
                      'device_replaced': False, 'import_approved': False}
            if encoded['ok']:
                try:
                    from mutagen.mp4 import MP4
                    original, staged = MP4(src), MP4(variant)
                    if original.tags:
                        staged.tags = copy.deepcopy(original.tags)
                        staged.save()
                    repair['tags_copied'] = True
                except Exception as exc:
                    repair['tag_copy_error'] = str(exc)
                recheck_folder = folder/'variant-check'
                recheck_folder.mkdir()
                checked, repaired_ffwav, repaired_applewav = decode_pair(variant, recheck_folder, ffmpeg, timeout)
                repair['recheck'] = checked
                if checked['ffmpeg']['ok']:
                    repair_wave = output/'waveforms'/(key+'-apple-16bit.png')
                    repair['waveform_status'] = waveform(repaired_ffwav, repair_wave, ffmpeg, timeout)
                    if repair['waveform_status']['ok']:
                        repair['waveform'] = str(repair_wave)
            result['repair_attempts'].append(repair)
    result['state'] = 'tested'
    result['finished_at'] = time.time()
    atomic_json(output/'tracks'/(key+'.json'), result)
    return result


def read_entries(path):
    entries = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return entries
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('id') and (row.get('state') == 'error' or (row.get('snapshot_file') and row.get('state') not in ('failed','copying','pending'))):
            entries[str(row['id'])] = row
    return entries


def publish(output, results, expected, active, seen, producer_finished=False, state='watching'):
    passed = sum(r.get('compatibility') == 'mac_decoders_pass' for r in results.values())
    flags = sum(bool(r.get('review_flags')) for r in results.values())
    data = {'state': state, 'expected': expected, 'journal_entries': seen, 'tested': len(results),
            'active': active, 'mac_decoders_pass': passed,
            'needs_review': sum(r.get('compatibility') != 'mac_decoders_pass' or bool(r.get('review_flags')) for r in results.values()),
            'review_flagged_tracks': flags, 'missing_snapshot_count': max(0, expected-seen),
            'producer_finished': producer_finished, 'updated_at': time.time(),
            'stock_firmware_verified': False, 'limitation': LIMITATION,
            'results': list(results.values())}
    atomic_json(output/'status.json', data)
    fields = ['id','title','artist','state','compatibility','review_flags','waveform','snapshot_file']
    with (output/'results.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(results.values())
    cards = []
    for r in results.values():
        image = r.get('waveform')
        cards.append('<section><h2>'+html.escape(str(r.get('title') or r['id']))+'</h2><p>'+html.escape(r.get('compatibility','not_tested'))+'</p>'+
                     ('<img loading="lazy" alt="Full-track waveform" src="'+html.escape(str(Path(image).relative_to(output)))+'">' if image else '<p>No decoded waveform</p>')+'</section>')
    (output/'gallery.html').write_text('<!doctype html><html><meta charset="utf-8"><meta http-equiv="refresh" content="5"><title>Silent audio audit</title><style>body{font:15px system-ui;margin:28px}section{border-top:1px solid #aaa;padding:12px 0}h2{font-size:17px}img{max-width:100%;height:auto}</style><h1>Silent audio audit</h1><p>'+str(len(results))+' / '+str(expected)+' tested · '+str(passed)+' Mac decoder passes. '+html.escape(LIMITATION)+'</p>'+''.join(cards)+'</html>')
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--journal', type=Path, default=None)
    parser.add_argument('--output', type=Path, default=BASE/'diagnostics/silent-audit')
    parser.add_argument('--work-dir', type=Path, default=DEFAULT_WORK)
    parser.add_argument('--manifest', type=Path, help='Local prepared manifest; defaults to library/manifest.json when no journal is supplied')
    parser.add_argument('--expected', type=int)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--watch', action='store_true')
    parser.add_argument('--producer-state', type=Path)
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--repair-attempts', type=int, choices=[0,1], default=0)
    args = parser.parse_args()
    output, work = local_path(args.output), local_path(args.work_dir)
    if args.journal:
        journal = local_path(args.journal)
    else:
        manifest_path=local_path(args.manifest or BASE/'library/manifest.json')
        rows=json.loads(manifest_path.read_text())
        work.mkdir(parents=True,exist_ok=True)
        journal=work/'audit-input.jsonl'
        with journal.open('w') as writer:
            for identifier,row in rows.items():
                track=row.get('track') or {}
                snapshot=local_path(BASE/'library'/row['file'])
                writer.write(json.dumps({'id':identifier,'title':track.get('name',''),
                                        'artist':'; '.join(track.get('artists',[])),
                                        'snapshot_file':str(snapshot)})+'\n')
    if args.expected is None:
        args.expected=len(read_entries(journal))
    output.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    results = {}
    for path in (output/'tracks').glob('*.json'):
        try:
            result = json.loads(path.read_text())
            if result.get('state') == 'tested':
                results[result['id']] = result
        except (OSError, ValueError):
            pass
    pending = {}
    last_state = None
    with ThreadPoolExecutor(max_workers=max(1,min(args.workers,4))) as pool:
        while True:
            entries = read_entries(journal)
            finished = False
            if args.producer_state:
                try:
                    producer = json.loads(args.producer_state.read_text())
                    finished = producer.get('state') in ('finished','complete','verified_complete')
                except (OSError, ValueError):
                    pass
            pending_ids = set(pending.values())
            for identifier, entry in entries.items():
                if identifier in results or identifier in pending_ids:
                    continue
                if entry.get('state') == 'error':
                    results[identifier] = {'id':identifier,'title':entry.get('title',''),
                                           'artist':entry.get('artist',''),'state':'device_read_failed',
                                           'error':entry.get('error','Snapshot producer reported a read failure'),
                                           'compatibility':'not_tested','stock_firmware_verified':False,
                                           'limitation':LIMITATION,'device_path':entry.get('device_path')}
                    continue
                snapshot = Path(entry['snapshot_file'])
                if snapshot.is_file() or finished or not args.watch:
                    pending[pool.submit(audit_entry, entry, output, work, args.timeout, args.repair_attempts)] = identifier
            if pending:
                done, _ = wait(pending, timeout=.5, return_when=FIRST_COMPLETED)
                for future in done:
                    identifier = pending.pop(future)
                    try:
                        results[identifier] = future.result()
                    except Exception as exc:
                        results[identifier] = {'id':identifier,'state':'audit_error','error':str(exc),
                                               'compatibility':'not_tested','stock_firmware_verified':False}
            terminal = not pending and (len(results)>=args.expected or finished or not args.watch)
            signature = (len(results),len(pending),len(entries),finished,terminal)
            if signature != last_state:
                report = publish(output,results,args.expected,list(pending.values()),len(entries),finished,
                                 'complete' if terminal else 'watching')
                print(json.dumps({k:report[k] for k in ['state','tested','expected','mac_decoders_pass','missing_snapshot_count']}),flush=True)
                last_state = signature
            if terminal:
                return 0 if len(results)>=args.expected and all(r.get('compatibility')=='mac_decoders_pass' for r in results.values()) else 1
            if not pending:
                time.sleep(.5)


if __name__ == '__main__':
    raise SystemExit(main())
