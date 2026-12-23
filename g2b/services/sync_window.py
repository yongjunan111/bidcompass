"""Explicit inclusive recovery windows, independent of moving wall-clock lookbacks."""
from datetime import date, timedelta


def sync_dates(now, days, start_date=None, end_date=None):
    if bool(start_date) != bool(end_date):
        raise ValueError('--start-date and --end-date must be supplied together')
    start = date.fromisoformat(start_date) if start_date else now.date() - timedelta(days=max(days, 1))
    end = date.fromisoformat(end_date) if end_date else now.date()
    if start > end or end > now.date():
        raise ValueError('invalid or future collection date range')
    return start.strftime('%Y%m%d'), end.strftime('%Y%m%d')
