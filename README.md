# homelab-pki

A small private PKI for a home lab, built in two stages:

1. **By hand with OpenSSL**: a root CA, an intermediate CA and a server certificate, to see every step of the chain.
2. **Automated with [step-ca](https://smallstep.com/docs/step-ca/)**: an online CA running in Docker issues and renews certificates. nginx then enforces **mutual TLS (mTLS)** in front of a test API.

The result: `https://api.homelab.test:8443` only answers clients that hold a certificate from this CA, and only `client-a` is allowed in.

```text
                    ┌──────────────────────────┐
                    │  step-ca  (:9000)        │
                    │  Root CA → Intermediate  │
                    └────────────┬─────────────┘
                                 │ issues / renews
            ┌────────────────────┼────────────────────┐
            ▼                    ▼                    ▼
     server.crt/key       client-a.crt/key     client-b.crt/key
            │                    │                    │
            ▼                    └─────────┬──────────┘
   ┌──────────────────┐   mTLS             │
   │ nginx  (:8443)   │◄───────────────────┘
   │ verify client    │   client-a → 200
   │ allowlist by CN  │   client-b → 403
   └──────────────────┘   no cert  → 400
```

## Repository layout

```text
.
├── openssl-manual/
│   ├── docker-compose.yml   # step-ca + nginx
│   ├── root.crt, int.crt    # hand-made chain (stage 1)
│   ├── server.crt
│   └── certs/               # step-ca issued certs (git-ignored, regenerate locally)
└── services/
    ├── nginx.conf           # mTLS + authorization by certificate subject
    └── client/client.py     # Python mTLS client (httpx)
```

Private keys, CSRs, serial files and the provisioner password are **git-ignored**. Generate them locally.

## Prerequisites

- Docker with Compose v2
- [`step` CLI](https://smallstep.com/docs/step-cli/installation/) (`brew install step`)
- OpenSSL or LibreSSL
- Python 3.10+ with `httpx` (only for the Python client)
- A hosts entry for the test domain:

  ```bash
  echo "127.0.0.1 api.homelab.test" | sudo tee -a /etc/hosts
  ```

  Alternatively, pass `--resolve api.homelab.test:8443:127.0.0.1` to every `curl` call.

## Stage 1: manual chain with OpenSSL

All keys are ECDSA P-256.

| Certificate | Subject | Validity | Constraints |
|---|---|---|---|
| Root CA | `CN=Homelab Root CA` | 10 years | `CA:TRUE` |
| Intermediate CA | `CN=Homelab Intermediate CA` | 5 years | `CA:TRUE, pathlen:0` |
| Server | `CN=api.homelab.test` | 30 days | SAN `DNS:api.homelab.test` |

```bash
cd openssl-manual

# Root CA (self-signed)
openssl ecparam -name prime256v1 -genkey -noout -out root.key
openssl req -x509 -new -key root.key -sha256 -days 3650 \
  -subj "/CN=Homelab Root CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -out root.crt

# Intermediate CA, signed by root
openssl ecparam -name prime256v1 -genkey -noout -out int.key
openssl req -new -key int.key -subj "/CN=Homelab Intermediate CA" -out int.csr
openssl x509 -req -in int.csr -CA root.crt -CAkey root.key -CAcreateserial \
  -days 1825 -sha256 \
  -extfile <(printf "basicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign") \
  -out int.crt

# Server certificate, signed by intermediate
openssl ecparam -name prime256v1 -genkey -noout -out server.key
openssl req -new -key server.key -subj "/CN=api.homelab.test" -out server.csr
openssl x509 -req -in server.csr -CA int.crt -CAkey int.key -CAcreateserial \
  -days 30 -sha256 \
  -extfile <(printf "subjectAltName=DNS:api.homelab.test\nextendedKeyUsage=serverAuth") \
  -out server.crt

# Verify the chain
openssl verify -CAfile root.crt -untrusted int.crt server.crt
# server.crt: OK
```

## Stage 2: step-ca + nginx with mTLS

### 1. Start the CA

```bash
cd openssl-manual
docker compose up -d step-ca
```

On first start the container initializes a new CA ("Homelab CA") and a JWK provisioner, and writes a random password to `/home/step/secrets/password` inside the `step` volume.

Save the password locally and fetch the root certificate:

```bash
docker compose exec step-ca cat /home/step/secrets/password > .provisioner_password
chmod 600 .provisioner_password

mkdir -p certs
docker compose cp step-ca:/home/step/certs/root_ca.crt certs/root_ca.crt
```

> **Note:** if `step ca certificate` fails with `failed to decrypt JWE: invalid password`, the provisioner key is encrypted with a different password than the CA keys. Add a provisioner that uses the known password and restart the CA:
>
> ```bash
> docker compose exec step-ca step ca provisioner add lab --type JWK --create \
>   --password-file /home/step/secrets/password --ca-config /home/step/config/ca.json
> docker compose restart step-ca
> ```
>
> Then use `--provisioner lab` below.

### 2. Issue certificates

```bash
F=(--ca-url https://localhost:9000 --root certs/root_ca.crt \
   --provisioner lab --provisioner-password-file .provisioner_password)

step ca certificate api.homelab.test certs/server.crt   certs/server.key   --san api.homelab.test "${F[@]}"
step ca certificate client-a         certs/client-a.crt certs/client-a.key "${F[@]}"
step ca certificate client-b         certs/client-b.crt certs/client-b.key "${F[@]}"
```

step-ca issues **24-hour** certificates by default.

### 3. Start nginx

```bash
docker compose up -d nginx
```

nginx mounts `../services/nginx.conf` and `./certs` (read-only) and listens on `8443`.

### 4. Test

```bash
curl --cacert certs/root_ca.crt https://api.homelab.test:8443
curl --cacert certs/root_ca.crt --cert certs/client-a.crt --key certs/client-a.key https://api.homelab.test:8443
curl --cacert certs/root_ca.crt --cert certs/client-b.crt --key certs/client-b.key https://api.homelab.test:8443
```

| Request | Response | Why |
|---|---|---|
| No client certificate | `400 No required SSL certificate was sent` | Authentication failed |
| `client-a` | `200 hello, CN=client-a` | Authenticated and authorized |
| `client-b` | `403 Forbidden` | Authenticated, **not** authorized |

Python client (run from `openssl-manual/` so the relative `certs/` paths resolve):

```bash
pip install httpx
python ../services/client/client.py
# 200 hello, CN=client-a
```

## Authentication vs. authorization

These are two separate checks, and this lab makes the difference visible.

- **Authentication: who are you?** nginx checks that the client certificate chains up to the homelab root CA (`ssl_verify_client on`). Both `client-a` and `client-b` pass, because both certificates are valid and issued by the same CA.
- **Authorization: what are you allowed to do?** A `map` on the certificate subject decides who may use the API:

  ```nginx
  map $ssl_client_s_dn $client_allowed {
    ~CN=client-a 1;
    default      0;
  }

  location / {
    if ($client_allowed = 0) { return 403; }
    return 200 "hello, $ssl_client_s_dn\n";
  }
  ```

`client-b` gets `403`: the server knows exactly who it is and still refuses it. **Trusting a CA does not mean granting access**: the CA's signature proves identity, not permission.

> The regex `~CN=client-a` is not anchored, so it would also match `CN=client-a-evil`. For anything beyond a lab, anchor it: `~CN=client-a(,|$)`.

## Automatic renewal

Renew the server certificate in the background and reload nginx after each renewal:

```bash
step ca renew --daemon \
  --ca-url https://localhost:9000 --root certs/root_ca.crt \
  --exec "docker compose exec nginx nginx -s reload" \
  certs/server.crt certs/server.key
```

- Renewal authenticates with the current certificate (mTLS), so no provisioner password is needed.
- The daemon renews at about two thirds of the certificate lifetime.
- An already expired certificate cannot be renewed. Issue a new one with `step ca certificate`.
- Run it from `openssl-manual/` so that `docker compose` finds the compose file.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `too many positional arguments` from `step` | Flags placed after the file arguments | Put all flags **before** `<crt-file> <key-file>` |
| `not a directory: Are you trying to mount a directory onto a file` | The mounted file did not exist, so Docker created a directory in its place | `rmdir` the directory and point the volume at the real file |
| nginx exits with `cannot load certificate "/certs/server.crt"` | Certificates not issued yet | Issue them (step 2), then `docker compose up -d nginx` |
| `Could not resolve host: api.homelab.test` | No DNS record for the `.test` domain | Add the hosts entry or use `curl --resolve` |
| `zsh: command not found: #` | zsh treats `#` as a command in interactive mode | `setopt interactive_comments` |

## Security notes

This is a learning lab, not a production PKI.

- Keep private keys out of version control. They are covered by `.gitignore`.
- The root CA key should live offline. Here it sits next to everything else for convenience.
- If keys were ever committed, treat them as compromised: regenerate the whole chain.
