"""Tests for the private terms list: the /terms route and learning from documents."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models.term import Term
from app.services import term as term_service
from app.services.scrub import PrivateTerm

VISA_TEST_PAN = "4111 1111 1111 1111"


async def test_add_a_name_and_list_it(client: AsyncClient):
    response = await client.post("/api/terms", json={"term": "  Jane   Doe "})
    assert response.status_code == 201
    body = response.json()
    assert (body["kind"], body["display"], body["source"]) == ("name", "Jane Doe", "user")

    listed = (await client.get("/api/terms")).json()
    assert [t["display"] for t in listed] == ["Jane Doe"]


async def test_a_number_is_stored_as_digits_and_shown_masked(client: AsyncClient, session_factory):
    response = await client.post("/api/terms", json={"term": "123-4567"})
    assert response.status_code == 201
    assert response.json()["display"] == "••4567"
    assert response.json()["kind"] == "number"
    # The full number never goes back out.
    assert "1234567" not in (await client.get("/api/terms")).text

    async with session_factory() as session:
        assert (await session.scalars(select(Term.term))).all() == ["1234567"]


async def test_a_card_number_is_refused_and_not_stored(client: AsyncClient, session_factory):
    response = await client.post("/api/terms", json={"term": VISA_TEST_PAN})
    assert response.status_code == 422
    assert "card number" in response.json()["detail"]
    async with session_factory() as session:
        assert (await session.scalars(select(Term))).all() == []


async def test_too_short_values_are_refused(client: AsyncClient):
    assert (await client.post("/api/terms", json={"term": "Jo"})).status_code == 422
    assert (await client.post("/api/terms", json={"term": "12345"})).status_code == 422


async def test_a_duplicate_is_refused_whatever_its_case(client: AsyncClient):
    await client.post("/api/terms", json={"term": "Jane Doe"})
    response = await client.post("/api/terms", json={"term": "JANE DOE"})
    assert response.status_code == 409


async def test_delete(client: AsyncClient):
    term_id = (await client.post("/api/terms", json={"term": "Jane Doe"})).json()["id"]
    assert (await client.delete(f"/api/terms/{term_id}")).status_code == 204
    assert (await client.get("/api/terms")).json() == []
    assert (await client.delete(f"/api/terms/{term_id}")).status_code == 404


async def test_terms_need_a_signed_in_user(anon_client: AsyncClient):
    assert (await anon_client.get("/api/terms")).status_code == 401


# ── learning ────────────────────────────────────────────────────────────────


async def test_learn_saves_detected_values_once(session_factory):
    detected = {PrivateTerm("JANE Q DOE", "name"), PrivateTerm("1234567", "number")}
    async with session_factory() as session:
        await term_service.learn(session, detected, keep_terms=["Checking"])
        await session.commit()
        await term_service.learn(session, detected, keep_terms=["Checking"])
        await session.commit()
        await session.commit()
        rows = (await session.scalars(select(Term))).all()
    assert sorted((t.term, t.kind, t.source) for t in rows) == [
        ("1234567", "number", "detected"),
        ("JANE Q DOE", "name", "detected"),
    ]


async def test_learn_skips_account_names_cards_and_short_values(session_factory):
    detected = {
        PrivateTerm("BANK OZK", "name"),  # part of an account name
        PrivateTerm("Bank OZK Checking Plus", "name"),  # contains an account name
        PrivateTerm("4111111111111111", "number"),  # a card number
        PrivateTerm("12345", "number"),  # too short
    }
    async with session_factory() as session:
        await term_service.learn(session, detected, keep_terms=["Bank OZK Checking"])
        await session.commit()
        await session.commit()
        assert (await session.scalars(select(Term))).all() == []


async def test_learned_terms_are_never_logged(session_factory, caplog):
    async with session_factory() as session:
        await term_service.learn(session, {PrivateTerm("JANE Q DOE", "name")}, keep_terms=[])
        await session.commit()
    assert "JANE" not in caplog.text


# ── aliases ───────────────────────────────────────────────────────────────────


async def test_add_an_alias_and_list_it(client: AsyncClient):
    response = await client.post("/api/terms/aliases", json={"name": " Acme  Bank ", "alias": "Bank A"})
    assert response.status_code == 201
    body = response.json()
    assert (body["kind"], body["display"], body["alias"]) == ("alias", "Acme Bank", "Bank A")
    assert (await client.get("/api/terms")).json()[0]["alias"] == "Bank A"


@pytest.mark.parametrize("alias", ["Employer", "bank a", "Bank AB", "B A", "Bank 1"])
async def test_an_alias_must_be_a_word_and_a_capital_letter(client: AsyncClient, alias):
    response = await client.post("/api/terms/aliases", json={"name": "Initech", "alias": alias})
    assert response.status_code == 422
    assert "capital letter" in response.json()["detail"]


async def test_a_short_name_like_ej_is_allowed_but_not_a_number(client: AsyncClient):
    ok = await client.post("/api/terms/aliases", json={"name": "GB", "alias": "Broker A"})
    assert ok.status_code == 201
    bad = await client.post("/api/terms/aliases", json={"name": "123456", "alias": "Broker A"})
    assert bad.status_code == 422


async def test_an_alias_name_already_on_the_list_is_refused(client: AsyncClient):
    await client.post("/api/terms", json={"term": "Acme Bank"})
    response = await client.post("/api/terms/aliases", json={"name": "ACME BANK", "alias": "Bank A"})
    assert response.status_code == 409


async def test_aliases_load_apart_from_private_terms_oldest_first(client: AsyncClient, session_factory):
    await client.post("/api/terms", json={"term": "Jane Doe"})
    await client.post("/api/terms/aliases", json={"name": "Globex Brokerage", "alias": "Broker A"})
    await client.post("/api/terms/aliases", json={"name": "GB", "alias": "Broker A"})
    async with session_factory() as session:
        assert await term_service.load(session) == [PrivateTerm("Jane Doe", "name")]
        assert await term_service.load_aliases(session) == (
            ("Globex Brokerage", "Broker A"),
            ("GB", "Broker A"),
        )
