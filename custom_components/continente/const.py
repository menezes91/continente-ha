"""Constantes da integração."""

DOMAIN = "continente"

CONF_CONTINENTE_EMAIL = "continente_email"
CONF_CONTINENTE_PASSWORD = "continente_password"
CONF_COOKIDOO_EMAIL = "cookidoo_email"
CONF_COOKIDOO_PASSWORD = "cookidoo_password"

# O carrinho e a lista mudam devagar, e cada leitura é uma ida ao site.
DEFAULT_SCAN_MINUTES = 30
CONF_SCAN_MINUTES = "scan_minutes"

# O Ollama é opcional: sem ele, a normalização e as sugestões ficam pelo que
# se consegue sem ler nomes (regras fixas e contagens).
CONF_OLLAMA_URL = "ollama_url"
CONF_OLLAMA_MODEL = "ollama_model"
CONF_OLLAMA_EMBED_MODEL = "ollama_embed_model"
# Testado numa RTX 3090: o MoE de 35B cabe inteiro com 8k de contexto e
# responde em ~1 s por termo, e errou menos do que o 27B denso.
DEFAULT_OLLAMA_MODEL = "qwen3.6:latest"
# Ainda nada usa embeddings; fica vazio para não exigir um modelo instalado.
DEFAULT_OLLAMA_EMBED_MODEL = ""

# As encomendas mudam pouco: basta ir ver de tantas em tantas horas.
ORDERS_EVERY_HOURS = 6

# Onde o painel aparece na barra lateral.
PANEL_URL_PATH = "continente"
PANEL_TITLE = "Continente"
PANEL_ICON = "mdi:cart-outline"

# Prefixo das rotas HTTP que a integração serve.
API_BASE = "/api/continente"

SERVICE_SEND_LIST = "enviar_lista"
SERVICE_ADD_PRODUCT = "adicionar_produto"
SERVICE_REMOVE_PRODUCT = "remover_produto"
SERVICE_SNAPSHOT_PRICES = "registar_precos"
SERVICE_EMPTY_CART = "esvaziar_carrinho"
SERVICE_SYNC_ORDERS = "atualizar_encomendas"
