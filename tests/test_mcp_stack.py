"""El MCP manejando un stack de verdad: `serve` real, `mcp` real, puertos reales."""

import json
import os
import socket
import subprocess
import sys
import textwrap
import time

import pytest

from stackhelx import client, mcp, ports, registry, runner

TOKEN = "token-de-prueba-suficientemente-largo"


def esperar(condicion, segundos=20):
    limite = time.monotonic() + segundos
    while time.monotonic() < limite:
        if condicion():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(autouse=True)
def hogar(tmp_path, monkeypatch):
    """Registro propio, tambien para los tests sin `serve`: cada llamada deja su
    linea en disco, y sin esto la dejaban en el del usuario."""
    monkeypatch.setenv("STACKHELX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("STACKHELX_TOKEN", TOKEN)
    monkeypatch.setattr(registry, "HOME", tmp_path / "home")
    mcp._action_timestamps.clear()


@pytest.fixture
def serve(hogar, monkeypatch, free_ports):
    """Un `stackhelx serve` en su proceso. Devuelve su puerto."""
    (puerto,) = free_ports(1)
    monkeypatch.setattr(mcp, "_server_port", puerto)
    proc = subprocess.Popen(
        [sys.executable, "-m", "stackhelx", "serve", "--port", str(puerto), "--no-open"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert esperar(lambda: ports.accepts(puerto)), "serve no abrio"
        yield puerto
    finally:
        runner._terminate_tree(proc)


def _proyecto(tmp_path, puerto, codigo, nombre="demo"):
    raiz = tmp_path / nombre
    raiz.mkdir()
    (raiz / "srv.py").write_text(textwrap.dedent(codigo), encoding="utf-8")
    (raiz / "stack.yaml").write_text(
        f"services:\n  web:\n    command: '\"{sys.executable}\" -u srv.py {puerto}'\n    port: {puerto}\n",
        encoding="utf-8",
    )
    return raiz


# A mano y no con `http.server`, que resuelve DNS entre el bind y el listen: en
# macOS se cuelga mas de 20 segundos. Mismo motivo que en `test_runner.py`.
SANO = """
    import socket, sys
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", int(sys.argv[1])))
    s.listen()
    print("arriba el servidor", flush=True)
    while True:
        conn, _ = s.accept()
        try:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok")
        except OSError:
            pass
        conn.close()
"""
ROTO = """
    import sys
    print("falta la variable DATABASE_URL", flush=True)
    sys.exit(7)
"""


def _llamar(herramienta, **argumentos):
    res = mcp.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": herramienta, "arguments": argumentos}}
    )["result"]
    return res["content"][0]["text"], res.get("isError", False)


def test_un_agente_arranca_diagnostica_y_apaga(serve, tmp_path, free_ports):
    """El ciclo completo, hablando con un `stackhelx mcp` por su stdio."""
    sano, roto = free_ports(2)
    bueno = _proyecto(tmp_path, sano, SANO, "bueno")
    malo = _proyecto(tmp_path, roto, ROTO, "malo")
    agente = subprocess.Popen(
        [sys.executable, "-m", "stackhelx", "mcp", "--port", str(serve)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8",
    )

    def pedir(herramienta, **argumentos):
        agente.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": herramienta, "arguments": argumentos}}) + "\n")
        agente.stdin.flush()
        res = json.loads(agente.stdout.readline())["result"]
        return res["content"][0]["text"], res.get("isError", False)

    try:
        texto, fallo = pedir("stackhelx_up", path=str(bueno))
        assert not fallo, texto
        assert json.loads(texto)["state"] == "running"
        assert ports.accepts(sano)

        texto, fallo = pedir("stackhelx_logs", path=str(bueno))
        assert not fallo and "arriba el servidor" in texto

        vivo = json.loads(pedir("stackhelx_status", path=str(bueno))[0])["live"]
        assert vivo["services"][0]["state"] == "ready"
        assert vivo["services"][0]["url"] == f"http://localhost:{sano}"

        texto, fallo = pedir("stackhelx_up", path=str(malo))
        assert fallo
        assert "falta la variable DATABASE_URL" in texto, "sin la causa, el agente adivina"

        texto, fallo = pedir("stackhelx_down", path=str(bueno))
        assert not fallo, texto
        # Sin esperar: `down` contesta cuando termino, no cuando lo pidio.
        # Que nadie conteste. `is_free` ademas pide el bind, y en macOS el puerto
        # queda en TIME_WAIT aunque el proceso ya no este.
        assert not ports.accepts(sano)
    finally:
        agente.stdin.close()
        agente.wait(10)


def test_up_dos_veces_no_es_un_error(serve, tmp_path, free_ports):
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, SANO)
    assert not _llamar("stackhelx_up", path=str(raiz))[1]
    texto, fallo = _llamar("stackhelx_up", path=str(raiz))
    assert not fallo, texto
    assert json.loads(texto)["state"] == "running"


def test_up_que_no_llega_a_tiempo_no_se_da_por_fallido(serve, tmp_path, free_ports, monkeypatch):
    """Un build largo sigue en marcha: decir "fallo" haria que el agente lo relance."""
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, "import time; time.sleep(30)")
    monkeypatch.setattr(mcp, "ESPERA", 1.0)
    texto, fallo = _llamar("stackhelx_up", path=str(raiz))
    assert not fallo, texto
    assert json.loads(texto)["state"] == "starting"


def test_down_contesta_cuando_termino_y_no_cuando_lo_pidio(serve, tmp_path):
    """Un `docker compose stop` tarda segundos. Contestar antes hace que el `up`
    que sigue choque con lo que se esta yendo."""
    raiz = tmp_path / "lento"
    raiz.mkdir()
    (raiz / "parar.py").write_text(
        "import pathlib, time; time.sleep(3); pathlib.Path('parado').touch()", encoding="utf-8"
    )
    (raiz / "stack.yaml").write_text(
        "services:\n  db:\n    command: echo arriba\n    detached: true\n    ready: none\n"
        f"    stop: '\"{sys.executable}\" parar.py'\n",
        encoding="utf-8",
    )
    texto, fallo = _llamar("stackhelx_up", path=str(raiz))
    assert not fallo, texto
    texto, fallo = _llamar("stackhelx_down", path=str(raiz))
    assert not fallo, texto
    assert (raiz / "parado").exists(), "contesto con el apagado en curso"


def test_down_sin_nada_corriendo_lo_dice(serve, tmp_path, free_ports):
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, SANO)
    registry_view = client.request("POST", "/api/projects", {"path": str(raiz)}, port=serve)
    assert registry_view["state"] == "stopped"
    texto, fallo = _llamar("stackhelx_down", path=str(raiz))
    assert not fallo and "no estaba corriendo" in texto


def test_down_avisa_si_el_puerto_es_de_otro(serve, tmp_path, free_ports):
    """Con el puerto tomado por un proceso ajeno, "apagado" a secas es mentira."""
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, SANO)
    client.request("POST", "/api/projects", {"path": str(raiz)}, port=serve)
    ajeno = subprocess.Popen([sys.executable, str(raiz / "srv.py"), str(puerto)], cwd=tmp_path)
    try:
        assert esperar(lambda: ports.accepts(puerto))
        # El dueño del puerto, no `ajeno.pid`: en Windows el python de un venv es
        # un lanzador y el que escucha es su hijo.
        dueno = ports.scan(puerto).pid
        texto, _ = _llamar("stackhelx_down", path=str(raiz))
        assert str(puerto) in texto and str(dueno) in texto
        assert ajeno.poll() is None, "apagar el stack no puede matar lo que no arranco"
    finally:
        runner._terminate_tree(ajeno)


def test_down_no_acusa_a_nadie_por_un_puerto_en_time_wait(serve, tmp_path, free_ports):
    """El bind falla unos segundos despues de cerrar, sin ningun proceso atras."""
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, SANO)
    client.request("POST", "/api/projects", {"path": str(raiz)}, port=serve)
    with socket.socket() as servidor:
        servidor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        servidor.bind(("127.0.0.1", puerto))
        servidor.listen()
        with socket.create_connection(("127.0.0.1", puerto)) as cliente:
            conexion, _ = servidor.accept()
            conexion.close()  # el que cierra primero se queda con el TIME_WAIT
            cliente.recv(1)
    if os.name == "posix":
        assert not ports.is_free(puerto), "sin TIME_WAIT este test no prueba nada"
    texto, fallo = _llamar("stackhelx_down", path=str(raiz))
    assert not fallo and "ocupado" not in texto, texto


def test_logs_de_un_servicio_que_no_existe(serve, tmp_path, free_ports):
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, SANO)
    texto, fallo = _llamar("stackhelx_logs", path=str(raiz), service="wbe")
    assert fallo and "web" in texto


def test_sin_serve_dice_como_abrirlo(tmp_path, free_ports, monkeypatch):
    puerto, libre = free_ports(2)
    monkeypatch.setattr(mcp, "_server_port", libre)
    raiz = _proyecto(tmp_path, puerto, SANO)

    texto, fallo = _llamar("stackhelx_up", path=str(raiz))
    assert fallo and "stackhelx serve" in texto
    # `status` sirve igual: la config se lee del disco. Lo que no puede es
    # callarse que no sabe si algo corre.
    texto, fallo = _llamar("stackhelx_status", path=str(raiz))
    datos = json.loads(texto)
    assert not fallo and datos["live"] is None and "stackhelx serve" in datos["live_note"]


def test_el_panel_ve_las_llamadas_de_otro_proceso(serve, tmp_path, free_ports):
    """Contaba en memoria: el agente llamaba y el panel, en `serve`, marcaba 0."""
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, SANO)
    peticiones = [
        {"jsonrpc": "2.0", "id": n, "method": "tools/call",
         "params": {"name": nombre, "arguments": {"path": str(raiz)}}}
        for n, nombre in enumerate(("stackhelx_status", "stackhelx_status", "no_existe"))
    ]
    subprocess.run(
        [sys.executable, "-m", "stackhelx", "mcp", "--port", str(serve)],
        input="".join(json.dumps(p) + "\n" for p in peticiones),
        capture_output=True, text=True, timeout=60, check=True,
    )
    visto = client.request("GET", "/api/mcp/activity", port=serve)
    assert visto["total_calls"] == 3
    assert visto["by_tool"] == {"stackhelx_status": 2, "no_existe": 1}
    assert visto["active_rate_per_min"] == 3
    assert visto["recent_events"][0]["status"] == "error", "el ultimo va primero"


def test_el_registro_no_guarda_la_salida(serve, tmp_path, free_ports):
    """Un log puede traer credenciales, y el registro queda en disco."""
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, ROTO)
    texto, fallo = _llamar("stackhelx_up", path=str(raiz))
    assert fallo and "Últimas líneas del log" in texto
    guardado = json.dumps(mcp.get_telemetry(), ensure_ascii=False)
    assert "stackhelx_up" in guardado and "Últimas líneas del log" not in guardado


def test_un_serve_lento_no_se_confunde_con_uno_cerrado():
    with socket.socket() as mudo:  # acepta y nunca contesta
        mudo.bind(("127.0.0.1", 0))
        mudo.listen()
        with pytest.raises(client.ServerError) as fallo:
            client.request("GET", "/api/version", port=mudo.getsockname()[1], timeout=0.5)
    assert "no respondió" in str(fallo.value)
    assert "Ábrelo" not in str(fallo.value)


def test_el_token_no_sale_por_un_proxy_del_entorno(serve):
    """Con HTTP_PROXY puesto, urllib le mandaba el loopback, y el token, al proxy.

    En otro proceso: los proxies se leen al importar el modulo, y aca ya paso.
    """
    env = {k: v for k, v in os.environ.items() if k.lower() != "no_proxy"}
    env["HTTP_PROXY"] = env["http_proxy"] = "http://127.0.0.1:9"
    done = subprocess.run(
        [sys.executable, "-c",
         f"from stackhelx import client; print(client.request('GET', '/api/version', port={serve}))"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert "version" in done.stdout, done.stderr[-500:]


def test_down_no_apaga_lo_que_se_inicio_por_fuera(serve, tmp_path, free_ports):
    """Contestar "detenido" con el servidor arriba seria mentirle al agente."""
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, SANO)
    (raiz / "stack.yaml").write_text("services:\n  web:\n    command: echo web\n    ready: listen\n", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(raiz / "srv.py"), str(puerto)], cwd=raiz, stdout=subprocess.DEVNULL)
    try:
        limite = time.monotonic() + 15
        while not ports.accepts(puerto) and time.monotonic() < limite:
            time.sleep(0.05)
        client.request("POST", "/api/projects", {"path": str(raiz)}, port=serve)
        texto, fallo = _llamar("stackhelx_down", path=str(raiz))
        assert fallo and str(puerto) in texto and "fuera de StackHelx" in texto, texto
        assert ports.accepts(puerto)
    finally:
        proc.kill()
        proc.wait()
