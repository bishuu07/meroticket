"""Small request middleware."""


class IdleSessionMiddleware:
    """Make every session follow the inactivity limit (settings.SESSION_COOKIE_AGE).

    Logins made before the 8-minute rule stored their own length in the session ("Remember me"
    = 30 days, or "until browser closes"). Drop that so SESSION_COOKIE_AGE applies to them too.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        session = getattr(request, "session", None)
        if session is not None and session.get("_session_expiry") is not None:
            session.set_expiry(None)  # back to the site-wide inactivity limit
        return self.get_response(request)
