"""Leitura da lista de compras do Cookidoo.

Assenta na `cookidoo-api` (a mesma biblioteca que a integração do Cookidoo no
Home Assistant usa), que trata do OAuth2 do Vorwerk. Aqui só se envolve o
`asyncio` numa interface síncrona.

O login OAuth é caro — descoberta, formulário atrás da Cloudflare, troca de
código: dez segundos ou mais. Por isso há um único cliente vivo, num event loop
próprio numa thread à parte, que faz login uma vez e guarda o token. Com uma
biblioteca que o saiba exportar, o token vai também para o disco e sobrevive a
um reinício do Home Assistant.
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import aiohttp
from cookidoo_api import (
    Cookidoo,
    CookidooAuthException,
    CookidooConfig,
    CookidooLocalizationConfig,
)

from . import config

PT = CookidooLocalizationConfig(
    country_code="pt", language="pt-PT", url="https://cookidoo.pt/foundation/pt-PT"
)


class CookidooError(RuntimeError):
    """Falha a falar com o Cookidoo."""


def _key(name: str) -> str:
    """Nome comparável entre ingredientes de receita e itens da lista."""
    import unicodedata

    text = unicodedata.normalize("NFKD", (name or "").strip().lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def _require(email: str | None, password: str | None) -> tuple[str, str]:
    """As credenciais vêm da configuração da integração, e mais nada."""
    if not email or not password:
        raise CookidooError(
            "faltam as credenciais do Cookidoo — mete-as na configuração da "
            "integração (Definições → Dispositivos e Serviços → Continente)"
        )
    return email, password


class CookidooClient:
    """Interface síncrona sobre a `cookidoo-api`."""

    def __init__(self, email: str | None = None, password: str | None = None,
                 token_file: Path | None = None, persist: bool = True):
        email, password = _require(email, password)
        self.email = email
        self.password = password
        self.token_file = token_file or config.COOKIDOO_TOKEN
        self.persist = persist
        # Criados à primeira chamada, dentro do loop da thread.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._session: aiohttp.ClientSession | None = None
        self._client: Cookidoo | None = None
        self._logged_in = False
        self._login_lock: asyncio.Lock | None = None

    # ------------------------------------------------------------------ dados

    def shopping_list(self) -> dict:
        """A lista de compras inteira: ingredientes, extras e receitas."""
        return self._run(self._shopping_list())

    def clear(self) -> None:
        """Esvazia a lista de compras no Cookidoo."""
        self._run(self._call(lambda c: c.clear_shopping_list()))

    def mark_owned(self, ingredient_ids: list[str],
                   additional_ids: list[str]) -> None:
        """Passa itens para "Itens que tem" no Cookidoo.

        O campo chama-se `isOwned`, o que sugere autoria — não é. Verificado
        contra a interface: a lista tem duas secções, e os itens com
        `isOwned: true` são exatamente os que estão em **"Itens que tem"**,
        com o visto verde. Os de cima, por comprar, têm `isOwned: false`.
        """
        self._run(self._mark_owned(ingredient_ids, additional_ids))

    def remove_additional_items(self, ids: list[str]) -> None:
        """Apaga itens adicionais da lista (os de receita não se apagam assim)."""
        if ids:
            self._run(self._call(lambda c: c.remove_additional_items(ids)))

    def close(self) -> None:
        """Fecha a sessão e pára a thread. Só para clientes de usar e deitar fora."""
        if self._loop is None:
            return
        if self._session is not None:
            asyncio.run_coroutine_threadsafe(self._session.close(), self._loop).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop = None

    def add_additional_items(self, names: list[str]) -> list[dict]:
        """Acrescenta itens livres à lista do Cookidoo.

        São os mesmos itens que a app chama "adicionais" — não pertencem a
        nenhuma receita e, por isso, são a forma certa de acrescentar leite,
        detergente ou qualquer outra coisa a partir do painel.
        """
        clean = [name.strip() for name in names if name and name.strip()]
        if not clean:
            return []
        return self._run(self._add_additional_items(clean))

    # -------------------------------------------------------------- interno

    async def _shopping_list(self) -> dict:
        async def work(c: Cookidoo) -> dict:
            ingredients = await c.get_ingredient_items()
            additional = await c.get_additional_items()
            recipes = await c.get_shopping_list_recipes()

            # De que receitas vem cada ingrediente. Os ids não são os mesmos
            # dos dois lados — o cruzamento tem de ser pelo nome.
            by_name: dict[str, list[str]] = {}
            for r in recipes:
                for ing in r.ingredients:
                    by_name.setdefault(_key(ing.name), []).append(r.name)

            return {
                "ingredients": [
                    {
                        "id": i.id,
                        "name": i.name,
                        "amount": getattr(i, "description", "") or "",
                        "owned": i.is_owned,
                        "source": "receita",
                        "recipes": by_name.get(_key(i.name), []),
                    }
                    for i in ingredients
                ],
                "additional": [
                    {
                        "id": a.id,
                        "name": a.name,
                        "amount": "",
                        "owned": a.is_owned,
                        "source": "extra",
                        "recipes": [],
                    }
                    for a in additional
                ],
                "recipes": [{"id": r.id, "name": r.name, "url": r.url}
                            for r in recipes],
            }

        return await self._call(work)

    async def _mark_owned(self, ingredient_ids: list[str],
                          additional_ids: list[str]) -> None:
        async def work(c: Cookidoo) -> None:
            if ingredient_ids:
                items = [i for i in await c.get_ingredient_items()
                         if i.id in ingredient_ids]
                for i in items:
                    i.is_owned = True
                await c.edit_ingredient_items_ownership(items)
            if additional_ids:
                items = [a for a in await c.get_additional_items()
                         if a.id in additional_ids]
                for a in items:
                    a.is_owned = True
                await c.edit_additional_items_ownership(items)

        await self._call(work)

    async def _add_additional_items(self, names: list[str]) -> list[dict]:
        async def work(c: Cookidoo) -> list[dict]:
            items = await c.add_additional_items(names)
            return [{"id": i.id, "name": i.name,
                     "owned": i.is_owned, "source": "extra"}
                    for i in items]

        return await self._call(work)

    async def _call(self, work):
        """Corre `work` com o cliente autenticado, fazendo login só se preciso.

        Um token expirado renova-se sozinho dentro da biblioteca; se mesmo
        assim o Cookidoo responder 401, faz-se login de novo e tenta-se outra vez.
        """
        client = await self._ready()
        try:
            return await work(client)
        except CookidooAuthException:
            self._logged_in = False
            client = await self._ready()
            return await work(client)

    async def _ready(self) -> Cookidoo:
        if self._client is None:
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(unsafe=True))
            self._client = Cookidoo(
                self._session,
                cfg=CookidooConfig(localization=PT, email=self.email,
                                   password=self.password),
            )
            self._login_lock = asyncio.Lock()
            self._logged_in = self._load_token(self._client)
            # A biblioteca renova o token sozinha; o do disco acompanha.
            if hasattr(type(self._client), "on_auth_data_update"):
                client = self._client
                client.on_auth_data_update = lambda _data: self._save_token(client)
        if not self._logged_in:
            async with self._login_lock:
                if not self._logged_in:
                    try:
                        await self._client.login()
                    except CookidooAuthException as exc:
                        raise CookidooError(
                            f"o Cookidoo recusou as credenciais: {exc}") from exc
                    except Exception as exc:
                        raise CookidooError(f"login no Cookidoo falhou: {exc}") from exc
                    self._logged_in = True
                    self._save_token(self._client)
        return self._client

    def _load_token(self, client: Cookidoo) -> bool:
        """Retoma o login guardado. Bibliotecas antigas não sabem: faz-se login."""
        if (not self.persist or not hasattr(client, "load_token")
                or not self.token_file.exists()):
            return False
        try:
            client.load_token(self.token_file)
        except Exception:  # noqa: BLE001 - ficheiro estragado: faz-se login
            return False
        return True

    def _save_token(self, client: Cookidoo) -> None:
        if not self.persist or not hasattr(client, "save_token"):
            return
        try:
            client.save_token(self.token_file)
        except Exception:  # noqa: BLE001 - sem disco, fica só em memória
            pass

    def _run(self, coro):
        """Corre no loop do cliente e espera pela resposta."""
        loop = self._ensure_loop()
        try:
            return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=120)
        except CookidooError:
            raise
        except Exception as exc:
            raise CookidooError(str(exc) or type(exc).__name__) from exc

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._start_lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                self._thread = threading.Thread(
                    target=loop.run_forever, name="cookidoo", daemon=True)
                self._thread.start()
                self._loop = loop
            return self._loop
