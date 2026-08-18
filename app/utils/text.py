import re


def compact_text(value: str) -> str:
    value = value.replace("\u200b", "").replace("\ufeff", "")
    lines = [line.strip() for line in value.replace("\r\n", "\n").split("\n")]
    text = "\n".join(line for line in lines if line)
    text = re.sub(r"[ \t]+", " ", text).strip()
    return "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)


def excerpt(value: str, limit: int = 500) -> str:
    text = compact_text(value)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "..."


def slugify(value: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or fallback
