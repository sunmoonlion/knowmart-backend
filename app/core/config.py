from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.cross_app import APP, Source, Target, parse_sources, parse_targets

BrowserSurface = Literal["admin", "web"]


@dataclass(frozen=True, slots=True)
class BrowserSurfaceProfile:
    """Immutable security boundary for one browser surface."""

    surface: BrowserSurface
    client_id: str
    client_secret: str
    redirect_uri: str
    application: str
    frontend_base_url: str
    frontend_origins: tuple[str, ...]
    policy_version: str
    role_allowlist: frozenset[str]
    scope_allowlist: frozenset[str]
    default_return_to: str
    allowed_return_paths: tuple[str, ...]
    required_scopes: tuple[str, ...]
    session_cookie_name: str
    transaction_cookie_name: str
    session_key_prefix: str
    transaction_key_prefix: str


class Settings(BaseSettings):
    """One App Backend configuration with two isolated browser identities."""

    env: str = "development"
    log_level: str = "INFO"
    service_name: str = "knowmart-backend"
    deployment_id: str = "local"
    app_slug: str = "knowmart"
    knowservice_internal_url: str = ""
    knowservice_user_audience: str = ""

    # 跨应用跳转（app/domain/cross_app.py）。都可不配：不配就是不带人来、也不带人去。
    # 哪些应用可以把用户带到这里，各自的回跳地址。回跳地址只从这里取，从不从链接里取。
    #   {"knowbench": {"return_url": "https://…/zh-CN/workbench?ref={ref}"},
    #    "knowbase": {}}
    cross_app_sources_json: str = "{}"
    # 这个应用会把用户带去哪些应用，各自网页端的地址。
    #   {"knowfeed": {"web_base_url": "https://knowfeed.example"}}
    cross_app_targets_json: str = "{}"
    # 专家目录的公开开关（SDD 0032）：关着时每个用户只看得到自己的专家；
    # 开了也还要发布主体
    # 在专家的类目上有审核通过、未过期的资质。拿到资格或有持证合作方之前一直关着。
    public_market_enabled: bool = False
    # 发布主体身份证号查重摘要的钥匙（HMAC，SOPS 私密配置）；没配时个人入驻回 503
    publisher_id_hash_key: str = ""
    # 平台的发布主体（非个人）的统一社会信用代码：这个主体审过后，它的小店标「平台」
    # （SDD 0018 第十一节第 7 之二小节：看发布主体，不看账号）；空就没有平台店
    platform_publisher_credit_code: str = ""

    database_url: str = "postgresql+asyncpg://knowmart:knowmart@localhost:5432/knowmart"
    migration_database_url: str | None = None

    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0
    redis_user: str | None = None
    redis_password: str | None = None

    # The provider transport is shared; each browser surface has its own
    # registered OAuth client below.
    casdoor_endpoint: str = ""
    casdoor_discovery_url: str | None = None
    casdoor_backchannel_endpoint: str | None = None
    # 管理端只认这个组织（Casdoor built-in，全局管理员所在）；网页端认下面的列表。
    # 两者分开，是为了让普通用户（单独的用户组织）永远拿不到管理端会话。
    casdoor_organization: str = "built-in"
    web_casdoor_organizations: str = "built-in"
    casdoor_verify_ssl: bool = True

    admin_casdoor_client_id: str = ""
    admin_casdoor_client_secret: str = ""
    admin_casdoor_redirect_uri: str = ""
    admin_casdoor_application: str = "sunmoonai-knowmart-admin"
    admin_auth_policy_version: str = "knowmart-admin-v2"
    admin_auth_role_allowlist: str = ""
    admin_auth_scope_allowlist: str = ""
    admin_frontend_base_url: str = "http://localhost:5173"
    admin_frontend_allowed_origins: str | None = None
    admin_auth_default_return_to: str = "/"
    admin_auth_allowed_return_paths: str = "/"

    web_casdoor_client_id: str = ""
    web_casdoor_client_secret: str = ""
    web_casdoor_redirect_uri: str = ""
    web_casdoor_application: str = "sunmoonai-knowmart-web"
    web_auth_policy_version: str = "knowmart-web-v2"
    web_auth_role_allowlist: str = ""
    web_auth_scope_allowlist: str = ""
    web_frontend_base_url: str = "http://localhost:3000"
    web_frontend_allowed_origins: str | None = None
    web_auth_default_return_to: str = "/zh-CN"
    web_auth_allowed_return_paths: str = (
        "/zh-CN/resume,/en/resume,"
        "/zh-CN,/en,"
        "/zh-CN/login,/en/login,"
        "/zh-CN/knowbots,/en/knowbots,"
        "/zh-CN/knowledge,/en/knowledge,"
        "/zh-CN/shops,/en/shops,"
        "/zh-CN/shop,/en/shop,"
        "/zh-CN/demands,/en/demands,"
        "/zh-CN/publish/expert,/en/publish/expert,"
        "/zh-CN/publish/knowledge,/en/publish/knowledge,"
        "/zh-CN/rules,/en/rules"
    )
    web_frontend_default_locale: str = "zh-CN"

    auth_http_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    auth_transaction_ttl_seconds: int = Field(default=300, ge=60, le=900)
    auth_discovery_cache_seconds: int = Field(default=300, ge=1, le=3600)
    auth_jwks_cache_seconds: int = Field(default=300, ge=1, le=3600)
    auth_clock_skew_seconds: int = Field(default=30, ge=0, le=120)
    auth_allowed_algorithms: str = "RS256,ES256"
    session_ttl_seconds: int = Field(default=86400, ge=60, le=86400)
    web_session_ttl_seconds: int = Field(default=86400, ge=60, le=86400)
    session_cookie_secure: bool | None = None

    allowed_hosts: str = "localhost,127.0.0.1,testserver"
    reference_interaction_enabled: bool = False

    # Cross-App/provider boundary only. A same-Backend URL is rejected.
    downstream_base_url: str = ""
    downstream_client_id: str = ""
    downstream_client_secret: str = ""
    downstream_scope: str = ""
    downstream_allowed_path_prefixes: str = "/api/internal/v1"
    downstream_verify_ssl: bool = True
    downstream_http_timeout_seconds: float = Field(default=15.0, gt=0, le=60)

    # Provider-signed workload identity accepted by /api/internal dependencies.
    # The JSON object maps an exact token subject to its maximum allowed scopes.
    service_auth_audience: str = ""
    service_auth_subject_bindings_json: str = "{}"
    # 调 knowbase 用户资料时，用户令牌换成给谁：
    # knowbase 在 Casdoor 里的客户端编号（SDD 0042）
    knowbase_user_audience: str = ""

    celery_broker_url: str | None = Field(
        default=None, validation_alias="CELERY_BROKER_URL"
    )
    celery_queue: str = Field(
        default="knowmart.default",
        validation_alias=AliasChoices("CELERY_QUEUE", "CELERY_TASK_DEFAULT_QUEUE"),
    )
    celery_result_backend: str | None = Field(
        default=None, validation_alias="CELERY_RESULT_BACKEND"
    )
    # Opt-in only after a privileged provisioner verifies the durable binding.
    celery_task_topology_predeclared: bool = Field(
        default=False, validation_alias="CELERY_TASK_TOPOLOGY_PREDECLARED"
    )

    @field_validator("cross_app_sources_json")
    @classmethod
    def _validate_cross_app_sources(cls, value: str) -> str:
        parse_sources(value)
        return value

    @field_validator("cross_app_targets_json")
    @classmethod
    def _validate_cross_app_targets(cls, value: str) -> str:
        parse_targets(value)
        return value

    def cross_app_sources(self) -> dict[str, Source]:
        return parse_sources(self.cross_app_sources_json)

    def cross_app_targets(self) -> dict[str, Target]:
        return parse_targets(self.cross_app_targets_json)

    @field_validator("database_url", "migration_database_url", mode="before")
    @classmethod
    def normalize_postgres_url(cls, value: str | None) -> str | None:
        if not isinstance(value, str) or not (
            value.startswith("postgresql://")
            or value.startswith("postgresql+asyncpg://")
        ):
            return value
        normalized = value.replace("postgresql://", "postgresql+asyncpg://", 1)
        parts = urlsplit(normalized)
        query = []
        ssl_policy = None
        for key, item in parse_qsl(parts.query, keep_blank_values=True):
            if key in {"ssl", "sslmode"}:
                if ssl_policy is not None and ssl_policy != item:
                    raise ValueError("Conflicting database SSL settings")
                if ssl_policy is None:
                    query.append(("ssl", item))
                ssl_policy = item
            else:
                query.append((key, item))
        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path,
                urlencode(query),
                parts.fragment,
            )
        )

    @model_validator(mode="after")
    def validate_base_security(self) -> Settings:
        if not self.deployment_id.strip():
            raise ValueError("DEPLOYMENT_ID cannot be empty")
        if not APP.fullmatch(self.app_slug):
            raise ValueError("APP_SLUG must use lowercase letters, digits and hyphens")
        if any(item == "*" for item in self._split_csv(self.allowed_hosts)):
            if self.is_production:
                raise ValueError("ALLOWED_HOSTS cannot use wildcard in production")
        if not self.allowed_host_list:
            raise ValueError("ALLOWED_HOSTS cannot be empty")
        if self.is_production and not self.casdoor_verify_ssl:
            raise ValueError("CASDOOR_VERIFY_SSL must be true in production")
        if self.is_production and self.session_cookie_secure is False:
            raise ValueError("SESSION_COOKIE_SECURE cannot be false in production")
        if self.is_production and self.reference_interaction_enabled:
            raise ValueError(
                "REFERENCE_INTERACTION_ENABLED cannot be true in production"
            )
        for surface in ("admin", "web"):
            profile = self.browser_profile(surface)
            if self.is_production and any(
                urlsplit(origin).scheme != "https"
                for origin in profile.frontend_origins
            ):
                raise ValueError(
                    f"{surface.upper()}_FRONTEND_ALLOWED_ORIGINS must use HTTPS "
                    "in production"
                )
        if not self.web_frontend_default_locale or any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-"
            for char in self.web_frontend_default_locale
        ):
            raise ValueError("WEB_FRONTEND_DEFAULT_LOCALE is invalid")
        _ = self.auth_allowed_algorithm_list
        return self

    @staticmethod
    def _split_csv(value: str) -> tuple[str, ...]:
        return tuple(item.strip() for item in value.split(",") if item.strip())

    @staticmethod
    def _strict_origin(value: str, *, field: str) -> str:
        if value == "*":
            raise ValueError(f"{field} cannot contain wildcard origin")
        try:
            parsed = urlsplit(value)
            port = f":{parsed.port}" if parsed.port is not None else ""
        except ValueError as exc:
            raise ValueError(f"{field} contains an invalid port") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"{field} must contain origin-only HTTP(S) URLs")
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        return f"{parsed.scheme}://{host}{port}"

    @staticmethod
    def _validate_relative_path(value: str, *, field: str) -> str:
        if (
            not value.startswith("/")
            or value.startswith("//")
            or "\\" in value
            or "\x00" in value
            or len(value) > 1024
        ):
            raise ValueError(f"{field} must be a safe relative path")
        return value

    @staticmethod
    def _path_is_allowed(value: str, allowed: str) -> bool:
        path = urlsplit(value).path
        # Locale home entries must not authorize every path in that locale.
        if allowed in {"/zh-CN", "/en"}:
            return path == allowed
        if allowed == "/":
            return path.startswith("/")
        return path == allowed or path.startswith(f"{allowed.rstrip('/')}/")

    @property
    def is_production(self) -> bool:
        return self.env not in {"development", "test"}

    @property
    def migration_url(self) -> str:
        return self.migration_database_url or self.database_url

    @property
    def casdoor_discovery_endpoint(self) -> str:
        if self.casdoor_discovery_url:
            return self.casdoor_discovery_url
        if not self.casdoor_endpoint:
            return ""
        return f"{self.casdoor_endpoint.rstrip('/')}/.well-known/openid-configuration"

    @property
    def auth_allowed_algorithm_list(self) -> tuple[str, ...]:
        values = self._split_csv(self.auth_allowed_algorithms)
        if not values:
            raise ValueError("AUTH_ALLOWED_ALGORITHMS cannot be empty")
        allowed = {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"}
        if set(values) - allowed:
            raise ValueError(
                "AUTH_ALLOWED_ALGORITHMS must contain only asymmetric algorithms"
            )
        return values

    @property
    def allowed_host_list(self) -> tuple[str, ...]:
        return self._split_csv(self.allowed_hosts)

    @property
    def auth_cookie_secure(self) -> bool:
        if self.session_cookie_secure is not None:
            return self.session_cookie_secure
        return self.is_production

    def browser_profile(self, surface: BrowserSurface) -> BrowserSurfaceProfile:
        prefix = surface
        frontend_base = self._strict_origin(
            str(getattr(self, f"{prefix}_frontend_base_url")),
            field=f"{prefix.upper()}_FRONTEND_BASE_URL",
        )
        raw_origins = (
            getattr(self, f"{prefix}_frontend_allowed_origins") or frontend_base
        )
        origins = tuple(
            dict.fromkeys(
                self._strict_origin(
                    item,
                    field=f"{prefix.upper()}_FRONTEND_ALLOWED_ORIGINS",
                )
                for item in self._split_csv(raw_origins)
            )
        )
        if not origins:
            raise ValueError(
                f"{prefix.upper()}_FRONTEND_ALLOWED_ORIGINS cannot be empty"
            )
        default_return_to = self._validate_relative_path(
            str(getattr(self, f"{prefix}_auth_default_return_to")),
            field=f"{prefix.upper()}_AUTH_DEFAULT_RETURN_TO",
        )
        allowed_return_paths = tuple(
            self._validate_relative_path(
                item,
                field=f"{prefix.upper()}_AUTH_ALLOWED_RETURN_PATHS",
            )
            for item in self._split_csv(
                str(getattr(self, f"{prefix}_auth_allowed_return_paths"))
            )
        )
        if not allowed_return_paths or not any(
            self._path_is_allowed(default_return_to, allowed)
            for allowed in allowed_return_paths
        ):
            raise ValueError(
                f"{prefix.upper()}_AUTH_DEFAULT_RETURN_TO must match "
                f"{prefix.upper()}_AUTH_ALLOWED_RETURN_PATHS"
            )
        return BrowserSurfaceProfile(
            surface=surface,
            client_id=str(getattr(self, f"{prefix}_casdoor_client_id")),
            client_secret=str(getattr(self, f"{prefix}_casdoor_client_secret")),
            redirect_uri=str(getattr(self, f"{prefix}_casdoor_redirect_uri")),
            application=str(getattr(self, f"{prefix}_casdoor_application")),
            frontend_base_url=frontend_base,
            frontend_origins=origins,
            policy_version=str(getattr(self, f"{prefix}_auth_policy_version")),
            role_allowlist=frozenset(
                self._split_csv(str(getattr(self, f"{prefix}_auth_role_allowlist")))
            ),
            scope_allowlist=frozenset(
                self._split_csv(str(getattr(self, f"{prefix}_auth_scope_allowlist")))
            ),
            default_return_to=default_return_to,
            allowed_return_paths=allowed_return_paths,
            required_scopes=(f"{self.app_slug}:admin",) if surface == "admin" else (),
            session_cookie_name=f"sunmoonai_{self.app_slug}_{surface}_sid",
            transaction_cookie_name=f"sunmoonai_{self.app_slug}_{surface}_oidc_tx",
            session_key_prefix=f"{self.app_slug}:auth:{surface}:session:",
            transaction_key_prefix=f"{self.app_slug}:auth:{surface}:oidc:",
        )

    @property
    def frontend_origin_list(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                (
                    *self.browser_profile("admin").frontend_origins,
                    *self.browser_profile("web").frontend_origins,
                )
            )
        )

    def allowed_organizations(self, surface: BrowserSurface) -> frozenset[str]:
        if surface == "admin":
            return frozenset(self._split_csv(self.casdoor_organization))
        return frozenset(self._split_csv(self.web_casdoor_organizations))

    def require_browser_identity(self, surface: BrowserSurface | None = None) -> None:
        surfaces: tuple[BrowserSurface, ...] = (
            (surface,) if surface is not None else ("admin", "web")
        )
        for item in surfaces:
            organizations = self.allowed_organizations(item)
            if not organizations or any(
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", name)
                for name in organizations
            ):
                field = (
                    "CASDOOR_ORGANIZATION"
                    if item == "admin"
                    else "WEB_CASDOOR_ORGANIZATIONS"
                )
                raise ValueError(f"{field} must name at least one valid organization")
            if item == "admin" and len(organizations) != 1:
                raise ValueError(
                    "CASDOOR_ORGANIZATION must name exactly one organization"
                )
        provider_origin = self._strict_origin(
            self.casdoor_endpoint, field="CASDOOR_ENDPOINT"
        )
        discovery = urlsplit(self.casdoor_discovery_endpoint)
        if (
            discovery.scheme not in {"http", "https"}
            or not discovery.hostname
            or discovery.username
            or discovery.password
            or discovery.query
            or discovery.fragment
            or discovery.path != "/.well-known/openid-configuration"
        ):
            raise ValueError(
                "CASDOOR_DISCOVERY_URL must use the standard discovery path"
            )
        discovery_origin = self._strict_origin(
            urlunsplit((discovery.scheme, discovery.netloc, "", "", "")), field="origin"
        )
        if discovery_origin != provider_origin:
            raise ValueError(
                "CASDOOR_DISCOVERY_URL must use the CASDOOR_ENDPOINT origin"
            )
        if self.is_production and urlsplit(provider_origin).scheme != "https":
            raise ValueError("CASDOOR_ENDPOINT must use HTTPS in production")

        for item in surfaces:
            profile = self.browser_profile(item)
            required = {
                f"{item.upper()}_CASDOOR_CLIENT_ID": profile.client_id,
                f"{item.upper()}_CASDOOR_CLIENT_SECRET": profile.client_secret,
                f"{item.upper()}_CASDOOR_REDIRECT_URI": profile.redirect_uri,
                f"{item.upper()}_FRONTEND_BASE_URL": profile.frontend_base_url,
            }
            missing = sorted(
                name for name, value in required.items() if not value.strip()
            )
            if missing:
                raise ValueError(
                    f"browser identity configuration missing: {', '.join(missing)}"
                )
            redirect = urlsplit(profile.redirect_uri)
            expected_path = f"/api/auth/{item}/callback"
            if (
                redirect.scheme not in {"http", "https"}
                or not redirect.hostname
                or redirect.username
                or redirect.password
                or redirect.query
                or redirect.fragment
                or redirect.path != expected_path
            ):
                raise ValueError(
                    f"{item.upper()}_CASDOOR_REDIRECT_URI must end at {expected_path}"
                )
            redirect_origin = self._strict_origin(
                urlunsplit((redirect.scheme, redirect.netloc, "", "", "")),
                field="origin",
            )
            if redirect_origin != profile.frontend_base_url:
                raise ValueError(
                    f"{item.upper()}_CASDOOR_REDIRECT_URI must use the matching "
                    "FRONTEND_BASE_URL origin"
                )
            if profile.frontend_base_url not in profile.frontend_origins:
                raise ValueError(
                    f"{item.upper()}_FRONTEND_ALLOWED_ORIGINS must include "
                    "FRONTEND_BASE_URL"
                )
            if self.is_production and redirect.scheme != "https":
                raise ValueError(
                    f"{item.upper()}_CASDOOR_REDIRECT_URI must use HTTPS in production"
                )

    @property
    def downstream_allowed_path_prefix_list(self) -> tuple[str, ...]:
        return tuple(
            self._validate_relative_path(
                item, field="DOWNSTREAM_ALLOWED_PATH_PREFIXES"
            ).rstrip("/")
            for item in self._split_csv(self.downstream_allowed_path_prefixes)
        )

    def require_downstream_identity(self) -> None:
        required = {
            "DOWNSTREAM_BASE_URL": self.downstream_base_url,
            "DOWNSTREAM_CLIENT_ID": self.downstream_client_id,
            "DOWNSTREAM_CLIENT_SECRET": self.downstream_client_secret,
            "DOWNSTREAM_SCOPE": self.downstream_scope,
        }
        missing = sorted(name for name, value in required.items() if not value.strip())
        if missing:
            raise ValueError(
                f"downstream service configuration missing: {', '.join(missing)}"
            )
        downstream_origin = self._strict_origin(
            self.downstream_base_url, field="DOWNSTREAM_BASE_URL"
        )
        local_origins = {
            self.browser_profile("admin").frontend_base_url,
            self.browser_profile("web").frontend_base_url,
        }
        if downstream_origin in local_origins:
            raise ValueError("DOWNSTREAM_BASE_URL cannot target this Backend")
        if not self.downstream_allowed_path_prefix_list:
            raise ValueError("DOWNSTREAM_ALLOWED_PATH_PREFIXES cannot be empty")
        if self.is_production and not self.downstream_verify_ssl:
            raise ValueError("DOWNSTREAM_VERIFY_SSL must be true in production")

    @property
    def service_auth_subject_bindings(self) -> dict[str, frozenset[str]]:
        try:
            raw = json.loads(self.service_auth_subject_bindings_json)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "SERVICE_AUTH_SUBJECT_BINDINGS_JSON must be valid JSON"
            ) from exc
        if not isinstance(raw, dict):
            raise ValueError("SERVICE_AUTH_SUBJECT_BINDINGS_JSON must be a JSON object")
        result: dict[str, frozenset[str]] = {}
        for subject, scopes in raw.items():
            if (
                not isinstance(subject, str)
                or not subject.strip()
                or len(subject) > 512
                or not isinstance(scopes, list)
            ):
                raise ValueError("SERVICE_AUTH_SUBJECT_BINDINGS_JSON is invalid")
            normalized = frozenset(
                item.strip()
                for item in scopes
                if isinstance(item, str) and item.strip()
            )
            if len(normalized) != len(scopes) or any(
                len(item) > 128 for item in normalized
            ):
                raise ValueError("SERVICE_AUTH_SUBJECT_BINDINGS_JSON is invalid")
            if subject.strip() in result:
                raise ValueError(
                    "SERVICE_AUTH_SUBJECT_BINDINGS_JSON has a duplicate subject"
                )
            result[subject.strip()] = normalized
        return result

    def require_service_identity(self) -> None:
        if not self.service_auth_audience.strip():
            raise ValueError("SERVICE_AUTH_AUDIENCE is required")
        if not self.service_auth_subject_bindings:
            raise ValueError("SERVICE_AUTH_SUBJECT_BINDINGS_JSON cannot be empty")
        if not self.casdoor_discovery_endpoint:
            raise ValueError("CASDOOR discovery is required for service identity")

    @property
    def celery_enabled(self) -> bool:
        return bool(self.celery_broker_url)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
