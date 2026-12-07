"""Access-control and lookup exceptions, turned into responses by handlers in main.py."""


class NotAuthenticated(Exception):
    """No valid signed-in session: send the user to the login page."""


class Forbidden(Exception):
    """Signed in, but not allowed to do this."""


class NotFound(Exception):
    """The requested record does not exist or is not visible."""
