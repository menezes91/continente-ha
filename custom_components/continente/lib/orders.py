"""Histórico de encomendas feitas no continente.pt.

A área de conta mostra as encomendas numa lista e cada uma numa página de
detalhe, com todas as linhas no HTML — o "Ver todos os resultados" só as
desesconde. Cada linha traz o `pid`, a categoria do site, a quantidade, o que
pagaste e o desconto: é o registo do que a casa compra de facto, e a base para
tudo o que venha a seguir (produtos habituais, ritmo de compra, sugestões).

Guarda-se em SQLite. Uma encomenda faturada já não muda, por isso só se voltam
a ler as novas e as que ainda estão abertas.
"""
from __future__ import annotations

import re
import sqlite3
import statistics
import time
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from bs4 import BeautifulSoup

from . import config

ORDERS_URL = config.BASE + "/conta/encomendas/"

# Enquanto está aberta, a encomenda ainda se edita: as linhas podem mudar.
OPEN_STATUSES = {"aberta"}

_MONTHS_PT = {
    "jan": 1, "fev": 2, "mar": 3, "abr": 4, "mai": 5, "jun": 6,
    "jul": 7, "ago": 8, "set": 9, "out": 10, "nov": 11, "dez": 12,
}
_ORDER_ID = re.compile(r"orderID=([0-9a-f-]+)")
_QUANTITY = re.compile(r"([\d.,]+)\s*(\w+)?")

SCHEMA = """
CREATE TABLE IF NOT EXISTS encomendas (
    numero          TEXT PRIMARY KEY,   -- 432602955_001
    order_id        TEXT NOT NULL,      -- o uuid do link de detalhe
    estado          TEXT,
    dia             TEXT,               -- YYYY-MM-DD, NULL se o site não diz
    janela          TEXT,               -- 16:00 - 18:00
    total           REAL,
    custo_entrega   REAL,
    sacos           REAL,
    deposito        REAL,
    loja            TEXT,
    metodo_entrega  TEXT,
    pagamento       TEXT,
    lida_em         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS linhas_encomenda (
    numero      TEXT NOT NULL REFERENCES encomendas(numero) ON DELETE CASCADE,
    pid         TEXT NOT NULL,
    nome        TEXT,
    marca       TEXT,
    categoria   TEXT,
    quantidade  REAL,
    unidade     TEXT,               -- un, kg
    total       REAL,
    desconto    REAL,
    cartao      REAL,               -- acumulado em cartão
    url         TEXT,
    PRIMARY KEY (numero, pid)
);
CREATE INDEX IF NOT EXISTS idx_linhas_pid ON linhas_encomenda(pid);
"""


# ------------------------------------------------------------------ parsing

def parse_order_list(page_html: str) -> list[dict]:
    """A lista de encomendas: número, estado, dia e o link para o detalhe."""
    soup = BeautifulSoup(page_html, "html.parser")
    out = []
    for item in soup.select(".ct-order-history--order-preview-item"):
        number = _text(item.select_one(".shipping-list-number"))
        link = item.select_one("a[href*='orderID=']")
        m = _ORDER_ID.search(link["href"]) if link else None
        if not number or not m:
            continue
        status = item.select_one(".ct-order-history--order-preview-icon [title]")
        delivery = item.select_one(".ct-order-history--order-preview-delivery")
        spans = [s.get_text(" ", strip=True)
                 for s in delivery.find_all("span")] if delivery else []
        out.append({
            "numero": number,
            "order_id": m.group(1),
            "estado": status["title"].strip() if status else None,
            "dia": _date_pt(spans[0]) if spans else None,
            "janela": spans[1] if len(spans) > 1 else None,
            "url": link["href"].replace("&amp;", "&"),
        })
    return out


def parse_order_detail(page_html: str) -> dict:
    """O cabeçalho e as linhas de uma encomenda."""
    soup = BeautifulSoup(page_html, "html.parser")

    title = soup.select_one(".order-list-title")
    m = re.search(r"\d+_\d+", title.get_text(" ", strip=True)) if title else None
    summary = _summary(soup)

    lines = []
    for item in soup.select(".ct-order-history--product-item[data-pid]"):
        link = item.select_one(".ct-order-history--product-title")
        blocks = item.select(".ct-order-history--product-details-block")
        qty, unit = _quantity(_text(item.select_one(
            ".ct-order-history--product-quantity")))
        lines.append({
            "pid": item["data-pid"],
            "nome": _text(link),
            "marca": _text(item.select_one(".ct-order-history--product-brand")),
            "categoria": item.get("data-category"),
            "quantidade": qty,
            "unidade": unit,
            "total": _money(_text(item.select_one(
                ".ct-order-history--product-total-price"))),
            # As duas últimas colunas: desconto e acumulado em cartão. Um "-"
            # quer dizer que não houve.
            "desconto": _money(_text(blocks[2])) if len(blocks) > 2 else None,
            "cartao": _money(_text(blocks[3])) if len(blocks) > 3 else None,
            "url": link.get("href") if link else None,
        })

    return {
        "numero": m.group(0) if m else None,
        "estado": _text(soup.select_one(".ct-order-history--status-text")),
        "total": _money(summary.get("Total Encomendado")),
        "custo_entrega": _money(summary.get("Custo da Entrega")),
        "sacos": _money(_starting(summary, "Sacos")),
        "deposito": _money(_starting(summary, "Valor Depósito")),
        "loja": summary.get("Loja"),
        "metodo_entrega": summary.get("Método de Entrega"),
        "pagamento": summary.get("Pagamento"),
        "linhas": lines,
    }


def _summary(soup) -> dict[str, str]:
    """Os pares "cabeçalho → valor" do resumo da encomenda.

    O site repete alguns (a versão para telemóvel e a para desktop); fica o
    primeiro. O pagamento pode ter várias linhas e o mesmo meio repetido.
    """
    out: dict[str, str] = {}
    for section in soup.select(".ct-order-history--summary-section"):
        key = _text(section.select_one(".ct-order-history--summary-header"))
        values = [d.get_text(" ", strip=True)
                  for d in section.select(".ct-order-history--summary-data")]
        values = list(dict.fromkeys(v for v in values if v))
        if key and values and key not in out:
            out[key] = ", ".join(values)
    return out


def _starting(summary: dict, prefix: str) -> str | None:
    """"Sacos Reciclados (5)" muda de nome com a contagem."""
    return next((v for k, v in summary.items() if k.startswith(prefix)), None)


def _text(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


def _money(text: str | None) -> float | None:
    m = re.search(r"(\d+)[,.](\d{2})\s*€", text or "")
    return float(f"{m.group(1)}.{m.group(2)}") if m else None


def _quantity(text: str) -> tuple[float | None, str | None]:
    """`"6 un"` -> `(6.0, "un")`; `"1.2 kg"` -> `(1.2, "kg")`."""
    m = _QUANTITY.search(text or "")
    if not m:
        return None, None
    try:
        return float(m.group(1).replace(",", ".")), m.group(2)
    except ValueError:
        return None, m.group(2)


def _date_pt(text: str) -> str | None:
    """`"28 Set 26"` -> `"2026-09-28"`. As encomendas sem data trazem texto."""
    m = re.fullmatch(r"(\d{1,2})\s+(\w{3})\w*\s+(\d{2,4})", (text or "").strip())
    if not m:
        return None
    month = _MONTHS_PT.get(m.group(2).lower())
    if not month:
        return None
    year = int(m.group(3))
    year += 2000 if year < 100 else 0
    try:
        return date(year, month, int(m.group(1))).isoformat()
    except ValueError:
        return None


# ------------------------------------------------------------ armazenamento

class OrderStore:
    """As encomendas e as suas linhas, em SQLite."""

    def __init__(self, path: Path | None = None):
        self.path = path or config.ORDERS_FILE
        with closing(self._connect()) as db:
            db.executescript(SCHEMA)
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def known(self) -> dict[str, str | None]:
        """`numero -> estado` das encomendas já guardadas."""
        with closing(self._connect()) as db:
            return {r["numero"]: r["estado"] for r in
                    db.execute("SELECT numero, estado FROM encomendas")}

    def save(self, listed: dict, detail: dict) -> None:
        """Grava uma encomenda, substituindo as linhas que lá estavam."""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        number = listed["numero"]
        with closing(self._connect()) as db:
            db.execute(
                "INSERT INTO encomendas (numero, order_id, estado, dia, janela,"
                " total, custo_entrega, sacos, deposito, loja, metodo_entrega,"
                " pagamento, lida_em) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(numero) DO UPDATE SET"
                " order_id=excluded.order_id, estado=excluded.estado,"
                " dia=COALESCE(excluded.dia, encomendas.dia),"
                " janela=COALESCE(excluded.janela, encomendas.janela),"
                " total=excluded.total, custo_entrega=excluded.custo_entrega,"
                " sacos=excluded.sacos, deposito=excluded.deposito,"
                " loja=excluded.loja, metodo_entrega=excluded.metodo_entrega,"
                " pagamento=excluded.pagamento, lida_em=excluded.lida_em",
                (number, listed["order_id"],
                 detail.get("estado") or listed.get("estado"),
                 listed.get("dia"), listed.get("janela"),
                 detail.get("total"), detail.get("custo_entrega"),
                 detail.get("sacos"), detail.get("deposito"),
                 detail.get("loja"), detail.get("metodo_entrega"),
                 detail.get("pagamento"), now),
            )
            db.execute("DELETE FROM linhas_encomenda WHERE numero = ?", (number,))
            db.executemany(
                "INSERT OR REPLACE INTO linhas_encomenda (numero, pid, nome,"
                " marca, categoria, quantidade, unidade, total, desconto,"
                " cartao, url) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(number, l["pid"], l["nome"], l["marca"], l["categoria"],
                  l["quantidade"], l["unidade"], l["total"], l["desconto"],
                  l["cartao"], l["url"]) for l in detail["linhas"]],
            )
            db.commit()

    # ------------------------------------------------------------- leitura

    def orders(self) -> list[dict]:
        """Todas as encomendas, das mais recentes para as mais antigas."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT e.*, COUNT(l.pid) AS linhas FROM encomendas e"
                " LEFT JOIN linhas_encomenda l USING (numero)"
                " GROUP BY e.numero ORDER BY e.dia IS NULL, e.dia DESC,"
                " e.numero DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def order(self, number: str) -> dict | None:
        with closing(self._connect()) as db:
            head = db.execute("SELECT * FROM encomendas WHERE numero = ?",
                              (number,)).fetchone()
            if not head:
                return None
            # Quantas encomendas trazem este produto — "compras sempre" ou
            # "foi a primeira vez" diz-se logo na linha.
            lines = db.execute(
                "SELECT l.*, (SELECT COUNT(*) FROM linhas_encomenda o"
                " WHERE o.pid = l.pid) AS vezes FROM linhas_encomenda l"
                " WHERE l.numero = ? ORDER BY l.categoria, l.nome",
                (number,)).fetchall()
        return {**dict(head), "linhas": [dict(l) for l in lines]}

    def purchases(self, pid: str) -> list[dict]:
        """Cada vez que um produto foi comprado, por ordem de data."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT e.dia, e.numero, l.quantidade, l.unidade, l.total,"
                " l.desconto FROM linhas_encomenda l JOIN encomendas e"
                " USING (numero) WHERE l.pid = ? ORDER BY e.dia", (str(pid),)
            ).fetchall()
        return [dict(r) for r in rows]

    def products(self) -> list[dict]:
        """Todos os produtos alguma vez comprados, com o ritmo de compra.

        É o que substitui a lista estática de "produtos que já compras": a
        frequência aqui é real.
        """
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT l.pid, l.nome, l.marca, l.categoria, l.url, e.dia,"
                " l.quantidade, l.unidade, l.total"
                " FROM linhas_encomenda l JOIN encomendas e USING (numero)"
                " ORDER BY l.pid, e.dia"
            ).fetchall()
        by_pid: dict[str, list] = {}
        for r in rows:
            by_pid.setdefault(r["pid"], []).append(r)
        out = []
        for pid, buys in by_pid.items():
            last = buys[-1]
            out.append({
                "pid": pid,
                "nome": last["nome"],
                "marca": last["marca"],
                "categoria": last["categoria"],
                "url": last["url"],
                "vezes": len(buys),
                "ultima": max((b["dia"] for b in buys if b["dia"]), default=None),
                "intervalo_dias": _median_interval([b["dia"] for b in buys]),
                "ultimo_preco_unitario": _unit_price(last),
            })
        out.sort(key=lambda p: (-p["vezes"], p["nome"] or ""))
        return out

    def stats(self) -> dict:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) AS encomendas, MIN(dia) AS desde,"
                " MAX(dia) AS ate, ROUND(SUM(total), 2) AS gasto"
                " FROM encomendas").fetchone()
            products = db.execute(
                "SELECT COUNT(DISTINCT pid) FROM linhas_encomenda").fetchone()[0]
        return {**dict(row), "produtos": products, "ficheiro": str(self.path)}


def _median_interval(days: list[str | None]) -> float | None:
    """Mediana dos dias entre compras seguidas. Precisa de três compras."""
    parsed = sorted({datetime.strptime(d, "%Y-%m-%d").date()
                     for d in days if d})
    if len(parsed) < 3:
        return None
    return statistics.median(
        (b - a).days for a, b in zip(parsed, parsed[1:]))


def _unit_price(line) -> float | None:
    if line["total"] is None or not line["quantidade"]:
        return None
    return round(line["total"] / line["quantidade"], 2)


# ------------------------------------------------------------ sincronização

def sync_orders(client, store: OrderStore | None = None,
                full: bool = False) -> dict:
    """Traz as encomendas novas, e volta a ler as que ainda podem mudar.

    Uma encomenda relê-se se é nova, se está aberta, ou se o estado na lista
    mudou desde a última leitura. `full=True` relê todas.
    """
    store = store or OrderStore()
    listed = parse_order_list(client.account_page(ORDERS_URL))
    known = store.known()

    fetched, problems = [], []
    for order in listed:
        stored = known.get(order["numero"], ...)
        stale = (
            full
            or stored is ...
            or stored != order["estado"]
            or (order["estado"] or "").lower() in OPEN_STATUSES
        )
        if not stale:
            continue
        try:
            detail = parse_order_detail(client.account_page(order["url"]))
            store.save(order, detail)
            fetched.append(order["numero"])
        except Exception as exc:  # uma encomenda má não trava as outras
            problems.append(f"{order['numero']}: {exc}")

    result = {"listadas": len(listed), "lidas": fetched,
              "stats": store.stats()}
    if problems:
        result["problems"] = problems
    return result
