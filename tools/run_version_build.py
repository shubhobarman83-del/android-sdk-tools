#!/usr/bin/env python3
"""Unified build runner for multi-version android-sdk-tools native builds.

Bridges CLI and directory-layout differences between modern (36.0.0 / 37.0.0)
and legacy (33.0.3 / 34.0.3 / 35.0.2) lzhiyong/android-sdk-tools trees while
always producing uniform outputs for GitHub Releases and Mobile Android Studio:

    <dist>/android-sdk-tools-static-<canonical>.zip
    <dist>/android-sdk-tools-jni-<abi>.zip
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ABI_TO_CANONICAL = {
    'arm64-v8a': 'aarch64',
    'armeabi-v7a': 'arm',
    'x86_64': 'x86_64',
    'x86': 'i686',
}

REQUIRED_BINARIES = [
    'build-tools/aapt',
    'build-tools/aapt2',
    'build-tools/aidl',
    'build-tools/zipalign',
    'build-tools/dexdump',
    'build-tools/split-select',
    'platform-tools/adb',
    'platform-tools/fastboot',
]


def run_cmd(cmd, cwd=None, env=None, log_file=None):
    cmd = [str(c) for c in cmd]
    print('+ ' + ' '.join(cmd), flush=True)
    if log_file is None:
        res = subprocess.run(cmd, cwd=cwd, env=env)
        if res.returncode != 0:
            sys.exit(res.returncode)
        return

    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('a', encoding='utf-8', errors='replace') as lf:
        lf.write('+ ' + ' '.join(cmd) + '\n')
        lf.flush()
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors='replace',
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            lf.write(line)
        rc = proc.wait()
        if rc != 0:
            sys.exit(rc)


def help_text(script_path, cwd):
    res = subprocess.run(
        [sys.executable, str(script_path), '--help'],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    return (res.stdout or '') + '\n' + (res.stderr or '')


def step_cache_key(args):
    workdir = Path(args.workdir).resolve()
    digest = hashlib.sha256()
    for rel in ('repository.json', 'get_source.py', 'build.py', 'CMakeLists.txt'):
        p = workdir / rel
        if p.is_file():
            digest.update(rel.encode('utf-8'))
            digest.update(p.read_bytes())
    patches_dir = workdir / 'patches'
    if patches_dir.is_dir():
        for p in sorted(patches_dir.rglob('*.patch')):
            digest.update(p.relative_to(workdir).as_posix().encode('utf-8'))
            digest.update(p.read_bytes())
    key = 'sources-{}-{}-{}'.format(args.version, args.aosp_tag, digest.hexdigest()[:16])
    print('cache-key:', key, flush=True)
    gh_out = os.environ.get('GITHUB_OUTPUT', '')
    if gh_out:
        with open(gh_out, 'a', encoding='utf-8') as out:
            out.write('key=' + key + '\n')


def sync_platform_tools_version(workdir, version):
    header = workdir / 'patches/misc/platform_tools_version.h'
    if not header.is_file():
        return
    text = header.read_text(encoding='utf-8', errors='replace')
    updated, count = re.subn(
        r'(#define\s+PLATFORM_TOOLS_VERSION\s+")[^"]+(")',
        lambda m: '{}{}{}'.format(m.group(1), version, m.group(2)),
        text,
        count=1,
    )
    if count and updated != text:
        header.write_text(updated, encoding='utf-8')
        print('Updated {} -> PLATFORM_TOOLS_VERSION "{}"'.format(header, version), flush=True)


def step_fetch(args):
    workdir = Path(args.workdir).resolve()
    script = workdir / 'get_source.py'
    if not script.is_file():
        sys.exit('missing get_source.py in {}'.format(workdir))

    if args.version:
        sync_platform_tools_version(workdir, args.version)

    htext = help_text(script, workdir)
    cmd = [sys.executable, 'get_source.py']
    if '--tags' in htext:
        cmd += ['--tags', args.aosp_tag]
    elif '--tag' in htext:
        cmd += ['--tag', args.aosp_tag]
    if args.version and '--build-number' in htext:
        cmd += ['--build-number', args.version]

    run_cmd(cmd, cwd=workdir, log_file=args.log_file)


def find_protoc_binary(directory):
    direct = directory / 'protoc'
    if direct.is_file() and os.access(direct, os.X_OK):
        return direct
    for candidate in sorted(directory.glob('protoc-*')):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    for candidate in sorted(directory.rglob('protoc')):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def step_protoc(args):
    workdir = Path(args.workdir).resolve()
    protoc_out = Path(args.protoc_output).resolve()
    if protoc_out.is_file() and os.access(protoc_out, os.X_OK):
        print('Using existing host protoc: {}'.format(protoc_out), flush=True)
        return

    build_script = workdir / 'build.py'
    htext = help_text(build_script, workdir) if build_script.is_file() else ''
    protoc_out.parent.mkdir(parents=True, exist_ok=True)

    if '--protoc-only' in htext:
        cmd = [sys.executable, 'build.py', '--protoc-only', '--protoc-output', str(protoc_out)]
        run_cmd(cmd, cwd=workdir, log_file=args.log_file)
        return

    proto_root = workdir / 'src/protobuf'
    if (proto_root / 'CMakeLists.txt').is_file():
        cmake_src = proto_root
    elif (proto_root / 'cmake/CMakeLists.txt').is_file():
        cmake_src = proto_root / 'cmake'
    else:
        sys.exit('cannot locate protobuf CMakeLists.txt under {}'.format(proto_root))

    host_build = workdir / 'build/host-protoc'
    env = {
        k: v for k, v in os.environ.items()
        if k not in ('CC', 'CXX', 'CFLAGS', 'CXXFLAGS', 'LDFLAGS')
    }
    jobs = str(os.cpu_count() or 2)
    run_cmd([
        'cmake', '-GNinja', '-S', str(cmake_src), '-B', str(host_build),
        '-DCMAKE_BUILD_TYPE=Release',
        '-DCMAKE_POLICY_VERSION_MINIMUM=3.5',
        '-DCMAKE_C_FLAGS=-U__ANDROID__',
        '-DCMAKE_CXX_FLAGS=-U__ANDROID__ -include cstdint',
        '-Dprotobuf_BUILD_TESTS=OFF',
        '-Dprotobuf_WITH_ZLIB=OFF',
        '-Dprotobuf_BUILD_SHARED_LIBS=OFF',
    ], cwd=workdir, env=env, log_file=args.log_file)
    run_cmd(['cmake', '--build', str(host_build), '--target', 'protoc', '-j', jobs],
            cwd=workdir, env=env, log_file=args.log_file)

    protoc_bin = find_protoc_binary(host_build)
    if protoc_bin is None:
        sys.exit('failed to find built host protoc in {}'.format(host_build))
    shutil.copy2(protoc_bin.resolve(), protoc_out)
    protoc_out.chmod(0o755)
    print('Built legacy host protoc -> {}'.format(protoc_out), flush=True)


def find_bin_dir(workdir, abi, canonical):
    candidates = [
        workdir / 'build' / 'ndk-static-{}'.format(canonical) / 'bin',
        workdir / 'build' / 'ndk-static-{}'.format(abi) / 'bin',
        workdir / 'build' / abi / 'bin',
        workdir / 'build' / canonical / 'bin',
        workdir / 'build' / 'bin',
    ]
    for cand in candidates:
        if (cand / 'build-tools/aapt2').is_file() and (cand / 'platform-tools/adb').is_file():
            return cand

    build_root = workdir / 'build'
    if build_root.is_dir():
        for aapt2 in sorted(build_root.rglob('aapt2')):
            if aapt2.is_file() and aapt2.parent.name == 'build-tools':
                bin_dir = aapt2.parent.parent
                if (bin_dir / 'platform-tools/adb').is_file():
                    return bin_dir
    return None


def package_bin_dir(bin_dir, zip_path):
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(bin_dir.rglob('*')):
            if not path.is_file():
                continue
            rel = path.relative_to(bin_dir).as_posix()
            info = zipfile.ZipInfo(rel)
            info.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o100755 if os.access(path, os.X_OK) else 0o100644
            info.external_attr = mode << 16
            with path.open('rb') as src, archive.open(info, 'w') as dst:
                shutil.copyfileobj(src, dst)


def step_build(args):
    workdir = Path(args.workdir).resolve()
    dist_dir = Path(args.dist_dir).resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)
    protoc = Path(args.protoc).resolve()
    ndk = Path(args.ndk).resolve()
    abi = args.arch
    canonical = ABI_TO_CANONICAL.get(abi)
    if not canonical:
        sys.exit('unsupported ABI: {}'.format(abi))

    build_script = workdir / 'build.py'
    htext = help_text(build_script, workdir)

    env = dict(os.environ)
    env['ANDROID_NDK_HOME'] = str(ndk)
    env['ANDROID_NDK_ROOT'] = str(ndk)
    env['CMAKE_POLICY_VERSION_MINIMUM'] = '3.5'
    if abi == 'armeabi-v7a':
        env['CARGO_PROFILE_RELEASE_CODEGEN_UNITS'] = '1'

    jobs = str(os.cpu_count() or 2)
    if '--toolchain' in htext:
        cmd = [
            sys.executable, 'build.py',
            '--toolchain=ndk',
            '--arch={}'.format(abi),
            '--link=static',
            '--protoc={}'.format(protoc),
            '--output-dir={}'.format(dist_dir),
        ]
        if '--api' in htext and args.api:
            cmd.append('--api={}'.format(args.api))
    else:
        rel_build_dir = 'build/ndk-static-{}'.format(canonical)
        cmd = [sys.executable, 'build.py', '--ndk', str(ndk)]
        if '--abi' in htext:
            cmd += ['--abi', abi]
        elif '--arch' in htext:
            cmd += ['--arch', canonical]
        if '--api' in htext and args.api:
            cmd += ['--api', str(args.api)]
        if '--protoc' in htext:
            cmd += ['--protoc', str(protoc)]
        if '--build' in htext:
            cmd += ['--build', rel_build_dir]
        if '--jobs' in htext:
            cmd += ['--jobs', jobs]
        elif '--job' in htext:
            cmd += ['--job', jobs]
        if '--target' in htext:
            cmd += ['--target', 'all']

    run_cmd(cmd, cwd=workdir, env=env, log_file=args.log_file)

    bin_dir = find_bin_dir(workdir, abi, canonical)
    if bin_dir is None:
        sys.exit('could not locate built bin/ directory under {}/build'.format(workdir))

    print('Verified binary directory: {}'.format(bin_dir), flush=True)
    missing = [rel for rel in REQUIRED_BINARIES if not (bin_dir / rel).is_file()]
    if missing:
        sys.exit('missing required binaries in {}: {}'.format(bin_dir, ', '.join(missing)))

    for rel in REQUIRED_BINARIES:
        p = bin_dir / rel
        p.chmod(p.stat().st_mode | 0o755)
    run_cmd(['file', str(bin_dir / 'build-tools/aapt2'), str(bin_dir / 'platform-tools/adb')])

    std_zip = dist_dir / 'android-sdk-tools-static-{}.zip'.format(canonical)
    if not std_zip.is_file():
        print('Packaging standard static archive -> {}'.format(std_zip), flush=True)
        package_bin_dir(bin_dir, std_zip)

    pkg_script = ROOT / 'tools/package_jni.py'
    run_cmd([
        sys.executable, str(pkg_script),
        '--arch', abi,
        '--tag', args.aosp_tag,
        '--version', args.version,
        '--bin-dir', str(bin_dir),
        '--out-dir', str(dist_dir),
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--step', required=True, choices=['cache-key', 'fetch', 'protoc', 'build'])
    parser.add_argument('--workdir', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--aosp-tag', required=True)
    parser.add_argument('--arch', default='arm64-v8a')
    parser.add_argument('--ndk', default='')
    parser.add_argument('--api', default='30')
    parser.add_argument('--protoc', default='')
    parser.add_argument('--protoc-output', default='host-tools/protoc')
    parser.add_argument('--dist-dir', default='dist')
    parser.add_argument('--log-file', default='build.log')
    args = parser.parse_args()

    if args.step == 'cache-key':
        step_cache_key(args)
    elif args.step == 'fetch':
        step_fetch(args)
    elif args.step == 'protoc':
        step_protoc(args)
    elif args.step == 'build':
        step_build(args)


if __name__ == '__main__':
    main()
