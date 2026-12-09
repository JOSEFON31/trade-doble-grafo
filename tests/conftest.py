import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture(autouse=True)
def _sin_rpc(monkeypatch):
    """Las pruebas nunca llaman al nodo de Solana."""
    from doblegrafo import pump_curva

    def falla(*a, **k):
        raise OSError("sin red en pruebas")
    monkeypatch.setattr(pump_curva, "_post", falla)
