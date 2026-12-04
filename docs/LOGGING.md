# Logging and secret redaction

All `envoxy.log.*` output and all stdlib `logging` records (any logger or handler,
including ones created after boot and in Celery workers) are passed through an
automatic redactor before they are written. It is **enabled by default**.

## What is masked

| Class | Examples | Mask |
|---|---|---|
| Passwords / secrets | `password`, `passwd`, `pwd`, `secret`, `client_secret`, `private_key` | `***` (never hashed) |
| Tokens / credentials | `Authorization`, `Bearer`/`Basic`, `Cookie`/`Set-Cookie`, `X-Api-Key`, `*token*` keys (`access_token`, `refresh_token`...), `api_key`, `confirmation_hash`, JWTs | `[REDACTED:len=N:<sha256[:8]>]` (same token => same id, so requests can be correlated). Values shorter than 12 chars become `***`: a short secret (OTP, PIN) is trivially recovered from its hash |
| URL credentials | `http://user:pass@host`, `postgresql://`, `redis://`, `amqp://`, `mongodb://`... | `scheme://user:***@host` |

It recognises JSON (also JSON escaped inside another JSON string), Python `repr` of
dicts, `key=value`, `key: value`, query strings and header lines. Unquoted password
values are masked up to the next delimiter (`,` `;` `&` `}` `]`, end of line) or the
next `key=` (libpq DSNs: `password=x host=db port=5432` keeps `host`/`port`), so values
with spaces do not leak. Values already masked by other tools (`[REDACTED]`) are left
as they are.

Left untouched, to keep logs searchable:

* key names in `allow_keys` (default: `token_type`, `tokens_count`, `next_page_token`...);
* identifier keys ending in `_id`, `_ids`, `-id` or `_uuid` (`payment_token_id`,
  `secret_question_id`), unless the key itself is a configured word (`session_id`);
* `Basic`/`Digest` followed by an ordinary word ("Basic configuration loaded"), and
  unquoted free-text values that do not look like a credential ("Invalid token: user
  not found"). `Bearer <value>` is always masked.

## Configuration (`log.redact` in the service `envoxy.json`)

```json
"log": {
  "level": "6",
  "redact": {
    "enabled": true,
    "mode": "hash",
    "keep": 4,
    "salt": "",
    "extra_headers": ["X-Muzzley-Key"],
    "extra_keys": ["card_number"],
    "extra_password_keys": [],
    "extra_patterns": ["sess=(?P<secret>\\w+)"],
    "allow_keys": ["my_token_label"],
    "replace_defaults": false
  }
}
```

* `mode`: `hash` (default), `partial` (`abcd***wxyz`, `keep` chars at each end, max 4) or `full` (`***`).
* `extra_patterns`: regexes; if a named group `secret` exists only that group is masked, otherwise the whole match.
* `replace_defaults`: use only the lists above instead of extending the built-in ones.
* Opt-out for local debugging: `"enabled": false` or the environment variable `ENVOXY_LOG_REDACT=0`
  (a boot warning is logged when disabled).
* Invalid values never break logging: a wrong type (e.g. `"keep": "abc"`, a string where a
  list is expected) falls back to the default and logs a `[redaction] WARNING` at boot.
  A single string in a list option is read as one item.
* Outside uWSGI the rules are rebuilt when `Config.file_path` changes, so a Celery worker
  that sets its config after the first log line still picks up `log.redact`.

## Using it in service code

```python
import envoxy

envoxy.log.redact(text)                    # str -> str
envoxy.log.redact_mapping(headers)         # exact-key masking of dicts
envoxy.log.install_logging_redaction()     # stdlib record factory + root handler filter (done on import)
```

Redaction is a safety net, not a guarantee: avoid logging credentials in the first place.
