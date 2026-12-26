import time
from typing import Any

from django.core.management.base import BaseCommand
from django.db import DatabaseError, close_old_connections

from gateway.connect import prune_attempts


class Command(BaseCommand):
    help = "Delete expired Meta sign-ins, which hold a person's token. --every keeps running."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--every", type=int, default=0, help="Seconds between two runs.")

    def handle(self, *args: Any, **options: Any) -> None:
        while True:
            try:
                prune_attempts()
            except DatabaseError as exc:
                if not options["every"]:
                    raise
                self.stderr.write(f"Not pruned: {type(exc).__name__}")
            if not options["every"]:
                return
            close_old_connections()
            time.sleep(options["every"])
