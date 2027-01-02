#!/usr/bin/env bash
# Signs a release's Linux packages in DIR with the key $SIGNING_FPR in $GNUPGHOME, before the
# checksums are computed (the embedded signatures change the rpm and deb files):
#
#   *.rpm                 embedded signature (rpmsign), checked by `rpm -K` and dnf's gpgcheck
#   *.deb                 embedded _gpgorigin member (debsigs), checked by debsig-verify
#   *.pkg.tar.zst         <file>.sig, the detached signature pacman looks for
#   other *-linux-* files <file>.asc (AppImage, tar.gz, flatpak, deb, zsync); with
#                         --include-freebsd, also *-freebsd-*.pkg and *-freebsd-*.tar.gz
#   *-web-wasm32.zip      <file>.asc with --nightly-packages, which also includes FreeBSD
#   *.oci-manifest.json   <base>.oci.sig, the containers/image signature Flatpak checks for
#                         $OCI_REGISTRY@<manifest digest> (served from the remote's
#                         signature lookaside, <lookaside>/<repository>@sha256=<hex>/signature-1)
#
# It also writes release-signing-key.asc and verifies every signature before it returns.
#
# Usage: sign-linux.sh DIR [--include-freebsd|--nightly-packages] (the nightly signer passes its validated inventory)
set -euo pipefail

dir="${1:?usage: sign-linux.sh DIR}"
: "${SIGNING_FPR:?}" "${GNUPGHOME:?}"
cd "$dir"
shopt -s nullglob

verify_home="$(mktemp -d)"
trap 'rm -rf -- "$verify_home"' EXIT
gpg --batch --armor --export "$SIGNING_FPR" >release-signing-key.asc
# Verification only trusts the exported public key, never the signing keyring.
gpg --homedir "$verify_home" --batch --quiet --import release-signing-key.asc
gpgv_keyring="$verify_home/trusted.gpg"
gpg --homedir "$verify_home" --batch --export >"$gpgv_keyring"
check() { gpgv --quiet --keyring "$gpgv_keyring" "$@" 2>/dev/null || { echo "::error::bad signature: $1" >&2; exit 1; }; }

rpms=(*.rpm)
if [[ "${#rpms[@]}" -gt 0 ]]; then
  # Ubuntu's rpm macros name /usr/bin/gpg2, which GnuPG 2.2+ no longer installs.
  # rpm prints "Could not set GPG_TTY to stdin" when GPG_TTY is unset and stdin is not a terminal.
  GPG_TTY="${GPG_TTY-}" rpmsign --resign --define "__gpg $(command -v gpg)" --define "_gpg_name $SIGNING_FPR" --define "_gpg_path $GNUPGHOME" \
    "${rpms[@]}" >/dev/null
  rpm --dbpath "$verify_home/rpmdb" --initdb
  rpmkeys --dbpath "$verify_home/rpmdb" --import release-signing-key.asc
  for f in "${rpms[@]}"; do
    rpmkeys --dbpath "$verify_home/rpmdb" --checksig "$f" | grep -q 'signatures OK' || { echo "::error::bad signature: $f" >&2; exit 1; }
  done
fi

for f in *.deb; do
  debsigs --sign=origin --default-key="$SIGNING_FPR" "$f"
  # debsigs signs the concatenated debian-binary, control and data members, in that order.
  members="$(ar t "$f" | grep -v '^_gpg')"
  # shellcheck disable=SC2086 # one member name per word
  ar p "$f" $members | gpgv --quiet --keyring "$gpgv_keyring" <(ar p "$f" _gpgorigin) - 2>/dev/null \
    || { echo "::error::bad signature: $f (_gpgorigin)" >&2; exit 1; }
done

packages=(*-linux-*)
if [[ ${2:-} == --nightly-packages ]]; then
  packages+=(*-web-wasm32.zip)
fi
if [[ ${2:-} == --include-freebsd || ${2:-} == --nightly-packages ]]; then
  packages+=(*-freebsd-*.pkg *-freebsd-*.tar.gz)
fi
# With set -u, bash before 4.4 reports a plain "${packages[@]}" as unbound when it is empty.
for f in ${packages[@]+"${packages[@]}"}; do
  case "$f" in
    *.asc | *.sig | *.oci-manifest.json) ;;
    *.pkg.tar.zst)
      gpg --batch --yes --local-user "$SIGNING_FPR" --detach-sign -o "$f.sig" "$f"
      check "$f.sig" "$f"
      ;;
    *)
      gpg --batch --yes --local-user "$SIGNING_FPR" --armor --detach-sign -o "$f.asc" "$f"
      check "$f.asc" "$f"
      ;;
  esac
done

# skopeo standalone-verify compares against the exact signing subkey fingerprint when a key has one.
oci_verify_fpr="$(
  GNUPGHOME="$verify_home" gpg --batch --with-colons --list-keys "$SIGNING_FPR" \
    | awk -F: '
      $1 == "sub" && $2 !~ /[er]/ && $12 ~ /s/ { want_sub = 1; next }
      $1 == "fpr" && want_sub { sub_fpr = $10; want_sub = 0; next }
      $1 == "pub" || $1 == "sub" { want_sub = 0 }
      END { print (sub_fpr != "" ? sub_fpr : ENVIRON["SIGNING_FPR"]) }
    '
)"

for f in *.oci-manifest.json; do
  sig="${f%.oci-manifest.json}.oci.sig"
  skopeo standalone-sign "$f" "${OCI_REGISTRY:?}" "$SIGNING_FPR" -o "$sig"
  GNUPGHOME="$verify_home" skopeo standalone-verify "$f" "$OCI_REGISTRY" "$oci_verify_fpr" "$sig" >/dev/null \
    || { echo "::error::bad signature: $sig" >&2; exit 1; }
done

echo "Signed the Linux packages with $SIGNING_FPR"
