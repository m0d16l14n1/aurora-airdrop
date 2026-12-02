# for `docker exec ... bash -c '. /src/tests/e2e/step-env.sh; ...'`
export PYTHONPATH=/src PYTHONDONTWRITEBYTECODE=1 SESSION_BUS=unix:path=/tmp/e2e-session OUT=/out
U() { sudo -u tester env DISPLAY=:99 DBUS_SESSION_BUS_ADDRESS=$SESSION_BUS XDG_RUNTIME_DIR=/tmp/xdg-tester \
      PYTHONPATH=/src PYTHONDONTWRITEBYTECODE=1 GSK_RENDERER=cairo GTK_A11Y=none NO_AT_BRIDGE=1 "$@"; }
shot() { DISPLAY=:99 import -window root $OUT/$1.png; echo "shot $1"; }
