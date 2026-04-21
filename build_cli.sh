#!/usr/bin/env bash
# 编译 xmage_cli 到 aarch64 HarmonyOS
set -euo pipefail

NDK="${OHOS_NDK:-/c/Program Files/Huawei/DevEco Studio/sdk/default/openharmony/native}"
SRC="xmage_cli.c"
OUT="xmage_cli"
SYSROOT="$NDK/sysroot"
LIBDIR="$SYSROOT/usr/lib/aarch64-linux-ohos"

# 改用 clang++, 因为 OH 头文件里包含 C++ 引用语法
"$NDK/llvm/bin/clang++.exe" \
    --target=aarch64-linux-ohos \
    --sysroot="$SYSROOT" \
    -I"$SYSROOT/usr/include" \
    -O2 -fPIC -pie \
    -x c++ -std=c++14 \
    -L"$LIBDIR" \
    -limage_effect \
    -limage_source \
    -limage_packer \
    -lpixelmap \
    -o "$OUT" "$SRC"

echo "[build_cli] $OUT ready"
ls -la "$OUT"
file "$OUT"
