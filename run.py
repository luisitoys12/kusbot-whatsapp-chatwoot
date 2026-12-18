"""Arranque de KusBot para Easypanel.

Levanta uvicorn en el puerto principal (PORT, por defecto 8000) y, si el sistema
lo permite, tambien en el puerto extra (EXTRA_PORT, por defecto 80). Asi el
dominio de Easypanel funciona tanto si apunta al 8000 como si quedo apuntando
al 80 de la version anterior. Si el puerto extra no se puede abrir (por ejemplo
en local sin privilegios), el servicio sigue funcionando solo con PORT.
"""

import logging
import os
import socket
import sys

import uvicorn

logger = logging.getLogger("kusbot.run")


def _read_port(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
    except ValueError:
        logger.warning("Valor invalido para %s=%r; uso %s", name, raw, default)
        return default
    if not 1 <= port <= 65535:
        logger.warning("Puerto fuera de rango para %s=%r; uso %s", name, raw, default)
        return default
    return port


def _open_socket(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", port))
        sock.listen(2048)
    except OSError:
        sock.close()
        raise
    return sock


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    primary = _read_port("PORT", 8000)

    ports = [primary]
    # Permite desactivar el puerto extra con EXTRA_PORT="" (vacio).
    extra_raw = os.getenv("EXTRA_PORT", "80")
    if extra_raw is not None and extra_raw.strip() != "":
        extra = _read_port("EXTRA_PORT", 80)
        if extra not in ports:
            ports.append(extra)

    sockets = []
    bound_ports = []
    for index, port in enumerate(ports):
        try:
            sockets.append(_open_socket(port))
            bound_ports.append(port)
        except OSError as exc:
            if index == 0:
                logger.error("No se pudo abrir el puerto principal %s: %s", port, exc)
                raise SystemExit(1)
            logger.warning(
                "No se pudo abrir el puerto extra %s (%s); el servicio sigue en %s",
                port,
                exc,
                primary,
            )

    for port in bound_ports:
        logger.info("KusBot escuchando en 0.0.0.0:%s", port)

    config = uvicorn.Config(
        "main:app",
        host="0.0.0.0",
        port=primary,
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "*"),
    )
    server = uvicorn.Server(config)
    server.run(sockets=sockets)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
