# Pokémon TCG Automation

Suite em Python para automatizar o gerenciamento de coleção e compras de cartas de Pokémon TCG: rastreamento de faltantes (`pkmn.gg` → LigaPokémon), otimização matemática de compras por lojas, montagem automatizada de carrinhos, auditoria de entregas e *valuation* histórico com dashboard interativo.

---

## Estrutura do Projeto

```text
Pokemon/
├── .env.example                 # Modelo de variáveis de ambiente
├── .gitignore                   # Ignora dados locais, CSVs, planilhas, bancos, caches e .env
├── pyproject.toml               # Metadados do pacote e dependências
├── requirements.txt             # Dependências para instalação com pip
├── config/
│   └── colecoes.json            # URLs de coleções e overrides de siglas
├── docs/
│   ├── REGRAS_COLECAO.md        # Regras de identificação de variantes/coleção
│   └── REGRAS_PRECOS_BR.md      # Regras de coleta e filtro de preços (PT-BR, NM/SP)
├── src/
│   └── pokemon_tcg/
│       ├── cli.py               # CLI unificada (`python -m pokemon_tcg <comando>`)
│       ├── config.py            # Caminhos centralizados e leitura de .env/config
│       ├── faltantes/           # Coleta de faltantes e ofertas (`rastreador.py`)
│       ├── precos/              # Otimização MILP/heurística de lojas (`otimizador.py`)
│       ├── carrinho/            # Montagem automática de carrinhos (`montador.py`)
│       ├── auditoria/           # Snapshots, raspagem de pedidos e conciliação
│       └── valuation/           # Histórico de preços (SQLite/Parquet) e dashboard HTML
├── tests/
│   └── test_valuation.py        # Testes unitários
└── data/                        # Gerado em execução (não versionado no Git)
```

---

## Instalação

1. **Crie e ative um ambiente virtual:**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

2. **Instale as dependências e o pacote em modo editável:**

```powershell
pip install -r requirements.txt
pip install -e .
```

> Caso prefira rodar sem `pip install -e .`, defina `PYTHONPATH=src` (ex.: `$env:PYTHONPATH="src"` no PowerShell).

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
- `POKEMON_DATA_DIR`: diretório onde CSVs, planilhas, bancos e relatórios são salvos (padrão `data`).
- `PRECO_MAX_CARTA`: teto padrão em BRL por carta no otimizador (ex.: `20.0` ou `none`).
- `MAX_LOJAS`: limite padrão de lojas no relatório detalhado (padrão `4`).
- `TOP_LOJAS_RANKING`: quantidade de lojas no ranking de cobertura (padrão `15`).
- `MODO_SIMULACAO`: `true` para simular montagem de carrinho sem clicar em comprar.

2. Edite `config/colecoes.json` para ajustar as URLs de coleções rastreadas e o mapa de siglas (`mapa_siglas_override`).

3. Para fluxos que usam navegador autenticado (`rastrear`, `carrinho`, `snapshot`, `raspar-pedido`, `valuation`), inicie o Chrome com a porta CDP ativa:

```powershell
chrome.exe --remote-debugging-port=9222
```

---

## Como Executar Cada Etapa

Com o pacote instalado (`pip install -e .`), você pode usar `pokemon-tcg <comando>` ou `python -m pokemon_tcg <comando>`:

### 1. Mapeamento de faltantes e coleta de preços
```powershell
python -m pokemon_tcg rastrear
```
Salva os CSVs por edição em `data/edicoes/`.

### 2. Otimização de compras (menor número de lojas/preço)
```powershell
python -m pokemon_tcg otimizar --teto 20.0
```
Gera os relatórios consolidados (`.csv` e `.xlsx`) em `data/compras/`.

### 3. Montagem automática de carrinhos na LigaPokémon
```powershell
# Modo simulação (padrão):
python -m pokemon_tcg carrinho

# Para adicionar itens de fato ao carrinho:
python -m pokemon_tcg carrinho --executar
```

### 4. Auditoria de pedidos e entregas
```powershell
# Captura snapshot completo do pkmn.gg (antes ou depois de receber o pedido)
python -m pokemon_tcg snapshot

# Raspa itens de um pedido na LigaPokémon
python -m pokemon_tcg raspar-pedido --pedido MP1399526

# Compara snapshots pré e pós para conferir a entrega de uma loja
python -m pokemon_tcg comparar --help
```

### 5. Valuation e Dashboard HTML
```powershell
# Atualiza histórico e cache de preços
python -m pokemon_tcg valuation --help

# Gera o dashboard HTML em data/valuation/dashboard_colecao.html
python -m pokemon_tcg dashboard
```

---

## Testes

```powershell
$env:PYTHONPATH="src"
python -m unittest discover -s tests -v
```
