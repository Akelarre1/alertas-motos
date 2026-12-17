#!/usr/bin/env python3
"""
moto_alertas.py
Vigila búsquedas en Mercado Libre Colombia y te avisa al iPhone (Telegram o ntfy)
cuando aparece una publicación nueva o cuando baja el precio de una que ya vio.

Uso:
  pip install requests
  copy config.example.json config.json      (en Mac/Linux: cp) y llénalo
  python moto_alertas.py auth                (una sola vez: autoriza tu app de Mercado Libre)
  python moto_alertas.py telegram-id         (si usas Telegram: muestra tu chat_id)
  python moto_alertas.py probar-aviso        (manda una notificación de prueba)
  python moto_alertas.py categoria "yamaha mt 09"   (opcional: sugiere el ID de categoría)
  python moto_alertas.py revisar             (una pasada; ideal para el Programador de tareas)
  python moto_alertas.py vigilar             (se queda corriendo y revisa cada N minutos)
"""

import argparse
import json
import sys
import time
import unicodedata
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
TOKENS_PATH = BASE / "tokens.json"
ESTADO_PATH = BASE / "estado.json"

API = "https://api.mercadolibre.com"
PAGINA = 50          # máximo que devuelve la API por página
DIAS_OLVIDO = 30     # publicaciones no vistas en este tiempo se borran del estado


# ----------------------------------------------------------------- utilidades

def ahora():
    return datetime.now(timezone.utc)


def leer_json(path, defecto):
    if path.exists():
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return defecto


def guardar_json(path, data):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def cargar_config():
    if not CONFIG_PATH.exists():
        sys.exit("No encuentro config.json. Copia config.example.json como config.json y llénalo.")
    return leer_json(CONFIG_PATH, {})


def normalizar(texto):
    """Minúsculas y sin tildes, para comparar títulos sin problemas."""
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return " ".join(t.lower().split())


def pesos(valor):
    return "$" + f"{valor:,.0f}".replace(",", ".")


# -------------------------------------------------------------- Mercado Libre

class MercadoLibre:
    def __init__(self, cfg):
        ml = cfg["mercadolibre"]
        self.client_id = str(ml["client_id"])
        self.client_secret = ml["client_secret"]
        self.redirect_uri = ml["redirect_uri"]
        self.site = ml.get("site_id", "MCO")
        self.auth_domain = ml.get("auth_domain", "auth.mercadolibre.com.co")
        self.tokens = leer_json(TOKENS_PATH, None)
        self.http = requests.Session()
        self.http.headers["Accept"] = "application/json"

    # --- OAuth
    def url_autorizacion(self):
        q = urlencode({
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
        })
        return f"https://{self.auth_domain}/authorization?{q}"

    def _pedir_token(self, datos):
        datos = {"client_id": self.client_id, "client_secret": self.client_secret, **datos}
        r = self.http.post(f"{API}/oauth/token", data=datos, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Mercado Libre rechazó la solicitud de token ({r.status_code}): {r.text}")
        t = r.json()
        # se renueva 5 minutos antes de que venza
        t["expira"] = (ahora() + timedelta(seconds=int(t.get("expires_in", 21600)) - 300)).isoformat()
        self.tokens = t
        guardar_json(TOKENS_PATH, t)  # guarda también el refresh_token nuevo

    def canjear_codigo(self, code):
        self._pedir_token({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        })

    def renovar(self):
        if not self.tokens or "refresh_token" not in self.tokens:
            raise RuntimeError("No hay refresh_token. Corre primero: python moto_alertas.py auth")
        self._pedir_token({
            "grant_type": "refresh_token",
            "refresh_token": self.tokens["refresh_token"],
        })

    def token(self):
        if not self.tokens:
            raise RuntimeError("Aún no has autorizado la app. Corre: python moto_alertas.py auth")
        if datetime.fromisoformat(self.tokens["expira"]) <= ahora():
            self.renovar()
        return self.tokens["access_token"]

    # --- llamadas
    def get(self, ruta, params=None):
        r = None
        for intento in range(3):
            r = self.http.get(
                f"{API}{ruta}",
                params=params,
                headers={"Authorization": f"Bearer {self.token()}"},
                timeout=30,
            )
            if r.status_code == 401 and intento == 0:
                self.renovar()
                continue
            if r.status_code == 429:  # demasiadas peticiones: espera y reintenta
                time.sleep(15)
                continue
            if r.status_code == 403:
                raise RuntimeError(
                    "403 (acceso denegado). Revisa que la app esté activa en el DevCenter y que tu "
                    f"cuenta no tenga restricciones. Respuesta: {r.text[:300]}"
                )
            r.raise_for_status()
            return r.json()
        r.raise_for_status()
        return r.json()

    def buscar(self, b, maximo):
        params = {"q": b["q"], "limit": PAGINA, "sort": b.get("orden", "price_asc")}
        if b.get("categoria"):
            params["category"] = b["categoria"]
        pmin, pmax = b.get("precio_min"), b.get("precio_max")
        if pmin or pmax:
            params["price"] = f"{pmin or '*'}-{pmax or '*'}"

        resultados, offset = [], 0
        while offset < maximo:
            params["offset"] = offset
            data = self.get(f"/sites/{self.site}/search", params)
            pagina = data.get("results", [])
            resultados.extend(pagina)
            total = data.get("paging", {}).get("total", 0)
            offset += PAGINA
            if not pagina or offset >= total:
                break
            time.sleep(1)  # ser amable con la API
        return resultados[:maximo]

    def sugerir_categoria(self, texto):
        return self.get(f"/sites/{self.site}/domain_discovery/search", {"q": texto, "limit": 5})


# ---------------------------------------------------------------- avisos

class Avisador:
    def __init__(self, cfg):
        self.a = cfg.get("avisos", {})
        self.tipo = self.a.get("tipo", "telegram")

    def enviar(self, titulo, mensaje, url=None):
        try:
            if self.tipo == "telegram":
                texto = f"{titulo}\n{mensaje}" + (f"\n{url}" if url else "")
                r = requests.post(
                    f"https://api.telegram.org/bot{self.a['telegram_token']}/sendMessage",
                    json={"chat_id": self.a["telegram_chat_id"], "text": texto},
                    timeout=30,
                )
            elif self.tipo == "ntfy":
                cuerpo = {"topic": self.a["ntfy_topic"], "title": titulo, "message": mensaje}
                if url:
                    cuerpo["click"] = url
                r = requests.post(self.a.get("ntfy_servidor", "https://ntfy.sh"), json=cuerpo, timeout=30)
            else:  # "consola": solo imprime, útil para probar
                print(f"  [aviso] {titulo} | {mensaje.replace(chr(10), ' | ')} | {url or ''}")
                return
            if r.status_code >= 300:
                print(f"  ! No se pudo enviar el aviso ({r.status_code}): {r.text[:200]}")
        except requests.RequestException as e:
            print(f"  ! Error de red al enviar el aviso: {e}")


# ---------------------------------------------------------------- lógica

def pasa_filtros(item, b):
    precio = item.get("price")
    if precio is None:
        return False
    if b.get("precio_min") and precio < b["precio_min"]:
        return False
    if b.get("precio_max") and precio > b["precio_max"]:
        return False
    titulo = normalizar(item.get("title"))
    if any(normalizar(p) in titulo for p in b.get("excluir", [])):
        return False
    if not all(normalizar(p) in titulo for p in b.get("debe_contener", [])):
        return False
    return True


def ubicacion(item):
    loc = item.get("location") or {}
    addr = item.get("address") or {}
    ciudad = (loc.get("city") or {}).get("name") or addr.get("city_name")
    depto = (loc.get("state") or {}).get("name") or addr.get("state_name")
    return ", ".join(x for x in (ciudad, depto) if x)


def revisar(cfg, ml, avisador):
    estado = leer_json(ESTADO_PATH, {})
    maximo = cfg.get("max_resultados_por_busqueda", 200)
    tope_avisos = cfg.get("max_avisos_por_busqueda", 10)

    for b in cfg["busquedas"]:
        nombre = b.get("nombre") or b["q"]
        primera_vez = nombre not in estado
        try:
            items = [i for i in ml.buscar(b, maximo) if pasa_filtros(i, b)]
        except Exception as e:
            print(f"[{datetime.now():%H:%M}] {nombre}: error al buscar -> {e}")
            continue  # no se toca el estado si la búsqueda falló

        vistos = estado.get(nombre, {})
        hoy = ahora().isoformat()
        avisos = []
        nuevos = bajas = 0

        for it in items:
            iid, precio = it["id"], it["price"]
            titulo = it.get("title", "")
            lugar = ubicacion(it)
            sufijo = f" · {lugar}" if lugar else ""
            previo = vistos.get(iid)

            if previo is None:
                if not primera_vez:
                    nuevos += 1
                    avisos.append((f"🏍️ Nueva: {nombre}", f"{titulo}\n{pesos(precio)}{sufijo}", it.get("permalink")))
            elif precio < previo["precio"]:
                bajas += 1
                pct = (previo["precio"] - precio) / previo["precio"] * 100
                avisos.append((
                    f"📉 Bajó {pct:.0f}%: {nombre}",
                    f"{titulo}\n{pesos(previo['precio'])} → {pesos(precio)}{sufijo}",
                    it.get("permalink"),
                ))
            vistos[iid] = {"precio": precio, "titulo": titulo, "visto": hoy}

        # olvida publicaciones que no aparecen hace mucho
        limite = ahora() - timedelta(days=DIAS_OLVIDO)
        for iid in [k for k, v in vistos.items() if datetime.fromisoformat(v["visto"]) < limite]:
            del vistos[iid]
        estado[nombre] = vistos

        for titulo, mensaje, url in avisos[:tope_avisos]:
            avisador.enviar(titulo, mensaje, url)
        if len(avisos) > tope_avisos:
            avisador.enviar(f"➕ {nombre}", f"Y {len(avisos) - tope_avisos} novedades más. Revisa la búsqueda en Mercado Libre.")
        if primera_vez:
            avisador.enviar(
                f"👀 Vigilando: {nombre}",
                f"{len(items)} publicaciones encontradas. Desde ahora te aviso de nuevas y de bajadas de precio.",
            )

        print(f"[{datetime.now():%H:%M}] {nombre}: {len(items)} resultados, {nuevos} nuevas, {bajas} bajadas")
        guardar_json(ESTADO_PATH, estado)


# ---------------------------------------------------------------- comandos

def cmd_auth(cfg):
    ml = MercadoLibre(cfg)
    url = ml.url_autorizacion()
    print("1) Abre esta URL (intento abrirla yo), inicia sesión y acepta los permisos:\n")
    print("   " + url + "\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    print("2) El navegador te va a mandar a tu redirect_uri. Si la página da error, es normal.")
    pegado = input("   Pega aquí la URL completa de la barra de direcciones (o solo el código TG-...): ").strip()
    code = parse_qs(urlparse(pegado).query).get("code", [pegado])[0]
    ml.canjear_codigo(code)
    print("\nListo. Los tokens quedaron en tokens.json (no lo compartas ni lo subas a git).")


def cmd_telegram_id(cfg):
    token = cfg.get("avisos", {}).get("telegram_token")
    if not token:
        sys.exit("Primero pon tu telegram_token en config.json.")
    data = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30).json()
    chats = {}
    for u in data.get("result", []):
        msg = u.get("message") or u.get("channel_post") or {}
        c = msg.get("chat")
        if c:
            chats[c["id"]] = c.get("first_name") or c.get("title") or ""
    if not chats:
        print("No veo mensajes. Escríbele cualquier cosa a tu bot en Telegram y vuelve a correr esto.")
    for cid, quien in chats.items():
        print(f"chat_id: {cid}   ({quien})")


def cmd_categoria(cfg, texto):
    for s in MercadoLibre(cfg).sugerir_categoria(texto):
        print(f"{s.get('category_id')}   {s.get('category_name')}   ({s.get('domain_name')})")


def cmd_vigilar(cfg):
    ml, av = MercadoLibre(cfg), Avisador(cfg)
    minutos = cfg.get("intervalo_minutos", 15)
    print(f"Revisando cada {minutos} minutos. Ctrl+C para salir.")
    while True:
        try:
            revisar(cfg, ml, av)
        except Exception as e:
            print("Error:", e)
        time.sleep(minutos * 60)


def main():
    p = argparse.ArgumentParser(description="Alertas de Mercado Libre para motos")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("auth", help="Autoriza la app (una sola vez)")
    sub.add_parser("telegram-id", help="Muestra tu chat_id de Telegram")
    sub.add_parser("probar-aviso", help="Manda una notificación de prueba")
    c = sub.add_parser("categoria", help="Sugiere el ID de categoría para un texto")
    c.add_argument("texto")
    sub.add_parser("revisar", help="Hace una revisión y termina")
    sub.add_parser("vigilar", help="Revisa en bucle cada N minutos")
    args = p.parse_args()

    cfg = cargar_config()
    try:
        if args.cmd == "auth":
            cmd_auth(cfg)
        elif args.cmd == "telegram-id":
            cmd_telegram_id(cfg)
        elif args.cmd == "probar-aviso":
            Avisador(cfg).enviar("✅ Prueba", "Si ves esto en el iPhone, los avisos funcionan.")
        elif args.cmd == "categoria":
            cmd_categoria(cfg, args.texto)
        elif args.cmd == "vigilar":
            cmd_vigilar(cfg)
        else:  # por defecto: revisar
            revisar(cfg, MercadoLibre(cfg), Avisador(cfg))
    except KeyboardInterrupt:
        print("\nDetenido.")
    except RuntimeError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
