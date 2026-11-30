import ssl
import httpx

ctx = ssl.create_default_context(cafile="certs/root_ca.crt")
ctx.load_cert_chain("certs/client-a.crt", "certs/client-a.key")

r = httpx.get("https://api.homelab.test:8443", verify=ctx, timeout=5)
print(r.status_code, r.text)