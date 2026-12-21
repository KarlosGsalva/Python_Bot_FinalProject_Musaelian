#!/bin/sh
set -eu
export LC_ALL=C

validate_passwords() {
    while [ "$#" -gt 0 ]; do
        current=$1
        shift
        case "$current" in
            ''|*[!A-Za-z0-9._~-]*) return 1 ;;
        esac
        for other do
            [ "$current" != "$other" ] || return 1
        done
    done
}

validate_passwords "${MARKETPLACE_RABBITMQ_PASSWORD-}" "${NOTIFICATION_RABBITMQ_PASSWORD-}" \
    "${MARKETPLACE_TEST_RABBITMQ_PASSWORD-}" "${NOTIFICATION_TEST_RABBITMQ_PASSWORD-}" || {
    echo 'RabbitMQ requires four distinct nonempty URI-unreserved passwords.' >&2
    exit 1
}

umask 077
dir=/tmp/rabbitmq
mkdir -p "$dir"
export RABBITMQ_CONFIG_FILE="$dir/rabbitmq.conf"
cat > "$RABBITMQ_CONFIG_FILE" <<'CONFIG'
listeners.tcp.default = 5672
loopback_users.guest = true
definitions.import_backend = local_filesystem
definitions.local.path = /tmp/rabbitmq/definitions.json
CONFIG

erl -noshell -eval '
User = fun(Name, Variable) ->
    Salt = crypto:strong_rand_bytes(4),
    Digest = crypto:hash(sha256, [Salt, os:getenv(Variable)]),
    #{name => Name, tags => [], hashing_algorithm => rabbit_password_hashing_sha256,
      password_hash => base64:encode(<<Salt/binary, Digest/binary>>)}
end,
Exchange = <<"marketplace.events">>,
Queue = <<"notification.listing_moderation.v1">>,
None = <<"^$">>,
Topology = fun(Vhost, Publisher, Consumer, Suffix) ->
    Resource = #{vhost => Vhost, durable => true, auto_delete => false, arguments => #{}},
    Grant = #{vhost => Vhost, configure => None},
    #{
        vhosts => [#{name => Vhost}],
        users => [
            User(Publisher, "MARKETPLACE" ++ Suffix),
            User(Consumer, "NOTIFICATION" ++ Suffix)
        ],
        permissions => [
            Grant#{user => Publisher, write => <<"^marketplace\\.events$">>, read => None},
            Grant#{user => Consumer, write => None,
                   read => <<"^notification\\.listing_moderation\\.v1$">>}
        ],
        topic_permissions => [
            #{vhost => Vhost, user => Publisher, exchange => Exchange, read => None,
              write => <<"^listing\\.(moderation\\.(approved|rejected)|availability\\.changed)\\.v1$">>}
        ],
        exchanges => [Resource#{name => Exchange, type => topic, internal => false}],
        queues => [Resource#{name => Queue, type => classic}],
        bindings => [
            #{vhost => Vhost, source => Exchange, destination => Queue,
              destination_type => queue, routing_key => Key, arguments => #{}}
            || Key <- [<<"listing.moderation.approved.v1">>, <<"listing.moderation.rejected.v1">>]
        ]
    }
end,
Dev = Topology(<<"marketplace_dev">>, <<"marketplace_publisher">>,
               <<"notification_consumer">>, "_RABBITMQ_PASSWORD"),
Test = Topology(<<"marketplace_test">>, <<"marketplace_test_publisher">>,
                <<"notification_test_consumer">>, "_TEST_RABBITMQ_PASSWORD"),
Definitions = maps:merge_with(fun(_, A, B) -> A ++ B end, Dev, Test),
ok = file:write_file("/tmp/rabbitmq/definitions.json", json:encode(Definitions)),
halt().'

chmod 700 "$dir"
chmod 600 "$RABBITMQ_CONFIG_FILE" "$dir/definitions.json"
chown rabbitmq:rabbitmq "$dir" "$RABBITMQ_CONFIG_FILE" "$dir/definitions.json"

unset MARKETPLACE_RABBITMQ_PASSWORD NOTIFICATION_RABBITMQ_PASSWORD
unset MARKETPLACE_TEST_RABBITMQ_PASSWORD NOTIFICATION_TEST_RABBITMQ_PASSWORD
unset RABBITMQ_DEFAULT_USER RABBITMQ_DEFAULT_PASS RABBITMQ_DEFAULT_VHOST
exec docker-entrypoint.sh rabbitmq-server
