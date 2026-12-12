#!/bin/sh
set -eu
export LC_ALL=C

validate_password() {
    case "$1" in
        ''|*[![:graph:]]*)
            echo "Redis passwords must be printable ASCII without whitespace" >&2
            exit 1
            ;;
    esac
}

validate_password "${MARKETPLACE_REDIS_PASSWORD-}"
validate_password "${GATEWAY_REDIS_PASSWORD-}"
if [ "$MARKETPLACE_REDIS_PASSWORD" = "$GATEWAY_REDIS_PASSWORD" ]; then
    echo "Redis service passwords must differ" >&2
    exit 1
fi

umask 077
{
    printf '%s\n' 'user default off'
    printf 'user marketplace_rl on >%s ~marketplace:rl:* +ping +get +set +del +incr +pexpire +pttl +eval +evalsha +script|load +script|exists\n' "$MARKETPLACE_REDIS_PASSWORD"
    printf 'user gateway_fsm on >%s ~gateway:fsm:* +ping +get +set +del +expire +pexpire +ttl +pttl +exists +unlink +mget +type\n' "$GATEWAY_REDIS_PASSWORD"
} > /tmp/users.acl
unset MARKETPLACE_REDIS_PASSWORD GATEWAY_REDIS_PASSWORD

exec redis-server --aclfile /tmp/users.acl --save "" --appendonly no --protected-mode yes
