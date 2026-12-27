# R1 Screen Lite

海康威视 **R1**（飞牛 fnOS / 工作模式 NAS）**前面板小屏监控程序**，免激活、无厂商服务依赖、单文件 Python 实现。

> 前屏规格：376×960 MIPI-DSI 面板、`/dev/fb0` 32bpp BGRX、stride 1536（384 像素对齐）。
> 直接整帧 `pwrite` 到帧缓冲，用 `/sys/class/backlight` 调亮度。

| 状态总览 | 存储 | 网络 | 天气 |
|---|---|---|---|
| ![](docs/1-overview.png) | ![](docs/2-storage.png) | ![](docs/3-network.png) | ![](docs/4-weather.png) |

## 特性

- **免激活**：不需要授权码、不联网校验、不读任何授权文件
- **四页界面**：状态总览 / 存储 / 网络 / 天气，点击或左右滑动翻页（触摸即唤醒，延迟约 40ms）
- **触摸手势**：点击屏幕右侧 2/3 → 下一页，点击左侧 1/3 → 上一页；左滑下一页、右滑上一页
- **真实硬件数据**：`coretemp` CPU 温度、`nvme`/`drivetemp` 硬盘温度、`/proc` 网络速率与负载、`statvfs` 存储卷用量
- **天气页**：中国天气网为主源（中文现象、AQI、日出日落）＋ open-meteo 备用，失败时沿用缓存；自动生成「明天带伞 / 降温 / 温差 / 空气质量」提醒
- **四套主题**：极光青 / 深空紫 / 石墨灰 / 暮色橙，渐变背景 + 柔光 + 描边卡片
- **Web 控制台**（默认 8686）：手机浏览器切换页面、换主题、调亮度、设夜间亮度与翻页间隔
- **降级容错**：没有帧缓冲、没有 Pillow、没有中文字体都不崩，只降级不退出

## 触摸支持与手感调优

R1 的触摸控制器是 **CST0836**（I2C，`/dev/input/event*`），上报的是 **MT-B 多点协议**：
`ABS_MT_SLOT` + `ABS_MT_TRACKING_ID` + `ABS_MT_POSITION_X/Y`，坐标范围正好就是面板像素
（X 0–376、Y 0–960，无需换算），而且**不发送 `BTN_TOUCH`**。

这点非常关键：只监听 `BTN_TOUCH` 的旧写法会漏掉几乎全部点击，看起来就像“屏幕不灵敏、点了没反应”。

现在的实现：

- 自动扫描 `/sys/class/input/*/device/capabilities/abs`，凡是能力位图里带 `ABS_MT_POSITION_X` 的设备都接进来（不用手写设备号）
- `MT-B` 逐 slot 解析，按下看 `TRACKING_ID ≥ 0`、抬起看 `-1`；也兼容「坐标先到、TRACKING_ID 后到」的上报顺序，并保留 `BTN_TOUCH` 兜底
- 判定：横向位移 ≥ 42px 且明显大于纵向 → 滑动；否则算点击
- **事件驱动重绘**：触摸线程一有手势就置脏标记唤醒主循环，不再等 `interval` 到点，实测从触摸到画面更新约 40ms（换页判定 <5ms）

自检命令（在 NAS 上）：

```bash
sudo PYTHONPATH=/opt/r1screen/vendor python3 /opt/r1screen/r1screen.py --probe          # 硬件自检，列出触摸设备
sudo PYTHONPATH=/opt/r1screen/vendor python3 /opt/r1screen/r1screen.py --touch-probe     # 实时打印 15 秒手势，边点边看
```

想在真机上做无人值守的回归测试，可以用 `uinput` 造一个虚拟触摸设备注入手势（见 `tests/`）。

## 快速开始（SSH，一条命令）

在 NAS 上开 SSH（飞牛：设置 → SSH），用 `admin` 登录后直接执行：

```bash
curl -L -o r1.tar.gz https://github.com/leno-lyz/r1-screen-lite/releases/download/v1.3.0/r1screen-lite-1.3.0-x86.tar.gz
mkdir -p ~/r1 && tar -xzf r1.tar.gz -C ~/r1
cd ~/r1/r1-screen-lite && sudo sh install.sh
```

不想联网下载也行：把仓库整个目录拷到 NAS（如 `/vol2/1000/r1-screen-lite`），再：

```bash
cd /vol2/1000/r1-screen-lite
sudo sh install.sh
```

脚本会：装到 `/opt/r1screen`、建立 systemd 服务 `r1screen`、开机自启、打印 Web 地址。

```bash
sudo sh install.sh --status      # 查看状态
sudo sh install.sh --uninstall   # 卸载
```

装完后手机打开 `http://<NAS-IP>:8686`。

## 依赖

- `python3`（飞牛自带 3.11+）
- Pillow —— 仓库 `vendor/x86_64` 里**已带预编译 wheel**，离线可用；系统 Python 版本不匹配时会自动尝试 `apt install python3-pil`
- 中文字体（可选）：`fonts-wqy-microhei`，没有则自动切换英文界面

## 配置

`/etc/r1screen/config.json`（也可在 Web 控制台改）：

| 键 | 说明 | 默认 |
|---|---|---|
| `brightness` | 屏幕亮度 % | `70` |
| `interval` | 重绘间隔（秒） | `2` |
| `page_seconds` | 自动翻页间隔（0 = 不翻） | `10` |
| `night_start` / `night_end` | 夜间时段（小时，-1 关闭） | `0 / 0` |
| `night_brightness` | 夜间亮度 % | `15` |
| `web_port` | Web 控制台端口 | `8686` |
| `web_password` | Web 控制台密码（空 = 仅内网免密） | `""` |
| `weather_city` | 中国天气网城市代码 | `101160601`（金昌） |
| `theme` | `aurora` / `nebula` / `graphite` / `sunset` | `aurora` |

换城市：改 `weather_city` 为中国天气网城市代码（如兰州 `101160101`），重启服务。

## 主题

![](docs/themes.png)

从左到右：极光青（默认）、深空紫、石墨灰、暮色橙。Web 控制台下拉即切换，选择写入配置文件。

## 命令行

```bash
python3 r1screen.py --probe              # 打印硬件探测结果
python3 r1screen.py --preview ./out      # 渲染四页 PNG（不需要 R1 硬件）
python3 r1screen.py --simulate           # 模拟数据调试
```

## 关于风扇

R1 的风扇由主板 **EC（嵌入式控制器）** 独占管理：内核里既没有 `pwm*` 也没有 `fan*_input`，
`it87` / `nct6775` / `nct6683` / `w83627ehf` 驱动全部 `No such device`，
ACPI 暴露的 5 个 `Fan` 冷却设备是空壳（写 `cur_state=1` 温度不降）。
所以在 Linux 里**读不到也调不了转速**，要改风扇策略只能进 BIOS。程序里如实显示「主板 EC 控制」。

## 常见问题

- **屏幕黑屏**：确认 `ls /dev/fb0` 存在；用 `--probe` 看探测结果；`journalctl -u r1screen -n 50`
- **画面被覆盖**：同一块屏只能有一个程序写，先停用其它前屏应用
- **天气页空白**：多半是 NAS 出不了外网，或接口暂时不可用；`journalctl -u r1screen | grep 天气`
- **CPU 温度长期 80 ℃+**：先查有没有卡死的进程（`ps -eo pid,pcpu,etime,comm --sort=-pcpu | head`），
  本项目实测就是被两个 `preflight.sh` 占满核心拖上去的，杀掉后从 83 ℃ 降到 45 ℃

## 打包成飞牛 fpk

`fpk/` 目录是完整的 fnOS 应用骨架（manifest / cmd 生命周期脚本 / privilege / wizard / ui 图标）。
打包需要通过飞牛开发者证书签名：

```bash
# 1. 在 https://developer.fnnas.com/console 完成认证，上传 CSR，下载 developer.crt
openssl req -new -newkey rsa:2048 -nodes -keyout developer.key -out developer.csr \
  -subj "/CN=fnOS Development/O=fnOS/OU=P1"

# 2. 导入证书并打包
fnpack cert import -key ./developer.key -crt ./developer.crt
fnpack cert status
cd fpk && fnpack build
```

> 注意：本应用需要写 `/dev/fb0` 与 `/sys/class/backlight`，因此 `config/privilege` 声明 `run-as: root`。
> fnOS 对「root 权限 + 上架商店」有额外审核要求，未通过审核时可用 SSH 安装脚本，
> 或走社区第三方商店（如 FN软仓）分发。

## 许可

MIT。`vendor/` 内的 Pillow 为 HPND 许可，见 `vendor/PILLOW-LICENSE.txt`。

本项目为独立实现，与第三方「R1 Panel」等付费项目**无任何代码复用关系**。
