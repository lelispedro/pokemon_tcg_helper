# Regras de Preços BR, Geração de URL e Saída CSV — LigaPokémon e MYP Cards

Documento de referência atualizado com base na inspeção ao vivo do Chrome (`pkmn.gg`, LigaPokémon e MYP Cards) e nos testes práticos de resolução de URL na LigaPokémon para cartas comuns, secretas e `ex` de *Paldea Evolved* (`PAL`).

---

## 0. Regra de Mapeamento de Variante (`pkmn.gg` -> Marketplaces BR)

Antes de consultar e filtrar os anúncios, o script lê os **espaços vazios** (`.tcgds-variant-checkmark` sem `--checked`) no card do `pkmn.gg`:

| Variante faltante no `pkmn.gg` | Preço USD no `pkmn.gg` (`variantMap`) | LigaPokémon (`cards_stock` / filtro) | MYP Cards (`td.estoque-lista-nomeenfoil`) |
| :--- | :--- | :--- | :--- |
| **`Reverse Holofoil`** (borda azul `#32B5FF`) | `variantMap.reverseHolofoil.price` (ex.: `$0.21`) | `extras === 3` (`#field_4_2` — **Reverse Foil**) | `"Reverse Foil"` (casar `/reverse\s*foil/i`) |
| **`Normal`** (borda amarela `#FFE165`) | `variantMap.normal.price` (ex.: `$0.10`) | `extras === 0` (`#field_4_0` — **Normal / Sem Extras**) | `""` (célula vazia — sem Foil/Reverse Foil) |
| **`Holofoil`** (borda roxa `#9B6BFF`) em carta com versão Normal | `variantMap.holofoil.price` | `extras === 2` (`#field_4_1` — **Foil**) | `"Foil"` |
| **`Holofoil`** em carta que **só** existe em Holofoil (ex.: `#194 Heracross` IR, `#272 Skeledirge ex` HR, sem `variantMap.normal`) | `variantMap.holofoil.price` | `extras === 2` (confirmado nos testes ao vivo de `#194` e `#272`, onde 100% dos anúncios tinham `extras: 2`) ou `extras === 0`; **nunca** `extras === 3` | `"Foil"` ou `""` (célula vazia); **nunca** `"Reverse Foil"` |

> **Regra estrita (SEM fallback para versão padrão):**
> Se não houver nenhum anúncio válido para a variante exigida (em **Português** e **NM/SP**), **não** substituir nem complementar com anúncios da versão `Normal`/padrão. A carta fica sem ofertas válidas (ou com `0` anúncios) para não distorcer a otimização de lojas.

---

## 1. Fluxo Multi-Edição, Concatenação e Formato do CSV Consolidado

### 1.1. Multi-Edição e Concatenação
1. Cada coleção/edição do `pkmn.gg` (ex.: `Paldea Evolved`, `Obsidian Flames`, etc.) é raspada separadamente, gerando seu dataset/CSV com a coluna `Edição` preenchida.
2. Ao final das execuções de todas as coleções desejadas, **todos os datasets são concatenados em um único arquivo CSV consolidado** antes de rodar o algoritmo de otimização de combinação de lojas (permitindo encontrar lojas que tenham cartas de várias coleções simultaneamente).

### 1.2. Schema do CSV — Top 20 Lojas por Carta

Em vez de salvar apenas menor preço e média, para cada carta/variante faltante o CSV deve registrar **os primeiros 20 anúncios válidos** (`Rank 1` a `20`), ordenados do menor para o maior `Preço BRL`, filtrados estritamente por:
- **Idioma:** apenas **Português**
- **Conservação:** apenas **NM** ou **SP** (descartar `MP`, `HP`, `D`)
- **Variante:** exatamente a variante faltante no `pkmn.gg` (sem fallback para versão padrão)
- **Estoque:** `> 0` (e não graduada: `is_graded === 0` na LigaPokémon)

| Coluna CSV | Origem / Regra de Preenchimento | Exemplo (`Skiploom 002/193`) |
| :--- | :--- | :--- |
| `Edição` | Nome ou sigla da edição (`set.name` / `PAL`) | `Paldea Evolved (PAL)` |
| `Número` | Número formatado no set (`#${numberDisplay}` ou `${numberDisplay}/${totalDisplay}`) | `002/193` |
| `Nome` | Nome da carta no `pkmn.gg` | `Skiploom` |
| `Variante` | Variante faltante (`Normal`, `Holofoil`, `Reverse Holofoil`) | `Reverse Holofoil` |
| `Preço USD (pkmn.gg)` | `card.variantMap[variante].price` em USD | `0.21` |
| `Rank` | Posição do anúncio válido ordenado por preço (`1` a `20`) | `1` |
| `Nome da Loja` | LigaPokémon: `window.screenfilter.stores[item.lj_id].lj_name` \| MYP: `td.estoque-lista-nomevendedor a.nome-vendedor-apelido` | `PlayGround` / `reandreoti` |
| `Preço BRL` | Preço unitário em BRL do anúncio | `0.81` |
| `Idioma` | Sempre `Português` | `Português` |
| `Estado` | `NM` ou `SP` | `NM` |
| `URL da carta na LigaPokémon` | URL exata resolvida na LigaPokémon para a carta | `https://www.ligapokemon.com.br/?view=cards/card&card=Skiploom%20(002%2F193)&ed=PAL&num=002` |

---

## 2. Teste Prático de Criação / Resolução de URL na LigaPokémon

### 2.1. Padrão de URL Direto (Testado no Chrome)

```text
https://www.ligapokemon.com.br/?view=cards/card&card={NOME_EN_NORMALIZADO}%20({NUM_3DIGITOS}%2F{TOTAL_BASE})&ed={SIGLA_ED}&num={NUM_3DIGITOS}
```

- `{NUM_3DIGITOS}`: `card.numberDisplay` (ex.: `002`, `013`, `194`, `272`)
- `{TOTAL_BASE}`: `card.totalDisplay` (ex.: `193` — **mantém `193` mesmo para cartas secretas acima de `193`**, como `194/193` e `272/193`)
- `{SIGLA_ED}`: sigla oficial da edição na LigaPokémon (ex.: `PAL`, presente em `card.tcgLiveCode` / `card.tcgPlayerMassEntry` / `set.tcgPlayerSetCode`)
- `{NOME_EN_NORMALIZADO}`: `card.name` com apóstrofo tipográfico `’` convertido para ASCII `'` e espaços codificados via `encodeURIComponent`.

### 2.2. Resultados dos Testes Práticos Executados (Paldea Evolved — `PAL`)

| Caso Testado | Tipo | URL Gerada | Resultado Observado no Chrome |
| :--- | :--- | :--- | :--- |
| **1. Skiploom (`002/193`)** | Incomum (aba aberta) | `https://www.ligapokemon.com.br/?view=cards/card&card=Skiploom%20(002%2F193)&ed=PAL&num=002` | Abriu direto a página da carta (`cards_stock`: `35`, `screenfilter.stores`: `30`). |
| **2. Sprigatito (`013/193`)** | Comum | `https://www.ligapokemon.com.br/?view=cards/card&card=Sprigatito%20(013%2F193)&ed=PAL&num=013` | Abriu direto (`idcard: 6353`, `edition.code: "PAL"`, `num: "013"`, `cards_stock`: `13`, `stores`: `12`). |
| **3. Heracross (`194/193`)** | Secreta (*Illustration Rare*) | `https://www.ligapokemon.com.br/?view=cards/card&card=Heracross%20(194%2F193)&ed=PAL&num=194` | Abriu direto (`idcard: 1041`, `edition.code: "PAL"`, `num: "194"`, `cards_stock`: `17`, `stores`: `16`; todos os anúncios com `extras: 2` Foil). |
| **4. Skeledirge ex (`272/193`)** | Secreta `ex` (*Hyper Rare*) | `https://www.ligapokemon.com.br/?view=cards/card&card=Skeledirge%20ex%20(272%2F193)&ed=PAL&num=272` | Abriu direto (`idcard: 6388`, `edition.code: "PAL"`, `num: "272"`, `cards_stock`: `10`, `stores`: `7`; todos os anúncios com `extras: 2` Foil). |
| **5. Boss's Orders (`172/193`)** *(sem `(172/193)` na URL)* | Teste de borda (nome divergente / sem total) | `https://www.ligapokemon.com.br/?view=cards/card&card=Boss%27s%20Orders&ed=PAL&num=172` | **Não** abriu a carta direto (`cards_stock` ausente); caiu na tela `Busca: Boss's Orders` listando links exatos `a[href*="view=cards/card"]` como `/?view=cards/card&card=Boss%27s+Orders (172/193)&ed=PAL&num=172`. |

### 2.3. Algoritmo Recomendado de Resolução de URL (à Prova de Erros)

1. **Passo 1 — Tentativa Direta:**
   - Normalizar `nome`: substituir `’` → `'`; se houver sufixo entre parênteses no nome do `pkmn.gg` que não faz parte do nome oficial da carta na Liga (ex.: `Boss’s Orders (Ghetsis)` → tentar primeiro ou em fallback `Boss's Orders`).
   - Montar `https://www.ligapokemon.com.br/?view=cards/card&card=${encodeURIComponent(`${nome} (${num}/${total})`)}&ed=${sigla}&num=${num}`.
2. **Passo 2 — Validação / Resolução via Tela de Busca (se não abriu a carta):**
   - Checar se `typeof window.cards_stock !== 'undefined' && Array.isArray(window.cards_editions)`.
   - Se `cards_stock` não existir (a LigaPokémon exibiu a tela `Busca: ...`, como no caso 5 acima), localizar na página o primeiro link `a[href*="view=cards/card"]` cujo `href` contenha `&ed=${sigla}&num=${num}` e navegar para ele (ou, se necessário, consultar `/?view=cards/search&tipo=1&card=${encodeURIComponent(nomeSemParenteses)}` e selecionar o link com `&ed=${sigla}&num=${num}`).
3. **Controle de Concorrência (Cloudflare):**
   - Ao abrir 3 abas em paralelo nos testes, houve resposta `403` temporária com interstitial *"Um momento…"* antes de liberar pela sessão. No scraper em lote, navegar **sequencialmente (1 aba por vez)** com pequeno atraso entre requisições para evitar acionamento de proteção anti-bot.

---

## 3. LigaPokémon (`ligapokemon.com.br`) — Extração das Ofertas e Lojas

### 3.1. Nome da Loja (Descoberta Crítica)
No DOM de `#marketplace-stores > div.store`, a coluna da loja (`.store-name img`) exibe **apenas o logotipo da loja em imagem** (sem `alt` e sem texto).
O nome em texto plano fica no objeto global **`window.screenfilter.stores`**, indexado pelo `lj_id` de cada item em `window.cards_stock`:
```js
const storeName = window.screenfilter?.stores?.[item.lj_id]?.lj_name || null;
```
- Exemplos reais observados em `Skiploom`: `lj_id: 150824` → `"O Portal Geek Store"`, `832803` → `"Space HBC"`, `84075` → `"PlayGround"`, `98088` → `"City Class Games"`, `26393` → `"Cards Of Paradise"`.

### 3.2. Seletores CSS e Campos em `window.cards_stock`

| Campo | Seletor CSS no DOM (`#marketplace-stores > div.store`) | Equivalente em `window.cards_stock` |
| :--- | :--- | :--- |
| **Container da oferta** | `#marketplace-stores > div.store` (`#mpline_1_<id>`) | Item com `id`, `lj_id` e posição `p` (ordenado crescente por preço). |
| **Nome da Loja** | `.infos-store a.link-store` (logo `img`) | `window.screenfilter.stores[item.lj_id].lj_name` |
| **Preço unitário (BRL)** | `.left-content .price .new-price` | `precoFinal` / `preco` (texto puro) ou `precoCss` (sprite `imgnum`). |
| **Idioma** | `.infos-quality-and-language.desktop-only .lang img[title]` | `idioma === "8"` (**Português**). Descartar `"2"` (EN), `"11"` (PT/EN), etc. |
| **Conservação** | `.infos-quality-and-language.desktop-only .quality` | `qualid === "2"` (**NM**) ou `"3"` (**SP**). Descartar `"4"` (MP), `"5"` (HP), `"6"` (D). |
| **Acabamento / Versão** | `.infos-item.desktop-only .container-extras .extras` | `extras === 0` (Normal), `extras === 2` (Foil), `extras === 3` (Reverse Foil). |
| **Carta graduada** | — | Exigir `is_graded === 0`. |

> **Decodificação de `precoCss` (Sprites CSS na LigaPokémon):**
> - Não existe atributo oculto (`data-price`, `data-valor`, `title`, `aria-label`) com o valor numérico nas linhas ofuscadas.
> - Cada dígito de `precoCss` é renderizado em uma `<div>` `7x15px` (`.iTjYb`) usando a folha `imgnum/files/img/<hash>.jpg` (`.cFdJm`) e vírgula via token `"V"` (`v2.png` de `3px`).
> - **Mapeamento exato verificado ao vivo** na folha `260422vXlRp56l15y037f1zz0kg6m5nx0oie.jpg` (validado contra os 8 anúncios visíveis de *Skiploom 002/193 — Reverse Foil*):
>   - `0` → `-424px -23px` (`.gTtTu`) | `1` → `-208px -65px` (`.lIvNv`) | `2` → `-32px -44px` (`.hFjHs`)
>   - `3` → `-280px -23px` (`.xGkQe`) | `4` → `-392px -23px` (`.jWoSr`) | `5` → `-200px -65px` (`.wAiHj`)
>   - `6` → `-584px -2px` (`.qOfJw`) | `7` → `-440px -2px` (`.iIfLa`) | `8` → `-536px -2px` (`.cVhXt`)
>   - `9` → `-544px -65px` (`.iXqIl`) | `,` → token `"V"`
>   - Exemplo validado na tela: `PlayGround` (`cFdJm gTtTu iTjYb;V;xGkQe cFdJm iTjYb;cFdJm wAiHj iTjYb`) → `0,35` (`R$ 0,35`); `HOPE TCG STORE` → `R$ 0,80`; `Taverna Games` → `R$ 0,83`; `Onimaru Cards` → `R$ 0,99`; `CardsHall` / `GigaGeek` → `R$ 1,00`.
> - **Fallback dinâmico quando o sprite rotacionar:** como a LigaPokémon alterna o hash da imagem e das classes CSS por deploy/dia, o `rastrear_colecao.py` lê dinamicamente `document.styleSheets`, consulta `./dados_edicoes/sprite_cache.json` por URL da sprite e, se aparecer uma folha nova, calibra os `background-position` automaticamente via `Pillow` + OCR (`pytesseract`/`easyocr`, recortando os tiles `7x15` da sprite ou tirando screenshot dos `.new-price.price-with-image` visíveis).

---

## 4. MYP Cards (`mypcards.com`) — Mapeamento Complementar

- **Padrão de URL:**
  - Página da carta: `https://mypcards.com/pokemon/produto/{ID_PRODUTO}/{SLUG_CARTA}` (ex.: `https://mypcards.com/pokemon/produto/192937/skiploom`)
  - Busca: `https://mypcards.com/pokemon?ProdutoSearch[query]={NOME_OU_NUMERO}`
- **Seletores CSS das tabelas (`#w0` Lojistas/Certificados e `#w1` Demais vendedores):**
  - Linhas: `#w0 table.table tbody tr, #w1 table.table tbody tr` (percorrer paginação em `#w1 ul.pagination li.next:not(.disabled) a`)
  - **Nome da Loja:** `td.estoque-lista-nomevendedor a.nome-vendedor-apelido`
  - **Acabamento:** `td.estoque-lista-nomeenfoil` (`""` = Normal; `"Reverse Foil"` = Reverse Foil; `"Foil"` = Foil)
  - **Idioma:** `td.estoque-lista-qualidadenome .flag-icon` (`title === "Português"`)
  - **Estado:** `td.estoque-lista-qualidadenome .chip-inline` (`"NM"` ou `"SP"`)
  - **Estoque:** `td.estoque-lista-quantidadeestoque` (`> 0`)
  - **Preço BRL:** `td.estoque-lista-precoestoque span.moeda` (texto puro)
