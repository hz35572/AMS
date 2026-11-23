import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    database_url: str = ""
    signing_key: str = ""
    jwks_url: str = ""
    issuer: str = "ams-dev"
    audience: str = "ams"
    digest_key: str = ""
    inline_bytes: int = 8192
    retention_days: int = 90
    default_tokens: int = 1800
    max_tokens: int = 3000
    archive_dir: str = "archive"
    archive_bucket: str = ""
    archive_endpoint: str = ""
    dreaming: bool = False
    wiki: bool = False
    vector: bool = False
    embedding_url: str = ""
    embedding_model: str = ""
    embedding_key: str = ""

    @classmethod
    def from_env(cls):
        def env(name, default=""):
            return os.getenv("AMS_" + name, default)

        def integer(name, default):
            value = int(env(name, str(default)))
            if value < 1:
                raise ValueError(f"AMS_{name} must be positive")
            return value

        return cls(
            database_url=env("DATABASE_URL"), signing_key=env("AUTH_DEV_SECRET"),
            jwks_url=env("AUTH_JWKS_URL"), issuer=env("AUTH_ISSUER", "ams-dev"),
            audience=env("AUTH_AUDIENCE", "ams"), digest_key=env("DIGEST_KEY"),
            inline_bytes=integer("INLINE_EVENT_BYTES", 8192),
            retention_days=integer("EVENT_RETENTION_DAYS", 90),
            default_tokens=integer("DEFAULT_CONTEXT_TOKENS", 1800),
            max_tokens=integer("MAX_CONTEXT_TOKENS", 3000), archive_dir=env("ARCHIVE_DIR", "archive"),
            archive_bucket=env("OBJECT_STORAGE_BUCKET"), archive_endpoint=env("OBJECT_STORAGE_ENDPOINT"),
            dreaming=env("DREAMING_ENABLED").lower() == "true", wiki=env("WIKI_ENABLED").lower() == "true",
            vector=env("VECTOR_SEARCH_ENABLED").lower() == "true", embedding_url=env("EMBEDDING_URL"),
            embedding_model=env("EMBEDDING_MODEL"), embedding_key=env("EMBEDDING_KEY"),
        )

    def validate(self):
        if not self.database_url or len(self.digest_key.encode()) < 32:
            raise ValueError("Set AMS_DATABASE_URL and AMS_DIGEST_KEY (at least 32 bytes)")
        if self.jwks_url:
            if not self.jwks_url.startswith("https://") or self.signing_key:
                raise ValueError("JWKS must use HTTPS and be the sole authentication mode")
        elif len(self.signing_key.encode()) < 32:
            raise ValueError("Configure JWKS or a local development signing key of at least 32 bytes")
        if self.vector and not (self.embedding_url and self.embedding_model):
            raise ValueError("Hybrid search requires an embedding endpoint and model")
