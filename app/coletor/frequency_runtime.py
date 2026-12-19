"""Operational V2 collector: server authority, sparse observations and receipts.

Only the private source worker supplies snapshots. The public webview has no
method that accepts collection payloads, identities, HTML or proof material.


The runtime is one object made of its parts: what stands under every run (runtime_core), when each
run starts (run_scheduler), the frequency run (run_frequency) with its last steps (run_steps), and
the student report's run (run_report).
"""
from .run_frequency import FrequencyRun
from .run_report import ReportRun
from .run_scheduler import Scheduler
from .run_steps import RunSteps
from .runtime_core import RuntimeCore


class FrequencyRuntime(Scheduler, FrequencyRun, RunSteps, ReportRun, RuntimeCore):
    """The Coletor's runtime: see each part."""
