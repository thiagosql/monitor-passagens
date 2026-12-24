"""Destinos que vêm da lista de desejos do site Thigas Trip (github.com/thiagosql/thigastrip).

Cada achado guardado na lista de desejos (um vídeo do TikTok, um post do Instagram...) está ligado a
um destino. Aqui esses destinos viram aeroportos, que entram na fila do monitor junto com os do
config.json. O preço mais baixo encontrado fica no historico.json (chave "precos") e o site mostra.

O aeroporto de cada achado sai, nesta ordem:
1. do campo "aeroporto" escrito no achado (ex.: "GUA");
2. da cidade, pela tabela geo/aeroportos.js do site (ex.: Barreirinhas -> SLZ);
3. do estado (Brasil) ou do país, pela mesma tabela.

Configuração (bloco "desejos" do config.json):
    "desejos": {
      "ativo": true,
      "url": "https://raw.githubusercontent.com/thiagosql/thigastrip/main/dados/desejos.js",
      "url_aeroportos": "https://raw.githubusercontent.com/thiagosql/thigastrip/main/geo/aeroportos.js",
      "preco_maximo": 0,          (0 = só acompanha o preço, sem alerta; o achado pode ter o seu "precoMaximo")
      "maximo_destinos": 8        (para a fila não ficar grande demais)
    }

Se o site não responder, o monitor usa a última lista que deu certo (guardada no histórico).
"""

import json
import logging
import re
import unicodedata
import urllib.request
from collections import Counter

log = logging.getLogger(__name__)

TEMPO_LIMITE = 20


def normalizar(texto):
    """'Barreirinhas ' -> 'barreirinhas', 'Antígua' -> 'antigua' (igual ao T.norm do site)."""
    sem_acento = unicodedata.normalize("NFD", str(texto or ""))
    return "".join(c for c in sem_acento if not unicodedata.combining(c)).lower().strip()


def ler_js(texto):
    """Tira o JSON de um arquivo do site como 'THIGAS_DADOS.desejos = [ ... ];'."""
    for achado in re.finditer(r"=\s*([\[{])", texto):
        try:
            valor, _ = json.JSONDecoder().raw_decode(texto, achado.start(1))
            return valor
        except json.JSONDecodeError:
            continue
    raise ValueError("não encontrei os dados no arquivo")


def baixar(url):
    pedido = urllib.request.Request(url, headers={"User-Agent": "monitor-passagens"})
    with urllib.request.urlopen(pedido, timeout=TEMPO_LIMITE) as resposta:
        return resposta.read().decode("utf-8")


def _numero(valor):
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return 0
    return numero if numero > 0 else 0


def aeroporto_de(item, tabela):
    """O aeroporto do achado, ou '' se não der para saber."""
    escrito = str(item.get("aeroporto") or "").strip().upper()
    if re.fullmatch(r"[A-Z]{3}", escrito):
        return escrito
    pais = item.get("pais") or ("BR" if item.get("uf") else "")
    uf = item.get("uf") or ""
    if not uf and item.get("ibge"):
        uf = UF_POR_CODIGO.get(str(item["ibge"])[:2], "")
    regiao = uf if pais == "BR" else pais
    for nome in (item.get("cidade"), item.get("lugar")):
        if nome and regiao:
            codigo = tabela.get("cidades", {}).get(f"{normalizar(nome)}|{regiao}")
            if codigo:
                return codigo
    if pais == "BR":
        return tabela.get("estados", {}).get(uf, "") if uf else ""
    return tabela.get("paises", {}).get(pais, "")


# Código IBGE do estado (dois primeiros dígitos do município) -> sigla.
UF_POR_CODIGO = {
    "11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA", "16": "AP", "17": "TO", "21": "MA", "22": "PI",
    "23": "CE", "24": "RN", "25": "PB", "26": "PE", "27": "AL", "28": "SE", "29": "BA", "31": "MG", "32": "ES",
    "33": "RJ", "35": "SP", "41": "PR", "42": "SC", "43": "RS", "50": "MS", "51": "MT", "52": "GO", "53": "DF",
}


def montar_destinos(achados, tabela, cfg_desejos, ignorar=(), validar=None):
    """Agrupa os achados por aeroporto e devolve destinos no formato do config.json.

    ignorar: códigos que já estão no config.json ou são a origem.
    validar: função que levanta ValueError para um código que o buscador não conhece.
    """
    grupos = {}
    for item in achados:
        if not isinstance(item, dict) or item.get("exemplo") or item.get("feito") == "sim":
            continue
        codigo = aeroporto_de(item, tabela)
        if not codigo:
            log.info("Desejos: sem aeroporto para '%s' (escreva o campo aeroporto no painel)", item.get("titulo", "?"))
            continue
        if codigo in ignorar:
            continue
        grupos.setdefault(codigo, []).append(item)

    padrao = _numero(cfg_desejos.get("preco_maximo"))
    destinos = []
    for codigo, itens in grupos.items():
        if validar:
            try:
                validar(codigo)
            except ValueError:
                log.warning("Desejos: o buscador não conhece o aeroporto %s, ele fica de fora", codigo)
                continue
        cidades = Counter(i.get("cidade") for i in itens if i.get("cidade"))
        primeiro = itens[0]
        limites = [_numero(i.get("precoMaximo")) for i in itens if _numero(i.get("precoMaximo"))]
        destinos.append({
            "iata": codigo,
            "cidade": cidades.most_common(1)[0][0] if cidades else codigo,
            "uf": primeiro.get("uf") if (primeiro.get("pais") or "BR") == "BR" and primeiro.get("uf") else (primeiro.get("pais") or ""),
            "ativo": True,
            "preco_maximo": max(limites) if limites else padrao,
            "origem": "desejos",
            "achados": len(itens),
            "_recente": max(str(i.get("salvoEm") or "") for i in itens),
        })

    # os destinos com mais achados (e, no empate, os guardados por último) entram primeiro
    destinos.sort(key=lambda d: (d["achados"], d["_recente"]), reverse=True)
    maximo = int(cfg_desejos.get("maximo_destinos") or 8)
    if len(destinos) > maximo:
        log.info("Desejos: %d destinos, só os %d primeiros entram na fila", len(destinos), maximo)
    for d in destinos:
        d.pop("_recente")
    return destinos[:maximo]


def carregar(cfg, ultimos=None, validar=None):
    """Baixa a lista de desejos e a tabela de aeroportos do site e devolve (destinos, veio_do_site).

    Se o download falhar, devolve a última lista que deu certo (`ultimos`).
    """
    bloco = cfg.get("desejos") or {}
    if not bloco.get("ativo"):
        return [], False
    ignorar = set(cfg["origem"].get("aeroportos", [])) | {d["iata"] for d in cfg["destinos"]}
    try:
        achados = ler_js(baixar(bloco["url"]))
        tabela = ler_js(baixar(bloco["url_aeroportos"])) if bloco.get("url_aeroportos") else {}
    except (OSError, ValueError, KeyError) as erro:
        log.warning("Desejos: não consegui ler a lista do site (%s). Usando a última que deu certo.", erro)
        anteriores = [d for d in (ultimos or []) if d.get("iata") not in ignorar]
        return anteriores, False
    destinos = montar_destinos(achados, tabela, bloco, ignorar, validar)
    log.info("Desejos: %s", ", ".join(f"{d['iata']} ({d['cidade']})" for d in destinos) or "nenhum destino")
    return destinos, True
