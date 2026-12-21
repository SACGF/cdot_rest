import pickle
from codecs import decode
from types import SimpleNamespace

import msgspec
import redis

from cdot import models
from cdot.hgvs.dataproviders import LocalDataProvider


# The Redis keys written by import_transcript_json are a contract with the code that reads them. Bump this in
# any change that needs the stored data rewritten (new keys, or a change to what a key holds): `latest` then
# reloads data written by older code, even when that release is already loaded (issue #51)
REDIS_SCHEMA_VERSION = 2  # 2: region bins (tx_bin:, gene_bin:) replaced pickled interval trees (#50)
REDIS_SCHEMA_KEY = "cdot_rest_schema"


def get_stored_schema_version(r: redis.Redis) -> int:
    """ Schema version of the data in Redis. 0 for data loaded before it was recorded """
    if version := r.get(REDIS_SCHEMA_KEY):
        return int(version)
    return 0


# Region queries (issue #50). A contig is cut into bins of 2**BIN_SHIFT bp, and each bin's key holds a set of the
# ids (transcript accessions or gene symbols) with an alignment/placement overlapping it. A query reads the
# bins covering the region: a superset of the ids overlapping it, which callers filter on exact coordinates.
BIN_SHIFT = 16
TX_BIN = "tx_bin"  # tx_bin:<contig>:<n> -> transcript accessions
GENE_BIN = "gene_bin"  # gene_bin:<contig>:<n> -> gene symbols
# Contigs with bins of each kind (so an unknown contig is told from an empty region)
CONTIGS_KEY = {TX_BIN: "tx_contigs", GENE_BIN: "gene_contigs"}


def get_bins(start, stop):
    """ Bin numbers overlapping the 0-based half-open span start..stop """
    if stop <= start:
        return range(0)
    return range(start >> BIN_SHIFT, ((stop - 1) >> BIN_SHIFT) + 1)


def get_bin_keys(kind, contig, start, stop):
    return [f"{kind}:{contig}:{n}" for n in get_bins(start, stop)]


def get_ids_for_region(r: redis.Redis, kind, contig, start, stop) -> set[str]:
    """ Ids of kind TX_BIN or GENE_BIN that may overlap contig:start..stop (half-open), for the caller to filter """
    if bin_keys := get_bin_keys(kind, contig, start, stop):
        return {decode(m) for m in r.sunion(bin_keys)}
    return set()


def get_legacy_interval_tree(r: redis.Redis, key):
    """ Data loaded before REDIS_SCHEMA_VERSION 2 has a pickled IntervalTree in place of bins. Read until it is
        reloaded (deploy.sh starts that), so region queries don't come back empty in between. None if it isn't
        one. Remove once no server has schema 1 data """
    if (data := r.get(key)) and data.startswith(b"\x80"):  # Pickle protocol 2+, JSON is never binary
        try:
            return pickle.loads(data)
        except pickle.UnpicklingError:
            pass
    return None


class _BinnedRegion:
    """ What LocalDataProvider.get_tx_for_region needs from an interval tree: tree[start:stop] gives items
        with .data, the transcript ids that may overlap. Read from the contig's bins """
    def __init__(self, r: redis.Redis, contig):
        self.redis = r
        self.contig = contig

    def __getitem__(self, region: slice):
        ids = get_ids_for_region(self.redis, TX_BIN, self.contig, region.start, region.stop)
        return [SimpleNamespace(data=transcript_id) for transcript_id in sorted(ids)]


def get_transcript_key(r: redis.Redis, accession):
    """ Redis key of a transcript - an LRG transcript (LRG_1t1) is stored as its RefSeq transcript """
    if accession.startswith("LRG_"):
        if refseq_accession := r.get(f"lrg_transcript:{accession}"):
            return refseq_accession.decode()
    return accession


def get_refseqgene_for_lrg(r: redis.Redis, lrg):
    """ RefSeqGene (NG_) accession of an LRG (eg 'LRG_1'), None if unknown """
    if accession := r.get(f"lrg_refseqgene:{lrg}"):
        return accession.decode()
    return None


class UnknownContigError(LookupError):
    pass


class RedisDataProvider(LocalDataProvider):
    # The genome builds import_transcript_json loads (its LATEST_GENOME_BUILDS). cdot's default is GRCh37 and GRCh38 only, and a region query
    # skips the transcripts on a contig of a build it doesn't know, so T2T regions came back empty (issue #56)
    GENOME_BUILDS = ["GRCh37", "GRCh38", "T2T-CHM13v2.0"]

    def __init__(self, r: redis.Redis):
        super().__init__(assemblies=self.GENOME_BUILDS)
        self.redis = r

    def _get_contig_interval_tree(self, alt_ac):
        """ Something indexed like an IntervalTree, from the contig's bins (issue #50). Raises UnknownContigError
            if alt_ac is not a contig (unknown, or the key of a gene or transcript) """
        if self.redis.sismember(CONTIGS_KEY[TX_BIN], alt_ac):
            return _BinnedRegion(self.redis, alt_ac)
        if (iv_tree := get_legacy_interval_tree(self.redis, alt_ac)) is not None:
            return iv_tree
        raise UnknownContigError(alt_ac)

    # Transcripts and genes are decoded into cdot.models structs, as cdot's own providers hold (issue #47).
    # Unknown fields (from data newer than the installed cdot) are skipped. The views that serve
    # transcript/gene JSON read Redis directly, so what they return is unchanged.

    def _get_transcript(self, tx_ac):
        if t_bytes := self.redis.get(get_transcript_key(self.redis, tx_ac)):
            return msgspec.json.decode(t_bytes, type=models.Transcript)
        return None

    def _get_transcripts(self, tx_acs) -> dict:
        """ One MGET rather than a GET per transcript (gene, tags and region queries all come through here).
            Keyed by the accession asked for, None for a miss, as the base class's default """
        tx_acs = list(dict.fromkeys(tx_acs))
        if not tx_acs:
            return {}
        values = self.redis.mget([get_transcript_key(self.redis, tx_ac) for tx_ac in tx_acs])
        return {tx_ac: msgspec.json.decode(t_bytes, type=models.Transcript) if t_bytes else None
                for tx_ac, t_bytes in zip(tx_acs, values)}

    def _get_refseqgene_for_lrg(self, lrg):
        return get_refseqgene_for_lrg(self.redis, lrg)

    def _get_gene(self, gene):
        if g_bytes := self.redis.get(gene):
            return msgspec.json.decode(g_bytes, type=models.Gene)
        return None

    def _get_transcript_ids_for_gene(self, gene):
        return [decode(x) for x in self.redis.smembers(f"transcripts:{gene}")]
