#!/bin/bash
# ============================================================
# fnmonitor 特权初始化（仅在 root 上下文调用）
# 被 cmd/install_callback 与 cmd/upgrade_callback 引用。
# fnOS 的 cmd/main 已被降权到包用户，此处的特权准备必须在
# 安装/升级回调（root 上下文）中完成。
# ============================================================
APP_USER="${TRIM_USERNAME:-fnmonitor}"
# 与 manifest / install_callback / upgrade_callback 保持一致：商店版包名是 fnmonitor.appstore
APP_NAME="${TRIM_APPNAME:-fnmonitor.appstore}"

# 回调环境 PATH 可能极简（只有 /usr/bin 之类），补齐常见系统路径，
# 否则 command -v visudo/setfacl/setcap/psql 落空 → sudoers 白名单/ACL/setcap
# 静默不落盘（issue #64 追加）。
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH}"

# 1) 内核驱动：it87 / nct6775 / hp-wmi-sensors（风扇/温度传感器）。已加载时 modprobe 是 no-op，幂等安全。
if [ "$(uname -m 2>/dev/null | grep -cE 'x86_64|i686|i386')" = "1" ]; then
    modprobe -q it87 2>/dev/null || true
    modprobe -q nct6775 2>/dev/null || true
    # HP 机器（issue #68）：pwm/温度走 hp-wmi-sensors
    modprobe -q hp-wmi-sensors 2>/dev/null || true
fi

# 2) nf_conntrack + acct（用于「排除内网流量」）。已加载则跳过。
if [ ! -e /proc/net/nf_conntrack ]; then
    modprobe -q nf_conntrack 2>/dev/null || true
fi
if [ -e /proc/sys/net/netfilter/nf_conntrack_acct ]; then
    echo 1 > /proc/sys/net/netfilter/nf_conntrack_acct 2>/dev/null || true
fi
if [ -e /proc/sys/net/ipv4/netfilter/nf_conntrack_acct ]; then
    echo 1 > /proc/sys/net/ipv4/netfilter/nf_conntrack_acct 2>/dev/null || true
fi

# 3) smartctl setcap：给二进制加 CAP_SYS_RAWIO，不依赖组权限
if command -v setcap >/dev/null 2>&1; then
    _smartctl_bin="$(command -v smartctl 2>/dev/null || true)"
    [ -n "$_smartctl_bin" ] && setcap cap_sys_rawio=ep "$_smartctl_bin" 2>/dev/null || true
fi

# 3b) IT8613E 风扇/电压直读需要 CAP_SYS_RAWIO：issue #46 的直读代码
#     (_it87_direct_fans/_it87_direct_volts) 以 r+b 打开 /dev/port。去 root 后
#     应用以包用户运行，即便 /dev/port 有 ACL 也仍缺内核能力，会报
#     Operation not permitted → 风扇/电压全部读不到。
#     不能直接给系统 python3 setcap（会让整机所有 python 脚本获得 rawio，
#     违背权限最小化），改为复制一份专用解释器到应用数据分区（升级不覆盖）
#     再 setcap，由 cmd/main 优先使用。仅 root 的安装/升级回调执行此处。
if [ "$(uname -m 2>/dev/null | grep -cE 'x86_64|i686|i386')" = "1" ] \
   && command -v setcap >/dev/null 2>&1 && [ -n "${TRIM_PKGVAR}" ]; then
    _base_py="$(command -v python3 2>/dev/null || true)"
    if [ -n "$_base_py" ] && [ -x "$_base_py" ]; then
        _hwpy="${TRIM_PKGVAR}/bin/python3-hwmon"
        mkdir -p "$(dirname "$_hwpy")"
        cp -f "$_base_py" "$_hwpy" 2>/dev/null || true
        if [ -x "$_hwpy" ]; then
            chown root:root "$_hwpy" 2>/dev/null || true
            chmod 755 "$_hwpy" 2>/dev/null || true
            setcap cap_sys_rawio=ep "$_hwpy" 2>/dev/null || true
        fi
    fi
fi

# 4) 设备/服务 socket ACL
if command -v setfacl >/dev/null 2>&1; then
    # 磁盘块设备
    for dev in /dev/sd[a-z] /dev/nvme[0-9]n[0-9] /dev/sr[0-9]; do
        [ -b "$dev" ] || continue
        setfacl -m "g:${APP_USER}:rw" "$dev" 2>/dev/null || true
    done
    # /dev/port（仅 x86，SuperIO 直读 fallback）
    [ -e /dev/port ] && setfacl -m "g:${APP_USER}:rw" /dev/port 2>/dev/null || true
    # docker.sock / libvirt-sock
    [ -e /var/run/docker.sock ] && setfacl -m "g:${APP_USER}:rw" /var/run/docker.sock 2>/dev/null || true
    [ -e /var/run/libvirt/libvirt-sock ] && setfacl -m "g:${APP_USER}:rw" /var/run/libvirt/libvirt-sock 2>/dev/null || true

    # 4a) fnOS 系统 SQLite 日志库（事件监控核心数据源）
    #     父目录 +x 遍历，文件 +r 只读
    for d in /usr/trim/var/eventlogger_service /usr/trim/var/backup_service; do
        [ -d "$d" ] && setfacl -m "g:${APP_USER}:x" "$d" 2>/dev/null || true
    done
    for db in \
        /usr/trim/var/eventlogger_service/logger_data.db3 \
        /usr/trim/var/eventlogger_service/logger_data.db3-wal \
        /usr/trim/var/eventlogger_service/logger_data.db3-shm \
        /usr/trim/var/backup_service/basic_backup.db3 \
        /usr/trim/var/backup_service/basic_backup.db3-wal \
        /usr/trim/var/backup_service/basic_backup.db3-shm; do
        [ -f "$db" ] && setfacl -m "g:${APP_USER}:r" "$db" 2>/dev/null || true
    done

    # 4b) 影视/相册/音乐库（trim.media / trim.photos / trim.music）
    #     【2026-12-14 决策】不再在安装时自动 setfacl。
    #     这些是其他应用的私有数据库，fnmonitor 以包用户运行时读不到属正常现象，
    #     由设置页诊断提示用户在 NAS SSH 手动执行 setfacl（权限显式授予，透明可控）。
    #     自动修复既可能因安装时序（先装 fnmonitor 后装影视库）失效，
    #     也容易在官方审核中被质疑越权读取第三方应用数据。

    # 4d) 块设备 ACL 持久化（Issue #69）：上面的 setfacl 只在安装/升级时执行一次，
    #     机器重启或 USB 外接硬盘重新插拔后设备节点重建，ACL 会丢失，非 root 的
    #     fnmonitor 用户读 smartctl 直接 Permission denied。用 udev 规则让每次
    #     块设备出现时自动补回 fnmonitor 的读写 ACL。
    _setfacl_bin="$(command -v setfacl 2>/dev/null || true)"
    if [ -n "$_setfacl_bin" ] && [ -d /etc/udev/rules.d ]; then
        _acl_rule="/etc/udev/rules.d/99-fnmonitor-dev-acl.rules"
        cat > "${_acl_rule}" <<UDEV
# fnmonitor: persist fnmonitor rw ACL on block devices (lost on reboot / USB replug)
SUBSYSTEM=="block", ACTION=="add|change", KERNEL=="sd[a-z]", RUN+="${_setfacl_bin} -m g:${APP_USER}:rw /dev/%k"
SUBSYSTEM=="block", ACTION=="add|change", KERNEL=="sd[a-z][a-z]", RUN+="${_setfacl_bin} -m g:${APP_USER}:rw /dev/%k"
SUBSYSTEM=="block", ACTION=="add|change", KERNEL=="nvme[0-9]n[0-9]", RUN+="${_setfacl_bin} -m g:${APP_USER}:rw /dev/%k"
SUBSYSTEM=="block", ACTION=="add|change", KERNEL=="sr[0-9]", RUN+="${_setfacl_bin} -m g:${APP_USER}:rw /dev/%k"
UDEV
        chmod 0644 "${_acl_rule}" 2>/dev/null || true
        command -v udevadm >/dev/null 2>&1 && udevadm control --reload-rules 2>/dev/null || true
        unset _acl_rule
    fi
    unset _setfacl_bin
fi

# 4c) Intel/AMD RAPL 功耗传感器（powercap 子系统）
#     fnOS 内核把 /sys/class/powercap/intel-rapl:*/energy_uj 默认权限收成 0400 root:root，
#     非 root 包用户（fnmonitor）一读即 Permission denied → 功耗面板 CPU RAPL 全显示「—」。
#     修复分两层：
#       (1) 写 udev 规则，让系统每次挂载/热插拔 powercap 时自动设为 a+r，扛机器重启；
#       (2) 立即对当前已挂载的 sysfs chmod 一次，本次安装/升级后即刻生效，无需重启。
#     注意：sysfs 不支持 setfacl（Operation not supported），只能 chmod；且仅读 energy_uj，不写。
RAPL_RULE="/etc/udev/rules.d/99-fnmonitor-rapl.rules"
if [ -d /sys/class/powercap ]; then
    # (1) udev 规则（幂等：内容相同则不重复写）。
    #     注意：SUBSYSTEM==powercap 匹配到的是 powercap 设备节点，energy_uj 是它的属性文件，
    #     不能用 ATTR{energy_uj} 匹配；业界通用做法是 RUN+= 配合 /sys%p/energy_uj 直接 chmod。
    #     参考 CodeCarbon / energy-bench 的成熟写法。
    cat > "${RAPL_RULE}" <<'UDEV'
# fnmonitor: allow non-root package user to read Intel/AMD RAPL energy counters (read-only)
SUBSYSTEM=="powercap", ACTION=="add", TEST=="/sys%p/energy_uj", RUN+="/bin/chmod 0444 /sys%p/energy_uj"
UDEV
    # 让 udev 重载并立即应用到现有 powercap 设备（失败静默，不阻塞安装）
    command -v udevadm >/dev/null 2>&1 && udevadm control --reload-rules 2>/dev/null || true
    command -v udevadm >/dev/null 2>&1 && udevadm trigger --subsystem-match=powercap 2>/dev/null || true
    # (2) 兜底：直接对当前 sysfs 节点 chmod（udev trigger 万一没覆盖到也能即刻生效）
    for f in /sys/class/powercap/intel-rapl:*/*/energy_uj /sys/class/powercap/intel-rapl:*/energy_uj; do
        [ -f "$f" ] && chmod a+r "$f" 2>/dev/null || true
    done
fi

# 5) 应用数据目录所有权交给 fnmonitor，保证 server.py 可写
chown -R "${APP_USER}:${APP_USER}" "${TRIM_PKGVAR}" 2>/dev/null || true

# 6) 桌面入口 ui/config 同步到系统路径（root 权限）
#    运行期 fnmonitor 用户无权限写系统路径，安装/升级时由 root 完成同步。
#    应用自身的 ui/config 已由 fnOS 解包到 $APP_DEST/ui/config，
#    此处把它复制到 fnOS 的各应用注册目录。
SRC_UI_CFG="${TRIM_APPDEST}/ui/config"
# 6a) 先把用户已选的打开方式写进待分发的 ui/config（Issue #62）。
#     包里的默认值是 type=iframe，直接覆盖会把用户选的「独立网页」重置回内嵌：
#     运行期非 root 写不了系统路径，应用中心随后按这份 iframe 重建入口表，
#     表现为设置白选、桌面永远内嵌打开。这里只读 config.json 的 open_mode，
#     非法/缺失一律回落 iframe（与包默认一致），端口等其它字段不动。
if [ -f "$SRC_UI_CFG" ] && [ -f "${TRIM_PKGVAR}/config.json" ] && command -v python3 >/dev/null 2>&1; then
    python3 - "$SRC_UI_CFG" "${TRIM_PKGVAR}/config.json" <<'PYEOF' 2>/dev/null || true
import json, sys
ui_path, cfg_path = sys.argv[1], sys.argv[2]
try:
    with open(cfg_path, "r", encoding="utf-8") as f:
        mode = str((json.load(f) or {}).get("open_mode") or "").lower()
except Exception:
    mode = ""
if mode not in ("iframe", "url"):
    mode = "iframe"
try:
    with open(ui_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    for entry in (data.get(".url") or {}).values():
        if isinstance(entry, dict):
            entry["type"] = mode
    with open(ui_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)
except Exception:
    pass
PYEOF
fi
if [ -f "$SRC_UI_CFG" ]; then
    for dst in \
        "/var/apps/${APP_NAME}/ui/config" \
        "/usr/trim/apps/${APP_NAME}/ui/config" \
        "/var/lib/fnos/apps/${APP_NAME}/ui/config" \
        "/usr/local/apps/@appcenter/${APP_NAME}/ui/config"; do
        _dst_dir="$(dirname "$dst")"
        if [ -d "$_dst_dir" ]; then
            cp -f "$SRC_UI_CFG" "$dst" 2>/dev/null || true
        fi
    done
    # 动态存储池路径
    while IFS= read -r _mp; do
        _dst="/$_mp/@appcenter/${APP_NAME}/ui/config"
        _dst_dir="$(dirname "$_dst")"
        [ -d "$_dst_dir" ] && cp -f "$SRC_UI_CFG" "$_dst" 2>/dev/null || true
    done < <(awk '{print $2}' /proc/mounts 2>/dev/null | grep -E '^/vol')
fi

# 6b) sudoers 白名单：允许运行期 fnmonitor 用户免密执行 psql。
#     server.py 的 sync_launcher_db()（切换打开方式、同步网关字段时调用）走
#     sudo -u postgres psql 写 appcenter / trim_sac 库。去 root 后应用以包用户
#     (fnmonitor) 运行，若没有这条白名单，psql 会索要密码而静默失败，表现为：
#     设置页选「飞牛窗口」保存后，桌面图标仍按旧的 url 打开网页（真机实测）。
#     权限最小化：限定目标用户 postgres + 限定参数模板（仅放行 -U postgres、
#     指定库名、-At、-v ON_ERROR_STOP=1），禁止 -c/-f 任意 SQL 与其它库。
#     同时写 /usr/bin 与 /usr/local/bin 两个候选路径，避免回调与运行期
#     PATH 解析错配导致 sudo 仍索要密码。写盘前用 visudo -c 校验。
SUDOERS_PSQL="/etc/sudoers.d/fnmonitor_psql"
# 动态探测 psql 真实路径，不再硬编码候选（真机实测：fnOS 不同版本 psql 路径
# 可能不在 /usr/bin 或 /usr/local/bin，导致候选全部落空、白名单文件没写出来）。
_psql_candidates="$(command -v psql 2>/dev/null) /usr/bin/psql /usr/local/bin/psql"
if [ -d /etc/sudoers.d ]; then
    : > "${SUDOERS_PSQL}.tmp"
    for _p in $_psql_candidates; do
        [ -x "$_p" ] || continue
        # 仅放行 sync_launcher_db() 实际使用的参数模板（顺序固定）
        printf '%s ALL=(postgres) NOPASSWD: %s -U postgres -d appcenter -At -v ON_ERROR_STOP=1\n' "${APP_USER}" "${_p}" >> "${SUDOERS_PSQL}.tmp"
        printf '%s ALL=(postgres) NOPASSWD: %s -U postgres -d trim_sac -At -v ON_ERROR_STOP=1\n'   "${APP_USER}" "${_p}" >> "${SUDOERS_PSQL}.tmp"
    done
    if [ -s "${SUDOERS_PSQL}.tmp" ]; then
        chmod 0440 "${SUDOERS_PSQL}.tmp"
        # visudo 校验通过才替换，避免写坏 sudoers 导致 sudo 全局失效。
        # 回调 PATH 不可靠，候选绝对路径兜底。
        _visudo="$(command -v visudo 2>/dev/null || true)"
        if [ -z "$_visudo" ]; then
            for _c in /usr/sbin/visudo /usr/bin/visudo /sbin/visudo; do
                [ -x "$_c" ] && _visudo="$_c" && break
            done
        fi
        if [ -n "$_visudo" ] && "$_visudo" -c -f "${SUDOERS_PSQL}.tmp" >/dev/null 2>&1; then
            mv -f "${SUDOERS_PSQL}.tmp" "${SUDOERS_PSQL}"
        else
            rm -f "${SUDOERS_PSQL}.tmp"
        fi
    else
        rm -f "${SUDOERS_PSQL}.tmp"
    fi
fi
unset _visudo _c
unset _psql_candidates _p

# fnOS 标准反代机制：manifest 声明 service_port=8777 + ui/config 声明 port:"8777"
# → fnOS 自动配置 nginx 反代 /app/fnmonitor/ → 127.0.0.1:8777，无需手写 SQL。
# 7b) 尝试 Python 同步 open_mode / port（config.json 存在时才执行）
if [ -f "${TRIM_APPDEST}/server.py" ] && [ -f "${TRIM_PKGVAR}/config.json" ]; then
    python3 - <<'PYEOF' 2>/dev/null || true
import json, os, sys
sys.path.insert(0, os.environ.get("TRIM_APPDEST", ""))
try:
    cfg = {}
    cfg_path = os.path.join(os.environ.get("TRIM_PKGVAR", ""), "config.json")
    if os.path.isfile(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    mode = str(cfg.get("open_mode") or "").lower() or None
    # config 里 port=0 表示自动选择，实际监听固定为 manifest 的 service_port
    # （8777）。直接写 0 会让桌面入口拼出 :0 的死链，这里统一回落 8777。
    port = int(cfg.get("port") or 0) or 8777
    import server
    server.sync_launcher_db(mode=mode, port=port)
except Exception:
    pass
PYEOF
fi
