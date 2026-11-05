import base64
import importlib
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock, patch

from fastapi.staticfiles import StaticFiles as RealStaticFiles
from fastapi.testclient import TestClient


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def static_files_sin_directorio_local(*args, **kwargs):
    kwargs["check_dir"] = False
    return RealStaticFiles(*args, **kwargs)


def cabecera_basic():
    valor = base64.b64encode(b"pulse:prueba-segura").decode()
    return {"Authorization": f"Basic {valor}"}


class StateConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.directorio_temporal = tempfile.TemporaryDirectory()
        self.json_path = Path(self.directorio_temporal.name) / "servicios.json"
        self.json_path.write_text(json.dumps({
            "configuracion_global": {
                "intervalo_minutos": 30,
                "hora_inicio": 0,
                "hora_fin": 23,
                "github_token": None,
            },
            "servicios": [],
        }))

        with patch.dict(os.environ, {
            "PULSE_AUTH_USER": "pulse",
            "PULSE_AUTH_PASSWORD": "prueba-segura",
        }, clear=False), patch(
            "fastapi.staticfiles.StaticFiles",
            static_files_sin_directorio_local,
        ):
            sys.modules.pop("main", None)
            self.main = importlib.import_module("main")

        self.main.TEMPLATES_DIR = str(PROJECT_ROOT / "templates")
        self.main.JSON_PATH = str(self.json_path)

    def tearDown(self):
        self.directorio_temporal.cleanup()
        sys.modules.pop("main", None)

    @staticmethod
    def payload(nombre):
        return {
            "nombre": nombre,
            "tipo": "docker",
            "identificador": "nginx",
            "version_instalada": "1.27",
        }

    def peticiones_simultaneas(self, client, nombres):
        barrera = Barrier(len(nombres))

        def enviar(nombre):
            barrera.wait()
            return client.post(
                "/api/add-service",
                headers=cabecera_basic(),
                json=self.payload(nombre),
            )

        with ThreadPoolExecutor(max_workers=len(nombres)) as executor:
            return list(executor.map(enviar, nombres))

    def leer_servicios(self):
        datos = json.loads(self.json_path.read_text())
        return datos["servicios"]

    def test_dos_altas_simultaneas_con_nombres_distintos_no_pierden_datos(self):
        with TestClient(self.main.app) as client:
            respuestas = self.peticiones_simultaneas(
                client,
                ["servicio_alpha", "servicio_beta"],
            )

        self.assertEqual([r.status_code for r in respuestas], [200, 200])
        nombres = {s["nombre"] for s in self.leer_servicios()}
        self.assertEqual(nombres, {"servicio_alpha", "servicio_beta"})

    def test_dos_altas_simultaneas_con_mismo_nombre_no_crean_duplicados(self):
        with TestClient(self.main.app) as client:
            respuestas = self.peticiones_simultaneas(
                client,
                ["servicio_repetido", "servicio_repetido"],
            )

        codigos = sorted(r.status_code for r in respuestas)
        self.assertEqual(codigos, [200, 409])

        servicios = self.leer_servicios()
        self.assertEqual(len(servicios), 1)
        self.assertEqual(servicios[0]["nombre"], "servicio_repetido")


    def test_import_docker_evita_duplicados_sin_distinguir_mayusculas(self):
        datos = json.loads(self.json_path.read_text())
        datos["servicios"] = [{"nombre": "immich_server"}]
        self.json_path.write_text(json.dumps(datos))

        contenedores = [
            {"nombre": "IMMICH_SERVER", "identificador": "nginx", "tag": "1.27"},
            {"nombre": "otro_servicio", "identificador": "nginx", "tag": "1.27"},
            {"nombre": "OTRO_SERVICIO", "identificador": "nginx", "tag": "1.27"},
        ]

        with patch.object(
            self.main.docker_socket,
            "obtener_propia_imagen",
            new_callable=AsyncMock,
            return_value=None,
        ), patch.object(
            self.main.docker_socket,
            "listar_contenedores",
            new_callable=AsyncMock,
            return_value=contenedores,
        ):
            with TestClient(self.main.app) as client:
                respuesta = client.post(
                    "/api/import-docker",
                    headers=cabecera_basic(),
                )

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.json()["nuevos"], 1)

        nombres = [s["nombre"].casefold() for s in self.leer_servicios()]
        self.assertEqual(nombres.count("immich_server"), 1)
        self.assertEqual(nombres.count("otro_servicio"), 1)
        self.assertEqual(len(nombres), 2)


if __name__ == "__main__":
    unittest.main()
