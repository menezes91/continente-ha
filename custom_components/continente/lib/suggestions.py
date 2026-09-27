"""Sugestões: o que costumas comprar e ainda não está na lista.

Olha para as encomendas e mede o ritmo de cada item em *encomendas*, não em
dias. Há meses sem encomendas pelo meio (férias, compras na loja), e contar
dias faria tudo parecer atrasado; "vem de duas em duas encomendas" aguenta
essas pausas.

O ritmo é por item, não por produto: o leite Continente numa semana e o
Milhafre na outra são leite, todas as semanas. Juntar produtos em itens é
trabalho para o LLM (`ProductItems`); sem ele, cada produto é o seu item, a
não ser que o tenhas escolhido para um termo da lista.

As contas são todas aqui, em Python. Ao modelo só se pede que leia nomes.
"""
from __future__ import annotations

import logging
import statistics
from collections import defaultdict

from .llm import LLMError
from .mapping import IGNORE, item_key

_LOGGER = logging.getLogger(__name__)

# Precisa de pelo menos duas compras para haver ritmo.
MIN_PURCHASES = 2

SYSTEM = """Arrumas o histórico de compras de supermercado de uma casa portuguesa. Recebes produtos do continente.pt (nome, marca, categoria do site) e dás a cada um o ITEM de lista de compras que ele satisfaz.

O item é o nome curto que uma pessoa escreveria na lista: minúsculas, português de Portugal, sem marca, sem tamanho, sem embalagem. Exemplos: "Leite UHT Meio Gordo Continente" → "leite meio-gordo"; "Leite UHT Meio Gordo Pastagem Açores Milhafre" → "leite meio-gordo"; "Banana Continente" → "banana"; "Água sem Gás Garrafão Luso" → "água sem gás"; "Atum em Azeite Continente" → "atum em lata"; "Areia Absorvente Aglomerante Perfumado Lavanda Continente Pet" → "areia do gato".

Dois produtos têm o mesmo item quando um substitui o outro numa compra normal: outra marca, outro tamanho, outra embalagem. Têm itens diferentes quando a variedade muda o que se compra: meio-gordo ≠ magro, natural ≠ de morango, sem gás ≠ com gás, peito de frango ≠ asas de frango.

Usa sempre o mesmo nome para o mesmo item, mesmo que venham em categorias diferentes."""

SCHEMA = {
    "type": "object",
    "properties": {
        "produtos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "item": {"type": "string", "maxLength": 60},
                },
                "required": ["n", "item"],
            },
        },
    },
    "required": ["produtos"],
}
# Pede-se o número da linha, não o pid: copiar números de sete algarismos
# para dentro do JSON sai torto (",2388486") com demasiada frequência.
PROMPT_VERSION = 2
BATCH = 35


class ProductItems:
    """Que item satisfaz cada produto comprado."""

    def __init__(self, mapping, llm=None):
        self.mapping = mapping
        self.llm = llm

    def assign(self, products: list[dict]) -> dict[str, str]:
        """`pid -> nome do item`, para todos os produtos dados.

        Os produtos que escolheste para um termo da lista ficam com esse termo
        como item — é a decisão mais fiável que há. O LLM dá nome ao resto, em
        lotes ordenados por categoria para os parecidos virem juntos; a mesma
        chave de item junta depois o que veio em lotes diferentes.
        """
        chosen = self._chosen()
        out = {p["pid"]: chosen[p["pid"]] for p in products if p["pid"] in chosen}
        rest = [p for p in products if p["pid"] not in out]

        named: dict[str, str] = {}
        if self.llm is not None and rest and self.llm.available():
            ordered = sorted(rest, key=lambda p: (p.get("categoria") or "", p["nome"] or ""))
            for i in range(0, len(ordered), BATCH):
                try:
                    named.update(self._ask(ordered[i:i + BATCH]))
                except LLMError as exc:
                    _LOGGER.warning("itens das encomendas: %s", exc)
                    break

        # Um item do LLM que calha num produto escolhido por ti passa a ter o
        # nome do teu termo: "leite meio-gordo" do Milhafre junta-se ao "leite"
        # que já mapeaste para o Continente.
        rename = {}
        for p in products:
            if p["pid"] in chosen and p["pid"] in named:
                rename[item_key(named[p["pid"]])] = chosen[p["pid"]]
        for p in rest:
            name = named.get(p["pid"])
            out[p["pid"]] = rename.get(item_key(name), name) if name else p["nome"]
        return out

    def _chosen(self) -> dict[str, str]:
        chosen = {}
        for entries in self.mapping.rows.values():
            for e in entries:
                if e["pid"] != IGNORE and e["pid"] not in chosen:
                    chosen[e["pid"]] = e["termo"]
        return chosen

    def _ask(self, batch: list[dict]) -> dict[str, str]:
        lines = [f'{n}. {p["nome"]} | {p.get("marca") or "-"} | {p.get("categoria") or "-"}'
                 for n, p in enumerate(batch, 1)]
        prompt = ("Produtos (número. nome | marca | categoria):\n" + "\n".join(lines)
                  + "\n\nDá o item de cada um, com o número da linha.")
        answer = self.llm.ask("itens-encomendas", PROMPT_VERSION, SYSTEM, prompt,
                              SCHEMA, max_tokens=30 * len(batch) + 100)
        out = {}
        for a in answer.get("produtos", []):
            n, name = a.get("n"), (a.get("item") or "").strip().lower()
            if isinstance(n, int) and 1 <= n <= len(batch) and name:
                out[batch[n - 1]["pid"]] = name
        return out


def suggest(orders, product_items: ProductItems, listing: dict | None = None,
            cart: dict | None = None, prices=None, limit: int = 12) -> dict:
    """O que costumas comprar, está na altura, e não está na lista nem no carrinho.

    `orders` é um `OrderStore`. A encomenda aberta conta como compra feita: as
    sugestões são para a encomenda seguinte.
    """
    history = [o for o in orders.orders() if o.get("dia")]
    history.sort(key=lambda o: o["dia"])
    if len(history) < 2:
        return {"sugestoes": [], "encomendas": len(history),
                "motivo": "precisa de pelo menos duas encomendas"}

    lines = []
    for n, o in enumerate(history):
        for line in orders.order(o["numero"])["linhas"]:
            lines.append({**line, "idx": n, "dia": o["dia"]})

    products = {}
    for l in lines:
        products[l["pid"]] = {"pid": l["pid"], "nome": l["nome"],
                              "marca": l["marca"], "categoria": l["categoria"]}
    item_of = product_items.assign(list(products.values()))
    chosen = set(product_items._chosen())

    by_item: dict[str, dict] = defaultdict(lambda: {"orders": set(), "lines": []})
    for l in lines:
        name = item_of.get(l["pid"]) or l["nome"]
        entry = by_item[item_key(name)]
        entry.setdefault("nome", name)
        entry["orders"].add(l["idx"])
        entry["lines"].append(l)

    in_list, in_cart = _already_there(listing, cart)
    n = len(history)
    out = []
    for key, entry in by_item.items():
        idx = sorted(entry["orders"])
        if len(idx) < MIN_PURCHASES:
            continue
        pids = {l["pid"] for l in entry["lines"]}
        if key in in_list or pids & in_cart or pids & in_list:
            continue
        gaps = [b - a for a, b in zip(idx, idx[1:])]
        every = statistics.median(gaps)
        # Quantas encomendas terão passado, contando com a próxima.
        since = n - idx[-1]
        # Ainda não está na altura, ou já passou tanto tempo que parece que
        # deixaste de comprar — duas vezes em fevereiro não é um hábito.
        if since < every or since > 2 * every + 1:
            continue
        # O produto a propor: o que escolheste para este item, se houver;
        # senão o da compra mais recente.
        last = max(entry["lines"], key=lambda l: (
            l["pid"] in chosen, l["idx"], l["total"] or 0))
        suggestion = {
            "item": entry["nome"],
            "key": key,
            "pid": last["pid"],
            "produto": last["nome"],
            "url": last.get("url"),
            "vezes": len(idx),
            "de_cada": every,
            "desde": since - 1,
            "ultima": last["dia"],
            "quantidade": last["quantidade"],
            "unidade": last["unidade"],
            "preco_pago": _unit(last),
            "razao": _why(len(idx), n, every, since - 1),
            # Mais compras e mais atraso, mais à frente.
            "peso": round(len(idx) / n * min(since / every, 2), 3),
        }
        # Se o item já tem produto escolhido, é esse que vai para o carrinho —
        # mostra-se esse, mesmo que nunca tenha vindo numa encomenda.
        mapped = [e for e in product_items.mapping.get(entry["nome"])
                  if e["pid"] != IGNORE]
        if mapped:
            suggestion.update(pid=mapped[0]["pid"], mapeado=True,
                              produto=mapped[0].get("nome_continente") or mapped[0]["pid"])
        promo = _promo(prices, suggestion["pid"]) if prices else None
        if promo:
            suggestion["promocao"] = promo
            suggestion["peso"] += 0.5
        out.append(suggestion)

    out.sort(key=lambda s: (-s["peso"], s["item"]))
    return {"sugestoes": out[:limit], "encomendas": n}


def _already_there(listing, cart) -> tuple[set, set]:
    """Chaves e pids do que já vai: a lista por comprar e o carrinho."""
    keys, pids = set(), set()
    for it in (listing or {}).get("items", []):
        if it.get("owned") or it.get("status") == "ignorado":
            continue
        keys.add(item_key(it["name"]))
        for option in it.get("options") or []:
            keys.add(item_key(option.get("termo") or ""))
            pids.add(str(option["pid"]))
    in_cart = {str(line.get("pid")) for line in (cart or {}).get("items", [])
               if line.get("pid")}
    return keys | pids, in_cart


def _why(times: int, total: int, every: float, since: int) -> str:
    """Uma frase que diga porquê, sem números que só confundem."""
    if times == total:
        return f"vem em todas as encomendas ({times} de {total})"
    rhythm = round(every)
    if rhythm <= 1:
        head = f"veio em {times} das {total} encomendas"
    else:
        head = f"costuma vir a cada {rhythm} encomendas"
    if since <= 0:
        return head + ", incluindo a última"
    return head + f"; não vem há {since} {'encomenda' if since == 1 else 'encomendas'}"


def _unit(line) -> float | None:
    if line.get("total") is None or not line.get("quantidade"):
        return None
    return round(line["total"] / line["quantidade"], 2)


def _promo(prices, pid: str) -> dict | None:
    """Se o último preço registado está abaixo do PVPR, é promoção."""
    try:
        h = prices.history(pid)
    except Exception:  # noqa: BLE001 - sem histórico não há promoção a dizer
        return None
    if h.get("preco_ref") and h.get("atual") and h["atual"] < h["preco_ref"]:
        return {"preco": h["atual"], "pvpr": h["preco_ref"]}
    return None
