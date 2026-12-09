#!/usr/bin/env python3
"""Receptor de webhook do WhatsApp Business — DM Serralheria Artística.

Recebe as mensagens que a Meta envia, grava em events.jsonl e envia a
primeira resposta automática (rascunhos aprovados pelo David em 09/12/2026).
A primeira resposta é só a abertura: a conversa de acompanhamento — as
próximas perguntas e a coleta das informações do cliente e do trabalho —
é feita pela Muse, lendo os eventos gravados.

A abordagem da conversa é acolhedora e vendedora: entender o cliente,
fazer ele falar mais sobre o que precisa e ajudar a vender, passando a
posição de uma empresa que se preocupa com o cliente e com o projeto.

Configuração — tudo por variável de ambiente, nunca fixo no código:
  VERIFY_TOKEN    token inventado por você, o mesmo que será colado na Meta
  APP_SECRET      app secret do app DM SERRALHERIA - MUSE (no cofre, nunca no chat)
  WHATSAPP_TOKEN  token do System User muse-dm, para enviar as respostas
                  (no cofre / no Render; sem ele, o servidor só grava)
  PORT            porta local (padrão: 8000)
  EVENTS_FILE     arquivo JSONL dos eventos (padrão: events.jsonl, ao lado deste arquivo)

Como rodar:
  VERIFY_TOKEN=SEU_TOKEN APP_SECRET=SEU_SECRET WHATSAPP_TOKEN=SEU_TOKEN_WA python3 server.py

Endpoints:
  GET  /webhook  verificação da Meta (handshake)
  POST /webhook  eventos da Meta (messages / statuses)
  GET  /health   só para checar se o servidor está no ar
"""

import hashlib
import hmac
import json
import os
import re
import sys
import threading
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EVENTS_FILE = os.environ.get("EVENTS_FILE") or os.path.join(BASE_DIR, "events.jsonl")
REPLIED_FILE = os.path.join(os.path.dirname(EVENTS_FILE) or ".", "replied.json")

# Graph API v22.0 — número da DM (Phone Number ID 977733069522343).
GRAPH_API_URL = "https://graph.facebook.com/v22.0/977733069522343/messages"

# Hora de São Paulo com offset fixo UTC-3 (sem horário de verão desde 2019).
SAO_PAULO_OFFSET = timezone(timedelta(hours=-3))

# Rascunhos aprovados pelo David em 09/12/2026 — textos exatos, não mudar.
RASCUNHOS = {
    "dentro_horario": (
        "Oi, tudo bem? Aqui é da DM Serralheria Artística. Pode me contar o que "
        "você precisa? Se já tiver foto do local ou as medidas, pode mandar aqui "
        "que já deixo tudo anotado."
    ),
    "fora_horario": (
        "Oi, tudo bem? Aqui é da DM Serralheria Artística. Nosso horário é de "
        "segunda a quinta das 8h às 17h e sexta das 8h às 16h, mas pode me contar "
        "aqui o que você precisa que já deixo tudo anotado para a gente te "
        "retornar no próximo horário. Se puder, manda foto do local e as medidas."
    ),
    "preco": (
        "Consigo te passar certinho depois que o David ver as informações do "
        "trabalho, porque o valor depende do material e da logística da "
        "instalação. Me conta o que precisa e o local, com foto e medidas se "
        "tiver, que já deixo tudo pronto para ele fechar o valor para você."
    ),
    "fim_semana": (
        "Pode me contar o que precisa que já deixo tudo anotado. Atendimento de "
        "fim de semana a gente confirma com o David, tá? Me manda foto do local, "
        "medidas e o melhor horário para você."
    ),
}

# Tipos de mensagem que recebem resposta automática: texto e mídia.
MEDIA_TYPES = {"image", "audio", "video", "document"}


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


# ---------------------------------------------------------------------------
# Resposta automática
# ---------------------------------------------------------------------------

_PALAVRAS_PRECO = re.compile(r"\b(precos?|valor(es)?|quanto|custa|custo|orcamentos?)\b")


def _sem_acento(texto: str) -> str:
    """Minúsculas e sem acento, para comparar as palavras de preço."""
    return "".join(
        c for c in unicodedata.normalize("NFD", texto or "")
        if unicodedata.category(c) != "Mn"
    ).lower()


def _data_hora_mensagem(msg: dict) -> datetime:
    """Hora da mensagem em São Paulo (offset fixo UTC-3)."""
    try:
        dt = datetime.fromtimestamp(int(msg.get("timestamp")), tz=timezone.utc)
    except (TypeError, ValueError):
        dt = datetime.now(timezone.utc)
    return dt.astimezone(SAO_PAULO_OFFSET)


def _dentro_do_horario(dt_sp: datetime) -> bool:
    """Horário de funcionamento: seg–qui 08:00–17:00, sex 08:00–16:00."""
    dia = dt_sp.weekday()  # 0=segunda ... 6=domingo
    if dia >= 5:
        return False
    if dia == 4:  # sexta
        return 8 <= dt_sp.hour < 16
    return 8 <= dt_sp.hour < 17


def _escolher_rascunho(texto: str, dt_sp: datetime) -> str:
    """Chave do rascunho, nesta prioridade: preço > fim de semana > fora do
    horário > dentro do horário."""
    if _PALAVRAS_PRECO.search(_sem_acento(texto)):
        return "preco"
    if dt_sp.weekday() >= 5:
        return "fim_semana"
    if not _dentro_do_horario(dt_sp):
        return "fora_horario"
    return "dentro_horario"


def _load_replied() -> dict:
    """Carrega {telefone: última_resposta_iso} de replied.json."""
    try:
        with open(REPLIED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


REPLIED = _load_replied()
_REPLIED_LOCK = threading.Lock()


def _save_replied() -> None:
    with _REPLIED_LOCK:
        tmp = REPLIED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(REPLIED, f, ensure_ascii=False)
        os.replace(tmp, REPLIED_FILE)


def _ja_respondeu(telefone: str) -> bool:
    """True se o remetente já recebeu resposta automática há menos de 24h."""
    ultimo = REPLIED.get(telefone)
    if not ultimo:
        return False
    try:
        dt = datetime.fromisoformat(ultimo.replace("Z", "+00:00"))
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - dt) < timedelta(hours=24)


def _marcar_respondido(telefone: str) -> None:
    REPLIED[telefone] = _now_iso()
    _save_replied()


def _enviar_texto_whatsapp(telefone: str, corpo: str):
    """Envia um texto pela Graph API. Retorna (ok, id_da_mensagem_ou_erro)."""
    token = os.environ.get("WHATSAPP_TOKEN", "")
    if not token:
        return False, "WHATSAPP_TOKEN nao configurado"
    payload = json.dumps({
        "messaging_product": "whatsapp",
        "to": telefone,
        "type": "text",
        "text": {"body": corpo},
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        GRAPH_API_URL,
        data=payload,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            msgs = data.get("messages") or []
            return True, (msgs[0].get("id", "") if msgs else "")
    except urllib.error.HTTPError as e:
        try:
            detalhe = e.read().decode("utf-8", "replace")
        except Exception:
            detalhe = ""
        return False, f"HTTP {e.code}: {detalhe}"
    except Exception as e:  # timeout, DNS, rede...
        return False, f"{type(e).__name__}: {e}"


def _responder_automatico(wamid: str, telefone: str, texto: str, tipo: str,
                          dt_sp: datetime) -> None:
    """Envia a primeira resposta automática — no máximo 1 por remetente a
    cada 24h. Se o envio falhar, não marca o remetente: a próxima mensagem
    dele tenta de novo. Cada tentativa é registrada no events.jsonl."""
    if not telefone or not wamid:
        return
    if tipo != "text" and tipo not in MEDIA_TYPES:
        return
    if _ja_respondeu(telefone):
        print(f"Sem resposta automatica para {telefone}: ja respondeu ha menos de 24h.",
              flush=True)
        return
    chave = _escolher_rascunho(texto, dt_sp)
    corpo = RASCUNHOS[chave]
    token = os.environ.get("WHATSAPP_TOKEN", "")
    if not token:
        print("AVISO: WHATSAPP_TOKEN nao configurado — mensagem gravada sem "
              "resposta automatica.", flush=True)
        return
    ok, resultado = _enviar_texto_whatsapp(telefone, corpo)
    _append_event({
        "received_at": _now_iso(),
        "evento": "auto_reply",
        "wamid": wamid,
        "chave_idempotencia": f"reply:{wamid}",
        "telefone": telefone,
        "texto": corpo,
        "tipo": "auto_reply",
        "rascunho": chave,
        "envio_ok": ok,
        "message_id": resultado if ok else "",
        "erro": "" if ok else resultado,
    })
    if ok:
        _marcar_respondido(telefone)
        print(f"Resposta automatica enviada para {telefone} (rascunho {chave}).",
              flush=True)
    else:
        print(f"FALHA ao enviar resposta automatica para {telefone}: {resultado}",
              flush=True)


# ---------------------------------------------------------------------------
# Servidor HTTP
# ---------------------------------------------------------------------------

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
                    # Primeira resposta automática (texto ou mídia, 1 por
                    # remetente a cada 24h). Envio com timeout curto, antes
                    # do 200 — se falhar, o evento já está gravado.
                    _responder_automatico(
                        wamid, msg.get("from", ""), texto, msg.get("type", ""),
                        _data_hora_mensagem(msg),
                    )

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
    if not os.environ.get("WHATSAPP_TOKEN"):
        print("AVISO: WHATSAPP_TOKEN nao configurado — respostas automaticas "
              "desativadas (eventos continuam sendo gravados).", flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Webhook ouvindo na porta {port} — eventos em {EVENTS_FILE}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
