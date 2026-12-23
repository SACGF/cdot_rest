import argparse
import contextlib
import gzip
import ijson
import json
import logging
import re
import requests
import signal
import tempfile
from collections import defaultdict
from redis import Redis
from redis.exceptions import ResponseError

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from cdot import get_data_schema_int, models
from cdot.data_release import get_latest_combo_file_urls, get_latest_data_version_and_release, \
    get_latest_refseqgene_file_url

from cdot_rest.redis_data_provider import CONTIGS_KEY, GENE_BIN, REDIS_SCHEMA_KEY, REDIS_SCHEMA_VERSION, TX_BIN, \
    get_bin_keys, get_stored_schema_version


@contextlib.contextmanager
def _snapshots_paused(r: Redis):
    """ Turn off Redis's snapshot (RDB 'save') rules while loading, then take one snapshot when it's done.
        A BGSAVE forks Redis, and while the fork lives every page the loader writes is copied, so a snapshot
        started early in a load (which the save rules do) can double Redis's memory for the whole load. A
        snapshot after the load shares nearly all its pages. Snapshots of a half-loaded db are no use anyway:
        if Redis restarts mid-load it now comes back with the last complete one (issue #58) """
    try:
        save = r.config_get("save").get("save")
    except ResponseError as e:  # CONFIG renamed or denied by an ACL
        logging.warning("Can't pause Redis snapshots during the load (%s): a snapshot during it can double "
                        "Redis's memory", e)
        yield
        return
    if not save:  # Snapshots are off
        yield
        return

    logging.info("Pausing Redis snapshots during the load (save '%s')", save)
    r.config_set("save", "")
    # Python exits on SIGTERM (systemctl stop) without running 'finally', which would leave snapshots off
    try:
        previous_sigterm = signal.signal(signal.SIGTERM, _exit_on_sigterm)
    except ValueError:  # Only the main thread can set signal handlers
        previous_sigterm = None
    try:
        yield
        logging.info("Snapshotting Redis (BGSAVE)")
        r.bgsave()  # Scheduled for after any snapshot already running
    finally:
        r.config_set("save", save)
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
        logging.info("Restored Redis snapshots (save '%s')", save)


def _exit_on_sigterm(signum, _frame):
    raise SystemExit(128 + signum)


class _BinWriter:
    """ Collects the ids in each region bin (see BIN_SHIFT) and adds them to Redis in batches. Merging with other
        files' bins is the union SADD does """
    def __init__(self, r: Redis, kind):
        self.redis = r
        self.kind = kind
        self.bins = defaultdict(set)
        self.contigs = set()

    def add(self, contig, start, stop, id_):
        self.contigs.add(contig)
        for key in get_bin_keys(self.kind, contig, start, stop):
            self.bins[key].add(id_)

    def flush(self):
        if self.contigs:
            pipe = self.redis.pipeline(transaction=False)
            pipe.sadd(CONTIGS_KEY[self.kind], *self.contigs)
            for key, ids in self.bins.items():
                pipe.sadd(key, *ids)
            pipe.execute()
        self.bins.clear()
        self.contigs.clear()


class Command(BaseCommand):
    ANNOTATION_CONSORTIUMS = ["RefSeq", "Ensembl"]
    VALID_ANNOTATION_CONSORTIUMS = ', '.join(["'%s" % a for a in ANNOTATION_CONSORTIUMS])
    # Genome builds to pull when running 'latest' (see issues #11, #13). RedisDataProvider.GENOME_BUILDS must have
    # them all, or region queries on their contigs come back empty (#56, tested)
    LATEST_GENOME_BUILDS = ["GRCh37", "GRCh38", "T2T-CHM13v2.0"]
    # A gene's fields other than genome_builds (url, source, biotype, description...) are taken from
    # the file of the first of these builds it is in, whatever order the files are loaded in
    GENE_FIELDS_BUILD_PREFERENCE = ["GRCh38", "GRCh37", "T2T-CHM13v2.0"]
    # A staged load must have at least this fraction of the live transcript counts before we swap
    # it in - guards against a truncated/broken release replacing good data.
    MIN_STAGED_COUNT_RATIO = 0.9

    def add_arguments(self, parser):
        subparsers = parser.add_subparsers(dest='subcommand')
        parser_file = subparsers.add_parser("cdot_json", help="Single cdot JSON file")
        annotation_help = "One of " + Command.VALID_ANNOTATION_CONSORTIUMS
        parser_file.add_argument('--annotation-consortium', required=True, help=annotation_help)
        parser_file.add_argument('--cdot-data-version', required=True, help="Need to specify as using iterator to pull out json")
        parser_file.add_argument('filename', help="cdot json.gz file. Load a RefSeqGene file (eg "
                                                  "cdot-0.2.39.refseqgene.json.gz) after the RefSeq files")
        # No extra params - handles automatically
        parser_latest = subparsers.add_parser("latest", help="Automatically retrieve latest from cdot GitHub")
        parser_latest.add_argument('--force', action='store_true',
                                   help="Load even if the latest compatible release is already loaded (data "
                                        "written by older code that needs rewriting is reloaded without it)")
        # Skipping is the default. Accepted so installed cdot-update.service files that pass it still work
        parser_latest.add_argument('--if-newer', action='store_true', help=argparse.SUPPRESS)

        # Loading is additive/merge (genome_builds merge, counts accumulate, sets incl. region bins union),
        # so upgrading to a new release on top of an old one leaves stale data behind. --clear wipes the
        # Redis db first for a clean reload.
        for subparser in (parser_file, parser_latest):
            subparser.add_argument('--clear', action='store_true',
                                   help="Flush all existing data from Redis before loading (clean reload)")
        # --clear leaves the site empty while loading (and half-loaded if it fails). --staging-db loads
        # into a spare Redis db instead, then atomically swaps it with the live one (SWAPDB), so the
        # site serves the old release until the new one is complete. Needs RAM for both copies.
        parser_latest.add_argument('--staging-db', type=int,
                                   help="Load into this spare Redis db then swap it live (implies a clean reload)")


    def handle(self, *args, **options):
        # FLUSHDB of a loaded db can block Redis for longer than redis-py waits by default (5s, 10 retries: about 60s)
        redis_kwargs = {**settings.REDIS_KWARGS, "socket_timeout": None}
        live_redis = Redis(**redis_kwargs)
        subcommand = options["subcommand"]
        cdot_data_version = release = None
        if subcommand == "latest":
            cdot_data_version, release = get_latest_data_version_and_release()
            if cdot_data_version is None:
                raise CommandError("No data release on GitHub compatible with installed cdot client")
            if not options.get("force"):
                loaded_version = live_redis.get("cdot_data_version")
                if loaded_version is not None and loaded_version.decode() == cdot_data_version:
                    if (loaded_schema := get_stored_schema_version(live_redis)) == REDIS_SCHEMA_VERSION:
                        logging.info("cdot data release %s already loaded, nothing to do", cdot_data_version)
                        self._check_for_incompatible_release(cdot_data_version)
                        return
                    logging.info("cdot data release %s is loaded with Redis schema %d, this code writes %d - "
                                 "reloading", cdot_data_version, loaded_schema, REDIS_SCHEMA_VERSION)

        # A Redis snapshot (BGSAVE fork) running while we write copies every page we change, so can double
        # Redis's memory - that OOM-killed it on a 4 GB server (issue #58)
        with _snapshots_paused(live_redis):
            staging_db = options.get("staging_db")
            if staging_db is not None:
                live_db = settings.REDIS_KWARGS.get("db", 0)
                if staging_db == live_db:
                    raise CommandError(f"--staging-db must differ from the live Redis db ({live_db})")
                r = Redis(**{**redis_kwargs, "db": staging_db})
                logging.info("Loading into staging Redis db %d", staging_db)
                r.flushdb()
            else:
                r = live_redis
                if options.get("clear"):
                    logging.info("Clearing existing data from Redis (--clear)")
                    r.flushdb()
            # Loading adds to what is there, so data written by older code would be left in its layout (issue #51)
            stored_schema = get_stored_schema_version(r)
            schema_current = r.dbsize() == 0 or stored_schema == REDIS_SCHEMA_VERSION
            if subcommand == "latest" and not schema_current:
                raise CommandError(f"Redis holds data written by older code (schema {stored_schema}, this code writes "
                                   f"{REDIS_SCHEMA_VERSION}): load with --clear or --staging-db")

            try:
                self._load(r, subcommand, options, cdot_data_version, release)
            except BaseException:
                if staging_db is not None:
                    r.flushdb()  # Don't leave a partial copy using RAM
                raise

            if subcommand == "cdot_json":
                # 'latest' stores it with the release. A file added to data written by older code leaves the old
                # version, so that 'latest' reloads it
                if schema_current:
                    r.set(REDIS_SCHEMA_KEY, REDIS_SCHEMA_VERSION)
                else:
                    logging.warning("Redis holds data written by older code (schema %d, this code writes %d): load "
                                    "with --clear for a consistent layout", stored_schema, REDIS_SCHEMA_VERSION)
            if staging_db is not None:
                self._swap_staging_live(live_redis, r, live_db, staging_db)
        if subcommand == "latest":
            self._check_for_incompatible_release(cdot_data_version)

    def _load(self, r: Redis, subcommand, options, cdot_data_version, release):
        if subcommand == "cdot_json":
            annotation_consortium = options["annotation_consortium"]
            cdot_data_version = options["cdot_data_version"]
            if annotation_consortium not in Command.ANNOTATION_CONSORTIUMS:
                raise ValueError("--annotation-consortium must be one of " + Command.VALID_ANNOTATION_CONSORTIUMS)

            with gzip.open(options["filename"]) as cdot_json_file:
                self._insert_transcripts(r, cdot_data_version, annotation_consortium, cdot_json_file)
        elif subcommand == "latest":
            # eg 'cdot-0.2.32.ensembl.GRCh38.json.gz' -> annotation_consortium='ensembl'
            pattern = re.compile(r"cdot-\d+\.\d+\.\d+\.(ensembl|refseq)\.(.+)\.json\.gz")

            for browser_url in get_latest_combo_file_urls(Command.ANNOTATION_CONSORTIUMS, Command.LATEST_GENOME_BUILDS):
                filename = browser_url.rsplit("/", maxsplit=1)[-1]
                if m := pattern.match(filename):
                    annotation_consortium = m.group(1)
                    logging.info("Downloading annotation_consortium=%s, url=%s", annotation_consortium, browser_url)
                    with self._download(browser_url) as cdot_json_file:
                        self._insert_transcripts(r, cdot_data_version, annotation_consortium, cdot_json_file)

            # NG_ alignments are merged into the RefSeq transcripts, so must be loaded after them
            if refseqgene_url := get_latest_refseqgene_file_url():
                logging.info("Downloading RefSeqGene url=%s", refseqgene_url)
                with self._download(refseqgene_url) as cdot_json_file:
                    self._insert_refseqgene(r, cdot_json_file)
            else:
                logging.warning("cdot data release %s has no RefSeqGene file", cdot_data_version)

            # Record which cdot data release this came from, so we can display it on the front page (issue #11)
            self._store_release(r, cdot_data_version, release)

    @staticmethod
    @contextlib.contextmanager
    def _download(url):
        """ Stream the (compressed) file to a temp file on disk rather than holding it (and a BytesIO
            copy) in RAM - it's read more than once so it needs to be seekable, but it doesn't need to
            live in memory. Yields the opened gzip file. """
        with tempfile.NamedTemporaryFile(suffix=".json.gz") as tmp:
            with requests.get(url, timeout=60, stream=True) as response:
                response.raise_for_status()
                for chunk in response.iter_content(chunk_size=1 << 20):
                    tmp.write(chunk)
            tmp.flush()
            tmp.seek(0)
            with gzip.GzipFile(fileobj=tmp) as cdot_json_file:
                yield cdot_json_file

    @staticmethod
    def _swap_staging_live(live_redis: Redis, staging_redis: Redis, live_db, staging_db):
        """ Sanity check the staged load against what's live, then SWAPDB so it becomes live
            atomically, and flush the old data (now in the staging db). """
        for key in ("refseq_count", "ensembl_count"):
            staged = int(staging_redis.get(key) or 0)
            live = int(live_redis.get(key) or 0)
            if staged == 0 or staged < live * Command.MIN_STAGED_COUNT_RATIO:
                staging_redis.flushdb()
                raise CommandError(f"Staged {key}={staged} vs live {live} - not swapping in")
        logging.info("Swapping staging db %d with live db %d", staging_db, live_db)
        live_redis.swapdb(live_db, staging_db)
        staging_redis.flushdb()

    @staticmethod
    def _check_for_incompatible_release(compatible_version):
        """ get_latest_data_version_and_release() skips releases with a different data schema, so
            after a schema bump scheduled runs would quietly stay on old data. Fail loudly instead,
            so the server's cdot client gets upgraded. """
        response = requests.get("https://api.github.com/repos/SACGF/cdot/releases?per_page=100", timeout=60)
        response.raise_for_status()
        compatible_schema = get_data_schema_int(compatible_version)
        for release in response.json():
            tag_name = release["tag_name"]
            if tag_name.startswith("data_v"):
                data_version = tag_name.removeprefix("data_v")
                if get_data_schema_int(data_version) > compatible_schema:
                    raise CommandError(f"cdot data release {data_version} needs a newer cdot client "
                                       f"(loaded {compatible_version}) - upgrade cdot on this server")

    @staticmethod
    def _store_release(r: Redis, cdot_data_version, release):
        logging.info("Storing cdot data release %s", cdot_data_version)
        r.set("cdot_data_version", cdot_data_version)
        r.set(REDIS_SCHEMA_KEY, REDIS_SCHEMA_VERSION)
        # GitHub release dict - link the front page to the actual release page
        if release_url := release.get("html_url"):
            r.set("cdot_release_url", release_url)
        else:
            r.delete("cdot_release_url")

    @staticmethod
    def _merge_genome_builds(existing_json, new_json):
        """ Combine the genome_builds of a transcript already in Redis with a newly read copy
            (eg the GRCh37 and GRCh38 records for the same accession), keeping the new copy's
            other fields. Returns a JSON string ready to store. """
        existing = json.loads(existing_json)
        new = json.loads(new_json)
        genome_builds = existing.get("genome_builds") or {}
        genome_builds.update(new.get("genome_builds") or {})
        new["genome_builds"] = genome_builds
        return json.dumps(new)

    @classmethod
    def _gene_fields_rank(cls, gene):
        """ Position in GENE_FIELDS_BUILD_PREFERENCE of the best build the gene is on (lower is better) """
        preference = cls.GENE_FIELDS_BUILD_PREFERENCE
        ranks = [preference.index(build) for build in gene.get("genome_builds") or {} if build in preference]
        return min(ranks, default=len(preference))

    @classmethod
    def _merge_gene(cls, existing_json, new_json):
        """ As _merge_genome_builds, but the other fields come from the copy with the preferred build
            (see GENE_FIELDS_BUILD_PREFERENCE). The stored copy holds the fields of its best build, so
            the new copy replaces them when its build is as good or better. """
        existing = json.loads(existing_json)
        new = json.loads(new_json)
        genome_builds = existing.get("genome_builds") or {}
        fields = new if cls._gene_fields_rank(new) <= cls._gene_fields_rank(existing) else existing
        genome_builds.update(new.get("genome_builds") or {})
        return json.dumps({**fields, "genome_builds": genome_builds})


    def _insert_refseqgene(self, r: Redis, cdot_json_file):
        """ RefSeqGenes (NG_) and LRG -> NG_ index. Merge genome_builds, as data with 'refseqgene' in
            the per-build files has each build's placements there. Data without 'refseqgene' has nothing
            to add. The RefSeqGene file's transcript alignments are merged into the stored transcripts. """
        logging.info("Adding RefSeqGenes")
        cdot_json_file.seek(0)
        for accession, refseqgene in ijson.kvitems(cdot_json_file, 'refseqgene', use_float=True):
            if transcripts := refseqgene.pop("transcripts", None):
                self._insert_refseqgene_alignments(r, accession, transcripts)
            key = f"refseqgene:{accession}"
            refseqgene_json = json.dumps(refseqgene)
            if existing_json := r.get(key):
                refseqgene_json = self._merge_genome_builds(existing_json, refseqgene_json)
            r.set(key, refseqgene_json)
            if lrg := refseqgene.get("lrg"):
                r.set(f"lrg_refseqgene:{lrg}", accession)

    @staticmethod
    def _insert_refseqgene_alignments(r: Redis, accession, alignments_by_transcript):
        """ Put each transcript's alignments on the NG_ into alt_alignments of its first build, where
            the cdot client looks for them, and add them to the NG_'s region bins. Transcripts not
            loaded are skipped. """
        transcript_ids = list(alignments_by_transcript)
        merged = {}
        tx_bins = _BinWriter(r, TX_BIN)
        for transcript_id, transcript_json in zip(transcript_ids, r.mget(transcript_ids)):
            if transcript_json is None:
                continue
            transcript = json.loads(transcript_json)
            alignments = alignments_by_transcript[transcript_id]
            build_data = next(iter(transcript["genome_builds"].values()))
            build_data.setdefault("alt_alignments", {})[accession] = alignments
            merged[transcript_id] = json.dumps(transcript)
            for alignment in alignments:
                tx_bins.add(accession, *models.get_span(alignment), transcript_id)
        if merged:
            r.mset(merged)
            tx_bins.flush()

    BATCH_SIZE = 10000

    def _flush_merged(self, r: Redis, batch, merge=None):
        """ Write a batch of {key: json} (transcripts or genes) to Redis, merging genome_builds
            with any existing copy. The same accession/gene appears in multiple per-build files
            (eg RefSeq NM_x.y is in both the GRCh37 and GRCh38 files, each with only its own
            build) - merge rather than overwrite, so we don't lose alignments. Returns the number
            of keys new to Redis (so counts stay idempotent across re-imports). """
        merge = merge or self._merge_genome_builds
        accessions = list(batch)
        existing = r.mget(accessions)
        merged = {}
        new_accessions = 0
        for accession, existing_json in zip(accessions, existing):
            if existing_json is None:
                merged[accession] = batch[accession]
                new_accessions += 1
            else:
                merged[accession] = merge(existing_json, batch[accession])
        r.mset(merged)
        return new_accessions

    def _insert_transcripts(self, r: Redis, cdot_data_version, annotation_consortium, cdot_json_file):
            # Loading it all into RAM via json was killed from lack of memory on a 4gig server, so
            # using ijson. We also stream transcripts straight into Redis as we read them (flushing
            # each batch) rather than buffering the whole file's JSON - holding every transcript's
            # serialized JSON at once was the peak memory consumer.
            logging.info("Reading and inserting transcripts into Redis...")
            versions_by_accession = {}  # versionless accession -> set of full accessions
            tx_by_gene = defaultdict(set)
            tx_bins = _BinWriter(r, TX_BIN)
            lrg_transcripts = {}  # LRG transcript (LRG_1t1) -> RefSeq accession
            new_accessions = 0
            alignments = 0  # transcripts read: one alignment each, as a file is one build
            batch = {}

            for transcript_id, transcript in ijson.kvitems(cdot_json_file, 'transcripts', use_float=True):
                alignments += 1
                transcript["cdot_data_version"] = cdot_data_version
                batch[transcript_id] = json.dumps(transcript)
                versionless = transcript_id.rsplit(".", 1)[0]
                versions_by_accession.setdefault(versionless, set()).add(transcript_id)
                if lrg := transcript.get("lrg"):
                    lrg_transcripts[f"lrg_transcript:{lrg}"] = transcript_id
                if gene_name := transcript.get("gene_name"):
                    tx_by_gene[gene_name].add(transcript_id)
                # Region bins hold the span of each alignment, the query looks up the exons
                for build_data in transcript["genome_builds"].values():
                    for contig, alignment in models.get_alignments(build_data):
                        tx_bins.add(contig, *models.get_span(alignment), transcript_id)
                if len(batch) >= self.BATCH_SIZE:
                    new_accessions += self._flush_merged(r, batch)
                    batch.clear()
                    tx_bins.flush()
            if batch:  # final partial batch
                new_accessions += self._flush_merged(r, batch)
                batch.clear()
            tx_bins.flush()

            # Store eg "refseq_count" or "ensembl_count" - accumulate across per-build files
            key = annotation_consortium.lower() + "_count"
            r.incrby(key, new_accessions)
            r.incrby("alignment_count", alignments)

            logging.info("Adding gene data")
            cdot_json_file.seek(0)
            # Genes have per-build genome_builds too - merge, or the last file loaded wins
            genes_data = {}
            gene_bins = _BinWriter(r, GENE_BIN)
            for gene_id, gene in ijson.kvitems(cdot_json_file, 'genes', use_float=True):
                if gene_symbol := gene["gene_symbol"]:
                    genes_data[gene_symbol] = json.dumps(gene)
                    for placements in (gene.get("genome_builds") or {}).values():
                        for placement in placements:
                            gene_bins.add(placement["contig"], placement["start"], placement["stop"], gene_symbol)
                    if len(genes_data) >= self.BATCH_SIZE:
                        self._flush_merged(r, genes_data, merge=self._merge_gene)
                        genes_data.clear()
                        gene_bins.flush()
            if genes_data:
                self._flush_merged(r, genes_data, merge=self._merge_gene)
            del genes_data
            gene_bins.flush()

            logging.info("Adding transcripts for gene names")
            for gene_name, transcript_set in tx_by_gene.items():
                r.sadd(f"transcripts:{gene_name}", *tuple(transcript_set))

            logging.info("Adding versionless accession -> versions index")
            for versionless, version_set in versions_by_accession.items():
                r.sadd(f"versions:{versionless}", *tuple(version_set))
            del versions_by_accession
            if lrg_transcripts:
                r.mset(lrg_transcripts)

            self._insert_refseqgene(r, cdot_json_file)
