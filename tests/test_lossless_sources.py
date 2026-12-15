import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from ipod_library_manager import lossless_sources as sources


class SourceTests(unittest.TestCase):
    def test_unicode_search_query_contains_literal_unicode(self):
        queries = []
        class Response:
            def raise_for_status(self):
                pass
            def json(self):
                return {'response': {'docs': []}}
        def get(url, params, timeout):
            queries.append(params['q'])
            return Response()
        with tempfile.TemporaryDirectory() as d, patch.object(sources.requests, 'get', side_effect=get):
            self.assertEqual(sources.search_ids('Música ✝', 'Æther', d), [])
        self.assertIn('Música', queries[0])
        self.assertIn('æther', queries[0])
        self.assertNotIn('\\u', queries[0])

    def test_file_tags_override_decorated_item_title(self):
        track = {'name':'Open Example', 'artists':['Studio Band'], 'album':'Studio Album', 'duration':226.76}
        item = {'metadata':{'creator':'Studio Band','title':'Studio Band - Studio Album (2005) [FLAC]'},
                'files':[{'name':'07. Open Example.flac','title':'Open Example','creator':'Studio Band',
                          'album':'Studio Album','length':'226.76','format':'Flac','source':'original'}]}
        self.assertEqual(sources.match_files(track,item)[0]['name'],'07. Open Example.flac')
        item['files'][0]['creator']='Studio Band Tribute'
        self.assertEqual(sources.match_files(track,item),[])

    def test_rejects_changed_version_and_duration(self):
        track = {'name':'Hotel Example','artists':['Another Band'],'album':'Hotel Example','duration':200}
        item={'metadata':{},'files':[{'name':'song.flac','title':'Hotel Example (Live)',
              'creator':'Another Band','album':'Hotel Example','length':'200','format':'Flac'}]}
        self.assertEqual(sources.match_files(track,item),[])
        item['files'][0]['title']='Hotel Example'
        item['files'][0]['length']='250'
        self.assertEqual(sources.match_files(track,item),[])

    def test_allows_album_mastering_label_not_live_album(self):
        self.assertEqual(sources.album_key('The Example Album (Japan Black Triangle Reissue)'),
                         sources.album_key('The Example Album'))
        self.assertNotEqual(sources.album_key('Studio Album Live'),sources.album_key('Studio Album'))

    def test_rejects_vinyl_and_hybrid_source_regressions(self):
        track={'name':'Opening Song','artists':['Example Group'],'album':'Classic Album (Remastered)','duration':335}
        item={'metadata':{'title':'Example Group - Classic Album (1974) [Vinyl Rip, 24-96, FLAC]',
                          'creator':'Example Group','description':'Manual de-clicking and peak normalization.'},
              'files':[{'name':'01 Opening Song.flac','title':'Opening Song','creator':'Example Group','album':'Classic Album','length':'335'}]}
        self.assertEqual(sources.match_files(track,item),[])
        track={'name':'Sample Song','artists':['Another Artist'],'album':'EXAMPLE ALBUM','duration':256}
        item={'metadata':{'title':'EXAMPLE ALBUM','creator':'Another Artist',
                          'description':'Vinyl rip with speed and pitch restoration. Missing sections restored using YouTube rippers.'},
              'files':[{'name':'04 Darling.flac','title':'Sample Song','creator':'Another Artist','album':'EXAMPLE ALBUM','length':'256'}]}
        self.assertEqual(sources.match_files(track,item),[])

    def test_live_remastered_album_is_not_normalized_to_studio_album(self):
        self.assertNotEqual(sources.album_key('Studio Album (Live Remastered)'),sources.album_key('Studio Album'))

    def test_rejects_concert_item_even_when_file_album_claims_studio(self):
        track={'name':'Example Song','artists':['Example Circle'],'album':'Second Album','duration':293}
        item={'metadata':{'title':'Example Circle Live at Red Rocks','creator':'Example Circle','description':'Audience recording; taped from the crowd.'},
              'files':[{'name':'track.flac','title':'Example Song','creator':'Example Circle','album':'Second Album','length':'293'}]}
        self.assertEqual(sources.match_files(track,item),[])

    def test_explicit_archive_url_cannot_bypass_vinyl_guard(self):
        from unittest.mock import patch
        track={'name':'Opening Song','artists':['Example Group'],'album':'Classic Album','duration':335}
        item={'metadata':{'title':'Classic Album (Vinyl Rip)'},'files':[{'name':'Opening Song.flac'}]}
        with patch.object(sources,'metadata',return_value=item):
            with self.assertRaisesRegex(ValueError,'vinyl'):
                sources.source_evidence(track,'https://archive.org/download/item/Opening Song.flac')

    def test_vinyl_test_pressing_is_rejected_even_without_the_word_rip(self):
        track={'name':'Sample Song','artists':['Another Artist'],'album':'EXAMPLE ALBUM','duration':256}
        item={'metadata':{'title':'Example Album vinyl test pressing','description':'Example Album vinyl test pressing in 24 bit flac'},
              'files':[{'name':'test pressing/04 Darling.flac','title':'Sample Song','creator':'Another Artist','album':'EXAMPLE ALBUM','length':'256'}]}
        self.assertEqual(sources.match_files(track,item),[])


if __name__=='__main__':
    unittest.main()
