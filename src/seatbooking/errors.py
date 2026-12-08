"""Errors the API turns into HTTP status codes (see api.py)."""


class BookingError(Exception):
    status_code = 400


class SeatsUnavailable(BookingError):
    status_code = 409


class HoldInvalid(BookingError):
    """The hold does not exist, expired, belongs to someone else, or was already confirmed or released."""

    status_code = 409


class LimitReached(BookingError):
    """The user would hold or own more seats in one show than allowed."""

    status_code = 409


class NotFound(BookingError):
    status_code = 404


class ShowtimeTaken(BookingError):
    """The event already has a showtime at that moment."""

    status_code = 409
