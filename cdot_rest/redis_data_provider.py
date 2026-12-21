import json
import pickle
from codecs import decode

import redis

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
    def __init__(self, r: redis.Redis):
        super().__init__()
        self.redis = r

    def _get_contig_interval_tree(self, alt_ac):
        """ Raises UnknownContigError if alt_ac is not a contig (unknown, or the key of a gene or transcript) """
        if cit_pickle := self.redis.get(alt_ac):
            try:
                return pickle.loads(cit_pickle)
            except pickle.UnpicklingError:
                pass
        raise UnknownContigError(alt_ac)

    def _get_transcript(self, tx_ac):
        transcript = None
        if t_str := self.redis.get(get_transcript_key(self.redis, tx_ac)):
            transcript = json.loads(t_str)
        return transcript

    def _get_refseqgene_for_lrg(self, lrg):
        return get_refseqgene_for_lrg(self.redis, lrg)

    def _get_gene(self, gene):
        gene_data = None
        if g_str := self.redis.get(gene):
            gene_data = json.loads(g_str)
        return gene_data

    def _get_transcript_ids_for_gene(self, gene):
        return [decode(x) for x in self.redis.smembers(f"transcripts:{gene}")]
