#!/usr/bin/env bash
# Update cdotlib.org to the latest main: pull, install Python dependencies, collect static files,
# restart gunicorn and check it answers. Run as root on the server:
#
#   sudo bash /opt/cdot_rest/config/deploy.sh
#
# Everything in the checkout runs as the cdot user. The systemd units and nginx config are not
# installed by this script (the server's copies can be edited by hand or by Certbot): it says when
# they differ from config/, to merge by hand.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Error: run as root: sudo bash $0" >&2
    exit 1
fi

REPO=/opt/cdot_rest
APP_USER=cdot
DEPLOY_LOG=/var/lib/cdot_rest/deploys.log
HEALTH_URL="http://localhost:8000/capabilities"  # ALLOWED_HOSTS has localhost, not 127.0.0.1
HEALTH_WAIT_SECONDS=60

# A login shell, so uv is found on the cdot user's PATH (~/.local/bin)
as_user() { sudo -u "$APP_USER" -H bash -lc "cd $REPO && $*"; }
cdot_version() { as_user ".venv/bin/python -c 'import cdot; print(cdot.__version__)'"; }
# The commit's copy of this script, empty before it existed
deploy_sh_blob() { as_user "git rev-parse HEAD:config/deploy.sh" 2>/dev/null || true; }

cd "$REPO"
if ! as_user "command -v uv" >/dev/null; then
    echo "Error: uv is not on the $APP_USER user's PATH (https://docs.astral.sh/uv/)" >&2
    exit 1
fi

echo "==> Pulling latest code"
OLD="${CDOT_DEPLOY_OLD:-$(as_user "git rev-parse HEAD")}"
OLD_CDOT="${CDOT_DEPLOY_OLD_CDOT:-$(cdot_version)}"
BEFORE=$(deploy_sh_blob)
as_user "git pull --ff-only"
# Bash keeps running the copy of this script it started with, so if the pull changed it,
# start the new one (its pull is then a no-op)
if [[ -z "${CDOT_DEPLOY_REEXEC:-}" && "$(deploy_sh_blob)" != "$BEFORE" ]]; then
    echo "    deploy.sh changed, restarting it"
    CDOT_DEPLOY_REEXEC=1 CDOT_DEPLOY_OLD="$OLD" CDOT_DEPLOY_OLD_CDOT="$OLD_CDOT" exec bash "$REPO/config/deploy.sh"
fi
NEW=$(as_user "git rev-parse HEAD")

echo "==> Installing Python dependencies"
as_user "uv pip install --python .venv/bin/python -r requirements.txt"
NEW_CDOT=$(cdot_version)
echo "    cdot $OLD_CDOT -> $NEW_CDOT"

echo "==> Checking Django"
as_user ".venv/bin/python manage.py check"

echo "==> Collecting static files"
# nginx serves these (and llms.txt, robots.txt etc) from cdot_rest/sitestatic
as_user ".venv/bin/python manage.py collectstatic --noinput"

echo "==> Restarting gunicorn"
systemctl restart gunicorn
install -d -m 755 "$(dirname "$DEPLOY_LOG")"
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $OLD $NEW cdot=$NEW_CDOT" >> "$DEPLOY_LOG"

echo "==> Waiting for $HEALTH_URL"
HEALTHY=""
for _ in $(seq 1 "$HEALTH_WAIT_SECONDS"); do
    if BODY=$(curl -fsS "$HEALTH_URL" 2>/dev/null); then
        HEALTHY=1
        echo "    answering: $BODY"
        break
    fi
    sleep 1
done
if [[ -z "$HEALTHY" ]]; then
    echo "Error: $HEALTH_URL did not answer within ${HEALTH_WAIT_SECONDS}s" >&2
    echo "       systemctl status gunicorn; tail /var/log/cdot_rest/gunicorn.log" >&2
    exit 1
fi

echo "==> Checking the Redis data was written by this code's loader"
# When a change to the loader needs the data rewritten (REDIS_SCHEMA_VERSION, issue #51), start the update
# now rather than waiting for the timer. 'latest' reloads the release, with whatever downtime the unit's
# options give (--clear: 503 for ~20 mins). Until then the site serves the data in the old layout
if ! as_user ".venv/bin/python manage.py check_redis_schema"; then
    if [[ -f /lib/systemd/system/cdot-update.service ]]; then
        echo "    starting cdot-update.service to reload it (journalctl -u cdot-update -f)"
        systemctl start --no-block cdot-update.service
    else
        echo "    cdot-update.service is not installed, reload by hand:"
        echo "      sudo -u $APP_USER $REPO/.venv/bin/python $REPO/manage.py import_transcript_json latest --clear"
    fi
fi

echo "==> Checking server config against config/"
for unit in gunicorn.service cdot-update.service cdot-update.timer; do
    if [[ ! -f "/lib/systemd/system/$unit" ]]; then
        echo "    $unit is not installed (README.md, Install)"
    elif ! cmp -s "$REPO/config/$unit" "/lib/systemd/system/$unit"; then
        echo "    $unit differs: diff $REPO/config/$unit /lib/systemd/system/$unit"
        echo "      merge by hand, then systemctl daemon-reload"
    fi
done
if ! cmp -s "$REPO/config/nginx.conf" /etc/nginx/nginx.conf; then
    echo "    nginx.conf differs: diff $REPO/config/nginx.conf /etc/nginx/nginx.conf"
    echo "      merge by hand (Certbot edits the installed copy), then nginx -t && systemctl reload nginx"
fi

if [[ "$OLD_CDOT" != "$NEW_CDOT" ]]; then
    echo "==> cdot changed ($OLD_CDOT -> $NEW_CDOT)"
    echo "    Redis indexes are built by the cdot that loaded the data. If the loaded release needs"
    echo "    this cdot, reload it (API returns 503 for ~20 mins):"
    echo "      sudo -u $APP_USER $REPO/.venv/bin/python $REPO/manage.py import_transcript_json latest --clear --force"
    echo "      systemctl reload gunicorn   # workers cache responses"
fi
echo "==> Done ($(as_user "git describe --tags --always HEAD"), cdot $NEW_CDOT)"
