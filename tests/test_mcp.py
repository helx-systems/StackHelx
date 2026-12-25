import json
import os
import re
import subprocess
import sys
import textwrap
import time

import psutil
import pytest
from typer.testing import CliRunner

from stackhelx import cli, mcp, ports, runner, server


@pytest.fixture(autouse=True)
def reset_mcp_state(tmp_path_factory, monkeypatch):
    # Cada llamada queda registrada en disco: sin un hogar propio, la suite
    # escribe en el del usuario. La variable es para los que lanzan otro proceso.
    hogar = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(mcp.registry, "HOME", hogar)
    monkeypatch.setenv("STACKHELX_HOME", str(hogar))
    mcp._action_timestamps.clear()
    yield
    mcp._action_timestamps.clear()


def test_mcp_initialize():
    req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    res = mcp.handle_request(req)
    assert res["id"] == 1
    assert res["result"]["serverInfo"]["name"] == "stackhelx"
    assert "tools" in res["result"]["capabilities"]


def test_mcp_tools_list():
    req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    res = mcp.handle_request(req)
    tool_names = [t["name"] for t in res["result"]["tools"]]
    assert "stackhelx_status" in tool_names
    assert "stackhelx_doctor" in tool_names
    assert "stackhelx_ports" in tool_names
    assert "stackhelx_free_port" in tool_names
    assert "stackhelx_share" in tool_names
    assert "stackhelx_run" in tool_names
    assert "stackhelx_clean" in tool_names
    assert "stackhelx_history" in tool_names
    assert "stackhelx_init" in tool_names


def _pedir_liberar(port):
    return mcp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "stackhelx_free_port", "arguments": {"port": port}},
        }
    )


def test_mcp_free_port_cierra_al_dueno_del_puerto(free_ports):
    """Un proceso real, como el resto de la suite.

    El mock que habia aca nombraba el parametro `port` y devolvia True, y la
    firma de verdad es `kill(pid, create_time, ...)` y no devuelve nada. O sea
    que el test afirmaba un mensaje que el codigo real no podia producir, y
    tapaba que se le pasaba el numero de puerto en el lugar del pid: pedir
    liberar el 3000 mataba al proceso 3000.
    """
    (port,) = free_ports(1)
    code = (
        "import socket, time; s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
        f"s.bind(('127.0.0.1', {port})); s.listen(); time.sleep(60)"
    )
    proc = subprocess.Popen([sys.executable, "-c", code])
    try:
        limite = time.time() + 10
        while time.time() < limite and ports.is_free(port):
            time.sleep(0.1)
        dueno = ports.scan(port)
        assert dueno.pid is not None, "el proceso nunca tomo el puerto"

        res = _pedir_liberar(port)

        assert res["result"].get("isError") is not True, res["result"]
        assert "liberado" in res["result"]["content"][0]["text"]
        assert str(dueno.pid) in res["result"]["content"][0]["text"]

        limite = time.time() + 10
        while time.time() < limite and not ports.is_free(port):
            time.sleep(0.1)
        assert ports.is_free(port), "el puerto siguio ocupado"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_mcp_free_port_con_el_puerto_libre_no_mata_nada(free_ports, monkeypatch):
    """Nadie escucha: no hay a quien cerrar, y `kill` no se llama."""
    (port,) = free_ports(1)
    llamadas = []
    monkeypatch.setattr(mcp.ports, "kill", lambda *a, **k: llamadas.append((a, k)))

    res = _pedir_liberar(port)

    assert "ya esta libre" in res["result"]["content"][0]["text"]
    assert llamadas == []


def test_mcp_tool_call_share(tmp_path, monkeypatch):
    (tmp_path / "stack.yaml").write_text("services:\n  web:\n    command: echo web\n    port: 3000\n", encoding="utf-8")
    monkeypatch.setattr(
        mcp.tunnel,
        "start_tunnel",
        lambda port, provider=None: mcp.tunnel.Tunnel(
            provider="cloudflared",
            port=port,
            url="https://ai-tunnel.trycloudflare.com",
            proc=None,
        ),
    )
    req = {
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {
            "name": "stackhelx_share",
            "arguments": {"port": 3000, "path": str(tmp_path)},
        },
    }
    res = mcp.handle_request(req)
    assert res["result"].get("isError") is not True, res["result"]
    assert "https://ai-tunnel.trycloudflare.com" in res["result"]["content"][0]["text"]


def test_mcp_unknown_method():
    req = {"jsonrpc": "2.0", "id": 5, "method": "unsupported", "params": {}}
    res = mcp.handle_request(req)
    assert res["error"]["code"] == -32601


def test_mcp_tool_call_status(tmp_path):
    body = """
    name: mcp-test
    services:
      web:
        command: echo web
        port: 3000
    scripts:
      test: echo ok
    """
    (tmp_path / "stack.yaml").write_text(textwrap.dedent(body), encoding="utf-8")

    req = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "stackhelx_status",
            "arguments": {"path": str(tmp_path)},
        },
    }
    res = mcp.handle_request(req)
    assert res["id"] == 3
    assert res["result"].get("isError") is not True, res["result"]
    content = json.loads(res["result"]["content"][0]["text"])
    assert content["project_name"] == "mcp-test"
    assert content["services"][0]["name"] == "web"
    assert content["services"][0]["port"] == 3000
    assert "test" in content["scripts"]


def test_mcp_tool_call_run(tmp_path):
    flag = tmp_path / "mcp_flag.txt"
    body = f"""
    name: mcp-run-test
    services:
      web:
        command: echo web
    scripts:
      touch: python -c "import pathlib; pathlib.Path(r'{flag}').write_text('mcp_ok')"
    """
    (tmp_path / "stack.yaml").write_text(textwrap.dedent(body), encoding="utf-8")

    req = {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {
            "name": "stackhelx_run",
            "arguments": {"script": "touch", "path": str(tmp_path)},
        },
    }
    res = mcp.handle_request(req)
    assert res["result"].get("isError") is not True, res["result"]
    assert "finalizado con código de salida 0" in res["result"]["content"][0]["text"]
    assert flag.exists()
    assert flag.read_text() == "mcp_ok"



def test_un_script_ruidoso_no_ensucia_el_protocolo(tmp_path):
    """Un `echo` adentro de un script se colaba entre dos respuestas JSON-RPC.

    Proceso real y no una llamada a `handle_request`: el problema vive en el
    descriptor 1, que el subproceso del script hereda, y eso no se ve desde el
    proceso del test.
    """
    (tmp_path / "stack.yaml").write_text(
        "services:\n  web:\n    command: echo web\n"
        "scripts:\n  ruidoso: echo RUIDO-EN-STDOUT\n",
        encoding="utf-8",
    )
    peticiones = (
        "\n".join(
            json.dumps(r)
            for r in (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "stackhelx_run",
                        "arguments": {"script": "ruidoso", "path": str(tmp_path)},
                    },
                },
            )
        )
        + "\n"
    )

    done = subprocess.run(
        [sys.executable, "-m", "stackhelx.cli", "mcp"],
        input=peticiones,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        cwd=tmp_path,
    )

    lineas = [line for line in done.stdout.splitlines() if line.strip()]
    # Cada linea de stdout tiene que ser una respuesta valida: el ruido viaja
    # adentro de la respuesta de `run`, no suelto entre dos.
    respuestas = [json.loads(linea) for linea in lineas]
    assert [r["id"] for r in respuestas] == [1, 2]
    assert "RUIDO-EN-STDOUT" in respuestas[1]["result"]["content"][0]["text"]


def _pedir_run(tmp_path, comando, **extra):
    """Pide `stackhelx_run` a un MCP de verdad, con otra peticion esperando atras."""
    (tmp_path / "tarea.py").write_text(textwrap.dedent(comando), encoding="utf-8")
    (tmp_path / "stack.yaml").write_text(
        "services:\n  web:\n    command: echo web\n"
        f"scripts:\n  tarea: '\"{sys.executable}\" tarea.py'\n",
        encoding="utf-8",
    )
    argumentos = {"script": "tarea", "path": str(tmp_path), **extra}
    peticiones = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "stackhelx_run", "arguments": argumentos}},
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
    ]
    done = subprocess.run(
        [sys.executable, "-m", "stackhelx.cli", "mcp"],
        input="".join(json.dumps(p) + "\n" for p in peticiones),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        cwd=tmp_path,
    )
    respuestas = {r["id"]: r for r in map(json.loads, done.stdout.splitlines())}
    assert set(respuestas) == {1, 2}, done.stderr
    return respuestas[1]["result"]


def test_mcp_run_le_muestra_al_agente_por_que_fallo(tmp_path):
    """Recibia solo "codigo de salida 3": sabia que fallo y no por que."""
    res = _pedir_run(
        tmp_path,
        """
        import sys
        print("por stdout")
        print("la causa real", file=sys.stderr)
        sys.exit(3)
        """,
    )
    texto = res["content"][0]["text"]
    assert "código de salida 3" in texto
    assert "por stdout" in texto
    assert "la causa real" in texto


def test_mcp_run_recorta_y_conserva_el_final(tmp_path):
    res = _pedir_run(
        tmp_path,
        """
        print("EL-PRINCIPIO")
        for n in range(5000):
            print("relleno", n)
        print("EL-FINAL")
        """,
    )
    texto = res["content"][0]["text"]
    assert "EL-FINAL" in texto, "el error de una corrida larga esta al final"
    assert "EL-PRINCIPIO" not in texto
    assert "recortada" in texto, "el agente tiene que saber que no lo ve todo"
    assert len(texto) < 9000


def test_un_script_no_se_come_las_peticiones_del_agente(tmp_path):
    """El script heredaba el stdin del protocolo, y leerlo se llevaba lo que seguia.

    La segunda peticion sale con el script ya corriendo. Mandadas juntas, Python
    las lee por adelantado, el pipe queda vacio y el test da verde con el bug.
    """
    (tmp_path / "tarea.py").write_text(
        "import pathlib, sys\n"
        "pathlib.Path('corriendo').touch()\n"
        "print('leido:', repr(sys.stdin.readline()))\n",
        encoding="utf-8",
    )
    (tmp_path / "stack.yaml").write_text(
        "services:\n  web:\n    command: echo web\n"
        f"scripts:\n  tarea: '\"{sys.executable}\" tarea.py'\n",
        encoding="utf-8",
    )
    agente = subprocess.Popen(
        [sys.executable, "-m", "stackhelx.cli", "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=tmp_path,
    )

    def mandar(peticion):
        agente.stdin.write(json.dumps({"jsonrpc": "2.0", **peticion}) + "\n")
        agente.stdin.flush()

    try:
        argumentos = {"script": "tarea", "path": str(tmp_path), "timeout": 10}
        mandar({"id": 1, "method": "tools/call",
                "params": {"name": "stackhelx_run", "arguments": argumentos}})
        limite = time.monotonic() + 20
        while not (tmp_path / "corriendo").exists():
            assert time.monotonic() < limite, "el script no arranco"
            time.sleep(0.05)
        mandar({"id": 2, "method": "initialize"})
        primera = json.loads(agente.stdout.readline())
        assert "leido: ''" in primera["result"]["content"][0]["text"]
        assert json.loads(agente.stdout.readline())["id"] == 2
    finally:
        runner._terminate_tree(agente)


def test_mcp_run_corta_el_arbol_entero_al_vencer_el_plazo(tmp_path):
    """El que hay que ver morir es el nieto: matar solo al shell lo dejaba vivo."""
    res = _pedir_run(
        tmp_path,
        """
        import os, pathlib, time
        pathlib.Path("pid.txt").write_text(str(os.getpid()))
        print("antes de colgarse", flush=True)
        time.sleep(20)
        """,
        timeout=4,
    )
    assert res.get("isError") is True
    assert "antes de colgarse" in res["content"][0]["text"]
    pid = int((tmp_path / "pid.txt").read_text())
    assert not psutil.pid_exists(pid), "el script sigue corriendo despues del plazo"


def _nombres_en_el_prompt(texto):
    return set(re.findall(r"stackhelx_[a-z_]*[a-z]", texto))


def test_los_prompts_solo_nombran_herramientas_que_existen():
    """El prompt mandaba al agente a `stackhelx_up`, que no existia."""
    listado = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    reales = {t["name"] for t in listado["result"]["tools"]}

    cli_prompt = CliRunner().invoke(cli.app, ["mcp", "--prompt"]).output
    js = (server.WEB / "app.js").read_text(encoding="utf-8")
    web_prompt = js[js.index("function getMcpAgentPrompt") : js.index("function updateMcpSnippet")]

    for origen in (cli_prompt, web_prompt):
        nombrados = _nombres_en_el_prompt(origen)
        assert nombrados, "el recorte no encontro el prompt"
        assert nombrados <= reales, nombrados - reales


def _pedir_clean(argumentos):
    return mcp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {"name": "stackhelx_clean", "arguments": argumentos},
        }
    )


def test_mcp_clean_se_niega_a_borrar_volumenes(monkeypatch):
    """El CLI y la interfaz preguntan antes; el MCP no tiene donde preguntar.

    El resto del prune se regenera solo. Un volumen tiene la base de datos del
    proyecto adentro y no vuelve, asi que un agente no lo borra: lo hace el
    usuario, con el comando que pregunta.
    """
    llamadas = []
    monkeypatch.setattr(mcp.docker, "prune", lambda targets: llamadas.append(list(targets)) or (True, "ok"))

    res = _pedir_clean({"volumes": True})

    assert res["result"]["isError"] is True
    assert "no se hace desde un agente" in res["result"]["content"][0]["text"]
    assert llamadas == [], "llego a llamar al prune con volumes"


def test_mcp_clean_sin_volumenes_limpia(monkeypatch):
    llamadas = []
    monkeypatch.setattr(mcp.docker, "prune", lambda targets: llamadas.append(list(targets)) or (True, "ok"))

    res = _pedir_clean({})

    assert res["result"].get("isError") is not True
    assert llamadas == [list(mcp.docker.DEFAULT_TARGETS)]


def test_mcp_clean_no_le_ofrece_volumes_al_agente():
    """El esquema es lo que el agente lee para decidir que puede pedir."""
    tools = mcp.handle_request(
        {"jsonrpc": "2.0", "id": 21, "method": "tools/list", "params": {}}
    )["result"]["tools"]
    clean = next(t for t in tools if t["name"] == "stackhelx_clean")
    assert "volumes" not in clean["inputSchema"].get("properties", {})


def test_mcp_no_contesta_ninguna_notificacion():
    """JSON-RPC 2.0: una notificacion es una peticion sin `id`, y no se contesta.

    Se reconocia una sola por nombre (`notifications/initialized`), asi que las
    demas caian al final y se llevaban una respuesta de error con `id: null`,
    que es justo lo que el protocolo prohibe. Un cliente que espera silencio
    puede tratar esa respuesta huerfana como un error de sesion.
    """
    for method in (
        "notifications/initialized",
        "notifications/cancelled",
        "notifications/progress",
        "notifications/lo/que/venga",
    ):
        req = {"jsonrpc": "2.0", "method": method, "params": {}}
        assert mcp.handle_request(req) is None, method


def test_mcp_tool_call_doctor(tmp_path):
    """El agente ve que chequeo fallo y por que, no solo el nivel."""
    (tmp_path / ".env.example").write_text("FALTA_ESTA=x\n", encoding="utf-8")
    (tmp_path / ".env").write_text("OTRA=1\n", encoding="utf-8")
    (tmp_path / "stack.yaml").write_text("services:\n  web:\n    command: echo web\n    port: 3000\n", encoding="utf-8")
    req = {
        "jsonrpc": "2.0",
        "id": 30,
        "method": "tools/call",
        "params": {"name": "stackhelx_doctor", "arguments": {"path": str(tmp_path)}},
    }
    res = mcp.handle_request(req)
    assert res["result"].get("isError") is not True, res["result"]
    text = res["result"]["content"][0]["text"]
    assert [linea for linea in text.splitlines() if linea.startswith("[WARN]") and "FALTA_ESTA" in linea]


def test_mcp_tool_call_history(tmp_path, monkeypatch):
    """Prueba que stackhelx_history lee la telemetria."""
    monkeypatch.setattr(mcp.registry, "HOME", tmp_path)
    pid = mcp.registry.project_id(tmp_path)
    mcp.history.append(pid, {"event": "test", "duration_s": 1.5})

    req = {
        "jsonrpc": "2.0",
        "id": 31,
        "method": "tools/call",
        "params": {"name": "stackhelx_history", "arguments": {"path": str(tmp_path)}},
    }
    res = mcp.handle_request(req)
    assert res["result"].get("isError") is not True, res["result"]
    data = json.loads(res["result"]["content"][0]["text"])
    assert data["project_id"] == pid
    assert len(data["entries"]) >= 1
    assert data["entries"][0]["event"] == "test"


def test_mcp_tool_call_ports(free_ports):
    """Prueba que stackhelx_ports retorna lista de puertos formateada."""
    (port,) = free_ports(1)
    req = {
        "jsonrpc": "2.0",
        "id": 32,
        "method": "tools/call",
        "params": {"name": "stackhelx_ports", "arguments": {"ports": [port]}},
    }
    res = mcp.handle_request(req)
    assert res["result"].get("isError") is not True, res["result"]
    data = json.loads(res["result"]["content"][0]["text"])
    assert len(data) == 1
    assert data[0]["port"] == port
    assert data[0]["free"] is True


def test_mcp_share_rechaza_puerto_ajeno(tmp_path):
    (tmp_path / "stack.yaml").write_text("services:\n  web:\n    command: echo web\n    port: 3000\n", encoding="utf-8")
    req = {
        "jsonrpc": "2.0",
        "id": 33,
        "method": "tools/call",
        "params": {"name": "stackhelx_share", "arguments": {"port": 5432, "path": str(tmp_path)}},
    }
    res = mcp.handle_request(req)
    assert res["result"].get("isError") is True
    assert "no pertenece a los puertos declarados" in res["result"]["content"][0]["text"]


def test_mcp_action_budget_limit(monkeypatch):
    """Cuenta las llamadas de verdad, y las viejas dejan de contar."""
    monkeypatch.setattr(mcp, "_MAX_ACTIONS_PER_WINDOW", 2)
    monkeypatch.setattr(mcp, "_action_timestamps", mcp.collections.deque())

    def pedir():
        res = mcp.handle_request({
            "jsonrpc": "2.0", "id": 34, "method": "tools/call",
            "params": {"name": "stackhelx_ports", "arguments": {"ports": [8080]}},
        })
        return "Límite de acciones MCP excedido" in res["result"]["content"][0]["text"]

    assert [pedir(), pedir(), pedir()] == [False, False, True]
    vencidas = [t - mcp._ACTION_BUDGET_WINDOW - 1 for t in mcp._action_timestamps]
    mcp._action_timestamps.clear()
    mcp._action_timestamps.extend(vencidas)
    assert pedir() is False


def test_mcp_telemetry_records_success(tmp_path):
    (tmp_path / "stack.yaml").write_text("services:\n  api:\n    command: echo api\n", encoding="utf-8")
    req = {
        "jsonrpc": "2.0",
        "id": 101,
        "method": "tools/call",
        "params": {"name": "stackhelx_status", "arguments": {"path": str(tmp_path)}},
    }
    res = mcp.handle_request(req)
    assert res["result"].get("isError") is not True

    data = mcp.get_telemetry()
    assert data["total_calls"] == 1
    assert data["by_tool"].get("stackhelx_status") == 1
    assert len(data["recent_events"]) == 1
    event = data["recent_events"][0]
    assert event["tool"] == "stackhelx_status"
    assert event["status"] == "ok"
    assert event["duration_ms"] >= 0
    assert "timestamp" in event


def test_mcp_telemetry_records_error_and_rate_limit():
    # 1. Error de herramienta desconocida
    req_err = {
        "jsonrpc": "2.0",
        "id": 102,
        "method": "tools/call",
        "params": {"name": "non_existent_tool", "arguments": {}},
    }
    res_err = mcp.handle_request(req_err)
    assert res_err["result"].get("isError") is True

    data = mcp.get_telemetry()
    assert data["total_calls"] == 1
    assert data["recent_events"][0]["status"] == "error"

    # 2. Rate limit
    with mcp._action_lock:
        mcp._action_timestamps.extend([time.monotonic()] * mcp._MAX_ACTIONS_PER_WINDOW)

    req_limit = {
        "jsonrpc": "2.0",
        "id": 103,
        "method": "tools/call",
        "params": {"name": "stackhelx_ports", "arguments": {"ports": [80]}},
    }
    res_limit = mcp.handle_request(req_limit)
    assert res_limit["result"].get("isError") is True

    data_limit = mcp.get_telemetry()
    assert data_limit["total_calls"] == 2
    assert data_limit["recent_events"][0]["status"] == "rate_limited"

    with mcp._action_lock:
        mcp._action_timestamps.clear()





def test_history_encuentra_el_proyecto_desde_una_subcarpeta_y_con_ruta_relativa(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp.registry, "HOME", tmp_path / "home")
    raiz = tmp_path / "app"
    (raiz / "src").mkdir(parents=True)
    (raiz / "stack.yaml").write_text("services:\n  web:\n    command: echo x\n", encoding="utf-8")
    mcp.history.append(mcp.registry.project_id(raiz.resolve()), {"result": "running"})
    monkeypatch.chdir(raiz)
    for ruta in (str(raiz), str(raiz / "src"), ".", "src"):
        assert len(json.loads(mcp._execute_tool("stackhelx_history", {"path": ruta}))["entries"]) == 1, ruta


def test_free_port_no_mata_al_serve_que_lleva_los_stacks(tmp_path, free_ports):
    (port,) = free_ports(1)
    serve = subprocess.Popen(
        [sys.executable, "-m", "stackhelx", "serve", "--port", str(port), "--no-open"],
        env={**os.environ, "STACKHELX_HOME": str(tmp_path / "home")},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        limite = time.monotonic() + 20
        while not ports.accepts(port) and time.monotonic() < limite:
            time.sleep(0.05)
        with pytest.raises(ValueError, match="serve"):
            mcp._execute_tool("stackhelx_free_port", {"port": port})
        assert ports.accepts(port)
    finally:
        runner._terminate_tree(serve)


def test_mcp_share_rechaza_el_puerto_de_la_interfaz(tmp_path, monkeypatch):
    """Aunque el stack lo declare: publicarlo expone una API que ejecuta comandos."""
    abiertos = []
    monkeypatch.setattr(mcp.tunnel, "start_tunnel", lambda *a, **k: abiertos.append(a))
    puerto = mcp.doctor.UI_PORT
    (tmp_path / "stack.yaml").write_text(
        f"services:\n  web:\n    command: echo web\n    port: {puerto}\n", encoding="utf-8"
    )
    res = mcp.handle_request({
        "jsonrpc": "2.0", "id": 90, "method": "tools/call",
        "params": {"name": "stackhelx_share", "arguments": {"port": puerto, "path": str(tmp_path)}},
    })
    assert res["result"].get("isError") is True
    assert abiertos == []


def test_mcp_run_pasa_los_argumentos_al_script(tmp_path):
    (tmp_path / "eco.py").write_text("import sys; print('recibi', sys.argv[1:])", encoding="utf-8")
    (tmp_path / "stack.yaml").write_text(
        f"services:\n  web:\n    command: echo web\nscripts:\n  eco: '\"{sys.executable}\" eco.py'\n", encoding="utf-8"
    )
    res = mcp.handle_request({
        "jsonrpc": "2.0", "id": 91, "method": "tools/call",
        "params": {"name": "stackhelx_run", "arguments": {"script": "eco", "args": ["uno", "dos tres"], "path": str(tmp_path)}},
    })
    assert "recibi ['uno', 'dos tres']" in res["result"]["content"][0]["text"]


def test_lo_que_se_imprime_no_llega_al_protocolo():
    """Un subproceso hereda el descriptor 1, no `sys.stdout`: se prueba ahi."""
    codigo = (
        "import os; from stackhelx import mcp; p = mcp._reservar_stdout(); "
        "os.system('echo RUIDO'); print('PROTOCOLO', file=p, flush=True)"
    )
    done = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True, timeout=30)
    assert done.stdout.split() == ["PROTOCOLO"]
    assert "RUIDO" in done.stderr
