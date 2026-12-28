import uuid

from django.db import migrations, models

CATEGORIES = [
    ("Concert", "🎸"), ("Sports", "🏏"), ("Seminar", "🎤"),
    ("Festival", "🎉"), ("Comedy Show", "😂"), ("Theatre", "🎭"),
]


def forwards(apps, schema_editor):
    PaymentOrder = apps.get_model("ticket", "PaymentOrder")
    Ticket = apps.get_model("ticket", "Ticket")
    Profile = apps.get_model("ticket", "Profile")
    Category = apps.get_model("ticket", "Category")
    User = apps.get_model("auth", "User")
    Event = apps.get_model("ticket", "Event")

    for po in PaymentOrder.objects.all():
        po.public_id = uuid.uuid4()
        if po.ticket_type_id and not po.total_amount:
            amount = po.ticket_type.price * po.quantity
            po.subtotal = po.total_amount = amount
        po.status = "paid" if po.is_verified else "pending"
        po.save()

    for t in Ticket.objects.filter(price_paid__isnull=True).select_related("ticket_type"):
        t.price_paid = t.ticket_type.price
        t.save(update_fields=["price_paid"])

    for u in User.objects.all():
        Profile.objects.get_or_create(user=u, defaults={"role": "admin" if u.is_superuser else "customer"})

    for i, (name, icon) in enumerate(CATEGORIES):
        slug = name.lower().replace(" ", "-")
        Category.objects.get_or_create(slug=slug, defaults={"name": name, "icon": icon, "order": i})

    from django.utils.text import slugify
    for e in Event.objects.filter(slug=""):
        e.slug = slugify(e.name)[:200] or "event"
        e.save(update_fields=["slug"])


class Migration(migrations.Migration):
    dependencies = [
        ("ticket", "0003_platform_upgrade"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="paymentorder",
            name="public_id",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
