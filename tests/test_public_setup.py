import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / 'setup_public.py').exists(), 'Public setup adapter is missing')
        spec = importlib.util.spec_from_file_location('public_setup', ROOT / 'setup_public.py')
        self.setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.setup)
        self.temp = tempfile.TemporaryDirectory(prefix='Production Management ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_new_instance_is_isolated_and_has_unique_identities(self):
        configs = self.setup.initialize(self.root)
        ids = []
        for name, path in configs.items():
            cfg = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(cfg['host'], '127.0.0.1')
            self.assertEqual(cfg['env'], 'development')
            self.assertEqual(cfg['isolation_root'], str(self.root / 'instance'))
            self.assertTrue(Path(cfg['data_dir']).is_relative_to(self.root / 'instance'))
            self.assertFalse(list(Path(cfg['data_dir']).glob('*.db')))
            ids.append(cfg['publisher_instance_id'])
        self.assertEqual(len(configs), 4)
        self.assertEqual(len(set(ids)), 4)

    def test_repeat_preserves_configuration_and_business_files(self):
        configs = self.setup.initialize(self.root)
        before = {name: path.read_bytes() for name, path in configs.items()}
        sentinel = self.root / 'instance' / 'CardParser' / 'data' / 'keep.txt'
        sentinel.write_text('existing business data')
        self.setup.initialize(self.root)
        self.assertEqual(before, {name: path.read_bytes() for name, path in configs.items()})
        self.assertEqual(sentinel.read_text(), 'existing business data')

    def test_partial_existing_instance_is_not_overwritten(self):
        instance = self.root / 'instance'
        instance.mkdir()
        sentinel = instance / 'keep.txt'
        sentinel.write_text('do not overwrite')
        with self.assertRaises(ValueError):
            self.setup.initialize(self.root)
        self.assertEqual(sentinel.read_text(), 'do not overwrite')

    def test_relocated_instance_is_rejected_without_modification(self):
        configs = self.setup.initialize(self.root)
        moved = self.root / 'relocated'
        moved.mkdir()
        (self.root / 'instance').rename(moved / 'instance')
        before = (moved / 'instance' / 'config' / 'CardParser.json').read_bytes()
        with self.assertRaises(ValueError):
            self.setup.initialize(moved)
        self.assertEqual(before, (moved / 'instance' / 'config' / 'CardParser.json').read_bytes())

    def test_missing_config_does_not_regenerate_identity(self):
        configs = self.setup.initialize(self.root)
        old = configs['CardParser'].read_bytes()
        configs['Dashboard'].unlink()
        with self.assertRaises(ValueError):
            self.setup.initialize(self.root)
        self.assertEqual(old, configs['CardParser'].read_bytes())


if __name__ == '__main__':
    unittest.main()
