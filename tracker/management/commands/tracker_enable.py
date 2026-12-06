from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from tracker.models import TrackerProfile


class Command(BaseCommand):
    help = "Включить (или выключить с --off) доступ к трекеру: tracker_enable <username|email>"

    def add_arguments(self, parser):
        parser.add_argument("who")
        parser.add_argument("--off", action="store_true")

    def handle(self, *args, who, off, **opts):
        User = get_user_model()
        user = User.objects.filter(username=who).first() or User.objects.filter(email=who).first()
        if not user:
            raise CommandError(f"Пользователь {who!r} не найден")
        profile, _ = TrackerProfile.objects.get_or_create(user=user)
        profile.enabled = not off
        profile.save(update_fields=["enabled"])
        self.stdout.write(self.style.SUCCESS(f"{user}: трекер {'выключен' if off else 'включён'}"))
