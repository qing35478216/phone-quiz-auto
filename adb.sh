#!/bin/zsh
# adb 包装器：自动用不被占用的端口，方便手动敲命令
# 用法：./adb.sh devices   ./adb.sh shell wm size
DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -z "$ANDROID_ADB_SERVER_PORT" ]; then
  for p in 5037 15037 25037; do
    if ! nc -z 127.0.0.1 $p >/dev/null 2>&1; then
      export ANDROID_ADB_SERVER_PORT=$p
      break
    fi
  done
fi
exec "$DIR/bin/platform-tools/adb" "$@"
