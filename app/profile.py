"""Presentation and calendar defaults for an independently deployed instance."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    personal: str | None
    work: str | None
    family: str | None
    other_section: str
    show_empty_sections: bool


LEGACY = Profile("Календарь Лёши", "[леша] - personal", "[леша] - work", "family", "оля", True)
PERSONAL = Profile("Личный календарь", None, None, None, "семья", False)
