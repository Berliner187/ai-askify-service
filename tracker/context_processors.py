from .access import get_profile


def tracker(request):
    """Для ссылки в футере: {% if tracker_enabled %}."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {"tracker_enabled": False}
    profile = get_profile(user)
    return {"tracker_enabled": bool(profile and profile.enabled)}
