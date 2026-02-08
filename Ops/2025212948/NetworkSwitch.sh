#!/bin/bash

source ./logger.sh

NIC="eth0"

STATIC_IP="172.22.146.150/24"
GATEWAY="172.22.146.1"
DNS1="172.22.146.53"
DNS2="172.22.146.54"

check_root(){
if [ $EUID -ne 0 ];then
        log_error "HAHAHA,Only root user can!"
         exit 1
fi
}

switch_to_dhcp(){
        log_info "Start changing [ $NIC ]  to OfficeMode !"
        nmcli connection modify $NIC ipv4.method auto
        nmcli connection modify $NIC ipv4.dns ""
        nmcli connection modify $NIC ipv4.gateway ""

        nmcli connection down $NIC && nmcli connection up $NIC

        iptables -F && iptables -P OUTPUT ACCEPT

        crontab -l 2>/dev/null | grep -v "public_check.sh" | crontab -

        log_info "changed to OfficeMode successfully! "

}

switch_to_static(){
        log_info "Start changing [ $NIC ] to ProductionMode!
        "
        nmcli connection modify $NIC ipv4.method manual
        nmcli connection modify $NIC ipv4.addresses $STATIC_IP
        nmcli connection modify $NIC ipv4.gateway $GATEWAY
        nmcli connection modify $NIC ipv4.dns "$DNS1 $DNS2"
        nmcli connection modify $NIC ipv4.ignore-auto-dns yes

        nmcli connection down $NIC && nmcli connection up $NIC

        iptables -F && iptables -P OUTPUT DROP
        iptables -A OUTPUT -o lo -j ACCEPT
        iptables -A OUTPUT -d 172.22.146.0/24 -j ACCEPT
        iptables -A OUTPUT -d 172.16.0.0/12 -j ACCEPT
        iptables -A OUTPUT -m state --state ESTABLISHED,RELATED -j ACCEPT

        crontab -l 2>/dev/null | grep -v "public_check.sh" | crontab -
        echo "***** /Ops/2025212948/public_check.sh" >> /tmp/crontab.tmp
        crontab /tmp/crontab.tmp 2>/dev/null && rm -f /tmp/crontab.tmp

        log_info "changed to ProductionMode successfully! IP=$STATIC_IP! "


}

show_use(){
echo ".NetworkSwitch.sh dhcp  - OfficeMode"
echo ".NetworkSwitch.sh static - ProductionMode"

}

main(){
check_root
if [ $# -ne 1 ];then
        log_error "WRONG!Only dhcp/static!"
        show_usage
        exit 1
fi
case $1 in
        dhcp)switch_to_dhcp;;
        static)switch_to_static;;
        *)log_error "No Supporting $1"; show_use ; exit 1;;
esac
}

main $@