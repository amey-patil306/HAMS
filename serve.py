"""Production server (Waitress: runs natively on Windows and Linux).

It listens on 127.0.0.1 only; Caddy in front of it provides HTTPS on the LAN.
Never expose this port directly - passwords would cross the network unencrypted (G1).
"""
import logging
import os

from waitress import serve

from wsgi import app

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    host = os.environ.get("HAMS_BIND_HOST", "127.0.0.1")
    port = int(os.environ.get("HAMS_BIND_PORT", "8000"))
    threads = int(os.environ.get("HAMS_THREADS", "16"))
    # X-Forwarded-* headers from Caddy are handled by ProxyFix inside the app (HAMS_PROXY_COUNT).
    serve(app, host=host, port=port, threads=threads, ident="HAMS", connection_limit=200,
          channel_timeout=60, max_request_body_size=12 * 1024 * 1024)
