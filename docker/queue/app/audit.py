from sqlalchemy.orm import Session

from app.models import AuditLog


def write_audit(
    session: Session,
    *,
    action: str,
    detail: str = "",
    remote_addr: str = "",
) -> None:
    session.add(
        AuditLog(action=action[:64], detail=detail[:4000], remote_addr=remote_addr[:64])
    )
