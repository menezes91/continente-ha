"""Ajuda do LLM a escolher entre os produtos que a pesquisa devolve.

Três coisas, todas só propostas — quem grava continua a ser quem carrega em
"Guardar seleção":

* **Perfil** da casa: contas feitas aqui, a partir das encomendas e das
  escolhas já guardadas (marca própria, marcas preferidas por categoria); o
  modelo só as resume em frases curtas.
* **Análise** de uma lista de produtos para um item: até três escolhas com a
  razão, os produtos arrumados por tipo, e os que não têm nada a ver com o
  item. Uma pergunta só, para ser uma ida ao Ollama e não três.
* **Substituto** para um produto que não entrou no carrinho (esgotado, fora de
  linha): o equivalente mais parecido entre os resultados da pesquisa.

Como no resto, ao modelo pede-se o número da linha e não o pid.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter, defaultdict

from .llm import LLMError
from .mapping import IGNORE

_LOGGER = logging.getLogger(__name__)

# Mais do que isto e o prompt fica comprido sem ajudar: a pesquisa já vem
# ordenada, e o que interessa está quase sempre nos primeiros.
MAX_CANDIDATES = 40
PROFILE_TTL = 3600

# ------------------------------------------------------------------ perfil

SYSTEM_PROFILE = """Resumes os hábitos de compra de supermercado de uma casa portuguesa, a partir de contagens tiradas das encomendas. Escreve 3 a 6 frases curtas (máx. 15 palavras cada), em português de Portugal, sobre preferências que ajudem a escolher produtos: marca própria ou marcas de fabricante, marcas preferidas em certas categorias, tipos de produto (magro, integral, sem lactose, bio…), embalagens grandes ou pequenas. Cada frase tem de vir diretamente de uma das contagens: se não há contagem sobre embalagens ou tipos, não fales disso."""

SCHEMA_PROFILE = {
    "type": "object",
    "properties": {"frases": {"type": "array", "maxItems": 6,
                              "items": {"type": "string", "maxLength": 140}}},
    "required": ["frases"],
}

# ----------------------------------------------------------------- análise

# Primeiro, sem ver produtos, o que o item pede. Com a lista à frente, o
# modelo deixa-se levar pelos primeiros resultados: as natas do bacalhau
# passavam a "para bater" só porque a pesquisa as punha no topo.
SYSTEM_NEED = """Dizes, numa frase curta, que produto de supermercado um item da lista de compras pede. Se vem de uma receita, a variedade que essa receita usa: bacalhau com natas → "natas para culinária"; mousse de chocolate → "natas para bater"; bolo → "farinha sem fermento" ou a que a receita pedir. Se foi escrito à mão sem detalhe, é genérico e aceita qualquer variedade: "iogurtes" → "iogurtes, qualquer tipo"; "cebola" → "cebola, qualquer tipo". Não uses marcas nem gostos da casa."""

SCHEMA_NEED = {
    "type": "object",
    "properties": {"precisa": {"type": "string", "maxLength": 100}},
    "required": ["precisa"],
}

SYSTEM_CHOOSE = """Ajudas uma casa portuguesa a escolher, no continente.pt, o produto para um item da lista de compras. Recebes o item, o que ele PRECISA, o perfil de compras da casa e os produtos da pesquisa, numerados.

1. PRODUTOS: uma linha para CADA produto, pela ordem, do 1 ao último:
   - "tipo": 1 a 3 palavras, minúsculas, tiradas do NOME do produto: a variedade que distingue os produtos desta lista entre si. Se não há variedade, o nome genérico do produto ("banana", "cebola"). Por exemplo, numa lista de iogurtes: "grego natural", "com sabor", "magro"; numa de natas: "culinária", "para bater". NUNCA a marca. O mesmo tipo escreve-se sempre igual.
   - "serve": se o produto satisfaz o PRECISA.
     Quando o PRECISA diz "qualquer tipo", serve TUDO o que é esse produto, seja qual for o sabor, variedade, marca ou tamanho; false só para outra coisa que o contém ou partilha a palavra (sopa de cebola, polpa com cebola e bolachas de cebola não são cebola).
     Quando o PRECISA pede uma variedade, false também para as outras variedades.
     Um produto de outra secção da loja (padaria ou pastelaria numa pesquisa de fruta) nunca serve.
2. ESCOLHAS: 1 a 3 produtos com serve = true, o melhor primeiro. Uma segunda ou terceira só se for uma alternativa que a casa aceitaria sem estranhar no lugar da primeira (outra marca ou tamanho do mesmo produto); nunca para preencher — na dúvida, uma só. Ordem de preferência: o que a casa já compra (os que dizem "comprado 5×", por exemplo), depois o que bate com o perfil, depois o mais barato por kg, l ou unidade. Razão curta (máx. 12 palavras), só com factos das linhas ou do perfil; escreve números concretos, nunca "N×"."""

SCHEMA_CHOOSE = {
    "type": "object",
    "properties": {
        "produtos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"n": {"type": "integer"},
                               "tipo": {"type": "string", "maxLength": 30},
                               "serve": {"type": "boolean"}},
                "required": ["n", "tipo", "serve"],
            },
        },
        "escolhas": {
            "type": "array", "maxItems": 3,
            "items": {
                "type": "object",
                "properties": {"n": {"type": "integer"},
                               "razao": {"type": "string", "maxLength": 120}},
                "required": ["n", "razao"],
            },
        },
    },
    "required": ["produtos", "escolhas"],
}

def _origin(term: str, recipes=None, amounts=None) -> str:
    parts = []
    if recipes:
        parts.append("vem das receitas: " + "; ".join(recipes[:3]))
    if amounts:
        parts.append("quantidades pedidas: " + ", ".join(amounts[:3]))
    return f'Item: "{term}" ' + (f"({'; '.join(parts)})" if parts else "(escrito à mão)")


def _aisle(product: dict) -> str | None:
    """As duas primeiras partes da categoria: "Frescos/Frutas"."""
    parts = [p.strip() for p in (product.get("category") or "").split("/") if p.strip()]
    return "/".join(parts[:2]).lower() if len(parts) >= 2 else None


def _kind(text, product: dict) -> str:
    """O tipo, limpo. Uma marca ou o nome inteiro não são um tipo."""
    kind = " ".join((text or "").lower().split())
    brand = (product.get("brand") or "").lower()
    if not kind or (brand and (kind in brand or brand in kind)):
        return ""
    if kind == " ".join((product.get("name") or "").lower().split()):
        return ""
    return kind


def _groups(kinds: dict[str, list[str]]) -> list[dict]:
    """Grupos só quando arrumam alguma coisa: pelo menos dois, e não um por
    produto — "continente · 1", "pão · 1" é ruído, não arrumação."""
    ordered = sorted(kinds.items(), key=lambda kv: -len(kv[1]))
    if len(ordered) < 2 or len(ordered[0][1]) < 2:
        return []
    groups = [{"nome": k, "pids": v} for k, v in ordered[:MAX_GROUPS - 1]]
    rest = [p for _, v in ordered[MAX_GROUPS - 1:] for p in v]
    if rest:
        groups.append({"nome": "outros", "pids": rest})
    return groups


def _one_row_each(n: int) -> dict:
    """O schema com exatamente uma linha por produto.

    Sem isto, o modelo classifica os três primeiros e dá o resto por visto.
    """
    schema = json.loads(json.dumps(SCHEMA_CHOOSE))
    schema["properties"]["produtos"].update(minItems=n, maxItems=n)
    return schema


# Mais grupos do que isto já não arruma nada.
MAX_GROUPS = 6

# -------------------------------------------------------------- substituto

SYSTEM_SUBSTITUTE = """Um produto da encomenda de uma casa portuguesa não entrou no carrinho do continente.pt (esgotado ou indisponível). Escolhe, entre os resultados numerados, o substituto que a casa menos estranharia: o mesmo tipo e variedade (meio-gordo continua meio-gordo, natural continua natural), tamanho parecido; a marca pode mudar. Se nenhum é um substituto honesto, responde n = null. Razão curta, máx. 12 palavras, só com factos das linhas — não inventes marcas nem preços."""

SCHEMA_SUBSTITUTE = {
    "type": "object",
    "properties": {"n": {"type": ["integer", "null"]},
                   "razao": {"type": "string", "maxLength": 120}},
    "required": ["n", "razao"],
}

PROMPT_VERSION = 6


class Chooser:
    """O LLM a ajudar nas escolhas de produto. Sem LLM, não faz nada."""

    def __init__(self, llm, orders=None, mapping=None):
        self.llm = llm
        self.orders = orders
        self.mapping = mapping
        self._profile: tuple[float, dict] | None = None
        self._profile_lock = threading.Lock()

    def available(self) -> bool:
        return self.llm is not None and self.llm.available()

    # -------------------------------------------------------------- perfil

    def facts(self) -> list[str]:
        """As contas que alimentam o perfil. Sem LLM, são isto que se mostra."""
        products = self.orders.products() if self.orders else []
        if not products:
            return []
        brands: Counter = Counter()
        own = total = 0
        by_category: dict[str, Counter] = defaultdict(Counter)
        for p in products:
            n = p["vezes"]
            brand = (p.get("marca") or "").strip()
            total += n
            if not brand:
                continue
            brands[brand] += n
            if "continente" in brand.lower():
                own += n
            category = (p.get("categoria") or "").split("/")[-1].strip()
            if category:
                by_category[category][brand] += n

        out = [f"{round(100 * own / total)}% do que compra é marca Continente "
               f"({total} compras de {len(products)} produtos)"]
        top = [f"{b} ({n}×)" for b, n in brands.most_common(10)
               if "continente" not in b.lower()][:8]
        if top:
            out.append("marcas de fabricante mais compradas: " + ", ".join(top))
        # Categorias com peso e uma marca clara: é aí que a preferência conta.
        busy = sorted(by_category.items(), key=lambda kv: -sum(kv[1].values()))
        for category, counts in busy[:12]:
            brand, n = counts.most_common(1)[0]
            if sum(counts.values()) >= 3 and n / sum(counts.values()) >= 0.6:
                out.append(f"em {category.lower()}, quase sempre {brand}")
        # O que o mais comprado diz sobre tipos (magro, sem lactose, …).
        frequent = [p["nome"] for p in products[:25] if p.get("nome")]
        if frequent:
            out.append("mais comprados: " + "; ".join(frequent))
        return out

    def profile(self, refresh: bool = False) -> dict:
        """`{"frases": [...], "factos": [...], "llm": bool}`, guardado uma hora."""
        with self._profile_lock:
            if (not refresh and self._profile
                    and time.monotonic() - self._profile[0] < PROFILE_TTL):
                return self._profile[1]
            facts = self.facts()
            result = {"frases": [], "factos": facts, "llm": False}
            if facts and self.available():
                try:
                    answer = self.llm.ask(
                        "perfil", PROMPT_VERSION, SYSTEM_PROFILE,
                        "Contagens:\n- " + "\n- ".join(facts), SCHEMA_PROFILE,
                        max_tokens=400)
                    result["frases"] = [f.strip() for f in answer.get("frases", [])
                                        if f and f.strip()]
                    result["llm"] = True
                except LLMError as exc:
                    _LOGGER.warning("perfil de compras: %s", exc)
            self._profile = (time.monotonic(), result)
            return result

    def _profile_text(self) -> str:
        p = self.profile()
        lines = p["frases"] or p["factos"][:3]
        return "\n".join(f"- {l}" for l in lines) or "- (ainda sem encomendas)"

    # ------------------------------------------------------------- análise

    def analyse(self, term: str, candidates: list[dict],
                recipes: list[str] | None = None,
                amounts: list[str] | None = None) -> dict:
        """Escolhas, grupos e o que fica de fora, por pid.

        `{"llm": bool, "escolhas": [{"pid", "razao"}], "grupos": [{"nome",
        "pids"}], "fora": [pid]}`. Sem LLM, `llm` vem a falso e o resto vazio.
        """
        empty = {"llm": False, "escolhas": [], "grupos": [], "fora": []}
        cands = [c for c in candidates if c.get("pid") and c.get("name")][:MAX_CANDIDATES]
        if not cands or not self.available():
            return empty
        try:
            need = self.need(term, recipes, amounts)
            answer = self.llm.ask("escolha", PROMPT_VERSION, SYSTEM_CHOOSE,
                                  self._choose_prompt(term, need, cands, recipes, amounts),
                                  _one_row_each(len(cands)),
                                  max_tokens=40 * len(cands) + 300)
        except LLMError as exc:
            _LOGGER.warning("escolha para %r: %s", term, exc)
            return {**empty, "erro": str(exc)}

        by_pid = {c["pid"]: c for c in cands}

        def pid(n):
            return cands[n - 1]["pid"] if isinstance(n, int) and 1 <= n <= len(cands) else None

        # O "tipo" sai mais certo do que o "serve": com um modelo pequeno, as
        # natas de culinária da Parmalat vinham "culinária" e "não serve" ao
        # lado das da Continente, "culinária" e "serve". Um produto do mesmo
        # tipo de um que serve também serve.
        rows: dict[str, tuple[str, bool]] = {}
        for row in answer.get("produtos", []):
            p = pid(row.get("n"))
            if p and p not in rows:
                rows[p] = (_kind(row.get("tipo"), by_pid[p]), row.get("serve") is not False)
        good_kinds = {kind for kind, ok in rows.values() if ok and kind}
        # Num pedido genérico ("bananas, qualquer tipo") a Banana da Madeira
        # serve tanto como a outra; o modelo pequeno diz que não. Aí só conta a
        # secção da loja, mais abaixo. O "serve" do modelo vale quando o item
        # pede uma variedade (natas para culinária).
        generic = "qualquer" in need.lower()

        def serves(p):
            kind, ok = rows.get(p, ("", True))
            return generic or ok or bool(kind and kind in good_kinds)

        # Uma escolha que o próprio modelo diz não servir não conta — era assim
        # que um donut Dunkin aparecia como terceira sugestão para bananas.
        chosen, seen = [], set()
        for c in answer.get("escolhas", []):
            p = pid(c.get("n"))
            if p and p not in seen and serves(p):
                seen.add(p)
                chosen.append({"pid": p, "razao": (c.get("razao") or "").strip()})

        # A secção da loja da melhor escolha (Frescos/Frutas) é a do item. O
        # que vem de outra secção (Frescos/Padaria) não é o item, diga o modelo
        # o que disser — nem como escolha, nem na lista.
        aisle = _aisle(by_pid[chosen[0]["pid"]]) if chosen else None
        out_of_place = {p for p in by_pid
                        if not serves(p) or (aisle and _aisle(by_pid[p]) not in (None, aisle))}
        chosen = [c for c in chosen if c["pid"] not in out_of_place]
        # Esconder tudo seria pior do que não esconder nada.
        if len(out_of_place) == len(cands):
            out_of_place = set()

        kinds: dict[str, list[str]] = {}
        for c in cands:
            kind = rows.get(c["pid"], ("", True))[0]
            if kind and c["pid"] not in out_of_place:
                kinds.setdefault(kind, []).append(c["pid"])
        return {"llm": True, "precisa": need, "escolhas": chosen,
                "grupos": _groups(kinds), "fora": sorted(out_of_place)}



    def need(self, term: str, recipes=None, amounts=None) -> str:
        """O que o item pede, numa frase: "natas para culinária"."""
        answer = self.llm.ask("precisa", PROMPT_VERSION, SYSTEM_NEED,
                              _origin(term, recipes, amounts), SCHEMA_NEED,
                              max_tokens=80)
        return (answer.get("precisa") or term).strip()

    def _choose_prompt(self, term, need, cands, recipes, amounts) -> str:
        chosen = self._already_chosen(term)
        lines = [_origin(term, recipes, amounts), f"PRECISA: {need}"]
        if chosen:
            lines.append("Já escolhido antes para este item: " + "; ".join(chosen))
        lines += ["", "Perfil da casa:", self._profile_text(), "",
                  "Produtos (n. nome | marca | preço | preço por unidade | categoria):"]
        for n, c in enumerate(cands, 1):
            parts = [c["name"], c.get("brand") or "-",
                     f'{c["price"]:.2f}€' if isinstance(c.get("price"), (int, float)) else "-",
                     c.get("price_per_unit") or "-",
                     c.get("category") or "-"]
            bought = f' | comprado {c["vezes"]}×' if c.get("vezes") else ""
            lines.append(f"{n}. " + " | ".join(parts) + bought)
        return "\n".join(lines)

    def _already_chosen(self, term: str) -> list[str]:
        if self.mapping is None:
            return []
        return [e.get("nome_continente") or e["pid"] for e in self.mapping.get(term)
                if e["pid"] != IGNORE][:3]

    # ---------------------------------------------------------- substituto

    def substitute(self, term: str, failed: list[str], results: list[dict],
                   exclude: set[str]) -> dict | None:
        """`{"pid", "name", "razao"}` do substituto, ou `None`."""
        cands = [r for r in results if r["pid"] not in exclude][:MAX_CANDIDATES]
        if not cands or not self.available():
            return None
        lines = [f'Item da lista: "{term}"',
                 "Não entrou: " + "; ".join(failed), "",
                 "Perfil da casa:", self._profile_text(), "",
                 "Resultados (n. nome | marca | preço | preço por unidade):"]
        for n, c in enumerate(cands, 1):
            price = f'{c["price"]:.2f}€' if isinstance(c.get("price"), (int, float)) else "-"
            lines.append(f'{n}. {c["name"]} | {c.get("brand") or "-"} | {price}'
                         f' | {c.get("price_per_unit") or "-"}')
        try:
            answer = self.llm.ask("substituto", PROMPT_VERSION, SYSTEM_SUBSTITUTE,
                                  "\n".join(lines), SCHEMA_SUBSTITUTE, max_tokens=200)
        except LLMError as exc:
            _LOGGER.warning("substituto para %r: %s", term, exc)
            return None
        n = answer.get("n")
        if not isinstance(n, int) or not 1 <= n <= len(cands):
            return None
        pick = cands[n - 1]
        return {"pid": pick["pid"], "name": pick["name"],
                "razao": (answer.get("razao") or "").strip()}
