import json
import logging
from functools import wraps

import redis
from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseNotFound, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import cache_page
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from cdot_rest.redis_data_provider import CONTIGS_KEY, GENE_BIN, REDIS_SCHEMA_KEY, REDIS_SCHEMA_VERSION, \
    RedisDataProvider, UnknownContigError, get_ids_for_region, get_legacy_interval_tree, get_refseqgene_for_lrg, \
    get_transcript_key

MINUTE_SECONDS = 60
HOUR_SECONDS = MINUTE_SECONDS * 60
DAY_SECONDS = HOUR_SECONDS * 24

# The client contract: each name is a feature of this server a client may rely on. Add one in the same
# change as a client-visible feature, and never remove one. Some also need a data release, which
# the client checks against the capabilities' data_version.
API_FEATURES = (
    "lrg",  # LRG transcripts in /transcript and /transcripts, /refseqgene, NG_/LRG region queries
    "genes_region",  # /genes/region
)

# Cap on how many ids a single batch request may ask for (after versionless expansion the
# number of returned transcripts can be larger - this only limits the requested ids).
MAX_BATCH_SIZE = 10000


def _get_redis():
    return redis.Redis(**settings.REDIS_KWARGS)


# Stored schema versions already logged as not this code's, so each worker logs a mismatch once
_logged_schema_mismatches = set()


def _check_schema(stored_schema):
    """ Data written by older code (issue #51) is served anyway, rather than a 503 until it is reloaded:
        'latest' (cdot-update.service, which deploy.sh starts) reloads it. Logged, to explain odd answers
        until then """
    stored_schema = int(stored_schema or 0)
    if stored_schema != REDIS_SCHEMA_VERSION and stored_schema not in _logged_schema_mismatches:
        _logged_schema_mismatches.add(stored_schema)
        logging.warning("Redis data has schema %d, this code reads %d: reload it with "
                        "'import_transcript_json latest'", stored_schema, REDIS_SCHEMA_VERSION)


def require_data_loaded(view_func):
    """ cdot_data_version is stored last when loading a release (and removed by --clear), so if it's
        missing the data is loading or a load failed. Return 503 rather than 404s that clients would
        take as "transcript doesn't exist". Goes outside @cache_page so the 503 is never cached. """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        cdot_data_version, stored_schema = _get_redis().mget("cdot_data_version", REDIS_SCHEMA_KEY)
        if cdot_data_version is None:
            response = HttpResponse("cdot data is loading, retry later", status=503, content_type="text/plain")
            response["Retry-After"] = str(30 * MINUTE_SECONDS)
            return response
        _check_schema(stored_schema)
        return view_func(request, *args, **kwargs)
    return wrapper


def _is_versionless(accession):
    """ RefSeq/Ensembl accessions have no internal '.', so a '.' means an explicit version.
        LRG names (LRG_1t1) have no version. """
    return "." not in accession and not accession.startswith("LRG_")


def _version_sort_key(accession):
    """ Sort 'NM_000059.10' after 'NM_000059.2' (numeric, not lexical) """
    _, _, version = accession.rpartition(".")
    try:
        return int(version)
    except ValueError:
        return -1


def _expand_versionless(r, versionless_accession):
    """ Return all full accessions stored for a versionless accession, version-sorted """
    members = r.smembers(f"versions:{versionless_accession}")
    accessions = [m.decode() if isinstance(m, bytes) else m for m in members]
    return sorted(accessions, key=_version_sort_key)


def _get_transcripts(r, accessions):
    """ MGET accessions, returning a dict keyed by accession with parsed JSON (None for misses) """
    if not accessions:
        return {}
    values = r.mget([get_transcript_key(r, ac) for ac in accessions])
    return {ac: (json.loads(value) if value is not None else None)
            for ac, value in zip(accessions, values)}


def _decode(value):
    """ Redis returns bytes; templates want str (None stays None) """
    return value.decode() if isinstance(value, bytes) else value


def _normalize_tag(tag):
    """ Tags are verbatim from source, so the same concept is spelled differently across
        consortia: RefSeq 'MANE Select' vs Ensembl 'MANE_Select'. Fold to a common form
        (lowercase, spaces->underscores) so both match (cdot SACGF/cdot#116). """
    return tag.strip().lower().replace(" ", "_")


# MANE tag (normalized) -> whether it's a "plus clinical" tag (excluded unless asked for)
MANE_SELECT = "mane_select"
MANE_PLUS_CLINICAL = "mane_plus_clinical"


def _annotation_consortium(accession):
    """ Infer the consortium from the accession prefix (Ensembl transcripts are ENST...) """
    return "Ensembl" if accession.startswith("ENST") else "RefSeq"


@cache_page(HOUR_SECONDS)
def index(request):
    r = _get_redis()
    refseq_count = int(r.get("refseq_count") or 0)
    ensembl_count = int(r.get("ensembl_count") or 0)

    context = {
        "refseq_count": refseq_count,
        "ensembl_count": ensembl_count,
        "total_count": refseq_count + ensembl_count,
        "alignment_count": int(r.get("alignment_count") or 0),
        "cdot_data_version": _decode(r.get("cdot_data_version")),
        "cdot_release_url": _decode(r.get("cdot_release_url")),
    }
    return render(request, 'index.html', context)


def capabilities(request):
    """ What this server supports, so a client can work against servers of different ages. Not cached
        and answered while loading (data_version is then null), as data_version changes on a reload """
    return JsonResponse({
        "features": list(API_FEATURES),
        "data_version": _decode(_get_redis().get("cdot_data_version")),
    })


@require_data_loaded
@cache_page(DAY_SECONDS)
def gene(request, gene_symbol):
    r = _get_redis()
    data = r.get(gene_symbol)
    if data is None:
        raise Http404(gene_symbol + " not found")

    return HttpResponse(data, content_type='application/json')


@require_data_loaded
@cache_page(DAY_SECONDS)
def genes_for_region(request, contig, start, end):
    """ Where each gene overlapping the region is on the contig. The region is as in transcripts_for_region """
    r = _get_redis()
    if r.sismember(CONTIGS_KEY[GENE_BIN], contig):
        gene_symbols = get_ids_for_region(r, GENE_BIN, contig, start, end + 1)
    elif (iv_tree := get_legacy_interval_tree(r, f"genes:{contig}")) is not None:
        gene_symbols = {interval.data for interval in iv_tree[start:end + 1]}
    else:
        return HttpResponseNotFound(
            f'Contig "{contig}" not found. Contigs are RefSeq accessions, eg NC_000003.12 (not chr3 or 3)')
    results = []
    if gene_symbols := sorted(gene_symbols):
        for gene_json in r.mget(gene_symbols):
            gene_data = json.loads(gene_json)
            # The stored extents can differ from the interval's (RefSeq and Ensembl share a symbol)
            for genome_build, placements in gene_data["genome_builds"].items():
                for placement in placements:
                    if placement["contig"] == contig and placement["start"] <= end and placement["stop"] > start:
                        results.append({"gene_symbol": gene_data["gene_symbol"], "genome_build": genome_build,
                                        **placement})
    return JsonResponse({"results": results})


@require_data_loaded
@cache_page(DAY_SECONDS)
def transcript(request, transcript_version):
    r = _get_redis()

    if _is_versionless(transcript_version):
        # Versionless accession - return all available versions keyed by full accession
        accessions = _expand_versionless(r, transcript_version)
        if not accessions:
            raise Http404(transcript_version + " not found")
        return JsonResponse(_get_transcripts(r, accessions))

    data = r.get(get_transcript_key(r, transcript_version))
    if data is None:
        raise Http404(transcript_version + " not found")

    return HttpResponse(data, content_type='application/json')


@require_data_loaded
@cache_page(DAY_SECONDS)
def refseqgene(request, accession):
    """ RefSeqGene (NG_) record, looked up by NG_ accession or LRG (eg LRG_1) """
    r = _get_redis()
    refseqgene_accession = accession
    if accession.startswith("LRG_"):
        refseqgene_accession = get_refseqgene_for_lrg(r, accession)
    data = refseqgene_accession and r.get(f"refseqgene:{refseqgene_accession}")
    if not data:
        raise Http404(accession + " not found")
    return JsonResponse({"accession": refseqgene_accession, **json.loads(data)})


@csrf_exempt
@require_POST
@require_data_loaded
def transcripts(request):
    """ Batch fetch transcripts.

        POST body: {"ids": ["NM_000059.3", "NM_007294", ...]}

        Returns a dict keyed by full accession. Versioned ids that are missing return null
        (matching the cdot client's "store None" behaviour). Versionless ids are expanded to
        all of their available versions; an unknown versionless id contributes no keys.
    """
    try:
        body = json.loads(request.body)
        ids = body["ids"]
    except (ValueError, KeyError, TypeError):
        return HttpResponseBadRequest('Expected JSON body of the form {"ids": [...]}')

    if not isinstance(ids, list):
        return HttpResponseBadRequest('"ids" must be a list')

    if not all(isinstance(accession, str) for accession in ids):
        return HttpResponseBadRequest('"ids" must be a list of strings')

    if len(ids) > MAX_BATCH_SIZE:
        return HttpResponseBadRequest(f"Too many ids requested (max {MAX_BATCH_SIZE})")

    r = _get_redis()
    accessions = []
    for accession in ids:
        if _is_versionless(accession):
            accessions.extend(_expand_versionless(r, accession))
        else:
            accessions.append(accession)

    return JsonResponse(_get_transcripts(r, accessions))


@require_data_loaded
@cache_page(DAY_SECONDS)
def transcripts_for_gene(request, gene_symbol):
    rdp = RedisDataProvider(_get_redis())
    data = {"results": rdp.get_tx_for_gene(gene_symbol)}
    return JsonResponse(data)


@require_data_loaded
@cache_page(DAY_SECONDS)
def transcripts_tags_for_gene(request, gene_symbol, genome_build):
    """ Return [(tx_ac, [tags...]), ...] for a gene in a genome build, longest-first.

        Mirrors LocalDataProvider.get_tx_ac_tags_for_gene so the cdot RESTDataProvider can
        drive gene-symbol HGVS resolution (canonical/MANE selection) in a single round-trip.
        Ranking stays client-side, so the raw tags are returned untouched (issue #12, cdot#27).
    """
    rdp = RedisDataProvider(_get_redis())
    data = {"results": rdp.get_tx_ac_tags_for_gene(gene_symbol, genome_build)}
    return JsonResponse(data)


@require_data_loaded
@cache_page(DAY_SECONDS)
def mane_transcripts_for_gene(request, gene_symbol, genome_build):
    """ Return the MANE transcript(s) for a gene in a genome build, keyed by full accession.

        MANE Select designates one transcript per gene that is identical in RefSeq and Ensembl,
        so "the MANE transcript" is really a matched pair (one NM_, one ENST). This endpoint
        does the tag filtering server-side so a client gets the answer in one call (issue #14)
        instead of fetching every tagged transcript and picking (the /tags/ endpoint).

        Query params:
          annotation_consortium=RefSeq|Ensembl  - restrict to one consortium's accession.
                                                   Omitted -> return both (the matched pair).
          plus_clinical=true                     - also include MANE Plus Clinical transcripts
                                                   (a gene may have several); default is
                                                   MANE Select only.

        Tag spelling differs by consortium (RefSeq 'MANE Select' vs Ensembl 'MANE_Select'), so
        matching is done on a normalized form. Unknown gene/build or no MANE transcript -> {}.
    """
    consortium = request.GET.get("annotation_consortium")
    if consortium is not None:
        consortium = consortium.strip().lower()
        if consortium not in ("refseq", "ensembl"):
            return HttpResponseBadRequest(
                'annotation_consortium must be "RefSeq" or "Ensembl"')

    include_plus_clinical = request.GET.get("plus_clinical", "").strip().lower() in (
        "1", "true", "yes")

    wanted_tags = {MANE_SELECT}
    if include_plus_clinical:
        wanted_tags.add(MANE_PLUS_CLINICAL)

    r = _get_redis()
    rdp = RedisDataProvider(r)
    accessions = []
    for tx_ac, tags in rdp.get_tx_ac_tags_for_gene(gene_symbol, genome_build):
        if not wanted_tags.intersection(_normalize_tag(t) for t in tags):
            continue
        if consortium and _annotation_consortium(tx_ac).lower() != consortium:
            continue
        accessions.append(tx_ac)

    return JsonResponse(_get_transcripts(r, accessions))


@require_data_loaded
@cache_page(DAY_SECONDS)
def transcripts_for_region(request, contig, aln_method, start, end):
    """ All cdot alignments (RefSeq and Ensembl) are splign. The provider returns [] for any other
        method (as UTA does), which over HTTP looks like "no transcripts here", so say why instead. """
    if aln_method != RedisDataProvider.NCBI_ALN_METHOD:
        return HttpResponseBadRequest(
            f'aln_method must be "{RedisDataProvider.NCBI_ALN_METHOD}" (used for all cdot alignments, RefSeq and Ensembl)')
    rdp = RedisDataProvider(_get_redis())
    try:
        data = {"results": rdp.get_tx_for_region(contig, aln_method, start, end)}
    except UnknownContigError:
        return HttpResponseNotFound(
            f'Contig "{contig}" not found. Contigs are RefSeq accessions, eg NC_000003.12 (not chr3 or 3)')
    return JsonResponse(data)
