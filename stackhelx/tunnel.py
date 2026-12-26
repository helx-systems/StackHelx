"""Exposicion de servicios locales via tuneles seguros (Cloudflare, ngrok, localtunnel, tailscale)."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import psutil

from . import ports, registry, runner

log = logging.getLogger("stackhelx.tunnel")

PROVIDERS = ("cloudflared", "ngrok", "lt", "tailscale")
TAILSCALE_URL = re.compile(r"https://[a-zA-Z0-9.-]+\.ts\.net(?:/\S*)?")

CLOUDFLARE_REGEX = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
NGROK_REGEX = re.compile(r"https://[a-zA-Z0-9-]+\.ngrok(?:-free)?\.app")
LOCALTUNNEL_REGEX = re.compile(r"https://[a-zA-Z0-9-]+\.loca\.lt")


class TunnelError(Exception):
    """Falla al iniciar o detectar un proveedor de tuneles."""


@dataclass
class Tunnel:
    provider: str
    port: int
    url: str
    proc: subprocess.Popen
    registro: Registro | None = None

    def stop(self) -> None:
        """Cierra el cliente de tuneles, y no solo el shell que lo lanzo.

        Con `shell=True` el hijo directo es el shell y el cliente es nieto:
        `self.proc.terminate()` mataba el `cmd` y dejaba el cloudflared vivo,
        con la URL publica funcionando. Todo lo que se hizo contra las fugas de
        tuneles (el cierre al apagar, el boton, el camino del timeout) cerraba
        el shell y no el tunel.

        `runner._terminate_tree` ya existia con este mismo problema resuelto y
        documentado, y ademas espera acotado: sin timeout, un cliente que ignora
        la señal colgaba el apagado del servidor para siempre.
        """
        if self.proc.poll() is None:
            runner._terminate_tree(self.proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=3)
        if self.registro:
            self.registro.cerrar()  # por si el shell murio antes que el cliente


@dataclass(frozen=True)
class Registro:
    """Un tunel anotado en disco, para que lo vea y lo cierre cualquier proceso.

    `serve`, `stackhelx share` y cada MCP abren los suyos. Con la lista en la
    memoria de cada uno, la interfaz no mostraba los ajenos, y cerrar a la
    fuerza al dueño dejaba el puerto en internet sin nadie que lo supiera.
    """

    # Pid y hora de creacion del shell y de todo lo que lanzo. Con el shell solo,
    # si moria antes que el cliente, el puerto seguia publicado y sin anotar.
    procs: list[tuple[int, float]]
    port: int
    url: str
    provider: str
    owner_pid: int
    owner_create_time: float

    def sin_otro_duenio(self) -> bool:
        """Si nadie mas lo va a cerrar: es de este proceso, o el suyo ya murio."""
        return (
            self.owner_pid == os.getpid()
            or runner.survivor(self.owner_pid, self.owner_create_time) is None
        )

    def cerrar(self) -> bool:
        """True si no quedo nada vivo. Si queda, sigue anotado."""
        # La lista completa antes de mirar: uno que falla no salva a los demas.
        cerrado = all([runner.terminate_survivor(*p) for p in self.procs])
        if cerrado:
            _borrar(self.archivo())
        return cerrado

    def vivo(self) -> bool:
        return any(runner.survivor(*p) for p in self.procs)

    def archivo(self) -> Path:
        # Uno por tunel y no una lista: varios procesos escriben sin pisarse. Con
        # la hora, para que borrar uno viejo no se lleve al que reuso su pid.
        pid, creado = self.procs[0]
        return registry.HOME / "tunnels" / f"{pid}-{creado}.json"


def _borrar(archivo: Path) -> None:
    # En Windows falla si otro proceso lo esta leyendo. No importa: el tunel ya
    # esta muerto y `abiertos` lo descarta en la proxima lectura.
    with contextlib.suppress(OSError):
        archivo.unlink()


def anotar(tun: Tunnel) -> Registro:
    shell = psutil.Process(tun.proc.pid)
    registro = Registro(
        procs=[(p.pid, p.create_time()) for p in [shell, *shell.children(recursive=True)]],
        port=tun.port,
        url=tun.url,
        provider=tun.provider,
        owner_pid=os.getpid(),
        owner_create_time=psutil.Process().create_time(),
    )
    archivo = registro.archivo()
    archivo.parent.mkdir(parents=True, exist_ok=True)
    tmp = archivo.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(registro)), encoding="utf-8")
    registry.replace_file(tmp, archivo)
    return registro


def _leer(archivo: Path) -> Registro:
    datos = json.loads(archivo.read_text(encoding="utf-8"))
    return Registro(
        procs=[(int(pid), float(creado)) for pid, creado in datos["procs"]],
        port=int(datos["port"]),
        url=str(datos["url"]),
        provider=str(datos["provider"]),
        owner_pid=int(datos["owner_pid"]),
        owner_create_time=float(datos["owner_create_time"]),
    )


def abiertos() -> list[Registro]:
    """Los tuneles vivos de cualquier proceso. Olvida los que ya se cerraron."""
    vivos = []
    for archivo in (registry.HOME / "tunnels").glob("*.json"):
        try:
            registro = _leer(archivo)
        except FileNotFoundError:
            continue  # lo cerro otro proceso entre el listado y la lectura
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log.warning("registro de tunel ignorado: %s: %s", archivo, exc)
            continue
        if not registro.vivo():
            log.info("el tunel del puerto %d se cerro solo", registro.port)
            _borrar(archivo)
            continue
        vivos.append(registro)
    return sorted(vivos, key=lambda r: r.port)


def detect_providers() -> list[str]:
    """Retorna los clientes de tuneles instalados en el sistema."""
    return [p for p in PROVIDERS if shutil.which(p) is not None]


def sirve_stackhelx(port: int) -> bool:
    """Si detras del puerto hay un `stackhelx serve` (o legacy `portmaster serve`).

    ponytail: es la linea de comando del dueno del puerto, o sea una heuristica.
    Lo exacto seria que `serve` dejara su puerto en un archivo, y eso es estado
    nuevo que sobrevive a un cierre feo. El costo de equivocarse es chico en las
    dos direcciones: un falso positivo pide otro puerto, un falso negativo deja
    el comportamiento que ya habia. El servidor ademas tiene su propia guarda,
    que sale del socket que bindeo y no de una cadena de texto.
    """
    try:
        estado = ports.scan(port)
    except (ValueError, OSError):
        return False
    if estado.pid == os.getpid():
        return True
    linea = (estado.cmdline or "").lower()
    return ("stackhelx" in linea or "portmaster" in linea) and "serve" in linea



def start_tunnel(
    port: int,
    provider: str | None = None,
    timeout: float = 15.0,
) -> Tunnel:
    """Inicia un tunel efimero hacia el puerto especificado y extrae la URL publica."""
    # StackHelx no se publica a si mismo. Detras de ese puerto esta la API que
    # arranca stack.yaml, o sea ejecucion de comandos, y el token pasaria a ser
    # lo unico entre internet y la consola del usuario. Va aca y no en cada
    # comando porque este es el unico lugar por donde pasan todos los tuneles:
    # el boton de la interfaz, `stackhelx share` y lo que venga despues.
    if sirve_stackhelx(port):
        raise TunnelError(
            f"el puerto {port} es de un `stackhelx serve`. Publicarlo expone la "
            "API que ejecuta los comandos de tu stack.yaml, no tu proyecto."
        )

    available = detect_providers()
    if provider:
        if provider not in PROVIDERS:
            raise TunnelError(f"proveedor desconocido: {provider!r}. Soportados: {', '.join(PROVIDERS)}")
        if shutil.which(provider) is None:
            raise TunnelError(f"el binario '{provider}' no esta instalado o no se encuentra en el PATH")
        chosen = provider
    else:
        if not available:
            raise TunnelError(
                "no se encontro ningun cliente de tuneles en el PATH. "
                "Instala 'cloudflared' (recomendado), 'ngrok' o 'localtunnel'."
            )
        chosen = available[0]

    cmd, url_extractor = _provider_config(chosen, port)
    proc = subprocess.Popen(
        cmd,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        errors="replace",
    )

    found_url: list[str] = []
    ready_event = threading.Event()
    # Las ultimas lineas, para que un fallo diga lo que dijo el cliente en vez de
    # "no se pudo": el motivo real suele estar ahi (una cuenta sin autenticar, un
    # puerto ya tomado del lado del proveedor).
    ultimas: deque[str] = deque(maxlen=3)

    def _reader():
        assert proc.stdout is not None
        for line in proc.stdout:
            if line.strip():
                ultimas.append(line.strip())
            url = url_extractor(line)
            if url and not found_url:
                found_url.append(url)
                ready_event.set()

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()

    # Mirando tambien si el proceso se murio, y no solo el reloj. Un cliente que
    # falla al arrancar (`ngrok` sin autenticar) se va en menos de un segundo, y
    # esperarle el plazo entero dejaba a `stackhelx share` pareciendo colgado
    # antes de dar un error que ya se sabia.
    limite = time.monotonic() + timeout
    while not ready_event.wait(0.1):
        if proc.poll() is not None or time.monotonic() >= limite:
            break

    if not found_url:
        salida = proc.poll()
        # Por `stop` y no un `terminate` suelto: el proceso que no contesto en el
        # plazo puede estar por levantar igual, y si sobrevive al terminate queda
        # un tunel publico que nadie sabe que existe.
        Tunnel(provider=chosen, port=port, url="", proc=proc).stop()
        motivo = f": {ultimas[-1]}" if ultimas else ""
        if salida is not None:
            raise TunnelError(f"'{chosen}' termino con codigo {salida} sin publicar una URL{motivo}")
        raise TunnelError(
            f"no se pudo obtener la URL publica del tunel '{chosen}' en {timeout:.0f}s{motivo}"
        )

    tun = Tunnel(provider=chosen, port=port, url=found_url[0], proc=proc)
    try:
        tun.registro = anotar(tun)
    except (OSError, psutil.Error) as exc:
        tun.stop()
        raise TunnelError(f"no se pudo anotar el tunel, y se cerro: {exc}") from exc
    return tun


def _provider_config(
    provider: str, port: int
) -> tuple[str, Callable[[str], str | None]]:
    if provider == "cloudflared":
        cmd = f"cloudflared tunnel --url http://127.0.0.1:{port}"
        def extract(line: str) -> str | None:
            m = CLOUDFLARE_REGEX.search(line)
            return m.group(0) if m else None
        return cmd, extract

    if provider == "ngrok":
        cmd = f"ngrok http {port} --log stdout"
        def extract(line: str) -> str | None:
            m = NGROK_REGEX.search(line)
            return m.group(0) if m else None
        return cmd, extract

    if provider == "lt":
        cmd = f"lt --port {port}"
        def extract(line: str) -> str | None:
            m = LOCALTUNNEL_REGEX.search(line)
            return m.group(0) if m else None
        return cmd, extract

    if provider == "tailscale":
        cmd = f"tailscale funnel {port}"
        def extract(line: str) -> str | None:
            # Contra el host de tailscale y no contra "cualquier https": los
            # otros proveedores matchean su propio dominio, y aca un enlace a la
            # documentacion o a la pantalla de login en una linea del log se
            # reportaba como la URL del tunel.
            match = TAILSCALE_URL.search(line)
            return match.group(0) if match else None
        return cmd, extract

    raise TunnelError(f"configuracion no implementada para: {provider}")
