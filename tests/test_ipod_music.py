import tempfile
import unittest
from pathlib import Path

try:
    from ipod_library_manager import ipod_music as music
except ImportError:
    music = None


class MusicTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(music, 'ipod_music script must exist')

    def test_stock_profile_preserves_supported_rate(self):
        self.assertEqual(music.target_rate(44100), 44100)
        self.assertEqual(music.target_rate(48000), 48000)
        self.assertEqual(music.target_rate(96000), 48000)

    def test_rejects_bad_versions_and_duration(self):
        track = {'name': 'Delilah', 'artists': ['Fred again'], 'duration': 252}
        good = {'title': 'Fred again - Delilah (official audio)', 'duration': 252,
                'channel': 'Fred again', 'channel_is_verified': True}
        self.assertGreater(music.match_score(track, good), 70)
        self.assertEqual(music.match_score(track, dict(good, title='Fred again - Delilah live')), 0)
        self.assertEqual(music.match_score(track, dict(good, duration=500)), 0)
        self.assertEqual(music.match_score(track, dict(good, title='Someone Else - Other song')), 0)

    def test_rejects_subset_artist_and_missing_live_version(self):
        track = {'name': 'All Out of Love', 'artists': ['Air Example'], 'duration': 200}
        entry = {'title': 'Air Example Supply Example - All Out of Love', 'channel': 'Air Example Supply Example', 'duration': 200}
        self.assertEqual(music.match_score(track, entry), 0)

    def test_rejects_selected_playthrough_and_surround_regressions(self):
        track={'name':'Instrumental Song','artists':['Example Band'],'album':'Debut Album','duration':230}
        entry={'title':'Example Band | Instrumental Song (Guitar Playthrough)','channel':'Example Band','duration':230}
        self.assertEqual(music.match_score(track,entry),0)
        track={'name':'Studio Song','artists':['Example Artist'],'album':'New Album','duration':240}
        entry={'title':'Example Artist - Studio Song [5.1 Surround Sound]','channel':'Example Artist','duration':240,'audio_channels':6}
        self.assertEqual(music.match_score(track,entry),0)

    def test_live_forever_title_is_not_permission_for_live_performance(self):
        track={'name':'Live Forever','artists':['Example Band'],'album':'Debut Album','duration':276}
        base={'title':'Example Band - Live Forever (Official Audio)','channel':'Example Band','duration':276}
        self.assertGreater(music.match_score(track,base),85)
        self.assertEqual(music.match_score(track,dict(base,title='Example Band - Live Forever (Live at Wembley)')),0)

    def test_rejects_official_artist_pokeversion_and_soundfont_arrangements(self):
        track={'name':'Instrumental Song','artists':['Example Band'],'album':'Debut Album','duration':292}
        base={'channel':'Example Band','channel_is_verified':True,'duration':292}
        for title in ['Example Band | Instrumental Song (PokeVersion)','Example Band - Instrumental Song (8-bit)','Example Band - Instrumental Song (Chiptune Arrangement)']:
            self.assertEqual(music.match_score(track,dict(base,title=title)),0,title)
        self.assertEqual(music.match_score(track,dict(base,title='Instrumental Song',description='Pokelyphia, made with Pokemon soundfonts.')),0)

    def test_rejects_recorded_live_description_but_not_tour_promotion(self):
        track={'name':'Example Song','artists':['Example Circle'],'album':'Second Album','duration':293}
        base={'title':'Example Song','channel':'Example Circle - Topic','duration':293}
        self.assertEqual(music.match_score(track,dict(base,description='Recorded live at Red Rocks in 2011.')),0)
        self.assertGreater(music.match_score(track,dict(base,description='Official album audio. See us live on tour next year!')),85)

    def test_actual_cd_edition_is_not_tagged_as_requested_remaster(self):
        track={'name':'Instrumental Track - Remastered 2011','album':'Example Pictures (2011 Remaster)'}
        evidence={'requires_edition_review':True,'source_title':'Instrumental Track','source_album':'Example Pictures'}
        result=music.metadata_for_source(track,evidence)
        self.assertEqual(result,{'name':'Instrumental Track','album':'Example Pictures'})
        self.assertEqual(track['album'],'Example Pictures (2011 Remaster)')

    def test_unidentified_video_master_does_not_inherit_requested_remaster_label(self):
        track={'name':'Take The Example Home - Remastered 2026','album':'Example Breakfast (Remastered 2026)'}
        evidence=music.youtube_edition_evidence(track,{'title':'Example Group - Take The Example Home'})
        self.assertTrue(evidence['requires_edition_review'])
        actual=music.metadata_for_source(track,evidence)
        self.assertEqual(actual['name'],'Take The Example Home')
        self.assertEqual(actual['album'],'Example Breakfast')
        self.assertFalse(evidence['exact_master_authenticated'])

    def test_topic_album_audio_is_preferred_without_weakening_artist_checks(self):
        track={'name':'Example Song','artists':['Example Circle'],'album':'Second Album','duration':293}
        video={'title':'Example Circle - Example Song (Official Music Video)','channel':'Example Circle','duration':293}
        topic={'title':'Example Song','channel':'Example Circle - Topic','duration':293,'description':'Provided to YouTube by Universal Music Group'}
        self.assertGreater(music.match_score(track,topic),music.match_score(track,video))
        self.assertEqual(music.match_score(track,dict(topic,channel='Some Other Artist - Topic')),0)

    def test_explicit_surround_video_is_rejected_before_media_download(self):
        from unittest.mock import patch
        downloaded=[]
        class FakeYoutube:
            def __init__(self,*args,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def extract_info(self,url,download):
                self_test.assertFalse(download)
                return {'title':'Example Artist - Studio Song [5.1 Surround Sound]',
                        'channel':'Example Artist','audio_channels':6,'duration':240}
            def process_info(self,info):downloaded.append(info)
        self_test=self
        track={'id':'test','name':'Studio Song','artists':['Example Artist'],'album':'New Album','duration':240}
        with tempfile.TemporaryDirectory() as d, patch('yt_dlp.YoutubeDL',FakeYoutube):
            with self.assertRaisesRegex(ValueError,'Rejected recording'):
                music.get_source(track,Path(d),{'test':'https://www.youtube.com/watch?v=example'})
        self.assertEqual(downloaded,[])
        track = {'name': 'Hotel Example (Live)', 'artists': ['Another Band'], 'duration': 200}
        entry = {'title': 'Another Band - Hotel Example', 'channel': 'Another Band', 'duration': 200}
        self.assertEqual(music.match_score(track, entry), 0)

    def test_unavailable_spotify_entry_is_recordable(self):
        self.assertIsNone(music.playlist_track({'itemV2': {'data': {'__typename': 'NotFound'}}}))

    def test_output_never_on_device(self):
        with self.assertRaises(ValueError):
            music.safe_output(Path('/Volumes/A B C/imports'))
        self.assertNotIn('/', music.safe_name('../../a/b\n#song'))

    def test_lossless_pass_never_uses_explicit_youtube_source(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, 'YouTube fallback is disabled'):
                music.get_source({'id': 'test'}, Path(folder), {'test': 'https://www.youtube.com/watch?v=test'}, True)

    def test_playlist_keeps_duplicates_and_order(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            paths = [root/'B.m4a', root/'A.m4a', root/'B.m4a']
            music.write_playlist(root/'mix.m3u8', paths)
            self.assertEqual((root/'mix.m3u8').read_text().splitlines()[1:],
                             ['B.m4a', 'A.m4a', 'B.m4a'])

    def test_archive_flac_match_rejects_wrong_album(self):
        track = {'name': 'A Song', 'artists': ['Artist'], 'album': 'Studio Album', 'duration': 200}
        item = {'metadata': {'title': 'Studio Album', 'creator': 'Artist'},
                'files': [{'name': '01 - A Song.flac', 'format': 'Flac', 'title': 'A Song'}]}
        self.assertEqual(music.archive_candidate(track, item), '01 - A Song.flac')
        item['metadata']['title'] = 'Live in Concert'
        self.assertIsNone(music.archive_candidate(track, item))

    def test_parallel_downloads_keep_successes_and_limit_new_attempts(self):
        import json
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root/'existing.m4a').write_bytes(b'existing')
            manifest = {'old': {'file': 'existing.m4a'}}
            tracks = [{'id': i, 'name': i} for i in ['old', 'a', 'bad', 'b', 'a', 'c']]
            catalogs = [{'id': 'list', 'name': 'Mix', 'tracks': tracks}]
            def prepare(track, root, sources):
                if track['id'] == 'bad':
                    raise ValueError('Source unavailable')
                path = root/(track['id'] + '.m4a')
                path.write_bytes(b'audio')
                return {'file': path.name, 'track': track}
            errors = []
            with patch.object(music, 'ProcessPoolExecutor', ThreadPoolExecutor), patch.object(music, 'prepare_track', prepare):
                music.download_parallel(catalogs, root, {}, manifest, errors, workers=2, limit=3)
            saved = json.loads((root/'manifest.json').read_text())
            self.assertEqual(set(saved), {'old', 'a', 'b'})
            self.assertEqual(len(errors), 1)
            progress = json.loads((root/'progress.json').read_text())
            self.assertEqual(progress['attempted'], 3)
            self.assertEqual(progress['failed'], 1)
            self.assertFalse(progress['running'])
            self.assertEqual(progress['completed'], 3)
            self.assertEqual((root/'playlists'/'Library - Mix - list.m3u8').read_text().splitlines()[1:],
                             ['../existing.m4a', '../a.m4a', '../b.m4a', '../a.m4a'])
            (root/'a.m4a').unlink()
            (root/'b.m4a').unlink()
            manifest = {'old': {'file': 'existing.m4a'}}
            with patch.object(music, 'ProcessPoolExecutor', ThreadPoolExecutor), patch.object(music, 'prepare_track', prepare):
                music.download_parallel(catalogs, root, {}, manifest, [], workers=2, limit=1)
            self.assertEqual(set(manifest), {'old', 'a'})

    def test_initial_download_failure_preserves_unpicklable_provider_context(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from yt_dlp.utils import DownloadError
        import sys
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            catalog = [{'id': 'list', 'name': 'Mix', 'tracks': [{'id': 'a', 'name': 'Song'}]}]
            def fail(*args):
                try:
                    raise ValueError('initial provider context')
                except ValueError:
                    raise DownloadError('initial extraction failed', exc_info=sys.exc_info())
            errors = []
            with patch.object(music, 'ProcessPoolExecutor', ThreadPoolExecutor), patch.object(music, 'prepare_track', fail):
                music.download_parallel(catalog, root, {}, {}, errors, workers=1)
            self.assertEqual(len(errors), 1)
            self.assertIn('DownloadError: initial extraction failed', errors[0]['error'])
            self.assertIn('initial provider context', errors[0]['error'])

    def test_conversion_and_art(self):
        import subprocess
        import imageio_ffmpeg
        from PIL import Image
        from mutagen.mp4 import MP4
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            src, dst, art = root/'input.flac', root/'song.m4a', root/'cover.jpg'
            subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                            'sine=frequency=1000:sample_rate=48000:duration=1',
                            '-c:a', 'flac', str(src)], check=True)
            Image.new('RGB', (600, 600), 'red').save(art)
            track = {'id': 'test', 'name': 'Test title', 'artists': ['Test artist'],
                     'album': 'Test album', 'album_artist': 'Test artist',
                     'date': '2020-01-01', 'track_number': 2, 'disc_number': 1,
                     'spotify_url': 'https://open.spotify.com/track/test'}
            music.convert(src, dst, track, art.read_bytes(), ffmpeg)
            result = MP4(dst)
            self.assertEqual(result.info.codec, 'alac')
            self.assertEqual(result.info.bits_per_sample, 16)
            self.assertEqual(result.info.sample_rate, 48000)
            self.assertEqual(result['\xa9nam'], ['Test title'])
            self.assertEqual(result['trkn'][0][0], 2)
            self.assertTrue(result['covr'][0].startswith(b'\xff\xd8'))
            with self.assertRaises(FileExistsError):
                music.convert(src, dst, track, art.read_bytes(), ffmpeg)
            with self.assertRaisesRegex(ValueError, 'duration'):
                music.convert(src, root/'wrong-duration.m4a', dict(track, duration=200), art.read_bytes(), ffmpeg)


if __name__ == '__main__':
    unittest.main()
