#!/usr/bin/env bash
# 安装/更新 systemd 服务。需要 sudo。
#
# 路径与运行用户都从本脚本的位置和当前用户推导，clone 到哪都能用。
# 端口可覆盖：  PORT=9000 deploy/install.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# 用 sudo 跑本脚本时 $USER 是 root，真正该跑服务的是 SUDO_USER
RUN_USER="${SUDO_USER:-$USER}"
PORT="${PORT:-8080}"
TEMPLATE="$APP_DIR/deploy/picam.service.in"
UNIT=/etc/systemd/system/picam.service

if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
  echo "找不到 venv（$APP_DIR/.venv），请先执行：" >&2
  echo "  cd $APP_DIR" >&2
  echo "  python3 -m venv .venv" >&2
  echo "  .venv/bin/pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple" >&2
  exit 1
fi

if ! id -nG "$RUN_USER" | tr ' ' '\n' | grep -qx plugdev; then
  echo "警告：用户 $RUN_USER 不在 plugdev 组，服务可能没权限访问相机。" >&2
  echo "      修复：sudo usermod -aG plugdev $RUN_USER（需重新登录）" >&2
fi

# 旧服务会独占相机，必须先停掉。
# 注意 list-unit-files 在单元不存在时也返回 0，所以要看输出而不是退出码
if systemctl list-unit-files aircraft-camera.service 2>/dev/null \
    | grep -q '^aircraft-camera\.service'; then
  echo "==> 停用 aircraft-camera.service（与本服务争抢相机）"
  sudo systemctl disable --now aircraft-camera.service || true
fi

echo "==> 生成 $UNIT"
echo "    目录=$APP_DIR  用户=$RUN_USER  端口=$PORT"
sed -e "s|__APP_DIR__|$APP_DIR|g" \
    -e "s|__RUN_USER__|$RUN_USER|g" \
    -e "s|__PORT__|$PORT|g" \
    "$TEMPLATE" | sudo tee "$UNIT" >/dev/null
sudo chmod 644 "$UNIT"

sudo systemctl daemon-reload
sudo systemctl enable picam.service
sudo systemctl restart picam.service

sleep 6
sudo systemctl --no-pager --lines=15 status picam.service || true
echo
echo "==> 打开 http://$(hostname -I | awk '{print $1}'):$PORT"
