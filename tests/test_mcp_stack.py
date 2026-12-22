"""El MCP manejando un stack de verdad: `serve` real, `mcp` real, puertos reales."""

import json
import os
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


@pytest.fixture
def serve(tmp_path, monkeypatch, free_ports):
    """Un `stackhelx serve` en su proceso, con registro propio. Devuelve su puerto."""
    (puerto,) = free_ports(1)
    hogar = tmp_path / "home"
    monkeypatch.setenv("STACKHELX_HOME", str(hogar))
    monkeypatch.setenv("STACKHELX_TOKEN", TOKEN)
    monkeypatch.setattr(registry, "HOME", hogar)
    monkeypatch.setattr(mcp, "_server_port", puerto)
    mcp.clear_telemetry()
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
        mcp.clear_telemetry()


def _proyecto(tmp_path, puerto, codigo, nombre="demo"):
    raiz = tmp_path / nombre
    raiz.mkdir()
    (raiz / "srv.py").write_text(textwrap.dedent(codigo), encoding="utf-8")
    (raiz / "stack.yaml").write_text(
        f"services:\n  web:\n    command: '\"{sys.executable}\" -u srv.py {puerto}'\n    port: {puerto}\n",
        encoding="utf-8",
    )
    return raiz


SANO = """
    import http.server, sys
    print("arriba el servidor", flush=True)
    http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), http.server.SimpleHTTPRequestHandler).serve_forever()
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
        assert ports.is_free(sano)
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


def test_logs_de_un_servicio_que_no_existe(serve, tmp_path, free_ports):
    (puerto,) = free_ports(1)
    raiz = _proyecto(tmp_path, puerto, SANO)
    texto, fallo = _llamar("stackhelx_logs", path=str(raiz), service="wbe")
    assert fallo and "web" in texto


def test_sin_serve_dice_como_abrirlo(tmp_path, free_ports, monkeypatch):
    puerto, libre = free_ports(2)
    monkeypatch.setenv("STACKHELX_TOKEN", TOKEN)
    monkeypatch.setattr(mcp, "_server_port", libre)
    raiz = _proyecto(tmp_path, puerto, SANO)

    texto, fallo = _llamar("stackhelx_up", path=str(raiz))
    assert fallo and "stackhelx serve" in texto
    # `status` sirve igual: la config se lee del disco. Lo que no puede es
    # callarse que no sabe si algo corre.
    texto, fallo = _llamar("stackhelx_status", path=str(raiz))
    datos = json.loads(texto)
    assert not fallo and datos["live"] is None and "stackhelx serve" in datos["live_note"]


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
