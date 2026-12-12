#!/usr/bin/env bash
# The shared caller validates the archive inventory and the protected team before invoking this signer.
set -euo pipefail
umask 077
gui_path=$1
cli_name=$2
entitlements=$3
[[ $4 == --input && $6 == --output ]]
archive=$5
output=$7
bundle=${gui_path%%/*}
work=$(mktemp -d "$RUNNER_TEMP/nightly-macos.XXXXXXXX")
keychain=''
cleanup() {
  if [[ -n "$keychain" ]]; then security delete-keychain "$keychain" >/dev/null 2>&1 || true; fi
  rm -rf "$work"
}
trap cleanup EXIT
tools=$(cd "$(dirname "$0")/.." && pwd)
ditto -x -k --norsrc --noextattr "$archive" "$work/payload"
app="$work/payload/$bundle"
gui="$work/payload/$gui_path"
cli="$(dirname "$gui")/$cli_name"
certificate=$(GITHUB_ENV='' GITHUB_OUTPUT='' RUNNER_TEMP="$work" bash "$tools/actions/import-macos-certificate/import-cert.sh")
identity=$(sed -n 's/^MACOS_SIGN_IDENTITY=//p' <<<"$certificate")
keychain=$(sed -n 's/^MACOS_KEYCHAIN=//p' <<<"$certificate")
[[ "$identity" =~ ^[A-F0-9]{40}$ && "$keychain" == "$work"/craft-signing.*/signing.keychain-db ]]
security find-identity -v -p codesigning "$keychain" | grep -F "$identity" | grep -F 'Developer ID Application:' | grep -F "($NIGHTLY_APPLE_TEAM_ID)" >/dev/null
sign=(/usr/bin/codesign --force --sign "$identity" --keychain "$keychain" --timestamp --options runtime)
if [[ -f "$cli" ]]; then "${sign[@]}" "$cli"; fi
"${sign[@]}" --entitlements "$entitlements" "$gui"
"${sign[@]}" --entitlements "$entitlements" "$app"
/usr/bin/codesign --verify --strict --deep "$app"
ditto -c -k --keepParent "$app" "$work/submission.zip"
xcrun notarytool submit "$work/submission.zip" --apple-id "$APPLE_ID" --password "$APPLE_PASSWORD" \
  --team-id "$NIGHTLY_APPLE_TEAM_ID" --wait --timeout 1h --output-format json > "$work/result.json"
[[ $(plutil -extract status raw -o - "$work/result.json") == Accepted ]]
for attempt in 1 2 3 4 5; do
  if xcrun stapler staple "$app" && xcrun stapler validate "$app"; then break; fi
  if [[ $attempt == 5 ]]; then exit 1; fi
  sleep "$((attempt * 20))"
done
ditto -c -k --norsrc --noextattr --noacl --keepParent "$app" "$output"
