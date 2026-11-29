# Hashed invitation secrets: store prefix + SHA-256 digest; email carries prefix.secret.

import hashlib
import secrets

from django.db import migrations, models


def forwards_hash_tokens(apps, schema_editor):
    Invitation = apps.get_model("shifts", "Invitation")
    for invite in Invitation.objects.all().iterator():
        old = invite.token or ""
        prefix = secrets.token_hex(4)
        # Legacy emailed links were the bare secret; lookup_raw hashes the whole
        # string when no "." is present, so keep that digest.
        digest = hashlib.sha256(old.encode()).hexdigest()
        while Invitation.objects.filter(token_prefix=prefix).exclude(pk=invite.pk).exists():
            prefix = secrets.token_hex(4)
        invite.token_prefix = prefix
        invite.token_hash = digest
        invite.save(update_fields=["token_prefix", "token_hash"])


def backwards_restore_token(apps, schema_editor):
    # Irreversible for hashed rows — leave a placeholder so the column can return.
    Invitation = apps.get_model("shifts", "Invitation")
    for invite in Invitation.objects.all().iterator():
        invite.token = invite.token_prefix or secrets.token_urlsafe(32)
        invite.save(update_fields=["token"])


class Migration(migrations.Migration):
    dependencies = [
        ("shifts", "0016_member_offboarded_audit_verb"),
    ]

    operations = [
        migrations.AddField(
            model_name="invitation",
            name="token_prefix",
            field=models.CharField(max_length=16, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="invitation",
            name="token_hash",
            field=models.CharField(max_length=64, null=True),
        ),
        migrations.RunPython(forwards_hash_tokens, backwards_restore_token),
        migrations.AlterField(
            model_name="invitation",
            name="token_prefix",
            field=models.CharField(max_length=16, unique=True),
        ),
        migrations.AlterField(
            model_name="invitation",
            name="token_hash",
            field=models.CharField(max_length=64),
        ),
        migrations.RemoveField(
            model_name="invitation",
            name="token",
        ),
    ]
