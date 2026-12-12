#!/usr/bin/env python3
"""Build a small index.json for one GitHub release."""

import argparse
import hashlib
import json
import re
from pathlib import Path

ABI_OF_STATIC = {
    'aarch64': 'arm64-v8a',
    'arm': 'armeabi-v7a',
    'x86_64': 'x86_64',
    'i686': 'x86',
    'x86': 'x86',
}


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', required=True)
    parser.add_argument('--tag', default='')
    parser.add_argument('--dist', default='dist')
    parser.add_argument('--out', default='dist/index.json')
    parser.add_argument('--repo', required=True)
    args = parser.parse_args()

    dist = Path(args.dist)
    files = []
    for archive in sorted(dist.glob('android-sdk-tools-*.zip')):
        name = archive.name
        match = re.fullmatch(r'android-sdk-tools-static-(aarch64|arm|x86_64|i686|x86)\.zip', name)
        if match:
            abi = ABI_OF_STATIC[match.group(1)]
            kind = 'static'
        else:
            match = re.fullmatch(
                r'android-sdk-tools-jni-(arm64-v8a|armeabi-v7a|x86_64|x86)\.zip', name)
            if not match:
                continue
            abi = match.group(1)
            kind = 'jni'
        files.append({
            'name': name,
            'abi': abi,
            'kind': kind,
            'size': archive.stat().st_size,
            'sha256': sha256(archive),
            'url': 'https://github.com/{}/releases/download/{}/{}'.format(
                args.repo, args.version, name),
        })
    if not files:
        raise SystemExit('no release archives for {}'.format(args.version))
    index = {
        'schema': 1,
        'kind': 'native-tools',
        'version': args.version,
        'repository': args.repo,
        'files': files,
    }
    if args.tag:
        index['aosp_tag'] = args.tag
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(index, indent=2) + '\n', encoding='utf-8')
    print(output)
    print(json.dumps(index, indent=2))


if __name__ == '__main__':
    main()
