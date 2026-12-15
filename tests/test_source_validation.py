"""Version-guard regressions from concrete rejected-source contexts."""
import unittest
from ipod_library_manager.source_validation import recording_rejection_reasons


class SourceContextTests(unittest.TestCase):
    def test_live_crowd_pov_title_is_not_studio_audio(self):
        track = {'name': 'A Song', 'album': 'An Album'}
        self.assertIn('unrequested live recording or mix', recording_rejection_reasons(
            track, title='Artist - A Song - LIVE Crowd POV Seattle 2024'))

    def test_bass_boosted_spellings_are_rejected(self):
        track = {'name': 'A Song', 'album': 'An Album'}
        for suffix in ['[Bass Boosted]', '(BassBoosted)', '- Bass-Boosted']:
            with self.subTest(suffix=suffix):
                self.assertIn('unrequested bass_boosted recording or mix',
                              recording_rejection_reasons(track, title='Artist - A Song '+suffix))

    def test_explicitly_requested_bass_boost_is_allowed_and_required(self):
        track = {'name': 'A Song (Bass Boosted)', 'album': 'An Album'}
        self.assertEqual(recording_rejection_reasons(track, title='Artist - A Song (BassBoosted)'), [])
        self.assertIn('requested bass_boosted version is not identified',
                      recording_rejection_reasons(track, title='Artist - A Song'))

    def test_natural_live_titles_and_crowd_tour_promotion_remain_allowed(self):
        for name in ['Live Forever', 'Live and Let Die']:
            with self.subTest(name=name):
                self.assertEqual(recording_rejection_reasons(
                    {'name': name, 'album': 'An Album'}, title='Artist - '+name+' (Official Audio)',
                    description='See us live on tour. We love the crowd! Share your crowd POV next year.'), [])

    def test_natural_bass_boosted_song_title_is_not_a_processing_marker(self):
        self.assertEqual(recording_rejection_reasons(
            {'name': 'Bass Boosted', 'album': 'An Album'}, title='Artist - Bass Boosted (Official Audio)'), [])
