#!/bin/sh
# macOS only. Supply absolute paths and the exact server name of a running test instance.
set -eu
: "${CNB_EGO_APP:?Set the absolute path to the ego lite .app}"
: "${CNB_EGO_DATA:?Set the absolute path to the instance user data directory}"
: "${CNB_EGO_SERVER:?Set the existing server name}"
cli="$CNB_EGO_APP/Contents/Frameworks/ego Framework.framework/Versions/Current/Helpers/ego-browser"
if ! /bin/ps -axo command= | /usr/bin/awk -v binary="$CNB_EGO_APP/Contents/MacOS/ego lite" -v data="$CNB_EGO_DATA" -v name="$CNB_EGO_SERVER" '
  { sub(/^[[:space:]]+/, ""); line = $0 " " }
  index(line,binary " ") == 1 && index(line," --user-data-dir=" data " ") &&
  index(line," --ego-server-name=" name " ") { found=1 }
  END { exit !found }'
then
  echo '指定的 Ego 实例未运行或配置不匹配。' >&2
  exit 1
fi
exec "$cli" --ego-server-name="$CNB_EGO_SERVER" nodejs "$@"
