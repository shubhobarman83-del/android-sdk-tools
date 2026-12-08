#!/usr/bin/env python3
"""Package stripped static SDK executables as Android jniLibs-ready .so files.

The resulting zip is intentionally small and predictable:

    manifest.json
    jniLibs/<abi>/libaapt2.so
    jniLibs/<abi>/libzipalign.so
    jniLibs/<abi>/libaidl.so
    jniLibs/<abi>/libadb.so

manifest.json carries the tag, ABI and SHA-256 checksums so an Android IDE can
download and verify the archive without unpacking it first.
"""

import argparse
import hashlib
import json
import shutil
import sys
import zipfile
from pathlib import Path

CANONICAL = {
    'arm64-v8a': 'aarch64',
    'armeabi-v7a': 'arm',
}

TOOLS = {
    'libaapt2.so': 'bin/build-tools/aapt2',
    'libzipalign.so': 'bin/build-tools/zipalign',
    'libaidl.so': 'bin/build-tools/aidl',
    'libadb.so': 'bin/platform-tools/adb',
}


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def add_file(archive, source, name):
    info = zipfile.ZipInfo(name)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100755 << 16
    with source.open('rb') as stream, archive.open(info, 'w') as target:
        shutil.copyfileobj(stream, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', required=True, choices=sorted(CANONICAL),
                        help='Android ABI: arm64-v8a or armeabi-v7a')
    parser.add_argument('--tag', required=True, help='AOSP source tag built in this run')
    parser.add_argument('--version', default=None,
                        help='release/SDK version (default: same as --tag)')
    parser.add_argument('--build-dir', required=True,
                        help='build.py build/ndk-static-<canonical> directory')
    parser.add_argument('--out-dir', required=True, help='directory for the zip')
    parser.add_argument('--prefix', default='android-sdk-tools',
                        help='zip filename prefix')
    args = parser.parse_args()

    arch = args.arch
    abi = CANONICAL[arch]
    build_dir = Path(args.build_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    missing = [str(build_dir / relative) for relative in TOOLS.values()
               if not (build_dir / relative).is_file()]
    if missing:
        sys.exit('missing stripped binaries: {}'.format(', '.join(missing)))

    version = args.version or args.tag
    manifest = {
        'schema': 1,
        'version': version,
        'tag': args.tag,
        'arch': abi,
        'abi': arch,
        'files': [],
    }
    for output_name, relative in TOOLS.items():
        source = build_dir / relative
        manifest['files'].append({
            'name': output_name,
            'path': 'jniLibs/{}/{}'.format(arch, output_name),
            'sha256': sha256(source),
            'size': source.stat().st_size,
            'source': relative,
        })

    filename = '{}-jni-{}.zip'.format(args.prefix, arch)
    target = out_dir / filename
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as archive:
        for entry in manifest['files']:
            source = build_dir / entry['source']
            add_file(archive, source, entry['path'])
        info = zipfile.ZipInfo('manifest.json')
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, json.dumps(manifest, indent=2) + '\n')

    print(target)
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
