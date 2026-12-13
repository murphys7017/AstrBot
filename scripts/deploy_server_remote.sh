#!/usr/bin/env bash
set -euo pipefail

archive=${1:?archive path is required}
manifest=${2:?current manifest path is required}
previous_manifest=${3:?previous manifest path is required}
commit=${4:?commit is required}
dashboard_archive=${5:-}
target=/home/aki/apps/astrbot
apps=/home/aki/apps
lock_file=$apps/.astrbot-deploy.lock

case "$archive" in
    "$apps"/.astrbot-deploy-*.tar) ;;
    *) echo "Unexpected deployment archive path." >&2; exit 2 ;;
esac
case "$manifest" in
    "$apps"/.astrbot-deploy-*.manifest) ;;
    *) echo "Unexpected deployment manifest path." >&2; exit 2 ;;
esac
case "$previous_manifest" in
    "$apps"/.astrbot-deploy-*.previous.manifest) ;;
    *) echo "Unexpected previous manifest path." >&2; exit 2 ;;
esac
if [[ -n "$dashboard_archive" ]]; then
    case "$dashboard_archive" in
        "$apps"/.astrbot-dashboard-deploy-*.tar) ;;
        *) echo "Unexpected dashboard archive path." >&2; exit 2 ;;
    esac
fi
case "$0" in
    "$apps"/.astrbot-deploy-*.sh) ;;
    *) echo "Unexpected deployment script path." >&2; exit 2 ;;
esac
if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Invalid deployment commit." >&2
    exit 2
fi
if [[ ! -d "$target" || ! -f "$target/main.py" ]]; then
    echo "AstrBot target directory is missing or invalid." >&2
    exit 2
fi
if [[ -n "$dashboard_archive" && -L "$target/data/dist" ]]; then
    echo "Refusing to replace a symlink at the dashboard asset path." >&2
    exit 2
fi

exec 9>"$lock_file"
flock 9

stage=$(mktemp -d "$apps/.astrbot-stage.XXXXXX")
cleanup() {
    rm -rf -- "$stage"
    rm -f -- "$archive" "$manifest" "$previous_manifest" "$0"
    if [[ -n "$dashboard_archive" ]]; then
        rm -f -- "$dashboard_archive"
    fi
}
trap cleanup EXIT

while IFS= read -r relative || [[ -n "$relative" ]]; do
    [[ -z "$relative" ]] && continue
    case "$relative" in
        /*|*\\*|../*|*/../*|*/..|data|data/*|.venv|.venv/*|DEPLOYED_COMMIT)
            echo "Unsafe or protected path in deployment manifest." >&2
            exit 2
            ;;
    esac
done < "$manifest"

while IFS= read -r relative || [[ -n "$relative" ]]; do
    [[ -z "$relative" ]] && continue
    case "$relative" in
        /*|*\\*|../*|*/../*|*/..|data|data/*|.venv|.venv/*|DEPLOYED_COMMIT)
            echo "Unsafe or protected path in previous deployment manifest." >&2
            exit 2
            ;;
    esac
done < "$previous_manifest"

if [[ -n "$dashboard_archive" ]]; then
    while IFS= read -r path; do
        case "$path" in
            /*|*\\*|../*|*/../*|*/..)
                echo "Unsafe path in dashboard archive." >&2
                exit 2
                ;;
            dist|dist/*) ;;
            *) echo "Unexpected path in dashboard archive." >&2; exit 2 ;;
        esac
    done < <(tar -tf "$dashboard_archive")

    mkdir -p "$stage/dashboard"
    tar -xf "$dashboard_archive" -C "$stage/dashboard"
    if [[ ! -f "$stage/dashboard/dist/index.html" ]]; then
        echo "Dashboard archive does not contain dist/index.html." >&2
        exit 2
    fi
fi

tar -xf "$archive" -C "$stage"
rsync -a \
    --exclude='/data/' \
    --exclude='/.venv/' \
    --exclude='/DEPLOYED_COMMIT' \
    "$stage/" "$target/"

while IFS= read -r relative || [[ -n "$relative" ]]; do
    [[ -z "$relative" ]] && continue
    if ! grep -Fxq -- "$relative" "$manifest"; then
        destination=$(realpath -m -- "$target/$relative")
        case "$destination" in
            "$target"/*) ;;
            *) echo "Previous manifest path escaped the AstrBot target." >&2; exit 2 ;;
        esac
        if [[ -f "$destination" || -L "$destination" ]]; then
            rm -f -- "$destination"
        fi
    fi
done < "$previous_manifest"

if [[ -n "$dashboard_archive" ]]; then
    mkdir -p "$target/data/dist"
    rsync -a --delete "$stage/dashboard/dist/" "$target/data/dist/"
fi

systemctl --user restart astrbot.service
ready=false
for attempt in $(seq 1 60); do
    if systemctl --user is-active --quiet astrbot.service; then
        http_status=$(curl -sS --max-time 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:12396/ 2>/dev/null) || http_status=""
        if [[ "$http_status" == "426" || "$http_status" =~ ^[23][0-9]{2}$ ]]; then
            ready=true
            break
        fi
    fi
    sleep 2
done

if [[ "$ready" != true ]]; then
    journalctl --user -u astrbot.service -n 40 --no-pager >&2 || true
    echo "AstrBot did not become healthy after restart." >&2
    exit 1
fi

marker_tmp="$target/.DEPLOYED_COMMIT.$$"
printf '%s\n' "$commit" > "$marker_tmp"
mv -f -- "$marker_tmp" "$target/DEPLOYED_COMMIT"
printf 'AstrBot %s is active and HTTP health check passed.\n' "$commit"
