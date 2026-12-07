#!/usr/bin/env python3
"""Receptor de webhook do WhatsApp Business — DM Serralheria Artística.

Só recebe e grava as mensagens que a Meta envia. Não envia nada sozinho:
o envio continua sendo feito pela Muse, sob comando, via Graph API.

Configuração — tudo por variável de ambiente, nunca fixo no código:
  VERIFY_TOKEN  token inventado por você, o mesmo que será colado na Meta
  APP_SECRET    app secret do app DM SERRALHERIA - MUSE (no cofre, nunca no chat)
  PORT          porta local (padrão: 8000)
  EVENTS_FILE   arquivo JSONL dos eventos (padrão: events.jsonl, ao lado deste arquivo)

Como rodar:
  VERIFY_TOKEN=SEU_TOKEN APP_SECRET=SEU_SECRET python3 server.py

Endpoints:
  GET  /webhook  verificação da Meta (handshake)
  POST /webhook  eventos da Meta (messages / statuses)
  GET  /health   só para checar se o servidor está no ar
"""

import hashlib
import hmac
import json
import os
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EVENTS_FILE = os.environ.get("EVENTS_FILE") or os.path.join(BASE_DIR, "events.jsonl")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load_seen() -> set:
    """Carrega os wamids já gravados, para não processar o mesmo duas vezes."""
    seen = set()
    try:
        with open(EVENTS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = item.get("chave_idempotencia") or item.get("wamid")
                if key:
                    seen.add(key)
    except FileNotFoundError:
        pass
    return seen


SEEN = _load_seen()


def _append_event(record: dict) -> None:
    os.makedirs(os.path.dirname(EVENTS_FILE) or ".", exist_ok=True)
    with open(EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _msg_timestamp(ts) -> str:
    """Converte o timestamp da Meta (segundos, string) para ISO UTC."""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError):
        return ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # log simples, sem corpo de mensagem
        sys.stdout.write("%s - %s\n" % (self.address_string(), fmt % args))
        sys.stdout.flush()

    def _send_text(self, status: int, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if parsed.path != "/webhook":
            self._send_text(404, "not found")
            return

        # Handshake da Meta: GET ?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...
        query = parse_qs(parsed.query)
        mode = query.get("hub.mode", [""])[0]
        token = query.get("hub.verify_token", [""])[0]
        challenge = query.get("hub.challenge", [""])[0]
        verify_token = os.environ.get("VERIFY_TOKEN", "")

        if mode == "subscribe" and verify_token and token and hmac.compare_digest(token, verify_token) and challenge:
            # Responder 200 com o challenge exatamente como veio.
            self._send_text(200, challenge)
            return
        self._send_text(403, "verification failed")

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/webhook":
            self._send_text(404, "not found")
            return

        app_secret = os.environ.get("APP_SECRET", "")
        if not app_secret:
            self._send_json(403, {"error": "APP_SECRET nao configurado no servidor"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""

        # Validar X-Hub-Signature-256: sha256=<hex do HMAC-SHA256 do corpo cru>
        signature = self.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(
            app_secret.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        if not signature or not hmac.compare_digest(signature, expected):
            self._send_json(403, {"error": "assinatura invalida"})
            return

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "corpo nao e JSON"})
            return

        received = 0
        duplicates = 0

        for entry in payload.get("entry", []) or []:
            for change in entry.get("changes", []) or []:
                value = change.get("value", {}) or {}

                for msg in value.get("messages", []) or []:
                    wamid = msg.get("id", "")
                    key = f"msg:{wamid}" if wamid else ""
                    if key and key in SEEN:
                        duplicates += 1
                        continue
                    texto = ""
                    if msg.get("type") == "text":
                        texto = (msg.get("text") or {}).get("body", "")
                    record = {
                        "received_at": _now_iso(),
                        "evento": "message",
                        "wamid": wamid,
                        "chave_idempotencia": key,
                        "telefone": msg.get("from", ""),
                        "texto": texto,
                        "tipo": msg.get("type", ""),
                        "hora_mensagem": _msg_timestamp(msg.get("timestamp")),
                        "raw": msg,
                    }
                    _append_event(record)
                    if key:
                        SEEN.add(key)
                    received += 1

                for st in value.get("statuses", []) or []:
                    sid = st.get("id", "")
                    key = f"status:{sid}" if sid else ""
                    if key and key in SEEN:
                        duplicates += 1
                        continue
                    record = {
                        "received_at": _now_iso(),
                        "evento": "status",
                        "wamid": sid,
                        "chave_idempotencia": key,
                        "telefone": st.get("recipient_id", ""),
                        "texto": "",
                        "tipo": "status",
                        "hora_mensagem": _msg_timestamp(st.get("timestamp")),
                        "status": st.get("status", ""),
                        "raw": st,
                    }
                    _append_event(record)
                    if key:
                        SEEN.add(key)
                    received += 1

        # Responder 200 rápido — a Meta retenta se demorar.
        self._send_json(200, {"status": "ok", "received": received, "duplicates": duplicates})


def main() -> None:
    port = int(os.environ.get("PORT", "8000"))
    if not os.environ.get("VERIFY_TOKEN"):
        print("AVISO: VERIFY_TOKEN nao configurado — o handshake da Meta vai falhar.", flush=True)
    if not os.environ.get("APP_SECRET"):
        print("AVISO: APP_SECRET nao configurado — POSTs serao recusados.", flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Webhook ouvindo na porta {port} — eventos em {EVENTS_FILE}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
