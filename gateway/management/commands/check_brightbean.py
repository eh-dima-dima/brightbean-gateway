from typing import Any

from django.core.management.base import BaseCommand, CommandError

from gateway.compat import differences


class Command(BaseCommand):
    help = "Fail when the database belongs to another version of Brightbean."

    def handle(self, *args: Any, **options: Any) -> None:
        found = differences()
        if found:
            raise CommandError("Brightbean's version does not match:\n" + "\n".join(found))
        self.stdout.write("Brightbean's version matches.")
