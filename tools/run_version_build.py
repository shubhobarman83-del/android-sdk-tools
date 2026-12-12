#!/usr/bin/env python3
"""Unified build runner for multi-version android-sdk-tools native builds.

Bridges CLI, AOSP tag, submodule checkout, protobuf config.h, expat subdir,
aapt2 proto imports, and NDK availability flag differences between modern
(36.0.0 / 37.0.0) and legacy (33.0.3 / 34.0.3 / 35.0.2) trees while always
producing uniform outputs:

    <dist>/android-sdk-tools-static-<canonical>.zip
    <dist>/android-sdk-tools-jni-<abi>.zip
"""

import argparse
import hashlib
import os
import random
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ABI_TO_CANONICAL = {
    'arm64-v8a': 'aarch64',
    'armeabi-v7a': 'arm',
    'x86_64': 'x86_64',
    'x86': 'i686',
}

ANDROID_TOOLS_LAYOUT = {
    'build-tools': ['aapt', 'aapt2', 'aidl', 'zipalign', 'dexdump', 'split-select'],
    'platform-tools': [
        'adb', 'fastboot', 'sqlite3', 'etc1tool', 'hprof-conv',
        'e2fsdroid', 'sload_f2fs', 'mke2fs', 'make_f2fs', 'make_f2fs_casefold',
    ],
    'others': ['veridex'],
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

FALLBACK_HOST_PROTOBUF_CONFIG_H = """/* Generated host config.h for legacy AOSP external/protobuf builds */
#pragma once
#define HAVE_DLFCN_H 1
#define HAVE_FCNTL_H 1
#define HAVE_INTTYPES_H 1
#define HAVE_LIMITS_H 1
#define HAVE_MEMORY_H 1
#define HAVE_PTHREAD 1
#define HAVE_STDINT_H 1
#define HAVE_STDLIB_H 1
#define HAVE_STRINGS_H 1
#define HAVE_STRING_H 1
#define HAVE_SYS_STAT_H 1
#define HAVE_SYS_TYPES_H 1
#define HAVE_UNISTD_H 1
/* #undef HAVE_ZLIB */
#define STDC_HEADERS 1
#define HASH_MAP_CLASS unordered_map
#define HASH_MAP_H <unordered_map>
#define HASH_NAMESPACE std
#define HASH_SET_CLASS unordered_set
#define HASH_SET_H <unordered_set>
#define PACKAGE "protobuf"
#define PACKAGE_NAME "Protocol Buffers"
"""

AOSP_PROBE_REPO = 'https://android.googlesource.com/platform/external/boringssl'
FALLBACK_36_AOSP_TAG = 'platform-tools-35.0.2'


def run_cmd(cmd, cwd=None, env=None, log_file=None, check=True):
    cmd = [str(c) for c in cmd]
    print('+ ' + ' '.join(cmd), flush=True)
    if log_file is None:
        res = subprocess.run(cmd, cwd=cwd, env=env)
        if check and res.returncode != 0:
            sys.exit(res.returncode)
        return res.returncode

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
        if check and rc != 0:
            sys.exit(rc)
        return rc


def help_text(script_path, cwd):
    res = subprocess.run(
        [sys.executable, str(script_path), '--help'],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    return (res.stdout or '') + '\n' + (res.stderr or '')


def has_flag(htext, flag):
    return re.search(r'(?:^|[\s,\[|])' + re.escape(flag) + r'(?:$|[\s,\]=|])', htext) is not None


def aosp_tag_exists(tag):
    """Verify whether an AOSP tag actually exists on external/boringssl."""
    if not tag or tag == 'auto':
        return False
    try:
        res = subprocess.run(
            ['git', 'ls-remote', '--tags', AOSP_PROBE_REPO, 'refs/tags/' + tag],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        return False


def detect_upstream_aosp_tag(workdir):
    """Inspect build-tree/.github/workflows/build.yml or version header for the
    exact AOSP tag that this upstream recipe was authored against."""
    candidates = []
    wf = workdir / '.github/workflows/build.yml'
    if wf.is_file():
        text = wf.read_text(encoding='utf-8', errors='replace')
        for m in re.finditer(r"AOSP_TAG:\s*(?:\$\{\{[^}]*\|\|\s*'([^']+)'\s*\}\}|['\"]?([0-9A-Za-z._+-]+)['\"]?)", text):
            cand = m.group(1) or m.group(2)
            if cand and cand not in candidates:
                candidates.append(cand)
        for m in re.finditer(r'get_source\.py[^\n]*--tags[=\s]+([0-9A-Za-z._+-]+)', text):
            cand = m.group(1)
            if cand and not cand.startswith('$') and cand not in candidates:
                candidates.append(cand)

    hdr = workdir / 'patches/misc/platform_tools_version.h'
    if hdr.is_file():
        m = re.search(r'#define\s+PLATFORM_TOOLS_VERSION\s+"([^"]+)"',
                      hdr.read_text(encoding='utf-8', errors='replace'))
        if m:
            cand = 'platform-tools-' + m.group(1)
            if cand not in candidates:
                candidates.append(cand)

    return candidates


def resolve_effective_aosp_tag(workdir, requested_tag, version=''):
    if requested_tag and requested_tag.lower() != 'auto':
        return requested_tag

    candidates = detect_upstream_aosp_tag(workdir)
    print('Auto-detecting AOSP tag for {} (candidates: {})'.format(version or workdir.name, candidates), flush=True)
    for cand in candidates:
        if aosp_tag_exists(cand):
            print('Resolved AOSP tag -> {} (verified on AOSP)'.format(cand), flush=True)
            return cand
        print('Candidate AOSP tag {} not found on AOSP boringssl, skipping'.format(cand), flush=True)

    print('Falling back to verified AOSP tag -> {}'.format(FALLBACK_36_AOSP_TAG), flush=True)
    return FALLBACK_36_AOSP_TAG


def step_cache_key(args):
    workdir = Path(args.workdir).resolve()
    eff_tag = resolve_effective_aosp_tag(workdir, args.aosp_tag, args.version)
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
    cache_epoch = 'sources-v4' if args.version == '33.0.3' else 'sources-v3'
    key = '{}-{}-{}-{}'.format(cache_epoch, args.version, eff_tag, digest.hexdigest()[:16])
    print('cache-key:', key, flush=True)
    gh_out = os.environ.get('GITHUB_OUTPUT', '')
    if gh_out:
        with open(gh_out, 'a', encoding='utf-8') as out:
            out.write('key=' + key + '\n')
            out.write('effective_tag=' + eff_tag + '\n')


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


def patch_legacy_get_source(workdir):
    """Fix legacy 33.0.3 / 34.0.3 get_source.py where `git fetch origin tag <t>`
    writes FETCH_HEAD without a local refs/tags/<t>, causing the subsequent
    `git checkout tags/<t>` in `git submodule foreach` to abort on abseil-cpp."""
    script = workdir / 'get_source.py'
    if not script.is_file():
        return
    text = script.read_text(encoding='utf-8', errors='replace')
    updated = text
    # Handle `git checkout tags/{...}`, `git checkout tags/%s`, `git checkout tags/' + ...`
    updated = re.sub(
        r'git\s+checkout\s+tags/[^\s\'"]+',
        'git checkout -f FETCH_HEAD',
        updated,
    )
    updated = re.sub(
        r'([\'"])tags/\1\s*\+\s*[A-Za-z0-9_.]+',
        r'\1FETCH_HEAD\1',
        updated,
    )
    if updated != text:
        script.write_text(updated, encoding='utf-8')
        print('Patched {} to checkout FETCH_HEAD in submodules'.format(script), flush=True)


def list_submodule_paths(workdir):
    gm = workdir / '.gitmodules'
    if not gm.is_file():
        return []
    paths = []
    for line in gm.read_text(encoding='utf-8', errors='replace').splitlines():
        m = re.match(r'^\s*path\s*=\s*(.+?)\s*$', line)
        if m:
            paths.append(m.group(1))
    return paths


def ensure_submodules_checked_out(workdir, eff_tag, log_file=None):
    """Safety net for legacy submodule trees (33.0.3 / 34.0.3): verify EVERY
    submodule is actually checked out at `eff_tag`, retrying individual fetches
    if `git submodule foreach` aborted mid-way due to a transient TLS error."""
    sub_paths = list_submodule_paths(workdir)
    if not sub_paths:
        return

    for rel in sub_paths:
        sub_dir = workdir / rel
        if not sub_dir.is_dir() or not (sub_dir / '.git').exists():
            continue

        # Check whether HEAD already matches eff_tag
        desc = subprocess.run(
            ['git', 'describe', '--tags', '--exact-match', 'HEAD'],
            cwd=sub_dir,
            capture_output=True,
            text=True,
        )
        if desc.returncode == 0 and desc.stdout.strip() == eff_tag:
            continue

        # Fetch the exact tag directly in this submodule with retries
        fetched = False
        for attempt in range(1, 4):
            rc = run_cmd(
                ['git', 'fetch', '--depth', '1', 'origin', 'tag', eff_tag, '--no-tags'],
                cwd=sub_dir,
                log_file=log_file,
                check=False,
            )
            if rc == 0:
                fetched = True
                break
            wait = 5 * attempt + random.randint(1, 5)
            print('Retry fetching tag {} in {} (attempt {}/3, wait {}s)...'.format(
                eff_tag, rel, attempt, wait), flush=True)
            time.sleep(wait)

        if fetched:
            run_cmd(['git', 'checkout', '-f', 'FETCH_HEAD'], cwd=sub_dir, log_file=log_file, check=True)
        else:
            print('Warning: tag {} not available in {}, keeping current HEAD'.format(eff_tag, rel), flush=True)


def patch_aapt2_protos(workdir):
    """Strip AOSP superproject path prefixes (`frameworks/base/tools/aapt2/`)
    from all aapt2 .proto imports so protoc resolves sibling .proto files."""
    proto_dir = workdir / 'src/base/tools/aapt2'
    if not proto_dir.is_dir():
        return
    for proto in sorted(proto_dir.glob('*.proto')):
        text = proto.read_text(encoding='utf-8', errors='replace')
        updated = text.replace('frameworks/base/tools/aapt2/', '')
        if updated != text:
            proto.write_text(updated, encoding='utf-8')
            print('Fixed proto imports in {}'.format(proto.relative_to(workdir)), flush=True)


def patch_googletest_cmake(workdir):
    """Ensure abseil-cpp and boringssl resolve bundled src/googletest properly.

    Older BoringSSL (33.0.3 / 34.0.3) expects third_party/googletest/src/gtest-all.cc
    (which lives at src/googletest/googletest/src/gtest-all.cc), while newer BoringSSL
    (35.0.2+) expects third_party/googletest/googletest/src/gtest-all.cc.
    """
    cm = workdir / 'src/abseil-cpp/CMakeLists.txt'
    if cm.is_file():
        text = cm.read_text(encoding='utf-8', errors='replace')
        if '/usr/src/googletest' in text:
            cm.write_text(
                text.replace('/usr/src/googletest', '${CMAKE_SOURCE_DIR}/src/googletest'),
                encoding='utf-8',
            )
            print('Fixed /usr/src/googletest in src/abseil-cpp/CMakeLists.txt', flush=True)

    bssl_cm = workdir / 'src/boringssl/src/CMakeLists.txt'
    dest = workdir / 'src/boringssl/src/third_party/googletest'
    gtest_root = workdir / 'src/googletest'
    gtest_inner = gtest_root / 'googletest'
    if not (bssl_cm.is_file() and dest.parent.is_dir() and gtest_root.is_dir()):
        return

    bssl_text = bssl_cm.read_text(encoding='utf-8', errors='replace')
    if 'third_party/googletest/googletest/src/gtest-all.cc' in bssl_text:
        expected_rel = 'googletest/src/gtest-all.cc'
        target = gtest_root
    elif 'third_party/googletest/src/gtest-all.cc' in bssl_text:
        expected_rel = 'src/gtest-all.cc'
        target = gtest_inner if (gtest_inner / 'src/gtest-all.cc').is_file() else gtest_root
    else:
        return

    if (dest / expected_rel).is_file():
        return

    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)

    rel_target = os.path.relpath(target, dest.parent)
    dest.symlink_to(rel_target)
    print('Linked {} -> {} (provides {})'.format(
        dest.relative_to(workdir), rel_target, expected_rel), flush=True)


def patch_protobuf_cmake_android_include(workdir):
    """Apply lzhiyong Issue #36 fix to src/protobuf/CMakeLists.txt so both host
    protoc and target libprotobuf can locate android/config.h."""
    proto_root = workdir / 'src/protobuf'
    if not (proto_root / 'android/config.h').is_file():
        return
    for candidate in (proto_root / 'CMakeLists.txt', proto_root / 'cmake/CMakeLists.txt'):
        if not candidate.is_file():
            continue
        text = candidate.read_text(encoding='utf-8', errors='replace')
        if '${protobuf_SOURCE_DIR}/android' in text:
            continue
        updated, count = re.subn(
            r'(\$\{protobuf_SOURCE_DIR\}/src)',
            r'\1\n  ${protobuf_SOURCE_DIR}/android',
            text,
            count=1,
        )
        if count:
            candidate.write_text(updated, encoding='utf-8')
            print('Patched {} to include ${{protobuf_SOURCE_DIR}}/android'.format(candidate), flush=True)


def patch_expat_subdir(workdir):
    """AOSP moved expat's CMakeLists.txt from src/expat/ into src/expat/expat/.
    Adapt legacy CMakeLists.txt automatically if needed."""
    cm = workdir / 'CMakeLists.txt'
    if not cm.is_file():
        return
    if (workdir / 'src/expat/expat/CMakeLists.txt').is_file() and not (workdir / 'src/expat/CMakeLists.txt').is_file():
        text = cm.read_text(encoding='utf-8', errors='replace')
        updated, count = re.subn(
            r'add_subdirectory\(\s*src/expat(\s+EXCLUDE_FROM_ALL)?\s*\)',
            lambda m: 'add_subdirectory(src/expat/expat{})'.format(m.group(1) or ''),
            text,
        )
        if count and updated != text:
            cm.write_text(updated, encoding='utf-8')
            print('Patched CMakeLists.txt: src/expat -> src/expat/expat', flush=True)

    # Also update include paths if expat headers moved from src/expat/lib -> src/expat/expat/lib
    if (workdir / 'src/expat/expat/lib').is_dir() and not (workdir / 'src/expat/lib').is_dir():
        for cmake_file in sorted(workdir.rglob('*.cmake')):
            text = cmake_file.read_text(encoding='utf-8', errors='replace')
            updated = text.replace('/expat/lib', '/expat/expat/lib')
            if updated != text:
                cmake_file.write_text(updated, encoding='utf-8')
                print('Patched expat include path in {}'.format(cmake_file.relative_to(workdir)), flush=True)


def patch_cmake_compat_flags(workdir):
    """Ensure legacy CMakeLists.txt defines:
      - __ANDROID_UNAVAILABLE_SYMBOLS_ARE_WEAK__ + -Wno-unguarded-availability
        (fixes Android 36 ACgroupController_getMaxActivationDepth on API 30)
      - FMT_USE_CONSTEVAL=0
        (fixes fmtlib consteval rejection on newer Clang toolchains)
      - CMAKE_FIND_LIBRARY_SUFFIXES=.a when the legacy tree links with -static
        (fixes 34.0.3 ld.lld attempted static link of dynamic libz.so / libm.so)
    """
    cm = workdir / 'CMakeLists.txt'
    if not cm.is_file():
        return
    text = cm.read_text(encoding='utf-8', errors='replace')
    marker = '# [sdk-matrix-compat-flags]'
    if marker in text:
        return

    # Detect legacy static-linked trees (e.g. 34.0.3) that pass -static without
    # restricting find_library() to static archives (.a).
    has_legacy_static = False
    if not (workdir / 'cmake/platform.cmake').is_file():
        probes = [cm, workdir / 'build.py'] + sorted(workdir.glob('*/*.cmake'))
        for probe in probes:
            if probe.is_file():
                ptxt = probe.read_text(encoding='utf-8', errors='replace')
                if re.search(r'(?:^|[\s"\'])-static(?:$|[\s"\'])', ptxt):
                    has_legacy_static = True
                    break

    lines = [
        '',
        marker,
        'add_compile_definitions(__ANDROID_UNAVAILABLE_SYMBOLS_ARE_WEAK__ FMT_USE_CONSTEVAL=0)',
        'add_compile_options($<$<COMPILE_LANGUAGE:C,CXX>:-Wno-unguarded-availability>)',
    ]
    if has_legacy_static:
        stub_dir = workdir / 'patches/lib'
        stub_dir.mkdir(parents=True, exist_ok=True)
        stub_liblog = stub_dir / 'liblog.a'
        if not stub_liblog.is_file():
            stub_liblog.write_bytes(b'!<arch>\n')
            print('Created empty static stub {}'.format(stub_liblog), flush=True)
        lines.append('set(CMAKE_FIND_LIBRARY_SUFFIXES .a)')
        lines.append('add_link_options(-L${CMAKE_SOURCE_DIR}/patches/lib)')
    snippet = '\n'.join(lines) + '\n'

    updated, count = re.subn(
        r'(project\s*\([^\n]*\))',
        lambda m: m.group(1) + snippet,
        text,
        count=1,
    )
    if count:
        cm.write_text(updated, encoding='utf-8')
        extra = ' + static .a + liblog.a stub' if has_legacy_static else ''
        print('Injected Android availability & fmtlib compat flags{} into {}'.format(extra, cm), flush=True)



ART_INSTRUCTION_SET_DEFINES = """// [sdk-matrix-art-defines]
#ifndef ART_STACK_OVERFLOW_GAP_arm
#define ART_STACK_OVERFLOW_GAP_arm 16384
#endif
#ifndef ART_STACK_OVERFLOW_GAP_arm64
#define ART_STACK_OVERFLOW_GAP_arm64 16384
#endif
#ifndef ART_STACK_OVERFLOW_GAP_riscv64
#define ART_STACK_OVERFLOW_GAP_riscv64 16384
#endif
#ifndef ART_STACK_OVERFLOW_GAP_x86
#define ART_STACK_OVERFLOW_GAP_x86 16384
#endif
#ifndef ART_STACK_OVERFLOW_GAP_x86_64
#define ART_STACK_OVERFLOW_GAP_x86_64 20480
#endif
#ifndef ART_STACK_OVERFLOW_GAP_mips
#define ART_STACK_OVERFLOW_GAP_mips 16384
#endif
#ifndef ART_STACK_OVERFLOW_GAP_mips64
#define ART_STACK_OVERFLOW_GAP_mips64 16384
#endif
#ifndef ART_FRAME_SIZE_LIMIT
#define ART_FRAME_SIZE_LIMIT 10000
#endif
"""

ART_MEM_MAP_DEFINES = """// [sdk-matrix-art-base-address]
#ifndef ART_BASE_ADDRESS
#define ART_BASE_ADDRESS 0x70000000
#endif
"""

ART_DEX_FILE_OPERATOR = """// [sdk-matrix-dex-value-type-op]
std::ostream& operator<<(std::ostream& os, EncodedArrayValueIterator::ValueType rhs) {
  switch (rhs) {
    case EncodedArrayValueIterator::kByte: os << "Byte"; break;
    case EncodedArrayValueIterator::kShort: os << "Short"; break;
    case EncodedArrayValueIterator::kChar: os << "Char"; break;
    case EncodedArrayValueIterator::kInt: os << "Int"; break;
    case EncodedArrayValueIterator::kLong: os << "Long"; break;
    case EncodedArrayValueIterator::kFloat: os << "Float"; break;
    case EncodedArrayValueIterator::kDouble: os << "Double"; break;
    case EncodedArrayValueIterator::kMethodType: os << "MethodType"; break;
    case EncodedArrayValueIterator::kMethodHandle: os << "MethodHandle"; break;
    case EncodedArrayValueIterator::kString: os << "String"; break;
    case EncodedArrayValueIterator::kType: os << "Type"; break;
    case EncodedArrayValueIterator::kField: os << "Field"; break;
    case EncodedArrayValueIterator::kMethod: os << "Method"; break;
    case EncodedArrayValueIterator::kEnum: os << "Enum"; break;
    case EncodedArrayValueIterator::kArray: os << "Array"; break;
    case EncodedArrayValueIterator::kAnnotation: os << "Annotation"; break;
    case EncodedArrayValueIterator::kNull: os << "Null"; break;
    case EncodedArrayValueIterator::kBoolean: os << "Boolean"; break;
    default: os << "EncodedArrayValueIterator::ValueType[" << static_cast<int>(rhs) << "]"; break;
  }
  return os;
}

"""


def patch_art_and_openscreen_sources(workdir):
    """Deterministically apply critical ART & openscreen fixes when upstream
    .patch files fail or are skipped across AOSP versions (33.0.3 .. 36.0.0)."""
    # 1. src/art/libartbase/arch/instruction_set.h
    iset = workdir / 'src/art/libartbase/arch/instruction_set.h'
    if iset.is_file():
        text = iset.read_text(encoding='utf-8', errors='replace')
        if '#define ART_STACK_OVERFLOW_GAP_arm' not in text:
            updated, count = re.subn(
                r'(^namespace\s+art\s*\{)',
                lambda m: ART_INSTRUCTION_SET_DEFINES + '\n' + m.group(1),
                text,
                count=1,
                flags=re.M,
            )
            if count:
                iset.write_text(updated, encoding='utf-8')
                print('Patched {} with ART_STACK_OVERFLOW_GAP_* and ART_FRAME_SIZE_LIMIT'.format(
                    iset.relative_to(workdir)), flush=True)

    # 2. src/art/libartbase/base/mem_map.cc
    mmap = workdir / 'src/art/libartbase/base/mem_map.cc'
    if mmap.is_file():
        text = mmap.read_text(encoding='utf-8', errors='replace')
        if '#define ART_BASE_ADDRESS' not in text:
            updated, count = re.subn(
                r'(^namespace\s+art\s*\{)',
                lambda m: ART_MEM_MAP_DEFINES + '\n' + m.group(1),
                text,
                count=1,
                flags=re.M,
            )
            if count:
                mmap.write_text(updated, encoding='utf-8')
                print('Patched {} with ART_BASE_ADDRESS'.format(
                    mmap.relative_to(workdir)), flush=True)

    # 3. src/art/libdexfile/dex/dex_file.cc
    dex_cc = workdir / 'src/art/libdexfile/dex/dex_file.cc'
    dex_h = workdir / 'src/art/libdexfile/dex/dex_file.h'
    if dex_cc.is_file() and dex_h.is_file():
        cc_text = dex_cc.read_text(encoding='utf-8', errors='replace')
        h_text = dex_h.read_text(encoding='utf-8', errors='replace')
        if ('EncodedArrayValueIterator::ValueType' in h_text
                and not re.search(r'operator<<\s*\([^)]*EncodedArrayValueIterator::ValueType', cc_text)):
            updated, count = re.subn(
                r'(^std::ostream&\s+operator<<\s*\(\s*std::ostream&\s+os\s*,\s*const\s+DexFile&\s+dex_file\s*\))',
                lambda m: ART_DEX_FILE_OPERATOR + m.group(1),
                cc_text,
                count=1,
                flags=re.M,
            )
            if count:
                dex_cc.write_text(updated, encoding='utf-8')
                print('Patched {} with EncodedArrayValueIterator::ValueType operator<<'.format(
                    dex_cc.relative_to(workdir)), flush=True)

    # 4. src/openscreen/platform/api/task_runner.h
    tr = workdir / 'src/openscreen/platform/api/task_runner.h'
    if tr.is_file():
        text = tr.read_text(encoding='utf-8', errors='replace')
        if 'using Task = std::packaged_task<void() noexcept>;' in text:
            updated = text.replace(
                'using Task = std::packaged_task<void() noexcept>;',
                'using Task = std::packaged_task<void()>;',
            )
            tr.write_text(updated, encoding='utf-8')
            print('Patched {} (removed noexcept from packaged_task)'.format(
                tr.relative_to(workdir)), flush=True)



def patch_legacy_cmake_sources(workdir):
    """Adapt legacy CMake source lists when AOSP renamed or removed files
    (e.g. platform-tools-34.0.3 libselinux android_platform.c and art hiddenapi_flags.cc)."""
    # 1. lib/libselinux.cmake: android_platform.c -> android_device.c (+ android_seapp.c / android.c)
    selinux_cmake = workdir / 'lib/libselinux.cmake'
    if selinux_cmake.is_file():
        text = selinux_cmake.read_text(encoding='utf-8', errors='replace')
        android_dir = workdir / 'src/selinux/libselinux/src/android'
        if 'android_platform.c' in text and not (android_dir / 'android_platform.c').is_file() and android_dir.is_dir():
            replacements = []
            for cand in ('android.c', 'android_device.c', 'android_seapp.c'):
                if (android_dir / cand).is_file() and cand not in text:
                    replacements.append('    ${SRC}/selinux/libselinux/src/android/' + cand)
            updated = re.sub(
                r'^[ \t]*\$\{SRC\}/selinux/libselinux/src/android/android_platform\.c[ \t]*$',
                '\n'.join(replacements) if replacements else '',
                text,
                flags=re.M,
            )
            if updated != text:
                selinux_cmake.write_text(updated, encoding='utf-8')
                print('Patched lib/libselinux.cmake: replaced missing android_platform.c with {}'.format(
                    [Path(r.strip()).name for r in replacements]), flush=True)

    # 2. build-tools/dexdump.cmake: remove hiddenapi_flags.cc when header-only in AOSP 14+
    dexdump_cmake = workdir / 'build-tools/dexdump.cmake'
    if dexdump_cmake.is_file():
        text = dexdump_cmake.read_text(encoding='utf-8', errors='replace')
        hiddenapi_cc = workdir / 'src/art/libartbase/base/hiddenapi_flags.cc'
        if 'hiddenapi_flags.cc' in text and not hiddenapi_cc.is_file():
            updated = re.sub(
                r'^[ \t]*[^\n]*hiddenapi_flags\.cc[^\n]*\n?',
                '',
                text,
                flags=re.M,
            )
            if updated != text:
                dexdump_cmake.write_text(updated, encoding='utf-8')
                print('Patched build-tools/dexdump.cmake: removed missing hiddenapi_flags.cc', flush=True)

    # 3. lib/liblog.cmake: ensure ANDROID_DEBUGGABLE=0 is defined (required by AOSP 14+ pmsg_writer.cpp)
    liblog_cmake = workdir / 'lib/liblog.cmake'
    if liblog_cmake.is_file():
        text = liblog_cmake.read_text(encoding='utf-8', errors='replace')
        if 'ANDROID_DEBUGGABLE' not in text:
            text = text.rstrip() + '\ntarget_compile_definitions(liblog PRIVATE -DANDROID_DEBUGGABLE=0)\n'
            liblog_cmake.write_text(text, encoding='utf-8')
            print('Patched lib/liblog.cmake: added -DANDROID_DEBUGGABLE=0', flush=True)

    # 3b. build-tools/aidl.cmake: add generate_cpp_analyzer.cpp when present in AOSP 14+ (fixes 34.0.3 link)
    aidl_cmake = workdir / 'build-tools/aidl.cmake'
    analyzer_cpp = workdir / 'src/aidl/generate_cpp_analyzer.cpp'
    if aidl_cmake.is_file() and analyzer_cpp.is_file():
        text = aidl_cmake.read_text(encoding='utf-8', errors='replace')
        if 'generate_cpp_analyzer.cpp' not in text:
            updated, count = re.subn(
                r'([ \t]*\$\{SRC\}/aidl/generate_cpp\.cpp[^\n]*)',
                lambda m: m.group(1) + '\n    ${SRC}/aidl/generate_cpp_analyzer.cpp',
                text,
                count=1,
            )
            if count and updated != text:
                aidl_cmake.write_text(updated, encoding='utf-8')
                print('Patched build-tools/aidl.cmake: added generate_cpp_analyzer.cpp', flush=True)

    # 3c. platform-tools/e2fsprogs.cmake: add lib/support/devname.c to libext2_quota
    #     when present on disk (fixes 34.0.3 mke2fs undefined symbol: get_devname).
    e2fs_cmake = workdir / 'platform-tools/e2fsprogs.cmake'
    devname_c = workdir / 'src/e2fsprogs/lib/support/devname.c'
    if e2fs_cmake.is_file() and devname_c.is_file():
        text = e2fs_cmake.read_text(encoding='utf-8', errors='replace')
        if 'lib/support/devname.c' not in text:
            updated, count = re.subn(
                r'(add_library\(\s*libext2_quota\s+STATIC[^\n]*)',
                lambda m: m.group(1) + '\n    ${SRC}/e2fsprogs/lib/support/devname.c',
                text,
                count=1,
            )
            if count and updated != text:
                e2fs_cmake.write_text(updated, encoding='utf-8')
                print('Patched platform-tools/e2fsprogs.cmake: added lib/support/devname.c to libext2_quota', flush=True)

    # 3d. platform-tools/fastboot.cmake: add AOSP 14+ fastboot/libfsmgr sources
    #     (task.cpp, storage.cpp, super_flash_helper.cpp, filesystem.cpp,
    #     builder.cpp, super_layout_builder.cpp, property_fetcher.cpp) when
    #     present on disk (fixes 34.0.3 bin/fastboot undefined FlashTask /
    #     ConnectedDevicesStorage symbols).
    fb_cmake = workdir / 'platform-tools/fastboot.cmake'
    fb_src_dir = workdir / 'src/core/fastboot'
    if fb_cmake.is_file() and fb_src_dir.is_dir():
        text = fb_cmake.read_text(encoding='utf-8', errors='replace')
        updated = text
        added_fb = []
        for fname in ('filesystem.cpp', 'h2h_workaround.cpp', 'storage.cpp', 'super_flash_helper.cpp', 'task.cpp'):
            if (fb_src_dir / fname).is_file() and fname not in updated:
                added_fb.append(fname)
        if added_fb:
            inject_fb = '\n'.join('    ${SRC}/core/fastboot/' + f for f in added_fb)
            updated, _ = re.subn(
                r'(add_executable\(\s*fastboot\b[^\n]*)',
                lambda m, ins=inject_fb: m.group(1) + '\n' + ins,
                updated,
                count=1,
            )

        # Only augment libfsmgr when AOSP 14+ fastboot task.cpp or super_layout_builder.cpp is present
        liblp_rel = 'core/fs_mgr/liblp' if '${SRC}/core/fs_mgr/liblp' in updated else 'fs_mgr/liblp'
        liblp_dir = workdir / 'src' / liblp_rel
        added_lp = []
        if liblp_dir.is_dir() and ((fb_src_dir / 'task.cpp').is_file() or (liblp_dir / 'super_layout_builder.cpp').is_file()):
            for fname in ('builder.cpp', 'property_fetcher.cpp', 'super_layout_builder.cpp'):
                if (liblp_dir / fname).is_file() and fname not in updated:
                    added_lp.append(fname)
            if added_lp:
                inject_lp = '\n'.join('    ${SRC}/' + liblp_rel + '/' + f for f in added_lp)
                updated, _ = re.subn(
                    r'(add_library\(\s*libfsmgr\s+STATIC[^\n]*)',
                    lambda m, ins=inject_lp: m.group(1) + '\n' + ins,
                    updated,
                    count=1,
                )
            if 'target_link_libraries(libfsmgr' not in updated:
                updated = updated.rstrip() + '\ntarget_link_libraries(libfsmgr PUBLIC fmt::fmt)\n'
            storage_lit_rel = 'core/fs_mgr/libstorage_literals' if liblp_rel.startswith('core/') else 'fs_mgr/libstorage_literals'
            if (workdir / 'src' / storage_lit_rel).is_dir() and 'libstorage_literals' not in updated:
                updated = updated.rstrip() + '\ntarget_include_directories(fastboot PRIVATE ${SRC}/' + storage_lit_rel + ')\n'

        if updated != text:
            fb_cmake.write_text(updated, encoding='utf-8')
            print('Patched platform-tools/fastboot.cmake: fastboot+={}, libfsmgr+={}'.format(
                added_fb, added_lp), flush=True)

    # 4. For modern build.py trees (e.g. 36.0.0 where build.py uses --toolchain
    #    and expects bin/<subdir>/<tool>), ensure CMake outputs into bin/<subdir>/.
    #    Legacy build.py (33.0.3 / 34.0.3 / 35.0.2) expects its own layout for
    #    post-build stripping, and we also strip + normalize in step_build().
    build_py = workdir / 'build.py'
    is_modern_build_py = (
        build_py.is_file()
        and '--toolchain' in build_py.read_text(encoding='utf-8', errors='replace')
    )
    if is_modern_build_py:
        for subdir in ('build-tools', 'platform-tools', 'others'):
            sub_cm = workdir / subdir / 'CMakeLists.txt'
            if not sub_cm.is_file():
                continue
            text = sub_cm.read_text(encoding='utf-8', errors='replace')
            desired_line = 'set(CMAKE_RUNTIME_OUTPUT_DIRECTORY ${{CMAKE_BINARY_DIR}}/bin/{})'.format(subdir)
            if desired_line in text:
                continue
            updated = re.sub(
                r'set\(\s*(?:CMAKE_RUNTIME_OUTPUT_DIRECTORY|EXECUTABLE_OUTPUT_PATH)\s+[^)]+\)',
                desired_line,
                text,
            )
            if desired_line not in updated:
                updated, count = re.subn(
                    r'(project\s*\([^\n]*\))',
                    lambda m, dl=desired_line: m.group(1) + '\n' + dl,
                    updated,
                    count=1,
                )
                if not count:
                    updated = desired_line + '\n' + updated
            if updated != text:
                sub_cm.write_text(updated, encoding='utf-8')
                print('Patched {}/CMakeLists.txt -> {}'.format(subdir, desired_line), flush=True)



def patch_androidfw_theme_entry(workdir):
    """Fix AOSP 14 (platform-tools-34.0.3) AssetManager2.cpp where
    AssetManager2::NewTheme() calls theme->entries_.reserve() BEFORE
    `struct Theme::Entry { ... };` is defined, which fails under NDK r26+ libc++."""
    cpp = workdir / 'src/base/libs/androidfw/AssetManager2.cpp'
    if not cpp.is_file():
        return
    text = cpp.read_text(encoding='utf-8', errors='replace')
    m_new_theme = re.search(r'^[ \t]*std::unique_ptr<Theme>\s+AssetManager2::NewTheme\b', text, flags=re.M)
    m_entry = re.search(r'^[ \t]*struct\s+Theme::Entry\s*\{', text, flags=re.M)
    if not (m_new_theme and m_entry):
        return
    if m_entry.start() < m_new_theme.start():
        return  # already defined before NewTheme()

    # Balanced-brace scan from opening '{' of `struct Theme::Entry {` to closing `};`
    brace_pos = text.find('{', m_entry.start())
    if brace_pos == -1:
        return
    depth = 0
    idx = brace_pos
    end_pos = -1
    n = len(text)
    while idx < n:
        ch = text[idx]
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                semi = text.find(';', idx + 1)
                if semi != -1:
                    end_pos = semi + 1
                    while end_pos < n and text[end_pos] in (' ', '\t', '\r', '\n'):
                        end_pos += 1
                break
        idx += 1

    if end_pos == -1:
        return

    entry_block = text[m_entry.start():end_pos].strip() + '\n\n'
    # Remove from old position (after NewTheme) first so insert_pos remains valid
    without_entry = text[:m_entry.start()] + text[end_pos:]
    insert_pos = m_new_theme.start()
    updated = without_entry[:insert_pos] + entry_block + without_entry[insert_pos:]
    cpp.write_text(updated, encoding='utf-8')
    print('Patched src/base/libs/androidfw/AssetManager2.cpp: moved struct Theme::Entry before NewTheme()', flush=True)


def apply_all_tree_fixups(workdir):
    patch_aapt2_protos(workdir)
    patch_googletest_cmake(workdir)
    patch_protobuf_cmake_android_include(workdir)
    patch_expat_subdir(workdir)
    patch_cmake_compat_flags(workdir)
    patch_legacy_cmake_sources(workdir)
    patch_art_and_openscreen_sources(workdir)
    patch_androidfw_theme_entry(workdir)


def cleanup_corrupt_tarballs(workdir):
    """Remove any partially downloaded or HTML-error .tar.gz files left by legacy get_source.py."""
    for p in list(workdir.glob('*.tar.gz')) + list(workdir.glob('*.tgz')):
        try:
            p.unlink()
            print('Removed stale tarball {}'.format(p.name), flush=True)
        except OSError:
            pass


def step_fetch(args):
    workdir = Path(args.workdir).resolve()
    script = workdir / 'get_source.py'
    if not script.is_file():
        sys.exit('missing get_source.py in {}'.format(workdir))

    eff_tag = resolve_effective_aosp_tag(workdir, args.aosp_tag, args.version)

    if args.version:
        sync_platform_tools_version(workdir, args.version)
    patch_legacy_get_source(workdir)

    htext = help_text(script, workdir)
    cmd = [sys.executable, 'get_source.py']
    if has_flag(htext, '--tags'):
        cmd += ['--tags', eff_tag]
    elif has_flag(htext, '--tag'):
        cmd += ['--tag', eff_tag]
    if args.version and has_flag(htext, '--build-number'):
        cmd += ['--build-number', args.version]

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        rc = run_cmd(cmd, cwd=workdir, log_file=args.log_file, check=False)
        if rc == 0:
            break
        if attempt == max_attempts:
            sys.exit(rc)
        wait = 10 * attempt + random.randint(1, 8)
        print('get_source.py failed (attempt {}/{}), cleaning tarballs and retrying in {}s...'.format(
            attempt, max_attempts, wait), flush=True)
        cleanup_corrupt_tarballs(workdir)
        time.sleep(wait)

    ensure_submodules_checked_out(workdir, eff_tag, log_file=args.log_file)
    # Sanity-check sqlite3 source file before GitHub Actions saves the source cache
    sqlite_cm = workdir / 'platform-tools/sqlite3.cmake'
    if sqlite_cm.is_file():
        sq_text = sqlite_cm.read_text(encoding='utf-8', errors='replace')
        if 'src/sqlite/dist/sqlite3.c' in sq_text or '${SRC}/sqlite/dist/sqlite3.c' in sq_text:
            if not (workdir / 'src/sqlite/dist/sqlite3.c').is_file():
                sys.exit('Integrity check failed: src/sqlite/dist/sqlite3.c missing after fetch (refusing to poison cache)')
    apply_all_tree_fixups(workdir)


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


def ensure_host_protobuf_config_h(proto_root, host_build):
    """Populate host_build/config.h with HAVE_ZLIB disabled so host protoc
    builds cleanly even when -Dprotobuf_WITH_ZLIB=OFF is passed."""
    target = host_build / 'config.h'
    android_cfg = proto_root / 'android/config.h'
    if android_cfg.is_file():
        text = android_cfg.read_text(encoding='utf-8', errors='replace')
        text = re.sub(
            r'^\s*#\s*define\s+HAVE_ZLIB\b.*$',
            '/* #undef HAVE_ZLIB */',
            text,
            flags=re.M,
        )
        target.write_text(text, encoding='utf-8')
        print('Generated {} from {} (HAVE_ZLIB disabled)'.format(target, android_cfg), flush=True)
    else:
        target.write_text(FALLBACK_HOST_PROTOBUF_CONFIG_H, encoding='utf-8')
        print('Generated fallback host {}'.format(target), flush=True)


def step_protoc(args):
    workdir = Path(args.workdir).resolve()
    protoc_out = Path(args.protoc_output).resolve()
    if protoc_out.is_file() and os.access(protoc_out, os.X_OK):
        print('Using existing host protoc: {}'.format(protoc_out), flush=True)
        return

    patch_protobuf_cmake_android_include(workdir)

    build_script = workdir / 'build.py'
    htext = help_text(build_script, workdir) if build_script.is_file() else ''
    protoc_out.parent.mkdir(parents=True, exist_ok=True)

    if has_flag(htext, '--protoc-only'):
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

    ensure_host_protobuf_config_h(proto_root, host_build)

    run_cmd(['cmake', '--build', str(host_build), '--target', 'protoc', '-j', jobs],
            cwd=workdir, env=env, log_file=args.log_file)

    protoc_bin = find_protoc_binary(host_build)
    if protoc_bin is None:
        sys.exit('failed to find built host protoc in {}'.format(host_build))
    shutil.copy2(protoc_bin.resolve(), protoc_out)
    protoc_out.chmod(0o755)
    print('Built legacy host protoc -> {}'.format(protoc_out), flush=True)


def normalize_flat_bin_dir(bin_dir):
    """If CMake linked executables flat into bin/<tool> instead of
    bin/<subdir>/<tool>, move them into the standard subdirectory layout."""
    if not ((bin_dir / 'aapt2').is_file() and (bin_dir / 'adb').is_file()):
        return False
    moved = 0
    for subdir, tools in ANDROID_TOOLS_LAYOUT.items():
        (bin_dir / subdir).mkdir(parents=True, exist_ok=True)
        for tool in tools:
            flat = bin_dir / tool
            nested = bin_dir / subdir / tool
            if flat.is_file() and not nested.exists():
                shutil.move(str(flat), str(nested))
                moved += 1
    if moved:
        print('Normalized flat bin/ directory ({} binaries moved into subdirs): {}'.format(moved, bin_dir), flush=True)
    return (bin_dir / 'build-tools/aapt2').is_file() and (bin_dir / 'platform-tools/adb').is_file()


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
        if normalize_flat_bin_dir(cand):
            return cand

    build_root = workdir / 'build'
    if build_root.is_dir():
        for aapt2 in sorted(build_root.rglob('aapt2')):
            if aapt2.is_file() and aapt2.parent.name == 'build-tools':
                bin_dir = aapt2.parent.parent
                if (bin_dir / 'platform-tools/adb').is_file():
                    return bin_dir
            elif aapt2.is_file() and aapt2.parent.name == 'bin':
                if normalize_flat_bin_dir(aapt2.parent):
                    return aapt2.parent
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

    # Re-apply tree fixups in case sources came from cache
    apply_all_tree_fixups(workdir)

    build_script = workdir / 'build.py'
    htext = help_text(build_script, workdir)

    env = dict(os.environ)
    env['ANDROID_NDK_HOME'] = str(ndk)
    env['ANDROID_NDK_ROOT'] = str(ndk)
    env['CMAKE_POLICY_VERSION_MINIMUM'] = '3.5'
    env['PATH'] = str(protoc.parent) + os.pathsep + env.get('PATH', '')
    if abi == 'armeabi-v7a':
        env['CARGO_PROFILE_RELEASE_CODEGEN_UNITS'] = '1'

    jobs = str(os.cpu_count() or 2)
    if has_flag(htext, '--toolchain'):
        cmd = [
            sys.executable, 'build.py',
            '--toolchain=ndk',
            '--arch={}'.format(abi),
            '--link=static',
            '--protoc={}'.format(protoc),
            '--output-dir={}'.format(dist_dir),
        ]
        if has_flag(htext, '--api') and args.api:
            cmd.append('--api={}'.format(args.api))
    else:
        rel_build_dir = 'build/ndk-static-{}'.format(canonical)
        cmd = [sys.executable, 'build.py', '--ndk', str(ndk)]
        if has_flag(htext, '--abi'):
            cmd += ['--abi', abi]
        elif has_flag(htext, '--arch'):
            cmd += ['--arch', canonical]
        if has_flag(htext, '--api') and args.api:
            cmd += ['--api', str(args.api)]
        if has_flag(htext, '--protoc-path'):
            cmd += ['--protoc-path', str(protoc)]
        elif has_flag(htext, '--protoc'):
            cmd += ['--protoc', str(protoc)]
        if has_flag(htext, '--build'):
            cmd += ['--build', rel_build_dir]
        if has_flag(htext, '--jobs'):
            cmd += ['--jobs', jobs]
        elif has_flag(htext, '--job'):
            cmd += ['--job', jobs]
        if has_flag(htext, '--target'):
            cmd += ['--target', 'all']

    rc = run_cmd(cmd, cwd=workdir, env=env, log_file=args.log_file, check=False)

    bin_dir = find_bin_dir(workdir, abi, canonical)
    if rc != 0:
        if bin_dir is not None and all((bin_dir / rel).is_file() for rel in REQUIRED_BINARIES):
            print('build.py exited {} after binaries were already linked; continuing with {}'.format(rc, bin_dir), flush=True)
        else:
            sys.exit(rc)
    if bin_dir is None:
        sys.exit('could not locate built bin/ directory under {}/build'.format(workdir))

    print('Verified binary directory: {}'.format(bin_dir), flush=True)
    missing = [rel for rel in REQUIRED_BINARIES if not (bin_dir / rel).is_file()]
    if missing:
        sys.exit('missing required binaries in {}: {}'.format(bin_dir, ', '.join(missing)))

    # Strip all ELF binaries using NDK llvm-strip so legacy builds (33/34/35)
    # never ship 70+ MB of unstripped debug symbols.
    strip_candidates = [
        ndk / 'toolchains/llvm/prebuilt/linux-x86_64/bin/llvm-strip',
        ndk / 'toolchains/llvm/prebuilt/linux-aarch64/bin/llvm-strip',
    ]
    strip_tool = next((str(p) for p in strip_candidates if p.is_file()), None) or shutil.which('llvm-strip')
    stripped_saved = 0
    if strip_tool:
        for path in sorted(bin_dir.rglob('*')):
            if not path.is_file():
                continue
            try:
                with path.open('rb') as f:
                    magic = f.read(4)
                if magic != b'\x7fELF':
                    continue
                before = path.stat().st_size
                res = subprocess.run([strip_tool, '--strip-all', str(path)], capture_output=True)
                if res.returncode == 0:
                    after = path.stat().st_size
                    if after < before:
                        stripped_saved += (before - after)
            except OSError:
                continue
        if stripped_saved > 0:
            print('Stripped ELF binaries with {} (saved {:.2f} MB)'.format(
                strip_tool, stripped_saved / (1024 * 1024)), flush=True)

    for rel in REQUIRED_BINARIES:
        p = bin_dir / rel
        p.chmod(p.stat().st_mode | 0o755)
    run_cmd(['file', str(bin_dir / 'build-tools/aapt2'), str(bin_dir / 'platform-tools/adb')])

    std_zip = dist_dir / 'android-sdk-tools-static-{}.zip'.format(canonical)
    if not std_zip.is_file() or stripped_saved > 0:
        print('Packaging standard static archive -> {}'.format(std_zip), flush=True)
        package_bin_dir(bin_dir, std_zip)

    eff_tag = args.aosp_tag
    if eff_tag == 'auto':
        eff_tag = resolve_effective_aosp_tag(workdir, eff_tag, args.version)

    pkg_script = ROOT / 'tools/package_jni.py'
    run_cmd([
        sys.executable, str(pkg_script),
        '--arch', abi,
        '--tag', eff_tag,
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
