"""Exercise identity separation, submission changes and original market writes."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Literal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.application.dto.qualifications import WorkCommand, WorkRef
from app.application.dto.relationship import ConflictReceipt
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security import Principal
from app.infrastructure.repositories import auth_user, qualification_work
from app.infrastructure.repositories.qualification_work import (
    LEAD,
    REVIEWER,
    QualificationWork,
    release_review_work,
)
from tests.test_auth_adapters import db as db

pytestmark = pytest.mark.asyncio


async def different(check):
    assert check.source == "knowmart" and check.reporter.subject == "seller"
    return ConflictReceipt(
        recheck=None,
        check_id=uuid4(),
        revision=1,
        result="different",
        checked_at=datetime.now(UTC),
    )


async def same(check):
    return (await different(check)).model_copy(update={"result": "same"})


async def nobody(key):
    raise AssertionError(key)


@pytest.fixture
async def people(db, monkeypatch):
    for mod in (auth_user, qualification_work):
        monkeypatch.setattr(
            mod, "get_postgres", lambda: SimpleNamespace(session_factory=db)
        )
    actors = []
    now = datetime.now(UTC)
    for name, role in (
        ("seller", None),
        ("first", REVIEWER),
        ("second", REVIEWER),
        ("lead", LEAD),
    ):
        record = await auth_user.SqlUserDirectory().upsert(
            subject=name,
            issuer="https://issuer.example.test",
            organization="sunmoon-staff" if role else "sunmoonai",
            surface="admin" if role else "web",
            username=name,
            email=None,
            display_name=name,
            roles=[],
            scopes=[],
        )
        if role:
            actors.append(
                Principal(
                    actor_type="user",
                    app="knowmart",
                    surface="admin",
                    audience="knowmart-admin",
                    actor_id=record["id"],
                    subject=name,
                    issuer="https://issuer.example.test",
                    authenticated_at=now,
                    expires_at=now + timedelta(hours=1),
                    policy_version="test",
                    session_epoch=record["session_epoch"],
                    roles=(role,),
                )
            )
    seller = uuid4()
    async with db() as s, s.begin():
        await s.execute(
            text("""INSERT INTO publisher(id,owner_subject,kind,name,review_status)
          VALUES (:id,'seller','individual','shop','pending')"""),
            {"id": seller},
        )
        await qualification_work.SqlMarketRepository(s).add_publisher_change(
            dict(publisher_id=seller, kind="individual", name="prior")
        )
        for kind in ("license", "id_front"):
            await s.execute(
                text("""
                INSERT INTO publisher_document
                  (id,publisher_id,kind,media_type,size_bytes,sha256,content)
                VALUES(gen_random_uuid(),:id,:kind,'image/png',3,repeat('a',64),:content)
            """),
                dict(id=seller, kind=kind, content=b"doc"),
            )
        await s.execute(
            text("""
            INSERT INTO publisher_license
                (id,publisher_id,category,license_name,license_no,document_id,review_status)
            SELECT gen_random_uuid(),:id,'finance.securities_advisory','lic','123',
              id,'pending'
              FROM publisher_document WHERE kind='license'
        """),
            dict(id=seller),
        )
    return actors


def command(
    row,
    action: Literal["claim", "handover", "approve", "reject", "revoke"] = "claim",
    **kw,
):
    return WorkCommand(
        revision=row["revision"],
        generation=row["generation"],
        operation=uuid4(),
        action=action,
        **kw,
    )


async def submit(db, actor, key, cmd, receiver=nobody, *, check=different):
    async with db() as s:
        result = await QualificationWork(s, actor, check).submit(key, cmd, receiver)
        await s.commit()
        return result


async def queue(db, p, view: qualification_work.Scope = "available", check=different):
    async with db() as s, s.begin():
        board = await QualificationWork(s, p, check).queue(view, page=1, limit=20)
        items = board["items"]
        assert isinstance(items, list)
        return {item["kind"]: item for item in items}


async def inspect(db, p, row, document=None, *, check=different):
    async with db() as s, s.begin():
        return await QualificationWork(s, p, check).inspect(
            row["id"],
            WorkRef(revision=row["revision"], generation=row["generation"]),
            document,
        )


async def test_single_holder_then_review_and_receipt(db, people):
    a, b, lead = people
    row = (await queue(db, a))["publisher"]
    assert "publisher" not in row and not row["assigned"]
    with pytest.raises(NotFoundError):
        await inspect(db, a, row)
    outcomes = await asyncio.gather(
        *(submit(db, p, row["id"], command(row)) for p in (a, b)),
        return_exceptions=True,
    )
    assert sum(isinstance(o, dict) for o in outcomes) == 1, outcomes
    if isinstance(outcomes[1], dict):
        a, b = b, a
    item = (await queue(db, a, "mine"))["publisher"]
    info = await inspect(db, a, item)
    assert info["publisher"]["name"] == "shop"
    assert [h["name"] for h in info["publisher_history"]] == ["prior"]
    assert "publisher_history" not in await inspect(db, lead, item)
    assert len(info["documents"]) == 1
    doc = UUID(info["documents"][0]["document_id"])
    assert (await inspect(db, a, item, doc))["content"] == b"doc"
    for other in b, lead:
        with pytest.raises(NotFoundError):
            await inspect(db, other, item, doc)
    with pytest.raises(ForbiddenError):
        await inspect(db, a, item, doc, check=same)
    cmd = command(item, "approve")
    receipt = await submit(db, a, item["id"], cmd)
    assert receipt["stage"] == "approved" and receipt == await submit(
        db, a, item["id"], cmd
    )
    with pytest.raises(AppException, match="Request rejected"):
        await submit(db, a, item["id"], cmd.model_copy(update={"note": "altered"}))
    assert "publisher" not in await queue(db, b)
    approved = (await queue(db, b, "approved"))["publisher"]
    await submit(db, b, approved["id"], command(approved))
    updated = (await queue(db, b, "approved"))["publisher"]
    await submit(db, b, updated["id"], command(updated, "revoke", note="invalid"))
    async with db() as s:
        assert (
            await s.execute(text("SELECT review_status,reviewed_by FROM publisher"))
        ).one() == ("revoked", "second" if b is people[1] else "first")
        assert await s.scalar(text("SELECT count(*) FROM qualification_action")) == 4
        access = (
            await s.execute(
                text("""
            SELECT actor,count(*),count(document) FROM qualification_inspection
              GROUP BY actor
        """)
            )
        ).all()
        assert set(access) == {(a.actor_id, 2, 1), (lead.actor_id, 1, 0)}


async def test_handover_change_recusal_and_role_loss(db, people):
    a, b, lead = people
    row = (await queue(db, a))["license"]
    key = row["id"]
    await submit(db, a, key, command(row))
    item = (await queue(db, lead, "supervise"))["license"]
    assert "documents" not in await inspect(db, lead, item)
    assert (await inspect(db, a, item))["license"]["license_no"] == "123"

    async def receiver(actor):
        assert actor == b.actor_id
        return b

    transfer = command(item, "handover", note="change", recipient=b.actor_id)
    with pytest.raises(ForbiddenError):
        await submit(db, lead, key, transfer, receiver, check=same)
    await submit(db, lead, key, transfer, receiver)
    with pytest.raises(NotFoundError):
        await inspect(db, a, item)
    moved = (await queue(db, b, "mine"))["license"]
    assert not await queue(db, b, "mine", same)
    with pytest.raises(AppException):
        await submit(db, b, key, command(moved, "approve"))
    fresh = (await queue(db, a))["license"]
    await submit(db, a, key, command(fresh))
    await release_review_work(a, ())
    await release_review_work(a, ())
    new = (await queue(db, a))["license"]
    assert new["revision"] == fresh["revision"] + 2
    await submit(db, a, key, command(new))
    stale = (await queue(db, a, "mine"))["license"]
    async with db() as s, s.begin():
        await s.execute(text("UPDATE publisher_license SET license_no='321'"))
    with pytest.raises(AppException):
        await submit(db, a, key, command(stale, "approve"))
    again = (await queue(db, b))["license"]
    assert again["generation"] == stale["generation"] + 1
    await submit(db, b, key, command(again))
    current = (await queue(db, b, "mine"))["license"]
    await submit(db, b, key, command(current, "reject", note="mismatch"))
    assert not await queue(db, b, "mine")


async def test_receipt_failure_rolls_back_decision(db, people, monkeypatch):
    a = people[0]
    row = (await queue(db, a))["publisher"]
    await submit(db, a, row["id"], command(row))
    item = (await queue(db, a, "mine"))["publisher"]

    async def fail(*args):
        raise RuntimeError("receipt failed")

    monkeypatch.setattr(QualificationWork, "_record", fail)
    with pytest.raises(RuntimeError, match="receipt failed"):
        await submit(db, a, row["id"], command(item, "approve"))
    assert item == (await queue(db, a, "mine"))["publisher"]
    async with db() as s:
        assert await s.scalar(text("SELECT review_status FROM publisher")) == "pending"
        assert await s.scalar(text("SELECT count(*) FROM qualification_action")) == 1


async def test_original_registration_lookup_and_disputed_replay(db, people):
    from app.infrastructure.repositories.registration import (
        inspect_registration,
        register_shop,
    )
    from tests.shop_accounts import registration

    wrong = people[0]
    handler = wrong.model_copy(update={"roles": ("knowmart.governance",)})
    event = registration("customer")
    async with db() as s:
        with pytest.raises(ForbiddenError):
            await inspect_registration(s, wrong, event.event_id)
        missing = await inspect_registration(s, handler, event.event_id)
        assert missing["outcome"] == "missing"
        assert set(missing) == {"check_id", "checked_at", "outcome"}
        assert not await s.scalar(text("SELECT count(*) FROM shop"))
        original = await register_shop(s, event)
        assert (await inspect_registration(s, handler, event.event_id))[
            "outcome"
        ] == "verified"
        mismatch = event.model_copy(update={"nickname": "other"})
        for _ in range(2):
            with pytest.raises(AppException):
                await register_shop(s, mismatch)
        check = await inspect_registration(s, handler, event.event_id)
        assert check["outcome"] == "conflict"
        assert await register_shop(s, event) == original
        assert await s.scalar(text("SELECT count(*) FROM shop")) == 1
        assert await s.scalar(text("SELECT count(*) FROM registration_dispute")) == 1
        assert await s.scalar(text("SELECT count(*) FROM registration_lookup")) == 3
