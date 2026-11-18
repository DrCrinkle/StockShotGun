"""Chase and Wells Fargo position rows: an unreadable dollar field keeps the
position (the field reads None); an unreadable quantity raises, because a
dropped row reads as nothing held and the sweep acts on that."""

from __future__ import annotations

import asyncio

import pytest

from brokers.chase import parse_position
from brokers.holdings import position_display
from brokers.wellsfargo import parse_holdings_table


def _chase_row(**fields):
    row = {
        "securityIdDetail": {"symbolSecurityIdentifier": "KAPA"},
        "tradedUnitQuantity": 3,
        "marketValue": {"baseValueAmount": 30.0},
        "marketPrice": {"baseValueAmount": 10.0},
        "tradedCost": {"baseValueAmount": 25.0},
        "unrealizedGainLoss": {"baseValueAmount": 5.0},
    }
    row.update(fields)
    return row


def test_chase_row_with_unreadable_dollar_fields_keeps_its_quantity():
    position = parse_position(
        _chase_row(marketValue={"baseValueAmount": "n/a"}, marketPrice=None, tradedCost={})
    )
    assert position is not None
    assert (position["symbol"], position["quantity"]) == ("KAPA", 3.0)
    assert position["current_value"] is None
    assert position["price"] is None
    assert position["cost_basis"] is None
    assert position_display(position).current_value == "N/A"


@pytest.mark.parametrize("quantity", ["three", None])
def test_chase_row_with_unreadable_quantity_raises(quantity):
    with pytest.raises(RuntimeError, match="KAPA"):
        parse_position(_chase_row(tradedUnitQuantity=quantity))


def test_chase_row_without_quantity_raises():
    row = _chase_row()
    del row["tradedUnitQuantity"]
    with pytest.raises(RuntimeError, match="KAPA"):
        parse_position(row)


def test_chase_positions_call_keeps_a_row_with_a_bad_dollar_field(monkeypatch):
    from brokers import chase

    client = chase.ChaseClient(username="u", password="p")

    async def positions(url, **kwargs):
        return {"positions": [_chase_row(marketValue={"baseValueAmount": "n/a"})]}

    monkeypatch.setattr(client, "_call_chase_api", positions)
    (position,) = asyncio.run(client._fetch_holdings_json("9001"))
    assert (position["symbol"], position["quantity"]) == ("KAPA", 3.0)


def test_chase_rows_naming_nothing_or_holding_nothing_are_not_positions():
    assert parse_position(_chase_row(securityIdDetail={})) is None
    assert parse_position(_chase_row(tradedUnitQuantity=0)) is None


def _wf_page(quantity: str, price: str) -> str:
    return f"""
    <table><tbody>
      <tr class="level1">
        <td role="rowheader"><a class="navlink quickquote">KAPA,popup</a>
          <div class="data-content"><div>x</div><div>Kapa Inc</div></div></td>
        <td class="datanumeric"><div>-</div></td>
        <td class="datanumeric"><div>{quantity}</div></td>
        <td class="datanumeric"><div>{price}</div></td>
      </tr>
    </tbody></table>
    """


def test_wells_fargo_row_with_unreadable_price_keeps_its_quantity():
    (position,) = parse_holdings_table(_wf_page("1,200", "--"))
    assert (position["symbol"], position["quantity"]) == ("KAPA", 1200.0)
    assert position["price"] is None
    assert position["current_value"] is None


def test_wells_fargo_row_reads_quantity_and_price():
    (position,) = parse_holdings_table(_wf_page("2", "$1,000.50"))
    assert (position["quantity"], position["price"], position["current_value"]) == (
        2.0,
        1000.5,
        2001.0,
    )


@pytest.mark.parametrize("quantity", ["--", ""])
def test_wells_fargo_row_with_unreadable_quantity_raises(quantity):
    with pytest.raises(RuntimeError, match="KAPA"):
        parse_holdings_table(_wf_page(quantity, "$1.00"))
