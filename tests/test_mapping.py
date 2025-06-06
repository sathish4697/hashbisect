from __future__ import annotations

import pytest

from hashbisect.mapping import DEFAULT_MAPPING_TOML, MappingError, load_mapping, parse_mapping


def _one(columns: str, keys: str = '["id"]') -> str:
    return (
        f'[tables.t]\nkeys = {keys}\n[[tables.t.columns]]\nname = "id"\ntype = "integer"\n'
        + columns
    )


def test_default_mapping_declares_the_ledger():
    table = parse_mapping(DEFAULT_MAPPING_TOML).table("postings")
    assert table.keys == ("posting_id",)
    amount = table.column("amount")
    assert (amount.source, amount.target, amount.logical, amount.scale) == (
        "amount_minor",
        "amount",
        "money",
        2,
    )
    assert amount.source_physical == "minor_int" and amount.target_physical == "decimal"
    assert table.column("value_ts").target_physical == "timestamptz"
    assert [c.name for c in table.value_columns][0] == "account_id"
    assert "posting_id" not in [c.name for c in table.value_columns]


def test_with_keys_moves_a_column_out_of_the_hash():
    table = parse_mapping(DEFAULT_MAPPING_TOML).table("postings")
    composite = table.with_keys(("account_id", "posting_id"))
    assert "account_id" not in [c.name for c in composite.value_columns]


def test_tolerances_are_parsed():
    text = _one(
        '[[tables.t.columns]]\nname = "m"\ntype = "text"\n'
        'tolerances = ["trim_trailing_whitespace"]\n'
        '[[tables.t.columns]]\nname = "ts"\ntype = "timestamp_utc"\n'
        'tolerances = ["truncate_timestamp_to=s"]\n'
    )
    table = parse_mapping(text).table("t")
    assert table.column("m").trim_trailing_whitespace is True
    assert table.column("ts").truncate_timestamp_to == "s"
    assert table.column("ts").effective_precision == "s"


@pytest.mark.parametrize(
    ("columns", "message"),
    [
        ('[[tables.t.columns]]\nname = "x"\ntype = "float"\n', "type must be one of"),
        (
            '[[tables.t.columns]]\nname = "x"\ntype = "bool"\nsource_physical = "decimal"\n',
            "not valid",
        ),
        (
            '[[tables.t.columns]]\nname = "x"\ntype = "integer"\n'
            'tolerances = ["trim_trailing_whitespace"]\n',
            "only applies to text",
        ),
        (
            '[[tables.t.columns]]\nname = "x"\ntype = "text"\ntolerances = ["round_it"]\n',
            "unknown tolerance",
        ),
        ('[[tables.t.columns]]\nname = "id"\ntype = "integer"\n', "declares a column twice"),
        ('[[tables.t.columns]]\nname = "x"\ntype = "money"\nscale = 12\n', "scale"),
    ],
)
def test_invalid_columns_are_rejected(columns, message):
    with pytest.raises(MappingError, match=message):
        parse_mapping(_one(columns))


def test_key_must_exist_be_integer_or_text_and_leave_a_value_column():
    with pytest.raises(MappingError, match="no column"):
        parse_mapping(_one('[[tables.t.columns]]\nname = "x"\ntype = "text"\n', '["nope"]'))
    with pytest.raises(MappingError, match="keys must be"):
        parse_mapping(_one('[[tables.t.columns]]\nname = "d"\ntype = "date"\n', '["d"]'))
    with pytest.raises(MappingError, match="no non-key columns"):
        parse_mapping(_one(""))


def test_unknown_table_and_bad_toml(tmp_path):
    mapping = parse_mapping(DEFAULT_MAPPING_TOML)
    with pytest.raises(MappingError, match="unknown table"):
        mapping.table("ledger")
    with pytest.raises(MappingError, match="not valid TOML"):
        parse_mapping("[tables")
    path = tmp_path / "m.toml"
    path.write_text(DEFAULT_MAPPING_TOML, encoding="utf-8")
    assert load_mapping(path).source_engine == "sqlite"
