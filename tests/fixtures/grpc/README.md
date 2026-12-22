# TEST-ONLY TLS files

These protect nothing. Only `tests/test_grpc_adapter.py` uses them, to serve an
in-process gRPC server over TLS on loopback; gRPC sends a bearer token only over TLS.

- `TEST-ONLY-ca.crt`: the CA certificate. Its private key was deleted.
- `TEST-ONLY-server.crt`, `TEST-ONLY-server.key`: the server's certificate, for
  `localhost` and `127.0.0.1`, and its private key.

Valid from 2026-12-22 to 2126-11-28. Generated with OpenSSL (RSA 2048):

```sh
openssl req -x509 -newkey rsa:2048 -nodes -days 36500 -keyout ca.key -out TEST-ONLY-ca.crt \
  -subj "/CN=legacy2mcp TEST-ONLY gRPC CA" \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign"
printf '%s\n' 'subjectAltName=DNS:localhost,IP:127.0.0.1' 'basicConstraints=critical,CA:FALSE' \
  'keyUsage=critical,digitalSignature' 'extendedKeyUsage=serverAuth' > server.ext
openssl req -newkey rsa:2048 -nodes -keyout TEST-ONLY-server.key -out server.csr -subj "/CN=localhost"
openssl x509 -req -in server.csr -CA TEST-ONLY-ca.crt -CAkey ca.key -CAcreateserial \
  -days 36500 -extfile server.ext -out TEST-ONLY-server.crt
rm ca.key ca.srl server.csr server.ext
```
