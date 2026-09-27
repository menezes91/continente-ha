"""Da frase à lista: "leite, 2 natas e o que falta para bacalhau à brás".

A caixa de adicionar aceita texto livre. O LLM separa-o em itens, com os nomes
que já usas na lista — para "leite" cair no leite que já tem produto, e não
num "leite de vaca" novo por decidir. Se a frase pede uma receita, vêm os
ingredientes dela, com os que se costumam ter em casa assinalados.

Nada vai para o Cookidoo sem confirmação: isto só prepara a pré-visualização.
Sem LLM, a frase é partida pelas vírgulas e pelos "e".
"""
from __future__ import annotations

import logging
import re

from .llm import LLMError

_LOGGER = logging.getLogger(__name__)

SYSTEM = """Ajudas uma casa portuguesa a encher a lista de compras do supermercado. Recebes um pedido em texto livre e devolves os itens a comprar.

- Cada item tem um nome curto, em minúsculas, como se escreve numa lista: "leite", "natas", "bacalhau". Sem quantidades, sem marcas, sem embalagem.
- Se um item pedido corresponde a um dos NOMES JÁ USADOS, usa esse nome exatamente.
- Se o pedido menciona um prato ou receita ("o que falta para bacalhau à brás", "ingredientes para uma lasanha"), põe o nome do prato em "receita" e lista os ingredientes da versão portuguesa habitual, para 4 pessoas, com origem "receita".
- Marca em_casa = true nos ingredientes de receita que quase toda a gente já tem na despensa: sal, pimenta, azeite, óleo, alho, açúcar, farinha, vinagre, louro, especiarias secas comuns. Nunca incluas água.
- O que a pessoa escreveu diretamente tem origem "pedido" e em_casa = false. TODOS os itens pedidos diretamente entram, mesmo quando também há uma receita.
- Não repitas itens. Não inventes coisas que não foram pedidas nem fazem parte da receita.

Exemplo. PEDIDO: "leite, natas e o que falta para bacalhau à brás"
→ receita "bacalhau à brás"; itens: leite (pedido), natas (pedido), bacalhau desfiado, batata palha, ovos, cebola, salsa, azeitonas pretas (receita), e alho, azeite, sal, pimenta (receita, em_casa)."""

SCHEMA = {
    "type": "object",
    "properties": {
        "receita": {"type": ["string", "null"], "maxLength": 80},
        "itens": {
            "type": "array",
            "maxItems": 30,
            "items": {
                "type": "object",
                "properties": {
                    "nome": {"type": "string", "maxLength": 50},
                    "origem": {"type": "string", "enum": ["pedido", "receita"]},
                    "em_casa": {"type": "boolean"},
                },
                "required": ["nome", "origem", "em_casa"],
            },
        },
    },
    "required": ["receita", "itens"],
}
PROMPT_VERSION = 2

_SPLIT = re.compile(r"\s*(?:,|;|\n|\s+e\s+)\s*", re.IGNORECASE)
_QTY = re.compile(r"^\s*\d+([.,]\d+)?\s*(x\s*)?", re.IGNORECASE)


def is_simple(text: str) -> bool:
    """Um nome só, sem nada para separar: vai direto, sem LLM."""
    text = text.strip()
    return bool(text) and not _SPLIT.search(text) and len(text.split()) <= 3


def parse(text: str, llm=None, known: list[str] | None = None) -> dict:
    """`{"receita": ..., "itens": [{"nome", "origem", "em_casa"}], "llm": bool}`."""
    text = text.strip()
    if llm is not None and llm.available():
        try:
            return {**_ask(text, llm, known or []), "llm": True}
        except LLMError as exc:
            _LOGGER.warning("não consegui ler o pedido com o LLM: %s", exc)
    return {"receita": None, "itens": _split(text), "llm": False}


def _ask(text: str, llm, known: list[str]) -> dict:
    names = ", ".join(sorted(set(known))[:200]) or "(nenhum ainda)"
    prompt = f"NOMES JÁ USADOS: {names}\n\nPEDIDO: {text}"
    answer = llm.ask("pedido", PROMPT_VERSION, SYSTEM, prompt, SCHEMA,
                     max_tokens=900)
    seen, items = set(), []
    for it in answer.get("itens", []):
        name = (it.get("nome") or "").strip().lower()
        if not name or name in seen or name == "água":
            continue
        seen.add(name)
        items.append({"nome": name,
                      "origem": it.get("origem") or "pedido",
                      # Só um ingrediente de receita pode vir desmarcado: o
                      # que escreveste é para comprar.
                      "em_casa": bool(it.get("em_casa")) and it.get("origem") == "receita"})
    return {"receita": answer.get("receita") or None, "itens": items}


def _split(text: str) -> list[dict]:
    seen, out = set(), []
    for part in _SPLIT.split(text):
        name = _QTY.sub("", part).strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append({"nome": name, "origem": "pedido", "em_casa": False})
    return out
