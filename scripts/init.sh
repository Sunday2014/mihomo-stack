#!/usr/bin/env bash
# 首次部署初始化：
#   1. 没有 .env 就从 .env.example 复制一份
#   2. 没有 mihomo/config.yaml 就从 config.example.yaml 复制一份
#   3. 往 config.yaml 写入随机控制接口 secret；PROXY_AUTH=yes 时再写入随机代理密码
#   4. 可选：把 .env 里的第一条订阅写进 config.yaml
# 重复执行是安全的：已存在的值不会被覆盖。
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$PWD"
CFG_DIR="$ROOT/mihomo"
CFG="$CFG_DIR/config.yaml"

# ---------- 1. .env ----------
if [ ! -f .env ]; then
  cp .env.example .env
  echo "[init] 已创建 .env"
fi

# 读取 .env（只取我们认识的键，避免 source 任意内容）
getenv() {
  local key="$1"
  local val=""
  while IFS= read -r line; do
    line="${line%$'\r'}"
    case "$line" in
      "$key="*) val="${line#*=}" ;;
    esac
  done < .env
  printf '%s' "$val"
}

if [ -n "$(getenv SUBSCRIPTION_URL)" ] && ! command -v python3 >/dev/null 2>&1; then
  echo "[init] 错误: 写入订阅需要 python3，请先安装（apt install python3 / yum install python3）" >&2
  exit 1
fi

PANEL_PORT="$(getenv PANEL_PORT)"
PANEL_BIND="$(getenv PANEL_BIND)"
MIXED_PORT="$(getenv MIXED_PORT)"
PROXY_AUTH="$(getenv PROXY_AUTH)"
SUB_URL="$(getenv SUBSCRIPTION_URL)"
SUB_NAME="$(getenv SUBSCRIPTION_NAME)"
[ -n "$SUB_NAME" ] || SUB_NAME="airport1"

rand_hex() { od -An -N16 -tx1 /dev/urandom | tr -d ' \n'; }
rand_pw()  { LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 24; echo; }

# ---------- 2. config.yaml ----------
mkdir -p "$CFG_DIR/providers"
[ -f "$CFG_DIR/cache.db" ] || : > "$CFG_DIR/cache.db"
if [ ! -f "$CFG" ]; then
  if [ ! -f mihomo/config.example.yaml ]; then
    echo "[init] 错误: 找不到 mihomo/config.example.yaml（配置模板）。" >&2
    echo "       请确认是在仓库根目录运行，且模板文件未被删除；必要时重新 git clone。" >&2
    exit 1
  fi
  cp mihomo/config.example.yaml "$CFG"
  echo "[init] 已创建 mihomo/config.yaml"
fi

# ---------- 3. secret / 代理认证 ----------
if ! grep -Eq '^secret:\s*\S' "$CFG"; then
  SECRET="$(rand_hex)"
  # 写在 external-controller 行的后面（模板里该行已存在）
  if grep -q '^secret:' "$CFG"; then
    sed -i.bak "s|^secret:.*|secret: \"$SECRET\"|" "$CFG"
  else
    sed -i.bak "/^external-controller:/a secret: \"$SECRET\"" "$CFG"
  fi
  rm -f "$CFG.bak"
  echo "[init] 已生成控制接口 secret"
fi

if [ "$PROXY_AUTH" = "yes" ] && ! grep -Eq '^authentication:' "$CFG"; then
  PW="$(rand_pw)"
  sed -i.bak "/^skip-auth-prefixes:/i authentication:\n  - \"mihomo:$PW\"" "$CFG"
  rm -f "$CFG.bak"
  echo "[init] 已生成代理访问密码（用户名 mihomo），见 mihomo/config.yaml 的 authentication 段"
fi
# ---------- 4. 第一条订阅 ----------
if [ -n "$SUB_URL" ]; then
  if grep -q "^  $SUB_NAME:" "$CFG"; then
    echo "[init] 订阅 $SUB_NAME 已存在，跳过"
  else
    python3 - "$CFG" "$SUB_URL" "$SUB_NAME" <<'PY'
import sys, re
cfg, url, name = sys.argv[1], sys.argv[2], sys.argv[3]
t = open(cfg, encoding="utf-8").read()
block = ('proxy-providers:\n'
         '  %s:\n'
         '    type: http\n'
         '    url: "%s"\n'
         '    interval: 86400\n'
         '    path: ./providers/%s.yaml\n'
         '    health-check:\n'
         '      enable: true\n'
         '      url: https://cp.cloudflare.com/generate_204\n'
         '      interval: 3600\n'
         '      lazy: false\n') % (name, url.replace('"', '%22'), name)
t = re.sub(r'^proxy-providers:[ \t]*(\{\})?[ \t]*\n(?:[ \t]*\n)*',
           lambda m: block + "\n", t, count=1, flags=re.M)
# PROXY 组：填入 use 列表
t = re.sub(r'^(    )use: \[\][^\n]*$', lambda m: m.group(1) + "use:\n" + m.group(1) + "  - " + name, t, count=1, flags=re.M)
# AUTO 组：把 DIRECT 兜底换成 use 列表（已有订阅时不处理，面板会自己追加）
t = re.sub(r'^(    )proxies:\n\1  - DIRECT\n',
           lambda m: m.group(1) + "use:\n" + m.group(1) + "  - " + name + "\n", t, count=1, flags=re.M)
open(cfg, "w", encoding="utf-8").write(t)
PY
    echo "[init] 已写入订阅 $SUB_NAME"
  fi
fi

chmod 600 .env "$CFG" 2>/dev/null || true

# ---------- 完成 ----------
echo
echo "[init] 完成。接下来："
echo "  docker compose up -d"
echo "  面板: http://<设备IP>:${PANEL_PORT:-9091}"
if [ "$PANEL_BIND" = "127.0.0.1" ]; then
  echo "  （面板只监听本机，需经反向代理访问）"
fi
