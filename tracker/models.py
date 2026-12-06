"""Модели трекера. Единственная связь с ядром сайта: settings.AUTH_USER_MODEL."""
import secrets
import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.db import models
from django.utils import timezone

MONTHS_RU = ["января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря"]
MONTHS_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
              "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]


class TrackerProfile(models.Model):
    VIEW_CHOICES = [("board", "Доска"), ("list", "Список")]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tracker_profile"
    )
    enabled = models.BooleanField(default=False, help_text="Доступ к трекеру")
    timezone = models.CharField(
        max_length=64, blank=True, default="", help_text="Пусто = часовой пояс сервера"
    )
    day_start_hour = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(6)],
        help_text="С какого часа начинается «день» (0–6)",
    )
    default_view = models.CharField(max_length=8, choices=VIEW_CHOICES, default="board")
    wip_limit = models.PositiveSmallIntegerField(
        default=4, validators=[MaxValueValidator(10)], help_text="Лимит задач «В работе» (0 = без лимита)"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "профиль трекера"
        verbose_name_plural = "профили трекера"

    def __str__(self):
        return f"{self.user} ({'вкл' if self.enabled else 'выкл'})"

    def tz(self):
        if self.timezone:
            try:
                return ZoneInfo(self.timezone)
            except ZoneInfoNotFoundError:
                pass
        return timezone.get_current_timezone()

    def today(self, now=None):
        """«Сегодня» с учётом начала дня: в 02:00 при day_start_hour=4 ещё вчера."""
        now = now or timezone.now()
        return (now.astimezone(self.tz()) - timedelta(hours=self.day_start_hour)).date()


class Project(models.Model):
    KIND_AREA, KIND_PROJECT = "area", "project"
    KIND_CHOICES = [(KIND_AREA, "Сфера"), (KIND_PROJECT, "Проект")]
    STATUS_CHOICES = [("active", "Активен"), ("paused", "На паузе"), ("done", "Завершён")]
    COLORS = ["indigo", "lavender", "sky", "teal", "mint", "amber", "coral", "rose"]
    COLOR_CHOICES = [(c, c) for c in COLORS]
    MAX_PER_USER = 50

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tracker_projects"
    )
    kind = models.CharField(max_length=8, choices=KIND_CHOICES, default=KIND_PROJECT)
    name = models.CharField(max_length=60)
    emoji = models.CharField(max_length=8, blank=True)
    color = models.CharField(max_length=16, choices=COLOR_CHOICES, default="indigo")
    description = models.CharField(max_length=280, blank=True)
    status = models.CharField(max_length=8, choices=STATUS_CHOICES, default="active")
    deadline = models.DateField(null=True, blank=True)
    current_version = models.CharField(max_length=20, blank=True)
    # Публичная страница (этап v1.3): поля заведены сразу, чтобы не плодить миграции.
    is_public = models.BooleanField(default=False)
    public_slug = models.CharField(max_length=24, unique=True, null=True, blank=True)
    position = models.PositiveIntegerField(default=0)
    is_archived = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "created_at"]
        constraints = [models.UniqueConstraint(fields=["owner", "name"], name="tracker_project_unique_name")]
        indexes = [models.Index(fields=["owner", "is_archived", "position"])]

    def __str__(self):
        return self.name

    def new_public_slug(self):
        return secrets.token_urlsafe(18)[:24]


class Direction(models.Model):
    """Направление внутри проекта: Летучка → SEO, Статьи, Дашборды."""
    MAX_PER_PROJECT = 12

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tracker_directions"
    )
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="directions")
    name = models.CharField(max_length=40)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "created_at"]
        constraints = [models.UniqueConstraint(fields=["project", "name"], name="tracker_direction_unique_name")]

    def __str__(self):
        return f"{self.project} / {self.name}"


class Sprint(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tracker_sprints"
    )
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    goal = models.CharField(max_length=140, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    retro = models.CharField(max_length=1000, blank=True)
    stats = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-year", "-month"]
        constraints = [models.UniqueConstraint(fields=["owner", "year", "month"], name="tracker_sprint_unique_month")]

    def __str__(self):
        return f"{MONTHS_NOM[self.month - 1]} {self.year}"

    @property
    def key(self):
        return f"{self.year:04d}-{self.month:02d}"


class Task(models.Model):
    TODO, DOING, WAITING, DONE, DROPPED = "todo", "doing", "waiting", "done", "dropped"
    STATUS_CHOICES = [
        (TODO, "Запланировано"), (DOING, "В работе"), (WAITING, "Жду"), (DONE, "Закрыто"), (DROPPED, "Отменено"),
    ]
    REPEAT_CHOICES = [("", "Не повторять"), ("weekly", "Каждую неделю"), ("biweekly", "Раз в 2 недели"), ("monthly", "Раз в месяц")]
    URGENCY_CHOICES = [(0, "Не срочно"), (1, "Средняя"), (2, "Очень срочно")]
    EFFORT_CHOICES = [(0, "Не оценена"), (1, "Лёгкая"), (2, "Средняя"), (3, "Тяжёлая")]
    MAX_ACTIVE_PER_USER = 2000
    MAX_PINNED = 3

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tracker_tasks"
    )
    project = models.ForeignKey(
        Project, null=True, blank=True, on_delete=models.SET_NULL, related_name="tasks"
    )
    direction = models.ForeignKey(
        Direction, null=True, blank=True, on_delete=models.SET_NULL, related_name="tasks"
    )
    sprint = models.ForeignKey(
        Sprint, null=True, blank=True, on_delete=models.SET_NULL, related_name="tasks"
    )
    title = models.CharField(max_length=140)
    note = models.TextField(max_length=2000, blank=True)
    status = models.CharField(max_length=8, choices=STATUS_CHOICES, default=TODO)
    urgency = models.PositiveSmallIntegerField(choices=URGENCY_CHOICES, default=0)
    effort = models.PositiveSmallIntegerField(choices=EFFORT_CHOICES, default=0)
    due_date = models.DateField(null=True, blank=True)
    waiting_for = models.CharField(max_length=80, blank=True)
    remind_on = models.DateField(null=True, blank=True)
    repeat = models.CharField(max_length=8, choices=REPEAT_CHOICES, blank=True, default="")
    origin = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="spawned"
    )
    is_pinned = models.BooleanField(default=False)
    show_public = models.BooleanField(default=False)
    position = models.PositiveIntegerField(default=0)
    carry_count = models.PositiveSmallIntegerField(default=0)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["owner", "sprint", "status"]),
            models.Index(fields=["owner", "project", "sprint"]),
            models.Index(fields=["owner", "completed_at"]),
        ]

    def __str__(self):
        return self.title

    def clean(self):
        # Задача не может ссылаться на чужие проект или спринт.
        if self.project_id and self.project.owner_id != self.owner_id:
            raise ValidationError("Проект принадлежит другому пользователю.")
        if self.sprint_id and self.sprint.owner_id != self.owner_id:
            raise ValidationError("Спринт принадлежит другому пользователю.")
        if self.direction_id:
            if self.direction.owner_id != self.owner_id:
                raise ValidationError("Направление принадлежит другому пользователю.")
            if self.direction.project_id != self.project_id:
                raise ValidationError("Направление из другого проекта.")

    def apply_status(self, new_status, now=None):
        now = now or timezone.now()
        old = self.status
        if new_status == old:
            return
        if new_status == self.DOING and not self.started_at:
            self.started_at = now
        if new_status == self.DONE:
            self.completed_at = now
        elif old == self.DONE:
            self.completed_at = None
        self.status = new_status
