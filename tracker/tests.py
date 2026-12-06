from datetime import datetime, timezone as dt_tz

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse

from .models import Direction, Project, Sprint, Task, TrackerProfile
from .services import get_sprint

User = get_user_model()


def make_user(name, enabled=True):
    u = User.objects.create_user(name, f"{name}@x.ru", "pw")
    TrackerProfile.objects.create(user=u, enabled=enabled)
    return u


class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.me, self.other = make_user("me"), make_user("other")
        self.c = Client()
        self.c.force_login(self.me)
        today = TrackerProfile.objects.get(user=self.me).today()
        self.today = today
        self.sprint = get_sprint(self.me, today.year, today.month)

    def task(self, owner=None, **kw):
        kw.setdefault("title", "t")
        kw.setdefault("sprint", self.sprint)
        return Task.objects.create(owner=owner or self.me, **kw)

    def post(self, name, *args, data=None, client=None):
        return (client or self.c).post(reverse(f"tracker:{name}", args=args), data or {})


class AccessTests(Base):
    def test_anonymous_gets_404(self):
        self.assertEqual(Client().get("/tracker/").status_code, 404)

    def test_disabled_user_gets_404(self):
        c = Client(); c.force_login(make_user("nope", enabled=False))
        for url in ("/tracker/", "/tracker/projects/", "/tracker/settings/", "/tracker/api/export/"):
            self.assertEqual(c.get(url).status_code, 404, url)

    def test_enabled_pages_ok(self):
        for url in ("/tracker/", f"/tracker/m/{self.today.year}-{self.today.month:02d}/", "/tracker/projects/",
                    "/tracker/settings/", "/tracker/sheet/task/", "/tracker/sheet/project/", "/tracker/api/export/"):
            self.assertEqual(self.c.get(url).status_code, 200, url)

    def test_bad_month_404(self):
        self.assertEqual(self.c.get("/tracker/m/2026-13/").status_code, 404)
        self.assertEqual(self.c.get("/tracker/m/1800-05/").status_code, 404)

    def test_csrf_enforced(self):
        c = Client(enforce_csrf_checks=True); c.force_login(self.me)
        t = self.task()
        self.assertEqual(c.post(reverse("tracker:task_status", args=[t.pk])).status_code, 403)

    def test_get_not_allowed_on_actions(self):
        t = self.task()
        self.assertEqual(self.c.get(reverse("tracker:task_delete", args=[t.pk])).status_code, 405)

    def test_fragment_header_returns_no_layout(self):
        full = self.c.get("/tracker/").content.decode()
        frag = self.c.get("/tracker/", HTTP_X_FRAGMENT="1").content.decode()
        self.assertIn("<html", full); self.assertNotIn("<html", frag)

    def test_never_cached(self):
        r = self.c.get("/tracker/")
        self.assertIn("no-cache", r["Cache-Control"]); self.assertIn("X-Fragment", r["Vary"])


class IdorTests(Base):
    """Чужие объекты недоступны ни на чтение, ни на запись: всегда 404."""

    def test_foreign_task_everything_404(self):
        theirs = self.task(owner=self.other, sprint=get_sprint(self.other, self.today.year, self.today.month))
        for name in ("task_status", "task_move", "task_delete"):
            self.assertEqual(self.post(name, theirs.pk).status_code, 404, name)
        self.assertEqual(self.c.get(reverse("tracker:task_sheet", args=[theirs.pk])).status_code, 404)
        self.assertEqual(self.post("task_sheet", theirs.pk, data={"title": "hack"}).status_code, 404)
        theirs.refresh_from_db(); self.assertEqual(theirs.title, "t"); self.assertEqual(theirs.status, "todo")

    def test_foreign_project_404(self):
        p = Project.objects.create(owner=self.other, name="secret")
        self.assertEqual(self.c.get(reverse("tracker:project", args=[p.pk])).status_code, 404)
        self.assertEqual(self.c.get(reverse("tracker:project_sheet", args=[p.pk])).status_code, 404)
        self.assertEqual(self.post("project_archive", p.pk).status_code, 404)

    def test_cannot_assign_foreign_project(self):
        p = Project.objects.create(owner=self.other, name="secret")
        r = self.post("task_sheet_new", data={"title": "x", "project": str(p.pk), "urgency": 0,
                                              "plan": f"{self.today.year:04d}-{self.today.month:02d}"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Task.objects.filter(title="x").exists())

    def test_export_only_own(self):
        self.task(title="mine"); self.task(owner=self.other, title="theirs",
                                           sprint=get_sprint(self.other, self.today.year, self.today.month))
        body = self.c.get("/tracker/api/export/").content.decode()
        self.assertIn("mine", body); self.assertNotIn("theirs", body)

    def test_other_users_data_not_on_pages(self):
        self.task(owner=self.other, title="чужое-секретное",
                  sprint=get_sprint(self.other, self.today.year, self.today.month))
        for url in ("/tracker/", f"/tracker/m/{self.today.year}-{self.today.month:02d}/"):
            self.assertNotIn("чужое-секретное", self.c.get(url).content.decode())


class TaskFlowTests(Base):
    def ym(self):
        return f"{self.today.year:04d}-{self.today.month:02d}"

    def test_create_task(self):
        r = self.post("task_sheet_new", data={"title": " Купить хлеб ", "urgency": 1, "plan": self.ym(), "due_date": ""})
        self.assertEqual(r.status_code, 200, r.content)
        t = Task.objects.get(title="Купить хлеб")
        self.assertEqual((t.owner, t.sprint, t.urgency, t.status), (self.me, self.sprint, 1, "todo"))

    def test_create_backlog_task_and_empty_title(self):
        self.assertEqual(self.post("task_sheet_new", data={"title": "b", "urgency": 0, "plan": "backlog"}).status_code, 200)
        self.assertIsNone(Task.objects.get(title="b").sprint)
        self.assertEqual(self.post("task_sheet_new", data={"title": "  ", "urgency": 0, "plan": "backlog"}).status_code, 400)

    def test_invalid_plan_rejected(self):
        r = self.post("task_sheet_new", data={"title": "x", "urgency": 0, "plan": "2026-99"})
        self.assertEqual(r.status_code, 400)

    def test_status_cycle_and_timestamps(self):
        t = self.task()
        self.assertEqual(self.post("task_status", t.pk).json()["status"], "doing")
        t.refresh_from_db(); self.assertIsNotNone(t.started_at)
        j = self.post("task_status", t.pk).json()
        self.assertEqual(j["status"], "done"); self.assertEqual(j["undo"]["data"], {"status": "doing"})
        t.refresh_from_db(); self.assertIsNotNone(t.completed_at)
        self.assertEqual(self.post("task_status", t.pk).json()["status"], "todo")
        t.refresh_from_db(); self.assertIsNone(t.completed_at)

    def test_unknown_status_rejected(self):
        t = self.task()
        self.assertEqual(self.post("task_status", t.pk, data={"status": "hax"}).status_code, 400)

    def test_closing_backlog_task_lands_in_current_month(self):
        t = self.task(sprint=None)
        self.post("task_status", t.pk, data={"status": "done"})
        t.refresh_from_db(); self.assertEqual(t.sprint, self.sprint)

    def test_move_to_next_month_counts_carry(self):
        t = self.task()
        self.assertEqual(self.post("task_move", t.pk, data={"plan": "next"}).status_code, 200)
        t.refresh_from_db()
        self.assertEqual(t.carry_count, 1); self.assertNotEqual(t.sprint, self.sprint)
        self.post("task_move", t.pk, data={"plan": "backlog"})
        t.refresh_from_db(); self.assertIsNone(t.sprint); self.assertEqual(t.carry_count, 1)

    def test_move_bad_plan(self):
        t = self.task()
        self.assertEqual(self.post("task_move", t.pk, data={"plan": "zzz"}).status_code, 400)

    def test_edit_and_delete(self):
        t = self.task()
        r = self.post("task_sheet", t.pk, data={"title": "new", "note": "n", "status": "doing", "urgency": 2,
                                                "plan": self.ym(), "due_date": "2030-01-05"})
        self.assertEqual(r.status_code, 200, r.content)
        t.refresh_from_db(); self.assertEqual((t.title, t.status, t.urgency), ("new", "doing", 2))
        self.post("task_delete", t.pk); self.assertFalse(Task.objects.filter(pk=t.pk).exists())

    def test_pin_limit(self):
        for i in range(3):
            self.task(title=f"p{i}", is_pinned=True)
        t = self.task(title="fourth")
        r = self.post("task_sheet", t.pk, data={"title": "fourth", "status": "todo", "urgency": 0,
                                                "plan": self.ym(), "is_pinned": "on"})
        self.assertEqual(r.status_code, 400)

    def test_xss_is_escaped(self):
        self.task(title="<script>alert(1)</script>", note="<img src=x onerror=1>")
        html = self.c.get(f"/tracker/m/{self.today.year}-{self.today.month:02d}/").content.decode()
        self.assertNotIn("<script>alert(1)</script>", html); self.assertNotIn("<img src=x", html)
        self.assertIn("&lt;script&gt;", html)


class BoardTests(Base):
    def test_counters(self):
        self.task(status="done"); self.task(status="done"); self.task(status="doing"); self.task(status="todo")
        self.task(status="dropped"); self.task(status="todo", carry_count=2)
        ctx = self.c.get(f"/tracker/m/{self.today.year}-{self.today.month:02d}/").context
        c = ctx["c"]
        self.assertEqual((c["closed"], c["doing"], c["todo"], c["total"], c["carried"]), (2, 1, 2, 5, 1))
        self.assertEqual(c["pct"], 40)

    def test_month_query_budget(self):
        for i in range(30):
            self.task(title=str(i), status=["todo", "doing", "done"][i % 3])
        url = f"/tracker/m/{self.today.year}-{self.today.month:02d}/"
        self.c.get(url)  # прогрев (создание профиля/спринта)
        with self.assertNumQueries(5):  # сессия, пользователь, профиль, спринт, задачи; + проекты сайдбара
            self.c.get(url, HTTP_X_FRAGMENT="1")

    def test_sprint_auto_created_and_unique(self):
        self.c.get("/tracker/m/2031-03/"); self.c.get("/tracker/m/2031-03/")
        self.assertEqual(Sprint.objects.filter(owner=self.me, year=2031, month=3).count(), 1)

    def test_views_switch(self):
        self.task()
        base = f"/tracker/m/{self.today.year}-{self.today.month:02d}/"
        self.assertEqual(self.c.get(base + "?v=list").context["view"], "list")
        self.assertEqual(self.c.get(base + "?v=zzz").context["view"], "board")

    def test_today_sections(self):
        self.task(title="pin", is_pinned=True); self.task(title="work", status="doing")
        self.task(title="late", due_date=self.today.replace(year=self.today.year - 1), sprint=None)
        self.task(title="rest")
        titles = {name: [t.title for t in ts] for name, ts in self.c.get("/tracker/").context["sections"]}
        self.assertEqual(titles["Фокус"], ["pin"]); self.assertEqual(titles["В работе"], ["work"])
        self.assertEqual(titles["Срок сегодня и просрочено"], ["late"]); self.assertEqual(titles["На месяц"], ["rest"])


class DayStartTests(Base):
    def test_day_start_shifts_today(self):
        p = TrackerProfile.objects.get(user=self.me)
        night = datetime(2026, 12, 1, 0, 30, tzinfo=dt_tz.utc).replace(tzinfo=dt_tz.utc)  # 03:30 по Москве
        p.day_start_hour = 0; self.assertEqual(p.today(night).isoformat(), "2026-12-01")
        p.day_start_hour = 4; self.assertEqual(p.today(night).isoformat(), "2026-11-30")

    def test_settings_save_and_validation(self):
        self.assertEqual(self.post("settings_save", data={"day_start_hour": 4, "default_view": "list"}).status_code, 200)
        p = TrackerProfile.objects.get(user=self.me); self.assertEqual((p.day_start_hour, p.default_view), (4, "list"))
        self.assertEqual(self.post("settings_save", data={"day_start_hour": 9, "default_view": "list"}).status_code, 400)


class ProjectTests(Base):
    def test_create_edit_archive(self):
        r = self.post("project_sheet_new", data={"name": "Подкаст", "kind": "project", "color": "teal"})
        self.assertEqual(r.status_code, 200, r.content)
        p = Project.objects.get(name="Подкаст")
        self.assertEqual(p.owner, self.me)
        self.assertEqual(self.post("project_sheet_new", data={"name": "подкаст", "kind": "project", "color": "teal"}).status_code, 400)
        self.post("project_archive", p.pk); p.refresh_from_db(); self.assertTrue(p.is_archived)
        self.assertIn("Подкаст", self.c.get("/tracker/projects/").content.decode())

    def test_area_has_no_deadline_and_bad_color(self):
        self.post("project_sheet_new", data={"name": "Жизнь", "kind": "area", "color": "rose", "deadline": "2030-01-01"})
        self.assertIsNone(Project.objects.get(name="Жизнь").deadline)
        self.assertEqual(self.post("project_sheet_new", data={"name": "X", "kind": "area", "color": "#ff0000"}).status_code, 400)

    def test_project_limit(self):
        Project.objects.bulk_create([Project(owner=self.me, name=f"p{i}") for i in range(Project.MAX_PER_USER)])
        self.assertEqual(self.post("project_sheet_new", data={"name": "extra", "kind": "area", "color": "rose"}).status_code, 400)

    def test_project_page_tabs(self):
        p = Project.objects.create(owner=self.me, name="P")
        self.task(project=p, title="now"); self.task(project=p, title="later", sprint=None)
        self.assertIn("now", self.c.get(reverse("tracker:project", args=[p.pk])).content.decode())
        self.assertIn("later", self.c.get(reverse("tracker:project", args=[p.pk]) + "?tab=backlog").content.decode())

    def test_tomonth_from_backlog(self):
        p = Project.objects.create(owner=self.me, name="P")
        t = self.task(project=p, sprint=None)
        self.post("task_move", t.pk, data={"plan": f"{self.today.year:04d}-{self.today.month:02d}"})
        t.refresh_from_db(); self.assertEqual(t.sprint, self.sprint)

    def test_deleting_project_keeps_tasks(self):
        p = Project.objects.create(owner=self.me, name="P"); t = self.task(project=p)
        p.delete(); t.refresh_from_db(); self.assertIsNone(t.project)


class RateLimitTests(Base):
    def test_rate_limit(self):
        t = self.task()
        codes = [self.post("task_status", t.pk, data={"status": "todo"}).status_code for _ in range(63)]
        self.assertEqual(codes.count(429), 3); self.assertEqual(codes[0], 200)


class AutoEnableTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_superuser_enabled_without_flag(self):
        su = User.objects.create_superuser("boss", "boss@x.ru", "pw")
        c = Client(); c.force_login(su)
        self.assertEqual(c.get("/tracker/").status_code, 200)

    def test_allowed_email_enabled(self):
        from django.test import override_settings
        u = User.objects.create_user("ann", "Ann@Example.ru", "pw")
        c = Client(); c.force_login(u)
        with override_settings(TRACKER_ALLOWED_EMAILS=["ann@example.ru"]):
            self.assertEqual(c.get("/tracker/").status_code, 200)

    def test_random_user_still_404(self):
        u = User.objects.create_user("rnd", "rnd@x.ru", "pw")
        c = Client(); c.force_login(u)
        self.assertEqual(c.get("/tracker/").status_code, 404)


class CacheBackendTests(Base):
    """Регрессия: кэш, у которого incr возвращает None, не должен ронять POST (падало на создании проекта/задачи)."""

    def test_incr_returning_none_does_not_crash(self):
        from unittest import mock
        real = cache.incr

        def none_incr(key, *a, **kw):
            real(key, *a, **kw)
            return None

        with mock.patch("tracker.access.cache.incr", side_effect=none_incr):
            for i in range(3):
                r = self.post("project_sheet_new", data={"name": f"NC{i}", "kind": "project", "color": "teal"})
                self.assertEqual(r.status_code, 200, r.content)

    def test_cache_failure_fails_open(self):
        from unittest import mock
        with mock.patch("tracker.access.cache.add", side_effect=RuntimeError("down")):
            self.assertEqual(self.post("task_sheet_new", data={"title": "x", "urgency": 0, "plan": "backlog"}).status_code, 200)


class YearArchiveTests(Base):
    def ym(self):
        return f"{self.today.year:04d}-{self.today.month:02d}"

    def test_new_pages_ok(self):
        for url in (f"/tracker/y/{self.today.year}/", "/tracker/archive/"):
            self.assertEqual(self.c.get(url).status_code, 200, url)
        self.assertEqual(self.c.get("/tracker/y/1800/").status_code, 404)

    def test_year_counts(self):
        self.task(status="done"); self.task(status="todo")
        months = self.c.get(f"/tracker/y/{self.today.year}/").context["months"]
        cur = months[self.today.month - 1]
        self.assertEqual((cur["closed"], cur["total"], cur["now"]), (1, 2, True))

    def test_effort_saved_and_default(self):
        self.post("task_sheet_new", data={"title": "e", "urgency": 0, "effort": 3, "plan": self.ym()})
        self.assertEqual(Task.objects.get(title="e").effort, 3)
        self.post("task_sheet_new", data={"title": "e0", "urgency": 0, "plan": self.ym()})
        self.assertEqual(Task.objects.get(title="e0").effort, 0)
        self.assertEqual(self.post("task_sheet_new", data={"title": "bad", "urgency": 0, "effort": 9, "plan": self.ym()}).status_code, 400)

    def test_next_month_column(self):
        t = self.task(title="later")
        self.post("task_move", t.pk, data={"plan": "next"})
        ctx = self.c.get(f"/tracker/m/{self.today.year}-{self.today.month:02d}/").context
        self.assertEqual([x.title for x in ctx["board"]["next"]], ["later"])
        self.assertEqual(ctx["c"]["total"], 0)

    def test_close_month_carries_and_archives(self):
        from datetime import timedelta
        from django.utils import timezone
        done = self.task(title="d", status="done", effort=2, started_at=timezone.now() - timedelta(days=2),
                         completed_at=timezone.now())
        open_ = self.task(title="o", status="doing")
        url = reverse("tracker:close_sheet", args=[self.today.year, self.today.month])
        self.assertEqual(self.c.get(url).status_code, 200)
        r = self.c.post(url, {"retro": "норм"})
        self.assertEqual(r.status_code, 200, r.content)
        self.sprint.refresh_from_db(); open_.refresh_from_db(); done.refresh_from_db()
        self.assertIsNotNone(self.sprint.closed_at)
        self.assertEqual((self.sprint.stats["total"], self.sprint.stats["closed"], self.sprint.stats["carried"]), (2, 1, 1))
        self.assertEqual(open_.carry_count, 1); self.assertNotEqual(open_.sprint, self.sprint)
        self.assertEqual(done.sprint, self.sprint)
        html = self.c.get("/tracker/archive/").content.decode()
        self.assertIn("норм", html); self.assertIn("2 д", html)
        # второй раз закрыть нельзя
        self.assertEqual(self.c.post(url, {"retro": "x"}).status_code, 400)
        self.post("sprint_reopen", self.today.year, self.today.month)
        self.sprint.refresh_from_db(); self.assertIsNone(self.sprint.closed_at)

    def test_cannot_close_future_month(self):
        self.assertEqual(self.c.get("/tracker/sheet/close/2099-01/").status_code, 404)

    def test_close_is_private(self):
        theirs = get_sprint(self.other, 2020, 1)
        Task.objects.create(owner=self.other, sprint=theirs, title="x", status="todo")
        self.c.post("/tracker/sheet/close/2020-01/", {"retro": ""})
        self.assertEqual(Task.objects.get(title="x").sprint, theirs)

    def test_effort_analytics_rows(self):
        from datetime import timedelta
        from django.utils import timezone
        now = timezone.now()
        self.task(status="done", effort=1, started_at=now - timedelta(hours=3), completed_at=now)
        rows = self.c.get("/tracker/archive/").context["effort_rows"]
        self.assertEqual((rows[0]["label"], rows[0]["n"], rows[0]["avg"]), ("Лёгкая", 1, "3 ч"))


class QuickBacklogTests(Base):
    def test_quick_add_to_backlog(self):
        r = self.post("quick_add", data={"title": "  идея про лендинг "})
        self.assertEqual(r.status_code, 200, r.content)
        t = Task.objects.get(title="идея про лендинг")
        self.assertEqual((t.owner, t.sprint, t.project, t.status), (self.me, None, None, "todo"))
        self.assertIn("идея про лендинг", self.c.get("/tracker/backlog/").content.decode())
        # undo
        self.c.post(r.json()["undo"]["url"])
        self.assertFalse(Task.objects.filter(pk=t.pk).exists())

    def test_quick_tags_project_and_direction(self):
        p = Project.objects.create(owner=self.me, name="Летучка 2.0")
        d = Direction.objects.create(owner=self.me, project=p, name="SEO")
        self.post("quick_add", data={"title": "починить вход #лет/se"})
        t = Task.objects.get(title="починить вход")
        self.assertEqual((t.project, t.direction), (p, d))
        self.post("quick_add", data={"title": "левый #неттакого тег"})
        self.assertTrue(Task.objects.filter(title="левый #неттакого тег", project=None).exists())

    def test_quick_validation_and_isolation(self):
        self.assertEqual(self.post("quick_add", data={"title": "   "}).status_code, 400)
        self.assertEqual(self.post("quick_add", data={"title": "x" * 141}).status_code, 400)
        theirs = Project.objects.create(owner=self.other, name="чужой")
        self.post("quick_add", data={"title": "a", "project": str(theirs.pk)})
        self.assertIsNone(Task.objects.get(title="a").project)
        self.post("quick_add", data={"title": "b #чужо"})
        self.assertIsNone(Task.objects.get(title="b #чужо").project)
        self.assertEqual(self.post("quick_add", data={"title": "c", "project": "не-uuid"}).status_code, 200)

    def test_backlog_page_get_only_own(self):
        Task.objects.create(owner=self.other, title="чужая-идея")
        self.assertNotIn("чужая-идея", self.c.get("/tracker/backlog/").content.decode())


class DirectionTests(Base):
    def setUp(self):
        super().setUp()
        self.p = Project.objects.create(owner=self.me, name="Летучка")

    def test_create_rename_delete(self):
        r = self.post("direction_sheet_new", data={"project": str(self.p.pk), "name": "SEO"})
        self.assertEqual(r.status_code, 200, r.content)
        d = Direction.objects.get(name="SEO")
        self.assertEqual(self.post("direction_sheet_new", data={"project": str(self.p.pk), "name": "seo"}).status_code, 400)
        self.assertEqual(self.post("direction_sheet", d.pk, data={"name": "Статьи"}).status_code, 200)
        t = self.task(project=self.p, direction=d)
        self.post("direction_delete", d.pk)
        t.refresh_from_db(); self.assertIsNone(t.direction); self.assertEqual(t.project, self.p)

    def test_foreign_project_and_direction_404(self):
        theirs = Project.objects.create(owner=self.other, name="их")
        d = Direction.objects.create(owner=self.other, project=theirs, name="x")
        self.assertEqual(self.post("direction_sheet_new", data={"project": str(theirs.pk), "name": "n"}).status_code, 404)
        self.assertEqual(self.post("direction_delete", d.pk).status_code, 404)
        self.assertEqual(self.c.get(reverse("tracker:direction_sheet", args=[d.pk])).status_code, 404)

    def test_task_direction_must_match_project(self):
        d = Direction.objects.create(owner=self.me, project=self.p, name="SEO")
        other = Project.objects.create(owner=self.me, name="Другой")
        ym = f"{self.today.year:04d}-{self.today.month:02d}"
        bad = self.post("task_sheet_new", data={"title": "t", "urgency": 0, "plan": ym, "project": str(other.pk), "direction": str(d.pk)})
        self.assertEqual(bad.status_code, 400)
        ok = self.post("task_sheet_new", data={"title": "t2", "urgency": 0, "plan": ym, "project": str(self.p.pk), "direction": str(d.pk)})
        self.assertEqual(ok.status_code, 200, ok.content)

    def test_project_page_filter(self):
        d = Direction.objects.create(owner=self.me, project=self.p, name="SEO")
        self.task(project=self.p, direction=d, title="сео-задача"); self.task(project=self.p, title="прочее")
        html = self.c.get(reverse("tracker:project", args=[self.p.pk]) + f"?d={d.pk}").content.decode()
        self.assertIn("сео-задача", html); self.assertNotIn("прочее", html)
        self.assertEqual(self.c.get(reverse("tracker:project", args=[self.p.pk]) + "?d=junk").status_code, 200)


class WaitingWipTests(Base):
    def test_waiting_not_in_doing_and_reminder_on_today(self):
        from datetime import timedelta
        self.task(title="w", status="waiting", waiting_for="App Store", remind_on=self.today - timedelta(days=1))
        self.task(title="d", status="doing")
        ctx = self.c.get(f"/tracker/m/{self.today.year}-{self.today.month:02d}/").context
        self.assertEqual((ctx["c"]["doing"], ctx["c"]["waiting"], ctx["c"]["total"]), (1, 1, 2))
        sections = {n: [t.title for t in ts] for n, ts in self.c.get("/tracker/").context["sections"]}
        self.assertEqual(sections["Пора проверить ответ"], ["w"]); self.assertEqual(sections["Жду"], [])

    def test_waiting_via_form_and_click_resumes(self):
        t = self.task()
        ym = f"{self.today.year:04d}-{self.today.month:02d}"
        r = self.post("task_sheet", t.pk, data={"title": "t", "status": "waiting", "urgency": 0, "plan": ym, "waiting_for": "оплата"})
        self.assertEqual(r.status_code, 200, r.content)
        t.refresh_from_db(); self.assertEqual((t.status, t.waiting_for), ("waiting", "оплата"))
        self.assertEqual(self.post("task_status", t.pk).json()["status"], "doing")

    def test_wip_warning(self):
        for i in range(4):
            self.task(title=f"d{i}", status="doing")
        t = self.task(title="fifth")
        j = self.post("task_status", t.pk).json()
        self.assertTrue(j["warn"]); self.assertIn("5", j["msg"])
        p = TrackerProfile.objects.get(user=self.me); p.wip_limit = 0; p.save()
        t2 = self.task(title="sixth")
        self.assertFalse(self.post("task_status", t2.pk).json()["warn"])

    def test_wip_setting_saved_and_optional(self):
        self.post("settings_save", data={"day_start_hour": 0, "default_view": "board", "wip_limit": 6})
        self.assertEqual(TrackerProfile.objects.get(user=self.me).wip_limit, 6)
        self.post("settings_save", data={"day_start_hour": 0, "default_view": "board"})
        self.assertEqual(TrackerProfile.objects.get(user=self.me).wip_limit, 6)

    def test_waiting_carried_on_close_month(self):
        w = self.task(status="waiting")
        self.c.post(reverse("tracker:close_sheet", args=[self.today.year, self.today.month]), {"retro": ""})
        w.refresh_from_db(); self.assertNotEqual(w.sprint, self.sprint)


class RecurringTests(Base):
    def test_weekly_spawns_once_and_undo_removes(self):
        from datetime import timedelta
        t = self.task(title="Проверить аналитику", repeat="weekly", status="doing")
        self.post("task_status", t.pk)  # → done
        nxt = Task.objects.get(origin=t)
        self.assertEqual((nxt.status, nxt.due_date, nxt.repeat), ("todo", self.today + timedelta(days=7), "weekly"))
        self.post("task_status", t.pk, data={"status": "doing"})  # отмена закрытия
        self.assertFalse(Task.objects.filter(origin=t).exists())
        self.post("task_status", t.pk, data={"status": "done"}); self.post("task_status", t.pk, data={"status": "done"})
        self.assertEqual(Task.objects.filter(origin=t).count(), 1)

    def test_no_repeat_no_spawn_and_monthly_clamp(self):
        from datetime import date
        from .services import next_due
        t = self.task(status="doing"); self.post("task_status", t.pk)
        self.assertEqual(Task.objects.count(), 1)
        self.assertEqual(next_due("monthly", date(2027, 1, 31)), date(2027, 2, 28))
        self.assertEqual(next_due("biweekly", date(2026, 12, 30)), date(2027, 1, 13))

    def test_repeat_via_sheet_close(self):
        ym = f"{self.today.year:04d}-{self.today.month:02d}"
        self.post("task_sheet_new", data={"title": "Разбор логов", "urgency": 0, "plan": ym, "repeat": "monthly"})
        t = Task.objects.get(title="Разбор логов"); self.assertEqual(t.repeat, "monthly")
        self.post("task_sheet", t.pk, data={"title": "Разбор логов", "status": "done", "urgency": 0, "plan": ym, "repeat": "monthly"})
        self.assertEqual(Task.objects.filter(origin=t).count(), 1)
