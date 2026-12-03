import os
import smtplib
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from flask import Flask
from psycopg2 import sql

from editorial import configure_editorial, deliver_next, migrate, newsletter_settings, transaction


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'Configure TEST_DATABASE_URL para os testes PostgreSQL.')
class NewsletterTests(unittest.TestCase):
    def setUp(self):
        self.url = os.environ['TEST_DATABASE_URL']
        self.schema = f'test_editorial_{uuid4().hex}'
        self.addCleanup(self.drop_schema)
        with transaction(lambda: psycopg2.connect(self.url)) as cursor:
            cursor.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        migrate(self.connect)
        with transaction(self.connect) as cursor:
            cursor.execute("INSERT INTO inscritos (email) VALUES ('visitante@example.test')")
        with patch.dict(os.environ, {
            'UNSUBSCRIBE_SECRET': 'teste-editorial-local-com-mais-de-32-caracteres',
            'NEWSLETTER_PUBLIC_URL': 'https://api.example.test',
        }):
            self.signer, self.base = newsletter_settings()
        self.mail = []
        self.app = Flask(__name__)
        configure_editorial(
            self.app, self.connect, self.connect, lambda: True, self.send,
            lambda value: isinstance(value, str) and '@' in value, lambda: True,
        )
        self.client = self.app.test_client()

    def connect(self):
        return psycopg2.connect(self.url, options=f'-c search_path={self.schema}')

    def drop_schema(self):
        with transaction(lambda: psycopg2.connect(self.url)) as cursor:
            cursor.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(self.schema)))

    def send(self, recipient, subject, body):
        self.mail.append((recipient, subject, body))

    def queue_twice(self):
        route = f'/admin/campanhas/{uuid4()}'
        draft = self.client.put(route, json={'assunto': 'Novidade', 'corpo': 'Texto da edição.'})
        self.assertEqual(draft.status_code, 200)
        details = {'versao': draft.json['versao'], 'inscritos': 1, 'operador': 'editor@example.test'}
        with patch.dict(os.environ, {
            'UNSUBSCRIBE_SECRET': 'teste-editorial-local-com-mais-de-32-caracteres',
            'NEWSLETTER_PUBLIC_URL': 'https://api.example.test',
        }):
            first = self.client.post(route + '/enviar', json=details)
            second = self.client.post(route + '/enviar', json=details)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json['solicitada_em'], second.json['solicitada_em'])
        self.assertEqual(second.json['entregas'], {'pendente': 1})
        return route

    def test_retry_of_confirmation_enqueues_each_subscriber_once(self):
        route = self.queue_twice()
        self.assertTrue(deliver_next(self.connect, self.send, self.signer, self.base, self.app.logger))
        self.assertFalse(deliver_next(self.connect, self.send, self.signer, self.base, self.app.logger))
        self.assertEqual(len(self.mail), 1)
        self.assertIn('/descadastrar/', self.mail[0][2])
        self.assertEqual(self.client.get(route).json['entregas'], {'aceito': 1})

    def test_uncertain_smtp_attempt_is_recorded_without_automatic_retry(self):
        route = self.queue_twice()

        def interrupted(*args):
            self.send(*args)
            raise smtplib.SMTPServerDisconnected('Resposta SMTP perdida.')

        self.assertTrue(deliver_next(self.connect, interrupted, self.signer, self.base, self.app.logger))
        self.assertFalse(deliver_next(self.connect, self.send, self.signer, self.base, self.app.logger))
        self.assertEqual(len(self.mail), 1)
        self.assertEqual(self.client.get(route).json['entregas'], {'incerto': 1})
