# ================================================================
# [REDE] Servidor Central de Chamados - Indústria T.I (versão 2.0)
# ================================================================
#  • Recebe JSON assinado (HMAC)
#  • Armazena em fila SQLite (com WAL mode)
#  • Worker processa apenas serviços com status True (health check)
#  • Retentativas automáticas com request ID
#  • Idempotência via banco local (sem busca no GLPI)
#  • Endpoint /api/status com status dos serviços
#  • Health check inteligente (sem spam)
#  • Logs com rotação automática e mensagens claras
#  • Configurações via variáveis de ambiente
# ================================================================

import os
import hmac
import hashlib
import json
import threading
import time
import sqlite3
import requests
import logging
from logging.handlers import RotatingFileHandler
import uuid
import re
from datetime import datetime
from flask import Flask, request, jsonify
from flask_socketio import SocketIO

# ------------------------------------------------------------
# [SEGURANCA] CONFIGURAÇÕES VIA VARIÁVEIS DE AMBIENTE
# ------------------------------------------------------------
SHARED_SECRET = os.environ.get("SHARED_SECRET", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
GLPI_URL = os.environ.get("GLPI_URL", "")
GLPI_USER_TOKEN = os.environ.get("GLPI_USER_TOKEN", "")
GLPI_APP_TOKEN = os.environ.get("GLPI_APP_TOKEN", "")
DB_PATH = os.environ.get("DB_PATH", "queue.db")
MAX_PAYLOAD_SIZE = int(os.environ.get("MAX_PAYLOAD_SIZE", 10 * 1024))
REQUIRED_FIELDS = ["SDED", "USUARIO", "HOSTNAME", "DATA", "HORA"]
DEBUG = os.environ.get("DEBUG", "").lower() == "true"

if not SHARED_SECRET:
    raise ValueError("SHARED_SECRET não definido. O servidor não pode iniciar.")

# ------------------------------------------------------------
# [COMPONENTE] LOGS - Configuração com mensagens claras
# ------------------------------------------------------------
log_formatter = logging.Formatter(
    "[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%d/%m/%Y %H:%M:%S"
)

file_handler = RotatingFileHandler("server.log", maxBytes=10*1024*1024, backupCount=5, encoding='utf-8')
file_handler.setFormatter(log_formatter)

root_logger = logging.getLogger()
root_logger.setLevel(logging.DEBUG if DEBUG else logging.INFO)
root_logger.addHandler(file_handler)

app_logger = logging.getLogger('app')
app_logger.setLevel(logging.DEBUG if DEBUG else logging.INFO)
app_logger.propagate = True

# Configura loggers de bibliotecas para não poluir
logging.getLogger('requests').setLevel(logging.WARNING)
logging.getLogger('urllib3').setLevel(logging.WARNING)
logging.getLogger('werkzeug').setLevel(logging.WARNING)

app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*", logger=False, engineio_logger=False)

# ------------------------------------------------------------
# [GLOBAL] VARIÁVEIS GLOBAIS PARA STATUS DOS SERVIÇOS (cache do health check)
# ------------------------------------------------------------
last_telegram_status = None
last_glpi_status = None            
last_painel_status = None
last_telegram_reason = None
last_glpi_reason = None
last_painel_reason = None
last_health_check_time = None
previous_telegram_status = None
previous_glpi_status = None
previous_painel_status = None
status_lock = threading.Lock()

# ------------------------------------------------------------
# [BANCO] BANCO DE DADOS (com WAL mode e coluna para idempotência do Telegram)
# ------------------------------------------------------------
def init_db():
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER DEFAULT 0,
                last_error TEXT,
                glpi_ticket_id TEXT,
                telegram_sent BOOLEAN DEFAULT 0,  -- nova coluna para controle de envio ao Telegram
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Caso a tabela já exista sem a coluna telegram_sent, adiciona
        try:
            c.execute("ALTER TABLE jobs ADD COLUMN telegram_sent BOOLEAN DEFAULT 0")
        except sqlite3.OperationalError:
            # Coluna já existe, ignora
            pass

        c.execute("CREATE INDEX IF NOT EXISTS idx_status ON jobs(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_request_id ON jobs(request_id)")
        conn.commit()
        conn.close()
        app_logger.info("Banco de dados inicializado com sucesso.")
    except Exception as e:
        app_logger.exception("Falha ao inicializar o banco de dados")
        raise

init_db()

# ------------------------------------------------------------
# [CHAVE] VERIFICAÇÃO DE HMAC
# ------------------------------------------------------------
def verify_hmac(body_bytes, signature_hex):
    try:
        mac = hmac.new(SHARED_SECRET.encode('utf-8'), body_bytes, hashlib.sha256).hexdigest()
        return hmac.compare_digest(mac, signature_hex)
    except Exception as e:
        app_logger.exception("Erro na verificação HMAC")
        return False

# ------------------------------------------------------------
# [MENSAGEM] ENDPOINT PRINCIPAL: RECEBER CHAMADO
# ------------------------------------------------------------
@app.route("/api/report", methods=["POST"])
def api_report():
    request_id = str(uuid.uuid4())
    logger = logging.LoggerAdapter(app_logger, {'request_id': request_id})

    sig = request.headers.get("X-Signature", "")
    client_id = request.headers.get("X-Client-ID", "unknown")

    if not sig:
        logger.warning(f"Requisição sem assinatura - Cliente: {client_id}")
        return jsonify({"ok": False, "error": "missing signature"}), 400

    if not verify_hmac(request.get_data(), sig):
        logger.warning(f"Assinatura inválida - Cliente: {client_id}")
        return jsonify({"ok": False, "error": "invalid signature"}), 403

    if request.content_length and request.content_length > MAX_PAYLOAD_SIZE:
        logger.warning(f"Payload muito grande: {request.content_length} bytes - Cliente: {client_id}")
        return jsonify({"ok": False, "error": "payload too large"}), 413

    if request.content_type != 'application/json':
        logger.warning(f"Content-Type inválido: {request.content_type} - Cliente: {client_id}")
        return jsonify({"ok": False, "error": "invalid content type, expected application/json"}), 415

    try:
        payload = request.get_json(force=False)
    except Exception as e:
        logger.exception("JSON inválido recebido")
        return jsonify({"ok": False, "error": "invalid json"}), 400

    missing = [field for field in REQUIRED_FIELDS if field not in payload]
    if missing:
        logger.warning(f"Campos obrigatórios ausentes: {missing} - Cliente: {client_id}")
        return jsonify({"ok": False, "error": f"missing fields: {missing}"}), 400

    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        c = conn.cursor()
        c.execute("INSERT INTO jobs (request_id, payload) VALUES (?, ?)",
                  (request_id, json.dumps({"client_id": client_id, "payload": payload})))
        conn.commit()
        job_id = c.lastrowid
        conn.close()
        logger.info(f"Chamado registrado com ID {job_id} para o cliente {client_id}")
    except Exception as e:
        logger.exception("Erro ao inserir chamado no banco")
        return jsonify({"ok": False, "error": "database error"}), 500

    try:
        socketio.emit("novo_chamado", {
            "id": job_id,
            "erro": payload.get("SDED", "Desconhecido"),
            "usuario": payload.get("USUARIO", "?"),
            "hostname": payload.get("HOSTNAME", "?"),
            "data": payload.get("DATA", ""),
            "hora": payload.get("HORA", "")
        })
    except Exception as e:
        logger.exception("Falha ao emitir evento WebSocket")

    return jsonify({"ok": True, "job_id": job_id}), 202

@app.route("/", methods=["GET"])
def home():
    return jsonify({"status": "online", "message": "Servidor TI Assistant V2.0.0"}), 200

@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "healthy"}), 200

# ------------------------------------------------------------
# [RELATORIO] ENDPOINT DE STATUS
# ------------------------------------------------------------
@app.route("/api/status", methods=["GET"])
def api_status():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        c = conn.cursor()
        c.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")
        counts = {row[0]: row[1] for row in c.fetchall()}
        conn.close()
        total = sum(counts.values())

        with status_lock:
            response = {
                "ok": True,
                "total": total,
                "detalhes": counts,
                "servicos": {
                    "telegram": {
                        "configurado": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID),
                        "status": last_telegram_status if last_telegram_status is not None else "desconhecido",
                        "motivo": last_telegram_reason if last_telegram_reason else None,
                        "ultima_verificacao": last_health_check_time
                    },
                    "glpi": {
                        "configurado": bool(GLPI_URL and GLPI_USER_TOKEN and GLPI_APP_TOKEN),
                        "status": last_glpi_status if last_glpi_status is not None else "desconhecido",
                        "motivo": last_glpi_reason if last_glpi_reason else None,
                        "ultima_verificacao": last_health_check_time
                    },
                    "painel_local": {
                        "configurado": True,
                        "status": last_painel_status if last_painel_status is not None else "desconhecido",
                        "motivo": last_painel_reason if last_painel_reason else None,
                        "ultima_verificacao": last_health_check_time
                    }
                }
            }
        return jsonify(response)
    except Exception as e:
        app_logger.exception("Erro ao obter status do banco")
        return jsonify({"ok": False, "error": "internal error"}), 500

# ------------------------------------------------------------
# [DIAGNOSTICO] FUNCOES DE HEALTH CHECK
# ------------------------------------------------------------
def test_telegram():
    if not TELEGRAM_BOT_TOKEN:
        return None, None
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getMe"
        r = requests.get(url, timeout=5)
        if r.status_code == 200 and r.json().get("ok", False):
            return True, None
        else:
            reason = f"HTTP {r.status_code}: {r.text[:100]}"
            return False, reason
    except requests.exceptions.Timeout:
        return False, "[TIMEOUT] Timeout (5s) - Falta de acesso à Internet ou Firewall bloqueando porta 443"
    except requests.exceptions.ConnectionError as e:
        if "Name or service not known" in str(e) or "getaddrinfo failed" in str(e):
            return False, "[ERRO_DNS] Falha de Resolução DNS - Servidor não consegue traduzir 'api.telegram.org' para IP"
        else:
            return False, f"[CONEXAO] Erro de conexão: {str(e)[:80]}"
    except Exception as e:
        return False, f"[FALHA] Erro: {str(e)[:80]}"

def test_glpi():
    if not GLPI_URL or not GLPI_USER_TOKEN or not GLPI_APP_TOKEN:
        return None, None
    try:
        session = requests.post(f"{GLPI_URL}/initSession",
                                headers={"Authorization": f"user_token {GLPI_USER_TOKEN}",
                                         "App-Token": GLPI_APP_TOKEN}, timeout=5)
        if session.status_code == 200:
            session_token = session.json().get("session_token")
            if session_token:
                try:
                    requests.post(f"{GLPI_URL}/killSession",
                                  headers={"Session-Token": session_token,
                                           "App-Token": GLPI_APP_TOKEN}, timeout=3)
                except:
                    pass
                return True, None
            else:
                return False, "Sem session_token - Credenciais inválidas ou GLPI erro"
        elif session.status_code == 401:
            return False, "HTTP 401 - User/App Token inválido ou expirado"
        elif session.status_code == 403:
            return False, "HTTP 403 - Acesso proibido"
        else:
            reason = f"HTTP {session.status_code}: {session.text[:100]}"
            return False, reason
    except requests.exceptions.Timeout:
        return False, "[TIMEOUT] (5s) - Falta de acesso à Internet ou Firewall bloqueando porta 443"
    except requests.exceptions.ConnectionError as e:
        if "Name or service not known" in str(e) or "getaddrinfo failed" in str(e):
            hostname = GLPI_URL.replace("https://", "").replace("http://", "").split("/")[0]
            return False, f"[ERRO_DNS] Falha de Resolução DNS - Não consegue traduzir '{hostname}' para IP"
        else:
            return False, f"[CONEXAO] Erro de conexão: {str(e)[:80]}"
    except Exception as e:
        return False, f"[FALHA] Erro: {str(e)[:80]}"

def test_painel():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=2)
        conn.cursor().execute("SELECT 1").fetchone()
        conn.close()
        return True, None
    except sqlite3.DatabaseError as e:
        return False, f"[CORROMPIDO] Banco corrompido: {str(e)[:80]}"
    except sqlite3.OperationalError as e:
        if "database is locked" in str(e):
            return False, "[BLOQUEADO] Banco bloqueado - Múltiplos acessos simultâneos"
        else:
            return False, f"[AVISO] Erro operacional: {str(e)[:80]}"
    except Exception as e:
        return False, f"[FALHA] Erro: {str(e)[:80]}"

# ------------------------------------------------------------
# [CICLO] THREAD DE HEALTH CHECK
# ------------------------------------------------------------
def health_check_loop():
    global last_telegram_status, last_glpi_status, last_painel_status
    global last_telegram_reason, last_glpi_reason, last_painel_reason
    global last_health_check_time, previous_telegram_status, previous_glpi_status, previous_painel_status

    app_logger.info("Iniciando monitoramento de serviços...")
    while True:
        try:
            new_tg, tg_reason = test_telegram()
            new_glpi, glpi_reason = test_glpi()
            new_painel, painel_reason = test_painel()

            with status_lock:
                last_telegram_status = new_tg
                last_glpi_status = new_glpi
                last_painel_status = new_painel
                last_telegram_reason = tg_reason
                last_glpi_reason = glpi_reason
                last_painel_reason = painel_reason
                last_health_check_time = datetime.now().isoformat()

            if new_tg != previous_telegram_status:
                if new_tg is True:
                    app_logger.info("[SUCESSO] Telegram: disponível")
                elif new_tg is False:
                    app_logger.error(f"[ERRO] Telegram: indisponível - {tg_reason}")
                elif new_tg is None:
                    app_logger.info("[AVISO] Telegram: não configurado")
                previous_telegram_status = new_tg

            if new_glpi != previous_glpi_status:
                if new_glpi is True:
                    app_logger.info("[SUCESSO] GLPI: disponível")
                elif new_glpi is False:
                    app_logger.error(f"[ERRO] GLPI: indisponível - {glpi_reason}")
                elif new_glpi is None:
                    app_logger.info("[AVISO] GLPI: não configurado")
                previous_glpi_status = new_glpi

            if new_painel != previous_painel_status:
                if new_painel is True:
                    app_logger.info("[SUCESSO] Painel local: disponível")
                elif new_painel is False:
                    app_logger.error(f"[ERRO] Painel local: indisponível - {painel_reason}")
                previous_painel_status = new_painel

        except Exception as e:
            app_logger.exception("Erro no monitoramento de serviços")
        time.sleep(60)

# ------------------------------------------------------------
# [CONFIGURACAO] WORKER - PROCESSAMENTO DE FILA (com idempotência e gestão segura de conexões)
# ------------------------------------------------------------
def worker_loop():
    app_logger.info("Worker de processamento iniciado...")
    while True:
        conn = None
        try:
            # 1. Tenta obter um job pendente com bloqueio exclusivo
            conn = sqlite3.connect(DB_PATH, timeout=10)
            c = conn.cursor()
            c.execute("BEGIN IMMEDIATE")
            c.execute("""
                SELECT id, request_id, payload, attempts, glpi_ticket_id, telegram_sent
                FROM jobs
                WHERE status='pending'
                ORDER BY id
                LIMIT 1
            """)
            row = c.fetchone()

            if not row:
                # Nenhum job pendente, libera lock e aguarda
                c.execute("COMMIT")  # COMMIT ou ROLLBACK (sem mudanças)
                conn.close()
                time.sleep(1)
                continue

            job_id, request_id, payload_text, attempts, existing_ticket_id, telegram_sent = row
            logger = logging.LoggerAdapter(app_logger, {'request_id': request_id})

            # Se já possui ticket GLPI, considera que o GLPI já foi concluído
            glpi_already_done = existing_ticket_id is not None
            # Se já enviou Telegram, pula etapa
            telegram_already_done = bool(telegram_sent)

            # Atualiza status para processing (ainda dentro da transação)
            c.execute("UPDATE jobs SET status='processing' WHERE id=?", (job_id,))
            c.execute("COMMIT")
            conn.close()
            conn = None

            # 2. Processa o payload
            try:
                payload_obj = json.loads(payload_text)
                payload = payload_obj.get("payload", {})
            except Exception as e:
                logger.exception(f"Erro ao processar payload do chamado {job_id}")
                conn2 = sqlite3.connect(DB_PATH, timeout=10)
                c2 = conn2.cursor()
                c2.execute("UPDATE jobs SET status='failed', last_error=? WHERE id=?", ("payload inválido", job_id))
                conn2.commit()
                conn2.close()
                continue

            texto = (
                f"*CHAMADO TI RECEBIDO*\n"
                f"Erro: {payload.get('SDED')}\n"
                f"Usuário: {payload.get('USUARIO')}\n"
                f"Host: {payload.get('HOSTNAME')}\n"
                f"Data/Hora: {payload.get('DATA')} {payload.get('HORA')}\n"
                f"Mensagem: {payload.get('MENSAGEM','')}"
            )

            tg_ok = True
            glpi_ok = True
            glpi_ticket_id = None

            # ---- Telegram (somente se ainda não enviado) ----
            if not telegram_already_done and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
                with status_lock:
                    tg_status = last_telegram_status
                if tg_status is True:
                    try:
                        tg_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
                        r = requests.post(tg_url, json={"chat_id": TELEGRAM_CHAT_ID, "text": texto}, timeout=5)
                        if r.status_code == 200 and r.json().get("ok", False):
                            logger.info(f"Telegram: mensagem enviada para chamado {job_id}")
                            telegram_already_done = True  # marca para atualizar no banco
                        else:
                            tg_ok = False
                            logger.warning(f"Telegram: erro no envio - {r.text}")
                    except Exception as e:
                        tg_ok = False
                        logger.exception(f"Telegram: falha na comunicação")
                elif tg_status is False:
                    logger.info(f"Telegram: serviço indisponível, envio ignorado")
            elif telegram_already_done:
                logger.info(f"Telegram: já enviado anteriormente para chamado {job_id}, pulando")
            else:
                logger.info("Telegram: não configurado")

            # ---- GLPI (somente se ainda não criado) ----
            if not glpi_already_done and GLPI_URL and GLPI_USER_TOKEN and GLPI_APP_TOKEN:
                with status_lock:
                    glpi_status = last_glpi_status
                if glpi_status is True:
                    session_token = None
                    try:
                        session = requests.post(f"{GLPI_URL}/initSession",
                                                headers={"Authorization": f"user_token {GLPI_USER_TOKEN}",
                                                         "App-Token": GLPI_APP_TOKEN}, timeout=5)
                        if session.status_code == 200:
                            session_token = session.json().get("session_token")
                            
                            ticket = {
                                "input": {
                                    "name": f"{payload.get('SDED')} - {payload.get('USUARIO')}",
                                    "content": texto,
                                    "type": 2,
                                    "urgency": 5,
                                    "impact": 5,
                                    "priority": 3,
                                    "itilcategories_id": 1
                                }
                            }
                            create = requests.post(f"{GLPI_URL}/Ticket",
                                                   headers={"Session-Token": session_token,
                                                            "App-Token": GLPI_APP_TOKEN,
                                                            "Content-Type": "application/json"},
                                                   json=ticket, timeout=6)
                            if create.status_code in (200, 201):
                                glpi_ok = True
                                try:
                                    glpi_ticket_id = create.json().get('id')
                                    logger.info(f"GLPI: ticket #{glpi_ticket_id} criado para chamado {job_id}")
                                except:
                                    logger.warning("GLPI: não foi possível obter ID do ticket")
                            else:
                                glpi_ok = False
                                logger.warning(f"GLPI: falha ao criar ticket - código {create.status_code}")
                                if DEBUG:
                                    logger.debug(f"Resposta GLPI: {create.text}")
                        else:
                            glpi_ok = False
                            logger.warning(f"GLPI: falha na autenticação - código {session.status_code}")
                    except Exception as e:
                        glpi_ok = False
                        logger.exception("GLPI: exceção durante criação do ticket")
                    finally:
                        if session_token:
                            try:
                                requests.post(f"{GLPI_URL}/killSession",
                                              headers={"Session-Token": session_token,
                                                       "App-Token": GLPI_APP_TOKEN}, timeout=3)
                            except Exception as e:
                                logger.warning(f"GLPI: erro ao encerrar sessão - {e}")
                elif glpi_status is False:
                    logger.info(f"GLPI: serviço indisponível, criação ignorada")
            elif glpi_already_done:
                logger.info(f"GLPI: ticket já criado anteriormente (ID {existing_ticket_id}) para chamado {job_id}, pulando")
            else:
                logger.info("GLPI: não configurado")

            # 3. Atualiza status no banco (com as flags de conclusão)
            conn2 = sqlite3.connect(DB_PATH, timeout=10)
            c2 = conn2.cursor()
            # Determina novo status
            if tg_ok and glpi_ok:
                new_status = 'done'
                last_error = None
                logger.info(f"Chamado {job_id} processado com sucesso")
            else:
                attempts += 1
                if attempts >= 3:
                    new_status = 'failed'
                    last_error = "falha nos serviços após 3 tentativas"
                    logger.error(f"Chamado {job_id} falhou definitivamente")
                else:
                    new_status = 'pending'
                    last_error = None
                    logger.info(f"Chamado {job_id} será retentado (tentativa {attempts})")

            # Atualiza campos: se o Telegram foi bem sucedido nesta execução, marca telegram_sent=1
            # Se o GLPI foi criado agora, guarda o ID
            c2.execute("""
                UPDATE jobs
                SET status=?, attempts=?, last_error=?,
                    glpi_ticket_id=COALESCE(?, glpi_ticket_id),
                    telegram_sent=MAX(telegram_sent, ?)
                WHERE id=?
            """, (new_status, attempts, last_error,
                  glpi_ticket_id, 1 if telegram_already_done else 0, job_id))
            conn2.commit()
            conn2.close()

            time.sleep(0.5)

        except sqlite3.OperationalError as e:
            app_logger.warning(f"Banco de dados temporariamente indisponível - {e}")
            if conn:
                try:
                    conn.rollback()
                except:
                    pass
                try:
                    conn.close()
                except:
                    pass
            time.sleep(1)
        except Exception as e:
            app_logger.exception("Erro inesperado no worker")
            if conn:
                try:
                    conn.rollback()
                except:
                    pass
                try:
                    conn.close()
                except:
                    pass
            time.sleep(2)

# ------------------------------------------------------------
# � FUNÇÕES DE DIAGNÓSTICO NA INICIALIZAÇÃO
# ------------------------------------------------------------
def diagnose_connection_error(host, port, error_exception):
    """Diagnostica tipos de erros de conexão e retorna motivo específico"""
    error_str = str(error_exception).lower()
    
    if "timeout" in error_str or "timed out" in error_str:
        return "[TIMEOUT] (5s) - Falta de acesso à Internet ou Firewall bloqueando a porta 443"
    elif "connection refused" in error_str:
        return "[BLOQUEADO] Conexão recusada - Firewall bloqueando acesso ou serviço não está rodando na porta"
    elif "name or service not known" in error_str or "getaddrinfo failed" in error_str:
        return "[ERRO_DNS] Falha de Resolução DNS - Servidor não consegue traduzir o endereço para IP"
    elif "no route to host" in error_str:
        return "[SEM_ROTA] Sem rota para host - Falta de acesso à Internet ou configuração de rede incorreta"
    elif "connection reset" in error_str:
        return "[RESETADO] Conexão resetada - Firewall bloqueando ou servidor desligou inesperadamente"
    else:
        return f"[CONEXAO_ERRO] Erro de conexão: {str(error_exception)[:100]}"
def init_glpi_diagnostic():
    app_logger.info("=" * 70)
    app_logger.info("[FERRAMENTA] GLPI - DIAGNÓSTICO DE INICIALIZAÇÃO")
    app_logger.info("=" * 70)
    
    # 1. Verificar configuração
    app_logger.info("[1/6] Verificando informações de configuração...")
    if GLPI_URL:
        app_logger.info(f"  [OK] URL GLPI: {GLPI_URL}")
    else:
        app_logger.error("  [ERRO] URL GLPI não configurada")
        return False
    
    if GLPI_USER_TOKEN:
        app_logger.info(f"  [OK] User Token: {GLPI_USER_TOKEN[:20]}...")
    else:
        app_logger.error("  [ERRO] User Token não configurado")
        return False
    
    if GLPI_APP_TOKEN:
        app_logger.info(f"  [OK] App Token: {GLPI_APP_TOKEN[:20]}...")
    else:
        app_logger.error("  [ERRO] App Token não configurado")
        return False
    
    # 2. Teste de DNS
    app_logger.info("[2/6] Testando resolução DNS...")
    try:
        import socket
        parsed_url = GLPI_URL.replace("https://", "").replace("http://", "").split("/")[0]
        ip = socket.gethostbyname(parsed_url)
        app_logger.info(f"  [OK] DNS resolvido: {parsed_url} -> {ip}")
    except socket.gaierror as e:
        app_logger.error(f"  [ERRO] [ERRO_DNS] Falha de Resolução DNS - Servidor não consegue traduzir '{parsed_url}' para IP")
        app_logger.error(f"     Detalhes: {e}")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Servidor DNS não está configurado corretamente")
        app_logger.error("       • Falta de acesso à Internet")
        app_logger.error("       • Firewall bloqueando DNS (porta 53)")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro ao resolver DNS: {e}")
        return False
    
    # 3. Teste de conectividade TCP
    app_logger.info("[3/6] Testando conectividade TCP...")
    try:
        socket.create_connection((parsed_url, 443), timeout=5)
        app_logger.info(f"  [OK] Conexão TCP estabelecida com {parsed_url}:443")
    except socket.timeout:
        app_logger.error(f"  [ERRO] [TIMEOUT] (5s) - {diagnose_connection_error(parsed_url, 443, socket.timeout())}")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Falta de acesso à Internet")
        app_logger.error("       • Firewall bloqueando porta 443 (HTTPS)")
        app_logger.error("       • Servidor não está respondendo")
        return False
    except (socket.error, OSError) as e:
        app_logger.error(f"  [ERRO] {diagnose_connection_error(parsed_url, 443, e)}")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Firewall bloqueando a conexão")
        app_logger.error("       • Servidor está offline")
        app_logger.error("       • Configuração de rede incorreta")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro na conectividade: {e}")
        return False
    
    # 4. Teste de autenticação
    app_logger.info("[4/6] Testando autenticação com GLPI...")
    session_token = None
    try:
        session = requests.post(f"{GLPI_URL}/initSession",
                                headers={"Authorization": f"user_token {GLPI_USER_TOKEN}",
                                         "App-Token": GLPI_APP_TOKEN}, 
                                timeout=5)
        app_logger.info(f"  [OK] Status HTTP: {session.status_code}")
        
        if session.status_code == 200:
            resp_json = session.json()
            if resp_json.get("session_token"):
                app_logger.info(f"  [OK] Session Token obtido: {resp_json.get('session_token')[:20]}...")
                session_token = resp_json.get("session_token")
            else:
                app_logger.error(f"  [ERRO] Resposta sem session_token")
                app_logger.error(f"     Resposta recebida: {resp_json}")
                app_logger.error("     Possível causa: Credenciais inválidas ou GLPI retornou erro")
                return False
        elif session.status_code == 400:
            app_logger.error(f"  [ERRO] HTTP 400 - Requisição inválida")
            app_logger.error(f"     Resposta: {session.text[:200]}")
            app_logger.error("     Possível causa: Cabeçalhos ou credenciais malformadas")
            return False
        elif session.status_code == 401:
            app_logger.error(f"  [ERRO] HTTP 401 - Não autorizado")
            app_logger.error(f"     Resposta: {session.text[:200]}")
            app_logger.error("     Possível causa: User Token ou App Token inválido/expirado")
            return False
        elif session.status_code == 403:
            app_logger.error(f"  [ERRO] HTTP 403 - Acesso proibido")
            app_logger.error(f"     Resposta: {session.text[:200]}")
            app_logger.error("     Possível causa: Usuário sem permissão ou token revogado")
            return False
        else:
            app_logger.error(f"  [ERRO] HTTP {session.status_code}: {session.text[:200]}")
            app_logger.error(f"     Possível causa: Erro no servidor GLPI ou configuração incorreta")
            return False
    except requests.exceptions.Timeout:
        app_logger.error("  [ERRO] [TIMEOUT] (5s) - Falta de acesso à Internet ou Firewall bloqueando")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Falta de conexão com a Internet")
        app_logger.error("       • Firewall bloqueando HTTPS (porta 443)")
        app_logger.error("       • GLPI respondendo muito lentamente")
        return False
    except requests.exceptions.ConnectionError as e:
        motivo = diagnose_connection_error(parsed_url, 443, e)
        app_logger.error(f"  [ERRO] {motivo}")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Firewall bloqueando a conexão")
        app_logger.error("       • GLPI offline ou não respondendo")
        app_logger.error("       • Falta de acesso à Internet")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro na autenticação: {e}")
        return False
    
    # 5. Teste de troca de dados
    app_logger.info("[5/6] Testando troca de dados (listagem de tickets)...")
    try:
        tickets = requests.get(f"{GLPI_URL}/Ticket?range=0-1",
                               headers={"Session-Token": session_token,
                                        "App-Token": GLPI_APP_TOKEN},
                               timeout=5)
        app_logger.info(f"  [OK] Status HTTP: {tickets.status_code}")
        if tickets.status_code == 200:
            app_logger.info(f"  [OK] Resposta recebida: {len(tickets.text)} bytes")
        elif tickets.status_code == 206:
            app_logger.info(f"  [OK] HTTP 206 (Content Range) - Resposta parcial recebida: {len(tickets.text)} bytes")
            app_logger.info("     (Este é um status esperado para requisições com range)")
        else:
            app_logger.warning(f"  [AVISO] HTTP {tickets.status_code} - Resposta recebida: {len(tickets.text)} bytes")
            app_logger.warning("     Possível causa: GLPI pode estar retornando status inesperado, mas comunicação OK")
    except requests.exceptions.Timeout:
        app_logger.error("  [ERRO] [TIMEOUT] na requisição - GLPI não respondeu em 5s")
        app_logger.error("     Possível causa: GLPI sobrecarregado ou rede lenta")
        return False
    except requests.exceptions.ConnectionError as e:
        app_logger.error(f"  [ERRO] {diagnose_connection_error(parsed_url, 443, e)}")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro na troca de dados: {e}")
        return False
    
    # 6. Encerramento de sessão
    app_logger.info("[6/6] Encerrando sessão GLPI...")
    try:
        kill = requests.post(f"{GLPI_URL}/killSession",
                             headers={"Session-Token": session_token,
                                      "App-Token": GLPI_APP_TOKEN},
                             timeout=3)
        if kill.status_code == 200:
            app_logger.info(f"  [OK] Sessão encerrada com sucesso")
        else:
            app_logger.warning(f"  [AVISO] Status {kill.status_code} ao encerrar sessão (não crítico)")
    except Exception as e:
        app_logger.warning(f"  [AVISO] Erro ao encerrar sessão (não crítico): {e}")
    
    app_logger.info("[SUCESSO] GLPI conectado com sucesso!")
    app_logger.info("=" * 70)
    return True

def init_telegram_diagnostic():
    app_logger.info("=" * 70)
    app_logger.info("[FERRAMENTA] TELEGRAM - DIAGNÓSTICO DE INICIALIZAÇÃO")
    app_logger.info("=" * 70)
    
    # 1. Verificar configuração
    app_logger.info("[1/5] Verificando informações de configuração...")
    if TELEGRAM_BOT_TOKEN:
        app_logger.info(f"  [OK] Bot Token: {TELEGRAM_BOT_TOKEN[:20]}...")
    else:
        app_logger.warning("  [AVISO] Bot Token não configurado - Telegram desabilitado")
        return None
    
    if TELEGRAM_CHAT_ID:
        app_logger.info(f"  [OK] Chat ID: {TELEGRAM_CHAT_ID}")
    else:
        app_logger.warning("  [AVISO] Chat ID não configurado - Telegram desabilitado")
        return None
    
    # 2. Teste de DNS
    app_logger.info("[2/5] Testando resolução DNS para api.telegram.org...")
    try:
        import socket
        ip = socket.gethostbyname("api.telegram.org")
        app_logger.info(f"  [OK] DNS resolvido: api.telegram.org -> {ip}")
    except socket.gaierror as e:
        app_logger.error(f"  [ERRO] [ERRO_DNS] Falha de Resolução DNS - Não consegue traduzir 'api.telegram.org' para IP")
        app_logger.error(f"     Detalhes: {e}")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Servidor DNS não está configurado corretamente")
        app_logger.error("       • Falta de acesso à Internet")
        app_logger.error("       • Firewall bloqueando DNS (porta 53)")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro ao resolver DNS: {e}")
        return False
    
    # 3. Teste de conectividade TCP
    app_logger.info("[3/5] Testando conectividade TCP com Telegram API...")
    try:
        socket.create_connection(("api.telegram.org", 443), timeout=5)
        app_logger.info("  [OK] Conexão TCP estabelecida com api.telegram.org:443")
    except socket.timeout:
        app_logger.error("  [ERRO] [TIMEOUT] Timeout (5s) - Falta de acesso à Internet ou Firewall bloqueando")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Falta de acesso à Internet")
        app_logger.error("       • Firewall bloqueando porta 443 (HTTPS)")
        app_logger.error("       • Telegram API não está respondendo")
        return False
    except (socket.error, OSError) as e:
        app_logger.error(f"  [ERRO] {diagnose_connection_error('api.telegram.org', 443, e)}")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Firewall bloqueando a conexão")
        app_logger.error("       • Problema na rota de internet")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro na conectividade: {e}")
        return False
    
    # 4. Teste de autenticação (getMe)
    app_logger.info("[4/5] Testando autenticação com Telegram (getMe)...")
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getMe"
        r = requests.get(url, timeout=5)
        app_logger.info(f"  [OK] Status HTTP: {r.status_code}")
        
        if r.status_code == 200:
            resp = r.json()
            if resp.get("ok"):
                bot_info = resp.get("result", {})
                app_logger.info(f"  [OK] Bot autenticado: {bot_info.get('first_name')} (@{bot_info.get('username')})")
            else:
                desc = resp.get('description', 'Desconhecido')
                app_logger.error(f"  [ERRO] Resposta com ok=false")
                app_logger.error(f"     Erro: {desc}")
                if "401" in desc or "Unauthorized" in desc:
                    app_logger.error("     Possível causa: Bot Token inválido ou expirado")
                else:
                    app_logger.error(f"     Possível causa: {desc}")
                return False
        elif r.status_code == 401:
            app_logger.error(f"  [ERRO] HTTP 401 - Não autorizado")
            app_logger.error(f"     Resposta: {r.text[:200]}")
            app_logger.error("     Possível causa: Bot Token inválido ou expirado")
            return False
        else:
            app_logger.error(f"  [ERRO] HTTP {r.status_code}: {r.text[:200]}")
            return False
    except requests.exceptions.Timeout:
        app_logger.error("  [ERRO] [TIMEOUT] Timeout (5s) - Telegram API não respondeu")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Falta de acesso à Internet")
        app_logger.error("       • Firewall bloqueando HTTPS (porta 443)")
        app_logger.error("       • Telegram API sobrecarregado")
        return False
    except requests.exceptions.ConnectionError as e:
        motivo = diagnose_connection_error('api.telegram.org', 443, e)
        app_logger.error(f"  [ERRO] {motivo}")
        app_logger.error("     Possíveis causas:")
        app_logger.error("       • Firewall bloqueando a conexão")
        app_logger.error("       • Problema na rota de internet")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro na autenticação: {e}")
        return False
    
    # 5. Teste de envio de mensagem (teste real)
    app_logger.info("[5/5] Testando envio de mensagem de teste...")
    try:
        tg_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        test_msg = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": "[FERRAMENTA] Teste de inicialização do servidor - TI Assistant v2.0"
        }
        r = requests.post(tg_url, json=test_msg, timeout=5)
        app_logger.info(f"  [OK] Status HTTP: {r.status_code}")
        
        if r.status_code == 200 and r.json().get("ok"):
            msg_id = r.json().get("result", {}).get("message_id")
            app_logger.info(f"  [OK] Mensagem enviada com sucesso (ID: {msg_id})")
        elif r.status_code == 400:
            app_logger.error(f"  [ERRO] HTTP 400 - Requisição inválida")
            resp = r.json()
            desc = resp.get('description', 'Desconhecido')
            app_logger.error(f"     Erro: {desc}")
            if "chat_id" in desc.lower():
                app_logger.error("     Possível causa: Chat ID inválido ou não inicializado")
            return False
        elif r.status_code == 401:
            app_logger.error(f"  [ERRO] HTTP 401 - Não autorizado")
            app_logger.error("     Possível causa: Bot Token inválido")
            return False
        else:
            app_logger.error(f"  [ERRO] HTTP {r.status_code}: {r.text[:200]}")
            return False
    except requests.exceptions.Timeout:
        app_logger.error("  [ERRO] [TIMEOUT] Timeout - Telegram API não respondeu em 5s")
        app_logger.error("     Possível causa: Internet lenta ou Telegram API sobrecarregado")
        return False
    except requests.exceptions.ConnectionError as e:
        app_logger.error(f"  [ERRO] {diagnose_connection_error('api.telegram.org', 443, e)}")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro ao enviar mensagem: {e}")
        return False
    
    app_logger.info("[SUCESSO] Telegram conectado com sucesso!")
    app_logger.info("=" * 70)
    return True

def init_painel_diagnostic():
    app_logger.info("=" * 70)
    app_logger.info("[FERRAMENTA] PAINEL LOCAL (BANCO DE DADOS) - DIAGNÓSTICO DE INICIALIZAÇÃO")
    app_logger.info("=" * 70)
    
    # 1. Verificar configuração
    app_logger.info("[1/5] Verificando informações de configuração...")
    import os
    app_logger.info(f"  [OK] Caminho do banco: {DB_PATH}")
    
    if os.path.exists(DB_PATH):
        tamanho_mb = os.path.getsize(DB_PATH) / (1024 * 1024)
        app_logger.info(f"  [OK] Banco já existe (tamanho: {tamanho_mb:.2f} MB)")
    else:
        app_logger.info(f"  [OK] Banco será criado na primeira execução")
    
    # 2. Teste de conectividade
    app_logger.info("[2/5] Testando conectividade com SQLite...")
    try:
        conn = sqlite3.connect(DB_PATH, timeout=2)
        app_logger.info("  [OK] Conexão estabelecida com banco de dados")
    except sqlite3.OperationalError as e:
        app_logger.error(f"  [ERRO] Erro ao conectar no SQLite: {e}")
        app_logger.error("     Possíveis causas:")
        app_logger.error(f"       • Banco de dados corrompido (caminho: {DB_PATH})")
        app_logger.error("       • Permissões insuficientes de leitura/escrita no diretório")
        app_logger.error("       • Espaço em disco insuficiente")
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro desconhecido: {e}")
        return False
    
    # 3. Teste de escrita/leitura
    app_logger.info("[3/5] Testando escrita e leitura de dados...")
    try:
        c = conn.cursor()
        c.execute("PRAGMA journal_mode=WAL")
        journal_mode = c.fetchone()[0]
        app_logger.info(f"  [OK] WAL mode: {journal_mode}")
        
        c.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = c.fetchall()
        app_logger.info(f"  [OK] {len(tables)} tabela(s) encontrada(s):")
        for table in tables:
            if table[0] != 'sqlite_sequence':
                app_logger.info(f"    - {table[0]}")
    except sqlite3.DatabaseError as e:
        app_logger.error(f"  [ERRO] Erro de banco corrompido: {e}")
        app_logger.error("     Possível causa: Banco de dados corrompido ou incompatível")
        conn.close()
        return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro ao acessar dados: {e}")
        conn.close()
        return False
    
    # 4. Verificar tabela jobs
    app_logger.info("[4/5] Verificando estrutura da tabela 'jobs'...")
    try:
        c.execute("PRAGMA table_info(jobs)")
        columns = c.fetchall()
        if not columns:
            app_logger.error("  [ERRO] Tabela 'jobs' não encontrada")
            app_logger.error("     Possível causa: Banco de dados não foi inicializado corretamente")
            conn.close()
            return False
        
        app_logger.info(f"  [OK] Tabela 'jobs' possui {len(columns)} coluna(s):")
        required_columns = ['id', 'request_id', 'payload', 'status']
        for col in columns:
            app_logger.info(f"    - {col[1]} ({col[2]})")
            if col[1] in required_columns:
                required_columns.remove(col[1])
        
        if required_columns:
            app_logger.error(f"  [ERRO] Colunas faltando: {required_columns}")
            app_logger.error("     Possível causa: Esquema do banco desatualizado")
            conn.close()
            return False
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro ao inspecionar tabela: {e}")
        conn.close()
        return False
    
    # 5. Contar registros e espaço em disco
    app_logger.info("[5/5] Analisando dados existentes...")
    try:
        c.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")
        counts = c.fetchall()
        total = 0
        
        app_logger.info(f"  [OK] Registros por status:")
        status_colors = {
            'done': '[SUCESSO]',
            'processing': '⏳',
            'pending': '⏸️',
            'failed': '[FALHA]'
        }
        
        for status, count in counts:
            icon = status_colors.get(status, '•')
            app_logger.info(f"    {icon} {status}: {count}")
            total += count
        
        app_logger.info(f"  [OK] Total de registros: {total}")
        
        # Verificar espaço em disco
        try:
            import shutil
            space = shutil.disk_usage(os.path.dirname(DB_PATH) or '.')
            free_gb = space.free / (1024**3)
            app_logger.info(f"  [OK] Espaço em disco disponível: {free_gb:.2f} GB")
            if free_gb < 0.5:
                app_logger.warning(f"  [AVISO] [AVISO] AVISO: Espaço em disco pode estar acabando!")
        except Exception as e:
            app_logger.warning(f"  [AVISO] Não foi possível verificar espaço em disco: {e}")
        
        conn.close()
    except Exception as e:
        app_logger.error(f"  [ERRO] Erro ao contar registros: {e}")
        conn.close()
        return False
    
    app_logger.info("[SUCESSO] Painel Local conectado com sucesso!")
    app_logger.info("=" * 70)
    return True

# ------------------------------------------------------------
# �[INICIALIZAR] EXECUÇÃO (com suporte a eventlet para produção)
# ------------------------------------------------------------
# ------------------------------------------------------------
# [INICIALIZAR] EXECUÇÃO (com suporte a eventlet para produção)
# ------------------------------------------------------------
if __name__ == "__main__":
    app_logger.info("")
    app_logger.info("[" + "=" * 68 + "]")
    app_logger.info("|" + " TI ASSISTANT - SERVIDOR CENTRAL DE CHAMADOS V2.0 ".center(68) + "|")
    app_logger.info("[" + "=" * 68 + "=")
    app_logger.info("")
    
    if DEBUG:
        app_logger.info("Modo DEBUG ativado")
    
    app_logger.info("")
    app_logger.info("[DIAGNOSTICO] FASE 1: DIAGNÓSTICO DE SERVIÇOS")
    app_logger.info("-" * 70)
    
    # Diagnóstico de serviços
    glpi_ok = init_glpi_diagnostic()
    app_logger.info("")
    
    telegram_ok = init_telegram_diagnostic()
    app_logger.info("")
    
    painel_ok = init_painel_diagnostic()
    app_logger.info("")
    
    # Resumo
    app_logger.info("[RELATORIO] RESUMO DA INICIALIZAÇÃO:")
    app_logger.info("-" * 70)
    app_logger.info(f"  GLPI:         {'[SUCESSO] OK' if glpi_ok else '[FALHA] ERRO'}")
    app_logger.info(f"  Telegram:     {'[SUCESSO] OK' if telegram_ok is True else ('[AVISO] DESABILITADO' if telegram_ok is None else '[FALHA] ERRO')}")
    app_logger.info(f"  Painel Local: {'[SUCESSO] OK' if painel_ok else '[FALHA] ERRO'}")
    app_logger.info("-" * 70)
    app_logger.info("")
    
    app_logger.info("[DIAGNOSTICO] FASE 2: INICIANDO SERVIÇOS EM BACKGROUND")
    app_logger.info("-" * 70)
    
    hc_thread = threading.Thread(target=health_check_loop, daemon=True)
    hc_thread.start()
    app_logger.info("  [OK] Thread de Health Check iniciada")

    w_thread = threading.Thread(target=worker_loop, daemon=True)
    w_thread.start()
    app_logger.info("  [OK] Thread de Worker iniciada")
    
    app_logger.info("")
    app_logger.info("[INICIALIZAR] FASE 3: INICIANDO SERVIDOR WEB")
    app_logger.info("-" * 70)
    app_logger.info("  [OK] Servidor rodando em 0.0.0.0:8443")
    app_logger.info("  [OK] SocketIO habilitado (WebSocket)")
    app_logger.info("")
    app_logger.info("=" * 70)
    app_logger.info("Servidor TI Assistant está pronto! [PRONTO]")
    app_logger.info("=" * 70)
    app_logger.info("")

    socketio.run(app, host="0.0.0.0", port=8443, allow_unsafe_werkzeug=True)
