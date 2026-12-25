#!/bin/sh
# Copies OpenCall's Asterisk files into place and fills in what .env already says,
# so the token and passwords are written in one place only.
set -eu
CONF=/etc/asterisk
for f in /opt/opencall/*.conf; do
  [ -e "$f" ] && cp "$f" "$CONF/"
done

# set KEY VALUE FILE: replaces the value of "KEY=" or "key = " lines (keeping comments out).
set_value() {
  [ -n "$2" ] || return 0
  value=$(printf '%s' "$2" | sed 's/[|&\\]/\\&/g')
  sed -i -E "s|^([[:space:]]*$1[[:space:]]*=[[:space:]]*)[^;]*|\1$value|" "$3"
}

set_value OPENCALL_HTTP "${OPENCALL_HTTP:-}" "$CONF/extensions.conf"
set_value OPENCALL_AUDIOSOCKET "${OPENCALL_AUDIOSOCKET:-}" "$CONF/extensions.conf"
set_value OPENCALL_TOKEN "${OPENCALL_API_TOKEN:-}" "$CONF/extensions.conf"
set_value password "${OPENCALL_ASTERISK_ARI_PASSWORD:-}" "$CONF/ari.conf"
set_value secret "${OPENCALL_ASTERISK_AMI_PASSWORD:-}" "$CONF/manager.conf"
set_value data "${QUECTEL_DATA_PORT:-}" "$CONF/quectel.conf"
set_value audio "${QUECTEL_AUDIO_PORT:-}" "$CONF/quectel.conf"

exec asterisk -f -vvv -C "$CONF/asterisk.conf" "$@"
