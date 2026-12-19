#!/usr/bin/env bash
set -euo pipefail

installer="$PWD/install.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
git init -q
mkdir scripts
echo 1.2.3 > VERSION
echo 'print("installed")' > scripts/install-runweld
git add VERSION scripts
git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm release
git tag v1.2.3
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="url.file://$tmp.insteadOf" GIT_CONFIG_VALUE_0=https://github.com/bmox0/runweld.git
export GIT_ALLOW_PROTOCOL=file PATH="$tmp:$PATH"
unset RUNWELD_REF
cat > curl <<'SH'
#!/usr/bin/env bash
case "${!#}" in
  https://api.github.com/repos/bmox0/runweld/releases/latest)
    [[ -n "$API" ]] || exit 22
    echo "$API" ;;
  https://github.com/bmox0/runweld/releases/latest)
    [[ "$*" == *'%{redirect_url}'* ]] || exit 1
    echo "$REDIRECT" ;;
  *) exit 1 ;;
esac
SH
chmod +x curl

export API='{"tag_name":"v1.2.3","draft":false,"prerelease":false}' REDIRECT=
bash "$installer" | grep -qx installed
export API= REDIRECT=https://github.com/bmox0/runweld/releases/tag/v1.2.3
bash "$installer" | grep -qx installed

for url in "$REDIRECT-rc.1" https://github.com/other/runweld/releases/tag/v1.2.3 ''; do
  if REDIRECT="$url" bash "$installer" 2>error; then exit 1; fi
  grep -q 'could not resolve the latest stable release' error
done
if API='{"tag_name":"v1.2.3","draft":false,"prerelease":true}' bash "$installer"; then exit 1; fi
