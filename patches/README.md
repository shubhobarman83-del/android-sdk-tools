# Patch layout

Shared patches live in the existing groups (`misc/`, `termux/`, `rust/`,
`musl/`, `proto/`, ...). They are tried against every AOSP tag and are skipped
when they do not apply.

Version-specific patches go under the exact AOSP tag directory:

```text
patches/platform-tools-35.0.2/*.patch
patches/android-17.0.0_r1/*.patch
```

The build helper applies only `patches/<tag>/` for the tag being built, so a
new tag can add fixes without changing the build of older tags.
