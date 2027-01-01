#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
root=/opt/autoscribe/standalone
config=/etc/autoscribe-standalone
account=autoscribe-standalone
state=/var/lib/autoscribe-standalone
app=autoscribe-standalone.service
redis=autoscribe-standalone-redis.service
previous=
if [[ $# -eq 2 && $1 == --upgrade-from && $2 =~ ^[a-f0-9]{16}$ ]]; then
  previous="$root/releases/$2"
  test "$(readlink -f "$root/current")" = "$previous"
  test -d "$state"
  cmp "$app" "/etc/systemd/system/$app"
  cmp "$redis" "/etc/systemd/system/$redis"
  cmp redis.conf "$config/redis.conf"
  (cd "$previous" && /usr/bin/sha256sum -c runtime.sha256)
  systemctl is-active "$app" "$redis"
  # Carry forward configuration without accessing any credentials.
  /usr/bin/python3.12 -I -B - "$config/config.json" <<'PY'
import json
from pathlib import Path
import sys

old = json.loads(Path(sys.argv[1]).read_bytes())
if not isinstance(old, dict):
    raise SystemExit('Unexpected previous standalone configuration')
old.pop('emitter_socket', None)
new = json.loads(Path('config.json').read_bytes())
if old.keys() - new.keys():
    raise SystemExit('Previous standalone configuration contains unfamiliar settings')
new.update(old)
with Path('upgrade-config.json').open('x') as target:
    json.dump(new, target, indent=2)
    target.write('\n')
PY
elif [[ $# -eq 0 ]]; then
  test ! -e "$root/current"
  test ! -e "$config"
  test ! -e "$state"
  test ! -e "/etc/systemd/system/$app"
  test ! -e "/etc/systemd/system/$redis"
else
  printf 'Usage: %s [--upgrade-from RELEASE_ID]\n' "$0" >&2
  exit 2
fi
/usr/bin/sha256sum -c payload.sha256
id=$(/usr/bin/sha256sum payload.sha256 | /usr/bin/cut -c1-16)
release=$root/releases/$id
test ! -e "$release"
test "$(/usr/bin/python3.12 -c 'import sys; print(".".join(map(str,sys.version_info[:3])))')" = 3.12.3
if [[ -z $previous ]]; then
  test "$(/usr/bin/python3.12 -c 'import yaml; print(yaml.__version__)')" = 6.0.1
  /usr/bin/redis-server --version | /usr/bin/grep -F 'v=7.0.15'
  if ! getent passwd "$account" >/dev/null; then
    /usr/sbin/useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$account"
  fi
fi
test "$(getent passwd "$account" | cut -d: -f7)" = /usr/sbin/nologin
install -d -m 0755 "$root" "$root/releases" "$release"
install -m 0444 bridge.py components.py emitter_client.py execution.py providers.py redis_local.py scheduler.py service.py state.py transport.py wire.py \
  prepend-seen.py append-response.py compose-text.py payload.sha256 "$release/"
if [[ $previous ]]; then
  cp -a "$previous/vendor" "$release/vendor"
else
  install -d -m 0755 "$release/vendor" "$release/vendor/yaml"
  install -m 0444 /usr/lib/python3/dist-packages/yaml/*.py "$release/vendor/yaml/"
fi
(
  cd "$release"
  /usr/bin/sha256sum ./*.py ./vendor/yaml/*.py > runtime.sha256
  chmod 0444 runtime.sha256
)
chmod 0555 "$release"
if [[ $previous ]]; then
  socket=/run/autoscribe-standalone/submit.sock
  test -S "$socket"
  test "$(stat -c '%a' "$socket")" = 600
  chmod 000 "$socket"
  trap 'chmod 0600 "$socket"' EXIT
  connections=$(/usr/bin/ss -xH state established)
  if [[ $connections == *"$socket"* ]]; then
    printf 'Standalone still has a connected operator session.\n' >&2
    exit 1
  fi
  /usr/bin/python3.12 -I -B - "$state" <<'PY'
import json
from pathlib import Path
import sys

for path in Path(sys.argv[1]).glob('*/job.json'):
    status = json.loads(path.read_bytes())
    if status.get('status') in {'loading', 'running'}:
        raise SystemExit(f"Standalone job still marked {status['status']}: {path.parent.name}")
PY
  trap - EXIT
  systemctl stop "$app"
  install -o root -g "$account" -m 0440 upgrade-config.json "$config/config.json.$id"
  mv -T "$config/config.json.$id" "$config/config.json"
  ln -s "$release" "$root/current.$id"
  mv -T "$root/current.$id" "$root/current"
else
  install -d -o root -g "$account" -m 0750 "$config"
  install -o root -g "$account" -m 0440 config.json redis.conf "$config/"
  install -m 0644 "$app" "$redis" /etc/systemd/system/
  ln -s "$release" "$root/current"
  systemctl daemon-reload
  systemctl enable "$redis" "$app"
fi
systemctl start "$app"
systemctl is-active "$redis" "$app"
systemctl show "$redis" "$app" -p Id -p ActiveState -p SubState -p MainPID -p User -p Restart
printf 'release=%s\n' "$release"
