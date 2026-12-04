"""Automatic redaction of secrets in log messages.

Applied by ``Log.format_log`` / ``Log.system`` and, for stdlib loggers, by a
log record factory (plus ``RedactingFilter`` for explicit use). Configured
through the ``log.redact`` node of the service configuration (see
docs/LOGGING.md). Enabled by default.
"""

import hashlib
import logging
import os
import re
import threading
import traceback

_MAX_VALUE = 4096
_MAX_DEPTH = 6

# Values shorter than this are fully masked even in "hash" mode: a short
# secret (OTP, PIN, short token) is trivially brute-forced from its hash.
_MIN_HASH_LEN = 12

# Keys whose values are never useful for correlation: always fully masked.
_PASSWORD_WORDS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "private_key",
    "private-key",
)

# High-entropy credentials: masked with a short hash so requests can be correlated.
_TOKEN_WORDS = (
    "token",
    "api_key",
    "api-key",
    "apikey",
    "authorization",
    "confirmation_hash",
    "session_id",
    "sessionid",
)

_DEFAULT_HEADERS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "x-access-token",
    "x-csrf-token",
    "x-amz-security-token",
    "api-key",
)

_DEFAULT_ALLOW_KEYS = (
    "token_type",
    "tokens_count",
    "token_count",
    "next_page_token",
    "page_token",
    "token_expires_in",
    "token_endpoint",
    "secret_name",
)

# Keys that name an identifier (payment_token_id, secret_question_id...) are
# references, not credentials: they are left visible unless the key itself is
# one of the configured words (e.g. "session_id").
_ID_SUFFIXES = ("_id", "_ids", "-id", "_uuid")

_SKIP_VALUES = {"", "none", "null", "true", "false", "nan"}
_FALSY = {"0", "false", "no", "off"}
_MODES = ("hash", "partial", "full")

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_SCHEME_RE = re.compile(
    r"\b(?P<scheme>Bearer|Basic|Digest)(?P<sp>\s+)(?P<val>[A-Za-z0-9._~+/=-]{8,})"
)
# The password may contain "@" (greedy up to the last "@" before the host).
_URL_RE = re.compile(
    r"(?P<scheme>\b[A-Za-z][A-Za-z0-9+.-]*://)(?P<user>[^/\s:@'\"\\]+):(?P<pw>[^\s/'\"\\]+)@"
)
_COOKIE_RE = re.compile(
    r"(?P<pre>(?<![\w-])(?:set-)?cookie(?P<q>['\"]?)\s*[:=]\s*)(?P<oq>['\"]?)(?P<val>[^'\"\n\x1b]{1,%d})"
    % _MAX_VALUE,
    re.IGNORECASE,
)
_SCHEMES = r"(?:Bearer|Basic|Digest|Token)"
_SEP_RE = re.compile(r"\s*[:=]\s*")
# Quoted value; quotes may be escaped (JSON inside a JSON string) and the
# value may contain escaped quotes.
_QVAL_RE = re.compile(
    r"(?P<q>\\?['\"])(?:(?P<scheme>%s)\s+)?(?P<v>(?:\\.|[^'\"\\\n\x1b]){1,%d}?)(?P=q)"
    % (_SCHEMES, _MAX_VALUE),
    re.IGNORECASE,
)
_UVAL_RE = re.compile(
    r"(?:(?P<scheme>%s)\s+)?(?P<v>[^\s'\",;&})\]\x1b]{1,%d})" % (_SCHEMES, _MAX_VALUE),
    re.IGNORECASE,
)
_PWVAL_RE = re.compile(
    r"(?P<v>[^\s'\",;&})\]\x1b\\](?:(?![ \t]+[\w.-]+[ \t]*[:=])[^'\",;&})\]\n\x1b\\]){0,%d})"
    % _MAX_VALUE
)
_PARTIAL_RE = re.compile(r"^\S{1,4}\*\*\*\S{1,4}$")
_SECRET_CHARS_RE = re.compile(r"[0-9+/=._~-]")


def _is_key_char(c):
    return c.isalnum() or c in "_.-"


def _looks_like_secret(value):
    """Heuristic for values found in free text (not in a quoted field)."""
    return len(value) >= 16 or bool(_SECRET_CHARS_RE.search(value))


# -- configuration parsing ------------------------------------------------


def _as_bool(cfg, key, default, warnings):
    value = cfg.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in _FALSY
    warnings.append(
        "log.redact.%s=%r is not a boolean: using %r" % (key, value, default)
    )
    return default


def _as_list(cfg, key, warnings):
    value = cfg.get(key, [])
    if value is None:
        return []
    if isinstance(value, str):
        warnings.append(
            "log.redact.%s should be a list: treating %r as one item" % (key, value)
        )
        return [value]
    if isinstance(value, (list, tuple, set)):
        items = [v for v in value if isinstance(v, str) and v]
        if len(items) != len(value):
            warnings.append("log.redact.%s: non-string or empty entries ignored" % key)
        return items
    warnings.append("log.redact.%s=%r is not a list: ignored" % (key, value))
    return []


def _as_int(cfg, key, default, low, high, warnings):
    value = cfg.get(key, default)
    try:
        return max(low, min(int(value), high))
    except (TypeError, ValueError):
        warnings.append(
            "log.redact.%s=%r is not an integer: using %r" % (key, value, default)
        )
        return default


class Redactor:
    """Compiled redaction rules. Immutable after construction (thread safe)."""

    def __init__(self, cfg=None):
        self.warnings = []
        if not isinstance(cfg, dict):
            if cfg is not None:
                self.warnings.append("log.redact is not an object: using defaults")
            cfg = {}

        self.enabled = _as_bool(cfg, "enabled", True, self.warnings)
        env = os.environ.get("ENVOXY_LOG_REDACT")
        if env is not None and env.strip().lower() in _FALSY:
            self.enabled = False

        self.mode = cfg.get("mode", "hash")
        if self.mode not in _MODES:
            self.warnings.append(
                "log.redact.mode=%r is invalid: using 'hash'" % (self.mode,)
            )
            self.mode = "hash"
        self.keep = _as_int(cfg, "keep", 4, 1, 4, self.warnings)
        self.salt = str(cfg.get("salt") or "")

        replace = _as_bool(cfg, "replace_defaults", False, self.warnings)

        self.password_words = list(() if replace else _PASSWORD_WORDS)
        self.token_words = list(() if replace else _TOKEN_WORDS)
        self.headers = {h.lower() for h in (() if replace else _DEFAULT_HEADERS)} | {
            h.lower() for h in _as_list(cfg, "extra_headers", self.warnings)
        }
        self.allow_keys = {
            k.lower() for k in (() if replace else _DEFAULT_ALLOW_KEYS)
        } | {k.lower() for k in _as_list(cfg, "allow_keys", self.warnings)}
        self.token_words += [
            k.lower() for k in _as_list(cfg, "extra_keys", self.warnings)
        ]
        self.token_words += [
            k.lower() for k in _as_list(cfg, "extra_token_keys", self.warnings)
        ]
        self.password_words += [
            k.lower() for k in _as_list(cfg, "extra_password_keys", self.warnings)
        ]
        self.token_words += list(self.headers - {"cookie", "set-cookie"})

        self.extra_patterns = []
        for pattern in _as_list(cfg, "extra_patterns", self.warnings):
            try:
                self.extra_patterns.append(re.compile(pattern))
            except re.error as e:
                self.warnings.append(
                    "invalid log.redact.extra_patterns entry %r ignored: %s"
                    % (pattern, e)
                )

        words = sorted(
            set(self.password_words) | set(self.token_words), key=len, reverse=True
        )
        self._words = words
        self._word_set = set(words)
        self._word_needles = tuple(words)

        # Keyword hits are found first (one fast scan); key, separator and value
        # are then parsed only around each hit. Matching "any key containing a
        # word" in one regex is O(len * words * 64) and took ~65 ms per 250 KB.
        self._word_re = (
            re.compile("|".join(re.escape(w) for w in words), re.IGNORECASE)
            if words
            else None
        )

    # -- helpers ----------------------------------------------------------

    def _is_masked(self, value):
        if value == "***" or value.startswith("[REDACTED"):
            return True
        return self.mode == "partial" and bool(_PARTIAL_RE.match(value))

    def _skip_key(self, key):
        lkey = key.lower()
        if lkey in self.allow_keys:
            return True
        return lkey.endswith(_ID_SUFFIXES) and lkey not in self._word_set

    def _is_password_key(self, key):
        key = key.lower()
        return any(w in key for w in self.password_words)

    # -- masking ----------------------------------------------------------

    def _token_mask(self, value):
        if self.mode == "full":
            return "***"
        if self.mode == "partial":
            if len(value) >= 4 * self.keep:
                return "%s***%s" % (value[: self.keep], value[-self.keep :])
            return "***"
        if len(value) < _MIN_HASH_LEN:
            return "***"
        digest = hashlib.sha256((self.salt + value).encode("utf-8", "replace"))
        return "[REDACTED:len=%d:%s]" % (len(value), digest.hexdigest()[:8])

    def _mask_for_key(self, key, value):
        if self._is_password_key(key):
            return "***"
        return self._token_mask(value)

    # -- substitutions ----------------------------------------------------

    def _kv_value(self, text, start, key):
        """Parse the value after ``key=``/``key:`` at ``start``.

        Returns ``(end, replacement)`` or ``None`` when nothing must be masked.
        """
        is_password = self._is_password_key(key)

        m = _QVAL_RE.match(text, start)
        if m:
            value, scheme, q = m.group("v"), m.group("scheme"), m.group("q")
            if (
                value.lower() in _SKIP_VALUES
                or self._is_masked(value)
                or len(value) < 3
            ):
                return None
            masked = "***" if is_password else self._token_mask(value)
            return m.end(), q + (scheme + " " if scheme else "") + masked + q

        if is_password:
            # Unquoted passwords may contain spaces: mask up to the next
            # delimiter or the next "key=" (libpq DSN: password=x host=db).
            m = _PWVAL_RE.match(text, start)
            if not m:
                return None
            value = m.group("v")
            stripped = value.rstrip()
            if (
                len(stripped) < 3
                or stripped.lower() in _SKIP_VALUES
                or self._is_masked(stripped)
            ):
                return None
            return m.end(), "***" + value[len(stripped) :]

        m = _UVAL_RE.match(text, start)
        if not m:
            return None
        value, scheme = m.group("v"), m.group("scheme")
        if value.lower() in _SKIP_VALUES or self._is_masked(value) or len(value) < 3:
            return None
        # Free-text "token: user not found" is prose, not a credential.
        if not scheme and not _looks_like_secret(value):
            return None
        return m.end(), (scheme + " " if scheme else "") + self._token_mask(value)

    def _word_hits(self, text):
        """(start, end) of every keyword occurrence, in order.

        str.find on the lowercased text runs in C and is ~15x faster than a
        case-insensitive regex alternation. lower() can change the length of a
        few non-ASCII strings (e.g. "İ"); then positions would shift, so fall
        back to the regex.
        """
        lower = text.lower()
        if len(lower) != len(text):
            return [m.span() for m in self._word_re.finditer(text)]
        hits = []
        for word in self._words:
            size = len(word)
            i = lower.find(word)
            while i != -1:
                hits.append((i, i + size))
                i = lower.find(word, i + 1)
        hits.sort()
        return hits

    def _redact_kv(self, text):
        n = len(text)
        out = []
        last = pos = 0
        for hs, he in self._word_hits(text):
            if hs < pos:
                continue
            # expand the hit to the whole key name
            ks = hs
            while ks > 0 and hs - ks < 64 and _is_key_char(text[ks - 1]):
                ks -= 1
            ke = he
            while ke < n and ke - he < 64 and _is_key_char(text[ke]):
                ke += 1
            if (ks > 0 and _is_key_char(text[ks - 1])) or (
                ke < n and _is_key_char(text[ke])
            ):
                pos = ke  # key longer than the 64-char window: not a field name
                continue
            # optional quotes around the key, possibly escaped (\"key\")
            q1 = ""
            if ks > 0 and text[ks - 1] in "'\"":
                q1 = text[ks - 1]
                if ks > 1 and text[ks - 2] == "\\":
                    q1 = "\\" + q1
                if not text.startswith(q1, ke):
                    q1 = ""
            sep = _SEP_RE.match(text, ke + len(q1))
            if not sep:
                pos = ke
                continue
            vstart = sep.end()
            key = text[ks:ke]
            if self._skip_key(key):
                pos = vstart
                continue
            found = self._kv_value(text, vstart, key)
            if found is None:
                pos = vstart  # keep scanning inside the value
                continue
            vend, replacement = found
            out.append(text[last:vstart])
            out.append(replacement)
            last = pos = vend
        if not out:
            return text
        out.append(text[last:])
        return "".join(out)

    def _sub_cookie(self, m):
        value = m.group("val")
        if self._is_masked(value) or len(value) < 3:
            return m.group(0)
        return m.group("pre") + m.group("oq") + self._token_mask(value)

    def _sub_scheme(self, m):
        value = m.group("val")
        # "Basic configuration" / "Digest calculation" are English, not credentials.
        if m.group("scheme") != "Bearer" and not _looks_like_secret(value):
            return m.group(0)
        return m.group("scheme") + m.group("sp") + self._token_mask(value)

    def _sub_url(self, m):
        if self._is_masked(m.group("pw")):
            return m.group(0)
        return "%s%s:***@" % (m.group("scheme"), m.group("user"))

    def _sub_extra(self, m):
        if "secret" in (m.re.groupindex or {}) and m.group("secret"):
            start, end = m.span("secret")
            s = m.start()
            return m.group(0)[: start - s] + "***" + m.group(0)[end - s :]
        return "***"

    # -- public API -------------------------------------------------------

    def redact(self, text):
        """Return ``text`` with secrets masked. Idempotent; cheap when clean."""
        if not self.enabled or not text or len(text) < 6:
            return text

        lower = text.lower()

        out = text
        if "://" in lower and "@" in lower:
            out = _URL_RE.sub(self._sub_url, out)
        if "cookie" in lower:
            out = _COOKIE_RE.sub(self._sub_cookie, out)
        if self._word_re is not None and any(w in lower for w in self._word_needles):
            out = self._redact_kv(out)
        if "bearer" in lower or "basic" in lower or "digest" in lower:
            out = _SCHEME_RE.sub(self._sub_scheme, out)
        if "eyJ" in text:
            out = _JWT_RE.sub(lambda m: self._token_mask(m.group(0)), out)
        for pattern in self.extra_patterns:
            out = pattern.sub(self._sub_extra, out)
        return out

    def redact_mapping(self, mapping, _depth=0):
        """Exact-key redaction of a mapping (HTTP headers, params, payloads)."""
        if not self.enabled:
            return mapping
        if isinstance(mapping, dict):
            if _depth >= _MAX_DEPTH:
                return "***"
            result = {}
            for key, value in mapping.items():
                lkey = str(key).lower()
                if self._skip_key(lkey):
                    result[key] = value
                elif isinstance(value, (dict, list, tuple)):
                    result[key] = self.redact_mapping(value, _depth + 1)
                elif lkey in self.headers or any(w in lkey for w in self._words):
                    text = value if isinstance(value, str) else str(value)
                    if text.lower() in _SKIP_VALUES or self._is_masked(text):
                        result[key] = value
                    else:
                        result[key] = self._mask_for_key(lkey, text)
                elif isinstance(value, str):
                    result[key] = self.redact(value)
                else:
                    result[key] = value
            return result
        if isinstance(mapping, (list, tuple)):
            if _depth >= _MAX_DEPTH:
                return "***"
            items = [self.redact_mapping(v, _depth + 1) for v in mapping]
            return items if isinstance(mapping, list) else tuple(items)
        if isinstance(mapping, str):
            return self.redact(mapping)
        return mapping


_redactor = None
_redactor_source = None
_lock = threading.Lock()
_REDACTED_FLAG = "envoxy_redacted"


def _config_source():
    """Identify where the configuration comes from, to rebuild when it changes.

    Outside uWSGI, ``Config`` reads ``Config.file_path`` lazily and services set
    it at boot (e.g. Celery workers), often after the first log line.
    """
    try:
        from .config import Config

        return getattr(Config, "file_path", "uwsgi")
    except Exception:
        return None


def _load_config():
    try:
        from .config import Config

        log_conf = Config.get("log") or Config.get("$log") or {}
        if not isinstance(log_conf, dict):
            return {}
        return log_conf.get("redact")
    except Exception:  # config unavailable (tests, scripts): use defaults
        return {}


def _build(cfg):
    try:
        redactor = Redactor(cfg)
    except Exception as e:  # never let a bad config break logging
        redactor = Redactor({})
        redactor.warnings.append("log.redact config rejected (%s): using defaults" % e)
    return redactor


def configure(cfg=None):
    """(Re)build the singleton from ``cfg`` (the ``log.redact`` dict)."""
    global _redactor, _redactor_source
    with _lock:
        _redactor = _build(cfg)
        _redactor_source = _config_source()
    return _redactor


def reset():
    """Forget the singleton so it is rebuilt from config on next use."""
    global _redactor, _redactor_source
    with _lock:
        _redactor = None
        _redactor_source = None


def get_redactor():
    global _redactor, _redactor_source
    redactor = _redactor
    source = _config_source()
    if redactor is not None and source == _redactor_source:
        return redactor
    with _lock:
        if _redactor is None or source != _redactor_source:
            _redactor = _build(_load_config())
            _redactor_source = source
            redactor = _redactor
            announce = True
        else:
            redactor = _redactor
            announce = False
    if announce:
        _announce(redactor)
    return redactor


def _announce(redactor):
    messages = list(redactor.warnings)
    if not redactor.enabled:
        messages.append("log redaction is DISABLED: secrets may appear in clear text")
    if not messages:
        return
    try:
        from .logs import Log

        for message in messages:
            Log.system("[redaction] WARNING: %s\n" % message)
    except Exception:
        pass


def _redact_record(record):
    """Mask secrets in a stdlib ``LogRecord`` in place. Returns False on failure."""
    if getattr(record, _REDACTED_FLAG, False):
        return True

    redactor = get_redactor()
    if not redactor.enabled:
        return True

    try:
        message = record.getMessage()
    except Exception:
        # Bad format/args: leave the record alone so logging reports the error.
        return False

    record.msg = redactor.redact(message)
    record.args = ()

    if record.exc_info and not record.exc_text:
        try:
            record.exc_text = redactor.redact(
                "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
            )
        except Exception:
            pass
    elif record.exc_text:
        record.exc_text = redactor.redact(record.exc_text)

    if record.stack_info:
        record.stack_info = redactor.redact(record.stack_info)

    setattr(record, _REDACTED_FLAG, True)
    return True


class RedactingFilter(logging.Filter):
    """Stdlib logging filter masking secrets in message, args and exceptions."""

    def filter(self, record):
        _redact_record(record)
        return True


_factory_installed = False


def _install_record_factory():
    """Redact every stdlib record at creation time.

    Covers handlers added after boot and processes that never call
    ``install_logging_redaction`` explicitly (e.g. Celery workers).
    """
    global _factory_installed
    with _lock:
        if _factory_installed:
            return False
        previous = logging.getLogRecordFactory()

        def factory(*args, **kwargs):
            record = previous(*args, **kwargs)
            try:
                _redact_record(record)
            except Exception:
                pass
            return record

        factory._envoxy_redaction = True
        logging.setLogRecordFactory(factory)
        _factory_installed = True
        return True


def install_logging_redaction(logger=None):
    """Redact stdlib logging output.

    Installs a log record factory (all loggers and handlers, including ones
    created later) and attaches ``RedactingFilter`` to the current handlers of
    ``logger`` (default: root). Returns the number of handlers the filter was
    added to.
    """
    _install_record_factory()
    target = logger or logging.getLogger()
    added = 0
    for handler in target.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
            added += 1
    return added
