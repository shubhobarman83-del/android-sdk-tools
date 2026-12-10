#!/usr/bin/env python3
"""Package stripped static SDK executables as Android jniLibs-ready .so files.

The resulting zip is intentionally small and predictable:

    manifest.json
    jniLibs/<abi>/libaapt2.so
    jniLibs/<abi>/libzipalign.so
    jniLibs/<abi>/libaidl.so
    jniLibs/<abi>/libadb.so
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
    'x86_64': 'x86_64',
    'x86': 'i686',
}

TOOLS = {
    'libaapt2.so': 'build-tools/aapt2',
    'libzipalign.so': 'build-tools/zipalign',
    'libaidl.so': 'build-tools/aidl',
    'libadb.so': 'platform-tools/adb',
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


def resolve_bin_dir(build_dir, bin_dir):
    if bin_dir:
        return Path(bin_dir)
    bd = Path(build_dir)
    if (bd / 'bin').is_dir():
        return bd / 'bin'
    return bd


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', required=True, choices=sorted(CANONICAL))
    parser.add_argument('--tag', required=True)
    parser.add_argument('--version', default=None)
    parser.add_argument('--build-dir', default=None)
    parser.add_argument('--bin-dir', default=None)
    parser.add_argument('--out-dir', required=True)
    parser.add_argument('--prefix', default='android-sdk-tools')
    args = parser.parse_args()

    if not args.build_dir and not args.bin_dir:
        sys.exit('either --build-dir or --bin-dir is required')

    arch = args.arch
    abi = CANONICAL[arch]
    bin_dir = resolve_bin_dir(args.build_dir, args.bin_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    missing = [str(bin_dir / relative) for relative in TOOLS.values()
               if not (bin_dir / relative).is_file()]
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
        source = bin_dir / relative
        manifest['files'].append({
            'name': output_name,
            'path': 'jniLibs/{}/{}'.format(arch, output_name),
            'sha256': sha256(source),
            'size': source.stat().st_size,
            'source': 'bin/' + relative,
        })

    filename = '{}-jni-{}.zip'.format(args.prefix, arch)
    target = out_dir / filename
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as archive:
        for output_name, relative in TOOLS.items():
            source = bin_dir / relative
            add_file(archive, source, 'jniLibs/{}/{}'.format(arch, output_name))
        info = zipfile.ZipInfo('manifest.json')
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, json.dumps(manifest, indent=2) + '\n')

    print(target)
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
