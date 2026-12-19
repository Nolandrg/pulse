import asyncio
import base64
import binascii
import json
import logging
import os
import re
import secrets
import stat
import tempfile
from datetime import datetime
from contextlib import asynccontextmanager
from enum import Enum
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from services import version_engine as ve
from services import github_client, dockerhub_client, oci_client, docker_socket

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("pulse")

JSON_PATH = "/app/config/servicios.json"
TEMPLATES_DIR = "/app/templates"
STATIC_DIR = "/app/static"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
GITHUB_TOKEN_ENV = os.environ.get("GITHUB_TOKEN")
DEFAULT_INTERVAL = int(os.environ.get("DEFAULT_INTERVAL", "30"))
PULSE_AUTH_USER = os.environ.get("PULSE_AUTH_USER") or "pulse"
PULSE_AUTH_PASSWORD = os.environ.get("PULSE_AUTH_PASSWORD")
PULSE_VERSION = os.environ.get("PULSE_VERSION", "dev")

scheduler = AsyncIOScheduler()
state_lock = asyncio.Lock()


# ---------- Modelos ----------

NOMBRE_SERVICIO_RE = re.compile(r"^[\w][\w ._-]{0,79}$", re.UNICODE)
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+:-]{0,127}$")
REPOSITORIO_DOCKER_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
REPOSITORIO_GITHUB_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"
)


class Provider(str, Enum):
    docker = "docker"
    github = "github"


class ModoVersion(str, Enum):
    semver = "semver"
    semver_suffix = "semver_suffix"
    date = "date"
    floating = "floating"
    digest = "digest"


def validar_nombre_servicio(nombre: str) -> str:
    if not NOMBRE_SERVICIO_RE.fullmatch(nombre):
        raise ValueError("El nombre solo puede contener letras, números, espacios, punto, guion y guion bajo")
    return nombre


def validar_repositorio_github(repositorio: str) -> str:
    if not REPOSITORIO_GITHUB_RE.fullmatch(repositorio):
        raise ValueError("El repositorio de GitHub debe tener el formato propietario/repositorio")
    return repositorio


def validar_identificador_docker(identificador: str) -> str:
    partes = identificador.split("/")
    primer_segmento = partes[0]
    if primer_segmento in oci_client.REGISTROS_OCI_PERMITIDOS:
        oci_client.validar_identificador_oci(identificador)
        return identificador

    # Un punto, dos puntos o localhost en el primer segmento denotan un
    # registro explícito. Sólo admitimos los de la lista OCI anterior.
    if "." in primer_segmento or ":" in primer_segmento or primer_segmento.lower() == "localhost":
        raise ValueError("El registro de la imagen no está permitido")
    if len(partes) > 2 or any(not REPOSITORIO_DOCKER_RE.fullmatch(p) for p in partes):
        raise ValueError("El identificador de Docker Hub tiene un formato inválido")
    return identificador


class ModeloEntrada(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

class ServiceRequest(ModeloEntrada):
    nombre: str = Field(min_length=1, max_length=80)
    tipo: Provider
    identificador: str = Field(min_length=1, max_length=255)
    version_instalada: str = Field(min_length=1, max_length=128)
    modo: ModoVersion | None = None
    github_repo: str | None = Field(default=None, max_length=201)

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, valor: str) -> str:
        return validar_nombre_servicio(valor)

    @field_validator("version_instalada")
    @classmethod
    def validar_version(cls, valor: str) -> str:
        if not VERSION_RE.fullmatch(valor):
            raise ValueError("La versión instalada tiene un formato inválido")
        return valor

    @field_validator("github_repo")
    @classmethod
    def validar_repo_opcional(cls, valor: str | None) -> str | None:
        return validar_repositorio_github(valor) if valor else None

    @model_validator(mode="after")
    def validar_identificador_por_proveedor(self):
        if self.tipo == Provider.docker:
            validar_identificador_docker(self.identificador)
        else:
            validar_repositorio_github(self.identificador)
        return self


class NombreRequest(ModeloEntrada):
    nombre: str = Field(min_length=1, max_length=80)

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, valor: str) -> str:
        return validar_nombre_servicio(valor)


class ProviderUpdate(NombreRequest):
    tipo: Provider


class InstalledUpdate(NombreRequest):
    version_instalada: str = Field(min_length=1, max_length=128)

    @field_validator("version_instalada")
    @classmethod
    def validar_version(cls, valor: str) -> str:
        if not VERSION_RE.fullmatch(valor):
            raise ValueError("La versión instalada tiene un formato inválido")
        return valor


class ServiceUpdate(NombreRequest):
    tipo: Provider
    identificador: str = Field(min_length=1, max_length=255)
    version_instalada: str = Field(min_length=1, max_length=128)
    url_fuente: str | None = Field(default=None, max_length=2048)
    recalcular_modo: bool = False

    @field_validator("version_instalada")
    @classmethod
    def validar_version(cls, valor: str) -> str:
        if not VERSION_RE.fullmatch(valor):
            raise ValueError("La versión instalada tiene un formato inválido")
        return valor

    @field_validator("url_fuente")
    @classmethod
    def validar_url_fuente(cls, valor: str | None) -> str | None:
        if not valor:
            return None
        partes = urlsplit(valor)
        if (
            partes.scheme not in ("http", "https")
            or not partes.hostname
            or partes.username
            or partes.password
        ):
            raise ValueError("La URL de referencia debe ser HTTP o HTTPS y no incluir credenciales")
        return valor

    @model_validator(mode="after")
    def validar_identificador_por_proveedor(self):
        if self.tipo == Provider.docker:
            validar_identificador_docker(self.identificador)
        else:
            validar_repositorio_github(self.identificador)
        return self


class ConfigUpdate(ModeloEntrada):
    intervalo: int = Field(ge=1, le=10080)
    hora_inicio: int = Field(ge=0, le=23)
    hora_fin: int = Field(ge=0, le=23)
    github_token: str | None = Field(default=None, max_length=500)
    clear_github_token: bool = False


# ---------- Persistencia ----------

def cargar_datos() -> dict:
    default_data = {
        "configuracion_global": {
            "intervalo_minutos": DEFAULT_INTERVAL,
            "hora_inicio": 0,
            "hora_fin": 23,
            "github_token": None,
        },
        "servicios": [],
    }
    if not os.path.exists(JSON_PATH):
        return default_data
    with open(JSON_PATH, "r") as f:
        try:
            datos = json.load(f)
            datos.setdefault("configuracion_global", default_data["configuracion_global"])
            datos["configuracion_global"].setdefault("github_token", None)
            for servicio in datos.get("servicios", []):
                servicio.setdefault("notificado", 0)
            return datos
        except Exception:
            return default_data


def guardar_datos(datos: dict):
    """Guarda el JSON mediante sustitución atómica para evitar archivos parciales."""
    directorio = os.path.dirname(os.path.abspath(JSON_PATH))
    os.makedirs(directorio, exist_ok=True)

    try:
        permisos = stat.S_IMODE(os.stat(JSON_PATH).st_mode)
    except FileNotFoundError:
        permisos = 0o600

    fd, temporal = tempfile.mkstemp(
        prefix=".servicios.",
        suffix=".tmp",
        dir=directorio,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as archivo:
            os.fchmod(archivo.fileno(), permisos)
            json.dump(datos, archivo, indent=2)
            archivo.flush()
            os.fsync(archivo.fileno())

        os.replace(temporal, JSON_PATH)

        try:
            fd_directorio = os.open(
                directorio,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(fd_directorio)
            finally:
                os.close(fd_directorio)
        except OSError:
            pass
    finally:
        if os.path.exists(temporal):
            os.unlink(temporal)


def token_github(datos: dict) -> str | None:
    return datos["configuracion_global"].get("github_token") or GITHUB_TOKEN_ENV


# ---------- Notificaciones ----------

async def notificar_telegram(mensaje: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    hora = datetime.now().strftime("%H:%M")
    mensaje = f"{hora} - PULSE * {mensaje}"
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    async with httpx.AsyncClient() as client:
        try:
            await client.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": mensaje}, timeout=10.0)
        except Exception as e:
            logger.error(f"Error enviando Telegram: {e}")


# ---------- Selección de cliente por tipo/host ----------

def _cliente_docker(identificador: str):
    host = identificador.split("/")[0]
    if host in oci_client.REGISTROS_OCI_PERMITIDOS:
        return oci_client
    validar_identificador_docker(identificador)
    return dockerhub_client


# ---------- Verificación de un servicio ----------

async def _verificar_floating(s: dict, tipo: str, identificador: str) -> bool:
    """
    Para tags flotantes (latest, release, stable...) y tags de familia (8, 16...)
    NUNCA intentamos adivinar "el nombre de la próxima versión" -- eso es lo que
    causaba que Pulse devolviera builds de desarrollo/staging al azar. En su lugar,
    resolvemos el digest real del tag que YA tienes instalado y solo avisamos si
    ese digest cambia.
    """
    if tipo == "github":
        # No aplica: un repo de GitHub en modo flotante no tiene un "digest de imagen"
        s["estado_led"] = "green"
        s["version_remota"] = s["version_instalada"]
        s["notificado"] = 0
        return False

    tag_ref = s["version_instalada"]
    cliente = _cliente_docker(identificador)

    try:
        digest_remoto = await cliente.obtener_digest_tag(identificador, tag_ref)
    except Exception as e:
        logger.error(f"Error resolviendo digest flotante de {s['nombre']}: {e}")
        digest_remoto = None

    if digest_remoto is None:
        s["estado_led"] = "red"
        return False

    digest_anterior = s.get("digest_remoto")
    s["digest_remoto"] = digest_remoto

    if s.get("digest_instalado"):
        # Importado automáticamente: sabemos con certeza qué build corre ahora mismo
        cambio = digest_remoto != s["digest_instalado"]
    else:
        # Añadido a mano: solo podemos avisar cuando cambia respecto a la última
        # comprobación (igual que hacía el script original con Telegram)
        cambio = digest_anterior is not None and digest_remoto != digest_anterior

    s["estado_led"] = "yellow" if cambio else "green"
    s["version_remota"] = f"{tag_ref} (nuevo build)" if cambio else f"{tag_ref} (al día)"

    if not cambio:
        s["notificado"] = 0
        return False

    if s.get("notificado", 0) == 0:
        s["notificado"] = 1
        return True

    return False


async def verificar_servicio(s: dict, gh_token: str | None, mapa_contenedores: dict | None = None) -> bool:
    """Devuelve True si el estado pasó a 'yellow' en esta comprobación (para notificar)."""
    if s.get("pausado"):
        return False

    identificador = s["identificador"]
    tipo = s.get("tipo", "docker")
    modo = s.get("modo") or "semver"
    patron_sufijo = s.get("patron_sufijo")

    # Sincroniza con el contenedor real en marcha, si existe uno con este nombre.
    # Así, si el usuario actualiza el contenedor por su cuenta (o con Portainer,
    # Dockge, etc.), Pulse deja de comparar contra un dato manual desactualizado.
    if tipo == "docker" and mapa_contenedores:
        info_actual = mapa_contenedores.get(s["nombre"])
        if info_actual:
            if info_actual.get("tag") and info_actual["tag"] != s["version_instalada"]:
                s["version_instalada"] = info_actual["tag"]
            if info_actual.get("digest"):
                s["digest_instalado"] = info_actual["digest"]

    if modo == "floating":
        return await _verificar_floating(s, tipo, identificador)

    try:
        if tipo == "github":
            nueva = await github_client.resolver_version_mas_reciente(
                identificador, modo, patron_sufijo, token=gh_token
            )
        else:
            cliente = _cliente_docker(identificador)
            nueva = await cliente.resolver_version_mas_reciente(identificador, modo, patron_sufijo)
    except Exception as e:
        logger.error(f"Error verificando {s['nombre']}: {e}")
        nueva = None

    if nueva is None:
        s["estado_led"] = "red"
        return False

    s["version_remota"] = nueva

    if modo in ("semver", "semver_suffix"):
        resultado = ve.comparar_semver(s["version_instalada"], nueva, patron_sufijo)
    elif modo == "date":
        resultado = ve.comparar_fecha(s["version_instalada"], nueva)
    elif modo == "digest":
        resultado = ve.comparar_digest(s["version_instalada"], nueva)
    else:
        resultado = None

    s["estado_led"] = resultado if resultado else "red"

    if resultado == "green":
        s["notificado"] = 0
        return False

    if resultado == "yellow":
        if s.get("notificado", 0) == 0:
            s["notificado"] = 1
            return True
        return False

    return False


def dentro_de_horario(conf: dict) -> bool:
    ahora = datetime.now().hour
    inicio = conf.get("hora_inicio", 0)
    fin = conf.get("hora_fin", 23)
    if inicio <= fin:
        return inicio <= ahora <= fin
    return ahora >= inicio or ahora <= fin  # rango que cruza medianoche


async def _mapa_contenedores_actuales() -> dict:
    try:
        contenedores = await docker_socket.listar_contenedores()
        return {c["nombre"]: c for c in contenedores}
    except Exception as e:
        logger.error(f"No se pudo listar contenedores para sincronizar versiones: {e}")
        return {}


async def check_updates_task():
    avisos = []

    # Serializa el ciclo automático con las comprobaciones y modificaciones manuales.
    async with state_lock:
        datos = cargar_datos()
        if not dentro_de_horario(datos["configuracion_global"]):
            return

        gh_token = token_github(datos)
        mapa_contenedores = await _mapa_contenedores_actuales()

        for s in datos.get("servicios", []):
            try:
                hubo_cambio = await verificar_servicio(s, gh_token, mapa_contenedores)
                if hubo_cambio:
                    avisos.append(
                        f"🔔 {s['nombre']}: nueva versión disponible ({s.get('version_remota')})"
                    )
            except Exception as e:
                logger.error(f"Fallo comprobando {s.get('nombre')}: {e}")
                s["estado_led"] = "red"

        guardar_datos(datos)

    # El estado notificado ya está persistido antes de enviar Telegram.
    for aviso in avisos:
        await notificar_telegram(aviso)


# ---------- Ciclo de vida / scheduler ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    if not PULSE_AUTH_PASSWORD:
        raise RuntimeError("PULSE_AUTH_PASSWORD debe estar definido para iniciar Pulse")
    datos_iniciales = cargar_datos()
    intervalo = datos_iniciales["configuracion_global"].get("intervalo_minutos", DEFAULT_INTERVAL)
    scheduler.add_job(check_updates_task, "interval", minutes=intervalo, id="check_updates", max_instances=1)
    scheduler.start()
    yield
    scheduler.shutdown()


app = FastAPI(title="Pulse", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _credenciales_validas(cabecera_autorizacion: str | None) -> bool:
    if not cabecera_autorizacion or not cabecera_autorizacion.startswith("Basic "):
        return False

    try:
        valor = base64.b64decode(cabecera_autorizacion[6:], validate=True).decode("utf-8")
        usuario, contrasena = valor.split(":", 1)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return False

    return (
        secrets.compare_digest(usuario, PULSE_AUTH_USER)
        and secrets.compare_digest(contrasena, PULSE_AUTH_PASSWORD or "")
    )


@app.middleware("http")
async def requerir_autenticacion(request: Request, call_next):
    if not _credenciales_validas(request.headers.get("Authorization")):
        return PlainTextResponse(
            "Autenticación requerida",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Pulse"'},
        )
    return await call_next(request)


# ---------- Enlace a la página de origen (para el nombre del servicio) ----------

def construir_url_fuente(s: dict) -> str:
    url_fuente = s.get("url_fuente")
    if url_fuente:
        return url_fuente

    tipo = s.get("tipo", "docker")
    identificador = s["identificador"]

    # Si conocemos el repo de GitHub (guardado explícitamente, o porque el propio
    # tipo de comprobación ya es GitHub), enlazamos ahí -- es donde se ve el
    # historial de cambios real, aunque la comprobación de versión se haga
    # contra Docker Hub/GHCR.
    github_repo = s.get("github_repo") or (identificador if tipo == "github" else None)
    if github_repo:
        return f"https://github.com/{github_repo}"

    host = identificador.split("/")[0]
    if "." not in host:
        return f"https://hub.docker.com/r/{identificador}/tags"
    if host == "ghcr.io":
        partes = identificador.split("/")
        org = partes[1] if len(partes) > 1 else partes[0]
        return f"https://github.com/orgs/{org}/packages"
    if host == "quay.io":
        repo = identificador.split("/", 1)[1] if "/" in identificador else identificador
        return f"https://quay.io/repository/{repo}?tab=tags"
    return f"https://{identificador}"


# ---------- Rutas ----------

@app.get("/", response_class=HTMLResponse)
def leer_panel(request: Request):
    datos = cargar_datos()
    servicios = datos.get("servicios", [])
    for s in servicios:
        s["url_fuente"] = construir_url_fuente(s)

    # El token jamás se entrega al navegador. La interfaz sólo necesita saber
    # si hay uno efectivo (guardado localmente o proporcionado por entorno).
    conf_panel = dict(datos["configuracion_global"])
    conf_panel.pop("github_token", None)
    return Jinja2Templates(directory=TEMPLATES_DIR).TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "servicios": servicios,
            "conf": conf_panel,
            "github_token_configured": bool(token_github(datos)),
            "app_version": PULSE_VERSION,
        },
    )


@app.post("/api/add-service")
async def add_service(data: ServiceRequest):
    async with state_lock:
        datos = cargar_datos()
        if any(s.get("nombre", "").casefold() == data.nombre.casefold() for s in datos["servicios"]):
            raise HTTPException(status_code=409, detail="Ya existe un servicio con ese nombre")

        modo, patron = ve.detectar_modo(data.version_instalada, data.identificador)
        if data.modo:
            modo = data.modo

        datos["servicios"].append({
            "nombre": data.nombre,
            "tipo": data.tipo,
            "identificador": data.identificador,
            "version_instalada": data.version_instalada,
            "version_remota": "...",
            "modo": modo,
            "patron_sufijo": patron,
            "github_repo": data.github_repo or None,
            "digest_instalado": None,
            "digest_remoto": None,
            "estado_led": "red",
            "notificado": 0,
            "pausado": False,
        })
        guardar_datos(datos)
    return {"status": "ok"}

@app.post("/api/import-docker")
async def import_docker():
    propia_imagen = await docker_socket.obtener_propia_imagen()
    contenedores = await docker_socket.listar_contenedores()

    nuevos = 0
    async with state_lock:
        # Recargar después de consultar Docker: no utilizar una copia obsoleta.
        datos = cargar_datos()
        existentes = {s["nombre"].casefold() for s in datos["servicios"]}

        for c in contenedores:
            if c["nombre"].casefold() in existentes:
                continue
            if propia_imagen and c["identificador"] == propia_imagen:
                continue

            try:
                nombre = validar_nombre_servicio(c["nombre"])
                identificador = validar_identificador_docker(c["identificador"])
                version = c["tag"].strip()
                if not VERSION_RE.fullmatch(version):
                    raise ValueError("La versión instalada tiene un formato inválido")
            except (KeyError, ValueError) as error:
                logger.warning("Se omite el contenedor no compatible %r: %s", c.get("nombre"), error)
                continue

            modo, patron = ve.detectar_modo(version, identificador)
            datos["servicios"].append({
                "nombre": nombre,
                "tipo": "docker",
                "identificador": identificador,
                "version_instalada": version,
                "version_remota": "...",
                "modo": modo,
                "patron_sufijo": patron,
                "digest_instalado": c.get("digest"),
                "digest_remoto": None,
                "estado_led": "red",
                "notificado": 0,
                "pausado": False,
            })
            existentes.add(nombre.casefold())
            nuevos += 1

        guardar_datos(datos)
    return {"status": "ok", "nuevos": nuevos}

@app.post("/api/check-one")
async def check_one(data: NombreRequest):
    aviso = None
    encontrado = False

    async with state_lock:
        datos = cargar_datos()
        gh_token = token_github(datos)
        mapa_contenedores = await _mapa_contenedores_actuales()

        for s in datos.get("servicios", []):
            if s["nombre"] == data.nombre:
                encontrado = True
                hubo_cambio = await verificar_servicio(s, gh_token, mapa_contenedores)
                guardar_datos(datos)
                if hubo_cambio:
                    aviso = f"🔔 {s['nombre']}: nueva versión disponible ({s.get('version_remota')})"
                break

    if not encontrado:
        return {"status": "no encontrado"}
    if aviso:
        await notificar_telegram(aviso)
    return {"status": "ok"}

@app.post("/api/update-provider")
async def update_provider(data: ProviderUpdate):
    async with state_lock:
        datos = cargar_datos()
        for s in datos["servicios"]:
            if s["nombre"] == data.nombre:
                s["tipo"] = data.tipo
                s["version_remota"] = "..."
                s["estado_led"] = "red"
                s["notificado"] = 0
        guardar_datos(datos)
    return {"status": "ok"}


@app.post("/api/edit-service")
async def edit_service(data: ServiceUpdate):
    async with state_lock:
        datos = cargar_datos()
        for s in datos["servicios"]:
            if s["nombre"] == data.nombre:
                # Mantener intactos el modo, pausa, estado, notificación,
                # digests y cualquier otra configuración del servicio.
                s["tipo"] = data.tipo
                s["identificador"] = data.identificador
                s["version_instalada"] = data.version_instalada
                s["url_fuente"] = data.url_fuente
                # El campo heredado también puede fijar el enlace; se limpia
                # para que una URL vacía restaure el enlace automático.
                s["github_repo"] = None
                if data.recalcular_modo:
                    s["modo"], s["patron_sufijo"] = ve.detectar_modo(
                        s["version_instalada"], s["identificador"]
                    )
                    servicio_consulta = s.copy()
                    notificado = s.get("notificado", 0)
                    servicio_consulta["pausado"] = False
                    servicio_consulta["version_remota"] = "..."
                    await verificar_servicio(servicio_consulta, token_github(datos))
                    for campo in ("version_remota", "estado_led", "digest_remoto"):
                        if campo in servicio_consulta:
                            s[campo] = servicio_consulta[campo]
                    s["notificado"] = notificado
                guardar_datos(datos)
                return {"status": "ok"}
    raise HTTPException(status_code=404, detail="Servicio no encontrado")

@app.post("/api/update-installed")
async def update_installed(data: InstalledUpdate):
    """
    Corrige manualmente la versión instalada. Necesario para servicios de tipo
    GitHub (programas instalados en el sistema) y para servicios Docker añadidos
    a mano que no coinciden con ningún contenedor real en marcha -- Pulse no
    tiene forma de saber por sí solo que los has actualizado.
    """
    async with state_lock:
        datos = cargar_datos()
        gh_token = token_github(datos)
        for s in datos["servicios"]:
            if s["nombre"] == data.nombre:
                s["version_instalada"] = data.version_instalada
                modo, patron = ve.detectar_modo(data.version_instalada, s["identificador"])
                s["modo"] = modo
                s["patron_sufijo"] = patron
                s["digest_instalado"] = None
                await verificar_servicio(s, gh_token)
        guardar_datos(datos)
    return {"status": "ok"}

@app.post("/api/update-config")
async def update_config(data: ConfigUpdate):
    async with state_lock:
        datos = cargar_datos()
        datos["configuracion_global"]["intervalo_minutos"] = data.intervalo
        datos["configuracion_global"]["hora_inicio"] = data.hora_inicio
        datos["configuracion_global"]["hora_fin"] = data.hora_fin
        # Un campo vacío conserva el token actual. Sólo se borra explícitamente.
        if data.clear_github_token:
            datos["configuracion_global"]["github_token"] = None
        elif data.github_token:
            datos["configuracion_global"]["github_token"] = data.github_token
        guardar_datos(datos)

        try:
            scheduler.reschedule_job("check_updates", trigger="interval", minutes=data.intervalo)
        except Exception as e:
            logger.error(f"No se pudo reprogramar el intervalo: {e}")

    return {"status": "ok"}

@app.post("/api/delete-service")
async def delete(data: NombreRequest):
    async with state_lock:
        datos = cargar_datos()
        datos["servicios"] = [s for s in datos["servicios"] if s["nombre"] != data.nombre]
        guardar_datos(datos)
    return {"status": "ok"}

@app.post("/api/toggle-pause")
async def toggle_pause(data: NombreRequest):
    async with state_lock:
        datos = cargar_datos()
        for s in datos["servicios"]:
            if s["nombre"] == data.nombre:
                s["pausado"] = not s.get("pausado", False)
        guardar_datos(datos)
    return {"status": "ok"}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
