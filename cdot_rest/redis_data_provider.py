import pickle
from codecs import decode

import msgspec
import redis

from cdot import models
from cdot.hgvs.dataproviders import LocalDataProvider


# The Redis keys written by import_transcript_json are a contract with the code that reads them. Bump this in
# any change that needs the stored data rewritten (new keys, or a change to what a key holds): `latest` then
# reloads data written by older code, even when that release is already loaded (issue #51)
REDIS_SCHEMA_VERSION = 1
REDIS_SCHEMA_KEY = "cdot_rest_schema"


def get_stored_schema_version(r: redis.Redis) -> int:
    """ Schema version of the data in Redis. 0 for data loaded before it was recorded """
    if version := r.get(REDIS_SCHEMA_KEY):
        return int(version)
    return 0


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
        """ Raises UnknownContigError if alt_ac is not a contig (unknown, or the key of a gene or transcript) """
        if cit_pickle := self.redis.get(alt_ac):
            try:
                return pickle.loads(cit_pickle)
            except pickle.UnpicklingError:
                pass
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
