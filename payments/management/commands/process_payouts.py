from django.core.management.base import BaseCommand

from payments.payouts import process_payouts
from payments.services import sync_due_installments


class Command(BaseCommand):
    help = "Release due tutor payouts, send them through Paystack and check unfinished transfers."

    def handle(self, *args, **options):
        sync_due_installments()
        released = process_payouts()
        self.stdout.write(self.style.SUCCESS(f"Payouts processed. Newly auto-released: {released}."))
