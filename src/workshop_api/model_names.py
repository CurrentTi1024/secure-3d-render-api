"""One model-name normalization rule across generation, editing and imports."""
import unicodedata


def normalize_name(value, *, limit=128, suffix=False):
    if not isinstance(value, str):
        raise ValueError("Invalid model name.")
    value = unicodedata.normalize("NFKC", value).strip()
    if (
        not 1 <= len(value) <= limit
        or any(not c.isprintable() or c in '\\/<>:*?"|' for c in value)
        or (suffix and value.upper().startswith(("SINGLE-", "ASSEMBLY-")))
    ):
        raise ValueError("Invalid model name.")
    return value


def normalized_key(value):
    """Compare the full displayed model name; type prefix is part of the name."""
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()
