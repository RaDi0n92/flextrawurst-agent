#!/usr/bin/env bash
# Run only by the human VPS administrator, in their own trusted local terminal.
# Stores a dedicated inbox key in systemd's encrypted credential store.
# Does not touch existing MCP Python source, restart a service, or read any mail.
set -euo pipefail
umask 077
[[ ${EUID} -eq 0 ]] || { echo "Run locally as administrator."; exit 1; }
[[ -t 0 && -t 2 ]] || { echo "A local interactive terminal is required."; exit 1; }
name=atomicmail_guenther
dest=/etc/credstore.encrypted/atomicmail_guenther.cred
drop=/etc/systemd/system/vps-mcp.service.d/80-atomicmail-guenther.conf
[[ ! -e "$dest" && ! -e "$drop" ]] || { echo "Existing configuration found. No overwrite."; exit 1; }
command -v systemd-creds >/dev/null
systemctl cat vps-mcp.service >/dev/null
printf 'Only use the API key from the Connect dialog for guenther@atomicmail.ai.\n'
printf 'Do not enter a password or one-time confirmation code.\n'
read -r -s -p 'Guenther inbox API key: ' key
printf '\n'
[[ -n "$key" && ! "$key" =~ [[:space:]] && ${#key} -le 1024 ]] || { unset key; echo "Invalid input."; exit 1; }
install -d -m 0700 /etc/credstore.encrypted
install -d -m 0755 /etc/systemd/system/vps-mcp.service.d
printf '%s' "$key" | systemd-creds encrypt --name="$name" - "$dest"
unset key
chmod 0600 "$dest"
( set -o noclobber; printf '[Service]\nLoadCredentialEncrypted=atomicmail_guenther:/etc/credstore.encrypted/atomicmail_guenther.cred\n' > "$drop" )
chmod 0644 "$drop"
echo "Dedicated encrypted credential configured. No service restart performed."
echo "Registration patch and service restart must be reviewed separately."
