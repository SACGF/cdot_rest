# cdot_rest

REST server for [cdot](https://github.com/SACGF/cdot/).

We host historical versions of RefSeq and Ensembl transcripts (GRCh37, GRCh38 and T2T-CHM13v2.0)
to resolve [HGVS](http://varnomen.hgvs.org/).

Public instance: **https://cdotlib.org**

## API

See the [API documentation](https://cdotlib.org/static/api-docs.html) (served from `/static/api-docs.html`).

Transcript data is stored in Redis. The front page shows the loaded
[cdot data release](https://github.com/SACGF/cdot/releases).

## Loading data

Run from the project directory inside the virtual environment:

```bash
sudo su cdot
cd /opt/cdot_rest
source .venv/bin/activate
```

### Latest (recommended)

Download the latest cdot data [release](https://github.com/SACGF/cdot/releases) (RefSeq and
Ensembl, GRCh37 + GRCh38 + T2T-CHM13v2.0) straight from GitHub and load it. The release version is
recorded and shown on the front page. It does nothing if that release is already loaded by this
version of the loader. Data written by an older loader that needs rewriting (`REDIS_SCHEMA_VERSION`) is
reloaded, which needs `--clear` or `--staging-db`. Pass `--force` to load the release again anyway:

```bash
python3 manage.py import_transcript_json latest
```

### A specific file

Download a file from the [cdot releases](https://github.com/SACGF/cdot/releases) (or
[create the data from scratch](https://github.com/SACGF/cdot/wiki/Create-data-from-scratch)),
then load it, passing the consortium and data version:

```bash
python3 manage.py import_transcript_json cdot_json \
    --annotation-consortium=RefSeq --cdot-data-version=0.2.32 \
    cdot-0.2.32.refseq.GRCh38.json.gz

python3 manage.py import_transcript_json cdot_json \
    --annotation-consortium=Ensembl --cdot-data-version=0.2.32 \
    cdot-0.2.32.ensembl.GRCh38.json.gz
```

The same accession can appear in multiple per-build files (eg a RefSeq transcript in both the
GRCh37 and GRCh38 files); the loader merges their `genome_builds` rather than overwriting, so you
can load builds separately.

RefSeqGene (`NG_`) and LRG data is in a separate file (eg `cdot-0.2.39.refseqgene.json.gz`). Load it
the same way (`--annotation-consortium=RefSeq`), after the RefSeq files, as its alignments are merged
into the RefSeq transcripts already loaded.

Because loading is additive, upgrading to a new release on top of an old one leaves stale data
behind (accessions dropped in the new release, drifting counts). Pass `--clear` to flush the Redis
db first for a clean reload — it works with either subcommand and clears before loading anything:

```bash
python3 manage.py import_transcript_json latest --clear
```

### Automatic updates

A systemd timer checks GitHub daily and loads a new data release when one is published. It flushes
Redis and reloads, so the site is down for the load (~20 mins). The release version is stored last, so if
a load fails the next run retries it.

On a 4 GB server keep some swap. The loader turns off Redis's snapshot (`save`) rules while it writes,
restores them afterwards, and takes one snapshot (`BGSAVE`) once the load is done: a snapshot forks Redis, and
a fork alive during the load copies every page the load writes, which can double Redis's memory. That
OOM-killed Redis, and it restarted with a half-loaded snapshot (#58). If Redis's `CONFIG` command is renamed
or denied to the loader it logs a warning and loads with snapshots on.

With RAM for two full copies of the data (8GB), change `--clear` to `--staging-db=1` in
`cdot-update.service` to avoid the downtime: it loads into a spare Redis db and swaps it live with
`SWAPDB` once complete, and a failed or short load never replaces the live data.

```bash
# As root
cp config/cdot-update.service config/cdot-update.timer /lib/systemd/system
systemctl daemon-reload
systemctl enable --now cdot-update.timer

systemctl start --no-block cdot-update   # run a check now, in the background (a load takes ~20 mins)
journalctl -u cdot-update -f             # follow the logs - Ctrl-C to stop watching, the job carries on
systemctl status cdot-update             # "inactive (dead)" + status=0/SUCCESS when finished
```

Without `--no-block`, `systemctl start` waits until the load has finished.

The job fails (shows in `systemctl --failed`) if a newer data release needs a newer cdot client
(a data schema change). Upgrade cdot on the server to pick it up.

The `load latest data` GitHub workflow loads the latest release into a Redis container every 4
hours (when it has not loaded it before) and on pull requests that change the loader, so a release
the loader cannot read usually fails there, with an email from GitHub, before the server tries it.

To copy files onto the server first:

```bash
scp -i ~/.ssh/variantgrid-cloud.pem \
    cdot-0.2.32.refseq.GRCh38.json.gz cdot-0.2.32.ensembl.GRCh38.json.gz \
    ubuntu@cdotlib.org:/data/incoming
```

## Install

```bash
sudo bash
apt-get update
apt-get upgrade -y

apt-get install -y git-core redis nginx

# uv (https://docs.astral.sh/uv/) - manages the Python virtual environment
curl -LsSf https://astral.sh/uv/install.sh | sh

# User and source code
SYSTEM_CDOT_USER=cdot
CDOT_REST_INSTALL_DIR=/opt/cdot_rest

id -u ${SYSTEM_CDOT_USER} &>/dev/null || useradd ${SYSTEM_CDOT_USER} --create-home --shell "/bin/bash"
mkdir -p ${CDOT_REST_INSTALL_DIR}
chown ${SYSTEM_CDOT_USER} ${CDOT_REST_INSTALL_DIR}
chgrp ${SYSTEM_CDOT_USER} ${CDOT_REST_INSTALL_DIR}

su ${SYSTEM_CDOT_USER}
CDOT_REST_INSTALL_DIR=/opt/cdot_rest  # Again, for the user
cd ${CDOT_REST_INSTALL_DIR}
if [ ! -e ${CDOT_REST_INSTALL_DIR}/.git ]; then
    git clone https://github.com/sacgf/cdot_rest.git .
fi

# Python libraries (gunicorn is included in requirements.txt)
uv venv .venv
source /opt/cdot_rest/.venv/bin/activate
uv pip install -r requirements.txt
```

> **Note:** `requirements.txt` currently pins `cdot` to its git `main` branch — the `latest`
> loader needs `get_latest_combo_file_urls` / `get_latest_data_version_and_release`, which are not
> yet in a PyPI release. Re-pin to a PyPI version once one is published.

### Services

```bash
# As root
mkdir /var/log/cdot_rest
chown cdot /var/log/cdot_rest
mkdir /run/gunicorn
chown cdot /run/gunicorn/

cp config/gunicorn.service /lib/systemd/system
systemctl enable gunicorn
systemctl start gunicorn
```

nginx terminates TLS and proxies to gunicorn — see [`config/nginx.conf`](config/nginx.conf).

Also install the [automatic updates](#automatic-updates) timer.

## Updating a deployed server

```bash
sudo bash /opt/cdot_rest/config/deploy.sh
```

As root, it runs everything in the checkout as the `cdot` user: pulls `main`, installs `requirements.txt`
with uv, runs `manage.py check` and `collectstatic` (nginx serves static files, and llms.txt, robots.txt
etc, from `cdot_rest/sitestatic`), restarts gunicorn and waits for `/capabilities` to answer. Each deploy
is logged to `/var/lib/cdot_rest/deploys.log`.

It does not install the systemd units or the nginx config, as the server's copies are edited by hand
and by Certbot. It lists any that differ from `config/`: merge those by hand (`/lib/systemd/system`
for the units, then `systemctl daemon-reload`; nginx then `nginx -t && systemctl reload nginx`).

When the loader now writes another Redis schema than the loaded data has (`manage.py check_redis_schema`),
it starts `cdot-update.service` to reload the data (with `--clear` that is ~20 mins of 503). Until then the
site serves the data in the old layout, and logs a warning.

When the cdot version changes it prints how to reload the data, needed when the loaded release
needs the new client (see [Automatic updates](#automatic-updates)).

## Development

```bash
uv pip install -r requirements-test.txt
python3 manage.py test
```
