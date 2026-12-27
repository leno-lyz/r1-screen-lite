#!/bin/sh
# ==========================================================================
# R1 Screen Lite 安装脚本（飞牛 OS / Debian 12，x86_64）
#   用法：  sudo sh install.sh            # 安装并启动
#           sudo sh install.sh --status   # 查看运行状态与日志
#           sudo sh install.sh --uninstall # 卸载
# 说明：纯 Python 实现，只写帧缓冲 + 背光 + hwmon，不联网、不需要激活。
# ==========================================================================
set -eu

APP_DIR="/opt/r1screen"
CFG_DIR="/etc/r1screen"
STATE_DIR="/var/lib/r1screen"
UNIT="/etc/systemd/system/r1screen.service"
SERVICE="r1screen"

SRC_DIR=$(cd "$(dirname "$0")" && pwd)

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[警告]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[错误]\033[0m %s\n' "$*" >&2; exit 1; }

need_root() {
    [ "$(id -u)" -eq 0 ] || die "请用 sudo 运行：sudo sh $0"
}

action_status() {
    systemctl status "$SERVICE" --no-pager -l || true
    echo
    echo "---- 最近日志 ----"
    journalctl -u "$SERVICE" -n 30 --no-pager || true
    echo
    echo "---- Web 控制台 ----"
    for ip in $(hostname -I 2>/dev/null); do
        case "$ip" in *:*) continue;; esac
        echo "  http://$ip:8686"
    done
}

action_uninstall() {
    need_root
    say "停止并删除服务"
    systemctl disable --now "$SERVICE" >/dev/null 2>&1 || true
    rm -f "$UNIT"
    systemctl daemon-reload || true
    rm -rf "$APP_DIR"
    say "已卸载。配置文件保留在 $CFG_DIR（删除可彻底清理）"
}

case "${1:-}" in
    --status|-s)  action_status; exit 0 ;;
    --uninstall)  action_uninstall; exit 0 ;;
    ""|--install) : ;;
    *) die "未知参数：$1（可用：--status / --uninstall）" ;;
esac

need_root

# ---------------------------------------------------------------- 1. 环境检查
say "检查 Python 与目录"
PYTHON=$(command -v python3 || true)
[ -n "$PYTHON" ] || die "未找到 python3"
"$PYTHON" - <<'PY' || die "Python 版本过低（需要 3.8+）"
import sys
sys.exit(0 if sys.version_info >= (3, 8) else 1)
PY

ARCH=$(uname -m)
VENDOR_SRC=""
for cand in "$ARCH" "x86_64" "aarch64"; do
    if [ -d "$SRC_DIR/vendor/$cand/PIL" ]; then
        VENDOR_SRC="$SRC_DIR/vendor/$cand"
        break
    fi
done

# ---------------------------------------------------------------- 2. 复制文件
say "安装到 $APP_DIR"
mkdir -p "$APP_DIR" "$CFG_DIR" "$STATE_DIR"
cp -f "$SRC_DIR/r1screen/r1screen.py" "$APP_DIR/r1screen.py"
if [ -n "$VENDOR_SRC" ]; then
    rm -rf "$APP_DIR/vendor"
    mkdir -p "$APP_DIR/vendor"
    cp -a "$VENDOR_SRC/." "$APP_DIR/vendor/"
fi
chmod 755 "$APP_DIR/r1screen.py"
chmod 750 "$CFG_DIR" "$STATE_DIR"

# ---------------------------------------------------------------- 3. Pillow
say "检查 Pillow（图像库）"
PIL_OK=0
if PYTHONPATH="$APP_DIR/vendor" "$PYTHON" -c "import PIL" >/dev/null 2>&1; then
    PIL_OK=1
    say "使用随包预置的 Pillow"
elif "$PYTHON" -c "import PIL" >/dev/null 2>&1; then
    PIL_OK=1
    say "使用系统自带 Pillow"
else
    say "尝试安装 python3-pil"
    if command -v apt-get >/dev/null 2>&1; then
        apt-get install -y --no-install-recommends python3-pil >/dev/null 2>&1 || true
    fi
    if "$PYTHON" -c "import PIL" >/dev/null 2>&1; then
        PIL_OK=1
    elif PYTHONPATH="$APP_DIR/vendor" "$PYTHON" -m pip install --no-cache-dir pillow >/dev/null 2>&1; then
        PIL_OK=1
    fi
fi
if [ "$PIL_OK" -ne 1 ]; then
    warn "Pillow 不可用：前屏将无法绘制（Web 控制台仍可访问）。"
    warn "联外网时执行：sudo apt install -y python3-pil  ，然后 systemctl restart $SERVICE"
fi

# 中文字体（没有就自动用英文界面，不影响运行）
if [ -z "$(ls /usr/share/fonts/truetype/wqy 2>/dev/null)" ]; then
    command -v apt-get >/dev/null 2>&1 && \
        apt-get install -y --no-install-recommends fonts-wqy-microhei >/dev/null 2>&1 || true
fi

# ---------------------------------------------------------------- 4. 服务
say "写入 systemd 服务"
cat > "$UNIT" <<EOF
[Unit]
Description=R1 Screen Lite - Hikvision R1 front panel monitor
Documentation=file://$APP_DIR/r1screen.py
After=network.target

[Service]
Type=simple
ExecStart=$PYTHON $APP_DIR/r1screen.py
Environment=PYTHONPATH=$APP_DIR/vendor
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=5
KillSignal=SIGTERM
TimeoutStopSec=10

[Install]
WantedBy=multi-user.target
EOF
chmod 644 "$UNIT"

# ---------------------------------------------------------------- 5. 启动
say "启动服务"
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1 || true
systemctl restart "$SERVICE" || true
sleep 2

echo
if systemctl is-active --quiet "$SERVICE"; then
    say "已启动：$SERVICE"
else
    warn "服务未处于运行状态，查看日志：journalctl -u $SERVICE -n 40 --no-pager"
fi
echo
echo "---- 访问 Web 控制台 ----"
for ip in $(hostname -I 2>/dev/null); do
    case "$ip" in *:*) continue;; esac
    echo "  http://$ip:8686"
done
echo
echo "常用命令："
echo "  sudo sh $0 --status                  查看状态"
echo "  journalctl -u $SERVICE -f           实时日志"
echo "  sudo systemctl restart $SERVICE     重启"
echo "  sudo sh $0 --uninstall              卸载"
echo
echo "提示：如仍装有第三方 r1-panel，请先在其应用中心停用，避免两个程序抢同一块屏。"
