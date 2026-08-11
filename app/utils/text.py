import re


def compact_text(value: str) -> str:
    lines = [line.strip() for line in value.replace("\r\n", "\n").split("\n")]
    text = "\n".join(line for line in lines if line)
    return re.sub(r"[ \t]+", " ", text).strip()


def excerpt(value: str, limit: int = 500) -> str:
    text = compact_text(value)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "..."


def slugify(value: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or fallback
