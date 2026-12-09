"""Sensitive-data masking for outbound API calls.

Masks emails/UPNs, IPv4, IPv6, hostnames/FQDNs, DOMAIN\\user, phone numbers,
device names, MAC addresses, GUIDs, Windows SIDs, file paths, and usernames
derived from USER tokens.

KQL code blocks (```...```) are left untouched so queries stay valid.

Each unique value gets a consistent, reversible token within a session:
  EMAIL_1, IP_2, HOST_3, USER_4, CUSTOM_5, PHONE_6, DEVICE_7, MAC_8,
  GUID_9, SID_10, PATH_11, NAME_12, …

Usage:
    session_map = {}
    masked = mask(text, session_map, extra_terms=["ProjectX", "Alice"])
    reply  = call_claude(masked)
    clean  = unmask(reply, session_map)
"""
import re

# ---------------------------------------------------------------------------
# Compiled patterns — ordered most-specific to least-specific.
# ---------------------------------------------------------------------------

_EMAIL = re.compile(r'\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b')

# UUIDs / GUIDs (Azure tenant IDs, object IDs, subscription IDs, etc.)
_GUID = re.compile(
    r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}'
    r'-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b'
)

# Windows Security Identifiers: S-1-5-21-...
_SID = re.compile(r'\bS-1-(?:\d+-)+\d+\b')

# MAC addresses: XX:XX:XX:XX:XX:XX or XX-XX-XX-XX-XX-XX
_MAC = re.compile(r'\b(?:[0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}\b')

_DOMAIN_USER = re.compile(
    r'\b[A-Za-z][A-Za-z0-9\-]{0,15}\\[a-zA-Z0-9._\-]+\b'
)

_IPV4 = re.compile(
    r'\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}'
    r'(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b'
)

# Conservative IPv6: full 8-group, compressed (::), or link-local.
_IPV6 = re.compile(
    r'(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}'
    r'|(?:[0-9a-fA-F]{1,4}:){1,7}:'
    r'|::(?:[0-9a-fA-F]{1,4}:){0,5}[0-9a-fA-F]{1,4}'
    r'|::1\b'
    r'|fe80(?::[0-9a-fA-F]{0,4}){0,4}(?:%[0-9a-zA-Z]+)?'
)

# File paths under Users directories (Windows) or SharePoint /personal/ URLs.
_PATH = re.compile(
    r'[A-Za-z]:\\(?:Users|Documents and Settings)\\[^\\\s"\'<>|?*\r\n]{1,80}'
    r'(?:\\[^\s"\'<>|?*\r\n]{1,80})*'
    r'|\\\\[A-Za-z0-9._\-]{2,64}\\[A-Za-z0-9._\-]{2,64}\\[^\s"\'<>|?*\r\n]{1,80}'
    r'|/personal/[a-zA-Z0-9._\-%]+(?:/[^\s"\'<>]*)?'
)

# Device / computer names: DESKTOP-ABC123, LAPTOP-XYZ, WORKSTATION-01, etc.
_DEVICE = re.compile(
    r'\b(?:DESKTOP|LAPTOP|PC|WORKSTATION|SERVER|WS)[-][A-Z0-9]{4,15}\b',
    re.IGNORECASE,
)

# Hostnames / FQDNs with at least one dot and a known TLD/suffix.
_FQDN = re.compile(
    r'\b(?:[a-zA-Z0-9](?:[a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?\.){1,}'
    r'(?:com|org|net|edu|gov|mil|biz|info|local|corp|internal|test|dev|'
    r'io|co|ai|cloud|onmicrosoft|windows|azure|office|sharepoint)\b',
    re.IGNORECASE,
)

# Phone numbers: E.164 international (compact or spaced/hyphenated groups),
# US/Canada formatted, and UK mobile.
_PHONE = re.compile(
    r'\+[1-9](?:\d[\s\-]?){5,13}\d\b'                 # E.164: +447912345678 or +44 7912 345678
    r'|\b\(?[2-9]\d{2}\)?[-.\s]\d{3}[-.\s]\d{4}\b'    # US/Canada: (212) 555-1234
    r'|\b07\d{3}[-.\s]?\d{6}\b'                        # UK mobile: 07123 456789
)

# Sentinel ``` blocks — content inside is never touched.
_KQL_BLOCK = re.compile(r'```[\s\S]*?```')

# Token pattern — updated to include all supported prefixes.
_TOKEN_RE = re.compile(
    r'\b(?:EMAIL|IP|HOST|USER|CUSTOM|PHONE|DEVICE|MAC|GUID|SID|PATH|NAME)_\d+\b'
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _get_token(value: str, prefix: str, session_map: dict) -> str:
    """Return the existing token for *value*, or mint a new one."""
    v2t: dict = session_map.setdefault('v2t', {})
    if value not in v2t:
        cnt: dict = session_map.setdefault('cnt', {})
        cnt[prefix] = cnt.get(prefix, 0) + 1
        v2t[value] = f'{prefix}_{cnt[prefix]}'
    return v2t[value]


def _replace_with(pattern: re.Pattern, prefix: str, text: str, sm: dict) -> str:
    return pattern.sub(lambda m: _get_token(m.group(0), prefix, sm), text)


def _mask_derived_names(text: str, sm: dict) -> str:
    """Mask bare usernames derived from DOMAIN\\user tokens in this session.

    For every USER token already found (e.g. CORP\\jsmith → USER_1), mask
    occurrences of the username part (jsmith) that appear standalone so the
    analyst's name cannot be inferred from context.
    """
    v2t = sm.get('v2t', {})
    for orig_val, token in list(v2t.items()):
        if not token.startswith('USER_') or '\\' not in orig_val:
            continue
        username = orig_val.split('\\', 1)[1]
        if len(username) < 4:
            continue
        name_token = _get_token(username.lower(), 'NAME', sm)
        text = re.sub(
            r'\b' + re.escape(username) + r'\b',
            name_token,
            text,
            flags=re.IGNORECASE,
        )
    return text


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def mask(text: str, session_map: dict, extra_terms: list | None = None) -> str:
    """Mask PII/sensitive values in *text* and return the masked string.

    *session_map* is updated in place with every new token created.
    Pass *extra_terms* for custom values that should always be masked.
    KQL code fences (```…```) are preserved verbatim.
    """
    # 1. Protect KQL blocks so their content is never touched.
    blocks: list[str] = []

    def _save_block(m: re.Match) -> str:
        blocks.append(m.group(0))
        return f'\x00KQLB{len(blocks) - 1}\x00'

    text = _KQL_BLOCK.sub(_save_block, text)

    # 2. Custom exact-match terms (case-sensitive).
    for term in (extra_terms or []):
        term = term.strip()
        if term and term in text:
            token = _get_token(term, 'CUSTOM', session_map)
            text = text.replace(term, token)

    # 3. Apply regexes most-specific first.
    text = _replace_with(_EMAIL,       'EMAIL',  text, session_map)
    text = _replace_with(_GUID,        'GUID',   text, session_map)
    text = _replace_with(_SID,         'SID',    text, session_map)
    text = _replace_with(_MAC,         'MAC',    text, session_map)
    text = _replace_with(_DOMAIN_USER, 'USER',   text, session_map)
    text = _mask_derived_names(text, session_map)   # names from USER tokens
    text = _replace_with(_IPV4,        'IP',     text, session_map)
    text = _replace_with(_IPV6,        'IP',     text, session_map)
    text = _replace_with(_PATH,        'PATH',   text, session_map)
    text = _replace_with(_DEVICE,      'DEVICE', text, session_map)
    text = _replace_with(_FQDN,        'HOST',   text, session_map)
    text = _replace_with(_PHONE,       'PHONE',  text, session_map)

    # 4. Restore KQL blocks unchanged.
    for i, block in enumerate(blocks):
        text = text.replace(f'\x00KQLB{i}\x00', block)

    return text


def unmask(text: str, session_map: dict) -> str:
    """Replace every token in *text* with its original value.

    Safe to call on partial chunks from a streaming response — tokens that
    appear in full will be replaced; partial tokens are left as-is and must
    be carried in a buffer (see *stream_unmask*).
    """
    v2t: dict = session_map.get('v2t', {})
    # Longest tokens first to avoid partial matches (e.g. EMAIL_10 vs EMAIL_1).
    for orig, token in sorted(v2t.items(), key=lambda x: -len(x[1])):
        text = text.replace(token, orig)
    return text


def stream_unmask(chunks, session_map: dict):
    """Generator: unmask a stream of text chunks safely.

    Buffers up to *_MAX_TOKEN_LEN* characters at the tail so a token that
    spans two consecutive chunks is never split mid-replacement.
    """
    _MAX_TOKEN_LEN = 32
    buf = ''
    for chunk in chunks:
        buf += chunk
        if len(buf) > _MAX_TOKEN_LEN:
            safe, buf = buf[:-_MAX_TOKEN_LEN], buf[-_MAX_TOKEN_LEN:]
            yield unmask(safe, session_map)
    if buf:
        yield unmask(buf, session_map)


def count_masked(session_map: dict) -> int:
    """Return the number of unique values masked in this session."""
    return len(session_map.get('v2t', {}))


def preview(text: str, session_map: dict, extra_terms: list | None = None) -> dict:
    """Mask *text* on a temporary copy of *session_map* and return info
    without committing new tokens to the real session.

    Returns:
        {
          "masked_text": str,
          "count": int,          # unique values that would be masked
          "new_count": int,      # newly masked values not yet in session_map
        }
    """
    import copy
    temp_map: dict = copy.deepcopy(session_map)
    before = count_masked(session_map)
    masked_text = mask(text, temp_map, extra_terms)
    after = count_masked(temp_map)
    return {
        'masked_text': masked_text,
        'count': after,
        'new_count': after - before,
    }
