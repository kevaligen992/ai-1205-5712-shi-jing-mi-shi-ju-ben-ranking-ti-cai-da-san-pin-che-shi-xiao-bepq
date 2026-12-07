"""Theme sliding-window spread and MMR reranking subpackage."""

from .contracts import DiversifiedItem, DiversityMetrics, SUPPORTED_THEMES, ThemeCandidate, ThemeSpreadPlan
from .service import ThemeSlidingSpreadService

__all__ = [
    "DiversifiedItem",
    "DiversityMetrics",
    "SUPPORTED_THEMES",
    "ThemeCandidate",
    "ThemeSlidingSpreadService",
    "ThemeSpreadPlan",
]
