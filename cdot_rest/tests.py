import contextlib
import gzip
import io
import json
from unittest import mock

import fakeredis
from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase
from django.urls import reverse

from cdot_rest.redis_data_provider import REDIS_SCHEMA_VERSION


def _make_transcript(accession):
    """ Minimal transcript payload - shape doesn't matter for these tests, identity does """
    return {"id": accession, "gene_name": "BRCA2", "cdot_data_version": "0.2.26"}


class ApiDocsTests(SimpleTestCase):
    """ Docs are flat files served by the web server, but the spec is hand-edited YAML -
        guard against shipping one that won't parse or has a broken internal reference. """

    STATIC_DIR = settings.BASE_DIR / "cdot_rest" / "static"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import yaml
        cls.spec = yaml.safe_load((cls.STATIC_DIR / "openapi.yaml").read_text())

    def test_is_openapi_3_with_paths(self):
        self.assertTrue(self.spec["openapi"].startswith("3."))
        self.assertTrue(self.spec["paths"])

    def test_all_internal_refs_resolve(self):
        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "$ref":
                        target = self.spec
                        for part in value.lstrip("#/").split("/"):
                            self.assertIn(part, target, f"unresolved $ref: {value}")
                            target = target[part]
                    else:
                        walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)
        walk(self.spec)

    def test_docs_page_references_spec(self):
        docs = (self.STATIC_DIR / "api-docs.html").read_text()
        self.assertIn("/static/openapi.yaml", docs)

    def test_agent_skill_digests_match_files(self):
        """ Agents reject a skill whose served bytes don't match its digest, so an edit to a SKILL.md
            needs its digest in index.json updated """
        import hashlib
        skills_dir = self.STATIC_DIR / "agent-skills"
        index = json.loads((skills_dir / "index.json").read_text())
        for skill in index["skills"]:
            path = skills_dir / skill["url"].removeprefix("/.well-known/agent-skills/")
            digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(skill["digest"], digest, f"{path.name} changed: set its digest in index.json")


class TranscriptViewTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        self.redis.set("cdot_data_version", "0.2.26")
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

        # NM_000059 has 2 versions, NM_007294 has 1
        self.transcripts = {
            "NM_000059.3": _make_transcript("NM_000059.3"),
            "NM_000059.4": _make_transcript("NM_000059.4"),
            "NM_007294.3": _make_transcript("NM_007294.3"),
        }
        for accession, data in self.transcripts.items():
            self.redis.set(accession, json.dumps(data))
            versionless = accession.rsplit(".", 1)[0]
            self.redis.sadd(f"versions:{versionless}", accession)

    # --- single transcript (versioned) ---

    def test_versioned_hit(self):
        response = self.client.get(reverse("transcript", args=["NM_000059.3"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), self.transcripts["NM_000059.3"])

    def test_versioned_miss(self):
        response = self.client.get(reverse("transcript", args=["NM_000059.99"]))
        self.assertEqual(response.status_code, 404)

    # --- single transcript (versionless -> all versions) ---

    def test_versionless_returns_all_versions(self):
        response = self.client.get(reverse("transcript", args=["NM_000059"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "NM_000059.3": self.transcripts["NM_000059.3"],
            "NM_000059.4": self.transcripts["NM_000059.4"],
        })

    def test_versionless_miss(self):
        response = self.client.get(reverse("transcript", args=["NM_999999"]))
        self.assertEqual(response.status_code, 404)

    # --- data release loading (no cdot_data_version) ---

    def test_older_schema_served_and_logged(self):
        """ Data written by older code is served until 'latest' reloads it (issue #51), and logged once """
        from cdot_rest import views
        self.addCleanup(views._logged_schema_mismatches.clear)
        views._logged_schema_mismatches.clear()
        self.redis.set("cdot_rest_schema", REDIS_SCHEMA_VERSION)
        with self.assertNoLogs(level="WARNING"):
            self.assertEqual(self.client.get(reverse("transcript", args=["NM_000059.3"])).status_code, 200)
        self.redis.delete("cdot_rest_schema")
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(self.client.get(reverse("transcript", args=["NM_000059.4"])).status_code, 200)
            self.assertEqual(self.client.get(reverse("transcript", args=["NM_000059"])).status_code, 200)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("schema 0", logs.output[0])

    def test_loading_is_503_not_cached(self):
        self.redis.delete("cdot_data_version")
        response = self.client.get(reverse("transcript", args=["NM_000059.3"]))
        self.assertEqual(response.status_code, 503)
        self.assertIn("Retry-After", response)

        self.redis.set("cdot_data_version", "0.2.27")
        response = self.client.get(reverse("transcript", args=["NM_000059.3"]))
        self.assertEqual(response.status_code, 200)


class TranscriptTagsForGeneViewTests(SimpleTestCase):
    """ /transcripts/gene/<gene>/tags/<build> exposes get_tx_ac_tags_for_gene over HTTP so a
        RESTDataProvider can drive gene-symbol HGVS resolution in one round-trip (issue #12). """

    @staticmethod
    def _tx(accession, build, exons, tag=None):
        """ exons: [[start, end]] - made into cdot exons (start, end, exon number, cDNA start, cDNA end, gap) """
        exons = [[start, end, i, 1, end - start, None] for i, (start, end) in enumerate(exons)]
        build_data = {"contig": "NC_000013.11", "strand": "+", "exons": exons}
        if tag is not None:
            build_data["tag"] = tag
        return {"id": accession, "gene_name": "BRCA2",
                "genome_builds": {build: build_data}}

    def setUp(self):
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        self.redis.set("cdot_data_version", "0.2.26")
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

        # Longer transcript is MANE_Select; shorter has no tags. GRCh38 only.
        transcripts = {
            "NM_000059.4": self._tx("NM_000059.4", "GRCh38", [[100, 2100]], "MANE_Select,basic"),
            "NM_000059.3": self._tx("NM_000059.3", "GRCh38", [[100, 600]]),
        }
        for accession, data in transcripts.items():
            self.redis.set(accession, json.dumps(data))
            self.redis.sadd("transcripts:BRCA2", accession)

    def _get(self, gene, build):
        return self.client.get(reverse("transcripts_tags_for_gene", args=[gene, build]))

    def test_returns_tagged_pairs_longest_first(self):
        response = self._get("BRCA2", "GRCh38")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"results": [
            ["NM_000059.4", ["MANE_Select", "basic"]],
            ["NM_000059.3", []],
        ]})

    def test_unknown_build_returns_empty(self):
        response = self._get("BRCA2", "GRCh37")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"results": []})

    def test_unknown_gene_returns_empty(self):
        response = self._get("NOPE", "GRCh38")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"results": []})


class ManeTranscriptsForGeneViewTests(SimpleTestCase):
    """ /transcripts/gene/<gene>/mane/<build> filters to MANE transcripts server-side and returns
        their full records keyed by accession, so a client gets the answer in one call (issue #14).

        MANE Select is a matched RefSeq+Ensembl pair; tag spelling differs by consortium
        (RefSeq 'MANE Select' vs Ensembl 'MANE_Select'), which the view normalizes. """

    @staticmethod
    def _tx(accession, build, exons, tag=None):
        """ exons: [[start, end]] - made into cdot exons (start, end, exon number, cDNA start, cDNA end, gap) """
        exons = [[start, end, i, 1, end - start, None] for i, (start, end) in enumerate(exons)]
        build_data = {"contig": "NC_000013.11", "strand": "+", "exons": exons}
        if tag is not None:
            build_data["tag"] = tag
        return {"id": accession, "gene_name": "BRCA2",
                "genome_builds": {build: build_data}}

    def setUp(self):
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        self.redis.set("cdot_data_version", "0.2.26")
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

        # MANE Select is the matched pair NM_000059.4 (space spelling) + ENST...8 (underscore).
        # NM_058195.4 is MANE Plus Clinical (RefSeq). NM_000059.3 has only RefSeq Select - not MANE.
        self.transcripts = {
            "NM_000059.4": self._tx("NM_000059.4", "GRCh38", [[100, 2100]], "MANE Select"),
            "ENST00000380152.8": self._tx("ENST00000380152.8", "GRCh38", [[100, 2100]],
                                          "MANE_Select,Ensembl_canonical"),
            "NM_058195.4": self._tx("NM_058195.4", "GRCh38", [[100, 900]], "MANE Plus Clinical"),
            "NM_000059.3": self._tx("NM_000059.3", "GRCh38", [[100, 600]], "RefSeq Select"),
        }
        for accession, data in self.transcripts.items():
            self.redis.set(accession, json.dumps(data))
            self.redis.sadd("transcripts:BRCA2", accession)

    def _get(self, gene, build, **params):
        url = reverse("mane_transcripts_for_gene", args=[gene, build])
        return self.client.get(url, params)

    def test_no_consortium_returns_both_mane_select(self):
        response = self._get("BRCA2", "GRCh38")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "NM_000059.4": self.transcripts["NM_000059.4"],
            "ENST00000380152.8": self.transcripts["ENST00000380152.8"],
        })

    def test_refseq_consortium_returns_one(self):
        response = self._get("BRCA2", "GRCh38", annotation_consortium="RefSeq")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(),
                         {"NM_000059.4": self.transcripts["NM_000059.4"]})

    def test_ensembl_consortium_returns_one(self):
        response = self._get("BRCA2", "GRCh38", annotation_consortium="ensembl")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(),
                         {"ENST00000380152.8": self.transcripts["ENST00000380152.8"]})

    def test_plus_clinical_excluded_by_default(self):
        response = self._get("BRCA2", "GRCh38", annotation_consortium="RefSeq")
        self.assertNotIn("NM_058195.4", response.json())

    def test_plus_clinical_included_when_requested(self):
        response = self._get("BRCA2", "GRCh38", annotation_consortium="RefSeq",
                             plus_clinical="true")
        self.assertEqual(set(response.json()), {"NM_000059.4", "NM_058195.4"})

    def test_refseq_select_is_not_mane(self):
        # NM_000059.3 carries only 'RefSeq Select' - must not be returned by the MANE endpoint
        response = self._get("BRCA2", "GRCh38")
        self.assertNotIn("NM_000059.3", response.json())

    def test_unknown_gene_returns_empty(self):
        response = self._get("NOPE", "GRCh38")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {})

    def test_unknown_build_returns_empty(self):
        response = self._get("BRCA2", "GRCh37")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {})

    def test_bad_consortium_is_400(self):
        response = self._get("BRCA2", "GRCh38", annotation_consortium="banana")
        self.assertEqual(response.status_code, 400)


class ImportTranscriptsCommandTests(SimpleTestCase):
    """ The 'latest' loader pulls per-build files, so the same accession arrives multiple times
        (once per genome build) - genome_builds must merge, not overwrite (issue #11). """

    @staticmethod
    def _tx(accession, build):
        return {
            "id": accession,
            "gene_name": "BRCA2",
            "genome_builds": {build: {"contig": "1", "exons": [[100, 200]]}},
        }

    @classmethod
    def _gz(cls, transcripts, genes=None):
        if genes is None:
            genes = {"BRCA2": {"gene_symbol": "BRCA2"}}
        payload = {"transcripts": transcripts, "genes": genes}
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as f:
            f.write(json.dumps(payload).encode())
        buf.seek(0)
        return gzip.GzipFile(fileobj=buf)

    def setUp(self):
        from cdot_json.management.commands.import_transcript_json import Command
        self.command = Command()
        self.redis = fakeredis.FakeStrictRedis()

    def test_genome_builds_merge_across_per_build_files(self):
        # NM_000059.3 appears in both builds; NM_007294.3 only in GRCh38
        grch37 = self._gz({"NM_000059.3": self._tx("NM_000059.3", "GRCh37")})
        grch38 = self._gz({
            "NM_000059.3": self._tx("NM_000059.3", "GRCh38"),
            "NM_007294.3": self._tx("NM_007294.3", "GRCh38"),
        })

        self.command._insert_transcripts(self.redis, "0.2.32", "RefSeq", grch37)
        self.command._insert_transcripts(self.redis, "0.2.32", "RefSeq", grch38)

        merged = json.loads(self.redis.get("NM_000059.3"))
        self.assertEqual(set(merged["genome_builds"]), {"GRCh37", "GRCh38"})
        # Count is unique accessions across builds, not the sum of per-file rows
        self.assertEqual(int(self.redis.get("refseq_count")), 2)
        # Alignments are the per-file rows: one per transcript and build
        self.assertEqual(int(self.redis.get("alignment_count")), 3)

    def test_gene_genome_builds_merge_across_per_build_files(self):
        # Previously genes were overwritten, so only the last loaded build (T2T) survived
        def gene(build):
            return {"2624": {"gene_symbol": "GATA2",
                             "genome_builds": {build: [{"contig": "3", "start": 1, "stop": 2}]}}}
        for build in ("GRCh37", "GRCh38", "T2T-CHM13v2.0"):
            self.command._insert_transcripts(self.redis, "0.2.38", "RefSeq",
                                             self._gz({}, genes=gene(build)))
        merged = json.loads(self.redis.get("GATA2"))
        self.assertEqual(set(merged["genome_builds"]), {"GRCh37", "GRCh38", "T2T-CHM13v2.0"})

    def test_gene_fields_from_preferred_build(self):
        """ url, source etc are the GRCh38 file's in any load order, and a build that is not preferred
            still supplies them when it is the only one """
        def gene(symbol, build):
            return {symbol: {"gene_symbol": symbol, "url": build + ".gff",
                             "genome_builds": {build: [{"contig": "3", "start": 1, "stop": 2}]}}}
        for symbol, builds in [("GATA2", ("GRCh37", "GRCh38", "T2T-CHM13v2.0")),
                               ("BRCA2", ("T2T-CHM13v2.0", "GRCh38", "GRCh37")),
                               ("RUNX1", ("T2T-CHM13v2.0", "GRCh37"))]:
            for build in builds:
                self.command._insert_transcripts(self.redis, "0.2.38", "RefSeq",
                                                 self._gz({}, genes=gene(symbol, build)))
        urls = {symbol: json.loads(self.redis.get(symbol))["url"] for symbol in ("GATA2", "BRCA2", "RUNX1")}
        self.assertEqual(urls, {"GATA2": "GRCh38.gff", "BRCA2": "GRCh38.gff", "RUNX1": "GRCh37.gff"})
        self.assertEqual(set(json.loads(self.redis.get("BRCA2"))["genome_builds"]),
                         {"GRCh37", "GRCh38", "T2T-CHM13v2.0"})

    def test_reimport_is_idempotent_for_count(self):
        grch38 = self._gz({"NM_000059.3": self._tx("NM_000059.3", "GRCh38")})
        self.command._insert_transcripts(self.redis, "0.2.32", "RefSeq", grch38)
        grch38_again = self._gz({"NM_000059.3": self._tx("NM_000059.3", "GRCh38")})
        self.command._insert_transcripts(self.redis, "0.2.32", "RefSeq", grch38_again)
        self.assertEqual(int(self.redis.get("refseq_count")), 1)

    def test_non_integer_numbers(self):
        # ijson parses non-integers as Decimal by default, which json.dumps can't serialize
        tx = self._tx("NM_000059.3", "GRCh38")
        tx["some_score"] = 0.5
        self.command._insert_transcripts(self.redis, "0.2.36", "RefSeq", self._gz({"NM_000059.3": tx}))
        self.assertEqual(json.loads(self.redis.get("NM_000059.3"))["some_score"], 0.5)

    def test_store_release(self):
        self.command._store_release(self.redis, "0.2.32", {
            "html_url": "https://github.com/SACGF/cdot/releases/tag/data_v0.2.32"})
        self.assertEqual(self.redis.get("cdot_data_version").decode(), "0.2.32")
        self.assertEqual(self.redis.get("cdot_release_url").decode(),
                         "https://github.com/SACGF/cdot/releases/tag/data_v0.2.32")

    def test_store_release_without_url(self):
        self.redis.set("cdot_release_url", "stale")
        self.command._store_release(self.redis, "0.2.32", {})
        self.assertEqual(self.redis.get("cdot_data_version").decode(), "0.2.32")
        self.assertIsNone(self.redis.get("cdot_release_url"))



class ScheduledUpdateTests(SimpleTestCase):
    """ 'latest --staging-db' can be run on a timer: skip if already loaded, otherwise load
        into a spare db and swap it live, never leaving the site empty or half-loaded. """
    MODULE = "cdot_json.management.commands.import_transcript_json"

    def setUp(self):
        self.server = fakeredis.FakeServer()
        self.live = fakeredis.FakeStrictRedis(server=self.server, db=0)
        self.staging = fakeredis.FakeStrictRedis(server=self.server, db=1)
        self.live.set("cdot_data_version", "0.2.34")
        self.live.set("cdot_rest_schema", REDIS_SCHEMA_VERSION)
        self.live.set("NM_000059.3", "old")
        self.live.set("refseq_count", 100)
        self.live.set("ensembl_count", 100)

    def _redis(self, **kwargs):
        return fakeredis.FakeStrictRedis(server=self.server, db=kwargs.get("db", 0))

    def _call(self, latest_version, load=None, releases=(), args=()):
        """ Run 'latest --staging-db=1', with 'load' standing in for the download/insert """
        from django.core.management import call_command
        releases_response = mock.Mock(**{"json.return_value": list(releases)})
        with mock.patch(f"{self.MODULE}.Redis", side_effect=self._redis), \
                mock.patch(f"{self.MODULE}.get_latest_data_version_and_release",
                           return_value=(latest_version, {"html_url": "url"})), \
                mock.patch(f"{self.MODULE}.requests.get", return_value=releases_response), \
                mock.patch(f"{self.MODULE}.Command._load", side_effect=load) as mock_load:
            call_command("import_transcript_json", "latest", "--staging-db=1", *args)
        return mock_load

    def test_already_loaded_does_nothing(self):
        mock_load = self._call("0.2.34")
        mock_load.assert_not_called()
        self.assertEqual(self.live.get("NM_000059.3"), b"old")

    def test_already_loaded_if_newer(self):
        """ Older cdot-update.service files pass --if-newer """
        mock_load = self._call("0.2.34", args=["--if-newer"])
        mock_load.assert_not_called()

    def test_already_loaded_force(self):
        def load(r, *args):
            r.mset({"refseq_count": 100, "ensembl_count": 100, "cdot_data_version": "0.2.34"})

        mock_load = self._call("0.2.34", load=load, args=["--force"])
        mock_load.assert_called_once()

    def test_already_loaded_by_older_code_reloads(self):
        """ The release is loaded, but by code that wrote another Redis schema (issue #51). No schema key
            is data loaded before it was recorded """
        def load(r, *args):
            Command._store_release(r, "0.2.34", {})
            r.mset({"refseq_count": 100, "ensembl_count": 100})

        from cdot_json.management.commands.import_transcript_json import Command
        for stored_schema in [REDIS_SCHEMA_VERSION - 1, None]:
            with self.subTest(stored_schema=stored_schema):
                if stored_schema is None:
                    self.live.delete("cdot_rest_schema")
                else:
                    self.live.set("cdot_rest_schema", stored_schema)
                self._call("0.2.34", load=load).assert_called_once()
                self.assertEqual(int(self.live.get("cdot_rest_schema")), REDIS_SCHEMA_VERSION)
                self.assertIsNone(self.live.get("NM_000059.3"))

    def test_older_schema_needs_clean_load(self):
        """ Loading adds to what is there, so data written by older code must be cleared first """
        from django.core.management import CommandError, call_command
        self.live.delete("cdot_rest_schema")
        with mock.patch(f"{self.MODULE}.Redis", side_effect=self._redis), \
                mock.patch(f"{self.MODULE}.get_latest_data_version_and_release", return_value=("0.2.35", {})), \
                mock.patch(f"{self.MODULE}.Command._check_for_incompatible_release"), \
                mock.patch(f"{self.MODULE}.Command._load") as mock_load:
            with self.assertRaisesRegex(CommandError, "--clear"):
                call_command("import_transcript_json", "latest")
            mock_load.assert_not_called()
            # --clear (and --staging-db, above) loads it
            call_command("import_transcript_json", "latest", "--clear")
            mock_load.assert_called_once()

    def test_new_release_swapped_in(self):
        def load(r, *args):
            self.assertEqual(self.live.get("NM_000059.3"), b"old")  # Live untouched while loading
            r.mset({"NM_000059.4": "new", "refseq_count": 101, "ensembl_count": 100,
                    "cdot_data_version": "0.2.35"})

        self._call("0.2.35", load=load)
        self.assertEqual(self.live.get("cdot_data_version"), b"0.2.35")
        self.assertEqual(self.live.get("NM_000059.4"), b"new")
        self.assertIsNone(self.live.get("NM_000059.3"))  # Clean reload - stale accession gone
        self.assertEqual(self.staging.dbsize(), 0)  # Old copy freed

    def test_short_load_not_swapped_in(self):
        from django.core.management import CommandError

        def load(r, *args):
            r.mset({"refseq_count": 10, "ensembl_count": 100, "cdot_data_version": "0.2.35"})

        with self.assertRaises(CommandError):
            self._call("0.2.35", load=load)
        self.assertEqual(self.live.get("cdot_data_version"), b"0.2.34")
        self.assertEqual(self.staging.dbsize(), 0)

    def test_failed_load_leaves_live_alone(self):
        def load(r, *args):
            r.set("partial", 1)
            raise IOError("download failed")

        with self.assertRaises(IOError):
            self._call("0.2.35", load=load)
        self.assertEqual(self.live.get("NM_000059.3"), b"old")
        self.assertEqual(self.staging.dbsize(), 0)

    def test_cdot_json_schema(self):
        """ A single file stores the schema version if the data is all this code's once it is loaded """
        import tempfile
        from django.core.management import call_command
        with tempfile.NamedTemporaryFile(suffix=".json.gz") as f:
            f.write(gzip.compress(json.dumps({"transcripts": {}, "genes": {}}).encode()))
            f.flush()
            args = ["import_transcript_json", "cdot_json", "--annotation-consortium=RefSeq",
                    "--cdot-data-version=0.2.34", f.name]
            with mock.patch(f"{self.MODULE}.Redis", side_effect=self._redis):
                # Added to data written by older code: left as it was, so 'latest' reloads it
                self.live.delete("cdot_rest_schema")
                with self.assertLogs(level="WARNING"):
                    call_command(*args)
                self.assertIsNone(self.live.get("cdot_rest_schema"))
                # Into an empty db, or with --clear
                for clear_args in [["--clear"], []]:
                    call_command(*args, *clear_args)
                    self.assertEqual(int(self.live.get("cdot_rest_schema")), REDIS_SCHEMA_VERSION)

    def test_check_redis_schema(self):
        """ config/deploy.sh starts the update when this fails """
        from django.core.management import CommandError, call_command
        with mock.patch("cdot_json.management.commands.check_redis_schema.Redis", side_effect=self._redis):
            call_command("check_redis_schema", stdout=io.StringIO())
            self.live.set("cdot_rest_schema", REDIS_SCHEMA_VERSION - 1)
            with self.assertRaises(CommandError):
                call_command("check_redis_schema")
            self.live.flushdb()  # Nothing loaded
            call_command("check_redis_schema", stdout=io.StringIO())

    def test_incompatible_newer_schema_fails(self):
        from django.core.management import CommandError
        releases = [{"tag_name": "data_v0.3.0"}, {"tag_name": "v0.2.31"}, {"tag_name": "data_v0.2.34"}]
        with self.assertRaisesRegex(CommandError, "0.3.0"):
            self._call("0.2.34", releases=releases)

    def test_snapshots_paused_during_load(self):
        """ A Redis snapshot during the load doubled Redis's memory (issue #58). fakeredis has no CONFIG """
        config = {"save": "3600 1"}

        def load(r, *args):
            self.assertEqual(config["save"], "")
            r.mset({"refseq_count": 100, "ensembl_count": 100, "cdot_data_version": "0.2.35",
                    "cdot_rest_schema": REDIS_SCHEMA_VERSION})

        def config_get(name):
            return {name: config[name]}

        with mock.patch.object(fakeredis.FakeStrictRedis, "config_get", side_effect=config_get), \
                mock.patch.object(fakeredis.FakeStrictRedis, "config_set", side_effect=config.__setitem__), \
                mock.patch.object(fakeredis.FakeStrictRedis, "bgsave") as mock_bgsave:
            self._call("0.2.35", load=load)
            mock_bgsave.assert_called_once()
            self.assertEqual(config["save"], "3600 1")
            # Already loaded: nothing written, so nothing paused or snapshotted
            self._call("0.2.35")
            mock_bgsave.assert_called_once()


class SnapshotsPausedTests(SimpleTestCase):
    """ import_transcript_json turns off Redis snapshots while loading, then takes one (issue #58) """

    @staticmethod
    def _redis(save="3600 1 300 100"):
        r = mock.Mock()
        r.config_get.return_value = {"save": save}
        return r

    def test_paused_then_snapshot(self):
        from cdot_json.management.commands.import_transcript_json import _snapshots_paused
        r = self._redis()
        with _snapshots_paused(r):
            r.config_set.assert_called_once_with("save", "")
            r.bgsave.assert_not_called()
        # Snapshot before the save rules are back, so they don't start one first
        self.assertEqual(r.method_calls[-2:], [mock.call.bgsave(), mock.call.config_set("save", "3600 1 300 100")])

    def test_failed_load_restores_without_snapshot(self):
        """ A snapshot of a half-loaded db would be what Redis restarts with """
        from cdot_json.management.commands.import_transcript_json import _snapshots_paused
        r = self._redis()
        with self.assertRaises(IOError):
            with _snapshots_paused(r):
                raise IOError("download failed")
        r.bgsave.assert_not_called()
        r.config_set.assert_called_with("save", "3600 1 300 100")

    def test_sigterm_restores(self):
        """ systemctl stop sends SIGTERM, which otherwise exits without running 'finally' """
        import os
        import signal
        from cdot_json.management.commands.import_transcript_json import _snapshots_paused
        previous = signal.getsignal(signal.SIGTERM)
        r = self._redis()
        with self.assertRaises(SystemExit):
            with _snapshots_paused(r):
                os.kill(os.getpid(), signal.SIGTERM)
        r.config_set.assert_called_with("save", "3600 1 300 100")
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)

    def test_snapshots_off(self):
        from cdot_json.management.commands.import_transcript_json import _snapshots_paused
        r = self._redis(save="")
        with _snapshots_paused(r):
            pass
        r.config_set.assert_not_called()
        r.bgsave.assert_not_called()

    def test_config_unavailable(self):
        """ CONFIG can be renamed, or denied by an ACL: load anyway """
        from redis.exceptions import ResponseError
        from cdot_json.management.commands.import_transcript_json import _snapshots_paused
        r = mock.Mock()
        r.config_get.side_effect = ResponseError("unknown command 'config get'")
        loaded = False
        with self.assertLogs(level="WARNING"):
            with _snapshots_paused(r):
                loaded = True
        self.assertTrue(loaded)
        r.config_set.assert_not_called()


class IndexViewTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_release_version_displayed_with_link(self):
        self.redis.set("cdot_data_version", "0.2.27")
        self.redis.set("cdot_release_url",
                       "https://github.com/SACGF/cdot/releases/tag/data_v0.2.27")
        response = self.client.get(reverse("index"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("v0.2.27", content)
        self.assertIn("https://github.com/SACGF/cdot/releases/tag/data_v0.2.27", content)

    def test_release_version_without_url_shown_as_text(self):
        self.redis.set("cdot_data_version", "0.2.27")
        response = self.client.get(reverse("index"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("v0.2.27", content)
        self.assertNotIn("releases/tag", content)

    def test_counts_versions_and_alignments(self):
        self.redis.mset({"refseq_count": 2000, "ensembl_count": 1000, "alignment_count": 4500})
        content = self.client.get(reverse("index")).content.decode()
        self.assertIn("3,000 transcript versions (4,500 alignments to genome builds)", content)

    def test_no_release_no_version_section(self):
        response = self.client.get(reverse("index"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("cdot data release", response.content.decode())


class BatchTranscriptsViewTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        self.redis.set("cdot_data_version", "0.2.26")
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

        # NM_000059 has versions .2 and .10 (to exercise numeric, not lexical, ordering)
        self.transcripts = {
            "NM_000059.2": _make_transcript("NM_000059.2"),
            "NM_000059.10": _make_transcript("NM_000059.10"),
            "NM_007294.3": _make_transcript("NM_007294.3"),
        }
        for accession, data in self.transcripts.items():
            self.redis.set(accession, json.dumps(data))
            versionless = accession.rsplit(".", 1)[0]
            self.redis.sadd(f"versions:{versionless}", accession)

    def _post(self, body):
        return self.client.post(reverse("transcripts"), data=json.dumps(body),
                                content_type="application/json")

    def test_loading_is_503(self):
        self.redis.delete("cdot_data_version")
        response = self._post({"ids": ["NM_000059.2"]})
        self.assertEqual(response.status_code, 503)

    def test_versioned_ids(self):
        response = self._post({"ids": ["NM_000059.2", "NM_007294.3"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "NM_000059.2": self.transcripts["NM_000059.2"],
            "NM_007294.3": self.transcripts["NM_007294.3"],
        })

    def test_missing_versioned_id_is_null(self):
        response = self._post({"ids": ["NM_000059.2", "NM_000059.99"]})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["NM_000059.2"], self.transcripts["NM_000059.2"])
        self.assertIn("NM_000059.99", data)
        self.assertIsNone(data["NM_000059.99"])

    def test_versionless_id_expands(self):
        response = self._post({"ids": ["NM_000059"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "NM_000059.2": self.transcripts["NM_000059.2"],
            "NM_000059.10": self.transcripts["NM_000059.10"],
        })

    def test_unknown_versionless_id_contributes_nothing(self):
        response = self._post({"ids": ["NM_999999"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {})

    def test_mixed_batch(self):
        response = self._post({"ids": ["NM_000059", "NM_007294.3", "NM_000059.99"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "NM_000059.2": self.transcripts["NM_000059.2"],
            "NM_000059.10": self.transcripts["NM_000059.10"],
            "NM_007294.3": self.transcripts["NM_007294.3"],
            "NM_000059.99": None,
        })

    def test_get_not_allowed(self):
        response = self.client.get(reverse("transcripts"))
        self.assertEqual(response.status_code, 405)

    def test_malformed_body(self):
        response = self.client.post(reverse("transcripts"), data="not json",
                                    content_type="application/json")
        self.assertEqual(response.status_code, 400)

    def test_missing_ids_key(self):
        response = self._post({"foo": "bar"})
        self.assertEqual(response.status_code, 400)

    def test_ids_not_a_list(self):
        response = self._post({"ids": "NM_000059.2"})
        self.assertEqual(response.status_code, 400)

    def test_ids_not_all_strings(self):
        response = self._post({"ids": ["NM_000059.2", 123, None]})
        self.assertEqual(response.status_code, 400)

    def test_too_many_ids(self):
        from cdot_rest.views import MAX_BATCH_SIZE
        response = self._post({"ids": ["NM_000059.2"] * (MAX_BATCH_SIZE + 1)})
        self.assertEqual(response.status_code, 400)


class GenesForRegionViewTests(SimpleTestCase):
    def setUp(self):
        from cdot_json.management.commands.import_transcript_json import Command
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.redis.set("cdot_data_version", "0.2.40")
        # A gene is in each per-build file, and RUNX1 is in an Ensembl file with other extents
        files = [
            ("RefSeq", {"2624": self._gene("GATA2", "GRCh37", "NC_000003.11", 1000, 2000)}),
            ("RefSeq", {"2624": self._gene("GATA2", "GRCh38", "NC_000003.12", 5000, 6000),
                        "861": self._gene("RUNX1", "GRCh38", "NC_000003.12", 5500, 7000)}),
            ("Ensembl", {"ENSG1": self._gene("RUNX1", "GRCh38", "NC_000003.12", 6500, 7000)}),
        ]
        for annotation_consortium, genes in files:
            Command()._insert_transcripts(self.redis, "0.2.40", annotation_consortium,
                                          ImportTranscriptsCommandTests._gz({}, genes=genes))

    @staticmethod
    def _gene(symbol, build, contig, start, stop):
        return {"gene_symbol": symbol,
                "genome_builds": {build: [{"contig": contig, "start": start, "stop": stop, "strand": "-"}]}}

    def _genes(self, contig, start, end):
        response = self.client.get(reverse("genes_for_region", args=[contig, start, end]))
        self.assertEqual(response.status_code, 200)
        return response.json()["results"]

    def test_genes_for_region(self):
        self.assertEqual(self._genes("NC_000003.12", 5900, 6600), [
            {"gene_symbol": "GATA2", "genome_build": "GRCh38", "contig": "NC_000003.12", "start": 5000,
             "stop": 6000, "strand": "-"},
            {"gene_symbol": "RUNX1", "genome_build": "GRCh38", "contig": "NC_000003.12", "start": 6500,
             "stop": 7000, "strand": "-"},
        ])
        # The GRCh37 contig has only its own placement
        self.assertEqual([g["start"] for g in self._genes("NC_000003.11", 0, 10000)], [1000])
        # stop is exclusive, and RUNX1 was replaced by a record that starts at 6500
        self.assertEqual(self._genes("NC_000003.12", 6000, 6400), [])

    def test_unknown_contig(self):
        response = self.client.get(reverse("genes_for_region", args=["chr3", 5000, 6000]))
        self.assertEqual(response.status_code, 404)
        self.assertIn("chr3", response.content.decode())


class RefSeqGeneTests(SimpleTestCase):
    """ LRG transcripts and RefSeqGene (NG_) data, imported then served (issues #22, #25). The NG_
        alignments are in a separate RefSeqGene file, merged into the RefSeq transcripts on load """
    NG = "NG_011340.1"
    NG_ALIGNMENTS = [{"strand": "+", "exons": [[5000, 6000, 0, 1, 1000, None]]}]

    @staticmethod
    def _gz(payload):
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as f:
            f.write(json.dumps(payload).encode())
        buf.seek(0)
        return gzip.GzipFile(fileobj=buf)

    @classmethod
    def _refseq_gz(cls, build, contig):
        transcript = {
            "id": "NM_015068.3", "gene_name": "PEG10", "lrg": "LRG_1097t3", "lrg_protein": "LRG_1097p3",
            "start_codon": 10, "stop_codon": 900,
            "genome_builds": {build: {"contig": contig, "strand": "+", "exons": [[1000, 2000, 0, 1, 1000, None]]}},
        }
        return cls._gz({"transcripts": {"NM_015068.3": transcript}, "genes": {}})

    @classmethod
    def _refseqgene_gz(cls):
        placements = {build: [{"contig": contig, "start": 0, "stop": 20000, "strand": "+", "gap": None}]
                      for build, contig in [("GRCh37", "NC_000007.13"), ("GRCh38", "NC_000007.14")]}
        refseqgene = {"lrg": "LRG_1097", "genome_builds": placements,
                      "transcripts": {"NM_015068.3": cls.NG_ALIGNMENTS, "NM_999999.1": cls.NG_ALIGNMENTS}}
        return cls._gz({"transcripts": {}, "refseqgene": {cls.NG: refseqgene}})

    @classmethod
    def load(cls, command, r):
        """ RefSeq files then the RefSeqGene file, as 'latest' and the cdot_json subcommand load them """
        command._insert_transcripts(r, "0.2.39", "RefSeq", cls._refseq_gz("GRCh37", "NC_000007.13"))
        command._insert_transcripts(r, "0.2.39", "RefSeq", cls._refseq_gz("GRCh38", "NC_000007.14"))
        command._insert_transcripts(r, "0.2.39", "RefSeq", cls._refseqgene_gz())

    def setUp(self):
        from cdot_json.management.commands.import_transcript_json import Command
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        self.load(Command(), self.redis)
        self.redis.set("cdot_data_version", "0.2.39")
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_ng_alignment_on_first_build(self):
        data = self.client.get(reverse("transcript", args=["NM_015068.3"])).json()
        self.assertEqual(data["genome_builds"]["GRCh37"]["alt_alignments"], {self.NG: self.NG_ALIGNMENTS})
        self.assertNotIn("alt_alignments", data["genome_builds"]["GRCh38"])
        self.assertEqual(int(self.redis.get("refseq_count")), 1)
        self.assertIsNone(self.redis.get("NM_999999.1"))  # Not in the RefSeq files, skipped

    def test_latest_loads_refseqgene_file(self):
        from cdot_json.management.commands.import_transcript_json import Command
        module = "cdot_json.management.commands.import_transcript_json"
        files = {"cdot-0.2.39.refseq.GRCh37.json.gz": self._refseq_gz("GRCh37", "NC_000007.13"),
                 "cdot-0.2.39.refseq.GRCh38.json.gz": self._refseq_gz("GRCh38", "NC_000007.14"),
                 "cdot-0.2.39.refseqgene.json.gz": self._refseqgene_gz()}
        r = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
        with mock.patch(f"{module}.get_latest_combo_file_urls", return_value=list(files)[:2]), \
                mock.patch(f"{module}.get_latest_refseqgene_file_url", return_value=list(files)[2]), \
                mock.patch(f"{module}.Command._download", side_effect=lambda url: contextlib.nullcontext(files[url])):
            Command()._load(r, "latest", {}, "0.2.39", {})
        for key in ["NM_015068.3", f"refseqgene:{self.NG}", "lrg_refseqgene:LRG_1097"]:
            self.assertEqual(r.get(key), self.redis.get(key), key)
        for key in ["tx_contigs", f"tx_bin:{self.NG}:0"]:
            self.assertEqual(r.smembers(key), self.redis.smembers(key), key)
        self.assertIn(self.NG.encode(), r.smembers("tx_contigs"))

    def test_lrg_transcript(self):
        response = self.client.get(reverse("transcript", args=["LRG_1097t3"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], "NM_015068.3")
        self.assertEqual(set(response.json()["genome_builds"]), {"GRCh37", "GRCh38"})
        self.assertEqual(self.client.get(reverse("transcript", args=["LRG_1t1"])).status_code, 404)

    def test_lrg_transcript_batch(self):
        response = self.client.post(reverse("transcripts"), content_type="application/json",
                                    data=json.dumps({"ids": ["LRG_1097t3", "LRG_1t1"]}))
        self.assertEqual(response.json()["LRG_1097t3"]["id"], "NM_015068.3")
        self.assertIsNone(response.json()["LRG_1t1"])

    def test_refseqgene(self):
        for accession in [self.NG, "LRG_1097"]:
            response = self.client.get(reverse("refseqgene", args=[accession]))
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual((data["accession"], data["lrg"]), (self.NG, "LRG_1097"))
            self.assertEqual(set(data["genome_builds"]), {"GRCh37", "GRCh38"})
            self.assertNotIn("transcripts", data)
        for accession in ["NG_999999.1", "LRG_1", "NM_015068.3"]:
            self.assertEqual(self.client.get(reverse("refseqgene", args=[accession])).status_code, 404)

    def test_region_on_lrg(self):
        for contig in [self.NG, "LRG_1097"]:
            response = self.client.get(reverse("transcripts_for_region", args=[contig, "splign", 5500, 5600]))
            [tx] = response.json()["results"]
            self.assertEqual((tx["tx_ac"], tx["alt_ac"]), ("NM_015068.3", contig))

    def test_region_aln_method(self):
        """ All cdot alignments are splign (RefSeq and Ensembl), anything else is a 400 """
        response = self.client.get(reverse("transcripts_for_region", args=["NC_000007.14", "splign", 1500, 1600]))
        self.assertEqual([tx["alt_aln_method"] for tx in response.json()["results"]], ["splign"])
        response = self.client.get(reverse("transcripts_for_region", args=["NC_000007.14", "genebuild", 1500, 1600]))
        self.assertEqual(response.status_code, 400)
        self.assertIn("splign", response.content.decode())

    def test_region_unknown_contig(self):
        """ A contig that is not in the data (or is the key of a gene or transcript) is a 404 that says so """
        for contig in ["NC_999999.1", "chr7", "NM_015068.3"]:
            response = self.client.get(reverse("transcripts_for_region", args=[contig, "splign", 1500, 1600]))
            self.assertEqual(response.status_code, 404)
            self.assertIn(contig, response.content.decode())


class GenomeBuildRegionTests(SimpleTestCase):
    """ Region queries on the contigs of every build the loader loads, T2T included (issue #56) """
    # BRCA2's contigs, as in data 0.2.41
    CONTIGS = {"GRCh37": "NC_000013.10", "GRCh38": "NC_000013.11", "T2T-CHM13v2.0": "NC_060937.1"}

    def setUp(self):
        from cdot_json.management.commands.import_transcript_json import Command
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)
        for build, contig in self.CONTIGS.items():
            build_data = {"contig": contig, "strand": "+", "exons": [[1000, 2000, 0, 1, 1000, None]]}
            transcript = {"id": "NM_000059.4", "gene_name": "BRCA2", "genome_builds": {build: build_data}}
            Command()._insert_transcripts(self.redis, "0.2.41", "RefSeq",
                                          ImportTranscriptsCommandTests._gz({"NM_000059.4": transcript}))
        self.redis.set("cdot_data_version", "0.2.41")

    def test_loaded_builds_known(self):
        from cdot_json.management.commands.import_transcript_json import Command
        from cdot_rest.redis_data_provider import RedisDataProvider
        self.assertEqual(set(Command.LATEST_GENOME_BUILDS), set(self.CONTIGS))
        self.assertEqual(set(RedisDataProvider(self.redis).assembly_by_contig.values()), set(self.CONTIGS))

    def test_region_on_each_build(self):
        for build, contig in self.CONTIGS.items():
            with self.subTest(build=build):
                response = self.client.get(reverse("transcripts_for_region", args=[contig, "splign", 1500, 1600]))
                self.assertEqual(response.status_code, 200)
                self.assertEqual([(tx["tx_ac"], tx["alt_ac"], tx["start_i"], tx["end_i"]) for tx in response.json()["results"]],
                                 [("NM_000059.4", contig, 1000, 2000)])

    def test_gene_has_each_build(self):
        response = self.client.get(reverse("transcripts_for_gene", args=["BRCA2"]))
        self.assertEqual(sorted(tx["alt_ac"] for tx in response.json()["results"]), sorted(self.CONTIGS.values()))


class CapabilitiesViewTests(SimpleTestCase):
    def setUp(self):
        self.redis = fakeredis.FakeStrictRedis()
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_capabilities(self):
        # Answered while loading
        data = self.client.get(reverse("capabilities")).json()
        self.assertEqual(data, {"features": ["lrg", "genes_region"], "data_version": None})
        # Not cached
        self.redis.set("cdot_data_version", "0.2.38")
        self.assertEqual(self.client.get(reverse("capabilities")).json()["data_version"], "0.2.38")


class RedisDataProviderTests(SimpleTestCase):
    """ The provider gives cdot's LocalDataProvider code cdot.models structs, as cdot's own providers do (issue #47) """

    def setUp(self):
        from cdot_json.management.commands.import_transcript_json import Command
        from cdot_rest.redis_data_provider import RedisDataProvider
        self.redis = fakeredis.FakeStrictRedis()
        RefSeqGeneTests.load(Command(), self.redis)
        self.rdp = RedisDataProvider(self.redis)

    def test_transcript_is_struct(self):
        from cdot import models
        transcript = self.rdp._get_transcript("NM_015068.3")
        self.assertIsInstance(transcript, models.Transcript)
        self.assertEqual(set(transcript.genome_builds), {"GRCh37", "GRCh38"})
        # An LRG transcript is its RefSeq transcript
        self.assertEqual(self.rdp._get_transcript("LRG_1097t3"), transcript)
        self.assertIsNone(self.rdp._get_transcript("NM_999999.1"))

    def test_get_transcripts(self):
        transcripts = self.rdp._get_transcripts(["NM_015068.3", "NM_999999.1", "LRG_1097t3", "NM_015068.3"])
        self.assertEqual(list(transcripts), ["NM_015068.3", "NM_999999.1", "LRG_1097t3"])
        self.assertIsNone(transcripts["NM_999999.1"])
        self.assertEqual(transcripts["LRG_1097t3"].id, "NM_015068.3")
        self.assertEqual(self.rdp._get_transcripts([]), {})

    def test_unknown_fields_skipped(self):
        """ Data newer than the installed cdot can have fields it doesn't know """
        transcript = json.loads(self.redis.get("NM_015068.3"))
        transcript["new_field"] = 1
        transcript["genome_builds"]["GRCh38"]["new_build_field"] = [1]
        self.redis.set("NM_015068.3", json.dumps(transcript))
        self.assertEqual(self.rdp._get_transcript("NM_015068.3").id, "NM_015068.3")

    def test_gene_is_struct(self):
        from cdot import models
        self.redis.set("PEG10", json.dumps({"gene_symbol": "PEG10", "aliases": "EDR, HB-1", "new_field": 1}))
        gene = self.rdp._get_gene("PEG10")
        self.assertIsInstance(gene, models.Gene)
        self.assertEqual(self.rdp.get_gene_info("PEG10")["aliases"], "{EDR,HB-1}")
        self.assertIsNone(self.rdp._get_gene("NOTAGENE"))

    def test_queries(self):
        self.assertEqual({(tx["tx_ac"], tx["alt_ac"]) for tx in self.rdp.get_tx_for_gene("PEG10")},
                         {("NM_015068.3", "NC_000007.13"), ("NM_015068.3", "NC_000007.14"),
                          ("NM_015068.3", RefSeqGeneTests.NG)})
        [tx] = self.rdp.get_tx_for_region("NC_000007.14", "splign", 1500, 1600)
        self.assertEqual((tx["tx_ac"], tx["start_i"], tx["end_i"], tx["alt_strand"]), ("NM_015068.3", 1000, 2000, 1))


class RegionBinsTests(SimpleTestCase):
    """ Region queries read sets of ids for fixed size bins of the contig, not a pickled interval tree (issue #50) """
    CONTIG = "NC_000013.11"  # GRCh38
    BIN = 1 << 16

    @staticmethod
    def _alignment(start, stop, strand="+"):
        return {"strand": strand, "exons": [[start, stop, 0, 1, stop - start, None]]}

    @classmethod
    def _tx(cls, accession, start, stop, alt_alignments=None):
        build_data = {"contig": cls.CONTIG, **cls._alignment(start, stop)}
        if alt_alignments:
            build_data["alt_alignments"] = alt_alignments
        return {"id": accession, "gene_name": "GENE" + accession, "genome_builds": {"GRCh38": build_data}}

    @classmethod
    def _gene(cls, symbol, start, stop):
        return {"gene_symbol": symbol,
                "genome_builds": {"GRCh38": [{"contig": cls.CONTIG, "start": start, "stop": stop, "strand": "+"}]}}

    def setUp(self):
        from cdot_json.management.commands.import_transcript_json import Command
        cache.clear()
        self.redis = fakeredis.FakeStrictRedis()
        patcher = mock.patch("cdot_rest.views._get_redis", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)
        b = self.BIN
        self.transcripts = {
            "NM_1.1": self._tx("NM_1.1", b - 500, b + 500),  # Over the bin 0/1 boundary
            "NM_2.1": self._tx("NM_2.1", 100, 5 * b + 100),  # Long: bins 0 to 5
            "NM_3.1": self._tx("NM_3.1", 2 * b + 10, 2 * b + 20),  # In bin 2
            # On the contig twice: bin 0, and bin 7 as an alt alignment
            "NM_4.1": self._tx("NM_4.1", 1000, 2000, {self.CONTIG: [self._alignment(7 * b, 7 * b + 50, "-")]}),
            "NM_5.1": self._tx("NM_5.1", 3 * b, 4 * b),  # Ends where bin 4 starts
        }
        genes = {"1": self._gene("GENE_A", b - 10, b + 10), "2": self._gene("GENE_B", 3 * b, 4 * b)}
        Command()._insert_transcripts(self.redis, "0.2.41", "RefSeq",
                                      ImportTranscriptsCommandTests._gz(self.transcripts, genes=genes))
        self.redis.set("cdot_data_version", "0.2.41")

    def _region(self, start, end, contig=CONTIG):
        response = self.client.get(reverse("transcripts_for_region", args=[contig, "splign", start, end]))
        self.assertEqual(response.status_code, 200)
        return sorted((tx["tx_ac"], tx["start_i"], tx["end_i"], tx["alt_strand"]) for tx in response.json()["results"])

    def _genes(self, start, end):
        response = self.client.get(reverse("genes_for_region", args=[self.CONTIG, start, end]))
        self.assertEqual(response.status_code, 200)
        return sorted(g["gene_symbol"] for g in response.json()["results"])

    def test_keys(self):
        self.assertEqual(self.redis.smembers("tx_contigs"), {self.CONTIG.encode()})
        self.assertEqual(self.redis.smembers("gene_contigs"), {self.CONTIG.encode()})
        self.assertEqual(self.redis.smembers(f"tx_bin:{self.CONTIG}:1"), {b"NM_1.1", b"NM_2.1"})
        self.assertEqual(self.redis.smembers(f"tx_bin:{self.CONTIG}:4"), {b"NM_2.1"})  # NM_5.1's stop is exclusive
        self.assertEqual(self.redis.smembers(f"gene_bin:{self.CONTIG}:0"), {b"GENE_A"})
        self.assertIsNone(self.redis.get(self.CONTIG))  # No pickled interval tree

    def test_regions(self):
        b = self.BIN
        nm_1 = ("NM_1.1", b - 500, b + 500, 1)
        nm_2 = ("NM_2.1", 100, 5 * b + 100, 1)
        nm_4 = ("NM_4.1", 1000, 2000, 1)
        nm_5 = ("NM_5.1", 3 * b, 4 * b, 1)
        self.assertEqual(self._region(b + 100, b + 200), [nm_1, nm_2])  # Bin 1 side of NM_1.1
        self.assertEqual(self._region(b - 200, b - 100), [nm_1, nm_2])  # Bin 0 side
        self.assertEqual(self._region(1500, b + 1), [nm_1, nm_2, nm_4])  # Over the boundary
        self.assertEqual(self._region(2 * b + 30, 2 * b + 40), [nm_2])  # Inside a long transcript only
        self.assertEqual(self._region(7 * b, 7 * b + 1), [("NM_4.1", 7 * b, 7 * b + 50, -1)])  # Its 2nd alignment
        self.assertEqual(self._region(4 * b, 4 * b + 1), [nm_2])  # NM_5.1's stop is exclusive
        self.assertEqual(self._region(4 * b - 1, 4 * b - 1), [nm_2, nm_5])
        self.assertEqual(self._region(10 * b, 11 * b), [])  # A known contig, nothing there
        self.assertEqual(len(self._region(0, 100 * b)), 6)  # Wide

    def test_genes(self):
        b = self.BIN
        self.assertEqual(self._genes(b, b + 1), ["GENE_A"])
        self.assertEqual(self._genes(b + 10, 3 * b), ["GENE_B"])  # GENE_A's stop is exclusive
        self.assertEqual(self._genes(5 * b, 6 * b), [])

    def test_unknown_contig(self):
        for kind in ["transcripts_for_region", "genes_for_region"]:
            args = ["NC_000001.11", "splign", 1, 2] if kind == "transcripts_for_region" else ["NC_000001.11", 1, 2]
            self.assertEqual(self.client.get(reverse(kind, args=args)).status_code, 404)

    def test_same_as_interval_tree(self):
        """ The answers of cdot's interval tree, which data loaded before the bins (Redis schema 1) has """
        import pickle
        import random
        from cdot.hgvs.dataproviders import LocalDataProvider
        _, tx_intervals = LocalDataProvider._get_tx_by_gene_and_intervals(self.transcripts.items())
        legacy = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
        legacy.mset({accession: json.dumps(transcript) for accession, transcript in self.transcripts.items()})
        legacy.set(self.CONTIG, pickle.dumps(tx_intervals[self.CONTIG]))
        legacy.set("cdot_data_version", "0.2.41")
        rng = random.Random(50)
        regions = [(start, start + rng.choice([0, 1, 100, self.BIN, 3 * self.BIN]))
                   for start in (rng.randrange(8 * self.BIN) for _ in range(200))]
        binned = [self._region(*region) for region in regions]
        with mock.patch("cdot_rest.views._get_redis", return_value=legacy):
            cache.clear()
            self.assertEqual([self._region(*region) for region in regions], binned)
        self.assertTrue(any(binned))

    def test_legacy_genes_interval_tree(self):
        """ /genes/region reads the pickled tree of data loaded before the bins, until it is reloaded """
        import pickle
        from intervaltree import IntervalTree
        self.redis.delete("gene_contigs")
        self.assertEqual(self.client.get(reverse("genes_for_region", args=[self.CONTIG, 1, 2])).status_code, 404)
        iv_tree = IntervalTree()
        iv_tree[self.BIN - 10:self.BIN + 10] = "GENE_A"
        self.redis.set(f"genes:{self.CONTIG}", pickle.dumps(iv_tree))
        cache.clear()
        self.assertEqual(self._genes(self.BIN, self.BIN + 1), ["GENE_A"])
