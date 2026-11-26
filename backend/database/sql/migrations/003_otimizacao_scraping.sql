BEGIN;

-- Registra quando ementas e equivalências foram consultadas no SIGAA,
-- evitando novas consultas repetidas quando os campos legitimamente não existem.
ALTER TABLE public.disciplina
    ADD COLUMN IF NOT EXISTS detalhes_consultados_em timestamp without time zone;

-- Métricas e rastreabilidade detalhada por execução do scraper.
ALTER TABLE public.scraping_logs
    ADD COLUMN IF NOT EXISTS departamentos_esperados integer DEFAULT 0,
    ADD COLUMN IF NOT EXISTS departamentos_concluidos integer DEFAULT 0,
    ADD COLUMN IF NOT EXISTS departamentos_com_erro integer DEFAULT 0,
    ADD COLUMN IF NOT EXISTS requisicoes_http integer DEFAULT 0,
    ADD COLUMN IF NOT EXISTS tentativas_retry integer DEFAULT 0,
    ADD COLUMN IF NOT EXISTS duracao_total_s double precision,
    ADD COLUMN IF NOT EXISTS tempo_http_s double precision,
    ADD COLUMN IF NOT EXISTS tempo_parsing_s double precision,
    ADD COLUMN IF NOT EXISTS tempo_persistencia_s double precision,
    ADD COLUMN IF NOT EXISTS detalhes_execucao text;

-- Índices para chaves estrangeiras usadas em filtros e junções da API.
CREATE INDEX IF NOT EXISTS idx_disciplina_departamento_id
    ON public.disciplina USING btree (departamento_id);

CREATE INDEX IF NOT EXISTS idx_professor_departamento_id
    ON public.professores USING btree (departamento_id);

CREATE INDEX IF NOT EXISTS idx_disciplina_professores_professor
    ON public.disciplina_professores USING btree (professor_id);

CREATE INDEX IF NOT EXISTS idx_turma_professores_professor
    ON public.turma_professores USING btree (professor_id);

COMMIT;
