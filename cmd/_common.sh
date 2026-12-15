#!/bin/bash
# ============================================================
# fnmonitor 公共回调函数库
# 被 cmd/install_callback 与 cmd/upgrade_callback 通过 source 引入。
# 只包含两版完全一致的逻辑（应用基础目录探测、UI 软链接、manifest 同步、
# 数据目录初始化），避免两处各改一份导致漂移。
# ============================================================

# 应用基础目录随安装位置不同（/var/apps、/volN/@appcenter、/usr/local/apps/@appcenter…），不能写死
fnmon_resolve_bases() {
    local app_name="$1"
    local d
    for d in "/var/apps/${app_name}" "/usr/local/apps/@appcenter/${app_name}" \
             "/usr/trim/apps/${app_name}" "/var/lib/fnos/apps/${app_name}" \
             /vol*/@appcenter/"${app_name}"; do
        if [ -f "$d/manifest" ] || [ -d "$d/cmd" ]; then
            echo "$d"
        fi
    done
}

# 创建桌面 UI 软链接（fnOS 不会自动把 ui 解压到应用基础目录）
fnmon_link_ui() {
    local app_name="$1"
    local app_dest="$2"
    local bases
    bases="$(fnmon_resolve_bases "$app_name")"
    if [ -z "$bases" ] && [ -n "$app_dest" ]; then
        bases="${app_dest%/}"
    fi
    for base in $bases; do
        if [ -d "${app_dest}/ui" ] && [ ! -e "${base}/ui" ]; then
            ln -s "${app_dest}/ui" "${base}/ui" 2>/dev/null && echo "已创建 UI 软链接: ${base}/ui" || true
        fi
    done
}

# 同步 manifest 到应用目录：取各基础目录中版本最高的一份覆盖
# （fnOS 把顶层 manifest 放在应用基础目录，但 server.py 优先从 APP_DEST 读；
#  若旧版 manifest 残留在此，版本号会显示为旧值）
fnmon_sync_manifest() {
    local app_name="$1"
    local app_dest="$2"
    local bases
    bases="$(fnmon_resolve_bases "$app_name")"
    if [ -z "$bases" ] && [ -n "$app_dest" ]; then
        bases="${app_dest%/}"
    fi
    local first_mf=""; best_mf=""; best_ver=""
    for base in $bases; do
        local mf="${base}/manifest"
        [ -f "$mf" ] || continue
        [ -n "$first_mf" ] || first_mf="$mf"
        local v
        v="$(sed -n 's/^[[:space:]]*version[[:space:]]*=[[:space:]]*"\?\([0-9][0-9.]*\)"\?.*/\1/p' "$mf" | head -n1)"
        [ -n "$v" ] || continue
        if [ -z "$best_mf" ] || [ "$(printf '%s\n%s\n' "$best_ver" "$v" | sort -V | tail -n1)" = "$v" ]; then
            best_mf="$mf"; best_ver="$v"
        fi
    done
    local src_mf="${best_mf:-$first_mf}"
    if [ -n "$src_mf" ]; then
        cp -f "$src_mf" "${app_dest}/manifest" 2>/dev/null || true
    fi
}

# 初始化数据目录与默认配置（install 与 upgrade 保持已有 config.json 不被覆盖）
fnmon_init_data() {
    [ -z "${TRIM_PKGVAR:-}" ] && return 0
    mkdir -p "${TRIM_PKGVAR}" 2>/dev/null || true
    if [ ! -f "${TRIM_PKGVAR}/config.json" ]; then
        ( umask 077; echo "{\"interval\": 10, \"retention_days\": 7}" > "${TRIM_PKGVAR}/config.json" )
    fi
    chmod 600 "${TRIM_PKGVAR}/config.json" "${TRIM_PKGVAR}/sessions.json" 2>/dev/null || true
}
