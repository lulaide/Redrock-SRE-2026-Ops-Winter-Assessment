#!/bin/bash                              

LOG_FILE="/var/log/FirstTry.log"

log(){
        local LEVEL=$1
        local MESSAGE=$2
        local TIMESTAMP=$(date +"%Y-%m-%d %H:%M:%S")
        echo "[$TIMESTAMP][$LEVEL]$MESSAGE">>$LOG_FILE
        echo "[$TIMESTAMP][$LEVEL]$MESSAGE"
}

log_info(){
        log "INFO" "$1"
}

log_error(){
        log "ERROR" "$1"
}


log_warn(){
        log "WARN" "$1"
}