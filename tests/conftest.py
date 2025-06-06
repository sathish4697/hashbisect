from __future__ import annotations

from pathlib import Path

import pytest

from hashbisect.adapters import open_adapter
from hashbisect.mapping import TableMapping, load_mapping
from hashbisect.synth import SynthConfig, Truth, generate

LEAF = 64


class Dataset:
    def __init__(self, root: Path, truth: Truth) -> None:
        self.root = root
        self.truth = truth
        self.mapping_path = root / "mapping.toml"
        self.source_path = root / "source.sqlite"
        self.target_path = root / "target.duckdb"

    @property
    def table(self) -> TableMapping:
        return load_mapping(self.mapping_path).table("postings")

    def open(self):
        return (
            open_adapter("sqlite", self.source_path),
            open_adapter("duckdb", self.target_path),
        )


@pytest.fixture(scope="session")
def injected(tmp_path_factory) -> Dataset:
    root = tmp_path_factory.mktemp("injected")
    truth = generate(root, SynthConfig(accounts=3000, postings=20_000, seed=7, inject=True))
    return Dataset(root, truth)


@pytest.fixture(scope="session")
def clean(tmp_path_factory) -> Dataset:
    root = tmp_path_factory.mktemp("clean")
    truth = generate(root, SynthConfig(accounts=500, postings=6_000, seed=11, inject=False))
    return Dataset(root, truth)


@pytest.fixture()
def adapters(request):
    """Open source/target for a Dataset fixture named by indirect parametrisation."""
    ds: Dataset = request.getfixturevalue(request.param)
    src, tgt = ds.open()
    yield ds, src, tgt
    src.close()
    tgt.close()
