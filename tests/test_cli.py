from importlib import resources
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest


class CliTests(unittest.TestCase):
    def test_all_command_help_is_offline_and_does_not_create_data(self):
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            env={**os.environ,'PYTHONPATH':str(root)}
            env.pop('IPOD_LIBRARY_DATA',None)
            for command in ('resolve','download','retry','plan','profile','audit','track'):
                result=subprocess.run([sys.executable,'-m','ipod_library_manager',command,'--help'],
                                      cwd=directory,env=env,capture_output=True,text=True,timeout=20)
                self.assertEqual(result.returncode,0,command+': '+result.stderr)
                self.assertIn('usage:',result.stdout)
            self.assertFalse((Path(directory)/'ipod-data').exists())

    def test_tracker_asset_is_part_of_the_distribution(self):
        self.assertTrue(resources.files('ipod_library_manager').joinpath('progress.html').is_file())

if __name__=='__main__':unittest.main()
