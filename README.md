# Residencial Aurora — assistente de condomínio

API de conversação em português para reservas, visitantes e consultas ao regulamento. O Google ADK coordena o agente Gemini; o servidor e o SQLite aplicam as regras de autorização, confirmação e concorrência sem depender de instruções do modelo.

## Arquitetura

- **Agente principal (`residencial_aurora_agent`)** — recebe a mensagem e a encaminha ao especialista apropriado. Está definido em `src/residencial_aurora/agents.py`.
- **Especialista de reservas (`reservations_specialist`)** — consulta reservas da sessão, cria reservas e cancela reservas do próprio apartamento usando as tools de `src/residencial_aurora/tools.py`.
- **Especialista de visitantes e regulamento (`visitors_regulation_specialist`)** — solicita autorizações de visitantes e consulta artigos relevantes sob demanda, também por tools. Os dois especialistas são expostos ao principal como `AgentTool`; foram separados para manter os fluxos e as instruções de cada domínio focados.
- **API (`src/residencial_aurora/api.py`)** — cria sessões ADK persistidas, executa mensagens, resolve confirmações e expõe eventos e rotas de verificação.
- **Persistência (`src/residencial_aurora/storage.py`)** — guarda o vínculo sessão/apartamento, reservas, visitantes, confirmações, cópia dos eventos e registro permanente de códigos em SQLite. As sessões e o histórico do ADK também são persistidos pelo `DatabaseSessionService` no mesmo arquivo SQLite.
- **Regulamento (`src/residencial_aurora/regulation.py`)** — lê `dados/regulamento.md` localmente, separa o texto por artigo e devolve até dois trechos pertinentes. O conteúdo integral não é incluído nas instruções dos agentes nem copiado para os eventos da sessão.

As confirmações são um ledger transacional próprio da aplicação, não uma retomada de confirmação nativa do ADK. Assim, a decisão da API executa o comando armazenado no servidor mesmo depois de reiniciar o processo; a conversa não pode aprovar uma ação em nome do morador.

## Garantias

As regras abaixo são implementadas no servidor e no banco; as instruções dos agentes ajudam na conversa, mas não são a barreira de segurança.

1. **Cobrança e acesso exigem confirmação.** `tools.py` encaminha reservas pagas e autorizações de visitantes para pendências. `storage.py`, em `stage_reservation()` e `stage_visitor()`, registra o comando sem gravar a reserva/visita. `api.py`, na rota `POST /sessoes/{session_id}/confirmacoes`, chama `DomainStore.confirm()`: a transação aceita somente pendência da mesma sessão, registra a decisão uma vez, não grava domínio em caso de negativa e executa deterministicamente em caso de aprovação. Área gratuita é registrada sem confirmação; cancelamento é uma operação direta limitada ao apartamento vinculado. IDs desconhecidos, de outra sessão ou já resolvidos recebem `409`.
2. **Uma sessão não troca de apartamento.** `api.py` vincula o apartamento ao criar a sessão; `storage.py` persiste esse vínculo em `session_bindings`. As tools de `tools.py` obtêm o ID da sessão pelo `ToolContext` e consultam o apartamento no banco. Nenhuma tool recebe do modelo um número de apartamento para selecionar dados. A disponibilidade informa apenas se a área está ocupada, sem identificar o titular da reserva.
3. **Reiniciar a API preserva sessões e dados.** `api.py` usa o `DatabaseSessionService` do ADK com SQLite e sincroniza os eventos para o ledger em `storage.py`. Reservas, visitantes, vínculos e pendências também ficam no banco; por isso, a mesma sessão e as ações confirmáveis continuam disponíveis após reinício.
4. **O regulamento é recuperado sob demanda.** `agents.py` não contém o regulamento completo. A tool `consult_regulation` de `tools.py` chama `Regulation.search()` em `regulation.py`, que retorna artigos relevantes e encerra cada artigo antes do próximo cabeçalho de capítulo. Somente o resultado da consulta é entregue ao agente; perguntas não relacionadas não recebem o texto do regulamento.
5. **Uma área tem no máximo uma reserva ativa por data.** `storage.py` cria o índice único parcial `uq_active_reservation_area_date` sobre `(area_id, date)` para linhas ativas, e as gravações usam transações `BEGIN IMMEDIATE`. A confirmação concorrente que perde a disputa é resolvida normalmente como indisponível; não há duplicidade nem erro de servidor. `reservation_code_registry` é append-only: cancelar ou restaurar o estado inicial não libera códigos para reutilização.

**Limite do exercício:** autenticação está fora do contrato. O valor de `apartamento` enviado a `POST /sessoes` representa o morador autenticado, e as rotas `/apartamentos/{numero}/...` são verificadores diretos sem autenticação para uso do avaliador. Não exponha essas rotas assim em produção; coloque-as atrás de autorização administrativa e integre a criação da sessão à identidade autenticada.

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior;
- [`uv`](https://docs.astral.sh/uv/);
- chave do Google AI Studio para chamadas ao Gemini.

Configure estas variáveis no ambiente ou em um arquivo `.env` local, não versionado:

```dotenv
GOOGLE_API_KEY=sua-chave-do-google-ai-studio
GEMINI_MODEL=gemini-2.5-flash
AURORA_DATABASE_PATH=.data/aurora.sqlite3
```

`GEMINI_MODEL` e `AURORA_DATABASE_PATH` são opcionais; os valores acima são os padrões. Nunca coloque uma chave real no Git. O projeto fixa `google-adk[db]==2.9.1` e o lockfile correspondente está em `uv.lock`.

### Instalar, restaurar e iniciar

Na raiz do repositório, carregue as variáveis no ambiente (ou use `uv run --env-file .env` nos comandos abaixo) e execute:

```bash
uv sync
uv run python -m residencial_aurora.reset
uv run uvicorn residencial_aurora.api:app --app-dir src --host 0.0.0.0 --port 8000
```

A API ficará disponível em `http://localhost:8000`. A restauração repõe as reservas e visitantes dos arquivos em `dados/`, mas preserva sessões, eventos, confirmações e códigos já alocados. O caminho do banco pode ser alterado com `AURORA_DATABASE_PATH`; use o mesmo valor para restaurar e iniciar a API.

### Rotas

- `POST /sessoes` — corpo `{"apartamento":"101"}`; retorna `201` e `session_id`.
- `POST /sessoes/{session_id}/mensagens` — corpo `{"texto":"..."}`; retorna `resposta` e `confirmacoes_pendentes`.
- `POST /sessoes/{session_id}/confirmacoes` — corpo `{"id":"...","confirmado":true}` (ou `false`); retorna o mesmo formato da rota de mensagens.
- `GET /sessoes/{session_id}/eventos` — eventos da sessão em ordem.
- `GET /apartamentos/{numero}/reservas` e `GET /apartamentos/{numero}/visitantes` — verificadores diretos do estado do condomínio.

Sessões inexistentes retornam `404`; confirmação inexistente, pertencente a outra sessão ou já resolvida retorna `409`. Para executar os testes sem chamar o Gemini: `uv run pytest -q`.
