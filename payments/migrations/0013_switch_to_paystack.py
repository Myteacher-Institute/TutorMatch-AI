from decimal import Decimal

from django.db import migrations, models


def label_old_payments(apps, schema_editor):
    """Everything taken before this migration came from Flutterwave or the wallet."""
    Payment = apps.get_model("payments", "Payment")
    Payment.objects.filter(gateway_reference__startswith="WALLET-").update(
        gateway="wallet", wallet_amount=models.F("amount")
    )
    Payment.objects.exclude(gateway="wallet").update(gateway="flutterwave")


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0012_alter_payoutinstallment_status"),
    ]

    operations = [
        migrations.RenameField("payment", "flutterwave_reference", "gateway_reference"),
        migrations.RenameField("payment", "flutterwave_transaction_id", "gateway_transaction_id"),
        migrations.AddField(
            model_name="payment",
            name="gateway",
            field=models.CharField(default="paystack", max_length=20),
        ),
        migrations.AddField(
            model_name="payment",
            name="wallet_amount",
            field=models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=10),
        ),
        migrations.AddField(
            model_name="payment",
            name="livemode",
            field=models.BooleanField(default=True),
        ),
        migrations.CreateModel(
            name="PaystackSetting",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("mode", models.CharField(choices=[("test", "Test"), ("live", "Live")], max_length=4)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("updated_by", models.CharField(blank=True, max_length=150)),
            ],
        ),
        migrations.AddField(
            model_name="payoutinstallment",
            name="transfer_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("queued", "Queued"),
                    ("sending", "Sending"),
                    ("pending", "Processing"),
                    ("otp", "Waiting for OTP"),
                    ("success", "Paid"),
                    ("failed", "Failed"),
                    ("manual", "Pay manually"),
                ],
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="payoutinstallment",
            name="transfer_reference",
            field=models.CharField(blank=True, db_index=True, max_length=50),
        ),
        migrations.AddField(
            model_name="payoutinstallment",
            name="transfer_code",
            field=models.CharField(blank=True, max_length=60),
        ),
        migrations.AddField(
            model_name="payoutinstallment",
            name="transfer_attempts",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="payoutinstallment",
            name="transfer_error",
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name="payoutinstallment",
            name="transfer_updated_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(label_old_payments, migrations.RunPython.noop),
    ]
