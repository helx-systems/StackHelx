"""Servidor MCP (Model Context Protocol) sobre stdio para agentes de IA."""

from __future__ import annotations

import collections
import datetime
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import (
    __version__,
    client,
    config,
    detect,
    docker,
    doctor,
    history,
    ports,
    registry,
    scripts,
    tunnel,
)

# Los tuneles que abrio esta sesion de MCP. `serve_stdio` los cierra al salir:
# un tunel es lo unico que este servidor deja fuera de su propio proceso, y del
# otro lado no hay nadie mirando la pantalla.
_tuneles: list[tunnel.Tunnel] = []


# Donde escucha el `stackhelx serve` que es dueño de los procesos. El MCP no
# arranca nada por su cuenta: asi lo que levanta un agente se ve y se apaga desde
# la interfaz, y no muere con la sesion del agente.
_server_port = doctor.UI_PORT

# Cuanto espera `up` y `down` antes de contestar que sigue en marcha. Debajo de
# los 60s con los que varios clientes MCP dan por muerta una llamada.
ESPERA = 50.0


def cerrar_tuneles() -> None:
    """Cierra lo que quedo abierto. Un fallo no puede tapar a los demas."""
    while _tuneles:
        try:
            _tuneles.pop().stop()
        except Exception:
            pass


def handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params", {})

    # JSON-RPC 2.0: una notificacion es una peticion SIN `id`, y a una
    # notificacion no se contesta nunca. Reconocer solo
    # `notifications/initialized` por nombre dejaba que `notifications/cancelled`
    # y `notifications/progress` cayeran al final y se llevaran una respuesta de
    # error con `id: null`, que es justo lo que el protocolo prohibe.
    if "id" not in req:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "stackhelx", "version": __version__},
            },
        }

    if method == "notifications/initialized":
        return None

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "stackhelx_status",
                        "description": (
                            "Configuración del stack y, en `live`, el estado real de cada servicio."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Ruta opcional al proyecto"}
                            },
                        },
                    },
                    {
                        "name": "stackhelx_up",
                        "description": (
                            "Arranca el stack del proyecto en orden y espera a que esté listo. Si falla, "
                            "devuelve la causa y las últimas líneas del log. Si responde \"starting\", "
                            "sigue en marcha: consulta stackhelx_status."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Ruta opcional al proyecto"},
                                "profile": {"type": "string", "description": "Perfil opcional de stack.yaml"},
                            },
                        },
                    },
                    {
                        "name": "stackhelx_down",
                        "description": "Apaga el stack del proyecto y responde cuando terminó de apagarse.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Ruta opcional al proyecto"}
                            },
                        },
                    },
                    {
                        "name": "stackhelx_logs",
                        "description": "Devuelve las últimas líneas de log del stack arrancado con StackHelx.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Ruta opcional al proyecto"},
                                "service": {"type": "string", "description": "Solo las de este servicio"},
                                "lines": {"type": "integer", "description": "Cantidad de líneas (default: 50, máximo: 500)"},
                            },
                        },
                    },
                    {
                        "name": "stackhelx_doctor",
                        "description": "Ejecuta un diagnóstico completo del entorno de desarrollo.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Ruta opcional al proyecto"}
                            },
                        },
                    },
                    {
                        "name": "stackhelx_ports",
                        "description": "Escanea el estado de los puertos especificados o del stack actual.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "ports": {
                                    "type": "array",
                                    "items": {"type": "integer"},
                                    "description": "Lista de puertos a inspeccionar",
                                }
                            },
                        },
                    },
                    {
                        "name": "stackhelx_free_port",
                        "description": "Cierra el proceso que ocupa un puerto específico.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "port": {"type": "integer", "description": "Número de puerto a liberar"}
                            },
                            "required": ["port"],
                        },
                    },
                    {
                        "name": "stackhelx_share",
                        "description": "Inicia un túnel público seguro hacia un puerto local.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "port": {"type": "integer", "description": "Número de puerto a compartir"},
                                "provider": {
                                    "type": "string",
                                    "description": "Proveedor opcional: cloudflared, ngrok, lt, tailscale",
                                },
                            },
                            "required": ["port"],
                        },
                    },
                    {
                        "name": "stackhelx_run",
                        "description": (
                            "Ejecuta un script o pipeline de tareas definido en el stack.yaml del proyecto "
                            "y devuelve su código de salida y el final de su salida."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "script": {"type": "string", "description": "Nombre del script a ejecutar"},
                                "args": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Argumentos extra opcionales",
                                },
                                "timeout": {
                                    "type": "number",
                                    "description": "Segundos antes de detenerlo (default: 600)",
                                },
                            },
                            "required": ["script"],
                        },
                    },
                    {
                        "name": "stackhelx_clean",
                        "description": (
                            "Limpia recursos huérfanos de Docker: contenedores parados, redes, "
                            "imágenes sin tag y caché de build. No borra volúmenes: eso tiene "
                            "datos adentro y lo hace el usuario con `stackhelx clean --volumes`."
                        ),
                        # Sin `volumes`: lo que no se puede deshacer no se le ofrece a un
                        # agente. El chequeo de verdad esta en _execute_tool, porque el
                        # esquema es una sugerencia y el campo puede llegar igual.
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                    {
                        "name": "stackhelx_history",
                        "description": "Obtiene el historial de arranques y telemetría de un proyecto.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Ruta opcional al proyecto"},
                                "limit": {"type": "integer", "description": "Cantidad máxima de entradas (default: 5)"},
                            },
                        },
                    },
                    {
                        "name": "stackhelx_init",
                        "description": "Genera o congela la configuración de stack.yaml detectada para el proyecto.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Ruta opcional al proyecto"},
                            },
                        },
                    },
                ]
            },
        }

    if method == "tools/call":
        tool_name = params.get("name") or ""
        arguments = params.get("arguments", {})
        t0 = time.perf_counter()

        try:
            res_content = _execute_tool(tool_name, arguments)
            dur_ms = round((time.perf_counter() - t0) * 1000, 2)
            record_tool_call(tool_name, dur_ms, "ok", f"ok ({len(res_content)} bytes)")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": res_content}]},
            }
        except Exception as exc:
            dur_ms = round((time.perf_counter() - t0) * 1000, 2)
            msg = str(exc)
            status = "rate_limited" if "Límite de acciones MCP excedido" in msg else "error"
            record_tool_call(tool_name, dur_ms, status, msg)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error ejecutando {tool_name}: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


_ACTION_BUDGET_WINDOW = 60.0
_MAX_ACTIONS_PER_WINDOW = 30
_action_timestamps: collections.deque[float] = collections.deque()
_action_lock = threading.Lock()

# El registro de llamadas va a disco, con la rotacion de `history`. En memoria
# solo lo veia este proceso, y quien lo muestra es otro: `serve`.
_REGISTRO = "mcp"
_MAX_TELEMETRY_EVENTS = 100


def record_tool_call(tool: str, duration_ms: float, status: str, summary: str = "") -> None:
    """Registra una llamada. Nunca los argumentos ni la salida: queda en disco."""
    history.append(
        _REGISTRO,
        {
            "tool": tool,
            "duration_ms": duration_ms,
            "status": status,
            # Solo la primera linea: despues viene la salida del script o el log.
            "summary": summary.partition("\n")[0][:200],
            "process": os.getpid(),
        },
    )


def get_telemetry() -> dict[str, Any]:
    """Las llamadas registradas por cualquier `stackhelx mcp` de este usuario."""
    eventos = history.tail(_REGISTRO, history.MAX_ENTRIES)
    desde = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=_ACTION_BUDGET_WINDOW)
    # La cuota es por proceso, asi que sumar dos agentes daria 40/30.
    recientes = collections.Counter(
        e.get("process")
        for e in eventos
        if e["status"] != "rate_limited" and datetime.datetime.fromisoformat(e["timestamp"]) > desde
    )
    return {
        "total_calls": len(eventos),
        "active_rate_per_min": max(recientes.values(), default=0),
        "rate_limit_max": _MAX_ACTIONS_PER_WINDOW,
        "by_tool": dict(collections.Counter(e["tool"] for e in eventos)),
        "recent_events": eventos[::-1][:_MAX_TELEMETRY_EVENTS],
    }


def _check_action_budget() -> None:
    now = time.monotonic()
    with _action_lock:
        while _action_timestamps and _action_timestamps[0] < now - _ACTION_BUDGET_WINDOW:
            _action_timestamps.popleft()
        if len(_action_timestamps) >= _MAX_ACTIONS_PER_WINDOW:
            raise RuntimeError(
                f"Límite de acciones MCP excedido ({_MAX_ACTIONS_PER_WINDOW} llamadas/min). Espera unos momentos."
            )
        _action_timestamps.append(now)


def _api(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return client.request(method, path, body, port=_server_port)


def _vista(pid: str) -> dict[str, Any]:
    try:
        return _api("GET", f"/api/projects/{pid}")
    except client.ServerError as exc:
        if exc.status == 404:
            raise client.ServerError(
                "Este proyecto no está registrado en StackHelx. `stackhelx_up` lo registra al arrancarlo.",
                404,
            ) from exc
        raise


def _esperar(pid: str, listo: Callable[[str], bool]) -> dict[str, Any]:
    """Sondea hasta que `listo` acepte el estado o venza ESPERA. Quien llama mira cuál fue."""
    limite = time.monotonic() + ESPERA
    while True:
        vista = _vista(pid)
        if listo(vista["state"]) or time.monotonic() >= limite:
            return vista
        time.sleep(0.5)


def _resumen(vista: dict[str, Any]) -> dict[str, Any]:
    """De la vista de la interfaz, lo que un agente usa para decidir."""
    return {
        "state": vista["state"],
        "error": vista["error"],
        "profile": vista["profile"],
        "services": [
            {
                "name": s["name"],
                "state": s["state"],
                "port": s["port"],
                "url": (s["url"] or f"http://localhost:{s['port']}") if s["openable"] else None,
                "occupant": s["occupant"],
            }
            for s in vista["services"]
        ],
        "external_ports": vista["external_ports"],
    }


def _logs(pid: str, service: str | None = None, lines: int = 50) -> str:
    textos = [item["text"] for item in _api("GET", f"/api/projects/{pid}/logs")["lines"]]
    if service:
        textos = [t for t in textos if t.partition("|")[0].strip() == service]
    return "\n".join(textos[-max(1, min(lines, 500)):])


def _up(stack: config.Stack, profile: str | None) -> str:
    # Registrar es idempotente, y la respuesta ya trae el estado.
    vista = _api("POST", "/api/projects", {"path": str(stack.root)})
    pid = vista["id"]
    if vista["state"] not in ("starting", "running", "external"):
        _api("POST", f"/api/projects/{pid}/up", {"profile": profile})
    vista = _esperar(pid, lambda estado: estado != "starting")
    if vista["state"] not in ("starting", "running", "external"):
        causa = vista["error"] or "el stack terminó apenas arrancó"
        raise RuntimeError(f"{causa}\n\nÚltimas líneas del log:\n{_logs(pid)}")
    return json.dumps(_resumen(vista), indent=2, ensure_ascii=False)


def _down(stack: config.Stack) -> str:
    pid = registry.project_id(stack.root.resolve())
    vista = _vista(pid)
    if vista["state"] == "external":
        puertos = [s["port"] for s in vista["services"] if s["external"]] + vista["external_ports"]
        raise RuntimeError(
            f"{stack.name} se inició fuera de StackHelx (puertos {puertos}) y no se apaga desde aquí. "
            "Ciérralo donde se inició o usa `stackhelx_free_port`."
        )
    corria = vista["state"] != "stopped" or any(s["state"] != "stopped" for s in vista["services"])
    if corria:
        if vista["state"] != "stopping":
            _api("POST", f"/api/projects/{pid}/down")
        # Solo "stopped" vale: cancelar un arranque pasa antes por "error", con
        # el apagado todavia en curso.
        vista = _esperar(pid, lambda estado: estado == "stopped")
        if vista["state"] != "stopped":
            raise RuntimeError(
                f"{stack.name} sigue apagándose después de {ESPERA:g}s. Consulta `stackhelx_status`."
            )
    texto = f"{stack.name} apagado." if corria else f"{stack.name} no estaba corriendo."
    for s in vista["services"]:
        # Que conteste, y no solo que el bind falle: en Linux y macOS el puerto
        # queda unos segundos en TIME_WAIT, y eso no es un proceso ajeno.
        if s["occupant"] and ports.accepts(s["port"]):
            texto += (
                f"\nEl puerto {s['port']} ({s['name']}) sigue ocupado por "
                f"{s['occupant']['name']} (pid {s['occupant']['pid']}), que no es de este stack."
            )
        elif s["state"] != "stopped":
            texto += f"\n{s['name']} sigue activo: {s['state']}."
    return texto


def _execute_tool(name: str, args: dict[str, Any]) -> str:
    _check_action_budget()
    cwd = Path(args.get("path") or Path.cwd())

    if name in ("stackhelx_status", "portmaster_status"):
        stack = detect.stack_for(cwd)
        registered_paths = registry.paths()
        data = {
            "project_name": stack.name,
            "project_root": str(stack.root),
            "services": [
                {
                    "name": s.name,
                    "command": s.command,
                    "port": s.port,
                    "ready": s.ready,
                    "needs": list(s.needs),
                }
                for s in stack.services.values()
            ],
            "scripts": list(stack.scripts.keys()),
            "registered_projects": [str(p) for p in registered_paths],
        }
        # La configuracion sale del disco y sirve sin servidor. El estado no, y
        # tiene que decir que falta en vez de parecer un stack apagado.
        try:
            data["live"] = _resumen(_vista(registry.project_id(stack.root.resolve())))
        except client.ServerError as exc:
            data["live"] = None
            data["live_note"] = str(exc)
        return json.dumps(data, indent=2)

    if name == "stackhelx_up":
        return _up(detect.stack_for(cwd), args.get("profile"))

    if name == "stackhelx_down":
        return _down(detect.stack_for(cwd))

    if name == "stackhelx_logs":
        stack = detect.stack_for(cwd)
        service = args.get("service")
        if service and service not in stack.services:
            raise ValueError(f"servicio desconocido: {service!r}. Definidos: {', '.join(stack.services)}")
        salida = _logs(registry.project_id(stack.root.resolve()), service, int(args.get("lines") or 50))
        return salida or "Sin líneas de log: el stack no se arrancó desde StackHelx."

    if name in ("stackhelx_doctor", "portmaster_doctor"):
        results = doctor.run(cwd)
        lines = [
            f"[{r.level.upper()}] {r.name}: {r.detail or 'ok'}"
            + (f" -> Solución: {r.fix}" if r.fix else "")
            for r in results
        ]
        return "\n".join(lines)

    if name in ("stackhelx_ports", "portmaster_ports"):
        port_list = args.get("ports")
        if not port_list:
            stack = detect.stack_for(cwd)
            port_list = stack.ports()
        statuses = [ports.scan(p) for p in port_list]
        data = [
            {
                "port": s.port,
                "free": s.free,
                "pid": s.pid,
                "process_name": s.name,
                "command": s.cmdline,
            }
            for s in statuses
        ]
        return json.dumps(data, indent=2)

    if name in ("stackhelx_free_port", "portmaster_free_port"):
        port = ports.check_port(int(args["port"]))
        status = ports.scan(port)
        if status.free:
            return f"El puerto {port} ya esta libre."
        if status.pid is None:
            return f"El puerto {port} esta ocupado por un proceso que no es visible con estos permisos."
        if tunnel.sirve_stackhelx(port):
            raise ValueError(
                f"el puerto {port} es de un `stackhelx serve`: cerrarlo deja sin dueño "
                "los stacks y los túneles que tiene abiertos."
            )
        # El pid y el create_time que vio el escaneo. Aca iba `kill(port)`, o sea
        # el numero de puerto en el lugar del pid: liberar el 3000 mataba al
        # proceso 3000, que no tiene nada que ver. El create_time es la
        # verificacion contra reciclado de PIDs y no es opcional en este proyecto.
        #
        # Sin valor de retorno que mirar: `kill` no devuelve nada y levanta si el
        # proceso esta protegido, ya no existe o faltan permisos. Esas excepciones
        # las convierte `tools/call` en isError, que es como el agente se entera.
        ports.kill(status.pid, status.create_time, port=port)
        return f"Proceso en puerto {port} (pid {status.pid}) liberado."

    if name in ("stackhelx_share", "portmaster_share"):
        port = ports.check_port(int(args["port"]))
        if port == doctor.UI_PORT:
            raise ValueError(f"No se permite compartir el puerto de gestión de StackHelx ({port}).")
        try:
            stack = detect.stack_for(cwd)
            allowed = set(stack.ports())
            if not allowed or port not in allowed:
                raise ValueError(
                    f"El puerto {port} no pertenece a los puertos declarados de {stack.name} ({sorted(allowed)}). "
                    "Por seguridad, solo se pueden compartir puertos válidos del proyecto."
                )
        except config.ConfigError as exc:
            raise ValueError(f"No se puede compartir el puerto sin un stack.yaml válido: {exc}")
        provider = args.get("provider")
        tun = tunnel.start_tunnel(port, provider=provider)
        _tuneles.append(tun)
        return f"Tunel activo via {tun.provider}: {tun.url}"

    if name in ("stackhelx_run", "portmaster_run"):
        script_name = args["script"]
        extra = args.get("args") or []
        stack = detect.stack_for(cwd)
        plazo = float(args.get("timeout") or 600)
        code, salida = scripts.run_captured(stack, script_name, extra_args=extra, timeout=plazo)
        if code is None:
            raise RuntimeError(f"'{script_name}' no terminó en {plazo:g}s y se detuvo.\n{salida}")
        return f"Script '{script_name}' finalizado con código de salida {code}.\n{salida}"

    if name in ("stackhelx_clean", "portmaster_clean"):
        # Los volumenes no, y no por el esquema sino aca: un agente puede mandar
        # el campo igual. El resto del prune (cache y capas sin tag) se regenera
        # solo; un volumen tiene la base de datos del proyecto adentro y no
        # vuelve. El CLI y la interfaz preguntan antes; el MCP no tiene donde
        # preguntar, asi que lo que no se puede deshacer no se ofrece.
        if bool(args.get("volumes", False)):
            raise ValueError(
                "borrar volumenes de Docker no se hace desde un agente: tienen datos "
                "adentro y no se puede deshacer. Corre `stackhelx clean --volumes` "
                "vos mismo, que pregunta antes."
            )
        ok, msg = docker.prune(docker.DEFAULT_TARGETS)
        return f"Docker prune: {'éxito' if ok else 'fallo'} - {msg}"

    if name in ("stackhelx_history", "portmaster_history"):
        # El mismo id que guarda `serve`: la raiz del stack, resuelta. Con el
        # stack.yaml roto el historial sirve igual, y ahi queda la carpeta.
        try:
            raiz = detect.stack_for(cwd).root
        except config.ConfigError:
            raiz = cwd
        pid = registry.project_id(raiz.resolve())
        limit = int(args.get("limit", 5))
        entries = history.read(pid, limit=limit)
        return json.dumps({"project_id": pid, "entries": entries}, indent=2)

    if name in ("stackhelx_init", "portmaster_init"):
        target = detect.freeze(cwd)
        return f"Stack congelado exitosamente en: {target}"

    raise ValueError(f"Herramienta desconocida: {name}")


def _reservar_stdout():
    """Deja el descriptor 1 solo para el protocolo y manda lo demas a stderr.

    Sobre stdio el JSON-RPC comparte el descriptor 1 con todo lo que imprima el
    proceso. `stackhelx_run` (o `portmaster_run`) lanza los comandos del usuario heredando ese
    descriptor, asi que un `echo` adentro de un script se metia entre dos
    respuestas y el cliente perdia la sesion.

    Se duplica el descriptor antes de reapuntarlo: el protocolo escribe por la
    copia, y lo que siga escribiendo en 1 termina en stderr, que los clientes MCP
    leen como log. Tiene que ser a nivel de descriptor y no cambiando
    `sys.stdout`: un subproceso hereda el descriptor y no el objeto de Python.
    """
    try:
        copia = os.dup(sys.stdout.fileno())
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    except (OSError, ValueError, io.UnsupportedOperation):
        # Sin descriptores de verdad (un arnes que captura la salida): queda el
        # stdout de Python, que al menos ordena lo que imprima este proceso.
        return sys.stdout
    return os.fdopen(copia, "w", encoding="utf-8", buffering=1)


def serve_stdio(server_port: int = doctor.UI_PORT) -> None:
    """Bucle principal de servidor MCP sobre stdio.

    Al terminar cierra los tuneles que abrio, por el mismo motivo que
    `server._ciclo_de_vida`: sin esto el agente cerraba la sesion y el cliente
    de tuneles seguia vivo, con el puerto expuesto a internet, sin nada en
    pantalla que lo dijera. Aca es peor que en la interfaz, porque del otro lado
    no hay nadie mirando.
    """
    global _server_port
    _server_port = server_port
    protocolo = _reservar_stdout()
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue

            resp = handle_request(req)
            if resp is not None:
                protocolo.write(json.dumps(resp) + "\n")
                protocolo.flush()
    finally:
        cerrar_tuneles()
