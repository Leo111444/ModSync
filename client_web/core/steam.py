"""Вход через Steam OpenID. Локальный одноразовый HTTP-сервер для callback."""
import socket
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STEAM_OPENID_ENDPOINT = "https://steamcommunity.com/openid/login"
LOGIN_TIMEOUT_SEC = 180


def build_openid_url(return_to: str, realm: str) -> str:
    params = {
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": return_to,
        "openid.realm": realm,
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    return STEAM_OPENID_ENDPOINT + "?" + urllib.parse.urlencode(params)


def extract_steamid(claimed_id: str) -> str:
    if not claimed_id:
        return ""
    parts = claimed_id.strip("/").split("/")
    if parts and parts[-1].isdigit():
        return parts[-1]
    return ""


def verify_openid_response(query_params: dict) -> bool:
    """Отправляет check_authentication обратно в Steam для проверки входа."""
    data = dict(query_params)
    data["openid.mode"] = "check_authentication"
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(STEAM_OPENID_ENDPOINT, data=body, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        txt = resp.read().decode("utf-8", errors="replace")
    return "is_valid:true" in txt


def pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_PAGE = (
    "<html><body style='font-family:system-ui;background:#0e1016;color:#dde3f0;"
    "padding:48px;text-align:center'>"
    "<h2 style='color:#22c55e'>ModSync</h2>{body}</body></html>"
)


def start_login(on_success, on_error, log_cb) -> None:
    """
    Открывает страницу входа Steam в браузере и ждёт callback в фоне.
    on_success(steamid) / on_error(message) вызываются из фонового потока.
    """
    port = pick_free_local_port()
    return_to = f"http://127.0.0.1:{port}/steam/callback"
    realm = f"http://127.0.0.1:{port}"
    auth_url = build_openid_url(return_to=return_to, realm=realm)

    done = {"flag": False}
    result = {"steamid": "", "error": ""}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return  # не засоряем лог

        def do_GET(self):
            try:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/steam/callback":
                    self.send_response(404)
                    self.end_headers()
                    return

                qs = urllib.parse.parse_qs(parsed.query)
                qp = {k: (v[0] if isinstance(v, list) and v else "") for k, v in qs.items()}

                if not verify_openid_response(qp):
                    result["error"] = "Steam OpenID verification failed"
                    html = _PAGE.format(
                        body="<p style='color:#f38ba8'>Verification failed. Close this tab.</p>")
                else:
                    steamid = extract_steamid(qp.get("openid.claimed_id", ""))
                    if not steamid:
                        result["error"] = "SteamID not found in response"
                        html = _PAGE.format(
                            body="<p style='color:#f38ba8'>SteamID not found. Close this tab.</p>")
                    else:
                        result["steamid"] = steamid
                        html = _PAGE.format(body=(
                            "<p style='color:#22c55e'>Steam login successful</p>"
                            f"<p>SteamID: <b style='color:#fbbf24'>{steamid}</b></p>"
                            "<p style='color:#5a6070'>You can close this tab.</p>"))

                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
            except Exception as e:
                result["error"] = str(e)
                try:
                    self.send_response(500)
                    self.end_headers()
                except Exception:
                    pass
            finally:
                done["flag"] = True

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)

    def server_thread():
        deadline = time.time() + LOGIN_TIMEOUT_SEC
        while time.time() < deadline and not done["flag"]:
            httpd.handle_request()
        httpd.server_close()
        if result["steamid"]:
            on_success(result["steamid"])
        else:
            on_error(result["error"] or f"Login timeout ({LOGIN_TIMEOUT_SEC // 60} min)")

    threading.Thread(target=server_thread, daemon=True).start()
    log_cb("[AUTH] Opening Steam login in browser...")
    webbrowser.open(auth_url)
