# 端口转发配置（config/resource 引用）
# - 应用中心版（APPSTORE_MODE=1）：只走 unix socket 网关 /app/fnmonitor，
#   不监听 TCP 8777；本配置在商店版下不会被绑定。
# - GitHub 自分发版（APPSTORE_MODE=0）：同时监听 TCP 8777 + unix socket，
#   用户可 http://NAS_IP:8777 直连，本配置用于该场景。
# 商店包安装后 fnOS 看到 checkport=false 不会检查端口占用；保留此配置
# 是为了非商店版打包时无需额外改动。
[fnmonitor]
title="fnMonitor"
desc="fnMonitor 面板"
port_forward="yes"
src.ports="8777/tcp"
dst.ports="8777/tcp"
