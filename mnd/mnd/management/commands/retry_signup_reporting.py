from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from mnd.signup_finalisation import finish_signup_reporting


class Command(BaseCommand):
    help = "Retry the reporting copy for a MiNDAUS signup awaiting finalisation."

    def add_arguments(self, parser):
        parser.add_argument("signup_id")

    def handle(self, *args, **options):
        try:
            finish_signup_reporting(options["signup_id"])
        except (DatabaseError, ObjectDoesNotExist, ValidationError) as error:
            raise CommandError(
                "The signup reporting copy could not be completed."
            ) from error
        self.stdout.write(self.style.SUCCESS("Signup reporting copy completed."))
