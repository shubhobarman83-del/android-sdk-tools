#!/usr/bin/env python3
"""Resolve GitHub Actions matrices from versions.json.

Supports:
  - Native AOSP tool builds: "all", "none", or comma-separated versions/AOSP tags
    (e.g. "37.0.0,36.0.0,35.0.2,34.0.3,33.0.3").
  - Android ABIs: comma-separated list (default: arm64-v8a,armeabi-v7a).

If a vendored folder exists at versions/<version>/ inside this repository,
the matrix automatically uses it instead of checking out upstream_ref.
"""

import argparse
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ARCH_ALIASES = {
    'aarch64': 'arm64-v8a',
    'arm64': 'arm64-v8a',
    'arm64-v8a': 'arm64-v8a',
    'arm': 'armeabi-v7a',
    'armv7': 'armeabi-v7a',
    'armv7a': 'armeabi-v7a',
    'armeabi-v7a': 'armeabi-v7a',
    'x86_64': 'x86_64',
    'amd64': 'x86_64',
    'x64': 'x86_64',
    'x86': 'x86',
    'i686': 'x86',
    'i386': 'x86',
}


def normalize_arch(raw):
    key = raw.strip().lower()
    if key not in ARCH_ALIASES:
        raise SystemExit('unsupported arch: {!r}'.format(raw))
    return ARCH_ALIASES[key]


def load_registry(path):
    data = json.loads(path.read_text(encoding='utf-8'))
    return data.get('versions', []), data.get('default_arches', ['arm64-v8a', 'armeabi-v7a'])


def resolve_entry(token, by_version, by_tag):
    clean = token.strip()
    if not clean:
        return None
    if not re.fullmatch(r'[0-9A-Za-z._+-]+', clean):
        raise SystemExit('invalid version or AOSP tag: {!r}'.format(clean))

    stripped_v = clean[1:] if clean.startswith('v') and clean[1:2].isdigit() else clean
    if stripped_v in by_version:
        return dict(by_version[stripped_v])
    if clean in by_tag:
        return dict(by_tag[clean])
    if clean.startswith('platform-tools-'):
        ver = clean[len('platform-tools-'):]
        if ver in by_version:
            return dict(by_version[ver])

    version = clean[len('platform-tools-'):] if clean.startswith('platform-tools-') else clean
    return {
        'version': version,
        'aosp_tag': clean,
        'source': 'local',
        'upstream_repo': '',
        'upstream_ref': '',
        'ndk': 'r30',
        'api': 30,
    }


def finalize_entry(entry, repo_root):
    version = entry['version']
    vendored = repo_root / 'versions' / version
    if vendored.is_dir() and (vendored / 'build.py').is_file():
        source = 'local'
        workdir = 'versions/{}'.format(version)
        cache_src = 'versions/{}/src'.format(version)
        upstream_repo = ''
        upstream_ref = ''
    elif entry.get('source', 'local') == 'upstream':
        source = 'upstream'
        workdir = 'build-tree'
        cache_src = 'build-tree/src'
        upstream_repo = entry['upstream_repo']
        upstream_ref = entry['upstream_ref']
    else:
        source = 'local'
        workdir = '.'
        cache_src = 'src'
        upstream_repo = ''
        upstream_ref = ''

    return {
        'version': version,
        'aosp_tag': entry['aosp_tag'],
        'source': source,
        'workdir': workdir,
        'cache_src': cache_src,
        'upstream_repo': upstream_repo,
        'upstream_ref': upstream_ref,
        'ndk': entry.get('ndk', 'r30'),
        'api': int(entry.get('api', 30)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(ROOT / 'versions.json'))
    parser.add_argument('--versions', default='all',
                        help='"all", "none", or comma-separated versions / AOSP tags')
    parser.add_argument('--arches', default='',
                        help='comma-separated ABIs (default from versions.json)')
    parser.add_argument('--github-output', default=os.environ.get('GITHUB_OUTPUT', ''))
    args = parser.parse_args()

    config_path = Path(args.config)
    repo_root = config_path.resolve().parent
    entries, default_arches = load_registry(config_path)

    by_version = {e['version']: e for e in entries}
    by_tag = {e['aosp_tag']: e for e in entries}

    raw_arches = (args.arches or '').strip()
    if raw_arches:
        arches = []
        for token in raw_arches.split(','):
            if token.strip():
                abi = normalize_arch(token)
                if abi not in arches:
                    arches.append(abi)
    else:
        arches = [normalize_arch(a) for a in default_arches]

    raw_versions = (args.versions or 'all').strip()
    selected = []
    seen = set()
    if raw_versions.lower() in ('none', 'skip', 'false'):
        selected = []
    elif raw_versions.lower() == 'all':
        for entry in entries:
            resolved = finalize_entry(entry, repo_root)
            selected.append(resolved)
            seen.add(resolved['version'])
    else:
        for token in raw_versions.split(','):
            entry = resolve_entry(token, by_version, by_tag)
            if entry is None:
                continue
            resolved = finalize_entry(entry, repo_root)
            if resolved['version'] not in seen:
                selected.append(resolved)
                seen.add(resolved['version'])

    build_include = []
    release_include = []
    for item in selected:
        release_include.append({
            'version': item['version'],
            'aosp_tag': item['aosp_tag'],
            'ndk': item['ndk'],
        })
        for arch in arches:
            leg = dict(item)
            leg['arch'] = arch
            build_include.append(leg)

    has_native = 'true' if build_include else 'false'
    build_matrix = {'include': build_include}
    release_matrix = {'include': release_include}

    print('Selected native versions:', ', '.join(
        '{} ({}, NDK {}, {})'.format(i['version'], i['aosp_tag'], i['ndk'], i['source'])
        for i in selected
    ) or '(none)')
    print('Selected arches:', ', '.join(arches))
    print('Total native build jobs:', len(build_include))

    if args.github_output:
        with open(args.github_output, 'a', encoding='utf-8') as out:
            out.write('has_native=' + has_native + '\n')
            out.write('arches_csv=' + ','.join(arches) + '\n')
            out.write('build_matrix=' + json.dumps(build_matrix) + '\n')
            out.write('release_matrix=' + json.dumps(release_matrix) + '\n')
    else:
        print(json.dumps({
            'has_native': has_native,
            'arches_csv': ','.join(arches),
            'build_matrix': build_matrix,
            'release_matrix': release_matrix,
        }, indent=2))


if __name__ == '__main__':
    main()
