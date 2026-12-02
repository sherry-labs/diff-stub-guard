"""Diff-scoped Python guardrails."""

from .analysis import analyze_files
from .models import AnalysisResult, Config, FileDiff, Finding, Severity

__version__ = "0.1.0"

__all__ = [
    "AnalysisResult",
    "Config",
    "FileDiff",
    "Finding",
    "Severity",
    "__version__",
    "analyze_files",
]
