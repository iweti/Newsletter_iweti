SELECT pg_advisory_xact_lock(hashtext('iweti-newsletter:editorial-schema'));

CREATE TABLE IF NOT EXISTS inscritos (
    id SERIAL PRIMARY KEY,
    email TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS mensagens_contato (
    id UUID PRIMARY KEY,
    nome TEXT NOT NULL,
    email TEXT NOT NULL,
    assunto TEXT NOT NULL,
    mensagem TEXT NOT NULL,
    receber_novidades BOOLEAN NOT NULL,
    inscricao TEXT NOT NULL,
    recebido_em TIMESTAMPTZ NOT NULL DEFAULT now(),
    lido_em TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS mensagens_contato_ordem
    ON mensagens_contato (recebido_em DESC, id DESC);
CREATE INDEX IF NOT EXISTS mensagens_contato_nao_lidas
    ON mensagens_contato (recebido_em DESC, id DESC) WHERE lido_em IS NULL;

CREATE TABLE IF NOT EXISTS campanhas_newsletter (
    id UUID PRIMARY KEY,
    assunto TEXT NOT NULL,
    corpo TEXT NOT NULL,
    versao UUID NOT NULL,
    criada_em TIMESTAMPTZ NOT NULL DEFAULT now(),
    enviada_por TEXT,
    solicitada_em TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS entregas_newsletter (
    campanha_id UUID NOT NULL REFERENCES campanhas_newsletter(id),
    inscrito_id INTEGER NOT NULL,
    estado TEXT NOT NULL DEFAULT 'pendente'
        CHECK (estado IN ('pendente', 'enviando', 'aceito', 'falhou', 'incerto', 'cancelado')),
    tentativa_em TIMESTAMPTZ,
    PRIMARY KEY (campanha_id, inscrito_id)
);

CREATE INDEX IF NOT EXISTS entregas_newsletter_pendentes
    ON entregas_newsletter (campanha_id, inscrito_id) WHERE estado = 'pendente';
