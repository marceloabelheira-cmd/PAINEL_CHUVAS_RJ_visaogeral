#!/usr/bin/env python3
"""Rios agora — coleta de nível e vazão nas estações telemétricas da ANA.

Roda no GitHub Actions (ver .github/workflows/rios-ana.yml) e grava, na pasta
indicada como argumento, dois arquivos lidos pelo Painel Situacional:
  rios.json            leituras atuais, variação em 6/12/24 h e tendência
  rios_estacoes.json   catálogo das estações (refeito a cada N dias)

Usa só a biblioteca padrão do Python. Configuração em scripts/rios_config.json.
"""
import json, os, re, sys, time, unicodedata, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

BASE = "https://telemetriaws1.ana.gov.br/ServiceANA.asmx"
TZ = timezone(timedelta(hours=-3))
AQUI = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(AQUI, "rios_config.json"), encoding="utf-8"))


def log(*a):
    print(*a, flush=True)


def baixar(op, **params):
    url = f"{BASE}/{op}?" + urllib.parse.urlencode(params)
    erro = None
    for tentativa in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "SEDEC-RJ Painel Situacional (GitHub Actions)"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:  # rede instável: tenta de novo
            erro = e
            time.sleep(4 * (tentativa + 1))
    raise RuntimeError(f"{op} falhou: {erro}")


def registros(xml_bytes, tag):
    """Lista de dicionários {campo: texto} para cada elemento <tag>, ignorando namespaces."""
    raiz = ET.fromstring(xml_bytes)
    out = []
    for el in raiz.iter():
        if el.tag.split("}")[-1] == tag:
            out.append({c.tag.split("}")[-1]: (c.text or "").strip() for c in el})
    return out


def norm(s):
    s = unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s).strip().upper()


def campo(d, *nomes):
    low = {k.lower(): v for k, v in d.items()}
    for n in nomes:
        v = low.get(n.lower())
        if v not in (None, ""):
            return v
    return ""


def titulo(s):
    """Caixa de título em português: 'RIO PARAÍBA DO SUL' -> 'Rio Paraíba do Sul'."""
    pal = str(s or "").strip().lower().split()
    return " ".join(w if i and w in ("de", "da", "do", "das", "dos", "e") else w[:1].upper() + w[1:] for i, w in enumerate(pal))


def num(x):
    try:
        return float(str(x).replace(",", "."))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- catálogo
def montar_catalogo():
    bb = CFG["bbox"]
    rios_fora = [norm(r) for r in CFG["rios_fora_rj"]]
    forcar = set(CFG.get("incluir_codigos", []))
    excluir = set(CFG.get("excluir_codigos", []))
    achadas = {}
    for sb in CFG["subbacias"]:
        try:
            xml = baixar("HidroInventario", codEstDE="", codEstATE="", tpEst="1", nmEst="", nmRio="",
                         codSubBacia=str(sb), codBacia="", nmMunicipio="", nmEstado="", sgResp="", sgOper="",
                         telemetrica="1")
            regs = registros(xml, "Table")
        except Exception as e:
            log("Inventário da sub-bacia", sb, "não respondeu:", e)
            continue
        log(f"Sub-bacia {sb}: {len(regs)} estações fluviométricas telemétricas no inventário")
        if regs:
            log("  campos do inventário:", ", ".join(sorted(regs[0].keys())))
        for d in regs:
            cod = campo(d, "Codigo", "CodEstacao", "codigoEstacao")
            if not re.fullmatch(r"\d{8}", cod or ""):
                cod = next((v for v in d.values() if re.fullmatch(r"\d{8}", v or "")), "")
            if not cod or cod in excluir:
                continue
            if campo(d, "Operando") == "0" and cod not in forcar:
                continue
            lat, lon = num(campo(d, "Latitude")), num(campo(d, "Longitude"))
            uf = norm(campo(d, "nmEstado", "Estado", "UF"))
            rio = campo(d, "RioNome", "NomeRio", "nmRio", "Rio")
            dentro = lat is not None and lon is not None and bb["lat_min"] <= lat <= bb["lat_max"] and bb["lon_min"] <= lon <= bb["lon_max"]
            no_rj = uf in ("RIO DE JANEIRO", "RJ")
            rio_ok = any(r in norm(rio) for r in rios_fora)
            if cod in forcar or (dentro and (no_rj and CFG.get("todos_rios_no_rj", True) or rio_ok)):
                achadas[cod] = {
                    "cod": cod,
                    "nome": titulo(campo(d, "Nome", "NomeEstacao", "nmEst")),
                    "rio": titulo(rio),
                    "mun": titulo(campo(d, "nmMunicipio", "Municipio")),
                    "uf": {"RIO DE JANEIRO": "RJ", "MINAS GERAIS": "MG", "ESPIRITO SANTO": "ES", "SAO PAULO": "SP"}.get(uf, uf[:2]),
                    "lat": lat, "lon": lon,
                }
    for cod in forcar:  # código pedido mas fora do inventário: entra sem coordenadas
        achadas.setdefault(cod, {"cod": cod, "nome": "", "rio": "", "mun": "", "uf": "", "lat": None, "lon": None})
    ignorar = [norm(x) for x in CFG.get("ignorar_rios_comecando_com", [])]
    est = [e for e in achadas.values() if e["cod"] in forcar or not any(norm(e["rio"]).startswith(x) for x in ignorar)]

    def prioridade(e):  # primeiro os pedidos, depois os rios principais, depois os demais
        if e["cod"] in forcar:
            return 0
        return 1 if any(r in norm(e["rio"]) for r in rios_fora) else 2
    est = sorted(est, key=lambda e: (prioridade(e), e["rio"], e["cod"]))[: CFG.get("max_estacoes", 160)]
    log(f"Catálogo: {len(est)} estações selecionadas")
    return est


def assinatura():
    """Muda quando a configuração que escolhe as estações muda: aí o catálogo é refeito na hora."""
    chaves = ["subbacias", "bbox", "todos_rios_no_rj", "rios_fora_rj", "incluir_codigos", "excluir_codigos",
              "max_estacoes", "ignorar_rios_comecando_com"]
    return json.dumps({k: CFG.get(k) for k in chaves}, sort_keys=True, ensure_ascii=False)


def catalogo(pasta):
    arq = os.path.join(pasta, "rios_estacoes.json")
    antigo = None
    if os.path.exists(arq):
        try:
            antigo = json.load(open(arq, encoding="utf-8"))
            idade = datetime.now(TZ) - datetime.fromisoformat(antigo["gerado"])
            if antigo.get("estacoes") and antigo.get("config") == assinatura() and idade < timedelta(days=CFG.get("catalogo_dias", 7)):
                return antigo["estacoes"]
        except Exception:
            antigo = None
    est = montar_catalogo()
    if not est and antigo:  # inventário fora do ar: segue com o catálogo anterior
        return antigo["estacoes"]
    json.dump({"gerado": datetime.now(TZ).isoformat(timespec="minutes"), "config": assinatura(), "estacoes": est},
              open(arq, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return est


# ---------------------------------------------------------------- leituras
def leituras(cod, hoje):
    xml = baixar("DadosHidrometeorologicos", codEstacao=cod,
                 dataInicio=(hoje - timedelta(days=2)).strftime("%d/%m/%Y"), dataFim=hoje.strftime("%d/%m/%Y"))
    out = []
    for d in registros(xml, "DadosHidrometereologicos"):
        try:
            t = datetime.strptime(campo(d, "DataHora")[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        out.append((t, num(campo(d, "Nivel")), num(campo(d, "Vazao")), num(campo(d, "Chuva"))))
    return sorted(out)


def resumir(serie):
    niv = [(t, n) for t, n, _, _ in serie if n is not None]
    if not niv:
        return None
    t0, n0 = niv[-1]

    def em(horas, tol=75):
        alvo = t0 - timedelta(hours=horas)
        cand = min(niv, key=lambda x: abs((x[0] - alvo).total_seconds()))
        return cand[1] if abs((cand[0] - alvo).total_seconds()) <= tol * 60 else None

    def delta(h):
        v = em(h)
        return None if v is None else round(n0 - v, 1)

    ref = em(2, 45)
    lim = CFG.get("tendencia_cm", 5)
    tend = None if ref is None else ("sobe" if n0 - ref >= lim else "desce" if n0 - ref <= -lim else "estavel")
    vaz = next((v for t, n, v, _ in reversed(serie) if v is not None and t >= t0 - timedelta(minutes=30)), None)
    chuvas = [c for t, _, _, c in serie if c is not None and t > t0 - timedelta(hours=24)]
    return {
        "ult": t0.strftime("%Y-%m-%d %H:%M"), "nivel": round(n0, 1), "vazao": None if vaz is None else round(vaz, 2),
        "d6": delta(6), "d12": delta(12), "d24": delta(24), "tend": tend,
        "chuva24": round(sum(chuvas), 1) if chuvas else None,
        "serie": [None if (v := em(h, 40)) is None else round(v, 1) for h in range(24, -1, -1)],
    }


def main():
    pasta = sys.argv[1] if len(sys.argv) > 1 else "."
    os.makedirs(pasta, exist_ok=True)
    est = catalogo(pasta)
    hoje = datetime.now(TZ)

    def uma(e):
        try:
            r = resumir(leituras(e["cod"], hoje))
            return e["cod"], r, None
        except Exception as ex:
            return e["cod"], None, str(ex)

    with ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(uma, est))
    cotas = CFG.get("cotas", {})
    saida, falhas = [], []
    for e, (cod, r, erro) in zip(est, res):
        if erro:
            falhas.append(cod)
        item = dict(e, **(r or {"ult": None}))
        c = cotas.get(cod) or {}
        if c.get("alerta") is not None or c.get("inundacao") is not None:
            item["cota_alerta"], item["cota_inundacao"] = c.get("alerta"), c.get("inundacao")
        saida.append(item)
    com = sum(1 for s in saida if s.get("ult"))
    log(f"Leituras: {com} de {len(saida)} estações com dados; falhas de consulta: {len(falhas)}")
    json.dump({"gerado": hoje.isoformat(timespec="minutes"), "fonte": "ANA · Hidrotelemetria (telemetriaws1.ana.gov.br)",
               "estacoes": saida, "falhas": falhas},
              open(os.path.join(pasta, "rios.json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    main()
