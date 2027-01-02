#!/bin/sh
# Runs on the device, once, at the end of its boot: installs the agent with install.sh, and checks what
# the installer refuses, keeps and removes. run.sh reads the results, and the token, from the console.
cd /root/agent || exit 1
BIN=/usr/local/bin/vm-agent
ETC=/etc/vm-agent
ok() { # name, then a command that must succeed
  name=$1; shift
  if "$@" >/tmp/out 2>&1; then echo "[PASS] installer: $name"; else echo "[FAIL] installer: $name"; cat /tmp/out; fi
}
refused() { # name, words of the message, then the options
  name=$1 words=$2; shift 2
  if sh install.sh "$@" >/tmp/out 2>&1; then echo "[FAIL] installer: $name: it was accepted"
  elif grep -q -- "$words" /tmp/out && [ ! -e $BIN ] && [ ! -e $ETC ]; then echo "[PASS] installer: $name"
  else echo "[FAIL] installer: $name"; cat /tmp/out; fi
}
running() { n=0; until pidof vm-agent >/dev/null; do n=$((n + 1)); [ $n -lt 15 ] || return 1; sleep 1; done; }
stopped() { n=0; while pidof vm-agent >/dev/null; do n=$((n + 1)); [ $n -lt 15 ] || return 1; sleep 1; done; }
NET="--listen 192.168.1.1:8765 --tls-names 127.0.0.1"

refused "without --full-control it says what to do, and changes nothing" "--full-control" $NET
printf '#!/bin/sh\nexit 0\n' > /usr/sbin/useradd && chmod 755 /usr/sbin/useradd
refused "without --full-control it is refused where useradd exists too" "--full-control" $NET
rm /usr/sbin/useradd
refused "the console's port is refused" "login console" --full-control --serial /dev/ttyS0

# A device whose clock starts in 1970. The host must accept the certificate that is made now.
now=$(date +%s); date -s @86400 >/dev/null
ok "first install, with the clock in 1970" sh install.sh --full-control $NET --serial /dev/ttyS1
date -s "@$now" >/dev/null
ok "the agent runs" running
ok "it starts at boot" test -e /etc/rc.d/S95vm-agent

sum=$(sha256sum < $ETC/token)
ok "an upgrade needs no --full-control" sh install.sh
ok "the agent runs after the upgrade" running
ok "the upgrade keeps the token" [ "$(sha256sum < $ETC/token)" = "$sum" ]

# No room for a second copy of the binary.
/etc/init.d/vm-agent stop; stopped
mkdir /tmp/keep && mv $BIN /tmp/keep/ && mount -t tmpfs -o size=12m tmpfs /usr/local/bin && cp /tmp/keep/vm-agent $BIN
if sh install.sh >/tmp/refusal 2>&1; then echo "[FAIL] installer: an upgrade without room was accepted"; else
  ok "an upgrade without room keeps the old agent, and leaves nothing" sh -c "cat /tmp/refusal; grep -q 'there is room' /tmp/refusal && cmp $BIN /tmp/keep/vm-agent && [ ! -e $BIN.new ]"
fi
umount /usr/local/bin; mv /tmp/keep/vm-agent $BIN

ok "uninstall" sh install.sh --uninstall
ok "uninstall stops the agent and removes its files" sh -c "! pidof vm-agent && [ ! -e $BIN ] && [ ! -e /etc/init.d/vm-agent ] && [ ! -e /etc/rc.d/S95vm-agent ] && [ -e $ETC/token ]"
ok "install again, with the config that was kept" sh install.sh --full-control
running
echo "TOKEN $(cat $ETC/token)"
sed 's/^/CERT /' $ETC/cert.pem
echo "DEVICE READY"
