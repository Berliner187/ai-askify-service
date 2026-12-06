"""
JSON-эндпоинты «Ситуационного центра» (templates/admin.html).

Модуль только читает данные и переиспользует хелперы из views.py.
Все изменения состояния (статусы платежей, подписки, тесты, API-ключи)
идут через уже существующие ручки:
    api_admin_set_payment_status, api_admin_grant_premium, api_admin_add_tests,
    api_key_save, api_key_toggle, api_key_test, api_key_delete, api_key_cleanup.

Новое: admin_dashboard_insights_api — аналитика поверх тех же таблиц, без миграций
(аномалии, прогноз месяца, качество платежей, юнит-экономика, активация, ретеншн,
heatmap активности, горячие бесплатные, трафик и боты, лента событий, сигналы).
"""
from __future__ import annotations

import calendar
import json
import math
import re
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import wraps
import urllib.request

from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Avg, Count, DecimalField, ExpressionWrapper, F, Max, Min, Q, Sum
from django.db.models.functions import ExtractHour, ExtractWeekDay, Length, TruncDate
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from .models import (
    APIKey,
    APIKeyUsage,
    AuthUser,
    Payment,
    Subscription,
    Survey,
    TestAttempt,
    TokensUsed,
    TrafficLog,
)
from .views import (
    AI_KEY_PURPOSES,
    AI_PROVIDER_PRESETS,
    MOSCOW_TZ,
    PULSE_PLAN_ORDER,
    _ensure_system_key,
    _key_price_per_1m,
    _mask_key,
    _pulse_model_label,
    _pulse_plan_label,
)

RANGE_DAYS = {"7D": 7, "30D": 30, "90D": 90, "1Y": 365}
MAX_SPAN_DAYS = 3 * 366
DEFAULT_ALL_SPAN_DAYS = 365
PAGE_SIZE = 25
HEALTHY_SUCCESS_RATE = 90.0
MIN_CALLS_FOR_HEALTH = 5
STALE_KEY_DAYS = 30
ONLINE_WINDOW_MIN = 5
PENDING_ALERT_HOURS = 1
MONTHS_RU = ("янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")
PAYMENT_STATUSES = ("pending", "completed", "failed")
CRITICAL_PURPOSES = ("SURVEY",)
ERROR_RATE_ALERT = 20.0
FREE_PLAN_NAMES = ("free_plan", "Стартовый")


# --------------------------------------------------------------------------- #
#  Инфраструктура
# --------------------------------------------------------------------------- #

def superuser_json(view):
    """403 JSON вместо редиректа + московская таймзона для __date-лукапов."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if not (user.is_authenticated and user.is_superuser):
            return JsonResponse({"ok": False, "error": "Доступ только для суперпользователя"}, status=403)
        with timezone.override(MOSCOW_TZ):
            return view(request, *args, **kwargs)

    return wrapper


def _bucket_start(day: date, bucket: str) -> date:
    if bucket == "week":
        return day - timedelta(days=day.weekday())
    if bucket == "month":
        return day.replace(day=1)
    return day


def _next_bucket(day: date, bucket: str) -> date:
    if bucket == "week":
        return day + timedelta(days=7)
    if bucket == "month":
        return (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return day + timedelta(days=1)


def _bucket_label(day: date, bucket: str) -> str:
    if bucket == "month":
        return f"{MONTHS_RU[day.month - 1]} {day.strftime('%y')}"
    return day.strftime("%d.%m")


class Period:
    """Выбранный период, равный ему предыдущий период и бакеты для графиков."""

    def __init__(self, key: str, start: date, end: date):
        self.key = key
        self.start = start
        self.end = end
        self.days = (end - start).days + 1
        self.prev_end = start - timedelta(days=1)
        self.prev_start = self.prev_end - timedelta(days=self.days - 1)
        if self.days <= 92:
            self.bucket = "day"
        elif self.days <= 400:
            self.bucket = "week"
        else:
            self.bucket = "month"

        self.keys: list[date] = []
        cursor = _bucket_start(start, self.bucket)
        while cursor <= end:
            self.keys.append(cursor)
            cursor = _next_bucket(cursor, self.bucket)
        self._index = {k: i for i, k in enumerate(self.keys)}

    @property
    def range(self):
        return (self.start, self.end)

    @property
    def prev_range(self):
        return (self.prev_start, self.prev_end)

    def slot(self, day):
        if day is None:
            return None
        if isinstance(day, datetime):
            day = day.date()
        return self._index.get(_bucket_start(day, self.bucket))

    def zeros(self):
        return [0.0] * len(self.keys)

    def as_dict(self):
        return {
            "key": self.key,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "prev_start": self.prev_start.isoformat(),
            "prev_end": self.prev_end.isoformat(),
            "days": self.days,
            "bucket": self.bucket,
            "labels": [_bucket_label(k, self.bucket) for k in self.keys],
        }


def _first_activity_date(today: date) -> date:
    candidates = []
    for value in (
        Payment.objects.aggregate(v=Min("created_at"))["v"],
        Survey.objects.aggregate(v=Min("created_at"))["v"],
        AuthUser.objects.aggregate(v=Min("date_joined"))["v"],
    ):
        if value:
            candidates.append(timezone.localtime(value, MOSCOW_TZ).date())
    if not candidates:
        return today - timedelta(days=DEFAULT_ALL_SPAN_DAYS - 1)
    return max(min(candidates), today - timedelta(days=MAX_SPAN_DAYS - 1))


def _parse_period(request, today: date) -> Period:
    key = (request.GET.get("range") or "30D").upper()

    if key == "CUSTOM":
        try:
            start = date.fromisoformat(request.GET.get("start_date") or "")
            end = date.fromisoformat(request.GET.get("end_date") or "")
        except ValueError:
            key = "30D"
        else:
            if start > end:
                start, end = end, start
            end = min(end, today)
            start = min(start, end)
            if (end - start).days + 1 > MAX_SPAN_DAYS:
                start = end - timedelta(days=MAX_SPAN_DAYS - 1)
            return Period("CUSTOM", start, end)

    if key == "ALL":
        return Period("ALL", _first_activity_date(today), today)

    if key not in RANGE_DAYS:
        key = "30D"
    return Period(key, today - timedelta(days=RANGE_DAYS[key] - 1), today)


def _by_day(qs, field: str, *extra: str, **aggregates):
    """Группировка по московскому дню. order_by() снимает Meta.ordering, иначе GROUP BY ломается."""
    if not aggregates:
        aggregates = {"v": Count("pk")}
    return list(
        qs.order_by()
        .annotate(_day=TruncDate(field, tzinfo=MOSCOW_TZ))
        .values("_day", *extra)
        .annotate(**aggregates)
    )


def _fold(period: Period, rows, value_key: str = "v", scale: float = 1.0):
    out = period.zeros()
    for row in rows:
        idx = period.slot(row["_day"])
        if idx is not None:
            out[idx] += float(row[value_key] or 0) * scale
    return out


def _round_list(values, digits=2):
    return [round(v, digits) for v in values]


def _metric(current, previous, digits: int = 0):
    current = round(float(current or 0), digits)
    previous = round(float(previous or 0), digits)
    delta = round((current - previous) / previous * 100.0, 1) if previous else None
    return {"value": current, "prev": previous, "delta": delta}


def _rate(ok, total):
    return round(ok / total * 100.0, 1) if total else None


def _rub(kopecks) -> float:
    return round(float(kopecks or 0) / 100.0, 2)


def _local_str(dt, fmt="%d.%m.%Y %H:%M"):
    return timezone.localtime(dt, MOSCOW_TZ).strftime(fmt) if dt else None


def _real_users():
    # Настоящие регистрации: без гостевых аккаунтов (guest_…) и служебных длинных username.
    return (
        AuthUser.objects.annotate(_ulen=Length("username"))
        .filter(_ulen__lt=40)
        .exclude(username__startswith="guest_")
    )


def _purpose_items():
    """AI_KEY_PURPOSES в едином виде [(code, label)] + назначения, встречающиеся в БД."""
    raw = AI_KEY_PURPOSES
    items: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        items = [(str(k), str(v)) for k, v in raw.items()]
    else:
        for entry in raw or []:
            if isinstance(entry, (list, tuple)) and entry:
                code = str(entry[0])
                label = str(entry[1]) if len(entry) > 1 else code
            elif isinstance(entry, dict):
                code = str(entry.get("value") or entry.get("code") or entry.get("key") or entry.get("id") or "")
                label = str(entry.get("label") or entry.get("name") or code)
            else:
                code = label = str(entry)
            if code:
                items.append((code, label))
    known = {code for code, _ in items}
    for code in APIKey.objects.order_by().values_list("purpose", flat=True).distinct():
        if code and code not in known:
            items.append((code, code))
            known.add(code)
    return items


def _key_prices(keys):
    return {
        k.id: float(_key_price_per_1m(k.model_name, k.provider, k.cost_per_1m_tokens) or 0)
        for k in keys
    }


def _cost(tokens, price_per_1m) -> float:
    return (float(tokens or 0) / 1_000_000.0) * float(price_per_1m or 0)


def _ai_cost_between(day_range, prices) -> float:
    rows = (
        APIKeyUsage.objects.filter(timestamp__date__range=day_range)
        .order_by()
        .values("api_key_id")
        .annotate(t=Sum("tokens_used"))
    )
    return round(sum(_cost(r["t"], prices.get(r["api_key_id"], 0)) for r in rows), 4)


# --------------------------------------------------------------------------- #
#  Обзор: деньги, аудитория, продукт, здоровье, алерты
# --------------------------------------------------------------------------- #

def _generation_split(period: Period, surveys_qs) -> dict:
    """Генерации за период по автору: платные / бесплатные зарегистрированные / гости."""
    ids = surveys_qs.order_by().values("id_staff")
    paid = set(
        Payment.objects.filter(status="completed", staff_id__in=ids)
        .order_by().values_list("staff_id", flat=True).distinct()
    )
    registered = set(
        _real_users().filter(id_staff__in=ids).exclude(username__startswith="guest_")
        .values_list("id_staff", flat=True)
    )
    n = len(period.keys)
    out = {"paid": [0] * n, "free": [0] * n, "guests": [0] * n}
    for staff_id, created in surveys_qs.order_by().values_list("id_staff", "created_at").iterator(chunk_size=2000):
        i = period.slot(timezone.localtime(created, MOSCOW_TZ).date())
        if i is None:
            continue
        key = "paid" if staff_id in paid else "free" if staff_id in registered else "guests"
        out[key][i] += 1
    return {**out, "totals": {k: sum(v) for k, v in out.items()}}


@require_GET
@superuser_json
def admin_dashboard_overview_api(request):
    now = timezone.now()
    today = timezone.localdate()
    period = _parse_period(request, today)
    rng, prev = period.range, period.prev_range
    n = len(period.keys)

    # ---------- Выручка ----------
    paid = Payment.objects.filter(status="completed")
    paid_cur = paid.filter(created_at__date__range=rng)
    paid_prev = paid.filter(created_at__date__range=prev)

    rev_cur = _rub(paid_cur.aggregate(s=Sum("amount"))["s"])
    rev_prev = _rub(paid_prev.aggregate(s=Sum("amount"))["s"])
    rev_today = _rub(paid.filter(created_at__date=today).aggregate(s=Sum("amount"))["s"])
    pay_cnt_cur = paid_cur.count()
    pay_cnt_prev = paid_prev.count()
    payers_cur = paid_cur.order_by().values("staff_id").distinct().count()
    payers_prev = paid_prev.order_by().values("staff_id").distinct().count()

    plans = {
        label: {"label": label, "revenue": [0.0] * n, "count": [0.0] * n, "total": 0.0, "payments": 0}
        for label in PULSE_PLAN_ORDER
    }
    for row in _by_day(paid_cur, "created_at", "subscription__plan_name", s=Sum("amount"), c=Count("pk")):
        label = _pulse_plan_label(row["subscription__plan_name"])
        bucket = plans.setdefault(
            label, {"label": label, "revenue": [0.0] * n, "count": [0.0] * n, "total": 0.0, "payments": 0}
        )
        idx = period.slot(row["_day"])
        amount = _rub(row["s"])
        bucket["total"] += amount
        bucket["payments"] += row["c"]
        if idx is not None:
            bucket["revenue"][idx] += amount
            bucket["count"][idx] += row["c"]
    revenue_total_series = period.zeros()
    for p in plans.values():
        p["revenue"] = _round_list(p["revenue"])
        p["count"] = [int(v) for v in p["count"]]
        p["total"] = round(p["total"], 2)
        for i, v in enumerate(p["revenue"]):
            revenue_total_series[i] += v

    status_rows = (
        Payment.objects.filter(created_at__date__range=rng)
        .order_by()
        .values("status")
        .annotate(c=Count("pk"), s=Sum("amount"))
    )
    payment_status = {s: {"count": 0, "amount": 0.0} for s in PAYMENT_STATUSES}
    for row in status_rows:
        payment_status.setdefault(row["status"], {"count": 0, "amount": 0.0})
        payment_status[row["status"]] = {"count": row["c"], "amount": _rub(row["s"])}

    # ---------- Подписки ----------
    subs_active = Subscription.objects.filter(status="active", end_date__gt=now).count()
    subs_new_cur = Subscription.objects.filter(start_date__date__range=rng).count()
    subs_new_prev = Subscription.objects.filter(start_date__date__range=prev).count()
    subs_expiring_7d = (
        Subscription.objects.filter(status="active", end_date__gt=now, end_date__lte=now + timedelta(days=7))
        .exclude(plan_name__in=FREE_PLAN_NAMES)
        .count()
    )
    subs_series = _fold(period, _by_day(Subscription.objects.filter(start_date__date__range=rng), "start_date"))

    # ---------- Аудитория ----------
    users = _real_users()
    users_new_cur = users.filter(date_joined__date__range=rng).count()
    users_new_prev = users.filter(date_joined__date__range=prev).count()
    users_total = users.count()
    reg_series = _fold(period, _by_day(users.filter(date_joined__date__range=rng), "date_joined"))
    dau = users.filter(last_login__date=today).count()
    wau = users.filter(last_login__date__gte=today - timedelta(days=6)).count()
    mau = users.filter(last_login__date__gte=today - timedelta(days=29)).count()

    # ---------- Продукт ----------
    surveys_cur_qs = Survey.objects.filter(created_at__date__range=rng)
    gen_cur = surveys_cur_qs.count()
    gen_prev = Survey.objects.filter(created_at__date__range=prev).count()
    gen_total = Survey.objects.count()
    gen_series = _fold(period, _by_day(surveys_cur_qs, "created_at"))

    attempts_cur_qs = TestAttempt.objects.filter(created_at__date__range=rng)
    att_cur = attempts_cur_qs.count()
    att_prev = TestAttempt.objects.filter(created_at__date__range=prev).count()
    att_series = _fold(period, _by_day(attempts_cur_qs, "created_at"))
    score_expr = Avg(F("score") * 100.0 / F("total_questions"))
    score_cur = attempts_cur_qs.filter(total_questions__gt=0).aggregate(a=score_expr)["a"] or 0
    score_prev = (
        TestAttempt.objects.filter(created_at__date__range=prev, total_questions__gt=0).aggregate(a=score_expr)["a"]
        or 0
    )

    buckets = [0] * 10
    for score, total in attempts_cur_qs.filter(total_questions__gt=0).values_list("score", "total_questions").iterator(
        chunk_size=2000
    ):
        idx = min(int(score * 10 // total), 9) if total else 0
        buckets[max(idx, 0)] += 1

    reg_ids = users.filter(date_joined__date__range=rng).values("id_staff")
    funnel = [
        {"label": "Зарегистрировались", "value": users_new_cur},
        {
            "label": "Создали тест",
            "value": Survey.objects.filter(id_staff__in=reg_ids).order_by().values("id_staff").distinct().count(),
        },
        {
            "label": "Получили прохождение",
            "value": TestAttempt.objects.filter(survey__id_staff__in=reg_ids)
            .order_by()
            .values("survey__id_staff")
            .distinct()
            .count(),
        },
        {
            "label": "Оплатили",
            "value": Payment.objects.filter(status="completed", staff_id__in=reg_ids)
            .order_by()
            .values("staff_id")
            .distinct()
            .count(),
        },
    ]

    # ---------- Токены и деньги на AI ----------
    def _tokens(day_range):
        agg = TokensUsed.objects.filter(created_at__date__range=day_range).aggregate(
            s=Sum("tokens_survey_used"), f=Sum("tokens_feedback_used")
        )
        return int(agg["s"] or 0), int(agg["f"] or 0)

    tok_s_cur, tok_f_cur = _tokens(rng)
    tok_s_prev, tok_f_prev = _tokens(prev)

    keys = list(APIKey.objects.all())
    prices = _key_prices(keys)
    ai_cost_cur = _ai_cost_between(rng, prices)
    ai_cost_prev = _ai_cost_between(prev, prices)
    ai_cost_series = period.zeros()
    for row in _by_day(
        APIKeyUsage.objects.filter(timestamp__date__range=rng), "timestamp", "api_key_id", t=Sum("tokens_used")
    ):
        idx = period.slot(row["_day"])
        if idx is not None:
            ai_cost_series[idx] += _cost(row["t"], prices.get(row["api_key_id"], 0))
    ai_calls_cur = APIKeyUsage.objects.filter(timestamp__date__range=rng).count()

    # ---------- Здоровье системы ----------
    def _usage_day(day):
        return APIKeyUsage.objects.filter(timestamp__date=day).aggregate(
            calls=Count("pk"), ok=Count("pk", filter=Q(success=True)), ms=Avg("response_time_ms")
        )

    u_today = _usage_day(today)
    u_yday = _usage_day(today - timedelta(days=1))
    u_hour = APIKeyUsage.objects.filter(timestamp__gte=now - timedelta(hours=1)).aggregate(
        calls=Count("pk"), errors=Count("pk", filter=Q(success=False))
    )
    online_now = (
        TrafficLog.objects.filter(created_at__gte=now - timedelta(minutes=ONLINE_WINDOW_MIN), is_bot=False)
        .order_by()
        .values("ip")
        .distinct()
        .count()
    )
    visitors_today = (
        TrafficLog.objects.filter(created_at__date=today, is_bot=False).order_by().values("ip").distinct().count()
    )

    # ---------- Алерты: только то, что ломает сервис или деньги ----------
    alerts = []
    purposes = _purpose_items()
    purpose_labels = dict(purposes)
    active_purposes = set(
        APIKey.objects.filter(is_active=True).order_by().values_list("purpose", flat=True).distinct()
    )
    for code in CRITICAL_PURPOSES:
        if code not in active_purposes:
            alerts.append({
                "level": "critical",
                "target": "ai",
                "text": f"Нет активного ключа для «{purpose_labels.get(code, code)}»: генерация тестов не работает.",
            })
    if u_hour["calls"] >= MIN_CALLS_FOR_HEALTH:
        err_rate = u_hour["errors"] / u_hour["calls"] * 100.0
        if err_rate >= ERROR_RATE_ALERT:
            alerts.append({
                "level": "critical",
                "target": "ai",
                "text": f"За последний час {u_hour['errors']} из {u_hour['calls']} запросов к AI завершились ошибкой ({err_rate:.0f}%).",
            })
    key_names = {k.id: k.name for k in keys}
    for row in (
        APIKeyUsage.objects.filter(timestamp__date=today, api_key__is_active=True)
        .order_by()
        .values("api_key_id")
        .annotate(calls=Count("pk"), ok=Count("pk", filter=Q(success=True)))
    ):
        rate = _rate(row["ok"], row["calls"])
        if row["calls"] >= MIN_CALLS_FOR_HEALTH and rate is not None and rate < HEALTHY_SUCCESS_RATE:
            alerts.append({
                "level": "warning",
                "target": "ai",
                "text": f"Активный ключ «{key_names.get(row['api_key_id'], row['api_key_id'])}»: успешных запросов сегодня {rate}%.",
            })
    stuck = Payment.objects.filter(
        status="pending",
        created_at__lte=now - timedelta(hours=PENDING_ALERT_HOURS),
        created_at__gte=now - timedelta(days=7),
    ).count()
    if stuck:
        alerts.append({
            "level": "warning",
            "target": "payments",
            "text": f"Платежей в ожидании дольше часа за неделю: {stuck}. Проверьте и смените статус вручную.",
        })

    # ---------- Истекающие подписки ----------
    churn_qs = (
        Subscription.objects.filter(
            status="active",
            end_date__gte=now - timedelta(days=3),
            end_date__lte=now + timedelta(days=7),
        )
        .exclude(plan_name__in=FREE_PLAN_NAMES)
        .order_by("end_date")[:12]
    )
    churn_subs = list(churn_qs)
    churn_users = {u.id_staff: u for u in AuthUser.objects.filter(id_staff__in=[s.staff_id for s in churn_subs])}
    churn = []
    for sub in churn_subs:
        user = churn_users.get(sub.staff_id)
        end_local = timezone.localtime(sub.end_date, MOSCOW_TZ)
        churn.append({
            "staff_id": str(sub.staff_id),
            "username": user.username if user and len(user.username) < 40 else "Гость",
            "email": (user.email if user else None) or "",
            "test_balance": user.test_balance if user else 0,
            "plan": sub.get_human_plan(),
            "sub_status": "active" if sub.end_date > now else "expired",
            "end_date": end_local.strftime("%d.%m.%Y"),
            "days_left": (end_local.date() - today).days,
        })

    # ---------- Лента генераций ----------
    feed_surveys = list(Survey.objects.order_by("-created_at").annotate(attempts_n=Count("attempts"))[:12])
    feed_authors = {
        u.id_staff: u.username for u in AuthUser.objects.filter(id_staff__in=[s.id_staff for s in feed_surveys])
    }
    feed = [
        {
            "title": s.title,
            "survey_id": str(s.survey_id),
            "author": (feed_authors.get(s.id_staff) or "—") if len(feed_authors.get(s.id_staff) or "") < 40 else "Гость",
            "time": _local_str(s.created_at, "%d.%m %H:%M"),
            "questions": s.questions_count or 0,
            "model": _pulse_model_label(s.model_name),
            "views": s.view_count,
            "attempts": s.attempts_n,
        }
        for s in feed_surveys
    ]

    arpu_cur = rev_cur / payers_cur if payers_cur else 0
    arpu_prev = rev_prev / payers_prev if payers_prev else 0

    return JsonResponse({
        "ok": True,
        "generated_at": _local_str(now, "%H:%M:%S"),
        "period": period.as_dict(),
        "weather": get_cached_weather(),
        "kpi": {
            "revenue": {**_metric(rev_cur, rev_prev, 2), "today": rev_today, "series": _round_list(revenue_total_series)},
            "payments": _metric(pay_cnt_cur, pay_cnt_prev),
            "payers": _metric(payers_cur, payers_prev),
            "arpu": _metric(arpu_cur, arpu_prev, 2),
            "subs": {
                "active": subs_active,
                "new": _metric(subs_new_cur, subs_new_prev),
                "expiring_7d": subs_expiring_7d,
                "series": [int(v) for v in subs_series],
            },
            "users": {
                "new": _metric(users_new_cur, users_new_prev),
                "total": users_total,
                "dau": dau,
                "wau": wau,
                "mau": mau,
                "series": [int(v) for v in reg_series],
            },
            "generations": {**_metric(gen_cur, gen_prev), "total": gen_total, "series": [int(v) for v in gen_series], "split": _generation_split(period, surveys_cur_qs)},
            "attempts": {**_metric(att_cur, att_prev), "series": [int(v) for v in att_series]},
            "score": _metric(score_cur, score_prev, 1),
            "tokens": {
                **_metric(tok_s_cur + tok_f_cur, tok_s_prev + tok_f_prev),
                "survey": tok_s_cur,
                "feedback": tok_f_cur,
            },
            "ai_cost": {**_metric(ai_cost_cur, ai_cost_prev, 4), "calls": ai_calls_cur, "series": _round_list(ai_cost_series, 4)},
        },
        "revenue_by_plan": list(plans.values()),
        "payment_status": payment_status,
        "health": {
            "calls_today": u_today["calls"],
            "success_today": _rate(u_today["ok"], u_today["calls"]),
            "success_yesterday": _rate(u_yday["ok"], u_yday["calls"]),
            "latency_today": int(u_today["ms"] or 0),
            "latency_yesterday": int(u_yday["ms"] or 0),
            "calls_hour": u_hour["calls"],
            "errors_hour": u_hour["errors"],
            "online_now": online_now,
            "online_window_min": ONLINE_WINDOW_MIN,
            "visitors_today": visitors_today,
        },
        "alerts": alerts,
        "funnel": funnel,
        "scores": {"labels": [f"{i * 10}–{i * 10 + 9 if i < 9 else 100}" for i in range(10)], "data": buckets},
        "churn": churn,
        "feed": feed,
    })


# --------------------------------------------------------------------------- #
#  AI: маршрутизация, ключи, расход
# --------------------------------------------------------------------------- #

def _key_state(key, period_stats, last_used, now):
    if key.expires_at and key.expires_at <= now:
        return "expired"
    if not key.is_active:
        return "paused"
    if last_used is None:
        return "never"
    rate = period_stats.get("success_rate")
    if period_stats.get("calls", 0) >= MIN_CALLS_FOR_HEALTH and rate is not None and rate < HEALTHY_SUCCESS_RATE:
        return "degraded"
    return "healthy"


@require_GET
@superuser_json
def admin_dashboard_ai_api(request):
    _ensure_system_key()
    now = timezone.now()
    today = timezone.localdate()
    period = _parse_period(request, today)
    n = len(period.keys)

    keys = list(APIKey.objects.all().order_by("purpose", "-is_active", "name"))
    prices = _key_prices(keys)
    usage_period = APIKeyUsage.objects.filter(timestamp__date__range=period.range)

    agg = dict(
        calls=Count("pk"),
        ok=Count("pk", filter=Q(success=True)),
        tokens=Sum("tokens_used"),
        ms=Avg("response_time_ms"),
    )
    per_period = {r["api_key_id"]: r for r in usage_period.order_by().values("api_key_id").annotate(**agg)}
    per_today = {
        r["api_key_id"]: r
        for r in APIKeyUsage.objects.filter(timestamp__date=today).order_by().values("api_key_id").annotate(**agg)
    }
    last_used = {
        r["api_key_id"]: r["last"]
        for r in APIKeyUsage.objects.order_by().values("api_key_id").annotate(last=Max("timestamp"))
    }

    def _stats(row, price):
        if not row:
            return {"calls": 0, "success_rate": None, "tokens": 0, "cost": 0.0, "avg_ms": 0}
        return {
            "calls": row["calls"],
            "success_rate": _rate(row["ok"], row["calls"]),
            "tokens": int(row["tokens"] or 0),
            "cost": round(_cost(row["tokens"], price), 4),
            "avg_ms": int(row["ms"] or 0),
        }

    keys_payload = []
    for key in keys:
        price = prices.get(key.id, 0)
        p_stats = _stats(per_period.get(key.id), price)
        last = last_used.get(key.id)
        days_since = (today - timezone.localtime(last, MOSCOW_TZ).date()).days if last else None
        keys_payload.append({
            "id": key.id,
            "name": key.name,
            "provider": key.provider or "",
            "purpose": key.purpose or "",
            "model_name": key.model_name or "",
            "base_url": key.base_url or "",
            "masked_key": _mask_key(key.key) if key.key else (".env" if key.is_system else "—"),
            "is_active": key.is_active,
            "is_system": key.is_system,
            "cost_per_1m_tokens": float(key.cost_per_1m_tokens or 0),
            "price_per_1m": price,
            "expires_at": timezone.localtime(key.expires_at, MOSCOW_TZ).date().isoformat() if key.expires_at else None,
            "expires_in_days": (timezone.localtime(key.expires_at, MOSCOW_TZ).date() - today).days
            if key.expires_at
            else None,
            "created_at": _local_str(key.created_at, "%d.%m.%Y"),
            "last_used": _local_str(last),
            "days_since_used": days_since,
            "stale": last is None or (days_since is not None and days_since > STALE_KEY_DAYS),
            "period": p_stats,
            "today": _stats(per_today.get(key.id), price),
            "state": _key_state(key, p_stats, last, now),
        })

    keys_by_id = {k["id"]: k for k in keys_payload}
    routing = []
    for code, label in _purpose_items():
        purpose_keys = [k for k in keys_payload if k["purpose"] == code]
        active = next((k for k in purpose_keys if k["is_active"]), None)
        routing.append({
            "code": code,
            "label": label,
            "active_key_id": active["id"] if active else None,
            "critical": code in CRITICAL_PURPOSES,
            "key_ids": [k["id"] for k in purpose_keys],
        })

    provider_of = {k.id: (k.provider or "unknown") for k in keys}
    providers = sorted({provider_of[k.id] for k in keys})
    tokens_by_provider = {p: [0.0] * n for p in providers}
    calls_by_provider = {p: [0.0] * n for p in providers}
    cost_series = [0.0] * n
    errors_series = [0.0] * n
    for row in _by_day(
        usage_period,
        "timestamp",
        "api_key_id",
        t=Sum("tokens_used"),
        c=Count("pk"),
        e=Count("pk", filter=Q(success=False)),
    ):
        idx = period.slot(row["_day"])
        if idx is None:
            continue
        prov = provider_of.get(row["api_key_id"], "unknown")
        tokens_by_provider.setdefault(prov, [0.0] * n)[idx] += float(row["t"] or 0)
        calls_by_provider.setdefault(prov, [0.0] * n)[idx] += float(row["c"] or 0)
        cost_series[idx] += _cost(row["t"], prices.get(row["api_key_id"], 0))
        errors_series[idx] += float(row["e"] or 0)

    models = defaultdict(lambda: {"calls": 0, "errors": 0, "tokens": 0, "cost": 0.0})
    for row in (
        usage_period.order_by()
        .values("api_key_id", "model_name")
        .annotate(c=Count("pk"), e=Count("pk", filter=Q(success=False)), t=Sum("tokens_used"))
    ):
        name = row["model_name"] or (keys_by_id.get(row["api_key_id"], {}).get("model_name")) or "—"
        bucket = models[name]
        bucket["calls"] += row["c"]
        bucket["errors"] += row["e"]
        bucket["tokens"] += int(row["t"] or 0)
        bucket["cost"] += _cost(row["t"], prices.get(row["api_key_id"], 0))
    models_payload = sorted(
        (
            {
                "model": name,
                "label": _pulse_model_label(name) if name != "—" else "—",
                "calls": v["calls"],
                "tokens": v["tokens"],
                "cost": round(v["cost"], 4),
                "error_rate": _rate(v["errors"], v["calls"]),
            }
            for name, v in models.items()
        ),
        key=lambda m: (-m["cost"], -m["calls"]),
    )

    totals_row = usage_period.aggregate(**agg)
    return JsonResponse({
        "ok": True,
        "generated_at": _local_str(now, "%H:%M:%S"),
        "period": period.as_dict(),
        "purposes": [{"code": c, "label": l} for c, l in _purpose_items()],
        "presets": AI_PROVIDER_PRESETS,
        "routing": routing,
        "keys": keys_payload,
        "series": {
            "providers": [
                {
                    "provider": p,
                    "tokens": [int(v) for v in tokens_by_provider.get(p, [0.0] * n)],
                    "calls": [int(v) for v in calls_by_provider.get(p, [0.0] * n)],
                }
                for p in providers
            ],
            "cost": _round_list(cost_series, 4),
            "errors": [int(v) for v in errors_series],
        },
        "models": models_payload,
        "totals": {
            "keys": len(keys_payload),
            "active_keys": sum(1 for k in keys_payload if k["is_active"]),
            "stale_keys": sum(1 for k in keys_payload if k["stale"] and not k["is_system"]),
            "calls": totals_row["calls"],
            "success_rate": _rate(totals_row["ok"], totals_row["calls"]),
            "tokens": int(totals_row["tokens"] or 0),
            "cost": round(sum(k["period"]["cost"] for k in keys_payload), 4),
            "avg_ms": int(totals_row["ms"] or 0),
        },
    })


# --------------------------------------------------------------------------- #
#  Платежи: фильтры, поиск, серверная пагинация
# --------------------------------------------------------------------------- #

@require_GET
@superuser_json
def admin_dashboard_payments_api(request):
    now = timezone.now()
    today = timezone.localdate()
    status = request.GET.get("status") or ""
    query = (request.GET.get("q") or "").strip()
    scope = request.GET.get("scope") or "all"
    try:
        page_number = max(int(request.GET.get("page") or 1), 1)
    except ValueError:
        page_number = 1

    qs = Payment.objects.select_related("subscription")
    period = None
    if scope == "period":
        period = _parse_period(request, today)
        qs = qs.filter(created_at__date__range=period.range)

    if query:
        cond = Q(order_id__icontains=query) | Q(payment_id__icontains=query)
        user_ids = AuthUser.objects.filter(Q(email__icontains=query) | Q(username__icontains=query)).values("id_staff")
        cond |= Q(staff_id__in=user_ids)
        try:
            cond |= Q(staff_id=uuid.UUID(query))
        except ValueError:
            pass
        qs = qs.filter(cond)

    counts = {s: {"count": 0, "amount": 0.0} for s in PAYMENT_STATUSES}
    total_count = 0
    for row in qs.order_by().values("status").annotate(c=Count("pk"), s=Sum("amount")):
        counts[row["status"]] = {"count": row["c"], "amount": _rub(row["s"])}
        total_count += row["c"]

    if status in PAYMENT_STATUSES:
        qs = qs.filter(status=status)

    paginator = Paginator(qs.order_by("-created_at", "-id"), PAGE_SIZE)
    page = paginator.get_page(page_number)
    rows = list(page.object_list)

    staff_ids = {p.staff_id for p in rows}
    users = {u.id_staff: u for u in AuthUser.objects.filter(id_staff__in=staff_ids)}

    items = []
    for p in rows:
        user = users.get(p.staff_id)
        sub = p.subscription
        sub_active = bool(sub and sub.status == "active" and sub.end_date and sub.end_date > now)
        items.append({
            "id": p.id,
            "payment_id": p.payment_id,
            "order_id": p.order_id,
            "amount": _rub(p.amount),
            "status": p.status,
            "created_at": _local_str(p.created_at, "%d.%m.%Y %H:%M:%S"),
            "plan_label": _pulse_plan_label(sub.plan_name if sub else ""),
            "plan_raw": sub.plan_name if sub else "",
            "billing_cycle": sub.billing_cycle if sub else "",
            "staff_id": str(p.staff_id),
            "username": (user.username if len(user.username) < 40 else "Гость") if user else "—",
            "email": (user.email if user else None) or "",
            "test_balance": user.test_balance if user else 0,
            "user_exists": user is not None,
            "sub_plan": sub.get_human_plan() if sub else "",
            "sub_status": "active" if sub_active else "inactive",
            "sub_end": _local_str(sub.end_date, "%d.%m.%Y") if sub else None,
        })

    return JsonResponse({
        "ok": True,
        "items": items,
        "counts": counts,
        "total": total_count,
        "page": page.number,
        "pages": paginator.num_pages,
        "page_size": PAGE_SIZE,
        "filtered_total": paginator.count,
        "period": period.as_dict() if period else None,
    })


def get_cached_weather():
    weather = cache.get("admin_moscow_weather")
    if weather:
        return weather
    try:
        url = "https://wttr.in/Moscow?format=%c+%t,+%C&lang=ru"
        req = urllib.request.Request(url, headers={"User-Agent": "curl/7.68.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            weather = resp.read().decode("utf-8").strip()
            cache.set("admin_moscow_weather", weather, 900)
            return weather
    except Exception:
        return None


LOST_AFTER_MIN = 3   # задача в статусе «queued» дольше стольких минут считается потерянной (воркер не отработал)


def _fl(value, digits: int = 4) -> float:
    return round(float(value or 0), digits)


@require_GET
@superuser_json
def admin_dashboard_ads_api(request):
    """Статистика рекламы Gradius за период: запросы, получено, показано, клики, заработок (оценка)."""
    from .ads import _credentials, ads_enabled
    from .models import AdEvent

    now = timezone.now()
    today = timezone.localdate()
    period = _parse_period(request, today)
    rng, prev = period.range, period.prev_range
    n = len(period.keys)

    FOUND = Q(status="found")
    LOST = Q(status="queued", created_at__lt=now - timedelta(minutes=LOST_AFTER_MIN))
    click_money = ExpressionWrapper(F("click_price") * F("click_count"), output_field=DecimalField(max_digits=18, decimal_places=6))

    def _agg(qs):
        return qs.aggregate(
            requests=Count("pk"),
            found=Count("pk", filter=FOUND),
            empty=Count("pk", filter=Q(status="empty")),
            error=Count("pk", filter=Q(status="error")),
            lost=Count("pk", filter=LOST),
            earned=Sum("show_price", filter=FOUND),
            shown_tests=Count("pk", filter=FOUND & Q(shown_count__gt=0)),
            earned_shown=Sum("show_price", filter=FOUND & Q(shown_count__gt=0)),
            shown=Sum("shown_count"),
            clicks=Sum("click_count"),
            clicked_tests=Count("pk", filter=FOUND & Q(click_count__gt=0)),
            click_money=Sum(click_money),
            avg_ms=Avg("latency_ms", filter=Q(latency_ms__isnull=False)),
        )

    qs_cur = AdEvent.objects.filter(created_at__date__range=rng)
    qs_prev = AdEvent.objects.filter(created_at__date__range=prev)
    cur, old = _agg(qs_cur), _agg(qs_prev)
    gens_cur = Survey.objects.filter(created_at__date__range=rng).count()
    gens_prev = Survey.objects.filter(created_at__date__range=prev).count()

    answered = cur["found"] + cur["empty"]
    failed = cur["error"] + cur["lost"]
    earned_total = _fl(cur["earned"], 4)
    click_earned = _fl(cur["click_money"], 4)

    # ---------- Ряды для графиков ----------
    s_found, s_empty, s_failed, s_req = period.zeros(), period.zeros(), period.zeros(), period.zeros()
    s_earned, s_shown, s_clicks = period.zeros(), period.zeros(), period.zeros()
    rows = _by_day(
        qs_cur, "created_at",
        r=Count("pk"),
        f=Count("pk", filter=FOUND),
        e=Count("pk", filter=Q(status="empty")),
        x=Count("pk", filter=Q(status="error") | LOST),
        s=Sum("show_price", filter=FOUND),
        v=Sum("shown_count"),
        c=Sum("click_count"),
    )
    for row in rows:
        i = period.slot(row["_day"])
        if i is None:
            continue
        s_req[i] += row["r"]
        s_found[i] += row["f"]
        s_empty[i] += row["e"]
        s_failed[i] += row["x"]
        s_earned[i] += float(row["s"] or 0)
        s_shown[i] += float(row["v"] or 0)
        s_clicks[i] += float(row["c"] or 0)

    # ---------- Разрезы ----------
    def _split(field, labels):
        out = []
        for r in (
            qs_cur.order_by().values(field).annotate(
                c=Count("pk"),
                f=Count("pk", filter=FOUND),
                em=Count("pk", filter=Q(status="empty")),
                er=Count("pk", filter=Q(status="error")),
                s=Sum("show_price", filter=FOUND),
                v=Sum("shown_count"),
                ck=Sum("click_count"),
                ms=Avg("latency_ms", filter=Q(latency_ms__isnull=False)),
            )
        ):
            key = r[field]
            out.append({
                "key": str(key),
                "label": labels.get(key, str(key)),
                "requests": r["c"],
                "found": r["f"],
                "empty": r["em"],
                "error": r["er"],
                "earned": _fl(r["s"]),
                "shown": int(r["v"] or 0),
                "clicks": int(r["ck"] or 0),
                "avg_ms": int(r["ms"] or 0),
            })
        return sorted(out, key=lambda x: -x["requests"])

    audience = _split("is_guest", {True: "Гости без регистрации", False: "Зарегистрированные"})
    sources = _split("source", {"text": "Из текста", "file": "Из файла"})

    # ---------- Ошибки ----------
    errors = [
        {"code": r["error_code"] or "unknown", "count": r["c"]}
        for r in qs_cur.filter(status="error").order_by().values("error_code").annotate(c=Count("pk")).order_by("-c")[:6]
    ]
    if cur["lost"]:
        errors.insert(0, {"code": "lost", "count": cur["lost"]})

    # ---------- Лента последних рекламных попыток ----------
    feed_rows = list(AdEvent.objects.order_by("-created_at")[:12])
    uuids = []
    for e in feed_rows:
        try:
            uuids.append(uuid.UUID(e.survey_id))
        except ValueError:
            pass
    titles = {str(s.survey_id): s.title for s in Survey.objects.filter(survey_id__in=uuids).only("survey_id", "title")}
    feed = [
        {
            "title": titles.get(e.survey_id) or "Тест удалён или служебный",
            "survey_id": e.survey_id if e.survey_id in titles else "",
            "time": _local_str(e.created_at, "%d.%m %H:%M"),
            "status": "lost" if (e.status == "queued" and e.created_at < now - timedelta(minutes=LOST_AFTER_MIN)) else e.status,
            "error_code": e.error_code,
            "price": _fl(e.show_price, 6),
            "click_price": _fl(e.click_price, 6),
            "shown": e.shown_count,
            "clicks": e.click_count,
            "snippet": e.snippet,
            "source": e.source,
            "guest": e.is_guest,
            "ms": e.latency_ms,
        }
        for e in feed_rows
    ]

    # ---------- За всё время ----------
    life = AdEvent.objects.aggregate(
        n=Count("pk"),
        found=Count("pk", filter=FOUND),
        earned=Sum("show_price", filter=FOUND),
        first=Min("created_at"),
        last=Max("created_at"),
        last_found=Max("created_at", filter=FOUND),
    )

    return JsonResponse({
        "ok": True,
        "generated_at": _local_str(now, "%H:%M:%S"),
        "period": period.as_dict(),
        "config": {"enabled": ads_enabled(), "token_set": bool(_credentials()[0])},
        "kpi": {
            "requests": _metric(cur["requests"], old["requests"]),
            "found": _metric(cur["found"], old["found"]),
            "empty": cur["empty"],
            "error": cur["error"],
            "lost": cur["lost"],
            "failed": failed,
            "fill_rate": _rate(cur["found"], answered),
            "error_rate": _rate(failed, cur["requests"]),
            "earned": _metric(earned_total, _fl(old["earned"], 4), 4),
            "earned_shown": _fl(cur["earned_shown"], 4),
            "click_earned": click_earned,
            "avg_price": round(earned_total / cur["found"], 6) if cur["found"] else None,
            "shown": _metric(cur["shown"] or 0, old["shown"] or 0),
            "shown_tests": cur["shown_tests"],
            "clicks": _metric(cur["clicks"] or 0, old["clicks"] or 0),
            "clicked_tests": cur["clicked_tests"],
            "ctr": _rate(cur["clicks"] or 0, cur["shown"] or 0),
            "avg_ms": int(cur["avg_ms"] or 0),
            "generations": _metric(gens_cur, gens_prev),
        },
        "series": {
            "requests": [int(v) for v in s_req],
            "found": [int(v) for v in s_found],
            "empty": [int(v) for v in s_empty],
            "failed": [int(v) for v in s_failed],
            "earned": _round_list(s_earned, 4),
            "shown": [int(v) for v in s_shown],
            "clicks": [int(v) for v in s_clicks],
        },
        "audience": audience,
        "sources": sources,
        "errors": errors,
        "feed": feed,
        "totals": {
            "events": life["n"],
            "found": life["found"],
            "earned": _fl(life["earned"], 4),
            "first": _local_str(life["first"], "%d.%m.%Y"),
            "last": _local_str(life["last"], "%d.%m %H:%M"),
            "last_found": _local_str(life["last_found"], "%d.%m %H:%M"),
        },
    })


# --------------------------------------------------------------------------- #
#  «Пульс»: аналитика поверх существующих таблиц. Без миграций, только чтение.
#  Эндпоинты:
#    admin_dashboard_pulse_api   сигналы, радар аномалий, качество платежей,
#                                прогноз месяца, юнит-экономика, активация,
#                                удержание, карта активности, трафик и боты
#    admin_dashboard_events_api  лента последних событий (для TV-режима)
# --------------------------------------------------------------------------- #

PULSE_CACHE_SECONDS = 45
USD_CACHE_SECONDS = 6 * 3600
ANOMALY_Z = 2.5
MIN_EXPECTED = 3.0          # меньше ожидаемых событий — аномалию не считаем, это шум
EVENT_WINDOW_H = 72
EVENT_LIMIT = 40
HOT_FREE_MIN_GENS = 4       # столько генераций за 14 дней у бесплатного = горячий лид
SLOW_AI_MS = 15000
WEEKDAYS_RU = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
WEEKDAYS_RU_FULL = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")

PENDING_AGES = (
    ("fresh", "до 1 часа", 0, 1),
    ("hour", "1–24 часа", 1, 24),
    ("day", "1–7 дней", 24, 168),
    ("old", "старше 7 дней", 168, 720),
)

BOT_MARKERS = (
    ("googlebot", "Google"), ("yandex", "Яндекс"), ("bingbot", "Bing"), ("gptbot", "GPTBot"),
    ("claudebot", "ClaudeBot"), ("anthropic", "Anthropic"), ("bytespider", "Bytespider"),
    ("ahrefs", "Ahrefs"), ("semrush", "Semrush"), ("petalbot", "PetalBot"), ("mj12", "Majestic"),
    ("facebookexternalhit", "Facebook"), ("telegrambot", "Telegram"), ("whatsapp", "WhatsApp"),
    ("applebot", "Apple"), ("duckduckbot", "DuckDuckGo"), ("amazonbot", "Amazon"),
    ("python-requests", "python-requests"), ("curl/", "curl"), ("go-http", "Go-http"),
    ("headless", "HeadlessChrome"), ("bot", "Прочие боты"), ("spider", "Прочие боты"), ("crawl", "Прочие боты"),
)

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_NUM_RE = re.compile(r"/\d{2,}(?=/|$)")


# ---------- чистые функции (без БД), их можно тестировать отдельно ---------- #

def _plural(n, one, few, many):
    a = abs(int(round(n)))
    m10, m100 = a % 10, a % 100
    if m10 == 1 and m100 != 11:
        return one
    if 2 <= m10 <= 4 and not 12 <= m100 <= 14:
        return few
    return many


def _fmt_int(v) -> str:
    return f"{int(round(float(v or 0))):,}".replace(",", " ")


def _fmt_rub(v) -> str:
    return f"{_fmt_int(v)} ₽"


def _pct_change(cur, prev):
    cur, prev = float(cur or 0), float(prev or 0)
    return round((cur - prev) / prev * 100.0, 1) if prev else None


def _median(values):
    v = sorted(float(x) for x in values)
    n = len(v)
    if not n:
        return 0.0
    m = n // 2
    return v[m] if n % 2 else (v[m - 1] + v[m]) / 2.0


def _mad(values, center=None):
    c = _median(values) if center is None else center
    return _median([abs(float(x) - c) for x in values])


def _percentile(values, p):
    v = sorted(float(x) for x in values)
    if not v:
        return None
    k = (len(v) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return v[int(lo)] if lo == hi else v[int(lo)] + (v[int(hi)] - v[int(lo)]) * (k - lo)


def _day_share(profile, hour_float):
    """Какая доля суточного объёма обычно набирается к этому часу (по профилю последних недель)."""
    total = float(sum(profile))
    hour_float = max(0.0, min(24.0, float(hour_float)))
    if total <= 0:
        return hour_float / 24.0
    h = min(int(hour_float), 23)
    done = sum(profile[:h]) + profile[h] * (hour_float - h)
    return max(0.0, min(1.0, done / total))


def _baseline(daily, day):
    """Значения того же дня недели за 8 недель; если мало данных, последние 14 дней."""
    same = [daily.get(day - timedelta(days=7 * k), 0.0) for k in range(1, 9)]
    if sum(1 for v in same if v > 0) >= 3:
        return same
    return [daily.get(day - timedelta(days=k), 0.0) for k in range(1, 15)]


def _assess(daily, profile, today, hour_float):
    """Сравнение сегодняшнего (с поправкой на время суток) и вчерашнего дня с обычным уровнем."""
    out = {}
    for name, day, share in (
        ("today", today, _day_share(profile, hour_float)),
        ("yesterday", today - timedelta(days=1), 1.0),
    ):
        base = _baseline(daily, day)
        exp_day = _median(base)
        spread = 1.4826 * _mad(base)
        expected = exp_day * share
        sd = max(spread * math.sqrt(share), math.sqrt(max(expected, 1.0)))
        actual = daily.get(day, 0.0)
        z = (actual - expected) / sd if sd else 0.0
        out[name] = {
            "actual": round(actual, 2),
            "expected": round(expected, 2),
            "z": round(z, 2),
            "share": round(share, 3),
            "ready": expected >= MIN_EXPECTED,
        }
    return out


def _pick_window(assess):
    """Для сигнала берём сегодня, если день уже достаточно набрался, иначе вчера."""
    t, y = assess["today"], assess["yesterday"]
    if t["ready"] and t["share"] >= 0.3:
        return "today", t
    return "yesterday", y


def _normalize_path(path):
    path = (path or "/").split("?")[0].split("#")[0]
    path = _UUID_RE.sub(":id", path)
    path = _NUM_RE.sub("/:n", path)
    return path[:80] or "/"


def _bot_name(ua):
    low = (ua or "").lower()
    for needle, label in BOT_MARKERS:
        if needle in low:
            return label
    return "Другие"


def _cumulative(values):
    acc, out = 0.0, []
    for v in values:
        acc += v
        out.append(round(acc, 2))
    return out


def _forecast_month(mtd, run_rate, days_left, spread):
    """Прогноз выручки на конец месяца и вилка (80%) по разбросу дневной выручки."""
    forecast = mtd + run_rate * days_left
    band = 1.28 * spread * math.sqrt(max(days_left, 0.0))
    return forecast, max(mtd, forecast - band), forecast + band


def _usd_rub():
    """Курс ЦБ РФ (доллар), кэш 6 часов. Нет ответа — старое значение, нет и его — None."""
    cached = cache.get("adm_usd_rub")
    if cached is not None:
        return cached["v"]
    rate = None
    try:
        req = urllib.request.Request(
            "https://www.cbr-xml-daily.ru/daily_json.js", headers={"User-Agent": "letychka-admin/1.0"}
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            rate = float(json.loads(resp.read().decode("utf-8"))["Valute"]["USD"]["Value"])
    except Exception:
        rate = None
    if rate:
        cache.set("adm_usd_rub", {"v": rate}, USD_CACHE_SECONDS)
        cache.set("adm_usd_rub_stale", rate, 14 * 86400)
        return rate
    stale = cache.get("adm_usd_rub_stale")
    cache.set("adm_usd_rub", {"v": stale}, 300)
    return stale


# ---------- выборки ---------- #

def _user_name(user):
    if not user:
        return "—"
    return user.username if len(user.username) < 40 else "Гость"


def _daily_map(qs, field, today, agg=None, days=60):
    agg = agg or Count("pk")
    start = today - timedelta(days=days)
    rows = _by_day(qs.filter(**{f"{field}__date__gte": start}), field, v=agg)
    return {r["_day"]: float(r["v"] or 0) for r in rows}


def _hour_profile(qs, field, today, agg=None, days=28):
    agg = agg or Count("pk")
    start = today - timedelta(days=days)
    rows = (
        qs.filter(**{f"{field}__date__gte": start, f"{field}__date__lt": today})
        .order_by()
        .annotate(_h=ExtractHour(field, tzinfo=MOSCOW_TZ))
        .values("_h")
        .annotate(v=agg)
    )
    prof = [0.0] * 24
    for r in rows:
        prof[int(r["_h"])] += float(r["v"] or 0)
    return [v / days for v in prof]


def _pulse_radar(today, hour_float):
    metrics = [
        ("generations", "Генерации", Survey.objects.all(), "created_at", None, True),
        ("registrations", "Регистрации", _real_users(), "date_joined", None, True),
        ("payments", "Оплаты", Payment.objects.filter(status="completed"), "created_at", None, True),
        ("attempts", "Прохождения", TestAttempt.objects.all(), "created_at", None, True),
        ("ai_errors", "Ошибки AI", APIKeyUsage.objects.filter(success=False), "timestamp", None, False),
        ("visitors", "Посетители", TrafficLog.objects.filter(is_bot=False), "created_at", Count("ip", distinct=True), True),
    ]
    rows = []
    for key, label, qs, field, agg, more_good in metrics:
        daily = _daily_map(qs, field, today, agg)
        profile = _hour_profile(qs, field, today, agg)
        a = _assess(daily, profile, today, hour_float)
        win, w = _pick_window(a)
        rows.append({
            "key": key, "label": label, "more_good": more_good,
            "today": a["today"], "yesterday": a["yesterday"], "window": win, "z": w["z"],
            "actual": w["actual"], "expected": w["expected"], "ready": w["ready"],
            "weekday": WEEKDAYS_RU[(today if win == "today" else today - timedelta(days=1)).weekday()],
        })
    return rows


def _pulse_payments(now, period):
    rng, prev = period.range, period.prev_range
    sel = lambda status: Q(status=status)  # noqa: E731
    agg = Payment.objects.filter(created_at__date__range=rng).aggregate(
        ok_n=Count("pk", filter=sel("completed")), ok_s=Sum("amount", filter=sel("completed")),
        fail_n=Count("pk", filter=sel("failed")), fail_s=Sum("amount", filter=sel("failed")),
        pend_n=Count("pk", filter=sel("pending")), pend_s=Sum("amount", filter=sel("pending")),
    )
    pagg = Payment.objects.filter(created_at__date__range=prev).aggregate(
        ok_n=Count("pk", filter=sel("completed")), fail_n=Count("pk", filter=sel("failed")),
    )
    pending_all = Payment.objects.filter(status="pending", created_at__gte=now - timedelta(days=30))
    ages = []
    for key, label, lo, hi in PENDING_AGES:
        a = pending_all.filter(
            created_at__lte=now - timedelta(hours=lo), created_at__gt=now - timedelta(hours=hi)
        ).aggregate(n=Count("pk"), s=Sum("amount"))
        ages.append({"key": key, "label": label, "count": a["n"], "amount": _rub(a["s"])})

    failed_rows = list(
        Payment.objects.filter(created_at__date__range=rng, status="failed")
        .order_by("-created_at").values("staff_id", "amount", "created_at")[:300]
    )
    f_staff = {r["staff_id"] for r in failed_rows}
    paid_ever = set(
        Payment.objects.filter(status="completed", staff_id__in=f_staff)
        .order_by().values_list("staff_id", flat=True).distinct()
    )
    lost = {}
    for r in failed_rows:
        if r["staff_id"] in paid_ever:
            continue
        d = lost.setdefault(r["staff_id"], {"amount": 0.0, "n": 0, "last": r["created_at"]})
        d["amount"] += _rub(r["amount"])
        d["n"] += 1
    top_ids = sorted(lost, key=lambda s: -lost[s]["amount"])[:6]
    users = {u.id_staff: u for u in AuthUser.objects.filter(id_staff__in=top_ids)}
    lost_list = [{
        "staff_id": str(s), "username": _user_name(users.get(s)), "email": (users[s].email if s in users else "") or "",
        "amount": round(lost[s]["amount"], 2), "count": lost[s]["n"], "last": _local_str(lost[s]["last"], "%d.%m %H:%M"),
        "test_balance": users[s].test_balance if s in users else 0,
    } for s in top_ids]

    soon = Subscription.objects.filter(
        status="active", end_date__gt=now, end_date__lte=now + timedelta(days=7)
    ).exclude(plan_name__in=FREE_PLAN_NAMES)
    soon_staff = set(soon.values_list("staff_id", flat=True))
    last_pay = {}
    for s, amount in (
        Payment.objects.filter(status="completed", staff_id__in=soon_staff)
        .order_by("created_at").values_list("staff_id", "amount")
    ):
        last_pay[s] = _rub(amount)

    finished = agg["ok_n"] + agg["fail_n"]
    prev_finished = pagg["ok_n"] + pagg["fail_n"]
    return {
        "ok": {"count": agg["ok_n"], "amount": _rub(agg["ok_s"])},
        "failed": {"count": agg["fail_n"], "amount": _rub(agg["fail_s"])},
        "pending": {"count": agg["pend_n"], "amount": _rub(agg["pend_s"])},
        "success_rate": _rate(agg["ok_n"], finished),
        "success_rate_prev": _rate(pagg["ok_n"], prev_finished),
        "pending_ages": ages,
        "lost_customers": lost_list,
        "lost_customers_count": len(lost),
        "lost_customers_amount": round(sum(v["amount"] for v in lost.values()), 2),
        "at_risk": {"count": len(soon_staff), "amount": round(sum(last_pay.values()), 2)},
    }


def _pulse_money(now, today, period):
    paid = Payment.objects.filter(status="completed")
    month_start = today.replace(day=1)
    dim = calendar.monthrange(today.year, today.month)[1]
    last_end = month_start - timedelta(days=1)
    last_start = last_end.replace(day=1)
    last_dim = last_end.day
    rows = _by_day(paid.filter(created_at__date__gte=last_start), "created_at", s=Sum("amount"))
    daily = {r["_day"]: _rub(r["s"]) for r in rows}

    cur_days = [daily.get(month_start + timedelta(days=i), 0.0) for i in range(today.day)]
    prev_days = [daily.get(last_start + timedelta(days=i), 0.0) for i in range(last_dim)]
    mtd = sum(cur_days)
    last_total = sum(prev_days)
    last_same_point = sum(prev_days[: today.day])

    recent = [daily.get(today - timedelta(days=k), 0.0) for k in range(1, 15)]
    run_rate = sum(recent) / 14.0
    spread = (sum((v - run_rate) ** 2 for v in recent) / 14.0) ** 0.5
    local = timezone.localtime(now, MOSCOW_TZ)
    profile = _hour_profile(paid, "created_at", today, Sum("amount"))
    share_today = _day_share(profile, local.hour + local.minute / 60.0)
    days_left = (dim - today.day) + (1.0 - share_today)
    forecast, low, high = _forecast_month(mtd, run_rate, days_left, spread)

    best_day = max(range(len(cur_days)), key=lambda i: cur_days[i]) if cur_days else 0
    past60 = [daily.get(today - timedelta(days=k), 0.0) for k in range(1, 58)]
    today_rev = daily.get(today, 0.0)
    return {
        "month": MONTHS_RU[today.month - 1],
        "day": today.day,
        "days_in_month": dim,
        "mtd": round(mtd, 2),
        "forecast": round(forecast, 2),
        "forecast_low": round(low, 2),
        "forecast_high": round(high, 2),
        "run_rate": round(run_rate, 2),
        "last_month_total": round(last_total, 2),
        "last_month_same_point": round(last_same_point, 2),
        "pace_delta": _pct_change(mtd, last_same_point),
        "forecast_delta": _pct_change(forecast, last_total),
        "cum_cur": _cumulative(cur_days),
        "cum_prev": _cumulative(prev_days),
        "daily_month": [round(v, 2) for v in cur_days],
        "best_day": {"day": best_day + 1, "amount": round(cur_days[best_day], 2)} if cur_days else None,
        "today": round(today_rev, 2),
        "record": bool(today_rev > 0 and sum(1 for v in past60 if v > 0) >= 10 and today_rev > max(past60)),
        "record_prev": round(max(past60), 2) if past60 else 0,
    }


def _plan_stats(day_range):
    out = {}
    for r in (
        Payment.objects.filter(status="completed", created_at__date__range=day_range)
        .order_by().values("subscription__plan_name")
        .annotate(s=Sum("amount"), c=Count("pk"), u=Count("staff_id", distinct=True))
    ):
        label = _pulse_plan_label(r["subscription__plan_name"])
        d = out.setdefault(label, {"rev": 0.0, "count": 0, "payers": 0})
        d["rev"] += _rub(r["s"])
        d["count"] += r["c"]
        d["payers"] += r["u"]     # платящий в двух тарифах учтётся дважды, для разложения это допустимо
    return out


def _pulse_arpu(period, k_cur, k_prev):
    cur, prev = _plan_stats(period.range), _plan_stats(period.prev_range)
    labels = [l for l in PULSE_PLAN_ORDER if l in cur or l in prev] + [
        l for l in {*cur, *prev} if l not in PULSE_PLAN_ORDER
    ]
    rev_c, rev_p = sum(v["rev"] for v in cur.values()), sum(v["rev"] for v in prev.values())
    plans = []
    for l in labels:
        c, p = cur.get(l, {"rev": 0, "count": 0, "payers": 0}), prev.get(l, {"rev": 0, "count": 0, "payers": 0})
        plans.append({
            "label": l,
            "rev": round(c["rev"], 2), "rev_prev": round(p["rev"], 2),
            "payers": c["payers"], "payers_prev": p["payers"],
            "count": c["count"], "count_prev": p["count"],
            "share": round(c["rev"] / rev_c * 100, 1) if rev_c else 0.0,
            "share_prev": round(p["rev"] / rev_p * 100, 1) if rev_p else 0.0,
            "avg": round(c["rev"] / c["count"], 2) if c["count"] else None,
            "avg_prev": round(p["rev"] / p["count"], 2) if p["count"] else None,
        })
    return {
        "plans": plans,
        "revenue": {"cur": round(rev_c, 2), "prev": round(rev_p, 2), "delta": _pct_change(rev_c, rev_p)},
        "payers": {"cur": k_cur, "prev": k_prev, "delta": _pct_change(k_cur, k_prev)},
        "arpu": {
            "cur": round(rev_c / k_cur, 2) if k_cur else 0.0,
            "prev": round(rev_p / k_prev, 2) if k_prev else 0.0,
            "delta": _pct_change(rev_c / k_cur if k_cur else 0, rev_p / k_prev if k_prev else 0),
        },
    }


def _pulse_unit(now, period, usd_rub):
    rng, prev = period.range, period.prev_range
    keys = list(APIKey.objects.all())
    prices = _key_prices(keys)
    gens_c = Survey.objects.filter(created_at__date__range=rng).count()
    gens_p = Survey.objects.filter(created_at__date__range=prev).count()
    cost_c, cost_p = _ai_cost_between(rng, prices), _ai_cost_between(prev, prices)
    tok_c = int(APIKeyUsage.objects.filter(timestamp__date__range=rng).aggregate(t=Sum("tokens_used"))["t"] or 0)
    tok_p = int(APIKeyUsage.objects.filter(timestamp__date__range=prev).aggregate(t=Sum("tokens_used"))["t"] or 0)
    rev_c = _rub(Payment.objects.filter(status="completed", created_at__date__range=rng).aggregate(s=Sum("amount"))["s"])
    rev_p = _rub(Payment.objects.filter(status="completed", created_at__date__range=prev).aggregate(s=Sum("amount"))["s"])

    per_gen_c = cost_c / gens_c if gens_c else None
    per_gen_p = cost_p / gens_p if gens_p else None

    def _lat(since, until=None):
        qs = APIKeyUsage.objects.filter(timestamp__gte=since, success=True, response_time_ms__gt=0)
        if until:
            qs = qs.filter(timestamp__lt=until)
        vals = list(qs.values_list("response_time_ms", flat=True)[:20000])
        return {
            "n": len(vals),
            "p50": int(_percentile(vals, 50) or 0),
            "p95": int(_percentile(vals, 95) or 0),
            "slow_share": round(sum(1 for v in vals if v >= SLOW_AI_MS) / len(vals) * 100, 1) if vals else None,
        }

    lat_now = _lat(now - timedelta(hours=24))
    lat_base = _lat(now - timedelta(days=8), now - timedelta(hours=24))

    by_model = defaultdict(lambda: {"calls": 0, "cost": 0.0, "tokens": 0})
    key_model = {k.id: k.model_name for k in keys}
    for r in (
        APIKeyUsage.objects.filter(timestamp__date__range=rng).order_by()
        .values("api_key_id", "model_name").annotate(c=Count("pk"), t=Sum("tokens_used"))
    ):
        name = r["model_name"] or key_model.get(r["api_key_id"]) or "—"
        m = by_model[name]
        m["calls"] += r["c"]
        m["tokens"] += int(r["t"] or 0)
        m["cost"] += _cost(r["t"], prices.get(r["api_key_id"], 0))
    total_cost = sum(m["cost"] for m in by_model.values())
    models = sorted(
        ({"label": _pulse_model_label(n) if n != "—" else "—", "calls": m["calls"], "cost": round(m["cost"], 4),
          "share": round(m["cost"] / total_cost * 100, 1) if total_cost else 0.0}
         for n, m in by_model.items()),
        key=lambda x: -x["cost"],
    )[:4]

    margin = None
    if usd_rub:
        margin = round(rev_c - cost_c * usd_rub, 2)
    return {
        "usd_rub": usd_rub,
        "generations": {"cur": gens_c, "prev": gens_p},
        "cost": {"cur": round(cost_c, 4), "prev": round(cost_p, 4)},
        "cost_per_gen": {"cur": round(per_gen_c, 5) if per_gen_c is not None else None,
                         "prev": round(per_gen_p, 5) if per_gen_p is not None else None,
                         "delta": _pct_change(per_gen_c, per_gen_p) if per_gen_c is not None and per_gen_p else None},
        "tokens_per_gen": {"cur": round(tok_c / gens_c) if gens_c else None, "prev": round(tok_p / gens_p) if gens_p else None},
        "revenue_per_gen": {"cur": round(rev_c / gens_c, 2) if gens_c else None, "prev": round(rev_p / gens_p, 2) if gens_p else None},
        "margin_rub": margin,
        "ai_share_of_revenue": round(cost_c * usd_rub / rev_c * 100, 1) if usd_rub and rev_c else None,
        "latency": {"now": lat_now, "base": lat_base},
        "models": models,
    }


def _activation_for(day_range):
    users = list(_real_users().filter(date_joined__date__range=day_range).values_list("id_staff", "date_joined"))
    if not users:
        return {"n": 0, "ever": 0, "within_24h": 0, "median_hours": None}
    reg_ids = _real_users().filter(date_joined__date__range=day_range).values("id_staff")
    first = {
        r["id_staff"]: r["f"]
        for r in Survey.objects.filter(id_staff__in=reg_ids).order_by().values("id_staff").annotate(f=Min("created_at"))
    }
    ever = within = 0
    hours = []
    for sid, joined in users:
        f = first.get(sid)
        if f is None:
            continue
        ever += 1
        h = (f - joined).total_seconds() / 3600.0
        hours.append(max(h, 0.0))
        if h <= 24:
            within += 1
    return {"n": len(users), "ever": ever, "within_24h": within, "median_hours": round(_median(hours), 1) if hours else None}


def _pulse_retention(today):
    start = today - timedelta(days=41)
    users = list(_real_users().filter(date_joined__date__gte=start).values_list("id_staff", "date_joined")[:6000])
    reg = {sid: timezone.localtime(dj, MOSCOW_TZ).date() for sid, dj in users}
    if not reg:
        return []
    ids = _real_users().filter(date_joined__date__gte=start).values("id_staff")
    active = defaultdict(set)
    for sid, ts in Survey.objects.filter(id_staff__in=ids, created_at__date__gte=start).values_list("id_staff", "created_at").iterator(chunk_size=2000):
        r = reg.get(sid)
        if r is None:
            continue
        k = (timezone.localtime(ts, MOSCOW_TZ).date() - r).days // 7
        if 0 <= k <= 5:
            active[sid].add(k)
    weeks = defaultdict(list)
    for sid, r in reg.items():
        weeks[r - timedelta(days=r.weekday())].append(sid)
    rows = []
    for wk in sorted(weeks)[-6:]:
        sids = weeks[wk]
        cells = []
        for k in range(6):
            eligible = [s for s in sids if reg[s] + timedelta(days=7 * k) <= today]
            if not eligible:
                cells.append(None)
                continue
            hit = sum(1 for s in eligible if k in active[s])
            partial = any(reg[s] + timedelta(days=7 * (k + 1)) > today for s in eligible)
            cells.append({"v": round(hit / len(eligible) * 100, 1), "n": hit, "of": len(eligible), "partial": partial})
        rows.append({"label": wk.strftime("%d.%m"), "size": len(sids), "cells": cells})
    return rows


def _pulse_heatmap(today):
    start = today - timedelta(days=27)
    matrix = [[0] * 24 for _ in range(7)]
    for r in (
        Survey.objects.filter(created_at__date__gte=start).order_by()
        .annotate(_h=ExtractHour("created_at", tzinfo=MOSCOW_TZ), _w=ExtractWeekDay("created_at", tzinfo=MOSCOW_TZ))
        .values("_w", "_h").annotate(v=Count("pk"))
    ):
        matrix[(int(r["_w"]) + 5) % 7][int(r["_h"])] += r["v"]     # Django: 1 = воскресенье → индекс 6
    flat = [(matrix[d][h], d, h) for d in range(7) for h in range(24)]
    top = max(flat)
    hours = [sum(matrix[d][h] for d in range(7)) for h in range(24)]
    days = [sum(matrix[d]) for d in range(7)]
    return {
        "matrix": matrix,
        "max": top[0],
        "total": sum(days),
        "best": {"day": WEEKDAYS_RU[top[1]], "hour": top[2], "value": top[0]} if top[0] else None,
        "quiet_hour": min(range(24), key=lambda h: hours[h]),
        "peak_hour": max(range(24), key=lambda h: hours[h]),
        "best_weekday": WEEKDAYS_RU_FULL[max(range(7), key=lambda d: days[d])] if sum(days) else None,
    }


def _pulse_hot_free(now, today):
    since = today - timedelta(days=13)
    rows = list(
        Survey.objects.filter(created_at__date__gte=since).order_by()
        .values("id_staff").annotate(c=Count("pk"), last=Max("created_at"))
        .filter(c__gte=HOT_FREE_MIN_GENS).order_by("-c")[:40]
    )
    if not rows:
        return {"count": 0, "items": []}
    ids = [r["id_staff"] for r in rows]
    paid = set(Payment.objects.filter(status="completed", staff_id__in=ids).order_by().values_list("staff_id", flat=True).distinct())
    subscribed = set(
        Subscription.objects.filter(staff_id__in=ids, status="active", end_date__gt=now)
        .exclude(plan_name__in=FREE_PLAN_NAMES).values_list("staff_id", flat=True)
    )
    users = {u.id_staff: u for u in _real_users().filter(id_staff__in=ids).exclude(username__startswith="guest_")}
    items = []
    for r in rows:
        sid = r["id_staff"]
        if sid in paid or sid in subscribed or sid not in users:
            continue
        u = users[sid]
        items.append({
            "staff_id": str(sid), "username": u.username, "email": u.email or "", "generations": r["c"],
            "last": _local_str(r["last"], "%d.%m %H:%M"), "test_balance": u.test_balance,
            "joined": _local_str(u.date_joined, "%d.%m.%Y"),
        })
    return {"count": len(items), "items": items[:6]}


def _pulse_traffic(now):
    d1, d2 = now - timedelta(hours=24), now - timedelta(hours=48)
    qs24 = TrafficLog.objects.filter(created_at__gte=d1)
    qs_prev = TrafficLog.objects.filter(created_at__gte=d2, created_at__lt=d1)
    mobile = Q(user_agent__icontains="mobile") | Q(user_agent__icontains="android") | Q(user_agent__icontains="iphone")
    a = qs24.aggregate(
        human=Count("pk", filter=Q(is_bot=False)), bot=Count("pk", filter=Q(is_bot=True)),
        people=Count("ip", distinct=True, filter=Q(is_bot=False)),
        mobile=Count("ip", distinct=True, filter=Q(is_bot=False) & mobile),
    )
    p = qs_prev.aggregate(human=Count("pk", filter=Q(is_bot=False)), bot=Count("pk", filter=Q(is_bot=True)))
    # за 7 предыдущих суток: обычный суточный объём ботов
    week_bot = TrafficLog.objects.filter(created_at__gte=now - timedelta(days=8), created_at__lt=d1, is_bot=True).count()

    hourly = defaultdict(lambda: [0, 0])
    for r in (
        qs24.order_by().annotate(_d=TruncDate("created_at", tzinfo=MOSCOW_TZ), _h=ExtractHour("created_at", tzinfo=MOSCOW_TZ))
        .values("_d", "_h").annotate(h=Count("pk", filter=Q(is_bot=False)), b=Count("pk", filter=Q(is_bot=True)))
    ):
        hourly[(r["_d"], int(r["_h"]))] = [r["h"], r["b"]]
    local = timezone.localtime(now, MOSCOW_TZ)
    slots = [local - timedelta(hours=23 - i) for i in range(24)]
    series_h = [hourly[(s.date(), s.hour)][0] for s in slots]
    series_b = [hourly[(s.date(), s.hour)][1] for s in slots]
    labels = [f"{s.hour:02d}:00" for s in slots]

    paths = Counter()
    for r in qs24.filter(is_bot=False).order_by().values("path").annotate(c=Count("pk")).order_by("-c")[:80]:
        paths[_normalize_path(r["path"])] += r["c"]
    bots = Counter()
    for r in qs24.filter(is_bot=True).order_by().values("user_agent").annotate(c=Count("pk")).order_by("-c")[:200]:
        bots[_bot_name(r["user_agent"])] += r["c"]

    return {
        "human": a["human"], "bot": a["bot"], "people": a["people"], "mobile": a["mobile"],
        "bot_share": _rate(a["bot"], a["human"] + a["bot"]),
        "human_prev": p["human"], "bot_prev": p["bot"],
        "bot_daily_avg": round(week_bot / 7.0, 1),
        "labels": labels, "series_human": series_h, "series_bot": series_b,
        "top_paths": [{"path": k, "count": v} for k, v in paths.most_common(6)],
        "top_bots": [{"name": k, "count": v} for k, v in bots.most_common(5)],
    }


# ---------- сигналы ---------- #

LEVEL_ORDER = {"bad": 0, "warn": 1, "good": 2, "info": 3}
RADAR_HINTS = {
    "generations": "Проверь форму создания теста и работу AI-ключа «Генерация тестов».",
    "registrations": "Проверь регистрацию и вход, а также откуда идёт трафик.",
    "payments": "Проверь платёжную форму и вебхук банка: оплаты могут не доходить.",
    "attempts": "Посмотри, открываются ли ссылки на тесты.",
    "visitors": "Проверь, что сайт открывается и нет сбоя на стороне хостинга или DNS.",
    "ai_errors": "Открой «API-ключи»: возможно, закончился лимит или ключ отозван.",
}


def _pulse_signals(ctx):
    sig = []

    def add(sid, lvl, ic, title, text, goto=None, goto_label="Открыть", score=50):
        sig.append({"id": sid, "lvl": lvl, "ic": ic, "title": title, "text": text,
                    "goto": goto, "goto_label": goto_label, "score": int(score)})

    # --- аномалии относительно обычного для этого дня недели и времени суток ---
    for r in ctx["radar"]:
        if not r["ready"]:
            continue
        z, act, exp = r["z"], r["actual"], r["expected"]
        when = "сегодня" if r["window"] == "today" else "вчера"
        label = r["label"].lower()
        score = min(99, 52 + abs(z) * 8)
        if r["key"] == "ai_errors":
            if z >= 3 and act >= 5:
                add("an-ai_errors", "bad", "cpu", f"Всплеск ошибок AI: {_fmt_int(act)} {when}",
                    f"Обычно в это время около {_fmt_int(exp)}. {RADAR_HINTS['ai_errors']}", "#sec-keys", "К ключам", score + 10)
            elif z >= ANOMALY_Z and act >= 4:
                add("an-ai_errors", "warn", "cpu", f"Ошибок AI больше обычного: {_fmt_int(act)} {when}",
                    f"Обычно около {_fmt_int(exp)}. {RADAR_HINTS['ai_errors']}", "#sec-keys", "К ключам", score)
            continue
        if z <= -ANOMALY_Z and exp >= 6:
            add(f"an-{r['key']}", "warn", "trend", f"{r['label']} ниже обычного: {_fmt_int(act)} {when}",
                f"Обычно в {'это время' if r['window'] == 'today' else 'этот день'} ({r['weekday']}) около {_fmt_int(exp)}. {RADAR_HINTS[r['key']]}",
                "#sec-audience" if r["key"] != "payments" else "#sec-money", "Открыть", score)
        elif z >= ANOMALY_Z and act >= 5:
            add(f"an-{r['key']}", "good", "trend", f"{r['label']} выше обычного: {_fmt_int(act)} {when}",
                f"Обычно около {_fmt_int(exp)}. Всплеск по {label}: стоит понять, откуда он, пока он не прошёл.",
                "#sec-audience" if r["key"] != "payments" else "#sec-money", "Открыть", score)

    # --- потерянные деньги ---
    pay = ctx["payments"]
    stuck = pay["pending_ages"][1]["count"] + pay["pending_ages"][2]["count"]
    stuck_sum = pay["pending_ages"][1]["amount"] + pay["pending_ages"][2]["amount"]
    if stuck:
        add("pay-stuck", "warn", "card", f"{stuck} {_plural(stuck, 'платёж завис', 'платежа зависли', 'платежей зависли')} в ожидании на {_fmt_rub(stuck_sum)}",
            "Ожидают от часа до недели. Возможно, человек заплатил, а статус не обновился: проверь и выдай доступ.", "#sec-payments", "К платежам", 74)
    if pay["failed"]["count"] >= 3:
        rate = _rate(pay["failed"]["count"], pay["failed"]["count"] + pay["ok"]["count"] + pay["pending"]["count"])
        add("pay-failed", "warn", "wallet", f"Не прошло {pay['failed']['count']} {_plural(pay['failed']['count'], 'платёж', 'платежа', 'платежей')} на {_fmt_rub(pay['failed']['amount'])}",
            f"Это {rate:.0f}% попыток оплаты за период. "
            + (f"{pay['lost_customers_count']} {_plural(pay['lost_customers_count'], 'человек так и не оплатил', 'человека так и не оплатили', 'человек так и не оплатили')}: им можно написать." if pay["lost_customers_count"] else "Все они потом оплатили."),
            "#sec-money", "Подробнее", 70 + min(15, pay["failed"]["amount"] / 1000))
    sr, sp = pay["success_rate"], pay["success_rate_prev"]
    if sr is not None and sp is not None and pay["ok"]["count"] + pay["failed"]["count"] >= 8 and sr <= sp - 15:
        add("pay-rate", "warn", "card", f"Доля успешных оплат упала до {sr:.0f}%", f"В прошлом периоде было {sp:.0f}%. Проверь платёжную форму и банк.", "#sec-payments", "К платежам", 72)
    if pay["at_risk"]["count"]:
        add("churn-risk", "warn", "clock",
            f"Под риском {_fmt_rub(pay['at_risk']['amount'])}: {pay['at_risk']['count']} {_plural(pay['at_risk']['count'], 'подписка кончается', 'подписки кончаются', 'подписок кончаются')} за 7 дней",
            "Сумма считается по последнему платежу каждого. Напиши им до окончания, список в блоке «Подписки заканчиваются».", "#churn-card", "К списку", 66)

    # --- деньги: прогноз, темп, рекорд, ARPU ---
    m = ctx["money"]
    if m["day"] >= 5 and m["last_month_total"] > 0 and m["forecast_delta"] is not None:
        if m["forecast_delta"] <= -15:
            add("fc", "warn", "trend", f"Месяц закроется около {_fmt_rub(m['forecast'])}, это {abs(m['forecast_delta']):.0f}% ниже прошлого",
                f"Накоплено {_fmt_rub(m['mtd'])} за {m['day']} {_plural(m['day'], 'день', 'дня', 'дней')}, темп {_fmt_rub(m['run_rate'])} в день. В прошлом месяце было {_fmt_rub(m['last_month_total'])}.", "#sec-money", "Прогноз", 64)
        elif m["forecast_delta"] >= 15:
            add("fc", "good", "trend", f"Месяц идёт на {_fmt_rub(m['forecast'])}, на {m['forecast_delta']:.0f}% выше прошлого",
                f"Накоплено {_fmt_rub(m['mtd'])}, темп {_fmt_rub(m['run_rate'])} в день. В прошлом месяце: {_fmt_rub(m['last_month_total'])}.", "#sec-money", "Прогноз", 55)
    if m["record"]:
        add("record", "good", "crown", f"Рекордный день за 8 недель: {_fmt_rub(m['today'])}",
            f"Прежний максимум за этот срок был {_fmt_rub(m['record_prev'])}.", "#sec-money", "Деньги", 60)

    ar = ctx["arpu"]
    if ar["arpu"]["delta"] is not None and ar["revenue"]["prev"] and ar["payers"]["prev"]:
        ad, rd, pd = ar["arpu"]["delta"], ar["revenue"]["delta"] or 0, ar["payers"]["delta"] or 0
        if ad <= -15 and pd >= 15:
            top = max(ar["plans"], key=lambda p: p["payers"] - p["payers_prev"], default=None)
            grew = f" Больше всего прибавил «{top['label']}»." if top and top["payers"] > top["payers_prev"] else ""
            add("arpu", "info", "coin", f"ARPU {ad:.0f}% при росте платящих на {pd:.0f}%",
                f"Выручка {'выросла' if rd >= 0 else 'просела'} на {abs(rd):.0f}%, но платящих стало заметно больше, а средний чек меньше: пришли недорогие тарифы.{grew}", "#sec-money", "Разложение", 58)
        elif ad >= 20 and pd <= 5:
            add("arpu", "good", "coin", f"Средний чек вырос на {ad:.0f}%", f"Платящих почти столько же ({ar['payers']['cur']}), но каждый платит больше: ARPU {_fmt_rub(ar['arpu']['cur'])}.", "#sec-money", "Разложение", 52)

    # --- экономика генерации и скорость AI ---
    u = ctx["unit"]
    cpg = u["cost_per_gen"]
    if cpg["cur"] is not None and cpg["delta"] is not None and u["generations"]["cur"] >= 10 and u["generations"]["prev"] >= 10 and cpg["delta"] >= 20:
        top = u["models"][0] if u["models"] else None
        add("cpg", "warn", "coin", f"Генерация подорожала на {cpg['delta']:.0f}%: ${cpg['cur']:.3f} вместо ${cpg['prev']:.3f}",
            "Растёт расход AI на один тест. " + (f"Больше всего тратит «{top['label']}» ({top['share']:.0f}% расхода): проверь, не переключилась ли модель." if top else "Проверь модель и длину ответов."),
            "#sec-ai", "К AI", 68)
    if u["ai_share_of_revenue"] is not None and u["ai_share_of_revenue"] >= 40:
        add("margin", "warn", "coin", f"AI съедает {u['ai_share_of_revenue']:.0f}% выручки", f"Выручка за период {_fmt_rub(ctx['arpu']['revenue']['cur'])}, после расходов на AI остаётся около {_fmt_rub(u['margin_rub'])}.", "#sec-ai", "К AI", 69)
    ln, lb = u["latency"]["now"], u["latency"]["base"]
    if ln["n"] >= 15 and lb["n"] >= 30 and lb["p95"] and ln["p95"] >= lb["p95"] * 1.5 and ln["p95"] >= 6000:
        add("latency", "warn", "gauge", f"AI стал медленнее: 95% ответов укладываются в {ln['p95'] / 1000:.1f} с",
            f"Неделей раньше было {lb['p95'] / 1000:.1f} с. Типичный ответ: {ln['p50'] / 1000:.1f} с. Проверь модель и нагрузку у провайдера.", "#sec-ai", "К AI", 62)

    # --- продукт ---
    act, act_p = ctx["activation"]["cur"], ctx["activation"]["prev"]
    if act["n"] >= 15:
        share = act["within_24h"] / act["n"] * 100
        share_p = act_p["within_24h"] / act_p["n"] * 100 if act_p["n"] >= 15 else None
        if share_p is not None and share <= share_p - 10:
            add("activation", "warn", "funnel", f"Новички реже создают тест в первые сутки: {share:.0f}% вместо {share_p:.0f}%",
                f"Из {act['n']} зарегистрированных за период тест за 24 часа создали {act['within_24h']}. Посмотри первый экран после регистрации.", "#sec-audience", "К воронке", 63)
        elif share < 25:
            add("activation", "info", "funnel", f"Только {share:.0f}% новичков создают тест в первые сутки",
                f"Из {act['n']} зарегистрированных: {act['within_24h']} за 24 часа, {act['ever']} когда-либо. Основная потеря на первом шаге.", "#sec-audience", "К воронке", 50)
    hot = ctx["hot_free"]
    if hot["count"]:
        add("hot", "info", "bolt", f"{hot['count']} {_plural(hot['count'], 'бесплатный пользователь активно', 'бесплатных пользователя активно', 'бесплатных пользователей активно')} генерируют тесты",
            f"От {HOT_FREE_MIN_GENS} тестов за две недели и ни одной оплаты. Это самые тёплые кандидаты на подписку.", "#hot-card", "Список", 56)

    # --- трафик и боты ---
    t = ctx["traffic"]
    if t["bot"] >= 200 and t["bot_daily_avg"] and t["bot"] >= t["bot_daily_avg"] * 2.5:
        who = t["top_bots"][0]["name"] if t["top_bots"] else "боты"
        add("bots", "info", "shield", f"Ботов вдвое больше обычного: {_fmt_int(t['bot'])} за сутки",
            f"Обычно около {_fmt_int(t['bot_daily_avg'])}. Больше всего запросов от «{who}». На выручку не влияет, но грузит сервер.", "#traffic-card", "Трафик", 40)

    sig.sort(key=lambda s: (LEVEL_ORDER[s["lvl"]], -s["score"]))
    return sig


# ---------- эндпоинты ---------- #

def _build_pulse(now, today, period):
    local = timezone.localtime(now, MOSCOW_TZ)
    hour_float = local.hour + local.minute / 60.0
    usd = _usd_rub()
    payers_cur = Payment.objects.filter(status="completed", created_at__date__range=period.range).order_by().values("staff_id").distinct().count()
    payers_prev = Payment.objects.filter(status="completed", created_at__date__range=period.prev_range).order_by().values("staff_id").distinct().count()

    ctx = {
        "radar": _pulse_radar(today, hour_float),
        "payments": _pulse_payments(now, period),
        "money": _pulse_money(now, today, period),
        "arpu": _pulse_arpu(period, payers_cur, payers_prev),
        "unit": _pulse_unit(now, period, usd),
        "activation": {"cur": _activation_for(period.range), "prev": _activation_for(period.prev_range)},
        "retention": _pulse_retention(today),
        "heatmap": _pulse_heatmap(today),
        "hot_free": _pulse_hot_free(now, today),
        "traffic": _pulse_traffic(now),
    }
    ctx["signals"] = _pulse_signals(ctx)
    ctx["generated_at"] = _local_str(now, "%H:%M:%S")
    ctx["usd_rub"] = usd
    ctx["period"] = {"key": period.key, "start": period.start.isoformat(), "end": period.end.isoformat(), "days": period.days}
    ctx["ok"] = True
    return ctx


@require_GET
@superuser_json
def admin_dashboard_pulse_api(request):
    now = timezone.now()
    today = timezone.localdate()
    period = _parse_period(request, today)
    key = f"adm_pulse:{period.key}:{period.start}:{period.end}:{today}"
    if request.GET.get("fresh") != "1":
        hit = cache.get(key)
        if hit is not None:
            return JsonResponse(hit)
    payload = _build_pulse(now, today, period)
    cache.set(key, payload, PULSE_CACHE_SECONDS)
    return JsonResponse(payload)


@require_GET
@superuser_json
def admin_dashboard_events_api(request):
    """Последние события платформы одной лентой: деньги, люди, тесты, сбои."""
    from .models import AdEvent

    now = timezone.now()
    since = now - timedelta(hours=EVENT_WINDOW_H)
    events = []

    def add(kind, pk, ts, tone, title, text="", group="system"):
        events.append({
            "id": f"{kind}:{pk}", "ts": ts.isoformat(), "kind": kind, "tone": tone, "group": group,
            "title": title, "text": text, "hm": _local_str(ts, "%H:%M:%S"), "date": _local_str(ts, "%d.%m"),
        })

    pays = list(Payment.objects.filter(created_at__gte=since).select_related("subscription").order_by("-created_at")[:14])
    surveys = list(Survey.objects.filter(created_at__gte=since).order_by("-created_at")[:14])
    joined = list(_real_users().filter(date_joined__gte=since).order_by("-date_joined")[:10])
    fails = list(APIKeyUsage.objects.filter(timestamp__gte=since, success=False).select_related("api_key").order_by("-timestamp")[:8])
    attempts = list(TestAttempt.objects.filter(created_at__gte=since).select_related("survey").order_by("-created_at")[:8])
    ads = list(AdEvent.objects.filter(created_at__gte=since, status__in=("found", "error")).order_by("-created_at")[:8])

    ids = {p.staff_id for p in pays} | {s.id_staff for s in surveys}
    names = {u.id_staff: u for u in AuthUser.objects.filter(id_staff__in=ids)}

    for p in pays:
        who = _user_name(names.get(p.staff_id))
        plan = _pulse_plan_label(p.subscription.plan_name) if p.subscription else "тариф"
        if p.status == "completed":
            add("pay", p.id, p.created_at, "good", f"Оплата {_fmt_rub(_rub(p.amount))}", f"{who}, {plan}", "money")
        elif p.status == "failed":
            add("pay", p.id, p.created_at, "bad", f"Платёж не прошёл, {_fmt_rub(_rub(p.amount))}", f"{who}, {plan}", "money")
        else:
            add("pay", p.id, p.created_at, "warn", f"Платёж ждёт, {_fmt_rub(_rub(p.amount))}", f"{who}, {plan}", "money")
    for u in joined:
        add("reg", u.id_staff, u.date_joined, "info", "Новый пользователь", u.username, "people")
    for s in surveys:
        add("gen", s.pk, s.created_at, "info", f"Тест «{(s.title or 'без названия')[:60]}»",
            f"{_user_name(names.get(s.id_staff))}, {s.questions_count or 0} {_plural(s.questions_count or 0, 'вопрос', 'вопроса', 'вопросов')}", "people")
    for a in attempts:
        pct = round(a.score * 100 / a.total_questions) if a.total_questions else 0
        add("try", a.pk, a.created_at, "info", f"Прохождение: {pct}%", (a.survey.title or "")[:70] if a.survey_id else "", "people")
    for f in fails:
        add("err", f.pk, f.timestamp, "bad", "Ошибка AI", f"{f.api_key.name if f.api_key_id else 'ключ'}, {f.model_name or '—'}", "system")
    for e in ads:
        if e.status == "found":
            add("ad", e.pk, e.created_at, "good", f"Реклама получена +{float(e.show_price or 0):.3f} ₽", "гость" if e.is_guest else "пользователь", "money")
        else:
            add("ad", e.pk, e.created_at, "warn", "Реклама не пришла", e.error_code or "ошибка запроса", "system")

    events.sort(key=lambda x: x["ts"], reverse=True)
    return JsonResponse({"ok": True, "now": now.isoformat(), "events": events[:EVENT_LIMIT]})



# --------------------------------------------------------------------------- #
#  Живая карта: кто и где сейчас на сайте (по TrafficLog за последние минуты)
# --------------------------------------------------------------------------- #

JOURNEY_WINDOW_MIN = 15
JOURNEY_ACTIVE_SEC = 90
JOURNEY_ROW_LIMIT = 4000
JOURNEY_STAGES = [
    {"key": "home", "label": "Главная"},
    {"key": "auth", "label": "Вход"},
    {"key": "create", "label": "Создание"},
    {"key": "builder", "label": "Конструктор"},
    {"key": "take", "label": "Прохождение"},
    {"key": "results", "label": "Результаты"},
    {"key": "money", "label": "Оплата"},
    {"key": "other", "label": "Прочее"},
]


def _stage_of(path):
    p = (path or "").lower()
    if any(w in p for w in ("оплат", "платеж", "платёж", "тариф", "payment", "pricing", "premium", "подписк")):
        return "money"
    if any(w in p for w in ("регистр", "логин", "вход", "auth", "login", "register", "пароль")):
        return "auth"
    if any(w in p for w in ("результат", "дашборд", "result")):
        return "results"
    if any(w in p for w in ("пройти", "прохожд")):
        return "take"
    if any(w in p for w in ("конструктор", "предпросмотр", "редактор", "тест |")):
        return "builder"
    if any(w in p for w in ("создать", "создание", "генерац", "create")):
        return "create"
    if any(w in p for w in ("главн", "home", "лендинг", "для преподавателей", "для учеников", "нейросеть")) or p in ("/", ""):
        return "home"
    return "other"


def _device_of(ua):
    u = (ua or "").lower()
    return "mobile" if any(w in u for w in ("mobile", "android", "iphone", "ipad")) else "desktop"


def _mask_ip(ip):
    parts = str(ip).split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.*.*"
    return str(ip)[:9] + "…"


@require_GET
@superuser_json
def admin_dashboard_journey_api(request):
    now = timezone.now()
    since = now - timedelta(minutes=JOURNEY_WINDOW_MIN)
    rows = list(
        TrafficLog.objects.filter(created_at__gte=since, is_bot=False)
        .order_by("-created_at")
        .values_list("ip", "path", "user_agent", "created_at")[:JOURNEY_ROW_LIMIT]
    )
    bots_5m = TrafficLog.objects.filter(created_at__gte=now - timedelta(minutes=5), is_bot=True).count()

    people = {}
    for ip, path, ua, ts in rows:  # от новых к старым
        rec = people.get(ip)
        stage = _stage_of(path)
        if rec is None:
            rec = people[ip] = {
                "ip": ip, "stage": stage, "path": path, "last": ts, "first": ts,
                "hits": 0, "device": _device_of(ua), "trail": [],
            }
        rec["hits"] += 1
        rec["first"] = ts
        if not rec["trail"] or rec["trail"][-1] != stage:
            rec["trail"].append(stage)

    # опознаём: зарегистрированный пользователь или гостевой профиль
    names = {}
    try:
        from .models import UserIPHistory

        for h in UserIPHistory.objects.filter(ip_address__in=list(people)).select_related("user").order_by("last_seen"):
            if h.user and not h.user.username.startswith("guest_") and len(h.user.username) < 40:
                names[h.ip_address] = h.user.username
    except Exception:
        pass
    guests = set()
    try:
        guests = set(
            AuthUser.objects.filter(hash_user_id__in=list(people), username__startswith="guest_")
            .values_list("hash_user_id", flat=True)
        )
    except Exception:
        pass

    label_of = {s["key"]: s["label"] for s in JOURNEY_STAGES}
    items = []
    for rec in people.values():
        age = max(0, int((now - rec["last"]).total_seconds()))
        kind = "user" if rec["ip"] in names else "guest" if rec["ip"] in guests else "visitor"
        items.append({
            "id": rec["ip"].replace(".", "-").replace(":", "-"),
            "ip": _mask_ip(rec["ip"]),
            "kind": kind,
            "name": names.get(rec["ip"]) or "",
            "stage": rec["stage"],
            "page": rec["path"],
            "age_sec": age,
            "active": age <= JOURNEY_ACTIVE_SEC,
            "hits": rec["hits"],
            "device": rec["device"],
            "minutes": max(1, int((rec["last"] - rec["first"]).total_seconds() // 60) + 1),
            "trail": [label_of.get(t, t) for t in reversed(rec["trail"])][-6:],
        })
    items.sort(key=lambda i: i["age_sec"])

    by_stage = {s["key"]: 0 for s in JOURNEY_STAGES}
    for i in items:
        if i["active"]:
            by_stage[i["stage"]] += 1
    return JsonResponse({
        "ok": True,
        "now": now.isoformat(),
        "window_min": JOURNEY_WINDOW_MIN,
        "active_sec": JOURNEY_ACTIVE_SEC,
        "stages": JOURNEY_STAGES,
        "items": items[:120],
        "total": len(items),
        "active": sum(1 for i in items if i["active"]),
        "by_stage": by_stage,
        "mobile": sum(1 for i in items if i["device"] == "mobile"),
        "bots_5m": bots_5m,
    })


# --------------------------------------------------------------------------- #
#  Досье пользователя (открывается кликом по платежу)
# --------------------------------------------------------------------------- #

@require_GET
@superuser_json
def admin_dashboard_user_api(request):
    raw = (request.GET.get("staff_id") or "").strip()
    try:
        staff_id = uuid.UUID(raw)
    except ValueError:
        return JsonResponse({"ok": False, "error": "Неверный идентификатор пользователя."}, status=400)

    now = timezone.now()
    user = AuthUser.objects.filter(id_staff=staff_id).first()

    pays = list(Payment.objects.filter(staff_id=staff_id).select_related("subscription").order_by("-created_at")[:60])
    pay_items = []
    ok_sum = ok_n = fail_n = pend_n = 0
    for p in pays:
        sub = p.subscription
        if p.status == "completed":
            ok_sum += p.amount or 0
            ok_n += 1
        elif p.status == "failed":
            fail_n += 1
        else:
            pend_n += 1
        pay_items.append({
            "id": p.id,
            "order_id": p.order_id,
            "payment_id": p.payment_id,
            "amount": _rub(p.amount),
            "status": p.status,
            "created_at": _local_str(p.created_at, "%d.%m.%Y %H:%M:%S"),
            "plan_label": _pulse_plan_label(sub.plan_name if sub else ""),
        })

    sub = Subscription.objects.filter(staff_id=staff_id, status="active", end_date__gt=now).order_by("-end_date").first()
    last_sub = sub or Subscription.objects.filter(staff_id=staff_id).order_by("-end_date").first()

    surveys_qs = Survey.objects.filter(id_staff=staff_id)
    surveys = list(surveys_qs.order_by("-created_at").annotate(attempts_n=Count("attempts"))[:6])
    gens_total = surveys_qs.count()
    attempts_total = TestAttempt.objects.filter(survey__id_staff=staff_id).count()
    first_gen = surveys_qs.order_by("created_at").values_list("created_at", flat=True).first()
    gens_30 = surveys_qs.filter(created_at__gte=now - timedelta(days=30)).count()

    ips = []
    try:
        from .models import UserIPHistory

        if user:
            for h in UserIPHistory.objects.filter(user=user).order_by("-last_seen")[:5]:
                ips.append({
                    "ip": h.ip_address, "last": _local_str(h.last_seen), "hits": h.hits,
                    "device": _device_of(h.user_agent),
                })
    except Exception:
        pass

    username = user.username if user else ""
    return JsonResponse({
        "ok": True,
        "user": {
            "staff_id": str(staff_id),
            "exists": user is not None,
            "username": username if len(username) < 40 else "Гость",
            "is_guest": username.startswith("guest_") or len(username) >= 40,
            "email": (user.email if user else "") or "",
            "phone": (getattr(user, "phone", "") if user else "") or "",
            "joined": _local_str(user.date_joined) if user else None,
            "last_login": _local_str(user.last_login) if user and user.last_login else None,
            "test_balance": user.test_balance if user else 0,
        },
        "subscription": {
            "active": bool(sub),
            "plan": last_sub.get_human_plan() if last_sub else "",
            "end": _local_str(last_sub.end_date, "%d.%m.%Y") if last_sub and last_sub.end_date else None,
        },
        "money": {
            "paid": _rub(ok_sum), "paid_n": ok_n, "failed_n": fail_n, "pending_n": pend_n,
            "first_payment": pay_items[-1]["created_at"] if pay_items else None,
        },
        "payments": pay_items,
        "product": {
            "generations": gens_total, "generations_30d": gens_30, "attempts": attempts_total,
            "first_generation": _local_str(first_gen, "%d.%m.%Y") if first_gen else None,
            "surveys": [
                {
                    "title": sv.title, "survey_id": str(sv.survey_id), "attempts": sv.attempts_n,
                    "views": sv.view_count, "created": _local_str(sv.created_at, "%d.%m %H:%M"),
                }
                for sv in surveys
            ],
        },
        "ips": ips,
    })
