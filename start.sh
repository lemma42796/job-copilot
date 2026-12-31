#!/bin/bash
set +x
set -euo pipefail
cd -- "$(dirname -- "$0")"

if [[ $OSTYPE == darwin* ]]; then
    account=$(/usr/bin/id -un)
    keychain="$HOME/Library/Keychains/login.keychain-db"

    read_key() {
        local service="JobCopilot.$1" value status
        if value=$(/usr/bin/security find-generic-password -a "$account" -s "$service" -w "$keychain" 2>/dev/null); then
            if [[ -n $value ]]; then
                printf '%s' "$value"
                return 0
            fi
        else
            status=$?
            # Only missing optional credentials may be skipped.
            if [[ $status == 44 && $2 == optional ]]; then
                return 0
            fi
        fi
        printf '无法读取 %s，请检查登录钥匙串中的条目和访问权限。\n' "$service" >&2
        return 1
    }

    DASHSCOPE_API_KEY=$(read_key JOBCOPILOT_DASHSCOPE_API_KEY required)
    deepseek_key=$(read_key DEEPSEEK_API_KEY optional)
    if [[ -n $deepseek_key ]]; then
        export DEEPSEEK_API_KEY="$deepseek_key"
    fi
    public_key=$(read_key JOBCOPILOT_LANGFUSE_PUBLIC_KEY optional)
    secret_key=$(read_key JOBCOPILOT_LANGFUSE_SECRET_KEY optional)
    export DASHSCOPE_API_KEY
    if [[ -n $public_key || -n $secret_key ]]; then
        if [[ -z $public_key || -z $secret_key ]]; then
            echo '登录钥匙串中的 Langfuse 公钥和密钥需要成对配置。' >&2
            exit 1
        fi
        export LANGFUSE_PUBLIC_KEY="$public_key" LANGFUSE_SECRET_KEY="$secret_key"
    fi
fi

if [[ $# == 1 && $1 == --build ]]; then
    exec docker compose up -d --build
fi
if [[ $# != 0 ]]; then
    echo 'Usage: ./start.sh [--build]' >&2
    exit 2
fi
exec docker compose up -d
