from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from redis import Redis

from cdot_rest.redis_data_provider import REDIS_SCHEMA_VERSION, get_stored_schema_version


class Command(BaseCommand):
    help = ("Fail if the data in Redis was written by a loader with another Redis schema, so needs reloading "
            "(import_transcript_json latest reloads it). config/deploy.sh uses this (issue #51)")

    def handle(self, *args, **options):
        r = Redis(**settings.REDIS_KWARGS)
        if not r.exists("cdot_data_version"):
            self.stdout.write("No cdot data release loaded")
            return
        stored_schema = get_stored_schema_version(r)
        if stored_schema != REDIS_SCHEMA_VERSION:
            raise CommandError(f"Redis data has schema {stored_schema}, this code writes {REDIS_SCHEMA_VERSION}")
        self.stdout.write(f"Redis data has schema {stored_schema}, as this code writes")
