"""Precio directo de pump.fun: lee la cuenta de la curva de cada moneda en la blockchain de Solana.

Pedido por Juan el 2026-12-09: GeckoTerminal a veces llega tarde y no dice cuánto SOL real hay en la curva
(Lone tenía 236 compras de bots y 0 SOL real: no se podía vender). Una llamada a getMultipleAccounts trae la
curva y el mint de hasta 50 monedas.

Cuenta de la curva (programa 6EF8…, 206 bytes): discriminador (8), virtual_token_reserves, virtual_sol_reserves,
real_token_reserves, real_sol_reserves, token_total_supply (u64 cada uno), complete (bool), creator (32), …
El supply se toma del mint, no de la curva: hay monedas de 1.000 y de 2.000 millones de tokens.

RPC: si existe HELIUS_API_KEY (variable de entorno) o vivo/helius.json {"api_key": "..."} usa Helius; si no,
el nodo público. La clave vive solo en el PC: helius.json no se sube al repo.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import ssl
import struct
import urllib.request
from pathlib import Path

PROGRAMA = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
RPC_PUBLICO = "https://api.mainnet-beta.solana.com"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_P = 2 ** 255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58.index(ch)
    cuerpo = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + cuerpo


def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


def _en_curva(b: bytes) -> bool:
    """¿Es un punto válido de ed25519? Las direcciones de programa (PDA) deben estar fuera de la curva."""
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    return x2 == 0 or pow(x2, (_P - 1) // 2, _P) == 1


def pda(semillas: list[bytes], programa: str = PROGRAMA) -> str:
    prog = b58decode(programa)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(semillas) + bytes([bump]) + prog + b"ProgramDerivedAddress").digest()
        if not _en_curva(h):
            return b58encode(h)
    raise ValueError("sin PDA")


def curva_de(mint: str) -> str:
    return pda([b"bonding-curve", b58decode(mint)])


def rpc_url(carpeta: Path | None = None) -> str:
    k = os.environ.get("HELIUS_API_KEY")
    if not k and carpeta is not None:
        f = Path(carpeta) / "helius.json"
        try:
            k = json.loads(f.read_text(encoding="utf-8")).get("api_key")
        except (OSError, ValueError, AttributeError):
            k = None
    return f"https://mainnet.helius-rpc.com/?api-key={k}" if k else RPC_PUBLICO


def _contexto():
    try:
        import certifi  # el nodo de Solana falla en Windows sin el paquete de certificados de certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _post(url: str, cuerpo: dict, timeout: float = 15):
    req = urllib.request.Request(url, data=json.dumps(cuerpo).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "grafo-memes/1"})
    with urllib.request.urlopen(req, timeout=timeout, context=_contexto()) as r:
        return json.loads(r.read().decode("utf-8"))


def decodificar(curva_b64: str | None, mint_b64: str | None, sol_usd: float) -> dict | None:
    if not curva_b64:
        return None
    c = base64.b64decode(curva_b64)
    if len(c) < 49:
        return None
    vt, vs, rt, rs, sup_curva = struct.unpack_from("<5Q", c, 8)
    completa = bool(c[48])
    supply, dec = sup_curva, 6
    if mint_b64:
        m = base64.b64decode(mint_b64)
        if len(m) >= 45:
            supply, dec = struct.unpack_from("<Q", m, 36)[0], m[44]
    precio_sol = (vs / 1e9) / (vt / 10 ** dec) if vt else 0.0
    return {"sol_real": rs / 1e9, "completa": completa, "precio_sol": precio_sol,
            "mc": precio_sol * supply / 10 ** dec * sol_usd, "supply": supply / 10 ** dec}


class Curvas:
    """leer(mints, sol_usd) → {mint: {sol_real, completa, mc, ...}}. Si el RPC falla devuelve {}."""

    def __init__(self, carpeta: Path | None = None, post=None, url: str | None = None):
        self.url = url or rpc_url(carpeta)
        self.post = post or _post
        self.fallos = 0

    def leer(self, mints: list[str], sol_usd: float) -> dict[str, dict]:
        out: dict[str, dict] = {}
        mints = list(dict.fromkeys(m for m in mints if m))
        for i in range(0, len(mints), 50):
            lote = mints[i:i + 50]
            cuentas = [curva_de(m) for m in lote] + lote
            cuerpo = {"jsonrpc": "2.0", "id": 1, "method": "getMultipleAccounts",
                      "params": [cuentas, {"encoding": "base64"}]}
            vals = None
            for url in dict.fromkeys([self.url, RPC_PUBLICO]):  # si Helius se queda sin créditos: el nodo público
                try:
                    j = self.post(url, cuerpo)
                    vals = ((j or {}).get("result") or {}).get("value")
                except Exception:  # noqa: BLE001
                    vals = None
                if vals is not None:
                    break
                self.fallos += 1
            if not vals:
                continue
            if len(vals) != len(cuentas):
                continue
            for k, m in enumerate(lote):
                cv, mv = vals[k], vals[len(lote) + k]
                d = decodificar((cv or {}).get("data", [None])[0], (mv or {}).get("data", [None])[0], sol_usd)
                if d:
                    out[m] = d
        return out
