"""Record text-source hashes independently of Windows/Git CRLF conversion."""
import hashlib
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_public_release import source_files

root = Path(__file__).resolve().parents[1]
records = []
for path, relative in source_files(root):
    if relative.as_posix() == 'source-manifest.json':
        continue
    content = path.read_bytes().replace(b'\r\n', b'\n')
    records.append(dict(path=relative.as_posix(), bytes_lf=len(content),
                        sha256_lf=hashlib.sha256(content).hexdigest()))
(root / 'source-manifest.json').write_text(json.dumps(sorted(records, key=lambda x:x['path']), indent=2) + '\n', encoding='utf-8')
print('Source hashes (CRLF normalized to LF):', len(records))
