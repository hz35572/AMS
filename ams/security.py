import hashlib
import hmac
import json
import re
import unicodedata
from dataclasses import dataclass

import jwt


class Error(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.code = code
        self.message = message


def invalid(message):
    return Error(400, "INVALID_REQUEST", message)


def forbidden():
    return Error(403, "SCOPE_FORBIDDEN", "The requested operation or scope is forbidden")


def missing():
    return Error(404, "RESOURCE_NOT_FOUND", "Resource not found")


def evidence_invalid():
    return Error(422, "EVIDENCE_INVALID", "Evidence is unavailable or does not support this revision")


@dataclass(frozen=True)
class Identity:
    tenant: str
    user: str
    service: str
    agent: str
    permissions: frozenset[str]

    def require(self, permission):
        if permission not in self.permissions:
            raise forbidden()


ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


class Auth:
    def __init__(self, config):
        self.config = config
        self.jwks = jwt.PyJWKClient(config.jwks_url, timeout=2) if config.jwks_url else None

    def authenticate(self, token):
        unauthenticated = Error(401, "UNAUTHENTICATED", "A valid delegated bearer token is required")
        if not token:
            raise unauthenticated
        try:
            key = self.jwks.get_signing_key_from_jwt(token).key if self.jwks else self.config.signing_key
            claims = jwt.decode(
                token, key, algorithms=["RS256"] if self.jwks else ["HS256"],
                audience=self.config.audience, issuer=self.config.issuer,
                options={"require": ["exp", "iat", "sub", "tenant_id", "azp", "agent_id"]},
            )
            parts = [claims[name] for name in ("tenant_id", "sub", "azp", "agent_id")]
            if not all(isinstance(part, str) and ID_PATTERN.fullmatch(part) for part in parts):
                raise unauthenticated
            permissions = claims.get("scope", "")
            if not isinstance(permissions, str):
                raise unauthenticated
            return Identity(*parts, frozenset(permissions.split()))
        except jwt.PyJWKClientConnectionError as exc:
            raise Error(503, "DEPENDENCY_UNAVAILABLE", "Identity verification is unavailable") from exc
        except (jwt.PyJWTError, ValueError, TypeError) as exc:
            raise unauthenticated from exc


SECRET = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\r\n]*PRIVATE KEY-----|$)"
    r"|\b(?:password|passwd|secret|api[_ -]?key|access[_ -]?token|authorization)\s*[:=]\s*[\"']?(?:bearer\s+)?[^\s,;\"']+"
    r"|\b(?:postgres(?:ql)?|mysql|redis|amqps?)://[^\s/@]+:[^\s/@]+@[^\s]+"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\b(?:sk-|ghp_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{12,}"
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b|(?<!\d)\d{17}[\dXx](?!\d)"
    r"|(?<!\d)(?:\d[ -]?){13,19}(?!\d)",
    re.IGNORECASE,
)


def redact(text):
    return SECRET.sub("[REDACTED]", unicodedata.normalize("NFKC", text).replace("\x00", ""))


def safe_text(*values):
    if any(value and (SECRET.search(unicodedata.normalize("NFKC", value)) or "\x00" in value)
           for value in values):
        raise Error(400, "INVALID_REQUEST", "Sensitive data cannot be saved in long-term memory")


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def digest(key, value):
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hmac.new(key.encode(), canonical.encode(), hashlib.sha256).hexdigest()


def scope_access(db, identity, scope, action="read", *, direct=False, lock=False):
    deny = missing if direct else forbidden
    if scope.type == "user":
        if scope.id != identity.user:
            raise deny()
        return
    if scope.type == "session":
        session = get_session(db, identity, scope.id, own=action != "read", lock=lock, direct=direct)
        if not session:
            raise deny()
        return
    # The locking query sees current membership for writers. The runtime owns no ACL mutation route.
    grant = db.execute(
        "SELECT permissions FROM scope_grants WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s AND user_id=%s"
        + (" FOR SHARE" if lock else ""), (identity.tenant, scope.type, scope.id, identity.user),
    ).fetchone()
    if not grant or action not in grant["permissions"] or "read" not in grant["permissions"]:
        raise deny()


def get_session(db, identity, session_id, *, own=False, lock=False, direct=True):
    from .contracts import Scope

    deny = missing if direct else forbidden
    row = db.execute(
        "SELECT * FROM sessions WHERE tenant_id=%s AND id=%s" + (" FOR UPDATE" if lock else ""),
        (identity.tenant, session_id),
    ).fetchone()
    if not row:
        raise deny()
    owner = row["user_id"] == identity.user
    if own and (not owner or row["service_id"] != identity.service or row["agent_id"] != identity.agent):
        raise deny()
    if not owner and row["audience"] == "private":
        raise deny()
    # Membership in the advertised audience governs shared transcripts. Associated
    # projects/teams also govern access to their owners' private conversations.
    for scope_type in ("project", "team"):
        resource = row[f"{scope_type}_id"]
        if resource and (owner or row["audience"] == scope_type):
            scope_access(db, identity, Scope(type=scope_type, id=resource), direct=direct, lock=lock)
    return row


def document_available(db, identity, attestation):
    scope = attestation["scope"]
    return db.execute(
        """SELECT 1 FROM document_sources WHERE tenant_id=%s AND source_ref=%s AND version=%s
           AND scope_type=%s AND scope_id=%s AND enabled""",
        (identity.tenant, attestation["source_ref"], attestation["version"], scope["type"], scope["id"]),
    ).fetchone() is not None
