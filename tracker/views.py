import calendar
import json
import uuid

from django.db.models import Count, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers, patch_vary_headers
from django.views.decorators.http import require_GET

from .access import get_owned, tracker_required, write_api
from .forms import DirectionForm, GoalForm, ProfileForm, ProjectForm, RetroForm, TaskForm
from .models import MONTHS_NOM, MONTHS_RU, Direction, Project, Sprint, Task
from .services import (
    NEXT_STATUS, OPEN_STATUSES, STATUS_TOAST, WEEKDAYS_RU, archive_cards, close_sprint, days_left, days_text,
    decorate, effort_analytics, get_sprint, group_by_project, human_date, month_board, month_counters, move_task,
    parse_quick, plural, project_deadlines, reopen_sprint, set_status, shift_month, sort_open, year_months,
)


# ───────────────────────────── общее ─────────────────────────────

def _is_fragment(request):
    return request.headers.get("X-Fragment") == "1"


def page(request, template, ctx=None, status=200):
    """Рендер страницы. С заголовком X-Fragment отдаём только содержимое (мягкая навигация)."""
    today = request.tracker.today()
    ctx = dict(ctx or {})
    ctx.update(
        base_template="tracker/fragment.html" if _is_fragment(request) else "tracker/base.html",
        profile=request.tracker,
        today=today,
        today_iso=today.isoformat(),
        month_url_today=f"/tracker/m/{today.year:04d}-{today.month:02d}/",
        year_url_today=f"/tracker/y/{today.year}/",
    )
    if not _is_fragment(request):
        ctx["nav_projects"] = list(
            Project.objects.filter(owner=request.user, is_archived=False).values("id", "name", "color", "emoji")
        )
    response = render(request, template, ctx, status=status)
    # Один URL отдаёт и страницу, и фрагмент: кэшировать нельзя, иначе «назад» покажет обрубок.
    add_never_cache_headers(response)
    patch_vary_headers(response, ["X-Fragment"])
    return response


def _json_error(message, status=400):
    return JsonResponse({"ok": False, "error": message}, status=status)


def _uuid_or_none(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _valid_month(year, month):
    if not (2000 <= year <= 2100 and 1 <= month <= 12):
        raise Http404


# ───────────────────────────── страницы ─────────────────────────────

@require_GET
@tracker_required
def today_view(request):
    profile, user = request.tracker, request.user
    today = profile.today()
    sprint = get_sprint(user, today.year, today.month)
    open_tasks = list(
        Task.objects.filter(owner=user, status__in=OPEN_STATUSES)
        .filter(Q(sprint=sprint) | Q(due_date__lte=today) | Q(status=Task.WAITING, remind_on__lte=today))
        .select_related("project", "direction")
    )
    decorate(open_tasks, today, profile)

    focus = [t for t in open_tasks if t.is_pinned][: Task.MAX_PINNED]
    used = {t.pk for t in focus}
    doing = sort_open([t for t in open_tasks if t.status == Task.DOING and t.pk not in used])
    used |= {t.pk for t in doing}
    remind = sorted(
        [t for t in open_tasks if t.status == Task.WAITING and t.remind_on and t.remind_on <= today and t.pk not in used],
        key=lambda t: t.remind_on,
    )
    used |= {t.pk for t in remind}
    due = sorted(
        [t for t in open_tasks if t.due_date and t.due_date <= today and t.pk not in used],
        key=lambda t: (t.due_date, -t.urgency),
    )
    used |= {t.pk for t in due}
    rest = sort_open([t for t in open_tasks if t.pk not in used and t.sprint_id == sprint.pk and t.status != Task.WAITING])
    waiting = sort_open([t for t in open_tasks if t.pk not in used and t.sprint_id == sprint.pk and t.status == Task.WAITING])

    c = month_counters(user, sprint)
    left = days_left(today)
    return page(request, "tracker/today.html", {
        "sections": [
            ("Фокус", focus), ("В работе", doing), ("Пора проверить ответ", remind),
            ("Срок сегодня и просрочено", due), ("На месяц", rest), ("Жду", waiting),
        ],
        "empty": not (focus or doing or remind or due or rest or waiting),
        "weekday": WEEKDAYS_RU[today.weekday()],
        "week": today.isocalendar()[1],
        "date_label": f"{today.day} {MONTHS_RU[today.month - 1]}",
        "deadlines": project_deadlines(user, today, limit=6),
        "month_name": MONTHS_NOM[today.month - 1],
        "c": c,
        "left": left,
        "left_word": plural(left, ("день", "дня", "дней")),
        "plan_key": sprint.key,
        "active": "today",
    })


@require_GET
@tracker_required
def month_view(request, year, month):
    _valid_month(year, month)
    profile, user = request.tracker, request.user
    sprint = get_sprint(user, year, month)
    board = month_board(user, sprint, profile)
    view = request.GET.get("v")
    if view not in ("board", "list"):
        view = profile.default_view
    today = profile.today()
    open_tasks = sort_open(board["todo"] + board["doing"] + board["next"])
    list_groups = group_by_project(open_tasks + board["done"])
    return page(request, "tracker/month.html", {
        "sprint": sprint,
        "year": year,
        "month_name": MONTHS_NOM[month - 1],
        "prev": shift_month(year, month, -1),
        "next": shift_month(year, month, 1),
        "is_current": (year, month) == (today.year, today.month),
        "week": today.isocalendar()[1],
        "can_close": (year, month) <= (today.year, today.month) and not sprint.closed_at,
        "closed_on": human_date(sprint.closed_at.date()) if sprint.closed_at else "",
        "next_name": MONTHS_NOM[shift_month(year, month, 1)[1] - 1],
        "ribbon": board["ribbon"],
        "wip": profile.wip_limit,
        "wip_over": bool(profile.wip_limit and board["counters"]["doing"] > profile.wip_limit),
        "pips": [
            {"on": i < board["counters"]["doing"], "over": i >= profile.wip_limit}
            for i in range(max(profile.wip_limit, board["counters"]["doing"]))
        ] if profile.wip_limit else [],
        "view": view,
        "board": board,
        "c": board["counters"],
        "done_shown": board["done"][:8],
        "done_more": max(0, len(board["done"]) - 8),
        "list_groups": list_groups,
        "list_projects": [g[0] for g in list_groups if g[0]],
        "plan_key": sprint.key,
        "active": "month",
    })


@require_GET
@tracker_required
def backlog_view(request):
    profile, user = request.tracker, request.user
    today = profile.today()
    tasks = list(
        Task.objects.filter(owner=user, sprint__isnull=True, status__in=OPEN_STATUSES).select_related("project", "direction")
    )
    decorate(tasks, today, profile)
    tasks.sort(key=lambda t: t.created_at, reverse=True)
    return page(request, "tracker/backlog.html", {
        "groups": group_by_project(tasks),
        "total": len(tasks),
        "plan_key": f"{today.year:04d}-{today.month:02d}",
        "active": "backlog",
    })


@require_GET
@tracker_required
def projects_view(request):
    profile, user = request.tracker, request.user
    today = profile.today()
    sprint = get_sprint(user, today.year, today.month)
    qs = Project.objects.filter(owner=user).annotate(
        n_done=Count("tasks", filter=Q(tasks__sprint=sprint, tasks__status=Task.DONE)),
        n_total=Count("tasks", filter=Q(tasks__sprint=sprint) & ~Q(tasks__status=Task.DROPPED)),
        n_backlog=Count("tasks", filter=Q(tasks__sprint__isnull=True, tasks__status__in=OPEN_STATUSES)),
    )
    projects = list(qs)
    for p in projects:
        p.deadline_text = human_date(p.deadline) if p.deadline else ""
    return page(request, "tracker/projects.html", {
        "projects": [p for p in projects if not p.is_archived and p.kind == Project.KIND_PROJECT],
        "areas": [p for p in projects if not p.is_archived and p.kind == Project.KIND_AREA],
        "archived": [p for p in projects if p.is_archived],
        "month_name": MONTHS_NOM[today.month - 1],
        "active": "projects",
    })


@require_GET
@tracker_required
def project_view(request, pk):
    profile, user = request.tracker, request.user
    project = get_owned(Project, user, pk=pk)
    today = profile.today()
    sprint = get_sprint(user, today.year, today.month)
    tab = request.GET.get("tab") if request.GET.get("tab") in ("now", "backlog") else "now"
    base = Task.objects.filter(owner=user, project=project).select_related("project", "direction")
    n_backlog = base.filter(sprint__isnull=True, status__in=OPEN_STATUSES).count()
    directions = list(project.directions.annotate(n_open=Count("tasks", filter=Q(tasks__status__in=OPEN_STATUSES))))
    d_id = _uuid_or_none(request.GET.get("d"))
    active_dir = next((d for d in directions if d.pk == d_id), None) if d_id else None
    if active_dir:
        base = base.filter(direction=active_dir)
    if tab == "now":
        tasks = list(base.filter(sprint=sprint).exclude(status=Task.DROPPED))
        decorate(tasks, today, profile)
        cols = [
            ("В работе", sort_open([t for t in tasks if t.status == Task.DOING])
             + sort_open([t for t in tasks if t.status == Task.WAITING])),
            ("Запланировано", sort_open([t for t in tasks if t.status == Task.TODO])),
            ("Закрыто", [t for t in tasks if t.status == Task.DONE]),
        ]
        total = len(tasks)
        closed = len(cols[2][1])
    else:
        tasks = list(base.filter(sprint__isnull=True, status__in=OPEN_STATUSES))
        decorate(tasks, today)
        cols = [("Бэклог", sort_open(tasks))]
        total = closed = 0
    return page(request, "tracker/project.html", {
        "project": project,
        "deadline": (
            {"date": human_date(project.deadline), "text": days_text((project.deadline - today).days),
             "late": project.deadline < today and project.status != "done"}
            if project.deadline else None
        ),
        "tab": tab,
        "directions": directions,
        "active_dir": active_dir,
        "cols": cols,
        "total": total,
        "closed": closed,
        "n_backlog": n_backlog,
        "month_name": MONTHS_NOM[today.month - 1],
        "plan_key": sprint.key,
        "project_id": str(project.pk),
        "active": "projects",
    })


@require_GET
@tracker_required
def year_view(request, year):
    if not (2000 <= year <= 2100):
        raise Http404
    profile, user = request.tracker, request.user
    today = profile.today()
    return page(request, "tracker/year.html", {
        "year": year,
        "is_current": year == today.year,
        "months": year_months(user, year, profile),
        "deadlines": project_deadlines(user, today, year=year),
        "active": "year",
    })


@require_GET
@tracker_required
def archive_view(request):
    profile, user = request.tracker, request.user
    return page(request, "tracker/archive.html", {
        "cards": archive_cards(user),
        "effort_rows": effort_analytics(user, profile),
        "active": "archive",
    })


@tracker_required
def settings_view(request):
    return page(request, "tracker/settings.html", {"form": ProfileForm(instance=request.tracker), "active": "settings"})


# ───────────────────────────── шторки ─────────────────────────────

@tracker_required
def task_sheet(request, pk=None):
    user, profile = request.user, request.tracker
    instance = get_owned(Task, user, pk=pk) if pk else Task(owner=user)
    if pk is None and request.method == "GET":
        initial = {}
        project_id = request.GET.get("project")
        if project_id:
            project = Project.objects.filter(owner=user, pk=project_id, is_archived=False).first()
            if project:
                initial["project"] = project.pk
        d_id = _uuid_or_none(request.GET.get("direction"))
        if d_id and "project" in initial:
            direction = Direction.objects.filter(owner=user, pk=d_id, project_id=initial["project"]).first()
            if direction:
                initial["direction"] = direction.pk
        plan = request.GET.get("plan")
        if plan:
            initial["plan"] = plan
        today = profile.today()
        initial.setdefault("plan", f"{today.year:04d}-{today.month:02d}")
        form = TaskForm(initial=initial, instance=instance, owner=user, profile=profile)
    elif request.method == "POST":
        form = TaskForm(request.POST, instance=instance, owner=user, profile=profile)
        if form.is_valid():
            task = form.save()
            return JsonResponse({"ok": True, "msg": "Добавлено" if form.is_new else "Сохранено", "id": str(task.pk)})
        return _sheet(request, form, instance, status=400)
    else:
        form = TaskForm(instance=instance, owner=user, profile=profile)
    return _sheet(request, form, instance)


def _sheet(request, form, instance, status=200):
    return render(request, "tracker/partials/task_sheet.html", {
        "form": form,
        "task": instance,
        "is_new": form.is_new,
        "today_iso": request.tracker.today().isoformat(),
    }, status=status)


@tracker_required
def direction_sheet(request, pk=None):
    user = request.user
    if pk:
        instance = get_owned(Direction, user, pk=pk)
        project = instance.project
    else:
        p_id = _uuid_or_none(request.POST.get("project") or request.GET.get("project"))
        if not p_id:
            raise Http404
        project = get_owned(Project, user, pk=p_id)
        instance = Direction(owner=user, project=project)
    if request.method == "POST":
        form = DirectionForm(request.POST, instance=instance, owner=user, project=project)
        if form.is_valid():
            d = form.save()
            return JsonResponse({"ok": True, "msg": "Направление добавлено" if form.is_new else "Сохранено", "id": str(d.pk)})
        status = 400
    else:
        form, status = DirectionForm(instance=instance, owner=user, project=project), 200
    return render(request, "tracker/partials/direction_sheet.html", {
        "form": form, "direction": instance, "project": project, "is_new": form.is_new,
    }, status=status)


@tracker_required
def close_sheet(request, year, month):
    _valid_month(year, month)
    user, profile = request.user, request.tracker
    today = profile.today()
    if (year, month) > (today.year, today.month):
        raise Http404
    sprint = get_sprint(user, year, month)
    if request.method == "POST":
        form = RetroForm(request.POST, instance=sprint)
        if form.is_valid() and not sprint.closed_at:
            close_sprint(user, sprint, profile, form.cleaned_data["retro"])
            return JsonResponse({"ok": True, "msg": "Месяц закрыт"})
        status = 400
    else:
        form, status = RetroForm(instance=sprint), 200
    nm = shift_month(year, month, 1)
    return render(request, "tracker/partials/close_sheet.html", {
        "form": form, "sprint": sprint, "month_name": MONTHS_NOM[month - 1], "year": year,
        "next_name": MONTHS_NOM[nm[1] - 1], "c": month_counters(user, sprint),
    }, status=status)


@tracker_required
def project_sheet(request, pk=None):
    user = request.user
    instance = get_owned(Project, user, pk=pk) if pk else Project(owner=user)
    if request.method == "POST":
        form = ProjectForm(request.POST, instance=instance, owner=user)
        if form.is_valid():
            project = form.save()
            return JsonResponse({
                "ok": True, "msg": "Проект создан" if form.is_new else "Сохранено", "id": str(project.pk),
            })
    else:
        form = ProjectForm(instance=instance, owner=user)
    return render(request, "tracker/partials/project_sheet.html", {
        "form": form, "project": instance, "is_new": form.is_new,
    }, status=400 if request.method == "POST" else 200)


# ───────────────────────────── действия ─────────────────────────────

@write_api
def quick_add(request):
    """Записал и забыл: задача уходит в бэклог. «#проект/направление» в тексте привязывает её сразу."""
    user = request.user
    raw = (request.POST.get("title") or "").strip()
    if not raw:
        return _json_error("Напиши, что записать.")
    title, project, direction = parse_quick(user, raw)
    if not project:
        p_id = _uuid_or_none(request.POST.get("project"))
        if p_id:
            project = Project.objects.filter(owner=user, pk=p_id, is_archived=False).first()
    if project and not direction:
        d_id = _uuid_or_none(request.POST.get("direction"))
        if d_id:
            direction = Direction.objects.filter(owner=user, pk=d_id, project=project).first()
    if not title:
        return _json_error("Напиши, что записать.")
    if len(title) > 140:
        return _json_error("Слишком длинно: до 140 символов.")
    if Task.objects.filter(owner=user, status__in=OPEN_STATUSES).count() >= Task.MAX_ACTIVE_PER_USER:
        return _json_error("Слишком много активных задач.")
    task = Task.objects.create(owner=user, title=title, project=project, direction=direction)
    where = project.name + (f" / {direction.name}" if direction else "") if project else "бэклог"
    return JsonResponse({
        "ok": True, "id": str(task.pk), "msg": f"Записано · {where}",
        "undo": {"url": reverse("tracker:task_delete", args=[task.pk]), "data": {}},
    })


@write_api
def direction_delete(request, pk):
    get_owned(Direction, request.user, pk=pk).delete()
    return JsonResponse({"ok": True, "msg": "Направление удалено"})


@write_api
def task_status(request, pk):
    task = get_owned(Task, request.user, pk=pk)
    wanted = request.POST.get("status", "next")
    if wanted == "next":
        wanted = NEXT_STATUS[task.status]
    if wanted not in dict(Task.STATUS_CHOICES):
        return _json_error("Неизвестный статус")
    prev = task.status
    set_status(task, wanted, request.tracker)
    msg, warn = STATUS_TOAST[task.status], False
    limit = request.tracker.wip_limit
    if task.status == Task.DOING and limit:
        n = Task.objects.filter(owner=request.user, status=Task.DOING).count()
        if n > limit:
            msg, warn = f"В работе уже {n} при лимите {limit}. Сначала закрой что-нибудь.", True
    return JsonResponse({
        "ok": True,
        "status": task.status,
        "msg": msg,
        "warn": warn,
        "undo": {"url": request.path, "data": {"status": prev}},
    })


@write_api
def task_move(request, pk):
    task = get_owned(Task, request.user, pk=pk)
    plan = request.POST.get("plan", "")
    if plan == "next":
        today = request.tracker.today()
        base = (task.sprint.year, task.sprint.month) if task.sprint_id else (today.year, today.month)
        plan = "%04d-%02d" % shift_month(*base, 1)
    try:
        move_task(task, plan, request.tracker)
    except (ValueError, TypeError):
        return _json_error("Неверный месяц")
    task.save()
    return JsonResponse({"ok": True, "msg": "В бэклоге" if task.sprint_id is None else "Перенесено"})


@write_api
def task_delete(request, pk):
    task = get_owned(Task, request.user, pk=pk)
    task.delete()
    return JsonResponse({"ok": True, "msg": "Удалено"})


@write_api
def project_archive(request, pk):
    project = get_owned(Project, request.user, pk=pk)
    project.is_archived = not project.is_archived
    project.save(update_fields=["is_archived", "updated_at"])
    return JsonResponse({"ok": True, "msg": "В архиве" if project.is_archived else "Восстановлено"})


@write_api
def sprint_goal(request, year, month):
    _valid_month(year, month)
    sprint = get_sprint(request.user, year, month)
    form = GoalForm(request.POST, instance=sprint)
    if not form.is_valid():
        return _json_error("Слишком длинно")
    form.save()
    return JsonResponse({"ok": True})


@write_api
def sprint_reopen(request, year, month):
    _valid_month(year, month)
    reopen_sprint(get_sprint(request.user, year, month))
    return JsonResponse({"ok": True, "msg": "Месяц снова открыт"})


@write_api
def settings_save(request):
    form = ProfileForm(request.POST, instance=request.tracker)
    if form.is_valid():
        form.save()
        return JsonResponse({"ok": True, "msg": "Сохранено"})
    return render(request, "tracker/partials/settings_form.html", {"form": form}, status=400)


@require_GET
@tracker_required
def export_data(request):
    user = request.user

    def iso(v):
        return v.isoformat() if v else None

    payload = {
        "projects": [
            {"id": str(p.pk), "name": p.name, "kind": p.kind, "status": p.status, "color": p.color,
             "deadline": iso(p.deadline), "archived": p.is_archived}
            for p in Project.objects.filter(owner=user)
        ],
        "sprints": [
            {"year": s.year, "month": s.month, "goal": s.goal, "retro": s.retro, "closed_at": iso(s.closed_at),
             "stats": s.stats} for s in Sprint.objects.filter(owner=user)
        ],
        "tasks": [
            {"id": str(t.pk), "title": t.title, "note": t.note, "status": t.status, "urgency": t.urgency, "effort": t.effort, "repeat": t.repeat, "waiting_for": t.waiting_for,
             "remind_on": iso(t.remind_on), "direction": t.direction.name if t.direction_id else None,
             "due": iso(t.due_date), "project": str(t.project_id) if t.project_id else None,
             "sprint": t.sprint.key if t.sprint_id else None, "carry_count": t.carry_count,
             "created_at": iso(t.created_at), "started_at": iso(t.started_at),
             "completed_at": iso(t.completed_at)}
            for t in Task.objects.filter(owner=user).select_related("sprint", "direction")
        ],
    }
    resp = HttpResponse(json.dumps(payload, ensure_ascii=False, indent=2), content_type="application/json")
    resp["Content-Disposition"] = 'attachment; filename="tracker-export.json"'
    return resp
