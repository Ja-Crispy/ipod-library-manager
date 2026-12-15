import json
from pathlib import Path
import tempfile
import unittest

from ipod_library_manager import progress_server as server


class ProgressTests(unittest.TestCase):
    def test_missing_data_directory_has_an_empty_readable_status(self):
        with tempfile.TemporaryDirectory() as d:
            missing=Path(d)/'new-collection'
            result=server.status(missing)
            self.assertEqual(result['completed'],0)
            self.assertGreater(result['mac_free_bytes'],0)
            self.assertFalse(missing.exists())

    def test_followup_request_state_changes_without_exposing_proof_path(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);diag=base/'diagnostics';diag.mkdir()
            (diag/'new-track-song.json').write_text(json.dumps({'id':'song','name':'A song','artists':[{'name':'An artist'}]}))
            request=diag/'new-track-requests.json'
            request.write_text(json.dumps({'tracks':{'song':{'state':'source_search_pending','prepared':False}}}))
            first=server.future_work(base)['new_requests'][0]
            self.assertEqual(first['state'],'source_search_pending')
            self.assertFalse(first['prepared'])
            request.write_text(json.dumps({'tracks':{'song':{'state':'ready_on_mac','prepared':True,'profile':'AAC-LC 320 kbps','duration_note':'No trimming applied.','proof':'private/local/proof.json'}}}))
            second=server.future_work(base)['new_requests'][0]
            self.assertEqual(second['state'],'ready_on_mac')
            self.assertTrue(second['prepared'])
            self.assertEqual(second['profile'],'AAC-LC 320 kbps')
            self.assertEqual(second['duration_note'],'No trimming applied.')
            self.assertTrue(second['has_preparation_proof'])
            self.assertNotIn('private/local',json.dumps(second))

    def test_all_requests_include_unresolved_without_invented_counts(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);(base/'playlists.txt').write_text('https://open.spotify.com/playlist/known\nhttps://open.spotify.com/playlist/private\n')
            (base/'playlist-labels.json').write_text(json.dumps({'private':'Private Example'}))
            rows=server.requested_collections(base,[{'id':'known','name':'Rock','tracks':[{'id':'a'},{'id':'b'}]}],{'a'},{'a':'canon'},{'canon'})
            self.assertEqual(len(rows),2)
            self.assertEqual(rows[0]['selected_entries'],1)
            self.assertIsNone(rows[0]['device_verified_entries'])
            self.assertEqual(rows[1]['name'],'Private Example')
            self.assertFalse(rows[1]['resolved'])
            self.assertIsNone(rows[1]['source_tracks'])
            self.assertIsNone(rows[1]['selected_entries'])

    def test_copying_never_becomes_device_verified_at_full_estimated_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            result=server.transfer_view(Path(d),{'state':'copying','playlist':'test','playlist_rows':3,'playlist_bytes':100,'copied_bytes_estimate':100,'updated_at':0})
            self.assertEqual(result['percent'],100)
            self.assertFalse(result['verified'])
            self.assertTrue(result['stale'])
            self.assertIsNone(result['eta_seconds'])

    def test_future_replacement_version_is_not_marked_active(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);p=base/'diagnostics/current-song-replacements/status.json';p.parent.mkdir(parents=True)
            p.write_text(json.dumps({'tracks':{'a':{'name':'Song','state':'future_candidate_ready'}}}))
            result=server.future_work(base,{'a'})
            self.assertEqual(result['candidate_files_ready'],1)
            self.assertTrue(result['items'][0]['recording_already_selected'])
            self.assertFalse(result['items'][0]['candidate_in_active_transfer'])

    def test_terminal_fallback_queue_is_not_displayed_as_running(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);(base/'retry-queue.json').write_text(json.dumps({'tracks':{'a':{'status':'fallback_accepted'},'b':{'status':'fallback_exhausted'}}}))
            result=server.retry_status(base)
            self.assertEqual(result['state'],'complete')
            self.assertEqual(result['failed'],1)

    def test_empty_folder_is_readable(self):
        with tempfile.TemporaryDirectory() as d:
            result = server.status(Path(d))
            self.assertEqual(result['completed'], 0)
            self.assertEqual(result['total'], 0)

    def test_counts_unique_tracks_and_existing_outputs(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            library = base/'library'
            (library/'catalog').mkdir(parents=True)
            (library/'catalog'/'a.json').write_text(json.dumps({'name':'Mix','tracks':[{'id':'one'},{'id':'one'},{'id':'two'}]}))
            (library/'song.m4a').write_bytes(b'1234')
            (library/'manifest.json').write_text(json.dumps({'one':{'file':'song.m4a','track':{'name':'Song','artists':['Artist']}},'two':{'file':'missing.m4a'}}))
            result = server.status(base)
            self.assertEqual((result['total'],result['completed'],result['bytes']), (2,1,4))
            self.assertEqual(result['playlists'][0]['completed'],2)

    def test_malformed_json_does_not_break_progress(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base/'library').mkdir()
            (base/'library'/'manifest.json').write_text('{')
            self.assertEqual(server.status(base)['completed'],0)

    def test_counts_actual_sources_and_input_codecs(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            library = base/'library'
            library.mkdir()
            manifest = {}
            for key, url, codec in [('yt','https://www.youtube.com/watch?v=x','opus'),
                                    ('archive','https://archive.org/download/a/song.flac','FLAC'),
                                    ('local','/some/local/song.m4a','alac')]:
                (library/(key+'.m4a')).write_bytes(b'audio')
                manifest[key] = {'file':key+'.m4a','source':{'url':url},
                                 'input_audio':{'codec':codec}}
            (library/'manifest.json').write_text(json.dumps(manifest))
            result = server.status(base)
            self.assertEqual(result['source_counts'], {'youtube':1,'archive':1,'other_host':0,'local':1,'unknown':0})
            self.assertEqual(result['lossless_input_count'],2)

    def test_pause_marker_clears_stale_active_downloads(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            library = base/'library'
            library.mkdir()
            (library/'progress.json').write_text(json.dumps({'running':True,'active':['old download']}))
            (library/'progress.paused.json').write_text(json.dumps({'paused':True,'pause_reason':'Checking lossless sources'}))
            worker = server.status(base)['worker']
            self.assertTrue(worker['paused'])
            self.assertFalse(worker['running'])
            self.assertEqual(worker['active'],[])

    def test_lossless_job_uses_lossless_log(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base/'library').mkdir()
            (base/'library'/'progress.json').write_text(json.dumps({'lossless_only':True}))
            (base/'download.log').write_text('Old YouTube activity\n')
            (base/'lossless-download.log').write_text('Searching verified FLAC sources\n')
            self.assertEqual(server.status(base)['activity'],'Searching verified FLAC sources')


if __name__ == '__main__':
    unittest.main()
