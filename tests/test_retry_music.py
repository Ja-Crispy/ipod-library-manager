import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from pathlib import Path
from unittest.mock import patch
import requests
import sys

try:
    from ipod_library_manager import retry_music as retry
except ImportError:
    retry = None


def raise_download_error_with_traceback():
    from yt_dlp.utils import DownloadError
    try:
        raise ValueError('offline simulated provider context')
    except ValueError:
        raise DownloadError('offline simulated extraction failure', exc_info=sys.exc_info())


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(retry, 'Retry script must exist')

    def make_library(self, base):
        root = base/'library'
        (root/'catalog').mkdir(parents=True)
        tracks = [{'id': 'a', 'name': 'A: Song'}, {'id': 'b', 'name': 'Other'}]
        (root/'catalog'/'mix.json').write_text(json.dumps({'tracks': tracks}))
        return root

    def test_download_error_context_survives_real_process_pool(self):
        self.assertTrue(hasattr(retry, 'run_worker'), 'retry worker needs string-safe exception transport')
        with ProcessPoolExecutor(max_workers=1) as pool:
            future = pool.submit(retry.run_worker, raise_download_error_with_traceback)
            with self.assertRaises(RuntimeError) as raised:
                future.result(timeout=15)
        message = str(raised.exception)
        self.assertIn('DownloadError: offline simulated extraction failure', message)
        self.assertIn('offline simulated provider context', message)
        self.assertNotIn("cannot pickle 'traceback'", message)

    def test_operational_lossless_failure_still_allows_validated_fallback(self):
        track = {'id': 'a', 'name': 'Song', 'artists': ['Artist'], 'album': 'Album',
                 'cover_url': 'https://example.invalid/cover'}
        for failure in (requests.HTTPError('Archive HTTP400'), requests.Timeout('Archive timeout'), KeyError('response')):
            with self.subTest(failure=str(failure)), tempfile.TemporaryDirectory() as d:
                staging = Path(d)
                def prepare(track, root, overrides, lossless_only=False):
                    self.assertFalse(lossless_only)
                    return {'track': track, 'file': 'staged.m4a',
                            'source': {'url': overrides['a']}, 'input_audio': {'codec': 'opus'}}
                with patch.object(retry, 'lossless_source', side_effect=failure), \
                        patch.object(retry, 'alternate_youtube', return_value='https://www.youtube.com/watch?v=valid-source'), \
                        patch.object(retry.music, 'prepare_track', side_effect=prepare):
                    result = retry.retry_one(track, staging, {}, 1, lossless_only=False)
                self.assertEqual(result['source']['url'], 'https://www.youtube.com/watch?v=valid-source')
                self.assertIn(type(failure).__name__, result['source']['lossless_lookup_error'])
                self.assertTrue((staging/'completed/a.json').is_file())

    def test_lossless_only_and_recording_rejections_remain_strict(self):
        track = {'id': 'a', 'name': 'Song', 'artists': ['Artist'], 'album': 'Album',
                 'cover_url': 'https://example.invalid/cover'}
        for failure, lossless_only in [(requests.HTTPError('Archive HTTP400'), True),
                                        (ValueError('Rejected recording: unrequested live recording'), False)]:
            with tempfile.TemporaryDirectory() as d, patch.object(retry, 'lossless_source', side_effect=failure), \
                    patch.object(retry, 'alternate_youtube') as alternate:
                with self.assertRaises(type(failure)):
                    retry.retry_one(track, Path(d), {}, 1, lossless_only=lossless_only)
                alternate.assert_not_called()

    def test_all_archive_query_builders_preserve_unicode(self):
        queries = []
        class Response:
            def raise_for_status(self):
                pass
            def json(self):
                return {'response': {'docs': []}}
        def get(url, params, timeout):
            queries.append(params['q'])
            return Response()
        track = {'artists': ['Música ✝'], 'album': 'Æther'}
        with tempfile.TemporaryDirectory() as d, patch.object(requests, 'get', side_effect=get):
            self.assertIsNone(retry.lossless_source(track, Path(d), attempt=2))
        self.assertGreaterEqual(len(queries), 2)
        self.assertTrue(all('\\u' not in query for query in queries))
        self.assertTrue(all('Música' in query for query in queries))
        self.assertTrue(any('Æther' in query for query in queries))

    def test_collects_errors_by_id_and_log_without_losing_old_queue(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            root = self.make_library(base)
            (root/'progress.json').write_text(json.dumps({'errors': [{'track': 'b', 'error': 'Network'}]}))
            (base/'download.log').write_text('Track failed: A: Song: Match missing\n')
            queue = retry.collect_failures(base)
            self.assertEqual(set(queue['tracks']), {'a', 'b'})
            self.assertEqual(queue['tracks']['a']['failures'][0]['error'], 'Match missing')
            (root/'progress.json').write_text('{}')
            (base/'download.log').write_text('')
            retry.save_queue(base, queue)
            self.assertEqual(set(retry.collect_failures(base)['tracks']), {'a', 'b'})

    def test_retry_backoff_and_staging_never_write_master_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            root = self.make_library(base)
            (root/'progress.json').write_text(json.dumps({'running': True, 'errors': [{'track': 'a', 'error': 'Missing'}]}))
            queue = retry.collect_failures(base)
            def fail(*args):
                raise ValueError('Still missing')
            with patch.object(retry, 'ProcessPoolExecutor', ThreadPoolExecutor), patch.object(retry, 'retry_one', fail):
                retry.retry_pass(base, queue, now=1000, workers=1)
            self.assertEqual(queue['tracks']['a']['next_attempt_at'], 1030)
            self.assertEqual(len(queue['tracks']['a']['attempts']), 1)
            def succeed(track, staging, overrides, attempt, lossless_only=False):
                path = staging/'tracks'/'a.m4a'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'audio')
                return {'file': 'tracks/a.m4a', 'track': track,
                        'source': {'url': 'https://archive.org/download/test/a.flac', 'method': 'hosted audio'},
                        'input_audio': {'codec': 'FLAC'}}
            with patch.object(retry, 'ProcessPoolExecutor', ThreadPoolExecutor), patch.object(retry, 'retry_one', succeed):
                retry.retry_pass(base, queue, now=1031, workers=1)
            self.assertEqual(queue['tracks']['a']['status'], 'staged')
            self.assertFalse((root/'manifest.json').exists())
            self.assertEqual(retry.source_counts({'a': succeed({'id': 'a'}, base/'retry-staging', {}, 1)})['youtube'], 0)
            with self.assertRaisesRegex(RuntimeError, 'running'):
                retry.merge_staged(base, queue)

    def test_merge_after_bulk_completion_preserves_existing_entries(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            root = self.make_library(base)
            (root/'progress.json').write_text(json.dumps({'running': False}))
            (root/'manifest.json').write_text(json.dumps({'old': {'file': 'old.m4a'}}))
            staging = base/'retry-staging'
            (staging/'tracks').mkdir(parents=True)
            (staging/'tracks'/'a.m4a').write_bytes(b'new audio')
            (staging/'manifest.json').write_text(json.dumps({'a': {'file': 'tracks/a.m4a', 'track': {'id': 'a'}}}))
            queue = {'tracks': {'a': {'status': 'staged'}}, 'unresolved_log_lines': []}
            self.assertEqual(retry.merge_staged(base, queue), 1)
            self.assertEqual(set(json.loads((root/'manifest.json').read_text())), {'old', 'a'})
            self.assertEqual((root/'tracks'/'a.m4a').read_bytes(), b'new audio')

    def test_youtube_fallback_waits_for_three_lossless_failures_and_reuses_cached_audio(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            root = self.make_library(base)
            (root/'cached.m4a').write_bytes(b'original bestaudio conversion')
            existing = {'file': 'cached.m4a', 'track': {'id': 'a', 'name': 'A: Song'},
                        'source': {'url': 'https://www.youtube.com/watch?v=example', 'codec': 'opus','selection_validation_version':2},
                        'input_audio': {'codec': 'opus'}}
            (root/'manifest.json').write_text(json.dumps({'a': existing}))
            (root/'progress.json').write_text(json.dumps({'running': True}))
            queue = retry.collect_failures(base, upgrade=True)
            entry = queue['tracks']['a']
            entry['attempts'] = [{'status': 'failed', 'lossless_only': True}] * 2
            entry['status'] = 'exhausted'
            with patch.object(retry, 'ProcessPoolExecutor', ThreadPoolExecutor):
                self.assertEqual(retry.retry_pass(base, queue, now=1000, lossless_only=True, youtube_after_lossless=True), 0)
                entry['attempts'].append({'status': 'failed', 'lossless_only': True})
                retry.retry_pass(base, queue, now=1000, lossless_only=True, youtube_after_lossless=True)
            self.assertEqual(entry['status'], 'fallback_staged')
            staged = json.loads((base/'retry-staging'/'manifest.json').read_text())['a']
            self.assertEqual(staged['input_audio']['codec'], 'opus')
            self.assertTrue(staged['fallback']['reused_existing'])
            self.assertTrue(staged['fallback']['input_is_lossy'])
            self.assertEqual((base/'retry-staging'/staged['file']).read_bytes(), b'original bestaudio conversion')
            self.assertEqual((root/'cached.m4a').read_bytes(), b'original bestaudio conversion')

    def test_upgrade_reactivates_old_resolved_compressed_entries_once(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            root = self.make_library(base)
            (root/'a.m4a').write_bytes(b'audio')
            (root/'manifest.json').write_text(json.dumps({'a': {'file': 'a.m4a', 'track': {'id': 'a', 'name': 'A: Song'}, 'input_audio': {'codec': 'opus'}}}))
            queue = {'tracks': {'a': {'track': {'id': 'a', 'name': 'A: Song'}, 'status': 'resolved_by_bulk',
                                      'attempts': [], 'failures': [], 'next_attempt_at': 0}}, 'unresolved_log_lines': []}
            retry.save_queue(base, queue)
            queue = retry.collect_failures(base, upgrade=True)
            self.assertEqual(queue['tracks']['a']['status'], 'queued')
            queue['tracks']['a']['status'] = 'fallback_accepted'
            retry.save_queue(base, queue)
            self.assertEqual(retry.collect_failures(base, upgrade=True)['tracks']['a']['status'], 'fallback_accepted')

    def test_merge_publishes_first_result_while_second_worker_is_still_running(self):
        import time
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);root=self.make_library(base)
            (root/'progress.json').write_text(json.dumps({'running': False}))
            queue={'tracks': {i: {'track': {'id':i,'name':i}, 'status':'queued', 'attempts':[],
                                      'failures':[], 'next_attempt_at':0} for i in ('a','b')}, 'unresolved_log_lines':[]}
            observed=[]
            def prepare(track, staging, overrides, attempt, lossless_only=False):
                if track['id']=='b':
                    deadline=time.monotonic()+2
                    while time.monotonic()<deadline:
                        if 'a' in retry.load(root/'manifest.json',{}):
                            observed.append('a was published before b completed')
                            break
                        time.sleep(.01)
                    if not observed:raise RuntimeError('First track remained stuck in staging')
                path=staging/'tracks'/(track['id']+'.m4a');path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'audio')
                return {'file':str(path.relative_to(staging)),'track':track,'input_audio':{'codec':'FLAC'}}
            with patch.object(retry,'ProcessPoolExecutor',ThreadPoolExecutor),patch.object(retry,'retry_one',prepare):
                retry.retry_pass(base,queue,workers=2,merge=True)
            self.assertTrue(observed)
            self.assertEqual(set(retry.load(root/'manifest.json',{})),{'a','b'})

    def test_old_surround_cached_fallback_is_not_reused(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);root=self.make_library(base);(root/'cached.m4a').write_bytes(b'old surround downmix')
            entry={'file':'cached.m4a','track':{'id':'a','name':'Studio Song'},
                   'source':{'url':'https://www.youtube.com/watch?v=old','title':'Example Artist - Studio Song [5.1 Surround Sound]','selection_validation_version':2},'input_audio':{'codec':'ec-3'}}
            (root/'manifest.json').write_text(json.dumps({'a':entry}))
            staging=base/'retry-staging';staging.mkdir()
            replacement={'file':'new.m4a','track':{'id':'a','name':'Studio Song'},
                         'source':{'url':'https://www.youtube.com/watch?v=new','title':'Studio Song (Official Audio)'},'input_audio':{'codec':'opus'}}
            with patch.object(retry,'retry_one',return_value=replacement):
                result=retry.youtube_fallback({'id':'a','name':'Studio Song','artists':['Example Artist']},base,staging,{},1)
            self.assertFalse(result['fallback']['reused_existing'])
            self.assertEqual(result['source']['url'],'https://www.youtube.com/watch?v=new')
            self.assertEqual((root/'cached.m4a').read_bytes(),b'old surround downmix')


if __name__ == '__main__':
    unittest.main()
