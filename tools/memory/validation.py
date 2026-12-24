"""Strict JSON, Fleet brief fields and credential screening."""
import json
import re


class MemoryError(ValueError):
    """Malformed input; never reflect a caller's values."""


def invalid(detail):
    raise MemoryError(detail)


def _names(keys):
    names = sorted(key for key in keys if isinstance(key, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key))
    hidden = len(keys) - len(names)
    return ", ".join(names + ([f"{hidden} unsupported name(s)"] if hidden else []))


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            invalid("request repeats a JSON field")
        result[key] = value
    return result


def decode_json(text):
    try:
        return json.loads(text, object_pairs_hook=_pairs,
                          parse_constant=lambda _: invalid("request contains a non-finite number"))
    except (ValueError, TypeError, RecursionError, UnicodeError):
        invalid("request is not valid JSON")


def fields(value, required, optional=(), *, name="request"):
    if not isinstance(value, dict):
        invalid(f"{name} must be an object")
    missing = set(required) - value.keys()
    extra = value.keys() - set(required) - set(optional)
    if missing or extra:
        problems = ([f"requires {_names(missing)}"] if missing else []) + (
            [f"does not accept {_names(extra)}"] if extra else [])
        invalid(f"{name} {'; '.join(problems)}; allowed: {', '.join(sorted({*required, *optional}))}")


def text(value, maximum, *, empty=False, name="value"):
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        invalid(f"{name} must be a string of at most {maximum} characters")
    if not empty and not value.strip():
        invalid(f"{name} must not be empty")


def reject_secrets(value):
    """Reject credential-shaped material without reflecting it in diagnostics."""
    secret_keys = {"password", "passwd", "secret_access_key", "aws_secret_access_key",
                   "access_token", "refresh_token", "id_token", "api_key", "private_key",
                   "client_secret", "authorization", "session_token", "aws_session_token"}
    if isinstance(value, dict):
        for key, item in value.items():
            if re.sub(r"[- ]", "_", key.lower()) in secret_keys:
                invalid("credential-named fields are not accepted; store a secret_ref instead")
            reject_secrets(item)
    elif isinstance(value, list):
        for item in value:
            reject_secrets(item)
    elif isinstance(value, str):
        if re.search(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|"
                     r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
                     r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})|"
                     r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}|"
                     r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", value):
            invalid("credential-shaped text is not accepted")
