# fpk 打包骨架

这个目录是可直接交给 `fnpack` 的飞牛应用工程，**不含运行时代码**（`app/r1screen.py`、`app/vendor/` 由 `build.sh` 从仓库根目录同步进来，避免 7MB 冗余）。

```
fpk/
├── manifest              # 应用身份（key=value，等号两侧不能有空格）
├── ICON.PNG              # 64×64
├── ICON_256.PNG          # 256×256
├── cmd/                  # 生命周期脚本，退出码 0=成功/运行中 1=失败 3=未运行
│   ├── main              # start|stop|status
│   ├── install_init / install_callback
│   ├── upgrade_init / upgrade_callback
│   ├── uninstall_init / uninstall_callback
│   └── config_init / config_callback
├── config/
│   ├── privilege         # run-as: root（要写 /dev/fb0 与 /sys/class/backlight）
│   └── resource          # 无共享目录需求
├── wizard/
│   ├── install           # 安装说明
│   └── uninstall         # 保留/删除数据
├── app/
│   └── ui/
│       ├── config        # 桌面入口（.url 下 key 以 appname 前缀命名）
│       └── images/       # icon-64.png / icon-256.png
└── build.sh              # 同步代码 + chmod + fnpack build
```

## 打包步骤

```bash
# 1) 申请开发者证书：https://developer.fnnas.com/console 完成实名认证
openssl req -new -newkey rsa:2048 -nodes -keyout developer.key -out developer.csr \
  -subj "/CN=fnOS Development/O=fnOS/OU=P1"
# 上传 developer.csr，下载 developer.crt

# 2) 导入证书（私钥自己保管，不要提交到仓库）
fnpack cert import -key ./developer.key -crt ./developer.crt
fnpack cert status

# 3) 打包
cd fpk && sh build.sh
```

## 注意事项

- **未签名 / 自签名的 fpk 无法通过应用中心安装**：应用中心会校验 `signature`，且证书必须由飞牛 App Center CA 签发。所以自签只能在开发环境用，正式分发必须走上面的证书流程。
- `run-as: root` 是这台机器的硬要求（写帧缓冲与背光需要 root）。飞牛对 root 权限应用有额外审核，审核未过时建议：SSH 用 `install.sh` 安装，或放到社区第三方商店（如 FN软仓）分发。
- `cmd/main` 启动时会主动 `systemctl stop r1screen`，避免与用 `install.sh` 装的 systemd 服务抢同一块屏。
- 端口 8686 由 `manifest` 的 `service_port` 申请，飞牛通过 `TRIM_SERVICE_PORT` 注入；首次启动会把它写进 `etc/config.json`。
- 卸载默认保留 `var/`（含配置与天气缓存），重装即可续用。
