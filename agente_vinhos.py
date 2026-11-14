import os
import re
import sys
import json
import time
import html
import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor

import requests
import feedparser
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# ---------------------------------------------------------------------------
# Configuração geral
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
MODELOS_GEMINI = os.getenv("GEMINI_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite").split(",")

CACHE_FILE = "vinhos_notificados.json"
PRECO_MIN = 20.0
PRECO_MAX = 120.0
MAX_ANALISES_POR_EXECUCAO = 30      # limite de chamadas ao Gemini
MAX_PAGINAS_PRODUTO = 40            # limite de páginas de produto baixadas por execução
MAX_PAGINAS_LISTAGEM = 3            # páginas de listagem por loja (?page=1,2,3)
PAUSA_ENTRE_CHAMADAS = 2.0          # segundos entre chamadas ao Gemini
PAUSA_ENTRE_REQUISICOES = 0.5       # segundos entre requisições às lojas
ORCAMENTO_LOJA = 60                 # segundos máximos por loja na coleta
ORCAMENTO_PAGINAS = 150             # segundos máximos baixando páginas de produto
LOJAS_EM_PARALELO = 4               # lojas consultadas ao mesmo tempo

# Liga/desliga recursos por variável de ambiente (no workflow ou no código)
USAR_RSS = os.getenv("USAR_RSS", "false").lower() == "true"
ENVIAR_POSSIVEIS = os.getenv("ENVIAR_POSSIVEIS", "true").lower() == "true"   # tintos com desconto, mas barrica não informada
RESUMO_TELEGRAM = os.getenv("RESUMO_TELEGRAM", "false").lower() == "true"    # resumo da execução no Telegram

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9",
}

# Palavras que indicam potencial de guarda. Itens sem nenhuma delas não gastam chamada no Gemini.
PALAVRAS_CHAVE = (
    "barrica", "barril", "carvalho", "barrique", "oak", "estágio", "estagio",
    "amadurec", "meses", "crianza", "reserva", "reserve", "riserva", "gran reserva",
)

# ---------------------------------------------------------------------------
# Lojas
# ---------------------------------------------------------------------------
# Para cada loja, o código tenta os endereços da lista "urls" NA ORDEM e usa o primeiro
# que devolver produtos. Os endereços abaixo são palpites de padrões comuns: o log mostra
# qual funcionou. Se você souber o endereço exato da página de tintos, coloque-o PRIMEIRO
# na lista (pode ser o endereço completo, começando com https://).
# "agregador": True = site de promoções (não baixa a página de cada item).
BUSCA = "vinho+tinto+reserva"
PADROES = [
    "/vinhos/tintos", "/vinhos-tintos", "/vinho-tinto", "/tintos",
    f"/busca?q={BUSCA}", f"/search?q={BUSCA}",
    "/collections/vinhos-tintos/products.json?limit=250",
    "/collections/tintos/products.json?limit=250",
]

LOJAS = [
    {"nome": "Evino", "base": "https://www.evino.com.br", "urls": PADROES},
    {"nome": "Wine.com.br", "base": "https://www.wine.com.br", "urls": PADROES},
    {"nome": "Divvino", "base": "https://www.divvino.com.br", "urls": PADROES},
    {"nome": "Grand Cru", "base": "https://www.grandcru.com.br", "urls": PADROES},
    {"nome": "Zahil", "base": "https://www.zahil.com.br", "urls": PADROES},
    {"nome": "Decanter", "base": "https://www.decanter.com.br", "urls": PADROES},
    {"nome": "Mistral", "base": "https://www.mistral.com.br", "urls": PADROES},
    {"nome": "Grande Adega", "base": "https://www.grandeadega.com.br", "urls": PADROES},
    {"nome": "Magalu", "base": "https://www.magazineluiza.com.br", "urls": [f"/busca/{BUSCA}/"]},
    {"nome": "Mercado Livre", "base": "https://lista.mercadolivre.com.br",
     "urls": ["/vinho-tinto-reserva", "/vinho-tinto-gran-reserva"]},
    {"nome": "Promobit", "base": "https://www.promobit.com.br", "urls": ["/promocoes/vinho/s/"],
     "agregador": True},
]

# Nomes possíveis de cada campo dentro dos dados da página
CAMPOS = {
    "id": ["id", "sku", "productId"],
    "nome": ["name", "title"],
    "preco": ["promotionalPrice", "salePrice", "bestPrice", "price", "lowPrice"],
    "preco_original": ["originalPrice", "listPrice", "fullPrice", "highPrice", "compare_at_price"],
    "link": ["url", "link", "href"],
    "descricao": ["description", "technicalSheet", "body_html"],
}


class AnaliseVinhoAvancada(BaseModel):
    atende_requisitos: bool = Field(
        description="True se for Tinto, <= R$120, barrica real >=12 meses e promoção real."
    )
    e_tinto: bool = Field(description="True se for vinho tinto (não rosé, branco ou espumante).")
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
    base = {"boas_vindas": False, "notificados": [], "analisados": {}, "precos": {}}
    if not os.path.exists(CACHE_FILE):
        return base
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            dados = json.load(f)
    except Exception:
        log.exception("Cache corrompido; começando do zero.")
        return base

    if isinstance(dados, list):  # migra formato antigo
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


def limpar_html(texto):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(texto or ""))).strip()


def get_com_retry(url, tentativas=3, **kwargs):
    """GET com timeout e backoff exponencial."""
    for i in range(tentativas):
        try:
            r = requests.get(url, headers=HEADERS, timeout=(5, 10), **kwargs)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"status {r.status_code}")
            return r
        except Exception as e:
            log.warning("Tentativa %d/%d falhou em %s: %s", i + 1, tentativas, url, e)
            if i < tentativas - 1:
                time.sleep(2 ** i)
    return None


def texto_da_pagina(url, limite=4000):
    """Baixa a página do produto e devolve o texto limpo (ficha técnica)."""
    r = get_com_retry(url, tentativas=2)
    if r is None or r.status_code != 200:
        return ""
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:limite]


def passa_prefiltro(item):
    alvo = f"{item['nome']} {item['ficha_tecnica']}".lower()
    return any(p in alvo for p in PALAVRAS_CHAVE)


# ---------------------------------------------------------------------------
# 1. Extração de produtos de uma página (várias estratégias)
# ---------------------------------------------------------------------------
def _achar_produtos_json(no, achados, profundidade=0):
    """Percorre um JSON e junta tudo que parece produto (tem nome e preço)."""
    if profundidade > 14:
        return
    if isinstance(no, dict):
        plano = dict(no)
        ofertas = no.get("offers")  # JSON-LD: preço dentro de "offers"
        if isinstance(ofertas, list) and ofertas:
            ofertas = ofertas[0]
        if isinstance(ofertas, dict):
            plano.update({k: v for k, v in ofertas.items() if k not in plano})
        variantes = no.get("variants")  # Shopify: preço dentro de "variants"
        if isinstance(variantes, list) and variantes and isinstance(variantes[0], dict):
            plano.update({k: v for k, v in variantes[0].items() if k not in plano})
        nome = pegar(plano, CAMPOS["nome"])
        preco = para_float(pegar(plano, CAMPOS["preco"]))
        if isinstance(nome, str) and preco > 0:
            achados.append(plano)
            return
        for valor in no.values():
            _achar_produtos_json(valor, achados, profundidade + 1)
    elif isinstance(no, list):
        for valor in no:
            _achar_produtos_json(valor, achados, profundidade + 1)


def _blocos_json_da_pagina(html_texto):
    soup = BeautifulSoup(html_texto, "html.parser")
    blocos, n_ld, tem_next = [], 0, False
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            blocos.append(json.loads(tag.string or ""))
            n_ld += 1
        except ValueError:
            continue
    nxt = soup.find("script", id="__NEXT_DATA__")
    if nxt and nxt.string:
        try:
            blocos.append(json.loads(nxt.string))
            tem_next = True
        except ValueError:
            pass
    return blocos, n_ld, tem_next


def _achar_por_ancoras(html_texto):
    """Plano B: links que contêm preço em reais (cards de produto/ofertas)."""
    soup = BeautifulSoup(html_texto, "html.parser")
    achados = []
    for a in soup.find_all("a", href=True):
        texto = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if "R$" not in texto or not (15 <= len(texto) <= 500):
            continue
        precos = [para_float(p) for p in re.findall(r"R\$\s*([\d.]+,\d{2})", texto)]
        precos = [p for p in precos if p > 0]
        if not precos:
            continue
        nome = re.sub(r"^(Imagem da oferta|Patrocinado)\s*", "", texto.split("R$")[0].strip())
        if len(nome) < 8:
            continue
        achados.append({
            "name": nome,
            "price": min(precos),
            "listPrice": max(precos) if len(precos) > 1 else None,
            "url": a["href"],
        })
    return achados


def extrair_produtos(resp):
    """Tenta JSON direto, JSON-LD, __NEXT_DATA__ e por fim âncoras com preço."""
    achados = []
    tipo = resp.headers.get("content-type", "").lower()
    caminho = resp.url.split("?")[0]
    if "json" in tipo or caminho.endswith(".json"):
        try:
            _achar_produtos_json(resp.json(), achados)
        except ValueError:
            pass
        return achados, "json"

    blocos, n_ld, tem_next = _blocos_json_da_pagina(resp.text)
    for bloco in blocos:
        _achar_produtos_json(bloco, achados)
    metodo = f"ld+json={n_ld}, next={tem_next}"
    if not achados:
        achados = _achar_por_ancoras(resp.text)
        metodo += ", âncoras"
    return achados, metodo


def _link_do_item(item, loja):
    link = str(pegar(item, CAMPOS["link"], "") or "")
    if not link and item.get("handle"):  # Shopify
        link = f"/products/{item['handle']}"
    if not link:
        link = loja["base"]
    if link.startswith("//"):
        link = "https:" + link
    if not link.startswith("http"):
        link = loja["base"] + (link if link.startswith("/") else "/" + link)
    return link


def _com_pagina(url, n):
    if n == 1:
        return url
    return url + ("&" if "?" in url else "?") + f"page={n}"


# ---------------------------------------------------------------------------
# 2. Coleta nas lojas
# ---------------------------------------------------------------------------
def coletar_loja(loja):
    nome_loja = loja["nome"]
    produtos, vistos = [], set()
    limite = time.time() + ORCAMENTO_LOJA
    falhas_seguidas = 0

    for caminho in loja["urls"]:
        if time.time() > limite:
            log.warning("[%s] tempo máximo da loja atingido; seguindo em frente.", nome_loja)
            break
        if falhas_seguidas >= 2:
            log.warning("[%s] 2 falhas seguidas (sem resposta/bloqueio); pulando a loja.", nome_loja)
            break
        url_base = caminho if caminho.startswith("http") else loja["base"] + caminho
        achados_url = []

        for n in range(1, MAX_PAGINAS_LISTAGEM + 1):
            url = _com_pagina(url_base, n)
            time.sleep(PAUSA_ENTRE_REQUISICOES)
            r = get_com_retry(url, tentativas=1)
            if r is None:
                log.warning("[%s] sem resposta: %s", nome_loja, url)
                falhas_seguidas += 1
                break
            if r.status_code in (401, 403):
                log.error("[%s] status %s (bloqueio) em %s", nome_loja, r.status_code, url)
                falhas_seguidas += 1
                break
            if r.status_code != 200:
                log.info("[%s] status %s em %s", nome_loja, r.status_code, url)
                break
            falhas_seguidas = 0

            achados, metodo = extrair_produtos(r)
            if n == 1:
                log.info("[%s] %s -> %d candidatos (%s)", nome_loja, url, len(achados), metodo)
            novos = [a for a in achados if pegar(a, CAMPOS["nome"], "") not in vistos]
            if not novos:
                break  # página repetida/vazia: encerra paginação
            for a in novos:
                vistos.add(pegar(a, CAMPOS["nome"], ""))
            achados_url += novos

        if achados_url:
            for item in achados_url:
                nome = pegar(item, CAMPOS["nome"], "")
                preco = para_float(pegar(item, CAMPOS["preco"]))
                if not nome or not (PRECO_MIN <= preco <= PRECO_MAX):
                    continue
                id_bruto = pegar(item, CAMPOS["id"], None) or hash_estavel(nome)
                produtos.append({
                    "id": f"{nome_loja.lower()}_{id_bruto}",
                    "nome": nome,
                    "preco_atual": preco,
                    "preco_original": para_float(pegar(item, CAMPOS["preco_original"])) or preco,
                    "link": _link_do_item(item, loja),
                    "ficha_tecnica": f"{nome} - {limpar_html(pegar(item, CAMPOS['descricao'], ''))}",
                    "fonte": nome_loja,
                    "agregador": loja.get("agregador", False),
                })
            log.info("[%s] endereço funcionou: %s | %d produtos na faixa de preço.",
                     nome_loja, url_base, len(produtos))
            break  # achou produtos neste endereço: não testa os outros

    if not produtos:
        log.warning("[%s] nenhum produto aproveitável. Cole o endereço exato da página de tintos em LOJAS.",
                    nome_loja)
    return produtos


def buscar_ofertas_lojas():
    def tarefa(loja):
        log.info("Consultando %s...", loja["nome"])
        try:
            return coletar_loja(loja)
        except Exception:
            log.exception("Erro inesperado na loja %s", loja["nome"])
            return []

    with ThreadPoolExecutor(max_workers=LOJAS_EM_PARALELO) as pool:
        resultados = list(pool.map(tarefa, LOJAS))
    todos = [p for lista in resultados for p in lista]
    log.info("Total das lojas: %d produtos.", len(todos))
    return todos


# ---------------------------------------------------------------------------
# 3. RSS (opcional)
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
                    "agregador": True,
                })
        except Exception:
            log.exception("Erro ao ler RSS %s", fonte["nome"])
    log.info("Total RSS: %d itens.", len(produtos))
    return produtos


# ---------------------------------------------------------------------------
# 4. Análise com Gemini
# ---------------------------------------------------------------------------
def montar_prompt(vinho, menor_preco_visto):
    historico = (
        f"- Menor preço já visto por este monitor: R$ {menor_preco_visto:.2f}\n"
        if menor_preco_visto else ""
    )
    return f"""
Você é um sommelier técnico. Avalie se o vinho abaixo é uma OPORTUNIDADE REAL de Vinho Tinto de Guarda/Estruturado.

CRITÉRIOS OBRIGATÓRIOS:
1. Vinho Tinto (preencha e_tinto).
2. Preço promocional MÁXIMO de R$ 120,00.
3. Passagem por BARRICA DE CARVALHO de NO MÍNIMO 12 MESES (rejeitar chips, aduelas ou apenas contato com madeira).
   Se a ficha não informar o tempo de barrica, use meses_barrica=0 e atende_requisitos=false.
4. OPORTUNIDADE REAL: rejeitar rótulos cujo preço comum de mercado já é nativamente abaixo de R$ 90 (linhas
   comerciais de grande volume). O vinho deve ser de categoria superior (Reserva, Gran Reserva, Crianza) em PROMOÇÃO REAL.
   Em desconto_relevante, indique se o preço é de fato uma boa oportunidade frente ao preço usual do rótulo.

Dados do Vinho:
- Nome: {vinho['nome']}
- Preço Atual: R$ {vinho['preco_atual']}
- Preço Original / De Lista: R$ {vinho.get('preco_original') or 'Não informado'}
{historico}- Ficha Técnica: {vinho['ficha_tecnica']}
""".strip()


_modelos_ativos = [m.strip() for m in MODELOS_GEMINI if m.strip()]
_descoberta_feita = False


def _descobrir_modelos(client):
    """Pergunta à API quais modelos 'flash' estão disponíveis para esta chave."""
    try:
        nomes = []
        for m in client.models.list():
            nome = (getattr(m, "name", "") or "").replace("models/", "")
            acoes = getattr(m, "supported_actions", None) or []
            if ("flash" in nome and "generateContent" in acoes
                    and not any(x in nome for x in ("image", "tts", "live", "audio"))):
                nomes.append(nome)
        nomes.sort(reverse=True)
        log.info("Modelos Gemini 'flash' disponíveis: %s", nomes[:8])
        return nomes[:4]
    except Exception:
        log.exception("Não consegui listar os modelos do Gemini.")
        return []


def avaliar_com_gemini(client, vinho, menor_preco_visto):
    global _modelos_ativos, _descoberta_feita
    prompt = montar_prompt(vinho, menor_preco_visto)
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=AnaliseVinhoAvancada,
        temperature=0.1,
    )
    for _ in range(2):
        for modelo in list(_modelos_ativos):
            try:
                res = client.models.generate_content(model=modelo, contents=prompt, config=config)
                if _modelos_ativos and modelo != _modelos_ativos[0]:  # lembra o que funcionou
                    _modelos_ativos.remove(modelo)
                    _modelos_ativos.insert(0, modelo)
                return json.loads(res.text)
            except Exception as e:
                msg = str(e)
                log.warning("Gemini (%s) falhou: %s", modelo, msg[:200])
                if ("404" in msg or "NOT_FOUND" in msg) and modelo in _modelos_ativos:
                    _modelos_ativos.remove(modelo)  # não tenta de novo este modelo
        if not _modelos_ativos and not _descoberta_feita:
            _descoberta_feita = True
            _modelos_ativos = _descobrir_modelos(client)
            continue
        break
    log.error("Gemini indisponível para: %s", vinho["nome"])
    return None


# ---------------------------------------------------------------------------
# Mensagens
# ---------------------------------------------------------------------------
def montar_mensagem(item, analise, possivel=False):
    esc = html.escape
    desc_perc = 0
    if item["preco_original"] > item["preco_atual"] > 0:
        desc_perc = (item["preco_original"] - item["preco_atual"]) / item["preco_original"] * 100

    preco_str = f"R$ {item['preco_atual']:.2f}" if item["preco_atual"] > 0 else "Ver no link"
    desc_str = (
        f" <i>(De: R$ {item['preco_original']:.2f} - {desc_perc:.0f}% OFF)</i>" if desc_perc > 0 else ""
    )
    if possivel:
        titulo = "🔎 <b>POSSÍVEL OPORTUNIDADE</b> <i>(barrica não confirmada, confira a ficha)</i>"
        estagio = "não informado na ficha"
    else:
        titulo = "🔥 <b>OPORTUNIDADE REAL DE VINHO!</b>"
        estagio = f"{analise['meses_barrica']} meses ({esc(analise['tipo_carvalho'])})"

    return (
        f"{titulo}\n\n"
        f"🍷 <b>{esc(item['nome'])}</b>\n"
        f"💰 <b>Preço:</b> {preco_str}{desc_str}\n"
        f"🪵 <b>Estágio:</b> {estagio}\n"
        f"⭐ <b>Pontuação:</b> {esc(analise['pontuacao_ou_critica'])}\n"
        f"🏪 <b>Fonte:</b> {esc(item['fonte'])}\n\n"
        f"📝 <i>Sommelier AI:</i> {esc(analise['motivo'])}\n\n"
        f'🔗 <a href="{esc(item["link"], quote=True)}">Ver oferta</a>'
    )


# ---------------------------------------------------------------------------
# Execução principal
# ---------------------------------------------------------------------------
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
            "Seu robô está ativo. Ele fará varreduras periódicas e avisará quando encontrar "
            "tintos em promoção (até R$ 120), priorizando os com 12+ meses de barrica."
        )
        if enviar_telegram(msg):
            cache["boas_vindas"] = True
            salvar_cache(cache)

    ofertas = buscar_ofertas_lojas()
    if USAR_RSS:
        ofertas += buscar_ofertas_rss()

    # Itens cuja listagem já cita barrica/reserva vão primeiro (mais chance de aprovação)
    ofertas.sort(key=lambda o: not passa_prefiltro(o))

    stats = {"coletados": len(ofertas), "ja_vistos": 0, "sem_palavra_chave": 0,
             "analisados": 0, "aprovados": 0, "possiveis": 0, "rejeitados": 0}
    analises_feitas = paginas_baixadas = falhas_gemini = 0
    fim_paginas = time.time() + ORCAMENTO_PAGINAS

    for item in ofertas:
        hist = cache["precos"].get(item["id"], {})
        menor_visto = hist.get("min")
        if item["preco_atual"] > 0:
            cache["precos"][item["id"]] = {
                "min": min(menor_visto, item["preco_atual"]) if menor_visto else item["preco_atual"],
                "ult": item["preco_atual"],
            }

        if item["id"] in cache["notificados"] or cache["analisados"].get(item["id"]) == item["preco_atual"]:
            stats["ja_vistos"] += 1
            continue

        if analises_feitas >= MAX_ANALISES_POR_EXECUCAO:
            log.info("Limite de %d análises atingido; o restante fica para a próxima rodada.",
                     MAX_ANALISES_POR_EXECUCAO)
            break

        # Enriquece com a página do produto (não para agregadores) até o limite
        if (item["preco_atual"] > 0 and not item.get("agregador")
                and paginas_baixadas < MAX_PAGINAS_PRODUTO and time.time() < fim_paginas):
            time.sleep(PAUSA_ENTRE_REQUISICOES)
            extra = texto_da_pagina(item["link"])
            paginas_baixadas += 1
            if extra:
                item["ficha_tecnica"] += f" | Página: {extra}"

        if not passa_prefiltro(item):
            stats["sem_palavra_chave"] += 1
            cache["analisados"][item["id"]] = item["preco_atual"]
            continue

        analise = avaliar_com_gemini(client, item, menor_visto)
        analises_feitas += 1
        stats["analisados"] += 1
        time.sleep(PAUSA_ENTRE_CHAMADAS)

        if analise is None:
            falhas_gemini += 1
            if falhas_gemini >= 3:
                log.error("Gemini falhou 3 vezes seguidas; encerrando as análises desta rodada.")
                break
            continue  # falha técnica: tenta de novo na próxima rodada
        falhas_gemini = 0

        cache["analisados"][item["id"]] = item["preco_atual"]

        if analise.get("atende_requisitos"):
            stats["aprovados"] += 1
            log.info("APROVADO: %s", item["nome"])
            if enviar_telegram(montar_mensagem(item, analise)):
                cache["notificados"].append(item["id"])
        elif (ENVIAR_POSSIVEIS and analise.get("e_tinto") and analise.get("desconto_relevante")
              and analise.get("meses_barrica", 0) == 0 and item["preco_atual"] > 0):
            stats["possiveis"] += 1
            log.info("POSSÍVEL: %s", item["nome"])
            if enviar_telegram(montar_mensagem(item, analise, possivel=True)):
                cache["notificados"].append(item["id"])
        else:
            stats["rejeitados"] += 1
            log.info("Rejeitado: %s | %s", item["nome"], str(analise.get("motivo", ""))[:150])

    salvar_cache(cache)
    log.info("Resumo da execução: %s", stats)
    if RESUMO_TELEGRAM:
        enviar_telegram("📊 <b>Varredura concluída</b>\n" + "\n".join(f"{k}: {v}" for k, v in stats.items()))


if __name__ == "__main__":
    executar_agente()
