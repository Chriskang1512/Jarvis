import json
import re
from dataclasses import dataclass
from pathlib import Path


DEFAULT_USER_VOCABULARY = {
    "아야": [
        "아이와",
        "아이아",
        "아야와",
        "아야랑",
        "아예",
        "아연",
        "아연와",
        "아연과",
        "Aja",
        "Aja.",
        "aja",
        "aja.",
    ],
    "유이": ["유이", "유이랑"],
    "만나기": ["마나리", "만나리"],
    "서울역": ["설립"],
    "자비스": ["자비스", "자비스야"],
}

DEFAULT_USER_VOCABULARY_PATH = Path("config") / "user_vocabulary.json"
CALENDAR_STT_PHRASE_ALIASES = {
    "\uc624\ucc9c\uc77c\uc815": "\uc624\uc804 \uc77c\uc815",
}
N8N_STT_ALIASES = ["맨발은", "엔에잇엔", "엔팔엔", "nam", "NAM"]


@dataclass(frozen=True)
class VocabularyCorrection:
    """One STT vocabulary correction."""

    source: str
    target: str
    count: int


@dataclass(frozen=True)
class STTNormalizationResult:
    """Normalized STT text and the corrections applied to it."""

    raw_text: str
    normalized_text: str
    corrections: tuple[VocabularyCorrection, ...]


def normalize_stt_text(text, vocabulary=None):
    """Normalize STT text before intent parsing."""
    raw_text = "" if text is None else str(text)
    normalized_text = normalize_spacing(raw_text)
    corrections = []

    for alias, canonical in CALENDAR_STT_PHRASE_ALIASES.items():
        count = normalized_text.count(alias)

        if count <= 0:
            continue

        normalized_text = normalized_text.replace(alias, canonical)
        corrections.append(VocabularyCorrection(source=alias, target=canonical, count=count))

    for alias in N8N_STT_ALIASES:
        if alias.lower() == "n8":
            normalized_text, count = re.subn(r"(?<![A-Za-z0-9])n8(?!n)", "n8n", normalized_text, flags=re.IGNORECASE)

            if count > 0:
                corrections.append(VocabularyCorrection(source=alias, target="n8n", count=count))

            continue

        count = normalized_text.count(alias)

        if count <= 0:
            continue

        normalized_text = normalized_text.replace(alias, "n8n")
        corrections.append(VocabularyCorrection(source=alias, target="n8n", count=count))

    for alias in WORKFLOW_STT_ALIASES:
        normalized_text, count = re.subn(
            rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])",
            "workflow",
            normalized_text,
            flags=re.IGNORECASE,
        )

        if count > 0:
            corrections.append(VocabularyCorrection(source=alias, target="workflow", count=count))

    for alias in SYSTEM_ECHO_STT_ALIASES:
        normalized_text, count = re.subn(
            re.escape(alias),
            "system.echo",
            normalized_text,
            flags=re.IGNORECASE,
        )

        if count > 0:
            corrections.append(VocabularyCorrection(source=alias, target="system.echo", count=count))

    fixed = load_user_vocabulary() if not vocabulary else vocabulary
    if vocabulary is None:
        approved = load_approved_aliases(fixed)
        if approved:
            pattern = r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(approved, key=len, reverse=True))) + r")(?!\w)"

            def replace_approved(match):
                alias = match.group()
                target = approved[alias]
                corrections.append(VocabularyCorrection(alias, target, 1))
                return target

            normalized_text = re.sub(pattern, replace_approved, normalized_text)

    for canonical, alias in build_alias_pairs(fixed):
        count = normalized_text.count(alias)

        if count <= 0:
            continue

        normalized_text = normalized_text.replace(alias, canonical)
        corrections.append(VocabularyCorrection(source=alias, target=canonical, count=count))

    return STTNormalizationResult(
        raw_text=raw_text,
        normalized_text=normalized_text.replace("n8nn", "n8n"),
        corrections=tuple(corrections),
    )


def normalize_spacing(text):
    """Collapse noisy whitespace from STT output."""
    return re.sub(r"\s+", " ", text).strip()


def load_user_vocabulary(path=None):
    """Load user vocabulary aliases from config with built-in fallback."""
    vocabulary_path = Path(path) if path is not None else DEFAULT_USER_VOCABULARY_PATH

    if not vocabulary_path.exists():
        return dict(DEFAULT_USER_VOCABULARY)

    try:
        with vocabulary_path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError):
        return dict(DEFAULT_USER_VOCABULARY)

    if not isinstance(data, dict):
        return dict(DEFAULT_USER_VOCABULARY)

    return normalize_vocabulary(data)


def normalize_vocabulary(data):
    """Return vocabulary data in canonical -> aliases list form."""
    vocabulary = {}

    for canonical, aliases in data.items():
        if not isinstance(canonical, str) or canonical.strip() == "":
            continue

        vocabulary[canonical.strip()] = normalize_aliases(aliases)

    return vocabulary


def normalize_aliases(aliases):
    """Return a clean alias list from a config value."""
    if isinstance(aliases, str):
        aliases = [aliases]

    if not isinstance(aliases, list):
        return []

    clean_aliases = []

    for alias in aliases:
        if not isinstance(alias, str):
            continue

        clean_alias = alias.strip()

        if clean_alias == "":
            continue

        clean_aliases.append(clean_alias)

    return clean_aliases


def build_alias_pairs(vocabulary):
    """Return alias pairs sorted so longer aliases are replaced first."""
    pairs = []

    for canonical, aliases in vocabulary.items():
        if not isinstance(canonical, str):
            continue

        canonical = canonical.strip()

        if canonical == "":
            continue

        for alias in aliases:
            if alias == canonical:
                continue

            pairs.append((canonical, alias))

    return sorted(pairs, key=lambda pair: len(pair[1]), reverse=True)


def format_corrections(corrections):
    """Return compact correction labels for debug traces."""
    labels = []

    for correction in corrections:
        label = f"{correction.source}->{correction.target}"

        if correction.count > 1:
            label = f"{label}x{correction.count}"

        labels.append(label)

    return labels


N8N_STT_ALIASES = list(dict.fromkeys(list(N8N_STT_ALIASES) + ["nan", "NAN", "n8", "N8"]))
WORKFLOW_STT_ALIASES = ["walk flo", "work flo", "walk flow", "work flow", "워크 플로우"]
SYSTEM_ECHO_STT_ALIASES = [
    "\uc2dc\uc2a4\ud15c\uc5d0\ucf54",
    "\uc2dc\uc2a4\ud15c \uc5d0\ucf54",
    "\uc2dc\uc2a4\ud15c\uc810\uc5d0\ucf54",
    "\uc2dc\uc2a4\ud15c\uc9ec\uc5d0\ucf54",
    "\uc2dc\uc2a4\ud15c \uc810 \uc5d0\ucf54",
    "\uc2dc\uc2a4\ud15c \uc9ec \uc5d0\ucf54",
    "system echo",
]

# Final STT alias overrides kept ASCII-safe for the Windows console code page.
N8N_STT_ALIASES = list(
    dict.fromkeys(
        list(N8N_STT_ALIASES)
        + [
            "nan",
            "NAN",
            "n8",
            "N8",
            "\uc5d4\ud654\ub97c",
            "\uc5d4\ud654\ub294",
            "\uc5d4\ud654",
        ]
    )
)
SYSTEM_ECHO_STT_ALIASES = list(
    dict.fromkeys(
        list(SYSTEM_ECHO_STT_ALIASES)
        + [
            "\uc2dc\uc2a4\ud15c\ub9e5\ud3ec",
            "\uc2dc\uc2a4\ud15c \ub9e5\ud3ec",
            "\uc2dc\uc2a4\ud15c\ud558\uace0",
            "\uc2dc\uc2a4\ud15c \ud558\uace0",
            "\uc2dc\uc2a4\ud15c4",
            "\uc2dc\uc2a4\ud15c 4",
        ]
    )
)


def load_approved_aliases(fixed):
    """Read explicitly approved local names. Ignore unavailable or conflicting mappings."""
    path = DEFAULT_USER_VOCABULARY_PATH.with_name("approved_vocabulary.json")
    try:
        entries = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(entries, list):
        return {}

    # Limit this first version to existing proper names, excluding actions and wake words.
    targets = {"아야", "유이", "서울역"}.intersection(fixed)
    reserved = set(fixed) | set(CALENDAR_STT_PHRASE_ALIASES) | set(CALENDAR_STT_PHRASE_ALIASES.values())
    reserved.update(["n8n", "workflow", "system.echo", *N8N_STT_ALIASES,
                     *WORKFLOW_STT_ALIASES, *SYSTEM_ECHO_STT_ALIASES])
    for aliases in fixed.values():
        reserved.update(aliases)
    controls = {word.replace(" ", "") for word in confirmation_yes_aliases() + confirmation_no_aliases()}
    controls.update({"거절", "거부", "중단", "그만", "실행", "실행해", "실행해줘", "진행", "전송", "발송",
                     "보내", "보내줘", "등록", "삭제", "수정", "안돼", "됐고"})
    candidates = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("approved") is not True:
            continue
        alias, target = entry.get("alias"), entry.get("target")
        if not isinstance(alias, str) or not re.fullmatch(r"[가-힣]{2,24}", alias):
            continue
        if alias in controls:
            continue
        if any(alias in word or word in alias for word in reserved if word):
            continue
        candidates.setdefault(alias, set()).add(target if isinstance(target, str) else None)
    return {alias: next(iter(names)) for alias, names in candidates.items()
            if len(names) == 1 and names <= targets}


def confirmation_yes_aliases():
    """Return affirmative confirmation aliases."""
    return [
        "\uc751",
        "\uc6c5",
        "\uc5b4",
        "\uc5c9",
        "\uc751\uc751",
        "\ub124",
        "\ub125",
        "\ub135",
        "\uc608",
        "\uc608\uc2a4",
        "\uc88b\uc544",
        "\uadf8\ub798",
        "\uadf8\ub7fc",
        "\ub9de\uc544",
        "\ud574",
        "\ud574\uc918",
        "\ub4f1\ub85d\ud574",
        "\ub4f1\ub85d\ud574 \uc918",
        "\uc751 \ub4f1\ub85d\ud574",
        "\uc751 \ub4f1\ub85d\ud574 \uc918",
        "\uc0ad\uc81c\ud574",
        "\uc0ad\uc81c\ud574 \uc918",
        "\uc751 \uc0ad\uc81c\ud574",
        "\uc751 \uc0ad\uc81c\ud574 \uc918",
        "\uc218\uc815\ud574",
        "\uc218\uc815\ud574 \uc918",
        "\uc751 \uc218\uc815\ud574",
        "\uc751 \uc218\uc815\ud574 \uc918",
        "\uc9c4\ud589\ud574",
        "\ud655\uc778",
        "\uc2b9\uc778",
        "gronn",
        "gron",
        "grown",
        "green",
        "\u55ef",
        "\u55ef\u55ef",
    ]


def confirmation_no_aliases():
    """Return negative confirmation aliases."""
    return [
        "\uc544\ub2c8",
        "\uc544\ub2c8\uc57c",
        "\ucde8\uc18c",
        "\ud558\uc9c0\ub9c8",
        "\uc548 \ud574",
        "\ub410\uc5b4",
        "\ubcf4\ub958",
    ]
