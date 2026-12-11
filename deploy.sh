#!/usr/bin/env bash
# 一键部署：初始化配置 -> 构建并启动 -> 等待就绪 -> 打印访问方式
# 用法:  bash deploy.sh          （首次）
#        bash deploy.sh up       # 修改 .env 后重新应用
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x scripts/init.sh ] && [ "$(id -u)" != "0" ]; then :; fi
bash scripts/init.sh

if docker compose version >/dev/null 2>&1; then
  DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  DC="docker-compose"
else
  echo "未找到 docker compose，请先安装 Docker（https://docs.docker.com/engine/install/）" >&2
  exit 1
fi

echo
echo "[deploy] 构建并启动…"
$DC up -d --build

# 等待面板就绪（最多 60 秒）
PORT="$(sed -n 's/^PANEL_PORT=//p' .env | tr -d '\r')"
[ -n "$PORT" ] || PORT=9091
for _ in $(seq 1 60); do
  if curl -fsS -o /dev/null "http://127.0.0.1:${PORT}/api/health" 2>/dev/null; then READY=1; break; fi
  sleep 1
done

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
if [ "${READY:-0}" = "1" ]; then
  echo "[deploy] 完成 ✅"
else
  echo "[deploy] 面板 60 秒内未就绪，请查看日志: $DC logs mihomo panel" >&2
  exit 1
fi
echo "  面板地址:  http://${IP:-<设备IP>}:${PORT}"
PANEL_KEY="$(sed -n 's/^\(PANEL_[a-z]*\)=.*/\1/p' .env | head -1)"
PANEL_VAL="$(sed -n "s/^${PANEL_KEY}=//p" .env | tr -d '\r')"
if [ -n "$PANEL_VAL" ]; then
  echo "  面板密码:  见 .env 里的 ${PANEL_KEY}"
else
  echo "  面板密码:  未设置（.env 里 ${PANEL_KEY} 留空 = 无需密码）"
fi
echo "  代理地址:  http://${IP:-<设备IP>}:$(sed -n 's/^MIXED_PORT=//p' .env | tr -d '\r' | grep . || echo 7897)"
if grep -q '^authentication:' mihomo/config.yaml; then
  echo "  代理密码:  见 mihomo/config.yaml 的 authentication（用户名 mihomo）"
fi
echo "  下一步:    浏览器打开面板 -> 「订阅管理」-> 粘贴机场订阅链接"
