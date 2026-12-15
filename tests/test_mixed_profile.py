import tempfile
import unittest
from pathlib import Path
import hashlib
import json
import sys
from unittest.mock import patch

try:
    from ipod_library_manager import mixed_profile as mixed
except ImportError:
    mixed = None


class MixedProfileTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(mixed, 'mixed converter must exist')

    def test_lossy_input_never_kept_as_lossless_by_genre(self):
        self.assertEqual(mixed.choose_profile('OPUS', True, ['R&B/Soul'])['profile'], 'aac')
        self.assertEqual(mixed.choose_profile('flac', True, [])['profile'], 'alac')
        self.assertEqual(mixed.choose_profile('ALAC', False, ['R&B/Soul'])['profile'], 'alac')
        self.assertEqual(mixed.choose_profile('FLAC', False, ['Hip-Hop/Rap'])['profile'], 'aac')
        self.assertTrue(mixed.choose_profile('FLAC', False, [])['rnb_ambiguous'])

    def test_musical_tags_exclude_source_codec_delay(self):
        tags = {'\xa9nam': ['Song'], '\xa9cmt': ['spotify-url'], '\xa9too': ['old encoder'],
                '----:com.apple.iTunes:iTunSMPB': [b'old-delay'], 'covr': [b'art']}
        result = mixed.musical_tags(tags)
        self.assertEqual(result, {'\xa9nam': ['Song'], '\xa9cmt': ['spotify-url'], 'covr': [b'art']})

    def test_qc_is_required_and_bound_to_frozen_manifest(self):
        qc = {'manifest_sha256': 'correct', 'entries': {'id': {'status': 'accepted'}}}
        self.assertTrue(mixed.qc_accepted(qc, 'id', 'correct'))
        self.assertFalse(mixed.qc_accepted(qc, 'id', 'different'))
        self.assertFalse(mixed.qc_accepted(qc, 'absent', 'correct'))

    def test_scratch_cannot_contain_original_source(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root/'original.m4a'
            source.write_bytes(b'preserve me')
            with self.assertRaises(ValueError):
                mixed.convert_one(source, root.parent/'never-published.m4a', 'aac', root)
            self.assertEqual(source.read_bytes(), b'preserve me')

    def test_resume_error_demotes_previously_ready_artifact(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d); diag = base/'diagnostics'; dest = base/'mixed'
            diag.mkdir(); dest.mkdir(); (base/'library').mkdir()
            identifier = 'A' * 22
            frozen = json.dumps({identifier: {'file': 'source.m4a'}}).encode()
            digest = hashlib.sha256(frozen).hexdigest()
            (diag/'source-manifest.json').write_bytes(frozen)
            plan = base/'plan.json'; plan.write_text(json.dumps({'manifest_sha256': digest,
                'entries': {identifier: {'profile': 'aac'}}}))
            qc = base/'qc.json'; qc.write_text(json.dumps({'manifest_sha256': digest,
                'entries': {identifier: {'status': 'held', 'reasons': ['wrong recording']}}}))
            output = dest/'existing.m4a'; output.write_bytes(b'preserve staged artifact')
            prior = {identifier: {'source_id': identifier, 'profile': 'aac', 'output_file': str(output),
                     'source_qc_status': 'accepted', 'transfer_ready': True,
                     'qc_tag_corrections': {'album': 'Prior accepted correction'}}}
            (dest/'manifest.json').write_text(json.dumps(prior))
            argv = ['mixed_profile.py', '--profile-plan', str(plan), '--qc-plan', str(qc)]
            with patch.object(mixed, 'BASE', base), patch.object(mixed, 'DIAG', diag), \
                    patch.object(mixed, 'DEST', dest), patch.object(mixed, 'FROZEN_SHA256', digest), \
                    patch.object(sys, 'argv', argv):
                self.assertEqual(mixed.main(), 1)
            result = json.loads((dest/'manifest.json').read_text())[identifier]
            self.assertFalse(result['transfer_ready'])
            self.assertEqual(result['source_qc_status'], 'held')
            self.assertIn('staging_error', result)
            self.assertEqual(output.read_bytes(), b'preserve staged artifact')

    def test_output_cannot_overlap_input_library_or_plan_sidecars(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);library=base/'library';library.mkdir()
            original_manifest=library/'manifest.json';original_manifest.write_text('{"original":true}')
            original_progress=library/'progress.json';original_progress.write_text('{"download":"preserve"}')
            before=(original_manifest.read_bytes(),original_progress.read_bytes())
            frozen=base/'source.json';frozen.write_text('{}');digest=hashlib.sha256(frozen.read_bytes()).hexdigest()
            plan=base/'plan.json';plan.write_text(json.dumps({'manifest_sha256':digest,'entries':{}}))
            qc=base/'qc.json';qc.write_text(json.dumps({'manifest_sha256':digest,'entries':{}}))
            common=['--manifest',str(frozen),'--profile-plan',str(plan),'--qc-plan',str(qc)]
            for output in (library,library/'nested',base):
                argv=['mixed_profile',*common,'--library',str(library),'--output',str(output)]
                with patch.object(sys,'argv',argv):
                    with self.assertRaisesRegex(ValueError,'overlap'):
                        mixed.main()
            out=base/'staged';out.mkdir()
            for flag in ('--manifest','--profile-plan','--qc-plan'):
                argv=['mixed_profile',*common,'--library',str(library),'--output',str(out),flag,str(out/'manifest.json')]
                with patch.object(sys,'argv',argv):
                    with self.assertRaisesRegex(ValueError,'plan|manifest'):
                        mixed.main()
            self.assertEqual((original_manifest.read_bytes(),original_progress.read_bytes()),before)
            self.assertFalse((library/'nested').exists())

    def test_synthetic_aac320_final_tags_and_decode(self):
        import subprocess
        import imageio_ffmpeg
        from mutagen.mp4 import MP4, MP4Cover
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ff = imageio_ffmpeg.get_ffmpeg_exe()
            src = root/'original.m4a'
            subprocess.run([ff, '-v', 'error', '-f', 'lavfi', '-i',
                            'sine=frequency=440:sample_rate=48000:duration=2', '-ac', '2',
                            '-c:a', 'alac', '-sample_fmt', 's16p', str(src)], check=True)
            art = root/'art.jpg';Image.new('RGB', (64, 64), 'blue').save(art)
            tags = MP4(src);tags['\xa9nam'] = ['Synthetic'];tags['\xa9ART'] = ['Test'];tags['\xa9alb'] = ['Album']
            tags['\xa9cmt'] = ['https://open.spotify.com/track/test'];tags['covr'] = [MP4Cover(art.read_bytes(), imageformat=MP4Cover.FORMAT_JPEG)];tags.save()
            before = src.read_bytes()
            proof = mixed.convert_one(src, root/'aac.m4a', 'aac', root/'scratch')
            a = MP4(root/'aac.m4a')
            self.assertEqual(a.info.codec, 'mp4a.40.2')
            self.assertEqual(a.info.sample_rate, 48000)
            self.assertEqual(a.info.channels, 2)
            self.assertEqual(a['\xa9nam'], ['Synthetic'])
            self.assertEqual(a['\xa9cmt'], tags['\xa9cmt'])
            self.assertEqual(a['covr'], tags['covr'])
            self.assertTrue(proof['both_decoders_passed'])
            self.assertTrue(proof['non_silent'])
            self.assertEqual(src.read_bytes(), before)
            with self.assertRaises(FileExistsError):
                mixed.convert_one(src, root/'aac.m4a', 'aac', root/'scratch2')


if __name__ == '__main__':
    unittest.main()
