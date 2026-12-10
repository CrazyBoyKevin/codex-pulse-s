#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
python_bin="${PULSE_BUILD_PYTHON:-python3}"
arch="$(uname -m)"
"$python_bin" -c 'import PyInstaller, platform, sys; assert sys.version_info >= (3,11) and sys.argv[1] == platform.machine()' "$arch"
mkdir -p .build dist
stage="$(mktemp -d "${TMPDIR:-/tmp}/pulse-standalone.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
app="$stage/Codex Pulse 单机版.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp Info.plist "$app/Contents/Info.plist"
icon="$(plutil -extract CFBundleIconFile raw -o - "$app/Contents/Info.plist")"
cp "Resources/$icon" "$app/Contents/Resources/$icon"
iconutil -c iconset "$app/Contents/Resources/$icon" -o "$stage/check.iconset"
ssl_policy="$("$python_bin" -c 'from pathlib import Path; import ssl; print(Path(ssl.__file__).with_name("codex-rejected-cas.pem"))')"
extras=()
if [[ -f "$ssl_policy" ]]; then extras+=(--add-data "$ssl_policy:."); fi
"$python_bin" -m PyInstaller --noconfirm --onedir --name pulse-local \
    --workpath .build/freeze --specpath .build --distpath .build/frozen \
    ${extras[@]+"${extras[@]}"} helper/worker.py
ditto .build/frozen/pulse-local "$app/Contents/Resources/worker"
"$python_bin" - "$app/Contents/Resources" <<'PY'
import sys, sysconfig, shutil
from pathlib import Path
from importlib.metadata import distribution
out = Path(sys.argv[1])/'Licenses'
out.mkdir()
license = Path(sysconfig.get_path('stdlib'))/'LICENSE.txt'
if license.is_file(): shutil.copyfile(license, out/'Python.txt')
dist = distribution('pyinstaller')
for file in dist.files or []:
    if file.name == 'COPYING.txt': shutil.copyfile(dist.locate_file(file), out/'PyInstaller.txt')
PY
xcrun swiftc -parse-as-library -O -target "$arch-apple-macosx14.0" Sources/*.swift -o "$app/Contents/MacOS/PulseLocal"
xattr -cr "$app"
codesign --force --deep --sign - "$app"
codesign --verify --deep --strict "$app"
zip="Codex-Pulse-Standalone-$arch.zip"
ditto -c -k --keepParent "$app" "$stage/$zip"
mv -f "$stage/$zip" "dist/$zip"
# On the same filesystem, replace only this build's known application bundle.
out="$PWD/dist/Codex Pulse 单机版.app"
if [[ -e "$out" ]]; then mv "$out" "$stage/previous.app"; fi
if ! ditto "$app" "$out"; then
    rm -rf "$out"
    if [[ -d "$stage/previous.app" ]]; then mv "$stage/previous.app" "$out"; fi
    exit 1
fi
# A File Provider may attach FinderInfo to bundles in Documents. The archive
# above was made and verified in a private, unsynced staging directory.
xattr -dr com.apple.FinderInfo "$out" 2>/dev/null || true
xattr -dr com.apple.ResourceFork "$out" 2>/dev/null || true
echo "Built $out"
