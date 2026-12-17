# Regras de Coleção e Mapeamento DOM / Network — `pkmn.gg`

Documento de referência gerado a partir da inspeção da aba aberta do `pkmn.gg` (`https://www.pkmn.gg/series/scarlet-violet/paldea-evolved`), na visualização **Grid**, filtrada por **Need** e configurada em **Collecting: Master Set**.

---

## 1. Regras de Negócio da Coleção

- **Escopo do Set:** apenas o **Master Set base** — **1 carta por slot numerado**, de `#001` até o total do set (incluindo secretas; ex.: `193 + 86 Secret = 279` em *Paldea Evolved*).
- **Unidade de extração:** cada card visível no **Grid** filtrado por **Need** representa **1 carta faltante**, e a **variante alvo** é determinada pelos **espaços vazios** (`.tcgds-variant-checkmark` sem `--checked`) do próprio card.
- **Badges de variantes extras:** ignorar badges como `+1 Variant`, `+3 Variants`, `+12 Variants` (não extrair sub-variantes promocionais/extras separadamente).
- **Fluxo Multi-Edição e Consolidação:**
  - O scraping das cartas faltantes e dos anúncios nos marketplaces BR será executado **separadamente por edição/coleção** (ex.: rodando uma coleção por vez a partir da respectiva URL do `pkmn.gg`).
  - Ao final das coletas de todas as edições selecionadas, **todos os CSVs/datasets individuais serão concatenados em um único dataset consolidado** (mantendo a coluna `Edição` em cada linha) **antes** de rodar a otimização de combinação de lojas — permitindo encontrar combinações de lojas que atendam cartas de múltiplas coleções no mesmo pedido.
  - Para identificar a sigla da edição usada na LigaPokémon (`ed=PAL`, etc.) em cada coleção, utilizar os metadados do próprio `pkmn.gg` (`set.tcgPlayerSetCode` ou o código presente em `card.tcgLiveCode` / `card.tcgPlayerMassEntry`, ex.: `"Skiploom PAL 2"` / `"Skiploom [PAL]"`).

> **Regra prática dos espaços vazios (ver Seção 5):**
> - Se o card já tem **Normal** (ou **Holofoil**) preenchido e apenas **Reverse Holofoil** está vazio (ex.: `#002 Skiploom`, `#043 Gyarados`), a variante necessária para cotação é **`Reverse Holofoil`** (`Reverse Foil` nos marketplaces BR).
> - Se apenas **Normal** está vazio, a variante necessária é **`Normal`**.
> - Se apenas **Holofoil** existe e está vazio (ex.: Illustration Rares `#194 Heracross`, `#195 Tropius`, ou Hyper Rares `#272 Skeledirge ex`), a variante necessária é **`Holofoil`**.
> - Se mais de um espaço estiver vazio no mesmo card, extrair a lista `variantes_faltantes` (ex.: `["Normal", "Reverse Holofoil"]`) para cotar cada variante necessária na sua respectiva versão exata.

---

## 2. Seletores CSS Exatos (Grid filtrado por `Need`)

O `pkmn.gg` utiliza classes geradas pelo `react-native-unistyles` (`unistyles_<hash>`), cujos hashes podem mudar em novos deploys do site. Por isso, abaixo estão documentados **tanto os seletores estruturais estáveis** (recomendados para o script) **quanto as classes exatas observadas na inspeção**.

### 2.1. Container do Grid e Cards Visíveis

| Elemento | Seletor Estrutural (Recomendado) | Classe Atual Observada | Observações |
| :--- | :--- | :--- | :--- |
| **Container do Grid** | Pai direto dos cards (`div:has(> div[style*="content-visibility: auto"] a[href^="/series/"])`) | `div.unistyles_zj5qvhhyvn` | Contém 1 filho direto por carta filtrada (ex.: `66` filhos para `Need (66)`). |
| **Card individual (montado)** | `:scope > div[style*="content-visibility: auto"]:has(a[href^="/series/"])` | `div.unistyles_3pfm8bekjv` | Cada card montado representa uma carta faltante. |
| **Placeholder não carregado** | `:scope > div[aria-hidden="true"]` | *(sem classe)* | `style="min-height: 360px; width: 100%;"` — indica card ainda não montado pelo scroll. |
| **Badge de variantes extras (ignorar)** | `div:has(> span) ` com texto `/\+\d+\s*Variant/i` dentro da barra de checkmarks | `div.unistyles_2bhxdjiof7v > div.unistyles_f82ro4k09n` | Exibe `+1 Variant`, `+3 Variants`, etc. Deve ser ignorado. |

### 2.2. Campos Extraídos por Card

Dentro de cada card individual (`card`):

| Campo | Seletor CSS Estrutural (Recomendado) | Classe Atual Observada | Como Extrair | Exemplo Real |
| :--- | :--- | :--- | :--- | :--- |
| **Nome da carta** | `a[href^="/series/"]` | `div.unistyles_1k2mbjj2s42 > a` | `link.textContent.trim()` | `Skiploom` |
| **URL individual no pkmn.gg** | `a[href^="/series/"]` | `div.unistyles_1k2mbjj2s42 > a` | `link.href` (absoluta) ou `link.getAttribute('href')` (relativa) | `https://www.pkmn.gg/series/scarlet-violet/paldea-evolved/002` |
| **Número no set** | `div` folha cujo texto casa `/^#\d+/` (na linha inferior do card) | `div.unistyles_qnrdto07v9` (dentro de `div.unistyles_1zf5t71nbh1`) | `numberEl.textContent.trim()` | `#002`, `#194`, `#279` |
| **Preço exibido no card** | `div:has(> a[href^="/series/"]) + span` | `span.unistyles_huuqcgw5d7` (dentro de `div.unistyles_rjcrt16k6p`) | `priceEl.textContent.trim()` | `R$0,57` *(ver nota USD abaixo)* |

### 2.3. Atenção Crítica — Preço de Referência em **USD**

Na aba inspecionada, o elemento de preço no DOM (`span.unistyles_huuqcgw5d7`) está exibindo valores em **BRL** (`R$0,57`, `R$1,19`, `R$157,60`) porque a preferência de moeda ativa na conta está em `BRL`.

Existem duas formas de garantir o **preço de referência em USD** no script:

1. **Pelo DOM (recomendado se você preferir leitura pura de DOM):**
   - Trocar a moeda do `pkmn.gg` para **USD (`$`)** antes da extração (o `span.unistyles_huuqcgw5d7` passará a exibir `$0.10`, `$0.21`, etc.), **ou**
   - Ler a taxa de conversão ativa em `GET https://api.tcg.gg/pkmn/v1/currency` (no momento da inspeção: `USD rate = 1`, `BRL rate = 5.6793`) e converter o valor numérico lido do DOM.
2. **Direto em USD por variante específica (via React Fiber ou JSON Next.js):**
   - Cada card montado no DOM expõe no React Fiber (`__reactFiber*` -> `memoizedProps.card`) os preços nativos em **USD por variante** em `card.variantMap`:
     - `card.variantMap.normal.price` / `priceDisplay` (ex.: `0.1` / `"$0.10"` no `Skiploom #002`)
     - `card.variantMap.reverseHolofoil.price` / `priceDisplay` (ex.: `0.21` / `"$0.21"` no `Skiploom #002` — **este é o preço USD correto quando falta Reverse Holofoil!**)
     - `card.variantMap.holofoil.price` / `priceDisplay` (para cartas Holofoil / Secret Rares)
   - *Atenção:* `card.sortPrice` / `card.formattedPrice` (e o preço único mostrado no card do Grid) refletem apenas a variante mais barata/padrão (`$0.10` no `Skiploom`), **não** necessariamente a variante faltante (`$0.21` da Reverse Holofoil). Sempre consultar `variantMap[varianteFaltante]` ao buscar o preço USD da variante específica!

---

## 3. Análise da Aba Network e Estrutura JSON

Não existe um endpoint JSON público único que já retorne a lista **pré-filtrada por `Need`** do usuário, pois os dados da coleção pessoal são autenticados (requisições diretas sem o token de sessão a endpoints de usuário como `https://api.tcg.gg/pkmn/v1/user/preferences` retornam `401`).

Entretanto, os dados completos do set (incluindo preços em USD) estão disponíveis em JSON público no próprio Next.js:

1. **Catálogo completo do set (Next.js Data JSON):**
   - **Endpoint:** `GET https://www.pkmn.gg/_next/data/<buildId>/series/<seriesSlug>/<setSlug>.json`
     *(sempre ler `<buildId>` dinamicamente via `JSON.parse(document.getElementById('__NEXT_DATA__').textContent).buildId`, pois ele muda a cada deploy do site; se a página já estiver aberta há algum tempo e um novo deploy ocorrer, recarregar a aba ou ler direto do React Fiber dos cards)*
   - **Estrutura relevante:**
     - `pageProps.setData`: metadados do set (`id`, `name`, `total`, `totalMarketPrice`).
     - `pageProps.cardData[]`: array com todas as cartas do set (ex.: `279` itens em *Paldea Evolved*). Campos úteis por item:
       - `id` (ex.: `"sv2-1"`)
       - `name` (ex.: `"Hoppip"`)
       - `number` / `numberKey` / `numberDisplay` (ex.: `"1"`, `"001"`, `"001"`)
       - `sortPrice` (ex.: `0.22` — numérico em **USD**)
       - `formattedPrice` (ex.: `"$0.22"` — string em **USD**)
       - `variantMap` (mapa de variantes primárias com `price` e `priceDisplay` em USD)
       - `series`, `set` (ex.: `"scarlet-violet"`, `"paldea-evolved"`, usados para montar a URL `/series/${series}/${set}/${numberDisplay}`)

2. **Taxas de câmbio (público):**
   - **Endpoint:** `GET https://api.tcg.gg/pkmn/v1/currency`
   - **Estrutura:** `{ value: [{ currencyCode: "USD", rate: 1, symbol: "$", ... }, { currencyCode: "BRL", rate: 5.6793, symbol: "R$", ... }, ...] }`

3. **Conclusão prática para o script:**
   - Use o **DOM do Grid já filtrado por `Need`** (após scroll completo) para saber exatamente **quais cartas faltam** e **quais variantes estão vazias**, e leia o preço em USD diretamente de `memoizedProps.card.variantMap[variante].price` (e `card.tcgLiveCode` / `set.tcgPlayerSetCode` para a sigla da edição).

---

## 4. Lazy Loading e Scroll no Grid

Na inspeção ao vivo da aba com `Need (66)`:

- **Estado inicial:** o container do Grid (`div.unistyles_zj5qvhhyvn`) já cria os `66` slots filhos no DOM, mas **apenas os primeiros `20` cards** estão montados. Os `46` restantes (`índices 20..65`) são placeholders vazios:
  ```html
  <div aria-hidden="true" style="min-height: 360px; width: 100%;"></div>
  ```
- **Comportamento ao rolar:** os cards usam montagem incremental (*lazy mount*) combinada com `style="content-visibility: auto; contain-intrinsic-size: auto 360px;"` e imagens com `loading="lazy"`. Ao rolar até o fim, **os cards anteriores permanecem montados no DOM** (não há desmontagem/reciclagem de nós do topo).
- **Como o script deve carregar todas as cartas antes da extração:**
  1. Rolar a janela incrementalmente de cima até o fundo (passos de ~`80%` de `window.innerHeight`, aguardando ~`250ms–400ms` por passo para disparar os observadores de interseção).
  2. Garantir um scroll final até `document.documentElement.scrollHeight` e aguardar até que **não reste nenhum placeholder** dentro do container do Grid:
     ```js
     grid.querySelectorAll(':scope > div[aria-hidden="true"]').length === 0
     ```
  3. Validar que a quantidade de cards extraídos (`a[href^="/series/"]`) coincide com a contagem exibida no filtro `Need (N)` e com `grid.children.length` antes de finalizar.

---

## 5. Legenda dos Espaços Vazios (Checkmarks de Variantes na Página)

Na barra de legenda superior da página (`div.styles_legendContainer__vf4_Q` / `.unistyles_ip5nxl7ig9`), logo abaixo dos filtros `Show All / Have / Need / Dupes`, cada ícone/quadradinho (`.tcgds-variant-checkmark`) identifica uma variante pelo **tom da borda**:

| Cor da Borda (`border-color`) | Significado na Legenda da Página | `variant.key` (React Fiber) / Filtro LigaPokémon |
| :--- | :--- | :--- |
| **Amarelo** — `rgb(255, 225, 101)` (`#FFE165`) | `=Normal` | `normal` (`Normal` / `extras = 0`) |
| **Roxo** — `rgb(155, 107, 255)` (`#9B6BFF`) | `=Holofoil` | `holofoil` (`Holofoil` / `extras % 2 === 0`) |
| **Azul** — `rgb(50, 181, 255)` (`#32B5FF`) | `=Reverse Holofoil` | `reverseHolofoil` (`Reverse Foil` / `extras % 3 === 0`) |
| **Vermelho** — `rgb(232, 62, 52)` (`#E83E34`) | `=Poke Ball Pattern` | `pokeballPattern` (`Poke Ball` / `extras % 47 === 0`) |
| **Rosa/Magenta** — `rgb(232, 100, 185)` (`#E864B9`) | `=Master Ball Pattern` | `masterballPattern` (`Master Ball` / `extras % 43 === 0`) |

> **Nota:** Para suportar novos padrões especiais exibidos diretamente no card (como em *Evoluções Prismáticas* ou *Heróis em Ascensão*), o script lê também `memoizedProps.variant` (`key` e `display`) diretamente de cada `.tcgds-variant-checkmark` visível no card, ignorando sempre variantes ocultas em `+X Variants`.

### Estado visual dentro de cada card

Cada card exibe de 1 a 3 caixinhas `.tcgds-variant-checkmark` conforme as variantes aplicáveis àquela carta:

- **Espaço preenchido** (`tcgds-variant-checkmark--checked`, com `background-color` igual à cor da borda): você **já possui** aquela variante (ex.: no card `#002 Skiploom`, a caixinha amarela aparece preenchida).
- **Espaço vazio** (sem `--checked`, com fundo escuro `rgb(31, 35, 45)` / `#1F232D` e apenas a borda colorida): variante **faltante** naquela carta:
  - Ex. `#002 Skiploom`: borda azul vazia → falta **Reverse Holofoil** (e a amarela já está preenchida).
  - Ex. `#194 Heracross` (Illustration Rare): apenas 1 espaço vazio de borda roxa → falta **Holofoil**.
