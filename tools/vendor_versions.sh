#!/usr/bin/env bash
# Optional helper: snapshots upstream release tags from versions.json directly
# into versions/<version>/ inside this repository.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

python3 - <<'PY'
import json, shutil, subprocess, tempfile
from pathlib import Path

root = Path.cwd()
cfg = json.loads((root / 'versions.json').read_text(encoding='utf-8'))
upstream_entries = [v for v in cfg['versions'] if v.get('source') == 'upstream']

if not upstream_entries:
    print('No upstream versions configured in versions.json')
    raise SystemExit(0)

by_repo = {}
for item in upstream_entries:
    by_repo.setdefault(item['upstream_repo'], []).append(item)

with tempfile.TemporaryDirectory() as tmp:
    for repo, items in by_repo.items():
        bare = Path(tmp) / (repo.replace('/', '_') + '.git')
        url = 'https://github.com/{}.git'.format(repo)
        print('Fetching tags from {} ...'.format(url))
        subprocess.run(['git', 'clone', '--bare', '--filter=blob:none', url, str(bare)], check=True)
        for item in items:
            ver = item['version']
            ref = item['upstream_ref']
            dest = root / 'versions' / ver
            if dest.exists():
                shutil.rmtree(dest)
            dest.mkdir(parents=True, exist_ok=True)
            print('Exporting {} ({}) -> versions/{}/'.format(repo, ref, ver))
            p1 = subprocess.Popen(['git', '-C', str(bare), 'archive', ref], stdout=subprocess.PIPE)
            p2 = subprocess.Popen(['tar', '-x', '-C', str(dest)], stdin=p1.stdout)
            p1.stdout.close()
            if p2.wait() != 0 or p1.wait() != 0:
                raise SystemExit('failed to export {} {}'.format(repo, ref))
            nested_gh = dest / '.github'
            if nested_gh.exists():
                shutil.rmtree(nested_gh)

print('Done! Commit versions/ and push to main.')
PY
