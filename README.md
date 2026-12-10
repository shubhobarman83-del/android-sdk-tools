# android-sdk-tools

English | [简体中文](README_CN.md)

Build the Android `platform-tools` and `build-tools` from the AOSP source with CMake,
such as `aapt aapt2 aidl zipalign adb fastboot` ... etc.

* **Static by default**: the executables are fully statically linked, no runtime dependencies
* **Multiple toolchains**: Android NDK, zig, the host compilers, or any CMake toolchain file
* **Multiple arch**: `aarch64`, `arm`, `x86_64`, `x86`
* **Prebuilt binaries**: built by GitHub Actions and published to [Releases](../../releases)

If you need other tools, please refer to the existing tools to add a CMake file.

## Tools

| directory | tools |
| --- | --- |
| `build-tools` | `aapt` `aapt2` `aidl` `zipalign` `dexdump` `split-select` |
| `platform-tools` | `adb` `fastboot` `sqlite3` `etc1tool` `hprof-conv` `e2fsdroid` `sload_f2fs` `mke2fs` `make_f2fs` `make_f2fs_casefold` |
| `others` | `veridex` |

## Toolchains

| toolchain | libc | output |
| --- | --- | --- |
| `ndk` (default) | bionic | Android executables |
| `zig` | musl (static) / glibc (shared) | Linux executables, the static ones run on Android as well |
| `host` | the build machine (`$CC`/`$CXX`, clang by default) | native executables |
| `custom` | any CMake toolchain file | cross gcc / clang / musl-cross ... |

The Android abi names `arm64-v8a`, `armeabi-v7a`, `x86` are accepted for `--arch` as well.

> The zig toolchain is experimental: the build system supports it, but some AOSP sources
> are only built for bionic / glibc upstream and may need extra patches for musl.

## Build with Docker

The [`Dockerfile`](Dockerfile) provides a build environment with the NDK, zig and all the dependencies,
the project directory is mounted into the container.

```bash
docker build --platform linux/amd64 -t android-sdk-tools .

# fetch the sources and build with the NDK
docker run --rm -it --platform linux/amd64 -u "$(id -u):$(id -g)" -v "$PWD:/work" android-sdk-tools \
    sh -c "python3 get_source.py && python3 build.py --arch aarch64"

# build with zig
docker run --rm -it --platform linux/amd64 -u "$(id -u):$(id -g)" -v "$PWD:/work" android-sdk-tools \
    python3 build.py --toolchain zig --arch aarch64
```

Build arguments: `NDK_VERSION` (default `r29`) and `ZIG_VERSION` (default `0.16.0`),
set one to empty to skip it, e.g. `--build-arg ZIG_VERSION=`.

## Build manually

### 1. Dependencies

`git` `patch` `python3` `cmake (>= 3.19)` `ninja` `bison` `flex` `go`, a host C/C++ compiler,
and the toolchain you want to use (NDK or zig).

```bash
# Debian / Ubuntu
sudo apt install git patch python3 cmake ninja-build bison flex golang-go build-essential
```

### 2. Get the source

`get_source.py` clones all the repositories of [`repository.json`](repository.json) and applies the patches.
The default tag is `platform-tools-<PLATFORM_TOOLS_VERSION>`.

```bash
python get_source.py

# specific branches or tags
# see available tags https://android.googlesource.com/platform/frameworks/base/+refs
python get_source.py --tags platform-tools-36.0.0

# other options: --jobs (parallel clones), --retries, --skip-patch
python get_source.py --help
```

The source patches only apply to specific tags,
a patch which can't be applied to the selected tag is skipped with a message.
Version-specific patches belong in `patches/<tag>/` (for example
`patches/platform-tools-35.0.2/`); they are applied only for that tag, so
adding a new tag cannot change the build of older tags.

### 3. Build

`build.py` builds the host `protoc` (used to generate the sources of aapt2 and adb) automatically,
then compiles the tools and packages them as `android-sdk-tools-<static|shared>-<arch>.zip`.

```bash
# NDK (default toolchain), static link (default)
python build.py --ndk=/path/to/android-ndk-xxx --arch=aarch64

# zig, static musl executables
python build.py --toolchain=zig --arch=aarch64

# dynamic link
python build.py --ndk=/path/to/android-ndk-xxx --arch=aarch64 --link=shared

# the host compilers
python build.py --toolchain=host --arch=x86_64 --cc=clang --cxx=clang++

# any other toolchain with a CMake toolchain file
python build.py --toolchain=custom --toolchain-file=/path/to/toolchain.cmake --arch=aarch64

# use an existing host protoc
python build.py --ndk=/path/to/android-ndk-xxx --arch=aarch64 --protoc=/path/to/protoc

# build specified targets, recommended to locate errors
python build.py --ndk=/path/to/android-ndk-xxx --arch=aarch64 --target aapt2 adb

# extra cmake arguments after --
python build.py --toolchain=zig --arch=x86_64 -- -DSDK_STRIP=OFF

# all options
python build.py --help
```

The NDK path can also be set by `ANDROID_NDK_HOME` / `ANDROID_NDK_ROOT`.
The build directory is `build/<toolchain>-<link>-<arch>`, the executables are in its `bin` directory.

### Use CMake directly

| option | default | description |
| --- | --- | --- |
| `SDK_STATIC` | `ON` | link fully static executables |
| `SDK_STRIP` | `ON` | strip the executables at link time (Release) |
| `PROTOC_PATH` | | the host protoc |
| `ZIG_TARGET` | | target of [`cmake/toolchains/zig.cmake`](cmake/toolchains/zig.cmake), e.g. `aarch64-linux-musl` |
| `ZIG_CPU` | | optional `-mcpu` of zig, e.g. `cortex_a53` |

```bash
cmake -GNinja -B build/zig -DCMAKE_TOOLCHAIN_FILE=cmake/toolchains/zig.cmake \
    -DZIG_TARGET=aarch64-linux-musl -DPROTOC_PATH=/path/to/protoc
ninja -C build/zig
```

## GitHub Actions all-versions matrix

[`build-matrix.yml`](.github/workflows/build-matrix.yml) builds and releases **everything a mobile Android compiler needs** in one workflow run:

1. **Native AOSP Tools (`33.0.3`, `34.0.3`, `35.0.2`, `36.0.0`, `37.0.0`)** — compiled from AOSP source with each version's matching CMake/patch recipe and Android NDK (`r25c`–`r30`), published as static binaries + `jniLibs/<abi>/*.so` archives.
2. **All Official `build-tools` (`28.0.3`, `29.0.3`, `30.0.3`, `31.0.0`, `32.0.0`, `33.0.2`, `34.0.0`, `35.0.x`, `36.0.0`, ...)** — fetched from Google's `repository2-3.xml`, keeping official `d8.jar`, `apksigner.jar`, `dx.jar`, `core-lambda-stubs.jar`, `source.properties`, and `package.xml`, with x86_64 binaries replaced by our compiled static ARM64/ARMv7 binaries (`33.0.3` native binaries cover legacy `28`–`33`; `34`–`37` match their major version). Published under `build-tools-<version>`.
3. **Slim SDK Platforms (`android-21` through latest)** — official `android.jar`, `framework.aidl`, `optional/`, `source.properties`, and `package.xml` stripped of emulator skins/templates, published under the `platforms` release tag.
4. **Master Catalog (`catalog/versions.json`)** — single JSON manifest combining all native tools, `build-tools`, and `platforms` with sizes, SHA-256 checksums, and direct download URLs:

```text
https://github.com/<owner>/<repo>/releases/download/catalog/versions.json
```

### Workflow inputs

- `versions`: `all` (builds `37.0.0`..`33.0.3` from source), `none` (skip C++ compilation and reuse already-released native binaries for fast repacking), or a comma-separated subset.
- `build_tools`: `all-major` (latest patch of every major version `28`..latest), `every`, `none`, a range like `28-36`, or a comma-separated list (`29.0.3,30.0.3,34.0.0`).
- `platforms`: `21-latest`, `none`, or a range/list like `28-36`.
- `arches`: comma-separated ABIs, default `arm64-v8a,armeabi-v7a`.
- `release`: `true` to publish all releases and update `catalog/versions.json`.

## License

[Apache License 2.0](LICENSE.txt)

