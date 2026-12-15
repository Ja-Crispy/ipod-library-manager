#!/usr/bin/env python3
"""Build a separate mixed ALAC/AAC library on the Mac; never import or sync."""
import argparse
import copy
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import wave

import imageio_ffmpeg
from mutagen.mp4 import MP4

from .ipod_music import safe_name, save_json

from .config import data_root
BASE = data_root()
DIAG = BASE/'diagnostics'
DEST = BASE/'mixed-library'
FROZEN_SHA256 = None
ENCODER_TAGS = {'\xa9too', '----:com.apple.iTunes:iTunSMPB'}


def choose_profile(input_codec, in_rock_catalog, genres):
    genre = ' '.join(genres).casefold()
    explicit_rnb = bool(re.search(r'\br\s*(?:&|and|n)\s*b\b|\brhythm\s*(?:&|and)\s*blues\b|\bsoul\b', genre))
    lossless_input = str(input_codec).casefold() in {'flac', 'alac'}
    return {'profile': 'alac' if lossless_input and (in_rock_catalog or explicit_rnb) else 'aac',
            'rnb_explicit': explicit_rnb, 'rnb_ambiguous': not bool(genres),
            'lossless_input': lossless_input}


def musical_tags(tags):
    return copy.deepcopy({k: v for k, v in tags.items() if k not in ENCODER_TAGS})


def qc_accepted(plan, identifier, manifest_sha256):
    return plan.get('manifest_sha256') == manifest_sha256 and plan.get('entries', {}).get(identifier, {}).get('status') == 'accepted'


def file_hash(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def decode_ffmpeg(path, ffmpeg):
    digest = hashlib.sha256(); size = 0; non_silent = False
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-i', str(path),
                                    '-map', '0:a:0', '-f', 's16le', '-'], stdout=subprocess.PIPE, stderr=errors)
        for chunk in iter(lambda: process.stdout.read(1024 * 1024), b''):
            digest.update(chunk); size += len(chunk)
            non_silent = non_silent or any(chunk)
        process.stdout.close()
        code = process.wait()
        errors.seek(0); message = errors.read().decode(errors='replace')
    if code or message:
        raise ValueError('FFmpeg full decode failed: ' + message[:1000])
    return {'sha256': digest.hexdigest(), 'bytes': size, 'frames': size // 4, 'non_silent': non_silent}


def clone_musical_tags(source, output, corrections):
    original = MP4(source)
    tags = musical_tags(original.tags)
    for name, atom in [('title', '\xa9nam'), ('album', '\xa9alb')]:
        if name in corrections:
            if not isinstance(corrections[name], str) or not corrections[name].strip():
                raise ValueError('Invalid explicit QC tag correction')
            tags[atom] = [corrections[name]]
    target = MP4(output)
    native = {k: copy.deepcopy(v) for k, v in target.tags.items() if k in ENCODER_TAGS}
    target.clear(); target.update(tags); target.update(native)
    target.save()
    final = MP4(output)
    if musical_tags(final.tags) != tags:
        raise ValueError('Musical tags or artwork changed unexpectedly')
    if final.get('\xa9cmt') != original.get('\xa9cmt'):
        raise ValueError('Source comment changed')
    return {'musical_tags_equal_expected': True, 'source_comment_unchanged': True,
            'title': final.get('\xa9nam'), 'album': final.get('\xa9alb'),
            'corrections': {k: {'old': original.get({'title': '\xa9nam', 'album': '\xa9alb'}[k]), 'new': v}
                            for k, v in corrections.items() if k in {'title', 'album'}},
            'native_encoder_tags_retained': list(native),
            'encoder_tag': final.get('\xa9too'),
            'gapless_tag_present': '----:com.apple.iTunes:iTunSMPB' in final}


def convert_one(source, output, profile, scratch, corrections=None):
    source, output, scratch = Path(source).resolve(), Path(output).resolve(), Path(scratch).resolve()
    if Path('/Volumes') in source.parents or Path('/Volumes') in output.parents or Path('/Volumes') in scratch.parents:
        raise ValueError('Mixed conversion uses Mac files only')
    if output.exists():
        raise FileExistsError(output)
    if (source == output or source == scratch or source in scratch.parents
            or scratch in source.parents or scratch in output.parents):
        raise ValueError('Scratch/output must not replace a source file')
    corrections = corrections or {}
    original = MP4(source); info = original.info
    if info.codec != 'alac' or info.bits_per_sample != 16 or info.channels != 2 or info.sample_rate > 48000:
        raise ValueError('Expected an existing 16-bit stereo ALAC source at <=48kHz')
    scratch.mkdir(parents=True, exist_ok=True); output.parent.mkdir(parents=True, exist_ok=True)
    temp = scratch/'output.m4a'; ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    before_hash = file_hash(source)
    if profile == 'alac':
        shutil.copyfile(source, temp)
        tag_proof = clone_musical_tags(source, temp, corrections) if corrections else {
            'musical_tags_equal_expected': True, 'source_comment_unchanged': True, 'corrections': {},
            'title': original.get('\xa9nam'), 'album': original.get('\xa9alb')}
        target_frames = round(info.length * info.sample_rate)
    elif profile == 'aac':
        pcm = scratch/'input16.wav'
        subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-n', '-i', str(source),
                        '-map', '0:a:0', '-c:a', 'pcm_s16le', str(pcm)], check=True)
        with wave.open(str(pcm), 'rb') as wav:
            if wav.getsampwidth() != 2 or wav.getnchannels() != 2 or wav.getframerate() != info.sample_rate:
                raise ValueError('Unexpected PCM intermediate profile')
            target_frames = wav.getnframes()
        # Explicit PCM16 keeps source rate/channels independent of codec inference.
        subprocess.run(['/usr/bin/afconvert', '-f', 'm4af', '-d', 'aac', '-b', '320000',
                        '-s', '0', '-q', '127', '-c', '2', str(pcm), str(temp)], check=True)
        tag_proof = clone_musical_tags(source, temp, corrections)
    else:
        raise ValueError('Unknown mixed profile')
    final = MP4(temp); encoded = final.info
    expected_codec = 'alac' if profile == 'alac' else 'mp4a.40.2'
    if encoded.codec != expected_codec or encoded.sample_rate != info.sample_rate or encoded.channels != 2:
        raise ValueError('Final codec, sample rate or channels differ from policy')
    if profile == 'alac' and encoded.bits_per_sample != 16:
        raise ValueError('ALAC output is not 16-bit')
    if profile == 'aac' and encoded.bitrate != 320000:
        raise ValueError('AAC output does not advertise the requested 320kbps profile')
    ff = decode_ffmpeg(temp, ffmpeg)
    decoded = scratch/'apple-decoded.wav'
    subprocess.run(['/usr/bin/afconvert', '-f', 'WAVE', '-d', 'LEI16', str(temp), str(decoded)], check=True)
    apple_digest = hashlib.sha256(); apple_non_silent = False
    with wave.open(str(decoded), 'rb') as wav:
        if wav.getsampwidth() != 2 or wav.getnchannels() != 2 or wav.getframerate() != info.sample_rate:
            raise ValueError('Apple decoder returned an unexpected PCM profile')
        apple_frames = wav.getnframes()
        for chunk in iter(lambda: wav.readframes(65536), b''):
            apple_digest.update(chunk); apple_non_silent = apple_non_silent or any(chunk)
    tolerance = 0 if profile == 'alac' else 4096
    if abs(ff['frames'] - target_frames) > tolerance or abs(apple_frames - target_frames) > tolerance:
        raise ValueError('Decoded frame count differs from the source beyond codec padding tolerance')
    if not ff['non_silent'] or not apple_non_silent:
        raise ValueError('Decoded audio is entirely silent')
    source_pcm = decode_ffmpeg(source, ffmpeg) if profile == 'alac' else None
    if profile == 'alac' and (source_pcm['sha256'] != ff['sha256'] or apple_digest.hexdigest() != ff['sha256']):
        raise ValueError('Lossless output or decoder PCM differs from the original')
    if file_hash(source) != before_hash:
        raise ValueError('Source file changed during conversion')
    os.link(temp, output)
    proof = {'profile': profile, 'codec': encoded.codec, 'sample_rate': encoded.sample_rate,
             'channels': encoded.channels, 'bits': encoded.bits_per_sample if profile == 'alac' else None,
             'bitrate': encoded.bitrate, 'source_sha256': before_hash, 'output_sha256': file_hash(output),
             'target_frames': target_frames, 'ffmpeg_decoded_frames': ff['frames'],
             'apple_decoded_frames': apple_frames, 'both_decoders_passed': True,
             'non_silent': True, 'ALAC_original_PCM_unchanged': profile == 'alac',
             'ffmpeg_decoded_PCM_sha256': ff['sha256'], 'apple_decoded_PCM_sha256': apple_digest.hexdigest(),
             'tag_verification': tag_proof, 'device_playback_verified': False}
    shutil.rmtree(scratch)
    return proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile-plan', type=Path, default=DIAG/'profile-plan.json')
    parser.add_argument('--manifest', type=Path, default=DIAG/'source-manifest.json')
    parser.add_argument('--library', type=Path, default=BASE/'library')
    parser.add_argument('--output', type=Path, default=DEST)
    parser.add_argument('--expect-sha256', help='Optional expected source-manifest checksum')
    parser.add_argument('--qc-plan', type=Path, default=DIAG/'source-quality-plan.json')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    if not 1 <= args.workers <= 4:
        parser.error('Use 1–4 conversion workers')
    library=args.library.expanduser().resolve()
    destination=args.output.expanduser().resolve()
    if destination==library or destination.is_relative_to(library) or library.is_relative_to(destination):
        raise ValueError('Output and input library trees must not overlap')
    for input_plan in (args.manifest,args.profile_plan,args.qc_plan):
        path=input_plan.expanduser().resolve()
        if path==destination or path.is_relative_to(destination):
            raise ValueError('Output must not contain a source manifest or input plan')
    frozen_path = args.manifest; frozen_bytes = frozen_path.read_bytes()
    frozen_hash = hashlib.sha256(frozen_bytes).hexdigest()
    if (args.expect_sha256 or FROZEN_SHA256) and frozen_hash != (args.expect_sha256 or FROZEN_SHA256):
        raise ValueError('Source manifest checksum does not match the expected value')
    sources = json.loads(frozen_bytes); plan = json.loads(args.profile_plan.read_text())
    qc_bytes = args.qc_plan.read_bytes() if args.qc_plan.exists() else b'{}'
    qc = json.loads(qc_bytes); qc_hash = hashlib.sha256(qc_bytes).hexdigest()
    if plan.get('manifest_sha256') != frozen_hash:
        raise ValueError('Profile plan does not match this source manifest')
    entries = plan['entries']; entries = dict(list(entries.items())[:args.limit]) if args.limit else entries
    destination=args.output.resolve()
    if destination==Path('/Volumes') or Path('/Volumes') in destination.parents:
        raise ValueError('Use a local output directory, not a device volume')
    destination.mkdir(parents=True,exist_ok=True); manifest_path = destination/'manifest.json'
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    progress = {'state': 'converting', 'source_manifest_sha256': frozen_hash, 'total': len(entries),
                'completed': 0, 'ALAC_count': 0, 'AAC_count': 0, 'bytes': 0, 'errors': [],
                'transfer_ready_count': 0, 'Mac_only': True, 'device_modified': False, 'started_at': time.time(),
                'pid': os.getpid()}
    assertion = subprocess.Popen(['/usr/bin/caffeinate', '-i', '-m', '-w', str(os.getpid())])
    progress['sleep_assertion_pid'] = assertion.pid
    progress['source_qc_plan_sha256'] = qc_hash
    save_json(destination/'progress.json', progress)
    def work(identifier, selection):
        if not re.fullmatch(r'[A-Za-z0-9]{22}', identifier):
            raise ValueError('Invalid canonical track ID')
        source_id = selection.get('source_id', identifier)
        entry = sources[source_id]; source = (args.library/entry['file']).resolve()
        if not source.is_relative_to(args.library.resolve()):
            raise ValueError('Frozen source path leaves the original library')
        profile = selection['profile']; review = qc.get('entries', {}).get(source_id, {})
        accepted = qc_accepted(qc, source_id, frozen_hash)
        corrections = review.get('tag_corrections', {}) if accepted else {}
        existing = manifest.get(identifier)
        if existing and Path(existing['output_file']).is_file():
            if existing['profile'] != profile or existing.get('qc_tag_corrections', {}) != corrections:
                raise ValueError('Existing staged output needs explicit metadata/profile reconciliation')
            if file_hash(existing['output_file']) != existing['verification']['output_sha256']:
                raise ValueError('Staged output checksum changed')
            if file_hash(source) != existing['verification']['source_sha256']:
                raise ValueError('Original source checksum changed')
            resumed = {**existing, 'source_qc_status': review.get('status', 'pending'),
                       'source_qc_plan_sha256': qc_hash, 'transfer_ready': accepted}
            resumed.pop('staging_error', None)
            return resumed
        title = MP4(source).get('\xa9nam', [entry['track']['name']])[0]
        output = destination/'tracks'/f'{identifier} - {safe_name(title)}.m4a'
        try:
            proof = convert_one(source, output, profile, destination/'scratch'/identifier, corrections)
        except Exception:
            shutil.rmtree(destination/'scratch'/identifier, ignore_errors=True)
            raise
        return {'source_id': source_id, 'source_manifest_sha256': frozen_hash, 'source_file': str(source),
                'source_comment': MP4(source).get('\xa9cmt'), 'output_file': str(output), 'profile': profile,
                'selection': selection, 'source_provenance': entry.get('source'),
                'original_input_audio': entry.get('input_audio'), 'verification': proof,
                'source_qc_status': review.get('status', 'pending'), 'source_qc_reasons': review.get('reasons', []),
                'source_qc_plan_sha256': qc_hash,
                'qc_tag_corrections': corrections, 'transfer_ready': accepted,
                'physical_device_playback_verified': False}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(work, identifier, selection): identifier for identifier, selection in entries.items()}
        for future in as_completed(futures):
            identifier = futures[future]
            try:
                result = future.result(); manifest[identifier] = result
                progress['ALAC_count' if result['profile'] == 'alac' else 'AAC_count'] += 1
                progress['bytes'] += Path(result['output_file']).stat().st_size
                progress['transfer_ready_count'] += result['transfer_ready']
                save_json(manifest_path, manifest)
                print(identifier, result['profile'], result['source_qc_status'], flush=True)
            except Exception as exc:
                progress['errors'].append({'id': identifier, 'error': str(exc)})
                if identifier in manifest:
                    source_id = entries[identifier].get('source_id', identifier)
                    review = qc.get('entries', {}).get(source_id, {})
                    manifest[identifier] = {**manifest[identifier], 'transfer_ready': False,
                        'source_qc_status': review.get('status', 'pending'),
                        'source_qc_plan_sha256': qc_hash,
                        'source_qc_reasons': review.get('reasons', []), 'staging_error': str(exc)}
                    save_json(manifest_path, manifest)
                print(identifier, 'ERROR', str(exc), flush=True)
            progress['completed'] += 1; progress['updated_at'] = time.time()
            save_json(destination/'progress.json', progress)
    progress['state'] = 'complete_with_errors' if progress['errors'] else 'complete'
    progress['finished_at'] = time.time(); save_json(destination/'progress.json', progress)
    if assertion.poll() is None:
        assertion.terminate()
    assertion.wait()
    return 1 if progress['errors'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
