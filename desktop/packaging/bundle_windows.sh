#!/usr/bin/env bash
# Package the Windows app that `build.sh --no-bundle` built as its NSIS installer,
# signed with Azure Artifact Signing when --sign is given.
#
#     desktop/packaging/bundle_windows.sh [--sign]
#
# --sign needs an Azure sign-in the Azure CLI can use (`az login`, or azure/login on
# a runner) with the "Artifact Signing Certificate Profile Signer" role, and the
# account to sign with in ARTIFACT_SIGNING_ENDPOINT, ARTIFACT_SIGNING_ACCOUNT and
# ARTIFACT_SIGNING_PROFILE. It fetches Microsoft's signing client (the dlib that
# signtool hands each file to; it needs the .NET 10 runtime) and gives Tauri a sign
# command, so `tauri bundle` signs the app, the control service, every unsigned
# .exe and .dll of the bundled Python, NSIS's plugins, the uninstaller and the
# installer, each with an RFC 3161 timestamp. verify_windows.ps1 then checks the
# installer and everything in it.
#
# Git Bash on Windows, as the runner's steps run.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DESKTOP="$ROOT/desktop"
TARGET_DIR="${CARGO_TARGET_DIR:-$ROOT/target}"
STAGE="$TARGET_DIR/desktop-stage"
SIGN=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sign) SIGN=1; shift ;;
    *) echo "bundle_windows.sh: unknown argument $1" >&2; exit 2 ;;
  esac
done
[[ -f "$STAGE/tauri.stage.json" ]] || {
  echo "bundle_windows.sh: no $STAGE/tauri.stage.json; run build.sh --no-bundle first" >&2
  exit 1
}

args=(bundle --bundles nsis --config "$(cygpath -m "$STAGE/tauri.stage.json")")

if [[ -n "$SIGN" ]]; then
  : "${ARTIFACT_SIGNING_ENDPOINT:?}" "${ARTIFACT_SIGNING_ACCOUNT:?}" "${ARTIFACT_SIGNING_PROFILE:?}"
  CLIENT="$STAGE/artifact-signing"
  rm -rf "$CLIENT" && mkdir -p "$CLIENT"
  # The newest release of the client: like every other dependency, it is not pinned.
  package=microsoft.artifactsigning.client
  version=$(curl -fsSL "https://api.nuget.org/v3-flatcontainer/$package/index.json" |
    python -c "import json, sys; print(json.load(sys.stdin)['versions'][-1])")
  echo "bundle_windows.sh: signing client $version"
  curl -fsSL -o "$CLIENT/client.zip" \
    "https://api.nuget.org/v3-flatcontainer/$package/$version/$package.$version.nupkg"
  # Git Bash on the hosted Windows runners has no unzip.
  python - "$(cygpath -w "$CLIENT/client.zip")" "$(cygpath -w "$CLIENT")" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    z.extractall(sys.argv[2], [n for n in z.namelist() if n.startswith('bin/x64/')])
PY
  dlib="$(cygpath -w "$CLIENT/bin/x64/Azure.CodeSigning.Dlib.dll")"

  # The newest x64 signtool of the installed Windows SDKs.
  kits="/c/Program Files (x86)/Windows Kits/10/bin"
  signtool=$(ls -d "$kits"/10.*/x64/signtool.exe | sort -V | tail -1)
  echo "bundle_windows.sh: $signtool"

  # Only the Azure CLI's sign-in is tried, so a missing one fails at once and plainly.
  cat > "$CLIENT/metadata.json" <<JSON
{
  "Endpoint": "$ARTIFACT_SIGNING_ENDPOINT",
  "CodeSigningAccountName": "$ARTIFACT_SIGNING_ACCOUNT",
  "CertificateProfileName": "$ARTIFACT_SIGNING_PROFILE",
  "ExcludeCredentials": [
    "EnvironmentCredential",
    "ManagedIdentityCredential",
    "WorkloadIdentityCredential",
    "SharedTokenCacheCredential",
    "VisualStudioCredential",
    "VisualStudioCodeCredential",
    "AzurePowerShellCredential",
    "AzureDeveloperCliCredential",
    "InteractiveBrowserCredential"
  ]
}
JSON
  python - "$(cygpath -w "$signtool")" "$dlib" "$(cygpath -w "$CLIENT/metadata.json")" \
    > "$CLIENT/tauri.sign.json" <<'PY'
import json, sys
signtool, dlib, metadata = sys.argv[1:]
print(json.dumps({'bundle': {'windows': {'signCommand': {
    'cmd': signtool,
    'args': ['sign', '/v', '/fd', 'SHA256', '/tr', 'http://timestamp.acs.microsoft.com',
             '/td', 'SHA256', '/dlib', dlib, '/dmdf', metadata, '%1']}}}}, indent=2))
PY
  args+=(--config "$(cygpath -m "$CLIENT/tauri.sign.json")")
fi

[[ -n "${CI:-}" ]] && args+=(--verbose)
(cd "$DESKTOP" && npx --no-install tauri "${args[@]}")
ls "$TARGET_DIR/release/bundle/nsis/"
