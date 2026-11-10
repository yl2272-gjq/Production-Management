import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('builder', ROOT / 'tools/build_public_release.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class BuildSelectionTests(unittest.TestCase):
    def test_versioned_archive_name_is_preserved(self):
        self.assertTrue(hasattr(builder, 'archive_path'), 'Version-safe archive naming is missing')
        self.assertEqual(builder.archive_path(Path('Production-Management-v0.1.0-rc2-Windows-x64')).name,
                         'Production-Management-v0.1.0-rc2-Windows-x64.zip')

    def test_runtime_data_and_local_secrets_are_excluded(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fixtures = ['README.md', '.gitignore', 'CardParser/run.py', 'CardParser/data/real.db',
                        '.env', 'CardParser/.env', 'CardParser/backup/private.xlsx',
                        'CardParser/backend/settings.local.json', 'CardParser/backend/server.py',
                        'instance/config/CardParser.json', 'tools/helper.py']
            for name in fixtures:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('fixture')
            self.assertTrue(hasattr(builder, 'source_files'), 'Explicit source selection is missing')
            selected = {relative.as_posix() for _, relative in builder.source_files(root)}
            self.assertEqual(selected, {'README.md', '.gitignore', 'CardParser/run.py',
                                        'CardParser/backend/server.py', 'tools/helper.py'})


if __name__ == '__main__':
    unittest.main()
