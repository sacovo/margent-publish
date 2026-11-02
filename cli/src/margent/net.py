"""HTTP for calls that carry a credential: never follow a redirect."""

import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies Authorization onto any redirect target; a redirect is an error here."""

    def redirect_request(self, *args, **kwargs):
        return None


opener = urllib.request.build_opener(_NoRedirect)
