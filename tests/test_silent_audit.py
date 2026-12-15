from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ipod_library_manager import silent_audit as audit


class SilentAuditTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(audit, 'silent audit implementation must exist')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def fixture(self, name, source):
        import imageio_ffmpeg
        path = self.base/(name+'.m4a')
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-v','error','-f','lavfi','-i',source,
                        '-t','0.3','-c:a','alac','-sample_fmt','s16p',str(path)],check=True)
        return path

    def check_file(self, path, name='test'):
        return audit.audit_entry({'id':name,'title':name,'snapshot_file':str(path)},
                                 self.base/'out',self.base/'work',timeout=30,repair_attempts=1)

    def test_valid_audio_passes_both_decoders_without_playback(self):
        result = self.check_file(self.fixture('tone','sine=frequency=997:sample_rate=44100'))
        self.assertEqual(result['compatibility'],'mac_decoders_pass')
        self.assertTrue(result['pcm_comparison']['sha256_equal'])
        self.assertTrue(Path(result['waveform']).is_file())
        self.assertFalse(result['stock_firmware_verified'])

    def test_valid_aac_does_not_require_bit_identical_decoder_pcm(self):
        import imageio_ffmpeg
        path=self.base/'lossy.m4a'
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(),'-v','error','-f','lavfi','-i',
                        'sine=frequency=997:sample_rate=44100:duration=1','-ac','2',
                        '-c:a','aac','-b:a','320k',str(path)],check=True)
        result=audit.audit_entry({'id':'aac','title':'Synthetic AAC','snapshot_file':str(path)},
                                 self.base/'out',self.base/'work',timeout=30,repair_attempts=0)
        self.assertEqual(result['compatibility'],'mac_decoders_pass')
        self.assertTrue(result['ffmpeg']['ok'])
        self.assertTrue(result['apple']['ok'])
        self.assertFalse(result['pcm_comparison']['exact_pcm_required'])
        self.assertLessEqual(result['pcm_comparison']['frame_difference'],4096)
        self.assertFalse(result['stock_firmware_verified'])

    def test_silent_audio_is_flagged_without_repair(self):
        result = self.check_file(self.fixture('silence','anullsrc=r=44100:cl=stereo'))
        self.assertIn('silent_audio',result['review_flags'])
        self.assertEqual(result['repair_attempts'],[])

    def test_truncated_audio_is_not_a_pass(self):
        path = self.fixture('bad','sine=frequency=997:sample_rate=44100')
        path.write_bytes(path.read_bytes()[:80])
        result = self.check_file(path)
        self.assertNotEqual(result['compatibility'],'mac_decoders_pass')
        self.assertLessEqual(len(result['repair_attempts']),1)

    def test_missing_snapshot_is_reported(self):
        result = self.check_file(self.base/'missing.m4a')
        self.assertEqual(result['state'],'snapshot_missing')

    def test_device_path_is_rejected(self):
        result = self.check_file(Path('/Volumes/EXAMPLE_IPOD/iPod_Control/Music/test.m4a'))
        self.assertEqual(result['state'],'unsafe_snapshot_path')

    def test_native_candidate_is_staged_and_rechecked_without_replacing_source(self):
        source = self.fixture('repair','sine=frequency=997:sample_rate=44100')
        original_hash = audit.file_hash(source)
        actual_decode = audit.decode_pair
        def fail_original_apple(src, *args):
            pair, ffwav, applewav = actual_decode(src, *args)
            if Path(src).resolve() == source.resolve():
                pair['apple']['ok'] = False
                pair['compatibility'] = 'decoder_failure'
            return pair, ffwav, applewav
        with patch.object(audit, 'decode_pair', side_effect=fail_original_apple):
            result = self.check_file(source,'repair')
        self.assertEqual(result['compatibility'],'decoder_failure')
        self.assertEqual(len(result['repair_attempts']),1)
        repair = result['repair_attempts'][0]
        self.assertEqual(repair['recheck']['compatibility'],'mac_decoders_pass')
        self.assertFalse(repair['device_replaced'])
        self.assertFalse(repair['import_approved'])
        self.assertEqual(audit.file_hash(source),original_hash)

    def test_producer_error_entry_is_not_silently_dropped(self):
        import json
        journal = self.base/'journal.jsonl'
        journal.write_text(json.dumps({'id':'bad-read','state':'error','error':'read failed'})+'\n')
        self.assertIn('bad-read',audit.read_entries(journal))


if __name__ == '__main__':
    unittest.main()
