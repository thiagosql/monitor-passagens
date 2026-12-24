"""Consulta de preços no Google Flights usando a biblioteca fli (versão 0.11).

Desde 2026 o Google fechou o "calendário de preços" que a biblioteca usava (ele passou a exigir
uma assinatura que só o JavaScript da página gera, e sem ela respondia vazio). A fli 0.11 lê a
própria página de busca do Google Flights, que continua aberta, mas cada data custa uma página.

Por isso a busca acontece assim:
1. Varredura por amostra: para algumas datas de ida (uma a cada `passo_datas_dias` dias, com o
   ponto de partida mudando a cada execução) e para cada duração, uma página traz o menor preço
   de ida e volta daquela combinação.
2. Confirmação: para as combinações mais baratas, a busca completa traz a companhia, os voos e as
   escalas, que vão para o alerta.
"""

import calendar
import logging
import time
import urllib.parse
from datetime import date, timedelta

from fli.core.builders import build_date_search_segments, build_flight_segments
from fli.models import (
    Airport,
    DateSearchFilters,
    FlightSearchFilters,
    MaxStops,
    PassengerInfo,
    SeatType,
    SortBy,
)
from fli.search import SearchDates, SearchFlights
from fli.search._concurrency import configure_concurrency

log = logging.getLogger(__name__)

# Por padrão a fli dispara várias requisições em paralelo, e o Google às vezes responde
# vazio a essas rajadas. Com 1 worker, tudo vira sequencial: um pouco mais lento, bem mais estável.
configure_concurrency(1)

# Uma resposta vazia pode ser "não há voos" ou uma falha momentânea do Google.
# Repetimos algumas vezes, com espera crescente, antes de aceitar o vazio como real.
# As esperas crescem a cada tentativa: 5 s, 10 s, 15 s.
TENTATIVAS = 4
ESPERA_BASE_SEGUNDOS = 5

# Nomes amigáveis para as companhias mais comuns no Brasil.
# A fli usa nomes de cadastro internacional (ex.: "LATAM Chile" para o código LA).
NOMES_COMPANHIAS = {
    "LA": "LATAM",
    "JJ": "LATAM",
    "G3": "Gol",
    "AD": "Azul",
    "2Z": "Voepass",
}


# Se várias consultas seguidas terminam vazias mesmo depois de todas as tentativas,
# o Google provavelmente bloqueou o IP. Continuar só desperdiça tempo.
VAZIOS_SEGUIDOS_PARA_BLOQUEIO = 3
_vazios_seguidos = 0

# Na varredura, cada data é uma página. A fli já tenta de novo por conta própria (até 9 pedidos
# por página), então várias páginas seguidas sem resposta significam bloqueio do IP.
FALHAS_SEGUIDAS_PARA_BLOQUEIO = 6
_falhas_seguidas = 0


class ErroBusca(Exception):
    """Falha ao consultar o Google Flights (rede, bloqueio ou resposta inesperada)."""


class BloqueioDetectado(ErroBusca):
    """Várias consultas seguidas voltaram vazias: provável bloqueio temporário do Google."""


def reiniciar_detector_de_bloqueio():
    global _vazios_seguidos, _falhas_seguidas
    _vazios_seguidos = 0
    _falhas_seguidas = 0


# ----------------------------------------------------------------------------
# Datas
# ----------------------------------------------------------------------------

def somar_meses(data_base, meses):
    """Soma meses a uma data, ajustando o dia quando o mês de destino é mais curto."""
    mes_total = data_base.month - 1 + meses
    ano = data_base.year + mes_total // 12
    mes = mes_total % 12 + 1
    dia = min(data_base.day, calendar.monthrange(ano, mes)[1])
    return date(ano, mes, dia)


def janela_de_busca(meses_a_frente, hoje=None):
    """Retorna (primeira_data, ultima_data) de ida. Começa amanhã para evitar voos do dia."""
    hoje = hoje or date.today()
    return hoje + timedelta(days=1), somar_meses(hoje, meses_a_frente)


# ----------------------------------------------------------------------------
# Auxiliares
# ----------------------------------------------------------------------------

def _aeroportos(codigos):
    """Converte ["CNF", "PLU"] em objetos Airport da fli. Erro claro se o código não existir."""
    try:
        return [Airport[codigo] for codigo in codigos]
    except KeyError as erro:
        raise ValueError(f"Código de aeroporto desconhecido: {erro.args[0]}") from None


def _codigo_companhia(airline):
    # Códigos que começam com número viram nomes como "_2Z" no enum da fli.
    return airline.name.lstrip("_")


def _nome_companhia(resultado):
    codigo = _codigo_companhia(resultado.legs[0].airline)
    return NOMES_COMPANHIAS.get(codigo) or resultado.primary_airline_name or resultado.legs[0].airline.value


def _descrever_trecho(resultado):
    """Resume um sentido da viagem (ida ou volta) num dicionário simples."""
    primeiro, ultimo = resultado.legs[0], resultado.legs[-1]
    return {
        "companhia": _nome_companhia(resultado),
        "voos": [f"{_codigo_companhia(leg.airline)} {leg.flight_number}" for leg in resultado.legs],
        "escalas": resultado.stops,
        "partida": primeiro.departure_datetime.strftime("%d/%m %H:%M"),
        "chegada": ultimo.arrival_datetime.strftime("%d/%m %H:%M"),
        "duracao_minutos": resultado.duration,
    }


def _com_retentativas(consulta, descricao, tentativas=TENTATIVAS):
    """Executa consulta() até ela devolver algo não vazio ou acabarem as tentativas.

    - Resposta vazia em todas as tentativas: retorna o vazio (pode ser falta real de voos).
    - Exceção em todas as tentativas: levanta ErroBusca com a última falha.
    """
    global _vazios_seguidos
    ultimo_erro = None
    resultado = None
    for tentativa in range(1, tentativas + 1):
        try:
            resultado = consulta()
            ultimo_erro = None
        except Exception as erro:
            ultimo_erro = erro
            resultado = None

        if resultado:
            if tentativa > 1:
                log.info("    %s: resposta obtida na tentativa %d", descricao, tentativa)
            _vazios_seguidos = 0
            return resultado

        if tentativa < tentativas:
            espera = ESPERA_BASE_SEGUNDOS * tentativa
            motivo = f"erro {type(ultimo_erro).__name__}" if ultimo_erro else "resposta vazia"
            log.warning("    %s: %s na tentativa %d, repetindo em %d s", descricao, motivo, tentativa, espera)
            time.sleep(espera)

    if ultimo_erro:
        raise ErroBusca(f"{descricao}: {type(ultimo_erro).__name__}: {ultimo_erro}") from ultimo_erro
    log.warning("    %s: vazio após %d tentativas", descricao, tentativas)
    _vazios_seguidos += 1
    if _vazios_seguidos >= VAZIOS_SEGUIDOS_PARA_BLOQUEIO:
        raise BloqueioDetectado(f"{_vazios_seguidos} consultas seguidas vazias (última: {descricao})")
    return resultado


def escalas_para_filtro(max_escalas):
    """Converte o limite de escalas do config.json no filtro equivalente do Google.

    None (ou 3+) = qualquer número de escalas; 0 = só voos diretos; 1 = até 1; 2 = até 2.
    """
    if max_escalas is None:
        return MaxStops.ANY
    return {0: MaxStops.NON_STOP, 1: MaxStops.ONE_STOP_OR_FEWER, 2: MaxStops.TWO_OR_FEWER_STOPS}.get(
        max_escalas, MaxStops.ANY
    )


def montar_link(origem_texto, destino_iata, ida, volta, moeda="BRL", pais="BR"):
    """Link de pesquisa do Google Flights já com origem, destino e datas preenchidos."""
    consulta = f"Flights to {destino_iata} from {origem_texto} on {ida.isoformat()} through {volta.isoformat()}"
    parametros = urllib.parse.urlencode({"q": consulta, "curr": moeda, "hl": "pt-BR", "gl": pais})
    return f"https://www.google.com/travel/flights?{parametros}"


# ----------------------------------------------------------------------------
# Fase 1: varredura por amostra de datas
# ----------------------------------------------------------------------------

def datas_de_ida(inicio, fim, passo, deslocamento=0):
    """Datas de ida entre inicio e fim, uma a cada `passo` dias, começando `deslocamento` dias depois do início.

    Mudando o deslocamento a cada execução, os dias da semana testados vão variando
    e, ao longo de algumas execuções, todas as datas da janela são cobertas.
    """
    passo = max(1, int(passo))
    datas = []
    atual = inicio + timedelta(days=deslocamento % passo)
    while atual <= fim:
        datas.append(atual)
        atual += timedelta(days=passo)
    return datas


def preco_da_data(origens, destino, ida, duracao, moeda="BRL", pais="BR", max_escalas=None):
    """Menor preço de ida e volta saindo em `ida` e voltando `duracao` dias depois.

    Custa uma página do Google Flights. Retorna o preço, ou None quando não há voos nessa combinação.
    Levanta ErroBusca se a página não carregar, e BloqueioDetectado depois de várias falhas seguidas.
    """
    global _falhas_seguidas
    segmentos, tipo = build_date_search_segments(
        origin=_aeroportos(origens),
        destination=_aeroportos([destino]),
        start_date=ida.isoformat(),
        trip_duration=duracao,
        is_round_trip=True,
    )
    filtros = DateSearchFilters(
        trip_type=tipo,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=segmentos,
        stops=escalas_para_filtro(max_escalas),
        seat_type=SeatType.ECONOMY,
        from_date=ida.isoformat(),
        to_date=ida.isoformat(),
        duration=duracao,
    )
    try:
        resultados = SearchDates().search(filtros, currency=moeda, country=pais)
    except Exception as erro:  # a fli já tentou de novo; aqui a página realmente não veio
        _falhas_seguidas += 1
        descricao = f"{destino} {ida:%d/%m} +{duracao}d"
        if _falhas_seguidas >= FALHAS_SEGUIDAS_PARA_BLOQUEIO:
            raise BloqueioDetectado(f"{_falhas_seguidas} páginas seguidas sem resposta (última: {descricao})") from erro
        raise ErroBusca(f"{descricao}: {type(erro).__name__}: {erro}") from erro
    _falhas_seguidas = 0
    precos = [r.price for r in resultados or [] if r.price and r.price > 0]
    return min(precos) if precos else None


def varrer_destino(origens, destino, duracoes, inicio, fim, pausa=1, moeda="BRL", pais="BR", max_escalas=None,
                   passo=7, deslocamento=0):
    """Menor preço de ida e volta para cada data de ida da amostra e cada duração.

    Retorna (combinacoes, cobertura). combinacoes é uma lista de {"ida", "volta", "duracao", "preco"},
    do mais barato ao mais caro. cobertura = {"blocos": páginas pedidas, "vazios": páginas que não carregaram}.
    """
    datas = datas_de_ida(inicio, fim, passo, deslocamento)
    todas = []
    cobertura = {"blocos": 0, "vazios": 0}
    for duracao in duracoes:
        com_preco = 0
        for ida in datas:
            cobertura["blocos"] += 1
            try:
                preco = preco_da_data(origens, destino, ida, duracao, moeda, pais, max_escalas)
            except BloqueioDetectado:
                raise
            except ErroBusca as erro:
                cobertura["vazios"] += 1
                log.warning("    %s", erro)
                preco = None
            if preco:
                com_preco += 1
                volta = ida + timedelta(days=duracao)
                todas.append({"ida": ida, "volta": volta, "duracao": duracao, "preco": float(preco)})
            time.sleep(pausa)  # espaçar as páginas reduz os bloqueios
        log.info("  %s, %d dias: %d de %d datas com preço", destino, duracao, com_preco, len(datas))
    todas.sort(key=lambda c: c["preco"])
    return todas, cobertura


# ----------------------------------------------------------------------------
# Fase 2: confirmação de uma combinação de datas
# ----------------------------------------------------------------------------

def confirmar_viagem(origens, destino, ida, volta, origem_texto, moeda="BRL", pais="BR", max_escalas=None):
    """Busca completa para datas exatas. Retorna a opção mais barata ou None se não houver voos."""
    segmentos, tipo = build_flight_segments(
        origin=_aeroportos(origens),
        destination=_aeroportos([destino]),
        departure_date=ida.isoformat(),
        return_date=volta.isoformat(),
    )
    filtros = FlightSearchFilters(
        trip_type=tipo,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=segmentos,
        stops=escalas_para_filtro(max_escalas),
        seat_type=SeatType.ECONOMY,
        sort_by=SortBy.CHEAPEST,
        show_all_results=False,  # mesma lista enxuta que o site mostra primeiro
    )

    # top_n=3: expande as 3 idas mais baratas para buscar as voltas de cada uma.
    descricao = f"voos {destino} {ida:%d/%m}-{volta:%d/%m}"
    resultados = _com_retentativas(
        lambda: SearchFlights().search(filtros, top_n=3, currency=moeda, country=pais), descricao, tentativas=2
    )

    opcoes = []
    for item in resultados or []:
        if not isinstance(item, tuple) or len(item) != 2:
            continue
        trecho_ida, trecho_volta = item
        # Na segunda etapa do Google, cada volta mostra o preço total da combinação.
        # Se ele não vier, usamos o preço "a partir de" da ida, que também é total de ida e volta.
        preco = trecho_volta.price or trecho_ida.price
        if not preco or preco <= 0:
            continue
        opcoes.append({
            "destino": destino,
            "ida": ida,
            "volta": volta,
            "duracao": (volta - ida).days,
            "preco": float(preco),
            "preco_ida_a_partir_de": float(trecho_ida.price) if trecho_ida.price else None,
            "trecho_ida": _descrever_trecho(trecho_ida),
            "trecho_volta": _descrever_trecho(trecho_volta),
            "link": montar_link(origem_texto, destino, ida, volta, moeda, pais),
        })

    if not opcoes:
        return None
    return min(opcoes, key=lambda o: o["preco"])


def confirmar_melhores(origens, destino, combinacoes, quantidade, origem_texto, pausa=2, moeda="BRL", pais="BR",
                       max_escalas=None, aceitar=None, limite_tentativas=None):
    """Confirma as combinações mais baratas até obter `quantidade` viagens válidas.

    - Se a busca completa de uma data vier vazia (falha do Google ou falta real de voos),
      passa para a próxima mais barata.
    - `aceitar` é uma função opcional que recebe a viagem confirmada e diz se ela vale
      (ex.: preço real ainda abaixo do limite). Viagens recusadas não contam.
    - Para evitar execuções longas, tenta no máximo `limite_tentativas` datas
      (padrão: o dobro de `quantidade`).

    Retorna (viagens_confirmadas, datas_tentadas).
    """
    limite_tentativas = limite_tentativas or quantidade * 2
    confirmadas = []
    tentadas = 0
    for combinacao in combinacoes[:limite_tentativas]:
        if len(confirmadas) >= quantidade:
            break
        tentadas += 1
        viagem = confirmar_viagem(origens, destino, combinacao["ida"], combinacao["volta"], origem_texto,
                                  moeda, pais, max_escalas)
        time.sleep(pausa)
        if viagem is None:
            continue
        viagem["preco_calendario"] = combinacao["preco"]
        if aceitar is not None and not aceitar(viagem):
            log.info("    %s %s/%s descartada após confirmação (R$ %.2f)",
                     destino, viagem["ida"], viagem["volta"], viagem["preco"])
            continue
        confirmadas.append(viagem)
    return confirmadas, tentadas