"""Read a role-specific .docx résumé and turn one bullet into a sentence.

Only text that is literally in the résumé is ever quoted. A missing, corrupt or
differently laid out résumé yields None, never an exception: drafts then simply
leave the project sentence out.
"""

import os
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DATE = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4}"
_EXPERIENCE_HEADER = re.compile(
    rf"^(?P<name>.+?)(?:\t+|\s{{2,}})(?P<dates>{_DATE}\s*[-–—]\s*(?:{_DATE}|Present|Current))\s*$",
    re.IGNORECASE,
)
_BULLET_MARK = re.compile(r"^[•·▪◦\-*–]\s*")
_EXPERIENCE_SECTIONS = {"EXPERIENCE", "WORK EXPERIENCE", "PROFESSIONAL EXPERIENCE"}
_PROJECT_SECTIONS = {"PROJECTS", "PERSONAL PROJECTS", "TECHNICAL PROJECTS"}

# Words that make a bullet more relevant to a role family; used only to choose
# between bullets of the same entry.
_FAMILY_WORDS = {
    "backend": ("api", "queue", "sqs", "async", "service", "pipeline", "database", "worker"),
    "platform": ("infrastructure", "deploy", "pipeline", "aws", "docker", "kubernetes", "queue"),
    "developer_tools": ("tool", "cli", "sdk", "developer", "workflow", "agent", "extension"),
    "product": ("user", "feature", "ui", "frontend", "product"),
    "applied_ai": ("llm", "model", "agent", "ai", "prompt"),
    "ml": ("model", "training", "ml", "dataset", "inference"),
    "security": ("security", "vulnerab", "scan", "auth", "threat"),
}


def read_paragraphs(path) -> list[str]:
    """Paragraph texts of a .docx: w:t runs concatenated per w:p, hyperlinks included."""
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    paragraphs = []
    for paragraph in root.iter(_W + "p"):
        parts = []
        for element in paragraph.iter():
            if element.tag == _W + "t":
                parts.append(element.text or "")
            elif element.tag == _W + "tab":
                parts.append("\t")
            elif element.tag in (_W + "br", _W + "cr"):
                parts.append(" ")
        text = "".join(parts).strip()
        if text:
            paragraphs.append(text)
    return paragraphs


def _strip_bullet(line: str) -> str:
    return _BULLET_MARK.sub("", line).strip()


def _is_project_header(line: str) -> bool:
    if "|" not in line or len(line) > 70 or line.lower().startswith("tech stack"):
        return False
    name, _, tail = line.partition("|")
    return 0 < len(name.strip()) <= 40 and len(tail.strip()) <= 25 and not name.strip().endswith(".")


def parse_resume(paragraphs: list[str]) -> dict:
    """{"experience": [{name, dates, title, bullets}], "projects": [{name, bullets, stack}]}"""
    experience, projects = [], []
    section = None
    entry = None
    for line in paragraphs:
        heading = line.strip().upper()
        if heading in _EXPERIENCE_SECTIONS:
            section, entry = "experience", None
            continue
        if heading in _PROJECT_SECTIONS:
            section, entry = "projects", None
            continue
        if line.isupper() and len(line) < 30 and not any(c.isdigit() for c in line):
            section, entry = None, None  # EDUCATION, SKILLS, ...
            continue
        if section == "experience":
            header = _EXPERIENCE_HEADER.match(line)
            if header:
                entry = {"name": header["name"].strip(), "dates": header["dates"],
                         "title": None, "bullets": []}
                experience.append(entry)
            elif entry is not None:
                if entry["title"] is None and not _BULLET_MARK.match(line):
                    entry["title"] = line
                else:
                    entry["bullets"].append(_strip_bullet(line))
        elif section == "projects":
            if _is_project_header(line):
                entry = {"name": line.partition("|")[0].strip(), "bullets": [], "stack": None}
                projects.append(entry)
            elif entry is not None:
                if line.lower().startswith("tech stack"):
                    entry["stack"] = line.partition(":")[2].strip()
                else:
                    entry["bullets"].append(_strip_bullet(line))
    return {"experience": experience, "projects": projects}


def resume_path(settings: dict, role_family: str | None) -> Path | None:
    resumes = settings.get("resumes", {})
    filename = resumes.get(role_family or "general") or resumes.get("general")
    directory = settings.get("resume_dir")
    if not filename or not directory:
        return None
    path = Path(os.path.expanduser(directory)) / filename
    return path if path.is_file() else None


def load_resume(settings: dict, role_family: str | None) -> dict | None:
    path = resume_path(settings, role_family)
    if path is None:
        return None
    try:
        return parse_resume(read_paragraphs(path))
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError):
        return None


def _score(bullet: str, role_family: str | None) -> int:
    low = bullet.lower()
    return sum(word in low for word in _FAMILY_WORDS.get(role_family or "", ()))


def bullet_clause(bullet: str) -> str:
    """The bullet cut before its ' — ' tail, with the verb lower-cased."""
    clause = bullet.split(" — ", 1)[0].strip().rstrip(".;, ")
    first, _, rest = clause.partition(" ")
    if first[:1].isupper() and not first[1:].isupper():
        clause = first[0].lower() + first[1:] + (" " + rest if rest else "")
    return clause


def project_sentence(resume: dict | None, name: str | None,
                     role_family: str | None = None) -> str | None:
    """One sentence about the named experience or project, from a real bullet."""
    if not resume or not name:
        return None
    wanted = name.casefold()
    for kind in ("experience", "projects"):
        for entry in resume.get(kind, []):
            if entry["name"].casefold() != wanted or not entry["bullets"]:
                continue
            # max() keeps the earliest bullet on a tie.
            bullet = max(entry["bullets"], key=lambda b: _score(b, role_family))
            clause = bullet_clause(bullet)
            if not clause:
                continue
            if kind == "experience":
                return f"At {entry['name']}, I {clause}."
            return f"In my {entry['name']} project, I {clause}."
    return None
