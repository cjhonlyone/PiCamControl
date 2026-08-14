#!/usr/bin/env bash
# 安装/更新 systemd 服务。需要 sudo。
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
UNIT=/etc/systemd/system/picam.service

if [[ ! -x /home/ubuntu/PiCamControl/.venv/bin/python ]]; then
  echo "找不到 venv，请先执行：" >&2
  echo "  python3 -m venv .venv" >&2
  echo "  .venv/bin/pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple" >&2
  exit 1
fi

# 旧服务会独占相机，必须先停掉
if systemctl list-unit-files aircraft-camera.service >/dev/null 2>&1; then
  echo "==> 停用 aircraft-camera.service（与本服务争抢相机）"
  sudo systemctl disable --now aircraft-camera.service || true
fi

echo "==> 安装 $UNIT"
sudo install -m 644 "$HERE/picam.service" "$UNIT"
sudo systemctl daemon-reload
sudo systemctl enable picam.service
sudo systemctl restart picam.service

sleep 6
sudo systemctl --no-pager --lines=15 status picam.service || true
echo
echo "==> 打开 http://$(hostname -I | awk '{print $1}'):8080"
