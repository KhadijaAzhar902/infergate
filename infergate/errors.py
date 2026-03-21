"""Error types shared by providers, router and API."""


class GatewayError(Exception):
    status = 500
    code = "gateway_error"

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message)
        self.message = message  # safe to show to API clients
        self.detail = detail  # may quote upstream output: logs and admin views only


class ProviderError(GatewayError):
    """An upstream provider failed. ``retryable`` drives retry and failover."""

    status = 502
    code = "upstream_error"

    def __init__(self, message: str, *, retryable: bool = True, upstream_status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.upstream_status = upstream_status


class UpstreamRejected(ProviderError):
    """The upstream rejected the request itself (4xx); retrying elsewhere will not help."""

    status = 400
    code = "upstream_rejected"

    def __init__(self, message: str, upstream_status: int):
        super().__init__(message, retryable=False, upstream_status=upstream_status)
        self.status = upstream_status if 400 <= upstream_status < 500 else 400


class AllProvidersFailed(GatewayError):
    status = 502
    code = "all_providers_failed"


class UnknownModel(GatewayError):
    status = 404
    code = "model_not_found"


class AuthError(GatewayError):
    status = 401
    code = "invalid_api_key"


class Forbidden(GatewayError):
    status = 403
    code = "forbidden"


class RateLimited(GatewayError):
    status = 429
    code = "rate_limit_exceeded"

    def __init__(self, message: str, retry_after: float = 1.0):
        super().__init__(message)
        self.retry_after = retry_after


class BudgetExceeded(GatewayError):
    status = 402
    code = "budget_exceeded"


class GuardrailBlocked(GatewayError):
    status = 400
    code = "guardrail_blocked"
