"""
Cliente OCI genérico para Pulse.

Cubre registros OCI permitidos: GHCR, Quay, lscr.io, etc.
Las consultas incompletas nunca se consideran resultados válidos.
"""

import asyncio
import ipaddress
import logging
import re
import socket
from urllib.parse import urlsplit

import httpx

from . import version_engine as ve

logger = logging.getLogger("pulse")


class OCIConsultaError(Exception):
    """La consulta OCI no pudo completarse de forma fiable."""


_AUTH_URLS = {
    "ghcr.io": "https://ghcr.io/token?service=ghcr.io&scope=repository:{repo}:pull",
    "quay.io": "https://quay.io/v2/auth?service=quay.io&scope=repository:{repo}:pull",
    "lscr.io": "https://ghcr.io/token?service=ghcr.io&scope=repository:{repo}:pull",
}

REGISTROS_OCI_PERMITIDOS = frozenset(_AUTH_URLS)
_COMPONENTE_REPOSITORIO = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")

_MANIFEST_ACCEPT = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)

_MAX_PAGINAS = 100


def validar_identificador_oci(identificador: str) -> tuple[str, str]:
    """Valida y separa un identificador OCI de un registro permitido."""
    partes = identificador.split("/", 1)
    if len(partes) != 2:
        raise ValueError("Un identificador OCI debe incluir registro y repositorio")

    host, repositorio = partes
    if host not in REGISTROS_OCI_PERMITIDOS:
        raise ValueError("El registro OCI no está permitido")

    componentes = repositorio.split("/")
    if not componentes or any(
        not _COMPONENTE_REPOSITORIO.fullmatch(c) for c in componentes
    ):
        raise ValueError("El repositorio OCI tiene un formato inválido")

    return host, repositorio


def es_identificador_oci(identificador: str) -> bool:
    try:
        validar_identificador_oci(identificador)
    except ValueError:
        return False
    return True


async def validar_destino_oci(host: str) -> None:
    """Impide conexiones OCI a destinos no globales, incluso tras DNS."""
    if host not in REGISTROS_OCI_PERMITIDOS:
        raise ValueError("El registro OCI no está permitido")

    try:
        resultados = await asyncio.to_thread(
            socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM
        )
    except socket.gaierror as error:
        raise ValueError("No se pudo resolver el registro OCI") from error

    direcciones = {resultado[4][0] for resultado in resultados}
    if not direcciones:
        raise ValueError("El registro OCI no devolvió direcciones")

    for direccion in direcciones:
        try:
            ip = ipaddress.ip_address(direccion)
        except ValueError as error:
            raise ValueError("El registro OCI devolvió una dirección inválida") from error

        if not ip.is_global:
            raise ValueError("El registro OCI resolvió a una red no permitida")


async def _obtener_token(host: str, repo: str) -> str | None:
    plantilla = _AUTH_URLS.get(host)
    if not plantilla:
        return None

    url = plantilla.format(repo=repo)

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.get(url, timeout=10.0)

            if resp.status_code == 200:
                token = resp.json().get("token")
                if token:
                    return token

                logger.error(
                    "OCI diagnóstico: autenticación sin token host=%s repo=%s",
                    host, repo,
                )
                return None

            logger.warning(
                "OCI diagnóstico: autenticación HTTP %s host=%s repo=%s",
                resp.status_code, host, repo,
            )

        except Exception as error:
            logger.error(
                "OCI diagnóstico: error de autenticación host=%s repo=%s tipo=%s",
                host, repo, type(error).__name__,
            )

    return None


def _validar_url_paginacion(url: str, host: str) -> None:
    """Impide que un enlace de paginación desvíe la petición a otro host."""
    partes = urlsplit(url)

    if (
        partes.scheme != "https"
        or partes.hostname != host
        or partes.username is not None
        or partes.password is not None
        or partes.port not in (None, 443)
    ):
        raise OCIConsultaError(
            f"Enlace de paginación OCI no permitido para {host}"
        )


async def obtener_digest_tag(identificador: str, tag: str) -> str | None:
    host, repo = validar_identificador_oci(identificador)
    await validar_destino_oci(host)

    token = await _obtener_token(host, repo)
    headers = {"Accept": _MANIFEST_ACCEPT}

    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = f"https://{host}/v2/{repo}/manifests/{tag}"

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.head(url, headers=headers, timeout=10.0)

            if resp.status_code == 200:
                return resp.headers.get("Docker-Content-Digest")

            logger.warning(
                "OCI diagnóstico: digest HTTP %s registro=%s repositorio=%s tag=%s",
                resp.status_code, host, repo, tag,
            )

        except Exception as error:
            logger.error(
                "OCI diagnóstico: error digest registro=%s repositorio=%s "
                "tipo=%s",
                host, repo, type(error).__name__,
            )

    return None


async def obtener_tags(identificador: str, limite: int = 50) -> list[str]:
    """
    Obtiene las etiquetas OCI.

    Solo devuelve etiquetas si toda la paginación se ha completado.
    Cualquier error HTTP, ciclo o límite de páginas provoca un error explícito.
    """
    host, repo = validar_identificador_oci(identificador)
    await validar_destino_oci(host)

    token = await _obtener_token(host, repo)
    headers = {}

    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = f"https://{host}/v2/{repo}/tags/list?n={limite}"
    tags = []
    urls_visitadas = set()
    paginas = 0

    async with httpx.AsyncClient() as client:
        try:
            while url:
                if url in urls_visitadas:
                    raise OCIConsultaError(
                        f"Paginación OCI repetida en {host}/{repo}"
                    )

                if paginas >= _MAX_PAGINAS:
                    raise OCIConsultaError(
                        f"Límite de {_MAX_PAGINAS} páginas OCI superado "
                        f"en {host}/{repo}"
                    )

                _validar_url_paginacion(url, host)
                urls_visitadas.add(url)
                paginas += 1

                resp = await client.get(url, headers=headers, timeout=10.0)

                logger.info(
                    "OCI diagnóstico: tags página=%d HTTP=%s registro=%s "
                    "repositorio=%s",
                    paginas, resp.status_code, host, repo,
                )

                if resp.status_code != 200:
                    raise OCIConsultaError(
                        f"HTTP {resp.status_code} consultando etiquetas "
                        f"de {host}/{repo}, página {paginas}"
                    )

                contenido = resp.json()
                etiquetas_pagina = contenido.get("tags") or []

                if not isinstance(etiquetas_pagina, list):
                    raise OCIConsultaError(
                        f"Respuesta de etiquetas inválida en {host}/{repo}"
                    )

                tags.extend(
                    etiqueta
                    for etiqueta in etiquetas_pagina
                    if isinstance(etiqueta, str)
                )

                siguiente = None
                link = resp.headers.get("Link", "")

                for enlace in link.split(","):
                    if 'rel="next"' in enlace:
                        inicio = enlace.find("<")
                        fin = enlace.find(">", inicio + 1)

                        if inicio != -1 and fin != -1:
                            siguiente = enlace[inicio + 1:fin]

                        break

                if siguiente:
                    if siguiente.startswith("/"):
                        url = f"https://{host}{siguiente}"
                    else:
                        url = siguiente
                else:
                    url = None

        except OCIConsultaError:
            logger.error(
                "OCI diagnóstico: consulta incompleta registro=%s "
                "repositorio=%s páginas=%d etiquetas_parciales=%d",
                host, repo, paginas, len(tags),
            )
            raise

        except Exception as error:
            logger.error(
                "OCI diagnóstico: error listando etiquetas registro=%s "
                "repositorio=%s páginas=%d tipo=%s",
                host, repo, paginas, type(error).__name__,
            )
            raise OCIConsultaError(
                f"No se pudo completar la consulta de etiquetas "
                f"de {host}/{repo}"
            ) from error

    logger.info(
        "OCI diagnóstico: consulta completa registro=%s repositorio=%s "
        "páginas=%d etiquetas=%d",
        host, repo, paginas, len(tags),
    )

    return tags


async def obtener_version_immich() -> str | None:
    """
    Obtiene la versión estable publicada por Immich en GHCR.

    None significa que el manifiesto respondió correctamente, pero no
    contenía la anotación de versión. Los errores HTTP provocan excepción.
    """
    host = "ghcr.io"
    repo = "immich-app/immich-server"
    tag = "release"

    await validar_destino_oci(host)
    token = await _obtener_token(host, repo)

    headers = {"Accept": "application/vnd.oci.image.index.v1+json"}

    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = f"https://{host}/v2/{repo}/manifests/{tag}"

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.get(url, headers=headers, timeout=10.0)

            logger.info(
                "OCI diagnóstico: manifiesto release HTTP=%s "
                "registro=%s repositorio=%s",
                resp.status_code, host, repo,
            )

            if resp.status_code != 200:
                raise OCIConsultaError(
                    f"HTTP {resp.status_code} consultando "
                    f"el manifiesto release de Immich"
                )

            annotations = resp.json().get("annotations") or {}
            version = annotations.get("org.opencontainers.image.version")

            if not version:
                logger.warning(
                    "OCI diagnóstico: manifiesto release válido sin "
                    "anotación de versión de Immich"
                )
                return None

            logger.info(
                "OCI diagnóstico: versión Immich obtenida de release=%s",
                version,
            )
            return version

        except OCIConsultaError:
            raise

        except Exception as error:
            logger.error(
                "OCI diagnóstico: error leyendo manifiesto Immich tipo=%s",
                type(error).__name__,
            )
            raise OCIConsultaError(
                "No se pudo interpretar el manifiesto release de Immich"
            ) from error


async def resolver_version_mas_reciente(
    identificador: str,
    modo: str,
    patron_sufijo: str | None,
) -> str | None:
    """Resuelve la versión más reciente sin aceptar consultas incompletas."""

    if (
        identificador == "ghcr.io/immich-app/immich-server"
        and modo in ("semver", "semver_suffix")
    ):
        version = await obtener_version_immich()

        if version:
            return version

        # Solo se llega aquí si el manifiesto respondió HTTP 200,
        # pero no contenía la anotación de versión.

    tags = await obtener_tags(identificador)

    if not tags:
        logger.warning(
            "OCI diagnóstico: consulta completa sin etiquetas identificador=%s",
            identificador,
        )
        return None

    if modo in ("semver", "semver_suffix"):
        version = ve.elegir_mejor_semver(tags, patron_sufijo)
    elif modo == "date":
        version = ve.elegir_mejor_fecha(tags)
    else:
        version = None

    logger.info(
        "OCI diagnóstico: versión resuelta identificador=%s modo=%s "
        "versión=%s",
        identificador, modo, version or "sin versión válida",
    )

    return version
