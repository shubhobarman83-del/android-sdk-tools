#!/usr/bin/env python3
"""Repackage official Google Android SDK build-tools (17..latest), slim SDK
platforms (android-7..latest), and pure-Java cmdline-tools for on-device
Android compilers.

Why this exists:
  - AOSP native C++ recipes (lzhiyong/android-sdk-tools) only exist for 33.0.3+.
  - Older Android SDK build-tools (17.0.0 .. 32.0.0), ALL SDK platforms
    (android-7 .. android-37.2), and cmdline-tools differ mainly in their pure
    Java artifacts (d8.jar, dx.jar, apksigner.jar, core-lambda-stubs.jar,
    android.jar, sdkmanager, apkanalyzer, lint), while static ARM64/ARMv7
    aapt2/aapt/aidl/zipalign/dexdump/split-select binaries are backwards-compatible.
  - This script fetches official packages from Google's repository2-3.xml,
    replaces x86_64 binaries inside each build-tools zip with our compiled
    static ARM64/ARMv7 binaries, strips desktop-only bloat, generates valid
    package.xml metadata, and produces ready-to-extract zips + index.json.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

GOOGLE_REPO_BASE = 'https://dl.google.com/android/repository/'
DEFAULT_REPO_XML = GOOGLE_REPO_BASE + 'repository2-3.xml'

ABI_TO_CANONICAL = {
    'arm64-v8a': 'aarch64',
    'armeabi-v7a': 'arm',
    'x86_64': 'x86_64',
    'x86': 'i686',
}

# Native tools injected from our compiled android-sdk-tools-static-<arch>.zip
NATIVE_BUILD_TOOLS = [
    'aapt',
    'aapt2',
    'aidl',
    'dexdump',
    'split-select',
    'zipalign',
]

# Desktop/x86_64-only binaries and dirs stripped from Google Linux build-tools
STRIP_BT_EXACT = {
    'aapt',
    'aapt2',
    'aidl',
    'dexdump',
    'split-select',
    'zipalign',
    'bcc_compat',
    'llvm-rs-cc',
    'lld',
    'arm-linux-androideabi-ld',
    'aarch64-linux-android-ld',
    'i686-linux-android-ld',
    'x86_64-linux-android-ld',
    'mipsel-linux-android-ld',
    'renderscript',
}
STRIP_BT_PREFIXES = (
    'lib64/',
    'lld-bin/',
    'renderscript/',
    'x86_64-linux-android/',
    'aarch64-linux-android/',
    'arm-linux-androideabi/',
    'i686-linux-android/',
)

# Files/dirs kept inside slim platforms/android-<api>/ zip
KEEP_PLATFORM_EXACT = {
    'android.jar',
    'framework.aidl',
    'core-for-system-modules.jar',
    'source.properties',
    'build.prop',
    'package.xml',
    'sdk.properties',
    'data/api-versions.xml',
    'data/annotations.zip',
    'data/attrs.xml',
    'data/attrs_manifest.xml',
    'data/categories.txt',
    'data/features.txt',
    'data/service_actions.txt',
    'data/activity_actions.txt',
    'data/broadcast_actions.txt',
    'data/widgets.txt',
}
KEEP_PLATFORM_PREFIXES = (
    'optional/',
)


def strip_ns(tag):
    return tag.split('}', 1)[-1] if '}' in tag else tag


def version_tuple(ver):
    parts = []
    for piece in re.split(r'[.\-_]', str(ver)):
        if piece.isdigit():
            parts.append((0, int(piece)))
        else:
            parts.append((1, piece))
    return tuple(parts)


def major_of(ver):
    m = re.match(r'^(\d+)', str(ver))
    return int(m.group(1)) if m else 0


def sha256_file(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def download_url(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={'User-Agent': 'android-sdk-tools-repacker/1.0'})
    with urllib.request.urlopen(req, timeout=180) as resp, dest.open('wb') as out:
        shutil.copyfileobj(resp, out)


def load_xml_root(xml_source):
    p = Path(xml_source)
    if p.is_file():
        return ET.fromstring(p.read_bytes())
    req = urllib.request.Request(xml_source, headers={'User-Agent': 'android-sdk-tools-repacker/1.0'})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return ET.fromstring(resp.read())


def parse_google_repository(xml_source):
    """Return (build_tools_map, platforms_map, cmdline_tools_map) from Google's repository2-3.xml."""
    root = load_xml_root(xml_source)
    build_tools = {}
    platforms = {}
    cmdline_tools = {}

    for elem in root:
        if strip_ns(elem.tag) != 'remotePackage':
            continue
        pkg_path = elem.attrib.get('path', '')
        if not pkg_path:
            continue

        display_name = ''
        channel = 'channel-0'
        rev_parts = {'major': '0', 'minor': '0', 'micro': '0', 'preview': ''}
        codename = ''
        archives = []

        for child in elem:
            ctag = strip_ns(child.tag)
            if ctag == 'display-name':
                display_name = (child.text or '').strip()
            elif ctag == 'channelRef':
                channel = child.attrib.get('ref', 'channel-0')
            elif ctag == 'revision':
                for rc in child:
                    rtag = strip_ns(rc.tag)
                    if rtag in rev_parts and rc.text:
                        rev_parts[rtag] = rc.text.strip()
            elif ctag == 'type-details':
                for td in child:
                    tdtag = strip_ns(td.tag)
                    if tdtag == 'codename' and td.text:
                        codename = td.text.strip()
            elif ctag == 'archives':
                for arch in child:
                    if strip_ns(arch.tag) != 'archive':
                        continue
                    host_os = ''
                    url = ''
                    checksum = ''
                    for ac in arch:
                        atag = strip_ns(ac.tag)
                        if atag == 'host-os' and ac.text:
                            host_os = ac.text.strip().lower()
                        elif atag == 'complete':
                            for cc in ac:
                                cctag = strip_ns(cc.tag)
                                if cctag == 'url' and cc.text:
                                    url = cc.text.strip()
                                elif cctag == 'checksum' and cc.text:
                                    checksum = cc.text.strip()
                    if url:
                        if not url.startswith(('http://', 'https://')):
                            url = GOOGLE_REPO_BASE + url
                        archives.append({'host_os': host_os, 'url': url, 'checksum': checksum})

        # Stable build-tools (skip preview/rc unless explicitly selected)
        if pkg_path.startswith('build-tools;'):
            ver = pkg_path.split(';', 1)[1].strip()
            if not re.fullmatch(r'\d+\.\d+\.\d+', ver):
                continue
            linux_arch = next((a for a in archives if a['host_os'] == 'linux'), None)
            if linux_arch is None:
                continue
            build_tools[ver] = {
                'version': ver,
                'path': pkg_path,
                'display_name': display_name or 'Android SDK Build-Tools {}'.format(ver),
                'channel': channel,
                'revision': rev_parts,
                'url': linux_arch['url'],
                'checksum': linux_arch['checksum'],
            }

        # Stable SDK platforms (platforms;android-7 .. platforms;android-37.2)
        elif pkg_path.startswith('platforms;android-'):
            if codename:
                continue
            m = re.fullmatch(r'platforms;android-(\d+(?:\.\d+)?)', pkg_path)
            if not m:
                continue
            api_id = m.group(1)
            api_major = int(api_id.split('.', 1)[0])
            chosen = next((a for a in archives if a['host_os'] in ('', 'linux')), None)
            if chosen is None and archives:
                chosen = archives[0]
            if chosen is None:
                continue
            prev = platforms.get(api_id)
            if prev is None or int(rev_parts['major'] or 0) >= int(prev['revision']['major'] or 0):
                platforms[api_id] = {
                    'api': api_id,
                    'api_major': api_major,
                    'path': pkg_path,
                    'display_name': display_name or 'Android SDK Platform {}'.format(api_id),
                    'revision': rev_parts,
                    'url': chosen['url'],
                    'checksum': chosen['checksum'],
                }

        # Pure-Java Android SDK cmdline-tools (cmdline-tools;latest, cmdline-tools;19.0, etc.)
        elif pkg_path.startswith('cmdline-tools;'):
            ver = pkg_path.split(';', 1)[1].strip()
            if not re.fullmatch(r'(?:latest|\d+\.\d+(?:\.\d+)?)', ver):
                continue
            linux_arch = next((a for a in archives if a['host_os'] == 'linux'), None)
            if linux_arch is None:
                continue
            rev_str = '.'.join(p for p in (rev_parts['major'], rev_parts['minor'], rev_parts['micro']) if p)
            cmdline_tools[ver] = {
                'version': ver,
                'revision_str': rev_str or ver,
                'path': pkg_path,
                'display_name': display_name or 'Android SDK Command-line Tools ({})'.format(ver),
                'channel': channel,
                'revision': rev_parts,
                'url': linux_arch['url'],
                'checksum': linux_arch['checksum'],
            }

    return build_tools, platforms, cmdline_tools


def select_build_tools_versions(all_bt, spec, min_major=17):
    spec = (spec or 'every').strip()
    if spec.lower() in ('none', 'skip', 'false', ''):
        return []

    stable = [v for v in all_bt if major_of(v) >= min_major]
    if spec.lower() in ('every', 'all-every'):
        return sorted(stable, key=version_tuple, reverse=True)

    if spec.lower() in ('all', 'all-major'):
        by_major = {}
        for v in stable:
            m = major_of(v)
            if m not in by_major or version_tuple(v) > version_tuple(by_major[m]):
                by_major[m] = v
        return sorted(by_major.values(), key=version_tuple, reverse=True)

    # Support ranges like "17-27" or "28-latest" (latest patch per major)
    # and "every:17-27" (every patch in range) or comma-separated exact versions/majors.
    selected = []
    seen = set()
    by_major = {}
    for v in all_bt:
        m = major_of(v)
        if m not in by_major or version_tuple(v) > version_tuple(by_major[m]):
            by_major[m] = v

    for token in spec.split(','):
        tok = token.strip()
        if not tok:
            continue
        m_every_range = re.fullmatch(r'every:(\d+)-(\d+|latest)', tok, re.I)
        if m_every_range:
            lo = int(m_every_range.group(1))
            hi = max(by_major) if m_every_range.group(2).lower() == 'latest' else int(m_every_range.group(2))
            for v in all_bt:
                if lo <= major_of(v) <= hi and v not in seen:
                    selected.append(v)
                    seen.add(v)
            continue
        m_range = re.fullmatch(r'(\d+)-(\d+|latest)', tok, re.I)
        if m_range:
            lo = int(m_range.group(1))
            hi = max(by_major) if m_range.group(2).lower() == 'latest' else int(m_range.group(2))
            for maj in range(lo, hi + 1):
                if maj in by_major and by_major[maj] not in seen:
                    selected.append(by_major[maj])
                    seen.add(by_major[maj])
            continue
        if tok in all_bt and tok not in seen:
            selected.append(tok)
            seen.add(tok)
        elif tok.isdigit() and int(tok) in by_major:
            v = by_major[int(tok)]
            if v not in seen:
                selected.append(v)
                seen.add(v)
        else:
            print('::warning::build-tools version {!r} not found in Google repository XML'.format(tok), flush=True)

    return sorted(selected, key=version_tuple, reverse=True)


def select_platform_apis(all_platforms, spec, min_api=7):
    spec = (spec or '7-latest').strip()
    if spec.lower() in ('none', 'skip', 'false', ''):
        return []
    available = sorted(all_platforms.keys(), key=version_tuple)
    if not available:
        return []
    max_major = max(all_platforms[a]['api_major'] for a in available)
    if spec.lower() in ('all', 'latest-all', 'every'):
        return [a for a in available if all_platforms[a]['api_major'] >= min_api]

    selected = set()
    for token in spec.split(','):
        tok = token.strip().lower().replace('android-', '')
        if not tok:
            continue
        m_range = re.fullmatch(r'(\d+)-(\d+|latest)', tok)
        if m_range:
            lo = int(m_range.group(1))
            hi = max_major if m_range.group(2) == 'latest' else int(m_range.group(2))
            for a in available:
                if lo <= all_platforms[a]['api_major'] <= hi:
                    selected.add(a)
        elif tok in all_platforms:
            selected.add(tok)
        elif tok.isdigit():
            maj = int(tok)
            matches = [a for a in available if all_platforms[a]['api_major'] == maj]
            if matches:
                selected.update(matches)
            else:
                print('::warning::platform API {!r} not found in Google repository XML'.format(tok), flush=True)
        else:
            print('::warning::platform API {!r} not found in Google repository XML'.format(tok), flush=True)
    return sorted(selected, key=version_tuple)


def select_cmdline_tools_versions(all_cmd, spec):
    spec = (spec or 'none').strip()
    if spec.lower() in ('none', 'skip', 'false', ''):
        return []
    numeric = sorted([v for v in all_cmd if v != 'latest'], key=version_tuple, reverse=True)
    if spec.lower() == 'latest':
        if 'latest' in all_cmd:
            return ['latest']
        return numeric[:1]
    if spec.lower() in ('all', 'every'):
        out = []
        if 'latest' in all_cmd:
            out.append('latest')
        out.extend(numeric)
        return out

    selected = []
    seen = set()
    for token in spec.split(','):
        tok = token.strip()
        if tok in all_cmd and tok not in seen:
            selected.append(tok)
            seen.add(tok)
        elif tok:
            print('::warning::cmdline-tools version {!r} not found in Google repository XML'.format(tok), flush=True)
    return selected


def discover_native_zips(native_root):
    """Map {abi: {native_version_str: zip_path}} from directory of native static zips."""
    found = {}
    root = Path(native_root)
    if not root.is_dir():
        return found

    canonical_to_abi = {v: k for k, v in ABI_TO_CANONICAL.items()}
    for zpath in sorted(root.rglob('android-sdk-tools-static-*.zip')):
        m = re.fullmatch(r'android-sdk-tools-static-(aarch64|arm|x86_64|i686)\.zip', zpath.name)
        if not m:
            continue
        abi = canonical_to_abi[m.group(1)]
        ver = None
        for part in reversed(zpath.relative_to(root).parts[:-1]):
            if re.match(r'^\d+\.\d+', part):
                ver = part
                break
        if ver is None:
            ver = '0.0.0'
        found.setdefault(abi, {})[ver] = zpath
    return found


def pick_native_zip(abi_map, target_version):
    """Pick exact major match if available; for <min use lowest; for >max use highest."""
    if not abi_map:
        return None, None
    target_major = major_of(target_version)
    by_major = {}
    for v, p in abi_map.items():
        m = major_of(v)
        if m not in by_major or version_tuple(v) > version_tuple(by_major[m][0]):
            by_major[m] = (v, p)

    if target_major in by_major:
        return by_major[target_major]

    majors = sorted(by_major.keys())
    if target_major < majors[0]:
        return by_major[majors[0]]
    if target_major > majors[-1]:
        return by_major[majors[-1]]

    nearest = min(majors, key=lambda m: abs(m - target_major))
    return by_major[nearest]


def make_package_xml(pkg_path, display_name, rev):
    major = rev.get('major', '1') or '1'
    minor = rev.get('minor', '0') or '0'
    micro = rev.get('micro', '0') or '0'
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<ns2:repository xmlns:ns2="http://schemas.android.com/repository/android/common/02"\n'
        '                xmlns:ns3="http://schemas.android.com/sdk/android/repo/repository2/03">\n'
        '  <localPackage path="{path}" obsolete="false">\n'
        '    <type-details xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"\n'
        '                  xsi:type="ns2:genericDetailsType"/>\n'
        '    <revision>\n'
        '      <major>{major}</major>\n'
        '      <minor>{minor}</minor>\n'
        '      <micro>{micro}</micro>\n'
        '    </revision>\n'
        '    <display-name>{name}</display-name>\n'
        '  </localPackage>\n'
        '</ns2:repository>\n'
    ).format(path=pkg_path, major=major, minor=minor, micro=micro, name=display_name)


def strip_common_root(names, max_depth=2):
    """Detect if all non-directory zip entries share a single top-level folder
    (e.g. android-11/ or platforms/android-7/), peeling up to max_depth layers."""
    files = [n.lstrip('/') for n in names if n.lstrip('/') and not n.endswith('/')]
    if not files:
        return ''
    prefix = ''
    for _ in range(max_depth):
        roots = set()
        can_strip = True
        for f in files:
            parts = f.split('/', 1)
            if len(parts) == 1:
                can_strip = False
                break
            roots.add(parts[0])
        if not can_strip or len(roots) != 1:
            break
        root_dir = next(iter(roots))
        # Do not peel standard payload directories (lib/, bin/, data/, optional/)
        if root_dir in ('lib', 'bin', 'data', 'optional', 'renderscript'):
            break
        prefix += root_dir + '/'
        files = [f.split('/', 1)[1] for f in files]
    return prefix


def should_skip_bt_entry(rel):
    if not rel or rel.endswith('/'):
        return True
    if rel in STRIP_BT_EXACT:
        return True
    if rel.startswith(STRIP_BT_PREFIXES):
        return True
    # Drop any x86_64 shared libraries in Google's Linux zip while keeping all .jar files
    if rel.endswith('.so'):
        return True
    return False


def repack_one_build_tools(meta, native_map, arches, out_dir, cache_dir, keep_cache=False):
    ver = meta['version']
    raw_zip = cache_dir / 'google-build-tools-{}.zip'.format(ver)
    if not raw_zip.is_file():
        print('Downloading official Google build-tools {} ...'.format(ver), flush=True)
        download_url(meta['url'], raw_zip)

    ver_out = out_dir / 'build-tools' / ver
    ver_out.mkdir(parents=True, exist_ok=True)
    produced = []

    with zipfile.ZipFile(raw_zip, 'r') as src_zf:
        prefix = strip_common_root(src_zf.namelist())
        kept_entries = []
        has_pkg_xml = False
        for zi in src_zf.infolist():
            if zi.is_dir():
                continue
            rel = zi.filename[len(prefix):] if prefix and zi.filename.startswith(prefix) else zi.filename
            rel = rel.lstrip('/')
            if should_skip_bt_entry(rel):
                continue
            if rel == 'package.xml':
                has_pkg_xml = True
            kept_entries.append((zi, rel))

        for abi in arches:
            native_ver, native_zip = pick_native_zip(native_map.get(abi, {}), ver)
            if native_zip is None:
                print('::warning::no native zip available for ABI {}, skipping build-tools {}'.format(abi, ver), flush=True)
                continue

            out_name = 'android-build-tools-{}-{}.zip'.format(ver, abi)
            out_zip = ver_out / out_name
            injected = []

            with zipfile.ZipFile(native_zip, 'r') as nat_zf, \
                 zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as dst_zf:
                for zi, rel in kept_entries:
                    data = src_zf.read(zi.filename)
                    info = zipfile.ZipInfo(rel)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    orig_mode = (zi.external_attr >> 16) & 0o777
                    if rel in ('d8', 'apksigner', 'dx', 'mainDexClasses') or (orig_mode & 0o111):
                        info.external_attr = 0o100755 << 16
                    else:
                        info.external_attr = 0o100644 << 16
                    dst_zf.writestr(info, data)

                nat_names = set(nat_zf.namelist())
                for tool in NATIVE_BUILD_TOOLS:
                    src_member = 'build-tools/' + tool
                    if src_member not in nat_names:
                        continue
                    info = zipfile.ZipInfo(tool)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o100755 << 16
                    dst_zf.writestr(info, nat_zf.read(src_member))
                    injected.append(tool)

                if not has_pkg_xml:
                    info = zipfile.ZipInfo('package.xml')
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o100644 << 16
                    dst_zf.writestr(info, make_package_xml(
                        meta['path'], meta['display_name'], meta['revision']
                    ).encode('utf-8'))

                manifest = {
                    'schema': 1,
                    'kind': 'build-tools',
                    'version': ver,
                    'abi': abi,
                    'native_binaries_from': native_ver,
                    'native_tools': injected,
                    'upstream_url': meta['url'],
                }
                info = zipfile.ZipInfo('manifest.json')
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                dst_zf.writestr(info, (json.dumps(manifest, indent=2) + '\n').encode('utf-8'))

            produced.append({
                'name': out_name,
                'abi': abi,
                'kind': 'build-tools',
                'native_binaries_from': native_ver,
                'size': out_zip.stat().st_size,
                'sha256': sha256_file(out_zip),
                'path': str(out_zip),
            })
            print('Repacked {} ({:.2f} MB, native={})'.format(
                out_name, out_zip.stat().st_size / (1024 * 1024), native_ver), flush=True)

    if not keep_cache and raw_zip.is_file():
        raw_zip.unlink()
    return produced


def repack_one_platform(meta, out_dir, cache_dir, keep_cache=False):
    api = meta['api']
    raw_zip = cache_dir / 'google-platform-android-{}.zip'.format(api)
    if not raw_zip.is_file():
        print('Downloading official Google platform android-{} ...'.format(api), flush=True)
        download_url(meta['url'], raw_zip)

    plat_out = out_dir / 'platforms'
    plat_out.mkdir(parents=True, exist_ok=True)
    out_name = 'android-platform-{}.zip'.format(api)
    out_zip = plat_out / out_name

    with zipfile.ZipFile(raw_zip, 'r') as src_zf, \
         zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as dst_zf:
        prefix = strip_common_root(src_zf.namelist())
        has_pkg_xml = False
        has_android_jar = False
        for zi in src_zf.infolist():
            if zi.is_dir():
                continue
            rel = zi.filename[len(prefix):] if prefix and zi.filename.startswith(prefix) else zi.filename
            rel = rel.lstrip('/')
            if rel in KEEP_PLATFORM_EXACT or rel.startswith(KEEP_PLATFORM_PREFIXES):
                if rel == 'package.xml':
                    has_pkg_xml = True
                if rel == 'android.jar':
                    has_android_jar = True
                info = zipfile.ZipInfo(rel)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                dst_zf.writestr(info, src_zf.read(zi.filename))

        if not has_android_jar:
            raise RuntimeError('android.jar missing in {}'.format(meta['url']))

        if not has_pkg_xml:
            info = zipfile.ZipInfo('package.xml')
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            dst_zf.writestr(info, make_package_xml(
                meta['path'], meta['display_name'], meta['revision']
            ).encode('utf-8'))

        manifest = {
            'schema': 1,
            'kind': 'platform',
            'api': api,
            'path': meta['path'],
            'display_name': meta['display_name'],
            'upstream_url': meta['url'],
        }
        info = zipfile.ZipInfo('manifest.json')
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o100644 << 16
        dst_zf.writestr(info, (json.dumps(manifest, indent=2) + '\n').encode('utf-8'))

    if not keep_cache and raw_zip.is_file():
        raw_zip.unlink()
    print('Repacked {} ({:.2f} MB)'.format(out_name, out_zip.stat().st_size / (1024 * 1024)), flush=True)
    return {
        'api': api,
        'path': meta['path'],
        'display_name': meta['display_name'],
        'name': out_name,
        'size': out_zip.stat().st_size,
        'sha256': sha256_file(out_zip),
    }


def repack_one_cmdline_tools(meta, out_dir, cache_dir, keep_cache=False):
    ver = meta['version']
    raw_zip = cache_dir / 'google-cmdline-tools-{}.zip'.format(ver)
    if not raw_zip.is_file():
        print('Downloading official Google cmdline-tools {} ...'.format(ver), flush=True)
        download_url(meta['url'], raw_zip)

    cmd_out = out_dir / 'cmdline-tools'
    cmd_out.mkdir(parents=True, exist_ok=True)
    out_name = 'android-cmdline-tools-{}.zip'.format(ver)
    out_zip = cmd_out / out_name

    with zipfile.ZipFile(raw_zip, 'r') as src_zf, \
         zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as dst_zf:
        prefix = strip_common_root(src_zf.namelist())
        has_pkg_xml = False
        for zi in src_zf.infolist():
            if zi.is_dir():
                continue
            rel = zi.filename[len(prefix):] if prefix and zi.filename.startswith(prefix) else zi.filename
            rel = rel.lstrip('/')
            if not rel or rel.endswith('.so'):
                continue
            if rel == 'package.xml':
                has_pkg_xml = True
            info = zipfile.ZipInfo(rel)
            info.compress_type = zipfile.ZIP_DEFLATED
            orig_mode = (zi.external_attr >> 16) & 0o777
            if rel.startswith('bin/') or (orig_mode & 0o111):
                info.external_attr = 0o100755 << 16
            else:
                info.external_attr = 0o100644 << 16
            dst_zf.writestr(info, src_zf.read(zi.filename))

        if not has_pkg_xml:
            info = zipfile.ZipInfo('package.xml')
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            dst_zf.writestr(info, make_package_xml(
                meta['path'], meta['display_name'], meta['revision']
            ).encode('utf-8'))

        manifest = {
            'schema': 1,
            'kind': 'cmdline-tools',
            'version': ver,
            'revision': meta['revision_str'],
            'path': meta['path'],
            'display_name': meta['display_name'],
            'upstream_url': meta['url'],
        }
        info = zipfile.ZipInfo('manifest.json')
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o100644 << 16
        dst_zf.writestr(info, (json.dumps(manifest, indent=2) + '\n').encode('utf-8'))

    if not keep_cache and raw_zip.is_file():
        raw_zip.unlink()
    print('Repacked {} ({:.2f} MB)'.format(out_name, out_zip.stat().st_size / (1024 * 1024)), flush=True)
    return {
        'version': ver,
        'revision': meta['revision_str'],
        'path': meta['path'],
        'display_name': meta['display_name'],
        'name': out_name,
        'size': out_zip.stat().st_size,
        'sha256': sha256_file(out_zip),
    }


def load_json_if_exists(path_str):
    if not path_str:
        return {}
    p = Path(path_str)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, OSError):
        return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-xml', default=DEFAULT_REPO_XML,
                        help='URL or local path to Google repository2-3.xml')
    parser.add_argument('--native-dir', required=True,
                        help='directory containing <version>/android-sdk-tools-static-<arch>.zip')
    parser.add_argument('--build-tools', default='every',
                        help='"every", "all-major", "none", range "17-latest", "every:17-27", or comma-separated versions')
    parser.add_argument('--platforms', default='7-latest',
                        help='"all", "none", range "7-latest", or comma-separated API levels')
    parser.add_argument('--cmdline-tools', default='none',
                        help='"latest", "all", "none", or comma-separated versions')
    parser.add_argument('--arches', default='arm64-v8a,armeabi-v7a',
                        help='comma-separated Android ABIs')
    parser.add_argument('--repo', required=True, help='GitHub owner/repository for download URLs')
    parser.add_argument('--out-dir', default='repacked', help='output directory')
    parser.add_argument('--cache-dir', default='.repack-cache', help='temporary download cache')
    parser.add_argument('--existing-platforms', default='',
                        help='optional existing platforms/index.json to merge with on partial runs')
    parser.add_argument('--existing-cmdline', default='',
                        help='optional existing cmdline-tools/index.json to merge with on partial runs')
    parser.add_argument('--existing-catalog', default='',
                        help='optional existing catalog/versions.json used when --skip-existing is set')
    parser.add_argument('--skip-existing', action='store_true',
                        help='skip repacking build-tools, platforms, and cmdline-tools already present in existing catalog')
    parser.add_argument('--keep-cache', action='store_true', help='retain raw Google zips after repacking')
    args = parser.parse_args()

    out_dir = Path(args.out_dir).resolve()
    cache_dir = Path(args.cache_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    arches = [a.strip() for a in args.arches.split(',') if a.strip()]
    arches_set = set(arches)
    native_map = discover_native_zips(args.native_dir)
    print('Discovered native zips:', {abi: sorted(v.keys()) for abi, v in native_map.items()}, flush=True)

    existing_cat = load_json_if_exists(args.existing_catalog)
    existing_bt_map = {
        str(it['version']): it for it in existing_cat.get('build_tools', []) if it.get('version')
    }
    existing_plat_map = {
        str(it['api']): it for it in existing_cat.get('platforms', []) if it.get('api') is not None
    }
    existing_cmd_map = {
        str(it['version']): it for it in existing_cat.get('cmdline_tools', []) if it.get('version')
    }

    all_bt, all_plat, all_cmd = parse_google_repository(args.repo_xml)
    print('Google XML has {} build-tools, {} stable platforms, {} cmdline-tools'.format(
        len(all_bt), len(all_plat), len(all_cmd)), flush=True)

    bt_versions = select_build_tools_versions(all_bt, args.build_tools)
    plat_apis = select_platform_apis(all_plat, args.platforms)
    cmd_versions = select_cmdline_tools_versions(all_cmd, args.cmdline_tools)
    print('Selected {} build-tools, {} platforms, {} cmdline-tools'.format(
        len(bt_versions), len(plat_apis), len(cmd_versions)), flush=True)

    # 1. Repack build-tools
    bt_summary = []
    skipped_bt = 0
    for ver in bt_versions:
        if args.skip_existing and ver in existing_bt_map:
            prev_abis = {f.get('abi') for f in existing_bt_map[ver].get('files', [])}
            if arches_set.issubset(prev_abis):
                skipped_bt += 1
                continue
        items = repack_one_build_tools(all_bt[ver], native_map, arches, out_dir, cache_dir, keep_cache=args.keep_cache)
        if not items:
            continue
        release_tag = 'build-tools-{}'.format(ver)
        files_meta = []
        for it in items:
            files_meta.append({
                'name': it['name'],
                'abi': it['abi'],
                'kind': 'build-tools',
                'native_binaries_from': it['native_binaries_from'],
                'size': it['size'],
                'sha256': it['sha256'],
                'url': 'https://github.com/{}/releases/download/{}/{}'.format(
                    args.repo, release_tag, it['name']),
            })
        idx = {
            'schema': 1,
            'kind': 'build-tools',
            'version': ver,
            'release_tag': release_tag,
            'repository': args.repo,
            'files': files_meta,
        }
        idx_path = out_dir / 'build-tools' / ver / 'index.json'
        idx_path.write_text(json.dumps(idx, indent=2) + '\n', encoding='utf-8')
        bt_summary.append({
            'version': ver,
            'release_tag': release_tag,
            'index_url': 'https://github.com/{}/releases/download/{}/index.json'.format(
                args.repo, release_tag),
            'files': files_meta,
        })

    if skipped_bt:
        print('Skipped {} already-published build-tools version(s)'.format(skipped_bt), flush=True)

    if bt_summary:
        (out_dir / 'build-tools-summary.json').write_text(
            json.dumps({'schema': 1, 'kind': 'build-tools-summary', 'build_tools': bt_summary}, indent=2) + '\n',
            encoding='utf-8',
        )

    # 2. Repack slim platforms
    plat_summary = []
    skipped_plat = 0
    for api in plat_apis:
        if args.skip_existing and str(api) in existing_plat_map:
            skipped_plat += 1
            continue
        info = repack_one_platform(all_plat[api], out_dir, cache_dir, keep_cache=args.keep_cache)
        plat_summary.append({
            'api': info['api'],
            'path': info['path'],
            'display_name': info['display_name'],
            'name': info['name'],
            'size': info['size'],
            'sha256': info['sha256'],
            'url': 'https://github.com/{}/releases/download/platforms/{}'.format(
                args.repo, info['name']),
        })

    if skipped_plat:
        print('Skipped {} already-published platform(s)'.format(skipped_plat), flush=True)

    if plat_summary:
        merged_plats = {}
        old_plat = load_json_if_exists(args.existing_platforms)
        for item in old_plat.get('platforms', []):
            if item.get('api') is not None:
                merged_plats[str(item['api'])] = item
        for api_k, item in existing_plat_map.items():
            merged_plats.setdefault(api_k, item)
        for item in plat_summary:
            merged_plats[str(item['api'])] = item

        plat_idx = {
            'schema': 1,
            'kind': 'platforms',
            'release_tag': 'platforms',
            'repository': args.repo,
            'platforms': sorted(merged_plats.values(), key=lambda x: version_tuple(x['api']), reverse=True),
        }
        (out_dir / 'platforms' / 'index.json').write_text(
            json.dumps(plat_idx, indent=2) + '\n', encoding='utf-8'
        )
        (out_dir / 'platforms-summary.json').write_text(
            json.dumps(plat_idx, indent=2) + '\n', encoding='utf-8'
        )

    # 3. Repack pure-Java cmdline-tools
    cmd_summary = []
    skipped_cmd = 0
    for ver in cmd_versions:
        if args.skip_existing and ver in existing_cmd_map:
            prev_rev = str(existing_cmd_map[ver].get('revision', ''))
            if ver != 'latest' or prev_rev == str(all_cmd[ver]['revision_str']):
                skipped_cmd += 1
                continue
        info = repack_one_cmdline_tools(all_cmd[ver], out_dir, cache_dir, keep_cache=args.keep_cache)
        cmd_summary.append({
            'version': info['version'],
            'revision': info['revision'],
            'path': info['path'],
            'display_name': info['display_name'],
            'name': info['name'],
            'size': info['size'],
            'sha256': info['sha256'],
            'url': 'https://github.com/{}/releases/download/cmdline-tools/{}'.format(
                args.repo, info['name']),
        })

    if skipped_cmd:
        print('Skipped {} already-published cmdline-tools version(s)'.format(skipped_cmd), flush=True)

    if cmd_summary:
        merged_cmd = {}
        old_cmd = load_json_if_exists(args.existing_cmdline)
        for item in old_cmd.get('cmdline_tools', []):
            if item.get('version'):
                merged_cmd[str(item['version'])] = item
        for ver_k, item in existing_cmd_map.items():
            merged_cmd.setdefault(ver_k, item)
        for item in cmd_summary:
            merged_cmd[str(item['version'])] = item

        def cmd_sort_key(item):
            v = str(item['version'])
            return (1, ()) if v == 'latest' else (0, version_tuple(v))

        cmd_idx = {
            'schema': 1,
            'kind': 'cmdline-tools',
            'release_tag': 'cmdline-tools',
            'repository': args.repo,
            'cmdline_tools': sorted(merged_cmd.values(), key=cmd_sort_key, reverse=True),
        }
        (out_dir / 'cmdline-tools' / 'index.json').write_text(
            json.dumps(cmd_idx, indent=2) + '\n', encoding='utf-8'
        )
        (out_dir / 'cmdline-tools-summary.json').write_text(
            json.dumps(cmd_idx, indent=2) + '\n', encoding='utf-8'
        )


if __name__ == '__main__':
    main()
