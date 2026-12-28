#!/bin/bash

set -e

basedir="${EMBYKEEPERAPI_BASEDIR:-/app}"
mkdir -p "${basedir}"

# 新版 Panel 模式: 容器命令传 "web" (或任意 embykeeper 子命令参数) 或设置 EK_PANEL=1
if [ "${EK_PANEL:-}" = "1" ] || [ "${1:-}" = "web" ]; then
    if [ "${1:-}" = "web" ]; then
        shift
    fi
    if [ -z "${EK_MONGODB:-}" ] && [ ! -f "${basedir}/config.toml" ]; then
        : > "${basedir}/config.toml"
        echo ">> 已生成配置文件 ${basedir}/config.toml (可在网页中编辑)."
    fi
    export HOME="${basedir}"
    export EMBYKEEPERAPI_BASEDIR="${basedir}"
    echo ">> 启动新版 Panel 面板, 端口默认 8000 (挂载数据目录: ${basedir})."
    exec "embykeeper" web "$@"
fi

# 默认模式: 保持原有使用习惯
# 设置 EK_WEBPASS: 启动在线控制台 (1818), 配置持久化到 ${basedir}/config.toml
# 未设置 EK_WEBPASS: 启动命令行模式, 配置读取 ${basedir}/config.toml
if [ -z "${EK_WEBPASS}" ]; then
    if [ ! -f "${basedir}/config.toml" ]; then
        : > "${basedir}/config.toml"
    fi
    exec "embykeeper" "--basedir" "${basedir}" "${basedir}/config.toml" "$@"
else
    exec "embykeeperweb" "--basedir" "${basedir}" "$@"
fi
