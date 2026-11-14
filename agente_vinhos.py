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
PRECO_MIN = 35.0                    # abaixo disso quase só há vinhos de entrada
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
RESUMO_TELEGRAM = os.getenv("RESUMO_TELEGRAM", "false").lower() == "true"    # resumo da execução no Telegram

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9",
}

# Critério de decisão (nota 0-100 dada pelo Gemini = qualidade 0-50 + oportunidade 0-50)
CRITERIOS_VERSAO = "2"                                   # mudou o critério? o histórico de análises é refeito
NOTA_MINIMA = int(os.getenv("NOTA_MINIMA", "65"))        # abaixo disso não avisa
NOTA_IMPERDIVEL = int(os.getenv("NOTA_IMPERDIVEL", "80"))
DESCONTO_ALTO = 25                                       # % de desconto que vale mesmo se o Gemini duvidar
PRECO_ANALISAR_SEM_SINAL = 60.0                          # sem sinais de qualidade, só analisa se custar isso ou mais

# Itens que não são um vinho tinto individual: descartados antes de qualquer análise
EXCLUIR = (
    "branco", "rosé", "rose ", "rosado", "espumante", "champagne", "prosecco", "brut", "moscatel",
    "suave", "sangria", "licor", "vermute", "kit ", "combo", "taça", "taças", "saca-rolha",
    "decantador", "caixa com", "cerveja", "whisky", "gin ",
)

# Sinais de que o vinho NÃO é de entrada (palavra -> peso). Servem para priorizar a análise.
SINAIS = {
    "gran reserva": 3, "grande reserva": 3, "reserva": 2, "riserva": 2, "crianza": 2, "reserve": 2,
    "barrica": 2, "barrique": 2, "carvalho": 1, "oak": 1, "estágio": 1, "amadurec": 1,
    "docg": 3, "doca": 3, "doc ": 2, "aoc": 2, "aop": 2, "d.o.": 1, "igp": 1,
    "rioja": 2, "ribera del duero": 3, "priorat": 3, "douro": 2, "alentejo": 1, "dão": 1,
    "barolo": 3, "barbaresco": 3, "chianti classico": 2, "brunello": 3, "amarone": 3, "valpolicella": 1,
    "bordeaux": 2, "bourgogne": 2, "borgonha": 2, "châteauneuf": 3, "rhône": 2, "rhone": 2, "château": 1,
    "napa": 2, "uco": 1, "gualtallary": 2, "apalta": 2, "colchagua": 1, "maipo": 1,
    "single vineyard": 2, "vinhas velhas": 2, "old vines": 2, "vieilles vignes": 2,
    "parker": 2, "wine spectator": 2, "wine enthusiast": 2, "robert": 1, "pontos": 1, "medalha": 1,
    "touriga nacional": 1, "nebbiolo": 1, "tempranillo": 1, "sangiovese": 1, "malbec": 0,
}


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
    {"nome": "Evino", "base": "https://www.evino.com.br",
     "urls": ["https://www.evino.com.br/vinhos"] + PADROES[4:]},
    {"nome": "Wine.com.br", "base": "https://www.wine.com.br", "urls": PADROES},
    {"nome": "Divvino", "base": "https://www.divvino.com.br", "urls": PADROES},
    # Grand Cru removida: responde 403 (bloqueia o GitHub)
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
    e_tinto: bool = Field(description="True se for vinho tinto (não rosé, branco, espumante ou fortificado).")
    nivel: str = Field(description="Um de: entrada, intermediario, superior, premium.")
    promocao_real: bool = Field(description="True se o preço atual é de fato uma boa oportunidade.")
    meses_barrica: int = Field(description="Meses em barrica de carvalho; 0 se não informado.")
    sinais_de_qualidade: str = Field(description="Denominação, região, safra, produtor, uvas, guarda, críticos.")
    pontuacao_ou_critica: str = Field(description="Pontuação de críticos ou 'Não informada'.")
    preco_usual_estimado: float = Field(description="Preço usual estimado em R$ no Brasil; 0 se não souber.")
    nota_oportunidade: int = Field(description="Nota de 0 a 100: qualidade (0-50) + oportunidade (0-50).")
    motivo: str = Field(description="Justificativa técnica curta do sommelier.")


# ---------------------------------------------------------------------------
# Cache (persistente via commit no repositório)
# ---------------------------------------------------------------------------
def carregar_cache():
    base = {"boas_vindas": False, "notificados": [], "analisados": {}, "precos": {}, "criterios": ""}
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


def _texto_busca(item):
    return f"{item['nome']} {item['ficha_tecnica']}".lower()


def excluido(item):
    """Só olha o NOME (kit, branco, espumante, acessório...)."""
    nome = item["nome"].lower() + " "
    return any(p in nome for p in EXCLUIR)


def pontuacao_sinais(item):
    texto = _texto_busca(item)
    return sum(peso for palavra, peso in SINAIS.items() if palavra in texto)


def vale_analisar(item):
    """Tem algum sinal de qualidade, ou custa o bastante para não ser vinho de entrada."""
    return pontuacao_sinais(item) >= 1 or item["preco_atual"] >= PRECO_ANALISAR_SEM_SINAL


def desconto_percentual(item):
    if item["preco_original"] > item["preco_atual"] > 0:
        return (item["preco_original"] - item["preco_atual"]) / item["preco_original"] * 100
    return 0.0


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
    desc = desconto_percentual(vinho)
    return f"""
Você é um sommelier experiente. Avalie esta oferta para um comprador que quer VINHOS TINTOS BONS, que NÃO sejam
de entrada, por PREÇO PROMOCIONAL (máximo R$ {PRECO_MAX:.0f}).

COMO CLASSIFICAR O NÍVEL (campo nivel):
- entrada: linhas comerciais de grande volume, varietais simples sem denominação de origem, sem categoria Reserva.
- intermediario: boa relação custo-benefício, com denominação de origem e/ou Reserva/Crianza, produtor sério.
- superior: denominação ou região de prestígio, Gran Reserva, bom potencial de guarda, produtor reconhecido.
- premium: rótulos de alto prestígio.

NOTA (0 a 100) = QUALIDADE (0-50) + OPORTUNIDADE (0-50):
- Qualidade: nível do rótulo, denominação de origem, região, produtor, safra, uvas, potencial de guarda,
  passagem por madeira e pontuações de críticos.
- Oportunidade: tamanho do desconto, preço atual frente ao preço usual do rótulo, histórico de preço.

REGRAS:
- Passagem por barrica é um BÔNUS. A falta dessa informação na ficha NÃO é motivo para rejeitar nem para penalizar.
- Não invente. Se não conhecer o rótulo ou a informação não constar, deixe 0/"Não informada" e seja conservador.
- Vinho que não é tinto (rosé, branco, espumante, fortificado, kit de várias garrafas) deve ter e_tinto=false.

Dados da oferta:
- Nome: {vinho['nome']}
- Preço Atual: R$ {vinho['preco_atual']:.2f}
- Preço Original / De Lista: R$ {vinho.get('preco_original') or 0:.2f}  (desconto informado: {desc:.0f}%)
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
# Decisão e mensagens
# ---------------------------------------------------------------------------
def classificar(item, analise):
    """Devolve 'imperdivel', 'boa' ou None."""
    if not analise.get("e_tinto"):
        return None
    if str(analise.get("nivel", "")).lower().startswith("entrada"):
        return None
    try:
        nota = int(analise.get("nota_oportunidade", 0) or 0)
    except (TypeError, ValueError):
        nota = 0
    promocao_ok = bool(analise.get("promocao_real")) or desconto_percentual(item) >= DESCONTO_ALTO
    if not promocao_ok:
        return None
    if nota >= NOTA_IMPERDIVEL:
        return "imperdivel"
    if nota >= NOTA_MINIMA:
        return "boa"
    return None


def montar_mensagem(item, analise, categoria):
    esc = html.escape
    desc_perc = desconto_percentual(item)
    preco_str = f"R$ {item['preco_atual']:.2f}" if item["preco_atual"] > 0 else "Ver no link"
    desc_str = (
        f" <i>(De: R$ {item['preco_original']:.2f} - {desc_perc:.0f}% OFF)</i>" if desc_perc > 0 else ""
    )
    titulo = ("🔥 <b>OPORTUNIDADE IMPERDÍVEL</b>" if categoria == "imperdivel"
              else "⭐ <b>BOA OPORTUNIDADE</b>")
    meses = analise.get("meses_barrica", 0) or 0
    estagio = f"{meses} meses em barrica" if meses > 0 else "não informado"

    linhas = [
        f"{titulo}\n",
        f"🍷 <b>{esc(item['nome'])}</b>",
        f"💰 <b>Preço:</b> {preco_str}{desc_str}",
        f"🏅 <b>Nível:</b> {esc(str(analise.get('nivel', '')))} | <b>Nota:</b> {analise.get('nota_oportunidade', 0)}/100",
        f"🔎 <b>Sinais:</b> {esc(str(analise.get('sinais_de_qualidade', '')))}",
        f"🪵 <b>Estágio:</b> {estagio}",
        f"⭐ <b>Críticos:</b> {esc(str(analise.get('pontuacao_ou_critica', 'Não informada')))}",
    ]
    usual = analise.get("preco_usual_estimado") or 0
    if usual and usual > item["preco_atual"] > 0:
        linhas.append(f"💡 <b>Preço usual (estimativa da IA):</b> R$ {usual:.2f}")
    linhas += [
        f"🏪 <b>Fonte:</b> {esc(item['fonte'])}\n",
        f"📝 <i>Sommelier AI:</i> {esc(str(analise.get('motivo', '')))}\n",
        f'🔗 <a href="{esc(item["link"], quote=True)}">Ver oferta</a>',
    ]
    return "\n".join(linhas)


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

    if cache.get("criterios") != CRITERIOS_VERSAO:
        log.info("Critérios novos: refazendo o histórico de análises.")
        cache["analisados"] = {}
        cache["criterios"] = CRITERIOS_VERSAO

    if not cache["boas_vindas"]:
        msg = (
            "🍷 <b>Agente de Vinhos conectado!</b>\n\n"
            "Seu robô está ativo. Ele avisará quando encontrar vinhos tintos que não são de entrada "
            "com preço promocional (até R$ 120)."
        )
        if enviar_telegram(msg):
            cache["boas_vindas"] = True
            salvar_cache(cache)

    ofertas = buscar_ofertas_lojas()
    if USAR_RSS:
        ofertas += buscar_ofertas_rss()

    # Prioriza: mais sinais de qualidade, maior desconto, maior preço
    for o in ofertas:
        o["sinais"] = pontuacao_sinais(o)
    ofertas.sort(key=lambda o: (-o["sinais"], -desconto_percentual(o), -o["preco_atual"]))

    stats = {"coletados": len(ofertas), "ja_vistos": 0, "excluidos": 0, "sem_sinal": 0,
             "analisados": 0, "imperdiveis": 0, "boas": 0, "rejeitados": 0}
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

        if excluido(item):
            stats["excluidos"] += 1
            cache["analisados"][item["id"]] = item["preco_atual"]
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

        if not vale_analisar(item):
            stats["sem_sinal"] += 1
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
        categoria = classificar(item, analise)

        if categoria:
            stats["imperdiveis" if categoria == "imperdivel" else "boas"] += 1
            log.info("%s: %s | nota %s | %s", categoria.upper(), item["nome"],
                     analise.get("nota_oportunidade"), analise.get("nivel"))
            if enviar_telegram(montar_mensagem(item, analise, categoria)):
                cache["notificados"].append(item["id"])
        else:
            stats["rejeitados"] += 1
            log.info("Rejeitado: %s | R$ %.2f | nivel=%s nota=%s | %s", item["nome"], item["preco_atual"],
                     analise.get("nivel"), analise.get("nota_oportunidade"),
                     str(analise.get("motivo", ""))[:120])

    salvar_cache(cache)
    log.info("Resumo da execução: %s", stats)
    if RESUMO_TELEGRAM:
        enviar_telegram("📊 <b>Varredura concluída</b>\n" + "\n".join(f"{k}: {v}" for k, v in stats.items()))


if __name__ == "__main__":
    executar_agente()
