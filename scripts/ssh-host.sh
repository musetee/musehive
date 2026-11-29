#!/usr/bin/env bash
# SSH for a host (docs/remote.md): keys only, on 127.0.0.1:<port> only, so the
# network around the computer cannot reach it; Tailscale passes the port on (tailscale serve). Port 22 is not opened.
# Run it in your own terminal: it asks for your sudo password, which the setup page never takes.
#
#   bash ssh-host.sh [port]      port 2222 when left out
#
# The settings go in before openssh-server is installed, so it is never there with port 22 open. Run again: a file
# that says the same is left as it is; one that says something else is not touched, and it stops and says so.
# It never adds a key: you add the other computer's .pub line to ~/.ssh/authorized_keys (docs/remote.md, step 4).
# Tests: MUSEHIVE_ETC instead of /etc, SUDO for sudo, SSHD for the sshd program.
set -eu
port=${1:-2222}
case "$port" in ''|*[!0-9]*) echo "the port is a number"; exit 1;; esac
[ "$port" -ge 1024 ] && [ "$port" -le 65535 ] || { echo "the port is 1024 to 65535"; exit 1; }
etc=${MUSEHIVE_ETC:-/etc}
sudo=${SUDO-sudo}
[ "$(id -u)" = 0 ] && sudo=
file="$etc/ssh/sshd_config.d/10-musehive.conf"
# A host set up before the rename keeps its file, so the settings are never written twice.
legacy="$etc/ssh/sshd_config.d/10-agent-console.conf"
[ -e "$legacy" ] && file=$legacy
user=$(id -un)
want=$(printf 'Port %s\nListenAddress 127.0.0.1\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\nAllowUsers %s\n' "$port" "$user")
changed=

if [ -e "$file" ]; then
    if [ "$(cat "$file")" = "$want" ]; then
        echo "$file says this already: left as it is"
    else
        echo "$file is there and says something else. It is left as it is; this is what it would say:"
        printf '%s\n' "$want"
        echo "To use these settings, move that file away yourself and run this again."
        exit 1
    fi
else
    $sudo mkdir -p "$etc/ssh/sshd_config.d"
    printf '%s\n' "$want" | $sudo tee "$file" >/dev/null
    echo "wrote $file"
    changed=1
fi

sshd=${SSHD:-$(command -v sshd || echo /usr/sbin/sshd)}
if [ ! -x "$sshd" ]; then
    $sudo apt-get update
    $sudo apt-get install -y openssh-server
    sshd=${SSHD:-/usr/sbin/sshd}
    changed=1
fi
$sudo "$sshd" -t
if [ -n "$changed" ]; then
    $sudo systemctl daemon-reload
    $sudo systemctl restart ssh.socket
fi
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
[ -e "$HOME/.ssh/authorized_keys" ] || { : > "$HOME/.ssh/authorized_keys"; chmod 600 "$HOME/.ssh/authorized_keys"; }
echo "Listening (want only 127.0.0.1:$port, no :22):"
ss -ltn 2>/dev/null | grep -E ":(22|$port) " || echo "nothing yet on 22 or $port"
