#!/bin/bash
set -euo pipefail

APP_NAME="select-ai-analyzer"
SOURCE_REPO_URL="${source_repo_url}"
VIEWER_SSH_PUBLIC_KEY="${viewer_ssh_public_key}"
EXECUTOR_SSH_CIDR="${executor_ssh_cidr}"
VIEWER_SSH_CIDR="${viewer_ssh_cidr}"
SOURCE_COMMIT_SHA="${source_commit_sha}"
SOURCE_DIR="/opt/cloudtechnext/select-ai-analyzer"
RUNTIME_DIR="/opt/cloudtechnext/select-ai-analyzer-runtime"
LOCAL_IMAGE="select-ai-analyzer:cloudtechnext"

retry() {
  local attempts="$1"
  shift
  local delay=10
  local attempt
  for attempt in $(seq 1 "$attempts"); do
    if "$@"; then
      return 0
    fi
    if [ "$attempt" -eq "$attempts" ]; then
      return 1
    fi
    echo "Command failed on attempt $attempt/$attempts: $*"
    echo "Retrying in $delay seconds..."
    sleep "$delay"
    if [ "$delay" -lt 60 ]; then
      delay=$((delay * 2))
    fi
  done
}

dnf -y makecache
dnf -y install dnf-plugins-core firewalld curl git
dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
dnf -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

systemctl enable --now docker
usermod -aG docker opc
systemctl enable --now firewalld
for service in ssh http https; do
  if firewall-cmd --permanent --query-service="$service" >/dev/null; then
    firewall-cmd --permanent --remove-service="$service"
  fi
done
for source in "$EXECUTOR_SSH_CIDR" "$VIEWER_SSH_CIDR"; do
  firewall-cmd --permanent --add-rich-rule="rule family=ipv4 source address=$source service name=ssh accept"
done
firewall-cmd --reload

useradd --create-home --shell /bin/bash analyzer-view
install -d -m 0700 -o analyzer-view -g analyzer-view /home/analyzer-view/.ssh
printf 'from="%s",restrict,port-forwarding %s\n' "$VIEWER_SSH_CIDR" "$VIEWER_SSH_PUBLIC_KEY" >/home/analyzer-view/.ssh/authorized_keys
chown analyzer-view:analyzer-view /home/analyzer-view/.ssh/authorized_keys
chmod 0600 /home/analyzer-view/.ssh/authorized_keys
restorecon -RF /home/analyzer-view/.ssh
# Place the Match block last so it cannot affect global configuration.
cat >>/etc/ssh/sshd_config <<'SSHD'
Match User analyzer-view
    AuthenticationMethods publickey
    AllowTcpForwarding local
    PermitOpen 127.0.0.1:8080
    ForceCommand /bin/false
SSHD
sshd -t
systemctl reload sshd

mkdir -p "$(dirname "$SOURCE_DIR")"
git init --quiet "$SOURCE_DIR"
git -C "$SOURCE_DIR" remote add origin "$SOURCE_REPO_URL"
retry 3 git -C "$SOURCE_DIR" fetch --depth=1 origin "$SOURCE_COMMIT_SHA"
git -C "$SOURCE_DIR" checkout --detach FETCH_HEAD
test "$(git -C "$SOURCE_DIR" rev-parse HEAD)" = "$SOURCE_COMMIT_SHA"
install -d -m 0700 -o opc -g opc "$RUNTIME_DIR" \
  "$RUNTIME_DIR/data" "$RUNTIME_DIR/wallet" "$RUNTIME_DIR/keys" "$RUNTIME_DIR/logs"

retry 3 bash "$SOURCE_DIR/scripts/build_deploy_image.sh" "$SOURCE_COMMIT_SHA" "$LOCAL_IMAGE"
docker rm -f "$APP_NAME" >/dev/null 2>&1 || true
docker run -d \
  --platform linux/amd64 \
  --name "$APP_NAME" \
  --restart unless-stopped \
  -e ANALYZER_MANAGED_SETUP=1 \
  -e TRACE=0 \
  -p 127.0.0.1:8080:80 \
  -v "$RUNTIME_DIR/data:/app/apps/backend/data:Z" \
  -v "$RUNTIME_DIR/wallet:/app/apps/backend/wallet:Z" \
  -v "$RUNTIME_DIR/keys:/app/apps/backend/keys:Z" \
  -v "$RUNTIME_DIR/logs:/app/apps/backend/logs:Z" \
  "$LOCAL_IMAGE"

for attempt in $(seq 1 60); do
  if curl --fail --silent http://127.0.0.1:8080/api/health >/dev/null; then
    break
  fi
  if [ "$attempt" -eq 60 ]; then
    exit 1
  fi
  sleep 5
done

cat >/home/opc/startup_info.txt <<'INFO'
Select AI Analyzer container is responding. Application setup is pending.

Application: http://127.0.0.1:8080 through the viewer SSH tunnel.
Container: select-ai-analyzer
Source: https://github.com/jgangini/select-ai-analyzer

Setup flow: waiting for CloudTechNext automation to configure APP_AGENT, wallet, Object Storage, Generative AI and SQL installation.
Persistent runtime: /opt/cloudtechnext/select-ai-analyzer-runtime

Useful commands:
  docker ps
  docker logs select-ai-analyzer
  sudo journalctl -u docker --no-pager
INFO

chown opc:opc /home/opc/startup_info.txt

install -d -m 0700 -o opc -g opc /home/opc/ctn-bootstrap /home/opc/ctn-bootstrap/incoming
cat >/etc/tmpfiles.d/select-ai-analyzer.conf <<'TMPFILES'
e /home/opc/ctn-bootstrap/incoming 0700 opc opc 5min
TMPFILES
cat >/etc/systemd/system/select-ai-analyzer-inbox-cleanup.service <<'UNIT'
[Service]
Type=oneshot
ExecStart=/usr/bin/systemd-tmpfiles --clean /etc/tmpfiles.d/select-ai-analyzer.conf
UNIT
cat >/etc/systemd/system/select-ai-analyzer-inbox-cleanup.timer <<'UNIT'
[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=1s

[Install]
WantedBy=timers.target
UNIT
cat >/etc/systemd/system/select-ai-analyzer-bootstrap.service <<'UNIT'
[Unit]
Description=Configure Select AI Analyzer
Requires=docker.service
After=docker.service
StartLimitIntervalSec=60s
StartLimitBurst=4

[Service]
Type=oneshot
User=opc
Group=opc
UMask=0077
ExecStart=/bin/bash /opt/cloudtechnext/select-ai-analyzer/terraform/templatefile/configure_app.sh
RestartForceExitStatus=75
RestartSec=5s
TimeoutStartSec=25min
TimeoutStopSec=1min
UNIT
cat >/etc/systemd/system/select-ai-analyzer-bootstrap.path <<'UNIT'
[Unit]
Description=Watch for the private Select AI Analyzer setup payload

[Path]
PathExists=/home/opc/ctn-bootstrap/payload.json
Unit=select-ai-analyzer-bootstrap.service

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now select-ai-analyzer-bootstrap.path select-ai-analyzer-inbox-cleanup.timer

# The hook reads these public keys from OCI's authenticated serial console.
host_keys=$(sshd -T | awk '$1 == "hostkey" {print $2}')
published_keys=0
printf '\n' >/dev/ttyS0
while IFS= read -r host_key; do
  if [ ! -f "$host_key" ]; then
    continue
  fi
  public_key=$(ssh-keygen -y -f "$host_key" | awk '{print $2}')
  test -n "$public_key"
  printf 'CTN_ANALYZER_HOST_KEY %s\n' "$public_key" >/dev/ttyS0
  published_keys=$((published_keys + 1))
done <<<"$host_keys"
test "$published_keys" -gt 0

mkdir -p /var/local
touch /var/local/userdata.done
cat /home/opc/startup_info.txt
