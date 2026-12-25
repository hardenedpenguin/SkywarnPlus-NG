#!/bin/bash
# Stage filesystem tree for the skywarnplus-ng-remote binary package (remote ASL3 nodes).
set -euo pipefail

PKG_DIR="${1:?usage: stage-remote.sh <debian-staging-dir> <version>}"
VERSION="${2:?usage: stage-remote.sh <debian-staging-dir> <version>}"
PROJECT_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SRC="${PROJECT_ROOT}/src/skywarnplus_remote"
LIB_DIR="/usr/lib/skywarnplus-remote"

rm -rf "${PKG_DIR}"
mkdir -p "${PKG_DIR}"

install -d -m 755 "${PKG_DIR}${LIB_DIR}/skywarnplus_remote"
install -m 644 "${SRC}"/*.py "${PKG_DIR}${LIB_DIR}/skywarnplus_remote/"
sed -i "s/^__version__ = .*/__version__ = \"${VERSION}\"/" \
  "${PKG_DIR}${LIB_DIR}/skywarnplus_remote/__init__.py"

write_entry_point() {
  local path="$1" module="$2"
  install -d -m 755 "$(dirname "${PKG_DIR}${path}")"
  cat >"${PKG_DIR}${path}" <<EOF
#!/usr/bin/python3 -IB
import sys

sys.path.insert(0, "${LIB_DIR}")
from skywarnplus_remote.${module} import main

sys.exit(main())
EOF
  chmod 755 "${PKG_DIR}${path}"
}

write_entry_point /usr/libexec/skywarnplus-remote/agent agent
write_entry_point /usr/libexec/skywarnplus-remote/asterisk-ctl asterisk_ctl
write_entry_point /usr/libexec/skywarnplus-remote/describe-request describe_request
write_entry_point /usr/sbin/skywarnplus-remote-authorize authorize
write_entry_point /usr/sbin/skywarnplus-remote-dtmf-conf dtmf_conf

install -d -m 755 "${PKG_DIR}/etc/skywarnplus-remote"
install -m 644 "${PROJECT_ROOT}/config/remote/agent.conf" "${PKG_DIR}/etc/skywarnplus-remote/agent.conf"

install -d -m 755 "${PKG_DIR}/etc/sudoers.d"
install -m 0440 "${PROJECT_ROOT}/debian/skywarnplus-remote.sudoers" \
  "${PKG_DIR}/etc/sudoers.d/skywarnplus-remote"

echo "Staged remote package under ${PKG_DIR}"
