#!/bin/bash

source ./logger.sh

NIC="eth0"

CHECK_HOST="183.2.172.177"

SWITCH_SCRIPT="./NetworkSwitch.sh"

check_static_mode(){
        CURRENT_MODE=$(nmcli connection show $NIC | grep ipv4.method | awk '{print $2}')
        [ "$CURRENT_MODE"="manual" ] && return 0 || return 1
}
check_public_access(){
        ping -c 1 -w 2 $CHECK_HOST > /dev/null 2>&1
        [ $? -eq 0 ]  && return 0||return 1
}

main(){
        if ! check_static_mode; then
           log_info "Not in ProductionMode"
           exit 0
        fi


        log_info "Start checking..."
        if check_public_access;then
                log_warn "You Break the rules!ChangeBack..."
                $SWITCH_SCRIPT dhcp
        else 
                log_info "Everything is OK."
        fi
}

main