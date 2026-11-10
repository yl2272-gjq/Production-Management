"""Print installed distribution identities and license locations as JSON."""
import importlib.metadata as metadata
import json
import sys

packages = []
for dist in metadata.distributions():
    licenses = [str(path).replace('\\', '/') for path in (dist.files or [])
                if any(word in str(path).lower() for word in ('license', 'licence', 'copying', 'copyright', 'notice'))]
    classifiers = [value for value in dist.metadata.get_all('Classifier', []) if value.startswith('License ::')]
    packages.append(dict(name=dist.metadata['Name'], version=dist.version,
                         license=dist.metadata.get('License-Expression') or dist.metadata.get('License') or '; '.join(classifiers),
                         license_files=licenses,
                         homepage=dist.metadata.get('Home-page'),
                         project_urls=dist.metadata.get_all('Project-URL', [])))
print(json.dumps(dict(python=sys.version.split()[0], packages=sorted(packages, key=lambda p:p['name'].lower())), indent=2))
