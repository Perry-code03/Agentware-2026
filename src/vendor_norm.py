"""Canonical vendor alias normalization to prevent hike/duplicate misses from name drift."""

import re

_STRIP_SUFFIXES = re.compile(
    r"\b(?:pvt\.?|private|ltd\.?|limited|inc\.?|llc|corp\.?|corporation|"
    r"infocomm|communications|telecommunications|payments?|services?|solutions?|"
    r"india|uk|us|billing|broadband|fiber|fibre|telecom|entertainment|utilities?)\b",
    re.IGNORECASE,
)

_BUILTIN_ALIASES: dict[str, tuple[str, ...]] = {
    "airtel": ("bharti airtel", "airtel xstream", "airtel payments", "airtel black", "airtel broadband"),
    "jio": ("reliance jio", "jiofiber", "jio fiber", "jio postpaid", "jio prepaid"),
    "jiohotstar": ("disney+ hotstar", "disney hotstar", "hotstar", "jiostar"),
    "airnet": ("airnet fiber", "airnet broadband", "airnet fiber broadband"),
    "streamplus": ("streamplus entertainment", "stream plus"),
    "cloudvault": ("cloudvault storage", "cloud vault"),
    "apple": ("apple icloud", "icloud+", "apple services", "apple distribution"),
    "netflix": ("netflix india", "netflix.com", "netflix entertainment"),
    "spotify": ("spotify ab", "spotify india", "spotify usa"),
    "amazon": ("amazon prime", "prime video", "aws", "amazon web services"),
    "marrowby energy": ("marrowby energy", "marrowby"),
    "ashcombe water": ("ashcombe water", "ashcombe"),
}


def canonical_vendor(name: str, extra_aliases: dict[str, str] | None = None) -> str:
    """Return a normalized canonical key for vendor matching across messy statements."""
    raw = re.sub(r"\([^)]*\)", "", name or "").strip().casefold()
    raw = re.sub(r"[^a-z0-9+&\s]", " ", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    if not raw:
        return ""
    if extra_aliases and raw in extra_aliases:
        return extra_aliases[raw].strip().casefold()
    for canonical, variants in _BUILTIN_ALIASES.items():
        if raw == canonical or any(v in raw for v in variants):
            return canonical
    stripped = _STRIP_SUFFIXES.sub(" ", raw)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped or raw


def vendors_match(a: str, b: str, extra_aliases: dict[str, str] | None = None) -> bool:
    ca, cb = canonical_vendor(a, extra_aliases), canonical_vendor(b, extra_aliases)
    return bool(ca and cb and ca == cb)
