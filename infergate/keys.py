"""API key issuing, authentication, budgets."""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from infergate.db import ApiKey, RequestLog
from infergate.errors import AuthError, BudgetExceeded, Forbidden

PREFIX = "ig_"


def hash_secret(secret: str) -> str:
    # Secrets are 192 bits of randomness, so a fast unsalted hash is sufficient (no guessing).
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass(frozen=True)
class KeyInfo:
    id: int | None
    name: str
    rpm: int
    monthly_budget_usd: float | None
    allowed_models: tuple[str, ...]

    def check_model(self, alias: str) -> None:
        if self.allowed_models and alias not in self.allowed_models:
            raise Forbidden(f"this API key may not use model '{alias}'")


ANONYMOUS = "anonymous"


def month_start() -> datetime:
    n = datetime.now(UTC)
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


class KeyService:
    def __init__(self, sessions: sessionmaker):
        self.sessions = sessions

    def create(
        self,
        name: str,
        rpm: int = 60,
        monthly_budget_usd: float | None = None,
        allowed_models: list[str] | None = None,
    ) -> tuple[ApiKey, str]:
        if not name.strip() or len(name) > 80:
            raise ValueError("name must be 1-80 characters")
        if rpm < 1:
            raise ValueError("rpm must be at least 1")
        if monthly_budget_usd is not None and monthly_budget_usd < 0:
            raise ValueError("budget must not be negative")
        secret = PREFIX + secrets.token_urlsafe(24)
        row = ApiKey(
            name=name.strip(),
            prefix=secret[:8],
            key_hash=hash_secret(secret),
            rpm=rpm,
            monthly_budget_usd=monthly_budget_usd,
            allowed_models=allowed_models or [],
        )
        with self.sessions() as db:
            db.add(row)
            db.commit()
        return row, secret

    def authenticate(self, secret: str) -> KeyInfo:
        if not secret.startswith(PREFIX):
            raise AuthError("invalid API key")
        with self.sessions() as db:
            row = db.scalar(select(ApiKey).where(ApiKey.key_hash == hash_secret(secret)))
        if row is None or row.revoked:
            raise AuthError("invalid API key")
        return KeyInfo(row.id, row.name, row.rpm, row.monthly_budget_usd, tuple(row.allowed_models))

    def spend_this_month(self, key_id: int) -> float:
        with self.sessions() as db:
            total = db.scalar(
                select(func.coalesce(func.sum(RequestLog.cost_usd), 0.0)).where(
                    RequestLog.key_id == key_id, RequestLog.ts >= month_start()
                )
            )
        return float(total or 0.0)

    def check_budget(self, info: KeyInfo) -> None:
        if info.id is None or info.monthly_budget_usd is None:
            return
        spent = self.spend_this_month(info.id)
        if spent >= info.monthly_budget_usd:
            raise BudgetExceeded(
                f"monthly budget of ${info.monthly_budget_usd:.2f} exhausted (spent ${spent:.4f})"
            )

    def list(self) -> list[dict]:
        with self.sessions() as db:
            rows = list(db.scalars(select(ApiKey).order_by(ApiKey.id.desc())))
        return [
            {
                "id": r.id,
                "name": r.name,
                "prefix": r.prefix,
                "rpm": r.rpm,
                "monthly_budget_usd": r.monthly_budget_usd,
                "spent_this_month_usd": round(self.spend_this_month(r.id), 6),
                "allowed_models": r.allowed_models,
                "revoked": r.revoked,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]

    def revoke(self, key_id: int) -> bool:
        with self.sessions() as db:
            row = db.get(ApiKey, key_id)
            if row is None:
                return False
            row.revoked = True
            db.commit()
        return True
