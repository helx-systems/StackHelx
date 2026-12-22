"""Ejecucion de scripts y tareas del proyecto."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import time
from typing import Sequence

from rich.console import Console

from . import config, registry, runner
from .config import ConfigError, Stack

# Lo que se le devuelve a un agente. El final y no el principio: ahi esta el error.
MAX_SALIDA = 8000


def build_script_env(stack: Stack) -> dict[str, str]:
    """Entorno de ejecucion para scripts de proyecto."""
    env = dict(os.environ)
    global_env = registry.HOME / "env.global"
    if global_env.is_file():
        env.update(config.parse_env_file(global_env))
    local_env = stack.root / ".env"
    if local_env.is_file():
        env.update(config.parse_env_file(local_env))
    env["PYTHONUNBUFFERED"] = "1"
    env["FORCE_COLOR"] = "1"
    return env


def _entrecomillar(args: Sequence[str]) -> str:
    """Une los argumentos extra respetando sus limites, para una linea de shell.

    Iban con un `" ".join`, y estos comandos corren con `shell=True`: un
    argumento con un separador ejecutaba lo que viniera despues. Desde el CLI lo
    escribe el usuario, pero `stackhelx_run` (o `portmaster_run`) los recibe de un agente de IA.

    Por plataforma, porque el shell no es el mismo. `shlex.join` entrecomilla al
    estilo POSIX y `cmd.exe` no entiende las comillas simples: un `&` adentro le
    seguiria partiendo el comando.

    En Windows hacen falta las dos capas, y con `list2cmdline` sola no alcanza:
    escapa las comillas dobles como `\\"`, que es la convencion de CreateProcess,
    y `cmd.exe` no la conoce. Ve esa comilla como cierre, lo que sigue queda
    afuera del entrecomillado y un `&` ahi ejecuta un segundo comando. Probado:
    con `a" & echo x > archivo & echo "b` el archivo se creaba.

    Entonces: `list2cmdline` para la capa de argumentos, y despues `^` delante
    de cada metacaracter de cmd, comillas incluidas. Asi cmd los pasa literales
    y el programa los parsea con sus propias reglas, que es lo que corresponde.
    """
    if os.name == "nt":
        linea = subprocess.list2cmdline(list(args))
        return _CMD_META.sub(r"^\g<0>", linea)
    return shlex.join(args)


# Lo que `cmd.exe` interpreta antes de partir en argumentos. El `%` entra porque
# expande variables adentro de comillas, que es la otra forma de salirse.
_CMD_META = re.compile(r'[()%!^"<>&|]')


def resolve(stack: Stack, name: str, _visto: tuple[str, ...] = ()) -> list[str]:
    """Aplana un script a comandos de shell, expandiendo los que nombran a otro.

    Un item que coincide con el nombre de otro script es una referencia; todo lo
    demas es un comando literal. Sin esto, el `check: [lint, test]` que documenta
    `docs/stack-yaml.md` corria `lint` como si fuera un binario y moria con "no
    se reconoce como comando".

    Un nombre que no es script queda como comando tal cual, que es lo que hace
    falta para `test: pytest -v`. No se puede distinguir un binario real de una
    referencia mal escrita sin adivinar, y adivinar en un ejecutor de comandos
    sale mas caro que el error del shell.
    """
    if name in _visto:
        raise ConfigError(f"ciclo entre scripts: {' -> '.join((*_visto, name))}")
    fuera: list[str] = []
    for item in stack.scripts[name]:
        if item in stack.scripts:
            fuera.extend(resolve(stack, item, (*_visto, name)))
        else:
            fuera.append(item)
    return fuera


def _comandos(stack: Stack, name: str, extra_args: Sequence[str] | None) -> list[str]:
    """Los comandos del script listos para el shell, con los extra en el ultimo."""
    if name not in stack.scripts:
        known = ", ".join(stack.scripts) or "ninguno"
        raise ConfigError(f"script desconocido: {name!r}. Definidos: {known}")
    commands = resolve(stack, name)
    if extra_args:
        commands[-1] += " " + _entrecomillar(extra_args)
    return commands


def run_captured(
    stack: Stack,
    name: str,
    extra_args: Sequence[str] | None = None,
    timeout: float = 600.0,
) -> tuple[int | None, str]:
    """Como `run_script`, para quien no tiene terminal: devuelve codigo y salida.

    El codigo es None si vencio `timeout`, que vale para el script entero.

    A un archivo y no a un pipe: un script que deja algo corriendo de fondo le
    hereda el pipe, y esperar el EOF colgaba a quien llama hasta que ese algo
    muriera. Con un archivo se espera al comando y nada mas.
    """
    env = build_script_env(stack)
    env.pop("FORCE_COLOR", None)
    env["NO_COLOR"] = "1"
    limite = time.monotonic() + timeout
    code: int | None = 0
    with tempfile.TemporaryFile() as salida:
        for cmd in _comandos(stack, name, extra_args):
            salida.write(f"$ {cmd}\n".encode())
            salida.flush()
            proc = subprocess.Popen(
                cmd,
                shell=True,
                cwd=stack.root,
                env=env,
                # El stdin de quien llama puede ser un protocolo, y un script
                # que lo lea se lleva los mensajes que siguen.
                stdin=subprocess.DEVNULL,
                stdout=salida,
                stderr=subprocess.STDOUT,
            )
            try:
                code = proc.wait(timeout=max(0.0, limite - time.monotonic()))
            except subprocess.TimeoutExpired:
                code = None
            finally:
                # No hace nada si ya termino. Cubre el plazo y un Ctrl-C.
                runner._terminate_tree(proc)
            if code != 0:
                break
        total = salida.seek(0, os.SEEK_END)
        salida.seek(max(0, total - MAX_SALIDA))
        texto = salida.read().decode("utf-8", errors="replace")
    if total > MAX_SALIDA:
        texto = f"[salida recortada: ultimos {MAX_SALIDA} de {total} bytes]\n{texto}"
    return code, texto


def run_script(
    stack: Stack,
    name: str,
    extra_args: Sequence[str] | None = None,
    console: Console | None = None,
) -> int:
    """Ejecuta una tarea o pipeline de comandos definido en stack.yaml.

    Retorna el codigo de salida del comando (0 si todos terminan con exito).
    """
    console = console or Console()
    commands = _comandos(stack, name, extra_args)
    env = build_script_env(stack)

    for idx, full_cmd in enumerate(commands):
        console.print(f"[bold cyan]$[/] [dim]{full_cmd}[/]")
        res = subprocess.run(
            full_cmd,
            shell=True,
            cwd=stack.root,
            env=env,
        )
        if res.returncode != 0:
            console.print(
                f"[bold red]error:[/] el script '{name}' fallo en el paso {idx + 1} "
                f"con codigo {res.returncode}"
            )
            return res.returncode

    return 0
