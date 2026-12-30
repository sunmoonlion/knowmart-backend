"""用成交回执查回本人的持有。这里不能授予、补发或撤销使用权。"""

from __future__ import annotations

import asyncio
import logging
import re
from itertools import batched
from uuid import UUID

from app.application.errors.exceptions import (
    BadGatewayError,
    ForbiddenError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.application.ports.market import KnowledgeVault, Row

log = logging.getLogger(__name__)


def purchase_ref(trade_id: UUID, index: int) -> str:
    return f"knowmart-trade:{trade_id}:{index}"


async def locate_purchases(
    vault: KnowledgeVault | None, role: str, trades: list[Row], views: list[Row]
) -> None:
    lines: list[Row] = []
    targets: dict[str, Row] = {}
    for trade, view in zip(trades, views, strict=True):
        if trade["kind"] != "knowledge":
            continue
        planned = trade.get("planned") or []
        for n, (receipt, public) in enumerate(
            zip(trade["granted"] or [], view["granted"], strict=True)
        ):
            public["access"] = "unconfirmed"
            if trade.get("failure") == "violation_taken_down":
                public["access"] = "unavailable"
                continue
            if (trade.get("failure") or "").startswith("violation_"):
                continue
            item, version, digest = (
                receipt.get("item_id"),
                receipt.get("version_no"),
                receipt.get("sha256"),
            )
            if (
                not item
                or n >= len(planned)
                or item != planned[n].get("seller_item_id")
                or item != receipt.get("seller_item_id")
                or type(version) is not int
                or not 1 <= version <= 999999999
                or not isinstance(digest, str)
                or not re.fullmatch("[a-f0-9]{64}", digest)
            ):
                continue
            public["version_no"] = version
            ref = purchase_ref(trade["id"], n)
            targets[ref] = public
            lines.append(
                dict(
                    seller=trade["seller_subject"],
                    buyer=trade["buyer_subject"],
                    material_id=item,
                    version_no=version,
                    sha256=digest,
                    transaction_ref=ref,
                )
            )
    if not lines or vault is None:
        return
    try:
        # 交易记录仍可查。未收到的批次保留待核，不拿另一笔成交代替。
        async with asyncio.timeout(4):
            for batch in batched(lines, 200):
                found = await vault.purchase_locations(role, batch)
                for ref, holding_id in found.items():
                    if holding_id is None:
                        targets[ref]["access"] = "unavailable"
                    else:
                        targets[ref].update(access="available", holding_id=holding_id)
    except TimeoutError:
        log.warning("purchase_check_timeout")
    except (
        BadGatewayError,
        ServiceUnavailableError,
        ForbiddenError,
        UnauthorizedError,
    ) as exc:
        log.warning("purchase_check_unconfirmed reason=%s", exc.code)
