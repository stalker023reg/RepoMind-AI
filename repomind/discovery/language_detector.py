"""Extensible programming language detector from repository file trees."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import PurePosixPath

from repomind.discovery.models import LanguageStat

# Source code extensions -> canonical language name (extensible registry)
EXTENSION_LANGUAGE_MAP: dict[str, str] = {
    ".py": "Python",
    ".pyi": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".mts": "TypeScript",
    ".cts": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".sol": "Solidity",
    ".vy": "Vyper",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".cs": "C#",
    ".cpp": "C++",
    ".cc": "C++",
    ".cxx": "C++",
    ".hpp": "C++",
    ".c": "C",
    ".h": "C/C++",
    ".rb": "Ruby",
    ".php": "PHP",
    ".swift": "Swift",
    ".sh": "Shell",
    ".bash": "Shell",
    ".zsh": "Shell",
    ".ps1": "PowerShell",
    ".sql": "SQL",
    ".proto": "Protobuf",
}

# Special filename markers for language/runtime identification
FILENAME_LANGUAGE_MAP: dict[str, str] = {
    "pyproject.toml": "Python",
    "requirements.txt": "Python",
    "setup.py": "Python",
    "tsconfig.json": "TypeScript",
    "foundry.toml": "Solidity",
    "go.mod": "Go",
    "cargo.toml": "Rust",
    "gemfile": "Ruby",
    "composer.json": "PHP",
}


class LanguageDetector:
    """Detects programming languages from a list of repository file paths."""

    def __init__(self, extra_extensions: dict[str, str] | None = None) -> None:
        self.ext_map = dict(EXTENSION_LANGUAGE_MAP)
        if extra_extensions:
            self.ext_map.update({k.lower(): v for k, v in extra_extensions.items()})

    def register_extension(self, ext: str, language: str) -> None:
        """Register an additional extension -> language mapping dynamically."""
        normalized = ext if ext.startswith(".") else f".{ext}"
        self.ext_map[normalized.lower()] = language

    def detect(self, file_paths: list[str]) -> list[LanguageStat]:
        """Compute ranked language distribution across recognized source files."""
        counts: Counter[str] = Counter()
        exts_used: dict[str, set[str]] = defaultdict(set)

        for path in file_paths:
            p = PurePosixPath(path)
            ext = p.suffix.lower()
            if ext in self.ext_map:
                lang = self.ext_map[ext]
                counts[lang] += 1
                exts_used[lang].add(ext)

        # Fallback to config markers if zero source extensions were matched
        if not counts:
            for path in file_paths:
                fname = PurePosixPath(path).name.lower()
                if fname in FILENAME_LANGUAGE_MAP:
                    lang = FILENAME_LANGUAGE_MAP[fname]
                    counts[lang] += 1
                    exts_used[lang].add(fname)

        total_code_files = sum(counts.values())
        if total_code_files == 0:
            return []

        return [
            LanguageStat(
                name=lang,
                file_count=cnt,
                share_percent=round((cnt / total_code_files) * 100.0, 2),
                extensions=sorted(exts_used[lang]),
            )
            for lang, cnt in counts.most_common()
        ]
