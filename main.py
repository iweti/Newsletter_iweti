import os
import re
import hmac
from contextlib import suppress
import smtplib
from email.message import EmailMessage
from uuid import UUID, uuid4
import psycopg2
from flask import Flask, request, jsonify
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix
from dotenv import load_dotenv
from editorial import configure_editorial, insert_contact, legacy_campaign, migrate, newsletter_settings, signup_for_contact

load_dotenv()

app = Flask(__name__)
app.json.ensure_ascii = False
app.config['MAX_CONTENT_LENGTH'] = 64 * 1024
# O Nginx fica na frente: sem isso, todo mundo pareceria ter o mesmo IP (127.0.0.1)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)

ORIGENS = [o.strip() for o in os.environ.get(
    'ALLOWED_ORIGINS', 'https://iweti.com,https://www.iweti.com'
).split(',') if o.strip()]
CORS(app, origins=ORIGENS)

limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri='memory://')

DATABASE_URL = os.environ.get('DATABASE_URL')
SMTP_HOST = os.environ.get('SMTP_HOST', 'smtp-relay.brevo.com')
SMTP_PORT = int(os.environ.get('SMTP_PORT', '587'))
SMTP_USER = os.environ.get('SMTP_USER')
SMTP_PASSWORD = os.environ.get('SMTP_PASSWORD')
EMAIL_FROM = os.environ.get('EMAIL_FROM')
CONTACT_TO = os.environ.get('CONTACT_TO')
API_KEY = os.environ.get('API_KEY')
EDITORIAL_API_KEY = os.environ.get('EDITORIAL_API_KEY')

EMAIL_REGEX = re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}')
ASSUNTO_PADRAO = 'Contato pelo site'


def verificar_api_key():
    chave_enviada = request.headers.get('X-API-Key', '')
    if not API_KEY:
        return False
    return hmac.compare_digest(chave_enviada.encode(), API_KEY.encode())


def verificar_chave_editorial():
    chave = request.headers.get('X-API-Key', '')
    return bool(EDITORIAL_API_KEY and hmac.compare_digest(chave.encode(), EDITORIAL_API_KEY.encode()))


def obter_email():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return None
    email = dados.get('email')
    if not isinstance(email, str):
        return None
    return email.strip().lower()


def email_valido(email):
    return (
        isinstance(email, str)
        and len(email) <= 254
        and EMAIL_REGEX.fullmatch(email) is not None
    )


def texto_obrigatorio(valor, campo, maximo, uma_linha=True):
    if not isinstance(valor, str):
        return None, f'{campo} inválido'
    valor = ' '.join(valor.split()) if uma_linha else valor.strip()
    if not valor:
        return None, f'{campo} é obrigatório'
    if len(valor) > maximo:
        return None, f'{campo} deve ter no máximo {maximo} caracteres'
    return valor, None


def erro_campo(campo, texto):
    return jsonify({'erro': texto, 'campo': campo}), 400


def get_connection():
    return psycopg2.connect(DATABASE_URL)


def get_migration_connection():
    return psycopg2.connect(os.environ.get('MIGRATION_DATABASE_URL') or DATABASE_URL)


def smtp_configured():
    return bool(SMTP_USER and SMTP_PASSWORD and EMAIL_FROM)


def enviar_email(destinatario, assunto, corpo, reply_to=None):
    msg = EmailMessage()
    msg['Subject'] = assunto
    msg['From'] = EMAIL_FROM
    msg['To'] = destinatario
    if reply_to:
        msg['Reply-To'] = reply_to
    msg.set_content(corpo)

    servidor = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
    try:
        servidor.starttls()
        servidor.login(SMTP_USER, SMTP_PASSWORD)
        servidor.send_message(msg)
    finally:
        # A falha no encerramento não invalida um aceite SMTP já recebido.
        with suppress(OSError, smtplib.SMTPException):
            servidor.quit()
        servidor.close()


@app.errorhandler(429)
def limite_excedido(e):
    return jsonify({'erro': 'Muitas tentativas. Tente novamente em instantes.'}), 429


@app.errorhandler(413)
def corpo_grande(e):
    return jsonify({'erro': 'Requisição grande demais'}), 413


@app.route('/inscrever', methods=['POST'])
@limiter.limit('5 per minute;30 per hour')
def inscrever():
    email = obter_email()
    if not email_valido(email):
        return jsonify({'erro': 'Email inválido'}), 400

    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute('INSERT INTO inscritos (email) VALUES (%s)', (email,))
        conn.commit()
        return jsonify({'sucesso': True})
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        return jsonify({'erro': 'Email já cadastrado'}), 409
    finally:
        cur.close()
        conn.close()


@app.route('/contato', methods=['POST'])
@limiter.limit('3 per minute;20 per hour')
def contato():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify({'erro': 'Corpo da requisição inválido'}), 400

    # 1. Validação completa, antes de enviar email ou mexer no banco
    nome, erro = texto_obrigatorio(dados.get('nome'), 'Nome', 100)
    if erro:
        return erro_campo('nome', erro)

    email = dados.get('email')
    email = email.strip().lower() if isinstance(email, str) else None
    if not email_valido(email):
        return erro_campo('email', 'Email inválido')

    assunto = dados.get('assunto')
    if assunto is None or (isinstance(assunto, str) and not assunto.strip()):
        assunto = ASSUNTO_PADRAO
    else:
        assunto, erro = texto_obrigatorio(assunto, 'Assunto', 150)
        if erro:
            return erro_campo('assunto', erro)

    mensagem, erro = texto_obrigatorio(dados.get('mensagem'), 'Mensagem', 2000, uma_linha=False)
    if erro:
        return erro_campo('mensagem', erro)

    # Ausente = false. Qualquer coisa que não seja booleano de verdade é rejeitada
    receber_novidades = dados.get('recebernovidades', False)
    if not isinstance(receber_novidades, bool):
        return erro_campo('recebernovidades', 'Valor inválido: use true ou false')

    raw_submission = dados.get('id_envio')
    try:
        if raw_submission is not None and not isinstance(raw_submission, str):
            raise ValueError
        submission = str(UUID(raw_submission)) if raw_submission is not None else str(uuid4())
    except ValueError:
        return erro_campo('id_envio', 'Identificador de envio inválido')

    try:
        new, persisted = insert_contact(
            get_connection, submission, nome, email, assunto, mensagem, receber_novidades,
        )
    except psycopg2.Error:
        app.logger.exception('Não foi possível registrar o contato.')
        return jsonify({'erro': 'Contato temporariamente indisponível.'}), 503
    same = (nome, email, assunto, mensagem, receber_novidades)
    if not new and same != tuple(persisted[field] for field in ('nome', 'email', 'assunto', 'mensagem', 'receber_novidades')):
        return jsonify({'erro': 'O identificador já pertence a outro envio.'}), 409

    inscricao = persisted['inscricao']
    if new and receber_novidades:
        try:
            inscricao = signup_for_contact(get_connection, submission, email)
        except psycopg2.Error:
            app.logger.exception('Não foi possível registrar a inscrição pelo contato.')
            inscricao = 'erro'

    encaminhado = False
    if new and CONTACT_TO and smtp_configured():
        corpo = (
            'Nova mensagem pelo formulário de contato do site.\n\n'
            f'Nome: {nome}\n'
            f'E-mail: {email}\n'
            f'Assunto: {assunto}\n'
            f'Aceitou receber novidades: {"sim" if receber_novidades else "não"}\n\n'
            f'Mensagem:\n{mensagem}\n'
        )
        try:
            enviar_email(CONTACT_TO, f'[Site IWETI] {assunto}', corpo, reply_to=email)
            encaminhado = True
        except (smtplib.SMTPException, OSError):
            app.logger.warning('O serviço SMTP não confirmou a notificação do contato %s.', submission)

    return jsonify({
        'sucesso': True,
        'contato': 'encaminhado' if encaminhado else 'recebido',
        'newsletter': inscricao in ('inscrito', 'ja_inscrito'),
        'inscricao': 'erro' if inscricao == 'pendente' else inscricao,
    })


@app.route('/cancelar-inscricao', methods=['DELETE'])
@limiter.limit('10 per minute')
def cancelar_inscricao():
    if not verificar_api_key():
        return jsonify({'erro': 'Não autorizado'}), 401

    email = obter_email()
    if not email_valido(email):
        return jsonify({'erro': 'Email inválido'}), 400

    conn = get_connection()
    cur = conn.cursor()
    cur.execute('DELETE FROM inscritos WHERE email = %s', (email,))
    conn.commit()
    cur.close()
    conn.close()
    return jsonify({'sucesso': True})


@app.route('/enviar-novidade', methods=['POST'])
@limiter.limit('10 per minute')
def enviar_novidade():
    if not verificar_api_key():
        return jsonify({'erro': 'Não autorizado'}), 401

    if not smtp_configured():
        return jsonify({'erro': 'O envio de e-mail precisa ser configurado.'}), 503
    try:
        newsletter_settings()
    except ValueError:
        return jsonify({'erro': 'O descadastro da newsletter precisa ser configurado.'}), 503
    result = legacy_campaign(get_connection, request.get_json(silent=True), request.headers.get('Idempotency-Key'))
    if not result:
        return jsonify({'erro': 'Dados de envio inválidos.'}), 400
    campaign_id, count = result
    return jsonify({'sucesso': True, 'campanha': campaign_id, 'enviando_para': count})


configure_editorial(
    app, get_connection, get_migration_connection, verificar_chave_editorial,
    enviar_email, email_valido, smtp_configured,
)

if __name__ == '__main__':
    migrate(get_migration_connection)
    app.run(port=5000)
