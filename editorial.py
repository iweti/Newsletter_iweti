import os
import smtplib
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import click
from flask import Blueprint, abort, jsonify, render_template_string, request
from itsdangerous import BadSignature, URLSafeSerializer
from import_contacts import mbox_contacts
from psycopg2.extras import RealDictCursor


@contextmanager
def transaction(connect):
    connection = connect()
    try:
        with connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            yield cursor
    finally:
        connection.close()


def migrate(connect):
    with transaction(connect) as cursor:
        cursor.execute(Path(__file__).with_name('editorial.sql').read_text(encoding='utf-8'))


def validate_campaign(data, required=True):
    if not isinstance(data, dict):
        return None
    subject = data.get('assunto')
    body = data.get('corpo')
    if not isinstance(subject, str) or not isinstance(body, str):
        return None
    if '\r' in subject or '\n' in subject:
        return None
    subject, body = subject.strip(), body.strip()
    if not subject or len(subject) > 150 or len(body) > 8000 or (required and not body):
        return None
    return subject, body


def insert_contact(connect, submission, name, email, subject, message, subscribe):
    with transaction(connect) as cursor:
        cursor.execute(
            '''
            INSERT INTO mensagens_contato (id, nome, email, assunto, mensagem, receber_novidades, inscricao)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO NOTHING
            ''',
            (submission, name, email, subject, message, subscribe, 'pendente' if subscribe else 'nao_solicitada'),
        )
        inserted = cursor.rowcount == 1
        cursor.execute(
            'SELECT nome, email, assunto, mensagem, receber_novidades, inscricao FROM mensagens_contato WHERE id = %s',
            (submission,),
        )
        return inserted, cursor.fetchone()


def signup_for_contact(connect, submission, email):
    with transaction(connect) as cursor:
        cursor.execute('INSERT INTO inscritos (email) VALUES (%s) ON CONFLICT (email) DO NOTHING', (email,))
        status = 'inscrito' if cursor.rowcount == 1 else 'ja_inscrito'
        cursor.execute('UPDATE mensagens_contato SET inscricao = %s WHERE id = %s', (status, submission))
        return status


def campaign_details(cursor, campaign_id):
    cursor.execute(
        '''
        SELECT c.id, c.assunto, c.corpo, c.versao, c.criada_em, c.solicitada_em, c.enviada_por,
          coalesce((
              SELECT jsonb_object_agg(estado, quantidade)
              FROM (SELECT estado, count(*) AS quantidade
                    FROM entregas_newsletter WHERE campanha_id = c.id GROUP BY estado) AS entregas
          ), '{}'::jsonb) AS entregas,
          (SELECT count(*) FROM inscritos) AS inscritos
        FROM campanhas_newsletter AS c WHERE c.id = %s
        ''',
        (campaign_id,),
    )
    return cursor.fetchone()


def enqueue(cursor, campaign_id, sender):
    cursor.execute(
        '''
        UPDATE campanhas_newsletter SET solicitada_em = now(), enviada_por = %s
        WHERE id = %s AND solicitada_em IS NULL
        ''',
        (sender, campaign_id),
    )
    if cursor.rowcount:
        cursor.execute(
            'INSERT INTO entregas_newsletter (campanha_id, inscrito_id) SELECT %s, id FROM inscritos',
            (campaign_id,),
        )


def claim_delivery(connect):
    with transaction(connect) as cursor:
        cursor.execute(
            '''
            UPDATE entregas_newsletter SET estado = 'incerto'
            WHERE estado = 'enviando' AND tentativa_em < now() - interval '10 minutes'
            ''',
        )
        cursor.execute(
            '''
            WITH proxima AS (
              SELECT campanha_id, inscrito_id
              FROM entregas_newsletter
              WHERE estado = 'pendente'
              ORDER BY campanha_id, inscrito_id
              FOR UPDATE SKIP LOCKED LIMIT 1
            )
            UPDATE entregas_newsletter AS e SET estado = 'enviando', tentativa_em = now()
            FROM proxima AS p, campanhas_newsletter AS c
            WHERE e.campanha_id = p.campanha_id AND e.inscrito_id = p.inscrito_id AND c.id = p.campanha_id
            RETURNING e.campanha_id, e.inscrito_id, c.assunto, c.corpo
            '''
        )
        return cursor.fetchone()


def finish_delivery(connect, delivery, status):
    with transaction(connect) as cursor:
        cursor.execute(
            '''
            UPDATE entregas_newsletter SET estado = %s
            WHERE campanha_id = %s AND inscrito_id = %s AND estado = 'enviando'
            ''',
            (status, delivery['campanha_id'], delivery['inscrito_id']),
        )


def newsletter_settings():
    secret = os.environ.get('UNSUBSCRIBE_SECRET', '')
    if len(secret) < 32:
        raise ValueError('Configure UNSUBSCRIBE_SECRET com pelo menos 32 caracteres.')
    base = os.environ.get('NEWSLETTER_PUBLIC_URL', 'https://api.iweti.com').rstrip('/')
    url = urlsplit(base)
    local = url.scheme == 'http' and url.hostname in ('localhost', '127.0.0.1', '::1')
    if not url.hostname or (url.scheme != 'https' and not local) or any((
        url.username, url.password, url.path, url.query, url.fragment,
    )):
        raise ValueError('Configure NEWSLETTER_PUBLIC_URL com a origem pública da API.')
    return URLSafeSerializer(secret, salt='iweti-newsletter-unsubscribe'), base


def deliver_next(connect, send_mail, signer, base, logger):
    delivery = claim_delivery(connect)
    if delivery is None:
        return False
    with transaction(connect) as cursor:
        cursor.execute('SELECT email FROM inscritos WHERE id = %s', (delivery['inscrito_id'],))
        subscriber = cursor.fetchone()

    status = 'cancelado'
    if subscriber:
        token = signer.dumps(delivery['inscrito_id'])
        url = f'{base}/descadastrar/{token}'
        body = f"{delivery['corpo']}\n\nPara cancelar o recebimento das novidades da IWETI:\n{url}"
        try:
            send_mail(subscriber['email'], delivery['assunto'], body)
            status = 'aceito'
        except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused, ValueError):
            status = 'falhou'
        except (smtplib.SMTPException, OSError):
            status = 'incerto'
        if status != 'aceito':
            logger.warning('Resultado SMTP %s para a campanha %s.', status, delivery['campanha_id'])

    finish_delivery(connect, delivery, status)
    return True


def configure_editorial(app, connect, migration_connect, authorized, send_mail, email_valid, smtp_configured):
    admin = Blueprint('editorial', __name__, url_prefix='/admin')

    @admin.before_request
    def require_dashboard():
        if not authorized():
            return jsonify({'erro': 'Não autorizado'}), 401

    @admin.after_request
    def no_store(response):
        response.headers['Cache-Control'] = 'no-store'
        return response

    @admin.get('/contatos')
    def list_contacts():
        page = max(1, min(request.args.get('pagina', 1, type=int), 1000000))
        state = request.args.get('estado', '')
        filters = {'lidas': 'WHERE lido_em IS NOT NULL', 'nao-lidas': 'WHERE lido_em IS NULL'}
        where = filters.get(state, '')
        with transaction(connect) as cursor:
            cursor.execute(
                f'''
                SELECT id, nome, email, assunto, recebido_em, lido_em FROM mensagens_contato
                {where} ORDER BY recebido_em DESC, id DESC LIMIT 26 OFFSET %s
                ''',
                ((page - 1) * 25,),
            )
            rows = cursor.fetchall()
        return jsonify({'mensagens': rows[:25], 'mais': len(rows) > 25})

    @admin.route('/contatos/<uuid:contact_id>', methods=['GET', 'PATCH'])
    def contact_detail(contact_id):
        with transaction(connect) as cursor:
            if request.method == 'PATCH':
                data = request.get_json(silent=True)
                if not isinstance(data, dict) or not isinstance(data.get('lida'), bool):
                    return jsonify({'erro': 'Informe se a mensagem foi lida.'}), 400
                cursor.execute(
                    '''
                    UPDATE mensagens_contato SET lido_em = CASE WHEN %s THEN coalesce(lido_em, now()) END
                    WHERE id = %s
                    ''',
                    (data['lida'], str(contact_id)),
                )
            cursor.execute(
                '''
                SELECT id, nome, email, assunto, mensagem, recebido_em, lido_em
                FROM mensagens_contato WHERE id = %s
                ''',
                (str(contact_id),),
            )
            row = cursor.fetchone()
        if row is None:
            return jsonify({'erro': 'Mensagem não encontrada.'}), 404
        return jsonify(row)

    @admin.get('/campanhas')
    def list_campaigns():
        page = max(1, min(request.args.get('pagina', 1, type=int), 1000000))
        with transaction(connect) as cursor:
            cursor.execute(
                '''
                SELECT id, assunto, criada_em, solicitada_em FROM campanhas_newsletter
                ORDER BY criada_em DESC, id DESC LIMIT 26 OFFSET %s
                ''',
                ((page - 1) * 25,),
            )
            rows = cursor.fetchall()
        return jsonify({'campanhas': rows[:25], 'mais': len(rows) > 25})

    @admin.route('/campanhas/<uuid:campaign_id>', methods=['GET', 'PUT'])
    def campaign(campaign_id):
        campaign_id = str(campaign_id)
        with transaction(connect) as cursor:
            if request.method == 'PUT':
                data = request.get_json(silent=True)
                content = validate_campaign(data, required=False)
                if not content:
                    return jsonify({'erro': 'Confira o assunto e o tamanho do texto.'}), 400
                version = data.get('versao')
                if version:
                    cursor.execute(
                        '''
                        UPDATE campanhas_newsletter SET assunto = %s, corpo = %s, versao = %s
                        WHERE id = %s AND versao::text = %s AND solicitada_em IS NULL
                        ''',
                        (*content, str(uuid4()), campaign_id, version if isinstance(version, str) else ''),
                    )
                else:
                    cursor.execute(
                        '''
                        INSERT INTO campanhas_newsletter (id, assunto, corpo, versao) VALUES (%s, %s, %s, %s)
                        ON CONFLICT (id) DO NOTHING
                        ''',
                        (campaign_id, *content, str(uuid4())),
                    )
                if not cursor.rowcount:
                    return jsonify({'erro': 'A edição mudou em outra sessão. Reabra antes de salvar.'}), 409
            row = campaign_details(cursor, campaign_id)

        if row is None:
            return jsonify({'erro': 'Edição não encontrada.'}), 404
        return jsonify(row)

    @admin.post('/campanhas/teste')
    def test_campaign():
        data = request.get_json(silent=True)
        content = validate_campaign(data)
        recipient = data.get('email', '').strip().lower() if isinstance(data, dict) and isinstance(data.get('email'), str) else ''
        if not content or not email_valid(recipient):
            return jsonify({'erro': 'Informe um assunto, um texto e um e-mail válidos.'}), 400
        if not smtp_configured():
            return jsonify({'erro': 'O envio de e-mail precisa ser configurado.'}), 503
        subject, body = content
        try:
            send_mail(recipient, f'[Teste IWETI] {subject}', f'{body}\n\nEsta é uma edição de teste.')
        except (smtplib.SMTPException, OSError):
            return jsonify({'erro': 'O serviço de e-mail não confirmou o envio de teste.'}), 502
        return jsonify({'sucesso': True})

    @admin.post('/campanhas/<uuid:campaign_id>/enviar')
    def send_campaign(campaign_id):
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('versao'), str) or not email_valid(data.get('operador')):
            return jsonify({'erro': 'Dados de confirmação inválidos.'}), 400
        campaign_id = str(campaign_id)
        with transaction(connect) as cursor:
            cursor.execute(
                'SELECT versao, corpo, solicitada_em FROM campanhas_newsletter WHERE id = %s FOR UPDATE',
                (campaign_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return jsonify({'erro': 'Edição não encontrada.'}), 404
            if row['solicitada_em']:
                return jsonify(campaign_details(cursor, campaign_id))
            if row['versao'] != data['versao'] or not row['corpo']:
                return jsonify({'erro': 'Salve a edição e confira a prévia antes de enviar.'}), 409
            if not smtp_configured():
                return jsonify({'erro': 'O envio de e-mail precisa ser configurado.'}), 503
            try:
                newsletter_settings()
            except ValueError:
                return jsonify({'erro': 'O descadastro da newsletter precisa ser configurado.'}), 503

            cursor.execute('LOCK TABLE inscritos IN SHARE MODE')
            cursor.execute('SELECT count(*) AS quantidade FROM inscritos')
            count = cursor.fetchone()['quantidade']
            if type(data.get('inscritos')) is not int or data['inscritos'] != count or not count:
                return jsonify({'erro': 'A quantidade de inscritos mudou. Atualize a edição e confirme novamente.'}), 409
            enqueue(cursor, campaign_id, data['operador'])
            return jsonify(campaign_details(cursor, campaign_id))

    app.register_blueprint(admin)

    @app.route('/descadastrar/<token>', methods=['GET', 'POST'])
    def unsubscribe(token):
        try:
            signer, _ = newsletter_settings()
            subscriber = signer.loads(token)
        except (ValueError, BadSignature):
            abort(404)
        if type(subscriber) is not int:
            abort(404)
        if request.method == 'POST':
            with transaction(connect) as cursor:
                cursor.execute('DELETE FROM inscritos WHERE id = %s', (subscriber,))
        html = render_template_string(
            '''<!doctype html><html lang="pt-BR"><meta charset="utf-8">
            <title>Descadastro · Newsletter IWETI</title><main>
            {% if confirmed %}<h1>Descadastro concluído</h1><p>O endereço foi removido da lista da IWETI.</p>
            {% else %}<h1>Cancelar inscrição na newsletter IWETI</h1>
            <form method="post"><button>Confirmar descadastro</button></form>{% endif %}
            </main></html>''',
            confirmed=request.method == 'POST',
        )
        return html, 200, {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}

    @app.cli.command('migrate-editorial')
    def migrate_command():
        migrate(migration_connect)
        click.echo('Tabelas de contato e newsletter atualizadas.')

    @app.cli.command('importar-contatos')
    @click.argument('arquivo', type=click.Path(exists=True, dir_okay=False, readable=True))
    @click.option('--remetente', required=True, help='Endereço usado como From no encaminhamento original.')
    @click.option('--aplicar', is_flag=True, help='Grava as mensagens. Sem a opção, apenas confere o arquivo.')
    def import_contacts(arquivo, remetente, aplicar):
        sender = remetente.strip().lower()
        if not email_valid(sender):
            raise click.ClickException('Remetente inválido.')
        contacts = [contact for contact in mbox_contacts(arquivo, sender, email_valid) if contact]
        click.echo(f'{len(contacts)} mensagem(ns) compatível(is).')
        if aplicar:
            with transaction(connect) as cursor:
                cursor.executemany(
                    '''
                    INSERT INTO mensagens_contato (id, nome, email, assunto, mensagem, receber_novidades, recebido_em, inscricao)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'historico') ON CONFLICT (id) DO NOTHING
                    ''',
                    contacts,
                )
                inserted = cursor.rowcount if contacts else 0
            click.echo(f'{inserted} mensagem(ns) importada(s).')

    @app.cli.command('enviar-campanhas')
    @click.option('--once', is_flag=True, help='Processa os envios pendentes e encerra.')
    def worker(once):
        signer, base = newsletter_settings()
        if not smtp_configured():
            raise click.ClickException('Configure as credenciais SMTP para enviar campanhas.')
        while True:
            if not deliver_next(connect, send_mail, signer, base, app.logger):
                if once:
                    return
                time.sleep(5)


def legacy_campaign(connect, data, key):
    content = validate_campaign(data)
    if not content:
        return None
    subject, body = content
    if key:
        try:
            campaign_id = str(UUID(key))
        except ValueError:
            return None
    else:
        campaign_id = str(uuid5(NAMESPACE_URL, f'iweti:newsletter:{subject}\0{body}'))

    with transaction(connect) as cursor:
        cursor.execute(
            '''
            INSERT INTO campanhas_newsletter (id, assunto, corpo, versao) VALUES (%s, %s, %s, %s)
            ON CONFLICT (id) DO NOTHING
            ''',
            (campaign_id, subject, body, str(uuid4())),
        )
        cursor.execute('SELECT assunto, corpo FROM campanhas_newsletter WHERE id = %s FOR UPDATE', (campaign_id,))
        row = cursor.fetchone()
        if (row['assunto'], row['corpo']) != content:
            return None
        enqueue(cursor, campaign_id, 'API')
        cursor.execute('SELECT count(*) AS quantidade FROM entregas_newsletter WHERE campanha_id = %s', (campaign_id,))
        return campaign_id, cursor.fetchone()['quantidade']
