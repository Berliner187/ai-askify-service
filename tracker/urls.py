from django.urls import path

from . import views

app_name = "tracker"

urlpatterns = [
    path("", views.today_view, name="today"),
    path("m/<int:year>-<int:month>/", views.month_view, name="month"),
    path("backlog/", views.backlog_view, name="backlog"),
    path("y/<int:year>/", views.year_view, name="year"),
    path("archive/", views.archive_view, name="archive"),
    path("projects/", views.projects_view, name="projects"),
    path("p/<uuid:pk>/", views.project_view, name="project"),
    path("settings/", views.settings_view, name="settings"),
    # шторки (GET — форма, POST — сохранение)
    path("sheet/task/", views.task_sheet, name="task_sheet_new"),
    path("sheet/task/<uuid:pk>/", views.task_sheet, name="task_sheet"),
    path("sheet/project/", views.project_sheet, name="project_sheet_new"),
    path("sheet/project/<uuid:pk>/", views.project_sheet, name="project_sheet"),
    path("sheet/direction/", views.direction_sheet, name="direction_sheet_new"),
    path("sheet/direction/<uuid:pk>/", views.direction_sheet, name="direction_sheet"),
    path("sheet/close/<int:year>-<int:month>/", views.close_sheet, name="close_sheet"),
    # действия (только POST)
    path("api/quick/", views.quick_add, name="quick_add"),
    path("api/directions/<uuid:pk>/delete/", views.direction_delete, name="direction_delete"),
    path("api/tasks/<uuid:pk>/status/", views.task_status, name="task_status"),
    path("api/tasks/<uuid:pk>/move/", views.task_move, name="task_move"),
    path("api/tasks/<uuid:pk>/delete/", views.task_delete, name="task_delete"),
    path("api/projects/<uuid:pk>/archive/", views.project_archive, name="project_archive"),
    path("api/m/<int:year>-<int:month>/goal/", views.sprint_goal, name="sprint_goal"),
    path("api/m/<int:year>-<int:month>/reopen/", views.sprint_reopen, name="sprint_reopen"),
    path("api/settings/", views.settings_save, name="settings_save"),
    path("api/export/", views.export_data, name="export"),
]
