#!/usr/bin/env bash
# Usage: environment.sh <clang> <root>
# Links the LLVM tools into <root>/bin and gives the later steps the variables that Cargo, the cc crate
# and lld-link read for x86_64-pc-windows-msvc. The SDK is in <root>/sdk.
set -euo pipefail

clang=${1:?usage: environment.sh <clang> <root>}
root=${2:?usage: environment.sh <clang> <root>}
sdk=$root/sdk
bin=$root/bin
if [ ! -f "$clang" ] || [ ! -x "$clang" ]; then
  echo "::error::windows-cross-build: $clang is not an executable file"
  exit 1
fi
clang=$(readlink -f "$clang")
llvm=$(dirname "$clang")

mkdir -p "$bin"
# clang works as clang-cl under that name; Ubuntu ships the name only in clang-tools.
ln -sfn "$clang" "$bin/clang-cl"
for tool in lld-link llvm-lib llvm-rc; do
  if [ ! -x "$llvm/$tool" ]; then
    echo "::error::windows-cross-build: $llvm has no $tool"
    exit 1
  fi
  ln -sfn "$llvm/$tool" "$bin/$tool"
done

# The C++ headers of this runtime ask for a newer clang than Ubuntu 24.04 has.
cflags="-Wno-unused-command-line-argument -D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH"
for include in crt/include sdk/include/ucrt sdk/include/um sdk/include/shared; do
  cflags+=" /imsvc$sdk/$include"
done

{
  echo "CC_x86_64_pc_windows_msvc=$bin/clang-cl"
  echo "CXX_x86_64_pc_windows_msvc=$bin/clang-cl"
  echo "AR_x86_64_pc_windows_msvc=$bin/llvm-lib"
  echo "CFLAGS_x86_64_pc_windows_msvc=$cflags"
  echo "CXXFLAGS_x86_64_pc_windows_msvc=$cflags"
  echo "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER=$bin/lld-link"
  # lld-link searches the folders in LIB, so the workspace's own rustflags stay as they are.
  echo "LIB=$sdk/crt/lib/x86_64;$sdk/sdk/lib/um/x86_64;$sdk/sdk/lib/ucrt/x86_64"
} >> "$GITHUB_ENV"
# For build scripts that look for the tools on PATH.
echo "$bin" >> "$GITHUB_PATH"
