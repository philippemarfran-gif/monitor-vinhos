import os
import json
import requests
import feedparser
import urllib3
import google.generativeai as genai
from pydantic import BaseModel, Field

# Desativa avisos de SSL no log do GitHub
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# Configurações de API e Variáveis de Ambiente
# ---------------------------------------------------------------------------
GENAI_API_KEY = os.getenv("GEMINI_API_KEY")
genai.configure(api_key=GENAI_API_KEY)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
CACHE_FILE = "vinhos_notificados.json"

class AnaliseVinhoAvancada(BaseModel):
    atende_requisitos: bool = Field(description="True se for Tinto, <= R$120, barrica real >=12 meses e promoção real.")
    meses_barrica: int = Field(description="Meses de estágio em barrica.")
    tipo_carvalho: str = Field(description="Origem/uso do carvalho.")
    desconto_relevante: bool = Field(description="True se for um achado real e não o preço comum de tabela.")
    pontuacao_ou_critica: str = Field(description="Pontuação de críticos ou 'Não informada'.")
    motivo: str = Field(description="Justificativa técnica do sommelier.")

# ---------------------------------------------------------------------------
# Funções Auxiliares (Telegram e Cache Local)
# ---------------------------------------------------------------------------
def enviar_telegram(texto):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": texto,
        "parse_mode": "Markdown",
        "disable_web_page_preview": False
    }
    try:
        response = requests.post(url, json=payload, timeout=10)
        res_data = response.json()
        if response.status_code == 200 and res_data.get("ok"):
            print("✅ Mensagem enviada com SUCESSO no Telegram!")
            return True
        else:
            print(f"❌ ERRO no envio do Telegram (Status {response.status_code}): {res_data}")
            return False
    except Exception as e:
        print(f"❌ ERRO EXCEÇÃO no envio do Telegram: {e}")
        return False

def carregar_historico():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def salvar_no_historico(vinho_id):
    historico = carregar_historico()
    if vinho_id not in historico:
        historico.append(vinho_id)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(historico, f, ensure_ascii=False, indent=2)

# ---------------------------------------------------------------------------
# 1. Coleta via APIs Internas e Catálogos JSON
# ---------------------------------------------------------------------------
def buscar_ofertas_lojas():
    """Varre endpoints públicos e APIs internas em JSON dos e-commerces."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*"
    }
    
    produtos_encontrados = []
    
    # 1. API Evino (Endpoint JSON da coleção de tintos)
    print("🔎 Varrendo catálogo via API: Evino...")
    try:
        url_evino = "https://www.evino.com.br/api/catalog/products?category=vinhos-tintos&limit=20"
        res = requests.get(url_evino, headers=headers, timeout=10, verify=False)
        if res.status_code == 200:
            dados = res.json()
            itens = dados.get("products", dados if isinstance(dados, list) else [])
            for item in itens:
                nome = item.get("name", "")
                preco = float(item.get("price", 0) or item.get("promotionalPrice", 0))
                if 20.0 <= preco <= 120.0 and nome:
                    link = item.get("url", f"https://www.evino.com.br/produto/{item.get('slug', '')}")
                    desc = item.get("description", "") or item.get("technicalSheet", "") or nome
                    produtos_encontrados.append({
                        "id": f"evino_{item.get('id', nome)}",
                        "nome": nome,
                        "preco_atual": preco,
                        "preco_original": float(item.get("originalPrice", preco * 1.3)),
                        "link": link if link.startswith("http") else f"https://www.evino.com.br{link}",
                        "ficha_tecnica": f"{nome} - {desc}",
                        "fonte": "Evino"
                    })
    except Exception as e:
        print(f"⚠️ Erro na API Evino: {e}")

    # 2. API Wine (Endpoint JSON do catálogo)
    print("🔎 Varrendo catálogo via API: Wine.com.br...")
    try:
        url_wine = "https://api.wine.com.br/catalog/v1/products?category=tinto&limit=20"
        res = requests.get(url_wine, headers=headers, timeout=10, verify=False)
        if res.status_code == 200:
            dados = res.json()
            itens = dados.get("items", dados.get("products", []))
            for item in itens:
                nome = item.get("name", "")
                preco = float(item.get("price", 0) or item.get("salePrice", 0))
                if 20.0 <= preco <= 120.0 and nome:
                    link = item.get("link", f"https://www.wine.com.br/vinhos/{item.get('id', '')}.html")
                    desc = item.get("description", "") or nome
                    produtos_encontrados.append({
                        "id": f"wine_{item.get('id', nome)}",
                        "nome": nome,
                        "preco_atual": preco,
                        "preco_original": float(item.get("listPrice", preco * 1.3)),
                        "link": link if link.startswith("http") else f"https://www.wine.com.br{link}",
                        "ficha_tecnica": f"{nome} - {desc}",
                        "fonte": "Wine.com.br"
                    })
    except Exception as e:
        print(f"⚠️ Erro na API Wine: {e}")

    print(f"📦 Total de vinhos extraídos via API: {len(produtos_encontrados)}")
    return produtos_encontrados

# ---------------------------------------------------------------------------
# 2. Leitor de Feeds RSS Expandido
# ---------------------------------------------------------------------------
def buscar_ofertas_rss():
    """Varre feeds RSS focados em ofertas de vinhos tintos reserva/crianza."""
    fontes_rss = [
        {"nome": "Vinhos Reserva RSS", "url": "https://news.google.com/rss/search?q=promocao+vinho+tinto+reserva+crianza&hl=pt-BR&gl=BR&ceid=BR:pt-419"},
        {"nome": "Ofertas Evino/Wine RSS", "url": "https://news.google.com/rss/search?q=oferta+evino+wine+tinto+barrica&hl=pt-BR&gl=BR&ceid=BR:pt-419"}
    ]
    
    produtos_rss = []
    
    for fonte in fontes_rss:
        print(f"📡 Lendo feed RSS: {fonte['nome']}...")
        try:
            feed = feedparser.parse(fonte["url"])
            for entry in feed.entries[:8]:
                titulo = entry.title
                link = entry.link
                descricao = entry.summary if hasattr(entry, 'summary') else titulo
                
                item_id = f"rss_{abs(hash(link))}"
                produtos_rss.append({
                    "id": str(item_id),
                    "nome": titulo,
                    "preco_atual": 0.0,
                    "preco_original": 0.0,
                    "link": link,
                    "ficha_tecnica": f"{titulo} - {descricao}",
                    "fonte": fonte["nome"]
                })
        except Exception as e:
            print(f"⚠️ Erro ao ler RSS {fonte['nome']}: {e}")
            
    print(f"📡 Total de itens extraídos via RSS: {len(produtos_rss)}")
    return produtos_rss

# ---------------------------------------------------------------------------
# 3. Análise Qualitativa com Gemini Pro
# ---------------------------------------------------------------------------
def avaliar_com_gemini(vinho):
    modelos_para_testar = ["models/gemini-1.5-flash", "models/gemini-1.5-pro", "gemini-1.5-flash"]
    
    prompt = f"""
    Você é um sommelier técnico. Avalie se o vinho abaixo é uma OPORTUNIDADE REAL de Vinho Tinto de Guarda/Estruturado.

    CRITÉRIOS OBRIGATÓRIOS:
    1. Vinho Tinto.
    2. Preço promocional MÁXIMO de R$ 120,00.
    3. Passagem por BARRICA DE CARVALHO de NO MÍNIMO 12 MESES (Rejeitar chips, aduelas ou apenas contato com madeira).
    4. OPORTUNIDADE REAL: Rejeitar rótulos cujo preço comum de mercado já é nativamente abaixo de R$ 90 (como linhas comerciais de grande volume estilo Partridge Reserva, etc). O vinho deve ser de uma categoria superior (Reserva, Gran Reserva, Crianza respeitado) em PROMOÇÃO REAL.

    Dados do Vinho:
    - Nome: {vinho['nome']}
    - Preço Atual: R$ {vinho['preco_atual']}
    - Preço Original / De Lista: R$ {vinho.get('preco_original', 'Não informado')}
    - Ficha Técnica: {vinho['ficha_tecnica']}
    """
    
    for nome_modelo in modelos_para_testar:
        try:
            model = genai.GenerativeModel(nome_modelo)
            res = model.generate_content(
                prompt,
                generation_config=genai.GenerationConfig(
                    response_mime_type="application/json",
                    response_schema=AnaliseVinhoAvancada,
                    temperature=0.1
                )
            )
            return json.loads(res.text)
        except Exception as e:
            if "404" in str(e):
                continue
            print(f"Erro na análise do Gemini ({nome_modelo}): {e}")
            return None
    return None

# ---------------------------------------------------------------------------
# Execução Principal do Agente
# ---------------------------------------------------------------------------
def executar_agente():
    print("🚀 Iniciando verificação automatizada do Agente de Vinhos...")
    historico = carregar_historico()
    
    if "primeiro_acesso_concluido" not in historico:
        msg_boas_vindas = (
            "🍷 *Agente de Vinhos Conectado com Sucesso!*\n\n"
            "Seu robô está ativo e configurado. A partir de agora, ele fará varreduras a cada 8 horas "
            "e enviará alertas *apenas* quando encontrar vinhos tintos (12+ meses barrica real, <= R$120) em promoção real."
        )
        if enviar_telegram(msg_boas_vindas):
            salvar_no_historico("primeiro_acesso_concluido")

    ofertas = buscar_ofertas_lojas() + buscar_ofertas_rss()

    for item in ofertas:
        if item["id"] in historico or (item["preco_atual"] > 0 and item["preco_atual"] > 120.0):
            continue

        analise = avaliar_com_gemini(item)
        if analise and analise.get("atende_requisitos"):
            desc_perc = 0
            if item.get("preco_original") and item["preco_original"] > item["preco_atual"] and item["preco_atual"] > 0:
                desc_perc = ((item["preco_original"] - item["preco_atual"]) / item["preco_original"]) * 100

            preco_str = f"R$ {item['preco_atual']:.2f}" if item['preco_atual'] > 0 else "Ver no link"
            desc_str = f" _(De: R$ {item.get('preco_original', 0):.2f} - {desc_perc:.0f}% OFF)_" if desc_perc > 0 else ""

            msg = (
                f"🔥 *OPORTUNIDADE REAL DE VINHO!*\n\n"
                f"🍷 *{item['nome']}*\n"
                f"💰 *Preço:* {preco_str}{desc_str}\n"
                f"🪵 *Estágio:* {analise['meses_barrica']} meses ({analise['tipo_carvalho']})\n"
                f"⭐ *Pontuação:* {analise['pontuacao_ou_critica']}\n"
                f"🏪 *Fonte:* {item['fonte']}\n\n"
                f"📝 _Sommelier AI:_ {analise['motivo']}\n\n"
                f"🔗 [Garantir Garrafa]({item['link']})"
            )
            if enviar_telegram(msg):
                salvar_no_historico(item["id"])

if __name__ == "__main__":
    executar_agente()
