"""Cliente fino para um Ollama local.

O modelo nunca decide sozinho: propõe, e as propostas ficam à espera de
confirmação ou são aplicadas só quando a resposta é inequívoca. Contas, datas e
intervalos fazem-se em Python — ao modelo pede-se só o que exige ler nomes.

Tudo o que se pede ao Ollama pede resposta em JSON com schema (`format`), a
temperatura 0, e fica em cache: a mesma pergunta ao mesmo modelo, com a mesma
versão do prompt, não se repete.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import requests

from . import config


class LLMError(RuntimeError):
    """O Ollama não respondeu, ou respondeu algo que não se aproveita."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_cache (
    chave      TEXT PRIMARY KEY,
    modelo     TEXT NOT NULL,
    tarefa     TEXT NOT NULL,
    resposta   TEXT NOT NULL,
    criada_em  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS embeddings (
    modelo  TEXT NOT NULL,
    texto   TEXT NOT NULL,
    vetor   TEXT NOT NULL,   -- JSON; são poucos e pequenos
    PRIMARY KEY (modelo, texto)
);
"""


class OllamaClient:
    """Chat com saída estruturada e embeddings, com cache em SQLite."""

    def __init__(self, url: str, model: str, embed_model: str | None = None,
                 timeout: int = 120, cache_path: Path | None = None):
        self.url = url.rstrip("/")
        self.model = model
        self.embed_model = embed_model or None
        self.timeout = timeout
        self.cache_path = cache_path or config.LLM_CACHE_FILE
        self._up: tuple[float, bool] | None = None
        with closing(self._db()) as db:
            db.executescript(SCHEMA)
            db.commit()

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.cache_path)

    # ------------------------------------------------------------- estado

    def models(self) -> list[str]:
        """Os modelos instalados no Ollama."""
        try:
            r = requests.get(f"{self.url}/api/tags", timeout=10)
            r.raise_for_status()
        except requests.RequestException as exc:
            raise LLMError(f"não cheguei ao Ollama em {self.url}: {exc}") from exc
        return [m["name"] for m in r.json().get("models", [])]

    def check(self) -> None:
        """Confirma que o Ollama responde e tem os modelos pedidos."""
        installed = self.models()
        for wanted in filter(None, (self.model, self.embed_model)):
            if not _has_model(installed, wanted):
                raise LLMError(
                    f"o modelo {wanted!r} não está instalado no Ollama "
                    f"(há: {', '.join(installed) or 'nenhum'})")

    def available(self) -> bool:
        """Barato: a resposta fica guardada um minuto."""
        now = time.monotonic()
        if self._up and now - self._up[0] < 60:
            return self._up[1]
        try:
            requests.get(f"{self.url}/api/version", timeout=3).raise_for_status()
            up = True
        except requests.RequestException:
            up = False
        self._up = (now, up)
        return up

    # -------------------------------------------------------------- chat

    def ask(self, task: str, version: int, system: str, prompt: str,
            schema: dict, max_tokens: int = 600) -> dict:
        """Uma pergunta com resposta em JSON conforme `schema`.

        `task` e `version` entram na chave da cache: mudar o prompt de uma
        tarefa obriga a subir a versão, e as respostas antigas deixam de
        servir sem ser preciso apagá-las.

        `max_tokens` só limita a resposta. O contexto fica sempre nos 8k:
        mudá-lo de um pedido para outro obriga o Ollama a recarregar o modelo.
        """
        key = _hash(self.model, task, version, system, prompt, schema)
        with closing(self._db()) as db:
            row = db.execute("SELECT resposta FROM llm_cache WHERE chave = ?",
                             (key,)).fetchone()
        if row:
            return json.loads(row[0])

        # Com temperatura 0 e o formato imposto, alguns modelos entram em ciclo
        # ("1098765432109876…") e nunca fecham o JSON. `num_predict` faz a
        # tentativa falhar depressa, e a segunda sai do ciclo com um pouco de
        # temperatura.
        for attempt in range(2):
            try:
                r = requests.post(f"{self.url}/api/chat", timeout=self.timeout, json={
                    "model": self.model,
                    "messages": [{"role": "system", "content": system},
                                 {"role": "user", "content": prompt}],
                    "format": schema,
                    "stream": False,
                    # Classificar nomes não pede raciocínio longo; sem isto um
                    # modelo com "thinking" demora dez vezes mais.
                    "think": False,
                    # Os prompts daqui são curtos. Sem limite, o Ollama reserva
                    # o contexto máximo do modelo (262k no Qwen 3.6) e o modelo
                    # já não cabe todo na VRAM de uma 3090.
                    "options": {"temperature": 0.3 if attempt else 0,
                                "num_ctx": 8192, "num_predict": max_tokens,
                                "seed": attempt},
                })
                r.raise_for_status()
                content = r.json()["message"]["content"]
                answer = json.loads(content)
                break
            except requests.RequestException as exc:
                raise LLMError(f"Ollama: {exc}") from exc
            except (KeyError, ValueError) as exc:
                if attempt:
                    raw = locals().get("content", "")[:300]
                    raise LLMError(f"resposta do Ollama que não é JSON: {exc}"
                                   f" — {raw!r}") from exc

        with closing(self._db()) as db:
            db.execute(
                "INSERT OR REPLACE INTO llm_cache VALUES (?,?,?,?,?)",
                (key, self.model, task, json.dumps(answer, ensure_ascii=False),
                 time.strftime("%Y-%m-%dT%H:%M:%S")))
            db.commit()
        return answer

    # --------------------------------------------------------- embeddings

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Um vetor por texto, com os já calculados tirados da cache."""
        if not self.embed_model:
            raise LLMError("não há modelo de embeddings configurado")
        texts = list(texts)
        found: dict[str, list[float]] = {}
        with closing(self._db()) as db:
            for i in range(0, len(texts), 500):
                chunk = texts[i:i + 500]
                marks = ",".join("?" for _ in chunk)
                for texto, vetor in db.execute(
                        f"SELECT texto, vetor FROM embeddings WHERE modelo = ?"
                        f" AND texto IN ({marks})", [self.embed_model, *chunk]):
                    found[texto] = json.loads(vetor)

        missing = list(dict.fromkeys(t for t in texts if t not in found))
        for i in range(0, len(missing), 64):
            batch = missing[i:i + 64]
            try:
                r = requests.post(f"{self.url}/api/embed", timeout=self.timeout,
                                  json={"model": self.embed_model, "input": batch})
                r.raise_for_status()
                vectors = r.json()["embeddings"]
            except (requests.RequestException, KeyError, ValueError) as exc:
                raise LLMError(f"embeddings: {exc}") from exc
            with closing(self._db()) as db:
                db.executemany(
                    "INSERT OR REPLACE INTO embeddings VALUES (?,?,?)",
                    [(self.embed_model, t, json.dumps(v))
                     for t, v in zip(batch, vectors)])
                db.commit()
            found.update(zip(batch, vectors))
        return [found[t] for t in texts]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def _has_model(installed: list[str], wanted: str) -> bool:
    """`qwen3` corresponde a `qwen3:latest`; uma tag explícita tem de bater."""
    if wanted in installed:
        return True
    return ":" not in wanted and f"{wanted}:latest" in installed


def _hash(*parts) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
