"""Доступ: только вход + флаг enabled; всё остальное — 404, чтобы трекер не светился."""
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from .models import TrackerProfile

WRITES_PER_MINUTE = 60


def _auto_allowed(user):
    """Владелец включается сам: суперпользователь или email из TRACKER_ALLOWED_EMAILS."""
    if getattr(settings, "TRACKER_AUTO_ENABLE_SUPERUSERS", True) and user.is_superuser:
        return True
    allowed = {e.strip().lower() for e in getattr(settings, "TRACKER_ALLOWED_EMAILS", [])}
    return bool(user.email) and user.email.lower() in allowed


def get_profile(user):
    if not user.is_authenticated:
        return None
    profile, _ = TrackerProfile.objects.get_or_create(user=user)
    if not profile.enabled and _auto_allowed(user):
        profile.enabled = True
        profile.save(update_fields=["enabled"])
    return profile


def tracker_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        profile = get_profile(request.user)
        if profile is None or not profile.enabled:
            raise Http404
        request.tracker = profile
        if request.method == "POST" and _rate_limited(request.user.pk):
            return JsonResponse({"ok": False, "error": "Слишком часто. Подожди минуту."}, status=429)
        return view(request, *args, **kwargs)

    return wrapper


def _rate_limited(user_id):
    """Лимит записей в минуту. Не полагается на возврат cache.incr: разные кэш-бэкенды
    возвращают из incr то int, то None. При сбое кэша лимит не блокирует работу (fail-open)."""
    key = f"tracker:rl:{user_id}"
    try:
        cache.add(key, 0, timeout=60)
        count = cache.incr(key)
        if not isinstance(count, int):
            count = cache.get(key)
        return isinstance(count, int) and count > WRITES_PER_MINUTE
    except Exception:
        return False


def write_api(view):
    """POST-эндпоинт: доступ + CSRF (стандартный middleware) + лимит записей (внутри tracker_required)."""
    return require_POST(tracker_required(view))


def get_owned(model, user, **lookup):
    """Единственный способ достать объект по id: всегда с фильтром по владельцу."""
    return get_object_or_404(model, owner=user, **lookup)
