#!/usr/bin/env python3
"""Lectura de la calle a partir de la dirección (copia de la lógica del optimizador en main.py).
Se usa al entrenar (aprender_atajos.py) sin tener que cargar todo el servidor."""
ADDR_FUZZY = 0.84
_NUM_WORDS = {"PRIMERO": "1", "PRIMERA": "1", "1RO": "1", "1ERO": "1", "1ER": "1", "SEGUNDO": "2", "2DO": "2",
              "TERCERO": "3", "3RO": "3", "3ER": "3"}


def _parse_address(txt):
    """'RIO PANUCO 604 CP 79050' -> ('PANUCO', 604). Devuelve (clave_de_calle|None, número|None)."""
    import re
    import unicodedata
    if not txt:
        return None, None
    t = unicodedata.normalize("NFKD", str(txt)).encode("ascii", "ignore").decode().upper()
    t = re.sub(r"[#.,;:/\\()-]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^(CALLE|AV|AVENIDA|PRIV|PRIVADA|CDA|CERRADA|C)\s+", "", t)
    m = re.match(r"^(.*?)\s+(\d{1,5})\b", t)
    if m and m.group(1):
        name, num = m.group(1), int(m.group(2))
    else:
        m2 = re.match(r"^(.*?)\s+(?:NO|NUM|S N|SN|COL|FRACC|CP)\b", t)
        name, num = (m2.group(1) if m2 else t), None
    toks = [_NUM_WORDS.get(w, w) for w in name.split() if w not in ("DE", "DEL", "LA", "EL", "LOS", "LAS", "Y")]
    toks = [w for w in toks if w not in ("RIO", "NO", "NUM", "S", "N", "SN")]
    if not toks:
        return None, num
    digits = [w for w in toks if w.isdigit()]
    words = [w for w in toks if not w.isdigit() and len(w) >= 3]
    key = (" ".join(digits) + " " + (max(words, key=len) if words else "")).strip()
    return (key or None), num


def _canonical_keys(keys):
    """Une variantes de escritura (GRIJALBA/GRIJALVA, USUMACINTA/UZUMACINTAS...) en una sola clave."""
    import difflib
    from collections import Counter
    cnt = Counter(k for k in keys if k)
    canon = {}
    for k, _ in cnt.most_common():
        best = None
        for c in set(canon.values()):
            if (k.split()[0].isdigit() != c.split()[0].isdigit()) or (
                    k.split()[0].isdigit() and k.split()[0] != c.split()[0]):
                continue
            if difflib.SequenceMatcher(None, k, c).ratio() >= ADDR_FUZZY:
                best = c
                break
        canon[k] = best or k
    return [canon[k] if k else None for k in keys]


