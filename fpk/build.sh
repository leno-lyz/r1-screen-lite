#!/bin/sh
# 在 fpk 目录里执行：把仓库里的程序与依赖同步进 app/，再调用 fnpack 打包
# 前提：已安装 fnpack，并已导入飞牛开发者证书（fnpack cert import）
set -eu

cd "$(dirname "$0")"

# 1. 同步运行时代码（仓库里不重复存放 vendor，避免 7MB 冗余）
rm -rf app/vendor app/r1screen.py app/r1hw.py
mkdir -p app
cp ../r1screen/r1screen.py app/
cp -r ../vendor app/
[ -f ../README.txt ] && cp ../README.txt app/ 2>/dev/null || true

# 2. 生命周期脚本必须有执行位（Windows 上 push 的仓库会丢可执行位）
chmod +x cmd/*

# 3. 打包（产物名由 manifest 的 appname + version 决定）
fnpack build

echo "打包完成：$(ls -1 ./*.fpk 2>/dev/null || echo 'dist/ 下查看')"
