"""AI Insights: reports the AI writes from MyPortal's records, with sources.

:mod:`.core` describes how a report is made. Each other module registers the
reports for one area.
"""

from __future__ import annotations

from .core import (
    GROUPS, REPORTS, Evidence, InsightError, Report, Section, Source, Subject, create, may_see, register, run, start, write,
)
from . import business, devices, helpdesk, knowledge, security  # noqa: F401 - each registers its reports

__all__ = [
    "GROUPS", "REPORTS", "Evidence", "InsightError", "Report", "Section", "Source", "Subject", "create", "may_see", "register",
    "run", "start", "write",
]
