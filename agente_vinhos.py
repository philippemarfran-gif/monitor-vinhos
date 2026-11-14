import os
import re
import sys
import json
import time
import html
import hashlib
import logging

import requests
import feedparser
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("vinhos")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# Confirme os nomes atuais dos modelos na documentação do Gemini.
MODELOS_GEMINI = os.getenv("GEMINI_MODELS", "gemini-2.5-flash,gemini-2.5-flash-lite").split(",")

CACHE_FILE = "vinhos_notificados.json"
PRECO_MIN = 20.0
PRECO_MAX = 120.0
MAX_ANALISES_POR_EXECUCAO = 25   # limita chamadas ao Gemini
PAUSA_ENTRE_CHAMADAS = 2.0       # segundos (evita erro 429)
USAR_RSS = os.getenv("USAR_RSS", "false").lower() == "true"  # RSS traz pouco dado útil

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9",
}

# Palavras que indicam potencial de barrica/guarda. Itens sem nenhuma delas são descartados
# antes de gastar chamada no Gemini.
PALAVRAS_CHAVE = (
    "barrica", "barril", "carvalho", "barrique", "oak", "crianza",
    "reserva", "reserve", "riserva", "gran reserva", "grande reserva",
)

# ---------------------------------------------------------------------------
# Lojas (IMPORTANTE: ajuste com os endpoints reais!)
# ---------------------------------------------------------------------------
# Como achar: abra a página de tintos da loja -> F12 -> aba Network -> filtro Fetch/XHR
# -> recarregue -> copie a URL da requisição que devolve o JSON dos produtos.
# Depois ajuste "itens_chave" (onde está a lista no JSON) e "campos" (nome de cada campo).
LOJAS = [
    {
        "nome": "Evino",
        "url": "https://www.evino.com.br/api/catalog/products?category=vinhos-tintos&limit=40",  # EXEMPLO
        "base": "https://www.evino.com.br",
        "itens_chave": "products",
        "campos": {
            "id": ["id", "sku"],
            "nome": ["name", "title"],
            "preco": ["promotionalPrice", "salePrice", "price"],
            "preco_original": ["originalPrice", "listPrice"],
            "link": ["url", "link", "slug"],
            "descricao": ["description", "technicalSheet"],
        },
    },
    {
        "nome": "Wine.com.br",
        "url": "https://api.wine.com.br/catalog/v1/products?category=tinto&limit=40",  # EXEMPLO
        "base": "https://www.wine.com.br",
        "itens_chave": "items",
        "campos": {
            "id": ["id", "sku"],
            "nome": ["name", "title"],
            "preco": ["salePrice", "price"],
            "preco_original": ["listPrice", "originalPrice"],
            "link": ["link", "url"],
            "descricao": ["description"],
        },
    },
]


class AnaliseVinhoAvancada(BaseModel):
    atende_requisitos: bool = Field(
        description="True se for Tinto, <= R$120, barrica real >=12 meses e promoção real."
    )
    meses_barrica: int = Field(description="Meses de estágio em barrica (0 se não informado).")
    tipo_carvalho: str = Field(description="Origem/uso do carvalho ou 'Não informado'.")
    desconto_relevante: bool = Field(
        description="True se for um achado real e não o preço comum de tabela."
    )
    pontuacao_ou_critica: str = Field(description="Pontuação de críticos ou 'Não informada'.")
    motivo: str = Field(description="Justificativa técnica do sommelier.")


# ---------------------------------------------------------------------------
# Cache (persistente via commit no repositório)
# ---------------------------------------------------------------------------
def carregar_cache():
    base = {"boas_vindas": False, "notificados": [], "analisados": {}}
    if not os.path.exists(CACHE_FILE):
        return base
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            dados = json.load(f)
    except Exception:
        log.exception("Cache corrompido; começando do zero.")
        return base

    # Migra formato antigo (lista simples)
    if isinstance(dados, list):
        base["boas_vindas"] = "primeiro_acesso_concluido" in dados
        base["notificados"] = [d for d in dados if d != "primeiro_acesso_concluido"]
        return base

    base.update(dados)
    return base


def salvar_cache(cache):
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
def enviar_telegram(texto):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": texto,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        data = r.json()
        if r.status_code == 200 and data.get("ok"):
            log.info("Mensagem enviada ao Telegram.")
            return True
        log.error("Telegram recusou (status %s): %s", r.status_code, data)
    except Exception:
        log.exception("Falha ao enviar para o Telegram.")
    return False


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def pegar(item, chaves, padrao=None):
    """Retorna o primeiro valor não vazio entre as chaves informadas."""
    for chave in chaves:
        valor = item.get(chave)
        if valor not in (None, "", 0, 0.0):
            return valor
    return padrao


def para_float(valor):
    if valor is None:
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = re.sub(r"[^\d,.]", "", str(valor))
    if "," in texto:  # formato brasileiro 1.234,56
        texto = texto.replace(".", "").replace(",", ".")
    try:
        return float(texto)
    except ValueError:
        return 0.0


def hash_estavel(texto):
    return hashlib.md5(texto.encode("utf-8")).hexdigest()[:16]


def get_com_retry(url, tentativas=3, **kwargs):
    """GET com timeout e backoff exponencial."""
    for i in range(tentativas):
        try:
            r = requests.get(url, headers=HEADERS, timeout=15, **kwargs)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"status {r.status_code}")
            return r
        except Exception as e:
            espera = 2 ** i
            log.warning("Tentativa %d/%d falhou em %s: %s", i + 1, tentativas, url, e)
            if i < tentativas - 1:
                time.sleep(espera)
    return None


def texto_da_pagina(url, limite=4000):
    """Baixa a página do produto e devolve o texto limpo (ficha técnica)."""
    r = get_com_retry(url, tentativas=2)
    if r is None or r.status_code != 200:
        return ""
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()
    texto = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    return texto[:limite]


def passa_prefiltro(item):
    alvo = f"{item['nome']} {item['ficha_tecnica']}".lower()
    return any(p in alvo for p in PALAVRAS_CHAVE)


# ---------------------------------------------------------------------------
# 1. Coleta nas lojas
# ---------------------------------------------------------------------------
def buscar_ofertas_lojas():
    produtos = []

    for loja in LOJAS:
        nome_loja = loja["nome"]
        log.info("Consultando %s...", nome_loja)
        r = get_com_retry(loja["url"])

        if r is None:
            log.error("[%s] sem resposta após retries.", nome_loja)
            continue
        if r.status_code != 200:
            log.error("[%s] status %s | corpo: %s", nome_loja, r.status_code, r.text[:300])
            continue

        try:
            dados = r.json()
        except ValueError:
            log.error("[%s] resposta não é JSON. Início: %s", nome_loja, r.text[:300])
            continue

        itens = dados if isinstance(dados, list) else dados.get(loja["itens_chave"], [])
        if not itens:
            log.warning(
                "[%s] lista vazia. Chaves do JSON: %s",
                nome_loja, list(dados.keys()) if isinstance(dados, dict) else "lista",
            )
            continue

        campos = loja["campos"]
        total, no_preco = 0, 0
        for item in itens:
            total += 1
            nome = pegar(item, campos["nome"], "")
            preco = para_float(pegar(item, campos["preco"]))
            if not nome or not (PRECO_MIN <= preco <= PRECO_MAX):
                continue
            no_preco += 1

            link = str(pegar(item, campos["link"], ""))
            if not link.startswith("http"):
                link = loja["base"] + (link if link.startswith("/") else "/" + link)

            id_bruto = pegar(item, campos["id"], nome)
            produtos.append({
                "id": f"{nome_loja.lower()}_{id_bruto}",
                "nome": nome,
                "preco_atual": preco,
                "preco_original": para_float(pegar(item, campos["preco_original"])) or preco,
                "link": link,
                "ficha_tecnica": f"{nome} - {pegar(item, campos['descricao'], '')}",
                "fonte": nome_loja,
            })

        log.info("[%s] %d itens recebidos, %d dentro da faixa de preço.", nome_loja, total, no_preco)

    log.info("Total das lojas: %d produtos.", len(produtos))
    return produtos


# ---------------------------------------------------------------------------
# 2. RSS (opcional)
# ---------------------------------------------------------------------------
def buscar_ofertas_rss():
    fontes = [
        {"nome": "Google News: tintos reserva",
         "url": "https://news.google.com/rss/search?q=promocao+vinho+tinto+reserva+crianza&hl=pt-BR&gl=BR&ceid=BR:pt-419"},
        {"nome": "Google News: Evino/Wine",
         "url": "https://news.google.com/rss/search?q=oferta+evino+wine+tinto+barrica&hl=pt-BR&gl=BR&ceid=BR:pt-419"},
    ]
    produtos = []
    for fonte in fontes:
        log.info("Lendo RSS: %s", fonte["nome"])
        try:
            feed = feedparser.parse(fonte["url"])
            for entry in feed.entries[:8]:
                resumo = getattr(entry, "summary", entry.title)
                produtos.append({
                    "id": f"rss_{hash_estavel(entry.link)}",
                    "nome": entry.title,
                    "preco_atual": 0.0,
                    "preco_original": 0.0,
                    "link": entry.link,
                    "ficha_tecnica": f"{entry.title} - {resumo}",
                    "fonte": fonte["nome"],
                })
        except Exception:
            log.exception("Erro ao ler RSS %s", fonte["nome"])
    log.info("Total RSS: %d itens.", len(produtos))
    return produtos


# ---------------------------------------------------------------------------
# 3. Análise com Gemini
# ---------------------------------------------------------------------------
def montar_prompt(vinho):
    return f"""
Você é um sommelier técnico. Avalie se o vinho abaixo é uma OPORTUNIDADE REAL de Vinho Tinto de Guarda/Estruturado.

CRITÉRIOS OBRIGATÓRIOS:
1. Vinho Tinto.
2. Preço promocional MÁXIMO de R$ 120,00.
3. Passagem por BARRICA DE CARVALHO de NO MÍNIMO 12 MESES (rejeitar chips, aduelas ou apenas contato com madeira).
   Se a ficha não informar o tempo de barrica, marque atende_requisitos=false.
4. OPORTUNIDADE REAL: rejeitar rótulos cujo preço comum de mercado já é nativamente abaixo de R$ 90 (linhas
   comerciais de grande volume). O vinho deve ser de categoria superior (Reserva, Gran Reserva, Crianza) em PROMOÇÃO REAL.

Dados do Vinho:
- Nome: {vinho['nome']}
- Preço Atual: R$ {vinho['preco_atual']}
- Preço Original / De Lista: R$ {vinho.get('preco_original') or 'Não informado'}
- Ficha Técnica: {vinho['ficha_tecnica']}
""".strip()


def avaliar_com_gemini(client, vinho):
    prompt = montar_prompt(vinho)
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=AnaliseVinhoAvancada,
        temperature=0.1,
    )

    for modelo in MODELOS_GEMINI:
        modelo = modelo.strip()
        try:
            res = client.models.generate_content(model=modelo, contents=prompt, config=config)
            return json.loads(res.text)
        except Exception as e:
            log.warning("Gemini (%s) falhou: %s", modelo, str(e)[:200])
            continue

    log.error("Todos os modelos Gemini falharam para: %s", vinho["nome"])
    return None


# ---------------------------------------------------------------------------
# Execução principal
# ---------------------------------------------------------------------------
def montar_mensagem(item, analise):
    esc = html.escape
    desc_perc = 0
    if item["preco_original"] > item["preco_atual"] > 0:
        desc_perc = (item["preco_original"] - item["preco_atual"]) / item["preco_original"] * 100

    preco_str = f"R$ {item['preco_atual']:.2f}" if item["preco_atual"] > 0 else "Ver no link"
    desc_str = (
        f" <i>(De: R$ {item['preco_original']:.2f} - {desc_perc:.0f}% OFF)</i>" if desc_perc > 0 else ""
    )

    return (
        "🔥 <b>OPORTUNIDADE REAL DE VINHO!</b>\n\n"
        f"🍷 <b>{esc(item['nome'])}</b>\n"
        f"💰 <b>Preço:</b> {preco_str}{desc_str}\n"
        f"🪵 <b>Estágio:</b> {analise['meses_barrica']} meses ({esc(analise['tipo_carvalho'])})\n"
        f"⭐ <b>Pontuação:</b> {esc(analise['pontuacao_ou_critica'])}\n"
        f"🏪 <b>Fonte:</b> {esc(item['fonte'])}\n\n"
        f"📝 <i>Sommelier AI:</i> {esc(analise['motivo'])}\n\n"
        f'🔗 <a href="{esc(item["link"], quote=True)}">Garantir Garrafa</a>'
    )


def executar_agente():
    log.info("Iniciando verificação do Agente de Vinhos...")

    faltando = [n for n, v in {
        "GEMINI_API_KEY": GEMINI_API_KEY,
        "TELEGRAM_BOT_TOKEN": TELEGRAM_BOT_TOKEN,
        "TELEGRAM_CHAT_ID": TELEGRAM_CHAT_ID,
    }.items() if not v]
    if faltando:
        log.error("Variáveis de ambiente ausentes: %s", ", ".join(faltando))
        sys.exit(1)

    client = genai.Client(api_key=GEMINI_API_KEY)
    cache = carregar_cache()

    if not cache["boas_vindas"]:
        msg = (
            "🍷 <b>Agente de Vinhos conectado!</b>\n\n"
            "Seu robô está ativo. Ele fará varreduras periódicas e avisará <i>apenas</i> quando "
            "encontrar tintos (12+ meses de barrica, até R$ 120) em promoção real."
        )
        if enviar_telegram(msg):
            cache["boas_vindas"] = True
            salvar_cache(cache)

    ofertas = buscar_ofertas_lojas()
    if USAR_RSS:
        ofertas += buscar_ofertas_rss()

    stats = {"coletados": len(ofertas), "ja_vistos": 0, "sem_palavra_chave": 0,
             "analisados": 0, "aprovados": 0, "rejeitados": 0}
    analises_feitas = 0

    for item in ofertas:
        # Pula o que já foi notificado ou analisado com o mesmo preço
        if item["id"] in cache["notificados"] or cache["analisados"].get(item["id"]) == item["preco_atual"]:
            stats["ja_vistos"] += 1
            continue

        if analises_feitas >= MAX_ANALISES_POR_EXECUCAO:
            log.info("Limite de %d análises atingido; o restante fica para a próxima rodada.",
                     MAX_ANALISES_POR_EXECUCAO)
            break

        # Enriquece com a página do produto (lojas) antes do pré-filtro
        if item["preco_atual"] > 0:
            extra = texto_da_pagina(item["link"])
            if extra:
                item["ficha_tecnica"] += f" | Página: {extra}"

        if not passa_prefiltro(item):
            stats["sem_palavra_chave"] += 1
            cache["analisados"][item["id"]] = item["preco_atual"]
            continue

        analise = avaliar_com_gemini(client, item)
        analises_feitas += 1
        stats["analisados"] += 1
        time.sleep(PAUSA_ENTRE_CHAMADAS)

        if analise is None:
            continue  # falha técnica: tenta de novo na próxima rodada

        cache["analisados"][item["id"]] = item["preco_atual"]

        if analise.get("atende_requisitos"):
            stats["aprovados"] += 1
            log.info("APROVADO: %s", item["nome"])
            if enviar_telegram(montar_mensagem(item, analise)):
                cache["notificados"].append(item["id"])
        else:
            stats["rejeitados"] += 1
            log.info("Rejeitado: %s | %s", item["nome"], analise.get("motivo", "")[:150])

    salvar_cache(cache)
    log.info("Resumo da execução: %s", stats)


if __name__ == "__main__":
    executar_agente()
