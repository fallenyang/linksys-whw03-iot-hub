#!/usr/bin/env python3
"""
Local Dev & Preview Server for Linksys WHW03 IoT Hub Web GUI
Serves web/index.html and proxies or handles /cgi-bin/api.cgi with live router data.
"""

from http.server import HTTPServer, SimpleHTTPRequestHandler
import urllib.request
import urllib.error
import os
import sys

PORT = 8080
ROUTER_IPV6_URL = "http://[fdf0:d020:c478::1]"

class HubHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        # Serve from web directory
        web_dir = os.path.dirname(os.path.abspath(__file__))
        super().__init__(*args, directory=web_dir, **kwargs)

    def do_GET(self):
        if self.path.startswith("/cgi-bin/api.cgi"):
            query = self.path.split("?", 1)[1] if "?" in self.path else "status"
            action = query.split("&")[0]

            # If action is status, fetch directly from router for 100% real hardware stats
            if action in ["status", ""]:
                try:
                    req = urllib.request.Request(f"{ROUTER_IPV6_URL}/cgi-bin/api.cgi?action=status")
                    with urllib.request.urlopen(req, timeout=2) as resp:
                        self.send_response(resp.status)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Access-Control-Allow-Origin", "*")
                        self.end_headers()
                        self.wfile.write(resp.read())
                        return
                except Exception:
                    pass

            # Handle with local enhanced api.cgi
            import subprocess
            api_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cgi-bin", "api.cgi")
            env = os.environ.copy()
            env["QUERY_STRING"] = query
            try:
                res = subprocess.run([api_script], capture_output=True, env=env, timeout=5)
                parts = res.stdout.split(b"\n\n", 1)
                body = parts[1] if len(parts) > 1 else res.stdout
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)
                return
            except Exception as e:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(f'{{"error": "{e}"}}'.encode())
                return

        return super().do_GET()

def run():
    server_address = ('', PORT)
    httpd = HTTPServer(server_address, HubHandler)
    print(f"IoT Hub Web GUI Preview Server running at http://localhost:{PORT}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.server_close()

if __name__ == "__main__":
    run()
