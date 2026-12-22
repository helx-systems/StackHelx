"""Cliente de la API local, para quien no es el navegador."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from . import doctor, registry

# Sin proxies: con HTTP_PROXY en el entorno, urllib le manda tambien el loopback
# al proxy, y con el pedido va el token.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ServerError(Exception):
    """El servidor no contesto, o contesto que no. `status` es None si no contesto."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def request(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    port: int = doctor.UI_PORT,
    timeout: float = 30.0,
) -> dict[str, Any]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        method=method,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {registry.token()}",
            "Content-Type": "application/json",
        },
    )
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 405:
            raise ServerError(
                "El `stackhelx serve` abierto es de una versión anterior: ciérralo y ábrelo de nuevo.",
                exc.code,
            ) from exc
        texto = exc.read().decode("utf-8", errors="replace")
        try:
            texto = str(json.loads(texto)["detail"])
        except (ValueError, KeyError, TypeError):
            pass
        raise ServerError(texto or str(exc), exc.code) from exc
    except (OSError, ValueError) as exc:
        # Abierto pero lento no es cerrado: mandar a abrirlo seria otra pista falsa.
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise ServerError(f"StackHelx no respondió en {timeout:g}s en 127.0.0.1:{port}.") from exc
        raise ServerError(
            f"StackHelx no contesta en 127.0.0.1:{port}. "
            f"Ábrelo en una terminal con `stackhelx serve` y vuelve a intentar. ({exc})"
        ) from exc
