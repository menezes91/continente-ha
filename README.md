# Continente — integração para Home Assistant

Leva a lista de compras do Cookidoo para o carrinho do continente.pt, segue os
preços dos produtos que compras, e põe tudo dentro do Home Assistant.

> Projeto pessoal, **sem qualquer ligação ao Continente / MC Sonae nem à
> Vorwerk**. Usa endpoints internos dos sites, que podem mudar sem aviso, e
> serve para gerir a tua própria conta.

> **Ainda não foi testada num Home Assistant a sério.** Foi escrita a partir da
> versão autónoma — essa sim, verificada a funcionar contra o site — mas a
> máquina onde foi feita não corre Home Assistant. Conta com uns ajustes na
> primeira instalação, e vê os *logs*.

## O que traz

**Painel próprio na barra lateral** — a app de mapeamento, os gráficos de
preços e o histórico de encomendas, servidos pela própria integração.

**Histórico de encomendas** — lido da tua conta no continente.pt de seis em
seis horas: o que compraste, quanto pagaste, o desconto, e quantas vezes cada
produto já veio. As encomendas faturadas não voltam a ser lidas; as abertas
sim, porque ainda se podem editar.

**Sensores**

| | |
|---|---|
| `sensor.continente_total_do_carrinho` | valor do carrinho, com os produtos nos atributos |
| `sensor.continente_artigos_no_carrinho` | quantos artigos lá estão |
| `sensor.continente_por_comprar` | itens da lista prontos a ir |
| `sensor.continente_por_decidir` | itens à espera de produto |
| `sensor.continente_preco_<produto>` | um por produto seguido |

Os sensores de preço são a razão principal para isto viver no Home Assistant:
o histórico passa a ser do *recorder*, com gráficos nativos e automações a
sério.

**Botões** — enviar a lista, registar os preços de hoje, esvaziar o carrinho.

**Serviços** — `continente.enviar_lista`, `continente.adicionar_produto`,
`continente.remover_produto`, `continente.registar_precos`,
`continente.esvaziar_carrinho`, `continente.atualizar_encomendas`.

## Instalação

### Por HACS

**HACS → Integrações → ⋮ → Repositórios personalizados**, cola
`https://github.com/menezes91/continente-ha`, categoria **Integration**.
Instala, reinicia o Home Assistant.

### À mão

Copia `custom_components/continente/` para o teu `config/custom_components/` e
reinicia.

### Configurar

**Definições → Dispositivos e Serviços → Adicionar → Continente**, e mete as
credenciais no formulário. **É só aí** — não há ficheiros de configuração nem
variáveis de ambiente; ficam guardadas pelo Home Assistant com o resto.

As do Cookidoo são opcionais: sem elas ficas com o carrinho e os preços, mas
não com a lista de compras.

As credenciais são validadas contra os sites antes de a configuração ser
guardada — se forem recusadas, a configuração não avança.

### Ollama (opcional)

**Continente → Configurar** tem o endereço de um Ollama na tua rede (por
exemplo `http://192.168.1.50:11434`), o modelo de chat e o de embeddings. Serve
para juntar nomes da lista que são a mesma coisa e para as sugestões; sem ele
tudo funciona, com menos inteligência. Ao guardar, o Home Assistant confirma
que o Ollama responde e que os modelos estão instalados.

**Juntar termos.** "Cebolas", "cebola" e "Cebola" são sempre a mesma decisão,
sem LLM. O que exige ler o nome — "gemas de ovo" é ovos, "Leite vaca" é leite,
"água" de uma receita não se compra — o modelo propõe no painel, ao lado do
item, e só conta quando carregas em **É isso**. Recusar fica registado e a
mesma junção não volta a ser proposta. O modelo só junta a itens que já têm
produto escolhido: é aí que uma junção te poupa trabalho.

**Adicionar a conversar.** A caixa de adicionar é uma conversa curta:
"2 leites, natas e o que falta para bacalhau com natas para 6", e depois
"tira o vinho", "natas sem lactose, não as outras", "mais 2 leites". Cada
resposta traz um cartão com o que se vai fazer — pôr, tirar, mudar a
quantidade —, e nada muda no Cookidoo até carregares em **Confirmar**.

Cada item do cartão vem com o produto (o que já escolheste, ou o mais parecido
com o que compras) e uma quantidade, e diz de onde ela vem: o que disseste; a
receita a dividir pela embalagem (500 ml de natas em pacotes de 200 ml são 3 —
o tamanho tira-se do preço e do preço por litro); a quantidade que acertaste
para o item; o que costumas levar nas encomendas. O que costuma haver em casa
(sal, azeite, alho) vem desligado. Sem Ollama, a frase parte-se pelas vírgulas
e "2 leites" ainda dá 2.

**Sugestões.** Por cima da lista, o que costumas comprar e ainda não vai:
"leite meio-gordo — costuma vir a cada 2 encomendas; não vem há 2". O ritmo
conta-se em encomendas, não em dias, para as semanas sem encomendas não
fazerem tudo parecer atrasado; e conta-se por item, não por produto — o LLM
junta o leite Continente e o Milhafre em "leite meio-gordo". Um item que
compraste duas vezes há meses e nunca mais não aparece. **Adicionar** põe-no
na lista do Cookidoo já com o produto, e vai direto para o carrinho no próximo
envio. Sem Ollama as sugestões funcionam, mas cada produto conta sozinho.

**Ajuda a escolher.** Ao abrir um item, o LLM vê as hipóteses (ou o que
pesquisaste) e:

- diz primeiro o que o item pede — "natas" de um bacalhau com natas são natas
  para culinária, as de uma mousse são para bater;
- propõe até três produtos, com a razão, e deixa-os já marcados num item por
  decidir — só gravas se carregares em **Guardar seleção**;
- arruma a lista por tipo ("grego natural", "com sabor"…) e recolhe o que não é
  o item (sopa de cebola na pesquisa de cebola) num "N sem relação" que se abre
  com um clique.

Pesa o que já compras, e um perfil tirado das encomendas (marca própria ou de
fabricante, marcas preferidas por categoria) — as contas são em Python, o
modelo só as resume. Passa o rato na caixa da sugestão para o ver.

**Substituto.** Se nenhum dos produtos aceites entra no carrinho (esgotado), o
envio pesquisa o item e o LLM escolhe o equivalente mais parecido: mesmo tipo e
variedade, a marca pode mudar. O relatório do envio diz qual e porquê, e o
mapeamento não muda.

Testado com `qwen3.6` (35B MoE) numa RTX 3090: ~1 s por termo. Uma lista nova
de 150 termos leva um par de minutos da primeira vez; depois as respostas vêm
da cache.

No computador do Ollama, `OLLAMA_HOST=0.0.0.0` para aceitar ligações da rede.

## Exportar

**Definições → Dispositivos e Serviços → Continente → ⋮ → Transferir
diagnósticos** dá um JSON com os merges, as junções de nomes e as encomendas
(sem credenciais nem sessões). É o que o `compras-mcp importar-ha` lê.

## Onde ficam os dados

Em `config/continente/`:

```
sessao.json                    cookies da sessão
mapeamento_cookidoo.csv        as tuas decisões (editável à mão)
itens.csv                      termos juntos a um item, e propostas do LLM (editável)
meus_produtos_continente.csv   produtos que já compras
precos.db                      histórico de preços
encomendas.db                  histórico de encomendas
llm.db                         respostas do Ollama já dadas, para não repetir
cookidoo_token.json            token OAuth do Cookidoo
```

Fica fora da integração de propósito, para sobreviver a atualizações. Se vens
da versão autónoma, copia para lá os teus ficheiros e as decisões vêm contigo.

## Automações

```yaml
automation:
  # Enviar a lista todas as quintas às 18h
  - alias: Compras de quinta
    triggers:
      - trigger: time
        at: "18:00:00"
    conditions:
      - condition: time
        weekday: [thu]
    actions:
      - action: continente.enviar_lista

  # Registar os preços todas as manhãs
  - alias: Preços diários
    triggers:
      - trigger: time
        at: "09:00:00"
    actions:
      - action: continente.registar_precos

  # Avisar quando um produto fica bem mais barato
  - alias: Baixou de preço
    triggers:
      - trigger: numeric_state
        entity_id: sensor.continente_preco_papel_higienico_4_folhas_grand_royal_renova
        below: 12
    actions:
      - action: notify.persistent_notification
        data:
          message: >-
            Papel higiénico a
            {{ states('sensor.continente_preco_papel_higienico_4_folhas_grand_royal_renova') }}€
```

## Notas

- **Sem browser.** O login é um OAuth2 PKCE contra a API do SSO — quatro
  pedidos, cerca de cinco segundos. É o que permite isto correr num container.
  A sessão do continente.pt expira depressa e é renovada sozinha.
- **As rotas do painel correm sem autenticação** (`requires_auth = False`),
  porque um iframe não leva o token do Home Assistant. Ficam ao alcance de quem
  já chega ao teu Home Assistant na rede local; não as exponhas à internet sem
  uma camada à frente.
- A biblioteca está em `custom_components/continente/lib/` e é a mesma da
  versão autónoma, sem o Selenium e sem o FastAPI.
- A biblioteca é síncrona; todas as idas ao site correm no executor, nunca no
  *event loop*.

## A versão autónoma

O projeto original corre sem Home Assistant nenhum, com linha de comandos, modo
explorer e a mesma app web. Está na pasta `continente/`, ao lado desta, e o seu
README ficou aqui como [README_original_autonomo.md](README_original_autonomo.md)
— é onde está explicado como o site funciona por dentro.
