"""Espelho entre a lista de compras do Cookidoo e o carrinho do Continente."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from . import assistant
from .client import ContinenteClient
from .cookidoo import CookidooClient, CookidooError
from .items import ACCEPTED, REJECTED, ItemStore, Normalizer
from .mapping import (
    IGNORE,
    MappingStore,
    Matcher,
    cheapest,
    item_key,
    load_known_products,
)

# Quanto tempo vale um preço lido do site. Os preços mudam de dia para dia,
# não de minuto para minuto — e cada leitura são duas páginas do continente.pt.
PRICE_TTL = 30 * 60


class ShoppingSync:
    """Junta as três peças: a lista, as correspondências e o carrinho."""

    def __init__(self, continente: ContinenteClient | None = None,
                 cookidoo: CookidooClient | None = None,
                 store: MappingStore | None = None,
                 cookidoo_credentials: tuple[str, str] | None = None,
                 llm=None, orders=None):
        self.continente = continente or ContinenteClient()
        self._cookidoo = cookidoo
        self._cookidoo_credentials = cookidoo_credentials
        # As junções aceites ("gemas de ovo" é ovos) decidem a que item cada
        # termo pertence — e o mapeamento guarda-se por item.
        self.items = ItemStore()
        self.store = store or MappingStore(resolver=self.items.resolve)
        self.normalizer = Normalizer(self.items, self.store, llm)
        self.matcher = Matcher(self.continente, self.store,
                               load_known_products(),
                               history=orders.products if orders else None)
        # A lista do Cookidoo custa um login e três pedidos. As decisões de
        # mapeamento não a alteram, por isso guarda-se até pedires outra.
        self._cached_list: dict | None = None
        # O LLM a escolher substitutos (`chooser.Chooser`); posto pelo
        # coordinator, `None` sem Ollama.
        self.chooser = None
        # Preços dos candidatos, para não voltar ao site a cada comparação:
        # pid -> (quando, info).
        self._price_cache: dict[str, tuple[float, dict]] = {}

    @property
    def cookidoo(self) -> CookidooClient:
        if self._cookidoo is None:
            email, password = self._cookidoo_credentials or (None, None)
            self._cookidoo = CookidooClient(email, password)
        return self._cookidoo

    # -------------------------------------------------------------- a lista

    def shopping_list(self, include_owned: bool = True,
                      refresh: bool = False) -> dict:
        """A lista do Cookidoo com o estado de mapeamento de cada item.

        Mostra tudo por omissão, incluindo o que está marcado como "já tenho":
        esconder itens por causa de uma flag mal interpretada seria pior do que
        mostrar de mais. Quem filtra é a app.

        Não vai à pesquisa do Continente: isto tem de ser instantâneo. As
        hipóteses para os itens por decidir pedem-se com `candidates()`.
        """
        if refresh or self._cached_list is None:
            self._cached_list = self.cookidoo.shopping_list()
        raw = self._cached_list

        items = [
            {**group, **self._state(group["name"])}
            for group in _group_by_name(raw["ingredients"] + raw["additional"],
                                        self.items.resolve)
            if include_owned or not group["owned"]
        ]
        return {
            "items": items,
            "recipes": raw["recipes"],
            "counts": _counts(items),
        }

    def _state(self, term: str) -> dict:
        saved = self.store.get(term)
        if not saved:
            return {"status": "por_decidir", "mapped": None, "options": [],
                    "proposta": self._proposal(term)}
        if any(e["pid"] == IGNORE for e in saved):
            return {"status": "ignorado", "mapped": saved[0], "options": []}
        pick = self.pick_best(term)
        return {
            "status": "mapeado",
            "mapped": pick["chosen"] or saved[0],
            "options": saved,
            "basis": pick["basis"] if len(saved) > 1 else None,
        }

    def _proposal(self, term: str) -> dict | None:
        """A junção que o LLM propõe para este termo, pronta a mostrar."""
        row = self.items.proposal(term)
        if not row:
            return None
        if row["item"] == IGNORE:
            return {"ignorar": True, "razao": row["razao"]}
        products = [e for e in self.store.get(row["item"]) if e["pid"] != IGNORE]
        if not products:
            return None   # o item perdeu o produto entretanto
        return {"item": row["item"], "razao": row["razao"],
                "produto": products[0].get("nome_continente") or products[0]["pid"]}

    def pick_best(self, term: str) -> dict:
        """Qual dos produtos aceites para este termo se compra hoje.

        Com um só produto não há nada a decidir; com vários, ganha o mais
        barato à unidade de medida (ver `mapping.cheapest`).
        """
        saved = [e for e in self.store.get(term) if e["pid"] != IGNORE]
        if not saved:
            return {"chosen": None, "basis": None}
        if len(saved) == 1:
            return {"chosen": saved[0], "basis": None}

        enriched = []
        for entry in saved:
            info = self._price_of(entry["pid"])
            enriched.append({**entry, **info})
        result = cheapest(enriched)
        return {"chosen": result["chosen"], "basis": result["basis"],
                "candidates": result["candidates"],
                "unavailable": result["unavailable"]}

    def _price_of(self, pid: str) -> dict:
        """Preço atual de um produto, guardado enquanto a app corre."""
        cached = self._price_cache.get(pid)
        if cached and time.monotonic() - cached[0] < PRICE_TTL:
            return cached[1]
        try:
            p = self.continente.product(pid)
            info = {
                "price": p.get("price"),
                "price_per_unit": p.get("price_per_unit"),
                "out_of_stock": p.get("out_of_stock", False),
                "nome_continente": p.get("name") or "",
            }
        except Exception:
            info = {"price": None, "price_per_unit": None,
                    "out_of_stock": True, "nome_continente": ""}
        self._price_cache[pid] = (time.monotonic(), info)
        return info

    # ---------------------------------------------------------- as hipóteses

    def candidates(self, term: str, limit: int = 6) -> list[dict]:
        return self.matcher.candidates(term, limit=limit)

    def candidates_for(self, terms: list[str], limit: int = 6) -> dict:
        """Hipóteses para vários termos ao mesmo tempo.

        Cada termo é uma pesquisa no Continente; em série, uma lista de vinte
        itens demorava quase um minuto.
        """
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(
                lambda t: (t, self._safe_candidates(t, limit)), terms
            ))
        return dict(results)

    def _safe_candidates(self, term: str, limit: int) -> list[dict]:
        try:
            return self.matcher.candidates(term, limit=limit)
        except Exception:
            return []

    def search(self, query: str, limit: int = 100, start: int = 0) -> dict:
        """Pesquisa livre, para quando nenhuma hipótese serve."""
        found = self.continente.search(query, limit=limit, start=start)
        # O que já compraste vem primeiro, pela ordem da pesquisa.
        bought = self.matcher._bought()
        results = [
            {**p, "origin": "já compras", "vezes": bought[p["pid"]]["vezes"], "score": None}
            if p["pid"] in bought else {**p, "origin": "pesquisa", "score": None}
            for p in found["results"]]
        results.sort(key=lambda p: p["origin"] != "já compras")
        return {**found, "results": results}

    # ------------------------------------------------------- as decisões

    def map_item(self, term: str, pid: str, name: str = "",
                 quantity: float = 1.0, replace: bool = True) -> dict:
        """Escolhe um produto para o termo.

        `replace=False` acrescenta-o aos já aceites, em vez de os substituir —
        é assim que um item passa a ter vários candidatos.
        """
        if replace:
            return self.store.set(term, pid, name, quantity)
        return self.store.add(term, pid, name, quantity)

    def map_items(self, term: str, choices: list[dict],
                  quantity: float = 1.0) -> list[dict]:
        """Guarda, numa única decisão, todos os produtos aceites para um item."""
        unique = []
        seen = set()
        for choice in choices:
            pid = str(choice.get("pid", "")).strip()
            if pid and pid not in seen:
                unique.append((pid, choice.get("name", "")))
                seen.add(pid)
        if not unique:
            raise ValueError("escolhe pelo menos um produto")
        first_pid, first_name = unique[0]
        self.store.set(term, first_pid, first_name, quantity)
        for pid, name in unique[1:]:
            self.store.add(term, pid, name, quantity)
        return self.store.get(term)

    def parse_request(self, text: str) -> dict:
        """Prepara a pré-visualização de um pedido em texto livre.

        Cada item diz se já tem produto (vai direto para o carrinho) e se já
        está na lista por comprar (não vale a pena pô-lo outra vez).
        """
        known = [entries[0]["termo"] for entries in self.store.rows.values()
                 if any(e["pid"] != IGNORE for e in entries)]
        parsed = assistant.parse(text, self.normalizer.llm, known)
        pending = set()
        if self._cached_list is not None:
            pending = {i["key"] for i in self.shopping_list()["items"]
                       if not i["owned"]}
        for it in parsed["itens"]:
            products = [e for e in self.store.get(it["nome"]) if e["pid"] != IGNORE]
            it["produto"] = (products[0].get("nome_continente") or products[0]["pid"]
                             if products else None)
            it["na_lista"] = item_key(self.items.resolve(it["nome"])) in pending
        return parsed

    def add_additional_items(self, names: list[str]) -> list[dict]:
        """Adiciona extras no Cookidoo e à cópia em memória.

        Reler a lista inteira só para ver o que acabou de entrar fazia o botão
        de adicionar demorar o dobro. O Cookidoo devolve os itens criados, com
        o id, e é isso que se junta à cópia.
        """
        added = self.cookidoo.add_additional_items(names)
        if self._cached_list is not None:
            self._cached_list["additional"] += [
                {**a, "amount": "", "recipes": []} for a in added]
        return added

    def remove_item(self, term: str) -> dict:
        """Tira um item da lista por comprar.

        Os extras apagam-se do Cookidoo. Os ingredientes de receita não se
        apagam um a um — só tirando a receita inteira —, por isso passam a
        "Itens que tem", que é o mesmo que riscar da lista. O produto escolhido
        para o item fica guardado para a próxima vez.
        """
        key = item_key(self.items.resolve(term))
        group = next((g for g in self.shopping_list()["items"]
                      if g["key"] == key), None)
        if group is None:
            raise ValueError(f"{term!r} não está na lista")
        extra, recipe = group["ids"]["extra"], group["ids"]["receita"]
        self.cookidoo.remove_additional_items(extra)
        if recipe:
            self.cookidoo.mark_owned(recipe, [])
        raw = self._cached_list
        if raw is not None:
            raw["additional"] = [a for a in raw["additional"] if a["id"] not in extra]
            for i in raw["ingredients"]:
                if i["id"] in recipe:
                    i["owned"] = True
        return {"apagados": len(extra), "riscados": len(recipe)}

    def unmap_option(self, term: str, pid: str) -> bool:
        return self.store.remove(term, pid)

    def set_quantity(self, term: str, quantity: float) -> list[dict]:
        return self.store.set_quantity(term, quantity)

    def ignore_item(self, term: str) -> dict:
        return self.store.set(term, IGNORE, "(ignorado)", 0)

    def unmap_item(self, term: str) -> bool:
        return self.store.forget(term)

    # --------------------------------------------------------- os itens

    def propose_items(self) -> dict:
        """Pede ao LLM junções para os itens da lista ainda por decidir."""
        listing = self.shopping_list()
        pending = [i for i in listing["items"] if i["status"] == "por_decidir"]
        return self.normalizer.propose(pending)

    def accept_proposal(self, term: str) -> dict:
        """Aceita a junção proposta: o termo passa a ser o item."""
        row = self.items.proposal(term)
        if not row:
            raise ValueError(f"não há proposta para {term!r}")
        if row["item"] == IGNORE:
            self.items.forget(term)
            self.ignore_item(term)
        else:
            self.items.set_state(term, ACCEPTED)
        return self._state(term)

    def reject_proposal(self, term: str) -> dict:
        self.items.set_state(term, REJECTED)
        return self._state(term)

    def unjoin_item(self, term: str) -> bool:
        """Desfaz uma junção aceite: o termo volta a ser ele próprio."""
        return self.items.forget(term)

    # ------------------------------------------------------- para o carrinho

    def send_to_cart(self, terms: list[str] | None = None,
                     include_owned: bool = False,
                     mark_done: bool = True) -> dict:
        """Atira para o carrinho os itens já mapeados.

        Ao contrário da listagem, aqui os itens marcados como "já tenho" ficam
        de fora por omissão: vê-se tudo, compra-se só o que falta.

        Junta quantidades quando dois itens da lista apontam ao mesmo produto
        — duas receitas a pedir cebola não são duas idas ao mesmo produto.
        """
        listing = self.shopping_list(include_owned=include_owned)
        wanted = [
            i for i in listing["items"]
            if i["status"] == "mapeado"
            and (terms is None or item_key(i["name"]) in
                 {item_key(t) for t in terms})
        ]

        merged: dict[str, dict] = {}
        for item in wanted:
            pid = item["mapped"]["pid"]
            qty = float(item["mapped"].get("quantidade") or 1)
            if pid in merged:
                merged[pid]["quantity"] += qty
                merged[pid]["terms"].append(item["name"])
            else:
                merged[pid] = {
                    "product": pid,
                    "quantity": qty,
                    "terms": [item["name"]],
                    "produto": item["mapped"].get("nome_continente") or pid,
                    # Os outros produtos aceites, para o caso de este falhar.
                    "alternativas": [
                        o for o in (item.get("options") or [])
                        if o["pid"] != pid and o["pid"] != IGNORE
                    ],
                }

        if not merged:
            return {"added": 0, "failed": 0, "results": [],
                    "cart": self.continente.cart(),
                    "skipped": len(listing["items"]), "marked": 0}

        results = [self._add_with_fallback(entry) for entry in merged.values()]
        out = {
            "added": sum(1 for r in results if r.get("ok")),
            "failed": sum(1 for r in results if not r.get("ok")),
            "results": results,
            "cart": self.continente.cart(),
            "skipped": len(listing["items"]) - len(merged),
        }

        if mark_done:
            bought = {t for r in results if r.get("ok") for t in r["terms"]}
            out["marked"] = self._mark_done(wanted, bought)
        else:
            out["marked"] = 0
        return out

    def _add_with_fallback(self, entry: dict) -> dict:
        """Põe um produto no carrinho, tentando os outros aceites se falhar.

        Escolher três areias e ficar sem nenhuma porque a mais barata esgotou
        seria um desperdício — se há alternativas, tenta-se a seguinte.
        """
        tried: list[dict] = []
        candidates = [{"pid": entry["product"], "nome_continente": entry["produto"]}]
        candidates += entry["alternativas"]

        for n, candidate in enumerate(candidates):
            try:
                result = self.continente.add_to_cart(
                    candidate["pid"], entry["quantity"]
                )
            except Exception as exc:  # noqa: BLE001 - a razão vai no resultado
                result = {"ok": False, "pid": candidate["pid"], "reason": str(exc)}

            result["terms"] = entry["terms"]
            result["produto"] = (
                (result.get("line") or {}).get("name")
                or candidate.get("nome_continente") or candidate["pid"]
            )
            if result.get("ok"):
                if n:
                    result["fallback"] = (
                        f"{tried[0]['produto']} não deu ({tried[0]['reason']})"
                    )
                return result
            tried.append(result)

        # Nenhum dos aceites serviu: o LLM procura o equivalente mais parecido.
        substitute = self._substitute(entry, tried)
        if substitute:
            return substitute

        # Nenhum serviu: devolve-se a primeira tentativa, com nota das outras.
        final = tried[0]
        if len(tried) > 1:
            final["tambem_falharam"] = [
                {"produto": t["produto"], "reason": t.get("reason")}
                for t in tried[1:]
            ]
        return final

    def _substitute(self, entry: dict, tried: list[dict]) -> dict | None:
        """Põe no carrinho o substituto que o LLM escolher, se houver.

        Não muda o mapeamento: é uma troca desta vez, e o relatório do envio
        di-lo com a razão. Fica à tua frente no carrinho antes de pagares.
        """
        if self.chooser is None or not self.chooser.available():
            return None
        term = entry["terms"][0]
        try:
            results = self.continente.search(term, limit=36)["results"]
        except Exception:  # noqa: BLE001 - sem pesquisa, sem substituto
            return None
        pick = self.chooser.substitute(
            term, [t["produto"] for t in tried], results,
            exclude={str(t.get("pid")) for t in tried})
        if not pick:
            return None
        try:
            result = self.continente.add_to_cart(pick["pid"], entry["quantity"])
        except Exception:  # noqa: BLE001
            return None
        if not result.get("ok"):
            return None
        result["terms"] = entry["terms"]
        result["produto"] = (result.get("line") or {}).get("name") or pick["name"]
        result["substituto"] = {"pid": pick["pid"], "razao": pick["razao"]}
        result["fallback"] = (
            f"{tried[0]['produto']} não deu ({tried[0].get('reason')}); "
            f"substituto escolhido pela IA — {pick['razao']}")
        return result

    def _mark_done(self, items: list[dict], bought_terms: set[str]) -> int:
        """Põe o visto no Cookidoo nos itens que entraram mesmo no carrinho.

        Só nos que entraram: marcar um item que falhou faria desaparecer da
        lista uma coisa que continuas a precisar de comprar.

        Cada linha pode representar várias entradas do Cookidoo — três receitas
        a pedir cebola são três vistos a pôr, não um.
        """
        bought = {item_key(t) for t in bought_terms}
        ingredient_ids: list[str] = []
        additional_ids: list[str] = []
        for item in items:
            if item_key(item["name"]) not in bought:
                continue
            ingredient_ids += item["ids"]["receita"]
            additional_ids += item["ids"]["extra"]
        if not ingredient_ids and not additional_ids:
            return 0
        try:
            self.cookidoo.mark_owned(ingredient_ids, additional_ids)
        except CookidooError:
            return 0
        # O que o Cookidoo passou a ter, sem o reler.
        done = set(ingredient_ids) | set(additional_ids)
        raw = self._cached_list or {"ingredients": [], "additional": []}
        for entry in raw["ingredients"] + raw["additional"]:
            if entry["id"] in done:
                entry["owned"] = True
        return len(ingredient_ids) + len(additional_ids)

    def status(self) -> dict:
        info = {"mappings": len(self.store),
                "mapping_file": str(self.store.path),
                "continente": self.continente.whoami()}
        try:
            self.cookidoo  # noqa: B018 - força a validação das credenciais
            info["cookidoo"] = "credenciais presentes"
        except CookidooError as exc:
            info["cookidoo"] = str(exc)
        return info


def _group_by_name(entries: list[dict], resolve=None) -> list[dict]:
    """Junta numa linha as entradas que são o mesmo artigo.

    A lista do Cookidoo repete nomes: "cebola" vem de três receitas e ainda de
    ti, e há artigos adicionais escritos duas vezes. Cada entrada tem o seu
    `id`, mas para quem compra é tudo o mesmo produto — mostrar quatro linhas
    iguais só confunde.

    Duas decisões que o agrupamento obriga a tomar:

    * **Marcado** só quando *todas* as entradas estão marcadas. Se ainda há uma
      por marcar, ainda precisas de comprar.
    * **O nome** é o da primeira entrada, mas prefere-se um que comece por
      maiúscula: entre "cif creme" e "Cif creme", mostra-se o segundo.

    Junta-se por item, não só por nome igual: "Cebolas" e "cebola" têm a
    mesma chave, e um termo com junção aceite ("Leite vaca" é leite) vai para
    a linha do item e mostra o nome dele. Os nomes originais ficam em `names`.
    """
    resolve = resolve or (lambda name: name)
    groups: dict[str, dict] = {}
    for entry in entries:
        item = resolve(entry["name"])
        key = item_key(item)
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "key": key,
                "name": item,
                "names": [],
                "amount": "",
                "amounts": [],
                "count": 0,
                "owned": True,
                "owned_count": 0,
                "source": entry["source"],
                "sources": {},
                "recipes": [],
                "ids": {"receita": [], "extra": []},
            }
        group["count"] += 1
        if entry["owned"]:
            group["owned_count"] += 1
        else:
            group["owned"] = False
        if item[:1].isupper() and not group["name"][:1].isupper():
            group["name"] = item
        if entry["name"] not in group["names"]:
            group["names"].append(entry["name"])
        if entry["amount"] and entry["amount"] not in group["amounts"]:
            group["amounts"].append(entry["amount"])
        group["sources"][entry["source"]] = group["sources"].get(entry["source"], 0) + 1
        group["ids"][entry["source"]].append(entry["id"])
        for recipe in entry.get("recipes") or []:
            if recipe not in group["recipes"]:
                group["recipes"].append(recipe)

    for group in groups.values():
        group["amount"] = " · ".join(group["amounts"])
        # A origem dominante decide o crachá; "receita" ganha a "extra".
        group["source"] = "receita" if group["sources"].get("receita") else "extra"
        group["id"] = group["key"]   # identidade estável para a interface
        # Os nomes que só aqui estão por uma junção aceite ("Leite vaca" na
        # linha do leite). Plurais e maiúsculas não contam.
        group["aliases"] = [n for n in group["names"]
                            if item_key(n) != group["key"]]
    return list(groups.values())


def _counts(items: list[dict]) -> dict:
    out = {"total": len(items), "mapeado": 0, "por_decidir": 0, "ignorado": 0,
           "owned": 0, "a_comprar": 0}
    for i in items:
        out[i["status"]] = out.get(i["status"], 0) + 1
        if i.get("owned"):
            out["owned"] += 1
        elif i["status"] == "mapeado":
            out["a_comprar"] += 1
    return out
