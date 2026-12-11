#!/usr/bin/env python3
"""Merge native SDK tool releases, repacked build-tools (28..latest), and slim
SDK platforms (android-21..latest) into one master catalog/versions.json.

Mobile Android Studio fetches ONE URL:
    https://github.com/<owner>/<repo>/releases/download/catalog/versions.json
and discovers every available native tool version, build-tools version, and
platform android.jar with sizes, SHA-256 checksums, and direct download URLs.
"""

import argparse
import json
from pathlib import Path


def version_sort_key(ver):
    parts = []
    for chunk in str(ver).split('.'):
        try:
            parts.append((0, int(chunk)))
        except ValueError:
            parts.append((1, chunk))
    return parts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs-dir', required=True,
                        help='directory containing native index-*.json, build-tools-summary.json, platforms-summary.json')
    parser.add_argument('--existing', default='',
                        help='optional existing versions.json to merge with')
    parser.add_argument('--repo', required=True, help='owner/repository')
    parser.add_argument('--out', default='catalog/versions.json')
    args = parser.parse_args()

    native_by_ver = {}
    bt_by_ver = {}
    plat_by_api = {}

    if args.existing:
        existing_path = Path(args.existing)
        if existing_path.is_file():
            try:
                old = json.loads(existing_path.read_text(encoding='utf-8'))
                for item in old.get('releases', []):
                    if item.get('version'):
                        native_by_ver[item['version']] = item
                for item in old.get('build_tools', []):
                    if item.get('version'):
                        bt_by_ver[item['version']] = item
                for item in old.get('platforms', []):
                    if item.get('api') is not None:
                        plat_by_api[str(item['api'])] = item
            except (json.JSONDecodeError, OSError):
                pass

    inputs_dir = Path(args.inputs_dir)
    if inputs_dir.is_dir():
        for path in sorted(inputs_dir.rglob('*.json')):
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (json.JSONDecodeError, OSError):
                continue

            kind = data.get('kind', '')
            if kind == 'build-tools-summary' and 'build_tools' in data:
                for item in data['build_tools']:
                    if item.get('version'):
                        bt_by_ver[item['version']] = item
            elif kind == 'platforms' and 'platforms' in data:
                for item in data['platforms']:
                    if item.get('api') is not None:
                        plat_by_api[str(item['api'])] = item
            elif data.get('version') and 'files' in data and kind in ('', 'native-tools'):
                ver = data['version']
                native_by_ver[ver] = {
                    'version': ver,
                    'aosp_tag': data.get('aosp_tag', ''),
                    'index_url': 'https://github.com/{}/releases/download/{}/index.json'.format(
                        args.repo, ver),
                    'files': data['files'],
                }

    if not native_by_ver and not bt_by_ver and not plat_by_api:
        raise SystemExit('no release metadata found to build catalog')

    releases = [native_by_ver[v] for v in sorted(native_by_ver, key=version_sort_key, reverse=True)]
    build_tools = [bt_by_ver[v] for v in sorted(bt_by_ver, key=version_sort_key, reverse=True)]
    platforms = [plat_by_api[a] for a in sorted(plat_by_api, key=version_sort_key, reverse=True)]

    catalog = {
        'schema': 2,
        'repository': args.repo,
        'latest': releases[0]['version'] if releases else '',
        'latest_build_tools': build_tools[0]['version'] if build_tools else '',
        'latest_platform_api': platforms[0]['api'] if platforms else None,
        'releases': releases,
        'build_tools': build_tools,
        'platforms': platforms,
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')
    print('Wrote {}: {} native release(s), {} build-tools, {} platform(s)'.format(
        out, len(releases), len(build_tools), len(platforms)))


if __name__ == '__main__':
    main()
