import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

try:
    from ipod_library_manager import config
except ImportError:
    config=None


class PortabilityTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(config,'portable configuration must exist')

    def test_default_data_stays_outside_installed_package(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{},clear=True), patch('pathlib.Path.cwd',return_value=Path(d)):
            self.assertEqual(config.data_root(),(Path(d)/'ipod-data').resolve())

    def test_explicit_data_directory_is_used(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(config.data_root(d),Path(d).resolve())

    def test_device_volume_is_not_a_data_directory(self):
        with self.assertRaises(ValueError):
            config.data_root('/Volumes/EXAMPLE_PLAYER/data')


if __name__=='__main__':unittest.main()
