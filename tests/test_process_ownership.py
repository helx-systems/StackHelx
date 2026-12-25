"""Que StackHelx no pierda lo que arranco ni toque lo que no.

Procesos de verdad: cada servicio anota su pid, y lo que se afirma es cuantos de
esos pids siguen vivos, que es lo que el usuario termina pagando.
"""

import json
import os
import subprocess
import sys
import threading
import time

import psutil
import pytest
from fastapi.testclient import TestClient

from stackhelx import client as api
from stackhelx import config, ports, registry, runner, server

TOKEN = "token-de-prueba-suficientemente-largo"
SERVICIO = """
import os, pathlib, socket, sys, time
with open("pids.txt", "a") as f: f.write(f"{os.getpid()}\\n")
if len(sys.argv) > 1:
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen()
print("GET [/api/users] 200 [vite]", flush=True)
time.sleep(120)
"""


def esperar(condicion, segundos=20):
    limite = time.monotonic() + segundos
    while time.monotonic() < limite:
        if condicion():
            return True
        time.sleep(0.05)
    return False


def py(archivo, *args):
    return f"'\"{sys.executable}\" {' '.join([archivo, *map(str, args)])}'"


def proyecto(tmp_path, servicios, nombre="app"):
    raiz = tmp_path / nombre
    raiz.mkdir()
    (raiz / "srv.py").write_text(SERVICIO, encoding="utf-8")
    (raiz / "dormir.py").write_text("import sys, time; time.sleep(float(sys.argv[1]))", encoding="utf-8")
    (raiz / "stack.yaml").write_text(servicios, encoding="utf-8")
    return raiz


def pids(raiz):
    archivo = raiz / "pids.txt"
    return [int(x) for x in archivo.read_text().split()] if archivo.exists() else []


def vivos(raiz):
    return [p for p in pids(raiz) if psutil.pid_exists(p)]


@pytest.fixture(autouse=True)
def aislado(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKHELX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("STACKHELX_TOKEN", TOKEN)
    monkeypatch.setattr(registry, "HOME", tmp_path / "home")
    monkeypatch.setattr(registry, "PROJECTS", tmp_path / "home" / "projects.json")
    server.limiter._hits.clear()
    server.sessions.clear()
    server.selected_profiles.clear()
    yield
    for session in list(server.sessions.values()):
        session.stop()
    server.sessions.clear()
    server.selected_profiles.clear()
    for archivo in tmp_path.glob("*/pids.txt"):
        for pid in vivos(archivo.parent):
            psutil.Process(pid).kill()


@pytest.fixture
def cliente():
    with TestClient(server.create_app(TOKEN), base_url="http://127.0.0.1") as c:
        c.headers.update({"Authorization": f"Bearer {TOKEN}"})
        yield c


def alta(raiz):
    return registry.project_id(registry.add(raiz))


def subir(cliente, pid):
    assert cliente.post(f"/api/projects/{pid}/up", json={}).status_code == 200
    assert esperar(lambda: server.sessions[pid].state == "running"), server.sessions[pid].error


def test_una_linea_con_corchetes_no_suelta_el_stack(cliente, tmp_path):
    """`GET [/api/users]` es una etiqueta de cierre para Rich: el hilo moria, la
    interfaz escondia Apagar y el proceso quedaba corriendo sin dueno."""
    raiz = proyecto(tmp_path, f"services:\n  web:\n    command: {py('srv.py')}\n    ready: none\n")
    pid = alta(raiz)
    subir(cliente, pid)
    sesion = server.sessions[pid]
    assert esperar(lambda: any("GET" in t for _, t in list(sesion.sink.lines))), sesion.error
    assert any("GET [/api/users] 200 [vite]" in t for _, t in list(sesion.sink.lines))
    time.sleep(0.3)
    assert sesion.state == "running"


def test_si_el_seguimiento_revienta_el_stack_se_baja(cliente, tmp_path, monkeypatch):
    raiz = proyecto(tmp_path, f"services:\n  web:\n    command: {py('srv.py')}\n    ready: none\n")
    pid = alta(raiz)

    def revienta(self):
        esperar(lambda: pids(raiz))
        raise RuntimeError("fallo inesperado")

    monkeypatch.setattr(runner.Runner, "follow", revienta)
    cliente.post(f"/api/projects/{pid}/up", json={})
    assert esperar(lambda: server.sessions[pid].state == "error")
    assert vivos(raiz) == []


def _motor(raiz):
    return runner.Runner(config.load(raiz / "stack.yaml"), console=runner.Console(quiet=True))


def test_dos_reinicios_a_la_vez_no_duplican_el_servicio(tmp_path):
    raiz = proyecto(
        tmp_path,
        f"services:\n  web:\n    command: {py('srv.py')}\n    ready: none\n"
        f"    pre_start: {py('dormir.py', 0.5)}\n",
    )
    motor = _motor(raiz)
    rechazos = []

    def reiniciar():
        try:
            motor.restart("web")
        except runner.StartupError as exc:
            rechazos.append(str(exc))

    try:
        motor.up()
        assert esperar(lambda: len(vivos(raiz)) == 1)
        hilos = [threading.Thread(target=reiniciar) for _ in range(2)]
        [h.start() for h in hilos]
        [h.join() for h in hilos]
        assert esperar(lambda: len(pids(raiz)) >= 2)
        time.sleep(0.5)
        assert len(vivos(raiz)) == 1
        assert len(rechazos) == 1
    finally:
        motor.down()
    assert vivos(raiz) == []


def test_el_reinicio_automatico_no_se_cruza_con_el_manual(tmp_path):
    """Mientras el manual corre `pre_start`, el proceso viejo ya esta muerto: el
    seguimiento lo tomaba por una caida y levantaba otro en paralelo."""
    raiz = proyecto(
        tmp_path,
        f"services:\n  web:\n    command: {py('srv.py')}\n    ready: none\n    restart: on-failure\n"
        f"    pre_start: {py('dormir.py', 1)}\n",
    )
    motor = _motor(raiz)
    try:
        motor.up()
        assert esperar(lambda: len(vivos(raiz)) == 1)
        threading.Thread(target=motor.follow, daemon=True).start()
        motor.restart("web")
        time.sleep(2.5)
        assert len(pids(raiz)) == 2, "arranque y un reinicio"
        # Cada vuelta gastaba un intento: a la primera caida de verdad no quedaba ninguno.
        assert motor._retries == {}
        assert len(vivos(raiz)) == 1
    finally:
        motor.down()
    assert esperar(lambda: vivos(raiz) == [], 5)


def test_un_reinicio_fallido_no_abandona_a_los_demas_servicios(cliente, tmp_path):
    raiz = proyecto(
        tmp_path,
        f"services:\n  db:\n    command: {py('srv.py')}\n    ready: none\n"
        f"  web:\n    command: {py('srv.py')}\n    ready: none\n    pre_start: {py('hook.py')}\n",
    )
    (raiz / "hook.py").write_text(
        "import os, sys\nif os.path.exists('ya'): sys.exit(9)\nopen('ya', 'w').close()\n", encoding="utf-8"
    )
    pid = alta(raiz)
    subir(cliente, pid)
    assert esperar(lambda: len(vivos(raiz)) == 2)

    assert cliente.post(f"/api/projects/{pid}/services/web/restart").status_code == 200
    assert esperar(lambda: server.sessions[pid].error)
    vista = cliente.get(f"/api/projects/{pid}").json()
    assert vista["state"] == "running", "con db viva, `error` esconde el boton Apagar"
    assert "codigo 9" in vista["error"]
    assert {s["name"]: s["state"] for s in vista["services"]} == {"db": "ready", "web": "stopped"}

    cliente.post(f"/api/projects/{pid}/down")
    assert esperar(lambda: server.sessions[pid].state == "stopped")
    assert vivos(raiz) == []


CON_PERFILES = (
    "services:\n  uno:\n    command: {srv}\n    ready: none\n    stop: {lento}\n"
    "  dos:\n    command: {srv}\n    ready: none\nprofiles:\n  a: [uno]\n  b: [dos]\n"
)


@pytest.mark.parametrize("accion", ["down", "quitar"])
def test_apagar_durante_un_cambio_de_perfil_gana(cliente, tmp_path, accion):
    """`down` contestaba 200 y el perfil nuevo arrancaba igual."""
    raiz = proyecto(
        tmp_path, CON_PERFILES.format(srv=py("srv.py"), lento=py("dormir.py", 1.5))
    )
    pid = alta(raiz)
    assert cliente.post(f"/api/projects/{pid}/up", json={"profile": "a"}).status_code == 200
    assert esperar(lambda: server.sessions[pid].state == "running" and vivos(raiz))
    sesion = server.sessions[pid]

    cliente.post(f"/api/projects/{pid}/switch-profile", json={"profile": "b"})
    time.sleep(0.3)
    if accion == "down":
        assert cliente.post(f"/api/projects/{pid}/down").status_code == 200
    else:
        assert cliente.delete(f"/api/projects/{pid}").status_code == 200

    assert esperar(lambda: sesion.state == "stopped")
    time.sleep(1)
    assert sesion.state == "stopped"
    assert len(pids(raiz)) == 1, "el perfil nuevo no tenia que arrancar"
    assert vivos(raiz) == []


@pytest.fixture
def abrir_serve():
    """Lanza `serve` reales y los baja al final, falle donde falle el test."""
    abiertos = []

    def abrir(puerto):
        proc = subprocess.Popen(
            [sys.executable, "-m", "stackhelx", "serve", "--port", str(puerto), "--no-open"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        abiertos.append(proc)
        assert esperar(lambda: ports.accepts(puerto)), "serve no abrio"
        return proc

    yield abrir
    for proc in abiertos:
        runner._terminate_tree(proc)


def _matar_solo_serve(proc, puerto):
    """De golpe y sin tocar a los hijos, como el Administrador de tareas. En
    Windows el `python` de un venv es un lanzador: el que atiende es otro pid."""
    for pid in {ports.scan(puerto).pid, proc.pid}:
        try:
            psutil.Process(pid).kill()
        except psutil.NoSuchProcess:
            pass
    proc.wait()


def test_el_serve_siguiente_baja_lo_que_dejo_uno_muerto_de_golpe(tmp_path, free_ports, abrir_serve):
    """El worker sin puerto no se reconocia: `down` decia "stopped" con el vivo."""
    primero, segundo, web = free_ports(3)
    raiz = proyecto(
        tmp_path,
        f"services:\n  web:\n    command: {py('srv.py', web)}\n    port: {web}\n"
        f"  worker:\n    command: {py('srv.py')}\n    ready: none\n",
    )
    pid = alta(raiz)
    serve = abrir_serve(primero)
    api.request("POST", f"/api/projects/{pid}/up", {}, port=primero)
    assert esperar(lambda: api.request("GET", f"/api/projects/{pid}", port=primero)["state"] == "running")
    assert esperar(lambda: len(vivos(raiz)) == 2)
    _matar_solo_serve(serve, primero)
    assert len(vivos(raiz)) == 2, "el caso necesita que el stack sobreviva"

    abrir_serve(segundo)
    vista = api.request("GET", f"/api/projects/{pid}", port=segundo)
    assert vista["state"] == "running"
    assert {s["name"]: s["state"] for s in vista["services"]} == {"web": "ready", "worker": "ready"}
    api.request("POST", f"/api/projects/{pid}/down", port=segundo)
    assert esperar(lambda: api.request("GET", f"/api/projects/{pid}", port=segundo)["state"] == "stopped")
    assert vivos(raiz) == []


@pytest.mark.parametrize("con_sesion_guardada", [True, False])
def test_apagar_no_mata_a_un_ajeno_que_tomo_el_puerto(tmp_path, free_ports, con_sesion_guardada):
    (puerto,) = free_ports(1)
    raiz = proyecto(tmp_path, f"services:\n  web:\n    command: {py('srv.py', puerto)}\n    port: {puerto}\n")
    pid = alta(raiz)
    ajeno = proyecto(tmp_path, "services: {}\n", "ajeno")
    proc = subprocess.Popen([sys.executable, "srv.py", str(puerto)], cwd=ajeno, stdout=subprocess.DEVNULL)
    try:
        assert esperar(lambda: ports.accepts(puerto))
        if con_sesion_guardada:
            muerto = subprocess.Popen([sys.executable, "-c", "pass"])
            muerto.wait()
            server._sessions_file().write_text(
                json.dumps({pid: {
                    "path": str(raiz / "stack.yaml"), "profile": None, "state": "running",
                    "procs": {"web": [muerto.pid, 1.0]},
                }}),
                encoding="utf-8",
            )
        with TestClient(server.create_app(TOKEN), base_url="http://127.0.0.1") as c:
            c.headers.update({"Authorization": f"Bearer {TOKEN}"})
            c.post(f"/api/projects/{pid}/down")
            assert esperar(lambda: pid not in server.sessions or server.sessions[pid].state == "stopped")
        assert len(vivos(ajeno)) == 1, "Apagar cerro un programa que StackHelx no arranco"
    finally:
        runner._terminate_tree(proc)


@pytest.mark.skipif(os.name != "nt", reason="solo cmd.exe parte la linea en el &")
@pytest.mark.parametrize("carpeta_editor, nombre", [("bin", "R&D"), ("Mi Editor (x86)", "R&D"), ("Mi Editor (x86)", "uno R&D dos")])
def test_abrir_el_editor_no_ejecuta_el_nombre_de_la_carpeta(cliente, tmp_path, monkeypatch, carpeta_editor, nombre):
    """Un `.cmd` pasa por cmd.exe aunque no haya `shell=True`."""
    editor = tmp_path / carpeta_editor / "editor.cmd"
    editor.parent.mkdir()
    editor.write_text(f'@echo %*> "{tmp_path / "abierto.txt"}"\r\n', encoding="utf-8")
    (tmp_path / "D.cmd").write_text(f'@echo x> "{tmp_path / "inyectado.txt"}"\r\n', encoding="utf-8")
    carpeta = tmp_path / nombre
    carpeta.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STACKHELX_EDITOR", str(editor))
    antes = {p.name for p in tmp_path.iterdir()}

    assert cliente.post("/api/open-editor", json={"path": str(carpeta), "editor": "env"}).status_code == 200
    assert esperar(lambda: (tmp_path / "abierto.txt").exists() and (tmp_path / "abierto.txt").read_text())
    time.sleep(0.5)
    assert {p.name for p in tmp_path.iterdir()} - antes == {"abierto.txt"}
    assert (tmp_path / "abierto.txt").read_text().strip() == f'"{carpeta}"'


def test_un_reinicio_que_falla_tarde_no_marca_al_perfil_nuevo(cliente, tmp_path):
    """El hilo del reinicio miraba el motor nuevo, todavia vacio, y dejaba en
    "error" (sin Apagar, fuera de sessions.json) a un stack que corria."""
    raiz = proyecto(tmp_path, CON_PERFILES.format(srv=py("srv.py"), lento=py("dormir.py", 0)))
    pid = alta(raiz)
    cliente.post(f"/api/projects/{pid}/up", json={"profile": "a"})
    assert esperar(lambda: server.sessions[pid].state == "running" and vivos(raiz))
    sesion = server.sessions[pid]
    empezo, soltar = threading.Event(), threading.Event()

    def falla_tarde(name):
        empezo.set()
        soltar.wait(20)
        raise runner.StartupError("apagado en curso, no se puede reiniciar")

    sesion.engine.restart = falla_tarde
    cliente.post(f"/api/projects/{pid}/services/uno/restart")
    assert empezo.wait(5)
    viejo = sesion.engine
    nuevo_vacio = threading.Event()
    crear = sesion._new_engine

    def crear_y_soltar():
        motor = crear()
        up = motor.up

        def up_despues(profile=None):
            soltar.set()
            nuevo_vacio.wait(0.5)
            up(profile)

        motor.up = up_despues
        return motor

    sesion._new_engine = crear_y_soltar
    cliente.post(f"/api/projects/{pid}/switch-profile", json={"profile": "b"})
    assert esperar(lambda: sesion.engine is not viejo and len(pids(raiz)) == 2)
    time.sleep(0.5)
    assert sesion.state == "running", sesion.error
    assert sesion.error is None


@pytest.mark.parametrize("accion", ["down", "quitar"])
def test_un_apagado_que_falla_se_dice_y_se_puede_reintentar(cliente, tmp_path, monkeypatch, accion):
    """La excepcion mataba el hilo y el proyecto quedaba "stopping" para siempre:
    ni arrancar ni apagar volvian a contestar otra cosa que 409."""
    raiz = proyecto(tmp_path, f"services:\n  web:\n    command: {py('srv.py')}\n    ready: none\n")
    pid = alta(raiz)
    proc = subprocess.Popen([sys.executable, "srv.py"], cwd=raiz, stdout=subprocess.DEVNULL)
    assert esperar(lambda: len(vivos(raiz)) == 1)
    sesion = server.Session(config.load(raiz / "stack.yaml"), None, state="running")
    sesion.survivors = {"web": (proc.pid, psutil.Process(proc.pid).create_time())}
    server.sessions[pid] = sesion
    with monkeypatch.context() as m:
        def sin_permiso(*args):
            raise psutil.AccessDenied(proc.pid)

        m.setattr(runner, "terminate_survivor", sin_permiso)
        if accion == "down":
            cliente.post(f"/api/projects/{pid}/down")
        else:
            assert cliente.delete(f"/api/projects/{pid}").status_code == 409
        assert esperar(lambda: sesion.state == "running" and sesion.error)
        assert registry.paths() == [raiz.resolve()]
    cliente.post(f"/api/projects/{pid}/down")
    assert esperar(lambda: sesion.state == "stopped")
    assert vivos(raiz) == []


def test_una_sesion_guardada_rota_no_impide_recuperar_las_demas(tmp_path):
    raices = [
        proyecto(tmp_path, f"services:\n  web:\n    command: {py('srv.py')}\n    ready: none\n", n)
        for n in ("rota", "sana")
    ]
    rota, sana = map(alta, raices)
    proc = subprocess.Popen([sys.executable, "srv.py"], cwd=raices[1], stdout=subprocess.DEVNULL)
    assert esperar(lambda: len(vivos(raices[1])) == 1)
    server._sessions_file().write_text(json.dumps({
        rota: {"profile": None, "procs": {"web": ["no soy un pid"]}},
        sana: {"profile": None, "procs": {"web": [proc.pid, psutil.Process(proc.pid).create_time()]}},
    }), encoding="utf-8")
    server._load_sessions_state()
    assert list(server.sessions) == [sana]


def test_una_sesion_recuperada_no_da_por_caido_lo_de_otro_perfil(cliente, tmp_path):
    raiz = proyecto(tmp_path, CON_PERFILES.format(srv=py("srv.py"), lento=py("dormir.py", 0)))
    alta(raiz)
    proc = subprocess.Popen([sys.executable, "srv.py"], cwd=raiz, stdout=subprocess.DEVNULL)
    assert esperar(lambda: len(vivos(raiz)) == 1)
    sesion = server.Session(config.load(raiz / "stack.yaml"), "a", state="running")
    sesion.survivors = {"uno": (proc.pid, psutil.Process(proc.pid).create_time())}
    server.sessions[registry.project_id(raiz.resolve())] = sesion
    assert sesion.service_states() == {"uno": "ready"}
    assert cliente.get("/api/health").json()["fallen"] == []


def test_un_pid_reciclado_no_se_toca():
    """El pid anotado puede ser hoy de otro programa: manda el create_time."""
    ajeno = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        nacio = psutil.Process(ajeno.pid).create_time()
        assert runner.terminate_survivor(ajeno.pid, nacio - 100)
        assert ajeno.poll() is None
        assert runner.terminate_survivor(ajeno.pid, nacio)
        assert ajeno.wait(5) is not None
    finally:
        ajeno.kill()
