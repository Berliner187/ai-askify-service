"""Логика трекера. Вьюхи тонкие, всё считается здесь."""
import calendar
from datetime import date, timedelta

from django.db.models import Count, F, Q
from django.utils import timezone

import re

from .models import MONTHS_NOM, MONTHS_RU, Project, Sprint, Task

WEEKDAYS_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
OPEN_STATUSES = (Task.TODO, Task.DOING, Task.WAITING)
EFFORT_WORD = {1: "лёгкая", 2: "средняя", 3: "тяжёлая"}


def plural(n, forms):
    n = abs(n) % 100
    if 11 <= n <= 19:
        return forms[2]
    n %= 10
    return forms[0] if n == 1 else forms[1] if 2 <= n <= 4 else forms[2]


def get_sprint(owner, year, month):
    sprint, _ = Sprint.objects.get_or_create(owner=owner, year=year, month=month)
    return sprint


def shift_month(year, month, delta):
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def month_title(year, month):
    return MONTHS_NOM[month - 1]


def days_left(today):
    return calendar.monthrange(today.year, today.month)[1] - today.day + 1


def human_date(d):
    return f"{d.day} {MONTHS_RU[d.month - 1][:3]}"


def fmt_span(seconds):
    """Сколько заняло: «40 мин», «5 ч», «2,5 д»."""
    s = int(seconds)
    if s < 3600:
        return f"{max(1, s // 60)} мин"
    if s < 86400:
        return f"{round(s / 3600)} ч"
    d = s / 86400
    if d >= 10:
        return f"{round(d)} д"
    return f"{d:.1f}".replace(".0", "").replace(".", ",") + " д"


def days_text(delta):
    if delta < 0:
        n = -delta
        return f"просрочено на {n} {plural(n, ('день', 'дня', 'дней'))}"
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    return f"через {delta} {plural(delta, ('день', 'дня', 'дней'))}"


def decorate(tasks, today, profile=None):
    """Подписи для карточек: срок, «позже срока», сколько задача была в работе."""
    for t in tasks:
        t.due_text, t.due_cls, t.took_text = "", "", ""
        t.wait_text, t.remind_text, t.remind_cls = "", "", ""
        if t.status == Task.WAITING:
            t.wait_text = f"Жду: {t.waiting_for}" if t.waiting_for else "Жду"
            if t.remind_on:
                t.remind_text = f"напомнить {human_date(t.remind_on)}"
                t.remind_cls = "late" if t.remind_on <= today else ""
        if t.status == Task.DONE and t.started_at and t.completed_at and t.completed_at >= t.started_at:
            t.took_text = fmt_span((t.completed_at - t.started_at).total_seconds())
        if not t.due_date:
            continue
        if t.status in OPEN_STATUSES:
            delta = (t.due_date - today).days
            if delta < 0:
                t.due_text, t.due_cls = f"Просрочено · {human_date(t.due_date)}", "late"
            elif delta == 0:
                t.due_text, t.due_cls = "Сегодня", "soon"
            elif delta == 1:
                t.due_text, t.due_cls = "Завтра", "soon"
            else:
                t.due_text = human_date(t.due_date)
        elif t.status == Task.DONE:
            late = bool(profile and t.completed_at and profile.today(now=t.completed_at) > t.due_date)
            t.due_text, t.due_cls = (f"Позже срока · {human_date(t.due_date)}", "late") if late else (human_date(t.due_date), "")
    return tasks


def sort_open(tasks):
    """Срочные выше; внутри — ближайший срок; задачи без срока в конце."""
    return sorted(tasks, key=lambda t: (-t.urgency, t.due_date or date.max, t.created_at))


def month_counters(owner, sprint):
    agg = Task.objects.filter(owner=owner, sprint=sprint).exclude(status=Task.DROPPED).aggregate(
        total=Count("id"),
        closed=Count("id", filter=Q(status=Task.DONE)),
        doing=Count("id", filter=Q(status=Task.DOING)),
        waiting=Count("id", filter=Q(status=Task.WAITING)),
        todo=Count("id", filter=Q(status=Task.TODO)),
        carried=Count("id", filter=Q(carry_count__gt=0)),
    )
    agg["pct"] = round(agg["closed"] / agg["total"] * 100) if agg["total"] else 0
    return agg


def _ribbon(sprint, today, per_day, due_days):
    """Лента месяца: столбик на день (сколько закрыто), точка — срок, подписи недель."""
    n_days = calendar.monthrange(sprint.year, sprint.month)[1]
    peak = max(per_day.values(), default=0)
    days, weeks = [], []
    for i in range(1, n_days + 1):
        d = date(sprint.year, sprint.month, i)
        n = per_day.get(i, 0)
        days.append({
            "day": i, "n": n, "h": round(n / peak * 100) if n else 0,
            "now": d == today, "due": due_days.get(i, 0), "mon": d.weekday() == 0 or i == 1,
            "wknd": d.weekday() >= 5, "past": d < today,
        })
        wk = d.isocalendar()[1]
        if weeks and weeks[-1]["n"] == wk:
            weeks[-1]["span"] += 1
        else:
            weeks.append({"n": wk, "start": i, "span": 1})
    for w in weeks:
        w["label"] = f"Неделя {w['n']}" if w["span"] >= 4 else str(w["n"])
        w["now"] = w["start"] <= today.day < w["start"] + w["span"] and (today.year, today.month) == (sprint.year, sprint.month)
    return {"days": days, "weeks": weeks, "cols": n_days}


def month_board(owner, sprint, profile):
    """Доска месяца: четыре колонки + лента дней. Один SQL-запрос на задачи."""
    today = profile.today()
    ny, nm = shift_month(sprint.year, sprint.month, 1)
    rows = list(
        Task.objects.filter(owner=owner).filter(Q(sprint=sprint) | Q(sprint__year=ny, sprint__month=nm))
        .exclude(status=Task.DROPPED).select_related("project", "direction")
    )
    decorate(rows, today, profile)
    tasks = [t for t in rows if t.sprint_id == sprint.pk]
    nxt = sort_open([t for t in rows if t.sprint_id != sprint.pk and t.status in OPEN_STATUSES])
    todo = sort_open([t for t in tasks if t.status == Task.TODO])
    doing = sort_open([t for t in tasks if t.status == Task.DOING])
    waiting = sort_open([t for t in tasks if t.status == Task.WAITING])
    done = sorted([t for t in tasks if t.status == Task.DONE], key=lambda t: t.completed_at or t.created_at, reverse=True)

    per_day, due_days = {}, {}
    for t in done:
        if t.completed_at:
            d = profile.today(now=t.completed_at)
            if (d.year, d.month) == (sprint.year, sprint.month):
                per_day[d.day] = per_day.get(d.day, 0) + 1
    for t in todo + doing + waiting:
        if t.due_date and (t.due_date.year, t.due_date.month) == (sprint.year, sprint.month):
            due_days[t.due_date.day] = due_days.get(t.due_date.day, 0) + 1

    total = len(tasks)
    counters = {
        "total": total, "closed": len(done), "doing": len(doing), "waiting": len(waiting), "todo": len(todo),
        "next": len(nxt),
        "carried": sum(1 for t in tasks if t.carry_count > 0),
        "pct": round(len(done) / total * 100) if total else 0,
    }
    return {"todo": todo, "doing": doing, "waiting": waiting, "done": done, "next": nxt, "counters": counters,
            "ribbon": _ribbon(sprint, today, per_day, due_days), "all": tasks}


def group_by_project(tasks):
    """Для вида «Список»: [(project|None, [tasks])], проекты по порядку, без проекта — в конце."""
    groups, order = {}, []
    for t in tasks:
        key = t.project_id
        if key not in groups:
            groups[key] = (t.project, [])
            order.append(key)
        groups[key][1].append(t)
    order.sort(key=lambda k: (k is None, (groups[k][0].position if groups[k][0] else 0)))
    return [groups[k] for k in order]


# ───────────── год, дедлайны ─────────────

def year_months(owner, year, profile):
    today = profile.today()
    agg = {
        r["sprint__month"]: r
        for r in Task.objects.filter(owner=owner, sprint__year=year).exclude(status=Task.DROPPED)
        .values("sprint__month").annotate(total=Count("id"), closed=Count("id", filter=Q(status=Task.DONE)))
    }
    sprints = {s.month: s for s in Sprint.objects.filter(owner=owner, year=year)}
    out = []
    for m in range(1, 13):
        a, s = agg.get(m, {}), sprints.get(m)
        total, closed = a.get("total", 0), a.get("closed", 0)
        out.append({
            "month": m, "name": MONTHS_NOM[m - 1], "total": total, "closed": closed,
            "pct": round(closed / total * 100) if total else 0,
            "goal": s.goal if s else "", "archived": bool(s and s.closed_at),
            "now": (year, m) == (today.year, today.month), "future": (year, m) > (today.year, today.month),
        })
    return out


def project_deadlines(owner, today, year=None, limit=None):
    qs = Project.objects.filter(owner=owner, is_archived=False, deadline__isnull=False).exclude(status="done")
    if year:
        qs = qs.filter(deadline__year=year)
    qs = qs.order_by("deadline")
    items = []
    for p in (qs[:limit] if limit else qs):
        delta = (p.deadline - today).days
        items.append({"p": p, "date": human_date(p.deadline), "text": days_text(delta),
                      "cls": "late" if delta < 0 else "soon" if delta <= 7 else ""})
    return items


# ───────────── закрытие месяца, статистика ─────────────

def _avg(values):
    return sum(values) / len(values) if values else None


def sprint_stats(owner, sprint, profile):
    """Снимок месяца: считается в момент закрытия, до переноса хвостов."""
    tasks = list(Task.objects.filter(owner=owner, sprint=sprint))
    live = [t for t in tasks if t.status != Task.DROPPED]
    done = [t for t in live if t.status == Task.DONE]
    with_due = [t for t in done if t.due_date and t.completed_at]
    cycles = [(t.completed_at - t.started_at).total_seconds() for t in done if t.started_at and t.completed_at and t.completed_at >= t.started_at]
    return {
        "total": len(live),
        "closed": len(done),
        "carried": sum(1 for t in live if t.status in OPEN_STATUSES),
        "dropped": len(tasks) - len(live),
        "avg_cycle": _avg(cycles),
        "due_total": len(with_due),
        "on_time": sum(1 for t in with_due if profile.today(now=t.completed_at) <= t.due_date),
    }


def close_sprint(owner, sprint, profile, retro=""):
    """Закрыть месяц руками: снимок статистики, хвосты уезжают в следующий месяц."""
    stats = sprint_stats(owner, sprint, profile)
    nxt = get_sprint(owner, *shift_month(sprint.year, sprint.month, 1))
    Task.objects.filter(owner=owner, sprint=sprint, status__in=OPEN_STATUSES).update(
        sprint=nxt, carry_count=F("carry_count") + 1
    )
    sprint.stats, sprint.retro, sprint.closed_at = stats, retro.strip(), timezone.now()
    sprint.save(update_fields=["stats", "retro", "closed_at"])
    return stats


def reopen_sprint(sprint):
    sprint.closed_at = None
    sprint.save(update_fields=["closed_at"])


def archive_cards(owner):
    cards = []
    for s in Sprint.objects.filter(owner=owner, closed_at__isnull=False):
        st = s.stats or {}
        total, closed = st.get("total", 0), st.get("closed", 0)
        cards.append({
            "sprint": s, "name": MONTHS_NOM[s.month - 1], "total": total, "closed": closed,
            "pct": round(closed / total * 100) if total else 0,
            "carried": st.get("carried", 0),
            "avg": fmt_span(st["avg_cycle"]) if st.get("avg_cycle") else "—",
            "on_time": f"{st['on_time']} из {st['due_total']}" if st.get("due_total") else "—",
            "closed_on": human_date(timezone.localtime(s.closed_at).date()),
        })
    return cards


def effort_analytics(owner, profile):
    """Сложность против факта: сколько реально занимают лёгкие, средние и тяжёлые задачи."""
    done = Task.objects.filter(owner=owner, status=Task.DONE, completed_at__isnull=False)
    buckets = {1: [], 2: [], 3: [], 0: []}
    for t in done:
        buckets[t.effort].append(t)
    rows = []
    for level in (1, 2, 3, 0):
        ts = buckets[level]
        if not ts:
            continue
        cycles = [(t.completed_at - t.started_at).total_seconds() for t in ts if t.started_at and t.completed_at >= t.started_at]
        with_due = [t for t in ts if t.due_date]
        on_time = sum(1 for t in with_due if profile.today(now=t.completed_at) <= t.due_date)
        rows.append({
            "label": dict(Task.EFFORT_CHOICES)[level], "level": level, "n": len(ts),
            "avg": fmt_span(_avg(cycles)) if cycles else "—",
            "on_time": f"{on_time} из {len(with_due)}" if with_due else "—",
        })
    return rows


# ───────────── перенос, статусы ─────────────

def plan_choices(profile, extra_key=None):
    """Варианты «Когда»: текущий, следующий месяц, бэклог (+ месяц самой задачи, если он другой)."""
    today = profile.today()
    cur = (today.year, today.month)
    nxt = shift_month(*cur, 1)
    choices = [
        (f"{cur[0]:04d}-{cur[1]:02d}", f"Этот месяц · {MONTHS_NOM[cur[1] - 1]}"),
        (f"{nxt[0]:04d}-{nxt[1]:02d}", f"Следующий · {MONTHS_NOM[nxt[1] - 1]}"),
        ("backlog", "Бэклог"),
    ]
    if extra_key and extra_key not in [c[0] for c in choices]:
        try:
            y, m = parse_plan(extra_key) or (None, None)
        except ValueError:
            y = None
        if y:
            choices.insert(0, (extra_key, f"{MONTHS_NOM[m - 1]} {y}"))
    return choices


def parse_plan(value):
    """'2026-12' → (2026, 12); 'backlog' → None. Некорректное → ValueError."""
    if value == "backlog":
        return None
    y, m = value.split("-")
    y, m = int(y), int(m)
    if not (2000 <= y <= 2100 and 1 <= m <= 12):
        raise ValueError(value)
    return y, m


def move_task(task, plan, profile):
    """Перенос между месяцами/в бэклог. Перенос на более поздний месяц = carry_count + 1."""
    target = parse_plan(plan)
    if target is None:
        task.sprint = None
        return
    old = task.sprint
    task.sprint = get_sprint(task.owner, *target)
    if old and (task.sprint.year, task.sprint.month) > (old.year, old.month):
        task.carry_count += 1


def set_status(task, new_status, profile):
    """Смена статуса. Закрытая задача из бэклога попадает в текущий месяц."""
    old = task.status
    task.apply_status(new_status)
    if new_status == Task.DONE and task.sprint_id is None:
        today = profile.today()
        task.sprint = get_sprint(task.owner, today.year, today.month)
    task.save()
    after_status_change(task, old, profile)


# ───────────── повторяющиеся задачи ─────────────

def next_due(repeat, base):
    """Следующий срок считается от дня закрытия."""
    if repeat == "weekly":
        return base + timedelta(days=7)
    if repeat == "biweekly":
        return base + timedelta(days=14)
    y, m = shift_month(base.year, base.month, 1)
    return date(y, m, min(base.day, calendar.monthrange(y, m)[1]))


def spawn_next(task, profile):
    """Закрыли повторяющуюся задачу — появляется следующая. Один раз на закрытие."""
    if not task.repeat or task.spawned.exists():
        return None
    due = next_due(task.repeat, profile.today())
    return Task.objects.create(
        owner=task.owner, project=task.project, direction=task.direction, title=task.title, note=task.note,
        urgency=task.urgency, effort=task.effort, repeat=task.repeat, origin=task, due_date=due,
        sprint=get_sprint(task.owner, due.year, due.month),
    )


def after_status_change(task, old, profile):
    if task.status == Task.DONE and old != Task.DONE:
        spawn_next(task, profile)
    elif old == Task.DONE and task.status != Task.DONE:
        task.spawned.filter(status=Task.TODO).delete()  # отменили закрытие — лишняя копия не нужна


# ───────────── быстрый ввод ─────────────

_TAG = re.compile(r"(?:^|\s)#([^\s#/]+)(?:/([^\s#]+))?")


def parse_quick(owner, raw):
    """«починить вход #летучка/seo» → (название, проект, направление). Метка — начало названия, без регистра."""
    projects = list(Project.objects.filter(owner=owner, is_archived=False))
    title, project, direction = raw, None, None
    for m in _TAG.finditer(raw):
        tok = m.group(1).casefold()
        found = next((p for p in projects if p.name.casefold().startswith(tok)), None)
        if not found:
            continue
        project = found
        if m.group(2):
            dtok = m.group(2).casefold()
            direction = next((d for d in found.directions.all() if d.name.casefold().startswith(dtok)), None)
        title = raw.replace(m.group(0), " ", 1)
        break
    return " ".join(title.split()), project, direction


NEXT_STATUS = {Task.TODO: Task.DOING, Task.DOING: Task.DONE, Task.WAITING: Task.DOING, Task.DONE: Task.TODO, Task.DROPPED: Task.TODO}
STATUS_TOAST = {Task.TODO: "Вернули в план", Task.DOING: "В работе", Task.WAITING: "Ждём", Task.DONE: "Закрыто", Task.DROPPED: "Отменено"}
