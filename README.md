# Webhook do WhatsApp — DM Serralheria Artística

Receptor simples, só em Python padrão (sem instalar nada), para a Meta entregar as mensagens dos clientes. Ele **só recebe e grava** — não envia nada sozinho. O envio continua pela Muse, sob comando.

## Arquivos

- `server.py` — o servidor. Endpoints: `GET /webhook` (verificação da Meta), `POST /webhook` (mensagens), `GET /health`.
- `events.jsonl` — criado na primeira mensagem recebida. Cada linha é um evento: `received_at`, `wamid`, `telefone`, `texto`, `tipo`, `hora_mensagem` e o `raw` original. O mesmo `wamid` não é gravado duas vezes (a Meta pode reenviar).

## Variáveis de ambiente

Nunca coloque token ou segredo no código, no chat ou neste arquivo. Guarde no cofre e configure na hospedagem:

- `VERIFY_TOKEN` — uma frase inventada por você (ex.: gerada aleatória). É o mesmo valor colado na Meta.
- `APP_SECRET` — o app secret do app DM SERRALHERIA - MUSE.
- `PORT` — opcional, padrão `8000`.
- `EVENTS_FILE` — opcional, padrão `events.jsonl` ao lado do `server.py`.

## Testar local

```bash
cd webhook-receiver
VERIFY_TOKEN=teste123 APP_SECRET=segredo-teste python3 server.py
```

Em outro terminal:

```bash
# 1. Saúde
curl -s http://localhost:8000/health

# 2. Handshake — tem que devolver o challenge
curl -s "http://localhost:8000/webhook?hub.mode=subscribe&hub.verify_token=teste123&hub.challenge=ABC123"

# 3. Handshake com token errado — tem que dar 403
curl -s -o /dev/null -w "%{http_code}\n" "http://localhost:8000/webhook?hub.mode=subscribe&hub.verify_token=errado&hub.challenge=ABC123"

# 4. POST com assinatura válida (troque o corpo e o segredo conforme o teste)
BODY='{"object":"whatsapp_business_account","entry":[{"changes":[{"value":{"messages":[{"id":"wamid.TESTE1","from":"5511999999999","timestamp":"1796660000","type":"text","text":{"body":"Olá"}}]}}]}]}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "segredo-teste" | sed 's/^.* //')
curl -s -X POST http://localhost:8000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: sha256=$SIG" \
  -d "$BODY"

# 5. Repetir o passo 4 — o segundo POST tem que voltar com "duplicates": 1
# 6. POST com assinatura errada — tem que dar 403
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://localhost:8000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: sha256=0000" \
  -d "$BODY"

# Ver o que foi gravado:
cat events.jsonl
```

## Hospedar

Precisa de um endereço público **HTTPS com certificado válido**, sem redirecionamento — a Meta não segue redirect. Opções simples:

- **Render** — Web Service, Python, comando `python3 server.py`, variável `PORT` é dada pelo Render (o código já lê `PORT`).
- **Fly.io** — `fly launch` com um `Dockerfile` simples (`FROM python:3.12-slim`, copiar `server.py`, `CMD ["python3", "server.py"]`).
- **Cloud Run (Google)** — empacotar o mesmo `server.py` num container; a porta vem em `PORT`.

Em qualquer uma: configure `VERIFY_TOKEN` e `APP_SECRET` no painel da hospedagem, nunca no código. A URL final fica assim:

```
https://SEU-DOMINIO/webhook
```

Não invente domínio aqui — use o que a hospedagem te der (ou seu domínio próprio).

## Depois que o servidor estiver no ar — passos na Meta

Feitos pelo David, com a Muse guiando. **Não mexa em nada antes de resolver o "Business Agent"** (hoje é o único inscrito no número; se a Muse entrar e ele também responder, o cliente recebe resposta duplicada).

1. No app DM SERRALHERIA - MUSE → WhatsApp → Configuration: colar a callback URL `https://SEU-DOMINIO/webhook` + o `VERIFY_TOKEN` → **Verify and save** (a Meta testa o handshake na hora).
2. Assinar o campo **messages**.
3. Confirmar o app **Live** — em Development o webhook de produção pode não chegar.
4. Inscrever o app: `POST /675825356780805/subscribed_apps` e conferir com `GET /675825356780805/subscribed_apps` que só a Muse está inscrita — depois de resolver o "Business Agent".
5. Forma de pagamento no WhatsApp Manager, se quiser responder fora da janela de 24h com template. Sem ela, só texto livre dentro de 24h da mensagem do cliente.

## Teste controlado

David manda uma mensagem do próprio celular para +55 11 95461-7671 → conferir se chegou em `events.jsonl`, se foi registrada uma só vez, e só depois abrir para clientes reais. Se duplicar ou não chegar, desligar e voltar ao modo provisório (David encaminha a mensagem, Muse redige, David aprova, Muse envia).
