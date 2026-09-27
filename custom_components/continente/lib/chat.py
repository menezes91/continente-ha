"""A caixa de adicionar como conversa.

Escreves como falarias — "leite, natas e o que falta para bacalhau à brás para
6", "mais 2 leites", "tira as bananas", "natas sem lactose, não as outras" — e
recebes uma frase e um cartão com o que se vai fazer. Respondes para corrigir;
nada muda na lista até carregares em Confirmar.

O modelo só lê a conversa e devolve a proposta *inteira*, já com as correções:
assim "não, sem lactose" refaz o cartão sem ser preciso saber o que mudou. O
resto é Python:

* **o produto** de cada item: o que já escolheste para ele, senão o que
  compraste com nome parecido, senão fica por decidir (e decide-se na lista,
  com a ajuda da IA de lá);
* **a quantidade**, por esta ordem: o que disseste; o que a receita pede a
  dividir pelo tamanho da embalagem (500 ml de natas em pacotes de 200 ml são
  3); a que acertaste para o item; o que costumas levar nas encomendas; 1.

Sem Ollama, a frase parte-se pelas vírgulas e pelos "e", e "2 leites" ainda
dá 2.
"""
from __future__ import annotations

import logging
import math
import re
import statistics
from concurrent.futures import ThreadPoolExecutor

from . import assistant
from .llm import LLMError
from .mapping import IGNORE, item_key, parse_price_per_unit, similarity

_LOGGER = logging.getLogger(__name__)

ADD, REMOVE, QUANTITY = "adicionar", "remover", "quantidade"

SYSTEM = """És o assistente da lista de compras de supermercado de uma casa portuguesa. Lês a ÚLTIMA mensagem da pessoa, com a conversa como contexto, e dizes o que ela pede para a lista. Nomes de itens curtos, minúsculas, como numa lista ("leite", "natas", "bacalhau"), sem quantidades nem marcas — a não ser que ela peça uma marca ou variedade ("natas sem lactose"). Se o item está na LISTA ATUAL, na PROPOSTA ATUAL ou nos NOMES JÁ USADOS, usa esse nome exatamente.

- "adicionar": TODOS os itens que a pessoa pede diretamente, com "quantidade" = o número que DISSE ("2 leites" → 2, "uma dúzia de ovos" → 12; null se não disse). Não ponhas aqui os ingredientes de um prato.
- "remover": itens que a pessoa quer tirar ("tira as bananas", "já não quero sal").
- "trocar": substituições ("natas sem lactose, não as outras" → de "natas" para "natas sem lactose").
- "quantidades": mudanças de quantidade de itens que já estão na proposta ou na lista ("afinal 3 leites", "mais 2 leites" → leite, 2).
- "receita": se pede o que falta para um prato ("bacalhau à brás", "lasanha para 6"), o nome do prato; senão null. "pessoas": o número, se disse.
- "resposta": 1 frase curta a dizer o que preparaste (ainda não está na lista: a pessoa confirma no cartão), ou a responder se for uma pergunta. Sem enumerar tudo. Nunca digas "adicionei" — diz "preparei", "juntei ao cartão", "tirei do cartão"."""

SCHEMA = {
    "type": "object",
    "properties": {
        "adicionar": {"type": "array", "maxItems": 30, "items": {
            "type": "object",
            "properties": {"item": {"type": "string", "maxLength": 50},
                           "quantidade": {"type": ["number", "null"]}},
            "required": ["item", "quantidade"]}},
        "remover": {"type": "array", "maxItems": 20,
                    "items": {"type": "string", "maxLength": 50}},
        "trocar": {"type": "array", "maxItems": 10, "items": {
            "type": "object",
            "properties": {"de": {"type": "string", "maxLength": 50},
                           "para": {"type": "string", "maxLength": 50}},
            "required": ["de", "para"]}},
        "quantidades": {"type": "array", "maxItems": 20, "items": {
            "type": "object",
            "properties": {"item": {"type": "string", "maxLength": 50},
                           "quantidade": {"type": "number"}},
            "required": ["item", "quantidade"]}},
        "receita": {"type": ["string", "null"], "maxLength": 80},
        "pessoas": {"type": ["integer", "null"]},
        "resposta": {"type": "string", "maxLength": 300},
    },
    "required": ["adicionar", "remover", "trocar", "quantidades", "receita",
                 "pessoas", "resposta"],
}

# Os ingredientes de um prato pedem-se à parte: com tudo na mesma pergunta,
# o modelo pequeno esquecia o que tinha sido pedido diretamente.
SYSTEM_RECIPE = """Dás os ingredientes da versão portuguesa habitual de um prato, para comprar no supermercado, com a quantidade para o número de pessoas indicado. Nomes curtos, minúsculas, como numa lista ("bacalhau", "batata palha", "natas para culinária" — a variedade quando importa). Quantidade como número e unidade: "600 g", "400 ml", "6 un". Nunca incluas água."""

SCHEMA_RECIPE = {
    "type": "object",
    "properties": {"ingredientes": {"type": "array", "maxItems": 25, "items": {
        "type": "object",
        "properties": {"item": {"type": "string", "maxLength": 50},
                       "precisa": {"type": "string", "maxLength": 30}},
        "required": ["item", "precisa"]}}},
    "required": ["ingredientes"],
}

# O que quase toda a casa tem na despensa: vem da receita desligado.
PANTRY = {"sal", "sal fino", "sal grosso", "pimenta", "pimenta preta", "azeite",
          "oleo", "alho", "acucar", "farinha", "vinagre", "louro", "oregao",
          "colorau", "cominho", "noz moscada", "caril", "canela", "piri piri",
          "margarina", "manteiga", "fermento"}

PROMPT_VERSION = 4

# Conversas longas não ajudam o modelo pequeno: as últimas trocas chegam, e a
# proposta atual carrega o resto.
MAX_TURNS = 8
MAX_QUANTITY = 24

_AMOUNT = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(kg|quilos?|g|gr|gramas?|l|lt|litros?|ml|cl|dl|un|unid\w*|dúzias?|duzias?)?",
    re.IGNORECASE)
_LEADING_QTY = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(?:x\s*)?", re.IGNORECASE)
# Para a mesma grandeza: tudo em kg, l ou un.
_TO_BASE = {"kg": ("kg", 1), "quilo": ("kg", 1), "quilos": ("kg", 1),
            "g": ("kg", .001), "gr": ("kg", .001), "grama": ("kg", .001),
            "gramas": ("kg", .001), "l": ("l", 1), "lt": ("l", 1),
            "litro": ("l", 1), "litros": ("l", 1), "ml": ("l", .001),
            "cl": ("l", .01), "dl": ("l", .1), "un": ("un", 1),
            "duzia": ("un", 12), "duzias": ("un", 12), "dúzia": ("un", 12),
            "dúzias": ("un", 12)}


class ShoppingChat:
    """Um turno de conversa, e a aplicação do cartão confirmado."""

    def __init__(self, sync, orders=None, llm=None):
        self.sync = sync
        self.orders = orders
        self.llm = llm

    # ---------------------------------------------------------------- turno

    def turn(self, messages: list[dict], proposal: list[dict] | None = None) -> dict:
        """`messages`: `[{"role": "user"|"assistant", "text"}]`, a última é tua.

        Devolve `{"resposta", "receita", "acoes": [...], "llm": bool}`, com
        cada ação já com produto, quantidade e a razão da quantidade.
        """
        messages = [m for m in messages if (m.get("text") or "").strip()]
        if not messages or messages[-1].get("role") != "user":
            raise ValueError("escreve alguma coisa")
        listing = self._listing()
        answer = None
        if self.llm is not None and self.llm.available():
            try:
                answer = self._ask(messages, proposal or [], listing)
            except LLMError as exc:
                _LOGGER.warning("conversa: %s", exc)
        if answer is None:
            answer = self._without_llm(messages[-1]["text"])
        changes = _with_named(answer.get("mudancas", []), messages[-1]["text"])
        merged = _merge(proposal or [], changes, listing, self.sync.items.resolve)
        actions = self._enrich(merged, listing)
        return {"resposta": (answer.get("resposta") or "").strip(),
                "receita": answer.get("receita") or None,
                "acoes": actions, "llm": answer.get("_llm", True)}

    def _listing(self) -> list[dict]:
        try:
            return [i for i in self.sync.shopping_list()["items"] if not i["owned"]]
        except Exception:  # noqa: BLE001 - sem Cookidoo, conversa-se na mesma
            return []

    def _ask(self, messages, proposal, listing) -> dict:
        known = sorted({entries[0]["termo"] for entries in self.sync.store.rows.values()
                        if any(e["pid"] != IGNORE for e in entries)})
        current = [f'{i["name"]} ({_qty(i)})' for i in listing]
        lines = [
            "LISTA ATUAL (por comprar): " + (", ".join(current) or "vazia"),
            "NOMES JÁ USADOS: " + (", ".join(known[:200]) or "nenhum"),
            "PROPOSTA ATUAL: " + (_proposal_text(proposal) or "nenhuma"),
            "",
            "CONVERSA:",
        ]
        for m in messages[-MAX_TURNS:]:
            who = "Pessoa" if m["role"] == "user" else "Tu"
            lines.append(f'{who}: {m["text"].strip()}')
        answer = self.llm.ask("conversa", PROMPT_VERSION, SYSTEM, "\n".join(lines),
                              SCHEMA, max_tokens=900)
        changes = []
        for it in answer.get("adicionar", []):
            changes.append({"tipo": ADD, "item": it.get("item"), "origem": "pedido",
                            "quantidade": it.get("quantidade")})
        for name in answer.get("remover", []):
            changes.append({"tipo": REMOVE, "item": name})
        for t in answer.get("trocar", []):
            changes += [{"tipo": REMOVE, "item": t.get("de")},
                        {"tipo": ADD, "item": t.get("para"), "origem": "pedido"}]
        for q in answer.get("quantidades", []):
            changes.append({"tipo": QUANTITY, "item": q.get("item"),
                            "quantidade": q.get("quantidade")})
        if answer.get("receita"):
            changes += self._recipe(answer["receita"], answer.get("pessoas") or 4)
        return {**answer, "mudancas": changes, "_llm": True}

    def _recipe(self, dish: str, people: int) -> list[dict]:
        try:
            answer = self.llm.ask("receita", PROMPT_VERSION, SYSTEM_RECIPE,
                                  f"Prato: {dish}\nPessoas: {people}",
                                  SCHEMA_RECIPE, max_tokens=900)
        except LLMError as exc:
            _LOGGER.warning("ingredientes de %r: %s", dish, exc)
            return []
        out = []
        for ing in answer.get("ingredientes", []):
            name = (ing.get("item") or "").strip().lower()
            if name:
                out.append({"tipo": ADD, "item": name, "origem": "receita",
                            "precisa": ing.get("precisa"),
                            "em_casa": item_key(name) in PANTRY})
        return out

    def _without_llm(self, text: str) -> dict:
        """Sem modelo: a frase partida, e "2 leites" dá 2."""
        actions = []
        for part in assistant._SPLIT.split(text.strip()):
            m = _LEADING_QTY.match(part)
            name = _LEADING_QTY.sub("", part).strip().lower()
            if name:
                actions.append({"tipo": ADD, "item": name, "origem": "pedido",
                                "quantidade": float(m.group(1).replace(",", ".")) if m else None,
                                "precisa": None, "em_casa": False})
        return {"resposta": "", "receita": None, "mudancas": actions, "_llm": False}

    # --------------------------------------------------------- enriquecer

    def _enrich(self, raw: list[dict], listing: list[dict]) -> list[dict]:
        by_key = {i["key"]: i for i in listing}
        seen, actions = set(), []
        for a in raw:
            name = " ".join((a.get("item") or "").strip().lower().split())
            kind = a.get("tipo") if a.get("tipo") in (ADD, REMOVE, QUANTITY) else ADD
            if not name or name == "água":
                continue
            key = item_key(self.sync.items.resolve(name))
            if (kind, key) in seen:
                continue
            seen.add((kind, key))
            in_list = by_key.get(key)
            if kind != ADD and not in_list:
                continue   # tirar ou mudar o que não está na lista: nada a fazer
            actions.append({
                "tipo": kind, "item": in_list["name"] if in_list else name, "key": key,
                "ligado": a.get("ligado"),
                "origem": a.get("origem") or "pedido",
                "em_casa": bool(a.get("em_casa")) and a.get("origem") == "receita",
                "dito": _number(a.get("quantidade")), "precisa": a.get("precisa") or None,
                "na_lista": bool(in_list),
            })
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(self._fill, actions))
        for n, a in enumerate(actions):
            a["id"] = n
            # Ligado por omissão: o que pediste e não está em casa nem já na
            # lista com a mesma quantidade.
            default = not a["em_casa"] and not (
                a["tipo"] == ADD and a["na_lista"] and a["dito"] is None)
            # O que já estava no cartão fica como o deixaste.
            kept = a.pop("ligado")
            a["on"] = default if kept is None else bool(kept)
        return actions

    def _fill(self, a: dict) -> None:
        """Produto e quantidade de uma ação (corre em paralelo)."""
        if a["tipo"] == REMOVE:
            a.update(quantidade=None, razao_qtd=None, pid=None, produto=None)
            return
        chosen = [e for e in self.sync.store.get(a["item"]) if e["pid"] != IGNORE]
        pid = name = None
        a["produto_origem"] = None
        if chosen:
            best = self.sync.pick_best(a["item"]).get("chosen") or chosen[0]
            pid, name = best["pid"], best.get("nome_continente") or best["pid"]
            a["produto_origem"] = "escolhido"
            current = float(chosen[0].get("quantidade") or 1)
        else:
            guess = self._product_like(a["item"])
            if guess:
                pid, name = guess["pid"], guess["name"]
                a["produto_origem"] = "compraste"
            current = None
        a["pid"], a["produto"] = pid, name
        qty, why = self._quantity(a, pid, current)
        a["quantidade"], a["razao_qtd"] = qty, why

    def _product_like(self, term: str) -> dict | None:
        """Para um item sem produto, o mais parecido entre os que já
        escolheste e os que já compraste — se a semelhança for clara.

        "natas para culinária" da receita cai nas Natas UHT para Culinária que
        escolheste para "natas".
        """
        pool = {p["pid"]: {"pid": p["pid"], "name": p["name"], "vezes": p["vezes"]}
                for p in self.sync.matcher._bought().values()}
        for entries in self.sync.store.rows.values():
            for e in entries:
                if e["pid"] != IGNORE and e.get("nome_continente"):
                    pool.setdefault(e["pid"], {"pid": e["pid"], "name": e["nome_continente"],
                                               "vezes": 0})
        scored = sorted(((similarity(term, p["name"]), p["vezes"], p)
                         for p in pool.values()), key=lambda s: (-s[0], -s[1]))
        return scored[0][2] if scored and scored[0][0] >= 0.6 else None

    def _quantity(self, a: dict, pid: str | None, current: float | None):
        if a["dito"] is not None:
            return a["dito"], "disseste"
        if a["precisa"] and pid:
            packs = self._packs_for(a["precisa"], pid)
            if packs:
                return packs
        # O que acertaste à mão para o item vale mais do que a média.
        if current and current != 1:
            return current, "a quantidade que guardaste"
        usual = self._usual(pid) if pid else None
        if usual:
            return usual, "costumas levar"
        return current or 1.0, None

    def _packs_for(self, need: str, pid: str):
        """`("500 ml", pacote de 200 ml)` -> `(3, "a receita pede 500 ml; 200 ml cada")`.

        O tamanho da embalagem tira-se do preço e do preço por unidade de
        medida: 0,79€ a 3,95€/l são 0,2 l. Só com grandezas iguais.
        """
        wanted = _parse_amount(need)
        info = self.sync._price_of(pid)
        per_unit = parse_price_per_unit(info.get("price_per_unit"))
        if not wanted or not per_unit or not info.get("price"):
            return None
        unit = _TO_BASE.get(per_unit[1], (None, 0))[0]
        amount, base = wanted
        if unit != base or per_unit[0] <= 0:
            return None
        pack = info["price"] / per_unit[0]
        if pack <= 0:
            return None
        n = max(1, math.ceil(amount / pack - 0.05))   # 5% de folga: 510 g em 500 g é 1
        if n > MAX_QUANTITY:
            return None
        return float(n), f"a receita pede {need}; {_fmt(pack, base)} cada"

    def _usual(self, pid: str) -> float | None:
        """A mediana das quantidades desse produto nas encomendas, se mais de 1."""
        if self.orders is None:
            return None
        try:
            qs = [p["quantidade"] for p in self.orders.purchases(pid)
                  if p.get("quantidade") and (p.get("unidade") or "un") == "un"]
        except Exception:  # noqa: BLE001
            return None
        if len(qs) < 2:
            return None
        usual = round(statistics.median(qs))
        return float(usual) if usual > 1 else None

    # --------------------------------------------------------------- aplicar

    def apply(self, actions: list[dict]) -> dict:
        """Faz o que ficou ligado no cartão. Devolve o que fez, para dizer."""
        on = [a for a in actions if a.get("on")]
        added = [a for a in on if a["tipo"] == ADD and not a.get("na_lista")]
        if added:
            self.sync.add_additional_items([a["item"] for a in added])
        done = {"adicionados": len(added), "removidos": 0, "quantidades": 0}
        for a in on:
            qty = _number(a.get("quantidade")) or 1.0
            if a["tipo"] == REMOVE:
                self.sync.remove_item(a["item"])
                done["removidos"] += 1
                continue
            if a.get("pid") and not self.sync.store.get(a["item"]):
                # Produto proposto para um item sem produto: fica escolhido.
                self.sync.map_item(a["item"], str(a["pid"]), a.get("produto") or "", qty)
            elif self.sync.store.get(a["item"]):
                self.sync.set_quantity(a["item"], qty)
            if a["tipo"] == QUANTITY or a.get("na_lista"):
                done["quantidades"] += 1
        return done


def _merge(proposal: list[dict], changes: list[dict], listing: list[dict],
           resolve) -> list[dict]:
    """A proposta do cartão com as mudanças da última mensagem.

    Uma entrada por item. O que vem do cartão guarda o que lá fizeste: ligado
    ou desligado, e a quantidade se a disseste ou mudaste (`dito`).
    """
    def key(name):
        return item_key(resolve(" ".join((name or "").lower().split())))

    current: dict[str, dict] = {}
    for a in proposal:
        if a.get("item"):
            current[key(a["item"])] = {
                "tipo": a.get("tipo") or ADD, "item": a["item"],
                "quantidade": a.get("dito"), "precisa": a.get("precisa"),
                "origem": a.get("origem") or "pedido", "em_casa": a.get("em_casa", False),
                "ligado": a.get("on"),
            }
    in_list = {i["key"] for i in listing}
    for ch in changes:
        k = key(ch.get("item"))
        if not k:
            continue
        kind, qty = ch.get("tipo"), _number(ch.get("quantidade"))
        old = current.get(k)
        if kind == REMOVE and not old:
            # "tira as natas" também tira as "natas para culinária" da receita.
            for other in [o for o in current if o.startswith(k + " ")]:
                del current[other]
        if kind == REMOVE:
            if old and old["tipo"] != REMOVE:
                del current[k]            # tirar da proposta o que lá estava
                if k not in in_list:
                    continue
            current[k] = {**ch, "ligado": True}
        elif kind == QUANTITY and old:
            old.update(quantidade=qty, ligado=True)
        elif kind == ADD and old and old["tipo"] == ADD:
            old.update({f: ch[f] for f in ("precisa", "origem", "em_casa") if ch.get(f) is not None})
            if qty is not None:
                old.update(quantidade=qty, ligado=True)
        else:
            current[k] = {**ch, "ligado": None}
    return list(current.values())


# Palavras que dizem que um pedaço da frase não é só um nome de item.
_NOT_A_NAME = re.compile(
    r"\b(para|falta|faltam|receita|jantar|almo[cç]o|tira|tirar|remove|n[aã]o|"
    r"mais|menos|afinal|troca|quero|preciso|p[oõ]e|qual|quanto|como)\b", re.IGNORECASE)


_EDITS = re.compile(
    r"\b(tira|tirar|tiras|remove|remover|troca|trocar|n[aã]o|afinal|mais|menos|"
    r"sem\s+o|sem\s+a|em\s+vez)\b", re.IGNORECASE)
_ARTICLE = re.compile(r"^(o|a|os|as|um|uma|uns|umas)\s+", re.IGNORECASE)


def _with_named(changes: list[dict], text: str) -> list[dict]:
    """As mudanças, mais os nomes simples da frase que o modelo esqueceu.

    "leite, natas e o que falta para bacalhau com natas": o modelo pequeno às
    vezes só vê o prato. "leite" e "natas" são nomes soltos na frase e entram
    sempre — a não ser que a receita já traga um mais específico ("natas para
    culinária"), que fica no lugar.
    """
    # Uma frase que tira, troca ou muda não se parte em nomes: "tira o vinho
    # e o pimentão" daria um item "o pimentão".
    if _EDITS.search(text):
        return list(changes)
    have = [item_key(c.get("item") or "") for c in changes if c.get("tipo") == ADD]
    removed = {item_key(c.get("item") or "") for c in changes if c.get("tipo") != ADD}
    out = list(changes)
    for part in assistant._SPLIT.split(text.strip()):
        m = _LEADING_QTY.match(part)
        name = _ARTICLE.sub("", _LEADING_QTY.sub("", part).strip().lower())
        if not name or len(name.split()) > 3 or _NOT_A_NAME.search(name):
            continue
        key = item_key(name)
        # Já coberto por um item do modelo, mais geral ou mais específico:
        # "dúzia de ovos" são os "ovos", "natas" são as "natas para culinária".
        words = set(key.split())
        if key in removed or any(set(h.split()) <= words or words <= set(h.split())
                                 for h in have if h):
            continue
        out.append({"tipo": ADD, "item": name, "origem": "pedido",
                    "quantidade": float(m.group(1).replace(",", ".")) if m else None})
        have.append(key)
    return out


def _qty(item: dict) -> str:
    mapped = item.get("mapped") or {}
    if item.get("status") == "mapeado":
        return f'{mapped.get("quantidade") or 1:g}'
    return "sem produto"


def _proposal_text(proposal: list[dict]) -> str:
    parts = []
    for a in proposal:
        if not a.get("on", True):
            continue
        qty = a.get("quantidade")
        parts.append(f'{a.get("tipo", ADD)} {a.get("item")}' + (f" ×{qty:g}" if qty else ""))
    return "; ".join(parts)


def _number(value) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if 0 < n <= 999 else None


def _parse_amount(text: str) -> tuple[float, str] | None:
    """`"500 ml"` -> `(0.5, "l")`; `"6 un"` -> `(6, "un")`; `"2 dentes"` -> `None`."""
    m = _AMOUNT.search(text or "")
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    unit = (m.group(2) or "un").lower()
    if unit.startswith("unid"):
        unit = "un"
    base = _TO_BASE.get(unit)
    if not base:
        return None
    # "2 dentes de alho": um número sem unidade que não é "un" não se converte.
    rest = text[m.end():].strip().lower()
    if not m.group(2) and rest and not rest.startswith(("un", "x")):
        return None
    return value * base[1], base[0]


def _fmt(amount: float, unit: str) -> str:
    if unit == "l":
        return f"{amount * 1000:.0f} ml" if amount < 1 else f"{amount:g} l"
    if unit == "kg":
        return f"{amount * 1000:.0f} g" if amount < 1 else f"{amount:g} kg"
    return f"{amount:g} un"
