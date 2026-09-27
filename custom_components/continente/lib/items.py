"""Itens: o que a casa compra, por baixo dos nomes que se escrevem.

A lista do Cookidoo diz "gemas de ovo", "Leite vaca", "sumo de limão"; o que se
compra é ovos, leite, limão. Um item junta os termos que pedem a mesma coisa da
prateleira, para que a decisão de produto se tome uma vez só.

Há duas camadas:

* **Regra fixa** (`mapping.item_key`): maiúsculas, acentos e plural. Não se
  guarda nada — "Cebolas" e "cebola" têm a mesma chave e pronto.
* **LLM**: para o que exige ler o nome. O modelo propõe que um termo por
  decidir é o mesmo que um item já com produto; a proposta fica à espera de
  confirmação no painel. Só uma junção aceite passa a contar.

As junções vivem num CSV (`itens.csv`), como o mapeamento: podes abri-lo e
corrigi-lo à mão.
"""
from __future__ import annotations

import csv
import logging
import threading
import time
from pathlib import Path

from . import config
from .llm import LLMError
from .mapping import IGNORE, _STOPWORDS, item_key, normalize

_LOGGER = logging.getLogger(__name__)

FIELDS = ["termo", "item", "estado", "origem", "razao", "atualizado"]

# Estados de uma linha do CSV.
ACCEPTED = "aceite"      # o termo passa a ser o item
PROPOSED = "proposto"    # à espera de resposta no painel
REJECTED = "rejeitado"   # disseste que não; não se volta a propor este item


class ItemStore:
    """Junções termo -> item, num CSV editável."""

    def __init__(self, path: Path | None = None):
        self.path = path or config.ITEMS_FILE
        self.rows: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.load()

    def load(self) -> None:
        self.rows = {}
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                term = (row.get("termo") or "").strip()
                if term and (row.get("item") or "").strip():
                    self.rows[item_key(term)] = {k: row.get(k, "") for k in FIELDS}

    def save(self) -> None:
        with self._lock, self.path.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            for key in sorted(self.rows):
                w.writerow(self.rows[key])

    def row(self, term: str) -> dict | None:
        return self.rows.get(item_key(term))

    def resolve(self, term: str) -> str:
        """O item do termo — ele próprio, se não houver junção aceite."""
        row = self.row(term)
        if row and row["estado"] == ACCEPTED and row["item"] != IGNORE:
            return row["item"]
        return term

    def proposal(self, term: str) -> dict | None:
        row = self.row(term)
        return row if row and row["estado"] == PROPOSED else None

    def propose(self, term: str, item: str, reason: str,
                origin: str = "llm") -> dict | None:
        """Guarda uma proposta, a não ser que já a tenhas recusado."""
        row = self.row(term)
        if row and (row["estado"] == ACCEPTED or (
                row["estado"] == REJECTED and item_key(row["item"]) == item_key(item))):
            return None
        new = {"termo": term, "item": item, "estado": PROPOSED,
               "origem": origin, "razao": reason,
               "atualizado": time.strftime("%Y-%m-%d")}
        self.rows[item_key(term)] = new
        self.save()
        return new

    def set_state(self, term: str, state: str) -> dict | None:
        row = self.row(term)
        if not row:
            return None
        row["estado"] = state
        row["atualizado"] = time.strftime("%Y-%m-%d")
        self.save()
        return row

    def join(self, term: str, item: str) -> dict:
        """Junção feita à mão, sem passar por proposta."""
        self.rows[item_key(term)] = {
            "termo": term, "item": item, "estado": ACCEPTED, "origem": "manual",
            "razao": "", "atualizado": time.strftime("%Y-%m-%d")}
        self.save()
        return self.rows[item_key(term)]

    def forget(self, term: str) -> bool:
        if self.rows.pop(item_key(term), None) is None:
            return False
        self.save()
        return True


# --------------------------------------------------------------------- LLM

SYSTEM = """Arrumas a lista de compras de uma casa portuguesa. Cada termo foi escrito à pressa ou veio de uma receita da Bimby. Para cada termo fazes duas coisas.

1. NOME: o nome do item de compra que o termo pede — a coisa que se tira da prateleira. Curto, minúsculas, português de Portugal, como se escreve numa lista. Tira a quantidade, a embalagem e a preparação na cozinha; mantém o que distingue o produto na prateleira. Não inventes nem traduzas para outra coisa: se não sabes o que é, repete o termo limpo.
   "raspa de limão" → "limão"; "sumo de lima" → "lima"; "gemas de ovo" → "ovos"; "dentes de alho" → "alho"; "fatias de presunto" → "presunto"; "pimenta moída no momento" → "pimenta"; "espinafres descongelados" → "espinafres congelados"; "bacalhau demolhado e desfiado" → "bacalhau"; "natas c/ 30% de gordura" → "natas"; "Vinho branco garrafa" → "vinho branco"; "Cebolas" → "cebola"; "Salsa em po" → "salsa em pó"; "Desodorizante macho" → "desodorizante homem"; "Leites de amêndoa individual" → "leite de amêndoa".

2. DECISÃO, comparando com os itens existentes que te mostro:
   - "mesmo": o termo pede exatamente um desses itens. Diferenças só de plural, escrita, quantidade, embalagem ou preparação.
   - "novo": nenhum serve.
   - "ignorar": não se compra — água da torneira pedida por uma receita, sobras, coisas caseiras.
   É "novo", e não "mesmo", quando há um qualificador que muda o produto na prateleira: variedade ou cor (cebola roxa ≠ cebola), tipo (em pó ≠ fresco, congelado ≠ fresco, em lata ≠ fresco, meio-gordo ≠ magro), sabor, marca pedida, para quem (homem ≠ mulher), uso (vinagre de cozinha ≠ vinagre de limpeza, sal de cozinha ≠ sal da máquina da loiça), ou são produtos diferentes que partilham uma palavra (cola baton ≠ cola esferovite; café em grão ≠ café hospital; caldo de carne ≠ caldo de galinha).
   Um termo genérico NÃO é o mesmo que um item mais específico (óleo ≠ óleo de amendoim), a não ser que o específico seja o que toda a gente compra ao ler o genérico (farinha → farinha de trigo).
   Na dúvida, "novo"."""

SCHEMA = {
    "type": "object",
    "properties": {
        "nome": {"type": "string"},
        "razao": {"type": "string", "maxLength": 240},
        "decisao": {"type": "string", "enum": ["mesmo", "novo", "ignorar"]},
        "item": {"type": ["integer", "null"]},
    },
    "required": ["nome", "razao", "decisao", "item"],
}

# Sobe quando o prompt ou o schema mudam: as respostas antigas deixam de valer.
PROMPT_VERSION = 3


class Normalizer:
    """Propõe, para termos por decidir, o item com produto que eles pedem."""

    def __init__(self, items: ItemStore, mapping, llm=None):
        self.items = items
        self.mapping = mapping
        self.llm = llm
        self._busy = threading.Lock()

    def known(self) -> list[dict]:
        """Os itens que já têm produto — os únicos a que vale a pena juntar."""
        out = []
        for key, entries in self.mapping.rows.items():
            products = [e for e in entries if e["pid"] != IGNORE]
            if not products:
                continue
            out.append({
                "key": key,
                "nome": products[0]["termo"],
                "produtos": [e["nome_continente"] for e in products if e["nome_continente"]],
            })
        return out

    def candidates(self, term: str, known: list[dict], limit: int = 8) -> list[dict]:
        """Os itens com palavras em comum com o termo.

        Não precisa de ser fino: quem decide é o modelo. Só não pode deixar de
        fora o item certo, e não pode mandar cem.
        """
        want = _words(term)
        if not want:
            return []
        scored = []
        for item in known:
            have = _words(item["nome"]).union(*(_words(p) for p in item["produtos"][:2]))
            common = len(want & have) + 0.5 * sum(
                1 for a in want for b in have
                if a != b and min(len(a), len(b)) >= 4
                and (a.startswith(b) or b.startswith(a)))
            if common:
                scored.append((common / len(want), item["nome"], item))
        scored.sort(key=lambda s: (-s[0], s[1]))
        return [s[2] for s in scored[:limit]]

    def propose(self, groups: list[dict]) -> dict:
        """Corre o modelo sobre os itens da lista ainda por decidir.

        `groups` são as linhas da lista (ver `sync._group_by_name`). Devolve
        quantas propostas novas houve. Se já estiver a correr noutro pedido,
        não repete o trabalho.
        """
        if self.llm is None:
            return {"propostas": 0, "motivo": "sem Ollama configurado"}
        if not self._busy.acquire(blocking=False):
            return {"propostas": 0, "ocupado": True}
        try:
            if not self.llm.available():
                return {"propostas": 0, "motivo": "o Ollama não responde"}
            known = self.known()
            made, asked = 0, 0
            for group in groups:
                term = group["name"]
                if self.mapping.get(term) or self.items.row(term):
                    continue
                cands = self.candidates(term, known)
                if not cands and "receita" not in group.get("sources", {}):
                    continue   # nada a que juntar, e escrito à mão não se ignora
                try:
                    answer = self.llm.ask("item", PROMPT_VERSION, SYSTEM,
                                          _prompt(group, cands), SCHEMA)
                except LLMError as exc:
                    _LOGGER.warning("normalização parou em %r: %s", term, exc)
                    break
                asked += 1
                if self._apply(group, cands, answer):
                    made += 1
            return {"propostas": made, "perguntas": asked}
        finally:
            self._busy.release()

    def _apply(self, group: dict, cands: list[dict], answer: dict) -> bool:
        term = group["name"]
        decision = answer.get("decisao")
        reason = (answer.get("razao") or "").strip()
        # Escrito à mão é para comprar: "ignorar" só vale para receitas.
        if decision == "ignorar" and "receita" in group.get("sources", {}):
            return self.items.propose(term, IGNORE, reason) is not None
        n = answer.get("item")
        if decision == "mesmo" and isinstance(n, int) and 1 <= n <= len(cands):
            return self.items.propose(term, cands[n - 1]["nome"], reason) is not None
        return False


def _words(text: str) -> set[str]:
    return {w for w in item_key(text).split() if w not in _STOPWORDS}


def _prompt(group: dict, cands: list[dict]) -> str:
    ctx = []
    sources = group.get("sources", {})
    if sources.get("receita"):
        recipes = group.get("recipes") or []
        ctx.append("vem de receitas" + (": " + "; ".join(recipes[:3]) if recipes else ""))
        if group.get("amounts"):
            ctx.append("quantidades: " + ", ".join(group["amounts"][:3]))
    if sources.get("extra"):
        ctx.append("escrito à mão na lista")
    lines = [f'Termo: "{group["name"]}" ({"; ".join(ctx)})', ""]
    if cands:
        lines.append("Itens existentes parecidos:")
        for n, c in enumerate(cands, 1):
            prod = f"; compra-se: {', '.join(c['produtos'][:2])}" if c["produtos"] else ""
            lines.append(f"{n}. {c['nome']}{prod}")
    else:
        lines.append("Não há itens existentes parecidos.")
    lines += ["", 'Responde "mesmo" com o número do item, "novo" com o nome '
                  'do item novo, ou "ignorar".']
    return "\n".join(lines)
