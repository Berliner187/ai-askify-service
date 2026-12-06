from django.contrib import admin

from .models import Direction, Project, Sprint, Task, TrackerProfile


@admin.register(TrackerProfile)
class TrackerProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "enabled", "day_start_hour", "default_view", "created_at")
    list_filter = ("enabled",)
    list_editable = ("enabled",)
    search_fields = ("user__username", "user__email")
    raw_id_fields = ("user",)


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ("name", "owner", "kind", "status", "is_archived")
    raw_id_fields = ("owner",)


@admin.register(Sprint)
class SprintAdmin(admin.ModelAdmin):
    list_display = ("owner", "year", "month", "closed_at")
    raw_id_fields = ("owner",)


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ("title", "owner", "status", "urgency", "effort", "due_date", "sprint")
    list_filter = ("status",)
    raw_id_fields = ("owner", "project", "sprint")


@admin.register(Direction)
class DirectionAdmin(admin.ModelAdmin):
    list_display = ("name", "project", "owner")
    raw_id_fields = ("owner", "project")
