"""Project Discovery Engine for RepoMind AI."""

from repomind.discovery.architecture_detector import ArchitectureDetector
from repomind.discovery.dependency_detector import DependencyDetector
from repomind.discovery.engine import ProjectDiscoveryEngine
from repomind.discovery.framework_detector import FrameworkDetector
from repomind.discovery.language_detector import LanguageDetector
from repomind.discovery.models import (
    ArchitectureSummary,
    CIConfigInfo,
    DependencyInfo,
    EntryPointInfo,
    FrameworkMatch,
    LanguageStat,
    ProjectDiscoveryResult,
)

__all__ = [
    "ArchitectureDetector",
    "ArchitectureSummary",
    "CIConfigInfo",
    "DependencyDetector",
    "DependencyInfo",
    "EntryPointInfo",
    "FrameworkDetector",
    "FrameworkMatch",
    "LanguageDetector",
    "LanguageStat",
    "ProjectDiscoveryEngine",
    "ProjectDiscoveryResult",
]
