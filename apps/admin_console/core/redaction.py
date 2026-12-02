import json
import re
from typing import Any

from artemis.utils.redaction import REDACTED, redact, redact_json, redact_text

_IMAGE_DATA = re.compile(
    r"data:image/[^\s,\"']+;base64,[A-Za-z0-9+/=\r\n]*"
    r"|(?:iVBORw0KGgo|/9j/|UklGR|R0lGOD)[A-Za-z0-9+/=]+"
    r"|image://[^\s\"'<>\\]+|<ImageRef:[^>]*>",
    re.IGNORECASE,
)


_SEARCH_MASK = "[" + "~" * (len(REDACTED) - 2) + "]"


def redact_image_data(value: Any, *, placeholder: str = REDACTED) -> Any:
    """Copy shared data without inline pictures or fetchable image references."""
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except ValueError:
                pass
            else:
                if isinstance(parsed, dict | list):
                    return json.dumps(
                        redact_image_data(parsed, placeholder=placeholder), ensure_ascii=False
                    )
        return _IMAGE_DATA.sub(placeholder, value)
    if isinstance(value, dict):
        if value.get("type") in ("image", "image_url", "input_image") or any(
            isinstance(value.get(key), str) and value[key].casefold().startswith("image/")
            for key in ("mime_type", "mimeType", "media_type")
        ):
            return placeholder
        return {
            key: redact_image_data(item, placeholder=placeholder) for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return type(value)(redact_image_data(item, placeholder=placeholder) for item in value)
    return value


def redact_for_search(text: str) -> str:
    """Strip secrets and inline image data with a non-word mask so search cannot probe them."""
    return redact_text(redact_image_data(text, placeholder=_SEARCH_MASK), placeholder=_SEARCH_MASK)
