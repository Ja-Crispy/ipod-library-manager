from pathlib import Path
import tempfile
import json
import unittest
from unittest.mock import patch

try:
    from ipod_library_manager import planning
except ImportError:
    planning=None


class PlanningTests(unittest.TestCase):
    def test_plan_is_bound_to_its_manifest_and_uses_explicit_genres(self):
        self.assertIsNotNone(planning,'portable planner must exist')
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);(base/'library').mkdir()
            rows={'A'*22:{'file':'one.m4a','track':{'name':'One','artists':['Example Artist']},'input_audio':{'codec':'flac'},'source':{'selection_validation_version':2,'title':'Example Artist - One'}},
                  'B'*22:{'file':'two.m4a','track':{'name':'Two','artists':['Another Artist']},'input_audio':{'codec':'opus'},'source':{'selection_validation_version':2,'title':'Another Artist - Two'}}}
            (base/'library/manifest.json').write_text(json.dumps(rows))
            def tags(path):
                return {'\xa9gen':['Progressive Rock'] if path.name=='one.m4a' else ['R&B/Soul']}
            with patch.object(planning,'MP4',side_effect=tags):
                result=planning.build_plan(base)
            self.assertEqual(result['entries']['A'*22]['profile'],'alac')
            self.assertEqual(result['entries']['B'*22]['profile'],'aac')
            qc=json.loads((base/'diagnostics/source-quality-plan.json').read_text())
            self.assertEqual(qc['manifest_sha256'],result['manifest_sha256'])
            self.assertFalse(qc['entries']['A'*22]['studio_master_authenticated'])

if __name__=='__main__':unittest.main()
