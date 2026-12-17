"""One input character budget for all note rewrite entry points."""

from utils.config import config_value


DEFAULT_REWRITE_MAX_CHARACTERS = 5000


def rewrite_character_limit():
    try:
        value = int(config_value('REWRITE_MAX_CHARACTERS', DEFAULT_REWRITE_MAX_CHARACTERS))
    except (TypeError, ValueError):
        return DEFAULT_REWRITE_MAX_CHARACTERS
    return value if value > 0 else DEFAULT_REWRITE_MAX_CHARACTERS


def rewrite_limit_message():
    return f'本次改写内容过长，请选取不超过 {rewrite_character_limit()} 字符的内容后重试。'


def rewrite_source_too_long(source):
    # Python string length counts Unicode code points, including emoji once.
    return len(source) > rewrite_character_limit()
