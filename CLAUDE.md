# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`cdot_rest` is a Django web service that serves [cdot](https://github.com/SACGF/cdot/)
transcript/gene data over REST so clients can resolve [HGVS](http://varnomen.hgvs.org/)
against historical RefSeq and Ensembl transcripts (GRCh37, GRCh38, T2T-CHM13v2.0). Public
instance: https://cdotlib.org

There is **no relational database** — all data lives in Redis, loaded by a management command.
Django serves read-only HTTP endpoints on top of it. gunicorn runs the app in production;
nginx terminates TLS and proxies to it.

## Commands

```bash
source .venv/bin/activate                      # uv-managed venv

# Tests (no DB, no live Redis - uses fakeredis + Django SimpleTestCase). CI runs them on every push and PR
# (.github/workflows/tests.yml)
python3 manage.py test
python3 manage.py test cdot_rest.tests.BatchTranscriptsViewTests             # one class
python3 manage.py test cdot_rest.tests.BatchTranscriptsViewTests.test_mixed_batch  # one test

# Load data into Redis (requires a running Redis on localhost:6379, db 0)
python3 manage.py import_transcript_json latest --clear   # skips if already loaded (what the cdot-update.timer runs)
python3 manage.py import_transcript_json latest --clear --force   # reload the same release (a REDIS_SCHEMA_VERSION bump does this without --force)
python3 manage.py import_transcript_json cdot_json \
    --annotation-consortium=RefSeq --cdot-data-version=0.2.32 \
    cdot-0.2.32.refseq.GRCh38.json.gz [--clear]

# Update the production server (as root on it): pull, uv install, check, collectstatic, restart gunicorn,
# wait for /capabilities. Does not install config/ units or nginx.conf, it lists any that differ
sudo bash /opt/cdot_rest/config/deploy.sh
```

Dependencies are managed with [uv](https://docs.astral.sh/uv/); `requirements*.txt` are
compiled from `requirements*.in`. `cdot` comes from PyPI (`>=0.2.42`, which handles
`alt_alignments`, LRG/NG_ contigs in region queries, the separate RefSeqGene file and data 0.2.41). Upgrade it with `uv pip compile requirements.in -o
requirements.txt --upgrade-package cdot` (and the same for `requirements-test`).

## Architecture

**Redis is the entire data layer.** The key schema (set by `import_transcript_json`, read by
the views) is the contract that ties the two halves together:

- `<accession>` (e.g. `NM_000059.3`) → JSON transcript
- `<gene_symbol>` (e.g. `BRCA2`) → JSON gene
- `versions:<versionless_accession>` → Redis set of full accessions (powers versionless lookup)
- `transcripts:<gene_name>` → Redis set of transcript accessions for a gene
- `lrg_transcript:<LRG_1t1>` → RefSeq transcript accession of an LRG transcript
- `refseqgene:<NG_accession>` → JSON RefSeqGene record (`genome_builds` merged across files)
- `lrg_refseqgene:<LRG_1>` → RefSeqGene (NG_) accession of an LRG
- `tx_bin:<contig>:<n>` → Redis set of transcript accessions with an alignment overlapping bin `n` of the contig,
  ie bases `n << BIN_SHIFT` up to `(n + 1) << BIN_SHIFT` (65,536 bp). Region queries `SUNION` the bins covering
  the region, then cdot filters the transcripts on their exact coordinates (#50)
- `gene_bin:<contig>:<n>` → Redis set of gene symbols with a placement overlapping bin `n` (`/genes/region`)
- `tx_contigs` / `gene_contigs` → sets of the contigs with bins, so an unknown contig is a 404, not an empty result
- `refseq_count` / `ensembl_count` (transcript versions), `alignment_count` (transcript/build pairs), `cdot_data_version`, `cdot_release_url` → front-page metadata
- `cdot_rest_schema` → `REDIS_SCHEMA_VERSION` (`redis_data_provider.py`) of the loader that wrote the data

**Bump `REDIS_SCHEMA_VERSION` in any change to what the loader writes** (a new key, or a change to what a
key holds). `latest` then reloads an already-loaded release, and `deploy.sh` starts that reload
(`check_redis_schema`). Views serve data with an older schema (logging a warning) until it's reloaded, so
reading code may need to handle the old layout for that window (#51).

**`cdot_rest/views.py`** — plain Django function views, no DRF. Two access styles:
1. Direct Redis reads via `_get_redis()` for the simple key lookups (transcript, gene, batch).
   Versionless accessions (no `.`) expand through the `versions:` set, sorted *numerically* by
   version (`_version_sort_key`, so `.10` sorts after `.2`).
2. `RedisDataProvider` (`cdot_rest/redis_data_provider.py`) for gene/region/tag queries — it
   subclasses cdot's `LocalDataProvider` and overrides the `_get_*` accessors to read Redis,
   decoding transcripts and genes into `cdot.models` structs as cdot's own providers do (#47).
   For region queries `_get_contig_interval_tree` returns a `_BinnedRegion`, which answers cdot's
   `tree[start:end]` from the region bins.
   This reuses cdot's ranking/selection logic so the server stays consistent with the cdot
   client library. Tags ranking is intentionally left client-side (issue #12).

All read views are wrapped in `@cache_page`. The batch endpoint (`transcripts`) is POST-only,
CSRF-exempt, capped at `MAX_BATCH_SIZE` ids.

**`cdot_json/management/commands/import_transcript_json.py`** — the loader. Key invariants:
- Parses gzipped cdot JSON with **ijson** (streaming) — loading the whole file via `json`
  OOM-killed a 4 GB server.
- Loading is **additive/merge, not overwrite**: the same accession appears in multiple
  per-build files, so `genome_builds` are merged (`_merge_genome_builds`), counts only count
  accessions new to Redis (idempotent re-import), and region bins are set unions. Use `--clear`
  (`flushdb`) when upgrading releases to avoid stale accessions.
- A gene's fields other than `genome_builds` (`url`, `source`, `biotype`...) come from its GRCh38
  file, then GRCh37, then T2T, whatever the load order (`_merge_gene`).
- RefSeqGene (`NG_`) alignments come from the release's separate RefSeqGene file
  (`refseqgene.transcripts`). `_insert_refseqgene` puts them in `alt_alignments` of each stored
  transcript's first build (where the cdot client looks), so it must run after the RefSeq files.
- Redis snapshots (`save` rules) are off for the load and restored after it, even on SIGTERM, followed by one
  `BGSAVE` (`_snapshots_paused`): a BGSAVE fork alive while loading copies every page written, doubling
  Redis's memory, which OOM-killed it on the 4 GB server (#58).
- `--staging-db N` (latest only) loads into a spare db, sanity checks counts against live, then
  `SWAPDB`s it live and flushes the old copy. No downtime but needs RAM for two copies.

`cdot_rest/tests.py` holds all tests (SimpleTestCase + fakeredis). The OpenAPI spec
(`cdot_rest/static/openapi.yaml`) and docs are hand-edited static files; tests guard that the
spec parses and its internal `$ref`s resolve.

For agent/LLM discovery (issue #15), `cdot_rest/static/llms.txt` is a Markdown crib (with curl
examples) served at the *root* path `/llms.txt` by nginx (`alias` in `config/nginx.conf`, same
pattern as `/favicon.ico` and `/robots.txt`) — not a Django view, since it's a flat file and
that's where agents look. It links to `/static/openapi.yaml` for the machine-readable spec.
