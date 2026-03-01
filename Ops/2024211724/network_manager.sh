#!/bin/bash
# /usr/local/bin/network_manager.sh

LOG_FILE="/var/log/netcfg.log"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

# 检查root权限
if [ "$EUID" -ne 0 ]; then
    echo "请使用 sudo 执行此脚本"
    exit 1
fi

set_dhcp() {
    log "切换到办公网络模式(DHCP)"
    
    # 清除静态配置
    ip addr flush dev eth0
    
    # 释放旧IP
    dhclient -r eth0
    
    # 重新DHCP获取地址
    dhclient eth0
    
    # 等待获取IP
    sleep 3
    
    # 验证
    if ip addr show eth0 | grep -q "inet "; then
        log "DHCP模式配置成功: $(ip addr show eth0 | grep "inet " | awk '{print $2}')"
    else
        log "警告: 未能获取到IP地址"
    fi
    
    disable_prod_firewall
    disable_monitor
    
    log "已切换为DHCP模式"
}

set_static() {
    log "切换到生产网络模式(静态IP)"
    
    # 释放DHCP
    dhclient -r eth0
    
    # 清除旧配置
    ip addr flush dev eth0
    ip route flush dev eth0
    
    # 配置静态IP
    ip addr add 172.22.146.150/24 dev eth0
    ip link set eth0 up
    ip route add default via 172.22.146.1 dev eth0
    
    # 配置DNS (兼容不同系统)
    if command -v resolvconf >/dev/null 2>&1; then
        echo -e "nameserver 172.22.146.53\nnameserver 172.22.146.54" | resolvconf -a eth0
    else
        cat > /etc/resolv.conf << EOF
nameserver 172.22.146.53
nameserver 172.22.146.54
EOF
    fi
    
    # 验证配置
    sleep 2
    if ping -c 2 -W 3 172.22.146.1 >/dev/null 2>&1; then
        log "静态IP配置成功，网关可达"
    else
        log "警告: 网关不可达"
    fi
    
    enable_prod_firewall
    enable_monitor
    
    log "已切换为静态生产模式"
}

enable_prod_firewall() {
    log "启用生产网络访问控制"
    
    # 清空规则
    iptables -F
    iptables -X
    
    # 设置默认策略
    iptables -P INPUT ACCEPT
    iptables -P OUTPUT DROP
    iptables -P FORWARD DROP
    
    # 允许本地回环
    iptables -A OUTPUT -o lo -j ACCEPT
    

    
    # 允许出站
    iptables -A OUTPUT -d 172.22.146.0/24 -j ACCEPT
    iptables -A OUTPUT -d 172.16.0.0/12 -j ACCEPT
    
    
    log "生产网络防火墙规则已生效"
}

disable_prod_firewall() {
    log "关闭生产网络防火墙规则"
    
    iptables -F
    iptables -X
    iptables -P INPUT ACCEPT
    iptables -P OUTPUT ACCEPT
    iptables -P FORWARD ACCEPT
    
    log "防火墙规则已清除"
}

enable_monitor() {
    log "启动生产网络公网检测任务"
    
    CHECK_SCRIPT="/usr/local/bin/prod_monitor.sh"
    
    cat > "$CHECK_SCRIPT" << 'EOF'
#!/bin/bash
LOG_FILE="/var/log/netcfg.log"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"
}

# 测试多个公网地址
PUBLIC_HOSTS=("1.1.1.1" "8.8.8.8" "114.114.114.114")

for host in "${PUBLIC_HOSTS[@]}"; do
    if ping -c 2 -W 2 "$host" >/dev/null 2>&1; then
        log "检测到生产网络可访问公网($host)，自动切换到DHCP模式"
        /usr/local/bin/network_manager.sh dhcp
        exit 0
    fi
done

# 正常情况，公网不可达
log "生产网络状态正常，公网访问已阻断"
EOF
    
    chmod +x "$CHECK_SCRIPT"
    
    # 添加定时任务（避免重复）
    local cron_entry="* * * * * $CHECK_SCRIPT"
    (crontab -l 2>/dev/null | grep -v prod_monitor.sh; echo "$cron_entry") | crontab -
    
    log "监控任务已启动(每分钟检测一次)"
}

disable_monitor() {
    log "停止公网检测任务"
    
    crontab -l 2>/dev/null | grep -v prod_monitor.sh | crontab -
    rm -f /usr/local/bin/prod_monitor.sh
    
    log "监控任务已停止"
}

show_status() {
    echo "=========================================="
    echo "网络配置状态"
    echo "=========================================="
    echo ""
    echo "网卡信息(eth0):"
    ip addr show eth0 | grep -E "inet |link/ether" | sed 's/^/  /'
    echo ""
    echo "路由信息:"
    ip route | sed 's/^/  /'
    echo ""
    echo "DNS配置:"
    grep "^nameserver" /etc/resolv.conf | sed 's/^/  /'
    echo ""
    echo "防火墙规则(OUTPUT链):"
    iptables -L OUTPUT -n -v | head -10 | sed 's/^/  /'
    echo ""
    echo "监控任务:"
    if crontab -l 2>/dev/null | grep -q prod_monitor.sh; then
        echo "  已启用(每分钟检测)"
    else
        echo "  未启用"
    fi
    echo "=========================================="
}

# 主程序
case "$1" in
    dhcp)
        set_dhcp
        ;;
    static)
        set_static
        ;;
    fw)
        enable_prod_firewall
        ;;
    status)
        show_status
        ;;
    *)
        echo "用法: $0 {dhcp|static|fw|status}"
        echo ""
        echo "  dhcp   - 切换到办公网络(DHCP模式)"
        echo "  static - 切换到生产网络(静态IP+防火墙+监控)"
        echo "  fw     - 仅应用生产网络防火墙规则"
        echo "  status - 查看当前配置状态"
        exit 1
        ;;
esac
