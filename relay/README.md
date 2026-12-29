# Relay deployment

The systemd unit requires `/etc/nemo-relay/relay.env` before restart. Create
the directory as root (0700) and provision the file as root (0600) outside
the checkout. Supply `RELAY_API_KEY` and `VERIFY_TOKENS` as separate
systemd environment assignments. The latter accepts comma-separated Lark
verification tokens. Remove obsolete tokens including any legacy
`VERIFY_TOKEN` assignment. Missing credentials prevent startup.

The service binds to `127.0.0.1:9800`. Before replacing a publicly bound
service, check every client and callback for direct port use. Confirm the
reverse proxy can reach the backend. Do not deploy this unit alone over
an installation that still requires direct access.

## HTTPS cutover

1. Confirm DNS for `nemo-relay.nan4jie.cn` and issue a certificate using the
   host's ACME workflow. Check renewal. In the dedicated TLS server use
   the following proxy settings, with the map in the enclosing http block.

   ```nginx
   map $http_upgrade $nemo_connection {
       default upgrade;
       ''      close;
   }

   server {
       listen 443 ssl;
       server_name nemo-relay.nan4jie.cn;
       ssl_certificate /etc/letsencrypt/live/nemo-relay.nan4jie.cn/fullchain.pem;
       ssl_certificate_key /etc/letsencrypt/live/nemo-relay.nan4jie.cn/privkey.pem;

       location / {
           proxy_pass http://127.0.0.1:9800;
           proxy_http_version 1.1;
           proxy_set_header Host $host;
           proxy_set_header Upgrade $http_upgrade;
           proxy_set_header Connection $nemo_connection;
           proxy_read_timeout 300s;
       }
   }
   ```

2. Check the actual certificate paths and run `nginx -t` before reload.
   Verify public HTTPS health and WSS event delivery with a test chat.
3. Coordinate new credentials with all clients and the Lark app. If DNS
   delays rotation, restrict ingress and use a protected transport first.
   Set Nemo's relay URL to `https://nemo-relay.nan4jie.cn`, including
   environment overrides. Update both Lark event subscriptions (`/webhook`)
   and card callbacks (`/card-action`) separately. URL verification alone
   does not exercise event authentication.
4. After installing the unit, reload systemd and restart the relay and
   clients to close existing sessions. Confirm retired credentials fail,
   verify a new message, reply and card action, then remove the old HTTP
   proxy route. Verify port 9800 is unreachable externally. Keep the new
   secrets and private bind if rolling back application code.
