-- Memória de trabalho do bot do Telegram (service `mensageiro` do stack claude-pi), uma linha por pessoa: a lista
-- que o bot mostrou por último (numerada), a ação esperando confirmação e os pedidos de IA que ele acompanha.
-- O app valida o teto (64 KB serializado) antes de gravar; parear e desparear apagam a linha.
-- Idempotente: pode ser aplicada de novo sem erro. Sem BEGIN/COMMIT e sem CONCURRENTLY.
-- DEPENDE da 013 (pessoa) e da 018 (mensageiro). A 016 está reservada ao login (#68).

CREATE TABLE IF NOT EXISTS estado_mensageiro (
    pessoa_id      BIGINT       PRIMARY KEY REFERENCES pessoa (id),
    estado         JSONB        NOT NULL CHECK (jsonb_typeof(estado) = 'object'),
    atualizado_em  TIMESTAMPTZ  NOT NULL DEFAULT now()
);
