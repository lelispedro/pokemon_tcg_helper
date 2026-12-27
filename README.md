# Pokémon TCG Automation

Suite em Python para automatizar o gerenciamento de coleção e compras de cartas de Pokémon TCG: rastreamento de faltantes (`pkmn.gg` → LigaPokémon), otimização matemática de compras por lojas, montagem automatizada de carrinhos, auditoria de entregas e *valuation* histórico com dashboard interativo.

---

## Estrutura do Projeto

```text
Pokemon/
├── .env.example                 # Modelo de variáveis de ambiente
├── .gitignore                   # Ignora dados locais, CSVs, planilhas, bancos, caches e .env
├── iniciar.ps1                  # Sobe Chrome CDP e ativa .venv no terminal atual
├── iniciar_ui.ps1               # Launcher 1-clique da interface web local (app mode)
├── criar_atalho.ps1             # Cria atalho "Pokemon TCG Helper.lnk" na Área de Trabalho
├── pyproject.toml               # Metadados do pacote e dependências
├── requirements.txt             # Dependências para instalação com pip
├── config/
│   └── colecoes.json            # URLs de coleções e overrides de siglas
├── docs/
│   ├── REGRAS_COLECAO.md        # Regras de identificação de variantes/coleção
│   ├── REGRAS_PRECOS_BR.md      # Regras de coleta e filtro de preços (PT-BR, NM/SP)
│   └── prototipo_ui.html        # Protótipo visual navegável da interface web
├── src/
│   └── pokemon_tcg/
│       ├── cli.py               # CLI unificada (`python -m pokemon_tcg <comando>`)
│       ├── config.py            # Caminhos centralizados e leitura de .env/config
│       ├── liga_navegacao.py    # Navegação LigaPokémon e hook de pausa manual
│       ├── faltantes/           # Coleta de faltantes e ofertas (`rastreador.py`)
│       ├── precos/              # Otimização MILP/heurística (`otimizador.py`) e ranking (`ranking_edicoes.py`)
│       ├── carrinho/            # Montagem automática de carrinhos (`montador.py`)
│       ├── auditoria/           # Snapshots, raspagem de pedidos e conciliação
│       ├── valuation/           # Histórico (SQLite/Parquet), raridades (`rarity_lookup.py`) e dashboard HTML
│       └── ui/                  # Servidor FastAPI local (`server.py`, `jobs.py`, `services.py`, `security.py`, `static/`)
├── tests/
│   ├── test_otimizador.py       # Testes do otimizador e ranking de edições
│   ├── test_valuation.py        # Testes do módulo de valuation e raridades
│   └── test_ui_server.py        # Testes da API local, segurança e gerenciador de jobs
└── data/                        # Gerado em execução (não versionado no Git)
```

---

## Instalação

1. **Crie e ative um ambiente virtual (PowerShell):**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

> Se o PowerShell bloquear a execução de scripts `.ps1`, rode uma vez:
> `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`

2. **Instale as dependências e o pacote em modo editável:**

```powershell
pip install -r requirements.txt
pip install -e .
```

> Caso prefira rodar sem `pip install -e .`, defina `$env:PYTHONPATH="src"` antes dos comandos.

3. **Instale os navegadores do Playwright (se ainda não tiver):**

```powershell
playwright install chromium
```

---

## Configuração

1. Copie `.env.example` para `.env` e ajuste se necessário:

```powershell
Copy-Item .env.example .env
```

Variáveis disponíveis no `.env`:
- `CDP_ENDPOINT`: endereço do Chrome com depuração remota (padrão `http://127.0.0.1:9222`).
- `POKEMON_DATA_DIR`: diretório base onde CSVs, planilhas, bancos e relatórios são salvos (padrão `data`).
- `PRECO_MAX_CARTA`: teto padrão em BRL por carta no otimizador (padrão `20.0`, ou `none` para sem limite).
- `MAX_LOJAS`: limite padrão de lojas no relatório detalhado (padrão `4`).
- `TOP_LOJAS_RANKING`: quantidade de lojas no ranking de cobertura (padrão `15`).
- `BUDGET_TARGET`: orçamento alvo padrão em BRL para a soma das cartas, sem frete (padrão `none`).
- `PRIORITY_SETS`: edições prioritárias separadas por vírgula, ex.: `SCR,JTG` (padrão vazio).
- `STRICT_SETS`: `true` para restringir a otimização apenas às `PRIORITY_SETS` (padrão `false`).
- `MODO_SIMULACAO`: `true` para simular montagem de carrinho sem clicar em comprar (padrão `true`).

2. Edite [config/colecoes.json](config/colecoes.json) para ajustar:
   - `colecoes_rastreador`: lista de URLs usadas pelo comando `rastrear`.
   - `colecoes_snapshot`: lista de URLs usadas pelo comando `snapshot`.
   - `mapa_siglas_override`: mapa de siglas quando o código do `pkmn.gg` difere da LigaPokémon (ex.: `"pitch-black": "PBL"`).

3. Para fluxos que usam navegador autenticado (`rastrear`, `carrinho`, `snapshot`, `raspar-pedido`, `valuation` sem `--mock`), inicialize o Chrome com a porta CDP ativa e ative a `.venv` no mesmo terminal com um único comando:

```powershell
. .\iniciar.ps1
```

> O script [iniciar.ps1](iniciar.ps1) lê a porta de `CDP_ENDPOINT` no `.env` (padrão `9222`), abre o Chrome com perfil dedicado (`%LocalAppData%\PokemonTCG_ChromeProfile`) caso ainda não esteja respondendo e ativa a `.venv` na sessão atual. Se preferir iniciar manualmente: `chrome.exe --remote-debugging-port=9222`.

---

## Referência Completa de Comandos e Parâmetros

Com o pacote instalado (`pip install -e .`), todos os comandos podem ser executados com `python -m pokemon_tcg <comando> [opções]` ou diretamente com `pokemon-tcg <comando> [opções]`.

### 1. `rastrear` — Mapeamento de faltantes e coleta de ofertas
Conecta ao Chrome via CDP, lê as cartas faltantes das coleções configuradas no `pkmn.gg` e coleta até as 20 primeiras ofertas válidas (PT-BR, NM/SP) na LigaPokémon, salvando em `data/edicoes/liga_<slug>.csv`.

- **Configuração:** `colecoes_rastreador` em `config/colecoes.json` e `CDP_ENDPOINT` / `POKEMON_DATA_DIR` no `.env`.

| Parâmetro | Obrigatório | Padrão | Descrição |
| --- | --- | --- | --- |
| `--limpar` | Não | Desativado | Apaga todos os CSVs (`*.csv`), temporários (`*.tmp`) e cache de sprites (`sprite_cache.json`) em `data/edicoes/` antes de iniciar o rastreamento do zero. |

```powershell
# Retoma a coleta aproveitando CSVs já salvos
python -m pokemon_tcg rastrear

# Limpa CSVs e cache anteriores e rastreia tudo do zero
python -m pokemon_tcg rastrear --limpar
```

---

### 2. `otimizar` — Otimização de compras por loja
Consolida os CSVs de `data/edicoes/`, calcula o ranking de edições (`ranking_edicoes.csv`) com base na média de preços e no último snapshot de `valuation`, e resolve a combinação de lojas que maximiza a cobertura de cartas únicas com o menor número de lojas e menor subtotal, gerando relatórios `.csv` e `.xlsx` em `data/compras/`.

> **Premissa de orçamento e lojas:** o modelo **não** calcula nem simula valores de frete; o `--orcamento` (`budget_target`) aplica-se exclusivamente à soma do preço das cartas, priorizando concentrar as compras na menor quantidade de lojas possível.

| Parâmetro | Obrigatório | Padrão | Descrição |
| --- | --- | --- | --- |
| `--teto TETO` | Não | `PRECO_MAX_CARTA` (`20.0`) | Teto máximo em BRL por carta (ex.: `15.0`). Aceita `none`, `null`, `sem` ou `ilimitado` para rodar sem teto. |
| `--orcamento ORCAMENTO`, `--budget ORCAMENTO` | Não | `BUDGET_TARGET` (`none`) | Orçamento alvo total em BRL para a soma das cartas, sem frete (ex.: `200.0` ou `none`). |
| `--edicao EDICOES`, `--set EDICOES` | Não | `PRIORITY_SETS` (todas) | Edição(ões) prioritária(s) por sigla ou nome (pode repetir a flag ou separar por vírgula, ex.: `--edicao SCR,JTG`). |
| `--estrito`, `--strict-sets` | Não | `STRICT_SETS` (`false`) | Quando ativado junto de `--edicao`, considera **apenas** cartas das edições informadas. Sem `--estrito`, prioriza essas edições mas aproveita orçamento restante com outras coleções nas lojas já selecionadas. |
| `--ranking-edicoes` | Não | Desativado | Prioriza automaticamente as coleções mais baratas para completar segundo o ranking de edições (`ranking_edicoes.csv`). |
| `--max-lojas MAX_LOJAS` | Não | `MAX_LOJAS` (`4`) | Quantidade máxima de lojas para o carrinho detalhado (`melhor_carrinho_detalhado.csv`). |

```powershell
# Modo padrão (todas as edições com peso igual, teto R$ 20,00)
python -m pokemon_tcg otimizar

# Sem teto por carta e com teto customizado
python -m pokemon_tcg otimizar --teto 15.0
python -m pokemon_tcg otimizar --teto none

# Orçamento alvo de R$ 200,00 priorizando Stellar Crown (inclui outras coleções nas mesmas lojas se sobrar orçamento)
python -m pokemon_tcg otimizar --orcamento 200 --edicao SCR

# Orçamento alvo de R$ 200,00 restrito apenas a Stellar Crown e Journey Together
python -m pokemon_tcg otimizar --orcamento 200 --edicao SCR,JTG --estrito

# Orçamento alvo de R$ 200,00 priorizando automaticamente as coleções mais baratas para completar
python -m pokemon_tcg otimizar --orcamento 200 --ranking-edicoes
```

---

### 3. `carrinho` — Montagem automática de carrinhos na LigaPokémon
Lê o carrinho otimizado em `data/compras/`, valida cada anúncio na LigaPokémon via Chrome CDP e registra o progresso em `data/compras/log_carrinhos_liga.csv`.

| Parâmetro | Obrigatório | Padrão | Descrição |
| --- | --- | --- | --- |
| `--arquivo ARQUIVO` | Não | `data/compras/melhor_carrinho_detalhado.csv` | Caminho explícito para o CSV do carrinho. |
| `--loja LOJA` | Não | Todas | Processa apenas uma loja específica (nome exato). |
| `--edicao EDICAO` | Não | Todas | Processa apenas cartas de uma edição específica (ex.: `DRI` ou `'Destined Rivals'`). |
| `--cenario CENARIO` | Não | — | Seleciona um cenário por limite máximo de lojas (ex.: `3` usa `data/compras/carrinho_cenario_3_lojas.csv`). |
| `--best` | Não | Desativado | Processa o carrinho inteiro (todas as cartas e todas as lojas, ignorando `--loja` e `--edicao`). |
| `--abas ABAS` | Não | `1` | Quantidade de abas paralelas da LigaPokémon. |
| `--executar` | Não | `false` (`MODO_SIMULACAO=true`) | Desativa o modo simulação e clica de fato em **Comprar** na LigaPokémon. |

```powershell
# Simulação (padrão seguro, não clica em Comprar)
python -m pokemon_tcg carrinho

# Simular apenas um cenário e uma loja específica
python -m pokemon_tcg carrinho --cenario 3 --loja "PlayGround"

# Executar compras reais com 2 abas paralelas
python -m pokemon_tcg carrinho --best --abas 2 --executar
```

---

### 4. `snapshot` — Snapshot completo da coleção no `pkmn.gg`
Captura um snapshot completo (`Obtida` vs. `Faltante`) de todas as coleções em `colecoes_snapshot` e gera um CSV auto-numerado em `data/auditoria/snapshots/snapshot_pkmn_NNN.csv`.

- **Parâmetros de CLI:** este comando não recebe flags de linha de comando.
- **Configuração:** `colecoes_snapshot` e `mapa_siglas_override` em `config/colecoes.json`, além de `CDP_ENDPOINT` no `.env`.

```powershell
python -m pokemon_tcg snapshot
```

---

### 5. `raspar-pedido` — Raspagem de pedido na LigaPokémon
Raspa os itens de um pedido específico na aba aberta `?view=mp/compras` da LigaPokémon e salva em `data/auditoria/pedidos/pedido_<PEDIDO>.csv`.

| Parâmetro | Obrigatório | Padrão | Descrição |
| --- | --- | --- | --- |
| `--pedido PEDIDO` | **Sim** | — | Código do pedido na LigaPokémon (ex.: `MP1399526`). |

```powershell
python -m pokemon_tcg raspar-pedido --pedido MP1399526
```

---

### 6. `comparar` — Reconciliação de entrega por loja
Compara snapshots `pkmn.gg` pré e pós-conferência contra o CSV raspado de um pedido para uma loja específica, gerando relatório em `data/auditoria/relatorios/`.

| Parâmetro | Obrigatório | Padrão | Descrição |
| --- | --- | --- | --- |
| `--pre PRE` | **Sim** | — | Caminho do snapshot `pkmn.gg` **antes** da conferência. |
| `--pos POS` | **Sim** | — | Caminho do snapshot `pkmn.gg` **depois** da conferência. |
| `--pedido PEDIDO` | **Sim** | — | Caminho do CSV raspado do pedido (`pedido_<COD>.csv`). |
| `--loja LOJA` | **Sim** | — | Nome exato da loja a auditar. |
| `--sem-interacao` | Não | Desativado | Pula perguntas interativas no terminal para itens faltantes ou marcados fora da loja. |

```powershell
python -m pokemon_tcg comparar `
  --pre data/auditoria/snapshots/snapshot_pkmn_004.csv `
  --pos data/auditoria/snapshots/snapshot_pkmn_005.csv `
  --pedido data/auditoria/pedidos/pedido_MP1399526.csv `
  --loja "PlayGround"
```

---

### 7. `valuation` — Histórico de preços e valuation da coleção
Lê um snapshot da coleção, consulta cache SQLite e preços na LigaPokémon (ou fetcher simulado) e grava o histórico em `data/valuation/analytics/`.

| Parâmetro | Obrigatório | Padrão | Descrição |
| --- | --- | --- | --- |
| `--snapshot SNAPSHOT` | **Sim** | — | Caminho do snapshot de entrada (`.json` ou `.csv`). |
| `--ttl-hours TTL_HOURS` | Não | `72` | Tempo de validade (em horas) do cache SQLite antes de reconsultar preços. |
| `--batch-size BATCH_SIZE` | Não | `10` | Tamanho do lote de commit no SQLite, Parquet e CSV consolidado. |
| `--date DATE` | Não | Data de hoje | Data da coleta no formato `YYYY-MM-DD`. |
| `--mock` | Não | Desativado | Usa fetcher simulado para testes offline (sem abrir/conectar ao navegador). |

```powershell
python -m pokemon_tcg valuation --snapshot data/auditoria/snapshots/snapshot_pkmn_005.csv
python -m pokemon_tcg valuation --snapshot data/auditoria/snapshots/snapshot_pkmn_005.csv --ttl-hours 24 --mock
```

---

### 8. `dashboard` — Gerador de Dashboard HTML Interativo
Lê `historico_granular.parquet` e `historico_consolidado.csv` de forma segura (com cópia isolada para rodar em paralelo ao scraper) e gera `data/valuation/dashboard_colecao.html`.

| Parâmetro | Obrigatório | Padrão | Descrição |
| --- | --- | --- | --- |
| `--parquet PARQUET` | Não | `data/valuation/analytics/historico_granular.parquet` | Caminho para o arquivo Parquet granular. |
| `--csv CSV` | Não | `data/valuation/analytics/historico_consolidado.csv` | Caminho para o CSV consolidado. |
| `--output OUTPUT` | Não | `data/valuation/dashboard_colecao.html` | Caminho do arquivo HTML de saída. |
| `--tmp-dir TMP_DIR` | Não | `data/valuation/tmp_dashboard_src` | Pasta temporária isolada para leitura segura. |
| `--watch-interval WATCH_INTERVAL` | Não | `0` | Se `> 0`, regenera o dashboard em loop a cada `N` segundos enquanto o `valuation` roda. |

```powershell
python -m pokemon_tcg dashboard
python -m pokemon_tcg dashboard --watch-interval 30
```

---

### 9. `ui` — Interface Web Local (FastAPI)
Inicia o servidor web local restrito a `127.0.0.1` servindo as abas operacionais (Visão Geral, Rastreamento, Otimizador, Carrinhos, Auditoria e Valuation), streaming de logs via SSE, controle de pausa não-bloqueante (`[c / m / r / p / s]`), interrupção global de jobs e controle de Chrome CDP.

| Parâmetro | Obrigatório | Padrão | Descrição |
| --- | --- | --- | --- |
| `--host HOST` | Não | `127.0.0.1` | Endereço de bind (restrito a `127.0.0.1` / `localhost`). |
| `--port PORT` | Não | `8000` | Porta HTTP local. |
| `--no-browser` | Não | Desativado | Não abre o navegador automaticamente ao iniciar. |

```powershell
python -m pokemon_tcg ui
python -m pokemon_tcg ui --port 8000 --no-browser
```

---

## Interface Web (1-Clique)

Para abrir o painel web local (`http://127.0.0.1:8000`) sem usar o terminal:

```powershell
.\iniciar_ui.ps1
```

Para criar o atalho **Pokemon TCG Helper** na Área de Trabalho:

```powershell
.\criar_atalho.ps1
```

---

## Testes

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```
