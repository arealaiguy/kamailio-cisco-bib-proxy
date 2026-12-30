#!/bin/sh
# Render the config, the CUCM allowlist and the recorder list, then start Kamailio.
#   BIB_PROXY_ADVERTISE            host:port CUCM and the recorder reach this proxy on
#   BIB_PROXY_CUCM_SOURCES         every CUCM node's IPv4 address, comma separated
#   BIB_PROXY_RECORDERS            host:port of each BIB recorder, preferred first
#   BIB_PROXY_LISTEN               optional, default 0.0.0.0:5060
#   BIB_PROXY_RTPENGINE            optional, host:port of rtpengine's ng socket; when set, RTP
#                                  passes through that rtpengine on its way to the recorder
#   BIB_PROXY_FORK_URL             optional, tap receiver base URL; when set, fork_agent.py
#                                  subscribes a copy of each rtpengine call to it
#   BIB_PROXY_FORK_TOKEN           optional, bearer token for the tap receiver
#   BIB_PROXY_FORK_TRANSCODE_PCMU  optional, set to 1 to transcode forked copies to PCMU
set -eu
HERE=${BIB_PROXY_HOME:-/opt/bib-proxy}
ADVERTISE=${BIB_PROXY_ADVERTISE:?set host:port}
SOURCES=${BIB_PROXY_CUCM_SOURCES:?set the CUCM addresses}
RECORDERS=${BIB_PROXY_RECORDERS:?set host:port of each recorder}
LISTEN=${BIB_PROXY_LISTEN:-0.0.0.0:5060}
RTPENGINE=${BIB_PROXY_RTPENGINE:-}

for value in "$ADVERTISE" "$LISTEN" $RTPENGINE $(printf '%s' "$RECORDERS" | tr ',' ' '); do
  if ! printf '%s\n' "$value" | grep -Eq '^[A-Za-z0-9.-]+:[0-9]{1,5}$'; then
    echo "bib-proxy: an address is not host:port" >&2
    exit 1
  fi
done

: > /etc/kamailio/permissions.list
for source in $(printf '%s' "$SOURCES" | tr ',' ' '); do
  # Kamailio 5.6 answers 403 to an address that only a subnet entry covers.
  if ! printf '%s\n' "$source" | grep -Eq '^[0-9]+(\.[0-9]+){3}$'; then
    echo "bib-proxy: a CUCM source is not a single IPv4 address; list each node" >&2
    exit 1
  fi
  echo "1 $source" >> /etc/kamailio/permissions.list
done

priority=100
: > /etc/kamailio/dispatcher.list
for recorder in $(printf '%s' "$RECORDERS" | tr ',' ' '); do
  echo "1 sip:$recorder;transport=tcp 0 $priority" >> /etc/kamailio/dispatcher.list
  priority=$((priority - 1))
done

sed -e "s|__LISTEN__|$LISTEN|g" -e "s|__ADVERTISE__|$ADVERTISE|g" \
  -e "s|__RTPENGINE__|$RTPENGINE|g" "$HERE/kamailio.cfg" > /etc/kamailio/kamailio.cfg
set --
if [ -n "$RTPENGINE" ]; then
  set -- -A WITH_RTPENGINE
fi
FORK_URL=${BIB_PROXY_FORK_URL:-}
if [ -n "$FORK_URL" ]; then
  FORK_TAP_URL=$FORK_URL FORK_NG=${RTPENGINE:-127.0.0.1:2223} \
    FORK_TAP_TOKEN=${BIB_PROXY_FORK_TOKEN:-} \
    FORK_TRANSCODE_PCMU=${BIB_PROXY_FORK_TRANSCODE_PCMU:-} \
    FORK_START_EPOCH=$(date +%s) \
    setsid python3 "$HERE/fork_agent.py" < /dev/null &
fi
kamailio -c "$@" -f /etc/kamailio/kamailio.cfg
exec kamailio -DD -E "$@" -f /etc/kamailio/kamailio.cfg
