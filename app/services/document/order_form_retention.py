import logging
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import Literal

from app.config.settings import resolve_runtime_path, settings

logger = logging.getLogger(__name__)


class OrderFormRetentionUnavailable(ValueError):
    pass


def _marker(form: Path) -> Path:
    return form.parent / ".expirations" / form.name


def register_order_form_expiration(form: Path) -> None:
    marker = _marker(form)
    if marker.exists():
        return
    marker.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=marker.parent, mode="w", encoding="ascii", delete=False) as file:
        staged = Path(file.name)
        try:
            file.write(str(time() + settings.ai_document_retention_days * 86400))
            file.close()
            staged.replace(marker)
        finally:
            staged.unlink(missing_ok=True)


def order_form_retention_state(form: Path) -> Literal["untracked", "active", "expired"]:
    try:
        deadline = float(_marker(form).read_text(encoding="ascii"))
    except FileNotFoundError:
        return "untracked"
    except (OSError, ValueError) as exc:
        raise OrderFormRetentionUnavailable from exc
    if not isfinite(deadline):
        raise OrderFormRetentionUnavailable
    return "expired" if deadline <= time() else "active"


def order_form_expired(form: Path) -> bool:
    return order_form_retention_state(form) == "expired"


def purge_expired_order_forms() -> None:
    base = resolve_runtime_path(settings.payment_order_output_dir)
    for form in base.glob("purchase_order_*.xlsx"):
        try:
            if order_form_expired(form):
                form.unlink(missing_ok=True)
        except (OSError, ValueError):
            logger.warning("Could not check or purge an order form expiration", exc_info=False)
